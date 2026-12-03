# ARCHITECTURE.md: Autonomous Commerce Agents

Status: Entwurf v0.1 (Schritt 1, kein Produktionscode)
Stand: 2026-12-03

---

## 0. Vorab: Realitätscheck des Konzepts

Bevor es um Technik geht, fünf Punkte, die das Design stärker bestimmen als jede Framework-Wahl.

1. **"Ein neuer Shopify-Store pro Run" ist so nicht automatisierbar.** Es gibt keine öffentliche API, die einen neuen produktiven Shopify-Store anlegt. Store-Anmeldung, Abo/Billing und vor allem Shopify-Payments-KYC sind manuell. Konsequenz: Das System arbeitet mit einem **Store-Pool** (einmalig manuell eingerichtete Stores mit Domain, Payment, Rechtstexten, Pixel), die einem Run zugewiesen und nach einem Kill zurückgesetzt werden. Run und Store sind getrennte Entitäten.

2. **LLMs dürfen keine Zahlen erfinden, die Entscheidungen treiben.** Ein LLM, das "globale Trends analysiert", liefert plausibel klingende, nicht belegbare Metriken. Regel im Code: Jede Zahl, die in Scoring, Go/No-Go oder Kill-Entscheidungen einfließt, kommt aus einem Adapter (API, Datenbank, Konfiguration) mit Quelle und Zeitstempel. LLM-Aussagen ohne Quelle werden als `unverified` gespeichert und nicht gescored. **Agent 3 und die Kill-Entscheidung von Agent 6 sind reiner deterministischer Code ohne LLM.** Das LLM schreibt dort höchstens die Begründung bzw. das Post-Mortem-Narrativ.

3. **Der Engpass ist nicht die Technik, sondern Ad-Account-Gesundheit, Creatives und Recht.** Schnelle Launch/Kill-Zyklen mit neuen Produkten, langen Lieferzeiten und generischen Supplier-Bildern sind genau das Muster, bei dem Meta und Google Accounts einschränken. Alle Stores hängen an derselben juristischen Person und meist am selben Business Manager, die Reputation ist also geteilt. Das System muss deshalb konservativ statt maximal schnell sein. Ein gesperrter Account wird an einen Menschen eskaliert. **Automatisches Anlegen neuer Ad-Accounts zur Umgehung von Sperren baue ich nicht**, das ist Circumvention und verstößt gegen die Plattformregeln.

4. **Kleine Testbudgets bedeuten statistisches Rauschen.** Bei 300 EUR Testbudget und 25 EUR Ziel-CPA reden wir über rund ein Dutzend Käufe im Erfolgsfall. Kill-Regeln müssen das berücksichtigen (Mindest-Spend vor Bewertung, MER statt plattform-attributierter ROAS als Primärmetrik). Planungsannahme: Die meisten Tests werden scheitern. Der Wert des Systems liegt darin, Tests billig, schnell, kontrolliert und lernend abzuwickeln, nicht in einer hohen Trefferquote.

5. **"Global" ist als Startumfang zu breit.** Jeder Zielmarkt bringt eigene Steuern, Rechtstexte, Sprache, Versandzonen und Produktregulierung mit. Empfehlung: **ein Zielmarkt für M1 bis M6** (DE/AT oder US, siehe Abschnitt 7), Mehrmarktfähigkeit im Datenmodell vorsehen, aber nicht implementieren. Für die EU ist zusätzlich die GPSR (Produktsicherheitsverordnung, seit 13.12.2024) relevant: Für viele Non-EU-Produkte braucht es einen verantwortlichen Wirtschaftsakteur in der EU. Das filtert einen großen Teil typischer China-Dropshipping-Produkte hart heraus und gehört als Hard-Filter in Agent 2.

**Hinweis zum Repository:** Dieses Repo ist der Gold-News-Aggregator (GitHub Pages, Auto-Commit-Workflow). Das Commerce-System hat damit nichts zu tun. Ich lege es vorerst unter `commerce-agents/` ab, damit nichts am bestehenden Projekt bricht. Empfehlung: vor Meilenstein 1 in ein eigenes, privates Repository umziehen (eigene CI, eigene Secrets, keine Vermischung mit dem öffentlichen Pages-Repo).

---

## 1. Tech-Stack-Empfehlung

| Bereich | Empfehlung | Begründung / Trade-off |
|---|---|---|
| Sprache | **Python 3.12**, Paketmanagement mit `uv` | Beste Abdeckung offizieller SDKs (Anthropic, Meta `facebook-business`, `google-ads`), Pydantic v2 für Schemas. TypeScript/Zod wäre gleichwertig für Shopify, aber schwächer bei Google Ads und Datenanalyse. |
| Schemas | **Pydantic v2** für alle Agent-I/O, Domain-Events, Konfiguration (`pydantic-settings`) | Ein Modell dient als Validierung, als JSON-Schema für Claude Structured Outputs und als Serialisierung in JSONB. |
| Orchestrierung | **Eigene, explizite State Machine** (Transition-Tabelle als reine Funktion) + Postgres als Source of Truth | Die Zustände sind Geschäftslogik mit Geld-Konsequenzen, nicht ein LLM-Graph. LangGraph/CrewAI vermischen Agentenlogik und Workflow-Zustand und machen Guardrails schwerer prüfbar. **Temporal** wäre die stärkere Alternative (durable timers, signals für HITL), lohnt aber den Betriebsaufwand erst bei vielen parallelen Runs. Die FSM ist so geschnitten, dass ein späterer Wechsel zu Temporal nur den Engine-Layer betrifft. |
| Datenbank | **PostgreSQL 16**, SQLAlchemy 2.x, Alembic | Transaktionen für Budget-Reservierungen, `SELECT ... FOR UPDATE`/optimistic locking für Zustandsübergänge, JSONB für Rohmetriken und Agent-Outputs. |
| Job-Queue / Scheduler | **Procrastinate** (Postgres-basierte Task-Queue mit Periodic Tasks) | Kein Redis/Celery nötig, Jobs und Zustand in derselben DB, transaktional enqueuebar. Agent 6 läuft als Periodic Task (z. B. stündlich). Alternative: APScheduler + eigene Job-Tabelle. |
| LLM | **Anthropic Python SDK** direkt, Messages API, kein LangChain | Details in Abschnitt 1.1. |
| HTTP / APIs | `httpx` (Shopify GraphQL, Lieferanten), `facebook-business`, `google-ads`, TikTok/Pinterest per `httpx` | Jeder externe Dienst hinter einem Port-Interface (Abschnitt 2). |
| Browser-Automation | **Playwright** (nur für Checkout-Smoke-Test und Storefront-Verifikation) | Checkout lässt sich nicht vollständig per API abschließen. Kein Scraping hinter Captchas. |
| HITL-Interface | Start: **CLI (Typer) + FastAPI-Endpoints**, später Slack-Approval oder kleines Web-UI | Approvals sind nur DB-Einträge mit Signatur (wer, wann, was). Das UI ist austauschbar. |
| Observability | `structlog` (JSON), append-only `audit_events`-Tabelle, optional OpenTelemetry | Jede Entscheidung, jeder API-Call, jede Kostenbuchung und jeder Zustandsübergang als Event mit `run_id`, `correlation_id`. |
| Tests | `pytest`, Contract-Tests pro Adapter, Szenario-Tests gegen Simulator, `testcontainers` für Postgres | Sandbox-E2E ist Teil der CI. |
| Deployment | Docker Compose auf einer VM (Postgres, Worker, API) | Reicht für Dutzende parallele Runs. Kubernetes ist hier Overengineering. |

### 1.1 LLM-Integration (Claude)

- **Oberfläche:** Messages API mit vom Code gesteuerter Tool-Schleife pro Agent. Der Orchestrator ist deterministisch, ein Agent ist eine begrenzte LLM-Aufgabe mit definierten Tools und einem Pydantic-Ausgabeschema. Managed Agents (gehostete Agent-Loops) passen hier nicht: Die Guardrails, Credentials (Shopify, Meta) und der Loop selbst müssen in unserem Code liegen.
- **Structured Outputs:** `client.messages.parse()` mit Pydantic-Modell bzw. `output_config.format`. Tools mit `strict: true`. Jede LLM-Antwort wird zusätzlich gegen das Domain-Schema validiert, bevor sie in die DB geht.
- **Modell:** Default `claude-opus-5-5` für alle Agenten, pro Agent in `config/*.yaml` überschreibbar, inklusive `effort` (`low` für Extraktion/Klassifikation, `high` für Markt-Synthese und Copywriting). Ob einzelne Hochvolumen-Aufgaben (z. B. Lieferanten-Listings extrahieren) auf Sonnet oder Haiku wechseln, ist eine Kostenentscheidung, die wir mit Messdaten aus M3 treffen, nicht vorab.
- **Refusals:** `stop_reason == "refusal"` wird immer geprüft, bevor Inhalte gelesen werden; serverseitige `fallbacks` aktiviert. Eine Refusal ist ein regulärer Agent-Fehler mit Retry-/Eskalationspfad.
- **Kosten:** Vor jedem Call reserviert der `LlmCostGuard` den Worst Case (`input_tokens` per `count_tokens` + `max_tokens` x Preis) gegen Run- und Tageslimit. Nach dem Call wird mit `response.usage` (inkl. Cache-Read/Write) abgerechnet und die Reservierung freigegeben. Preise stehen in der Konfiguration, nicht im Code.
- **Prompt Caching:** Stabile System-Prompts und Tool-Definitionen vorne und eingefroren, variable Daten danach. Verifikation über `cache_read_input_tokens` im Log.
- **Batch API:** Für Agent 1 (viele Kandidaten bewerten, nicht latenzkritisch) mit 50 % Kostenersparnis.
- **Web-Recherche:** Das serverseitige `web_search`-Tool ist für qualitative Recherche in Agent 1/2 erlaubt, Ergebnisse mit Quellen-URL. Zahlen daraus gelten als `unverified`, solange kein strukturierter Adapter sie bestätigt.
- **LLM-Modi:** `LLM_MODE=live|replay|stub`. `replay` spielt aufgezeichnete Antworten ab (deterministische Tests, null Kosten), `stub` liefert schema-valide Fake-Outputs für das E2E-Skelett.

---

## 2. Projekt- und Ordnerstruktur

```
commerce-agents/
├── ARCHITECTURE.md
├── pyproject.toml
├── docker-compose.yml               # postgres, worker, api
├── alembic/                         # DB-Migrationen
├── config/
│   ├── default.yaml                 # Schwellenwerte, Limits, HITL-Gates, Modelle pro Agent
│   ├── sandbox.yaml
│   └── live.yaml
├── src/commerce_agents/
│   ├── core/                        # settings, mode guard, logging, clock, money (Decimal + Währung), ids
│   ├── domain/                      # Pydantic: Enums, States, Agent-I/O-Schemas, Events. Keine I/O.
│   ├── orchestrator/
│   │   ├── transitions.py           # Transition-Tabelle (State, Event) -> State, reine Funktion
│   │   ├── engine.py                # lädt Run, sperrt, führt Step aus, persistiert Übergang
│   │   ├── gates.py                 # Go/No-Go- und HITL-Gate-Auswertung
│   │   └── backjump.py              # No-Go-Grund -> Rücksprungziel
│   ├── guardrails/                  # DETERMINISTISCH, niemals vom LLM beeinflussbar
│   │   ├── ledger.py                # Budget-Reservierung/-Abrechnung (Ad, LLM, Samples)
│   │   ├── limits.py                # harte Limits aus Konfiguration, Prüfungen
│   │   ├── concurrency.py           # max. parallele Runs (DB-Lock)
│   │   └── halt.py                  # globaler Not-Aus
│   ├── agents/
│   │   ├── base.py                  # Agent-Protokoll: run(input, ctx) -> output (Pydantic)
│   │   ├── market_scout/            # agent.py, prompts/, tools.py, scoring.py
│   │   ├── sourcing/                # agent.py, prompts/, matrix.py, hard_filters.py
│   │   ├── economics/               # calculator.py, sensitivity.py  (KEIN LLM)
│   │   ├── store_builder/           # agent.py, copy prompts, checklist.py, templates/
│   │   ├── ad_ops/                  # channel_selector.py (regelbasiert), agent.py (Copy/Briefing)
│   │   └── monitor/                 # metrics.py, rules.py (KEIN LLM), killswitch.py, postmortem.py
│   ├── llm/                         # Claude-Client-Wrapper, Kosten-Guard, replay/stub
│   ├── adapters/
│   │   ├── ports.py                 # Protocols: CommercePlatform, AdPlatform, SupplierSource, TrendSource, ...
│   │   ├── factory.py               # wählt fake/sandbox/live anhand MODE, mit harten Checks
│   │   ├── shopify/                 # live.py, fake.py
│   │   ├── meta_ads/  google_ads/  tiktok_ads/  pinterest_ads/
│   │   ├── suppliers/               # cj.py, aliexpress.py, fake.py
│   │   ├── trends/                  # google_trends.py, keepa.py, ad_library.py, fake.py
│   │   ├── tax/                     # VAT-Sätze, Zoll-Regeln (Daten + Logik)
│   │   └── simulator/               # Markt-/Performance-Simulator für Sandbox (Sales, Spend, Retouren)
│   ├── persistence/                 # SQLAlchemy-Modelle, Repositories, Unit of Work, Outbox
│   ├── workers/                     # Procrastinate-Tasks: step_run, monitor_tick, reconcile_spend
│   ├── api/                         # FastAPI: runs, approvals, halt, healthz
│   └── cli/                         # Typer: run start/status, approve, reject, halt, kill-all
└── tests/
    ├── unit/                        # transitions, calculator, rules, ledger
    ├── contract/                    # jeder Adapter (fake und live) erfüllt dasselbe Port-Verhalten
    ├── scenarios/                   # Simulator-Szenarien: winner, loser, slow_burn, overspend, ban
    └── e2e_sandbox/                 # ganzer Run CREATED -> KILLED -> neuer Run
```

**Abhängigkeitsregel (per Import-Linter in CI erzwungen):** `domain` importiert nichts. `agents` kennen nur `domain`, `llm` und `adapters.ports`, nie konkrete Adapter. `orchestrator` kennt `agents`, `guardrails`, `persistence`. Nur `adapters.factory` kennt konkrete Adapter.

### 2.1 Sandbox-/Live-Trennung

- `MODE=sandbox|live` (Default: `sandbox`). Live erfordert zusätzlich `LIVE_SPEND_ENABLED=true` **und** eine Allowlist der Adapter, die live gehen dürfen (z. B. `LIVE_ADAPTERS=shopify,meta_ads`). Fehlt eins, wirft die Factory beim Start einen Fehler.
- Drei Adapterstufen pro Port: `fake` (In-Process, deterministisch, vom Simulator gespeist), `sandbox` (echte Test-Umgebung des Anbieters, wo vorhanden: Shopify Development Store, Google-Ads-Testkonten, TikTok-Sandbox, Meta-Sandbox-Ad-Accounts; Verfügbarkeit jeweils beim Einrichten prüfen), `live`.
- In `MODE=sandbox` ist ein Live-Adapter **nicht instanziierbar** (Check im Konstruktor, nicht nur in der Factory).
- Der **Simulator** erzeugt für Agent 6 synthetische Bestellungen, Spend, Retouren und Gebühren aus parametrisierten Szenarien. Damit sind Grace Period, Stop-Loss, Kill-Pfad und Neustart ohne einen Cent Ad-Spend testbar.

---

## 3. State Machine und Datenmodelle

### 3.1 Begriffe

- **Portfolio:** globale Klammer mit Gesamtbudget, Limits, max. parallelen Runs.
- **Run:** ein Test-Versuch (Markt -> Produkt -> Store -> Ads -> Monitoring -> Ergebnis). Hat ein eigenes Budget-Envelope. **Ein Neustart nach Kill ist ein neuer Run** mit `parent_run_id`. Das hält Buchhaltung und Post-Mortems sauber pro Versuch.
- **Attempt-Zähler im Run:** No-Go-Rücksprünge (anderes Produkt, anderer Markt) passieren innerhalb eines Runs, begrenzt durch `max_product_attempts` und `max_market_attempts`.
- **StoreSlot:** ein Store aus dem Pool. Ein Run least genau einen Slot ab `STORE_ALLOCATING` bis `RELEASED`.

### 3.2 Zustände

| Zustand | Bedeutung | Wer handelt |
|---|---|---|
| `CREATED` | Run angelegt, Budget-Envelope reserviert | Orchestrator |
| `SCOUTING` | Agent 1 erzeugt Markt-Shortlist | Agent 1 |
| `MARKET_SELECTED` | Markt gewählt (bester ungetesteter Kandidat) | Orchestrator (+ optional HITL) |
| `SOURCING` | Agent 2 erzeugt Lieferanten-Matrix | Agent 2 |
| `EVALUATING_ECONOMICS` | Agent 3 rechnet, Gate | Agent 3 |
| `AWAITING_SAMPLE` | optional: Musterbestellung läuft/Qualität prüfen | HITL |
| `AWAITING_APPROVAL_STORE` | HITL-Gate vor Store-Bau/Launch | HITL |
| `STORE_ALLOCATING` | freien StoreSlot leasen | Orchestrator |
| `BUILDING_STORE` | Agent 4 konfiguriert Store | Agent 4 |
| `VERIFYING_STORE` | Checkliste: Checkout-Test, Tracking, Rechtstexte, Versandzonen | Agent 4 / Playwright |
| `AWAITING_APPROVAL_ADS` | HITL-Gate vor erstem Ad-Spend (inkl. Creative-Freigabe) | HITL |
| `LAUNCHING_ADS` | Agent 5 legt Kampagnen an (pausiert), dann Aktivierung | Agent 5 |
| `LEARNING` | Grace Period, nur harte Stop-Loss-Regeln aktiv | Agent 6 |
| `MONITORING` | volle Regelbewertung gegen Planwerte | Agent 6 |
| `KILL_REQUESTED` | Kill-Regel gefeuert, Ads **sofort** pausiert | Agent 6 |
| `AWAITING_APPROVAL_KILL` | optional: HITL vor Archivierung/Neustart (nicht vor dem Pausieren) | HITL |
| `TEARING_DOWN` | Produkt archivieren, Kampagnen archivieren, Slot zurücksetzen | Agent 6 |
| `POST_MORTEM` | Kennzahlen einfrieren, Ursachenanalyse speichern | Agent 6 |
| `KILLED` | terminal; löst neuen Run aus, falls Portfolio-Budget/Policy es erlaubt | Orchestrator |
| `WINNER` | Zielwerte über Bewertungsfenster erreicht; Kampagnen laufen im Erhaltungsbudget weiter, Übergabe an Mensch (Skalierung ist außerhalb des Scopes) | HITL |
| `ABANDONED` | terminal; Markt-/Produktversuche erschöpft, kein Ad-Spend erfolgt | Orchestrator |
| `BLOCKED` | technischer Fehler nach Retries, oder externe Sperre (Ad-Account, Payment) | Mensch |
| `HALTED` | globaler Not-Aus aktiv; Run eingefroren, Ads pausiert | Mensch |

### 3.3 Übergänge

```mermaid
stateDiagram-v2
    [*] --> CREATED
    CREATED --> SCOUTING
    SCOUTING --> MARKET_SELECTED: shortlist_ok
    SCOUTING --> ABANDONED: no_viable_market
    MARKET_SELECTED --> SOURCING
    SOURCING --> EVALUATING_ECONOMICS: matrix_ok
    SOURCING --> SCOUTING: no_supplier (market_attempts < max)
    EVALUATING_ECONOMICS --> AWAITING_SAMPLE: go & sample_required
    EVALUATING_ECONOMICS --> AWAITING_APPROVAL_STORE: go
    EVALUATING_ECONOMICS --> SOURCING: no_go [product-level reason]
    EVALUATING_ECONOMICS --> SCOUTING: no_go [market-level reason]
    EVALUATING_ECONOMICS --> ABANDONED: attempts exhausted
    AWAITING_SAMPLE --> AWAITING_APPROVAL_STORE: sample_passed
    AWAITING_SAMPLE --> SOURCING: sample_failed
    AWAITING_APPROVAL_STORE --> STORE_ALLOCATING: approved / gate disabled
    AWAITING_APPROVAL_STORE --> SOURCING: rejected
    STORE_ALLOCATING --> BUILDING_STORE: slot_leased
    BUILDING_STORE --> VERIFYING_STORE
    VERIFYING_STORE --> AWAITING_APPROVAL_ADS: checklist_green
    VERIFYING_STORE --> BUILDING_STORE: checklist_red (retries < max)
    AWAITING_APPROVAL_ADS --> LAUNCHING_ADS: approved / gate disabled
    AWAITING_APPROVAL_ADS --> TEARING_DOWN: rejected
    LAUNCHING_ADS --> LEARNING: campaigns_active
    LEARNING --> MONITORING: grace_period_over
    LEARNING --> KILL_REQUESTED: hard_stop_loss
    MONITORING --> KILL_REQUESTED: kill_rule_fired
    MONITORING --> WINNER: targets_met
    KILL_REQUESTED --> AWAITING_APPROVAL_KILL: gate enabled
    KILL_REQUESTED --> TEARING_DOWN: gate disabled
    AWAITING_APPROVAL_KILL --> TEARING_DOWN: approved
    AWAITING_APPROVAL_KILL --> MONITORING: overridden (only if no hard limit breached)
    TEARING_DOWN --> POST_MORTEM
    POST_MORTEM --> KILLED
    KILLED --> [*]
    ABANDONED --> [*]
    WINNER --> [*]
```

Zusätzlich gilt aus **jedem** nicht-terminalen Zustand:

- `step_failed` (Retries erschöpft) -> `BLOCKED`
- `external_suspension` (Ad-Account gesperrt, Payment-Hold) -> Ads pausieren -> `BLOCKED`
- `global_halt` -> Ads pausieren -> `HALTED`
- `BLOCKED`/`HALTED` -> zurück in den gespeicherten `resume_state` nur per menschlicher Aktion.

### 3.4 Kill-Switch-Semantik (wichtig, abweichend vom Briefing)

Du willst einen HITL-Checkpoint "vor dem Kill-Switch". Das ist für den Geldschutz falsch, wenn es das Pausieren betrifft: Wenn ein Stop-Loss greift und der Mensch schläft, läuft Spend weiter. Deshalb:

1. **Pausieren der Kampagnen ist nie HITL-gated.** Es passiert synchron beim Eintritt in `KILL_REQUESTED`, `BLOCKED` oder `HALTED`.
2. Das optionale HITL-Gate `AWAITING_APPROVAL_KILL` betrifft nur Archivierung, Post-Mortem-Abschluss und Neustart. Ein Mensch kann einen weichen Kill (Performance-Regel) überstimmen und zurück nach `MONITORING`, aber **nie**, wenn ein hartes Limit (Budget erschöpft, Max-Verlust) gerissen ist.
3. Pausieren ist idempotent und wird verifiziert (Status nach dem Call zurücklesen). Schlägt das Pausieren fehl, Retry mit Backoff und sofortige Eskalation (Alert). Zweite Verteidigungslinie: Spending Limits auf Ad-Account-Ebene (siehe 3.7).

### 3.5 No-Go-Rücksprünge

Agent 3 liefert maschinenlesbare Gründe; `backjump.py` mappt sie deterministisch:

| No-Go-Grund | Rücksprung |
|---|---|
| `MARGIN_BELOW_MIN`, `SHIPPING_TOO_SLOW`, `SHIPPING_TOO_EXPENSIVE`, `MOQ_CASH_TOO_HIGH`, `SUPPLIER_UNRELIABLE` | `SOURCING` (anderer Lieferant/anderes Produkt im selben Markt) |
| `BE_ROAS_ABOVE_MAX` bei allen Produkten des Markts, `CAC_PRIOR_TOO_HIGH_FOR_PRICE_BAND`, `REGULATORY_BLOCK`, `MARKET_SATURATED` | `SCOUTING` (anderer Markt) |
| Versuchszähler erschöpft | `ABANDONED` |

Agent 1 schließt Märkte aus der History-DB aus: gleicher Markt (normalisierter `market_key`: Kategorie + Geo + Zielgruppe) mit Kill innerhalb von `market_cooldown_days` oder mit ≥ N Kills gesamt. Ein Override ist nur per HITL möglich und wird geloggt.

### 3.6 Kern-Datenmodelle (vereinfacht)

Geldbeträge immer als `Decimal` + ISO-Währung (`Money`), nie Float.

```
portfolios
  id, name, currency, total_budget, daily_ad_cap, daily_llm_cap,
  max_parallel_runs, status, config_snapshot (jsonb)

runs
  id, portfolio_id, parent_run_id, state, resume_state, version (optimistic lock),
  market_attempts, product_attempts, budget_envelope (Money),
  store_slot_id, created_at, updated_at, terminal_reason

state_transitions                      (append-only)
  id, run_id, from_state, to_state, event, actor (system|agent:<n>|user:<id>),
  reason_code, payload (jsonb), created_at

market_candidates
  id, run_id, market_key, geo, category, audience, raw_metrics (jsonb mit source+ts je Wert),
  score, score_breakdown (jsonb), entry_barriers (jsonb), unverified_claims (jsonb),
  selected (bool), excluded_reason

product_candidates
  id, run_id, market_candidate_id, title, category, hard_filter_results (jsonb)

supplier_offers
  id, product_candidate_id, supplier, supplier_sku, unit_cost, moq, shipping_cost,
  shipping_days_p50, shipping_days_p90, warehouse_country, rating, review_count,
  return_policy (jsonb), gpsr_responsible_person (bool/unknown), raw (jsonb), fetched_at

economics_assessments
  id, run_id, supplier_offer_id, inputs (jsonb, vollständig), target_price_gross,
  contribution_margin, be_roas, be_cpa, cash_need, sensitivity (jsonb),
  decision (GO|NO_GO), reason_codes[], thresholds_snapshot (jsonb)

store_slots
  id, shopify_shop_domain, public_domain, market (geo/lang/currency), status
  (FREE|LEASED|RESETTING|DISABLED), leased_by_run_id, capabilities (jsonb)

store_deployments
  id, run_id, store_slot_id, shopify_product_gid, page_gids (jsonb),
  checklist (jsonb: item -> status, evidence), preview_url, live_url

campaigns
  id, run_id, platform, external_account_id, external_campaign_id, status,
  daily_budget, lifetime_budget, structure (jsonb), creatives (jsonb), launched_at, paused_at

performance_snapshots                  (Zeitreihe)
  id, run_id, ts, window, spend, revenue_gross, revenue_net, orders, refunds,
  payment_fees, cogs_actual, sessions, conversion_rate, cpa, mer, roas_platform,
  net_profit, data_completeness (jsonb)

post_mortems
  id, run_id, outcome, primary_cause_code, numbers (jsonb), plan_vs_actual (jsonb),
  narrative (LLM, markiert), lessons (jsonb, maschinenlesbar für Agent 1)

approvals
  id, run_id, gate, requested_at, decided_at, decided_by, decision, comment, context_snapshot

ledger_entries                         (Budget-Buchhaltung)
  id, portfolio_id, run_id, kind (AD_SPEND|LLM|SAMPLE|DATA_API|STORE_FIXED),
  type (RESERVE|SETTLE|RELEASE), amount, idempotency_key, external_ref, created_at

side_effects                           (Outbox für externe Aktionen)
  id, run_id, adapter, action, idempotency_key (unique), request (jsonb),
  status (PENDING|DONE|FAILED), response (jsonb), attempts

audit_events                           (Observability, append-only)
  id, ts, run_id, correlation_id, category (DECISION|API_CALL|COST|TRANSITION|GUARDRAIL),
  agent, payload (jsonb)

system_flags
  key (z. B. global_halt), value, set_by, set_at
```

### 3.7 Finanzielle Guardrails (deterministisch)

- **Reservieren vor Ausgeben:** Jede Aktion mit Kostenfolge (Kampagnenbudget setzen/erhöhen, LLM-Call, Musterbestellung, bezahlter Daten-API-Call) bucht zuerst eine `RESERVE` im Ledger, in derselben Transaktion wie die Limitprüfung (Run-Envelope, Portfolio-Tageslimit, Portfolio-Gesamtbudget). Schlägt die Prüfung fehl, wird die Aktion nicht ausgeführt.
- **Plattform-Overspend einkalkulieren:** Meta kann laut eigener Dokumentation an einzelnen Tagen deutlich über dem Tagesbudget ausgeben (genannt werden bis zu 75 %, gedeckelt auf Wochensicht). Die Reservierung rechnet daher mit Worst Case `daily_budget x overspend_factor` (konfigurierbar, Default 1.75). Bevorzugt werden Lifetime-Budgets mit Enddatum.
- **Zweite Verteidigungslinie auf Plattformseite:** Account Spending Limit / Spend Cap pro Ad-Account, gesetzt auf das Portfolio-Restbudget. Greift auch, wenn unser Worker abstürzt.
- **Reconciliation-Job (stündlich):** Tatsächlicher Spend pro Kampagne aus der Plattform-API gegen Ledger. Abweichung > Toleranz -> Kampagne pausieren + Alert.
- **LLM-Limits:** pro Call (`max_tokens`), pro Run, pro Tag. Überschreitung -> Agent-Step schlägt fehl -> `BLOCKED`, kein stilles Weiterlaufen.
- **Concurrency:** `max_parallel_runs` per Advisory Lock und Zählung aktiver Runs in einer Transaktion.
- **Unveränderlichkeit:** Limits kommen aus Konfiguration + Env, werden beim Run-Start als `config_snapshot` eingefroren. Kein Agent-Output-Schema enthält Felder, die Limits, Budgets oder Schwellenwerte setzen. Agent 5 darf Budgets nur *vorschlagen*; der Code clampt auf das Erlaubte.
- **Globaler Not-Aus:** `cli halt` / `POST /halt` setzt `global_halt`, pausiert alle aktiven Kampagnen und blockiert jede neue Side-Effect-Ausführung (Check im Outbox-Executor).

### 3.8 Agent 3: Rechenmodell (Kern)

Alle Werte pro Bestellung, Zielmarkt-Währung. `r` = erwartete Retourenquote, `cb` = Chargeback-Quote.

```
P_brutto                                   Zielverkaufspreis inkl. USt
P_netto     = P_brutto / (1 + USt-Satz)
Kosten_var  = COGS + Versand + Verpackung + Zoll/Einfuhrabgaben
            + Payment-Fee (P_brutto x pct + fix)
            + Shopify-Transaktionsgebühr (falls kein Shopify Payments)
            + r x (Rückversand + Wertverlust der Ware + Erstattung Hinversand falls zutreffend)
            + cb x (P_brutto + Chargeback-Gebühr)
DB_vor_Ads  = P_netto - Kosten_var
BE_CPA      = DB_vor_Ads
BE_ROAS     = P_netto / DB_vor_Ads          (ROAS konsistent auf Nettoumsatz definiert)
DB_nach_Ads = DB_vor_Ads - CAC_konservativ
Cash_Bedarf = Testbudget + Musterkosten + Vorfinanzierung Ware bis Payout + Fixkosten Slot
```

Gate (alle Schwellen aus Konfiguration):

- `DB_vor_Ads / P_netto >= min_contribution_margin`
- `BE_ROAS <= max_be_roas`
- `DB_nach_Ads > 0` mit `CAC_konservativ` aus Kategorie-Priors (Konfiguration, später aus eigener History gelernt)
- **Sensitivität:** Im Stressfall (CAC +30 %, Retouren +5 Pp., Versand +20 %, Werte konfigurierbar) darf `DB_nach_Ads` nicht unter `-max_loss_per_order` fallen
- `Cash_Bedarf <= max_cash_per_run`
- Lieferzeit P90 `<= max_shipping_days` (bezieht sich zugleich auf Ad-Account-Risiko)

### 3.9 Agent 6: Default-Regeln (konfigurierbar)

Primärmetrik ist **MER** (Shopify-Nettoumsatz / tatsächlicher Ad-Spend aller Kanäle), weil plattform-attributierte Conversions verzögert und unzuverlässig sind. Plattform-ROAS wird nur ergänzend gezeigt.

- **Grace Period:** endet, wenn `t >= 72 h` **und** `spend >= 1.0 x BE_CPA`, oder spätestens nach `max_learning_days`.
- **Harte Stop-Loss-Regeln (auch in der Lernphase):** Testbudget zu ≥ 100 % verbraucht; `spend >= k_zero x BE_CPA` mit null Bestellungen (Default `k_zero = 2.5`); realisierter Verlust > `max_loss_per_run`.
- **Weiche Regeln (nach der Lernphase):** rollierende 3-Tage-MER < `BE_ROAS x 0.8` an 2 aufeinanderfolgenden Bewertungen; CPA > `1.5 x BE_CPA` über 3 Tage; Retouren-/Chargeback-Quote > Plan + Toleranz.
- **Winner:** MER ≥ `BE_ROAS x 1.2` über `min_winner_window` mit ≥ `min_orders` Bestellungen.
- Jede Bewertung schreibt einen `performance_snapshot` inkl. `data_completeness`. Bei unvollständigen Daten (API-Ausfall) wird keine weiche Kill-Entscheidung getroffen, harte Budgetregeln greifen aber immer.

### 3.10 Robustheit

- **Optimistic Locking** auf `runs.version`: Zwei Worker können nicht gleichzeitig denselben Übergang ausführen.
- **Outbox + Idempotency Keys** für jede externe Aktion: Ein Retry legt keine zweite Kampagne an.
- **Step-Retries** mit exponentiellem Backoff pro Agent konfigurierbar, danach `BLOCKED`.
- **Kompensation** beim Teardown: Jede in `side_effects` erfolgreich ausgeführte Erstellung hat eine definierte Gegenaktion (pausieren/archivieren).

---

## 4. API-Realitätscheck

Legende: ✅ sauber per API, ⚠️ per API mit relevanten Hürden, ❌ nicht sinnvoll automatisierbar. Angaben zum Stand der Plattformen ändern sich häufig; markierte Punkte ("prüfen") verifiziere ich beim Implementieren des jeweiligen Adapters gegen die aktuelle Doku.

### Agent 1: Market & Trend Scout

| Datenquelle | Status | Realität | Lösung |
|---|---|---|---|
| Google Trends | ⚠️ | Offizielle Trends API seit 2025 nur als Alpha mit begrenztem Zugang (prüfen). Inoffizielle Libraries (pytrends) brechen regelmäßig und werden gedrosselt. | Bezahlter Anbieter (z. B. DataForSEO, SerpApi) hinter `TrendSource`-Port, oder Zugang zur offiziellen API beantragen. |
| Suchvolumen | ⚠️ | Google Ads API (Keyword Planner) braucht Developer Token mit genehmigtem Zugang; Accounts ohne nennenswerten Spend bekommen teils nur grobe Werte (prüfen). | Gleicher Drittanbieter wie oben; Google Ads API ab M7, wenn der Account ohnehin existiert. |
| Amazon-Nachfrage | ⚠️ | Keine offizielle Bestseller-API für Nicht-Verkäufer; Scraping ist ToS-widrig. | Keepa API (kostenpflichtig, legitim) für BSR-Historie und Preisentwicklung. |
| Wettbewerb / Sättigung | ⚠️ | Meta Ad Library API liefert für alle Werbeanzeigen nur Daten zu in der EU ausgespielten Ads (DSA), außerhalb nur politische Anzeigen. TikTok Creative Center hat keine offizielle API. | Ad Library für EU-Märkte nutzen (Anzahl aktiver Advertiser pro Keyword als Sättigungsproxy). TikTok im MVP weglassen, kein Scraping. |
| Regulierung / Einstiegshürden | ❌ | Keine API für "braucht dieses Produkt CE, CPNP, EN 71, ElektroG, BattG, GPSR-Verantwortlichen?". | Kuratierte Regel-DB (Kategorie-Blacklist + Pflichtenkatalog) als deterministischer Hard-Filter; LLM klassifiziert nur das Produkt in Kategorien; Grenzfälle -> HITL. Konservativ: Batterien, Elektronik, Kosmetik, Nahrungsergänzung, Kinderprodukte, Medizinprodukte im MVP komplett ausschließen. |
| Qualitative Recherche | ✅ | Claude `web_search` mit Quellen. | Nur ergänzend, Zahlen daraus `unverified`. |

**Fazit Agent 1:** Machbar, wenn man den Anspruch von "globale Trendanalyse" auf "strukturierte Kandidaten-Pipeline aus 3 bis 4 bezahlten Datenquellen + transparentes Scoring" reduziert. Das ist auch fachlich die belastbarere Variante.

### Agent 2: Product & Supplier Sourcing

| Quelle | Status | Realität | Lösung |
|---|---|---|---|
| CJdropshipping | ✅ | Offene API für Produktsuche, Preise, Frachtkalkulation, Bestellungen; teils EU-/US-Lager. | Erster Live-Lieferantenadapter. |
| AliExpress | ⚠️ | Dropshipping-APIs über das Open Platform-Programm, App-Genehmigung nötig (prüfen). | Zweiter Adapter, sobald Zugang genehmigt. |
| Alibaba / Direktfabriken | ❌ | Kein realistischer API-Weg für Angebotsanfragen/Verhandlung. | Außerhalb des Scopes; ggf. später HITL-Workflow. |
| Produktqualität | ❌ | Bewertungen per API sind ein schwacher Proxy; echte Qualität nur per Muster. | Optionaler Zustand `AWAITING_SAMPLE` (HITL), Kosten über Ledger. Für Live-Betrieb in DE dringend empfohlen. |
| Retourenbedingungen, Zuverlässigkeit | ⚠️ | Meist unstrukturierter Text, oft gar nicht angegeben. | LLM extrahiert in Schema; fehlende Angaben werden im Scoring als Worst Case angesetzt, nicht als neutral. |
| GPSR / CE-Nachweise | ⚠️ | Beim Lieferanten selten sauber abrufbar. | Hard-Filter: EU-Markt ohne nachweisbaren EU-Verantwortlichen -> raus. |

### Agent 3: Unit Economics

✅ Reine Berechnung, keine API-Hürde. Risiko liegt in der Eingabequalität: USt-Sätze und Zollregeln als versionierte Datentabelle (`adapters/tax`), Gebühren pro Shopify-Plan und Payment-Provider in Konfiguration. Für EU-Importe unter 150 EUR IOSS berücksichtigen, für Fernabsatz OSS. CAC-Priors sind anfangs Schätzungen pro Kategorie und werden nach jedem Run aus der History nachkalibriert.

### Agent 4: Shopify Store Builder

| Aufgabe | Status | Realität | Lösung |
|---|---|---|---|
| Store anlegen | ❌ | Keine API zum Anlegen produktiver Stores. Billing, Plan, Payment-KYC sind manuell. | **Store-Pool**, einmalig manuell vorbereitet (Runbook in M4). |
| API-Zugang | ⚠️ | Admin API läuft über eine App mit Access Token pro Store. Shopify hat die Erstellung von Custom Apps im Admin auf das Dev Dashboard umgestellt (aktuellen Stand prüfen). Neue Integrationen müssen GraphQL nutzen, REST ist Legacy. | Eine eigene App, in jedem Pool-Store installiert; Token im Secret-Store. Nur GraphQL Admin API. |
| Produkt, Varianten, Preise, Medien | ✅ | `productSet` & Co. | Standard. |
| Seiten, Menüs, Rechtstexte-Seiten | ✅ | Pages, Menus, Shop-Policies per GraphQL (Abdeckung einzelner Policy-Typen prüfen). | Standard. |
| Theme-Konfiguration | ⚠️ | Theme-Dateien per GraphQL schreibbar; für öffentliche Apps teils genehmigungspflichtig, für eigene Apps unkritisch (prüfen). | Ein festes, getestetes Basis-Theme pro Slot; Agent 4 ändert nur Sections/Settings-JSON, kein freies Liquid. |
| Versandzonen, Märkte | ✅ | Delivery Profiles, Markets per GraphQL. | Standard, Werte aus Agent-2/3-Daten. |
| Payment aktivieren | ❌ | Shopify Payments erfordert KYC; neue Stores können Auszahlungsverzögerungen/Reserven bekommen. | Einmalig pro Slot manuell, alle Slots unter derselben Firma. Cash-Bedarf in Agent 3 berücksichtigt Payout-Verzögerung. |
| Rechtstexte (Impressum, AGB, Datenschutz, Widerruf) | ⚠️ | Technisch per API setzbar. Rechtlich: LLM-generierte Rechtstexte sind in DE ein Abmahnrisiko. Impressum muss die echte juristische Person nennen (§ 5 DDG). | Rechtstexte von einem Rechtstexte-Dienstleister (einige bieten Shopify-Schnittstellen, prüfen) oder anwaltlich geprüfte Vorlagen pro Markt; Agent 4 setzt nur Variablen ein. HITL-Gate vor Live-Schaltung in DE verpflichtend. |
| Tracking | ⚠️ | Die Meta-Integration (Facebook & Instagram-Kanal) lässt sich nicht per API installieren. | Einmalig pro Slot manuell **oder** eigene Web-Pixel-Extension + serverseitige Conversions API aus Shopify-Order-Webhooks. Empfehlung: CAPI serverseitig als Wahrheit, gefüttert aus `orders/paid`. |
| Checkout-Test | ⚠️ | Checkout ist per API nicht vollständig abschließbar. Bot-Schutz kann Captchas zeigen. | Playwright gegen Store im Testmodus (Bogus Gateway auf Dev-Stores, Testmodus bei Shopify Payments). Bei Captcha: Checklisten-Punkt "manuell bestätigen" -> HITL, **kein Captcha-Umgehen**. |
| Domain | ⚠️ | Domainkauf per Registrar-API möglich, Shopify-Verbindung teils manuell. | Domain ist Teil des Slots, einmalig eingerichtet. |
| Store "deaktivieren" | ⚠️ | Abo pausieren nicht sinnvoll per API. | Teardown = Produkte auf `ARCHIVED`, Kampagnen archiviert, Seiten zurückgesetzt, Slot `RESETTING` -> `FREE`. |

### Agent 5: Marketing & Ad Operations

| Kanal | Status | Realität | Lösung |
|---|---|---|---|
| Meta Marketing API | ⚠️ | Kampagnen, Ad Sets, Ads, Budgets, Insights voll per API. Voraussetzungen: verifizierter Business Manager, App mit `ads_management`, System-User-Token; für erweiterten Zugriff App Review. Anzeigen durchlaufen asynchrone Prüfung, Ablehnungen kommen. Größtes Risiko: Account-Einschränkungen bei neuen Accounts, Produktwechseln, langen Lieferzeiten, schlechtem Kundenfeedback. | Erster Kanal. Kampagnen immer pausiert anlegen, prüfen, dann aktivieren. Spend Cap auf Account-Ebene. Ablehnung -> Status im Run, Retry nur mit geändertem Creative, max. N. Sperre -> `BLOCKED`, Mensch. |
| Creatives | ❌ (für Qualität) | Supplier-Bilder sind oft urheberrechtlich problematisch und identisch zu Konkurrenten. KI-generierte Produktbilder, die das Produkt falsch darstellen, sind irreführend (Policy + Wettbewerbsrecht). | Agent 5 erstellt Creative-Briefings und Ad-Copy; Bild/Video-Assets aus lizenzierten Quellen (eigene Produktfotos aus Mustern, UGC-Creator, Lieferanten mit Nutzungsrecht). Creative-Freigabe ist Teil des HITL-Gates vor Ad-Spend. |
| TikTok Marketing API | ⚠️ | Entwickler-App-Freigabe nötig, Sandbox vorhanden (prüfen). Ähnliche Policy-Risiken. | Ab M7. |
| Google Ads / Shopping | ⚠️ | Developer Token muss für Produktionszugang beantragt werden; Merchant Center (Merchant API) mit Produktfreigabe; neue Shops werden häufig wegen "Falschdarstellung" gesperrt, wenn Angaben zu Versand/Retouren/Impressum dünn sind. Google-Ads-Testkonten für Sandbox vorhanden. | Ab M7, erst wenn ein Slot eine saubere Historie hat. |
| Pinterest API | ⚠️ | Ads per API v5, Zugang muss beantragt werden. | Optional, niedrige Priorität. |
| Kanalwahl | ✅ | Kein API-Problem. | Regelbasiert (`channel_selector.py`: Geo, Alter, Kategorie, Preis, Creative-Typ -> erlaubte Kanäle mit Gewichten), LLM begründet nur. Im MVP faktisch nur Meta. |

### Agent 6: Performance Monitor

| Daten | Status | Realität | Lösung |
|---|---|---|---|
| Bestellungen, Refunds | ✅ | Shopify Webhooks (`orders/paid`, `refunds/create`) + GraphQL zum Nachladen. | Webhooks als Trigger, periodischer Abgleich als Absicherung. |
| Payment-Fees, Payouts | ⚠️ | Über Shopify Payments Balance Transactions abrufbar, bei anderen Providern nicht einheitlich. | Ist-Werte wo verfügbar, sonst Planwerte aus Agent 3, als solche markiert. |
| Ad-Spend | ✅ | Spend-Daten kommen zeitnah. | Stündlich. |
| Ad-Conversions | ⚠️ | Verzögert, ändern sich über Tage (Attributionsfenster). | Deshalb MER aus Shopify-Umsatz als Primärmetrik. |
| Retouren | ⚠️ | Kommen mit Wochen Verzögerung. | Bis zum Eintreffen erwartete Quote aus Agent 3 ansetzen; Post-Mortem später aktualisierbar. |
| Pausieren / Archivieren | ✅ | Kampagnenstatus und Produktstatus per API zuverlässig. | Mit Verifikation durch Zurücklesen. |

### Querschnitt: Payment, Recht, Geschäftsgrundlage

- **Juristische Person:** Ohne angemeldetes Gewerbe/Firma geht nichts live (Impressum, Shopify Payments, Ad-Accounts, USt). Alle Slots laufen unter dieser einen Entität.
- **Verpackung / Elektro / Batterien (DE):** LUCID-Registrierung (VerpackG) kann auch Online-Händler treffen, die Ware aus dem Ausland an Endkunden versenden; ElektroG/BattG im MVP durch Kategorie-Ausschluss umgehen. Konkrete Pflichten mit Steuerberater/Anwalt klären, das ist keine Rechtsberatung.
- **Kundenservice:** Jeder Live-Store erzeugt Kundenanfragen, Lieferverzögerungen, Widerrufe. Das ist im Briefing nicht abgedeckt, beeinflusst aber direkt das Ad-Account-Feedback. Mindestens: Support-Postfach pro Slot und ein Mensch, der es liest. Automatisierung später.
- **Fulfillment:** Bestellweiterleitung an den Lieferanten ist per CJ-API automatisierbar, fehlt aber in der Agentenliste. Ich nehme sie als Teil von Agent 6 bzw. als eigenen Worker in M6 auf.

---

## 5. Umsetzungsplan in Meilensteinen

Jeder Meilenstein endet mit grünen Tests in CI und einem Demo-Kommando. Kein Live-Geld vor M5, und dort nur mit Mikrobudget und allen HITL-Gates aktiv.

### M0: Fundament (klein)
- Eigenes Repository (Empfehlung) oder Unterordner, `pyproject.toml`, `uv`, Ruff, Mypy (strict für `domain`, `guardrails`, `orchestrator`), Import-Linter, Docker Compose mit Postgres, CI.
- **Done:** `make test` und `make up` laufen leer grün.

### M1: End-to-End-Skelett im Sandbox-Modus
- `domain`: alle Enums, States, I/O-Schemas der 6 Agenten (vollständig, auch wenn Agenten noch Stubs sind).
- `persistence`: Schema aus 3.6, Alembic-Migration, Repositories, Outbox.
- `orchestrator`: Transition-Tabelle, Engine mit optimistic locking, Backjump-Mapping, HITL-Gates (konfigurierbar pro Umgebung), `BLOCKED`/`HALTED`.
- `guardrails`: Ledger mit Reserve/Settle/Release, Limits, Concurrency, globaler Halt.
- `agents`: alle 6 als Stubs mit `LLM_MODE=stub`, die schema-valide Outputs aus Fixtures erzeugen; Agent 3 bereits mit echter Formel (ist billig und zentral).
- `adapters`: Ports + `fake`-Implementierungen für Shopify, Meta, Supplier, Trends; Simulator mit Szenarien `winner`, `loser`, `zero_sales`, `overspend`, `account_suspended`.
- `workers`: `step_run`, `monitor_tick`, `reconcile_spend` (Procrastinate), simulierte Uhr für Tests.
- `cli`: `run start`, `run status`, `approve`, `reject`, `halt`, `kill-all`.
- Observability: structlog JSON + `audit_events`.
- **Done (Akzeptanztests):**
  1. Szenario `loser`: Run läuft von `CREATED` bis `KILLED`, Kampagnen sind vor dem Teardown pausiert, Post-Mortem gespeichert, Folge-Run mit `parent_run_id` gestartet, gescheiterter Markt wird vom Folge-Run ausgeschlossen.
  2. Szenario `winner`: Run endet in `WINNER`.
  3. No-Go in Agent 3 springt korrekt zu `SOURCING` bzw. `SCOUTING`, Versuchszähler greifen, Erschöpfung -> `ABANDONED`.
  4. Szenario `overspend`: Reconciliation pausiert Kampagne, Ledger-Limit wird nie überschritten.
  5. Globaler Halt pausiert alle Kampagnen und blockiert neue Side-Effects.
  6. Ein Live-Adapter ist in `MODE=sandbox` nicht instanziierbar (Test).
  7. Mit aktivierten HITL-Gates bleibt der Run an jedem Gate stehen, bis `approve` kommt.

### M2: Deterministischer Kern produktionsreif
- Agent 3 vollständig: Steuer-/Zolltabellen für den Zielmarkt, Gebührenmodelle, Sensitivitätsanalyse, Begründungsobjekt.
- Agent 6: Regelwerk aus 3.9, Datenvollständigkeit, Bewertungsfenster; umfangreiche Szenario-Tests (Property-based Tests für Ledger und Regeln).
- **Done:** Regeln und Kalkulation reviewt, Schwellenwerte mit dir abgestimmt.

### M3: Echte LLM-Agenten und Datenquellen (read-only, kein Spend)
- `llm`-Client: Structured Outputs, Kosten-Guard, Caching, Refusal-Handling, Replay-Aufzeichnung.
- Agent 1 mit 2 bis 3 echten Datenquellen + Regel-DB für Einstiegshürden; Agent 2 mit CJ-API + Hard-Filtern.
- **Done:** 20 Probedurchläufe bis Agent 3 mit realen Daten, Kosten pro Durchlauf gemessen, du bewertest die Shortlists qualitativ. Danach Entscheidung über Modell/Effort pro Agent.

### M4: Shopify gegen Development Store
- Store-Slot-Runbook (manuelle Einrichtung), Shopify-Adapter (GraphQL), Agent 4 mit festem Theme, Rechtstext-Einbindung, Checkliste, Playwright-Checkout-Test, Teardown/Reset.
- **Done:** Build -> Verify -> Teardown -> erneuter Build auf demselben Slot fehlerfrei, 10x hintereinander.

### M5: Meta Ads, erst Sandbox, dann Mikrobudget live
- Meta-Adapter (Kampagnen pausiert anlegen, aktivieren, pausieren, Insights), Spend Cap, Reconciliation gegen echte Insights.
- Live-Freischaltung nur mit `MODE=live`, `LIVE_SPEND_ENABLED`, Adapter-Allowlist, Portfolio-Gesamtbudget klein (z. B. 300 EUR), alle HITL-Gates an.
- **Done:** Eine Kampagne läuft live 48 h, Ledger und Plattform-Spend stimmen innerhalb Toleranz überein, Not-Aus pausiert nachweislich in < 1 Minute.

### M6: Erster vollständiger Live-Zyklus
- Agent 6 auf Live-Daten, Kill-Pfad live, Post-Mortem, Folge-Run. Bestellweiterleitung an Lieferant, Support-Postfach.
- **Done:** Mindestens ein Run vollständig live abgeschlossen (egal ob Kill oder Winner), Post-Mortem nachvollziehbar, keine Guardrail-Verletzung.

### M7: Ausbau
- Weitere Kanäle (TikTok, Google Shopping), parallele Runs, Dashboard, Kalibrierung der CAC-Priors aus History, schrittweiser Abbau von HITL-Gates anhand der Erfolgsbilanz (Gate erst abschalten, wenn die letzten N Entscheidungen ohne menschliche Korrektur durchgingen).

---

## 6. Was ich bewusst nicht baue

- Umgehung von Captchas, Bot-Schutz oder Plattform-Sperren, Multi-Accounting zur Sperrumgehung.
- Scraping von Quellen, deren Nutzungsbedingungen es verbieten.
- Automatisch generierte, ungeprüfte Rechtstexte für den Live-Betrieb.
- Gefälschte Bewertungen, Fake-Countdown-Timer oder ähnliche Dark Patterns im Store-Builder (in der EU zudem wettbewerbsrechtlich angreifbar).

---

## 7. Offene Entscheidungen (brauche ich von dir vor M1)

1. **Zielmarkt für M1 bis M6:** DE/AT (dein Heimatmarkt, aber höchster rechtlicher Aufwand: GPSR, Abmahnrisiko, VerpackG) oder US (rechtlich einfacher, Sales-Tax-Thema, aber Versandzeiten und Payment-Setup aus DE heraus). Meine Empfehlung: den Markt, in dem du bereits eine juristische Person und ein Bankkonto hast. Ohne Firma ist das ein Blocker für M5.
2. **Budgetrahmen:** Testbudget pro Run, Portfolio-Gesamtbudget für die ersten Monate, LLM-Kostenlimit pro Tag.
3. **Repository:** Umzug in eigenes privates Repo (empfohlen) oder vorerst `commerce-agents/` hier.
4. **HITL-Kanal:** CLI genügt für M1. Später Slack oder Web-UI?
5. **Musterbestellung (`AWAITING_SAMPLE`):** standardmäßig an oder aus? Empfehlung: an für Live.
6. **Kill-Gate-Semantik:** Bist du mit 3.4 einverstanden (Pausieren nie gated, nur Teardown/Neustart)?

# Rano: Aufbau der Webseite (Kontext-Prompt)

Du arbeitest an **Rano**, einer statischen Gold-Markt-Webseite. Repo: `ranoooo22/gold-news-aggregator`, gehostet auf GitHub Pages (`ranoooo22.github.io`). Alles auf der Seite ist auf Englisch.

## Grundprinzip
- **Rohdaten statt Interpretation:** keine KI-Analysen, keine Signale, keine Prognosen.
- **KI nur für News-Zusammenfassungen,** mit strengen Faktenregeln: nur, was in den Artikeln steht, Behauptungen werden zugeordnet, Staatsmedien werden markiert.
- **Menschliche Analysten-Kommentare** sind erlaubt, aber klar gekennzeichnet und werden nie von der KI zusammengefasst.

## Architektur
Es gibt keinen Server, kein Framework und keinen Build-Schritt. Die Seite besteht aus zwei Teilen:

1. **Backend (GitHub Actions, Python 3.11):** Der Workflow `.github/workflows/update_news.yml` ("Update Gold News") wird nur per `workflow_dispatch` gestartet: alle 15 Minuten von cron-job.org und bei Bedarf manuell.
   - Er führt `aggregator.py` aus, das am Ende `extras.run_all()` aufruft.
   - Danach committet er die JSON-Dateien `data.json`, `oanda_book.json`, `macro.json`, `taker_volume.json`, `comex_volume.json`, `analysis.json` und `levels.json` (`git pull --rebase -X theirs`, dann Push).
   - Secrets: `GEMINI_API_KEY` und `OANDA_API_KEY`.
2. **Frontend (Browser, Vanilla JS):** `index.html`, `style.css` und 13 Skripte in `js/`.
   - Die Charts nutzen Lightweight Charts 4.1.1 (über unpkg).
   - Die JSON-Dateien liest das Frontend aus dem Repo. Live-Marktdaten holt es direkt im Browser bei OKX, beim TradingView-Scanner, bei der CFTC und bei IMF PortWatch.

## Backend im Detail

### `aggregator.py` (News und OANDA)

**Feeds:**
- CNBC Economy und CNBC Technology.
- Fünf Investing.com-Feeds: News, Forex, Stock Market, Economy, Economic Data. Diese laufen ungefiltert durch.
- Al Jazeera, Middle East Eye, Tehran Times, Mehr News.
- Pressemitteilungen der Federal Reserve (geldpolitischer RSS-Feed, ungefiltert).
- Google-News-Suchen: Gold, Fed & Rates, US Data, Inflation, Central Banks, Oil, Middle East, Times of Israel, Arab News, AI & Tech, Stock Markets. "US Data" und "Inflation" sind auf grosse Medien beschränkt (`MAJOR_OUTLETS`: Reuters, Bloomberg, CNBC, WSJ, FT, AP, MarketWatch, Axios), weil breite Suchen fast nur SEO-Seiten liefern.

**Filter:**
- Alle Feeds ausser Investing.com müssen ein Wort aus der Keyword-Liste (`KEYWORDS`) enthalten.
- SEO- und Prognose-Füllartikel fliegen raus (`FILLER_RE`).
- Aus Google News werden nur Publisher aus einer Whitelist übernommen (`GOOGLE_NEWS_PUBLISHERS`).
- Staatsmedien (`STATE_AFFILIATED`, z. B. Tehran Times, Mehr, TASS, Xinhua) werden markiert.

**Clustering:**
- Embeddings mit fastembed und `all-MiniLM-L6-v2`.
- Ein Artikel kommt in eine Story, wenn die Cosinus-Ähnlichkeit zum Zentrum der Story mindestens 0.62 beträgt.
- Ein Artikel kann nur einer Story beitreten, die in den letzten 12 Stunden aktualisiert wurde. Eine Story hat höchstens 40 Artikel, danach beginnt eine neue.
- Stories werden 48 Stunden nach ihrem letzten Artikel gelöscht.

**Zusammenfassung mit Gemini:**
- Modelle: `gemini-3.5-flash-lite`, Fallback `gemini-3.5-flash`.
- 6 Stories pro Aufruf, höchstens 6 Aufrufe pro Lauf.
- Die Antwort kommt als JSON nach festem Schema: `headline`, `summary`, `key_points`, `topic`, `on_topic`. Eigenes Topic "Inflation" (CPI, PCE, PPI, Löhne, Inflationserwartungen), getrennt von "Economic Data". Beide gelten nur für die Schlüsselvolkswirtschaften: USA, Eurozone mit Deutschland, Frankreich, Italien, Spanien, UK, Japan, China (bei "Economic Data" zusätzlich Haushalte, Schulden, Ausgabengesetze und Shutdowns dieser Länder sowie Ausblicke für die Weltwirtschaft von IWF, OECD, Weltbank). "Middle East" nur für die Kriege und Konflikte der Region, die Öl oder Schifffahrt treffen können (Iran, Israels Konflikte mit Iran, Hisbollah, Syrien und den Huthis, Jemen, Rotes Meer, Hormus, Irak, Golfstaaten, Angriffe auf Tanker und Energieanlagen). Gaza, Westjordanland und der israelisch-palästinensische Konflikt sind off-topic (ausser die Story verknüpft sie mit dem grösseren Krieg, z. B. Huthi-Angriffe auf Schiffe wegen Gaza), israelische Innenpolitik ohne Bezug zu diesen Kriegen landet unter "Other". Inflation, Konjunkturdaten und Haushalte anderer Länder sind off-topic, ausser die Story dreht sich hauptsächlich um Gold, Energie, einen Zinsentscheid, eine Währungskrise, Handelspolitik, Sanktionen oder Krieg.
- Pro Story werden bis zu 2 Artikeltexte mitgeschickt, je 1,500 Zeichen, extrahiert mit trafilatura. Google News und Investing.com blockieren den Abruf und werden übersprungen.
- Regeln für die Zusammenfassung: 2–4 Sätze, nur Fakten, keine Füllwörter, keine Meta-Sätze über den Artikel, nichts erfinden.
- Off-topic-Stories werden auf der Seite standardmässig ausgeblendet.
- Die Versionsfelder `summary_rules` und `relevance_rules` in `data.json` lösen einmalige Neubewertungen aus, wenn die Regeln geändert werden.
- Google News wird bei HTTP 429 oder 503 einmal erneut abgefragt.

**OANDA-Orderbuch:**
- Quelle: Practice-API, XAU_USD orderBook. Gespeichert werden die Buckets im Bereich ±6 % um den Preis, mit dem Anteil Long- und Short-Orders.
- OANDA aktualisiert das Orderbuch alle 20 Minuten. Ziel: `oanda_book.json`.

### `extras.py`
- **`update_macro`:** realer 10Y-Zins (TIPS), 5Y- und 10Y-Breakeven (nominal minus real) und der 5y5y-Forward (gleiche Formel wie FRED T5YIFR) vom US Treasury. Höchstens alle 6 Stunden, 400 Tage Historie, Ziel `macro.json`.
- **`update_taker_volume`:** stündliches Taker-Buy- und Taker-Sell-Volumen des OKX-Kontrakts XAU-USDT-SWAP. 100 Tage werden behalten (OKX selbst liefert nur etwa 60). Ziel `taker_volume.json`.
- **`update_comex`:** stündliche COMEX-Gold-Futures (GC=F) von Yahoo Finance, nur abgeschlossene Stunden. Jede Kerze wird um die Basis (Futures minus OKX-Spot-Index in derselben Stunde) auf Spot verschoben. 100 Tage, Ziel `comex_volume.json`.
- **`update_levels`:** jeder Trade des OKX-Gold-Perps (Preis, Grösse, Aggressor-Seite). Jeder Trade wird um den Abstand Perp minus Spot-Index seiner Minute verschoben (der Perp notiert in USDT, im Schnitt etwa 3.80 $ über Spot, schwankend) und einem $1-Level zugeordnet. Getestet: 99.8 % des Volumens landen danach innerhalb ±0.50 $ der Spot-Kerze. Gespeichert pro Minute (mit der Index-Kerze, 36 Stunden) und pro Stunde (8 Tage), Ziel `levels.json`. Erster Lauf 3 Stunden Historie, danach etwa 15 bis 30 Abfragen pro Lauf.
- **`update_analysis`:** Analysen von ING Think, FXEmpire und Investing.com (RSS), die Kitco-Seiten Opinion und News (gecrawlt, robots.txt erlaubt es) und Google-News-Suchen für FXStreet, StoneX, Saxo und den WGC. 7 Tage, Teaser 320 Zeichen, keine KI-Zusammenfassung. Ziel `analysis.json`.

## Frontend im Detail

**Kopfzeile:** Goldmünze, Name "Rano", Spotpreis (OKX-Index XAU-USD, alle 2 Sekunden) und die rollende 24h-Veränderung. Dazu die Tabs Market, Macro und News. Auf dem Handy sitzen die Tabs unten.

### Market-Tab
- **Chart:**
  - "Live chart": OKX-Indexkerzen in 1m, 5m, 15m, 1H, 4H und 1D.
  - "Capital.com": TradingView-Widget mit `CAPITALCOM:GOLD`, heller Modus. Auf dem Widget können keine Layer gezeichnet werden.
- **Layers-Menü** (Presets: Price only, Key levels, Everything):
  - Order-Zonen als Bänder und Preislinien.
  - Volume Profile als Balken am linken Rand.
  - Volumen-Zonen als Linien (POC und Zonen mit viel Volumen).
- **Kleine Charts unter dem Hauptchart:** Buy vs sell pressure (OKX-Flow), Hedge fund positioning (COT), US 10Y real yield, Strait of Hormuz tankers.
- **Settings:** Zonenbreite (Standard $10), Bereich (±$100), COMEX-Zeitraum (5 Tage), Volume-Profile-Fenster (1W, 1M oder 3M) und Quelle (COMEX oder OKX).
- **Order zones** (`zones.js`): je 3 Zonen über und unter dem Spot.
  - OANDA zeigt den Anteil an allen offenen Orders und das Verhältnis Buy zu Sell. Ab 55 % Buy heisst die Zone "Buy orders", ab 55 % Sell "Sell orders".
  - COMEX zeigt den Anteil am Volumen der letzten Tage.
  - Die Wichtigkeit einer Zone ist der Mittelwert der beiden Anteile. Das Badge "OANDA + COMEX" erscheint, wenn beide mindestens das 1.25-Fache des Durchschnitts erreichen.
  - Die beiden Anteile werden nebeneinander gezeigt, nie addiert.
- **Price levels** (`levels.js`): lädt `levels.json` und holt neuere Trades live alle 15 Sekunden.
  - "Right now": der aktuelle Dollar, wie lange der Preis dort schliesst, was dort gehandelt wurde, und wie oft die Kanten berührt wurden.
  - Level-Tests der letzten 24 Stunden: Ein Test beginnt, wenn der Preis im Dollar neben einem ganzen Level ist. "Broke", sobald eine Minute 0.50 $ jenseits schliesst; "Held", sobald der Preis 2 $ zurück schliesst. Gemessen: Dauer, Volumen im Dollar davor (Käufe/Verkäufe), Berührungen innerhalb 0.15 $. Gezeigt: die 12 Tests mit dem meisten Volumen.
  - Busiest levels: die 10 Dollar-Levels mit dem meisten Volumen im gewählten Zeitraum (4h, 24h, 1 Woche), mit Delta und Zeit.
  - Footprint-Layer im Chart: Balken pro $1 am linken Rand (neben dem Volume Profile), grün Käufe, rot Verkäufe.
- **Broker quotes:** OANDA, Forex.com, Pepperstone, ICE (FX_IDC) und TVC über den TradingView-Scanner, alle 5 Sekunden, jeweils mit Abweichung zum Spot.
- **Aggressor flow:** Tabelle für 24h, 7 Tage, 30 Tage und gesamt, dazu ein Chart mit dem Delta pro 4 Stunden und dem kumulierten Delta.

### Macro-Tab
- **Inflation** (`inflation.js`, ganz oben):
  - Veröffentlichte US-Daten über den TradingView-Scanner: CPI und Core CPI (Jahr und Monat), PCE und Core PCE (nur Monat), PPI, Stundenlöhne, je mit Bezugsmonat und Vorwert.
  - Erwartete Inflation: 5Y- und 10Y-Breakeven, 5y5y-Forward (Treasury) und die TradingView-Reihe "US Inflation Expectations".
  - Kalender kommender US-Veröffentlichungen: TradingView-Widget (USA, mittlere und hohe Wichtigkeit).
- **Cross-asset dashboard** (TradingView-Scanner, alle 30 Sekunden, Veränderung über 1D, 1W, 1M, 3M und 1Y):
  - Gold, Silber, Gold/Silber-Ratio
  - Brent, WTI
  - DXY, Fed Funds, US 2Y, US 10Y, 10Y−2Y
  - realer 10Y-Zins
  - S&P 500, Nasdaq 100
- **Shipping chokepoints:** Hormuz, Bab el-Mandeb und Suez aus IMF PortWatch (ArcGIS). Alle Schiffe und Tanker pro Tag, 7-Tage-Schnitt, Vergleich mit dem Vorjahr. Die Daten kommen mit einigen Tagen Verzögerung.
- **Commitments of Traders:** CFTC Public Reporting API, Gold-Code 088691. Fünf Gruppen, die Netto-Position von Managed Money über 52 Wochen und Balken für die Spanne.

### News-Tab
- **Stories:** Headline, Summary, Key Points und Quellen.
- **Bedienung:** Suche, Filter nach Topic, Zeitfenster (3 bis 48 Stunden), Ansicht (News + analysis, News only, Pinned, 2+ sources) und vier Sortierungen.
- **Pins** werden im Browser gespeichert.
- **Kennzeichnung:** Off-topic-Stories lassen sich einblenden. Staatsmedien tragen ein Badge, Analysen erscheinen als violett markierte Karten.
- **Feed-Status** steht am Ende der Seite. Die News laden alle 3 Minuten neu.

### Code-Organisation
- **`util.js`:** Helfer und das Farbschema `THEME` sowie `rgba()` für alle Charts.
- **Feature-Module:** `market.js`, `zones.js`, `volprofile.js`, `flow.js`, `levels.js`, `layers.js`, `panes.js`, `news.js`, `cot.js`, `macro.js`, `inflation.js`, `shipping.js`.
- **Einstellungen im localStorage:** `gt_market_settings`, `gt_news_settings`, `gt_pins_v2`.

### Design
- Warmer Cremeton (`#f6f1e7`) mit fast weissen Karten.
- Sans-Serif-Schrift, Titel in normaler Schreibweise.
- Gedämpftes Gold als einzige Akzentfarbe, dazu gedämpftes Grün und Rot.
- Auf dem Handy öffnen sich die Menüs als Sheet von unten.

## Bekannte Grenzen
- **COMEX:** kein freies Orderbuch und keine freien Buy-/Sell-Daten. Eine Schätzung per Bulk Volume Classification wurde gegen OKX-Taker-Daten getestet und als zu ungenau verworfen. CME-Seiten werden nicht gescrapt, das verbieten die Nutzungsbedingungen.
- **Artikeltexte:** nur für etwa 22 % der Stories abrufbar. Stories, die nur von Investing.com oder Google News kommen, bekommen kürzere Zusammenfassungen.
- **OKX-Index:** kann von den Brokern abweichen. Am Abend des 26.11. (Thanksgiving) lag er etwa 10 $ darüber.
- **PCE im Jahresvergleich** und Konsens-Prognosen fehlen ohne FRED-Key bzw. kostenpflichtige Quellen. Die Reihe "US Inflation Expectations" von TradingView nennt die Umfrage nicht.
- **Price levels** zeigen nur OKX (etwa 1/200 von COMEX), auf ±0.50 $ genau.
- **Browser-Quellen:** Was der Browser selbst abruft, kann je nach Land vom Anbieter blockiert sein.
- **Verzögerte Daten:** Yahoo ist eine inoffizielle Quelle, PortWatch kommt mit Verzögerung, COT erscheint wöchentlich.

## Wie es gebaut wurde
- Entstanden in Claude-Code-Cloud-Sessions, Schritt für Schritt mit dem Besitzer, auf dem Branch `claude/gold-news-aggregator-review-lcjv64`, mit Pull Requests nach `main`.
- Ausgangspunkt war ein bestehender Gold-News-Aggregator. Er wurde geprüft und nach dem Rohdaten-Prinzip umgebaut.
- Danach kamen schrittweise dazu: Order-Zonen, Volume Profile, Flow, COT, Macro, Shipping, Analysen, Layers-Menü und Handy-Layout, ausführlichere Zusammenfassungen und zuletzt das helle Design mit dem Namen Rano.
- Verworfen bzw. wieder entfernt: Polymarket, Earnings und die BVC-Schätzung für COMEX.
- Jede Änderung wurde mit Playwright auf Desktop und iPhone geprüft. Datenfragen wurden mit Python-Skripten gegen die echten APIs getestet.

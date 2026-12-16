"""News pipeline for the gold terminal.

Every run (triggered every 15 min):
  1. Fetch RSS feeds (publisher feeds + Google News searches).
  2. Keep articles that mention gold-relevant topics (keyword filter).
  3. Group articles about the same event into clusters (sentence embeddings).
  4. Have Gemini write a strictly factual summary for new/updated clusters.
  5. Write data.json for the website.
It also saves a snapshot of OANDA's public order book (oanda_book.json),
which OANDA itself only refreshes every 20 minutes.

Market prices and exchange order books are NOT fetched here: the website
loads them live in the browser.
"""
import calendar
import hashlib
import html
import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import quote_plus

import feedparser
import numpy as np
import requests

DATA_FILE = "data.json"
OANDA_FILE = "oanda_book.json"

RETENTION_HOURS = 48        # clusters older than this (since last article) are dropped
JOIN_WINDOW_HOURS = 12      # an article may only join a cluster updated within this window
SIM_THRESHOLD = 0.62        # cosine similarity to a cluster's centroid needed to join it
MAX_CLUSTER_SIZE = 40       # beyond this a story continues in a new cluster
BATCH_SIZE = 6              # clusters per Gemini call
MAX_BATCHES_PER_RUN = 6
GEMINI_TIMEOUT_MS = 90_000  # per request; google-genai has no timeout by default and once hung a run for 5 h
SUMMARY_BUDGET_S = 360      # no new Gemini batch after this many seconds in one run (the rest waits for the next)
RELEVANCE_RULES = 2         # bump when the on_topic rules change: recent off-topic stories get re-judged
SUMMARY_RULES = 5           # bump when the summary rules change: recent stories get rewritten once
# Topics each SUMMARY_RULES bump is about: the next run rewrites only their stories of the last 24 h
# (all bumps since the file's version together). A bump missing here rewrites all on-topic stories
# of the last 12 h.
RESUMMARIZE_TOPICS = {
    3: ("Inflation", "Economic Data"),  # limited to key economies
    4: ("Other", "Economic Data"),      # spending bills and shutdowns back into Economic Data
    5: ("Middle East", "Other Geopolitics"),  # Gaza / Israeli-Palestinian news off-topic, Israeli domestic to Other
}
TEXT_ARTICLES_PER_STORY = 2  # article texts fetched per story being summarised
TEXT_CHARS = 1500            # characters of article text given to Gemini per article
# sites that refuse automated access to article pages (texts can't be fetched)
TEXT_BLOCKED = ("news.google.com", "investing.com")
BROWSER_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                                 "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"}
ARTICLES_PER_PROMPT = 10    # first report + newest 9

GEMINI_MODELS = ["gemini-3.5-flash-lite", "gemini-3.5-flash"]
EMBED_MODEL = "sentence-transformers/all-MiniLM-L6-v2"
HTTP_HEADERS = {"User-Agent": "Mozilla/5.0"}
GOOGLE_NEWS_GAP_S = 1.5        # pause between Google News searches (it rate-limits bursts)
RATE_LIMIT_RETRY_S = 8         # wait before the single retry after an HTTP 429


def google_news(query):
    q = quote_plus(f"{query} when:1d")
    return f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en"


# Broad searches return mostly SEO sites and blogs, which the publisher list then drops (US data:
# 1 of 61 results kept). Limiting such searches to major outlets keeps nearly all results.
MAJOR_OUTLETS = ("(site:reuters.com OR site:bloomberg.com OR site:cnbc.com OR site:wsj.com OR site:ft.com "
                 "OR site:apnews.com OR site:marketwatch.com OR site:axios.com)")


# Publisher feeds, plus Google News searches. Google News brings in Reuters, AP,
# Bloomberg, FT, Kitco etc. and outlets whose own feeds block bots (Times of Israel, Arab News).
FEEDS = {
    "CNBC Economy": "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=20910258",
    "Investing.com": "https://www.investing.com/rss/news_11.rss",
    "Investing.com Forex": "https://www.investing.com/rss/news_1.rss",
    "Investing.com Stock Market": "https://www.investing.com/rss/news_25.rss",
    "Investing.com Economy": "https://www.investing.com/rss/news_14.rss",
    "Investing.com Economic Data": "https://www.investing.com/rss/news_95.rss",
    "CNBC Technology": "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=19854910",
    "Al Jazeera": "https://www.aljazeera.com/xml/rss/all.xml",
    "Middle East Eye": "https://www.middleeasteye.net/rss",
    "Tehran Times": "https://www.tehrantimes.com/rss",
    "Mehr News": "https://en.mehrnews.com/rss",
    "GN Gold": google_news('gold price OR bullion OR "precious metals"'),
    "GN Fed & Rates": google_news('"Federal Reserve" OR FOMC OR Powell OR "Treasury yields"'),
    "GN US Data": google_news('("nonfarm payrolls" OR "jobs report" OR jobless OR GDP OR "retail sales" OR ISM OR PMI '
                              'OR "consumer confidence") ' + MAJOR_OUTLETS),
    "GN Inflation": google_news('(CPI OR inflation OR PCE OR PPI OR "consumer prices" OR "producer prices" '
                                'OR "inflation expectations" OR wages) ' + MAJOR_OUTLETS),
    "Federal Reserve": "https://www.federalreserve.gov/feeds/press_monetary.xml",
    "GN Central Banks": google_news('"central bank" gold OR ECB OR "Bank of Japan" OR PBOC'),
    "GN Oil": google_news('"oil prices" OR OPEC OR Brent crude'),
    "GN Middle East": google_news('Iran OR Israel OR Hormuz OR Houthi OR "Red Sea"'),
    "GN Times of Israel": google_news("site:timesofisrael.com"),
    "GN Arab News": google_news("site:arabnews.com"),
    "GN AI & Tech": google_news('Nvidia OR "AI chips" OR semiconductors OR OpenAI OR "AI spending" OR "data centers"'),
    "GN Stock Markets": google_news('"stock market" OR Nasdaq OR "S&P 500" OR "Wall Street"'),
}

# Google News returns hundreds of publishers, many of them SEO sites, broker promos and
# price-forecast blogs. Only these publishers are accepted from Google News results
# (matched case-insensitively, ignoring a trailing ".com"). Direct feeds above are always accepted.
GOOGLE_NEWS_PUBLISHERS = {
    # wires & business press
    "reuters", "bloomberg", "associated press", "ap news", "financial times", "wsj",
    "the wall street journal", "cnbc", "marketwatch", "barron's", "the economist", "nikkei asia",
    "kitco", "mining", "mining weekly", "world gold council", "oilprice", "s&p global",
    "argus media", "gcaptain", "lloyd's list", "tradewinds news", "investing", "yahoo finance",
    "morningstar", "axios", "politico", "fortune", "business insider", "investor's business daily",
    # tech press
    "techcrunch", "the verge", "the information", "wired", "ars technica", "semafor",
    # general news
    "bbc", "the guardian", "the new york times", "the washington post", "npr", "cnn", "nbc news",
    "cbs news", "abc news", "fox news", "france 24", "dw", "euronews", "south china morning post",
    "the independent", "the telegraph", "time", "newsweek",
    # Middle East
    "the times of israel", "the jerusalem post", "haaretz", "i24news", "arab news", "al jazeera",
    "al-monitor", "middle east eye", "the national", "thenationalnews", "gulf news", "iran international",
    "the arab weekly", "the media line", "anadolu ajansı", "anadolu agency", "daily sabah",
}

# SEO filler and speculation, not news: dropped from every feed.
FILLER_RE = re.compile(
    r"\b(?:price forecast|price prediction|predictions?:|technical analysis|price today|prices today"
    r"|price of (?:gold|oil|silver) today|current price of|should you buy|to buy now|best (?:places|way)s? to buy"
    r"|stocks? to buy|elliott wave|better buy|buy the dip|is it time to (?:buy|sell)|should you sell"
    r"|top \d+ stocks|millionaire|could make you rich|price target|how to trade|analysts? (?:believe|see|expect)\b.*\bcould\b|could (?:rally|soar|surge|double|triple))\b", re.IGNORECASE)

# Outlets editorially controlled by a government. Shown with a label; their claims get attributed.
STATE_AFFILIATED = {
    "tehran times", "mehr news", "mehr news agency", "irna", "tasnim", "tasnim news agency",
    "press tv", "presstv", "fars news", "fars news agency", "irib", "saba", "saba news agency",
    "al masirah", "rt", "tass", "sputnik", "xinhua", "cgtn", "global times", "china daily",
    "anadolu ajansı", "anadolu agency", "daily sabah",
}

KEYWORDS = [
    # gold & metals
    r"gold", r"bullion", r"xau", r"precious metals?", r"silver",
    # rates, dollar, data
    r"fed", r"federal reserve", r"fomc", r"powell", r"interest rates?", r"rate (?:cut|hike)s?",
    r"treasur(?:y|ies)", r"yields?", r"dollar", r"dxy", r"inflation", r"cpi", r"pce", r"ppi",
    r"payrolls?", r"jobs report", r"jobless", r"unemployment", r"gdp", r"recession",
    r"central banks?", r"ecb", r"bank of japan", r"boj", r"pboc", r"bank of england",
    r"tariffs?", r"trade war", r"sanctions?", r"debt ceiling", r"shutdown",
    # energy
    r"oil", r"crude", r"brent", r"wti", r"opec\+?", r"lng", r"natural gas",
    # geopolitics
    r"iran(?:ian)?", r"tehran", r"hormuz", r"irgc", r"israel(?:i)?", r"gaza", r"hezbollah", r"lebanon",
    r"houthis?", r"yemen", r"red sea", r"bab al-mandab", r"saudi", r"missiles?", r"air ?strikes?",
    r"drones?", r"ceasefire", r"truce", r"nuclear", r"ukraine", r"russia", r"taiwan", r"war",
    r"invasion", r"military",
    # currencies, economy & markets
    r"euro", r"yen", r"sterling", r"pound", r"yuan", r"renminbi", r"swiss franc", r"forex", r"currenc(?:y|ies)",
    r"eur/usd", r"usd/jpy", r"gbp/usd", r"usd/chf", r"bitcoin", r"crypto",
    r"econom(?:y|ic|ies)", r"growth", r"consumer", r"sentiment", r"retail sales", r"spending", r"housing",
    r"manufacturing", r"pmi", r"ism", r"wages?", r"jobs?", r"labou?r market", r"budget", r"deficit", r"fiscal",
    r"debt", r"bonds?", r"exports?", r"imports?", r"trade (?:deal|talks|balance|surplus)",
    r"snb", r"rba", r"boc", r"rbnz", r"ipo",
    r"stocks?", r"equities", r"shares", r"dow", r"futures", r"earnings", r"selloff", r"sell-off", r"rally",
    # AI, tech & equity markets
    r"ai", r"artificial intelligence", r"openai", r"nvidia", r"nvda", r"tsmc", r"amd", r"broadcom",
    r"semiconductors?", r"chips?", r"chipmakers?", r"data cent(?:er|re)s?", r"hyperscalers?",
    r"big tech", r"magnificent seven", r"nasdaq", r"s&p 500", r"stock market", r"wall street",
]
KEYWORD_RE = re.compile(r"\b(?:" + "|".join(KEYWORDS) + r")\b", re.IGNORECASE)

# feeds that only carry market news: no keyword filter
UNFILTERED_FEEDS = {"Federal Reserve", "Investing.com", "Investing.com Forex", "Investing.com Stock Market",
                    "Investing.com Economy", "Investing.com Economic Data"}

TOPICS = [
    "Gold & Precious Metals", "Fed & US Rates", "Inflation", "Economic Data", "Central Banks",
    "Oil & Energy", "Middle East", "Trade & Sanctions", "Other Geopolitics",
    "AI & Tech", "Stock Markets", "Currencies", "Other",
]


def passes_filter(text):
    return bool(KEYWORD_RE.search(text)) and not FILLER_RE.search(text)


def publisher_key(name):
    return re.sub(r"\.com$", "", name.strip().lower().removeprefix("www."))


def utc_str(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


def entry_timestamp(entry):
    """Publish time of a feed entry (UTC), or None. Also handles Investing.com's
    non-standard "Nov 20, 2026 17:06 GMT", which feedparser does not recognise."""
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    if parsed:
        return calendar.timegm(parsed)
    raw = (entry.get("published") or entry.get("updated") or "").strip()
    for fmt in ("%b %d, %Y %H:%M GMT", "%b %d, %Y %H:%M:%S GMT"):
        try:
            return datetime.strptime(raw, fmt).replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            pass
    return None


def clean_text(raw):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", raw or ""))).strip()


def is_state_affiliated(source):
    return source.strip().lower() in STATE_AFFILIATED


# ---------------------------------------------------------------- fetching

def fetch_feed(item):
    name, url = item
    is_gn = name.startswith("GN ")
    stats = {"feed": name, "status": "ok", "items": 0, "kept": 0}
    articles = []
    try:
        res = requests.get(url, headers=HTTP_HEADERS, timeout=12)
        if res.status_code in (429, 503):  # rate limited or briefly unavailable: wait once and retry
            time.sleep(RATE_LIMIT_RETRY_S)
            res = requests.get(url, headers=HTTP_HEADERS, timeout=12)
        if res.status_code != 200:
            stats["status"] = f"HTTP {res.status_code}"
            return articles, stats
        feed = feedparser.parse(res.content)
        stats["items"] = len(feed.entries)
        cutoff = time.time() - RETENTION_HOURS * 3600
        for e in feed.entries[:100]:
            title = clean_text(e.get("title", ""))
            link = e.get("link", "")
            if not title or not link:
                continue
            if is_gn:
                # Google News: real publisher is in <source>; title ends with " - Publisher"
                source = (e.get("source") or {}).get("title") or "Google News"
                if title.endswith(f" - {source}"):
                    title = title[: -len(source) - 3].strip()
                if publisher_key(source) not in GOOGLE_NEWS_PUBLISHERS:
                    continue
                desc = ""
            else:
                source = name
                desc = clean_text(e.get("summary", e.get("description", "")))[:400]
            # curated market sections (Investing.com) skip the keyword list; Gemini still judges relevance
            text = f"{title} {desc}"
            if FILLER_RE.search(text) or (name not in UNFILTERED_FEEDS and not passes_filter(text)):
                continue
            ts = entry_timestamp(e) or time.time()
            ts = min(ts, time.time())
            if ts < cutoff:
                continue
            articles.append({
                "title": title,
                "link": link,
                "source": source,
                "state_affiliated": is_state_affiliated(source),
                "ts": ts,
                "time_utc": utc_str(ts),
                "description": desc,
            })
        stats["kept"] = len(articles)
    except Exception as ex:
        stats["status"] = f"error: {type(ex).__name__}"
    return articles, stats


def fetch_sequentially(items):
    results = []
    for i, item in enumerate(items):
        if i:
            time.sleep(GOOGLE_NEWS_GAP_S)
        results.append(fetch_feed(item))
    return results


def fetch_all_feeds():
    """Publisher feeds in parallel; Google News searches one after another (it rate-limits bursts)."""
    google = [i for i in FEEDS.items() if i[0].startswith("GN ")]
    direct = [i for i in FEEDS.items() if not i[0].startswith("GN ")]
    with ThreadPoolExecutor(max_workers=len(direct) + 1) as pool:
        google_future = pool.submit(fetch_sequentially, google)
        results = list(pool.map(fetch_feed, direct)) + google_future.result()
    articles, health = [], []
    for arts, stats in results:
        articles.extend(arts)
        health.append(stats)
    for s in health:
        print(f"  feed {s['feed']:<20} {s['status']:<14} items={s['items']:<4} kept={s['kept']}")
    return articles, health


# ---------------------------------------------------------------- clustering

def norm_title(t):
    return re.sub(r"[^a-z0-9 ]", "", t.lower()).strip()


def make_cluster(article):
    cid = hashlib.sha1(article["link"].encode()).hexdigest()[:12]
    return {"id": cid, "first_ts": article["ts"], "last_ts": article["ts"],
            "articles": [article], "summary": None, "needs_summary": True}


def cluster_articles(clusters, new_articles):
    """Assign each new article to the most similar recent cluster, or start a new one."""
    from fastembed import TextEmbedding
    model = TextEmbedding(EMBED_MODEL, cache_dir=os.environ.get("FASTEMBED_CACHE", ".model_cache"))

    def embed(titles):
        return np.array(list(model.embed(titles))) if titles else np.zeros((0, 384))

    centroid_sum = [embed([a["title"] for a in c["articles"]]).sum(0) for c in clusters]
    new_vecs = embed([a["title"] for a in new_articles])
    seen_titles = {norm_title(a["title"]) for c in clusters for a in c["articles"]}

    for art, vec in sorted(zip(new_articles, new_vecs), key=lambda p: p[0]["ts"]):
        nt = norm_title(art["title"])
        best, best_sim = -1, -1.0
        for i, c in enumerate(clusters):
            if art["ts"] - c["last_ts"] > JOIN_WINDOW_HOURS * 3600 or len(c["articles"]) >= MAX_CLUSTER_SIZE:
                continue
            cen = centroid_sum[i]
            sim = float(cen @ vec / (np.linalg.norm(cen) + 1e-9))
            if sim > best_sim:
                best, best_sim = i, sim
        if best >= 0 and best_sim >= SIM_THRESHOLD:
            c = clusters[best]
            if nt in seen_titles and any(norm_title(a["title"]) == nt for a in c["articles"]):
                continue  # same headline syndicated twice
            c["articles"].append(art)
            c["first_ts"] = min(c["first_ts"], art["ts"])
            c["last_ts"] = max(c["last_ts"], art["ts"])
            c["needs_summary"] = True
            centroid_sum[best] = centroid_sum[best] + vec
        else:
            clusters.append(make_cluster(art))
            centroid_sum.append(vec.copy())
        seen_titles.add(nt)
    return clusters


# ---------------------------------------------------------------- summaries

PROMPT = """You write summaries for a news panel on a market data terminal. The reader wants facts only.

Rules:
- Report only what the articles state. No analysis, no market commentary, no predictions, no statements
  about what something means for gold, prices or markets (never write things like "safe-haven demand",
  "bullish", "could weigh on", "investors fear").
- Attribute claims that are not independently confirmed by several outlets ("according to Reuters",
  "Mehr News reported"). Articles marked STATE-AFFILIATED come from government-controlled media:
  ALWAYS attribute their claims to them by name.
- If sources contradict each other, give both versions, each attributed.
- headline: neutral, max 14 words, describes the most recent development.
- summary: 2-4 sentences of pure information: the core news first, then the most important supporting
  facts from the article texts: numbers, names, dates, amounts, reasons given and consequences stated.
  Cut every filler word. Never describe the article or the publisher ("X published a factbox", "the article
  discusses", "reports highlight", "market developments concerning"); state the facts themselves.
  Do not repeat the headline's wording. Where only headlines are available, write only what the headlines
  say, even if that is a single sentence. Never add facts that are not in the input.
- key_points: up to 6 distinct facts, newest first, each starting with "[HH:MM UTC, Source] ".
- Key economies: the United States, the euro area and its four largest members (Germany, France, Italy,
  Spain), the United Kingdom, Japan and China.
- topic: the single best category. "Inflation": consumer and producer prices (CPI, PCE, PPI), wages and
  inflation expectations of the key economies. "Economic Data": all other economic data of the key economies
  (jobs, GDP, PMIs, retail sales, housing, trade balance), their government budgets, debt, spending bills
  and government shutdowns, and outlooks for the world economy as a whole (IMF, OECD, World Bank).
  Laws and politics without budget or economic-data content are not Economic Data.
  "Fed & US Rates": Federal Reserve decisions, officials' statements and US Treasury yields.
  "Middle East": only the wars and conflicts in the region that can affect oil supply or shipping, and the
  diplomacy around them: Iran (including its politics, nuclear programme and sanctions), Israel's conflicts
  with Iran, Hezbollah, Syria and the Houthis, Yemen, the Red Sea and the Strait of Hormuz, Iraq and the
  security of the Gulf states, attacks on tankers, pipelines or energy sites.
  "Other" (not Middle East): Israeli domestic politics and diplomacy without a link to those wars.
  Pakistan, Afghanistan and other regions are never Middle East.
- on_topic: true for anything a macro or gold trader follows: gold and other commodities, central banks
  and interest rates, bond markets, currencies (dollar, euro, yen, pound, yuan, franc, crypto), economic data,
  the economy, government budgets, debt and fiscal policy of the key economies, trade policy, stock
  markets and indices of any country, earnings and major news of large companies, AI and tech developments
  with market impact, energy, armed conflict, sanctions, elections and politics with economic or security
  impact.
  false for: Gaza, the West Bank and the Israeli-Palestinian conflict (fighting in Gaza, ceasefire talks,
  aid, casualties, hostages, settlements, Palestinian statehood), unless the story ties them to the wider war
  (e.g. the Houthis attack ships over Gaza, Iran or Hezbollah join the fighting): then on_topic, Middle East.
  false for: inflation, economic data, budgets and economic outlooks of countries outside the key economies
  (e.g. Mexico, Greece, Belgium, Egypt, South Africa, Saudi Arabia), unless the story is mainly about gold,
  energy, a central bank decision, a currency crisis, trade policy, sanctions or armed conflict.
  false also for: sports, entertainment, celebrities, culture and religion, lifestyle and travel, local
  crime and accidents without wider impact, human-interest stories, product reviews, personal-finance tips,
  stock picks and investing advice, and opinion pieces.

Clusters:
{clusters}
"""


def summary_schema():
    from google.genai import types
    S, T = types.Schema, types.Type
    return S(type=T.ARRAY, items=S(type=T.OBJECT, properties={
        "cluster_id": S(type=T.INTEGER),
        "on_topic": S(type=T.BOOLEAN),
        "topic": S(type=T.STRING, enum=TOPICS),
        "headline": S(type=T.STRING),
        "summary": S(type=T.STRING),
        "key_points": S(type=T.ARRAY, items=S(type=T.STRING)),
    }, required=["cluster_id", "on_topic", "topic", "headline", "summary", "key_points"]))


def fetch_article_text(url):
    """Main text of an article page (first TEXT_CHARS characters), or "" if it can't be fetched."""
    if any(d in url for d in TEXT_BLOCKED):
        return ""
    try:
        import trafilatura
        res = requests.get(url, headers=BROWSER_HEADERS, timeout=12)
        if res.status_code != 200:
            return ""
        text = trafilatura.extract(res.text, include_comments=False, include_tables=False) or ""
        return re.sub(r"\s+", " ", text).strip()[:TEXT_CHARS]
    except Exception:
        return ""


def attach_article_texts(batch):
    """Fetch the text of up to TEXT_ARTICLES_PER_STORY articles per story (newest first), in parallel.
    Texts are only used for this prompt, not stored."""
    jobs = []
    for c in batch:
        candidates = [a for a in sorted(c["articles"], key=lambda a: -a["ts"])
                      if not any(d in a["link"] for d in TEXT_BLOCKED)]
        jobs += candidates[:TEXT_ARTICLES_PER_STORY]
    if not jobs:
        return {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        texts = list(pool.map(lambda a: fetch_article_text(a["link"]), jobs))
    return {a["link"]: t for a, t in zip(jobs, texts) if t}


def format_cluster_for_prompt(idx, cluster, texts=None):
    texts = texts or {}
    arts = sorted(cluster["articles"], key=lambda a: a["ts"])
    if len(arts) > ARTICLES_PER_PROMPT:
        arts = arts[:1] + arts[-(ARTICLES_PER_PROMPT - 1):]
    lines = []
    for a in arts:
        tag = " | STATE-AFFILIATED" if a.get("state_affiliated") else ""
        desc = f" - {a['description'][:300]}" if a.get("description") else ""
        lines.append(f"  [{a['time_utc']} UTC | {a['source']}{tag}] {a['title']}{desc}")
        if texts.get(a["link"]):
            lines.append(f"    ARTICLE TEXT (excerpt): {texts[a['link']]}")
    return f"=== cluster_id {idx} ({len(cluster['articles'])} articles) ===\n" + "\n".join(lines)


def summarize_batch(client, batch):
    from google.genai import types
    texts = attach_article_texts(batch)
    prompt = PROMPT.format(clusters="\n\n".join(format_cluster_for_prompt(i, c, texts) for i, c in enumerate(batch)))
    print(f"  batch of {len(batch)}: article text for {len(texts)} articles")
    config = types.GenerateContentConfig(response_mime_type="application/json", response_schema=summary_schema())
    for model in GEMINI_MODELS:
        try:
            res = client.models.generate_content(model=model, contents=prompt, config=config)
            items = json.loads(res.text)
            out = {}
            for it in items:
                cid = it.get("cluster_id")
                if isinstance(cid, int) and 0 <= cid < len(batch) and cid not in out:
                    out[cid] = {k: it.get(k) for k in ("on_topic", "topic", "headline", "summary", "key_points")}
            return out
        except Exception as ex:
            print(f"  Gemini {model} failed: {ex}")
    return {}


def summarize_pending(clusters):
    api_key = os.environ.get("GEMINI_API_KEY")
    pending = sorted((c for c in clusters if c["needs_summary"]), key=lambda c: -c["last_ts"])
    if not api_key:
        print("GEMINI_API_KEY missing: summaries skipped")
        return
    from google import genai
    from google.genai import types
    client = genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=GEMINI_TIMEOUT_MS))
    started = time.time()
    for b in range(min(MAX_BATCHES_PER_RUN, -(-len(pending) // BATCH_SIZE))):
        if time.time() - started > SUMMARY_BUDGET_S:
            print(f"Summaries: time budget of {SUMMARY_BUDGET_S} s used up, rest waits for the next run")
            break
        batch = pending[b * BATCH_SIZE:(b + 1) * BATCH_SIZE]
        results = summarize_batch(client, batch)
        for i, c in enumerate(batch):
            if i in results:
                c["summary"] = results[i]
                c["summary"]["n_articles"] = len(c["articles"])
                c["needs_summary"] = False
    left = sum(c["needs_summary"] for c in clusters)
    print(f"Summaries: {len(pending) - left} written, {left} queued for next run")


# ---------------------------------------------------------------- OANDA order book

def fetch_oanda_book():
    key = os.environ.get("OANDA_API_KEY")
    if not key:
        return None
    try:
        res = requests.get("https://api-fxpractice.oanda.com/v3/instruments/XAU_USD/orderBook",
                           headers={"Authorization": f"Bearer {key}"}, timeout=10)
        res.raise_for_status()
        ob = res.json()["orderBook"]
        price = float(ob["price"])
        buckets = [
            {"price": float(b["price"]),
             "long_pct": float(b["longCountPercent"]),
             "short_pct": float(b["shortCountPercent"])}
            for b in ob["buckets"] if abs(float(b["price"]) - price) / price <= 0.06
        ]
        return {"time": ob["time"], "price": price, "bucket_width": float(ob["bucketWidth"]), "buckets": buckets}
    except Exception as ex:
        print(f"OANDA order book failed: {ex}")
        return None


# ---------------------------------------------------------------- main

def load_clusters():
    try:
        with open(DATA_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and data.get("version") == 2:
            clusters = data["clusters"]
            old_rules = data.get("summary_rules", 1)
            if old_rules < SUMMARY_RULES:
                # summary rules changed: rewrite the summaries of recent on-topic stories once,
                # only those of the topics the changes are about when every bump names them
                bumps = range(old_rules + 1, SUMMARY_RULES + 1)
                topics = (set().union(*(RESUMMARIZE_TOPICS[v] for v in bumps))
                          if all(v in RESUMMARIZE_TOPICS for v in bumps) else None)
                cutoff = time.time() - (24 if topics else 12) * 3600
                for c in clusters:
                    s = c.get("summary") or {}
                    if s.get("on_topic") and c["last_ts"] >= cutoff and (topics is None or s.get("topic") in topics):
                        c["needs_summary"] = True
                print(f"Summary rules {old_rules} -> {SUMMARY_RULES}: re-judging "
                      f"{sum(c['needs_summary'] for c in clusters)} stories ({', '.join(sorted(topics)) if topics else 'all topics'})")
            if data.get("relevance_rules", 1) < RELEVANCE_RULES:
                # relevance rules changed: let Gemini re-judge recent stories it had filtered out
                cutoff = time.time() - 24 * 3600
                for c in clusters:
                    if (c.get("summary") or {}).get("on_topic") is False and c["last_ts"] >= cutoff:
                        c["needs_summary"] = True
            return clusters
    except (OSError, ValueError):
        pass
    return []  # missing file or old format: start fresh


def main():
    now = time.time()
    clusters = [c for c in load_clusters() if now - c["last_ts"] <= RETENTION_HOURS * 3600]
    known_links = {a["link"] for c in clusters for a in c["articles"]}

    print("Fetching feeds...")
    fetched, health = fetch_all_feeds()
    new_articles, seen = [], set()
    for a in fetched:
        if a["link"] not in known_links and a["link"] not in seen:
            seen.add(a["link"])
            new_articles.append(a)
    print(f"{len(new_articles)} new articles")

    if new_articles:
        clusters = cluster_articles(clusters, new_articles)
    summarize_pending(clusters)

    clusters.sort(key=lambda c: -c["last_ts"])
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump({"version": 2, "relevance_rules": RELEVANCE_RULES, "summary_rules": SUMMARY_RULES,
                   "generated_utc": utc_str(now),
                   "feeds": health, "clusters": clusters},
                  f, ensure_ascii=False, separators=(",", ":"))

    book = fetch_oanda_book()
    if book:
        with open(OANDA_FILE, "w", encoding="utf-8") as f:
            json.dump(book, f, separators=(",", ":"))

    import extras  # Treasury yields, OKX taker volume for the volume profile
    extras.run_all()
    print(f"Done: {len(clusters)} clusters")


if __name__ == "__main__":
    main()

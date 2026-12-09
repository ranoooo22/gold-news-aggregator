"""Data jobs run after the news update. A failure in one never stops the other
or the news update.

- US Treasury: 10Y real yield (TIPS), 5Y and 10Y breakeven inflation, 5y5y forward -> macro.json
- OKX: hourly aggressive (taker) buy and sell volume of the XAU/USDT perp -> taker_volume.json
  (OKX keeps 60 days; the file keeps building up history beyond that)
- Yahoo Finance: hourly COMEX gold futures (GC=F) candles with volume, aligned to the spot
  index -> comex_volume.json, for the volume profile on the chart
- Gold market analysis and commentary from analyst publishers (RSS feeds, Kitco pages, and
  Google News for the rest) -> analysis.json (listed as published: no clustering, no AI summary)
- OKX: every trade of the XAU/USDT perp, shifted to the spot index minute by minute and summed per
  $1 price level -> levels.json (price levels monitor: volume and time at each dollar, level tests)
"""
import calendar
import csv
import html
import io
import json
import math
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote_plus

import feedparser

from aggregator import entry_timestamp

import requests

MACRO_FILE = "macro.json"
TAKER_FILE = "taker_volume.json"

TREASURY_URL = ("https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
                "daily-treasury-rates.csv/{year}/all?type={kind}&field_tdr_date_value={year}&page&_format=csv")
MACRO_REFRESH_HOURS = 6       # daily data; no need to fetch every 15 min
MACRO_HISTORY_DAYS = 400

TAKER_URL = "https://www.okx.com/api/v5/rubik/stat/taker-volume-contract"
TAKER_INST = "XAU-USDT-SWAP"
TAKER_KEEP_DAYS = 100         # enough for the 3-month volume profile
TAKER_MAX_PAGES = 16          # 100 hours per page; OKX serves at most ~60 days

COMEX_FILE = "comex_volume.json"
COMEX_URL = "https://query1.finance.yahoo.com/v8/finance/chart/GC=F"
COMEX_KEEP_DAYS = 100         # enough for the 3-month volume profile
OKX_INDEX_URL = "https://www.okx.com/api/v5/market/history-index-candles"

HTTP_HEADERS = {"User-Agent": "Mozilla/5.0"}


def utc_now_str():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")


def read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def write_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))


def data_age_hours(path):
    """Age from the file's own generated_utc field (git checkouts reset file timestamps)."""
    try:
        stamp = datetime.strptime(read_json(path, {})["generated_utc"], "%Y-%m-%d %H:%M")
        return (datetime.now(timezone.utc) - stamp.replace(tzinfo=timezone.utc)).total_seconds() / 3600
    except (KeyError, TypeError, ValueError):
        return float("inf")


# ---------------------------------------------------------------- US Treasury yields

def fetch_treasury_columns(kind, columns, years):
    """{column: {iso_date: value}} for some columns of a Treasury daily rates CSV."""
    out = {c: {} for c in columns}
    for year in years:
        res = requests.get(TREASURY_URL.format(year=year, kind=kind), headers=HTTP_HEADERS, timeout=40)
        res.raise_for_status()
        for row in csv.DictReader(io.StringIO(res.text)):
            date = datetime.strptime(row["Date"], "%m/%d/%Y").date().isoformat()
            for c in columns:
                value = (row.get(c) or "").strip()
                if value:
                    out[c][date] = float(value)
    return out


MACRO_SERIES = ("REAL10", "BE10", "BE5", "FWD5Y5Y")


def update_macro():
    stored = read_json(MACRO_FILE, {}).get("series") or {}
    if all(k in stored for k in MACRO_SERIES) and data_age_hours(MACRO_FILE) < MACRO_REFRESH_HOURS:
        return
    now = datetime.now(timezone.utc)
    years = sorted({now.year, (now - timedelta(days=MACRO_HISTORY_DAYS)).year})
    real = fetch_treasury_columns("daily_treasury_real_yield_curve", ["5 YR", "10 YR"], years)
    nominal = fetch_treasury_columns("daily_treasury_yield_curve", ["5 Yr", "10 Yr"], years)
    start = (now - timedelta(days=MACRO_HISTORY_DAYS)).date().isoformat()
    dates = sorted(d for d in real["10 YR"] if d >= start)
    # breakeven inflation = nominal yield minus real (TIPS) yield of the same maturity, same day
    be10 = {d: nominal["10 Yr"][d] - real["10 YR"][d] for d in dates if d in nominal["10 Yr"]}
    be5 = {d: nominal["5 Yr"][d] - real["5 YR"][d] for d in dates if d in nominal["5 Yr"] and d in real["5 YR"]}
    # 5y5y forward: the breakeven for the 5 years starting 5 years from now (same formula as FRED T5YIFR)
    fwd = {d: (((1 + be10[d] / 100) ** 10 / (1 + be5[d] / 100) ** 5) ** 0.2 - 1) * 100 for d in be5 if d in be10}
    series = {
        "REAL10": {"label": "US 10Y real yield (TIPS)", "unit": "%",
                   "points": [[d, real["10 YR"][d]] for d in dates]},
        "BE10": {"label": "US 10Y breakeven inflation", "unit": "%",
                 "points": [[d, round(v, 2)] for d, v in sorted(be10.items())]},
        "BE5": {"label": "US 5Y breakeven inflation", "unit": "%",
                "points": [[d, round(v, 2)] for d, v in sorted(be5.items())]},
        "FWD5Y5Y": {"label": "5y5y forward inflation expectation", "unit": "%",
                    "points": [[d, round(v, 2)] for d, v in sorted(fwd.items())]},
    }
    if not series["REAL10"]["points"]:
        raise ValueError("no Treasury real yield data")
    write_json(MACRO_FILE, {"generated_utc": utc_now_str(), "source": "U.S. Department of the Treasury",
                            "series": series})
    last = series["REAL10"]["points"][-1]
    print(f"Treasury: 10Y real yield {last[1]}% on {last[0]}")


# ---------------------------------------------------------------- OKX taker buy/sell volume

def write_taker_file(rows):
    """One row per line so each hourly update is a small git diff."""
    lines = ",\n".join(json.dumps(r, separators=(",", ":")) for r in rows)
    with open(TAKER_FILE, "w", encoding="utf-8") as f:
        f.write('{"inst":"%s","unit":"contracts","columns":["ts_ms","taker_sell","taker_buy"],"rows":[\n%s\n]}\n'
                % (TAKER_INST, lines))


def update_taker_volume():
    stored = {r[0]: r for r in read_json(TAKER_FILE, {}).get("rows", [])}
    newest_stored = max(stored) if stored else 0
    # only completed hours: the current hour is still changing
    current_hour = int(time.time() // 3600 * 3600 * 1000)
    fetched, end = {}, ""
    for _ in range(TAKER_MAX_PAGES):
        params = {"instId": TAKER_INST, "period": "1H", "limit": "100"}
        if end:
            params["end"] = end
        res = requests.get(TAKER_URL, params=params, headers=HTTP_HEADERS, timeout=20)
        res.raise_for_status()
        body = res.json()
        if body.get("code") != "0":
            raise ValueError(body.get("msg") or "OKX error")
        page = body.get("data") or []
        if not page:
            break
        for ts, sell, buy in page:
            ts = int(ts)
            if ts < current_hour:
                fetched[ts] = [ts, round(float(sell)), round(float(buy))]
        end = page[-1][0]
        if int(end) <= newest_stored:
            break  # reached hours we already have
        time.sleep(0.45)  # OKX allows 5 requests per 2 s on this endpoint
    merged = {**stored, **fetched}
    cutoff = (time.time() - TAKER_KEEP_DAYS * 86400) * 1000
    rows = sorted(r for ts, r in merged.items() if ts >= cutoff)
    if rows != sorted(stored.values()):
        write_taker_file(rows)
        print(f"Taker volume: {len(rows)} hours stored ({len(rows) - len(stored)} new)")


# ---------------------------------------------------------------- COMEX gold futures volume

def fetch_index_closes(since_ms):
    """{hour_ms: close} of the OKX XAU/USD spot index for completed hours since since_ms."""
    closes, after = {}, ""
    for _ in range(30):  # 100 hours per page, ~3 months at most
        params = {"instId": "XAU-USD", "bar": "1H", "limit": "100"}
        if after:
            params["after"] = after
        res = requests.get(OKX_INDEX_URL, params=params, headers=HTTP_HEADERS, timeout=20)
        res.raise_for_status()
        page = res.json().get("data") or []
        if not page:
            break
        for r in page:
            closes[int(r[0])] = float(r[4])
        after = page[-1][0]
        if int(after) <= since_ms:
            break
        time.sleep(0.12)
    return closes


def write_comex_file(rows):
    """One row per line so each update is a small git diff."""
    lines = ",\n".join(json.dumps(r, separators=(",", ":")) for r in rows)
    with open(COMEX_FILE, "w", encoding="utf-8") as f:
        f.write('{"symbol":"GC=F","source":"Yahoo Finance","unit":"contracts (100 oz)",'
                '"note":"low/high shifted by each hour\'s futures-minus-spot gap",'
                '"columns":["ts_ms","low_spot","high_spot","volume"],"rows":[\n%s\n]}\n' % lines)


def update_comex():
    stored = {r[0]: r for r in read_json(COMEX_FILE, {}).get("rows", [])}
    newest = max(stored) if stored else 0
    # small request once history exists; 3 months on the first run
    rng = "5d" if newest and time.time() * 1000 - newest < 4 * 86400000 else "3mo"
    res = requests.get(COMEX_URL, params={"range": rng, "interval": "1h"}, headers=HTTP_HEADERS, timeout=30)
    res.raise_for_status()
    result = res.json()["chart"]["result"][0]
    quote = result["indicators"]["quote"][0]
    now_ms = time.time() * 1000
    candles = []
    for ts, high, low, close, vol in zip(result["timestamp"], quote["high"], quote["low"],
                                         quote["close"], quote["volume"]):
        ts_ms = ts * 1000
        # completed hourly candles only, with volume, and not already stored
        if ts % 3600 or ts_ms + 3600000 > now_ms or not vol or None in (high, low, close) or ts_ms in stored:
            continue
        candles.append((ts_ms, high, low, close, vol))
    if not candles:
        return
    index = fetch_index_closes(min(c[0] for c in candles))
    for ts_ms, high, low, close, vol in candles:
        spot = index.get(ts_ms)
        if spot is None:
            continue
        basis = close - spot  # futures premium over spot at that hour
        stored[ts_ms] = [ts_ms, round(low - basis, 2), round(high - basis, 2), int(vol)]
    cutoff = now_ms - COMEX_KEEP_DAYS * 86400000
    rows = sorted(r for ts, r in stored.items() if ts >= cutoff)
    write_comex_file(rows)
    print(f"COMEX volume: {len(rows)} hours stored, latest {datetime.fromtimestamp(rows[-1][0] / 1000, timezone.utc):%Y-%m-%d %H:%M} UTC")


# ---------------------------------------------------------------- analysis & commentary
#
# Gold market analysis written by analysts, listed as published (no clustering, no AI summary).
# Publishers with an RSS feed or crawlable pages are read directly (with a teaser text);
# the rest come via Google News (title only).

ANALYSIS_FILE = "analysis.json"
ANALYSIS_KEEP_DAYS = 7
ANALYSIS_TEASER_CHARS = 320
BROWSER_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                                 "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"}

# (publisher, RSS feed, only items by this author or None); Investing.com feeds have no teaser
ANALYSIS_FEEDS = [
    ("ING Think", "https://think.ing.com/rss/", None),
    ("FXEmpire", "https://www.fxempire.com/api/v1/en/articles/rss/forecasts", None),
    ("Investing.com", "https://www.investing.com/rss/commodities.rss", None),      # analysis & opinion
    ("Investing.com", "https://www.investing.com/rss/news_11.rss", "Investing.com"),  # own daily reports, not wires
]
# Kitco has no RSS feed; its listing pages are crawlable (robots.txt allows all).
KITCO_PAGES = [
    ("https://www.kitco.com/opinion/", r"/opinion/\d{4}-\d{2}-\d{2}/[a-z0-9-]+"),
    ("https://www.kitco.com/news/", r"/news/(?:article|off-the-wire)/\d{4}-\d{2}-\d{2}/[a-z0-9-]+"),
]
KITCO_MAX_NEW_PER_RUN = 20
# Google News for publishers without a usable feed (FXStreet and StoneX block direct access)
ANALYSIS_QUERIES = [
    "gold (site:fxstreet.com OR site:stonex.com)",
    "(gold OR commodities OR metals) (site:home.saxo OR site:gold.org)",
    'gold (outlook OR forecast OR analysis OR "week ahead" OR weekly)',
]
# publisher names as Google News reports them -> name shown on the site
ANALYSIS_PUBLISHERS = {
    "kitco": "Kitco", "investing.com": "Investing.com", "fxstreet": "FXStreet", "fxempire": "FXEmpire",
    "ing think": "ING Think", "saxo": "Saxo", "world gold council": "World Gold Council",
    "stonex": "StoneX", "investinglive": "investingLive", "reuters": "Reuters", "bloomberg": "Bloomberg",
    "cnbc": "CNBC", "marketwatch": "MarketWatch", "barron's": "Barron's", "financial times": "Financial Times",
    "wsj": "WSJ", "the wall street journal": "WSJ", "mining.com": "Mining.com",
}
ANALYSIS_TOPIC_RE = re.compile(r"\b(gold|bullion|xau|precious metals?|metals?|silver|commodit\w*)\b", re.IGNORECASE)
# landing pages, ads, SEO price pages, filings and equity market wraps are not analysis
ANALYSIS_JUNK_RE = re.compile(r"trade gold on|news, analysis & commentary|methodology|price today|prices today"
                              r"|current price of|live price|price chart|how to buy|best way to buy"
                              r"|^form \d|\|.*\|"
                              r"|\b(ftse|tsx|asx|nikkei|dax|stoxx|sensex|nifty)\b",
                              re.IGNORECASE)
AI_DISCLAIMER_RE = re.compile(r"AI-generated content[^.]*\.?|For informational and educational purposes only\.?"
                              r"|Not investment advice\.?", re.IGNORECASE)


def title_key(title):
    return re.sub(r"[^a-z0-9]", "", title.lower())[:120]


def clean_teaser(text):
    s = html.unescape(html.unescape(text or ""))
    s = re.sub(r"<[^>]+>", " ", s)
    s = re.sub(r"\.[a-z][\w-]*[^{}]*\{[^}]*\}", " ", s)          # inline CSS that leaks into descriptions
    s = re.sub(r"^\s*\(Kitco [A-Za-z]+\)\s*-\s*", "", s)           # "(Kitco News) - " prefix
    s = re.sub(r"([a-z0-9][.!?”\"])([A-Z])", r"\1 \2", s)          # "published.The" -> "published. The"
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) > ANALYSIS_TEASER_CHARS:
        s = s[:ANALYSIS_TEASER_CHARS].rsplit(" ", 1)[0].rstrip(",;:") + "…"
    return s


def analysis_publisher(name):
    key = re.sub(r"\s+(uk|india|south africa|nigeria|australia|canada)$", "", name.strip().lower())
    return ANALYSIS_PUBLISHERS.get(key)


def page_meta(page, key):
    m = (re.search(r'<meta[^>]+(?:property|name)="%s"[^>]+content="([^"]*)"' % re.escape(key), page)
         or re.search(r'<meta[^>]+content="([^"]*)"[^>]+(?:property|name)="%s"' % re.escape(key), page))
    return html.unescape(m.group(1)) if m else ""


def collect_feeds(add):
    for source, url, only_author in ANALYSIS_FEEDS:
        try:
            res = requests.get(url, headers=BROWSER_HEADERS, timeout=20)
            res.raise_for_status()
            for e in feedparser.parse(res.content).entries:
                if only_author and (e.get("author") or "").strip() != only_author:
                    continue
                title = html.unescape(e.get("title", "")).strip()
                raw = e.get("summary", "") or e.get("description", "")
                ai = bool(re.search(r"AI-generated", raw, re.IGNORECASE))
                teaser = clean_teaser(AI_DISCLAIMER_RE.sub(" ", raw))
                ts = entry_timestamp(e)
                if ts is None:
                    continue  # without a date the article can't be placed in the list
                add(title, source, e.get("link", ""), ts,
                    teaser=teaser, author=(e.get("author") or "").strip(), ai=ai, topic_text=f"{title} {teaser}")
        except Exception as ex:
            print(f"Analysis feed {source} failed: {type(ex).__name__}")


def collect_kitco(add, known_links):
    new_links = []
    for page_url, pattern in KITCO_PAGES:
        try:
            res = requests.get(page_url, headers=BROWSER_HEADERS, timeout=20)
            res.raise_for_status()
            for path in dict.fromkeys(re.findall(pattern, res.text)):
                link = "https://www.kitco.com" + path
                if link not in known_links and link not in new_links:
                    new_links.append(link)
        except Exception as ex:
            print(f"Kitco listing {page_url} failed: {type(ex).__name__}")
    for link in new_links[:KITCO_MAX_NEW_PER_RUN]:
        try:
            page = requests.get(link, headers=BROWSER_HEADERS, timeout=20).text
            title = page_meta(page, "og:title")
            published = page_meta(page, "article:published_time")
            try:
                ts = datetime.fromisoformat(published.replace("Z", "+00:00")).timestamp()
            except ValueError:
                ts = time.time()
            authors = re.findall(r'"author[s]?"\s*:\s*\[?\s*\{[^}]*?"name"\s*:\s*"([^"]+)"', page)
            add(title, "Kitco", link, ts, teaser=clean_teaser(page_meta(page, "description")),
                author=authors[0] if authors else "", kind="commentary" if "/opinion/" in link else "")
            time.sleep(0.3)
        except Exception as ex:
            print(f"Kitco article failed: {type(ex).__name__}")


def collect_google_news(add):
    for q in ANALYSIS_QUERIES:
        url = ("https://news.google.com/rss/search?q=" + quote_plus(f"{q} when:2d")
               + "&hl=en-US&gl=US&ceid=US:en")
        try:
            res = requests.get(url, headers=HTTP_HEADERS, timeout=20)
            if res.status_code == 429:
                time.sleep(8)
                res = requests.get(url, headers=HTTP_HEADERS, timeout=20)
            res.raise_for_status()
            for e in feedparser.parse(res.content).entries:
                raw_source = (e.get("source") or {}).get("title") or ""
                source = analysis_publisher(raw_source)
                title = html.unescape(e.get("title", "")).strip()
                if title.endswith(f" - {raw_source}"):
                    title = title[: -len(raw_source) - 3].strip()
                parsed = e.get("published_parsed")
                if source:
                    add(title, source, e.get("link", ""), calendar.timegm(parsed) if parsed else time.time())
        except Exception as ex:
            print(f"Analysis Google News query failed: {type(ex).__name__}")
        time.sleep(1.5)  # Google News rate-limits bursts


def update_analysis():
    # re-apply the junk filter to stored items too, so filter changes take effect immediately
    stored = {i["key"]: i for i in read_json(ANALYSIS_FILE, {}).get("items", [])
              if not ANALYSIS_JUNK_RE.search(i["title"])}
    added = 0

    def add(title, source, link, ts, teaser="", author="", ai=False, kind="", topic_text=None):
        nonlocal added
        if not title or ANALYSIS_JUNK_RE.search(title) or not ANALYSIS_TOPIC_RE.search(topic_text or title):
            return
        key = title_key(title)
        old = stored.get(key)
        if old and (old.get("teaser") or not teaser):
            return  # already have it (same story via several sources): keep the version with a teaser
        stored[key] = {"key": key, "title": title, "source": source, "link": link,
                       "ts": int(min(ts, time.time())), "teaser": teaser, "author": author,
                       "ai": ai, "kind": kind}
        added += 0 if old else 1

    collect_feeds(add)
    collect_kitco(add, {i["link"] for i in stored.values()})
    collect_google_news(add)
    cutoff = time.time() - ANALYSIS_KEEP_DAYS * 86400
    items = sorted((i for i in stored.values() if i["ts"] >= cutoff), key=lambda i: -i["ts"])
    write_json(ANALYSIS_FILE, {"generated_utc": utc_now_str(), "items": items})
    with_teaser = sum(1 for i in items if i.get("teaser"))
    print(f"Analysis: {len(items)} articles in the last {ANALYSIS_KEEP_DAYS} days ({added} new, {with_teaser} with teaser)")


# ---------------------------------------------------------------- price levels (OKX gold perp trades)
#
# Every trade of OKX's XAU/USDT perpetual, with its aggressor side. The perp trades in USDT and a few
# dollars away from spot (median +3.80 $ in December 2026, moving ~2 $ within an hour), so each trade is
# shifted by its minute's perp-minus-index gap before it is counted at a $1 level. Stored per minute
# (with the spot index candle, for level tests) and per hour (for the 1-week footprint).

LEVELS_FILE = "levels.json"
LEVELS_INST = "XAU-USDT-SWAP"
LEVELS_KEEP_MINUTES_H = 36     # minute rows: level tests of the last 24 h and the 4 h / 24 h footprint
LEVELS_KEEP_HOURS_D = 8        # hourly rows: the 1-week footprint
LEVELS_FIRST_RUN_H = 3         # history fetched when there is no file yet (~3 min of API calls)
LEVELS_MAX_PAGES = 300         # 100 trades per page; a 15-minute run needs ~15-30
OKX_API = "https://www.okx.com/api/v5"


def okx_get(path, params):
    for attempt in range(4):
        res = requests.get(OKX_API + path, params=params, headers=HTTP_HEADERS, timeout=20)
        if res.status_code == 429:
            time.sleep(1 + attempt)
            continue
        res.raise_for_status()
        body = res.json()
        if body.get("code") != "0":
            raise ValueError(body.get("msg") or "OKX error")
        return body.get("data") or []
    raise ValueError("OKX rate limit")


def fetch_perp_trades(since_ms, until_ms):
    """Trades in [since_ms, until_ms), oldest first, and the start actually covered (page limit)."""
    raw, after = {}, None
    for _ in range(LEVELS_MAX_PAGES):
        params = {"instId": LEVELS_INST, "limit": 100}
        if after:
            params.update(type=1, after=after)
        page = okx_get("/market/history-trades", params)
        if not page:
            break
        for t in page:
            raw[t["tradeId"]] = (int(t["ts"]), float(t["px"]), float(t["sz"]), t["side"])
        after = page[-1]["tradeId"]
        if int(page[-1]["ts"]) < since_ms:
            break
        time.sleep(0.1)
    if not raw:
        return [], until_ms
    oldest = min(t[0] for t in raw.values())
    # page limit hit before since_ms: start at the first complete minute that was fetched
    start = since_ms if oldest < since_ms else -(-oldest // 60000) * 60000
    return sorted(t for t in raw.values() if start <= t[0] < until_ms), start


def fetch_minute_bars(path, inst, since_ms, until_ms):
    """{minute_ms: (high, low, close)} of 1-minute candles in [since_ms, until_ms)."""
    out, after = {}, str(until_ms)
    for _ in range(100):
        page = okx_get(path, {"instId": inst, "bar": "1m", "limit": 100, "after": after})
        if not page:
            break
        for r in page:
            ts = int(r[0])
            if since_ms <= ts < until_ms:
                out[ts] = (float(r[2]), float(r[3]), float(r[4]))
        after = page[-1][0]
        if int(after) <= since_ms:
            break
        time.sleep(0.1)
    return out


def build_minute_rows(trades, perp, index, oz_per_contract, until_ms):
    """[minute_ms, high, low, close, [[level, buy_oz, sell_oz, seconds], ...]] per index minute.
    Same calculation as buildMinuteRows() in js/levels.js."""
    basis = {m: perp[m][2] - index[m][2] for m in index if m in perp}
    fallback = basis[min(basis)] if basis else None
    cells, last = {}, fallback
    for i, (ts, px, sz, side) in enumerate(trades):
        m = ts // 60000 * 60000
        b = basis.get(m, last)
        if b is None:
            continue
        last = b
        cell = cells.setdefault(m, {}).setdefault(math.floor(px - b), [0.0, 0.0, 0.0])
        cell[0 if side == "buy" else 1] += sz * oz_per_contract
        nxt = trades[i + 1][0] if i + 1 < len(trades) else until_ms
        cell[2] += min(60.0, (min(nxt, until_ms) - ts) / 1000)
    rows = []
    for m in sorted(index):
        high, low, close = index[m]
        levels = sorted([lvl, round(v[0], 3), round(v[1], 3), round(v[2])] for lvl, v in cells.get(m, {}).items())
        rows.append([m, round(high, 2), round(low, 2), round(close, 2), levels])
    return rows


def write_levels_file(until_ms, minutes, hours):
    """One row per line so each update is a small git diff."""
    dump = lambda rows: ",\n".join(json.dumps(r, separators=(",", ":")) for r in rows)
    with open(LEVELS_FILE, "w", encoding="utf-8") as f:
        f.write('{"generated_utc":"%s","inst":"%s","until_ms":%d,'
                '"note":"OKX gold perp trades shifted to the OKX XAU/USD index minute by minute; levels are $1 wide",'
                '"minute_columns":["ts_ms","high","low","close",[["level","buy_oz","sell_oz","seconds"]]],'
                '"hour_columns":["ts_ms","level","buy_oz","sell_oz","seconds"],'
                '"minutes":[\n%s\n],"hours":[\n%s\n]}\n'
                % (utc_now_str(), LEVELS_INST, until_ms, dump(minutes), dump(hours)))


def update_levels():
    stored = read_json(LEVELS_FILE, {})
    now_ms = int(time.time() * 1000)
    until = now_ms // 60000 * 60000  # completed minutes only
    since = stored.get("until_ms") or until - LEVELS_FIRST_RUN_H * 3600000
    since = max(since, until - LEVELS_KEEP_MINUTES_H * 3600000)
    if until - since < 60000:
        return
    oz = float(okx_get("/public/instruments", {"instType": "SWAP", "instId": LEVELS_INST})[0]["ctVal"])
    trades, start = fetch_perp_trades(since, until)
    perp = fetch_minute_bars("/market/history-candles", LEVELS_INST, start, until)
    index = fetch_minute_bars("/market/history-index-candles", "XAU-USD", start, until)
    new_rows = build_minute_rows(trades, perp, index, oz, until)

    minutes = [r for r in stored.get("minutes", []) if r[0] < start] + new_rows
    minutes = [r for r in minutes if r[0] >= until - LEVELS_KEEP_MINUTES_H * 3600000]
    hours = {(r[0], r[1]): r[2:] for r in stored.get("hours", [])}
    for m, _, _, _, levels in new_rows:
        for lvl, buy, sell, secs in levels:
            cell = hours.setdefault((m // 3600000 * 3600000, lvl), [0.0, 0.0, 0])
            cell[0] = round(cell[0] + buy, 3)
            cell[1] = round(cell[1] + sell, 3)
            cell[2] = cell[2] + secs
    cutoff = until - LEVELS_KEEP_HOURS_D * 86400000
    hour_rows = sorted([h, lvl, *v] for (h, lvl), v in hours.items() if h >= cutoff)
    write_levels_file(until, minutes, hour_rows)
    gap = " (page limit: history starts later)" if start > since else ""
    print(f"Price levels: {len(trades)} trades in {len(new_rows)} minutes{gap}; "
          f"{len(minutes)} minutes, {len(hour_rows)} hourly levels stored")


def run_all():
    for job in (update_macro, update_taker_volume, update_comex, update_analysis, update_levels):
        try:
            job()
        except Exception as ex:
            print(f"{job.__name__} failed: {ex}")

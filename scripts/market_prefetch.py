#!/usr/bin/env python3
"""
market_prefetch.py

Two-pass market data pre-fetcher for stock_agents.py.

Pass 1: Reddit + Google News in parallel → extract trending tickers from text
Pass 2: Prices + news for core watchlist + discovered tickers
         - Individual stocks: Finnhub (quotes) + Finnhub (news)  [primary]
         - Indexes (^GSPC etc): Yahoo Finance chart               [indexes only]
         - Fallback for stocks if Finnhub fails: Yahoo Finance chart

Stdlib only — no third-party packages required.
"""

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, date, timedelta, timezone
from email.utils import parsedate_to_datetime

FETCH_TIMEOUT = 12
MAX_WORKERS = 30

HEADERS = {"User-Agent": "hermes-prefetch/1.0 (market research tool)"}

_FINNHUB_TOKEN = os.environ.get("FINNHUB_TOKEN", "")
_FINNHUB_BASE  = "https://finnhub.io/api/v1"

CORE_WATCHLIST = [
    # Nuclear / Energy
    "OKLO", "NXE", "CEG", "VST", "TLN", "LEU", "BWXT",
    # Energy ETF + Defense
    "XLE", "ITA", "LMT", "RTX", "NOC", "GD", "BA",
    # Mega-cap tech
    "AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "META", "TSLA",
    # Semis
    "AMD", "INTC", "QCOM",
    # Commodities ETFs
    "GLD", "SLV", "USO",
]

INDEXES = ["^GSPC", "^IXIC", "^DJI", "^RUT", "^VIX"]

INDEX_NAMES = {
    "^GSPC": "S&P 500",
    "^IXIC": "NASDAQ",
    "^DJI":  "Dow Jones",
    "^RUT":  "Russell 2000",
    "^VIX":  "VIX",
}

SUBREDDITS = [
    "stocks", "wallstreetbets", "investing", "StockMarket",
    "SecurityAnalysis", "uranium", "energy",
]

NEWS_QUERIES = [
    "stock market today",
    "energy stocks nuclear",
    "defense stocks",
    "semiconductor AI stocks",
    "trending stocks today",
]

SKIP_WORDS = {
    "A", "I", "AI", "THE", "FOR", "AND", "OR", "BUT", "IN", "ON", "AT",
    "TO", "UP", "IT", "IS", "BE", "AS", "OF", "IF", "NO", "SO", "EV",
    "US", "GDP", "FED", "SEC", "IPO", "ETF", "CEO", "CFO", "CTO",
    "Q1", "Q2", "Q3", "Q4", "YOY", "QOQ", "ATH", "ATL", "EPS", "PE",
    "DD", "TA", "IV", "OI", "BUY", "SELL", "HOLD", "IMO", "YOLO",
    "WSB", "CAN", "NOW", "NEW", "ALL", "ARE", "HAS", "HAD", "NOT", "WAS",
    "HIT", "MAY", "OUT", "INC", "LLC", "LTD", "PLC", "EST", "EDT", "PST",
    "RE", "PR", "IR", "HR", "IT", "IS", "DO", "GO",
}

REDDIT_WINDOW_H = 24
GNEWS_WINDOW_H = 24
MAX_DYNAMIC_TICKERS = 20


# ---------------------------------------------------------------------------
# Low-level fetch
# ---------------------------------------------------------------------------

def _fetch(url: str, timeout: int = FETCH_TIMEOUT) -> bytes:
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


# ---------------------------------------------------------------------------
# Data sources
# ---------------------------------------------------------------------------

def _fetch_yahoo_chart(symbol: str) -> dict:
    """Yahoo Finance chart — used for indexes (^GSPC etc.) and as stock fallback."""
    encoded = urllib.parse.quote(symbol)
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{encoded}"
        f"?interval=1d&range=5d"
    )
    raw = _fetch(url)
    d = json.loads(raw)
    result = d["chart"]["result"][0]
    meta = result["meta"]

    prev = meta.get("chartPreviousClose") or meta.get("regularMarketPrice", 1)
    price = meta.get("regularMarketPrice", 0)
    change_pct = round((price / prev - 1) * 100, 2) if prev else None

    quotes = result.get("indicators", {}).get("quote", [{}])[0]
    closes = [round(c, 2) if c else None for c in quotes.get("close", [])]

    return {
        "symbol":     symbol,
        "name":       meta.get("longName") or meta.get("shortName", ""),
        "price":      price,
        "prev_close": prev,
        "change_pct": change_pct,
        "day_high":   meta.get("regularMarketDayHigh"),
        "day_low":    meta.get("regularMarketDayLow"),
        "volume":     meta.get("regularMarketVolume"),
        "w52_high":   meta.get("fiftyTwoWeekHigh"),
        "w52_low":    meta.get("fiftyTwoWeekLow"),
        "closes_5d":  closes,
        "source":     "yahoo",
    }


def _fetch_finnhub_quote(symbol: str) -> dict:
    """Finnhub real-time quote — primary source for individual stocks."""
    url = f"{_FINNHUB_BASE}/quote?symbol={urllib.parse.quote(symbol)}&token={_FINNHUB_TOKEN}"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as resp:
        d = json.loads(resp.read().decode())
    price = d.get("c", 0)
    prev  = d.get("pc", 0)
    change_pct = round((price / prev - 1) * 100, 2) if prev else None

    # Fetch 5-day closes from Finnhub candles for trend data
    closes_5d = []
    try:
        to_ts   = int(time.time())
        from_ts = to_ts - 7 * 86400
        curl = (
            f"{_FINNHUB_BASE}/stock/candle?symbol={urllib.parse.quote(symbol)}"
            f"&resolution=D&from={from_ts}&to={to_ts}&token={_FINNHUB_TOKEN}"
        )
        creq = urllib.request.Request(curl, headers={"Accept": "application/json"})
        with urllib.request.urlopen(creq, timeout=FETCH_TIMEOUT) as cr:
            cd = json.loads(cr.read().decode())
        if cd.get("s") == "ok":
            closes_5d = [round(c, 2) for c in cd.get("c", [])[-5:]]
    except Exception:
        pass

    return {
        "symbol":     symbol,
        "name":       "",
        "price":      price,
        "prev_close": prev,
        "change_pct": change_pct,
        "day_high":   d.get("h"),
        "day_low":    d.get("l"),
        "volume":     None,
        "w52_high":   d.get("h"),   # Finnhub quote doesn't include 52w; scorer will fill
        "w52_low":    d.get("l"),
        "closes_5d":  closes_5d,
        "source":     "finnhub",
    }


def fetch_chart(symbol: str) -> dict:
    """
    Fetch price data for a symbol.
    - Indexes (starting with ^): Yahoo Finance only.
    - Stocks: Finnhub first, Yahoo as fallback.
    """
    if symbol.startswith("^") or not _FINNHUB_TOKEN:
        return _fetch_yahoo_chart(symbol)
    try:
        return _fetch_finnhub_quote(symbol)
    except Exception:
        return _fetch_yahoo_chart(symbol)


def _fetch_finnhub_news(symbol: str) -> list:
    """Finnhub company news — structured, ticker-specific, no query collision."""
    to_dt   = date.today()
    from_dt = to_dt - timedelta(days=3)
    url = (
        f"{_FINNHUB_BASE}/company-news"
        f"?symbol={urllib.parse.quote(symbol)}"
        f"&from={from_dt.isoformat()}&to={to_dt.isoformat()}"
        f"&token={_FINNHUB_TOKEN}"
    )
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as resp:
        items = json.loads(resp.read().decode())
    now = time.time()
    result = []
    for n in (items or [])[:5]:
        age_h = round((now - n.get("datetime", 0)) / 3600, 1)
        result.append({
            "title":     n.get("headline", ""),
            "publisher": n.get("source", ""),
            "age_h":     age_h,
        })
    return result


def _fetch_yahoo_news(symbol: str) -> list:
    """Yahoo Finance news search — fallback when Finnhub news fails."""
    url = (
        f"https://query2.finance.yahoo.com/v1/finance/search"
        f"?q={urllib.parse.quote(symbol)}&newsCount=5&quotesCount=0"
    )
    raw = _fetch(url)
    d = json.loads(raw)
    now = time.time()
    items = []
    for n in d.get("news", []):
        age_h = round((now - n.get("providerPublishTime", 0)) / 3600, 1)
        items.append({
            "title":     n.get("title", ""),
            "publisher": n.get("publisher", ""),
            "age_h":     age_h,
        })
    return items


def fetch_ticker_news(symbol: str) -> list:
    """
    Fetch recent news for a stock ticker.
    Finnhub first (structured, no query collisions), Yahoo as fallback.
    """
    if not _FINNHUB_TOKEN:
        return _fetch_yahoo_news(symbol)
    try:
        return _fetch_finnhub_news(symbol)
    except Exception:
        return _fetch_yahoo_news(symbol)


def fetch_reddit(subreddit: str) -> list:
    url = f"https://www.reddit.com/r/{subreddit}/new.json?limit=100"
    raw = _fetch(url)
    d = json.loads(raw)
    now = time.time()
    posts = []
    for child in d.get("data", {}).get("children", []):
        p = child["data"]
        age_h = (now - p.get("created_utc", 0)) / 3600
        if age_h > REDDIT_WINDOW_H:
            continue
        posts.append({
            "title":    p.get("title", ""),
            "score":    p.get("score", 0),
            "comments": p.get("num_comments", 0),
            "age_h":    round(age_h, 1),
            "sub":      subreddit,
        })
    return posts


def fetch_gnews(query: str) -> list:
    q = urllib.parse.quote(query)
    url = f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en"
    raw = _fetch(url)
    root = ET.fromstring(raw)
    channel = root.find("channel")
    if channel is None:
        return []
    now = time.time()
    items = []
    for item in channel.findall("item"):
        pub = item.findtext("pubDate", "")
        try:
            age_h = (now - parsedate_to_datetime(pub).timestamp()) / 3600
        except Exception:
            age_h = 999.0
        if age_h > GNEWS_WINDOW_H:
            continue
        items.append({
            "title": item.findtext("title", ""),
            "age_h": round(age_h, 1),
            "query": query,
        })
    return items


# ---------------------------------------------------------------------------
# Ticker extraction
# ---------------------------------------------------------------------------

def _extract_tickers(texts: list) -> dict:
    """
    Extract ticker mentions from text. Returns {ticker: score} sorted by score.
    $TICKER pattern scores 3x vs bare TICKER pattern.
    Filters out skip words and tickers already in CORE_WATCHLIST.
    """
    mentions: dict = {}
    core_set = set(CORE_WATCHLIST)

    for text in texts:
        for m in re.finditer(r"\$([A-Z]{1,5})\b", text):
            t = m.group(1)
            if t not in SKIP_WORDS and t not in core_set:
                mentions[t] = mentions.get(t, 0) + 3
        for m in re.finditer(r"\b([A-Z]{2,5})\b", text):
            t = m.group(1)
            if t not in SKIP_WORDS and t not in core_set:
                mentions[t] = mentions.get(t, 0) + 1

    return dict(sorted(mentions.items(), key=lambda x: -x[1]))


# ---------------------------------------------------------------------------
# Two-pass orchestration
# ---------------------------------------------------------------------------

def _run_parallel(tasks: list, dispatch_fn) -> tuple:
    """Run tasks in parallel, return (results_list, errors_list)."""
    results = []
    errors = []
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        fmap = {ex.submit(dispatch_fn, kind, arg): (kind, arg) for kind, arg in tasks}
        for future in as_completed(fmap):
            kind, arg = fmap[future]
            try:
                results.append(future.result())
            except Exception as e:
                errors.append((kind, arg, str(e)))
    return results, errors


def _pass1_social():
    tasks = (
        [("reddit", s) for s in SUBREDDITS] +
        [("gnews",  q) for q in NEWS_QUERIES]
    )

    def dispatch(kind, arg):
        if kind == "reddit": return kind, arg, fetch_reddit(arg)
        return kind, arg, fetch_gnews(arg)

    reddit_posts, gnews_items, errors = [], [], []
    raw_results, errs = _run_parallel(tasks, dispatch)
    errors.extend(errs)

    for kind, arg, data in raw_results:
        if kind == "reddit":
            reddit_posts.extend(data)
        else:
            gnews_items.extend(data)

    return reddit_posts, gnews_items, errors


def _pass2_market(full_watchlist: list):
    tasks = (
        [("chart", s) for s in INDEXES + full_watchlist] +
        [("news",  s) for s in full_watchlist]
    )

    def dispatch(kind, sym):
        if kind == "chart": return kind, sym, fetch_chart(sym)
        return kind, sym, fetch_ticker_news(sym)

    index_data, ticker_data, ticker_news, errors = {}, {}, {}, []
    raw_results, errs = _run_parallel(tasks, dispatch)
    errors.extend(errs)

    for kind, sym, data in raw_results:
        if kind == "chart":
            (index_data if sym in INDEXES else ticker_data)[sym] = data
        else:
            ticker_news[sym] = data

    return index_data, ticker_data, ticker_news, errors


def run_prefetch() -> dict:
    t0 = time.time()

    print("  [prefetch] Pass 1: Reddit + Google News...", flush=True)
    reddit_posts, gnews_items, p1_errors = _pass1_social()

    all_texts = [p["title"] for p in reddit_posts] + [n["title"] for n in gnews_items]
    raw_mentions = _extract_tickers(all_texts)
    dynamic_tickers = list(raw_mentions.keys())[:MAX_DYNAMIC_TICKERS]

    print(
        f"  [prefetch] Discovered tickers: "
        f"{', '.join(dynamic_tickers[:10])}{'...' if len(dynamic_tickers) > 10 else ''}",
        flush=True,
    )

    full_watchlist = CORE_WATCHLIST + dynamic_tickers

    print(f"  [prefetch] Pass 2: Yahoo Finance for {len(full_watchlist)} tickers...", flush=True)
    index_data, ticker_data, ticker_news, p2_errors = _pass2_market(full_watchlist)

    # Filter dynamic tickers: remove those that errored or returned 0 price (invalid symbols)
    errored_syms = {sym for _, sym, _ in p2_errors}
    valid_dynamic = [
        t for t in dynamic_tickers
        if t not in errored_syms and ticker_data.get(t, {}).get("price", 0) > 0
    ]

    elapsed = round(time.time() - t0, 2)
    print(f"  [prefetch] Done in {elapsed}s — {len(CORE_WATCHLIST)} core + {len(valid_dynamic)} dynamic tickers", flush=True)

    return {
        "indexes":         index_data,
        "tickers":         ticker_data,
        "ticker_news":     ticker_news,
        "reddit_posts":    reddit_posts,
        "gnews_items":     gnews_items,
        "core_watchlist":  CORE_WATCHLIST,
        "dynamic_tickers": valid_dynamic,
        "ticker_mentions": raw_mentions,
        "errors":          p1_errors + p2_errors,
        "elapsed_s":       elapsed,
        "fetched_at":      datetime.now(tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
    }


# ---------------------------------------------------------------------------
# Formatter
# ---------------------------------------------------------------------------

def _vol(v) -> str:
    if not v: return "N/A"
    if v >= 1_000_000: return f"{v/1_000_000:.1f}M"
    if v >= 1_000:     return f"{v/1_000:.0f}K"
    return str(v)


def _pct(p) -> str:
    if p is None: return "  —  "
    return f"+{p:.2f}%" if p >= 0 else f"{p:.2f}%"


def format_prefetch(data: dict) -> str:
    lines = []
    fetched_at = data.get("fetched_at", "unknown")
    elapsed    = data.get("elapsed_s", 0)

    lines += [
        "╔══════════════════════════════════════════════════════════════╗",
        f"║  PRE-FETCHED MARKET DATA  {fetched_at:<35}║",
        f"║  Fetched in {elapsed:.2f}s  |  Finnhub · Polygon · Yahoo · Reddit      ║",
        "╚══════════════════════════════════════════════════════════════╝",
        "",
        "INSTRUCTION: Prices, volumes, news headlines, and Reddit posts below are",
        "already collected. Do NOT open a browser to re-fetch this data. Use it",
        "directly for synthesis. Only browse for data not present here (Twitter/X",
        "trends, SEC filings, analyst upgrades, Seeking Alpha commentary).",
        "",
    ]

    # --- Indexes ---
    lines.append("── MAJOR INDEXES ──────────────────────────────────────────────")
    for sym in INDEXES:
        d = data["indexes"].get(sym, {})
        name = INDEX_NAMES.get(sym, sym)
        price = d.get("price", "N/A")
        note = ""
        if sym == "^VIX":
            p = d.get("change_pct")
            if isinstance(p, float):
                note = "  → RISK-ON" if p < 0 else ("  → RISK-OFF" if p > 5 else "")
        lines.append(f"  {name:<18} {str(price):>10}  ({_pct(d.get('change_pct'))})  prev={d.get('prev_close','N/A')}{note}")
    lines.append("")

    # --- Ticker table ---
    all_tickers = data["core_watchlist"] + data.get("dynamic_tickers", [])
    tickers = data.get("tickers", {})

    lines.append("── TICKER PRICES ───────────────────────────────────────────────")
    lines.append(f"  {'SYM':<6} {'PRICE':>8} {'CHG%':>8} {'VOL':>8}  {'52W_HI':>8} {'52W_LO':>8}  5D")
    lines.append("  " + "-" * 72)

    for sym in all_tickers:
        d = tickers.get(sym)
        tag = " [trending]" if sym in data.get("dynamic_tickers", []) else ""
        if not d:
            lines.append(f"  {sym:<6}  [no data]{tag}")
            continue
        closes = [c for c in d.get("closes_5d", []) if c]
        if len(closes) >= 2:
            t5 = round((closes[-1] / closes[0] - 1) * 100, 1)
            trend = f"+{t5}%" if t5 >= 0 else f"{t5}%"
        else:
            trend = "N/A"
        lines.append(
            f"  {sym:<6} {d.get('price',0):>8.2f} {_pct(d.get('change_pct')):>8} "
            f"{_vol(d.get('volume')):>8}  "
            f"{(d.get('w52_high') or 0):>8.2f} {(d.get('w52_low') or 0):>8.2f}  {trend}{tag}"
        )
    lines.append("")

    # --- News per ticker (top 2 articles, last 48h) ---
    lines.append("── TICKER NEWS (Finnhub · Yahoo fallback) ──────────────────────")
    tnews = data.get("ticker_news", {})
    for sym in all_tickers:
        articles = [a for a in tnews.get(sym, []) if a.get("age_h", 999) <= 48][:2]
        for a in articles:
            lines.append(f"  [{sym:<5}] {a['title'][:75]}  ({a['age_h']}h, {a['publisher']})")
    lines.append("")

    # --- Reddit ---
    posts = data.get("reddit_posts", [])
    posts_sorted = sorted(posts, key=lambda p: -(p.get("score", 0) + p.get("comments", 0) * 0.5))

    # Mention counts using ticker_mentions from discovery pass
    mentions = data.get("ticker_mentions", {})
    # Also add core watchlist mentions from reddit text
    core_set = set(CORE_WATCHLIST)
    for p in posts:
        title = p.get("title", "")
        for m in re.finditer(r"\$([A-Z]{1,5})\b", title):
            t = m.group(1)
            if t in core_set:
                mentions[t] = mentions.get(t, 0) + 3
        for t in core_set:
            if re.search(r"\b" + t + r"\b", title):
                mentions[t] = mentions.get(t, 0) + 1

    top = sorted(mentions.items(), key=lambda x: -x[1])[:20]

    lines.append(f"── REDDIT (last {REDDIT_WINDOW_H}h, {len(posts)} posts across {len(SUBREDDITS)} subreddits) ──")
    lines.append(f"  Trending mentions: {', '.join(f'{t}({c}x)' for t,c in top)}")
    lines.append("")
    lines.append("  Top posts:")
    for p in posts_sorted[:15]:
        lines.append(
            f"  r/{p['sub']:<16} score={p['score']:<5} comments={p['comments']:<5} "
            f"[{p['age_h']}h]  {p['title'][:65]}"
        )
    lines.append("")

    # --- Google News ---
    gnews = data.get("gnews_items", [])
    by_query: dict = {}
    for item in gnews:
        by_query.setdefault(item["query"], []).append(item)

    lines.append(f"── GOOGLE NEWS (last {GNEWS_WINDOW_H}h) ─────────────────────────────────")
    for query in NEWS_QUERIES:
        items = sorted(by_query.get(query, []), key=lambda x: x["age_h"])
        if not items:
            continue
        lines.append(f"  [{query}]  ({len(items)} articles)")
        for item in items[:5]:
            lines.append(f"    • {item['title'][:75]}  ({item['age_h']}h ago)")
    lines.append("")

    # --- Errors/warnings ---
    errors = data.get("errors", [])
    if errors:
        lines.append(f"── PREFETCH WARNINGS ({len(errors)} sources failed) ───────────────────")
        for kind, arg, msg in errors[:10]:
            lines.append(f"  ! {kind}:{arg} — {msg[:80]}")
        lines.append("")

    lines.append("── END PRE-FETCHED DATA ────────────────────────────────────────")
    lines.append("")
    return "\n".join(lines)


def run_prefetch_formatted() -> str:
    return format_prefetch(run_prefetch())


if __name__ == "__main__":
    import sys
    print("Running market prefetch...\n")
    output = run_prefetch_formatted()
    print(output)
    print(f"\n[{len(output)} chars]", file=sys.stderr)

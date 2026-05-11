#!/usr/bin/env python3
"""
graham_scorer.py

Quantitative fundamental scorer for the stock_agents.py pipeline.
Runs between the market agent and finance agent.

Scoring (100 points total):
  Traditional Value   25pts  — P/E, P/B, EV/EBITDA (sector-relative)
  DCF Validation      20pts  — simplified FCF-based DCF, margin of safety
  Quality             30pts  — ROE, debt health, margins + Piotroski F-Score modifier
  Growth Consistency  15pts  — revenue growth consistency, FCF trend
  Momentum Overlay    10pts  — 52w position, 5-day trend, volume

Extras:
  Insider Flag        —      — SEC EDGAR Form 4 activity (last 30 days, best-effort)

Pre-filters (any failure = disqualified, stock not scored):
  - Positive ROE
  - Positive net profit margin
  - Avg daily volume >= 100k
  - No projected EPS decline >= 15% annually (analyst consensus)
  - Not in Financial Services or Real Estate sectors

Stdlib only — no third-party packages required.
"""

import http.cookiejar
import json
import os
import re
import threading
import time
import urllib.request
import urllib.parse
import urllib.error
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from typing import Optional

FETCH_TIMEOUT      = 15
MAX_WORKERS        = 20   # for non-rate-limited work (insider flags, EDGAR)
INTER_FETCH_DELAY  = 0.8  # seconds between sequential fundamentals fetches

# DCF assumptions — sector-specific discount and terminal growth rates
SECTOR_DCF = {
    "Utilities":               {"discount": 0.07, "terminal": 0.025},
    "Energy":                  {"discount": 0.10, "terminal": 0.025},
    "Industrials":             {"discount": 0.09, "terminal": 0.025},
    "Defense":                 {"discount": 0.09, "terminal": 0.025},
    "Healthcare":              {"discount": 0.10, "terminal": 0.030},
    "Technology":              {"discount": 0.12, "terminal": 0.030},
    "Communication Services":  {"discount": 0.11, "terminal": 0.030},
    "Consumer Cyclical":       {"discount": 0.11, "terminal": 0.025},
    "Consumer Defensive":      {"discount": 0.08, "terminal": 0.025},
    "Basic Materials":         {"discount": 0.10, "terminal": 0.025},
    "default":                 {"discount": 0.10, "terminal": 0.030},
}
DCF_YEARS = 5
DCF_GROWTH_CAP = 0.30   # raised from 0.20 — no longer penalises high-consensus growth names
DCF_GROWTH_FLOOR = -0.05

PRE_REVENUE_THRESHOLD = 1_000_000   # <$1M annual revenue = pre-revenue company


def get_dcf_params(sector: str) -> dict:
    """Return sector-specific DCF discount rate and terminal growth."""
    s = (sector or "").strip()
    for key, params in SECTOR_DCF.items():
        if key.lower() in s.lower():
            return params
    return SECTOR_DCF["default"]

EXCLUDED_SECTORS = {"Financial Services", "Real Estate"}

# Approximate sector P/E medians for relative valuation in Traditional Value
SECTOR_PE_MEDIANS = {
    "Technology": 28,
    "Healthcare": 22,
    "Consumer Cyclical": 18,
    "Consumer Defensive": 20,
    "Industrials": 18,
    "Basic Materials": 15,
    "Energy": 12,
    "Communication Services": 22,
    "Utilities": 18,
}
DEFAULT_PE_MEDIAN = 18

# Shared with market_prefetch — words that look like tickers but aren't
SKIP_WORDS = {
    "A", "I", "AI", "THE", "FOR", "AND", "OR", "BUT", "IN", "ON", "AT",
    "TO", "UP", "IT", "IS", "BE", "AS", "OF", "IF", "NO", "SO", "EV",
    "US", "GDP", "FED", "SEC", "IPO", "ETF", "CEO", "CFO", "CTO",
    "Q1", "Q2", "Q3", "Q4", "YOY", "QOQ", "ATH", "ATL", "EPS", "PE",
    "DD", "TA", "IV", "OI", "BUY", "SELL", "HOLD", "IMO", "YOLO",
    "WSB", "CAN", "NOW", "NEW", "ALL", "ARE", "HAS", "HAD", "NOT", "WAS",
    "HIT", "MAY", "OUT", "INC", "LLC", "LTD", "PLC", "EST", "EDT", "PST",
    "RE", "PR", "IR", "HR", "DO", "GO", "VS", "DCF", "ROE", "FCF",
}

_BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
_HEADERS = {"User-Agent": _BROWSER_UA, "Accept": "application/json,*/*"}

# LWPCookieJar can be saved/loaded so cookies survive across Python invocations
_CRUMB_CACHE  = "/tmp/hermes_yf_crumb.txt"
_COOKIE_CACHE = "/tmp/hermes_yf_cookies.lwp"
_FUND_CACHE_DIR = "/tmp/hermes_yf_cache"   # one JSON file per ticker, 24h TTL
_FUND_CACHE_TTL = 86_400                   # seconds

_FINNHUB_TOKEN = os.environ.get("FINNHUB_TOKEN", "")
_FINNHUB_BASE  = "https://finnhub.io/api/v1"

_FMP_TOKEN  = os.environ.get("FMP_API_KEY", "")
_FMP_BASE   = "https://financialmodelingprep.com/stable"

_POLYGON_TOKEN        = os.environ.get("POLYGON_API_KEY", "")
_POLYGON_BASE         = "https://api.polygon.io/v2"
_POLYGON_MIN_INTERVAL = 12.1          # 5 calls/min free tier → 1 call per 12s
_polygon_last_call    = 0.0
_polygon_lock         = threading.Lock()

_cookie_jar = http.cookiejar.LWPCookieJar(_COOKIE_CACHE)
try:
    _cookie_jar.load(ignore_discard=True, ignore_expires=True)
except Exception:
    pass

_opener     = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(_cookie_jar))
_crumb: Optional[str] = None
_crumb_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------

def _get_crumb() -> str:
    """
    Fetch and cache a Yahoo Finance API crumb. Thread-safe.
    Writes crumb to /tmp so repeated runs in the same session skip the network call.
    Retries on 429 with backoff.
    """
    global _crumb
    if _crumb:
        return _crumb
    with _crumb_lock:
        if _crumb:
            return _crumb

        # Try disk cache first (valid for ~1h in practice)
        try:
            import os
            if os.path.exists(_CRUMB_CACHE):
                age = time.time() - os.path.getmtime(_CRUMB_CACHE)
                if age < 3600:
                    with open(_CRUMB_CACHE) as f:
                        cached = f.read().strip()
                    if cached:
                        _crumb = cached
                        # Reload cookies — they may have been written after module import
                        try:
                            _cookie_jar.load(ignore_discard=True, ignore_expires=True)
                        except Exception:
                            pass
                        return _crumb
        except Exception:
            pass

        # Seed cookies from fc.yahoo.com (sets long-lived A1/GUC consent cookies)
        for attempt in range(3):
            try:
                _opener.open(
                    urllib.request.Request("https://fc.yahoo.com/", headers=_HEADERS),
                    timeout=10,
                )
                break
            except urllib.error.HTTPError as e:
                if e.code == 429 and attempt < 2:
                    time.sleep(3 * (attempt + 1))
                    continue
                break
            except Exception:
                break

        # Fetch the actual crumb
        for attempt in range(4):
            try:
                resp = _opener.open(
                    urllib.request.Request(
                        "https://query1.finance.yahoo.com/v1/test/getcrumb",
                        headers=_HEADERS,
                    ),
                    timeout=10,
                )
                _crumb = resp.read().decode()
                # Persist both crumb and cookies to disk for next invocation
                try:
                    with open(_CRUMB_CACHE, "w") as f:
                        f.write(_crumb)
                    _cookie_jar.save(ignore_discard=True, ignore_expires=True)
                except Exception:
                    pass
                return _crumb
            except urllib.error.HTTPError as e:
                if e.code == 429 and attempt < 3:
                    time.sleep(5 * (attempt + 1))
                    continue
                raise
    return _crumb


def _fetch(url: str, timeout: int = FETCH_TIMEOUT) -> bytes:
    """Fetch a URL using the shared cookie-aware opener (no crumb needed here)."""
    req = urllib.request.Request(url, headers=_HEADERS)
    with _opener.open(req, timeout=timeout) as resp:
        return resp.read()


def _fetch_api(url: str, timeout: int = FETCH_TIMEOUT, retries: int = 4) -> bytes:
    """Fetch a Yahoo Finance API URL with crumb auth and 429 retry backoff.
    Respects Retry-After header when present; otherwise uses exponential backoff."""
    crumb = _get_crumb()
    sep = "&" if "?" in url else "?"
    full = f"{url}{sep}crumb={urllib.parse.quote(crumb)}"
    req = urllib.request.Request(full, headers=_HEADERS)
    for attempt in range(retries):
        try:
            with _opener.open(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < retries - 1:
                retry_after = e.headers.get("Retry-After")
                wait = float(retry_after) if retry_after else (2 ** attempt + 2)
                time.sleep(wait)
                continue
            raise


def _get(d, *keys, default=None):
    """Safe nested dict/list access. Follows Yahoo Finance's {raw, fmt} pattern."""
    for k in keys:
        if isinstance(d, dict):
            d = d.get(k)
        elif isinstance(d, list) and isinstance(k, int):
            d = d[k] if k < len(d) else None
        else:
            return default
        if d is None:
            return default
    return d


def extract_tickers_from_text(text: str) -> list:
    """Pull probable ticker symbols from free-form agent output text."""
    found = {}
    for m in re.finditer(r"\$([A-Z]{1,5})\b", text):
        t = m.group(1)
        if t not in SKIP_WORDS:
            found[t] = found.get(t, 0) + 3
    for m in re.finditer(r"\b([A-Z]{2,5})\b", text):
        t = m.group(1)
        if t not in SKIP_WORDS:
            found[t] = found.get(t, 0) + 1
    return [t for t, _ in sorted(found.items(), key=lambda x: -x[1])]


# ---------------------------------------------------------------------------
# Data fetching
# ---------------------------------------------------------------------------

def fetch_fundamentals(ticker: str) -> Optional[dict]:
    """
    Fetch quoteSummary for all needed modules.
    Checks a 24h disk cache first — if valid, no API call is made.
    Sector/industry come from assetProfile (not quoteType).
    """
    import os
    os.makedirs(_FUND_CACHE_DIR, exist_ok=True)
    cache_path = os.path.join(_FUND_CACHE_DIR, f"{ticker}.json")

    # Return cached data if fresh
    try:
        if os.path.exists(cache_path):
            if time.time() - os.path.getmtime(cache_path) < _FUND_CACHE_TTL:
                with open(cache_path) as f:
                    return json.load(f)
    except Exception:
        pass

    modules = ",".join([
        "summaryDetail",
        "defaultKeyStatistics",
        "financialData",
        "earningsTrend",
        "incomeStatementHistory",
        "balanceSheetHistory",
        "cashflowStatementHistory",
        "quoteType",
        "assetProfile",
    ])
    url = (
        f"https://query2.finance.yahoo.com/v10/finance/quoteSummary/"
        f"{urllib.parse.quote(ticker)}?modules={modules}"
    )
    try:
        raw = _fetch_api(url)
        data = json.loads(raw)
        result = _get(data, "quoteSummary", "result")
        if not result or not isinstance(result, list):
            return None
        merged = {}
        for module in result:
            if isinstance(module, dict):
                merged.update(module)
        # Persist to cache
        try:
            with open(cache_path, "w") as f:
                json.dump(merged, f)
        except Exception:
            pass
        return merged
    except Exception:
        return None


def fetch_insider_flag(ticker: str) -> Optional[str]:
    """
    Check SEC EDGAR for Form 4 filings in the last 30 days.
    Returns:
      'buy'  — net open-market insider purchases > 1,000 shares
      'sell' — net open-market insider sales > 5,000 shares
      None   — no significant activity or check failed

    Transaction codes used:
      P = open-market purchase (bullish)
      S = open-market sale     (bearish)
      Ignored: A (award), F (tax withholding), M (option exercise), G (gift), etc.
    """
    try:
        end   = datetime.now(tz=timezone.utc).date()
        start = end - timedelta(days=30)
        q = urllib.parse.quote(f'"{ticker}"')
        # Search EDGAR full-text for Form 4 filings
        search_url = (
            f"https://efts.sec.gov/LATEST/search-index?q={q}"
            f"&forms=4&dateRange=custom"
            f"&startdt={start.isoformat()}&enddt={end.isoformat()}"
        )
        raw = _fetch(search_url, timeout=8)
        hits_data = json.loads(raw)
        hits = _get(hits_data, "hits", "hits") or []

        net_shares = 0
        for hit in hits[:20]:  # cap at 20 filings to avoid excessive parsing
            try:
                filing_url = _get(hit, "_source", "file_date")  # not the filing itself
                # Try to get transaction details from the entity search API
                cik_raw = _get(hit, "_source", "entity_id") or _get(hit, "_source", "period_of_report")
                accession = (_get(hit, "_id") or "").replace("-", "")
                if not accession:
                    continue
                # Fetch the actual Form 4 XML for transaction detail
                xml_url = f"https://www.sec.gov/Archives/edgar/data/{cik_raw}/{accession}.txt"
                # Use simpler: parse the nonDerivativeTable from EDGAR XBRL API
                period = _get(hit, "_source", "period_of_report") or ""
                trans_code = _get(hit, "_source", "transaction_code") or ""
                shares_str = _get(hit, "_source", "transaction_shares") or "0"
                try:
                    shares = float(str(shares_str).replace(",", ""))
                except (ValueError, TypeError):
                    shares = 0
                if trans_code == "P":
                    net_shares += shares
                elif trans_code in ("S", "S-1"):
                    net_shares -= shares
            except Exception:
                continue

        if net_shares > 1_000:
            return "buy"
        elif net_shares < -5_000:
            return "sell"
        # Fallback: if we detected filings but couldn't parse codes, check raw count
        total_hits = _get(hits_data, "hits", "total")
        if isinstance(total_hits, dict):
            count = total_hits.get("value", 0)
        elif isinstance(total_hits, int):
            count = total_hits
        else:
            count = 0
        # Without transaction detail, return None (don't flag ambiguous activity)
        return None
    except Exception:
        return None


def fetch_analyst_rec(ticker: str) -> Optional[dict]:
    """
    Fetch latest analyst recommendation consensus from Finnhub.
    Returns dict with keys: label, total, strongBuy, buy, hold, sell, strongSell
    Returns None if token is unset or request fails.

    Free tier: 60 calls/min — runs in parallel only for passed tickers.
    """
    if not _FINNHUB_TOKEN:
        return None
    try:
        url = (
            f"{_FINNHUB_BASE}/stock/recommendation"
            f"?symbol={urllib.parse.quote(ticker)}&token={_FINNHUB_TOKEN}"
        )
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode())
        if not data or not isinstance(data, list):
            return None
        latest = data[0]  # most recent month first
        sb = latest.get("strongBuy", 0)
        b  = latest.get("buy",       0)
        h  = latest.get("hold",      0)
        s  = latest.get("sell",      0)
        ss = latest.get("strongSell",0)
        total = sb + b + h + s + ss
        if total == 0:
            return None
        weighted = (sb * 2 + b * 1 + h * 0 + s * -1 + ss * -2) / total
        if weighted > 0.75:
            label = "Strong Buy"
        elif weighted > 0.25:
            label = "Buy"
        elif weighted > -0.25:
            label = "Hold"
        elif weighted > -0.75:
            label = "Sell"
        else:
            label = "Strong Sell"
        return {"label": label, "total": total,
                "strongBuy": sb, "buy": b, "hold": h, "sell": s, "strongSell": ss}
    except Exception:
        return None


def _fetch_stooq_price(ticker: str) -> Optional[dict]:
    """
    Fetch daily price history from Stooq (free, no key).
    Returns momentum dict compatible with prefetch_ticker format, or None.
    Used as first fallback when Yahoo Finance prefetch has no price data for a ticker.
    """
    try:
        url = f"https://stooq.com/q/d/l/?s={urllib.parse.quote(ticker.lower())}.us&i=d"
        req = urllib.request.Request(url, headers={"User-Agent": _BROWSER_UA})
        with urllib.request.urlopen(req, timeout=10) as resp:
            text = resp.read().decode("utf-8", errors="replace")
        lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip()]
        if len(lines) < 2 or "No data" in text or "Brak danych" in text:
            return None
        rows = []
        for line in lines[1:]:  # skip header: Date,Open,High,Low,Close,Volume
            parts = line.split(",")
            if len(parts) < 6:
                continue
            try:
                rows.append({
                    "high":   float(parts[2]),
                    "low":    float(parts[3]),
                    "close":  float(parts[4]),
                    "volume": int(float(parts[5])) if parts[5].strip() else 0,
                })
            except (ValueError, IndexError):
                continue
        if not rows:
            return None
        recent = rows[-252:]  # ~1 trading year
        return {
            "price":     rows[-1]["close"],
            "w52_high":  max(r["high"]  for r in recent),
            "w52_low":   min(r["low"]   for r in recent),
            "closes_5d": [r["close"] for r in rows[-5:]],
            "volume":    rows[-1]["volume"],
            "source":    "stooq",
        }
    except Exception:
        return None


def _fetch_polygon_price(ticker: str) -> Optional[dict]:
    """
    Fetch daily OHLCV bars from Polygon.io (free tier: 5 calls/min).
    Rate-limited to 12s between calls. Used as second fallback after Stooq.
    """
    if not _POLYGON_TOKEN:
        return None
    global _polygon_last_call
    with _polygon_lock:
        wait = _POLYGON_MIN_INTERVAL - (time.time() - _polygon_last_call)
        if wait > 0:
            time.sleep(wait)
        _polygon_last_call = time.time()
    try:
        end   = datetime.now(tz=timezone.utc).date()
        start = end - timedelta(days=380)
        url = (
            f"{_POLYGON_BASE}/aggs/ticker/{urllib.parse.quote(ticker)}"
            f"/range/1/day/{start.isoformat()}/{end.isoformat()}"
            f"?adjusted=true&sort=asc&limit=400&apiKey={_POLYGON_TOKEN}"
        )
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode())
        bars = data.get("results", [])
        if not bars:
            return None
        recent = bars[-252:]
        return {
            "price":     bars[-1]["c"],
            "w52_high":  max(r["h"] for r in recent),
            "w52_low":   min(r["l"] for r in recent),
            "closes_5d": [r["c"] for r in bars[-5:]],
            "volume":    int(bars[-1].get("v", 0)),
            "source":    "polygon",
        }
    except Exception:
        return None


def fetch_fmp_price_target(ticker: str) -> Optional[dict]:
    """
    Fetch analyst price target consensus from Financial Modeling Prep.
    Free tier: 250 calls/day — runs in parallel only for passed tickers.
    Returns dict with mean, high, low target prices, or None.
    """
    if not _FMP_TOKEN:
        return None
    try:
        url = (
            f"{_FMP_BASE}/price-target-consensus"
            f"?symbol={urllib.parse.quote(ticker)}&apikey={_FMP_TOKEN}"
        )
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode())
        if not data or not isinstance(data, list):
            return None
        rec  = data[0]
        mean = rec.get("targetConsensus") or rec.get("targetMean")
        high = rec.get("targetHigh")
        low  = rec.get("targetLow")
        if not mean:
            return None
        return {"mean": float(mean), "high": float(high) if high else None,
                "low": float(low) if low else None}
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Pre-filters
# ---------------------------------------------------------------------------

def _is_pre_revenue(data: dict) -> bool:
    """True if annual revenue < $1M — company is pre-commercialisation."""
    rev = _get(data, "financialData", "totalRevenue", "raw") or 0
    return rev < PRE_REVENUE_THRESHOLD


def apply_filters(
    ticker: str,
    data: dict,
    prefetch_volume: Optional[float],
) -> tuple:
    """
    Returns (disqualify_reason: str|None, pre_revenue: bool).
    Pre-revenue companies pass filters but are scored on Quality+Momentum only (max 40pts).
    """
    sector = _get(data, "assetProfile", "sector") or ""
    if sector in EXCLUDED_SECTORS:
        return f"excluded sector ({sector})", False

    # Pre-revenue path: bypass financial filters, score Quality+Momentum only
    if _is_pre_revenue(data):
        if prefetch_volume is not None and prefetch_volume < 100_000:
            return f"low volume ({prefetch_volume:,.0f})", False
        return None, True   # passes, flagged pre-revenue

    roe = _get(data, "financialData", "returnOnEquity", "raw")
    if roe is not None and roe <= 0:
        return f"negative ROE ({roe:.1%})", False

    net_margin = _get(data, "financialData", "profitMargins", "raw")
    if net_margin is not None and net_margin <= 0:
        return f"negative net margin ({net_margin:.1%})", False

    if prefetch_volume is not None and prefetch_volume < 100_000:
        return f"low volume ({prefetch_volume:,.0f})", False

    # Analyst EPS decline filter — check +1y and +5y trend periods
    trends = _get(data, "earningsTrend", "trend") or []
    for t in trends:
        period = _get(t, "period") or ""
        if period in ("+1y", "+5y"):
            eps_growth = _get(t, "earningsEstimate", "growth", "raw")
            if eps_growth is not None and eps_growth <= -0.15:
                return f"projected EPS decline {eps_growth:.1%}/yr (analyst consensus)", False

    return None, False


# ---------------------------------------------------------------------------
# Scoring: Traditional Value (25 pts)
# ---------------------------------------------------------------------------

def score_traditional_value(data: dict) -> tuple:
    details = {}
    total = 0

    sector = _get(data, "assetProfile", "sector") or ""
    pe_median = SECTOR_PE_MEDIANS.get(sector, DEFAULT_PE_MEDIAN)

    # P/E — 10pts, scored relative to sector median
    pe = _get(data, "summaryDetail", "trailingPE", "raw")
    if pe and pe > 0:
        ratio = pe / pe_median
        if ratio < 0.50:   pts = 10
        elif ratio < 0.70: pts = 8
        elif ratio < 0.90: pts = 6
        elif ratio < 1.10: pts = 4
        elif ratio < 1.40: pts = 2
        else:              pts = 0
        details["pe"] = f"{pe:.1f}x (sector ~{pe_median}x)"
    else:
        pts = 0
        details["pe"] = "N/A"
    total += pts

    # P/B — 8pts
    pb = _get(data, "summaryDetail", "priceToBook", "raw")
    if pb is not None:
        if pb < 1.0:   pts = 8
        elif pb < 1.5: pts = 6
        elif pb < 2.5: pts = 4
        elif pb < 4.0: pts = 2
        else:          pts = 0
        details["pb"] = f"{pb:.2f}x"
    else:
        pts = 0
        details["pb"] = "N/A"
    total += pts

    # EV/EBITDA — 7pts
    ev_ebitda = _get(data, "defaultKeyStatistics", "enterpriseToEbitda", "raw")
    if ev_ebitda and ev_ebitda > 0:
        if ev_ebitda < 8:    pts = 7
        elif ev_ebitda < 12: pts = 5
        elif ev_ebitda < 16: pts = 3
        elif ev_ebitda < 20: pts = 1
        else:                pts = 0
        details["ev_ebitda"] = f"{ev_ebitda:.1f}x"
    else:
        pts = 0
        details["ev_ebitda"] = "N/A"
    total += pts

    return min(total, 25), details


# ---------------------------------------------------------------------------
# Scoring: DCF Validation (20 pts)
# ---------------------------------------------------------------------------

def score_dcf(data: dict) -> tuple:
    details = {}

    fcf = _get(data, "financialData", "freeCashflow", "raw")
    shares = _get(data, "defaultKeyStatistics", "sharesOutstanding", "raw")
    price = _get(data, "financialData", "currentPrice", "raw")

    if not (fcf and shares and price and shares > 0 and fcf > 0):
        details["dcf"] = "insufficient data (negative/missing FCF or price)"
        return 0, details

    fcf_per_share = fcf / shares

    # Sector-specific discount and terminal growth rates
    sector = _get(data, "assetProfile", "sector") or ""
    dcf_params = get_dcf_params(sector)
    discount_rate  = dcf_params["discount"]
    terminal_growth = dcf_params["terminal"]

    # Use analyst revenue growth as a proxy for FCF growth; clamp to reasonable bounds
    raw_growth = _get(data, "financialData", "revenueGrowth", "raw") or 0.05
    growth = max(min(raw_growth, DCF_GROWTH_CAP), DCF_GROWTH_FLOOR)

    # 5-year DCF
    pv = 0.0
    cf = fcf_per_share
    for yr in range(1, DCF_YEARS + 1):
        cf *= (1 + growth)
        pv += cf / ((1 + discount_rate) ** yr)

    # Terminal value (Gordon Growth)
    terminal_cf = cf * (1 + terminal_growth)
    terminal_value = terminal_cf / (discount_rate - terminal_growth)
    pv += terminal_value / ((1 + discount_rate) ** DCF_YEARS)

    margin_of_safety = (pv - price) / pv if pv > 0 else -1.0

    details["intrinsic"]   = f"${pv:.2f}"
    details["price"]       = f"${price:.2f}"
    details["mos"]         = f"{margin_of_safety:.1%}"
    details["fcf_ps"]      = f"${fcf_per_share:.2f}"
    details["growth_used"] = f"{growth:.1%} (capped from {raw_growth:.1%})" if growth != raw_growth else f"{growth:.1%}"
    details["discount"]    = f"{discount_rate:.0%} ({sector or 'default'})"

    if margin_of_safety > 0.40:   pts = 20
    elif margin_of_safety > 0.30: pts = 16
    elif margin_of_safety > 0.20: pts = 12
    elif margin_of_safety > 0.10: pts = 8
    elif margin_of_safety > 0.00: pts = 4
    else:                          pts = 0

    return pts, details


# ---------------------------------------------------------------------------
# Scoring: Piotroski F-Score (embedded in Quality)
# ---------------------------------------------------------------------------

def _piotroski(data: dict) -> tuple:
    """
    9-point binary checklist: profitability (4), leverage/liquidity (3), efficiency (2).
    Returns (score 0-9, detail dict).
    """
    income  = _get(data, "incomeStatementHistory",  "incomeStatementHistory")  or []
    balance = _get(data, "balanceSheetHistory",      "balanceSheetHistory")     or []
    cashflow = _get(data, "cashflowStatementHistory", "cashflowStatementHistory") or []

    if len(income) < 2 or len(balance) < 2:
        return 0, {"error": "insufficient annual history"}

    ci, pi = income[0],  income[1]   # current / prior income statement
    cb, pb = balance[0], balance[1]  # current / prior balance sheet
    cc     = cashflow[0] if cashflow else {}

    ta_c = _get(cb, "totalAssets", "raw") or 0
    ta_p = _get(pb, "totalAssets", "raw") or 0
    if not ta_c or not ta_p:
        return 0, {"error": "missing total assets"}

    score = 0
    checks = {}

    # Profitability
    ni_c   = _get(ci, "netIncome",   "raw") or 0
    ni_p   = _get(pi, "netIncome",   "raw") or 0
    ocf    = _get(cc, "totalCashFromOperatingActivities", "raw") or 0
    roa_c  = ni_c / ta_c
    roa_p  = ni_p / ta_p

    p1 = 1 if roa_c > 0 else 0;  score += p1; checks["ROA>0"] = p1
    p2 = 1 if ocf   > 0 else 0;  score += p2; checks["OCF>0"] = p2
    p3 = 1 if roa_c > roa_p else 0; score += p3; checks["ΔROA>0"] = p3
    # Accruals: cash earnings exceed reported earnings
    p4 = 1 if ta_c and (ocf / ta_c) > roa_c else 0
    score += p4; checks["accruals_ok"] = p4

    # Leverage / Liquidity
    ltd_c  = _get(cb, "longTermDebt", "raw") or 0
    ltd_p  = _get(pb, "longTermDebt", "raw") or 0
    lev_c  = ltd_c / ta_c
    lev_p  = ltd_p / ta_p
    p5 = 1 if lev_c < lev_p else 0; score += p5; checks["Δleverage<0"] = p5

    tca_c  = _get(cb, "totalCurrentAssets",      "raw") or 0
    tcl_c  = _get(cb, "totalCurrentLiabilities", "raw") or 1
    tca_p  = _get(pb, "totalCurrentAssets",      "raw") or 0
    tcl_p  = _get(pb, "totalCurrentLiabilities", "raw") or 1
    cr_c   = tca_c / tcl_c
    cr_p   = tca_p / tcl_p
    p6 = 1 if cr_c > cr_p else 0; score += p6; checks["ΔCR>0"] = p6

    # No new share dilution (allow 2% tolerance for stock-based comp)
    sh_c = _get(cb, "commonStock", "raw") or _get(data, "defaultKeyStatistics", "sharesOutstanding", "raw") or 0
    sh_p = _get(pb, "commonStock", "raw") or sh_c
    p7 = 1 if sh_c <= sh_p * 1.02 else 0; score += p7; checks["no_dilution"] = p7

    # Operating Efficiency
    rev_c = _get(ci, "totalRevenue", "raw") or 0
    rev_p = _get(pi, "totalRevenue", "raw") or 0
    gp_c  = _get(ci, "grossProfit",  "raw") or 0
    gp_p  = _get(pi, "grossProfit",  "raw") or 0

    gm_c = gp_c / rev_c if rev_c else 0
    gm_p = gp_p / rev_p if rev_p else 0
    p8 = 1 if gm_c > gm_p else 0; score += p8; checks["Δgross_margin>0"] = p8

    at_c = rev_c / ta_c if ta_c else 0
    at_p = rev_p / ta_p if ta_p else 0
    p9 = 1 if at_c > at_p else 0; score += p9; checks["Δasset_turnover>0"] = p9

    return score, checks


# ---------------------------------------------------------------------------
# Scoring: Quality (30 pts)
# ---------------------------------------------------------------------------

def score_quality(data: dict) -> tuple:
    details = {}
    total = 0

    # ROE — 10pts
    roe = _get(data, "financialData", "returnOnEquity", "raw")
    if roe is not None:
        if roe > 0.25:   pts = 10
        elif roe > 0.18: pts = 8
        elif roe > 0.12: pts = 6
        elif roe > 0.07: pts = 4
        elif roe > 0:    pts = 2
        else:            pts = 0
        details["roe"] = f"{roe:.1%}"
    else:
        pts = 0
        details["roe"] = "N/A"
    total += pts

    # Debt health — 10pts split between D/E (5) and current ratio (5)
    # Yahoo Finance returns debtToEquity as a percentage (e.g. 84.5 = 0.845 ratio)
    de_raw = _get(data, "financialData", "debtToEquity", "raw")
    if de_raw is not None:
        de = de_raw / 100
        if de < 0.30:   de_pts = 5
        elif de < 0.60: de_pts = 4
        elif de < 1.00: de_pts = 3
        elif de < 1.50: de_pts = 2
        elif de < 2.00: de_pts = 1
        else:           de_pts = 0
        details["de"] = f"{de:.2f}x"
    else:
        de_pts = 0
        details["de"] = "N/A"

    cr = _get(data, "financialData", "currentRatio", "raw")
    if cr is not None:
        if cr > 2.0:   cr_pts = 5
        elif cr > 1.5: cr_pts = 4
        elif cr > 1.2: cr_pts = 3
        elif cr > 1.0: cr_pts = 2
        elif cr > 0.8: cr_pts = 1
        else:          cr_pts = 0
        details["current_ratio"] = f"{cr:.2f}x"
    else:
        cr_pts = 0
        details["current_ratio"] = "N/A"

    total += de_pts + cr_pts

    # Margins — 10pts split net margin (5) + operating margin (5)
    net_m = _get(data, "financialData", "profitMargins", "raw")
    if net_m is not None:
        if net_m > 0.20:   nm_pts = 5
        elif net_m > 0.12: nm_pts = 4
        elif net_m > 0.07: nm_pts = 3
        elif net_m > 0.03: nm_pts = 2
        elif net_m > 0:    nm_pts = 1
        else:              nm_pts = 0
        details["net_margin"] = f"{net_m:.1%}"
    else:
        nm_pts = 0
        details["net_margin"] = "N/A"

    op_m = _get(data, "financialData", "operatingMargins", "raw")
    if op_m is not None:
        if op_m > 0.25:   om_pts = 5
        elif op_m > 0.18: om_pts = 4
        elif op_m > 0.12: om_pts = 3
        elif op_m > 0.07: om_pts = 2
        elif op_m > 0:    om_pts = 1
        else:             om_pts = 0
        details["op_margin"] = f"{op_m:.1%}"
    else:
        om_pts = 0
        details["op_margin"] = "N/A"

    total += nm_pts + om_pts

    # Piotroski modifier: +3 for strong (7-9), +1 for average (5-6), -3 for weak (0-2)
    f_score, _ = _piotroski(data)
    details["piotroski"] = f"{f_score}/9"

    if f_score >= 7:   modifier = 3
    elif f_score >= 5: modifier = 1
    elif f_score >= 3: modifier = 0
    else:              modifier = -3

    total = max(0, total + modifier)
    return min(total, 30), details


# ---------------------------------------------------------------------------
# Scoring: Growth Consistency (15 pts)
# ---------------------------------------------------------------------------

def score_growth(data: dict) -> tuple:
    details = {}
    total = 0

    income   = _get(data, "incomeStatementHistory",  "incomeStatementHistory")  or []
    cashflow = _get(data, "cashflowStatementHistory", "cashflowStatementHistory") or []

    # Revenue consistency — 10pts
    revenues = []
    for stmt in income[:4]:
        rev = _get(stmt, "totalRevenue", "raw")
        if rev:
            revenues.append(rev)

    if len(revenues) >= 3:
        revenues = list(reversed(revenues))  # oldest → newest
        rates = [(revenues[i] / revenues[i - 1] - 1) for i in range(1, len(revenues))]
        pos   = sum(1 for g in rates if g > 0)
        avg_g = sum(rates) / len(rates)

        details["rev_growth_rates"] = [f"{g:.1%}" for g in rates]
        details["avg_rev_growth"]   = f"{avg_g:.1%}"

        if pos == len(rates) and avg_g > 0.10:   pts = 10
        elif pos == len(rates) and avg_g > 0.05: pts = 8
        elif pos >= len(rates) - 1 and avg_g > 0.03: pts = 6
        elif pos >= len(rates) - 1:              pts = 4
        elif pos > 0:                            pts = 2
        else:                                    pts = 0
    else:
        pts = 0
        details["revenue"] = "insufficient history"
    total += pts

    # FCF trend — 5pts
    fcf_vals = []
    for cf in cashflow[:4]:
        ocf   = _get(cf, "totalCashFromOperatingActivities", "raw") or 0
        capex = abs(_get(cf, "capitalExpenditures", "raw") or 0)
        fcf_vals.append(ocf - capex)

    if fcf_vals:
        fcf_vals = list(reversed(fcf_vals))  # oldest → newest
        all_pos  = all(f > 0 for f in fcf_vals)
        growing  = len(fcf_vals) >= 2 and fcf_vals[-1] > fcf_vals[0]

        def _fmt(v):
            if abs(v) >= 1e9: return f"${v/1e9:.1f}B"
            return f"${v/1e6:.0f}M"

        details["fcf_trend"] = [_fmt(v) for v in fcf_vals]

        if all_pos and growing:   pts = 5
        elif all_pos:             pts = 3
        elif fcf_vals[-1] > 0:   pts = 2
        else:                    pts = 0
    else:
        pts = 0
        details["fcf"] = "no data"
    total += pts

    return min(total, 15), details


# ---------------------------------------------------------------------------
# Scoring: Momentum Overlay (10 pts)
# ---------------------------------------------------------------------------

def score_momentum(prefetch_ticker: Optional[dict]) -> tuple:
    if not prefetch_ticker:
        return 0, {"error": "no prefetch data"}

    details = {}
    total = 0

    price    = prefetch_ticker.get("price", 0)
    w52_high = prefetch_ticker.get("w52_high")
    w52_low  = prefetch_ticker.get("w52_low")
    volume   = prefetch_ticker.get("volume", 0)
    closes   = [c for c in prefetch_ticker.get("closes_5d", []) if c]

    # 52-week position — 6pts
    # Sweet spot for value+momentum convergence: 60-85% of 52w high
    if price and w52_high and w52_low and w52_high > w52_low:
        pct_hi = price / w52_high
        details["pct_of_52w_high"] = f"{pct_hi:.1%}"

        if pct_hi < 0.60:   pts = 3   # steep discount — possible falling knife
        elif pct_hi < 0.75: pts = 6   # deep value zone
        elif pct_hi < 0.85: pts = 5   # value zone
        elif pct_hi < 0.92: pts = 3   # approaching highs
        else:               pts = 1   # near 52w high, less value opportunity
    else:
        pts = 0
        details["52w"] = "N/A"
    total += pts

    # 5-day price trend — 2pts
    if len(closes) >= 2:
        trend = (closes[-1] / closes[0] - 1)
        details["5d_trend"] = f"{trend:+.1%}"
        total += 2 if trend > 0 else 0

    # Volume — 2pts (>500k as proxy for healthy trading activity)
    if volume:
        details["volume"] = f"{volume:,}"
        total += 2 if volume > 500_000 else (1 if volume > 100_000 else 0)

    return min(total, 10), details


# ---------------------------------------------------------------------------
# Single-ticker scorer
# ---------------------------------------------------------------------------

def score_ticker(ticker: str, prefetch_data: Optional[dict] = None) -> dict:
    prefetch_ticker = None
    prefetch_volume = None
    if prefetch_data:
        prefetch_ticker = prefetch_data.get("tickers", {}).get(ticker)
        if prefetch_ticker:
            prefetch_volume = prefetch_ticker.get("volume")

    # Fill missing price/momentum data via Stooq then Polygon fallback
    if not prefetch_ticker or not prefetch_ticker.get("price"):
        fallback = _fetch_stooq_price(ticker) or _fetch_polygon_price(ticker)
        if fallback:
            if not prefetch_ticker:
                prefetch_ticker = fallback
            else:
                for k in ("price", "w52_high", "w52_low", "closes_5d", "volume"):
                    if not prefetch_ticker.get(k):
                        prefetch_ticker[k] = fallback.get(k)
            if prefetch_volume is None:
                prefetch_volume = prefetch_ticker.get("volume")

    result = {
        "ticker":             ticker,
        "name":               ticker,
        "sector":             "Unknown",
        "passed":             False,
        "disqualify_reason":  None,
        "total":              0,
        "components":         {},
        "insider_flag":       None,
        "price":              prefetch_ticker.get("price") if prefetch_ticker else None,
        "price_source":       prefetch_ticker.get("source", "prefetch") if prefetch_ticker else None,
        "error":              None,
    }

    data = fetch_fundamentals(ticker)
    if not data:
        result["error"] = "fetch failed"
        return result

    result["name"]   = _get(data, "quoteType", "longName")  or ticker
    result["sector"] = _get(data, "assetProfile", "sector")    or "Unknown"

    disqualify, pre_revenue = apply_filters(ticker, data, prefetch_volume)
    if disqualify:
        result["disqualify_reason"] = disqualify
        return result

    result["passed"]      = True
    result["pre_revenue"] = pre_revenue

    if pre_revenue:
        # Score only Quality (30pts) + Momentum (10pts) — Value/DCF/Growth require financials
        qual_score,   qual_details   = score_quality(data)
        mom_score,    mom_details    = score_momentum(prefetch_ticker)
        result["total"]       = qual_score + mom_score
        result["max_score"]   = 40
        result["components"]  = {
            "quality":  {"score": qual_score,  "max": 30, "details": qual_details},
            "momentum": {"score": mom_score,   "max": 10, "details": mom_details},
        }
    else:
        val_score,    val_details    = score_traditional_value(data)
        dcf_score,    dcf_details    = score_dcf(data)
        qual_score,   qual_details   = score_quality(data)
        growth_score, growth_details = score_growth(data)
        mom_score,    mom_details    = score_momentum(prefetch_ticker)
        result["total"]      = val_score + dcf_score + qual_score + growth_score + mom_score
        result["max_score"]  = 100
        result["components"] = {
            "traditional_value": {"score": val_score,    "max": 25, "details": val_details},
            "dcf":               {"score": dcf_score,    "max": 20, "details": dcf_details},
            "quality":           {"score": qual_score,   "max": 30, "details": qual_details},
            "growth":            {"score": growth_score, "max": 15, "details": growth_details},
            "momentum":          {"score": mom_score,    "max": 10, "details": mom_details},
        }

    return result


# ---------------------------------------------------------------------------
# Batch scorer
# ---------------------------------------------------------------------------

def run_graham_scorer(
    tickers: list,
    prefetch_data: Optional[dict] = None,
    fetch_insider: bool = True,
    max_tickers: int = 50,
) -> list:
    """
    Score a list of tickers in parallel.
    Returns results sorted by total score descending.
    """
    unique = list(dict.fromkeys(t.upper().strip() for t in tickers if t))[:max_tickers]

    # Sequential with a small delay — avoids concurrent request pressure on Yahoo Finance.
    # 30 tickers × 0.8s ≈ 24s, acceptable for a daily pipeline.
    # Cached tickers (hit within 24h) return instantly, so the delay only applies to misses.
    results = []
    for i, ticker in enumerate(unique):
        try:
            results.append(score_ticker(ticker, prefetch_data))
        except Exception as e:
            results.append({
                "ticker": ticker, "name": ticker, "sector": "Unknown",
                "passed": False, "disqualify_reason": None,
                "total": 0, "components": {}, "insider_flag": None,
                "error": str(e),
            })
        if i < len(unique) - 1:
            time.sleep(INTER_FETCH_DELAY)

    passed = [r for r in results if r.get("passed")]

    # Insider flags, analyst recs, FMP price targets — best-effort, parallel, passed tickers only
    with ThreadPoolExecutor(max_workers=10) as ex:
        ifutures = {ex.submit(fetch_insider_flag,    r["ticker"]): r for r in passed} if fetch_insider else {}
        afutures = {ex.submit(fetch_analyst_rec,     r["ticker"]): r for r in passed}
        pfutures = {ex.submit(fetch_fmp_price_target,r["ticker"]): r for r in passed}

        all_futures = {**ifutures, **afutures, **pfutures}
        for future in as_completed(all_futures):
            r_insider = ifutures.get(future)
            r_analyst = afutures.get(future)
            r_pt      = pfutures.get(future)
            if r_insider is not None:
                try:
                    r_insider["insider_flag"] = future.result()
                except Exception:
                    r_insider["insider_flag"] = None
            if r_analyst is not None:
                try:
                    r_analyst["analyst_rec"] = future.result()
                except Exception:
                    r_analyst["analyst_rec"] = None
            if r_pt is not None:
                try:
                    r_pt["fmp_price_target"] = future.result()
                except Exception:
                    r_pt["fmp_price_target"] = None

    return sorted(results, key=lambda r: r.get("total", 0), reverse=True)


# ---------------------------------------------------------------------------
# Formatter — injected into the finance agent prompt
# ---------------------------------------------------------------------------

def format_graham_scores(results: list) -> str:
    lines = [
        "── GRAHAM FUNDAMENTAL SCORES ──────────────────────────────────────────",
        "  Framework: Value(25) + DCF(20) + Quality(30) + Growth(15) + Momentum(10) = 100pts",
        "  Pre-revenue companies (⚠️) scored on Quality+Momentum only (max 40pts)",
        "  DCF uses sector-specific discount rates (Utilities 7%, Tech 12%, default 10%)",
        "",
    ]

    passed  = [r for r in results if r.get("passed")]
    failed  = [r for r in results if not r.get("passed") and r.get("disqualify_reason")]
    errored = [r for r in results if r.get("error") and not r.get("passed") and not r.get("disqualify_reason")]

    analyst_available = any(r.get("analyst_rec") for r in results)

    if passed:
        lines.append("  SCORED (ranked by total):")
        analyst_hdr = f"  {'ANALYST':<14}" if analyst_available else ""
        lines.append(
            f"  {'TICKER':<7} {'SCORE':>7}  "
            f"{'VAL':>5} {'DCF':>4} {'QUAL':>5} {'GROW':>5} {'MOM':>4}  "
            f"{'INSIDER':>8}{analyst_hdr}  KEY METRICS"
        )
        lines.append("  " + "─" * (97 + (16 if analyst_available else 0)))

        for r in passed:
            c      = r.get("components", {})
            val    = c.get("traditional_value", {}).get("score", 0)
            dcf    = c.get("dcf",               {}).get("score", 0)
            qual   = c.get("quality",           {}).get("score", 0)
            grow   = c.get("growth",            {}).get("score", 0)
            mom    = c.get("momentum",          {}).get("score", 0)
            total  = r.get("total", 0)
            maxsc  = r.get("max_score", 100)
            pre_rev = r.get("pre_revenue", False)

            ins = r.get("insider_flag")
            if ins == "buy":
                insider_str = "★ BUY"
            elif ins == "sell":
                insider_str = "🔻SELL"
            else:
                insider_str = "—"

            rec = r.get("analyst_rec")
            if analyst_available:
                if rec:
                    analyst_str = f"  {rec['label']} ({rec['total']})"[:16].ljust(16)
                else:
                    analyst_str = f"  {'N/A':<14}"
            else:
                analyst_str = ""

            vd = c.get("traditional_value", {}).get("details", {})
            qd = c.get("quality",           {}).get("details", {})
            dd = c.get("dcf",               {}).get("details", {})

            pt    = r.get("fmp_price_target")
            price = r.get("price")
            pt_str = None
            if pt and pt.get("mean"):
                if price and price > 0:
                    upside = (pt["mean"] - price) / price
                    pt_str = f"PT:${pt['mean']:.0f}({upside:+.0%})"
                else:
                    pt_str = f"PT:${pt['mean']:.0f}"

            highlights = "  |  ".join(filter(None, [
                f"PE:{vd['pe']}"             if vd.get("pe")          and vd["pe"] != "N/A" else None,
                f"ROE:{qd['roe']}"           if qd.get("roe")         and qd["roe"] != "N/A" else None,
                f"MoS:{dd['mos']}"           if dd.get("mos")         and dd["mos"] != "N/A" else None,
                f"F-Score:{qd['piotroski']}" if qd.get("piotroski")   and "error" not in qd.get("piotroski","") else None,
                pt_str,
            ]))

            pre_rev_tag = " ⚠️PRE-REV" if pre_rev else ""
            score_str   = f"{total}/{maxsc}{pre_rev_tag}"

            lines.append(
                f"  {r['ticker']:<7} {score_str:>9}  "
                f"{val:>2}/25 {dcf:>2}/20 {qual:>2}/30 {grow:>2}/15 {mom:>2}/10  "
                f"{insider_str:>8}{analyst_str}  {highlights}"
            )

    lines.append("")

    if failed:
        lines.append("  FILTERED OUT (pre-screens):")
        for r in failed:
            lines.append(f"    {r['ticker']:<7} — {r['disqualify_reason']}")
        lines.append("")

    if errored:
        lines.append("  DATA ERRORS (scored as unavailable):")
        for r in errored:
            lines.append(f"    {r['ticker']:<7} — {r.get('error', 'unknown')}")
        lines.append("")

    lines += [
        "  GUIDANCE FOR FINANCE AGENT:",
        "    ≥70/100  — strong fundamental quality; prefer when macro/sector aligns",
        "    50–69    — acceptable; requires clear catalyst or strong macro rationale",
        "    <50      — use only with exceptional thesis; flag in the final card",
        "    ⚠️PRE-REV — scored out of 40 (Quality+Momentum only); factor in execution risk explicitly",
        "    ★ BUY   — net insider open-market purchases >1,000 shares (last 30 days); conviction signal",
        "    🔻 SELL — net insider open-market sales >5,000 shares (last 30 days); apply extra scrutiny",
        "    ANALYST — Finnhub consensus + analyst count; Strong Buy + high count = broad conviction",
        "    PT      — FMP consensus price target + implied upside; e.g. PT:$185(+23%)",
        "── END GRAHAM SCORES ───────────────────────────────────────────────────",
    ]

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI — standalone test
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import sys

    tickers = sys.argv[1:] if len(sys.argv) > 1 else [
        "PHM", "REGN", "DECK", "NEM", "SNA",   # Reddit's Sep top-5
        "LEN", "NVDA", "AAPL", "XOM",           # mix for comparison
    ]

    print(f"\nScoring {len(tickers)} tickers: {', '.join(tickers)}\n")
    results = run_graham_scorer(tickers, fetch_insider=True)

    print(format_graham_scores(results))
    print()

    # Verbose breakdown for top 3
    for r in results[:3]:
        if not r.get("passed"):
            continue
        print(f"\n{'='*60}")
        print(f"  {r['ticker']} — {r['name']} ({r['sector']})")
        print(f"  Total: {r['total']}/100")
        for comp, info in r["components"].items():
            print(f"  {comp:<20} {info['score']:>2}/{info['max']}  {info['details']}")
        print(f"  Insider flag: {r.get('insider_flag')}")

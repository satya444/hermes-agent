import json
import urllib.error
import urllib.request
import sys
import os
import concurrent.futures
from datetime import datetime

# ensure local imports work
sys.path.append("/home/hermes/.hermes/scripts")

from email_sender import send_email, send_html_email
from email_formatter import format_html_email
from market_prefetch import run_prefetch, format_prefetch
from graham_scorer import run_graham_scorer, format_graham_scores, extract_tickers_from_text
# debate_agents imported lazily inside run_stock_workflow() to avoid circular import
# (debate_agents.py also imports from stock_agents)

API_KEY = "local-hermes-key"
PICKS_HISTORY_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "picks_history.json")
WATCHLIST_PATH     = os.path.join(os.path.dirname(os.path.abspath(__file__)), "watchlist.json")
PORTFOLIO_PATH     = os.path.join(os.path.dirname(os.path.abspath(__file__)), "portfolio.json")
ACTIVE_PICKS_PATH  = os.path.join(os.path.dirname(os.path.abspath(__file__)), "active_picks.json")
REPORTS_DIR        = os.path.join(os.path.dirname(os.path.abspath(__file__)), "reports")

NUCLEAR_TICKERS = {"NXE","CCJ","UEC","DNN","LEU","OKLO","SMR","CEG","TLN","BWXT","URG","UUUU","EU"}

AGENTS = {
    "macro":   {"port": 9006, "model": "macro",   "temperature": 0.3},
    "sector":  {"port": 9007, "model": "sector",  "temperature": 0.3},
    "market":  {"port": 9002, "model": "market",  "temperature": 0.4},
    "finance": {"port": 9003, "model": "finance", "temperature": 0.3},
    "risk":    {"port": 9004, "model": "risk",    "temperature": 0.2},
    "writer":  {"port": 9005, "model": "writer",  "temperature": 0.4},
}


def call_agent(agent_name, prompt):
    cfg = AGENTS[agent_name]
    url = f"http://127.0.0.1:{cfg['port']}/v1/chat/completions"

    data = json.dumps({
        "model": cfg["model"],
        "messages": [{"role": "user", "content": prompt}],
        "temperature": cfg["temperature"],
    }).encode("utf-8")

    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "Authorization": f"Bearer {API_KEY}",
            "Content-Type": "application/json",
        }
    )

    with urllib.request.urlopen(req, timeout=1500) as response:
        res = json.loads(response.read().decode())
        return res["choices"][0]["message"]["content"]


def call_agent_safe(agent_name, prompt):
    """Wraps call_agent — on timeout or connection error returns a fallback string
    so the pipeline continues rather than crashing."""
    try:
        return call_agent(agent_name, prompt)
    except TimeoutError:
        msg = f"[{agent_name.upper()} AGENT TIMED OUT — no output available]"
        print(f"\n  WARNING: {agent_name} agent timed out", flush=True)
        return msg
    except urllib.error.URLError as exc:
        msg = f"[{agent_name.upper()} AGENT UNREACHABLE — {exc}]"
        print(f"\n  WARNING: {agent_name} agent unreachable: {exc}", flush=True)
        return msg
    except (KeyError, json.JSONDecodeError) as exc:
        msg = f"[{agent_name.upper()} AGENT MALFORMED RESPONSE — {exc}]"
        print(f"\n  WARNING: {agent_name} agent returned malformed response: {exc}", flush=True)
        return msg


def load_picks_history():
    if not os.path.exists(PICKS_HISTORY_PATH):
        return []
    with open(PICKS_HISTORY_PATH) as f:
        data = json.load(f)
    return data.get("picks", [])


def save_picks_history(finance_output):
    picks = load_picks_history()
    picks.append({
        "date": datetime.now().strftime("%Y-%m-%d"),
        "summary": finance_output[:1500],
    })
    picks = picks[-5:]  # keep last 5 days
    with open(PICKS_HISTORY_PATH, "w") as f:
        json.dump({"picks": picks}, f, indent=2)


def load_portfolio():
    if not os.path.exists(PORTFOLIO_PATH):
        return None
    with open(PORTFOLIO_PATH) as f:
        return json.load(f)


def fmt_portfolio_context(portfolio):
    if not portfolio:
        return "(No portfolio file found — position sizing is relative only.)"
    total = portfolio.get("estimated_total_invested", 0)
    held = set(portfolio.get("holdings", []))
    nuclear_held = sorted(held & NUCLEAR_TICKERS)
    other = sorted(held - NUCLEAR_TICKERS)
    lines = [
        f"Portfolio: ${total:,.0f} total.",
        f"Currently held ({len(held)} tickers):",
    ]
    if nuclear_held:
        lines.append(f"  Nuclear/uranium: {', '.join(nuclear_held)}")
    for i in range(0, len(other), 10):
        lines.append(f"  {', '.join(other[i:i+10])}")
    if nuclear_held:
        lines.append(
            f"CONCENTRATION WARNING: nuclear/uranium already held — "
            f"{', '.join(nuclear_held)}. Do not add more unless macro thesis has materially changed."
        )
    return "\n".join(lines)


def extract_active_picks(finance_output, risk_output, date_str):
    """Call the finance agent to extract structured pick data from free-text outputs."""
    prompt = (
        f"Extract the stock picks from the outputs below into a JSON array.\n"
        f"Output ONLY valid JSON — no explanation, no markdown, no code fences.\n\n"
        f"Finance picks:\n{finance_output[:3000]}\n\n"
        f"Risk assessment:\n{risk_output[:3000]}\n\n"
        f"JSON format (one object per pick):\n"
        f'[\n  {{\n'
        f'    "ticker": "XXXX",\n'
        f'    "date": "{date_str}",\n'
        f'    "entry_low": <number or null>,\n'
        f'    "entry_high": <number or null>,\n'
        f'    "stop": <number or null>,\n'
        f'    "target_st": <number or null>,\n'
        f'    "target_lt": <number or null>,\n'
        f'    "conviction": <1-5 integer>,\n'
        f'    "risk_level": "Low|Medium|High|Speculative",\n'
        f'    "thesis": "<one sentence macro chain>"\n'
        f'  }}\n]'
    )
    try:
        raw = call_agent("finance", prompt)
        raw = raw.strip()
        # Strip accidental markdown fences
        if raw.startswith("```"):
            raw = raw.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
        picks = json.loads(raw)
        if isinstance(picks, list):
            with open(ACTIVE_PICKS_PATH, "w") as f:
                json.dump(picks, f, indent=2)
            print(f"  [active_picks] saved {len(picks)} picks", flush=True)
            return picks
    except Exception as e:
        print(f"  [active_picks] extraction failed: {e}", flush=True)
    return []


def save_daily_report(result, date_str):
    """Persist the full pipeline output to reports/YYYY-MM-DD.json."""
    os.makedirs(REPORTS_DIR, exist_ok=True)
    # Include structured picks if available
    picks = []
    if os.path.exists(ACTIVE_PICKS_PATH):
        try:
            with open(ACTIVE_PICKS_PATH) as f:
                picks = json.load(f)
        except Exception:
            pass
    report = {
        "date":         date_str,
        "generated_at": datetime.now().isoformat(),
        "final":        result.get("final", ""),
        "macro":        result.get("macro", ""),
        "sector":       result.get("sector", ""),
        "market":       result.get("market", ""),
        "finance":      result.get("finance", ""),
        "risk":         result.get("risk", ""),
        "picks":        picks,
    }
    path = os.path.join(REPORTS_DIR, f"{date_str}.json")
    with open(path, "w") as f:
        json.dump(report, f, indent=2)
    print(f"  [report] saved → {path}", flush=True)


def load_daily_report(date_str=None):
    """Load a daily report by date string or the most recent one."""
    if not os.path.exists(REPORTS_DIR):
        return None
    if date_str:
        path = os.path.join(REPORTS_DIR, f"{date_str}.json")
        if not os.path.exists(path):
            return None
        with open(path) as f:
            return json.load(f)
    files = sorted(f for f in os.listdir(REPORTS_DIR) if f.endswith(".json"))
    if not files:
        return None
    with open(os.path.join(REPORTS_DIR, files[-1])) as f:
        return json.load(f)


def format_prior_picks(picks):
    if not picks:
        return "No prior picks on record."
    lines = []
    for entry in picks[-2:]:  # last 2 days max to keep prompt concise
        lines.append(f"[{entry['date']}]\n{entry['summary']}")
    return "\n\n".join(lines)


def load_watchlist():
    with open(WATCHLIST_PATH) as f:
        return json.load(f)


def format_watchlist_for_prompt(watchlist):
    """Render the watchlist as a grouped readable block for injection into agent prompts.
    Drives entirely from the JSON — adding a new sector requires only a watchlist.json edit."""
    lines = []
    for category in watchlist.values():
        tickers = category.get("tickers", [])
        if tickers:
            ticker_str = ", ".join(e["ticker"] for e in tickers)
            lines.append(f"{category['label']}: {ticker_str}")
    return "\n".join(lines)


def flat_watchlist_tickers(watchlist):
    """Return all tickers across all sectors as a single comma-separated string."""
    return ", ".join(
        e["ticker"]
        for category in watchlist.values()
        for e in category.get("tickers", [])
    )


def run_stock_workflow(user_task):
    prior_picks = load_picks_history()
    prior_picks_context = format_prior_picks(prior_picks)

    watchlist = load_watchlist()
    watchlist_block = format_watchlist_for_prompt(watchlist)
    watchlist_flat = flat_watchlist_tickers(watchlist)

    # [1/6] Macro — no dependencies
    print("\n[1/6] Macro agent...\n", flush=True)
    macro_output = call_agent_safe(
        "macro",
        f"""User request:
{user_task}

Assess the current macro environment: geopolitical risks, war escalation signals, debt and rate environment.
Produce second-order chains and a macro risk scorecard.
Do NOT recommend stocks."""
    )

    # Prefetch runs before the parallel step so market_prompt can include it
    print("\n[PRE] Fetching market data (prices, news, Reddit, Google News)...\n", flush=True)
    prefetch_raw  = run_prefetch()
    prefetch_data = format_prefetch(prefetch_raw)

    # [2+3/6] Sector and Market — both depend only on macro_output, run concurrently
    print("\n[2+3/6] Sector and Market agents (parallel)...\n", flush=True)

    sector_prompt = f"""User request:
{user_task}

Macro context:
{macro_output}

Watch list:
{watchlist_block}

Assess every ticker in the watch list above.
For each ticker note price action, catalysts, and how the macro environment above specifically affects it.
Do NOT recommend stocks."""

    market_prompt = f"""User request:
{user_task}

Macro context:
{macro_output}

{prefetch_data}

Using the pre-fetched data above as your primary source: synthesize broad market conditions,
index moves, VIX sentiment, and sector snapshots. Identify trending stocks from the last 24 hours
with direction, strength, and catalyst — use the Reddit mentions and news headlines already provided.
Return at least 25 candidate tickers for the finance agent, including any dynamically discovered
tickers marked [trending] in the price table above.
For data not covered above (Twitter/X trends, SEC filings, analyst upgrades), use your browser.
Do NOT recommend stocks."""

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        sector_future = executor.submit(call_agent_safe, "sector", sector_prompt)
        market_future = executor.submit(call_agent_safe, "market", market_prompt)
        sector_output = sector_future.result()
        market_output = market_future.result()

    # [3.5/6] Graham scorer — runs on all prefetch tickers + market agent candidates
    print("\n[3.5/6] Graham fundamental scorer...\n", flush=True)
    scorer_tickers = list(dict.fromkeys(
        prefetch_raw.get("core_watchlist", []) +
        prefetch_raw.get("dynamic_tickers", []) +
        [e["ticker"] for cat in watchlist.values() for e in cat.get("tickers", [])] +
        extract_tickers_from_text(market_output)[:20]
    ))
    graham_results = run_graham_scorer(scorer_tickers, prefetch_data=prefetch_raw, fetch_insider=True)
    graham_context = format_graham_scores(graham_results)
    print(f"  Scored {sum(1 for r in graham_results if r.get('passed'))} / {len(graham_results)} tickers passed filters", flush=True)

    # [4/6] Finance — depends on macro + sector + market
    print("\n[4/6] Finance agent...\n", flush=True)
    portfolio = load_portfolio()
    portfolio_context = fmt_portfolio_context(portfolio)
    portfolio_total = portfolio.get("estimated_total_invested", 100_000) if portfolio else 100_000
    finance_output = call_agent_safe(
        "finance",
        f"""User request:
{user_task}

Macro intelligence:
{macro_output}

Sector intelligence:
{sector_output}

Market intelligence:
{market_output}

Graham Fundamental Scores:
{graham_context}

Prior picks (last 1–2 days):
{prior_picks_context}

Current portfolio — what is already held across all accounts:
{portfolio_context}

Watch list tickers (prioritize when macro and sector align): {watchlist_flat}

Select 5–10 US stocks with conviction 3/5 or higher.
Include a macro chain for every pick.
Prioritize watch list names when sector and macro align.
Account for prior picks to avoid staleness or worse-entry re-recommendations.
Do NOT recommend adding to positions already heavily concentrated per the portfolio context above.
Graham score guidance: prefer picks ≥70; picks 50–69 need explicit catalyst; picks <50 must be flagged.
Pre-revenue picks show score out of 40 (⚠️ PRE-REVENUE) — factor in execution risk explicitly.
Stocks marked ★ in the Graham table had net insider buying — treat as a conviction signal.
Stocks marked 🔻 had significant insider selling — apply extra scrutiny before including.
Do NOT assign stop losses — that is the risk agent's job."""
    )

    # [5/6] Risk — depends on macro + finance
    print("\n[5/6] Risk agent...\n", flush=True)
    risk_output = call_agent_safe(
        "risk",
        f"""User request:
{user_task}

Macro context:
{macro_output}

Finance picks:
{finance_output}

Portfolio base for dollar sizing: ${portfolio_total:,.0f} total invested across all accounts.
Current holdings context:
{portfolio_context}

Validate each pick. Assign stop loss, position size (as % AND dollar amount), risk level, risk/reward, and exit rules.
Apply macro risk overlay based on the macro scorecard above.
Flag correlated positions (3+ names sharing the same primary catalyst theme).
For each position size, state: X% of portfolio = ~$Y (based on ${portfolio_total:,.0f} base)."""
    )

    # Extract structured picks → active_picks.json (foundation for stop monitor)
    date_str = datetime.now().strftime("%Y-%m-%d")
    extract_active_picks(finance_output, risk_output, date_str)

    # [6/6] Writer — depends on all
    print("\n[6/6] Writer agent...\n", flush=True)
    final_output = call_agent_safe(
        "writer",
        f"""User request:
{user_task}

Macro:
{macro_output}

Sector:
{sector_output}

Market:
{market_output}

Graham Scores:
{graham_context}

Finance:
{finance_output}

Risk:
{risk_output}

Watch list:
{watchlist_block}

Create the final daily briefing following these rules exactly.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
RULE 1 — DATA FAILURE BANNER
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
If any agent input above contains "AGENT UNREACHABLE", "AGENT TIMED OUT", or
"MALFORMED RESPONSE", open the briefing with a clearly visible warning block
listing which agents failed and what data is missing. This banner must appear
before every other section — it must be the first thing the reader sees.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
RULE 2 — SECTION ORDER (13 sections, always in this sequence)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

 1. Banner (Rule 1 only — omit entirely if no agent failures)

 2. Macro Overview

 3. Geopolitical Risk

 4. Market Pulse

 5. Sector Snapshot
    Group into exactly three labeled sub-sections: ACTIVE | PASS | WATCH
    - ACTIVE: one-line rationale per sector explaining why it is in play today
    - PASS: one-line reason why this sector is being skipped today
    - WATCH: the specific condition that would move it to ACTIVE

 6. Trending Stocks (last 24h)
    For each: ticker → direction (strength) → catalyst → type
    Flag with "Note: Overlaps with today's picks" where applicable.

 7. Watchlist
    For each entry use this exact format:
      [TICKER] [Graham Score / "N/A — reason"] — Company name — watch condition — catalyst date
    Look up each ticker's Graham score from the Graham Scores table provided above.
    Include catalyst date inline. Do NOT repeat watchlist tickers in Market Catalysts.

 8. Sentiment Snapshot
    One table row per pick. Derive from the market intelligence provided above.
    Columns: Symbol | Reddit | Twitter/X | Media | 24h Mentions
    Direction must be one of: Bullish / Neutral / Bearish — no ⚖️ symbols.
    24h mention count comes from the Reddit trending mentions in the market data.

 9. Quick-Scan Table
    One row per pick:
    Symbol | Sector | Graham Score | Analyst Consensus | Entry | Stop | ST Target | Confidence | Risk
    Pull Analyst Consensus from the ANALYST column in the Graham Scores table above.

10. Today's Picks
    (See Rule 3 for the mandatory card format — all 17 fields required.)

11. Market Catalysts
    SCOPE RULE: only include tickers and events NOT already covered in Today's Picks
    or Watchlist. Do not repeat a pick's catalyst here. Do not repeat watchlist names.
    Purpose: adjacent names whose earnings or events move your picks' sectors, plus
    macro events (Fed, CPI, GDP releases).
    Format per line: Ticker or Event — Date — Why it matters for today's picks

12. Risk Notes
    Include: macro risk level, sector correlation clusters with combined exposure %,
    Graham score sizing rationale (why sub-70 picks are sized at 1.5%), event risks.

13. Disclaimer

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
RULE 3 — COMPLETE PICK CARDS (mandatory 17-field format)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Every pick card must contain all 17 fields below, in this order, with no omissions.

   Type:           [Trade / Hold / Both]
   Confidence:     [star rating — factor in Finnhub analyst consensus from Graham table: Strong Buy = weight toward ★★★★★, Hold/Sell = reduce by 1 star]
   Risk:           [Low / Medium / High]
   Graham Score:   [XX/100 — Value X/25 | DCF X/20 | Quality X/30 | Growth X/15 | Momentum X/10]
                   For ETFs: [N/A — ETF. Note underlying holdings' scores where known.]
   Thesis:         Two parts in one field:
                   (1) The macro or fundamental mechanism driving this stock (the causal chain)
                   (2) Why THIS instrument specifically over similar alternatives
   Entry:          [$]
   Stop Loss:      [$ and %]
   Size:           [% of portfolio — use 1.5% for Graham scores below 70, 2.5% otherwise]
   R:R:            [X:1]
   ST target:      [$ | timeline]
   LT target:      [$ | timeline]
   Bull case:      [specific evidence that supports the thesis — not a restatement of Thesis]
   Bear case:      [what specifically breaks this trade]
   Exit plan:      Two parts in one field:
                   (1) Price-based: where to take partials, where to trail the remainder
                   (2) Time-based: maximum holding period before forced reassessment
   Sell if:        [named trigger conditions — price level or narrative breakdown]
   Catalyst:       [the specific named event or data point driving near-term movement]
   Correlation:    [other picks sharing this thesis — reader should treat them as one cluster]

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
RULE 4 — NO SPLIT OUTPUT
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
The phrase "Detailed Analysis" must not appear anywhere in your output.
If you find yourself writing that section, it means you truncated a pick card.
Stop, go back to that card, and complete all 17 fields before continuing.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
RULE 5 — MARKET CATALYSTS SCOPE
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Before writing section 11, check each entry against Today's Picks and Watchlist.
If the ticker already appears in either, remove it from Market Catalysts entirely.
Only tickers and events that appear in neither belong in this section."""
    )

    save_picks_history(finance_output)
    result = {
        "final":   final_output,
        "macro":   macro_output,
        "sector":  sector_output,
        "market":  market_output,
        "finance": finance_output,
        "risk":    risk_output,
    }
    save_daily_report(result, date_str)
    return result


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-email", action="store_true", help="Skip email delivery")
    parser.add_argument("--no-debate", action="store_true", help="Skip Telegram group debate")
    parser.add_argument("--task", type=str, default=None, help="Task string (skips interactive prompt)")
    args = parser.parse_args()

    task = args.task if args.task else input("Task: ")
    result = run_stock_workflow(task)
    final_output = result["final"]

    print("\n\n===== FINAL =====\n")
    print(final_output)

    if not args.no_email:
        html_body = format_html_email(final_output)
        send_html_email(
            subject=f"Hermes Daily Briefing — {datetime.now().strftime('%b %d, %Y')}",
            plain_body=final_output,
            html_body=html_body,
            config_path="/home/hermes/.hermes/scripts/email_config.env",
        )
        print("\nEmail sent (HTML).")
    else:
        print("\n(Email skipped)")

    if not args.no_debate:
        print("\n[DEBATE] Starting agent debate in Telegram group...")
        from debate_agents import run_debate
        run_debate(
            result["macro"], result["sector"], result["market"],
            result["finance"], result["risk"], result["final"],
        )
    else:
        print("\n(Debate skipped)")

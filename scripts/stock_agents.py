import json
import urllib.error
import urllib.request
import sys
import os
import concurrent.futures
from datetime import datetime

# ensure local imports work
sys.path.append("/home/hermes/.hermes/scripts")

from email_sender import send_email
from market_prefetch import run_prefetch_formatted

API_KEY = "local-hermes-key"
PICKS_HISTORY_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "picks_history.json")
WATCHLIST_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "watchlist.json")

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
    prefetch_data = run_prefetch_formatted()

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

    # [4/6] Finance — depends on macro + sector + market
    print("\n[4/6] Finance agent...\n", flush=True)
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

Prior picks (last 1–2 days):
{prior_picks_context}

Watch list tickers (prioritize when macro and sector align): {watchlist_flat}

Select 5–10 US stocks with conviction 3/5 or higher.
Include a macro chain for every pick.
Prioritize watch list names when sector and macro align.
Account for prior picks to avoid staleness or worse-entry re-recommendations.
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

Validate each pick. Assign stop loss, position size, risk level, risk/reward, and exit rules.
Apply macro risk overlay based on the macro scorecard above.
Flag correlated positions (3+ names sharing the same primary catalyst theme)."""
    )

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

Finance:
{finance_output}

Risk:
{risk_output}

Watch list:
{watchlist_block}

Create the final daily briefing following these rules exactly:

RULE 1 — DATA FAILURE BANNER: If any agent input above contains "AGENT UNREACHABLE",
"AGENT TIMED OUT", or "MALFORMED RESPONSE", open the briefing with a clearly visible
warning block listing which agents failed and what data is missing. Place this before
every other section.

RULE 2 — SECTION ORDER:
  1. (Banner — only if Rule 1 applies)
  2. Macro Overview
  3. Geopolitical Risk
  4. Market Pulse
  5. Sector Snapshot — group into three labeled sub-sections: ACTIVE | PASS | WATCH.
     Each active sector gets a one-line rationale. PASS sectors list the reason skipped.
     WATCH sectors list the condition needed to become active.
  6. Trending Stocks (last 24h)
  7. Watchlist — include the catalyst date inline for each name. Do not repeat these
     names in a separate Upcoming Catalysts section; fold those dates here.
  8. Quick-Scan Table — one row per pick:
     Symbol | Sector | Entry | Stop | ST Target | Confidence | Risk
  9. Today's Picks — one merged card per pick with ALL of the following fields:
       Type / Confidence / Macro chain / Entry / Stop Loss / Size /
       Short-term target + timeline / Long-term target + timeline /
       Bull case / Bear case / Sentiment / Risk/Reward /
       Profit plan / Sell if / Catalyst / Correlation note / Hold guidance / Why
     Do NOT produce a separate Detailed Analysis section. Every detail lives in the card.
 10. Risk Notes
 11. Disclaimer"""
    )

    save_picks_history(finance_output)
    return final_output


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-email", action="store_true", help="Skip email delivery (e.g. when called from Telegram)")
    parser.add_argument("--task", type=str, default=None, help="Task string (skips interactive prompt)")
    args = parser.parse_args()

    task = args.task if args.task else input("Task: ")
    result = run_stock_workflow(task)

    print("\n\n===== FINAL =====\n")
    print(result)

    if not args.no_email:
        send_email(
            subject="Daily Stock Report",
            body=result,
            config_path="/home/hermes/.hermes/scripts/email_config.env"
        )
        print("\nEmail sent.")
    else:
        print("\n(Email skipped — Telegram mode)")

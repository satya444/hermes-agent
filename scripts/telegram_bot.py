#!/usr/bin/env python3
"""
telegram_bot.py — Long-polling Telegram bot for the Hermes Trading Desk group.

Commands:
  /roundtable <question>   Random agent opens, all 5 agents debate the question
  /continue [N]            Run N more debate rounds (default 2)
  /debate <topic>          Start fresh debate on any topic
  /debate <topic> --ref YYYY-MM-DD   Start debate referencing a past one
  /reset                   Clear current debate transcript
  /history                 List recent debates
"""

import json
import os
import threading
import time
import urllib.request
import urllib.error

BOT_TOKEN = os.environ.get("TRADING_DESK_BOT_TOKEN", "")
GROUP_CHAT_ID = os.environ.get("TELEGRAM_GROUP_CHAT_ID", "-5137189133")
SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
OFFSET_PATH = os.path.join(SCRIPTS_DIR, "telegram_offset.txt")
PID_PATH = os.path.join(SCRIPTS_DIR, "telegram_bot.pid")

# Prevent overlapping long-running debate/QA calls
_busy = threading.Lock()


# ── Telegram API helpers ──────────────────────────────────────────────────────

def _tg_request(method, payload):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{BOT_TOKEN}/{method}",
        data=data,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=35) as resp:
            return json.loads(resp.read().decode())
    except Exception as e:
        print(f"[Bot API error] {method}: {e}", flush=True)
        return None


def send(text):
    _tg_request("sendMessage", {"chat_id": GROUP_CHAT_ID, "text": text})


def get_updates(offset):
    data = json.dumps({"timeout": 30, "offset": offset}).encode("utf-8")
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{BOT_TOKEN}/getUpdates",
        data=data,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=40) as resp:
            return json.loads(resp.read().decode())
    except Exception as e:
        print(f"[getUpdates error] {e}", flush=True)
        return None


# ── Offset persistence ────────────────────────────────────────────────────────

def load_offset():
    if os.path.exists(OFFSET_PATH):
        try:
            return int(open(OFFSET_PATH).read().strip())
        except Exception:
            pass
    return 0


def save_offset(offset):
    with open(OFFSET_PATH, "w") as f:
        f.write(str(offset))


# ── Command handlers (run in threads) ────────────────────────────────────────

def handle_roundtable(question):
    from debate_agents import run_qa_round
    if not _busy.acquire(blocking=False):
        send("⚠️ Agents are already mid-debate. Try again when they finish.")
        return
    try:
        run_qa_round(question)
    finally:
        _busy.release()


def handle_continue(n_rounds):
    from debate_agents import continue_debate
    if not _busy.acquire(blocking=False):
        send("⚠️ Agents are already mid-debate. Try again when they finish.")
        return
    try:
        continue_debate(n_rounds)
    finally:
        _busy.release()


def handle_debate(topic, ref_date=None):
    from debate_agents import start_topic_debate
    if not _busy.acquire(blocking=False):
        send("⚠️ Agents are already mid-debate. Try again when they finish.")
        return
    try:
        start_topic_debate(topic, ref_date=ref_date)
    finally:
        _busy.release()


def handle_reset():
    from debate_agents import load_debate, DEBATES_DIR, INDEX_PATH, _load_index, _save_index
    import os
    saved = load_debate()
    if not saved:
        send("No active debate to reset.")
        return
    # remove the most recent debate file
    index = _load_index()
    if index:
        filepath = os.path.join(DEBATES_DIR, index[0]["file"])
        if os.path.exists(filepath):
            os.remove(filepath)
        _save_index(index[1:])
    send("🗑 Debate transcript cleared. Start a new one with /debate <topic> or wait for the daily pipeline.")


def handle_history():
    from debate_agents import list_debates
    debates = list_debates(n=8)
    if not debates:
        send("No debate history found.")
        return
    lines = ["📚 Recent debates:\n"]
    for i, d in enumerate(debates, 1):
        lines.append(f"{i}. {d['date']} — {d['topic']} ({d.get('rounds', '?')} rounds)")
    lines.append("\nTo reference a past debate: /debate <topic> --ref YYYY-MM-DD")
    send("\n".join(lines))


def handle_report(text):
    """/report — summary of latest picks. /report full — full briefing. /report YYYY-MM-DD — specific date."""
    from stock_agents import load_daily_report
    parts = text.split()
    # Parse args: /report [date] [full]
    date_str = None
    send_full = False
    for part in parts[1:]:
        if part.lower() == "full":
            send_full = True
        elif len(part) == 10 and part.count("-") == 2:
            date_str = part
    report = load_daily_report(date_str)
    if not report:
        label = date_str or "today"
        send(f"No report found for {label}. Run the daily pipeline first.")
        return
    picks = report.get("picks", [])
    date  = report["date"]
    gen   = report.get("generated_at", "?")[:16]

    if send_full:
        briefing = report.get("final", "")
        if not briefing:
            send("Report file exists but contains no briefing content.")
            return
        send(f"📄 Full Briefing — {date}  (generated {gen})")
        for chunk in [briefing[i:i+3800] for i in range(0, len(briefing), 3800)]:
            send(chunk)
            time.sleep(0.4)
    else:
        # Default: compact picks summary
        lines = [f"📄 Daily Report — {date}  (generated {gen})"]
        if picks:
            lines.append(f"\n📌 Picks ({len(picks)}):")
            for p in picks:
                stars  = "⭐" * int(p.get("conviction") or 3)
                stop   = f"${p['stop']}" if p.get("stop") else "—"
                target = f"${p['target_st']}" if p.get("target_st") else "—"
                lines.append(f"  {p['ticker']}  {stars}  stop {stop}  → {target}\n  {p.get('thesis','')}")
        else:
            lines.append("(No structured picks — run pipeline to populate)")
        lines.append("\nFor full briefing: /report full")
        send("\n".join(lines))


def handle_picks():
    """Show today's active recommendations from active_picks.json."""
    import os, json as _json
    path = os.path.join(SCRIPTS_DIR, "active_picks.json")
    if not os.path.exists(path):
        send("No active picks yet — run the daily pipeline first.")
        return
    with open(path) as f:
        picks = _json.load(f)
    if not picks:
        send("No active picks on record.")
        return
    lines = [f"📋 Active Picks ({picks[0].get('date', 'today')}) — {len(picks)} picks\n{'─'*34}"]
    for p in picks:
        stop   = f"${p['stop']:.2f}"    if p.get("stop")      else "—"
        tgt    = f"${p['target_st']:.2f}" if p.get("target_st") else "—"
        entry  = f"${p.get('entry_low', '?')}–${p.get('entry_high', '?')}"
        lines.append(
            f"{p['ticker']}  [{p.get('risk_level','?')}]  conv={p.get('conviction','?')}/5\n"
            f"  Entry: {entry}  Stop: {stop}  Target: {tgt}\n"
            f"  {p.get('thesis','')}"
        )
    send("\n\n".join(lines))


def handle_bought(text):
    """/bought <TICKER> — add ticker to portfolio.json holdings."""
    import os, json as _json
    parts = text.split()
    if len(parts) < 2:
        send("Usage: /bought <TICKER>  e.g. /bought LEU")
        return
    ticker = parts[1].upper()
    path = os.path.join(SCRIPTS_DIR, "portfolio.json")
    try:
        with open(path) as f:
            portfolio = _json.load(f)
        holdings = portfolio.get("holdings", [])
        if ticker not in holdings:
            holdings.append(ticker)
            portfolio["holdings"] = sorted(holdings)
            portfolio["last_updated"] = __import__("datetime").date.today().isoformat()
            with open(path, "w") as f:
                _json.dump(portfolio, f, indent=2)
            send(f"✅ Added {ticker} to portfolio.")
        else:
            send(f"{ticker} is already in the portfolio.")
    except Exception as e:
        send(f"Error updating portfolio: {e}")


def handle_sold(text):
    """/sold <TICKER> — remove ticker from portfolio.json holdings."""
    import os, json as _json
    parts = text.split()
    if len(parts) < 2:
        send("Usage: /sold <TICKER>  e.g. /sold LEU")
        return
    ticker = parts[1].upper()
    path = os.path.join(SCRIPTS_DIR, "portfolio.json")
    try:
        with open(path) as f:
            portfolio = _json.load(f)
        holdings = portfolio.get("holdings", [])
        if ticker in holdings:
            holdings.remove(ticker)
            portfolio["holdings"] = holdings
            portfolio["last_updated"] = __import__("datetime").date.today().isoformat()
            with open(path, "w") as f:
                _json.dump(portfolio, f, indent=2)
            send(f"✅ Removed {ticker} from portfolio.")
        else:
            send(f"{ticker} was not found in the portfolio.")
    except Exception as e:
        send(f"Error updating portfolio: {e}")


def handle_verdict():
    from debate_agents import run_verdict, load_debate
    if not _busy.acquire(blocking=False):
        send("⚠️ Agents are mid-debate — try /verdict once they finish.")
        return
    try:
        debate = load_debate()
        if not debate:
            send("No debate on record. Run /debate or /roundtable first.")
            return
        run_verdict(debate["transcript"], debate["topic"], debate.get("picks_summary", ""))
    finally:
        _busy.release()


def handle_ask(text):
    from debate_agents import run_single_agent_qa, load_debate, DEBATERS
    parts = text.split(None, 2)
    if len(parts) < 3:
        send(f"Usage: /ask <agent> <question>\nAgents: {', '.join(DEBATERS.keys())}")
        return
    agent_name = parts[1].lower()
    question = parts[2]
    if not _busy.acquire(blocking=False):
        send("⚠️ Agents are busy — try again shortly.")
        return
    try:
        debate = load_debate()
        transcript = debate["transcript"] if debate else None
        run_single_agent_qa(agent_name, question, transcript)
    finally:
        _busy.release()


# ── Command dispatcher ────────────────────────────────────────────────────────

def dispatch(text):
    text = text.strip()

    if text.startswith("/roundtable"):
        question = text[len("/roundtable"):].strip()
        if not question:
            send("Usage: /roundtable <your question>")
            return
        threading.Thread(target=handle_roundtable, args=(question,), daemon=True).start()

    elif text.startswith("/continue"):
        parts = text.split()
        n = 2
        if len(parts) > 1:
            try:
                n = int(parts[1])
            except ValueError:
                send("Usage: /continue [N] — N must be a number")
                return
        threading.Thread(target=handle_continue, args=(n,), daemon=True).start()

    elif text.startswith("/debate"):
        rest = text[len("/debate"):].strip()
        if not rest:
            send("Usage: /debate <topic>  or  /debate <topic> --ref YYYY-MM-DD")
            return
        ref_date = None
        if "--ref" in rest:
            parts = rest.split("--ref", 1)
            topic = parts[0].strip()
            ref_date = parts[1].strip().split()[0]
        else:
            topic = rest
        if not topic:
            send("Usage: /debate <topic>  or  /debate <topic> --ref YYYY-MM-DD")
            return
        threading.Thread(target=handle_debate, args=(topic, ref_date), daemon=True).start()

    elif text.startswith("/reset"):
        handle_reset()

    elif text.startswith("/history"):
        handle_history()

    elif text.startswith("/verdict"):
        threading.Thread(target=handle_verdict, daemon=True).start()

    elif text.startswith("/ask"):
        threading.Thread(target=handle_ask, args=(text,), daemon=True).start()

    elif text.startswith("/report"):
        handle_report(text)

    elif text.startswith("/picks"):
        handle_picks()

    elif text.startswith("/bought"):
        handle_bought(text)

    elif text.startswith("/sold"):
        handle_sold(text)


# ── Command registration ──────────────────────────────────────────────────────

def register_commands():
    # Only register no-argument commands here — Telegram auto-sends from the menu
    # instantly, so argument-requiring commands (/debate, /roundtable, /ask, /continue)
    # must be typed manually. They still work; they just won't appear in autocomplete.
    commands = [
        {"command": "picks",   "description": "Today's active pick recommendations with stops and targets"},
        {"command": "report",  "description": "Full daily briefing — or /report YYYY-MM-DD for a past date"},
        {"command": "verdict", "description": "Final BUY/SELL/HOLD verdict on the current debate"},
        {"command": "history", "description": "List recent debates"},
        {"command": "reset",   "description": "Clear current debate transcript"},
    ]
    scope = {"type": "chat", "chat_id": int(GROUP_CHAT_ID)}
    result = _tg_request("setMyCommands", {"commands": commands, "scope": scope})
    if result and result.get("ok"):
        print("[Bot] Commands registered with Telegram (chat-scoped).", flush=True)
    else:
        print(f"[Bot] Failed to register commands: {result}", flush=True)


# ── Main polling loop ─────────────────────────────────────────────────────────

def main():
    import atexit

    # Single-instance guard — kill any stale PID and claim ownership
    pid = os.getpid()
    if os.path.exists(PID_PATH):
        try:
            old_pid = int(open(PID_PATH).read().strip())
            os.kill(old_pid, 0)  # raises if process is dead
            print(f"[Bot] Another instance (PID {old_pid}) already running. Exiting.", flush=True)
            return
        except (ProcessLookupError, ValueError, OSError):
            pass  # stale pid file — proceed
    with open(PID_PATH, "w") as f:
        f.write(str(pid))
    atexit.register(lambda: os.path.exists(PID_PATH) and os.remove(PID_PATH))

    # Clear any webhook or stale long-poll from previous runs
    _tg_request("deleteWebhook", {"drop_pending_updates": True})
    offset = load_offset()
    print(f"[Bot] Starting. Offset: {offset}", flush=True)
    register_commands()
    send("🤖 Hermes Trading Desk bot online.\n/picks /verdict /history /reset\n/bought <TICKER>  /sold <TICKER>\n/roundtable /debate /continue /ask")

    while True:
        result = get_updates(offset)
        if not result or not result.get("ok"):
            # 409 = competing long-poll still draining; wait it out
            time.sleep(35)
            continue

        for update in result.get("result", []):
            update_id = update["update_id"]
            offset = update_id + 1
            save_offset(offset)

            msg = update.get("message") or update.get("edited_message")
            if not msg:
                continue

            chat_id = str(msg.get("chat", {}).get("id", ""))
            if chat_id != GROUP_CHAT_ID:
                continue

            text = msg.get("text", "")
            if not text or not text.startswith("/"):
                continue

            # strip bot username suffix e.g. /roundtable@HermesBot
            if "@" in text.split()[0]:
                text = text.split()[0].split("@")[0] + " " + " ".join(text.split()[1:])

            print(f"[Bot] Command: {text!r}", flush=True)
            dispatch(text)


if __name__ == "__main__":
    main()

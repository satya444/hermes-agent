#!/usr/bin/env python3
"""
debate_agents.py — Multi-round agent debate posted to Hermes Trading Desk Telegram group.
Called from stock_agents.py after the daily pipeline completes.
Also callable standalone for Q&A rounds: python3 debate_agents.py --qa "your question"
"""

import json
import urllib.request
import urllib.error
import time
import os
import random
import datetime
import re
import threading

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "8681971161:AAEZ0wa5VeUN8QiKHQ5ihLztdJGGI0XGJCk")
GROUP_CHAT_ID = os.environ.get("TELEGRAM_GROUP_CHAT_ID", "-5137189133")
API_KEY = "local-hermes-key"
MAX_TG_CHARS = 4000
MAX_ROUNDS = int(os.environ.get("DEBATE_MAX_ROUNDS", "5"))
CONVERGENCE_AGENT = "risk"

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
DEBATES_DIR = os.path.join(SCRIPTS_DIR, "debates")
INDEX_PATH = os.path.join(DEBATES_DIR, "index.json")

DEBATERS = {
    "macro":   {"port": 9006, "model": "macro",   "temperature": 0.6, "emoji": "🌍"},
    "sector":  {"port": 9007, "model": "sector",  "temperature": 0.6, "emoji": "📊"},
    "market":  {"port": 9002, "model": "market",  "temperature": 0.6, "emoji": "📈"},
    "finance": {"port": 9003, "model": "finance", "temperature": 0.6, "emoji": "💰"},
    "risk":    {"port": 9004, "model": "risk",    "temperature": 0.5, "emoji": "🛡️"},
}

VERDICT_AGENT = {"port": 9008, "model": "verdict", "temperature": 0.2}

DEBATE_ORDER = list(DEBATERS.keys())


# ── Telegram ──────────────────────────────────────────────────────────────────

def _tg_post(method, payload):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{BOT_TOKEN}/{method}",
        data=data,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            result = json.loads(resp.read().decode())
            if not result.get("ok"):
                print(f"[Telegram error] {method} not ok: {result}", flush=True)
            return result
    except Exception as e:
        print(f"[Telegram error] {method}: {e}", flush=True)
        return None


def send_telegram(text):
    chunks = [text[i:i + MAX_TG_CHARS] for i in range(0, len(text), MAX_TG_CHARS)]
    for chunk in chunks:
        _tg_post("sendMessage", {"chat_id": GROUP_CHAT_ID, "text": chunk})
        time.sleep(0.5)


def send_status(text):
    """Send a placeholder message and return its message_id for later editing."""
    result = _tg_post("sendMessage", {"chat_id": GROUP_CHAT_ID, "text": text})
    if result and result.get("ok"):
        return result["result"]["message_id"]
    return None


def edit_message(message_id, text):
    """Edit an existing message. Falls back to new message if edit fails."""
    if not message_id:
        send_telegram(text)
        return
    chunks = [text[i:i + MAX_TG_CHARS] for i in range(0, len(text), MAX_TG_CHARS)]
    result = _tg_post("editMessageText", {
        "chat_id": GROUP_CHAT_ID,
        "message_id": message_id,
        "text": chunks[0],
    })
    if not result or not result.get("ok"):
        # Edit failed — send as new message so response is never lost
        _tg_post("sendMessage", {"chat_id": GROUP_CHAT_ID, "text": chunks[0]})
    for chunk in chunks[1:]:
        time.sleep(0.5)
        _tg_post("sendMessage", {"chat_id": GROUP_CHAT_ID, "text": chunk})


def send_typing():
    _tg_post("sendChatAction", {"chat_id": GROUP_CHAT_ID, "action": "typing"})


class TypingKeepAlive:
    """Keeps 'Bot is typing...' alive in the chat footer while an agent works."""
    def __init__(self):
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        self._stop.clear()
        send_typing()  # fire immediately so indicator appears right away
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()

    def _run(self):
        while not self._stop.wait(4):
            send_typing()


# ── Agent calls ───────────────────────────────────────────────────────────────

def call_agent_with_status(agent_name, prompt, label):
    """Send a 'thinking' placeholder, keep typing indicator alive, edit to response when done."""
    cfg = DEBATERS[agent_name]
    msg_id = send_status(f"{cfg['emoji']} {label}\n{'─' * 34}\n⏳ thinking...")
    keepalive = TypingKeepAlive()
    keepalive.start()
    try:
        response = call_agent(agent_name, prompt)
    finally:
        keepalive.stop()
    edit_message(msg_id, f"{cfg['emoji']} {label}\n{'─' * 34}\n{response}")
    time.sleep(0.5)
    return response


def call_agent(agent_name, prompt):
    cfg = DEBATERS[agent_name]
    url = f"http://127.0.0.1:{cfg['port']}/v1/chat/completions"
    data = json.dumps({
        "model": cfg["model"],
        "messages": [{"role": "user", "content": prompt}],
        "temperature": cfg["temperature"],
    }).encode("utf-8")
    req = urllib.request.Request(
        url, data=data,
        headers={"Authorization": f"Bearer {API_KEY}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=600) as resp:
            return json.loads(resp.read().decode())["choices"][0]["message"]["content"]
    except Exception as e:
        return f"[{agent_name.upper()} unavailable: {e}]"


# ── Transcript persistence ────────────────────────────────────────────────────

def _slug(topic):
    return re.sub(r"[^a-z0-9]+", "-", topic.lower())[:40].strip("-")


def _debate_filename(date_str, topic):
    return f"{date_str}_{_slug(topic)}.json"


def _load_index():
    if not os.path.exists(INDEX_PATH):
        return []
    with open(INDEX_PATH) as f:
        return json.load(f)


def _save_index(index):
    with open(INDEX_PATH, "w") as f:
        json.dump(index, f, indent=2)


def save_debate(topic, picks_summary, full_transcript):
    os.makedirs(DEBATES_DIR, exist_ok=True)
    date_str = datetime.date.today().isoformat()
    filename = _debate_filename(date_str, topic)
    filepath = os.path.join(DEBATES_DIR, filename)

    data = {
        "date": date_str,
        "topic": topic,
        "picks_summary": picks_summary,
        "transcript": full_transcript,
    }
    with open(filepath, "w") as f:
        json.dump(data, f, indent=2)

    index = _load_index()
    # update existing entry for same date+topic or append
    entry = {"date": date_str, "topic": topic, "file": filename, "rounds": max((e["round"] for e in full_transcript), default=0)}
    index = [e for e in index if e["file"] != filename]
    index.insert(0, entry)
    _save_index(index)

    return filepath


def load_debate(filename=None, date_str=None):
    """Load a debate by filename or most recent if neither given."""
    if filename:
        path = os.path.join(DEBATES_DIR, filename)
    else:
        index = _load_index()
        if not index:
            return None
        if date_str:
            matches = [e for e in index if e["date"] == date_str]
            if not matches:
                return None
            path = os.path.join(DEBATES_DIR, matches[0]["file"])
        else:
            path = os.path.join(DEBATES_DIR, index[0]["file"])

    if not os.path.exists(path):
        return None
    with open(path) as f:
        return json.load(f)


def list_debates(n=5):
    index = _load_index()
    return index[:n]


# ── Context builders ──────────────────────────────────────────────────────────

def extract_picks_summary(writer_output):
    for marker in ["Quick-Scan Table", "Today's Picks", "9.", "10."]:
        idx = writer_output.find(marker)
        if idx != -1:
            return writer_output[idx:idx + 1500].strip()
    return writer_output[:1200].strip()


def fmt_transcript(transcript, max_per_entry=500):
    lines = []
    for e in transcript:
        snippet = e["response"][:max_per_entry].replace("\n", " ").strip()
        label = f"Round {e['round']}" if e.get("round") else "Q&A"
        lines.append(f"[{label} — {e['agent'].upper()}]: {snippet}")
    return "\n\n".join(lines)


def fmt_round_so_far(round_responses, max_per_entry=600):
    if not round_responses:
        return "(You are speaking first this round)"
    lines = []
    for name, resp in round_responses.items():
        snippet = resp[:max_per_entry].replace("\n", " ").strip()
        lines.append(f"[{name.upper()}]: {snippet}")
    return "\n\n".join(lines)


def fmt_peer_pipelines(own_name, pipeline_outputs, max_per_agent=600):
    lines = []
    for name, out in pipeline_outputs.items():
        if name != own_name:
            snippet = out[:max_per_agent].replace("\n", " ").strip()
            lines.append(f"[{name.upper()} pipeline]: {snippet}...")
    return "\n\n".join(lines)


def fmt_ref_context(ref_debate, max_per_entry=400):
    if not ref_debate:
        return ""
    summary = fmt_transcript(ref_debate["transcript"], max_per_entry=max_per_entry)
    return (
        f"REFERENCE — past debate ({ref_debate['date']}, topic: {ref_debate['topic']}):\n"
        f"{summary[:2000]}"
    )


# ── Prompt builders ───────────────────────────────────────────────────────────

def build_debate_prompt(agent_name, picks_summary, pipeline_outputs, full_transcript,
                        round_responses, round_num, ref_context=""):
    own_output = pipeline_outputs.get(agent_name, "")[:1200]
    peer_pipelines = fmt_peer_pipelines(agent_name, pipeline_outputs) if pipeline_outputs else ""
    peers_this_round = fmt_round_so_far(round_responses)
    ref_section = f"\n\n{ref_context}" if ref_context else ""

    if round_num == 1:
        pipeline_section = (
            f"\nYour own pipeline analysis (your starting position):\n{own_output}\n\n"
            f"Other agents' pipeline analyses:\n{peer_pipelines}"
        ) if pipeline_outputs else ""

        return f"""You are the {agent_name.upper()} agent in a live trading desk roundtable debate.

Today's topic / picks:
{picks_summary}{pipeline_section}{ref_section}

Agents who have already spoken in Round 1:
{peers_this_round}

ROUND 1 TASK — 2 to 3 paragraphs:
Stake your position. Challenge or support specific picks or claims by name. Cite specific data.
If peers have already spoken, acknowledge their points where relevant.
Be direct — take a clear stance. No hedging."""

    else:
        transcript_text = fmt_transcript(full_transcript, max_per_entry=500)
        return f"""You are the {agent_name.upper()} agent. Round {round_num} of the trading desk debate.

Topic / picks:
{picks_summary[:600]}{ref_section}

Full debate so far:
{transcript_text}

Agents who have already spoken in Round {round_num}:
{peers_this_round}

ROUND {round_num} TASK — 2 to 3 paragraphs:
Respond directly to specific arguments from earlier rounds and from peers who have already
spoken this round. Name the agent you are challenging or agreeing with.
Concede a point if the evidence demands it, or double down with new reasoning.
Push the debate forward."""


def build_qa_prompt(agent_name, question, full_transcript, round_responses, is_opener, picks_summary):
    transcript_text = fmt_transcript(full_transcript, max_per_entry=400)
    peers_this_round = fmt_round_so_far(round_responses)

    opener_note = (
        "You are the FIRST agent to respond to this question. Set the frame for the discussion."
        if is_opener else
        "Other agents have already weighed in. Respond to their points directly — agree, challenge, or add new angle."
    )

    return f"""You are the {agent_name.upper()} agent at the Hermes trading desk.

The user has asked a question during the live debate.

Debate context (topic / picks):
{picks_summary[:600]}

Full debate transcript so far:
{transcript_text}

Agents who have already responded to this question:
{peers_this_round}

User's question: {question}

{opener_note}

Answer in 2–3 paragraphs. Be specific — name picks, agents, and data points.
React to what other agents have already said about this question where relevant."""


# ── Convergence check ─────────────────────────────────────────────────────────

def check_convergence(full_transcript):
    last_two_rounds = sorted(set(e["round"] for e in full_transcript if e.get("round")))[-2:]
    last_entries = [e for e in full_transcript if e.get("round") in last_two_rounds]
    transcript_text = fmt_transcript(last_entries, max_per_entry=400)
    prompt = f"""Here is the recent trading desk debate transcript:

{transcript_text}

Have the agents reached broad agreement on the key picks, or are there still meaningful
unresolved disagreements?

Reply with exactly one of:
CONVERGED — (one sentence explaining why positions have aligned)
DIVERGED — (one sentence identifying the main remaining disagreement)"""

    response = call_agent(CONVERGENCE_AGENT, prompt)
    return response.strip().upper().startswith("CONVERGED")


# ── Daily report context loader ───────────────────────────────────────────────

def load_report_context():
    """Load the most recent daily report as agent context for user-initiated debates."""
    try:
        from stock_agents import load_daily_report
        report = load_daily_report()
        if not report:
            return None
        # Full writer briefing is the primary context (first 5000 chars)
        return report.get("final", "")[:5000] or None
    except Exception:
        return None


# ── Q&A round (debate-mode: opener first, rest react) ─────────────────────────

def run_qa_round(question, picks_summary=None, full_transcript=None):
    """
    Random agent opens, remaining 4 follow in random order reacting to each other.
    Appended to the current debate transcript as a round.
    """
    saved = load_debate()
    if full_transcript is None:
        full_transcript = saved["transcript"] if saved else []
    if picks_summary is None:
        picks_summary = saved["picks_summary"] if saved else None
    if not picks_summary:
        picks_summary = load_report_context() or "(No active debate — run the daily pipeline first)"
    topic = saved["topic"] if saved else "daily-picks"

    # determine next round number
    existing_rounds = [e["round"] for e in full_transcript if isinstance(e.get("round"), int)]
    round_num = (max(existing_rounds) + 1) if existing_rounds else 1

    order = random.sample(DEBATE_ORDER, len(DEBATE_ORDER))
    opener = order[0]

    send_telegram(
        f"❓ USER QUESTION\n{'─' * 34}\n{question}\n\n"
        f"🎲 {DEBATERS[opener]['emoji']} {opener.upper()} opens — others will react."
    )

    round_responses = {}

    for i, agent_name in enumerate(order):
        cfg = DEBATERS[agent_name]
        is_opener = (i == 0)
        prompt = build_qa_prompt(
            agent_name=agent_name,
            question=question,
            full_transcript=full_transcript,
            round_responses=round_responses,
            is_opener=is_opener,
            picks_summary=picks_summary,
        )

        print(f"\n[Q&A R{round_num}] {agent_name}...", flush=True)
        label = f"[{agent_name.upper()}]  Q&A{'  (opener)' if is_opener else ''}"
        response = call_agent_with_status(agent_name, prompt, label)
        round_responses[agent_name] = response
        full_transcript.append({"round": round_num, "agent": agent_name, "response": response, "qa": True})

    send_telegram(
        "─────────────────────────────────────────\n"
        "Ask another question: /roundtable <question>\n"
        "Continue debate: /continue [N rounds]"
    )

    save_debate(topic, picks_summary, full_transcript)
    print("\n[Q&A] Done.", flush=True)
    return full_transcript


# ── Continue existing debate ──────────────────────────────────────────────────

def continue_debate(n_rounds=2):
    saved = load_debate()
    if not saved:
        send_telegram("⚠️ No active debate found. Start one with /debate <topic> or wait for the daily pipeline.")
        return

    topic = saved["topic"]
    picks_summary = saved["picks_summary"]
    full_transcript = saved["transcript"]
    existing_rounds = [e["round"] for e in full_transcript if isinstance(e.get("round"), int)]
    start_round = (max(existing_rounds) + 1) if existing_rounds else 1

    send_telegram(
        f"⏩ Continuing debate: {topic}\n"
        f"Starting from Round {start_round}, running {n_rounds} more round(s)."
    )

    converged = False
    for round_num in range(start_round, start_round + n_rounds):
        order = random.sample(DEBATE_ORDER, len(DEBATE_ORDER))
        round_responses = {}

        send_telegram(
            f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"⚔️  Round {round_num}  |  {' → '.join(n.upper() for n in order)}"
        )

        for agent_name in order:
            cfg = DEBATERS[agent_name]
            prompt = build_debate_prompt(
                agent_name=agent_name,
                picks_summary=picks_summary,
                pipeline_outputs={},
                full_transcript=full_transcript,
                round_responses=round_responses,
                round_num=round_num,
            )

            print(f"\n[CONTINUE R{round_num}] {agent_name}...", flush=True)
            response = call_agent_with_status(agent_name, prompt, f"[{agent_name.upper()}]  Round {round_num}")
            round_responses[agent_name] = response
            full_transcript.append({"round": round_num, "agent": agent_name, "response": response})

        if check_convergence(full_transcript):
            converged = True
            send_telegram(
                f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"✅ Agents converged after Round {round_num}.\n\n"
                "Use /roundtable <question> to ask a follow-up."
            )
            break

        time.sleep(1)

    if not converged:
        send_telegram(
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"Continuation complete. Use /continue [N] for more rounds."
        )

    save_debate(topic, picks_summary, full_transcript)
    run_verdict(full_transcript, topic, picks_summary)
    print("\n[CONTINUE] Done.", flush=True)


# ── Start a topic debate (user-triggered or from history) ─────────────────────

def start_topic_debate(topic, ref_date=None):
    ref_debate = load_debate(date_str=ref_date) if ref_date else None
    ref_context = fmt_ref_context(ref_debate) if ref_debate else ""

    # If no reference debate, load today's report as background context for agents
    if not ref_context:
        report_ctx = load_report_context()
        if report_ctx:
            ref_context = f"Today's daily briefing (background context):\n{report_ctx[:3000]}"

    picks_summary = topic
    full_transcript = []

    ref_note = f" (referencing debate from {ref_date})" if ref_date else ""
    send_telegram(
        f"🏛 NEW DEBATE{ref_note}\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"Topic: {topic}\n\n"
        f"⚔️  Round 1 starting..."
    )

    converged = False
    for round_num in range(1, MAX_ROUNDS + 1):
        order = random.sample(DEBATE_ORDER, len(DEBATE_ORDER))
        round_responses = {}

        send_telegram(
            f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"⚔️  Round {round_num}  |  {' → '.join(n.upper() for n in order)}"
        )

        for agent_name in order:
            cfg = DEBATERS[agent_name]
            prompt = build_debate_prompt(
                agent_name=agent_name,
                picks_summary=picks_summary,
                pipeline_outputs={},
                full_transcript=full_transcript,
                round_responses=round_responses,
                round_num=round_num,
                ref_context=ref_context,
            )

            print(f"\n[TOPIC R{round_num}] {agent_name}...", flush=True)
            response = call_agent_with_status(agent_name, prompt, f"[{agent_name.upper()}]  Round {round_num}")
            round_responses[agent_name] = response
            full_transcript.append({"round": round_num, "agent": agent_name, "response": response})

        if round_num >= 2 and check_convergence(full_transcript):
            converged = True
            send_telegram(
                f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"✅ Debate concluded after Round {round_num} — agents have converged.\n\n"
                "Use /roundtable <question> to ask a follow-up.\n"
                "Use /continue [N] for more rounds."
            )
            break

        time.sleep(1)

    if not converged:
        send_telegram(
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"🏛 Debate complete after {MAX_ROUNDS} rounds.\n\n"
            "Use /roundtable <question> to ask a follow-up.\n"
            "Use /continue [N] for more rounds."
        )

    save_debate(topic, picks_summary, full_transcript)
    run_verdict(full_transcript, topic, picks_summary)
    print("\n[TOPIC DEBATE] Done.", flush=True)


# ── Main debate orchestrator (called from stock_agents.py) ────────────────────

def build_debate_opener(active_picks, macro_output):
    """Build a clean, scannable Telegram opener from active_picks.json + macro regime."""
    date_str = datetime.date.today().strftime("%b %d, %Y")

    macro_regime = "Unknown"
    for line in (macro_output or "").splitlines():
        if "macro risk" in line.lower():
            for level in ("Critical", "High", "Elevated", "Low"):
                if level.lower() in line.lower():
                    macro_regime = level
                    break
            if macro_regime != "Unknown":
                break

    lines = [
        f"🏛 HERMES TRADING DESK — {date_str}",
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━",
        f"📊 Macro: {macro_regime}",
        "",
    ]

    if active_picks:
        lines.append(f"📌 Today's picks ({len(active_picks)}):")
        for p in active_picks:
            stars  = "⭐" * int(p.get("conviction") or 3)
            risk   = p.get("risk_level", "")
            e_low  = p.get("entry_low")
            e_high = p.get("entry_high")
            entry  = f"${e_low}–{e_high}" if e_low and e_high else ("$" + str(e_low) if e_low else "—")
            stop   = f"${p['stop']}"       if p.get("stop")      else "—"
            target = f"${p['target_st']}"  if p.get("target_st") else "—"
            thesis = p.get("thesis", "")
            lines.append(
                f"\n{p['ticker']}  {stars}  [{risk}]\n"
                f"  Entry {entry}  Stop {stop}  → {target}\n"
                f"  {thesis}"
            )
    else:
        lines.append("(Picks data unavailable — see emailed briefing)")

    lines += ["", "📧 Full briefing emailed.", "⚔️  Round 1 starting..."]
    return "\n".join(lines)


def run_debate(macro_output, sector_output, market_output, finance_output, risk_output, writer_output):
    pipeline_outputs = {
        "macro":   macro_output,
        "sector":  sector_output,
        "market":  market_output,
        "finance": finance_output,
        "risk":    risk_output,
    }

    topic = "daily-picks"
    # Give agents the full writer briefing as context — not just the picks excerpt.
    # extract_picks_summary is kept for transcript storage and /debate commands.
    # For the daily pipeline debate, agents should see the complete synthesized report.
    picks_summary = writer_output[:6000] if writer_output else extract_picks_summary(writer_output)
    full_transcript = []

    # Load structured picks for the clean human-facing opener
    active_picks = []
    try:
        picks_path = os.path.join(SCRIPTS_DIR, "active_picks.json")
        if os.path.exists(picks_path):
            with open(picks_path) as f:
                active_picks = json.load(f)
    except Exception:
        pass

    send_telegram(build_debate_opener(active_picks, macro_output))
    time.sleep(1)

    converged = False
    for round_num in range(1, MAX_ROUNDS + 1):
        order = random.sample(DEBATE_ORDER, len(DEBATE_ORDER))
        round_responses = {}

        send_telegram(
            f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"⚔️  Round {round_num}  |  {' → '.join(n.upper() for n in order)}"
        )

        for agent_name in order:
            cfg = DEBATERS[agent_name]
            prompt = build_debate_prompt(
                agent_name=agent_name,
                picks_summary=picks_summary,
                pipeline_outputs=pipeline_outputs,
                full_transcript=full_transcript,
                round_responses=round_responses,
                round_num=round_num,
            )

            print(f"\n[DEBATE R{round_num}] {agent_name}...", flush=True)
            response = call_agent_with_status(agent_name, prompt, f"[{agent_name.upper()}]  Round {round_num}")
            round_responses[agent_name] = response
            full_transcript.append({"round": round_num, "agent": agent_name, "response": response})

        if round_num >= 2 and check_convergence(full_transcript):
            converged = True
            send_telegram(
                f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"✅ Debate concluded after Round {round_num} — agents have converged.\n\n"
                "Use /roundtable <question> to ask a follow-up.\n"
                "Use /continue [N] for more rounds."
            )
            break

        round_num_next = round_num + 1
        if round_num_next <= MAX_ROUNDS:
            time.sleep(1)

    if not converged:
        send_telegram(
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"🏛 Debate complete after {MAX_ROUNDS} rounds.\n\n"
            "Use /roundtable <question> to ask a follow-up.\n"
            "Use /continue [N] for more rounds."
        )

    save_debate(topic, picks_summary, full_transcript)
    run_verdict(full_transcript, topic, picks_summary)
    print("\n[DEBATE] Done.", flush=True)


# ── Verdict agent ────────────────────────────────────────────────────────────

def run_verdict(full_transcript, topic, picks_summary):
    """Call the dedicated verdict agent and post its BUY/SELL/HOLD call to Telegram."""
    transcript_text = fmt_transcript(full_transcript)
    prompt = (
        f"TOPIC: {topic}\n\n"
        f"ORIGINAL CONTEXT:\n{picks_summary}\n\n"
        f"DEBATE TRANSCRIPT:\n{transcript_text}\n\n"
        "Render your verdict now."
    )
    url = f"http://127.0.0.1:{VERDICT_AGENT['port']}/v1/chat/completions"
    data = json.dumps({
        "model": VERDICT_AGENT["model"],
        "messages": [{"role": "user", "content": prompt}],
        "temperature": VERDICT_AGENT["temperature"],
    }).encode("utf-8")
    req = urllib.request.Request(
        url, data=data,
        headers={"Authorization": f"Bearer {API_KEY}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            response = json.loads(resp.read().decode())["choices"][0]["message"]["content"]
    except Exception as e:
        response = f"[Verdict unavailable: {e}]"

    send_telegram(
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"⚖️  VERDICT — {topic}\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"{response}"
    )
    print("\n[VERDICT] Done.", flush=True)


# ── Single-agent direct Q&A ───────────────────────────────────────────────────

def run_single_agent_qa(agent_name, question, full_transcript=None):
    """Direct a question at one specific agent. Includes current debate context if available."""
    cfg = DEBATERS.get(agent_name)
    if not cfg:
        send_telegram(
            f"Unknown agent '{agent_name}'.\n"
            f"Available: {', '.join(DEBATERS.keys())}"
        )
        return

    context = ""
    if full_transcript:
        context = f"Current debate context:\n{fmt_transcript(full_transcript)}\n\n"

    prompt = (
        f"You are the {agent_name.upper()} agent at the Hermes Trading Desk.\n\n"
        f"{context}"
        f"A user has directed this question specifically to you: {question}\n\n"
        "Answer directly in 2-3 paragraphs. Draw on your area of expertise and be specific."
    )

    label = f"[{agent_name.upper()}]  Direct question"
    call_agent_with_status(agent_name, prompt, label)


# ── Entrypoint ────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--qa", type=str, default=None, help="Run a Q&A round with this question")
    parser.add_argument("--topic", type=str, default=None, help="Start a fresh debate on a topic")
    parser.add_argument("--ref", type=str, default=None, help="Reference a past debate by date (YYYY-MM-DD) when starting a topic debate")
    parser.add_argument("--continue-rounds", type=int, default=None, help="Continue existing debate for N more rounds")
    args = parser.parse_args()

    if args.qa:
        run_qa_round(args.qa)
    elif args.topic:
        start_topic_debate(args.topic, ref_date=args.ref)
    elif args.continue_rounds is not None:
        continue_debate(args.continue_rounds)
    else:
        print("Running debate smoke test with placeholder outputs...")
        run_debate(
            macro_output="Rates remain elevated. Fed unlikely to cut before Q4. Risk-off signals building. Geopolitical tension in Middle East adding risk premium to energy names.",
            sector_output="Semis showing relative strength. NVDA holding key support. Nuclear names outperforming. Defense steady on Ukraine/Middle East tensions.",
            market_output="VIX at 18, market mildly risk-off. NVDA up 3% on AI demand commentary. OKLO up 5% after utility partnership. GLD flat. Volume above average in semis.",
            finance_output="Top picks: NVDA (Buy, $900, conviction 4/5), OKLO (Hold, $45, conviction 3/5), GLD (Buy, $220, conviction 4/5).",
            risk_output="NVDA: stop $855 (-5%), size 2.5%. OKLO: stop $40 (-11%), size 1.5%. GLD: stop $210 (-5%), size 2.5%. NVDA+OKLO correlated on tech sentiment.",
            writer_output="9. Quick-Scan Table\nNVDA | Semis | 78/100 | Strong Buy | $900 | $855 | $1000 | ★★★★ | Medium\nOKLO | Nuclear | 62/100 | Hold | $45 | $40 | $55 | ★★★ | High\nGLD | Commodities | N/A | Buy | $220 | $210 | $235 | ★★★★ | Low\n\n10. Today's Picks\nNVDA, OKLO, GLD",
        )

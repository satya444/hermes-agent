#!/opt/hermes/.venv/bin/python
"""
email_to_telegram.py — Read AgentMail inbox, extract trade signals via the
emailreader agent (port 9009), and forward results to a Telegram personal chat.
Run on-demand or via cron. Idempotent: forwarded message IDs tracked in
email_to_telegram_state.json.
"""

import json
import os
import re
import urllib.request
import urllib.error
from html.parser import HTMLParser

SCRIPTS_DIR  = os.path.dirname(os.path.abspath(__file__))
HOME_DIR     = os.path.dirname(SCRIPTS_DIR)
ENV_PATH     = os.path.join(HOME_DIR, ".env")
STATE_FILE   = os.path.join(SCRIPTS_DIR, "email_to_telegram_state.json")

INBOX_ID           = "hendersonnicol@agentmail.to"
MAX_BODY           = 4000   # chars fed to the agent
AGENT_PORT         = 9009
AGENT_API_KEY      = "local-hermes-key"


class _HTMLStripper(HTMLParser):
    """Strip HTML tags, skip <style>/<script>/<head> content, collapse whitespace."""
    def __init__(self):
        super().__init__()
        self._parts = []
        self._skip_tags = set()

    def handle_starttag(self, tag, attrs):
        if tag in ("style", "script", "head"):
            self._skip_tags.add(tag)
        elif tag in ("p", "br", "div", "tr", "h1", "h2", "h3", "h4", "li"):
            self._parts.append("\n")

    def handle_endtag(self, tag):
        self._skip_tags.discard(tag)

    def handle_data(self, data):
        if not self._skip_tags:
            self._parts.append(data)

    def get_text(self) -> str:
        raw = "".join(self._parts)
        return re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+", " ", raw)).strip()


def _strip_html(html: str) -> str:
    stripper = _HTMLStripper()
    stripper.feed(html)
    return stripper.get_text()


def _load_env():
    if os.environ.get("AGENTMAIL_API_KEY"):
        return
    if not os.path.exists(ENV_PATH):
        return
    with open(ENV_PATH) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            if key.strip() not in os.environ:
                os.environ[key.strip()] = val.strip()


_load_env()

BOT_TOKEN    = os.environ.get("EMAIL_NOTIFY_BOT_TOKEN") or os.environ.get("TELEGRAM_BOT_TOKEN", "")
CHAT_ID      = os.environ.get("TELEGRAM_HOME_CHANNEL", "")
API_KEY      = os.environ.get("AGENTMAIL_API_KEY", "")


# ── State ──────────────────────────────────────────────────────────────────

def _load_state() -> set:
    if not os.path.exists(STATE_FILE):
        return set()
    with open(STATE_FILE) as f:
        return set(json.load(f).get("forwarded_ids", []))


def _save_state(forwarded_ids: set):
    with open(STATE_FILE, "w") as f:
        json.dump({"forwarded_ids": list(forwarded_ids)}, f, indent=2)


# ── Telegram ───────────────────────────────────────────────────────────────

def _send_telegram(text: str) -> bool:
    payload = json.dumps({"chat_id": CHAT_ID, "text": text}).encode("utf-8")
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    try:
        urllib.request.urlopen(req, timeout=10)
        return True
    except Exception as e:
        print(f"[email_to_telegram] Telegram send failed: {e}", flush=True)
        return False


# ── Agent ──────────────────────────────────────────────────────────────────

def _call_agent(prompt: str) -> str | None:
    """Send email content to the emailreader agent and return its analysis."""
    url = f"http://127.0.0.1:{AGENT_PORT}/v1/chat/completions"
    data = json.dumps({
        "model": "emailreader",
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.1,
    }).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "Authorization": f"Bearer {AGENT_API_KEY}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            res = json.loads(resp.read().decode())
            return res["choices"][0]["message"]["content"]
    except urllib.error.URLError as e:
        print(f"[email_to_telegram] Agent unreachable: {e}", flush=True)
        return None
    except Exception as e:
        print(f"[email_to_telegram] Agent error: {e}", flush=True)
        return None


# ── Email formatting ────────────────────────────────────────────────────────

def _email_prompt(msg) -> str:
    sender_raw = getattr(msg, "from_", None) or "Unknown"
    if isinstance(sender_raw, dict):
        name  = sender_raw.get("name", "")
        email = sender_raw.get("email", "")
        sender = f"{name} <{email}>".strip(" <>") if name else email
    else:
        sender = str(sender_raw)

    subject = getattr(msg, "subject", "") or ""
    body = (
        getattr(msg, "extracted_text", None)
        or getattr(msg, "text", None)
        or _strip_html(getattr(msg, "html", None) or "")
    )
    if len(body) > MAX_BODY:
        body = body[:MAX_BODY] + "\n[truncated]"

    return (
        f"FROM: {sender}\n"
        f"SUBJECT: {subject}\n\n"
        f"{body}"
    ).strip()


def _telegram_message(subject: str, analysis: str) -> str:
    return f"📧 {subject}\n\n{analysis}"


# ── Main ───────────────────────────────────────────────────────────────────

def run():
    if not API_KEY:
        print("[email_to_telegram] ERROR: AGENTMAIL_API_KEY not set in .env", flush=True)
        return
    if not BOT_TOKEN or not CHAT_ID:
        print("[email_to_telegram] ERROR: EMAIL_NOTIFY_BOT_TOKEN / TELEGRAM_HOME_CHANNEL not set", flush=True)
        return

    try:
        from agentmail import AgentMail
    except ImportError:
        print("[email_to_telegram] agentmail not installed", flush=True)
        return

    forwarded_ids = _load_state()
    client = AgentMail(api_key=API_KEY)

    try:
        page = client.inboxes.messages.list(INBOX_ID)
        summary_list = page.messages or []
    except Exception as e:
        print(f"[email_to_telegram] Failed to fetch messages: {e}", flush=True)
        return

    to_process = [
        m for m in summary_list
        if m.message_id not in forwarded_ids and "unread" in (m.labels or [])
    ]

    if not to_process:
        print("[email_to_telegram] No new unread messages.", flush=True)
        return

    print(f"[email_to_telegram] {len(to_process)} new message(s) to process.", flush=True)
    new_count = 0

    for summary in to_process:
        subject = summary.subject or "(no subject)"
        print(f"[email_to_telegram] Analyzing: {subject}", flush=True)

        try:
            msg = client.inboxes.messages.get(INBOX_ID, summary.message_id)
        except Exception as e:
            print(f"[email_to_telegram] Could not fetch message: {e}", flush=True)
            continue

        analysis = _call_agent(_email_prompt(msg))
        if analysis is None:
            print(f"[email_to_telegram] Agent unavailable — skipping (will retry next run)", flush=True)
            continue

        # Skip emails with no trade signals silently (don't spam Telegram)
        if analysis.strip().startswith("SIGNALS: 0"):
            print(f"[email_to_telegram] No signals — skipping Telegram: {subject}", flush=True)
            forwarded_ids.add(summary.message_id)
            new_count += 1
            continue

        if _send_telegram(_telegram_message(subject, analysis)):
            forwarded_ids.add(summary.message_id)
            new_count += 1
            print(f"[email_to_telegram] Sent signals for: {subject}", flush=True)

    _save_state(forwarded_ids)
    print(f"[email_to_telegram] Done — processed {new_count} message(s).", flush=True)


if __name__ == "__main__":
    run()

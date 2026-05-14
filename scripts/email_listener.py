#!/opt/hermes/.venv/bin/python
"""
email_listener.py — Persistent WebSocket daemon. Subscribes to the AgentMail
inbox and fires immediately when a new email arrives. Passes each message to the
emailreader agent (port 9009), then sends trade signals to Telegram.

Started by start-gateways.sh; reconnects automatically on disconnect.
"""

import json
import os
import re
import sys
import time
import urllib.request
import urllib.error
from html.parser import HTMLParser

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
HOME_DIR    = os.path.dirname(SCRIPTS_DIR)
ENV_PATH    = os.path.join(HOME_DIR, ".env")

INBOX_ID    = "hendersonnicol@agentmail.to"
MAX_BODY    = 4000
AGENT_PORT  = 9009
AGENT_KEY   = "local-hermes-key"


# ── Environment ────────────────────────────────────────────────────────────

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

API_KEY   = os.environ.get("AGENTMAIL_API_KEY", "")
BOT_TOKEN = os.environ.get("EMAIL_NOTIFY_BOT_TOKEN") or os.environ.get("TELEGRAM_BOT_TOKEN", "")
CHAT_ID   = os.environ.get("TELEGRAM_HOME_CHANNEL", "")


# ── HTML stripping ─────────────────────────────────────────────────────────

class _HTMLStripper(HTMLParser):
    def __init__(self):
        super().__init__()
        self._parts = []
        self._skip_tags: set = set()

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
    s = _HTMLStripper()
    s.feed(html)
    return s.get_text()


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
        print(f"[email_listener] Telegram send failed: {e}", flush=True)
        return False


# ── Agent ──────────────────────────────────────────────────────────────────

def _call_agent(prompt: str) -> str | None:
    url  = f"http://127.0.0.1:{AGENT_PORT}/v1/chat/completions"
    data = json.dumps({
        "model": "emailreader",
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.1,
    }).encode("utf-8")
    req = urllib.request.Request(
        url, data=data,
        headers={"Authorization": f"Bearer {AGENT_KEY}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return json.loads(resp.read().decode())["choices"][0]["message"]["content"]
    except urllib.error.URLError as e:
        print(f"[email_listener] Agent unreachable: {e}", flush=True)
        return None
    except Exception as e:
        print(f"[email_listener] Agent error: {e}", flush=True)
        return None


# ── Message handling ───────────────────────────────────────────────────────

def _build_prompt(msg) -> str:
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

    return f"FROM: {sender}\nSUBJECT: {subject}\n\n{body}".strip()


def handle_message(client, message_id: str, subject: str):
    print(f"[email_listener] New email: {subject}", flush=True)
    try:
        msg = client.inboxes.messages.get(INBOX_ID, message_id)
    except Exception as e:
        print(f"[email_listener] Could not fetch message: {e}", flush=True)
        return

    analysis = _call_agent(_build_prompt(msg))
    if not analysis:
        return

    if analysis.strip().startswith("SIGNALS: 0"):
        print(f"[email_listener] No signals: {subject}", flush=True)
        return

    _send_telegram(f"📧 {subject}\n\n{analysis}")
    print(f"[email_listener] Signals sent for: {subject}", flush=True)


# ── WebSocket loop with reconnect ──────────────────────────────────────────

def run():
    if not API_KEY:
        print("[email_listener] ERROR: AGENTMAIL_API_KEY not set", flush=True)
        sys.exit(1)
    if not BOT_TOKEN or not CHAT_ID:
        print("[email_listener] ERROR: Telegram token/chat not configured", flush=True)
        sys.exit(1)

    from agentmail import AgentMail
    from agentmail.websockets.types.subscribe import Subscribe
    from agentmail.events.types.message_received_event import MessageReceivedEvent

    client  = AgentMail(api_key=API_KEY)
    backoff = 5

    print(f"[email_listener] Starting — watching {INBOX_ID}", flush=True)

    while True:
        try:
            with client.websockets.connect() as socket:
                socket.send_subscribe(Subscribe(inbox_ids=[INBOX_ID]))
                print("[email_listener] Connected and subscribed.", flush=True)
                backoff = 5  # reset on successful connect

                for event in socket:
                    if isinstance(event, MessageReceivedEvent):
                        msg    = event.message
                        handle_message(client, msg.message_id, msg.subject or "(no subject)")

        except KeyboardInterrupt:
            print("[email_listener] Stopped.", flush=True)
            break
        except Exception as e:
            print(f"[email_listener] Disconnected: {e} — retrying in {backoff}s", flush=True)
            time.sleep(backoff)
            backoff = min(backoff * 2, 300)


if __name__ == "__main__":
    run()

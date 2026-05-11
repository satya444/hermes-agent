#!/usr/bin/env python3
"""
stop_monitor.py — Run at market open to check active picks against stops and targets.
Sends Telegram alerts for any pick that has hit its stop or short-term target.
Schedule: 9:35 AM ET weekdays via cron.
"""

import json
import os
import urllib.request
import urllib.parse

SCRIPTS_DIR   = os.path.dirname(os.path.abspath(__file__))
ACTIVE_PICKS_PATH = os.path.join(SCRIPTS_DIR, "active_picks.json")
ENV_PATH      = os.path.join(os.path.dirname(SCRIPTS_DIR), ".env")


def _load_env():
    """Load .env file into os.environ if key vars are missing (handles cron environments)."""
    if os.environ.get("FINNHUB_TOKEN"):
        return
    env_path = ENV_PATH
    if not os.path.exists(env_path):
        return
    with open(env_path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            if key.strip() not in os.environ:
                os.environ[key.strip()] = val.strip()


_load_env()

BOT_TOKEN     = os.environ.get("TELEGRAM_BOT_TOKEN", "8681971161:AAEZ0wa5VeUN8QiKHQ5ihLztdJGGI0XGJCk")
GROUP_CHAT_ID = os.environ.get("TELEGRAM_GROUP_CHAT_ID", "-5137189133")
FINNHUB_TOKEN = os.environ.get("FINNHUB_TOKEN", "")


def fetch_price(ticker):
    if not FINNHUB_TOKEN:
        return None
    url = (
        f"https://finnhub.io/api/v1/quote"
        f"?symbol={urllib.parse.quote(ticker)}&token={FINNHUB_TOKEN}"
    )
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode())
            price = data.get("c")
            return float(price) if price else None
    except Exception:
        return None


def send_telegram(text):
    payload = json.dumps({"chat_id": GROUP_CHAT_ID, "text": text}).encode("utf-8")
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    try:
        urllib.request.urlopen(req, timeout=10)
    except Exception as e:
        print(f"[stop_monitor] Telegram send failed: {e}", flush=True)


def run():
    if not os.path.exists(ACTIVE_PICKS_PATH):
        print("[stop_monitor] No active_picks.json found — run the pipeline first.")
        return

    with open(ACTIVE_PICKS_PATH) as f:
        picks = json.load(f)

    if not picks:
        print("[stop_monitor] No active picks.")
        return

    alerts = []
    ok = []

    for p in picks:
        ticker  = p.get("ticker", "???")
        stop    = p.get("stop")
        target  = p.get("target_st")
        price   = fetch_price(ticker)

        if price is None:
            print(f"[stop_monitor] {ticker}: price unavailable", flush=True)
            continue

        print(f"[stop_monitor] {ticker}: ${price:.2f}  stop={stop}  target={target}", flush=True)

        if stop and price <= stop:
            alerts.append(
                f"🚨 STOP HIT: {ticker}\n"
                f"   Price: ${price:.2f}  |  Stop: ${stop:.2f}\n"
                f"   {p.get('thesis', '')}"
            )
        elif target and price >= target:
            alerts.append(
                f"🎯 TARGET REACHED: {ticker}\n"
                f"   Price: ${price:.2f}  |  Target: ${target:.2f}\n"
                f"   Conviction: {p.get('conviction', '?')}/5"
            )
        else:
            ok.append(ticker)

    if alerts:
        header = (
            f"⚠️ HERMES PRICE ALERTS\n"
            f"{'─' * 34}\n"
            f"{len(alerts)} pick(s) need attention:"
        )
        send_telegram(header + "\n\n" + "\n\n".join(alerts))
        print(f"[stop_monitor] Sent {len(alerts)} alert(s).", flush=True)
    else:
        print(f"[stop_monitor] All {len(ok)} picks within range — no alerts.", flush=True)


if __name__ == "__main__":
    run()

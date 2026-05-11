#!/bin/bash

HERMES=/opt/hermes/.venv/bin/hermes
PROFILES="master macro sector market finance risk writer verdict"

# Load environment variables so Telegram bot and scripts have tokens available
ENV_FILE="$(dirname "$0")/../.env"
if [ -f "$ENV_FILE" ]; then
  set -a
  source "$ENV_FILE"
  set +a
fi

echo "Starting Hermes gateways..."

for profile in $PROFILES
do
  if pgrep -f "hermes -p $profile gateway" > /dev/null; then
    echo "$profile already running"
  else
    echo "Starting $profile..."
    $HERMES -p "$profile" gateway &
    sleep 2
  fi
done

echo "Active gateways:"
pgrep -af "hermes.*gateway"

# Telegram bot
if pgrep -f "telegram_bot.py" > /dev/null; then
  echo "telegram_bot already running"
else
  echo "Starting telegram_bot..."
  python3 /home/hermes/.hermes/scripts/telegram_bot.py >> /home/hermes/.hermes/scripts/telegram_bot.log 2>&1 &
fi

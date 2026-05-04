#!/bin/bash

HERMES=/opt/hermes/.venv/bin/hermes
PROFILES="master macro sector market finance risk writer"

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

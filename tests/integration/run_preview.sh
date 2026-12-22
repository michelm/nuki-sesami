#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"

trap '"$DIR/run_integration.sh" --down' EXIT

echo "==> Starting live Web UI preview stack..."
NUKI_KEEP_INTEGRATION_UP=1 \
NUKI_WAIT_ONLY=1 \
DOOR_OPEN_TIME=10 \
DOOR_CLOSE_TIME=10 \
NUKI_SIM_STEP_DELAY=1.0 \
NUKI_SIM_DOOR_CLOSE_DELAY=10.0 \
"$DIR/run_integration.sh"

echo ""
echo "==> Live preview stack is running!"
echo "    Web UI:      http://127.0.0.1:18080  (user: admin / pass: web-test-pass)"
echo "    MQTT Broker: 127.0.0.1:11883         (user: android / pass: android-test-pass, devId: 3807B7EC)"
echo "    Press Ctrl-C to stop and tear down containers."

while true; do
    sleep 3600
done

#!/usr/bin/env bash
set -euo pipefail

MODE="${1:-controller}"
CPATH="/tmp/nuki-sesami-config"
mkdir -p "$CPATH"

NUKI_SESAMI_PASSWORD="${NUKI_SESAMI_PASSWORD:-sesami-test-pass}" \
NUKI_SESAMI_WEB_PASSWORD="${NUKI_SESAMI_WEB_PASSWORD:-web-test-pass}" \
nuki-sesami-admin setup \
    --no-env-file \
    --no-systemd \
    -c "$CPATH" \
    -d "${NUKI_DEVICE_ID:-3807B7EC}" \
    -H "${MQTT_HOST:-mosquitto}" \
    -p "${MQTT_PORT:-1883}" \
    -U "${MQTT_USER:-sesami}" \
    -m "B8:27:EB:B9:2A:F0" \
    -O "${DOOR_OPEN_TIME:-3}" \
    -C "${DOOR_CLOSE_TIME:-2}" \
    -L "${LOCK_UNLATCH_TIME:-2}" \
    --web \
    --web-host "${WEB_HOST:-127.0.0.1}" \
    --web-port "${WEB_PORT:-18080}" \
    --web-username "${WEB_USERNAME:-admin}"

case "$MODE" in
    controller)
        exec nuki-sesami -c "$CPATH" --verbose
        ;;
    web)
        exec nuki-sesami-web -c "$CPATH" --verbose
        ;;
    simulator)
        exec python3 /app/nuki_simulator.py
        ;;
    *)
        echo "Unknown mode: $MODE" >&2
        exit 1
        ;;
esac

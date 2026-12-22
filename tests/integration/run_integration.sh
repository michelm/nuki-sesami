#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$DIR/../.." && pwd)"
KEEP_UP="${NUKI_KEEP_INTEGRATION_UP:-0}"

detect_engine() {
    if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1 && ! docker --version 2>&1 | grep -qi podman; then
        ENGINE=(docker)
    elif command -v podman >/dev/null 2>&1 && { [[ "$(id -u)" -eq 0 ]] || grep -q "^$(id -un):" /etc/subuid 2>/dev/null; }; then
        ENGINE=(podman)
    elif command -v podman >/dev/null 2>&1 && sudo -n podman info >/dev/null 2>&1; then
        ENGINE=(sudo podman)
    elif command -v docker >/dev/null 2>&1; then
        ENGINE=(docker)
    else
        echo "Error: no working docker or podman engine found" >&2
        exit 1
    fi
}

detect_engine

CONTAINERS=(nuki-int-web nuki-int-sesami nuki-int-sim nuki-int-mosquitto)

stop_stack() {
    for c in "${CONTAINERS[@]}"; do
        "${ENGINE[@]}" kill "$c" >/dev/null 2>&1 || true
        "${ENGINE[@]}" rm -f "$c" >/dev/null 2>&1 || true
    done
}

if [[ "${1:-}" == "--down" ]]; then
    stop_stack
    exit 0
fi

cleanup() {
    if [[ "$KEEP_UP" != "1" ]]; then
        stop_stack
    fi
}
trap cleanup EXIT

echo "==> Building integration service image (${ENGINE[*]})..."
stop_stack
"${ENGINE[@]}" build \
    -t localhost/nuki-sesami-integration:latest \
    -f "$DIR/Dockerfile.service" \
    "$REPO_ROOT"

echo "==> Starting live Mosquitto + Nuki simulator + nuki-sesami + web stack..."
"${ENGINE[@]}" run -d --name nuki-int-mosquitto \
    --network host \
    -v "$DIR/mosquitto.conf:/mosquitto/config/mosquitto.conf:ro" \
    --entrypoint /bin/sh \
    docker.io/library/eclipse-mosquitto:2 \
    -c 'mosquitto_passwd -c -b /mosquitto/config/passwords nuki nuki-test-pass &&
        mosquitto_passwd -b /mosquitto/config/passwords sesami sesami-test-pass &&
        mosquitto_passwd -b /mosquitto/config/passwords android android-test-pass &&
        chown mosquitto:mosquitto /mosquitto/config/passwords &&
        chmod 0600 /mosquitto/config/passwords &&
        exec mosquitto -c /mosquitto/config/mosquitto.conf'

"${ENGINE[@]}" run -d --name nuki-int-sim \
    --network host \
    -e MQTT_HOST=127.0.0.1 \
    -e MQTT_PORT=11883 \
    -e MQTT_USER=nuki \
    -e MQTT_PASS=nuki-test-pass \
    -e NUKI_DEVICE_ID=3807B7EC \
    -e NUKI_SIM_STEP_DELAY="${NUKI_SIM_STEP_DELAY:-0.25}" \
    -e NUKI_SIM_DOOR_CLOSE_DELAY="${NUKI_SIM_DOOR_CLOSE_DELAY:-0.25}" \
    localhost/nuki-sesami-integration:latest simulator

"${ENGINE[@]}" run -d --name nuki-int-sesami \
    --network host \
    -e GPIOZERO_PIN_FACTORY=mock \
    -e MQTT_HOST=127.0.0.1 \
    -e MQTT_PORT=11883 \
    -e MQTT_USER=sesami \
    -e NUKI_SESAMI_PASSWORD=sesami-test-pass \
    -e NUKI_SESAMI_WEB_PASSWORD=web-test-pass \
    -e NUKI_DEVICE_ID=3807B7EC \
    -e DOOR_OPEN_TIME="${DOOR_OPEN_TIME:-3}" \
    -e DOOR_CLOSE_TIME="${DOOR_CLOSE_TIME:-2}" \
    -e LOCK_UNLATCH_TIME="${LOCK_UNLATCH_TIME:-2}" \
    localhost/nuki-sesami-integration:latest controller

"${ENGINE[@]}" run -d --name nuki-int-web \
    --network host \
    -e MQTT_HOST=127.0.0.1 \
    -e MQTT_PORT=11883 \
    -e MQTT_USER=sesami \
    -e NUKI_SESAMI_PASSWORD=sesami-test-pass \
    -e NUKI_SESAMI_WEB_PASSWORD=web-test-pass \
    -e NUKI_DEVICE_ID=3807B7EC \
    -e WEB_HOST=127.0.0.1 \
    -e WEB_PORT=18080 \
    -e WEB_USERNAME=admin \
    localhost/nuki-sesami-integration:latest web

if [[ "${NUKI_WAIT_ONLY:-0}" == "1" ]]; then
    python3 "$DIR/verify_live_stack.py" --wait-only
else
    python3 "$DIR/verify_live_stack.py"
fi

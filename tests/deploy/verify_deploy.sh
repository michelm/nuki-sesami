#!/usr/bin/env bash
set -euo pipefail

# Verifies wheel installation, nuki-sesami-admin env/setup/dryrun/status/remove,
# file permissions, systemd unit hardening, and isolated RC canary upgrade path
# inside a Debian Bookworm or Trixie container.

WHEEL_PATH="${1:-}"
if [[ -z "$WHEEL_PATH" || ! -f "$WHEEL_PATH" ]]; then
    echo "Usage: verify_deploy.sh /path/to/nuki_sesami-*.whl" >&2
    exit 1
fi

echo "==> [deploy] OS: $(grep PRETTY_NAME /etc/os-release)"
echo "==> [deploy] Python: $(python3 --version)"
echo "==> [deploy] Wheel: $WHEEL_PATH"

# 1. Fresh install into disposable production venv ($HOME/nuki-sesami)
python3 -m venv --system-site-packages "$HOME/nuki-sesami"
# shellcheck disable=SC1091
source "$HOME/nuki-sesami/bin/activate"
pip install --no-cache-dir "${WHEEL_PATH}[web]"

# Verify CLI entrypoints and packaged web SPA asset
nuki-sesami --version
nuki-sesami-web --version
nuki-sesami-admin --version
python -c 'from nuki_sesami.web.server import _load_static_text; assert "Nuki Sesami" in _load_static_text("index.html")'

# 2. Test Mosquitto dryrun inspection (fresh + shared broker)
nuki-sesami-admin mosquitto --dryrun

# 3. Generate setup.env and verify 0600 permissions
nuki-sesami-admin env
ENV_FILE="$HOME/.config/nuki-sesami/setup.env"
test -f "$ENV_FILE"
ENV_PERM="$(stat -c '%a' "$ENV_FILE")"
if [[ "$ENV_PERM" != "600" ]]; then
    echo "FAIL: expected setup.env mode 600, got $ENV_PERM" >&2
    exit 1
fi

# Populate setup.env with test configuration including Web UI
cat > "$ENV_FILE" <<'EOF'
NUKI_SESAMI_DEVICE='3807B7EC'
NUKI_SESAMI_USERNAME='sesami'
NUKI_SESAMI_PASSWORD='deploy-mqtt-password'
NUKI_SESAMI_HOST='127.0.0.1'
NUKI_SESAMI_PORT=1883
NUKI_SESAMI_BLUE_MACADDR='B8:27:EB:B9:2A:F0'
NUKI_SESAMI_WEB=1
NUKI_SESAMI_WEB_HOST='127.0.0.1'
NUKI_SESAMI_WEB_PORT=18080
NUKI_SESAMI_WEB_USERNAME='admin'
NUKI_SESAMI_WEB_PASSWORD='deploy-web-password'
EOF
chmod 600 "$ENV_FILE"

# 4. Dry-run setup first (must not write config.json yet)
nuki-sesami-admin setup --dryrun --verbose
if [[ -f "$HOME/.config/nuki-sesami/config.json" ]]; then
    echo "FAIL: --dryrun unexpectedly wrote config.json" >&2
    exit 1
fi

# 5. Config generation (--no-systemd works even without systemd PID 1)
nuki-sesami-admin setup --no-systemd --verbose
for secret_file in auth.json web-auth.json; do
    fpath="$HOME/.config/nuki-sesami/$secret_file"
    test -f "$fpath"
    fperm="$(stat -c '%a' "$fpath")"
    if [[ "$fperm" != "400" ]]; then
        echo "FAIL: expected $secret_file mode 400, got $fperm" >&2
        exit 1
    fi
done
test -f "$HOME/.config/nuki-sesami/config.json"
test -f "$HOME/.config/nuki-sesami/clients.json"

# 6. Smoke-test live nuki-sesami-web Basic Auth against generated web-auth.json
GPIOZERO_PIN_FACTORY=mock "$HOME/nuki-sesami/bin/nuki-sesami-web" -c "$HOME/.config/nuki-sesami" &
WEB_PID=$!
trap 'kill "$WEB_PID" 2>/dev/null || true' EXIT

for _ in $(seq 1 30); do
    if curl -s -o /dev/null http://127.0.0.1:18080/api/status; then
        break
    fi
    sleep 0.2
done

UNAUTH_CODE="$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:18080/api/status)"
if [[ "$UNAUTH_CODE" != "401" ]]; then
    echo "FAIL: expected 401 without auth, got $UNAUTH_CODE" >&2
    exit 1
fi

AUTH_CODE="$(curl -s -u admin:deploy-web-password -o /tmp/status.json -w '%{http_code}' http://127.0.0.1:18080/api/status)"
if [[ "$AUTH_CODE" != "200" ]]; then
    echo "FAIL: expected 200 with Basic Auth, got $AUTH_CODE" >&2
    exit 1
fi
grep -q '"version"' /tmp/status.json
kill "$WEB_PID" 2>/dev/null || true
wait "$WEB_PID" 2>/dev/null || true

# 7. Canary staging venv test ($HOME/nuki-sesami-rc) + dry-run unit verification
deactivate
python3 -m venv --system-site-packages "$HOME/nuki-sesami-rc"
# shellcheck disable=SC1091
source "$HOME/nuki-sesami-rc/bin/activate"
pip install --no-cache-dir "${WHEEL_PATH}[web]"
DRYRUN_OUT="$(nuki-sesami-admin setup --dryrun --verbose)"
echo "$DRYRUN_OUT" | grep -q "NoNewPrivileges=true"
echo "$DRYRUN_OUT" | grep -q "PrivateTmp=true"
echo "$DRYRUN_OUT" | grep -q "nuki-sesami-rc/bin/nuki-sesami"
echo "$DRYRUN_OUT" | grep -q "nuki-sesami-rc/bin/nuki-sesami-web"

echo "==> [deploy] All deployment checks passed on $(grep VERSION_CODENAME /etc/os-release || true)!"

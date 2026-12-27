# Nuki Sesami Web UI (`nuki-sesami-web`) Design

## Overview

`nuki-sesami-web` is an optional, lightweight web interface for `nuki-sesami` that provides **door control** (`open`, `openhold`, `close`) and **live status monitoring** from any desktop or mobile browser.

It is designed as a sibling service to `nuki-sesami-bluez`, communicating exclusively over the existing **MQTT** broker rather than introducing separate file-based IPC or modifying the core door controller.

## Architecture and Data Flow

```text
Browser (Phone / Desktop / Installed PWA)
   │  HTTPS (via Caddy/nginx or Tailscale)
   │  ├── GET  /                      → Static SPA (HTML/CSS/JS)
   │  ├── GET  /manifest.json         → PWA Web App Manifest
   │  ├── GET  /icon.svg              → PWA / Favicon SVG icon
   │  ├── GET  /api/status            → Current status JSON snapshot
   │  ├── GET  /api/history           → Recent events ring buffer (max 50)
   │  ├── GET  /api/provisioning      → Password-free Android config payload + deep link
   │  ├── GET  /api/provisioning/qr.svg → SVG QR code for Android app pairing
   │  ├── GET  /api/events            → SSE stream (real-time status pushes)
   │  └── POST /api/door              → Door command (open / openhold / close)
   ▼
nuki-sesami-web  (aiohttp + aiomqtt on a single asyncio event loop, optional MQTT TLS)
   │  ├── Sub: nuki/<DEVID>/{state,doorsensorState,connected,batteryChargeState,batteryCritical,batteryCharging}
   │  │        sesami/<DEVID>/{online,state,mode,relay/openclose,relay/openhold,relay/opendoor,version}
   │  └── Pub: sesami/<DEVID>/request/state
   ▼
Mosquitto MQTT Broker
   ▲
   ├── nuki-sesami        (door controller — publishes retained state + online LWT)
   ├── nuki-sesami-bluez  (Bluetooth bridge)
   └── Nuki 3.0 Pro       (smart lock)
```

### Why MQTT (and not file-based IPC)

- **Zero changes to core services**: `nuki-sesami` already publishes retained state on `sesami/<DEVID>/*` and accepts commands on `sesami/<DEVID>/request/state`; the Nuki smart lock publishes lock and door-sensor state on `nuki/<DEVID>/*`.
- **Real-time push without polling**: `aiomqtt` receives updates immediately from Mosquitto and fans them out to browsers over Server-Sent Events (SSE).
- **No SD card wear or file race conditions**: Avoids frequent status writes to Raspberry Pi storage and avoids command-queue edge cases such as partial reads, lock contention, or stale queued commands surviving a restart.

## Packaging and Module Layout

- **Optional extra**: Installed via `pip install "nuki-sesami[web]"` (`aiohttp>=3.10` under `[project.optional-dependencies].web`) so headless Raspberry Pi installs without a web UI stay minimal.
- **CLI entry point**: `nuki-sesami-web = "nuki_sesami.web:main"`.
- **Package structure**:
  - `src/nuki_sesami/web/__init__.py` — Public entry point export (`main`).
  - `src/nuki_sesami/web/auth.py` — Salted `scrypt` password hashing/verification (`hashlib.scrypt` + `hmac.compare_digest`), `web-auth.json` loading/creation, and HTTP Basic Auth verification.
  - `src/nuki_sesami/web/server.py` — `SesamiWebAgent` (MQTT state tracker and SSE fan-out), `aiohttp.web.Application` factory, HTTP/SSE route handlers, auth and rate-limit enforcement, and CLI `main()`.
  - `src/nuki_sesami/web/static/index.html` — Zero-build, self-contained mobile-first SPA (HTML, CSS, and vanilla JS).
  - `src/nuki_sesami/web/static/manifest.json` & `icon.svg` — PWA manifest and vector icon for home-screen installation.
  - `src/nuki_sesami/provisioning.py` — Shared password-free provisioning payload, `nuki-sesami://configure` deep link, and `segno` QR (SVG/terminal) helpers used by both `nuki-sesami-web` and `nuki-sesami-admin export-config`.
- **Configuration & Admin integration**:
  - `src/nuki_sesami/config.py` — Optional `WebConfig` (`host: str = "127.0.0.1"`, `port: int = 8080`) and MQTT TLS options (`tls`, `ca-certs`) on `SesamiConfig`, backward-compatible with existing `config.json` files.
  - `src/nuki_sesami/admin.py` — Optional `nuki-sesami-web` systemd unit (`Type=notify`, `WatchdogSec=30s`, `After=network.target mosquitto.service`, non-root `User=`/`Group=`) enabled via `--web` / `NUKI_SESAMI_WEB`, `web-auth.json` (`0400`) creation using `NUKI_SESAMI_WEB_PASSWORD`, `nuki-sesami-admin env` template generation, and automatic `~/.config/nuki-sesami/setup.env` loading.

## Runtime Design (`SesamiWebAgent` + `aiohttp`)

Both `aiohttp` and `aiomqtt` run on the same `asyncio` event loop:

1. **MQTT & systemd lifecycle**:
   - Started via `app.on_startup` and cancelled cleanly on `app.on_cleanup`; systemd readiness and watchdog heartbeats (`READY=1`, `WATCHDOG=1`, `STOPPING=1`) are emitted via `app.cleanup_ctx`.
   - Reuses `mqtt_retry_loop()`, `mqtt_payload_decode()`, and `build_mqtt_tls_context()` from `nuki_sesami.util`.
   - Subscribes to:
     - `nuki/<DEVID>/state`, `doorsensorState`, `connected`, `batteryChargeState`, `batteryCritical`, `batteryCharging`
     - `sesami/<DEVID>/online`, `state`, `mode`, `relay/openclose`, `relay/openhold`, `relay/opendoor`, `version`
   - Tracks `connected: bool` (`True` while connected and subscribed to Mosquitto, `False` on `aiomqtt.MqttError` or disconnect) alongside `online` (controller LWT) and `nuki.connected` (lock link), broadcasting state transitions immediately so connected browsers show clear offline warnings.
2. **State, event history, and SSE fan-out**:
   - `SesamiWebAgent` stores the latest lock, door sensor, lock connectivity/battery telemetry, controller liveness, door state/mode, relay states, service version, and MQTT connectivity flag.
   - Records state transitions and web door commands in a bounded 50-entry in-memory ring buffer (`GET /api/history`, newest first).
   - Maintains a bounded set of active SSE client queues (capped at a maximum client count; slow consumers drop oldest queued snapshots to avoid unbounded memory usage).
   - Each `GET /api/events` stream immediately sends the current snapshot on connect, pushes every subsequent update as `event: status`, and emits a `: keepalive` comment every 15 seconds.

## HTTP and SSE API

When `<cpath>/web-auth.json` is configured, all endpoints require HTTP Basic Auth.

| Method & Path | Purpose | Response / Behavior |
| --- | --- | --- |
| `GET /` | Serve mobile-first web UI (PWA) | `200 text/html` |
| `GET /manifest.json` | Serve PWA Web App Manifest | `200 application/manifest+json` |
| `GET /icon.svg` | Serve PWA / favicon SVG icon | `200 image/svg+xml` |
| `GET /api/status` | Snapshot of current state | `200 application/json` |
| `GET /api/history` | Recent state transitions & commands | `200 application/json` (`{"events": [...]}` — up to 50 newest-first entries) |
| `GET /api/provisioning` | Android app provisioning payload | `200 application/json` (`{"uri", "payload", "qr_svg_url"}`, `Cache-Control: no-store`, password omitted); `404` if config unavailable |
| `GET /api/provisioning/qr.svg` | Provisioning QR code SVG | `200 image/svg+xml` (`Cache-Control: no-store`); `404` if config unavailable |
| `GET /api/events` | Real-time status stream | `200 text/event-stream` (`event: status\ndata: {...}\n\n`) |
| `POST /api/door` | Request door action | Requires `Content-Type: application/json` (`415` otherwise). JSON body `{"door_request_state": 1 \| 2 \| 3}` (or `"close" \| "open" \| "openhold"`). Publishes integer value to `sesami/<DEVID>/request/state`. Returns `202 Accepted`, `400 Bad Request` on invalid input, `429 Too Many Requests` when rate-limited, or `503 Service Unavailable` when MQTT is disconnected. |

### Status JSON Schema

Matches the Bluetooth JSON-RPC `status` schema (protocol contract `1.1.0`), extended with `connected` and human-readable enum names (telemetry fields `online`, `nuki.connected`, and `nuki.battery*` are included once received from MQTT):

```json
{
  "connected": true,
  "online": true,
  "nuki": {
    "lock": 1,
    "lock_name": "locked",
    "doorsensor": 2,
    "doorsensor_name": "door_closed",
    "connected": true,
    "battery": 85,
    "battery_critical": false,
    "battery_charging": false
  },
  "door": {
    "state": 0,
    "state_name": "closed",
    "mode": 0,
    "mode_name": "openclose"
  },
  "relay": {
    "openclose": true,
    "openhold": false,
    "opendoor": false
  },
  "version": "3.1.0"
}
```

## Frontend UX

Mirrors the Android app (`nuki-sesami-app`):

- **Primary controls**:
  - Single large action button matching `nuki-sesami-app`: displays `open` (enabled) when `door.state == closed` and controller is online, switches to `close` (enabled) when `door.state == openhold`, and displays `---` (disabled) while disconnected, when controller is offline, or while `door.state == opened` (opening in `openclose` mode or closing after leaving `openhold` mode).
  - **Hold door open** toggle (sends `openhold` (`3`) instead of `open` (`2`); enabled only while connected, controller online, and `door.state == closed`).
- **Live status panel**:
  - Header connection badge reflecting MQTT/SSE connection, controller LWT (`online`), and Nuki lock link (`nuki.connected`).
  - Lock state, door sensor state, lock battery level (highlighting low/charging states), door state/mode, relay indicators (`openclose`, `openhold`, `opendoor`), and service version.
- **Recent Activity card**: Collapsible `<details>` panel listing up to 50 recent door/lock/controller/command events fetched from `GET /api/history`.
- **Pair Android App card**: Collapsible `<details>` panel rendering `/api/provisioning/qr.svg` alongside an **Open in App** (`nuki-sesami://configure`) button and **Copy link** button.
- **PWA & live updates**: Includes `/manifest.json` + `/icon.svg` for mobile home-screen installation, and uses native `EventSource("/api/events")` with automatic reconnect and backoff on terminal errors.

## Security and Operational Guardrails

- **Authentication**: HTTP Basic Auth verified against a salted `scrypt` password hash stored in `<cpath>/web-auth.json` (`mode 0400`), with `scrypt` verification offloaded to a worker thread via `asyncio.to_thread()` to avoid blocking the event loop. Per-IP failed login attempts are rate-limited (`429 Too Many Requests` with `Retry-After`). MQTT credentials in `auth.json` are never exposed to browsers, and provisioning responses omit passwords and set `Cache-Control: no-store`.
- **Safe default binding**: Defaults to `127.0.0.1:8080`, intended to sit behind a TLS-terminating reverse proxy (Caddy/nginx) or explicit LAN/VPN bind (`--host` / `config.json`).
- **Command validation & rate limiting**:
  - Enforces `Content-Type: application/json` (`415 Unsupported Media Type`) and rejects `door_request_state == 0` (`none`) or unknown values (`400`).
  - Enforces a minimum cooldown interval (default 2 seconds) between accepted `POST /api/door` commands, returning `429 Too Many Requests` on bursts.
  - Audit-logs every command with client IP and requested action to `stdout`/`journald` (or `<log-dir>/nuki-sesami-web.log` when `--log-dir` is specified).

## Testing Strategy

- `tests/test_web.py` using `aiohttp.test_utils`:
  - Auth enforcement (`401` on missing/invalid credentials, `429` on repeated auth failures, `200` on valid credentials, open access when auth is unconfigured).
  - `GET /`, `/manifest.json`, `/icon.svg`, `/api/status`, `/api/history`, `/api/provisioning`, and `/api/provisioning/qr.svg` (including `Cache-Control: no-store` and loopback host rewriting).
  - `GET /api/events` streams the initial status snapshot and live updates (including LWT and Nuki battery telemetry).
  - `POST /api/door` validates `Content-Type` (`415`), integer and string payloads, rejects `none`/invalid payloads (`400`), publishes to `sesami/<DEVID>/request/state` (`202`), returns `503` when MQTT is disconnected, and enforces rate limiting (`429`).
- `tests/test_config.py`, `tests/test_admin.py`, `tests/test_doctor.py`, and `tests/test_provisioning.py`:
  - Optional `web` and MQTT TLS config defaults and validation.
  - `web-auth.json` atomic creation (`0400`) and optional `nuki-sesami-web` `Type=notify` systemd unit setup/removal.
  - Provisioning deep link, JSON, and `segno` QR rendering.

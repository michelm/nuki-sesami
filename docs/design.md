# Nuki Sesami Web UI (`nuki-sesami-web`) Design

## Overview

`nuki-sesami-web` is an optional, lightweight web interface for `nuki-sesami` that provides **door control** (`open`, `openhold`, `close`) and **live status monitoring** from any desktop or mobile browser.

It is designed as a sibling service to `nuki-sesami-bluez`, communicating exclusively over the existing **MQTT** broker rather than introducing separate file-based IPC or modifying the core door controller.

## Architecture and Data Flow

```text
Browser (Phone / Desktop)
   │  HTTPS (via Caddy/nginx or Tailscale)
   │  ├── GET  /             → Static SPA (HTML/CSS/JS)
   │  ├── GET  /api/status   → Current status JSON snapshot
   │  ├── GET  /api/events   → SSE stream (real-time status pushes)
   │  └── POST /api/door     → Door command (open / openhold / close)
   ▼
nuki-sesami-web  (aiohttp + aiomqtt on a single asyncio event loop)
   │  ├── Sub: nuki/<DEVID>/{state,doorsensorState}
   │  │        sesami/<DEVID>/{state,mode,relay/openclose,relay/openhold,relay/opendoor,version}
   │  └── Pub: sesami/<DEVID>/request/state
   ▼
Mosquitto MQTT Broker
   ▲
   ├── nuki-sesami        (door controller — unchanged)
   ├── nuki-sesami-bluez  (Bluetooth bridge — unchanged)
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
- **Configuration & Admin integration**:
  - `src/nuki_sesami/config.py` — Optional `WebConfig` (`host: str = "127.0.0.1"`, `port: int = 8080`) on `SesamiConfig`, backward-compatible with existing `config.json` files.
  - `src/nuki_sesami/admin.py` — Optional `nuki-sesami-web` systemd unit (`After=network.target mosquitto.service`, non-root `User=`/`Group=`) enabled via `--web` / `NUKI_SESAMI_WEB`, `web-auth.json` (`0400`) creation using `NUKI_SESAMI_WEB_PASSWORD`, `nuki-sesami-admin env` template generation, and automatic `~/.config/nuki-sesami/setup.env` loading.

## Runtime Design (`SesamiWebAgent` + `aiohttp`)

Both `aiohttp` and `aiomqtt` run on the same `asyncio` event loop:

1. **MQTT lifecycle**:
   - Started via `app.on_startup` and cancelled cleanly on `app.on_cleanup`.
   - Reuses `mqtt_retry_loop()` and `mqtt_payload_decode()` from `nuki_sesami.util`.
   - Subscribes to:
     - `nuki/<DEVID>/state`
     - `nuki/<DEVID>/doorsensorState`
     - `sesami/<DEVID>/state`
     - `sesami/<DEVID>/mode`
     - `sesami/<DEVID>/relay/openclose`
     - `sesami/<DEVID>/relay/openhold`
     - `sesami/<DEVID>/relay/opendoor`
     - `sesami/<DEVID>/version`
   - Tracks `connected: bool` (`True` while connected and subscribed to Mosquitto, `False` on `aiomqtt.MqttError` or disconnect) and broadcasts state transitions immediately so connected browsers show a disconnected warning.
2. **State and SSE fan-out**:
   - `SesamiWebAgent` stores the latest lock, door sensor, door state/mode, relay states, service version, and MQTT connectivity flag.
   - Maintains a bounded set of active SSE client queues (capped at a maximum client count; slow consumers drop oldest queued snapshots to avoid unbounded memory usage).
   - Each `GET /api/events` stream immediately sends the current snapshot on connect, pushes every subsequent update as `event: status`, and emits a `: keepalive` comment every 15 seconds.

## HTTP and SSE API

When `<cpath>/web-auth.json` is configured, all endpoints require HTTP Basic Auth.

| Method & Path | Purpose | Response / Behavior |
| --- | --- | --- |
| `GET /` | Serve mobile-first web UI | `200 text/html` |
| `GET /api/status` | Snapshot of current state | `200 application/json` |
| `GET /api/events` | Real-time status stream | `200 text/event-stream` (`event: status\ndata: {...}\n\n`) |
| `POST /api/door` | Request door action | JSON body `{"door_request_state": 1 \| 2 \| 3}` (or `"close" \| "open" \| "openhold"`). Publishes integer value to `sesami/<DEVID>/request/state`. Returns `202 Accepted`, `400 Bad Request` on invalid input, `429 Too Many Requests` when rate-limited, or `503 Service Unavailable` when MQTT is disconnected. |

### Status JSON Schema

Matches the Bluetooth JSON-RPC `status` schema, extended with `connected` and human-readable enum names:

```json
{
  "connected": true,
  "nuki": {
    "lock": 1,
    "lock_name": "locked",
    "doorsensor": 2,
    "doorsensor_name": "door_closed"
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
  "version": "3.0.1"
}
```

## Frontend UX

Mirrors the Android app (`nuki-sesami-app`):

- **Primary controls**:
  - Single large action button matching `nuki-sesami-app`: displays `open` (enabled) when `door.state == closed`, switches to `close` (enabled) when `door.state == openhold`, and displays `---` (disabled) while disconnected or while `door.state == opened` (opening in `openclose` mode or closing after leaving `openhold` mode).
  - **Hold door open** toggle (sends `openhold` (`3`) instead of `open` (`2`); enabled only while connected and `door.state == closed`).
- **Live status panel**:
  - Connection status indicator (green when MQTT and SSE are connected, warning state otherwise).
  - Lock state, door sensor state, door state/mode, relay indicators (`openclose`, `openhold`, `opendoor`), and service version.
- Uses native `EventSource("/api/events")` with automatic reconnect.

## Security and Operational Guardrails

- **Authentication**: HTTP Basic Auth verified against a salted `scrypt` password hash stored in `<cpath>/web-auth.json` (`mode 0400`). MQTT credentials in `auth.json` are never exposed to browsers.
- **Safe default binding**: Defaults to `127.0.0.1:8080`, intended to sit behind a TLS-terminating reverse proxy (Caddy/nginx) or explicit LAN/VPN bind (`--host` / `config.json`).
- **Command validation & rate limiting**:
  - Rejects `door_request_state == 0` (`none`) and unknown values with `400`.
  - Enforces a minimum cooldown interval (default 2 seconds) between accepted `POST /api/door` commands, returning `429 Too Many Requests` on bursts.
  - Audit-logs every command with client IP and requested action to `stdout`/`journald` (or `<log-dir>/nuki-sesami-web.log` when `--log-dir` is specified).

## Testing Strategy

- `tests/test_web.py` using `aiohttp.test_utils`:
  - Auth enforcement (`401` on missing/invalid credentials, `200` on valid credentials, open access when auth is unconfigured).
  - `GET /` serves the SPA HTML and `GET /api/status` reflects MQTT updates and disconnect transitions.
  - `GET /api/events` streams the initial status snapshot and live updates.
  - `POST /api/door` validates integer and string payloads, rejects `none`/invalid payloads (`400`), publishes to `sesami/<DEVID>/request/state` (`202`), returns `503` when MQTT is disconnected, and enforces rate limiting (`429`).
- `tests/test_config.py` and `tests/test_admin.py`:
  - Optional `web` config defaults and port range validation.
  - `web-auth.json` atomic creation (`0400`) and optional `nuki-sesami-web` systemd unit setup/removal.

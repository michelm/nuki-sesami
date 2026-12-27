# Nuki Sesami

Open (and hold) an electric door equipped with a _Nuki 3.0 Pro_ smart lock using a wired pushbutton, a browser-based web UI, and/or a smartphone with the _Nuki Sesami_ app.

## Overview

An electric door controller needs trigger signals to be _opened_, _closed_, or _held open_. **Nuki Sesami** provides this logic for an _ERREKA Smart Evolution Pro_ electric door controller paired with a _Nuki 3.0 Pro_ smart lock.

![nuki-sesami-overview](https://raw.githubusercontent.com/michelm/nuki-sesami/main/nuki-sesami-overview.png)

- **Nuki app / peripherals**: When the smart lock is _unlatched_ (e.g., via the _Nuki_ app or _Nuki Fob_), the `nuki-sesami` service triggers the door to open and close automatically.
- **Pushbutton**: Pressing a pushbutton wired to the Raspberry Pi opens (and optionally holds open) or closes the door depending on the configured pushbutton mode.
- **Web UI *(optional)***: The built-in `nuki-sesami-web` service provides an installable mobile-first PWA with live status, lock battery & liveness telemetry, recent activity history, Android app QR pairing, and door controls over MQTT.
- **Smartphone app *(optional)***: The [_Nuki Sesami_ Android App](https://github.com/michelm/nuki-sesami-app) can open, hold open, or close the door over Auto/MQTT/Bluetooth (via `nuki-sesami-bluez`), and can be configured via QR code or deep link exported from `nuki-sesami`.

Communication between `nuki-sesami` services and the _Nuki 3.0 Pro_ smart lock uses MQTT (for example, a _Mosquitto_ broker running on the same Raspberry Pi).

### Contents

- [Requirements](#requirements)
- [Hardware Setup](#hardware-setup)
- [Installation and Setup](#installation-and-setup)
- [Upgrading](#upgrading)
- [Operation and Web UI](#operation-and-web-ui)
- [Verification and Troubleshooting](#verification-and-troubleshooting)
- [CLI Reference and Configuration](#cli-reference-and-configuration)
- [MQTT Topics and Bluetooth Protocol](#mqtt-topics-and-bluetooth-protocol)
- [Development and Testing](#development-and-testing)

## Requirements

- [Nuki 3.0 Pro smart lock](https://nuki.io/en/smart-lock-pro/)
- **ERREKA Smart Evolution Pro** electric door controller
- [Raspberry Pi 3 Model B](https://www.raspberrypi.org/) (or newer) running [Raspberry Pi OS](https://www.raspberrypi.com/software/) **Bookworm** or **Trixie** (**Python >= 3.11**)
- [Waveshare RPi Relay Board](https://www.waveshare.com/wiki/RPi_Relay_Board)
- MQTT broker ([Mosquitto](https://mosquitto.org/)), typically running on the same Raspberry Pi
- Pushbutton connected to the Raspberry Pi / relay board
- *(Optional)* Any modern desktop/mobile browser for `nuki-sesami-web`, or an Android (**12+**) smartphone with the [_Nuki Sesami_ app](https://github.com/michelm/nuki-sesami-app)

## Hardware Setup

In the _BATS_ programming menu of the _ERREKA Smart Evolution Pro_ controller, enable the external operating mode switch:

- Function **FC01** == `OFF`: door operates in _open/close_ mode when switch is in position **I**
- Function **FC07** == `ON`: door operates in _open and hold_ mode when switch is in position **II**

Wire the Waveshare relay board and pushbutton to the Raspberry Pi and ERREKA controller as shown below:

![nuki-sesami-wiring](https://raw.githubusercontent.com/michelm/nuki-sesami/main/nuki-raspi-door-erreka.png)

## Installation and Setup

### 1. System packages and Python package

Install the required OS packages and `nuki-sesami` inside a virtual environment:

```bash
sudo apt update
sudo apt-get install -y python3-pip python3-venv python3-gpiozero bluez pi-bluetooth
python3 -m venv --system-site-packages "$HOME/nuki-sesami"
source "$HOME/nuki-sesami/bin/activate"
pip install nuki-sesami
```

To also install the optional web interface (`nuki-sesami-web`), install with the `web` extra instead:

```bash
pip install "nuki-sesami[web]"
```

### 2. Mosquitto MQTT broker

With the virtual environment activated, install and configure Mosquitto on the Raspberry Pi:

```bash
nuki-sesami-admin mosquitto
```

This command is idempotent and:

- Installs `mosquitto` and `mosquitto-clients` (if missing) and enables `mosquitto.service`.
- Creates `/etc/mosquitto/passwords` (or reuses an existing `password_file`) and prompts interactively for any missing MQTT users (`nuki`, `sesami`, `android`).
- Configures `/etc/mosquitto/conf.d/nuki-sesami.conf` on a fresh install and starts or reloads `mosquitto.service`.

Optional Mosquitto hardening flags:

- **Least-privilege topic ACLs**: Pass `--mosquitto-acl -d <DEVID>` to generate `/etc/mosquitto/nuki-sesami.acl`, restricting `nuki`, `sesami`, and `android` to only the topics each client needs.
- **TLS listener**: Pass `--mosquitto-tls-port 8883 --mosquitto-certfile <cert.pem> --mosquitto-keyfile <key.pem>` to configure an additional encrypted MQTT listener.

> [!TIP]
> Running on a **shared Mosquitto broker** (e.g., alongside Home Assistant or Zigbee2MQTT)? Preview first with `nuki-sesami-admin mosquitto --dryrun`.

<details>
<summary>Shared-broker safety details</summary>

- Inspects `/etc/mosquitto/mosquitto.conf` and `/etc/mosquitto/conf.d/*.conf` before making any changes.
- Refuses to auto-edit if external auth plugins (`plugin`/`auth_plugin`), `per_listener_settings true`, or multiple `password_file` directives are configured, and warns if an `acl_file` is present.
- Never overwrites an existing non-empty `password_file` and never adds a duplicate listener; reloads credentials via `systemctl reload` (`SIGHUP`) so existing clients stay connected.
- Automatically rolls back `/etc/mosquitto/conf.d/nuki-sesami.conf` if `mosquitto.service` fails to restart.

</details>

### 3. Nuki smart lock MQTT configuration

Configure the smart lock in the _Nuki_ smartphone app:

- Open **Settings** > **Features & Configuration** > **MQTT**.
- Enable **MQTT** with:
  - **Host name**: hostname or IP address of the Raspberry Pi running Mosquitto
  - **User name**: `nuki`
  - **Password**: password configured for the `nuki` user
  - **Auto discovery**: on
  - **Allow locking**: on

Verify MQTT connectivity from the Raspberry Pi:

```bash
mosquitto_sub -h <mqtt-broker-hostname> -p 1883 -u sesami -P <sesami-password> -t nuki/<DEVID>/state
```

Where `<DEVID>` is the hexadecimal Nuki device ID (e.g., `3807B7EC`), found in the _Nuki_ app under **Settings** > **Features & Configuration** > **General**.

### 4. Configure and start Nuki Sesami services

With the virtual environment still active, generate a restricted (`0600`) environment template at `~/.config/nuki-sesami/setup.env`, fill in your values, and run `setup` and `status`:

```bash
nuki-sesami-admin env                             # creates ~/.config/nuki-sesami/setup.env (0600)
${EDITOR:-nano} ~/.config/nuki-sesami/setup.env   # fill in device ID, Bluetooth MAC, and passwords
nuki-sesami-admin setup --verbose                 # auto-loads ~/.config/nuki-sesami/setup.env
nuki-sesami-admin status
```

What this does:

- `nuki-sesami-admin env` pre-fills `NUKI_SESAMI_BLUE_MACADDR` automatically from `bluetoothctl list` when available (run `bluetoothctl list` manually if left blank).
- `nuki-sesami-admin setup` writes `config.json`, `auth.json` (`0400`), and `clients.json` into `~/.config/nuki-sesami/`, then installs, enables, and restarts `nuki-sesami.service` and `nuki-sesami-bluez.service` running as your user (with `Type=notify`, `WatchdogSec=30s`, `SupplementaryGroups=gpio` / `bluetooth`, `NoNewPrivileges=true`, and `PrivateTmp=true`).
- To connect to Mosquitto over **TLS**, enable `--mqtt-tls` (and optionally `--mqtt-ca-certs <ca.pem>`) via CLI flags or `NUKI_SESAMI_MQTT_TLS=1` / `NUKI_SESAMI_MQTT_CA_CERTS` in `setup.env`.
- To auto-close the door if left in `openhold` mode past a safety limit, set `NUKI_SESAMI_OPENHOLD_MAX_TIME` (seconds, `0` disables) or pass `--openhold-max-time`.
- To also enable the optional **Web UI**, make sure you installed `"nuki-sesami[web]"` in Step 1 and uncomment `NUKI_SESAMI_WEB=1`, `NUKI_SESAMI_WEB_USERNAME`, and `NUKI_SESAMI_WEB_PASSWORD` in `~/.config/nuki-sesami/setup.env` before running `setup` (this also writes `web-auth.json` (`0400`) and installs `nuki-sesami-web.service` with no extra device groups).
- Pass `--dryrun` to preview all generated files and commands without making changes, `--no-systemd` to write only the configuration files without installing systemd services, or run `nuki-sesami-admin remove` to stop, disable, and remove all installed services.

### 5. Pair Bluetooth smartphones *(optional)*

Skip this step if you do not use Bluetooth (for example, if you only use the Nuki app, pushbutton, Web UI, or the _Nuki Sesami_ Android app over MQTT). Otherwise, pair each smartphone that will connect via Bluetooth with the Raspberry Pi by making the Pi discoverable and initiating the pairing request from the smartphone:

1. Verify Bluetooth is running on the Raspberry Pi:
   ```bash
   sudo systemctl status --no-pager bluetooth.service
   ```
2. Start `bluetoothctl` on the Raspberry Pi, note the Pi's Bluetooth MAC address, and make it discoverable and ready to accept pairing requests:
   ```bash
   sudo bluetoothctl
   list              # note the Raspberry Pi's Bluetooth MAC address (and hostname)
   power on
   agent on
   default-agent
   pairable on
   discoverable on
   ```
   *(By default, `discoverable on` stays active for 3 minutes; re-run it if it times out before pairing.)*
3. On the smartphone, open **Settings** > **Connected devices** > **Pair new device** (or **Settings** > **Bluetooth**), look up the Raspberry Pi by its Bluetooth MAC address (or hostname) in the list of available devices, and tap it to initiate the pairing request.
4. Accept the pairing request on both devices:
   - Confirm the passkey and tap **Pair** on the smartphone.
   - Enter `yes` in `bluetoothctl` on the Raspberry Pi to confirm the passkey (and `yes` again if prompted to authorize the service).
5. In `bluetoothctl`, trust the smartphone so it can reconnect automatically (its address is shown in the pairing output, or via `devices Paired`), and disable discoverable mode once all smartphones are paired:
   ```bash
   trust <smartphone-bluetooth-address>
   # repeat steps 3–5 for any additional smartphones
   discoverable off
   pairable off
   quit
   ```

In the _Nuki Sesami_ Android app settings, select **Auto** or **Bluetooth** and configure the Raspberry Pi's Bluetooth MAC address and RFCOMM channel (default `4`), or import the full configuration automatically as shown below.

### 6. Provision the Android app *(optional)*

To avoid entering device IDs, MQTT broker settings, and Bluetooth addresses manually in [_Nuki Sesami_ Android App](https://github.com/michelm/nuki-sesami-app) v2.0+, export a password-free provisioning QR code, `nuki-sesami://configure` deep link, or JSON snippet:

```bash
# Print deep link, terminal QR code, and JSON payload (override host if config.json uses localhost)
nuki-sesami-admin export-config --export-host raspi-door.local

# Output a single format: all | uri | json | qr
nuki-sesami-admin export-config --export-format qr --export-host 192.168.1.50
```

Scan the QR code via **Settings** > **Scan QR** (or paste the link/JSON via **Paste config**) in the Android app, or open the collapsible **Pair Android App** card directly inside `nuki-sesami-web`. For security, the MQTT password is never included in provisioning exports and must be entered once in the app.

## Upgrading

Upgrading reuses your existing virtual environment and `~/.config/nuki-sesami/` configuration:

```bash
source "$HOME/nuki-sesami/bin/activate"
pip install --upgrade nuki-sesami          # or: pip install --upgrade "nuki-sesami[web]"
nuki-sesami-admin setup
nuki-sesami-admin status
```

## Operation and Web UI

### Door controller operation

Once set up, the smart lock works normally via the _Nuki_ app or _Nuki_ peripherals (such as the _Nuki Fob_). When the lock transitions from `unlatching` to `unlatched`, `nuki-sesami` pulses **Relay CH1** (`opendoor`) for 1 second to open the electric door.

The pushbutton supports three modes (`NUKI_SESAMI_PUSHBUTTON` / `-B` / `"pushbutton"` in `config.json`):

- **`openhold`** *(default)*: Press once to unlatch the lock, open the door, and hold it open (`openhold` mode) until pressed again to close.
- **`open`**: Press once to unlatch the lock and open the door momentarily; it closes automatically after a few seconds.
- **`toggle`**: Cycles between `open`, `openhold`, and `closed`.

At startup, the controller initializes into _open/close_ mode: **Relay CH3** (`openclose`) active and **Relay CH2** (`openhold`) inactive. In `openhold` mode, those two relays flip (**Relay CH2** active, **Relay CH3** inactive). If `openhold-max-time` (`--openhold-max-time` / `NUKI_SESAMI_OPENHOLD_MAX_TIME`) is set to a positive number of seconds, the controller automatically exits `openhold` mode and closes the door when the safety timer expires.

The controller also publishes a retained MQTT Last Will & Testament (LWT) on `sesami/<DEVID>/online` (`1` while running, `0` on graceful shutdown or unexpected broker disconnect) so clients immediately detect when the service goes offline.

### Web UI *(optional)*

`nuki-sesami-web` provides a lightweight `aiohttp` + Server-Sent Events (SSE) mobile-first **Progressive Web App (PWA)** for door control and live status over MQTT (requires `pip install "nuki-sesami[web]"`). It can be added to a phone's home screen, surfaces controller/lock offline states and Nuki battery telemetry, includes a collapsible **Recent Activity** log (last 50 events), and offers a collapsible **Pair Android App** card with a live QR code and deep link.

**Accessing the Web UI:**

By default `nuki-sesami-web` binds to `127.0.0.1:8080` and requires HTTP Basic Auth (configured via `web-auth.json`):

- **Recommended (HTTPS)**: Put a TLS reverse proxy (e.g., Caddy or nginx) in front of `http://127.0.0.1:8080`, or expose it over a private VPN (Tailscale / WireGuard).
- **Quick local test via SSH tunnel**: Run `ssh -L 8080:127.0.0.1:8080 <user>@<pi-host>` from your laptop and open `http://localhost:8080`.
- **Trusted LAN access**: Set `NUKI_SESAMI_WEB_HOST='0.0.0.0'` in `~/.config/nuki-sesami/setup.env`, re-run `nuki-sesami-admin setup`, and open `http://<pi-host>:8080`.

**HTTP / SSE endpoints:**

- `GET /` — Mobile-first single-page web UI (PWA)
- `GET /manifest.json`, `GET /icon.svg` — PWA web app manifest and app icon
- `GET /api/status` — Current JSON status snapshot (lock, door sensor, lock link & battery, controller online LWT, door state/mode, relays, version, MQTT connection)
- `GET /api/history` — Recent door, lock, controller, and web command events (bounded 50-event ring buffer, newest first)
- `GET /api/provisioning` — Password-free Android app provisioning payload (`uri`, `payload`, `qr_svg_url`; `Cache-Control: no-store`)
- `GET /api/provisioning/qr.svg` — SVG QR code encoding the `nuki-sesami://configure` deep link (`Cache-Control: no-store`)
- `GET /api/events` — Real-time SSE status stream
- `POST /api/door` — Door request (`{"door_request_state": "open" | "openhold" | "close"}` or `1`/`2`/`3`)

See [docs/design.md](https://github.com/michelm/nuki-sesami/blob/main/docs/design.md) for the full web UI architecture, security model, and API specification.

## Verification and Troubleshooting

Run the built-in health diagnostics to verify configuration, secret file permissions, live MQTT connectivity, Bluetooth adapter status, GPIO availability, and systemd units in one pass:

```bash
nuki-sesami-admin doctor
```

Check installed service status and follow live logs:

```bash
nuki-sesami-admin status
journalctl -u 'nuki-sesami*' -f
```

Test Bluetooth connectivity without the smartphone app using `nuki-sesami-bluetest`:

```bash
# Stream status messages until Ctrl-C (default --channel 4, --maxrecv 0 == infinite)
nuki-sesami-bluetest -a <pi-bluetooth-mac> --verbose

# Send a single 'open' request (1=close, 2=open, 3=openhold) and print 2 status updates
nuki-sesami-bluetest -a <pi-bluetooth-mac> -c 4 -r 2 -m 2
```

## CLI Reference and Configuration

The package installs the following commands:

| Command | Purpose |
| --- | --- |
| `nuki-sesami` | Main electric door controller daemon (GPIO + MQTT) |
| `nuki-sesami-bluez` | Bluetooth RFCOMM-to-MQTT bridge for the smartphone app |
| `nuki-sesami-web` | *(Optional)* Web UI (HTTP + SSE-to-MQTT) for door control and live status |
| `nuki-sesami-admin` | `setup`, `status`, `doctor`, `export-config`, `remove`, `env` template, or `mosquitto` setup |
| `nuki-sesami-bluetest` | Bluetooth test client mimicking the smartphone app |

### Configuration precedence and direct CLI usage

`nuki-sesami-admin` resolves settings in order:

1. Explicit CLI flags (run `nuki-sesami-admin --help` for the full list)
2. Exported shell environment variables (`NUKI_SESAMI_*`)
3. Env file (`~/.config/nuki-sesami/setup.env` by default; override with `-e`/`--env-file` or disable with `--no-env-file`)
4. Built-in defaults

Passwords are always read from environment variables (`NUKI_SESAMI_PASSWORD`, and `NUKI_SESAMI_WEB_PASSWORD` when `--web` is enabled) rather than CLI flags so they are not exposed in process listings.

```bash
# Example: one-off setup without an env file (including optional web UI)
NUKI_SESAMI_PASSWORD='<sesami-password>' \
NUKI_SESAMI_WEB_PASSWORD='<web-password>' \
nuki-sesami-admin setup --no-env-file \
    -d 3807B7EC \
    -H raspi-door \
    -m B8:27:EB:B9:2A:F0 \
    -b 4 \
    -n 10 \
    -U sesami \
    -B openhold \
    --web \
    --web-host 127.0.0.1 \
    --web-port 8080 \
    --web-username admin \
    --verbose
```

### Default GPIO pins and timers

All relay outputs are **active-low** (matching the Waveshare RPi Relay Board) and use **BCM** GPIO numbering:

| Setting (`config.json`) | CLI flag (`nuki-sesami-admin`) | Default | Description |
| --- | --- | --- | --- |
| `gpio.pushbutton` | `-1`, `--gpio-pushbutton` | `2` | Pushbutton input pin (`bounce_time=1.0` s) |
| `gpio.opendoor` | `-2`, `--gpio-opendoor` | `26` | Relay CH1: momentary door-open pulse |
| `gpio.openhold-mode` | `-3`, `--gpio-openhold` | `20` | Relay CH2: open-and-hold mode |
| `gpio.openclose-mode` | `-4`, `--gpio-openclose` | `21` | Relay CH3: normal open/close mode |
| `door-open-time` | `-O`, `--door-open-time` | `40` | Timeout (s) to reset state to `closed` in `openclose` mode |
| `door-close-time` | `-C`, `--door-close-time` | `10` | Timeout (s) to reset state to `closed` when leaving `openhold` |
| `lock-unlatch-time` | `-L`, `--lock-unlatch-time` | `4` | Timeout (s) to trigger door open if lock stays `unlatching` |
| `openhold-max-time` | `--openhold-max-time` | `0` | Optional safety auto-close timeout (s) for `openhold` mode (`0` = disabled) |
| `mqtt.tls` | `--mqtt-tls` | `false` | Enable TLS for MQTT client connections (`NUKI_SESAMI_MQTT_TLS`) |
| `mqtt.ca-certs` | `--mqtt-ca-certs` | *(system CAs)* | Optional PEM CA bundle path for MQTT TLS (`NUKI_SESAMI_MQTT_CA_CERTS`) |

### File locations

- **Virtual environment**: `$HOME/nuki-sesami` (Python package and binaries only — disposable and safe to recreate without losing config or logs).
- **Config directory** (`-c` / `--cpath`):
  - Regular user (including inside a virtual environment): `~/.config/nuki-sesami` (respects `$XDG_CONFIG_HOME`)
  - Root (`euid == 0`): `/etc/nuki-sesami`
  - Contains `setup.env` (`0600`), `config.json` (`0640`), `auth.json` (`0400`), `clients.json` (`0640`), and optionally `web-auth.json` (`0400`).
- **Systemd units**: `/etc/systemd/system/nuki-sesami.service`, `/etc/systemd/system/nuki-sesami-bluez.service`, and optionally `/etc/systemd/system/nuki-sesami-web.service` (running as your non-root user with least-privilege `SupplementaryGroups`, overridable via `--service-user` / `--service-group`).
- **Logging**: Services log to `stdout`/`journald` only (`journalctl -u 'nuki-sesami*' -f`), avoiding duplicate SD-card writes. Pass `--log-dir <path>` to any command to also write rotating log files (1 MB × 10 backups).

## MQTT Topics and Bluetooth Protocol

### MQTT topics

Directions below are from the perspective of the `nuki-sesami`, `nuki-sesami-bluez`, and `nuki-sesami-web` services: **Sub** (Subscribe) means topics the service reads from, and **Pub** (Publish) means topics the service writes to.

| Direction | Service | Topic | Payload |
| --- | --- | --- | --- |
| Sub | <code>nuki&#8209;sesami</code>,&nbsp;<code>nuki&#8209;sesami&#8209;bluez</code>,&nbsp;<code>nuki&#8209;sesami&#8209;web</code> | `nuki/<DEVID>/state` | Nuki lock state int (`1=locked`, `3=unlocked`, `5=unlatched`, `7=unlatching`, …) |
| Sub | <code>nuki&#8209;sesami</code>,&nbsp;<code>nuki&#8209;sesami&#8209;bluez</code>,&nbsp;<code>nuki&#8209;sesami&#8209;web</code> | `nuki/<DEVID>/doorsensorState` | Door sensor int (`2=door_closed`, `3=door_opened`, …) |
| Sub | <code>nuki&#8209;sesami&#8209;bluez</code>,&nbsp;<code>nuki&#8209;sesami&#8209;web</code> | `nuki/<DEVID>/connected` | Nuki lock MQTT liveness (`true`/`false` or `1`/`0`) |
| Sub | <code>nuki&#8209;sesami&#8209;bluez</code>,&nbsp;<code>nuki&#8209;sesami&#8209;web</code> | `nuki/<DEVID>/batteryChargeState` | Lock battery percentage (`0`–`100`) |
| Sub | <code>nuki&#8209;sesami&#8209;bluez</code>,&nbsp;<code>nuki&#8209;sesami&#8209;web</code> | `nuki/<DEVID>/batteryCritical` | Lock battery critical flag (`true`/`false` or `1`/`0`) |
| Sub | <code>nuki&#8209;sesami&#8209;bluez</code>,&nbsp;<code>nuki&#8209;sesami&#8209;web</code> | `nuki/<DEVID>/batteryCharging` | Lock battery charging flag (`true`/`false` or `1`/`0`) |
| Sub | <code>nuki&#8209;sesami</code> | `nuki/<DEVID>/lockAction` | Nuki lock action int (`1=unlock`, `2=lock`, `3=unlatch`, …) |
| Sub | <code>nuki&#8209;sesami</code> | `nuki/<DEVID>/lockActionEvent` | CSV: `action,trigger,auth_id,code_id,auto_unlock` |
| Sub | <code>nuki&#8209;sesami</code> | `sesami/<DEVID>/request/state` | `1=close`, `2=open`, `3=openhold` (`0=none` is ignored) |
| Pub | <code>nuki&#8209;sesami&#8209;bluez</code>,&nbsp;<code>nuki&#8209;sesami&#8209;web</code> | `sesami/<DEVID>/request/state` | `1=close`, `2=open`, `3=openhold` |
| Pub | <code>nuki&#8209;sesami</code> | `nuki/<DEVID>/lockAction` | Lock action int (`retain=false`) |
| Pub&nbsp;(retained,&nbsp;LWT) | <code>nuki&#8209;sesami</code> | `sesami/<DEVID>/online` | Controller liveness (`1` online, `0` offline via LWT/shutdown) |
| Pub&nbsp;(retained) | <code>nuki&#8209;sesami</code> | `sesami/<DEVID>/state` | `0=closed`, `1=opened`, `2=openhold` |
| Pub&nbsp;(retained) | <code>nuki&#8209;sesami</code> | `sesami/<DEVID>/mode` | `0=openclose`, `1=openhold` |
| Pub&nbsp;(retained) | <code>nuki&#8209;sesami</code> | `sesami/<DEVID>/relay/{opendoor,openhold,openclose}` | `0` or `1` |
| Pub&nbsp;(retained) | <code>nuki&#8209;sesami</code> | `sesami/<DEVID>/version` | Installed package version string |

`nuki-sesami-bluez` and `nuki-sesami-web` also subscribe to the retained `sesami/<DEVID>/*` status topics above to mirror live state to connected clients.

### Bluetooth JSON-RPC 2.0 protocol

`nuki-sesami-bluez` accepts newline-delimited JSON-RPC 2.0 frames over RFCOMM (default channel `4`):

- **Status notification** (server → client, pushed on state change and every 3 seconds; telemetry fields are additive when available):
  ```json
  {"jsonrpc": "2.0", "method": "status", "params": {"nuki": {"lock": 1, "doorsensor": 2, "connected": true, "battery": 85, "battery_critical": false, "battery_charging": false}, "door": {"state": 0, "mode": 0}, "relay": {"openclose": true, "openhold": false, "opendoor": false}, "online": true, "version": "3.1.0"}}
  ```
- **Door request** (client → server):
  ```json
  {"jsonrpc": "2.0", "method": "set", "params": {"door_request_state": 2}}
  ```
  Allowed `door_request_state` values:
  - `1` (`close`): exit `openhold` mode and close the door
  - `2` (`open`): unlatch the lock and open the door momentarily
  - `3` (`openhold`): unlatch the lock, open the door, and hold it open

See [state.py](https://github.com/michelm/nuki-sesami/blob/main/src/nuki_sesami/state.py) (`DoorState`, `DoorMode`, `DoorRequestState`, `PushbuttonLogic`) and [lock.py](https://github.com/michelm/nuki-sesami/blob/main/src/nuki_sesami/lock.py) (`NukiLockState`, `NukiLockAction`, `NukiDoorsensorState`, `NukiLockTrigger`) for the full enum definitions used in status notifications and MQTT payloads.

## Development and Testing

To run `nuki-sesami` locally without Raspberry Pi GPIO hardware, use `gpiozero`'s mock pin factory:

```bash
export GPIOZERO_PIN_FACTORY=mock
```

Run formatting/linting, type checking, and unit tests with [Hatch](https://hatch.pypa.io/) (or run `./build.sh` to run all checks and build verified `dist/` artifacts locally):

```bash
hatch check fmt
hatch check code
hatch run types:check
hatch run test
```

Publishing to PyPI is automated via [publish.yml](https://github.com/michelm/nuki-sesami/blob/main/.github/workflows/publish.yml) using PyPI Trusted Publishing (OIDC) when a GitHub Release (`vX.Y.Z`) matching `src/nuki_sesami/__about__.py` is published.

## License

MIT — see [LICENSE](https://github.com/michelm/nuki-sesami/blob/main/LICENSE).

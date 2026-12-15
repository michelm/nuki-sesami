# Nuki Sesami

Open (and hold) an electric door equipped with a _Nuki 3.0 Pro_ smart lock using a pushbutton and/or a smartphone with the _Nuki Sesami_ app.

## Overview

An electric door controller needs trigger signals to be _opened_, _closed_, or _held open_. **Nuki Sesami** provides this logic for an _ERREKA Smart Evolution Pro_ electric door controller paired with a _Nuki 3.0 Pro_ smart lock.

![nuki-sesami-overview](https://raw.githubusercontent.com/michelm/nuki-sesami/main/nuki-sesami-overview.png)

- **Nuki app / peripherals**: When the smart lock is _unlatched_ (e.g., via the _Nuki_ app or _Nuki Fob_), the `nuki-sesami` service triggers the door to open and close automatically.
- **Pushbutton**: Pressing a pushbutton wired to the Raspberry Pi opens (and optionally holds open) or closes the door depending on the configured pushbutton mode.
- **Smartphone app**: The optional [_Nuki Sesami_ Smartphone App](https://github.com/michelm/nuki-sesami-app) can open, hold open, or close the door over MQTT or Bluetooth (via `nuki-sesami-bluez`).

Communication between `nuki-sesami` and the _Nuki 3.0 Pro_ smart lock uses MQTT (for example, a _Mosquitto_ broker running on the same Raspberry Pi).

## Requirements

- [Nuki 3.0 Pro smart lock](https://nuki.io/en/smart-lock-pro/)
- **ERREKA Smart Evolution Pro** electric door controller
- [Raspberry Pi 3 Model B](https://www.raspberrypi.org/) (or newer) running [Raspberry Pi OS](https://www.raspberrypi.com/software/) **Bookworm** or **Trixie** (**Python >= 3.11**)
- [Waveshare RPi Relay Board](https://www.waveshare.com/wiki/RPi_Relay_Board)
- MQTT broker ([Mosquitto](https://mosquitto.org/)), typically running on the same Raspberry Pi
- Pushbutton connected to the Raspberry Pi / relay board
- *(Optional)* Android (**v11+**) smartphone with the [_Nuki Sesami_ app](https://github.com/michelm/nuki-sesami-app) installed

## Installation and Setup

### 1. System packages and Python package

Install the required OS packages and `nuki-sesami` inside a virtual environment:

```bash
sudo apt update
sudo apt-get install -y python3-pip python3-venv python3-gpiozero bluez pi-bluetooth
python3 -m venv --system-site-packages "$HOME/nuki-sesami"
source "$HOME/nuki-sesami/bin/activate"
pip3 install nuki-sesami
```

To also install the optional web interface (`nuki-sesami-web`), install with the `web` extra instead:

```bash
pip3 install "nuki-sesami[web]"
```

### 2. Mosquitto MQTT broker

With the virtual environment activated, install and configure Mosquitto on the Raspberry Pi using `nuki-sesami-admin mosquitto` (pass `--dryrun` first on a shared broker to preview actions):

```bash
nuki-sesami-admin mosquitto
```

The command is idempotent and safe for shared Debian/Raspberry Pi Mosquitto brokers:

- Installs `mosquitto` and `mosquitto-clients` (if missing) and enables `mosquitto.service`.
- Inspects `/etc/mosquitto/mosquitto.conf` and `/etc/mosquitto/conf.d/*.conf` first; refuses to auto-edit if external auth plugins, `per_listener_settings true`, or multiple `password_file` directives are configured, and warns if an `acl_file` is present.
- Reuses any existing `password_file` (or creates `/etc/mosquitto/passwords`, mode `0640`, `root:mosquitto`) and interactively prompts via `mosquitto_passwd` only for missing users (`nuki`, `sesami` / `-U`, `android`).
- On a fresh Mosquitto install, writes `/etc/mosquitto/conf.d/nuki-sesami.conf` (`listener 1883`, `allow_anonymous false`, `password_file /etc/mosquitto/passwords`) with automatic rollback if restart fails; on an already-configured broker, leaves listener config untouched and reloads credentials with `systemctl reload` so existing clients stay connected.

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

With your virtual environment activated, generate a restricted (`0600`) environment template at `~/.config/nuki-sesami.env`, edit it with your device ID, Bluetooth adapter MAC (pre-filled automatically from `bluetoothctl list` when available), and passwords, then run `nuki-sesami-admin setup` and `nuki-sesami-admin status`:

```bash
source "$HOME/nuki-sesami/bin/activate"
pip install --upgrade nuki-sesami          # or: pip install --upgrade "nuki-sesami[web]"
nuki-sesami-admin env                      # creates ~/.config/nuki-sesami.env (0600)
bluetoothctl list                          # verify/copy adapter MAC if not pre-filled
${EDITOR:-nano} ~/.config/nuki-sesami.env
nuki-sesami-admin setup --verbose          # auto-loads ~/.config/nuki-sesami.env
nuki-sesami-admin status
```

To enable the optional web UI (`nuki-sesami-web`, requires `pip install --upgrade "nuki-sesami[web]"`), uncomment `NUKI_SESAMI_WEB=1`, `NUKI_SESAMI_WEB_USERNAME`, and `NUKI_SESAMI_WEB_PASSWORD` in `~/.config/nuki-sesami.env` before running `nuki-sesami-admin setup`.

**Upgrading later** reuses your existing virtual environment and `~/.config/nuki-sesami.env`:

```bash
source "$HOME/nuki-sesami/bin/activate"
pip install --upgrade nuki-sesami          # or: pip install --upgrade "nuki-sesami[web]"
nuki-sesami-admin setup
nuki-sesami-admin status
```

**Precedence and direct CLI invocation:**

`nuki-sesami-admin` resolves settings in order: **CLI flags > exported shell env vars > env file (`~/.config/nuki-sesami.env`, override with `-e`/`--env-file` or disable with `--no-env-file`) > defaults**. Run `nuki-sesami-admin --help` for the full list of options.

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

`nuki-sesami-admin setup` validates required environment variables (`NUKI_SESAMI_DEVICE` / `-d`, `NUKI_SESAMI_PASSWORD`, and `NUKI_SESAMI_WEB_PASSWORD` when `--web` is enabled) via `SesamiEnvError`, atomically writes `config.json`, `auth.json` (mode `0400`), and `clients.json`, installs `/etc/systemd/system/nuki-sesami.service` and `/etc/systemd/system/nuki-sesami-bluez.service`, runs `systemctl daemon-reload`, enables the units, and restarts them. When `--web` is enabled, it also writes `web-auth.json` (mode `0400`, salted `scrypt` hash) and installs `/etc/systemd/system/nuki-sesami-web.service` (binding to `127.0.0.1:8080` by default for use behind a TLS reverse proxy or VPN). Pass `--dryrun` to test without modifying systemd, run `nuki-sesami-admin status` to inspect installed services, or run `nuki-sesami-admin remove` to stop, disable, and remove all installed services.

### 5. Pair Bluetooth smartphones *(optional)*

Pair each smartphone using the _Nuki Sesami_ app with the Raspberry Pi:

1. Verify Bluetooth is running: `sudo systemctl status --no-pager bluetooth.service`
2. Pair and trust the smartphone:
   ```bash
   sudo bluetoothctl
   power on
   scan on
   # wait until the smartphone's Bluetooth address appears
   scan off
   pair <smartphone-bluetooth-address>
   trust <smartphone-bluetooth-address>
   ```

Repeat for all smartphones that need Bluetooth access.

### 6. ERREKA door controller configuration and wiring

In the _BATS_ programming menu of the _ERREKA Smart Evolution Pro_ controller, enable the external operating mode switch:

- Function **FC01** == `OFF`: door operates in _open/close_ mode when switch is in position **I**
- Function **FC07** == `ON`: door operates in _open and hold_ mode when switch is in position **II**

Wire the relay board and pushbutton as shown below:

![nuki-sesami-wiring](https://raw.githubusercontent.com/michelm/nuki-sesami/main/nuki-raspi-door-erreka.png)

## Door Controller Operation

Once set up, the smart lock can be operated normally using the _Nuki_ app or _Nuki_ peripherals (such as the _Nuki Fob_). When the lock transitions from `unlatching` to `unlatched`, `nuki-sesami` pulses **Relay CH1** (`opendoor`) for 1 second to open the electric door.

The pushbutton supports three configurable modes (`-B` / `--pushbutton` in `nuki-sesami-admin setup` or `"pushbutton"` in `config.json`):

- **`openhold`** *(default)*: Press once to unlatch the lock, open the door, and hold it open (`openhold` mode) until pressed again to close.
- **`open`**: Press once to unlatch the lock and open the door momentarily; it closes automatically after a few seconds.
- **`toggle`**: Cycles between `open`, `openhold`, and `closed`.

At startup, the controller initializes the door into _open/close_ mode: **Relay CH3** (`openclose`) active and **Relay CH2** (`openhold`) inactive. In `openhold` mode, those two relays flip (**Relay CH2** active, **Relay CH3** inactive).

## CLI Reference and Configuration

The package installs following commands:

| Command | Purpose |
| --- | --- |
| `nuki-sesami` | Main electric door controller daemon (GPIO + MQTT) |
| `nuki-sesami-bluez` | Bluetooth RFCOMM-to-MQTT bridge for the smartphone app |
| `nuki-sesami-web` | *(Optional)* Web UI (HTTP + SSE-to-MQTT) for door control and live status |
| `nuki-sesami-admin` | `setup`, `status`, `remove` systemd units, generate `env` template, or configure `mosquitto` |
| `nuki-sesami-bluetest` | Bluetooth test client mimicking the smartphone app |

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

### File locations

- **Config directory** (`-c` / `--cpath`):
  - Root (`euid == 0`): `/etc/nuki-sesami`
  - Inside a virtual environment: `<venv>/etc/nuki-sesami`
  - Regular user: `~/.config/nuki-sesami`
  - Contains `config.json` (`0640`), `auth.json` (`0400`), `clients.json` (`0640`), and optionally `web-auth.json` (`0400`).
- **Systemd units**: `/etc/systemd/system/nuki-sesami.service`, `/etc/systemd/system/nuki-sesami-bluez.service`, and optionally `/etc/systemd/system/nuki-sesami-web.service`.
- **Log files**: `<prefix>/var/log/nuki-sesami/nuki-sesami.log`, `<prefix>/var/log/nuki-sesami-bluez/nuki-sesami-bluez.log`, `<prefix>/var/log/nuki-sesami-web/nuki-sesami-web.log`, and `<prefix>/var/log/nuki-sesami-setup/nuki-sesami-setup.log` (rotating, 1 MB × 10 backups), plus the systemd journal.

### Web UI *(optional)*

`nuki-sesami-web` provides a lightweight `aiohttp` + Server-Sent Events (SSE) web interface for door control and live status over MQTT (requires `pip3 install "nuki-sesami[web]"`). It exposes:

- `GET /` — Mobile-first single-page web UI
- `GET /api/status` — Current JSON status snapshot (lock, door sensor, door state/mode, relays, version, MQTT connection)
- `GET /api/events` — Real-time SSE status stream
- `POST /api/door` — Door request (`{"door_request_state": "open" | "openhold" | "close"}` or `1`/`2`/`3`)

By default it binds to `127.0.0.1:8080` (configurable via `config.json` or `nuki-sesami-web -H <host> -P <port>`) and enforces HTTP Basic Auth when `web-auth.json` is present. See [docs/design.md](https://github.com/michelm/nuki-sesami/blob/main/docs/design.md) for the full web UI architecture and HTTP/SSE API specification.

## MQTT Topics and Bluetooth Protocol

### MQTT topics

Directions below are from the perspective of the `nuki-sesami` / `nuki-sesami-bluez` services: **Sub** (Subscribe) means topics the service reads from, and **Pub** (Publish) means topics the service writes to.

| Direction | Service | Topic | Payload |
| --- | --- | --- | --- |
| Sub | <code>nuki&#8209;sesami</code>,&nbsp;<code>nuki&#8209;sesami&#8209;bluez</code> | `nuki/<DEVID>/state` | Nuki lock state int (`1=locked`, `3=unlocked`, `5=unlatched`, `7=unlatching`, …) |
| Sub | <code>nuki&#8209;sesami</code>,&nbsp;<code>nuki&#8209;sesami&#8209;bluez</code> | `nuki/<DEVID>/doorsensorState` | Door sensor int (`2=door_closed`, `3=door_opened`, …) |
| Sub | <code>nuki&#8209;sesami</code> | `nuki/<DEVID>/lockAction` | Nuki lock action int (`1=unlock`, `2=lock`, `3=unlatch`, …) |
| Sub | <code>nuki&#8209;sesami</code> | `nuki/<DEVID>/lockActionEvent` | CSV: `action,trigger,auth_id,code_id,auto_unlock` |
| Sub | <code>nuki&#8209;sesami</code> | `sesami/<DEVID>/request/state` | `0=none`, `1=close`, `2=open`, `3=openhold` |
| Pub | <code>nuki&#8209;sesami&#8209;bluez</code> | `sesami/<DEVID>/request/state` | `0=none`, `1=close`, `2=open`, `3=openhold` |
| Pub | <code>nuki&#8209;sesami</code> | `nuki/<DEVID>/lockAction` | Lock action int (`retain=false`) |
| Pub&nbsp;(retained) | <code>nuki&#8209;sesami</code> | `sesami/<DEVID>/state` | `0=closed`, `1=opened`, `2=openhold` |
| Pub&nbsp;(retained) | <code>nuki&#8209;sesami</code> | `sesami/<DEVID>/mode` | `0=openclose`, `1=openhold` |
| Pub&nbsp;(retained) | <code>nuki&#8209;sesami</code> | `sesami/<DEVID>/relay/{opendoor,openhold,openclose}` | `0` or `1` |
| Pub&nbsp;(retained) | <code>nuki&#8209;sesami</code> | `sesami/<DEVID>/version` | Installed package version string |

### Bluetooth JSON-RPC 2.0 protocol

`nuki-sesami-bluez` accepts newline-delimited JSON-RPC 2.0 frames over RFCOMM (default channel `4`):

- **Status notification** (server → client, pushed on state change and every 3 seconds):
  ```json
  {"jsonrpc": "2.0", "method": "status", "params": {"nuki": {"lock": 1, "doorsensor": 2}, "door": {"state": 0, "mode": 0}, "relay": {"openclose": true, "openhold": false, "opendoor": false}, "version": "3.0.0"}}
  ```
- **Door request** (client → server):
  ```json
  {"jsonrpc": "2.0", "method": "set", "params": {"door_request_state": 2}}
  ```
  Allowed `door_request_state` values:
  - `0` (`none`): no-op (ignored)
  - `1` (`close`): exit `openhold` mode and close the door
  - `2` (`open`): unlatch the lock and open the door momentarily
  - `3` (`openhold`): unlatch the lock, open the door, and hold it open
  
- **Keep-alive** (client → server):
  ```json
  {"jsonrpc": "2.0", "method": "alive"}
  ```

See [state.py](https://github.com/michelm/nuki-sesami/blob/main/src/nuki_sesami/state.py) (`DoorState`, `DoorMode`, `DoorRequestState`, `PushbuttonLogic`) and [lock.py](https://github.com/michelm/nuki-sesami/blob/main/src/nuki_sesami/lock.py) (`NukiLockState`, `NukiLockAction`, `NukiDoorsensorState`, `NukiLockTrigger`) for the full enum definitions used in status notifications and MQTT payloads.

## Verification and Troubleshooting

Check systemd service status and live logs:

```bash
sudo systemctl status --no-pager nuki-sesami nuki-sesami-bluez
journalctl -u nuki-sesami -u nuki-sesami-bluez -f
```

Test Bluetooth connectivity without the smartphone app using `nuki-sesami-bluetest`:

```bash
# Stream status messages until Ctrl-C (default --channel 4, --maxrecv 0 == infinite)
nuki-sesami-bluetest -a <pi-bluetooth-mac> --verbose

# Send a single 'open' request (1=close, 2=open, 3=openhold) and print 2 status updates
nuki-sesami-bluetest -a <pi-bluetooth-mac> -c 4 -r 2 -m 2
```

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

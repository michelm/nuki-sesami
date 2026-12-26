from __future__ import annotations

import asyncio
import importlib.util
import os
import re
import shutil
import stat
import subprocess
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

import aiomqtt

from nuki_sesami.config import SesamiConfig, get_config
from nuki_sesami.util import build_mqtt_tls_context

if TYPE_CHECKING:
    from logging import Logger

BLUETOOTH_CONTROLLER_RE = re.compile(r"^Controller\s+([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})\b")
SYSTEMD_UNIT_DIR = "/etc/systemd/system"
SECRET_FILES = ("auth.json", "web-auth.json", "setup.env")


@dataclass(frozen=True)
class CheckResult:
    """Outcome of a single `nuki-sesami-admin doctor` diagnostic check."""

    name: str
    status: Literal["ok", "warn", "fail"]
    detail: str


def check_config(cpath: str) -> tuple[CheckResult, SesamiConfig | None]:
    """Validates config.json and optional auth.json against the Pydantic schema."""
    try:
        config = get_config(cpath)
    except (OSError, ValueError) as err:
        return CheckResult("config", "fail", f"failed to load config from '{cpath}': {err}"), None
    return (
        CheckResult(
            "config",
            "ok",
            f"valid (device={config.nuki_device}, mqtt={config.mqtt_host}:{config.mqtt_port}, tls={config.mqtt_tls})",
        ),
        config,
    )


def check_permissions(cpath: str) -> CheckResult:
    """Verifies that secret files in `cpath` have no group/world permissions."""
    loose: list[str] = []
    found_any = False
    for filename in SECRET_FILES:
        path = os.path.join(cpath, filename)
        if not os.path.exists(path):
            continue
        found_any = True
        mode = stat.S_IMODE(os.stat(path).st_mode)
        if mode & (stat.S_IRWXG | stat.S_IRWXO):
            loose.append(f"{filename} ({mode:04o})")

    if loose:
        return CheckResult("permissions", "warn", f"loose permissions on {', '.join(loose)}; recommend 0400/0600")
    if not found_any:
        return CheckResult("permissions", "warn", f"no auth.json found in '{cpath}'")
    return CheckResult("permissions", "ok", "secret file permissions restricted")


async def _probe_mqtt(config: SesamiConfig, connect_timeout: float) -> None:
    tls_context = build_mqtt_tls_context(config)
    async with asyncio.timeout(connect_timeout):
        async with aiomqtt.Client(
            config.mqtt_host,
            port=config.mqtt_port,
            username=config.mqtt_username,
            password=config.mqtt_password,
            tls_context=tls_context,
            timeout=connect_timeout,
        ):
            return


def check_mqtt(config: SesamiConfig, *, timeout: float = 5.0) -> CheckResult:
    """Attempts an authenticated MQTT connection to the configured broker."""
    try:
        asyncio.run(_probe_mqtt(config, timeout))
    except (aiomqtt.MqttError, OSError, TimeoutError, ValueError) as err:
        return CheckResult("mqtt", "fail", f"could not connect to {config.mqtt_host}:{config.mqtt_port}: {err}")
    return CheckResult(
        "mqtt",
        "ok",
        f"connected to {config.mqtt_host}:{config.mqtt_port} (tls={config.mqtt_tls})",
    )


def check_bluetooth(config: SesamiConfig) -> CheckResult:
    """Checks that the configured Bluetooth adapter MAC is present locally."""
    bluetoothctl = shutil.which("bluetoothctl")
    if not bluetoothctl:
        return CheckResult("bluetooth", "warn", "bluetoothctl not installed; skipped local adapter check")
    try:
        proc = subprocess.run([bluetoothctl, "list"], capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError) as err:
        return CheckResult("bluetooth", "warn", f"failed to query bluetoothctl: {err}")
    if proc.returncode != 0:
        return CheckResult("bluetooth", "warn", f"bluetoothctl list failed (exit {proc.returncode})")

    adapters = [
        match.group(1).upper()
        for line in proc.stdout.splitlines()
        if (match := BLUETOOTH_CONTROLLER_RE.match(line.strip()))
    ]
    configured = config.bluetooth_macaddr.upper()
    if configured in adapters:
        return CheckResult(
            "bluetooth",
            "ok",
            f"adapter {configured} present (channel {config.bluetooth_channel})",
        )
    available = ", ".join(adapters) if adapters else "none"
    return CheckResult(
        "bluetooth",
        "warn",
        f"configured adapter {configured} not found (available: {available})",
    )


def check_gpio() -> CheckResult:
    """Checks the active or installed gpiozero pin factory backend."""
    override = os.environ.get("GPIOZERO_PIN_FACTORY")
    if override:
        return CheckResult("gpio", "ok", f"pin factory override GPIOZERO_PIN_FACTORY={override}")
    for backend in ("lgpio", "RPi.GPIO", "pigpio"):
        top_pkg = backend.split(".", 1)[0]
        if importlib.util.find_spec(top_pkg) is not None:
            return CheckResult("gpio", "ok", f"{backend} backend available")
    return CheckResult(
        "gpio",
        "warn",
        "no Raspberry Pi GPIO backend (lgpio) detected; set GPIOZERO_PIN_FACTORY=mock for testing",
    )


def check_systemd(cpath: str) -> CheckResult:
    """Checks active state of Mosquitto and installed nuki-sesami systemd units."""
    systemctl = shutil.which("systemctl")
    if not systemctl:
        return CheckResult("systemd", "warn", "systemctl not available; skipped service checks")

    units = ["mosquitto", "nuki-sesami", "nuki-sesami-bluez"]
    if os.path.exists(os.path.join(cpath, "web-auth.json")) or os.path.exists(
        f"{SYSTEMD_UNIT_DIR}/nuki-sesami-web.service"
    ):
        units.append("nuki-sesami-web")

    states: list[str] = []
    inactive: list[str] = []
    for unit in units:
        try:
            proc = subprocess.run(
                [systemctl, "is-active", unit],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            state = proc.stdout.strip() or f"exit-{proc.returncode}"
        except (OSError, subprocess.SubprocessError) as err:
            state = f"error({err})"
        states.append(f"{unit}={state}")
        if state != "active":
            inactive.append(unit)

    summary = ", ".join(states)
    if inactive:
        return CheckResult("systemd", "warn", summary)
    return CheckResult("systemd", "ok", summary)


def run_doctor(cpath: str, logger: Logger, *, mqtt_timeout: float = 5.0) -> list[CheckResult]:
    """Runs all diagnostic checks, logs results, and returns the CheckResult list."""
    results: list[CheckResult] = []
    cfg_result, config = check_config(cpath)
    results.append(cfg_result)
    results.append(check_permissions(cpath))
    if config is not None:
        results.append(check_mqtt(config, timeout=mqtt_timeout))
        results.append(check_bluetooth(config))
    results.append(check_gpio())
    results.append(check_systemd(cpath))

    for result in results:
        tag = result.status.upper()
        if result.status == "fail":
            logger.error("[%s] %-12s %s", tag, result.name, result.detail)
        elif result.status == "warn":
            logger.warning("[%s] %-12s %s", tag, result.name, result.detail)
        else:
            logger.info("[%s] %-12s %s", tag, result.name, result.detail)

    return results

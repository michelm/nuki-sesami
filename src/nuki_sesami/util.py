from __future__ import annotations

import asyncio
import logging
import os
import socket
import ssl
import subprocess
import sys
from logging import Logger
from logging.handlers import RotatingFileHandler
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from nuki_sesami.config import SesamiConfig


def get_logger(name: str, path: str | None = None, level: int = logging.INFO) -> Logger:
    """Returns a logger configured for stdout/journald and optional rotating file logging.

    When `path` is None (default), logs go only to stdout so systemd/journald
    handles timestamps and rotation without extra SD-card writes. When `path` is
    provided, a RotatingFileHandler (1 MB x 10 backups) is also attached.

    Arguments:
    * name: logger name, e.g. 'nuki-sesami'
    * path: optional directory for `<name>.log`, or None for stdout/journald only
    * level: logging level, e.g. logging.DEBUG

    Returns:
    * logger: Logger instance
    """
    logger = logging.getLogger(name)
    logger.setLevel(level)
    for existing in list(logger.handlers):
        logger.removeHandler(existing)
        existing.close()
    stdout_handler = logging.StreamHandler(sys.stdout)
    stdout_handler.setLevel(level)
    stdout_handler.setFormatter(logging.Formatter("[%(levelname)s] %(message)s"))
    logger.addHandler(stdout_handler)
    if path is not None:
        os.makedirs(path, exist_ok=True)
        file_handler = RotatingFileHandler(f"{os.path.join(path, name)}.log", maxBytes=1048576, backupCount=10)
        file_handler.setLevel(level)
        file_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
        logger.addHandler(file_handler)
    return logger


def run(cmd: list[str], logger: Logger, check: bool, dryrun: bool = False) -> None:
    """Runs a command and redirects stdout and stderr to the logger.

    Throws a subprocess.CalledProcessError when check is True and the command
    fails.

    Arguments:
    * cmd: command to run, e.g. ['ls', '-l']
    * logger: logger instance
    * check: True to throw an exception when the command fails
    * dryrun: only log the command without executing it
    """
    cmd_str = " ".join(cmd) if isinstance(cmd, list) else cmd
    logger.info("[dryrun] run '%s'" if dryrun else "run '%s'", cmd_str)

    if dryrun:
        return

    try:
        proc = subprocess.run(cmd, check=check, capture_output=True)
        if proc.stdout:
            out = proc.stdout.decode().rstrip()
            if out:
                logger.info("%s", out)
        if proc.stderr:
            err = proc.stderr.decode().rstrip()
            if err:
                logger.error("%s", err)
    except subprocess.CalledProcessError as e:
        err = e.stderr.decode().rstrip() if e.stderr else ""
        if err:
            logger.error("command failed (exit %i): %s", e.returncode, err)
        else:
            logger.error("command failed (exit %i): %s", e.returncode, cmd_str)
        raise
    except FileNotFoundError as e:
        logger.error("command not found: %s '%s'", e.strerror, e.filename)
        raise


def get_config_path() -> str:
    """Returns the default configuration directory (outside any virtual environment).

    - Root (euid == 0): '/etc/nuki-sesami'
    - Regular user: '$XDG_CONFIG_HOME/nuki-sesami' or '~/.config/nuki-sesami'
    """
    if os.geteuid() == 0:
        return "/etc/nuki-sesami"
    xdg_config = os.environ.get("XDG_CONFIG_HOME")
    base = os.path.expanduser(xdg_config) if xdg_config else os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "nuki-sesami")


def mqtt_payload_decode(payload: bytes | bytearray | str | float | None) -> str:
    """Decodes an MQTT message payload to a UTF-8 string."""
    if isinstance(payload, bytes | bytearray):
        return payload.decode()
    if isinstance(payload, str):
        return payload
    msg = f"unsupported MQTT payload type: {type(payload).__name__}"
    raise TypeError(msg)


def parse_mqtt_bool(payload: str) -> bool:
    """Parses MQTT boolean payloads ('true'/'false', '1'/'0', 'yes'/'no')."""
    normalized = payload.strip().lower()
    if normalized in {"1", "true", "yes"}:
        return True
    if normalized in {"0", "false", "no"}:
        return False
    msg = f"invalid boolean payload: {payload!r}"
    raise ValueError(msg)


MAX_BATTERY_PERCENT = 100


def parse_mqtt_battery(payload: str) -> int:
    """Parses a Nuki battery percentage payload (0..100)."""
    value = int(payload.strip())
    if not 0 <= value <= MAX_BATTERY_PERCENT:
        msg = f"battery percentage out of range (0..100): {value}"
        raise ValueError(msg)
    return value


def build_mqtt_tls_context(config: SesamiConfig) -> ssl.SSLContext | None:
    """Builds an SSLContext when MQTT TLS is enabled in config, else None."""
    if not config.mqtt_tls:
        return None
    return ssl.create_default_context(cafile=config.mqtt_ca_certs)


def sd_notify(state: str) -> bool:
    """Sends a systemd sd_notify status message over NOTIFY_SOCKET, if configured."""
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return False
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.connect(addr)
            sock.sendall(state.encode("utf-8"))
    except OSError:
        return False
    return True


def sd_watchdog_interval() -> float | None:
    """Returns the recommended systemd watchdog heartbeat interval in seconds, or None."""
    raw_usec = os.environ.get("WATCHDOG_USEC")
    if not raw_usec:
        return None
    raw_pid = os.environ.get("WATCHDOG_PID")
    if raw_pid:
        try:
            if int(raw_pid) != os.getpid():
                return None
        except ValueError:
            return None
    try:
        usec = int(raw_usec)
    except ValueError:
        return None
    if usec <= 0:
        return None
    return (usec / 1_000_000.0) / 2.0


async def sd_watchdog_loop(logger: Logger) -> None:
    """Periodically sends WATCHDOG=1 notifications when systemd watchdog is enabled."""
    interval = sd_watchdog_interval()
    if interval is None:
        return
    logger.debug("[systemd] watchdog heartbeat enabled (interval=%.1fs)", interval)
    while True:
        await asyncio.sleep(interval)
        sd_notify("WATCHDOG=1")


async def mqtt_retry_loop(logger: Logger, interval: int = 5):
    """Yields at start of each retry attempt.

    Infinite loop that waits for a specified interval between attempts.
    """
    attempt = 0
    while True:
        attempt += 1
        if attempt > 1:
            logger.info("[mqtt] retry connection in %i seconds (attempt %i)", interval, attempt)
            await asyncio.sleep(interval)
        yield attempt

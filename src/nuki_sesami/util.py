from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys
from logging import Logger
from logging.handlers import RotatingFileHandler


def is_virtual_env() -> bool:
    """Returns true when running in a virtual environment."""
    return sys.prefix != sys.base_prefix


def is_running_under_systemd() -> bool:
    """Returns true when invoked by systemd (INVOCATION_ID is set)."""
    return bool(os.environ.get("INVOCATION_ID"))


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


def get_log_dir() -> str:
    """Returns the default directory when optional file logging is requested.

    - Root (euid == 0): '/var/log/nuki-sesami'
    - Regular user: '$XDG_STATE_HOME/nuki-sesami' or '~/.local/state/nuki-sesami'
    """
    if os.geteuid() == 0:
        return "/var/log/nuki-sesami"
    xdg_state = os.environ.get("XDG_STATE_HOME")
    base = os.path.expanduser(xdg_state) if xdg_state else os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, "nuki-sesami")


def mqtt_payload_decode(payload: bytes | bytearray | str | float | None) -> str:
    """Decodes an MQTT message payload to a UTF-8 string."""
    if isinstance(payload, bytes | bytearray):
        return payload.decode()
    if isinstance(payload, str):
        return payload
    msg = f"unsupported MQTT payload type: {type(payload).__name__}"
    raise TypeError(msg)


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

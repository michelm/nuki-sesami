from __future__ import annotations

import glob
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from nuki_sesami.config import NUKI_DEVICE_RE
from nuki_sesami.util import run

if TYPE_CHECKING:
    from logging import Logger

MOSQUITTO_CONF_FILE = "/etc/mosquitto/mosquitto.conf"
MOSQUITTO_CONF_DIR = "/etc/mosquitto/conf.d"
MOSQUITTO_DROPIN_FILE = "/etc/mosquitto/conf.d/nuki-sesami.conf"
MOSQUITTO_DEFAULT_PASSWORDS = "/etc/mosquitto/passwords"
MOSQUITTO_DEFAULT_ACL = "/etc/mosquitto/nuki-sesami.acl"
MOSQUITTO_SERVICE = "mosquitto.service"
MOSQUITTO_MIN_LISTENER_PARTS = 2


@dataclass
class MosquittoConfigInfo:
    """Summary of existing Mosquitto broker configuration across mosquitto.conf and conf.d/."""

    listeners: list[tuple[int, str]] = field(default_factory=list)
    password_files: list[tuple[str, str]] = field(default_factory=list)
    allow_anonymous: list[tuple[bool, str]] = field(default_factory=list)
    per_listener_settings: bool = False
    auth_plugins: list[tuple[str, str]] = field(default_factory=list)
    acl_files: list[tuple[str, str]] = field(default_factory=list)

    def has_listener(self, port: int) -> bool:
        return any(configured_port == port for configured_port, _ in self.listeners)

    @property
    def unique_password_files(self) -> list[str]:
        seen: list[str] = []
        for path, _ in self.password_files:
            if path not in seen:
                seen.append(path)
        return seen

    @property
    def complex_setup_reason(self) -> str | None:
        if self.auth_plugins:
            sources = ", ".join(sorted({src for _, src in self.auth_plugins}))
            return f"external Mosquitto auth plugin configured ({sources})"
        if self.per_listener_settings:
            return "per_listener_settings true is enabled in Mosquitto configuration"
        if len(self.unique_password_files) > 1:
            files = ", ".join(self.unique_password_files)
            return f"multiple password_file directives configured ({files})"
        return None


def _parse_mosquitto_conf_file(path: str, info: MosquittoConfigInfo) -> None:
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.readlines()
    except OSError:
        return

    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < MOSQUITTO_MIN_LISTENER_PARTS:
            continue
        directive = parts[0].lower()
        value = parts[1]
        if directive == "listener":
            try:
                info.listeners.append((int(value), path))
            except ValueError:
                continue
        elif directive == "password_file":
            info.password_files.append((line.split(None, 1)[1].strip(), path))
        elif directive == "allow_anonymous":
            info.allow_anonymous.append((value.lower() == "true", path))
        elif directive == "per_listener_settings" and value.lower() == "true":
            info.per_listener_settings = True
        elif directive in {"plugin", "auth_plugin"}:
            info.auth_plugins.append((line.split(None, 1)[1].strip(), path))
        elif directive == "acl_file":
            info.acl_files.append((line.split(None, 1)[1].strip(), path))


def inspect_mosquitto_config(
    conf_file: str = MOSQUITTO_CONF_FILE,
    conf_dir: str = MOSQUITTO_CONF_DIR,
) -> MosquittoConfigInfo:
    """Inspects Mosquitto configuration files to detect existing or shared-broker settings."""
    info = MosquittoConfigInfo()
    if os.path.isfile(conf_file):
        _parse_mosquitto_conf_file(conf_file, info)
    if os.path.isdir(conf_dir):
        for path in sorted(glob.glob(os.path.join(conf_dir, "*.conf"))):
            if os.path.isfile(path):
                _parse_mosquitto_conf_file(path, info)
    return info


def _mosquitto_binaries_present() -> bool:
    has_broker = bool(shutil.which("mosquitto") or os.path.exists("/usr/sbin/mosquitto"))
    has_passwd = bool(shutil.which("mosquitto_passwd") or os.path.exists("/usr/bin/mosquitto_passwd"))
    return has_broker and has_passwd


def _file_is_nonempty(path: str) -> bool:
    try:
        return os.path.getsize(path) > 0
    except OSError:
        return False


ERE_META_RE = re.compile(r"([\\.^$*+?()[\]{}|])")


def _ere_escape(value: str) -> str:
    """Escapes POSIX ERE metacharacters so a string matches literally in `grep -E`."""
    return ERE_META_RE.sub(r"\\\1", value)


def _user_exists_in_passwords(
    path: str, username: str, sudo: list[str], logger: Logger, *, dryrun: bool = False
) -> bool:
    prefix = f"{username}:"
    try:
        with open(path, encoding="utf-8") as f:
            return any(line.startswith(prefix) for line in f)
    except PermissionError:
        if not sudo:
            return False
        if dryrun:
            logger.info("[dryrun] cannot read '%s' without sudo; skipping lookup for user '%s'", path, username)
            return False
        logger.info("checking if user '%s' exists in '%s' (requires sudo)", username, path)
        pattern = f"^{_ere_escape(username)}:"
        proc = subprocess.run([*sudo, "grep", "-qE", "--", pattern, path], check=False, capture_output=True)
        return proc.returncode == 0
    except OSError:
        return False


def _service_is_active(service: str) -> bool:
    systemctl = shutil.which("systemctl")
    if not systemctl:
        return False
    proc = subprocess.run([systemctl, "is-active", "--quiet", service], check=False, capture_output=True)
    return proc.returncode == 0


def _run_interactive(cmd: list[str], logger: Logger, *, dryrun: bool) -> None:
    """Runs an interactive command (such as mosquitto_passwd) attached to the user's TTY."""
    logger.info("[dryrun] run '%s'" if dryrun else "run '%s'", " ".join(cmd))
    if dryrun:
        return
    subprocess.run(cmd, check=True)


def render_mosquitto_acl(device: str, sesami_user: str = "sesami") -> str:
    """Renders least-privilege per-user Mosquitto topic ACL rules for a Nuki device."""
    if not NUKI_DEVICE_RE.fullmatch(device):
        err_msg = f"Invalid Nuki device ID (expected hexadecimal string): {device!r}"
        raise ValueError(err_msg)
    if not sesami_user or any(ch.isspace() for ch in sesami_user):
        err_msg = f"Invalid Mosquitto username: {sesami_user!r}"
        raise ValueError(err_msg)

    lines = [
        "# Managed by nuki-sesami-admin mosquitto",
        "user nuki",
        f"topic readwrite nuki/{device}/#",
        "",
        f"user {sesami_user}",
        f"topic read nuki/{device}/#",
        f"topic write nuki/{device}/lockAction",
        f"topic readwrite sesami/{device}/#",
        "",
        "user android",
        f"topic read nuki/{device}/#",
        f"topic read sesami/{device}/#",
        f"topic write sesami/{device}/request/state",
    ]
    return "\n".join(lines) + "\n"


def _install_acl_file(
    acl_file: str,
    content: str,
    sudo: list[str],
    logger: Logger,
    dryrun: bool,
) -> None:
    if dryrun:
        logger.info("[dryrun] write '%s' (mode 0640)\n%s", acl_file, content.rstrip())
        return
    with tempfile.NamedTemporaryFile(mode="w", prefix="nuki-sesami-mosquitto.", suffix=".acl") as f:
        f.write(content)
        f.flush()
        run([*sudo, "install", "-v", "-D", "-m", "0640", f.name, acl_file], logger, check=True, dryrun=False)
    run([*sudo, "chown", "root:mosquitto", acl_file], logger, check=True, dryrun=False)
    logger.info("wrote '%s' (mode 0640)", acl_file)
    logger.debug("content of '%s':\n%s", acl_file, content.rstrip())


def _install_dropin(
    dropin_file: str,
    port: int,
    passwords_file: str,
    sudo: list[str],
    logger: Logger,
    dryrun: bool,
    *,
    acl_file: str | None = None,
    tls_port: int | None = None,
    cafile: str | None = None,
    certfile: str | None = None,
    keyfile: str | None = None,
) -> None:
    lines = [
        "# Managed by nuki-sesami-admin mosquitto",
        f"listener {port}",
        "allow_anonymous false",
        f"password_file {passwords_file}",
    ]
    if acl_file:
        lines.append(f"acl_file {acl_file}")
    if tls_port is not None:
        if not (cafile and certfile and keyfile):
            err_msg = "tls_port requires cafile, certfile, and keyfile"
            raise ValueError(err_msg)
        lines.extend(
            [
                "",
                f"listener {tls_port}",
                f"cafile {cafile}",
                f"certfile {certfile}",
                f"keyfile {keyfile}",
            ]
        )
    content = "\n".join(lines) + "\n"
    if dryrun:
        logger.info("[dryrun] write '%s' (mode 0644)\n%s", dropin_file, content.rstrip())
        return
    with tempfile.NamedTemporaryFile(mode="w", prefix="nuki-sesami-mosquitto.", suffix=".conf") as f:
        f.write(content)
        f.flush()
        run([*sudo, "install", "-v", "-D", "-m", "0644", f.name, dropin_file], logger, check=True, dryrun=False)
    logger.info("wrote '%s' (mode 0644)", dropin_file)
    logger.debug("content of '%s':\n%s", dropin_file, content.rstrip())


def mosquitto_setup(
    logger: Logger,
    *,
    port: int = 1883,
    sesami_user: str = "sesami",
    dryrun: bool = False,
    conf_file: str = MOSQUITTO_CONF_FILE,
    conf_dir: str = MOSQUITTO_CONF_DIR,
    dropin_file: str = MOSQUITTO_DROPIN_FILE,
    acl: bool = False,
    device: str | None = None,
    acl_file: str = MOSQUITTO_DEFAULT_ACL,
    tls_port: int | None = None,
    cafile: str | None = None,
    certfile: str | None = None,
    keyfile: str | None = None,
) -> None:
    """Idempotently installs and configures Mosquitto on Debian/Raspberry Pi OS.

    Designed to be safe on shared Mosquitto brokers:
    - Inspects mosquitto.conf and conf.d/*.conf before making changes.
    - Aborts without modifying config on external auth plugins, per_listener_settings=true,
      or multiple password_file directives.
    - Reuses any existing password_file and only prompts for missing users.
    - Never creates a duplicate listener; uses SIGHUP reload when only credentials change.
    - Rolls back a newly created drop-in if Mosquitto fails to restart.
    """
    sudo = [] if os.geteuid() == 0 else ["sudo"]

    if not _mosquitto_binaries_present():
        run([*sudo, "apt-get", "update"], logger, check=True, dryrun=dryrun)
        run([*sudo, "apt-get", "install", "-y", "mosquitto", "mosquitto-clients"], logger, check=True, dryrun=dryrun)
    run([*sudo, "systemctl", "enable", MOSQUITTO_SERVICE], logger, check=True, dryrun=dryrun)

    info = inspect_mosquitto_config(conf_file, conf_dir)
    if info.complex_setup_reason:
        err_msg = (
            f"Refusing to auto-modify shared mosquitto config: {info.complex_setup_reason}. "
            f"Please create MQTT users ('nuki', '{sesami_user}', 'android') in your existing broker setup."
        )
        raise RuntimeError(err_msg)

    if info.acl_files:
        acl_list = ", ".join(path for path, _ in info.acl_files)
        logger.warning(
            "mosquitto ACL file detected (%s); ensure users 'nuki', '%s', and 'android' "
            "are granted access to 'nuki/<DEVID>/#' and 'sesami/<DEVID>/#' topics",
            acl_list,
            sesami_user,
        )

    acl_changed = False
    active_acl_file: str | None = None
    if acl:
        if not device:
            err_msg = "mosquitto ACL generation requires a Nuki device ID (--device or NUKI_SESAMI_DEVICE)"
            raise ValueError(err_msg)
        acl_content = render_mosquitto_acl(device, sesami_user=sesami_user)
        external_acls = [path for path, _ in info.acl_files if path != acl_file]
        if external_acls:
            logger.warning(
                "skipping managed ACL file '%s' because existing external acl_file is configured (%s)",
                acl_file,
                ", ".join(external_acls),
            )
        else:
            _install_acl_file(acl_file, acl_content, sudo, logger, dryrun)
            acl_changed = True
            active_acl_file = acl_file

    existing_password_files = info.unique_password_files
    passwords_file = existing_password_files[0] if existing_password_files else MOSQUITTO_DEFAULT_PASSWORDS
    if existing_password_files:
        logger.info("reusing existing mosquitto password_file '%s'", passwords_file)

    users: list[str] = []
    for candidate in ("nuki", sesami_user, "android"):
        if candidate and candidate not in users:
            users.append(candidate)

    created_passwords_file = False
    passwords_changed = False
    file_nonempty = _file_is_nonempty(passwords_file)
    for user in users:
        if not file_nonempty:
            _run_interactive([*sudo, "mosquitto_passwd", "-c", passwords_file, user], logger, dryrun=dryrun)
            file_nonempty = True
            created_passwords_file = True
            passwords_changed = True
        elif created_passwords_file or not _user_exists_in_passwords(passwords_file, user, sudo, logger, dryrun=dryrun):
            _run_interactive([*sudo, "mosquitto_passwd", passwords_file, user], logger, dryrun=dryrun)
            passwords_changed = True
        else:
            logger.info("mosquitto user '%s' already exists in '%s'", user, passwords_file)

    if created_passwords_file:
        run([*sudo, "chown", "root:mosquitto", passwords_file], logger, check=True, dryrun=dryrun)
        run([*sudo, "chmod", "0640", passwords_file], logger, check=True, dryrun=dryrun)

    wrote_dropin = False
    if info.has_listener(port) or existing_password_files:
        if info.has_listener(port) and not existing_password_files:
            logger.warning(
                "mosquitto listener on port %i is already configured without a password_file; "
                "add 'allow_anonymous false' and 'password_file %s' to your existing mosquitto config",
                port,
                passwords_file,
            )
        elif not info.has_listener(port):
            configured_ports = sorted({p for p, _ in info.listeners})
            ports_desc = ", ".join(str(p) for p in configured_ports) if configured_ports else "none"
            logger.warning(
                "existing mosquitto configuration detected (listeners: %s), but no listener on requested port %i; "
                "leaving listener/config files unchanged — update your mosquitto config or pass matching --port",
                ports_desc,
                port,
            )
        else:
            logger.info("existing mosquitto configuration detected; leaving listener/config files unchanged")
        if active_acl_file and not any(path == active_acl_file for path, _ in info.acl_files):
            logger.warning(
                "add 'acl_file %s' to your existing mosquitto config to activate topic ACLs",
                active_acl_file,
            )
    else:
        _install_dropin(
            dropin_file,
            port,
            passwords_file,
            sudo,
            logger,
            dryrun,
            acl_file=active_acl_file,
            tls_port=tls_port,
            cafile=cafile,
            certfile=certfile,
            keyfile=keyfile,
        )
        wrote_dropin = True

    if wrote_dropin:
        try:
            run([*sudo, "systemctl", "restart", MOSQUITTO_SERVICE], logger, check=True, dryrun=dryrun)
        except subprocess.CalledProcessError:
            logger.error("failed to restart '%s' after writing '%s'; rolling back", MOSQUITTO_SERVICE, dropin_file)
            run([*sudo, "rm", "-f", dropin_file], logger, check=False, dryrun=dryrun)
            run([*sudo, "systemctl", "restart", MOSQUITTO_SERVICE], logger, check=False, dryrun=dryrun)
            raise
    elif passwords_changed or acl_changed:
        if _service_is_active(MOSQUITTO_SERVICE):
            run([*sudo, "systemctl", "reload", MOSQUITTO_SERVICE], logger, check=True, dryrun=dryrun)
        else:
            run([*sudo, "systemctl", "start", MOSQUITTO_SERVICE], logger, check=True, dryrun=dryrun)
    elif not _service_is_active(MOSQUITTO_SERVICE):
        run([*sudo, "systemctl", "start", MOSQUITTO_SERVICE], logger, check=True, dryrun=dryrun)

    run([*sudo, "systemctl", "status", "--no-pager", MOSQUITTO_SERVICE], logger, check=False, dryrun=dryrun)

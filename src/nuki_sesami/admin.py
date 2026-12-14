import argparse
import importlib.metadata
import json
import logging
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from logging import Logger

from nuki_sesami.error import SesamiArgError
from nuki_sesami.state import PushbuttonLogic
from nuki_sesami.util import get_config_path, get_prefix, getlogger, run
from nuki_sesami.web.auth import create_web_auth_record

SYSTEMD_UNIT_DIR = "/etc/systemd/system"
LEGACY_SYSTEMD_UNIT_DIR = "/lib/systemd/system"

SYSTEMD_TEMPLATE = """[Unit]
Description={description}
After={after}
Wants={wants}
StartLimitIntervalSec=0

[Service]
Type=simple
Restart=always
RestartSec=1
ExecStart={prog} -c {cpath}
StandardError=journal
StandardOutput=journal
StandardInput=null

[Install]
WantedBy=multi-user.target
"""

SYSTEMD_UNITS = {
    "nuki-sesami": {
        "description": "Electric door controller using a Nuki 3.0 pro smart lock",
        "after": "network.target mosquitto.service",
        "wants": "network.target",
    },
    "nuki-sesami-bluez": {
        "description": "Receives commands from Smartphones and forwards them to nuki-sesami",
        "after": "network.target mosquitto.service bluetooth.target",
        "wants": "network.target bluetooth.target",
    },
    "nuki-sesami-web": {
        "description": "Web user interface for nuki-sesami electric door controller",
        "after": "network.target mosquitto.service",
        "wants": "network.target",
    },
}


def _systemd_quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _write_json_atomic(cpath: str, filename: str, data: object, mode: int) -> str:
    """Atomically writes JSON data to <cpath>/<filename> with the given permissions."""
    os.makedirs(cpath, exist_ok=True)
    fname = os.path.join(cpath, filename)
    stem = os.path.splitext(filename)[0]
    tmp_fname: str | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=cpath, prefix=f".{stem}.", suffix=".tmp", delete=False) as f:
            tmp_fname = f.name
            json.dump(data, f, indent=2)
            f.flush()
            os.fchmod(f.fileno(), mode)
        os.replace(tmp_fname, fname)
    except Exception:
        if tmp_fname and os.path.exists(tmp_fname):
            os.unlink(tmp_fname)
        raise
    return fname


def config_file_create(logger: Logger, cpath: str, args: argparse.Namespace) -> None:
    """Creates a config file for nuki-sesami services.

    Writes the nuki lock device id, mqtt broker host and port, and bluetooth settings
    to configuration file (<cpath>/config.json).

    Arguments:
    * logger: Logger, the logger
    * cpath: str, the configuration path; e.g. '/etc/nuki-sesami'
    * args: argparse.Namespace, the command line arguments
    """
    if not args.device:
        raise SesamiArgError(["-d", "--device"])

    if not args.blue_macaddr:
        raise SesamiArgError(["-m", "--blue-macaddr"])

    config = {
        "nuki": {"device": args.device},
        "mqtt": {
            "host": args.host,
            "port": args.port,
        },
        "bluetooth": {"macaddr": args.blue_macaddr, "channel": args.blue_channel, "backlog": args.blue_backlog},
        "gpio": {
            "pushbutton": args.gpio_pushbutton,
            "opendoor": args.gpio_opendoor,
            "openhold-mode": args.gpio_openhold,
            "openclose-mode": args.gpio_openclose,
        },
        "pushbutton": args.pushbutton,
        "door-open-time": args.door_open_time,
        "door-close-time": args.door_close_time,
        "lock-unlatch-time": args.lock_unlatch_time,
    }
    if getattr(args, "web", False):
        config["web"] = {
            "host": getattr(args, "web_host", "127.0.0.1"),
            "port": getattr(args, "web_port", 8080),
        }

    fname = _write_json_atomic(cpath, "config.json", config, stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP)
    logger.info("created '%s'", fname)


def auth_file_create(logger: Logger, cpath: str, username: str | None, password: str | None) -> None:
    """Creates an auth file for nuki-sesami.

    The auth file contains the MQTT username and password.

    Arguments:
    * logger: Logger, the logger
    * cpath: str, the configuration path; e.g. '/etc/nuki-sesami'
    * username: str, the MQTT username
    * password: str, the MQTT password
    """
    if not username:
        raise SesamiArgError(["-U", "--username"])

    if not password:
        raise SesamiArgError(["-P", "--password"])

    auth = {"username": username, "password": password}
    fname = _write_json_atomic(cpath, "auth.json", auth, stat.S_IRUSR)
    logger.info("created '%s'", fname)


def web_auth_file_create(logger: Logger, cpath: str, username: str | None, password: str | None) -> None:
    """Creates a web authentication file (<cpath>/web-auth.json) with a salted scrypt hash."""
    if not username:
        raise SesamiArgError(["--web-username"])

    if not password:
        raise SesamiArgError(["--web-password"])

    auth = create_web_auth_record(username, password)
    fname = _write_json_atomic(cpath, "web-auth.json", auth, stat.S_IRUSR)
    logger.info("created '%s'", fname)


def clients_file_create(logger: Logger, cpath: str) -> None:
    """Creates a (bluetooth) clients file for nuki-sesami services.

    The file contains a list of bluetooth clients. Each entry consists of
    the client's mac address and a public key used by that client when
    signing messages.

    Arguments:
    * logger: Logger, the logger
    * cpath: str, the configuration path; e.g. '/etc/nuki-sesami'
    """
    if os.path.exists(os.path.join(cpath, "clients.json")):
        return

    clients = [{"macaddr": "00:00:00:00:00:00", "pubkey": ""}]
    fname = _write_json_atomic(cpath, "clients.json", clients, stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP)
    logger.info("created '%s'", fname)


def systemd_service_create(logger: Logger, cpath: str, name: str, dryrun: bool) -> None:
    """Create and start a systemd service for nuki-sesami.

    Creates the systemd service file, reloads the systemd daemon and
    starts the service.

    Arguments:
    * logger: Logger, the logger
    * cpath: str, the configuration path; e.g. '/etc/nuki-sesami'
    * name: str, the service name
    * dryrun: bool, if True, the service is not created
    """
    prog = shutil.which(name)
    if not prog:
        logger.error("failed to detect '%s' binary", name)
        sys.exit(1)

    dst = f"{SYSTEMD_UNIT_DIR}/{name}.service"
    systemctl = ["systemctl"] if os.geteuid() == 0 else ["sudo", "systemctl"]
    unit = SYSTEMD_UNITS[name]

    try:
        if dryrun:
            logger.info("dryrun create '%s'", dst)
        else:
            content = SYSTEMD_TEMPLATE.format(
                description=unit["description"],
                after=unit["after"],
                wants=unit["wants"],
                prog=_systemd_quote(prog),
                cpath=_systemd_quote(cpath),
            )
            with tempfile.NamedTemporaryFile(mode="w", prefix=f"{name}.", suffix=".service") as f:
                f.write(content)
                f.flush()
                cmd = ["install"] if os.geteuid() == 0 else ["sudo", "install"]
                run([*cmd, "-v", "-m", "0644", f.name, dst], logger, check=True, dryrun=dryrun)
            logger.info("created '%s'", dst)

        run([*systemctl, "daemon-reload"], logger, check=True, dryrun=dryrun)
        run([*systemctl, "enable", name], logger, check=True, dryrun=dryrun)
        run([*systemctl, "restart", name], logger, check=True, dryrun=dryrun)
        logger.info("done")
    except subprocess.CalledProcessError:
        logger.exception("failed to install %s systemd service", name)
        sys.exit(1)


def services_create(logger: Logger, cpath: str, args: argparse.Namespace) -> None:
    """Create nuki-sesami config files and installs systemd services.

    Arguments:
    * logger: Logger, the logger
    * cpath: str, the configuration path; e.g. '/etc/nuki-sesami'
    * args: argparse.Namespace, the command line arguments
    """
    password = args.password or os.environ.get("NUKI_SESAMI_PASSWORD")
    config_file_create(logger, cpath, args)
    auth_file_create(logger, cpath, args.username, password)
    clients_file_create(logger, cpath)
    systemd_service_create(logger, cpath, "nuki-sesami", args.dryrun)
    systemd_service_create(logger, cpath, "nuki-sesami-bluez", args.dryrun)
    if getattr(args, "web", False):
        web_username = getattr(args, "web_username", None)
        web_password = getattr(args, "web_password", None) or os.environ.get("NUKI_SESAMI_WEB_PASSWORD")
        if web_username or web_password:
            web_auth_file_create(logger, cpath, web_username, web_password)
        systemd_service_create(logger, cpath, "nuki-sesami-web", args.dryrun)


def systemd_service_remove(logger: Logger, systemctl: list[str], name: str, dryrun: bool) -> None:
    """Removes a systemd service."""
    run([*systemctl, "stop", name], logger, check=False, dryrun=dryrun)
    run([*systemctl, "disable", name], logger, check=False, dryrun=dryrun)
    cmd = ["rm"] if os.geteuid() == 0 else ["sudo", "rm"]
    run(
        [*cmd, "-vf", f"{SYSTEMD_UNIT_DIR}/{name}.service", f"{LEGACY_SYSTEMD_UNIT_DIR}/{name}.service"],
        logger,
        check=False,
        dryrun=dryrun,
    )


def services_remove(logger: Logger, dryrun: bool) -> None:
    """Removes all nuki-sesami related systemd services."""
    systemctl = ["systemctl"] if os.geteuid() == 0 else ["sudo", "systemctl"]
    systemd_service_remove(logger, systemctl, "nuki-sesami", dryrun)
    systemd_service_remove(logger, systemctl, "nuki-sesami-bluez", dryrun)
    systemd_service_remove(logger, systemctl, "nuki-sesami-web", dryrun)
    run([*systemctl, "daemon-reload"], logger, check=True, dryrun=dryrun)


def main():
    parser = argparse.ArgumentParser(
        prog="nuki-sesami-admin",
        description="Setup or remove nuki-sesami configuration and systemd services",
        epilog="""The way is shut.
        It was made by those who are Dead, and the Dead keep it, until the time comes.
        The way is shut.""",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )

    parser.add_argument("action", help="Setup or remove nuki-sesami systemd service", choices=["setup", "remove"])
    parser.add_argument(
        "-c",
        "--cpath",
        help="configuration path; e.g. '/etc/nuki-sesami' or '~/.config/nuki-sesami'",
        type=str,
        default=None,
    )
    parser.add_argument("-d", "--device", help="nuki hexadecimal device id, e.g. 3807B7EC", type=str, default=None)
    parser.add_argument(
        "-H",
        "--host",
        help="hostname or IP address of the mqtt broker, e.g. 'mqtt.local'",
        default="localhost",
        type=str,
    )
    parser.add_argument("-p", "--port", help="mqtt broker port number", default=1883, type=int)
    parser.add_argument("-U", "--username", help="mqtt authentication username", default=None, type=str)
    parser.add_argument(
        "-P",
        "--password",
        help="mqtt authentication secret (or NUKI_SESAMI_PASSWORD env var)",
        default=None,
        type=str,
    )
    parser.add_argument(
        "-m",
        "--blue-macaddr",
        help="bluetooth mac address to listen on, e.g. 'B8:27:EB:B9:2A:F0'",
        type=str,
        default=None,
    )
    parser.add_argument("-b", "--blue-channel", help="bluetooth agent listen channel", default=4, type=int)
    parser.add_argument("-n", "--blue-backlog", help="bluetooth maximum number of clients", default=10, type=int)
    parser.add_argument(
        "-1", "--gpio-pushbutton", help="pushbutton door/hold open request (gpio) pin", default=2, type=int
    )
    parser.add_argument("-2", "--gpio-opendoor", help="door open relay (gpio) pin", default=26, type=int)
    parser.add_argument("-3", "--gpio-openhold", help="door open and hold mode relay (gpio) pin", default=20, type=int)
    parser.add_argument("-4", "--gpio-openclose", help="door open/close mode relay (gpio) pin", default=21, type=int)
    parser.add_argument(
        "-B",
        "--pushbutton",
        help="pushbutton logic when pressed",
        default=PushbuttonLogic.openhold.name,
        choices=[x.name for x in PushbuttonLogic],
        type=str,
    )
    parser.add_argument(
        "-O", "--door-open-time", help="door open and close time when in 'normal' openclose mode", default=40, type=int
    )
    parser.add_argument(
        "-C", "--door-close-time", help="door close time when ending openhold mode", default=10, type=int
    )
    parser.add_argument("-L", "--lock-unlatch-time", help="lock unlatch time", default=4, type=int)
    parser.add_argument("--web", help="install and enable the optional nuki-sesami-web service", action="store_true")
    parser.add_argument("--web-host", help="bind host/IP for nuki-sesami-web", default="127.0.0.1", type=str)
    parser.add_argument("--web-port", help="TCP listen port for nuki-sesami-web", default=8080, type=int)
    parser.add_argument("--web-username", help="web UI authentication username", default=None, type=str)
    parser.add_argument(
        "--web-password",
        help="web UI authentication password (or NUKI_SESAMI_WEB_PASSWORD env var)",
        default=None,
        type=str,
    )
    parser.add_argument("-R", "--dryrun", help="dummy systemd installation", action="store_true")
    parser.add_argument("-V", "--verbose", help="be verbose", action="store_true")
    version = importlib.metadata.version("nuki-sesami")
    parser.add_argument("-v", "--version", help="print version and exit", action="version", version=version)

    args = parser.parse_args()
    prefix = get_prefix()
    cpath = args.cpath or get_config_path()
    logpath = os.path.join(prefix, "var/log/nuki-sesami-setup")

    if not os.path.exists(logpath):
        os.makedirs(logpath)

    logger = getlogger("nuki-sesami-setup", logpath, level=logging.DEBUG if args.verbose else logging.INFO)
    logger.debug("version           : %s", version)
    logger.debug("action            : %s", args.action)
    logger.debug("pushbutton        : %s", PushbuttonLogic[args.pushbutton].name)
    logger.debug("door-open-time    : %i", args.door_open_time)
    logger.debug("door-close-time   : %i", args.door_close_time)
    logger.debug("lock-unlatch-time : %i", args.lock_unlatch_time)
    logger.debug("nuki.device       : %s", args.device)
    logger.debug("mqtt.host         : %s", args.host)
    logger.debug("mqtt.port         : %i", args.port)
    logger.debug("mqtt.username     : %s", args.username)
    logger.debug("mqtt.password     : ***")
    logger.debug("bluetooth.macaddr : %s", args.blue_macaddr)
    logger.debug("bluetooth.channel : %i", args.blue_channel)
    logger.debug("bluetooth.backlog : %i", args.blue_backlog)
    logger.debug("gpio.pushbutton   : %s", args.gpio_pushbutton)
    logger.debug("gpio.opendoor     : %s", args.gpio_opendoor)
    logger.debug("gpio.openhold     : %s", args.gpio_openhold)
    logger.debug("gpio.openclose    : %s", args.gpio_openclose)
    logger.debug("dryrun            : %s", args.dryrun)

    try:
        if args.action == "remove":
            services_remove(logger, args.dryrun)
        else:
            services_create(logger, cpath, args)
    except KeyboardInterrupt:
        logger.info("program terminated")
    except Exception:
        logger.exception("admin action(%s) failed", args.action)
        sys.exit(1)


if __name__ == "__main__":
    main()

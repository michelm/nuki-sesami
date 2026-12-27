#
# Use gpiozero mock factory when testing:
#   export GPIOZERO_PIN_FACTORY=mock
#
# See https://gpiozero.readthedocs.io/en/stable/api_output.html#gpiozero.pins.mock.MockFactory
# for more information.

from __future__ import annotations

import argparse
import asyncio
import contextlib
import importlib.metadata
import logging
import os
import sys
from logging import Logger
from typing import TYPE_CHECKING

import aiomqtt

from nuki_sesami.config import SesamiConfig, get_config
from nuki_sesami.door import ElectricDoor, mqtt_receiver
from nuki_sesami.logic import OpenHoldStrategy, OpenStrategy, ToggleStrategy
from nuki_sesami.state import PushbuttonLogic
from nuki_sesami.util import (
    build_mqtt_tls_context,
    get_config_path,
    get_logger,
    mqtt_retry_loop,
    sd_notify,
    sd_watchdog_loop,
)

if TYPE_CHECKING:
    from nuki_sesami.logic import PushbuttonStrategy


async def activate(logger: Logger, config: SesamiConfig, version: str) -> None:
    """Activates the electric door service."""
    strategy: PushbuttonStrategy
    if config.pushbutton == PushbuttonLogic.open:
        strategy = OpenStrategy()
    elif config.pushbutton == PushbuttonLogic.toggle:
        strategy = ToggleStrategy()
    else:
        strategy = OpenHoldStrategy()

    loop = asyncio.get_running_loop()
    door = ElectricDoor(logger, config, version, strategy, loop=loop)
    watchdog_task = asyncio.create_task(sd_watchdog_loop(logger))
    sd_notify("READY=1")

    try:
        async for attempt in mqtt_retry_loop(logger):
            try:
                device = door.nuki_device
                online_topic = f"sesami/{device}/online"
                tls_context = build_mqtt_tls_context(config)
                will = aiomqtt.Will(topic=online_topic, payload="0", retain=True)
                async with aiomqtt.Client(
                    config.mqtt_host,
                    port=config.mqtt_port,
                    username=config.mqtt_username,
                    password=config.mqtt_password,
                    tls_context=tls_context,
                    will=will,
                ) as client:
                    door.activate(client)
                    await client.publish(online_topic, "1", retain=True)
                    try:
                        await client.subscribe(f"nuki/{device}/state")
                        await client.subscribe(f"nuki/{device}/lockAction")
                        await client.subscribe(f"nuki/{device}/lockActionEvent")
                        await client.subscribe(f"nuki/{device}/doorsensorState")
                        await client.subscribe(f"sesami/{device}/request/state")
                        await mqtt_receiver(client, door)
                    finally:
                        with contextlib.suppress(aiomqtt.MqttError):
                            await client.publish(online_topic, "0", retain=True)
                        door.clear_mqtt()
            except aiomqtt.MqttError:
                logger.error("[mqtt] connection failed (attempt %i)", attempt)
    finally:
        sd_notify("STOPPING=1")
        watchdog_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watchdog_task
        door.deactivate()


def build_parser(version: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nuki-sesami",
        description="Open and close an electric door equipped with a Nuki 3.0 pro smart lock",
        epilog="Open, Sesami! — the gatekeeper between your Nuki lock and electric door.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "-c",
        "--cpath",
        help="configuration directory; defaults to ~/.config/nuki-sesami (or /etc/nuki-sesami as root)",
        type=str,
        default=None,
    )
    parser.add_argument(
        "--log-dir",
        help="optional directory for rotating log files (omit for stdout/journald only)",
        type=str,
        default=None,
    )
    parser.add_argument("-V", "--verbose", help="be verbose", action="store_true")
    parser.add_argument("-v", "--version", help="print version and exit", action="version", version=version)
    return parser


def main() -> None:
    version = importlib.metadata.version("nuki-sesami")
    parser = build_parser(version)
    args = parser.parse_args()

    cpath = os.path.expanduser(args.cpath) if args.cpath else get_config_path()
    logpath = os.path.expanduser(args.log_dir) if args.log_dir else None

    logger = get_logger("nuki-sesami", logpath, level=logging.DEBUG if args.verbose else logging.INFO)
    config = get_config(cpath)

    logger.info("version          : %s", version)
    logger.info("config-path      : %s", cpath)
    logger.info("log-dir          : %s", logpath or "stdout/journald")
    logger.info("pushbutton       : %s", config.pushbutton.name)
    logger.info("nuki.device      : %s", config.nuki_device)
    logger.info("mqtt.host        : %s", config.mqtt_host)
    logger.info("mqtt.port        : %i", config.mqtt_port)
    logger.info("mqtt.tls         : %s", config.mqtt_tls)
    logger.info("mqtt.username    : %s", config.mqtt_username)
    logger.info("mqtt.password    : %s", "set" if config.mqtt_password else "unset")
    logger.info("gpio.pushbutton  : %s", config.gpio_pushbutton)
    logger.info("gpio.opendoor    : %s", config.gpio_opendoor)
    logger.info("gpio.openhold    : %s", config.gpio_openhold_mode)
    logger.info("gpio.openclose   : %s", config.gpio_openclose_mode)
    logger.info("door-open-time   : %i", config.door_open_time)
    logger.info("door-close-time  : %i", config.door_close_time)
    logger.info("lock-unlatch-time: %i", config.lock_unlatch_time)
    logger.info("openhold-max-time: %i", config.openhold_max_time)

    try:
        asyncio.run(activate(logger, config, version))
    except KeyboardInterrupt:
        logger.info("program terminated; keyboard interrupt")
    except Exception:
        logger.exception("unhandled exception; exiting")
        sys.exit(1)


if __name__ == "__main__":
    main()

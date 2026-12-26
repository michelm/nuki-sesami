from __future__ import annotations

import argparse
import asyncio
import contextlib
import importlib.metadata
import json
import logging
import os
import socket
import sys
from logging import Logger

import aiomqtt

from nuki_sesami.config import SesamiConfig, get_config
from nuki_sesami.lock import NukiDoorsensorState, NukiLockState
from nuki_sesami.state import DoorMode, DoorRequestState, DoorState
from nuki_sesami.util import (
    build_mqtt_tls_context,
    get_config_path,
    get_logger,
    mqtt_payload_decode,
    mqtt_retry_loop,
    parse_mqtt_battery,
    parse_mqtt_bool,
    sd_notify,
    sd_watchdog_loop,
)


async def mqtt_publish_sesami_request_state(client, agent, state: DoorRequestState) -> None:
    if state == DoorRequestState.none:
        err_msg = "door_request_state must be close (1), open (2), or openhold (3)"
        raise ValueError(err_msg)
    device = agent.nuki_device
    agent.logger.info("[mqtt] publish sesami/%s/request/state=%i", device, state.value)
    await client.publish(f"sesami/{device}/request/state", state.value)


async def bluetooth_publish_sesami_status(agent, interval: int = 3) -> None:
    while True:
        await asyncio.sleep(interval)
        agent.publish_status()


def _parse_door_request(request: str) -> DoorRequestState | None:
    """Parses a JSON-RPC request line into a DoorRequestState, or None if not a 'set' request."""
    req = json.loads(request)
    if not isinstance(req, dict):
        msg = f"expected JSON object, got {type(req).__name__}"
        raise TypeError(msg)

    if req.get("method") != "set":
        return None

    params = req.get("params")
    if not isinstance(params, dict) or "door_request_state" not in params:
        msg = "missing or invalid 'params.door_request_state'"
        raise ValueError(msg)

    raw_state = params["door_request_state"]
    if isinstance(raw_state, bool):
        msg = f"invalid door_request_state: {raw_state!r}"
        raise TypeError(msg)

    state = DoorRequestState(raw_state)
    if state == DoorRequestState.none:
        msg = "door_request_state 'none' (0) is not allowed"
        raise ValueError(msg)

    return state


class SesamiBluetoothProtocol(asyncio.Protocol):
    """Handles an individual bluetooth connection with buffering."""

    MAX_BUFFER_SIZE = 4096

    def __init__(self, agent: SesamiBluetoothAgent):
        self._agent = agent
        self._transport: asyncio.Transport | None = None
        self._buffer = bytearray()

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self._transport = transport  # type: ignore
        peername = transport.get_extra_info("peername")
        self._agent.logger.info("[bluez] client connected %s", peername)
        self._agent.add_protocol(self)
        self.send_status()

    def connection_lost(self, exc: Exception | None) -> None:
        self._agent.logger.info("[bluez] client disconnected %r", exc)
        self._agent.remove_protocol(self)

    def data_received(self, data: bytes) -> None:
        if len(self._buffer) + len(data) > self.MAX_BUFFER_SIZE:
            self._agent.logger.warning(
                "[bluez] buffer limit exceeded (%i bytes); closing connection",
                len(self._buffer) + len(data),
            )
            self._buffer.clear()
            self.close()
            return

        self._buffer.extend(data)

        while (newline_idx := self._buffer.find(b"\n")) != -1:
            raw_line = bytes(self._buffer[:newline_idx])
            del self._buffer[: newline_idx + 1]
            try:
                line = raw_line.decode("utf-8").strip()
            except UnicodeDecodeError:
                self._agent.logger.error("[bluez] failed to decode data: %r", raw_line)
                continue
            if line:
                self._agent.logger.debug("[bluez] data received: %r", line)
                self.process_request(line)

    def process_request(self, request: str) -> None:
        try:
            state = _parse_door_request(request)
        except (ValueError, TypeError) as err:
            self._agent.logger.warning("[bluez] ignoring invalid request(%s): %s", request, err)
            return

        if state is None:
            return

        try:
            mqtt_client = self._agent.mqtt
        except RuntimeError:
            self._agent.logger.warning("[bluez] ignoring request(%s); mqtt not connected", state.name)
            return

        self._agent.run_coroutine(mqtt_publish_sesami_request_state(mqtt_client, self._agent, state))

    def close(self) -> None:
        if self._transport is not None and not self._transport.is_closing():
            self._transport.close()

    def send_status(self) -> None:
        if not self._transport or self._transport.is_closing():
            return
        msg = self._agent.get_jsonrpc_status_notification()
        self._agent.logger.debug("[bluez] send_status=%s", msg)
        self._transport.write(str(msg + "\n").encode())


class SesamiBluetoothAgent:
    """Acts as broker between smartphones via bluetooth and the nuki-sesami
    electrical door opener via mqtt.

    Manages shared state across all connected bluetooth clients.
    """

    def __init__(self, logger: Logger, config: SesamiConfig, version: str):
        self._version = version
        self._logger = logger
        self._nuki_device = config.nuki_device
        self._nuki_lock = NukiLockState.undefined
        self._nuki_doorsensor = NukiDoorsensorState.unknown
        self._nuki_connected: bool | None = None
        self._nuki_battery: int | None = None
        self._nuki_battery_critical: bool | None = None
        self._nuki_battery_charging: bool | None = None
        self._controller_online: bool | None = None
        self._door_state = DoorState.closed
        self._door_mode = DoorMode.openclose
        self._relay_openclose = False
        self._relay_openhold = False
        self._relay_opendoor = False
        self._protocols: list[SesamiBluetoothProtocol] = []
        self._background_tasks: set[asyncio.Task] = set()
        self._status_task: asyncio.Task | None = None
        self._mqtt: aiomqtt.Client | None = None

    def add_protocol(self, protocol: SesamiBluetoothProtocol) -> None:
        self._protocols.append(protocol)

    def remove_protocol(self, protocol: SesamiBluetoothProtocol) -> None:
        if protocol in self._protocols:
            self._protocols.remove(protocol)

    def _on_task_done(self, task: asyncio.Task) -> None:
        self._background_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            self._logger.error("background task failed", exc_info=exc)

    def run_coroutine(self, coroutine) -> asyncio.Task:
        task = asyncio.create_task(coroutine)
        self._background_tasks.add(task)
        task.add_done_callback(self._on_task_done)
        return task

    def get_status(self) -> dict[str, object]:
        nuki_status: dict[str, object] = {
            "lock": self._nuki_lock.value,
            "doorsensor": self._nuki_doorsensor.value,
        }
        if self._nuki_connected is not None:
            nuki_status["connected"] = self._nuki_connected
        if self._nuki_battery is not None:
            nuki_status["battery"] = self._nuki_battery
        if self._nuki_battery_critical is not None:
            nuki_status["battery_critical"] = self._nuki_battery_critical
        if self._nuki_battery_charging is not None:
            nuki_status["battery_charging"] = self._nuki_battery_charging

        status: dict[str, object] = {
            "nuki": nuki_status,
            "door": {"state": self._door_state.value, "mode": self._door_mode.value},
            "relay": {
                "openclose": self._relay_openclose,
                "openhold": self._relay_openhold,
                "opendoor": self._relay_opendoor,
            },
            "version": self._version,
        }
        if self._controller_online is not None:
            status["online"] = self._controller_online
        return status

    def get_jsonrpc_status_notification(self) -> str:
        status = self.get_status()
        return json.dumps({"jsonrpc": "2.0", "method": "status", "params": status})

    def publish_status(self) -> None:
        """Publish status to all connected smartphones."""
        for protocol in self._protocols:
            protocol.send_status()

    def activate(self, client: aiomqtt.Client) -> None:
        self._mqtt = client
        if self._status_task is None or self._status_task.done():
            self._status_task = self.run_coroutine(bluetooth_publish_sesami_status(self))

    def clear_mqtt(self) -> None:
        self._mqtt = None

    def deactivate(self) -> None:
        self.clear_mqtt()
        if self._status_task is not None and not self._status_task.done():
            self._status_task.cancel()
        self._status_task = None
        for task in list(self._background_tasks):
            if not task.done():
                task.cancel()
        for protocol in list(self._protocols):
            protocol.close()

    @property
    def logger(self) -> Logger:
        return self._logger

    @property
    def mqtt(self) -> aiomqtt.Client:
        if self._mqtt is None:
            err_msg = "MQTT client not initialized"
            raise RuntimeError(err_msg)
        return self._mqtt

    @property
    def nuki_device(self) -> str:
        return self._nuki_device

    @property
    def version(self) -> str:
        return self._version

    @version.setter
    def version(self, value: str) -> None:
        self._version = value
        self.publish_status()

    @property
    def nuki_lock(self) -> NukiLockState:
        return self._nuki_lock

    @nuki_lock.setter
    def nuki_lock(self, state: NukiLockState):
        self._nuki_lock = state
        self.publish_status()

    @property
    def nuki_doorsensor(self) -> NukiDoorsensorState:
        return self._nuki_doorsensor

    @nuki_doorsensor.setter
    def nuki_doorsensor(self, state: NukiDoorsensorState):
        self._nuki_doorsensor = state
        self.publish_status()

    @property
    def nuki_connected(self) -> bool | None:
        return self._nuki_connected

    @nuki_connected.setter
    def nuki_connected(self, value: bool | None) -> None:
        self._nuki_connected = value
        self.publish_status()

    @property
    def nuki_battery(self) -> int | None:
        return self._nuki_battery

    @nuki_battery.setter
    def nuki_battery(self, value: int | None) -> None:
        self._nuki_battery = value
        self.publish_status()

    @property
    def nuki_battery_critical(self) -> bool | None:
        return self._nuki_battery_critical

    @nuki_battery_critical.setter
    def nuki_battery_critical(self, value: bool | None) -> None:
        self._nuki_battery_critical = value
        self.publish_status()

    @property
    def nuki_battery_charging(self) -> bool | None:
        return self._nuki_battery_charging

    @nuki_battery_charging.setter
    def nuki_battery_charging(self, value: bool | None) -> None:
        self._nuki_battery_charging = value
        self.publish_status()

    @property
    def controller_online(self) -> bool | None:
        return self._controller_online

    @controller_online.setter
    def controller_online(self, value: bool | None) -> None:
        self._controller_online = value
        self.publish_status()

    @property
    def door_state(self) -> DoorState:
        return self._door_state

    @door_state.setter
    def door_state(self, state: DoorState):
        self._door_state = state
        self.publish_status()

    @property
    def door_mode(self) -> DoorMode:
        return self._door_mode

    @door_mode.setter
    def door_mode(self, mode: DoorMode):
        self._door_mode = mode
        self.publish_status()

    @property
    def relay_openclose(self) -> bool:
        return self._relay_openclose

    @relay_openclose.setter
    def relay_openclose(self, state: bool):
        self._relay_openclose = state
        self.publish_status()

    @property
    def relay_openhold(self) -> bool:
        return self._relay_openhold

    @relay_openhold.setter
    def relay_openhold(self, state: bool):
        self._relay_openhold = state
        self.publish_status()

    @property
    def relay_opendoor(self) -> bool:
        return self._relay_opendoor

    @relay_opendoor.setter
    def relay_opendoor(self, state: bool):
        self._relay_opendoor = state
        self.publish_status()


def _apply_mqtt_message(agent: SesamiBluetoothAgent, device: str, topic: str, payload: str) -> None:
    if topic == f"nuki/{device}/state":
        agent.nuki_lock = NukiLockState(int(payload))
    elif topic == f"nuki/{device}/doorsensorState":
        agent.nuki_doorsensor = NukiDoorsensorState(int(payload))
    elif topic == f"nuki/{device}/connected":
        agent.nuki_connected = parse_mqtt_bool(payload)
    elif topic == f"nuki/{device}/batteryChargeState":
        agent.nuki_battery = parse_mqtt_battery(payload)
    elif topic == f"nuki/{device}/batteryCritical":
        agent.nuki_battery_critical = parse_mqtt_bool(payload)
    elif topic == f"nuki/{device}/batteryCharging":
        agent.nuki_battery_charging = parse_mqtt_bool(payload)
    elif topic == f"sesami/{device}/online":
        agent.controller_online = parse_mqtt_bool(payload)
    elif topic == f"sesami/{device}/state":
        agent.door_state = DoorState(int(payload))
    elif topic == f"sesami/{device}/mode":
        agent.door_mode = DoorMode(int(payload))
    elif topic == f"sesami/{device}/relay/openclose":
        agent.relay_openclose = bool(int(payload))
    elif topic == f"sesami/{device}/relay/openhold":
        agent.relay_openhold = bool(int(payload))
    elif topic == f"sesami/{device}/relay/opendoor":
        agent.relay_opendoor = bool(int(payload))
    elif topic == f"sesami/{device}/version":
        agent.version = payload


async def mqtt_receiver(client: aiomqtt.Client, agent: SesamiBluetoothAgent) -> None:
    device = agent.nuki_device
    async for msg in client.messages:
        topic = str(msg.topic)
        try:
            payload = mqtt_payload_decode(msg.payload)
        except (UnicodeDecodeError, TypeError) as err:
            agent.logger.warning("[mqtt] ignoring undecodable payload on %s: %s", topic, err)
            continue

        agent.logger.info("[mqtt] receive %s=%s", topic, payload)
        try:
            _apply_mqtt_message(agent, device, topic, payload)
        except ValueError as err:
            agent.logger.warning("[mqtt] ignoring invalid payload on %s (%r): %s", topic, payload, err)


async def activate(logger: Logger, config: SesamiConfig, version: str) -> None:
    agent = SesamiBluetoothAgent(logger, config, version)
    loop = asyncio.get_running_loop()
    sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
    try:
        sock.bind((config.bluetooth_macaddr, config.bluetooth_channel))
        blueserver = await loop.create_server(
            lambda: SesamiBluetoothProtocol(agent), sock=sock, backlog=config.bluetooth_backlog
        )
    except BaseException:
        sock.close()
        raise

    watchdog_task = asyncio.create_task(sd_watchdog_loop(logger))
    sd_notify("READY=1")
    try:
        async with blueserver:
            async for attempt in mqtt_retry_loop(logger):
                try:
                    async with aiomqtt.Client(
                        config.mqtt_host,
                        port=config.mqtt_port,
                        username=config.mqtt_username,
                        password=config.mqtt_password,
                        tls_context=build_mqtt_tls_context(config),
                    ) as client:
                        agent.activate(client)
                        try:
                            device = agent.nuki_device
                            await client.subscribe(f"nuki/{device}/state")
                            await client.subscribe(f"nuki/{device}/doorsensorState")
                            await client.subscribe(f"nuki/{device}/connected")
                            await client.subscribe(f"nuki/{device}/batteryChargeState")
                            await client.subscribe(f"nuki/{device}/batteryCritical")
                            await client.subscribe(f"nuki/{device}/batteryCharging")
                            await client.subscribe(f"sesami/{device}/online")
                            await client.subscribe(f"sesami/{device}/state")
                            await client.subscribe(f"sesami/{device}/mode")
                            await client.subscribe(f"sesami/{device}/relay/openclose")
                            await client.subscribe(f"sesami/{device}/relay/openhold")
                            await client.subscribe(f"sesami/{device}/relay/opendoor")
                            await client.subscribe(f"sesami/{device}/version")

                            await mqtt_receiver(client, agent)
                        finally:
                            agent.clear_mqtt()
                except aiomqtt.MqttError:
                    logger.error("[mqtt] connection failed (attempt %i)", attempt)
    finally:
        sd_notify("STOPPING=1")
        watchdog_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watchdog_task
        agent.deactivate()


def build_parser(version: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nuki-sesami-bluez",
        description="Receives door commands from smartphones via bluetooth and forwards these to nuki-sesami",
        epilog="Short-range Sesami — relaying Bluetooth knocks from paired smartphones.",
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

    logger = get_logger("nuki-sesami-bluez", logpath, level=logging.DEBUG if args.verbose else logging.INFO)
    config = get_config(cpath)

    logger.info("version          : %s", version)
    logger.info("config-path      : %s", cpath)
    logger.info("log-dir          : %s", logpath or "stdout/journald")
    logger.info("nuki.device      : %s", config.nuki_device)
    logger.info("mqtt.host        : %s", config.mqtt_host)
    logger.info("mqtt.port        : %i", config.mqtt_port)
    logger.info("mqtt.tls         : %s", config.mqtt_tls)
    logger.info("mqtt.username    : %s", config.mqtt_username)
    logger.info("mqtt.password    : %s", "set" if config.mqtt_password else "unset")
    logger.info("bluetooth.macaddr: %s", config.bluetooth_macaddr)
    logger.info("bluetooth.channel: %i", config.bluetooth_channel)
    logger.info("bluetooth.backlog: %i", config.bluetooth_backlog)

    try:
        asyncio.run(activate(logger, config, version))
    except KeyboardInterrupt:
        logger.info("program terminated; keyboard interrupt")
    except Exception:
        logger.exception("unhandled exception; exiting")
        sys.exit(1)


if __name__ == "__main__":
    main()

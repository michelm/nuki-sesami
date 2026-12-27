from __future__ import annotations

import argparse
import asyncio
import contextlib
import datetime
import importlib.metadata
import importlib.resources
import json
import logging
import os
import sys
import time
from collections import deque
from typing import TYPE_CHECKING

import aiomqtt
from aiohttp import web

from nuki_sesami.config import SesamiConfig, get_config
from nuki_sesami.lock import NukiDoorsensorState, NukiLockState
from nuki_sesami.provisioning import build_provisioning_payload, build_provisioning_uri, render_qr_svg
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
from nuki_sesami.web.auth import WebAuthConfig, load_web_auth, parse_basic_auth_header

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable
    from logging import Logger

MAX_SSE_CLIENTS = 20
SSE_QUEUE_SIZE = 16
SSE_KEEPALIVE_INTERVAL = 15.0
MAX_HISTORY_EVENTS = 50
DOOR_COMMAND_COOLDOWN = 2.0
AUTH_MAX_FAILURES = 5
AUTH_FAILURE_WINDOW = 60.0
AUTH_MAX_TRACKED_IPS = 1024
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class CommandRateLimitError(Exception):
    """Raised when door commands arrive faster than the configured cooldown."""


class AuthRateLimiter:
    """Tracks failed Basic Auth attempts per client IP within a sliding window."""

    def __init__(
        self,
        max_failures: int = AUTH_MAX_FAILURES,
        window_seconds: float = AUTH_FAILURE_WINDOW,
        max_tracked_ips: int = AUTH_MAX_TRACKED_IPS,
    ) -> None:
        self._max_failures = max_failures
        self._window = window_seconds
        self._max_tracked_ips = max_tracked_ips
        self._failures: dict[str, list[float]] = {}

    def _prune(self, key: str, now: float) -> list[float]:
        cutoff = now - self._window
        recent = [ts for ts in self._failures.get(key, ()) if ts > cutoff]
        if recent:
            self._failures[key] = recent
        else:
            self._failures.pop(key, None)
        return recent

    def retry_after(self, client_ip: str, now: float | None = None) -> int | None:
        """Returns seconds to wait if client_ip is rate-limited, else None."""
        ts = time.monotonic() if now is None else now
        recent = self._prune(client_ip, ts)
        if len(recent) < self._max_failures:
            return None
        remaining = self._window - (ts - recent[0])
        return max(1, int(remaining) + 1)

    def record_failure(self, client_ip: str, now: float | None = None) -> None:
        ts = time.monotonic() if now is None else now
        recent = self._prune(client_ip, ts)
        if client_ip not in self._failures and len(self._failures) >= self._max_tracked_ips:
            for ip in list(self._failures):
                self._prune(ip, ts)
            if len(self._failures) >= self._max_tracked_ips:
                self._failures.pop(next(iter(self._failures)))
        recent.append(ts)
        self._failures[client_ip] = recent

    def reset(self, client_ip: str) -> None:
        self._failures.pop(client_ip, None)


class SesamiWebAgent:
    """Tracks live MQTT state for the web UI and fans out updates to SSE clients."""

    def __init__(
        self,
        logger: Logger,
        nuki_device: str,
        version: str,
        *,
        command_cooldown: float = DOOR_COMMAND_COOLDOWN,
    ) -> None:
        self._logger = logger
        self._nuki_device = nuki_device
        self._version = version
        self._connected = False
        self._controller_online: bool | None = None
        self._nuki_lock = NukiLockState.undefined
        self._nuki_doorsensor = NukiDoorsensorState.unknown
        self._nuki_connected: bool | None = None
        self._nuki_battery: int | None = None
        self._nuki_battery_critical: bool | None = None
        self._nuki_battery_charging: bool | None = None
        self._door_state = DoorState.closed
        self._door_mode = DoorMode.openclose
        self._relay_openclose = False
        self._relay_openhold = False
        self._relay_opendoor = False
        self._mqtt: aiomqtt.Client | None = None
        self._subscribers: set[asyncio.Queue[str]] = set()
        self._history: deque[dict[str, object]] = deque(maxlen=MAX_HISTORY_EVENTS)
        self._command_cooldown = command_cooldown
        self._last_command_at: float | None = None

    def _record_event(self, category: str, event: str, detail: str) -> None:
        self._history.append(
            {
                "timestamp": datetime.datetime.now(tz=datetime.UTC).isoformat(timespec="seconds"),
                "category": category,
                "event": event,
                "detail": detail,
            }
        )

    def get_history(self) -> list[dict[str, object]]:
        """Returns recent state transitions and commands, newest first."""
        return list(reversed(self._history))

    @property
    def logger(self) -> Logger:
        return self._logger

    @property
    def nuki_device(self) -> str:
        return self._nuki_device

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def version(self) -> str:
        return self._version

    @version.setter
    def version(self, value: str) -> None:
        self._version = value
        self.broadcast_status()

    @property
    def nuki_lock(self) -> NukiLockState:
        return self._nuki_lock

    @nuki_lock.setter
    def nuki_lock(self, state: NukiLockState) -> None:
        if state != self._nuki_lock:
            self._record_event("lock", state.name, f"{self._nuki_lock.name} -> {state.name}")
        self._nuki_lock = state
        self.broadcast_status()

    @property
    def nuki_doorsensor(self) -> NukiDoorsensorState:
        return self._nuki_doorsensor

    @nuki_doorsensor.setter
    def nuki_doorsensor(self, state: NukiDoorsensorState) -> None:
        if state != self._nuki_doorsensor:
            self._record_event("sensor", state.name, f"{self._nuki_doorsensor.name} -> {state.name}")
        self._nuki_doorsensor = state
        self.broadcast_status()

    @property
    def controller_online(self) -> bool | None:
        return self._controller_online

    @controller_online.setter
    def controller_online(self, value: bool | None) -> None:
        if value is not None and value != self._controller_online:
            status_label = "online" if value else "offline"
            self._record_event("controller", status_label, f"controller {status_label}")
        self._controller_online = value
        self.broadcast_status()

    @property
    def nuki_connected(self) -> bool | None:
        return self._nuki_connected

    @nuki_connected.setter
    def nuki_connected(self, value: bool | None) -> None:
        if value is not None and value != self._nuki_connected:
            status_label = "online" if value else "offline"
            self._record_event("lock_link", status_label, f"lock {status_label}")
        self._nuki_connected = value
        self.broadcast_status()

    @property
    def nuki_battery(self) -> int | None:
        return self._nuki_battery

    @nuki_battery.setter
    def nuki_battery(self, value: int | None) -> None:
        self._nuki_battery = value
        self.broadcast_status()

    @property
    def nuki_battery_critical(self) -> bool | None:
        return self._nuki_battery_critical

    @nuki_battery_critical.setter
    def nuki_battery_critical(self, value: bool | None) -> None:
        self._nuki_battery_critical = value
        self.broadcast_status()

    @property
    def nuki_battery_charging(self) -> bool | None:
        return self._nuki_battery_charging

    @nuki_battery_charging.setter
    def nuki_battery_charging(self, value: bool | None) -> None:
        self._nuki_battery_charging = value
        self.broadcast_status()

    @property
    def door_state(self) -> DoorState:
        return self._door_state

    @door_state.setter
    def door_state(self, state: DoorState) -> None:
        if state != self._door_state:
            self._record_event("door", state.name, f"{self._door_state.name} -> {state.name}")
        self._door_state = state
        self.broadcast_status()

    @property
    def door_mode(self) -> DoorMode:
        return self._door_mode

    @door_mode.setter
    def door_mode(self, mode: DoorMode) -> None:
        self._door_mode = mode
        self.broadcast_status()

    @property
    def relay_openclose(self) -> bool:
        return self._relay_openclose

    @relay_openclose.setter
    def relay_openclose(self, state: bool) -> None:
        self._relay_openclose = state
        self.broadcast_status()

    @property
    def relay_openhold(self) -> bool:
        return self._relay_openhold

    @relay_openhold.setter
    def relay_openhold(self, state: bool) -> None:
        self._relay_openhold = state
        self.broadcast_status()

    @property
    def relay_opendoor(self) -> bool:
        return self._relay_opendoor

    @relay_opendoor.setter
    def relay_opendoor(self, state: bool) -> None:
        self._relay_opendoor = state
        self.broadcast_status()

    def activate(self, client: aiomqtt.Client) -> None:
        """Marks the MQTT connection active and notifies connected web clients."""
        self._mqtt = client
        self._connected = True
        self.broadcast_status()

    def clear_mqtt(self) -> None:
        """Clears the MQTT reference on disconnect and notifies connected web clients."""
        self._mqtt = None
        self._connected = False
        self.broadcast_status()

    def get_status(self) -> dict[str, object]:
        """Returns the current door, lock, relay, and connection snapshot."""
        nuki_status: dict[str, object] = {
            "lock": self._nuki_lock.value,
            "lock_name": self._nuki_lock.name,
            "doorsensor": self._nuki_doorsensor.value,
            "doorsensor_name": self._nuki_doorsensor.name,
        }
        if self._nuki_connected is not None:
            nuki_status["connected"] = self._nuki_connected
        if self._nuki_battery is not None:
            nuki_status["battery"] = self._nuki_battery
        if self._nuki_battery_critical is not None:
            nuki_status["battery_critical"] = self._nuki_battery_critical
        if self._nuki_battery_charging is not None:
            nuki_status["battery_charging"] = self._nuki_battery_charging

        snapshot: dict[str, object] = {
            "connected": self._connected,
            "nuki": nuki_status,
            "door": {
                "state": self._door_state.value,
                "state_name": self._door_state.name,
                "mode": self._door_mode.value,
                "mode_name": self._door_mode.name,
            },
            "relay": {
                "openclose": self._relay_openclose,
                "openhold": self._relay_openhold,
                "opendoor": self._relay_opendoor,
            },
            "version": self._version,
        }
        if self._controller_online is not None:
            snapshot["online"] = self._controller_online
        return snapshot

    def subscribe(self) -> asyncio.Queue[str]:
        """Registers an SSE subscriber queue."""
        if len(self._subscribers) >= MAX_SSE_CLIENTS:
            err_msg = "maximum number of live status subscribers reached"
            raise RuntimeError(err_msg)
        queue: asyncio.Queue[str] = asyncio.Queue(maxsize=SSE_QUEUE_SIZE)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[str]) -> None:
        """Unregisters an SSE subscriber queue."""
        self._subscribers.discard(queue)

    def broadcast_status(self) -> None:
        """Pushes the latest JSON status snapshot to all SSE subscribers."""
        if not self._subscribers:
            return
        payload = json.dumps(self.get_status())
        for queue in tuple(self._subscribers):
            if queue.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(payload)

    async def publish_door_request(self, request_state: DoorRequestState, client_ip: str = "unknown") -> None:
        """Validates rate limit and publishes a door request over MQTT."""
        if request_state == DoorRequestState.none:
            err_msg = "door_request_state must be close (1), open (2), or openhold (3)"
            raise ValueError(err_msg)

        if self._mqtt is None or not self._connected:
            err_msg = "MQTT broker not connected"
            raise ConnectionError(err_msg)

        now = time.monotonic()
        if self._last_command_at is not None and (now - self._last_command_at) < self._command_cooldown:
            err_msg = "door command rate limit exceeded; please wait before retrying"
            raise CommandRateLimitError(err_msg)

        self._last_command_at = now
        topic = f"sesami/{self._nuki_device}/request/state"
        self._logger.info(
            "[web] door request %s (%i) from %s -> publish %s",
            request_state.name,
            request_state.value,
            client_ip,
            topic,
        )
        await self._mqtt.publish(topic, request_state.value)
        self._record_event("command", request_state.name, f"web ({client_ip})")


APP_AGENT_KEY: web.AppKey[SesamiWebAgent] = web.AppKey("agent", SesamiWebAgent)
APP_CONFIG_KEY: web.AppKey[SesamiConfig] = web.AppKey("config", SesamiConfig)
APP_AUTH_KEY: web.AppKey[WebAuthConfig] = web.AppKey("auth", WebAuthConfig)
APP_AUTH_LIMITER_KEY: web.AppKey[AuthRateLimiter] = web.AppKey("auth_limiter", AuthRateLimiter)
APP_KEEPALIVE_KEY: web.AppKey[float] = web.AppKey("keepalive_interval", float)
APP_HTML_KEY: web.AppKey[str] = web.AppKey("index_html", str)
APP_MANIFEST_KEY: web.AppKey[str] = web.AppKey("manifest_json", str)
APP_ICON_KEY: web.AppKey[str] = web.AppKey("icon_svg", str)
APP_MQTT_TASK_KEY: web.AppKey[asyncio.Task[None]] = web.AppKey("mqtt_task", asyncio.Task)


def _parse_door_request(payload: object) -> DoorRequestState:
    """Parses and validates a POST /api/door JSON payload."""
    if not isinstance(payload, dict) or "door_request_state" not in payload:
        err_msg = "missing required field: door_request_state"
        raise ValueError(err_msg)

    raw = payload["door_request_state"]
    if isinstance(raw, bool):
        err_msg = "door_request_state must be an integer or action name"
        raise TypeError(err_msg)

    if isinstance(raw, str):
        try:
            state = DoorRequestState[raw.strip().lower()]
        except KeyError:
            err_msg = f"invalid door_request_state: {raw!r}"
            raise ValueError(err_msg) from None
    elif isinstance(raw, int):
        try:
            state = DoorRequestState(raw)
        except ValueError:
            err_msg = f"invalid door_request_state: {raw!r}"
            raise ValueError(err_msg) from None
    else:
        err_msg = "door_request_state must be an integer or action name"
        raise TypeError(err_msg)

    if state == DoorRequestState.none:
        err_msg = "door_request_state 'none' (0) is not allowed"
        raise ValueError(err_msg)

    return state


def _apply_mqtt_message(agent: SesamiWebAgent, device: str, topic: str, payload: str) -> None:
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


async def mqtt_receiver(client: aiomqtt.Client, agent: SesamiWebAgent) -> None:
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


async def mqtt_worker(agent: SesamiWebAgent, config: SesamiConfig) -> None:
    """Maintains the MQTT connection and subscribes to status topics."""
    device = agent.nuki_device
    async for attempt in mqtt_retry_loop(agent.logger):
        try:
            async with aiomqtt.Client(
                config.mqtt_host,
                port=config.mqtt_port,
                username=config.mqtt_username,
                password=config.mqtt_password,
                tls_context=build_mqtt_tls_context(config),
            ) as client:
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
                agent.activate(client)
                try:
                    await mqtt_receiver(client, agent)
                finally:
                    agent.clear_mqtt()
        except aiomqtt.MqttError:
            agent.logger.error("[mqtt] connection failed (attempt %i)", attempt)


def _load_static_text(filename: str) -> str:
    return (importlib.resources.files("nuki_sesami.web") / "static" / filename).read_text(encoding="utf-8")


@web.middleware
async def _basic_auth_middleware(
    request: web.Request,
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
) -> web.StreamResponse:
    auth = request.app.get(APP_AUTH_KEY)
    if auth is not None:
        auth_header = request.headers.get("Authorization")
        if auth_header is None:
            return web.Response(
                status=401,
                text="Unauthorized",
                headers={"WWW-Authenticate": 'Basic realm="Nuki Sesami"'},
            )
        limiter = request.app.get(APP_AUTH_LIMITER_KEY)
        client_ip = request.remote or "unknown"
        if limiter is not None:
            retry_after = limiter.retry_after(client_ip)
            if retry_after is not None:
                request.app[APP_AGENT_KEY].logger.warning("[web] auth rate limit exceeded for %s", client_ip)
                return web.json_response(
                    {"error": "too many failed authentication attempts; please wait before retrying"},
                    status=429,
                    headers={"Retry-After": str(retry_after)},
                )
        creds = parse_basic_auth_header(auth_header)
        if creds is None or not await asyncio.to_thread(auth.verify, creds[0], creds[1]):
            if limiter is not None:
                limiter.record_failure(client_ip)
            return web.Response(
                status=401,
                text="Unauthorized",
                headers={"WWW-Authenticate": 'Basic realm="Nuki Sesami"'},
            )
        if limiter is not None:
            limiter.reset(client_ip)
    return await handler(request)


async def _handle_index(request: web.Request) -> web.Response:
    return web.Response(text=request.app[APP_HTML_KEY], content_type="text/html", charset="utf-8")


async def _handle_manifest(request: web.Request) -> web.Response:
    return web.Response(text=request.app[APP_MANIFEST_KEY], content_type="application/manifest+json", charset="utf-8")


async def _handle_icon(request: web.Request) -> web.Response:
    return web.Response(text=request.app[APP_ICON_KEY], content_type="image/svg+xml", charset="utf-8")


async def _handle_status(request: web.Request) -> web.Response:
    agent = request.app[APP_AGENT_KEY]
    return web.json_response(agent.get_status())


async def _handle_history(request: web.Request) -> web.Response:
    agent = request.app[APP_AGENT_KEY]
    return web.json_response({"events": agent.get_history()})


def _provisioning_for_request(request: web.Request) -> tuple[dict[str, object], str] | None:
    config = request.app.get(APP_CONFIG_KEY)
    if config is None:
        return None
    request_host = request.url.host
    mqtt_host_override: str | None = None
    if config.mqtt_host in LOOPBACK_HOSTS and request_host and request_host not in LOOPBACK_HOSTS:
        mqtt_host_override = request_host
    payload = build_provisioning_payload(config, mqtt_host=mqtt_host_override)
    uri = build_provisioning_uri(payload)
    return payload, uri


async def _handle_provisioning(request: web.Request) -> web.Response:
    result = _provisioning_for_request(request)
    if result is None:
        return web.json_response({"error": "provisioning not available"}, status=404)
    payload, uri = result
    return web.json_response(
        {"uri": uri, "payload": payload, "qr_svg_url": "/api/provisioning/qr.svg"},
        headers={"Cache-Control": "no-store"},
    )


async def _handle_provisioning_qr(request: web.Request) -> web.Response:
    result = _provisioning_for_request(request)
    if result is None:
        return web.json_response({"error": "provisioning not available"}, status=404)
    _, uri = result
    svg = render_qr_svg(uri)
    return web.Response(
        text=svg,
        content_type="image/svg+xml",
        charset="utf-8",
        headers={"Cache-Control": "no-store"},
    )


async def _handle_events(request: web.Request) -> web.StreamResponse:
    agent = request.app[APP_AGENT_KEY]
    keepalive = request.app[APP_KEEPALIVE_KEY]
    try:
        queue = agent.subscribe()
    except RuntimeError as err:
        return web.json_response({"error": str(err)}, status=503)

    response = web.StreamResponse(
        status=200,
        reason="OK",
        headers={
            "Content-Type": "text/event-stream",
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
    await response.prepare(request)

    try:
        initial = json.dumps(agent.get_status())
        await response.write(f"event: status\ndata: {initial}\n\n".encode())
        while True:
            try:
                payload = await asyncio.wait_for(queue.get(), timeout=keepalive)
                await response.write(f"event: status\ndata: {payload}\n\n".encode())
            except TimeoutError:
                await response.write(b": keepalive\n\n")
    except (asyncio.CancelledError, ConnectionResetError):
        pass
    finally:
        agent.unsubscribe(queue)

    return response


async def _handle_door(request: web.Request) -> web.Response:
    if request.content_type != "application/json":
        return web.json_response({"error": "Content-Type must be application/json"}, status=415)

    agent = request.app[APP_AGENT_KEY]
    try:
        body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        return web.json_response({"error": "invalid JSON body"}, status=400)

    try:
        door_request = _parse_door_request(body)
    except (TypeError, ValueError) as err:
        return web.json_response({"error": str(err)}, status=400)

    client_ip = request.remote or "unknown"
    try:
        await agent.publish_door_request(door_request, client_ip=client_ip)
    except CommandRateLimitError as err:
        return web.json_response({"error": str(err)}, status=429)
    except (ConnectionError, aiomqtt.MqttError) as err:
        return web.json_response({"error": str(err)}, status=503)

    return web.json_response(
        {
            "accepted": True,
            "door_request_state": door_request.value,
            "door_request_name": door_request.name,
        },
        status=202,
    )


def create_app(
    agent: SesamiWebAgent,
    config: SesamiConfig | None = None,
    auth: WebAuthConfig | None = None,
    *,
    start_mqtt: bool = True,
    keepalive_interval: float = SSE_KEEPALIVE_INTERVAL,
    auth_max_failures: int = AUTH_MAX_FAILURES,
    auth_failure_window: float = AUTH_FAILURE_WINDOW,
) -> web.Application:
    """Creates and configures the aiohttp web application."""
    app = web.Application(middlewares=[_basic_auth_middleware])
    app[APP_AGENT_KEY] = agent
    if config is not None:
        app[APP_CONFIG_KEY] = config
    if auth is not None:
        app[APP_AUTH_KEY] = auth
        app[APP_AUTH_LIMITER_KEY] = AuthRateLimiter(
            max_failures=auth_max_failures,
            window_seconds=auth_failure_window,
        )
    app[APP_KEEPALIVE_KEY] = keepalive_interval
    app[APP_HTML_KEY] = _load_static_text("index.html")
    app[APP_MANIFEST_KEY] = _load_static_text("manifest.json")
    app[APP_ICON_KEY] = _load_static_text("icon.svg")

    app.router.add_get("/", _handle_index)
    app.router.add_get("/manifest.json", _handle_manifest)
    app.router.add_get("/icon.svg", _handle_icon)
    app.router.add_get("/api/status", _handle_status)
    app.router.add_get("/api/history", _handle_history)
    app.router.add_get("/api/provisioning", _handle_provisioning)
    app.router.add_get("/api/provisioning/qr.svg", _handle_provisioning_qr)
    app.router.add_get("/api/events", _handle_events)
    app.router.add_post("/api/door", _handle_door)

    async def _systemd_ctx(_running_app: web.Application) -> AsyncIterator[None]:
        watchdog_task = asyncio.create_task(sd_watchdog_loop(agent.logger))
        sd_notify("READY=1")
        try:
            yield
        finally:
            sd_notify("STOPPING=1")
            watchdog_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watchdog_task

    app.cleanup_ctx.append(_systemd_ctx)

    if start_mqtt:
        if config is None:
            err_msg = "config is required when start_mqtt=True"
            raise ValueError(err_msg)

        async def _on_startup(running_app: web.Application) -> None:
            running_app[APP_MQTT_TASK_KEY] = asyncio.create_task(mqtt_worker(agent, config))

        async def _on_cleanup(running_app: web.Application) -> None:
            task = running_app.pop(APP_MQTT_TASK_KEY, None)
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

        app.on_startup.append(_on_startup)
        app.on_cleanup.append(_on_cleanup)

    return app


def build_parser(version: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nuki-sesami-web",
        description="Web user interface for controlling and monitoring the Nuki Sesami electric door",
        epilog="Open, Sesami! — monitor and trigger the door from any browser.",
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
    parser.add_argument("-H", "--host", help="bind host/IP override (defaults to config.json)", type=str, default=None)
    parser.add_argument("-p", "--port", help="TCP port override (defaults to config.json)", type=int, default=None)
    parser.add_argument("-V", "--verbose", help="be verbose", action="store_true")
    parser.add_argument("-v", "--version", help="print version and exit", action="version", version=version)
    return parser


def main() -> None:
    version = importlib.metadata.version("nuki-sesami")
    parser = build_parser(version)
    args = parser.parse_args()

    cpath = os.path.expanduser(args.cpath) if args.cpath else get_config_path()
    logpath = os.path.expanduser(args.log_dir) if args.log_dir else None

    logger = get_logger("nuki-sesami-web", logpath, level=logging.DEBUG if args.verbose else logging.INFO)
    config = get_config(cpath)
    auth = load_web_auth(cpath)

    host = args.host or config.web_host
    port = args.port or config.web_port

    logger.info("version          : %s", version)
    logger.info("config-path      : %s", cpath)
    logger.info("log-dir          : %s", logpath or "stdout/journald")
    logger.info("nuki.device      : %s", config.nuki_device)
    logger.info("mqtt.host        : %s", config.mqtt_host)
    logger.info("mqtt.port        : %i", config.mqtt_port)
    logger.info("mqtt.tls         : %s", config.mqtt_tls)
    logger.info("mqtt.username    : %s", config.mqtt_username)
    logger.info("mqtt.password    : %s", "set" if config.mqtt_password else "unset")
    logger.info("web.host         : %s", host)
    logger.info("web.port         : %i", port)
    logger.info("web.auth         : %s", "enabled" if auth is not None else "disabled")
    if auth is None and host not in LOOPBACK_HOSTS:
        logger.warning("web authentication is disabled while binding to non-loopback host '%s'", host)

    agent = SesamiWebAgent(logger, config.nuki_device, version)
    app = create_app(agent, config=config, auth=auth, start_mqtt=True)

    try:
        web.run_app(app, host=host, port=port, access_log=logger, print=None)
    except KeyboardInterrupt:
        logger.info("program terminated; keyboard interrupt")
    except Exception:
        logger.exception("unhandled exception; exiting")
        sys.exit(1)


if __name__ == "__main__":
    main()

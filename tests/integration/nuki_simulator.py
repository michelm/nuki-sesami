"""Lightweight Nuki 3.0 Pro MQTT lock simulator for live integration & Web UI preview."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os

import aiomqtt

logging.basicConfig(level=logging.INFO, format="%(asctime)s [nuki-sim] %(message)s")
LOGGER = logging.getLogger("nuki-sim")

MQTT_HOST = os.environ.get("MQTT_HOST", "mosquitto")
MQTT_PORT = int(os.environ.get("MQTT_PORT", "1883"))
MQTT_USER = os.environ.get("MQTT_USER", "nuki")
MQTT_PASS = os.environ.get("MQTT_PASS", "nuki-test-pass")
DEVICE_ID = os.environ.get("NUKI_DEVICE_ID", "3807B7EC")
STEP_DELAY = float(os.environ.get("NUKI_SIM_STEP_DELAY", "0.25"))
DOOR_CLOSE_DELAY = float(os.environ.get("NUKI_SIM_DOOR_CLOSE_DELAY", str(STEP_DELAY)))

MODE_OPENCLOSE = 0
MODE_OPENHOLD = 1


class NukiSimulator:
    """Simulates a Nuki 3.0 Pro lock & door sensor reacting to lockAction and sesami door mode."""

    def __init__(self, client: aiomqtt.Client) -> None:
        self._client = client
        self._state_topic = f"nuki/{DEVICE_ID}/state"
        self._sensor_topic = f"nuki/{DEVICE_ID}/doorsensorState"
        self._door_mode = MODE_OPENCLOSE
        self._door_open = False
        self._pending_tasks: set[asyncio.Task[None]] = set()
        self._close_task: asyncio.Task[None] | None = None

    def _spawn(self, coro) -> asyncio.Task[None]:
        task = asyncio.create_task(coro)
        self._pending_tasks.add(task)
        task.add_done_callback(self._pending_tasks.discard)
        return task

    def _cancel_close(self) -> None:
        if self._close_task is not None and not self._close_task.done():
            self._close_task.cancel()
        self._close_task = None

    def _schedule_door_close(self, delay: float) -> None:
        self._cancel_close()

        async def _close_after_delay() -> None:
            try:
                await asyncio.sleep(delay)
                if self._door_mode == MODE_OPENCLOSE and self._door_open:
                    self._door_open = False
                    await self._client.publish(self._sensor_topic, payload="2", retain=True)  # door_closed
                    LOGGER.info("Door sensor reverted to door_closed after %.1fs", delay)
            except asyncio.CancelledError:
                return

        self._close_task = self._spawn(_close_after_delay())

    async def _handle_unlatch(self) -> None:
        self._cancel_close()
        await self._client.publish(self._state_topic, payload="7", retain=True)  # unlatching
        await asyncio.sleep(STEP_DELAY)
        await self._client.publish(self._state_topic, payload="5", retain=True)  # unlatched
        self._door_open = True
        await self._client.publish(self._sensor_topic, payload="3", retain=True)  # door_opened
        await asyncio.sleep(STEP_DELAY)
        await self._client.publish(self._state_topic, payload="3", retain=True)  # unlocked

        if self._door_mode == MODE_OPENHOLD:
            LOGGER.info("Holding door sensor open while mode=openhold")
        else:
            self._schedule_door_close(DOOR_CLOSE_DELAY)

    async def _handle_lock(self) -> None:
        await self._client.publish(self._state_topic, payload="4", retain=True)  # locking
        await asyncio.sleep(STEP_DELAY)
        await self._client.publish(self._state_topic, payload="1", retain=True)  # locked

    def on_mode_update(self, payload: str) -> None:
        try:
            new_mode = int(payload.strip())
        except ValueError:
            return

        prev_mode = self._door_mode
        self._door_mode = new_mode
        LOGGER.info("Door mode changed: %s -> %s (door_open=%s)", prev_mode, new_mode, self._door_open)

        if new_mode == MODE_OPENHOLD:
            self._cancel_close()
        elif prev_mode == MODE_OPENHOLD and new_mode == MODE_OPENCLOSE and self._door_open:
            LOGGER.info("Exiting openhold; scheduling door_closed in %.1fs", DOOR_CLOSE_DELAY)
            self._schedule_door_close(DOOR_CLOSE_DELAY)

    def on_lock_action(self, payload: str) -> None:
        action = payload.strip()
        LOGGER.info("Received lockAction=%s", action)
        if action == "3":  # unlatch
            self._spawn(self._handle_unlatch())
        elif action == "2":  # lock
            self._spawn(self._handle_lock())

    async def cancel_all(self) -> None:
        for task in list(self._pending_tasks):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


async def run_simulator() -> None:
    state_topic = f"nuki/{DEVICE_ID}/state"
    sensor_topic = f"nuki/{DEVICE_ID}/doorsensorState"
    action_topic = f"nuki/{DEVICE_ID}/lockAction"
    mode_topic = f"sesami/{DEVICE_ID}/mode"

    while True:
        try:
            async with aiomqtt.Client(
                MQTT_HOST,
                port=MQTT_PORT,
                username=MQTT_USER,
                password=MQTT_PASS,
            ) as client:
                LOGGER.info(
                    "Connected to %s:%s for device %s (step_delay=%.2fs, close_delay=%.2fs)",
                    MQTT_HOST,
                    MQTT_PORT,
                    DEVICE_ID,
                    STEP_DELAY,
                    DOOR_CLOSE_DELAY,
                )
                await client.publish(state_topic, payload="1", retain=True)  # locked
                await client.publish(sensor_topic, payload="2", retain=True)  # door_closed
                await client.subscribe(action_topic)
                await client.subscribe(mode_topic)

                sim = NukiSimulator(client)
                try:
                    async for msg in client.messages:
                        raw = msg.payload
                        payload = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
                        topic = str(msg.topic)
                        if topic == mode_topic:
                            sim.on_mode_update(payload)
                        elif topic == action_topic:
                            sim.on_lock_action(payload)
                finally:
                    await sim.cancel_all()
        except aiomqtt.MqttError as err:
            LOGGER.warning("MQTT connection lost (%s); retrying in 1s", err)
            await asyncio.sleep(1.0)


if __name__ == "__main__":
    asyncio.run(run_simulator())

import asyncio
import datetime
import logging
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from nuki_sesami.config import SesamiConfig
from nuki_sesami.door import (
    ElectricDoor,
    mqtt_receiver,
    pushbutton_pressed,
    timed_door_closed,
    timed_lock_unlatched,
)
from nuki_sesami.lock import NukiDoorsensorState, NukiLockAction, NukiLockState, NukiLockTrigger
from nuki_sesami.logic import OpenHoldStrategy
from nuki_sesami.state import DoorMode, DoorOpenTrigger, DoorRequestState, DoorState, PushbuttonLogic


def _make_config() -> SesamiConfig:
    return SesamiConfig.model_validate(
        {
            "nuki": {"device": "12345678"},
            "mqtt": {"host": "localhost", "port": 1883},
            "bluetooth": {"macaddr": "11:22:33:44:55:66", "channel": 4},
            "gpio": {"pushbutton": 2, "opendoor": 26, "openhold-mode": 20, "openclose-mode": 21},
            "pushbutton": PushbuttonLogic.openhold.name,
        }
    )


def test_mqtt_receiver_lock_action_event_preserves_auto_unlock_int():
    async def messages():
        yield SimpleNamespace(topic="nuki/12345678/lockActionEvent", payload=b"3,2,10,20,2")

    client = SimpleNamespace(messages=messages())
    door = MagicMock()
    door.nuki_device = "12345678"

    asyncio.run(mqtt_receiver(client, door))

    door.on_lock_action_event.assert_called_once_with(NukiLockAction.unlatch, NukiLockTrigger.button, 10, 20, 2)
    auto_unlock = door.on_lock_action_event.call_args.args[4]
    assert isinstance(auto_unlock, int)
    assert not isinstance(auto_unlock, bool)
    assert auto_unlock == 2


def test_on_lock_action_event_stores_int_auto_unlock():
    logger = logging.getLogger("test-door")
    loop = MagicMock(spec=asyncio.AbstractEventLoop)
    with patch("nuki_sesami.door.PushButton"), patch("nuki_sesami.door.Relay"):
        door = ElectricDoor(logger, _make_config(), "2.3.0", OpenHoldStrategy(), loop=loop)

    door.on_lock_action_event(NukiLockAction.unlatch, NukiLockTrigger.button, 10, 20, 2)

    assert door._nuki_action_event is not None
    assert isinstance(door._nuki_action_event.auto_unlock, int)
    assert not isinstance(door._nuki_action_event.auto_unlock, bool)
    assert door._nuki_action_event.auto_unlock == 2


def test_pushbutton_pressed_marshals_onto_event_loop():
    logger = MagicMock(spec=logging.Logger)
    called_threads: list[int] = []

    async def scenario():
        loop = asyncio.get_running_loop()
        loop_thread = threading.get_ident()
        done = asyncio.Event()

        strategy = MagicMock()

        def handle_press(_door):
            called_threads.append(threading.get_ident())
            done.set()

        strategy.on_pushbutton_pressed.side_effect = handle_press

        with patch("nuki_sesami.door.PushButton"), patch("nuki_sesami.door.Relay"):
            door = ElectricDoor(logger, _make_config(), "2.3.0", strategy, loop=loop)

        button = SimpleNamespace(userdata=door, pin="GPIO2")
        worker = threading.Thread(target=pushbutton_pressed, args=(button,))
        worker.start()
        worker.join()

        await asyncio.wait_for(done.wait(), timeout=2.0)
        assert called_threads == [loop_thread]
        assert worker.ident != loop_thread

    asyncio.run(scenario())


def test_pushbutton_pressed_with_closed_loop_is_ignored():
    logger = MagicMock(spec=logging.Logger)
    strategy = MagicMock()
    loop = MagicMock(spec=asyncio.AbstractEventLoop)
    loop.is_closed.return_value = True

    with patch("nuki_sesami.door.PushButton"), patch("nuki_sesami.door.Relay"):
        door = ElectricDoor(logger, _make_config(), "2.3.0", strategy, loop=loop)

    button = SimpleNamespace(userdata=door, pin="GPIO2")
    pushbutton_pressed(button)

    loop.call_soon_threadsafe.assert_not_called()
    strategy.on_pushbutton_pressed.assert_not_called()
    logger.info.assert_called_once_with("[gpio] door (open/hold/close) push button %s is pressed", "GPIO2")
    logger.warning.assert_called_once_with("[gpio] ignoring pushbutton press; event loop not active")


def test_run_coroutine_closes_when_loop_closed():
    logger = MagicMock(spec=logging.Logger)
    loop = MagicMock(spec=asyncio.AbstractEventLoop)
    loop.is_closed.return_value = True

    with patch("nuki_sesami.door.PushButton"), patch("nuki_sesami.door.Relay"):
        door = ElectricDoor(logger, _make_config(), "2.3.0", OpenHoldStrategy(), loop=loop)

    async def dummy():
        return None

    coro = dummy()
    door.run_coroutine(coro)

    assert coro.cr_frame is None
    logger.warning.assert_called_once()


def test_electric_door_initializes_state_and_relays_before_pushbutton_callback():
    logger = MagicMock(spec=logging.Logger)
    loop = MagicMock(spec=asyncio.AbstractEventLoop)
    loop.is_closed.return_value = False
    callback_verified = False

    class FakePushButton:
        def __init__(self, pin, userdata, *_args, **_kwargs):
            self.pin = pin
            self.userdata = userdata
            self._when_pressed = None

        @property
        def when_pressed(self):
            return self._when_pressed

        @when_pressed.setter
        def when_pressed(self, callback):
            nonlocal callback_verified
            door = self.userdata
            for attr in (
                "_logger",
                "_version",
                "_loop",
                "_mqtt",
                "_background_tasks",
                "_strategy",
                "_nuki_device",
                "_nuki_state",
                "_nuki_doorsensor",
                "_nuki_action",
                "_nuki_action_event",
                "_state",
                "_state_changed",
                "_door_opened",
                "_door_open_time",
                "_door_close_time",
                "_lock_unlatch_time",
                "_opendoor",
                "_openhold_mode",
                "_openclose_mode",
                "_pushbutton",
            ):
                assert hasattr(door, attr)
            assert callback is pushbutton_pressed
            # Simulate a GPIO interrupt firing as soon as when_pressed is attached
            callback(self)
            self._when_pressed = callback
            callback_verified = True

    with patch("nuki_sesami.door.PushButton", FakePushButton), patch("nuki_sesami.door.Relay"):
        door = ElectricDoor(logger, _make_config(), "2.3.0", OpenHoldStrategy(), loop=loop)

    assert callback_verified
    loop.call_soon_threadsafe.assert_called_once_with(door.on_pushbutton_pressed)


def test_electric_door_skips_pushbutton_init_when_relay_init_fails():
    logger = MagicMock(spec=logging.Logger)
    loop = MagicMock(spec=asyncio.AbstractEventLoop)

    with (
        patch("nuki_sesami.door.Relay", side_effect=RuntimeError("gpio init failed")),
        patch("nuki_sesami.door.PushButton") as mock_pushbutton,
        pytest.raises(RuntimeError, match="gpio init failed"),
    ):
        ElectricDoor(logger, _make_config(), "2.3.0", OpenHoldStrategy(), loop=loop)

    mock_pushbutton.assert_not_called()


def test_mqtt_receiver_ignores_malformed_payloads_and_continues():
    async def messages():
        yield SimpleNamespace(topic="nuki/12345678/state", payload=b"\xff\xfe")
        yield SimpleNamespace(topic="nuki/12345678/state", payload=None)
        yield SimpleNamespace(topic="nuki/12345678/state", payload=b"")
        yield SimpleNamespace(topic="nuki/12345678/state", payload=b"not-an-int")
        yield SimpleNamespace(topic="nuki/12345678/state", payload=b"999")
        yield SimpleNamespace(topic="nuki/12345678/lockAction", payload=b"999")
        yield SimpleNamespace(topic="nuki/12345678/lockActionEvent", payload=b"3,2,10")
        yield SimpleNamespace(topic="nuki/12345678/lockActionEvent", payload=b"3,173,10,20,0")
        yield SimpleNamespace(topic="nuki/12345678/doorsensorState", payload=b"99")
        yield SimpleNamespace(topic="sesami/12345678/request/state", payload=b"99")
        # Valid message after malformed ones must still be processed
        yield SimpleNamespace(topic="nuki/12345678/state", payload=b"5")

    client = SimpleNamespace(messages=messages())
    door = MagicMock()
    door.nuki_device = "12345678"

    asyncio.run(mqtt_receiver(client, door))

    door.on_lock_state.assert_called_once_with(NukiLockState.unlatched)
    door.on_lock_action.assert_not_called()
    door.on_lock_action_event.assert_not_called()
    door.on_doorsensor_state.assert_not_called()
    door.on_door_request.assert_not_called()
    assert door.logger.warning.call_count == 10


def _make_door(loop: asyncio.AbstractEventLoop | None = None) -> tuple[ElectricDoor, dict[str, MagicMock]]:
    logger = MagicMock(spec=logging.Logger)
    active_loop = loop or MagicMock(spec=asyncio.AbstractEventLoop)
    relays: list[MagicMock] = []

    def make_relay(*_args, **_kwargs):
        relay = MagicMock()
        relay.value = 0
        relay.on.side_effect = lambda: setattr(relay, "value", 1)
        relay.off.side_effect = lambda: setattr(relay, "value", 0)
        relays.append(relay)
        return relay

    with patch("nuki_sesami.door.PushButton"), patch("nuki_sesami.door.Relay", side_effect=make_relay):
        door = ElectricDoor(logger, _make_config(), "2.3.0", OpenHoldStrategy(), loop=active_loop)

    return door, {"opendoor": relays[0], "openhold": relays[1], "openclose": relays[2]}


def test_door_activate_initializes_relays_and_publishes_initial_state():
    async def run_test():
        door, relays = _make_door(asyncio.get_running_loop())
        mqtt_client = MagicMock()
        mqtt_client.publish = AsyncMock()

        with patch("nuki_sesami.door.timed_door_closed", new=AsyncMock()) as mock_timer:
            door.activate(mqtt_client)
            await asyncio.sleep(0)

        relays["opendoor"].off.assert_called_once()
        relays["openhold"].off.assert_called_once()
        relays["openclose"].on.assert_called_once()
        mock_timer.assert_called_once_with(door, 40, 10, openhold_max_time=0)
        mqtt_client.publish.assert_any_await("sesami/12345678/relay/opendoor", 0, retain=True)
        mqtt_client.publish.assert_any_await("sesami/12345678/relay/openhold", 0, retain=True)
        mqtt_client.publish.assert_any_await("sesami/12345678/relay/openclose", 1, retain=True)
        mqtt_client.publish.assert_any_await("sesami/12345678/version", "2.3.0", retain=True)
        mqtt_client.publish.assert_any_await("sesami/12345678/state", DoorState.closed.value, retain=True)
        mqtt_client.publish.assert_any_await("sesami/12345678/mode", DoorMode.openclose.value, retain=True)

    asyncio.run(run_test())


def test_door_state_transitions_mode_and_resets_door_opened_on_close():
    door, _relays = _make_door()
    assert door.state == DoorState.closed
    assert door.mode == DoorMode.openclose

    door.state = DoorState.openhold
    door._door_opened = True
    assert door.mode == DoorMode.openhold

    # No-op assignment must not reset _door_opened
    door.state = DoorState.openhold
    assert door._door_opened is True

    door.state = DoorState.closed
    assert door.mode == DoorMode.openclose
    assert door._door_opened is False


def test_door_unlatch_skips_when_already_unlatching():
    async def run_test():
        door, _relays = _make_door(asyncio.get_running_loop())
        mqtt_client = MagicMock()
        mqtt_client.publish = AsyncMock()
        door._mqtt = mqtt_client

        door.lock = NukiLockState.unlatching
        door.unlatch()
        await asyncio.sleep(0)
        mqtt_client.publish.assert_not_called()

        door.lock = NukiLockState.locked
        door.unlatch()
        await asyncio.sleep(0)
        mqtt_client.publish.assert_awaited_once_with(
            "nuki/12345678/lockAction", NukiLockAction.unlatch.value, retain=False
        )

    asyncio.run(run_test())


def test_door_on_lock_state_opens_or_holds_once_per_cycle():
    async def run_test():
        door, relays = _make_door(asyncio.get_running_loop())

        with patch("nuki_sesami.door.timed_lock_unlatched", new=AsyncMock()) as mock_timer:
            door.on_lock_state(NukiLockState.unlatching)
            await asyncio.sleep(0)
            mock_timer.assert_called_once_with(door, 4)

        door.state = DoorState.opened
        door.on_lock_state(NukiLockState.unlatched)
        relays["opendoor"].blink.assert_called_once_with(on_time=1, off_time=1, n=1, background=True)
        door.logger.info.assert_any_call("[gpio] set opendoor(blink 1[s])")

        # Duplicate unlatched event while already opened is ignored
        door.on_lock_state(NukiLockState.unlatched)
        relays["opendoor"].blink.assert_called_once()

        # Transitioning to closed resets _door_opened, allowing openhold on next unlatch
        door.state = DoorState.closed
        door.state = DoorState.openhold
        door.on_lock_state(NukiLockState.unlatched)
        relays["openhold"].on.assert_called_once()
        relays["openclose"].off.assert_called_once()
        door.logger.info.assert_any_call("[gpio] set openhold(1), openclose(0)")
        door.logger.info.assert_any_call("[state] %s -> %s", "closed", "openhold")

    asyncio.run(run_test())


def test_door_on_lock_action_stores_action():
    door, _relays = _make_door()

    door.on_lock_action(NukiLockAction.unlatch)

    assert door._nuki_action == NukiLockAction.unlatch


def test_door_on_doorsensor_state_transitions():
    door, _relays = _make_door()

    door.on_doorsensor_state(NukiDoorsensorState.door_opened)
    assert door.state == DoorState.opened

    door.on_doorsensor_state(NukiDoorsensorState.door_closed)
    assert door.state == DoorState.closed

    # Door closed sensor must not exit openhold mode
    door.state = DoorState.openhold
    door.on_doorsensor_state(NukiDoorsensorState.door_closed)
    assert door.state == DoorState.openhold


def test_door_on_door_request_transitions():
    door, relays = _make_door()
    door.lock = NukiLockState.unlocked

    with patch.object(door, "unlatch") as mock_unlatch:
        door.on_door_request(DoorRequestState.none)
        assert door.state == DoorState.closed
        mock_unlatch.assert_not_called()

        door.on_door_request(DoorRequestState.close)
        assert door.state == DoorState.closed

        door.on_door_request(DoorRequestState.open)
        assert door.state == DoorState.opened
        mock_unlatch.assert_called_once()

        door.state = DoorState.closed
        door.on_door_request(DoorRequestState.openhold)
        assert door.state == DoorState.openhold
        assert mock_unlatch.call_count == 2

        # Duplicate openhold or open while in openhold is ignored
        door.on_door_request(DoorRequestState.openhold)
        door.on_door_request(DoorRequestState.open)
        assert door.state == DoorState.openhold
        assert mock_unlatch.call_count == 2

        door.on_door_request(DoorRequestState.close)
        assert door.state == DoorState.opened
        relays["openhold"].off.assert_called_once()
        relays["openclose"].on.assert_called_once()
        door.logger.info.assert_any_call("[gpio] set openhold(0), openclose(1)")


def test_timed_lock_unlatched_triggers_only_when_still_unlatching():
    door = MagicMock()
    door.lock = NukiLockState.unlatching
    asyncio.run(timed_lock_unlatched(door, unlatch_time=0))
    door.on_lock_unlatched.assert_called_once_with(DoorOpenTrigger.unlatch_timeout)

    door.reset_mock()
    door.lock = NukiLockState.unlatched
    asyncio.run(timed_lock_unlatched(door, unlatch_time=0))
    door.on_lock_unlatched.assert_not_called()


def test_timed_door_closed_forces_closed_after_timeout():
    async def run_scenario(state: DoorState, openhold_mode: bool, age_seconds: int) -> DoorState:
        door = MagicMock()
        door.state = state
        door.openhold_mode = openhold_mode
        door.state_changed_time = datetime.datetime.now(tz=datetime.UTC) - datetime.timedelta(seconds=age_seconds)
        sleeps = 0

        async def fake_sleep(_interval):
            nonlocal sleeps
            sleeps += 1
            if sleeps > 1:
                raise asyncio.CancelledError

        with patch("nuki_sesami.door.asyncio.sleep", side_effect=fake_sleep), pytest.raises(asyncio.CancelledError):
            await timed_door_closed(door, open_time=40, close_time=10, check_interval=0)
        return door.state

    assert asyncio.run(run_scenario(DoorState.opened, openhold_mode=False, age_seconds=45)) == DoorState.closed
    assert asyncio.run(run_scenario(DoorState.opened, openhold_mode=False, age_seconds=5)) == DoorState.opened
    assert asyncio.run(run_scenario(DoorState.openhold, openhold_mode=False, age_seconds=15)) == DoorState.closed
    assert asyncio.run(run_scenario(DoorState.openhold, openhold_mode=True, age_seconds=15)) == DoorState.openhold


def test_timed_door_closed_auto_closes_openhold_when_max_time_exceeded():
    async def run_scenario(age_seconds: int, max_time: float) -> MagicMock:
        door = MagicMock()
        door.state = DoorState.openhold
        door.openhold_mode = True
        door.state_changed_time = datetime.datetime.now(tz=datetime.UTC) - datetime.timedelta(seconds=age_seconds)
        sleeps = 0

        async def fake_sleep(_interval):
            nonlocal sleeps
            sleeps += 1
            if sleeps > 1:
                raise asyncio.CancelledError

        with patch("nuki_sesami.door.asyncio.sleep", side_effect=fake_sleep), pytest.raises(asyncio.CancelledError):
            await timed_door_closed(door, open_time=40, close_time=10, check_interval=0, openhold_max_time=max_time)
        return door

    # Disabled (0) -> never auto-closes
    door_disabled = asyncio.run(run_scenario(age_seconds=3600, max_time=0))
    door_disabled.on_door_request.assert_not_called()

    # Within limit -> stays openhold
    door_within = asyncio.run(run_scenario(age_seconds=120, max_time=600))
    door_within.on_door_request.assert_not_called()

    # Exceeded limit -> triggers close request
    door_expired = asyncio.run(run_scenario(age_seconds=605, max_time=600))
    door_expired.on_door_request.assert_called_once_with(DoorRequestState.close)
    door_expired.logger.warning.assert_called_once()


def test_run_coroutine_logs_unhandled_exception():
    async def run_test():
        door, _relays = _make_door(asyncio.get_running_loop())

        async def failing():
            msg = "publish failed"
            raise RuntimeError(msg)

        door.run_coroutine(failing())
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        assert not door._background_tasks
        door.logger.error.assert_called_once()
        assert isinstance(door.logger.error.call_args.kwargs["exc_info"], RuntimeError)

    asyncio.run(run_test())


def test_run_coroutine_does_not_log_cancelled_task():
    async def run_test():
        door, _relays = _make_door(asyncio.get_running_loop())

        async def pending():
            await asyncio.sleep(10)

        door.run_coroutine(pending())
        task = next(iter(door._background_tasks))
        task.cancel()
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        assert not door._background_tasks
        door.logger.error.assert_not_called()

    asyncio.run(run_test())


def test_run_coroutine_threadsafe_logs_unhandled_exception():
    async def run_test():
        loop = asyncio.get_running_loop()
        door, _relays = _make_door(loop)
        logged = asyncio.Event()

        def on_error(*_args, **_kwargs):
            loop.call_soon_threadsafe(logged.set)

        door.logger.error.side_effect = on_error

        async def failing():
            msg = "threadsafe failure"
            raise RuntimeError(msg)

        worker = threading.Thread(target=door.run_coroutine, args=(failing(),))
        worker.start()
        worker.join()

        await asyncio.wait_for(logged.wait(), timeout=2.0)
        door.logger.error.assert_called_once()
        assert isinstance(door.logger.error.call_args.kwargs["exc_info"], RuntimeError)

    asyncio.run(run_test())


def test_door_activate_reconnect_preserves_relays_and_reuses_timer_task():
    async def run_test():
        door, relays = _make_door(asyncio.get_running_loop())
        timer_starts = 0
        timer_cancelled = False

        async def fake_timer(_door, _open_time, _close_time, **_kwargs):
            nonlocal timer_starts, timer_cancelled
            timer_starts += 1
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                timer_cancelled = True
                raise

        client1 = MagicMock()
        client1.publish = AsyncMock()
        client2 = MagicMock()
        client2.publish = AsyncMock()

        with patch("nuki_sesami.door.timed_door_closed", side_effect=fake_timer):
            door.activate(client1)
            await asyncio.sleep(0)

            # Put door into openhold mode
            door.state = DoorState.openhold
            door.openhold(DoorOpenTrigger.lock_unlatched)
            await asyncio.sleep(0)
            assert relays["openhold"].value == 1
            assert relays["openclose"].value == 0

            # Simulate MQTT disconnect and reconnect
            door.clear_mqtt()
            assert door._mqtt is None

            door.activate(client2)
            await asyncio.sleep(0)

            # Physical relays must not have been reset, and timer must not have duplicated
            assert relays["openhold"].value == 1
            assert relays["openclose"].value == 0
            assert timer_starts == 1
            client2.publish.assert_any_await("sesami/12345678/relay/opendoor", 0, retain=True)
            client2.publish.assert_any_await("sesami/12345678/relay/openhold", 1, retain=True)
            client2.publish.assert_any_await("sesami/12345678/relay/openclose", 0, retain=True)
            client2.publish.assert_any_await("sesami/12345678/state", DoorState.openhold.value, retain=True)
            client2.publish.assert_any_await("sesami/12345678/mode", DoorMode.openhold.value, retain=True)

            door.deactivate()
            await asyncio.sleep(0)

        assert door._mqtt is None
        assert timer_cancelled

    asyncio.run(run_test())


def test_door_deactivate_cancels_all_background_tasks_and_closes_gpio():
    cancelled = {"timer": False, "extra": False}

    async def fake_timer(_door, _open_time, _close_time, **_kwargs):
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled["timer"] = True
            raise

    async def extra_task():
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled["extra"] = True
            raise

    async def run_test():
        door, relays = _make_door(asyncio.get_running_loop())
        mqtt_client = MagicMock()
        mqtt_client.publish = AsyncMock()
        with patch("nuki_sesami.door.timed_door_closed", side_effect=fake_timer):
            door.activate(mqtt_client)
            door.run_coroutine(extra_task())
            await asyncio.sleep(0)
            door.deactivate()
            await asyncio.sleep(0)
            await asyncio.sleep(0)

        assert cancelled == {"timer": True, "extra": True}
        assert not door._background_tasks
        assert door._pushbutton.when_pressed is None
        door._pushbutton.close.assert_called_once()
        relays["opendoor"].close.assert_called_once()
        relays["openhold"].close.assert_called_once()
        relays["openclose"].close.assert_called_once()

    asyncio.run(run_test())

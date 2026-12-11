import asyncio
import logging
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from nuki_sesami.config import SesamiConfig
from nuki_sesami.door import ElectricDoor, mqtt_receiver, pushbutton_pressed
from nuki_sesami.lock import NukiLockAction, NukiLockState, NukiLockTrigger
from nuki_sesami.logic import OpenHoldStrategy
from nuki_sesami.state import PushbuttonLogic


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
    logger.warning.assert_called_once()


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

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from nuki_sesami.config import SesamiConfig
from nuki_sesami.door import ElectricDoor, mqtt_receiver
from nuki_sesami.lock import NukiLockAction, NukiLockTrigger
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
    with patch("nuki_sesami.door.PushButton"), patch("nuki_sesami.door.Relay"):
        door = ElectricDoor(logger, _make_config(), "2.3.0", OpenHoldStrategy())

    door.on_lock_action_event(NukiLockAction.unlatch, NukiLockTrigger.button, 10, 20, 2)

    assert door._nuki_action_event is not None
    assert isinstance(door._nuki_action_event.auto_unlock, int)
    assert not isinstance(door._nuki_action_event.auto_unlock, bool)
    assert door._nuki_action_event.auto_unlock == 2

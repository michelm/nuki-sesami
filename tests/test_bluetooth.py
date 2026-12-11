import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

from nuki_sesami.bluetooth import SesamiBluetoothAgent, mqtt_receiver
from nuki_sesami.config import SesamiConfig
from nuki_sesami.lock import NukiDoorsensorState, NukiLockState
from nuki_sesami.state import DoorMode, DoorState, PushbuttonLogic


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


def test_bluetooth_mqtt_receiver_updates_agent_state():
    async def messages():
        yield SimpleNamespace(topic="nuki/12345678/state", payload=b"5")
        yield SimpleNamespace(topic="nuki/12345678/doorsensorState", payload=b"3")
        yield SimpleNamespace(topic="sesami/12345678/state", payload=b"2")
        yield SimpleNamespace(topic="sesami/12345678/mode", payload=b"1")
        yield SimpleNamespace(topic="sesami/12345678/relay/openclose", payload=b"0")
        yield SimpleNamespace(topic="sesami/12345678/relay/openhold", payload=b"1")
        yield SimpleNamespace(topic="sesami/12345678/relay/opendoor", payload=b"1")

    client = SimpleNamespace(messages=messages())
    logger = MagicMock()
    agent = SesamiBluetoothAgent(logger, _make_config(), "2.3.0")

    asyncio.run(mqtt_receiver(client, agent))

    assert agent.nuki_lock == NukiLockState.unlatched
    assert agent.nuki_doorsensor == NukiDoorsensorState.door_opened
    assert agent.door_state == DoorState.openhold
    assert agent.door_mode == DoorMode.openhold
    assert agent.relay_openclose is False
    assert agent.relay_openhold is True
    assert agent.relay_opendoor is True
    logger.warning.assert_not_called()


def test_bluetooth_mqtt_receiver_ignores_malformed_payloads_and_continues():
    async def messages():
        yield SimpleNamespace(topic="nuki/12345678/state", payload=b"\xff\xfe")
        yield SimpleNamespace(topic="nuki/12345678/state", payload=None)
        yield SimpleNamespace(topic="nuki/12345678/state", payload=b"")
        yield SimpleNamespace(topic="nuki/12345678/state", payload=b"abc")
        yield SimpleNamespace(topic="nuki/12345678/state", payload=b"999")
        yield SimpleNamespace(topic="nuki/12345678/doorsensorState", payload=b"99")
        yield SimpleNamespace(topic="sesami/12345678/state", payload=b"99")
        yield SimpleNamespace(topic="sesami/12345678/mode", payload=b"99")
        yield SimpleNamespace(topic="sesami/12345678/relay/openclose", payload=b"bad")
        yield SimpleNamespace(topic="sesami/12345678/relay/openhold", payload=b"")
        yield SimpleNamespace(topic="sesami/12345678/relay/opendoor", payload=b"bad")
        # Valid message after malformed ones must still be processed
        yield SimpleNamespace(topic="nuki/12345678/state", payload=b"1")

    client = SimpleNamespace(messages=messages())
    logger = MagicMock()
    agent = SesamiBluetoothAgent(logger, _make_config(), "2.3.0")

    asyncio.run(mqtt_receiver(client, agent))

    assert agent.nuki_lock == NukiLockState.locked
    assert logger.warning.call_count == 11

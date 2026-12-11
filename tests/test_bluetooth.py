import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiomqtt
import pytest

from nuki_sesami.bluetooth import SesamiBluetoothAgent, activate, mqtt_receiver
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


def test_bluetooth_activate_keeps_server_open_across_mqtt_retries():
    async def retry_attempts(_logger):
        yield 1
        yield 2
        yield 3

    class FakeServer:
        def __init__(self):
            self.entered = False
            self.closed = False

        async def __aenter__(self):
            self.entered = True
            return self

        async def __aexit__(self, _exc_type, _exc, _tb):
            self.closed = True
            return False

    class FakeClient:
        call_count = 0

        async def __aenter__(self):
            type(self).call_count += 1
            if type(self).call_count == 1:
                msg = "initial connect failed"
                raise aiomqtt.MqttError(msg)
            return self

        async def __aexit__(self, _exc_type, _exc, _tb):
            return False

        async def subscribe(self, _topic):
            return None

    blueserver = FakeServer()
    receiver_calls = 0
    status_starts = 0
    status_cancelled = False

    async def fake_status_publisher(_agent):
        nonlocal status_starts, status_cancelled
        status_starts += 1
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            status_cancelled = True
            raise

    async def fake_receiver(_client, _agent):
        nonlocal receiver_calls
        receiver_calls += 1
        await asyncio.sleep(0)
        assert blueserver.entered
        assert not blueserver.closed
        if receiver_calls == 1:
            msg = "connection lost"
            raise aiomqtt.MqttError(msg)

    logger = MagicMock()

    async def run_test():
        loop = asyncio.get_running_loop()
        with (
            patch("nuki_sesami.bluetooth.socket"),
            patch.object(loop, "create_server", new=AsyncMock(return_value=blueserver)),
            patch("nuki_sesami.bluetooth.mqtt_retry_loop", side_effect=retry_attempts),
            patch("nuki_sesami.bluetooth.aiomqtt.Client", side_effect=lambda *_a, **_kw: FakeClient()),
            patch("nuki_sesami.bluetooth.mqtt_receiver", side_effect=fake_receiver),
            patch("nuki_sesami.bluetooth.bluetooth_publish_sesami_status", side_effect=fake_status_publisher),
        ):
            await activate(logger, _make_config(), "2.3.0")
        await asyncio.sleep(0)

    asyncio.run(run_test())

    assert receiver_calls == 2
    assert status_starts == 1
    assert status_cancelled
    assert blueserver.closed
    assert logger.error.call_count == 2
    logger.error.assert_any_call("mqtt connection failed (attempt %i)", 1)
    logger.error.assert_any_call("mqtt connection failed (attempt %i)", 2)


def test_bluetooth_activate_propagates_non_mqtt_errors_and_closes_server():
    async def retry_attempts(_logger):
        yield 1

    class FakeServer:
        def __init__(self):
            self.closed = False

        async def __aenter__(self):
            return self

        async def __aexit__(self, _exc_type, _exc, _tb):
            self.closed = True
            return False

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, _exc_type, _exc, _tb):
            return False

        async def subscribe(self, _topic):
            return None

    async def failing_receiver(_client, _agent):
        msg = "unexpected failure"
        raise RuntimeError(msg)

    blueserver = FakeServer()
    logger = MagicMock()

    async def run_test():
        loop = asyncio.get_running_loop()
        with (
            patch("nuki_sesami.bluetooth.socket"),
            patch.object(loop, "create_server", new=AsyncMock(return_value=blueserver)),
            patch("nuki_sesami.bluetooth.mqtt_retry_loop", side_effect=retry_attempts),
            patch("nuki_sesami.bluetooth.aiomqtt.Client", side_effect=lambda *_a, **_kw: FakeClient()),
            patch("nuki_sesami.bluetooth.mqtt_receiver", side_effect=failing_receiver),
            patch("nuki_sesami.bluetooth.bluetooth_publish_sesami_status", new=AsyncMock()),
            pytest.raises(RuntimeError, match="unexpected failure"),
        ):
            await activate(logger, _make_config(), "2.3.0")

    asyncio.run(run_test())

    assert blueserver.closed
    logger.error.assert_not_called()


def test_bluetooth_agent_activate_reuses_single_status_task():
    logger = MagicMock()
    agent = SesamiBluetoothAgent(logger, _make_config(), "2.3.0")
    status_starts = 0

    async def fake_status_publisher(_agent):
        nonlocal status_starts
        status_starts += 1
        await asyncio.sleep(10)

    async def run_test():
        client1 = MagicMock()
        client2 = MagicMock()
        with patch("nuki_sesami.bluetooth.bluetooth_publish_sesami_status", side_effect=fake_status_publisher):
            agent.activate(client1)
            first_task = agent._status_task
            await asyncio.sleep(0)
            agent.activate(client2)
            assert agent.mqtt is client2
            assert agent._status_task is first_task
            assert status_starts == 1
            agent.deactivate()
            await asyncio.sleep(0)
            assert first_task is not None
            assert first_task.cancelled()

    asyncio.run(run_test())

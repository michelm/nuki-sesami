import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiomqtt
import pytest

from nuki_sesami.bluetooth import (
    SesamiBluetoothAgent,
    SesamiBluetoothProtocol,
    activate,
    build_parser,
    mqtt_publish_sesami_request_state,
    mqtt_receiver,
)
from nuki_sesami.config import SesamiConfig
from nuki_sesami.lock import NukiDoorsensorState, NukiLockState
from nuki_sesami.state import DoorMode, DoorRequestState, DoorState, PushbuttonLogic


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
        yield SimpleNamespace(topic="sesami/12345678/version", payload=b"3.0.0")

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
    assert agent.version == "3.0.0"
    assert agent.get_status()["version"] == "3.0.0"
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

    subscribed: list[str] = []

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

        async def subscribe(self, topic):
            subscribed.append(topic)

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
    assert "sesami/12345678/version" in subscribed
    assert logger.error.call_count == 2
    logger.error.assert_any_call("[mqtt] connection failed (attempt %i)", 1)
    logger.error.assert_any_call("[mqtt] connection failed (attempt %i)", 2)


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


def test_bluetooth_protocol_ignores_invalid_json_and_non_object_requests():
    logger = MagicMock()
    agent = SesamiBluetoothAgent(logger, _make_config(), "2.3.0")
    protocol = SesamiBluetoothProtocol(agent)

    invalid_requests = [
        "{not-json",
        "123",
        "[]",
        "null",
        '"hello"',
        '{"method": "set"}',
        '{"method": "set", "params": null}',
        '{"method": "set", "params": ["door_request_state"]}',
        '{"method": "set", "params": {"door_request_state": 0}}',
        '{"method": "set", "params": {"door_request_state": 99}}',
        '{"method": "set", "params": {"door_request_state": "open"}}',
        '{"method": "set", "params": {"door_request_state": true}}',
    ]

    with patch.object(agent, "run_coroutine") as mock_run:
        for req in invalid_requests:
            protocol.process_request(req)
        protocol.process_request('{"jsonrpc": "2.0", "method": "ping"}')

    mock_run.assert_not_called()
    assert logger.warning.call_count == len(invalid_requests)


def test_bluetooth_protocol_ignores_set_request_when_mqtt_not_connected():
    logger = MagicMock()
    agent = SesamiBluetoothAgent(logger, _make_config(), "2.3.0")
    protocol = SesamiBluetoothProtocol(agent)

    with patch.object(agent, "run_coroutine") as mock_run:
        protocol.process_request('{"jsonrpc": "2.0", "method": "set", "params": {"door_request_state": 2}}')

    mock_run.assert_not_called()
    logger.warning.assert_called_once()


def test_bluetooth_protocol_publishes_valid_set_request():
    logger = MagicMock()
    agent = SesamiBluetoothAgent(logger, _make_config(), "2.3.0")
    protocol = SesamiBluetoothProtocol(agent)

    async def run_test():
        mqtt_client = MagicMock()
        mqtt_client.publish = AsyncMock()
        with patch("nuki_sesami.bluetooth.bluetooth_publish_sesami_status", new=AsyncMock()):
            agent.activate(mqtt_client)
            protocol.data_received(b'{"jsonrpc": "2.0", "method": "set", ')
            protocol.data_received(b'"params": {"door_request_state": 2}}\n')
            await asyncio.sleep(0)
            agent.deactivate()
        mqtt_client.publish.assert_awaited_once_with("sesami/12345678/request/state", DoorRequestState.open.value)

    asyncio.run(run_test())


def test_bluetooth_protocol_closes_connection_when_buffer_limit_exceeded():
    logger = MagicMock()
    agent = SesamiBluetoothAgent(logger, _make_config(), "2.3.0")
    protocol = SesamiBluetoothProtocol(agent)
    transport = MagicMock()
    transport.is_closing.return_value = False
    transport.get_extra_info.return_value = ("AA:BB:CC:DD:EE:FF", 4)
    protocol.connection_made(transport)

    chunk = b"x" * (SesamiBluetoothProtocol.MAX_BUFFER_SIZE // 2 + 1)
    protocol.data_received(chunk)
    transport.close.assert_not_called()

    protocol.data_received(chunk)
    transport.close.assert_called_once()
    assert protocol._buffer == bytearray()
    logger.warning.assert_called_once()


def test_bluetooth_protocol_handles_split_multibyte_utf8_and_invalid_utf8_lines():
    logger = MagicMock()
    agent = SesamiBluetoothAgent(logger, _make_config(), "3.0.0")
    protocol = SesamiBluetoothProtocol(agent)

    async def run_test():
        mqtt_client = MagicMock()
        mqtt_client.publish = AsyncMock()
        with patch("nuki_sesami.bluetooth.bluetooth_publish_sesami_status", new=AsyncMock()):
            agent.activate(mqtt_client)
            # Split multi-byte UTF-8 sequence (é = 0xc3 0xa9) across two chunks
            payload = (
                '{"jsonrpc": "2.0", "method": "set", "note": "café", "params": {"door_request_state": 2}}\n'.encode()
            )
            split_at = payload.index(b"\xc3") + 1
            protocol.data_received(payload[:split_at])
            protocol.data_received(payload[split_at:])
            # Invalid UTF-8 line followed by a valid request
            protocol.data_received(b"\xff\xfe\n")
            protocol.data_received(b'{"jsonrpc": "2.0", "method": "set", "params": {"door_request_state": 1}}\n')
            await asyncio.sleep(0)
            agent.deactivate()

        assert mqtt_client.publish.await_count == 2
        mqtt_client.publish.assert_any_await("sesami/12345678/request/state", DoorRequestState.open.value)
        mqtt_client.publish.assert_any_await("sesami/12345678/request/state", DoorRequestState.close.value)

    asyncio.run(run_test())

    logger.error.assert_called_once_with("[bluez] failed to decode data: %r", b"\xff\xfe")


def test_bluetooth_agent_run_coroutine_logs_unhandled_exception():
    logger = MagicMock()
    agent = SesamiBluetoothAgent(logger, _make_config(), "2.3.0")

    async def failing():
        msg = "mqtt publish failed"
        raise RuntimeError(msg)

    async def run_test():
        agent.run_coroutine(failing())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not agent._background_tasks

    asyncio.run(run_test())

    logger.error.assert_called_once()
    assert isinstance(logger.error.call_args.kwargs["exc_info"], RuntimeError)


def test_bluetooth_agent_run_coroutine_does_not_log_cancelled_task():
    logger = MagicMock()
    agent = SesamiBluetoothAgent(logger, _make_config(), "2.3.0")

    async def pending():
        await asyncio.sleep(10)

    async def run_test():
        task = agent.run_coroutine(pending())
        task.cancel()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not agent._background_tasks

    asyncio.run(run_test())

    logger.error.assert_not_called()


def test_bluetooth_build_parser(capsys):
    parser = build_parser("3.0.0")
    args = parser.parse_args(["-c", "/tmp/cfg", "--log-dir", "/tmp/logs", "-V"])
    assert args.cpath == "/tmp/cfg"
    assert args.log_dir == "/tmp/logs"
    assert args.verbose is True

    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args(["--version"])
    assert exc_info.value.code == 0
    assert capsys.readouterr().out.strip() == "3.0.0"


def test_bluetooth_activate_closes_socket_on_bind_error():
    logger = MagicMock()

    with patch("nuki_sesami.bluetooth.socket") as mock_socket:
        mock_socket.socket.return_value.bind.side_effect = OSError("address in use")
        with pytest.raises(OSError, match="address in use"):
            asyncio.run(activate(logger, _make_config(), "3.0.0"))

    mock_socket.socket.return_value.close.assert_called_once()


def test_bluetooth_activate_closes_socket_on_create_server_error():
    logger = MagicMock()

    async def run_test():
        loop = asyncio.get_running_loop()
        with (
            patch("nuki_sesami.bluetooth.socket") as mock_socket,
            patch.object(loop, "create_server", new=AsyncMock(side_effect=OSError("listen failed"))),
        ):
            with pytest.raises(OSError, match="listen failed"):
                await activate(logger, _make_config(), "3.0.0")
            mock_socket.socket.return_value.close.assert_called_once()

    asyncio.run(run_test())


def test_bluetooth_agent_deactivate_cancels_background_tasks_and_closes_protocols():
    logger = MagicMock()
    agent = SesamiBluetoothAgent(logger, _make_config(), "3.0.0")
    protocol = SesamiBluetoothProtocol(agent)
    transport = MagicMock()
    transport.is_closing.return_value = False
    transport.get_extra_info.return_value = ("AA:BB:CC:DD:EE:FF", 4)
    protocol.connection_made(transport)

    cancelled = {"status": False, "extra": False}

    async def fake_status(_agent):
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled["status"] = True
            raise

    async def extra_task():
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled["extra"] = True
            raise

    async def run_test():
        with patch("nuki_sesami.bluetooth.bluetooth_publish_sesami_status", side_effect=fake_status):
            agent.activate(MagicMock())
            agent.run_coroutine(extra_task())
            await asyncio.sleep(0)
            agent.deactivate()
            await asyncio.sleep(0)
            await asyncio.sleep(0)

    asyncio.run(run_test())

    assert cancelled == {"status": True, "extra": True}
    assert not agent._background_tasks
    transport.close.assert_called_once()


def test_bluetooth_mqtt_publish_rejects_none_request():
    logger = MagicMock()
    agent = SesamiBluetoothAgent(logger, _make_config(), "3.0.0")
    client = MagicMock()
    client.publish = AsyncMock()

    with pytest.raises(ValueError, match="door_request_state"):
        asyncio.run(mqtt_publish_sesami_request_state(client, agent, DoorRequestState.none))

    client.publish.assert_not_called()


def test_bluetooth_mqtt_receiver_tracks_online_and_battery_telemetry():
    async def messages():
        yield SimpleNamespace(topic="sesami/12345678/online", payload=b"1")
        yield SimpleNamespace(topic="nuki/12345678/connected", payload=b"true")
        yield SimpleNamespace(topic="nuki/12345678/batteryChargeState", payload=b"76")
        yield SimpleNamespace(topic="nuki/12345678/batteryCritical", payload=b"false")
        yield SimpleNamespace(topic="nuki/12345678/batteryCharging", payload=b"true")

    client = SimpleNamespace(messages=messages())
    logger = MagicMock()
    agent = SesamiBluetoothAgent(logger, _make_config(), "3.1.0")

    asyncio.run(mqtt_receiver(client, agent))

    status = agent.get_status()
    assert status["online"] is True
    assert status["nuki"] == {
        "lock": NukiLockState.undefined.value,
        "doorsensor": NukiDoorsensorState.unknown.value,
        "connected": True,
        "battery": 76,
        "battery_critical": False,
        "battery_charging": True,
    }
    logger.warning.assert_not_called()

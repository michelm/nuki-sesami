import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import aiomqtt
import pytest

from nuki_sesami.config import SesamiConfig
from nuki_sesami.controller import activate, build_parser
from nuki_sesami.logic import OpenHoldStrategy, OpenStrategy, ToggleStrategy
from nuki_sesami.state import PushbuttonLogic


def _make_config(pushbutton: PushbuttonLogic = PushbuttonLogic.openhold) -> SesamiConfig:
    return SesamiConfig.model_validate(
        {
            "nuki": {"device": "12345678"},
            "mqtt": {"host": "localhost", "port": 1883},
            "bluetooth": {"macaddr": "11:22:33:44:55:66", "channel": 4},
            "gpio": {"pushbutton": 2, "opendoor": 26, "openhold-mode": 20, "openclose-mode": 21},
            "pushbutton": pushbutton.name,
        }
    )


@pytest.mark.parametrize(
    ("logic", "expected_cls"),
    [
        (PushbuttonLogic.open, OpenStrategy),
        (PushbuttonLogic.toggle, ToggleStrategy),
        (PushbuttonLogic.openhold, OpenHoldStrategy),
    ],
)
def test_controller_activate_selects_strategy_and_subscribes(logic, expected_cls):
    subscribed: list[str] = []
    published: list[tuple[str, str, bool]] = []
    client_kwargs: list[dict[str, object]] = []

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, _exc_type, _exc, _tb):
            return False

        async def subscribe(self, topic):
            subscribed.append(topic)

        async def publish(self, topic, payload, *, retain=False):
            published.append((topic, str(payload), retain))

    async def retry_once(_logger):
        yield 1

    created_strategies: list[object] = []
    fake_door = MagicMock()
    fake_door.nuki_device = "12345678"

    def make_door(_logger, _config, _version, strategy, **_kwargs):
        created_strategies.append(strategy)
        return fake_door

    def make_client(*_a, **kw):
        client_kwargs.append(kw)
        return FakeClient()

    logger = MagicMock()
    with (
        patch("nuki_sesami.controller.ElectricDoor", side_effect=make_door),
        patch("nuki_sesami.controller.mqtt_retry_loop", side_effect=retry_once),
        patch("nuki_sesami.controller.aiomqtt.Client", side_effect=make_client),
        patch("nuki_sesami.controller.mqtt_receiver", new=AsyncMock()),
    ):
        asyncio.run(activate(logger, _make_config(logic), "2.3.0"))

    assert len(created_strategies) == 1
    assert isinstance(created_strategies[0], expected_cls)
    fake_door.activate.assert_called_once()
    assert client_kwargs[0]["tls_context"] is None
    will = client_kwargs[0]["will"]
    assert isinstance(will, aiomqtt.Will)
    assert str(will.topic) == "sesami/12345678/online"
    assert will.payload == "0"
    assert will.retain is True
    assert published == [
        ("sesami/12345678/online", "1", True),
        ("sesami/12345678/online", "0", True),
    ]
    assert subscribed == [
        "nuki/12345678/state",
        "nuki/12345678/lockAction",
        "nuki/12345678/lockActionEvent",
        "nuki/12345678/doorsensorState",
        "sesami/12345678/request/state",
    ]


def test_controller_activate_retries_on_mqtt_error():
    async def retry_attempts(_logger):
        yield 1
        yield 2
        yield 3

    class FakeClient:
        call_count = 0

        async def __aenter__(self):
            type(self).call_count += 1
            if type(self).call_count == 1:
                msg = "connect failed"
                raise aiomqtt.MqttError(msg)
            return self

        async def __aexit__(self, _exc_type, _exc, _tb):
            return False

        async def subscribe(self, _topic):
            return None

        async def publish(self, _topic, _payload, **_kwargs):
            return None

    receiver_calls = 0

    async def fake_receiver(_client, _door):
        nonlocal receiver_calls
        receiver_calls += 1
        if receiver_calls == 1:
            msg = "connection lost"
            raise aiomqtt.MqttError(msg)

    fake_door = MagicMock()
    fake_door.nuki_device = "12345678"
    logger = MagicMock()

    with (
        patch("nuki_sesami.controller.ElectricDoor", return_value=fake_door),
        patch("nuki_sesami.controller.mqtt_retry_loop", side_effect=retry_attempts),
        patch("nuki_sesami.controller.aiomqtt.Client", side_effect=lambda *_a, **_kw: FakeClient()),
        patch("nuki_sesami.controller.mqtt_receiver", side_effect=fake_receiver),
    ):
        asyncio.run(activate(logger, _make_config(), "2.3.0"))

    assert receiver_calls == 2
    assert fake_door.clear_mqtt.call_count == 2
    fake_door.deactivate.assert_called_once()
    assert logger.error.call_count == 2
    logger.error.assert_any_call("[mqtt] connection failed (attempt %i)", 1)
    logger.error.assert_any_call("[mqtt] connection failed (attempt %i)", 2)


def test_controller_activate_propagates_non_mqtt_error():
    async def retry_once(_logger):
        yield 1

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, _exc_type, _exc, _tb):
            return False

        async def subscribe(self, _topic):
            return None

        async def publish(self, _topic, _payload, **_kwargs):
            return None

    async def failing_receiver(_client, _door):
        msg = "unexpected failure"
        raise RuntimeError(msg)

    fake_door = MagicMock()
    fake_door.nuki_device = "12345678"
    logger = MagicMock()

    with (
        patch("nuki_sesami.controller.ElectricDoor", return_value=fake_door),
        patch("nuki_sesami.controller.mqtt_retry_loop", side_effect=retry_once),
        patch("nuki_sesami.controller.aiomqtt.Client", side_effect=lambda *_a, **_kw: FakeClient()),
        patch("nuki_sesami.controller.mqtt_receiver", side_effect=failing_receiver),
        pytest.raises(RuntimeError, match="unexpected failure"),
    ):
        asyncio.run(activate(logger, _make_config(), "2.3.0"))

    fake_door.clear_mqtt.assert_called_once()
    fake_door.deactivate.assert_called_once()
    logger.error.assert_not_called()


def test_controller_build_parser(capsys):
    parser = build_parser("3.0.0")
    args = parser.parse_args(["-c", "/tmp/cfg", "--log-dir", "/tmp/logs", "-V"])
    assert args.cpath == "/tmp/cfg"
    assert args.log_dir == "/tmp/logs"
    assert args.verbose is True

    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args(["--version"])
    assert exc_info.value.code == 0
    assert capsys.readouterr().out.strip() == "3.0.0"

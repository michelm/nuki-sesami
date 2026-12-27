import asyncio
import base64
import json
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiomqtt
import pytest
from aiohttp.test_utils import TestClient, TestServer

from nuki_sesami.config import SesamiConfig
from nuki_sesami.lock import NukiDoorsensorState, NukiLockState
from nuki_sesami.state import DoorMode, DoorRequestState, DoorState, PushbuttonLogic
from nuki_sesami.web.auth import (
    WebAuthConfig,
    create_web_auth_record,
    load_web_auth,
    parse_basic_auth_header,
)
from nuki_sesami.web.server import (
    MAX_SSE_CLIENTS,
    AuthRateLimiter,
    SesamiWebAgent,
    _apply_mqtt_message,
    _parse_door_request,
    build_parser,
    create_app,
    mqtt_receiver,
    mqtt_worker,
)


def _basic_auth_header(username: str, password: str) -> dict[str, str]:
    token = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
    return {"Authorization": f"Basic {token}"}


def _make_config() -> SesamiConfig:
    return SesamiConfig.model_validate(
        {
            "nuki": {"device": "3807B7EC"},
            "mqtt": {"host": "localhost", "port": 1883, "username": "sesami", "password": "secret"},
            "bluetooth": {"macaddr": "B8:27:EB:B9:2A:F0", "channel": 4},
            "gpio": {"pushbutton": 2, "opendoor": 26, "openhold-mode": 20, "openclose-mode": 21},
            "pushbutton": PushbuttonLogic.openhold.name,
        }
    )


def test_web_auth_roundtrip_and_verification(tmp_path):
    assert load_web_auth(str(tmp_path)) is None

    record = create_web_auth_record("admin", "s3cr3t!")
    auth_file = tmp_path / "web-auth.json"
    auth_file.write_text(json.dumps(record))

    loaded = load_web_auth(str(tmp_path))
    assert isinstance(loaded, WebAuthConfig)
    assert loaded.verify("admin", "s3cr3t!") is True
    assert loaded.verify("admin", "wrong") is False
    assert loaded.verify("other", "s3cr3t!") is False


def test_load_web_auth_invalid_files(tmp_path):
    auth_file = tmp_path / "web-auth.json"

    auth_file.write_text(json.dumps({"algorithm": "md5", "username": "a", "salt": "aa", "hash": "bb"}))
    with pytest.raises(ValueError, match="Unsupported web-auth algorithm"):
        load_web_auth(str(tmp_path))

    auth_file.write_text(json.dumps({"algorithm": "scrypt", "username": "a", "salt": "!!!", "hash": "bb"}))
    with pytest.raises(ValueError, match="malformed base64"):
        load_web_auth(str(tmp_path))


def test_parse_basic_auth_header():
    assert parse_basic_auth_header(None) is None
    assert parse_basic_auth_header("Bearer abc") is None
    assert parse_basic_auth_header("Basic not-valid-b64!!!") is None
    no_colon = base64.b64encode(b"justuser").decode("ascii")
    assert parse_basic_auth_header(f"Basic {no_colon}") is None
    valid = base64.b64encode(b"alice:p:a:s:s").decode("ascii")
    assert parse_basic_auth_header(f"Basic {valid}") == ("alice", "p:a:s:s")


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"door_request_state": 1}, DoorRequestState.close),
        ({"door_request_state": 2}, DoorRequestState.open),
        ({"door_request_state": 3}, DoorRequestState.openhold),
        ({"door_request_state": "close"}, DoorRequestState.close),
        ({"door_request_state": "OPEN"}, DoorRequestState.open),
        ({"door_request_state": " openhold "}, DoorRequestState.openhold),
    ],
)
def test_parse_door_request_valid(payload, expected):
    assert _parse_door_request(payload) == expected


@pytest.mark.parametrize(
    "payload",
    [
        "not-a-dict",
        {},
        {"door_request_state": 0},
        {"door_request_state": "none"},
        {"door_request_state": 99},
        {"door_request_state": "invalid"},
        {"door_request_state": True},
        {"door_request_state": None},
    ],
)
def test_parse_door_request_invalid(payload):
    with pytest.raises((TypeError, ValueError), match="door_request_state"):
        _parse_door_request(payload)


def test_apply_mqtt_message_updates_agent_status():
    logger = MagicMock()
    agent = SesamiWebAgent(logger, "3807B7EC", "2.3.0")
    device = "3807B7EC"

    _apply_mqtt_message(agent, device, f"nuki/{device}/state", str(NukiLockState.locked.value))
    _apply_mqtt_message(agent, device, f"nuki/{device}/doorsensorState", str(NukiDoorsensorState.door_closed.value))
    _apply_mqtt_message(agent, device, f"sesami/{device}/state", str(DoorState.openhold.value))
    _apply_mqtt_message(agent, device, f"sesami/{device}/mode", str(DoorMode.openhold.value))
    _apply_mqtt_message(agent, device, f"sesami/{device}/relay/openclose", "0")
    _apply_mqtt_message(agent, device, f"sesami/{device}/relay/openhold", "1")
    _apply_mqtt_message(agent, device, f"sesami/{device}/relay/opendoor", "1")
    _apply_mqtt_message(agent, device, f"sesami/{device}/version", "2.4.0")

    status = agent.get_status()
    assert status == {
        "connected": False,
        "nuki": {
            "lock": NukiLockState.locked.value,
            "lock_name": "locked",
            "doorsensor": NukiDoorsensorState.door_closed.value,
            "doorsensor_name": "door_closed",
        },
        "door": {
            "state": DoorState.openhold.value,
            "state_name": "openhold",
            "mode": DoorMode.openhold.value,
            "mode_name": "openhold",
        },
        "relay": {
            "openclose": False,
            "openhold": True,
            "opendoor": True,
        },
        "version": "2.4.0",
    }


def test_index_and_status_endpoints_with_basic_auth(tmp_path):
    record = create_web_auth_record("sesami", "doorpass")
    (tmp_path / "web-auth.json").write_text(json.dumps(record))
    auth = load_web_auth(str(tmp_path))

    async def run_test():
        logger = MagicMock()
        agent = SesamiWebAgent(logger, "3807B7EC", "2.3.0")
        mqtt_client = MagicMock()
        agent.activate(mqtt_client)
        app = create_app(agent, auth=auth, start_mqtt=False)

        async with TestClient(TestServer(app)) as client:
            # Missing credentials -> 401
            resp = await client.get("/api/status")
            assert resp.status == 401
            assert resp.headers["WWW-Authenticate"] == 'Basic realm="Nuki Sesami"'

            # Wrong credentials -> 401
            resp = await client.get("/api/status", headers=_basic_auth_header("sesami", "wrong"))
            assert resp.status == 401

            # Valid credentials -> 200
            headers = _basic_auth_header("sesami", "doorpass")
            resp = await client.get("/", headers=headers)
            assert resp.status == 200
            body = await resp.text()
            assert "Nuki Sesami" in body
            assert "/api/events" in body

            resp = await client.get("/api/status", headers=headers)
            assert resp.status == 200
            data = await resp.json()
            assert data["connected"] is True
            assert data["version"] == "2.3.0"

    asyncio.run(run_test())


def test_door_command_publish_validation_and_rate_limit():
    async def run_test():
        logger = MagicMock()
        agent = SesamiWebAgent(logger, "3807B7EC", "2.3.0", command_cooldown=60.0)
        mqtt_client = MagicMock()
        mqtt_client.publish = AsyncMock()
        app = create_app(agent, start_mqtt=False)

        async with TestClient(TestServer(app)) as client:
            # MQTT disconnected -> 503
            resp = await client.post("/api/door", json={"door_request_state": "open"})
            assert resp.status == 503

            # Connect MQTT
            agent.activate(mqtt_client)

            # Invalid JSON -> 400
            resp = await client.post("/api/door", data="not json", headers={"Content-Type": "application/json"})
            assert resp.status == 400

            # Invalid action -> 400
            resp = await client.post("/api/door", json={"door_request_state": 0})
            assert resp.status == 400

            # Valid action -> 202 and MQTT publish
            resp = await client.post("/api/door", json={"door_request_state": "openhold"})
            assert resp.status == 202
            data = await resp.json()
            assert data == {"accepted": True, "door_request_state": 3, "door_request_name": "openhold"}
            mqtt_client.publish.assert_awaited_once_with("sesami/3807B7EC/request/state", 3)

            # Immediate second command -> 429 rate limited
            resp = await client.post("/api/door", json={"door_request_state": "close"})
            assert resp.status == 429
            assert mqtt_client.publish.await_count == 1

    asyncio.run(run_test())


def test_sse_events_streams_initial_and_live_updates():
    async def run_test():
        logger = MagicMock()
        agent = SesamiWebAgent(logger, "3807B7EC", "2.3.0")
        app = create_app(agent, start_mqtt=False, keepalive_interval=0.05)

        async with TestClient(TestServer(app)) as client:
            resp = await client.get("/api/events")
            assert resp.status == 200
            assert resp.headers["Content-Type"].startswith("text/event-stream")

            # Read initial status event
            event_line = await resp.content.readline()
            data_line = await resp.content.readline()
            blank_line = await resp.content.readline()
            assert event_line == b"event: status\n"
            assert blank_line == b"\n"
            initial = json.loads(data_line.decode().removeprefix("data: "))
            assert initial["door"]["state_name"] == "closed"

            # Trigger a live state update
            agent.door_state = DoorState.openhold

            event_line = await resp.content.readline()
            data_line = await resp.content.readline()
            blank_line = await resp.content.readline()
            assert event_line == b"event: status\n"
            assert blank_line == b"\n"
            updated = json.loads(data_line.decode().removeprefix("data: "))
            assert updated["door"]["state_name"] == "openhold"

            # Verify keepalive fires after timeout
            keepalive_line = await resp.content.readline()
            assert keepalive_line == b": keepalive\n"

            resp.close()

    asyncio.run(run_test())


def test_sse_events_rejects_when_max_clients_reached():
    async def run_test():
        logger = MagicMock()
        agent = SesamiWebAgent(logger, "3807B7EC", "2.3.0")
        queues = [agent.subscribe() for _ in range(MAX_SSE_CLIENTS)]
        app = create_app(agent, start_mqtt=False)

        try:
            async with TestClient(TestServer(app)) as client:
                resp = await client.get("/api/events")
                assert resp.status == 503
        finally:
            for q in queues:
                agent.unsubscribe(q)

    asyncio.run(run_test())


def test_mqtt_receiver_ignores_bad_payloads():
    class FakeClient:
        def __init__(self, msgs):
            self.messages = self._iter(msgs)

        async def _iter(self, msgs):
            for msg in msgs:
                yield msg

    async def run_test():
        logger = MagicMock()
        agent = SesamiWebAgent(logger, "3807B7EC", "2.3.0")
        msgs = [
            SimpleNamespace(topic="nuki/3807B7EC/state", payload=b"\xff\xfe"),
            SimpleNamespace(topic="nuki/3807B7EC/state", payload=b"not-an-int"),
            SimpleNamespace(topic="sesami/3807B7EC/state", payload=b"2"),
        ]
        await mqtt_receiver(FakeClient(msgs), agent)

        assert agent.door_state == DoorState.openhold
        assert logger.warning.call_count == 2

    asyncio.run(run_test())


def test_mqtt_worker_subscribes_and_clears_on_disconnect():
    class FakeMqttContext:
        def __init__(self):
            self.subscribed: list[str] = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def subscribe(self, topic: str):
            self.subscribed.append(topic)

    async def run_test():
        logger = MagicMock()
        agent = SesamiWebAgent(logger, "3807B7EC", "2.3.0")
        config = _make_config()
        fake_client = FakeMqttContext()

        async def fake_retry_loop(_logger):
            yield 1

        async def fake_receiver(_client, a):
            assert a.connected is True
            err_msg = "lost broker"
            raise aiomqtt.MqttError(err_msg)

        with (
            patch("nuki_sesami.web.server.mqtt_retry_loop", side_effect=fake_retry_loop),
            patch("nuki_sesami.web.server.aiomqtt.Client", return_value=fake_client),
            patch("nuki_sesami.web.server.mqtt_receiver", side_effect=fake_receiver),
        ):
            await mqtt_worker(agent, config)

        assert agent.connected is False
        assert "sesami/3807B7EC/version" in fake_client.subscribed
        assert "nuki/3807B7EC/state" in fake_client.subscribed
        logger.error.assert_called_once_with("[mqtt] connection failed (attempt %i)", 1)

    asyncio.run(run_test())


def test_web_build_parser(capsys):
    parser = build_parser("3.0.0")
    args = parser.parse_args(["-c", "/tmp/cfg", "--log-dir", "/tmp/logs", "-H", "0.0.0.0", "-p", "8088", "-V"])
    assert args.cpath == "/tmp/cfg"
    assert args.log_dir == "/tmp/logs"
    assert args.host == "0.0.0.0"
    assert args.port == 8088
    assert args.verbose is True

    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args(["--version"])
    assert exc_info.value.code == 0
    assert capsys.readouterr().out.strip() == "3.0.0"


def test_index_html_handles_terminal_sse_close():
    async def run_test():
        agent = SesamiWebAgent(MagicMock(), "3807B7EC", "3.0.0")
        app = create_app(agent, start_mqtt=False)
        async with TestClient(TestServer(app)) as client:
            resp = await client.get("/")
            assert resp.status == 200
            html = await resp.text()
            assert "EventSource.CLOSED" in html
            assert "Disconnected" in html
            assert "handleStreamClosed" in html
            assert "scheduleReconnect" in html

    asyncio.run(run_test())


def test_index_html_button_matches_android_app_state_machine():
    async def run_test():
        agent = SesamiWebAgent(MagicMock(), "3807B7EC", "3.0.0")
        app = create_app(agent, start_mqtt=False)
        async with TestClient(TestServer(app)) as client:
            resp = await client.get("/")
            assert resp.status == 200
            html = await resp.text()
            assert 'id="action-btn" class="action-btn" type="button" disabled>---</button>' in html
            assert "function doorActionForState(doorState)" in html
            assert 'els.actionBtn.textContent = "open";' in html
            assert 'els.actionBtn.textContent = "close";' in html
            assert 'els.actionBtn.textContent = "---";' in html
            assert "Open Door" not in html
            assert "Open & Hold" not in html
            assert "Close Door" not in html
            assert "Opening..." not in html

    asyncio.run(run_test())


def test_basic_auth_middleware_runs_verify_off_event_loop_thread(tmp_path):
    record = create_web_auth_record("sesami", "doorpass")
    (tmp_path / "web-auth.json").write_text(json.dumps(record))
    auth = load_web_auth(str(tmp_path))
    assert auth is not None

    verify_threads: list[int] = []
    real_verify = auth.verify

    def spy_verify(username: str, password: str) -> bool:
        verify_threads.append(threading.get_ident())
        return real_verify(username, password)

    async def run_test():
        loop_thread = threading.get_ident()
        agent = SesamiWebAgent(MagicMock(), "3807B7EC", "3.0.0")
        app = create_app(agent, auth=auth, start_mqtt=False)
        headers = _basic_auth_header("sesami", "doorpass")

        with patch.object(WebAuthConfig, "verify", side_effect=spy_verify):
            async with TestClient(TestServer(app)) as client:
                resp = await client.get("/api/status", headers=headers)
                assert resp.status == 200

        assert len(verify_threads) == 1
        assert verify_threads[0] != loop_thread

    asyncio.run(run_test())


@pytest.mark.parametrize("bad_n", [0, 1, 3, 1000, -16])
def test_load_web_auth_rejects_invalid_scrypt_n(tmp_path, bad_n):
    record = create_web_auth_record("sesami", "doorpass")
    record["n"] = bad_n
    (tmp_path / "web-auth.json").write_text(json.dumps(record))

    with pytest.raises(ValueError, match="invalid scrypt parameters"):
        load_web_auth(str(tmp_path))


def test_load_web_auth_rejects_bool_scrypt_n(tmp_path):
    record = create_web_auth_record("sesami", "doorpass")
    record["n"] = True
    (tmp_path / "web-auth.json").write_text(json.dumps(record))

    with pytest.raises(TypeError, match="scrypt parameters must be integers"):
        load_web_auth(str(tmp_path))


def test_door_endpoint_requires_json_content_type():
    async def run_test():
        agent = SesamiWebAgent(MagicMock(), "3807B7EC", "3.0.0", command_cooldown=0.0)
        mqtt_client = MagicMock()
        mqtt_client.publish = AsyncMock()
        agent.activate(mqtt_client)
        app = create_app(agent, start_mqtt=False)

        async with TestClient(TestServer(app)) as client:
            resp = await client.post(
                "/api/door",
                data='{"door_request_state": 2}',
                headers={"Content-Type": "text/plain"},
            )
            assert resp.status == 415
            mqtt_client.publish.assert_not_called()

            resp = await client.post(
                "/api/door",
                data='{"door_request_state": 2}',
                headers={"Content-Type": "application/json; charset=utf-8"},
            )
            assert resp.status == 202
            mqtt_client.publish.assert_awaited_once_with("sesami/3807B7EC/request/state", 2)

    asyncio.run(run_test())


def test_basic_auth_rate_limiting_blocks_brute_force_and_preserves_initial_prompt(tmp_path):
    record = create_web_auth_record("sesami", "doorpass")
    (tmp_path / "web-auth.json").write_text(json.dumps(record))
    auth = load_web_auth(str(tmp_path))
    assert auth is not None

    async def run_test():
        logger = MagicMock()
        agent = SesamiWebAgent(logger, "3807B7EC", "3.0.0")
        app = create_app(agent, auth=auth, start_mqtt=False, auth_max_failures=2, auth_failure_window=60.0)

        async with TestClient(TestServer(app)) as client:
            # Missing Authorization header must not consume failure budget
            for _ in range(3):
                resp = await client.get("/api/status")
                assert resp.status == 401

            # Two failed attempts -> 401
            bad_headers = _basic_auth_header("sesami", "wrong")
            assert (await client.get("/api/status", headers=bad_headers)).status == 401
            assert (await client.get("/api/status", headers=bad_headers)).status == 401

            # Third attempt -> 429 before invoking scrypt verify
            with patch.object(WebAuthConfig, "verify") as mock_verify:
                resp = await client.get("/api/status", headers=bad_headers)
                assert resp.status == 429
                assert int(resp.headers["Retry-After"]) >= 1
                mock_verify.assert_not_called()

        logger.warning.assert_called()

    asyncio.run(run_test())


def test_auth_rate_limiter_window_expiry_reset_and_ip_cap():
    limiter = AuthRateLimiter(max_failures=2, window_seconds=10.0, max_tracked_ips=2)

    limiter.record_failure("10.0.0.1", now=100.0)
    assert limiter.retry_after("10.0.0.1", now=101.0) is None
    limiter.record_failure("10.0.0.1", now=102.0)
    assert limiter.retry_after("10.0.0.1", now=103.0) is not None

    # Expires after window passes
    assert limiter.retry_after("10.0.0.1", now=111.0) is None

    # Reset clears failures immediately
    limiter.record_failure("10.0.0.2", now=200.0)
    limiter.record_failure("10.0.0.2", now=201.0)
    assert limiter.retry_after("10.0.0.2", now=202.0) is not None
    limiter.reset("10.0.0.2")
    assert limiter.retry_after("10.0.0.2", now=202.0) is None

    # Caps tracked IPs
    limiter.record_failure("10.0.0.10", now=300.0)
    limiter.record_failure("10.0.0.11", now=300.0)
    limiter.record_failure("10.0.0.12", now=300.0)
    assert len(limiter._failures) == 2


def test_apply_mqtt_message_tracks_online_lock_connected_and_battery():
    logger = MagicMock()
    agent = SesamiWebAgent(logger, "3807B7EC", "3.1.0")
    device = "3807B7EC"

    _apply_mqtt_message(agent, device, f"sesami/{device}/online", "1")
    _apply_mqtt_message(agent, device, f"nuki/{device}/connected", "true")
    _apply_mqtt_message(agent, device, f"nuki/{device}/batteryChargeState", "82")
    _apply_mqtt_message(agent, device, f"nuki/{device}/batteryCritical", "false")
    _apply_mqtt_message(agent, device, f"nuki/{device}/batteryCharging", "true")

    status = agent.get_status()
    assert status["online"] is True
    nuki = status["nuki"]
    assert isinstance(nuki, dict)
    assert nuki["connected"] is True
    assert nuki["battery"] == 82
    assert nuki["battery_critical"] is False
    assert nuki["battery_charging"] is True


def test_history_endpoint_records_transitions_and_caps_ring_buffer():
    async def run_test():
        agent = SesamiWebAgent(MagicMock(), "3807B7EC", "3.1.0", command_cooldown=0.0)
        mqtt_client = MagicMock()
        mqtt_client.publish = AsyncMock()
        agent.activate(mqtt_client)
        app = create_app(agent, start_mqtt=False)

        agent.door_state = DoorState.opened
        agent.door_state = DoorState.opened  # duplicate must not record twice
        agent.nuki_lock = NukiLockState.unlatched
        agent.controller_online = True
        agent.nuki_connected = False

        async with TestClient(TestServer(app)) as client:
            resp = await client.post("/api/door", json={"door_request_state": "openhold"})
            assert resp.status == 202

            hist_resp = await client.get("/api/history")
            assert hist_resp.status == 200
            data = await hist_resp.json()
            events = data["events"]
            assert len(events) == 5
            # Newest first
            assert events[0]["category"] == "command"
            assert events[0]["event"] == "openhold"
            assert events[1]["category"] == "lock_link"
            assert events[1]["event"] == "offline"
            assert events[2]["category"] == "controller"
            assert events[2]["event"] == "online"
            assert events[3]["category"] == "lock"
            assert events[3]["event"] == "unlatched"
            assert events[4]["category"] == "door"
            assert events[4]["detail"] == "closed -> opened"

        # Ring buffer caps at 50 events
        for i in range(60):
            agent.door_state = DoorState.closed if i % 2 == 0 else DoorState.opened
        assert len(agent.get_history()) == 50

    asyncio.run(run_test())


def test_pwa_manifest_and_icon_endpoints():
    async def run_test():
        agent = SesamiWebAgent(MagicMock(), "3807B7EC", "3.1.0")
        app = create_app(agent, start_mqtt=False)
        async with TestClient(TestServer(app)) as client:
            manifest_resp = await client.get("/manifest.json")
            assert manifest_resp.status == 200
            assert "application/manifest+json" in manifest_resp.headers["Content-Type"]
            manifest = await manifest_resp.json()
            assert manifest["name"] == "Nuki Sesami"
            assert manifest["display"] == "standalone"
            assert manifest["icons"][0]["src"] == "/icon.svg"

            icon_resp = await client.get("/icon.svg")
            assert icon_resp.status == 200
            assert "image/svg+xml" in icon_resp.headers["Content-Type"]
            svg = await icon_resp.text()
            assert "<svg" in svg
            assert "#2563EB" in svg

            html_resp = await client.get("/")
            html = await html_resp.text()
            assert 'href="/manifest.json"' in html
            assert 'href="/icon.svg"' in html
            assert 'id="history-card"' in html
            assert 'id="pair-card"' in html

    asyncio.run(run_test())


def test_provisioning_endpoints_serve_deep_link_and_svg_qr(tmp_path):
    record = create_web_auth_record("sesami", "doorpass")
    (tmp_path / "web-auth.json").write_text(json.dumps(record))
    auth = load_web_auth(str(tmp_path))

    async def run_test():
        agent = SesamiWebAgent(MagicMock(), "3807B7EC", "3.1.0")
        cfg = _make_config()
        app = create_app(agent, config=cfg, auth=auth, start_mqtt=False)
        headers = _basic_auth_header("sesami", "doorpass")

        async with TestClient(TestServer(app)) as client:
            # Protected by Basic Auth
            assert (await client.get("/api/provisioning")).status == 401
            assert (await client.get("/api/provisioning/qr.svg")).status == 401

            resp = await client.get("/api/provisioning", headers=headers)
            assert resp.status == 200
            data = await resp.json()
            assert data["uri"].startswith("nuki-sesami://configure?")
            assert "device=3807B7EC" in data["uri"]
            assert "secret" not in data["uri"]
            assert data["qr_svg_url"] == "/api/provisioning/qr.svg"

            qr_resp = await client.get("/api/provisioning/qr.svg", headers=headers)
            assert qr_resp.status == 200
            assert "image/svg+xml" in qr_resp.headers["Content-Type"]
            svg = await qr_resp.text()
            assert svg.startswith("<svg")
            assert "</svg>" in svg

    asyncio.run(run_test())


def test_provisioning_endpoints_return_404_when_config_absent():
    async def run_test():
        agent = SesamiWebAgent(MagicMock(), "3807B7EC", "3.1.0")
        app = create_app(agent, config=None, start_mqtt=False)

        async with TestClient(TestServer(app)) as client:
            assert (await client.get("/api/provisioning")).status == 404
            assert (await client.get("/api/provisioning/qr.svg")).status == 404

    asyncio.run(run_test())

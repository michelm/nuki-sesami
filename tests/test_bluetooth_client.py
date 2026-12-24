import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from nuki_sesami.bluetooth_client import (
    STATUS_TIMEOUT_SECONDS,
    build_parser,
    main,
    receive_status,
    send_door_request,
    send_requests,
    sesami_bluetooth_client,
)
from nuki_sesami.state import DoorRequestState


def _status_line(version: str = "3.0.1", door_state: int = 0) -> str:
    return json.dumps(
        {
            "jsonrpc": "2.0",
            "method": "status",
            "params": {
                "nuki": {"lock": 1, "doorsensor": 2},
                "door": {"state": door_state, "mode": 0},
                "relay": {"openclose": True, "openhold": False, "opendoor": False},
                "version": version,
            },
        },
        ensure_ascii=False,
    )


def _status_bytes(version: str = "3.0.1", door_state: int = 0) -> bytes:
    return (_status_line(version=version, door_state=door_state) + "\n").encode("utf-8")


def test_send_door_request_writes_jsonrpc_message():
    writer = MagicMock()
    writer.drain = AsyncMock()
    logger = MagicMock()

    asyncio.run(send_door_request(writer, DoorRequestState.openhold, "AA:BB:CC:DD:EE:FF", 4, logger))

    writer.write.assert_called_once()
    raw = writer.write.call_args.args[0]
    assert raw.endswith(b"\n")
    assert json.loads(raw.decode()) == {
        "jsonrpc": "2.0",
        "method": "set",
        "params": {"door_request_state": DoorRequestState.openhold.value},
    }
    writer.drain.assert_awaited_once()


def test_send_door_request_rejects_none():
    writer = MagicMock()
    writer.drain = AsyncMock()
    logger = MagicMock()

    with pytest.raises(ValueError, match="door_request_state"):
        asyncio.run(send_door_request(writer, DoorRequestState.none, "AA:BB:CC:DD:EE:FF", 4, logger))

    writer.write.assert_not_called()


def test_receive_status_respects_maxrecv():
    line1 = _status_line("3.0.1", 0)
    reader = MagicMock()
    reader.readline = AsyncMock(
        side_effect=[_status_bytes("3.0.1", 0), _status_bytes("3.0.1", 1), _status_bytes("3.0.1", 2)]
    )
    logger = MagicMock()

    asyncio.run(receive_status(reader, logger, "AA:BB:CC:DD:EE:FF", 4, maxrecv=2))

    assert reader.readline.await_count == 2
    assert logger.info.call_count == 2
    logger.info.assert_any_call("recv[%s, ch=%i] status(%s)", "AA:BB:CC:DD:EE:FF", 4, line1)


@pytest.mark.parametrize("maxrecv", [0, -1])
def test_receive_status_stops_on_eof_with_non_positive_maxrecv(maxrecv):
    reader = MagicMock()
    reader.readline = AsyncMock(side_effect=[_status_bytes("3.0.1", 0), _status_bytes("3.0.1", 1), b""])
    logger = MagicMock()

    asyncio.run(receive_status(reader, logger, "AA:BB:CC:DD:EE:FF", 4, maxrecv=maxrecv))

    assert reader.readline.await_count == 3
    assert logger.info.call_count == 2


def test_receive_status_frames_chunked_and_coalesced_lines_with_stream_reader():
    async def run_test():
        reader = asyncio.StreamReader()
        line1 = _status_line("3.1.0-café", 0)
        line2 = _status_line("3.1.0", 2)
        msg1 = (line1 + "\n").encode("utf-8")
        split_at = msg1.index(b"\xc3") + 1
        # Feed split multi-byte UTF-8, invalid UTF-8 line, malformed/non-status frames, and two coalesced lines
        reader.feed_data(msg1[:split_at])
        reader.feed_data(
            msg1[split_at:]
            + b"\xff\xfe\n"
            + b"{not-json\n"
            + b'{"jsonrpc": "2.0", "method": "unknown"}\n'
            + (line2 + "\n").encode("utf-8")
            + _status_bytes("3.1.0", 1)
        )
        reader.feed_eof()

        logger = MagicMock()
        await receive_status(reader, logger, "AA:BB:CC:DD:EE:FF", 4, maxrecv=2)

        assert logger.info.call_count == 2
        logger.info.assert_any_call("recv[%s, ch=%i] status(%s)", "AA:BB:CC:DD:EE:FF", 4, line1)
        logger.info.assert_any_call("recv[%s, ch=%i] status(%s)", "AA:BB:CC:DD:EE:FF", 4, line2)
        assert logger.warning.call_count == 3

    asyncio.run(run_test())


def test_receive_status_times_out_when_no_valid_status_arrives():
    async def run_test():
        reader = asyncio.StreamReader()
        logger = MagicMock()

        with pytest.raises(TimeoutError, match="status timeout"):
            await receive_status(reader, logger, "AA:BB:CC:DD:EE:FF", 4, maxrecv=0, status_timeout=0.05)

        logger.warning.assert_called_once()

    assert STATUS_TIMEOUT_SECONDS == 15.0
    asyncio.run(run_test())


def test_receive_status_stays_alive_on_periodic_valid_status_then_times_out():
    async def run_test():
        reader = asyncio.StreamReader()
        logger = MagicMock()

        async def feeder():
            for i in range(4):
                await asyncio.sleep(0.03)
                reader.feed_data(_status_bytes("3.0.2", i % 3))

        feeder_task = asyncio.create_task(feeder())
        try:
            with pytest.raises(TimeoutError, match="status timeout"):
                await receive_status(reader, logger, "AA:BB:CC:DD:EE:FF", 4, maxrecv=0, status_timeout=0.08)
        finally:
            await feeder_task

        assert logger.info.call_count == 4
        logger.warning.assert_called_once()

    asyncio.run(run_test())


def test_receive_status_invalid_frames_do_not_reset_stale_timeout():
    async def run_test():
        reader = asyncio.StreamReader()
        logger = MagicMock()

        async def noise_feeder():
            for _ in range(5):
                await asyncio.sleep(0.02)
                reader.feed_data(b'{"jsonrpc": "2.0", "method": "unknown"}\n')

        feeder_task = asyncio.create_task(noise_feeder())
        try:
            with pytest.raises(TimeoutError, match="status timeout"):
                await receive_status(reader, logger, "AA:BB:CC:DD:EE:FF", 4, maxrecv=0, status_timeout=0.06)
        finally:
            feeder_task.cancel()
            await asyncio.gather(feeder_task, return_exceptions=True)

        assert logger.info.call_count == 0
        assert logger.warning.call_count >= 1

    asyncio.run(run_test())


def test_send_requests_sleeps_after_close():
    writer = MagicMock()
    writer.drain = AsyncMock()
    logger = MagicMock()
    sleeps: list[float] = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 3:
            raise asyncio.CancelledError

    with (
        patch("nuki_sesami.bluetooth_client.asyncio.sleep", side_effect=fake_sleep),
        pytest.raises(asyncio.CancelledError),
    ):
        asyncio.run(send_requests(writer, logger, "AA:BB:CC:DD:EE:FF", 4))

    assert sleeps == [20, 30, 20]
    assert writer.write.call_count == 3


def test_sesami_bluetooth_client_sends_request_and_cleans_up():
    logger = MagicMock()
    reader = MagicMock()

    async def fake_readline():
        await asyncio.sleep(0)
        return _status_bytes("3.0.1", 0)

    reader.readline = AsyncMock(side_effect=fake_readline)
    writer = MagicMock()
    writer.drain = AsyncMock()
    writer.wait_closed = AsyncMock()

    with (
        patch("nuki_sesami.bluetooth_client.socket") as mock_socket,
        patch(
            "nuki_sesami.bluetooth_client.asyncio.open_connection",
            new=AsyncMock(return_value=(reader, writer)),
        ),
    ):
        asyncio.run(
            sesami_bluetooth_client(
                logger, "AA:BB:CC:DD:EE:FF", 4, DoorRequestState.open.value, test_requests=False, maxrecv=1
            )
        )

    mock_socket.socket.return_value.connect.assert_called_once_with(("AA:BB:CC:DD:EE:FF", 4))
    writer.write.assert_called_once()
    assert json.loads(writer.write.call_args.args[0].decode()) == {
        "jsonrpc": "2.0",
        "method": "set",
        "params": {"door_request_state": DoorRequestState.open.value},
    }
    writer.close.assert_called_once()
    writer.wait_closed.assert_awaited_once()


def test_sesami_bluetooth_client_cancels_test_requests_task_on_exit():
    logger = MagicMock()
    reader = MagicMock()

    async def fake_readline():
        await asyncio.sleep(0)
        return _status_bytes("3.0.1", 0)

    reader.readline = AsyncMock(side_effect=fake_readline)
    writer = MagicMock()
    writer.drain = AsyncMock()
    writer.wait_closed = AsyncMock()
    requests_cancelled = False

    async def fake_requests(_writer, _logger, _addr, _channel):
        nonlocal requests_cancelled
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            requests_cancelled = True
            raise

    with (
        patch("nuki_sesami.bluetooth_client.socket"),
        patch(
            "nuki_sesami.bluetooth_client.asyncio.open_connection",
            new=AsyncMock(return_value=(reader, writer)),
        ),
        patch("nuki_sesami.bluetooth_client.send_requests", side_effect=fake_requests),
    ):
        asyncio.run(
            sesami_bluetooth_client(logger, "AA:BB:CC:DD:EE:FF", 4, request=None, test_requests=True, maxrecv=1)
        )

    assert requests_cancelled
    writer.close.assert_called_once()
    writer.wait_closed.assert_awaited_once()


def test_sesami_bluetooth_client_maxrecv_zero_receives_until_eof():
    logger = MagicMock()
    reader = MagicMock()
    reader.readline = AsyncMock(side_effect=[_status_bytes("3.0.1", 0), _status_bytes("3.0.1", 1), b""])
    writer = MagicMock()
    writer.drain = AsyncMock()
    writer.wait_closed = AsyncMock()

    with (
        patch("nuki_sesami.bluetooth_client.socket"),
        patch(
            "nuki_sesami.bluetooth_client.asyncio.open_connection",
            new=AsyncMock(return_value=(reader, writer)),
        ),
    ):
        asyncio.run(
            sesami_bluetooth_client(
                logger, "AA:BB:CC:DD:EE:FF", 4, DoorRequestState.close.value, test_requests=False, maxrecv=0
            )
        )

    writer.write.assert_called_once()
    assert json.loads(writer.write.call_args.args[0].decode())["params"]["door_request_state"] == (
        DoorRequestState.close.value
    )
    assert reader.readline.await_count == 3
    writer.close.assert_called_once()
    writer.wait_closed.assert_awaited_once()


def test_sesami_bluetooth_client_closes_on_status_timeout():
    async def run_test():
        logger = MagicMock()
        reader = asyncio.StreamReader()
        writer = MagicMock()
        writer.drain = AsyncMock()
        writer.wait_closed = AsyncMock()

        with (
            patch("nuki_sesami.bluetooth_client.socket"),
            patch(
                "nuki_sesami.bluetooth_client.asyncio.open_connection",
                new=AsyncMock(return_value=(reader, writer)),
            ),
            pytest.raises(TimeoutError, match="status timeout"),
        ):
            await sesami_bluetooth_client(
                logger,
                "AA:BB:CC:DD:EE:FF",
                4,
                request=None,
                test_requests=False,
                maxrecv=0,
                status_timeout=0.05,
            )

        writer.close.assert_called_once()
        writer.wait_closed.assert_awaited_once()

    asyncio.run(run_test())


def test_sesami_bluetooth_client_closes_socket_on_connect_error():
    logger = MagicMock()

    with patch("nuki_sesami.bluetooth_client.socket") as mock_socket:
        mock_socket.socket.return_value.connect.side_effect = OSError("connect failed")
        with pytest.raises(OSError, match="connect failed"):
            asyncio.run(
                sesami_bluetooth_client(logger, "AA:BB:CC:DD:EE:FF", 4, request=0, test_requests=False, maxrecv=1)
            )

    mock_socket.socket.return_value.close.assert_called_once()


def test_build_parser_defaults_and_required_addr():
    parser = build_parser("2.3.0")

    args = parser.parse_args(["-a", "AA:BB:CC:DD:EE:FF"])
    assert args.addr == "AA:BB:CC:DD:EE:FF"
    assert args.channel == 4
    assert args.door_request is None
    assert args.test_requests is False
    assert args.maxrecv == 0
    assert args.log_dir is None

    args_with_log = parser.parse_args(["-a", "AA:BB:CC:DD:EE:FF", "--log-dir", "/tmp/bluetest-logs"])
    assert args_with_log.log_dir == "/tmp/bluetest-logs"

    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args(["-a", "AA:BB:CC:DD:EE:FF", "-r", "2", "-t"])
    assert exc_info.value.code == 2

    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args([])
    assert exc_info.value.code == 2

    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args(["--version"])
    assert exc_info.value.code == 0


def test_main_creates_log_file_when_log_dir_provided(tmp_path):
    log_dir = tmp_path / "logs"
    with (
        patch("sys.argv", ["nuki-sesami-bluetest", "-a", "AA:BB:CC:DD:EE:FF", "--log-dir", str(log_dir), "--verbose"]),
        patch("nuki_sesami.bluetooth_client.sesami_bluetooth_client", new=AsyncMock()) as mock_client,
    ):
        main()

    mock_client.assert_awaited_once()
    logger = mock_client.await_args.args[0]
    assert logger.name == "nuki-sesami-bluetest"
    assert (log_dir / "nuki-sesami-bluetest.log").exists()
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()

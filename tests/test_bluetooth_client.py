import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from nuki_sesami.bluetooth_client import (
    build_parser,
    main,
    receive_status,
    send_door_request,
    send_requests,
    sesami_bluetooth_client,
)
from nuki_sesami.state import DoorRequestState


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
    reader = MagicMock()
    reader.readline = AsyncMock(side_effect=[b'{"status": 1}\n', b'{"status": 2}\n', b'{"status": 3}\n'])
    logger = MagicMock()

    asyncio.run(receive_status(reader, logger, "AA:BB:CC:DD:EE:FF", 4, maxrecv=2))

    assert reader.readline.await_count == 2
    assert logger.info.call_count == 2
    logger.info.assert_any_call("recv[%s, ch=%i] status(%s)", "AA:BB:CC:DD:EE:FF", 4, '{"status": 1}')


@pytest.mark.parametrize("maxrecv", [0, -1])
def test_receive_status_stops_on_eof_with_non_positive_maxrecv(maxrecv):
    reader = MagicMock()
    reader.readline = AsyncMock(side_effect=[b'{"status": 1}\n', b'{"status": 2}\n', b""])
    logger = MagicMock()

    asyncio.run(receive_status(reader, logger, "AA:BB:CC:DD:EE:FF", 4, maxrecv=maxrecv))

    assert reader.readline.await_count == 3
    assert logger.info.call_count == 2


def test_receive_status_frames_chunked_and_coalesced_lines_with_stream_reader():
    async def run_test():
        reader = asyncio.StreamReader()
        msg1 = '{"status": "café"}\n'.encode()
        split_at = msg1.index(b"\xc3") + 1
        # Feed split multi-byte UTF-8, invalid UTF-8 line, and two coalesced lines
        reader.feed_data(msg1[:split_at])
        reader.feed_data(msg1[split_at:] + b"\xff\xfe\n" + b'{"status": 2}\n{"status": 3}\n')
        reader.feed_eof()

        logger = MagicMock()
        await receive_status(reader, logger, "AA:BB:CC:DD:EE:FF", 4, maxrecv=2)

        assert logger.info.call_count == 2
        logger.info.assert_any_call("recv[%s, ch=%i] status(%s)", "AA:BB:CC:DD:EE:FF", 4, '{"status": "café"}')
        logger.info.assert_any_call("recv[%s, ch=%i] status(%s)", "AA:BB:CC:DD:EE:FF", 4, '{"status": 2}')
        logger.warning.assert_called_once()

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
        return b'{"status": 1}\n'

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
        return b'{"status": 1}\n'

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
    reader.readline = AsyncMock(side_effect=[b'{"status": 1}\n', b'{"status": 2}\n', b""])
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

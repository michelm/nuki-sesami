import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

from nuki_sesami.bluetooth_client import receive_status, send_alive, send_door_request
from nuki_sesami.state import DoorRequestState


def test_send_alive_writes_jsonrpc_message():
    writer = MagicMock()
    writer.drain = AsyncMock()
    logger = MagicMock()

    asyncio.run(send_alive(writer, "AA:BB:CC:DD:EE:FF", 4, logger))

    writer.write.assert_called_once()
    raw = writer.write.call_args.args[0]
    assert raw.endswith(b"\n")
    assert json.loads(raw.decode()) == {"jsonrpc": "2.0", "method": "alive"}
    writer.drain.assert_awaited_once()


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


def test_receive_status_respects_maxrecv():
    reader = MagicMock()
    reader.read = AsyncMock(side_effect=[b'{"status": 1}\n', b'{"status": 2}\n', b'{"status": 3}\n'])
    logger = MagicMock()

    asyncio.run(receive_status(reader, logger, "AA:BB:CC:DD:EE:FF", 4, maxrecv=2))

    assert reader.read.await_count == 2
    assert logger.info.call_count == 2


def test_receive_status_stops_on_eof_with_infinite_maxrecv():
    reader = MagicMock()
    reader.read = AsyncMock(side_effect=[b'{"status": 1}\n', b'{"status": 2}\n', b""])
    logger = MagicMock()

    asyncio.run(receive_status(reader, logger, "AA:BB:CC:DD:EE:FF", 4, maxrecv=-1))

    assert reader.read.await_count == 3
    assert logger.info.call_count == 2

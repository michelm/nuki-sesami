import argparse
import asyncio
import importlib.metadata
import json
import logging
import os
import socket
import sys
import time

from nuki_sesami.state import DoorRequestState
from nuki_sesami.util import get_logger

STATUS_TIMEOUT_SECONDS = 15.0


async def send_door_request(
    writer: asyncio.StreamWriter, state: DoorRequestState, addr: str, channel: int, logger: logging.Logger
) -> None:
    if state == DoorRequestState.none:
        err_msg = "door_request_state must be close (1), open (2), or openhold (3)"
        raise ValueError(err_msg)
    logger.info("send[%s, ch=%i] door_request(%s:%i)", addr, channel, state.name, state.value)
    msg = json.dumps({"jsonrpc": "2.0", "method": "set", "params": {"door_request_state": state.value}})
    writer.write(str(msg + "\n").encode())
    await writer.drain()


async def send_requests(writer: asyncio.StreamWriter, logger: logging.Logger, addr: str, channel: int) -> None:
    while True:
        await send_door_request(writer, DoorRequestState.open, addr, channel, logger)
        await asyncio.sleep(20)
        await send_door_request(writer, DoorRequestState.openhold, addr, channel, logger)
        await asyncio.sleep(30)
        await send_door_request(writer, DoorRequestState.close, addr, channel, logger)
        await asyncio.sleep(20)


def _is_valid_status_message(line: str) -> bool:
    """Return True if *line* is a valid JSON-RPC 2.0 status notification."""
    try:
        msg = json.loads(line)
    except json.JSONDecodeError:
        return False

    if not isinstance(msg, dict) or msg.get("method") != "status":
        return False

    params = msg.get("params")
    if not isinstance(params, dict):
        return False

    return (
        isinstance(params.get("door"), dict)
        and isinstance(params.get("nuki"), dict)
        and isinstance(params.get("relay"), dict)
        and isinstance(params.get("version"), str)
    )


async def receive_status(
    reader: asyncio.StreamReader,
    logger: logging.Logger,
    addr: str,
    channel: int,
    maxrecv: int,
    status_timeout: float = STATUS_TIMEOUT_SECONDS,
) -> None:
    c = 0
    last_status_time = time.monotonic()
    while (maxrecv <= 0) or (c < maxrecv):
        if status_timeout > 0:
            remaining = status_timeout - (time.monotonic() - last_status_time)
            if remaining <= 0:
                logger.warning(
                    "recv[%s, ch=%i] status timeout after %.1fs (no status received)",
                    addr,
                    channel,
                    status_timeout,
                )
                err_msg = "Bluetooth status timeout (no status received)"
                raise TimeoutError(err_msg)
            try:
                data = await asyncio.wait_for(reader.readline(), timeout=remaining)
            except TimeoutError:
                logger.warning(
                    "recv[%s, ch=%i] status timeout after %.1fs (no status received)",
                    addr,
                    channel,
                    status_timeout,
                )
                err_msg = "Bluetooth status timeout (no status received)"
                raise TimeoutError(err_msg) from None
        else:
            data = await reader.readline()

        if not data:
            break
        try:
            line = data.decode("utf-8").rstrip()
        except UnicodeDecodeError:
            logger.warning("recv[%s, ch=%i] undecodable status: %r", addr, channel, data)
            continue
        if not line:
            continue
        if not _is_valid_status_message(line):
            logger.warning("recv[%s, ch=%i] ignoring unsupported or incomplete message: %s", addr, channel, line)
            continue
        last_status_time = time.monotonic()
        logger.info("recv[%s, ch=%i] status(%s)", addr, channel, line)
        c += 1


async def sesami_bluetooth_client(
    logger: logging.Logger,
    addr: str,
    channel: int,
    request: int | None,
    test_requests: bool,
    maxrecv: int,
    status_timeout: float = STATUS_TIMEOUT_SECONDS,
) -> None:
    sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
    try:
        await asyncio.to_thread(sock.connect, (addr, channel))
        reader, writer = await asyncio.open_connection(sock=sock)
    except BaseException:
        sock.close()
        raise

    tasks: set[asyncio.Task] = set()
    try:
        if request:
            await send_door_request(writer, DoorRequestState(request), addr, channel, logger)

        if test_requests and not request:
            task = asyncio.create_task(send_requests(writer, logger, addr, channel))
            tasks.add(task)
            task.add_done_callback(tasks.discard)

        await receive_status(reader, logger, addr, channel, maxrecv, status_timeout=status_timeout)
    finally:
        for task in list(tasks):
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        writer.close()
        await writer.wait_closed()


def build_parser(version: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nuki-sesami-bluetest",
        description="bluetooth test client that mimics the behavior of a nuki-sesami smartphone app",
        epilog="Knock, knock — test the Bluetooth doorway without a smartphone.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "-a",
        "--addr",
        help="bluetooth mac address of the nuki-sesami device (raspberry-pi)",
        type=str,
        required=True,
    )
    parser.add_argument(
        "-c", "--channel", help="bluetooth channel of the nuki-sesami device (raspberry-pi)", type=int, default=4
    )
    req_group = parser.add_mutually_exclusive_group()
    req_group.add_argument(
        "-r",
        "--door-request",
        help="send door request (1=close, 2=open, 3=openhold)",
        type=int,
        default=None,
        choices=[1, 2, 3],
    )
    req_group.add_argument(
        "-t", "--test-requests", help="test door requests (open, openhold, close)", action="store_true"
    )
    parser.add_argument(
        "-m", "--maxrecv", help="maximum number of status messages to receive (<= 0 == infinite)", type=int, default=0
    )
    parser.add_argument(
        "--log-dir",
        help="optional directory for rotating log files (omit for stdout only)",
        type=str,
        default=None,
    )
    parser.add_argument("-V", "--verbose", help="be verbose", action="store_true")
    parser.add_argument("-v", "--version", help="print version and exit", action="version", version=version)
    return parser


def main() -> None:
    version = importlib.metadata.version("nuki-sesami")
    parser = build_parser(version)
    args = parser.parse_args()

    logpath = os.path.expanduser(args.log_dir) if args.log_dir else None
    level = logging.DEBUG if args.verbose else logging.INFO
    logger = get_logger("nuki-sesami-bluetest", logpath, level=level)
    logger.debug("version          : %s", version)
    logger.debug("log-dir          : %s", logpath or "stdout")
    logger.debug("bluetooth.macaddr: %s", args.addr)
    logger.debug("bluetooth.channel: %i", args.channel)
    logger.debug("door_request     : %s", args.door_request)
    logger.debug("test_requests    : %s", args.test_requests)
    logger.debug("maxrecv          : %i", args.maxrecv)

    try:
        asyncio.run(
            sesami_bluetooth_client(
                logger, args.addr, args.channel, args.door_request, args.test_requests, args.maxrecv
            )
        )
    except KeyboardInterrupt:
        logger.info("program terminated; keyboard interrupt")
    except TimeoutError as err:
        logger.error("%s", err)
        sys.exit(1)
    except Exception:
        logger.exception("unhandled exception; exiting")
        sys.exit(1)


if __name__ == "__main__":
    main()

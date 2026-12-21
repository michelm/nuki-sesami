"""End-to-end live integration verification against containerized Mosquitto + nuki-sesami + web."""

from __future__ import annotations

import base64
import http.client
import json
import logging
import os
import sys
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

if TYPE_CHECKING:
    from collections.abc import Callable

logging.basicConfig(level=logging.INFO, format="%(asctime)s [integration] %(message)s")
LOGGER = logging.getLogger("integration")

BASE_URL = os.environ.get("NUKI_WEB_URL", "http://127.0.0.1:18080")
WEB_USER = os.environ.get("NUKI_WEB_USER", "admin")
WEB_PASS = os.environ.get("NUKI_WEB_PASS", "web-test-pass")

HTTP_OK = 200
HTTP_ACCEPTED = 202
HTTP_BAD_REQUEST = 400
HTTP_UNAUTHORIZED = 401
COMMAND_COOLDOWN_WAIT = 2.2  # nuki-sesami-web enforces DOOR_COMMAND_COOLDOWN = 2.0s


def _auth_header() -> dict[str, str]:
    token = base64.b64encode(f"{WEB_USER}:{WEB_PASS}".encode()).decode("ascii")
    return {"Authorization": f"Basic {token}"}


def _http_request(
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    *,
    auth: bool = True,
) -> tuple[int, str]:
    parsed = urlparse(BASE_URL)
    conn = http.client.HTTPConnection(parsed.hostname or "127.0.0.1", parsed.port or 80, timeout=5)
    try:
        headers = _auth_header() if auth else {}
        data: bytes | None = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        conn.request(method, path, body=data, headers=headers)
        resp = conn.getresponse()
        return resp.status, resp.read().decode("utf-8")
    finally:
        conn.close()


def _http_json(
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    *,
    auth: bool = True,
) -> tuple[int, dict[str, Any]]:
    status, raw = _http_request(method, path, body, auth=auth)
    return status, json.loads(raw) if raw.startswith("{") else {"raw": raw}


def _wait_until(
    predicate: Callable[[dict[str, Any]], bool],
    timeout: float = 15.0,
    interval: float = 0.25,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        try:
            code, payload = _http_json("GET", "/api/status")
            if code == HTTP_OK:
                last = payload
                if predicate(payload):
                    return payload
        except (OSError, http.client.HTTPException):
            pass
        time.sleep(interval)
    err_msg = f"Timed out waiting for expected status; last snapshot: {last}"
    raise AssertionError(err_msg)


def _check_sse_initial_event() -> dict[str, Any]:
    parsed = urlparse(BASE_URL)
    conn = http.client.HTTPConnection(parsed.hostname or "127.0.0.1", parsed.port or 80, timeout=10)
    try:
        conn.request("GET", "/api/events", headers=_auth_header())
        resp = conn.getresponse()
        assert resp.status == HTTP_OK
        while True:
            raw_line = resp.readline()
            if not raw_line:
                break
            line = raw_line.decode("utf-8").strip()
            if line.startswith("data:"):
                return json.loads(line.removeprefix("data:").strip())
    finally:
        conn.close()
    err_msg = "Did not receive initial SSE data event"
    raise AssertionError(err_msg)


def main() -> None:
    wait_only = "--wait-only" in sys.argv[1:]
    LOGGER.info("Waiting for live stack at %s ...", BASE_URL)
    initial = _wait_until(
        lambda s: s.get("connected") is True and s.get("version") not in (None, "", "0.0.0"),
        timeout=25.0,
    )
    LOGGER.info("Connected! version=%s door=%s", initial["version"], initial["door"])
    if wait_only:
        return

    # 1. Basic Auth enforcement
    code, _ = _http_json("GET", "/api/status", auth=False)
    assert code == HTTP_UNAUTHORIZED, f"Expected 401 without auth, got {code}"

    # 2. SPA root HTML served
    code, html = _http_request("GET", "/")
    assert code == HTTP_OK
    assert "Nuki Sesami" in html

    # 3. SSE stream emits valid JSON snapshot
    sse_snapshot = _check_sse_initial_event()
    assert sse_snapshot["connected"] is True

    # 4. Invalid request rejected
    code, _ = _http_json("POST", "/api/door", {"door_request_state": 0})
    assert code == HTTP_BAD_REQUEST, f"Expected 400 for request state 0, got {code}"

    # 5. OpenHold -> verify relays, door mode, and door sensor stays open until Close
    code, _ = _http_json("POST", "/api/door", {"door_request_state": "openhold"})
    assert code == HTTP_ACCEPTED, f"Expected 202 for openhold, got {code}"
    openhold_state = _wait_until(
        lambda s: (
            s["door"]["state"] == 2
            and s["door"]["mode"] == 1
            and s["relay"]["openhold"] is True
            and s["nuki"]["doorsensor"] == 3
        ),
        timeout=15.0,
    )
    assert openhold_state["relay"]["openclose"] is False
    LOGGER.info("Verified openhold state, relay flip, and door sensor opened.")

    # Respect nuki-sesami-web command cooldown (DOOR_COMMAND_COOLDOWN = 2.0s)
    # and confirm door sensor stays open while still in openhold mode
    time.sleep(COMMAND_COOLDOWN_WAIT)
    code, still_held = _http_json("GET", "/api/status")
    assert code == HTTP_OK
    assert still_held["nuki"]["doorsensor"] == 3, f"Expected doorsensor to stay open in openhold, got {still_held}"

    code, _ = _http_json("POST", "/api/door", {"door_request_state": "close"})
    assert code == HTTP_ACCEPTED, f"Expected 202 for close, got {code}"
    closed_state = _wait_until(
        lambda s: (
            s["door"]["state"] == 0
            and s["door"]["mode"] == 0
            and s["relay"]["openclose"] is True
            and s["nuki"]["doorsensor"] == 2
        ),
        timeout=15.0,
    )
    assert closed_state["relay"]["openhold"] is False
    LOGGER.info("Verified close transition, openclose mode restore, and door sensor closed.")

    # Respect nuki-sesami-web command cooldown (DOOR_COMMAND_COOLDOWN = 2.0s)
    time.sleep(COMMAND_COOLDOWN_WAIT)

    # 6. Normal open -> auto-closes after DOOR_OPEN_TIME
    code, _ = _http_json("POST", "/api/door", {"door_request_state": "open"})
    assert code == HTTP_ACCEPTED, f"Expected 202 for open, got {code}"
    _wait_until(lambda s: s["door"]["state"] == 1, timeout=10.0)
    _wait_until(lambda s: s["door"]["state"] == 0, timeout=15.0)
    LOGGER.info("Verified open -> auto-close cycle.")

    LOGGER.info("All live integration checks passed!")


if __name__ == "__main__":
    try:
        main()
    except AssertionError:
        LOGGER.exception("Live integration verification failed")
        sys.exit(1)

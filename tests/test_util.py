import logging
import os
import socket
import ssl
import subprocess
from unittest.mock import MagicMock, patch

import pytest

from nuki_sesami.config import SesamiConfig
from nuki_sesami.state import PushbuttonLogic
from nuki_sesami.util import (
    build_mqtt_tls_context,
    get_config_path,
    get_logger,
    mqtt_payload_decode,
    parse_mqtt_battery,
    parse_mqtt_bool,
    run,
    sd_notify,
    sd_watchdog_interval,
)


def test_get_config_path_decoupled_from_venv():
    with patch("os.geteuid", return_value=0):
        assert get_config_path() == "/etc/nuki-sesami"

    with (
        patch("os.geteuid", return_value=1000),
        patch.dict(os.environ, {"XDG_CONFIG_HOME": "/tmp/xdg-cfg"}, clear=False),
    ):
        assert get_config_path() == "/tmp/xdg-cfg/nuki-sesami"

    with patch("os.geteuid", return_value=1000), patch.dict(os.environ, {}, clear=True):
        assert get_config_path() == os.path.join(os.path.expanduser("~"), ".config", "nuki-sesami")


def test_run_dryrun():
    logger = MagicMock(spec=logging.Logger)
    with patch("subprocess.run") as mock_run:
        run(["systemctl", "daemon-reload"], logger, check=True, dryrun=True)

    mock_run.assert_not_called()
    logger.info.assert_called_once_with("[dryrun] run '%s'", "systemctl daemon-reload")


def test_run_executes():
    logger = MagicMock(spec=logging.Logger)
    proc = subprocess.CompletedProcess(args=["echo", "hi"], returncode=0, stdout=b"hi\n", stderr=b"")
    with patch("subprocess.run", return_value=proc) as mock_run:
        run(["echo", "hi"], logger, check=True)

    mock_run.assert_called_once_with(["echo", "hi"], check=True, capture_output=True)
    logger.info.assert_any_call("run '%s'", "echo hi")
    logger.info.assert_any_call("%s", "hi")


def test_run_raises_on_error():
    logger = MagicMock(spec=logging.Logger)
    err = subprocess.CalledProcessError(returncode=1, cmd=["false"], stderr=b"failed\n")
    with patch("subprocess.run", side_effect=err), pytest.raises(subprocess.CalledProcessError):
        run(["false"], logger, check=True)

    logger.error.assert_called_once_with("command failed (exit %i): %s", 1, "failed")


def test_mqtt_payload_decode_valid():
    assert mqtt_payload_decode(b"42") == "42"
    assert mqtt_payload_decode(bytearray(b"3,2,1,0,0")) == "3,2,1,0,0"
    assert mqtt_payload_decode("hello") == "hello"


def test_mqtt_payload_decode_invalid():
    with pytest.raises(UnicodeDecodeError):
        mqtt_payload_decode(b"\xff\xfe")

    with pytest.raises(TypeError, match="unsupported MQTT payload type"):
        mqtt_payload_decode(None)

    with pytest.raises(TypeError, match="unsupported MQTT payload type"):
        mqtt_payload_decode(123)


def test_get_logger_stdout_only_by_default(tmp_path):
    name = "test-util-getlogger-stdout"
    logger = get_logger(name, level=logging.INFO)
    try:
        assert len(logger.handlers) == 1
        assert isinstance(logger.handlers[0], logging.StreamHandler)
        assert list(tmp_path.iterdir()) == []
    finally:
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()


def test_get_logger_does_not_duplicate_handlers(tmp_path):
    name = "test-util-getlogger"
    logger = get_logger(name, str(tmp_path), level=logging.INFO)
    assert len(logger.handlers) == 2

    try:
        logger_again = get_logger(name, str(tmp_path), level=logging.DEBUG)
        assert logger_again is logger
        assert len(logger.handlers) == 2
        assert logger.level == logging.DEBUG
        assert all(handler.level == logging.DEBUG for handler in logger.handlers)
    finally:
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()


def test_parse_mqtt_bool_and_battery():
    assert parse_mqtt_bool("true") is True
    assert parse_mqtt_bool("1") is True
    assert parse_mqtt_bool("YES") is True
    assert parse_mqtt_bool("false") is False
    assert parse_mqtt_bool("0") is False
    assert parse_mqtt_bool("No") is False
    with pytest.raises(ValueError, match="invalid boolean"):
        parse_mqtt_bool("maybe")

    assert parse_mqtt_battery("0") == 0
    assert parse_mqtt_battery("85") == 85
    assert parse_mqtt_battery("100") == 100
    with pytest.raises(ValueError, match="out of range"):
        parse_mqtt_battery("101")
    with pytest.raises(ValueError, match="out of range"):
        parse_mqtt_battery("-1")


def test_build_mqtt_tls_context():
    plain_cfg = SesamiConfig.model_validate(
        {
            "nuki": {"device": "12345678"},
            "mqtt": {"host": "localhost", "port": 1883},
            "bluetooth": {"macaddr": "11:22:33:44:55:66", "channel": 4},
            "gpio": {"pushbutton": 2, "opendoor": 26, "openhold-mode": 20, "openclose-mode": 21},
            "pushbutton": PushbuttonLogic.openhold.name,
        }
    )
    assert build_mqtt_tls_context(plain_cfg) is None

    tls_cfg = SesamiConfig.model_validate(
        {
            "nuki": {"device": "12345678"},
            "mqtt": {"host": "localhost", "port": 8883, "tls": True},
            "bluetooth": {"macaddr": "11:22:33:44:55:66", "channel": 4},
            "gpio": {"pushbutton": 2, "opendoor": 26, "openhold-mode": 20, "openclose-mode": 21},
            "pushbutton": PushbuttonLogic.openhold.name,
        }
    )
    ctx = build_mqtt_tls_context(tls_cfg)
    assert isinstance(ctx, ssl.SSLContext)


def test_sd_notify_sends_dgram_and_handles_missing_socket(tmp_path):
    with patch.dict(os.environ, {}, clear=True):
        assert sd_notify("READY=1") is False

    sock_path = str(tmp_path / "notify.sock")
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as server:
        server.bind(sock_path)
        server.settimeout(2.0)
        with patch.dict(os.environ, {"NOTIFY_SOCKET": sock_path}, clear=False):
            assert sd_notify("READY=1") is True
            assert sd_notify("WATCHDOG=1") is True
        assert server.recv(64) == b"READY=1"
        assert server.recv(64) == b"WATCHDOG=1"

    with patch.dict(os.environ, {"NOTIFY_SOCKET": str(tmp_path / "missing.sock")}, clear=False):
        assert sd_notify("READY=1") is False


def test_sd_watchdog_interval():
    with patch.dict(os.environ, {}, clear=True):
        assert sd_watchdog_interval() is None

    with patch.dict(os.environ, {"WATCHDOG_USEC": "30000000"}, clear=True):
        assert sd_watchdog_interval() == 15.0

    with patch.dict(os.environ, {"WATCHDOG_USEC": "30000000", "WATCHDOG_PID": str(os.getpid())}, clear=True):
        assert sd_watchdog_interval() == 15.0

    with patch.dict(os.environ, {"WATCHDOG_USEC": "30000000", "WATCHDOG_PID": "999999999"}, clear=True):
        assert sd_watchdog_interval() is None

    with patch.dict(os.environ, {"WATCHDOG_USEC": "0"}, clear=True):
        assert sd_watchdog_interval() is None

    with patch.dict(os.environ, {"WATCHDOG_USEC": "bad"}, clear=True):
        assert sd_watchdog_interval() is None

import logging
import os
import subprocess
import sys
from unittest.mock import MagicMock, patch

import pytest

from nuki_sesami.util import (
    get_config_path,
    get_log_dir,
    get_logger,
    is_running_under_systemd,
    is_virtual_env,
    mqtt_payload_decode,
    run,
)


def test_is_virtual_env():
    assert is_virtual_env() == (sys.prefix != sys.base_prefix)


def test_is_running_under_systemd():
    with patch.dict(os.environ, {}, clear=True):
        assert is_running_under_systemd() is False
    with patch.dict(os.environ, {"INVOCATION_ID": "abc123"}, clear=True):
        assert is_running_under_systemd() is True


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


def test_get_log_dir():
    with patch("os.geteuid", return_value=0):
        assert get_log_dir() == "/var/log/nuki-sesami"

    with (
        patch("os.geteuid", return_value=1000),
        patch.dict(os.environ, {"XDG_STATE_HOME": "/tmp/xdg-state"}, clear=False),
    ):
        assert get_log_dir() == "/tmp/xdg-state/nuki-sesami"

    with patch("os.geteuid", return_value=1000), patch.dict(os.environ, {}, clear=True):
        assert get_log_dir() == os.path.join(os.path.expanduser("~"), ".local", "state", "nuki-sesami")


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

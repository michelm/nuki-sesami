import logging
import os
import subprocess
import sys
from unittest.mock import MagicMock, patch

import pytest

from nuki_sesami.util import get_config_path, get_prefix, getlogger, is_virtual_env, mqtt_payload_decode, run


def test_is_virtual_env():
    assert is_virtual_env() == (sys.prefix != sys.base_prefix)


def test_get_prefix():
    prefix = get_prefix()
    if os.geteuid() == 0:
        assert prefix == "/"
    elif is_virtual_env():
        assert prefix == sys.prefix
    else:
        assert prefix == os.path.join(os.path.expanduser("~"), ".local")


def test_get_config_path():
    path = get_config_path()
    if os.geteuid() == 0:
        assert path == "/etc/nuki-sesami"
    elif is_virtual_env():
        assert path == os.path.join(sys.prefix, "etc", "nuki-sesami")
    else:
        assert path == os.path.join(os.path.expanduser("~"), ".config", "nuki-sesami")


def test_run_dryrun():
    logger = MagicMock(spec=logging.Logger)
    with patch("subprocess.run") as mock_run:
        run(["systemctl", "daemon-reload"], logger, check=True, dryrun=True)

    mock_run.assert_not_called()
    logger.info.assert_called_once_with("dryrun '%s'", "systemctl daemon-reload")


def test_run_executes():
    logger = MagicMock(spec=logging.Logger)
    proc = subprocess.CompletedProcess(args=["echo", "hi"], returncode=0, stdout=b"hi\n", stderr=b"")
    with patch("subprocess.run", return_value=proc) as mock_run:
        run(["echo", "hi"], logger, check=True)

    mock_run.assert_called_once_with(["echo", "hi"], check=True, capture_output=True)
    logger.info.assert_any_call("run '%s'", "echo hi")
    logger.info.assert_any_call("%s", "hi\n")


def test_run_raises_on_error():
    logger = MagicMock(spec=logging.Logger)
    err = subprocess.CalledProcessError(returncode=1, cmd=["false"], stderr=b"failed\n")
    with patch("subprocess.run", side_effect=err), pytest.raises(subprocess.CalledProcessError):
        run(["false"], logger, check=True)

    logger.exception.assert_called_once_with("%s", "failed\n")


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


def test_getlogger_does_not_duplicate_handlers(tmp_path):
    name = "test-util-getlogger"
    logger = getlogger(name, str(tmp_path), level=logging.INFO)
    assert len(logger.handlers) == 2

    try:
        logger_again = getlogger(name, str(tmp_path), level=logging.DEBUG)
        assert logger_again is logger
        assert len(logger.handlers) == 2
        assert logger.level == logging.DEBUG
        assert all(handler.level == logging.DEBUG for handler in logger.handlers)
    finally:
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()

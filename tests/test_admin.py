import argparse
import json
import logging
import os
import stat
import subprocess
from unittest.mock import patch

import pytest

from nuki_sesami.admin import (
    auth_file_create,
    clients_file_create,
    config_file_create,
    services_create,
    services_remove,
    systemd_service_create,
    systemd_service_remove,
    web_auth_file_create,
)
from nuki_sesami.error import SesamiArgError, SesamiEnvError
from nuki_sesami.web.auth import load_web_auth


def _make_setup_args(**overrides) -> argparse.Namespace:
    defaults = {
        "device": "3807B7EC",
        "host": "localhost",
        "port": 1883,
        "blue_macaddr": "B8:27:EB:B9:2A:F0",
        "blue_channel": 4,
        "blue_backlog": 10,
        "gpio_pushbutton": 2,
        "gpio_opendoor": 26,
        "gpio_openhold": 20,
        "gpio_openclose": 21,
        "pushbutton": "openhold",
        "door_open_time": 40,
        "door_close_time": 10,
        "lock_unlatch_time": 4,
    }
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


def test_config_file_create_creates_and_overwrites(tmp_path):
    logger = logging.getLogger("test-admin")
    cpath = tmp_path / "nested" / "config"
    expected_mode = stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP

    config_file_create(logger, str(cpath), _make_setup_args(device="11111111"))

    config_file = cpath / "config.json"
    assert json.loads(config_file.read_text())["nuki"]["device"] == "11111111"
    assert stat.S_IMODE(config_file.stat().st_mode) == expected_mode
    assert list(cpath.iterdir()) == [config_file]

    config_file_create(logger, str(cpath), _make_setup_args(device="22222222", port=1884))

    data = json.loads(config_file.read_text())
    assert data["nuki"]["device"] == "22222222"
    assert data["mqtt"]["port"] == 1884
    assert stat.S_IMODE(config_file.stat().st_mode) == expected_mode
    assert list(cpath.iterdir()) == [config_file]


def test_config_file_create_missing_args(tmp_path):
    logger = logging.getLogger("test-admin")

    with pytest.raises(SesamiArgError):
        config_file_create(logger, str(tmp_path), _make_setup_args(device=None))

    with pytest.raises(SesamiArgError):
        config_file_create(logger, str(tmp_path), _make_setup_args(blue_macaddr=""))


def test_config_file_create_cleans_up_temp_on_failure(tmp_path):
    logger = logging.getLogger("test-admin")
    config_file_create(logger, str(tmp_path), _make_setup_args(device="11111111"))
    config_file = tmp_path / "config.json"

    with patch("os.replace", side_effect=OSError("disk full")), pytest.raises(OSError, match="disk full"):
        config_file_create(logger, str(tmp_path), _make_setup_args(device="22222222"))

    # Original config.json remains intact and no temp files are left behind
    assert json.loads(config_file.read_text())["nuki"]["device"] == "11111111"
    assert list(tmp_path.iterdir()) == [config_file]


def test_auth_file_create_creates_and_overwrites(tmp_path):
    logger = logging.getLogger("test-admin")
    cpath = tmp_path / "nested" / "config"

    auth_file_create(logger, str(cpath), "sesami", "secret1")

    auth_file = cpath / "auth.json"
    assert json.loads(auth_file.read_text()) == {"username": "sesami", "password": "secret1"}
    assert stat.S_IMODE(auth_file.stat().st_mode) == stat.S_IRUSR
    assert list(cpath.iterdir()) == [auth_file]

    # Overwriting an existing read-only (0400) auth.json should succeed atomically
    auth_file_create(logger, str(cpath), "sesami", "secret2")

    assert json.loads(auth_file.read_text()) == {"username": "sesami", "password": "secret2"}
    assert stat.S_IMODE(auth_file.stat().st_mode) == stat.S_IRUSR
    assert list(cpath.iterdir()) == [auth_file]


def test_auth_file_create_missing_args(tmp_path):
    logger = logging.getLogger("test-admin")

    with pytest.raises(SesamiArgError):
        auth_file_create(logger, str(tmp_path), None, "secret")

    with pytest.raises(SesamiEnvError, match="NUKI_SESAMI_PASSWORD"):
        auth_file_create(logger, str(tmp_path), "sesami", "")


def test_auth_file_create_cleans_up_temp_on_failure(tmp_path):
    logger = logging.getLogger("test-admin")
    auth_file_create(logger, str(tmp_path), "sesami", "original")
    auth_file = tmp_path / "auth.json"

    with patch("os.replace", side_effect=OSError("disk full")), pytest.raises(OSError, match="disk full"):
        auth_file_create(logger, str(tmp_path), "sesami", "updated")

    # Original auth.json remains intact and no temp files are left behind
    assert json.loads(auth_file.read_text()) == {"username": "sesami", "password": "original"}
    assert list(tmp_path.iterdir()) == [auth_file]


def test_clients_file_create_creates_and_preserves_existing(tmp_path):
    logger = logging.getLogger("test-admin")
    cpath = tmp_path / "nested" / "config"
    expected_mode = stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP

    clients_file_create(logger, str(cpath))

    clients_file = cpath / "clients.json"
    assert json.loads(clients_file.read_text()) == [{"macaddr": "00:00:00:00:00:00", "pubkey": ""}]
    assert stat.S_IMODE(clients_file.stat().st_mode) == expected_mode
    assert list(cpath.iterdir()) == [clients_file]

    # Existing clients.json must not be overwritten
    custom = [{"macaddr": "AA:BB:CC:DD:EE:FF", "pubkey": "key123"}]
    clients_file.write_text(json.dumps(custom))
    clients_file_create(logger, str(cpath))

    assert json.loads(clients_file.read_text()) == custom
    assert list(cpath.iterdir()) == [clients_file]


def test_clients_file_create_cleans_up_temp_on_failure(tmp_path):
    logger = logging.getLogger("test-admin")

    with patch("os.replace", side_effect=OSError("disk full")), pytest.raises(OSError, match="disk full"):
        clients_file_create(logger, str(tmp_path))

    assert list(tmp_path.iterdir()) == []


def test_systemd_service_create_dryrun():
    logger = logging.getLogger("test-admin")
    with (
        patch("shutil.which", return_value="/usr/local/bin/nuki-sesami"),
        patch("subprocess.run") as mock_run,
    ):
        systemd_service_create(logger, "/etc/nuki-sesami", "nuki-sesami", dryrun=True)

    mock_run.assert_not_called()


def test_systemd_service_create_creates_and_installs():
    logger = logging.getLogger("test-admin")
    captured: dict[str, str] = {}

    def fake_run(cmd, *_args, **_kwargs):
        if "install" in cmd:
            tmp_path = cmd[-2]
            captured["tmp_path"] = tmp_path
            with open(tmp_path) as f:
                captured["content"] = f.read()

    with (
        patch("shutil.which", return_value="/usr/local/bin/nuki-sesami"),
        patch("nuki_sesami.admin.run", side_effect=fake_run) as mock_run,
    ):
        systemd_service_create(logger, "/etc/nuki-sesami", "nuki-sesami", dryrun=False)

    assert 'ExecStart="/usr/local/bin/nuki-sesami" -c "/etc/nuki-sesami"' in captured["content"]
    assert "After=network.target mosquitto.service\n" in captured["content"]
    assert "Wants=network.target\n" in captured["content"]
    assert "StartLimitIntervalSec=0\n" in captured["content"]
    assert not os.path.exists(captured["tmp_path"])

    install_cmd = ["install"] if os.geteuid() == 0 else ["sudo", "install"]
    systemctl = ["systemctl"] if os.geteuid() == 0 else ["sudo", "systemctl"]
    assert mock_run.call_count == 4
    mock_run.assert_any_call(
        [*install_cmd, "-v", "-m", "0644", captured["tmp_path"], "/etc/systemd/system/nuki-sesami.service"],
        logger,
        check=True,
        dryrun=False,
    )
    mock_run.assert_any_call([*systemctl, "daemon-reload"], logger, check=True, dryrun=False)
    mock_run.assert_any_call([*systemctl, "enable", "nuki-sesami"], logger, check=True, dryrun=False)
    mock_run.assert_any_call([*systemctl, "restart", "nuki-sesami"], logger, check=True, dryrun=False)


def test_systemd_service_create_bluez_orders_after_bluetooth_and_quotes_spaces():
    logger = logging.getLogger("test-admin")
    captured: dict[str, str] = {}

    def fake_run(cmd, *_args, **_kwargs):
        if "install" in cmd:
            with open(cmd[-2]) as f:
                captured["content"] = f.read()

    with (
        patch("shutil.which", return_value="/opt/my venv/bin/nuki-sesami-bluez"),
        patch("nuki_sesami.admin.run", side_effect=fake_run),
    ):
        systemd_service_create(logger, "/opt/my config/nuki-sesami", "nuki-sesami-bluez", dryrun=False)

    assert "After=network.target mosquitto.service bluetooth.target\n" in captured["content"]
    assert "Wants=network.target bluetooth.target\n" in captured["content"]
    assert 'ExecStart="/opt/my venv/bin/nuki-sesami-bluez" -c "/opt/my config/nuki-sesami"' in captured["content"]


def test_systemd_service_create_install_error_exits():
    logger = logging.getLogger("test-admin")
    captured: dict[str, str] = {}
    err = subprocess.CalledProcessError(returncode=1, cmd=["install"], stderr=b"permission denied")

    def fake_run(cmd, *_args, **_kwargs):
        captured["tmp_path"] = cmd[-2]
        raise err

    with (
        patch("shutil.which", return_value="/usr/local/bin/nuki-sesami"),
        patch("nuki_sesami.admin.run", side_effect=fake_run),
        pytest.raises(SystemExit) as exc_info,
    ):
        systemd_service_create(logger, "/etc/nuki-sesami", "nuki-sesami", dryrun=False)

    assert exc_info.value.code == 1
    assert not os.path.exists(captured["tmp_path"])


def test_systemd_service_remove_as_non_root():
    logger = logging.getLogger("test-admin")
    with patch("os.geteuid", return_value=1000), patch("nuki_sesami.admin.run") as mock_run:
        systemd_service_remove(logger, ["sudo", "systemctl"], "nuki-sesami", dryrun=False)

    assert mock_run.call_count == 3
    mock_run.assert_any_call(["sudo", "systemctl", "stop", "nuki-sesami"], logger, check=False, dryrun=False)
    mock_run.assert_any_call(["sudo", "systemctl", "disable", "nuki-sesami"], logger, check=False, dryrun=False)
    mock_run.assert_any_call(
        [
            "sudo",
            "rm",
            "-vf",
            "/etc/systemd/system/nuki-sesami.service",
            "/lib/systemd/system/nuki-sesami.service",
        ],
        logger,
        check=False,
        dryrun=False,
    )


def test_systemd_service_remove_as_root_dryrun():
    logger = logging.getLogger("test-admin")
    with patch("os.geteuid", return_value=0), patch("nuki_sesami.admin.run") as mock_run:
        systemd_service_remove(logger, ["systemctl"], "nuki-sesami-bluez", dryrun=True)

    assert mock_run.call_count == 3
    mock_run.assert_any_call(["systemctl", "stop", "nuki-sesami-bluez"], logger, check=False, dryrun=True)
    mock_run.assert_any_call(["systemctl", "disable", "nuki-sesami-bluez"], logger, check=False, dryrun=True)
    mock_run.assert_any_call(
        [
            "rm",
            "-vf",
            "/etc/systemd/system/nuki-sesami-bluez.service",
            "/lib/systemd/system/nuki-sesami-bluez.service",
        ],
        logger,
        check=False,
        dryrun=True,
    )


def test_services_remove():
    logger = logging.getLogger("test-admin")
    with patch("os.geteuid", return_value=1000), patch("nuki_sesami.admin.run") as mock_run:
        services_remove(logger, dryrun=True)

    assert mock_run.call_count == 10
    mock_run.assert_any_call(
        [
            "sudo",
            "rm",
            "-vf",
            "/etc/systemd/system/nuki-sesami.service",
            "/lib/systemd/system/nuki-sesami.service",
        ],
        logger,
        check=False,
        dryrun=True,
    )
    mock_run.assert_any_call(
        [
            "sudo",
            "rm",
            "-vf",
            "/etc/systemd/system/nuki-sesami-bluez.service",
            "/lib/systemd/system/nuki-sesami-bluez.service",
        ],
        logger,
        check=False,
        dryrun=True,
    )
    mock_run.assert_any_call(
        [
            "sudo",
            "rm",
            "-vf",
            "/etc/systemd/system/nuki-sesami-web.service",
            "/lib/systemd/system/nuki-sesami-web.service",
        ],
        logger,
        check=False,
        dryrun=True,
    )
    mock_run.assert_any_call(["sudo", "systemctl", "daemon-reload"], logger, check=True, dryrun=True)


def test_services_create_uses_password_env_var(tmp_path):
    logger = logging.getLogger("test-admin")
    args = _make_setup_args(username="sesami", dryrun=True)

    with (
        patch.dict(os.environ, {"NUKI_SESAMI_PASSWORD": "env-secret"}, clear=False),
        patch("nuki_sesami.admin.systemd_service_create") as mock_service_create,
    ):
        services_create(logger, str(tmp_path), args)

    auth_file = tmp_path / "auth.json"
    assert json.loads(auth_file.read_text()) == {"username": "sesami", "password": "env-secret"}
    assert mock_service_create.call_count == 2


def test_services_create_requires_password_env_var(tmp_path):
    logger = logging.getLogger("test-admin")
    args = _make_setup_args(username="sesami", dryrun=True)

    with (
        patch.dict(os.environ, {"NUKI_SESAMI_PASSWORD": ""}, clear=False),
        pytest.raises(SesamiEnvError, match="NUKI_SESAMI_PASSWORD"),
    ):
        services_create(logger, str(tmp_path), args)


def test_web_auth_file_create(tmp_path):
    logger = logging.getLogger("test-admin")
    web_auth_file_create(logger, str(tmp_path), "webuser", "webpass")

    web_auth_file = tmp_path / "web-auth.json"
    assert stat.S_IMODE(web_auth_file.stat().st_mode) == stat.S_IRUSR
    loaded = load_web_auth(str(tmp_path))
    assert loaded is not None
    assert loaded.verify("webuser", "webpass") is True
    assert loaded.verify("webuser", "wrong") is False

    with pytest.raises(SesamiArgError, match="--web-username"):
        web_auth_file_create(logger, str(tmp_path), None, "webpass")

    with pytest.raises(SesamiEnvError, match="NUKI_SESAMI_WEB_PASSWORD"):
        web_auth_file_create(logger, str(tmp_path), "webuser", "")


def test_services_create_with_web(tmp_path):
    logger = logging.getLogger("test-admin")
    args = _make_setup_args(
        username="sesami",
        dryrun=True,
        web=True,
        web_host="127.0.0.1",
        web_port=8088,
        web_username="admin",
    )

    with (
        patch.dict(
            os.environ,
            {"NUKI_SESAMI_PASSWORD": "mqtt-secret", "NUKI_SESAMI_WEB_PASSWORD": "web-env-secret"},
            clear=False,
        ),
        patch("nuki_sesami.admin.systemd_service_create") as mock_service_create,
    ):
        services_create(logger, str(tmp_path), args)

    config = json.loads((tmp_path / "config.json").read_text())
    assert config["web"] == {"host": "127.0.0.1", "port": 8088}
    loaded = load_web_auth(str(tmp_path))
    assert loaded is not None
    assert loaded.verify("admin", "web-env-secret") is True
    assert mock_service_create.call_count == 3
    mock_service_create.assert_any_call(logger, str(tmp_path), "nuki-sesami-web", True)

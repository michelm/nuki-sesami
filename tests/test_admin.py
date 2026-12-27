import argparse
import json
import logging
import os
import stat
import subprocess
from unittest.mock import MagicMock, patch

import pytest
from pydantic import ValidationError

from nuki_sesami.admin import (
    _extract_env_file_args,
    _resolve_service_user_group,
    auth_file_create,
    build_parser,
    clients_file_create,
    config_file_create,
    detect_bluetooth_macaddr,
    env_file_create,
    get_default_env_file,
    load_env_file,
    main,
    parse_env_file,
    services_create,
    services_remove,
    services_status,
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

    with (
        patch.dict(os.environ, {"NUKI_SESAMI_DEVICE": ""}, clear=False),
        pytest.raises(SesamiEnvError, match="NUKI_SESAMI_DEVICE"),
    ):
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
    logger = MagicMock(spec=logging.Logger)
    with (
        patch("shutil.which", return_value="/usr/local/bin/nuki-sesami"),
        patch("nuki_sesami.admin._default_service_user_group", return_value=("pi", "pi")),
        patch("subprocess.run") as mock_run,
    ):
        systemd_service_create(logger, "/etc/nuki-sesami", "nuki-sesami", dryrun=True)

    mock_run.assert_not_called()
    logged_messages = [call.args[0] % call.args[1:] for call in logger.info.call_args_list]
    assert any(
        msg.startswith("[dryrun] write '/etc/systemd/system/nuki-sesami.service' (mode 0644)\n")
        and "User=pi" in msg
        and "SupplementaryGroups=gpio" in msg
        for msg in logged_messages
    )
    assert "done" not in logged_messages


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
        patch("nuki_sesami.admin._default_service_user_group", return_value=("pi", "pi")),
        patch("nuki_sesami.admin.run", side_effect=fake_run) as mock_run,
    ):
        systemd_service_create(logger, "/etc/nuki-sesami", "nuki-sesami", dryrun=False)

    assert 'ExecStart="/usr/local/bin/nuki-sesami" -c "/etc/nuki-sesami"' in captured["content"]
    assert "Type=notify\n" in captured["content"]
    assert "WatchdogSec=30s\n" in captured["content"]
    assert "User=pi\n" in captured["content"]
    assert "Group=pi\n" in captured["content"]
    assert "SupplementaryGroups=gpio\n" in captured["content"]
    assert "RuntimeDirectory=nuki-sesami\n" in captured["content"]
    assert "WorkingDirectory=/run/nuki-sesami\n" in captured["content"]
    assert "NoNewPrivileges=true\n" in captured["content"]
    assert "PrivateTmp=true\n" in captured["content"]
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
        patch("nuki_sesami.admin._default_service_user_group", return_value=("pi", "pi")),
        patch("nuki_sesami.admin.run", side_effect=fake_run),
    ):
        systemd_service_create(logger, "/opt/my config/nuki-sesami", "nuki-sesami-bluez", dryrun=False)

    assert "After=network.target mosquitto.service bluetooth.target\n" in captured["content"]
    assert "Wants=network.target bluetooth.target\n" in captured["content"]
    assert "User=pi\n" in captured["content"]
    assert "Group=pi\n" in captured["content"]
    assert "SupplementaryGroups=bluetooth\n" in captured["content"]
    assert "RuntimeDirectory=" not in captured["content"]
    assert "WorkingDirectory=" not in captured["content"]
    assert 'ExecStart="/opt/my venv/bin/nuki-sesami-bluez" -c "/opt/my config/nuki-sesami"' in captured["content"]


def test_systemd_service_create_web_has_no_supplementary_groups():
    logger = logging.getLogger("test-admin")
    captured: dict[str, str] = {}

    def fake_run(cmd, *_args, **_kwargs):
        if "install" in cmd:
            with open(cmd[-2]) as f:
                captured["content"] = f.read()

    with (
        patch("shutil.which", return_value="/home/pi/nuki-sesami/bin/nuki-sesami-web"),
        patch("nuki_sesami.admin.run", side_effect=fake_run),
    ):
        systemd_service_create(
            logger,
            "/home/pi/.config/nuki-sesami",
            "nuki-sesami-web",
            dryrun=False,
            service_user="webuser",
            service_group="webgrp",
        )

    assert "User=webuser\n" in captured["content"]
    assert "Group=webgrp\n" in captured["content"]
    assert "SupplementaryGroups=" not in captured["content"]
    assert "RuntimeDirectory=" not in captured["content"]
    assert "WorkingDirectory=" not in captured["content"]
    assert "NoNewPrivileges=true\n" in captured["content"]
    assert "PrivateTmp=true\n" in captured["content"]


def test_systemd_service_create_missing_binary_raises():
    logger = MagicMock(spec=logging.Logger)
    with (
        patch("shutil.which", return_value=None),
        pytest.raises(FileNotFoundError, match="nuki-sesami"),
    ):
        systemd_service_create(logger, "/etc/nuki-sesami", "nuki-sesami", dryrun=False)


def test_systemd_service_create_install_error_raises():
    logger = logging.getLogger("test-admin")
    captured: dict[str, str] = {}
    err = subprocess.CalledProcessError(returncode=1, cmd=["install"], stderr=b"permission denied")

    def fake_run(cmd, *_args, **_kwargs):
        captured["tmp_path"] = cmd[-2]
        raise err

    with (
        patch("shutil.which", return_value="/usr/local/bin/nuki-sesami"),
        patch("nuki_sesami.admin.run", side_effect=fake_run),
        pytest.raises(subprocess.CalledProcessError),
    ):
        systemd_service_create(logger, "/etc/nuki-sesami", "nuki-sesami", dryrun=False)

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
    args = _make_setup_args(username="sesami", dryrun=False)

    with (
        patch.dict(os.environ, {"NUKI_SESAMI_PASSWORD": "env-secret"}, clear=False),
        patch("nuki_sesami.admin.systemd_service_create") as mock_service_create,
        patch("nuki_sesami.admin.run") as mock_run,
    ):
        services_create(logger, str(tmp_path), args)

    auth_file = tmp_path / "auth.json"
    assert json.loads(auth_file.read_text()) == {"username": "sesami", "password": "env-secret"}
    assert mock_service_create.call_count == 2
    systemctl = ["systemctl"] if os.geteuid() == 0 else ["sudo", "systemctl"]
    daemon_reloads = [c for c in mock_run.call_args_list if c.args[0] == [*systemctl, "daemon-reload"]]
    assert len(daemon_reloads) == 1
    mock_run.assert_any_call([*systemctl, "enable", "nuki-sesami"], logger, check=True, dryrun=False)
    mock_run.assert_any_call([*systemctl, "restart", "nuki-sesami"], logger, check=True, dryrun=False)
    mock_run.assert_any_call([*systemctl, "enable", "nuki-sesami-bluez"], logger, check=True, dryrun=False)
    mock_run.assert_any_call([*systemctl, "restart", "nuki-sesami-bluez"], logger, check=True, dryrun=False)


def test_services_create_requires_device_env_var(tmp_path):
    logger = logging.getLogger("test-admin")
    args = _make_setup_args(device=None, username="sesami", dryrun=True)

    with (
        patch.dict(os.environ, {"NUKI_SESAMI_DEVICE": "", "NUKI_SESAMI_PASSWORD": "secret"}, clear=False),
        pytest.raises(SesamiEnvError, match="NUKI_SESAMI_DEVICE"),
    ):
        services_create(logger, str(tmp_path), args)

    assert list(tmp_path.iterdir()) == []


def test_services_create_requires_password_env_var(tmp_path):
    logger = logging.getLogger("test-admin")
    args = _make_setup_args(username="sesami", dryrun=True)

    with (
        patch.dict(os.environ, {"NUKI_SESAMI_PASSWORD": ""}, clear=False),
        pytest.raises(SesamiEnvError, match="NUKI_SESAMI_PASSWORD"),
    ):
        services_create(logger, str(tmp_path), args)

    assert list(tmp_path.iterdir()) == []


def test_services_create_with_web_requires_web_password_env_var(tmp_path):
    logger = logging.getLogger("test-admin")
    args = _make_setup_args(username="sesami", dryrun=True, web=True, web_username=None)

    with (
        patch.dict(os.environ, {"NUKI_SESAMI_PASSWORD": "secret", "NUKI_SESAMI_WEB_PASSWORD": ""}, clear=False),
        pytest.raises(SesamiEnvError, match="NUKI_SESAMI_WEB_PASSWORD"),
    ):
        services_create(logger, str(tmp_path), args)

    assert list(tmp_path.iterdir()) == []


def test_env_file_create_and_force_guard(tmp_path):
    logger = logging.getLogger("test-admin")
    env_file = tmp_path / "nested" / "setup.env"

    with patch("nuki_sesami.admin.detect_bluetooth_macaddr", return_value="B8:27:EB:B9:2A:F0"):
        created = env_file_create(logger, str(env_file))
    assert created == str(env_file)
    assert stat.S_IMODE(env_file.stat().st_mode) == (stat.S_IRUSR | stat.S_IWUSR)
    content = env_file.read_text()
    assert "NUKI_SESAMI_DEVICE=''" in content
    assert "NUKI_SESAMI_BLUE_MACADDR='B8:27:EB:B9:2A:F0'" in content
    assert "NUKI_SESAMI_PASSWORD=''" in content
    assert "NUKI_SESAMI_WEB_PASSWORD=''" in content
    assert "NUKI_SESAMI_VENV" not in content
    assert "NUKI_SESAMI_VERSION" not in content
    assert "NUKI_SESAMI_PKG" not in content

    with pytest.raises(FileExistsError, match="--force"):
        env_file_create(logger, str(env_file))

    env_file.write_text("custom")
    with patch("nuki_sesami.admin.detect_bluetooth_macaddr", return_value=None):
        env_file_create(logger, str(env_file), force=True)
    updated = env_file.read_text()
    assert "NUKI_SESAMI_BLUE_MACADDR=''" in updated
    assert stat.S_IMODE(env_file.stat().st_mode) == (stat.S_IRUSR | stat.S_IWUSR)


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
        dryrun=False,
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
        patch("nuki_sesami.admin.run") as mock_run,
    ):
        services_create(logger, str(tmp_path), args)

    config = json.loads((tmp_path / "config.json").read_text())
    assert config["web"] == {"host": "127.0.0.1", "port": 8088}
    loaded = load_web_auth(str(tmp_path))
    assert loaded is not None
    assert loaded.verify("admin", "web-env-secret") is True
    assert mock_service_create.call_count == 3
    mock_service_create.assert_any_call(
        logger, str(tmp_path), "nuki-sesami-web", False, service_user=None, service_group=None, activate=False
    )
    systemctl = ["systemctl"] if os.geteuid() == 0 else ["sudo", "systemctl"]
    daemon_reloads = [c for c in mock_run.call_args_list if c.args[0] == [*systemctl, "daemon-reload"]]
    assert len(daemon_reloads) == 1
    mock_run.assert_any_call([*systemctl, "enable", "nuki-sesami-web"], logger, check=True, dryrun=False)
    mock_run.assert_any_call([*systemctl, "restart", "nuki-sesami-web"], logger, check=True, dryrun=False)


def test_services_create_dryrun_writes_nothing_and_redacts_secrets(tmp_path):
    logger = MagicMock(spec=logging.Logger)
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
            {"NUKI_SESAMI_PASSWORD": "super-secret-mqtt", "NUKI_SESAMI_WEB_PASSWORD": "super-secret-web"},
            clear=False,
        ),
        patch("shutil.which", side_effect=lambda name: f"/home/pi/nuki-sesami/bin/{name}"),
        patch("nuki_sesami.admin._default_service_user_group", return_value=("pi", "pi")),
        patch("subprocess.run") as mock_subproc,
    ):
        services_create(logger, str(tmp_path), args)

    assert list(tmp_path.iterdir()) == []
    mock_subproc.assert_not_called()

    logged = "\n".join(call.args[0] % call.args[1:] for call in logger.info.call_args_list)
    assert "[dryrun] write" in logged
    assert "config.json" in logged
    assert "auth.json" in logged
    assert "web-auth.json" in logged
    assert "nuki-sesami.service" in logged
    assert "nuki-sesami-web.service" in logged
    assert "super-secret-mqtt" not in logged
    assert "super-secret-web" not in logged
    assert '"password": "***"' in logged
    assert '"hash": "***"' in logged
    assert logged.count("daemon-reload") == 1


def test_services_create_no_systemd_writes_only_config_files(tmp_path):
    logger = MagicMock(spec=logging.Logger)
    args = _make_setup_args(
        username="sesami",
        dryrun=False,
        no_systemd=True,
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
        patch("subprocess.run") as mock_subproc,
    ):
        services_create(logger, str(tmp_path), args)

    assert (tmp_path / "config.json").is_file()
    assert (tmp_path / "auth.json").is_file()
    assert (tmp_path / "clients.json").is_file()
    assert (tmp_path / "web-auth.json").is_file()
    mock_service_create.assert_not_called()
    mock_subproc.assert_not_called()
    logger.info.assert_any_call("skipping systemd service installation (--no-systemd)")


def test_services_create_no_systemd_dryrun(tmp_path):
    logger = MagicMock(spec=logging.Logger)
    args = _make_setup_args(
        username="sesami",
        dryrun=True,
        no_systemd=True,
        web=False,
    )

    with (
        patch.dict(os.environ, {"NUKI_SESAMI_PASSWORD": "mqtt-secret"}, clear=False),
        patch("nuki_sesami.admin.systemd_service_create") as mock_service_create,
    ):
        services_create(logger, str(tmp_path), args)

    assert list(tmp_path.iterdir()) == []
    mock_service_create.assert_not_called()
    logged = "\n".join(call.args[0] % call.args[1:] for call in logger.info.call_args_list)
    assert "config.json" in logged
    assert "auth.json" in logged
    assert "clients.json" in logged
    assert "nuki-sesami.service" not in logged


def test_env_file_create_dryrun_writes_nothing(tmp_path):
    logger = MagicMock(spec=logging.Logger)
    env_file = tmp_path / "setup.env"

    with patch("nuki_sesami.admin.detect_bluetooth_macaddr", return_value="B8:27:EB:B9:2A:F0"):
        env_file_create(logger, str(env_file), dryrun=True)

    assert not env_file.exists()
    logged = "\n".join(call.args[0] % call.args[1:] for call in logger.info.call_args_list)
    assert "[dryrun] write" in logged
    assert "NUKI_SESAMI_BLUE_MACADDR='B8:27:EB:B9:2A:F0'" in logged


def test_build_parser_reads_env_vars_and_allows_cli_override():
    env = {
        "NUKI_SESAMI_CPATH": "/etc/custom-sesami",
        "NUKI_SESAMI_DEVICE": "AABBCCDD",
        "NUKI_SESAMI_HOST": "mqtt.local",
        "NUKI_SESAMI_PORT": "1884",
        "NUKI_SESAMI_USERNAME": "sesami",
        "NUKI_SESAMI_BLUE_MACADDR": "AA:BB:CC:DD:EE:FF",
        "NUKI_SESAMI_BLUE_CHANNEL": "7",
        "NUKI_SESAMI_BLUE_BACKLOG": "5",
        "NUKI_SESAMI_GPIO_PUSHBUTTON": "3",
        "NUKI_SESAMI_GPIO_OPENDOOR": "27",
        "NUKI_SESAMI_GPIO_OPENHOLD": "19",
        "NUKI_SESAMI_GPIO_OPENCLOSE": "16",
        "NUKI_SESAMI_PUSHBUTTON": "toggle",
        "NUKI_SESAMI_DOOR_OPEN_TIME": "30",
        "NUKI_SESAMI_DOOR_CLOSE_TIME": "8",
        "NUKI_SESAMI_LOCK_UNLATCH_TIME": "6",
        "NUKI_SESAMI_WEB": "true",
        "NUKI_SESAMI_WEB_HOST": "0.0.0.0",
        "NUKI_SESAMI_WEB_PORT": "9090",
        "NUKI_SESAMI_WEB_USERNAME": "webadmin",
    }
    with patch.dict(os.environ, env, clear=True):
        parser = build_parser("3.0.0")
        args = parser.parse_args(["setup"])
        assert args.cpath == "/etc/custom-sesami"
        assert args.device == "AABBCCDD"
        assert args.host == "mqtt.local"
        assert args.port == 1884
        assert args.username == "sesami"
        assert args.blue_macaddr == "AA:BB:CC:DD:EE:FF"
        assert args.blue_channel == 7
        assert args.blue_backlog == 5
        assert args.gpio_pushbutton == 3
        assert args.gpio_opendoor == 27
        assert args.gpio_openhold == 19
        assert args.gpio_openclose == 16
        assert args.pushbutton == "toggle"
        assert args.door_open_time == 30
        assert args.door_close_time == 8
        assert args.lock_unlatch_time == 6
        assert args.web is True
        assert args.web_host == "0.0.0.0"
        assert args.web_port == 9090
        assert args.web_username == "webadmin"

        overridden = parser.parse_args(["setup", "-H", "override.local", "--no-web", "--web-port", "8081"])
        assert overridden.host == "override.local"
        assert overridden.web is False
        assert overridden.web_port == 8081


def test_build_parser_rejects_invalid_int_env_var():
    with (
        patch.dict(os.environ, {"NUKI_SESAMI_PORT": "not-a-number"}, clear=True),
        pytest.raises(ValueError, match="NUKI_SESAMI_PORT"),
    ):
        build_parser("3.0.0")


def test_services_status():
    logger = logging.getLogger("test-admin")
    with (
        patch("os.geteuid", return_value=1000),
        patch("os.path.exists", return_value=False),
        patch("nuki_sesami.admin.run") as mock_run,
    ):
        services_status(logger, dryrun=True)

    mock_run.assert_called_once_with(
        ["sudo", "systemctl", "status", "--no-pager", "nuki-sesami", "nuki-sesami-bluez"],
        logger,
        check=False,
        dryrun=True,
    )

    with (
        patch("os.geteuid", return_value=0),
        patch("os.path.exists", return_value=True),
        patch("nuki_sesami.admin.run") as mock_run,
    ):
        services_status(logger, dryrun=False)

    mock_run.assert_called_once_with(
        ["systemctl", "status", "--no-pager", "nuki-sesami", "nuki-sesami-bluez", "nuki-sesami-web"],
        logger,
        check=False,
        dryrun=False,
    )


def test_build_parser_env_action():
    parser = build_parser("3.0.0")
    default_env_args = parser.parse_args(["env"])
    assert default_env_args.env_file is None
    assert "mosquitto" in parser.format_help()

    args = parser.parse_args(["env", "--env-file", "/tmp/custom.env", "--force"])
    assert args.action == "env"
    assert args.env_file == "/tmp/custom.env"
    assert args.force is True

    setup_args = parser.parse_args(["setup", "--no-env-file"])
    assert setup_args.no_env_file is True
    assert setup_args.no_systemd is False

    no_systemd_args = parser.parse_args(["setup", "--no-systemd"])
    assert no_systemd_args.no_systemd is True

    mosq_args = parser.parse_args(
        ["mosquitto", "-p", "1884", "-U", "custom", "--mosquitto-acl", "-d", "3807B7EC", "--dryrun"]
    )
    assert mosq_args.action == "mosquitto"
    assert mosq_args.port == 1884
    assert mosq_args.username == "custom"
    assert mosq_args.mosquitto_acl is True
    assert mosq_args.device == "3807B7EC"
    assert mosq_args.dryrun is True

    doctor_args = parser.parse_args(["doctor", "-c", "/tmp/cfg"])
    assert doctor_args.action == "doctor"
    assert doctor_args.cpath == "/tmp/cfg"

    setup_max = parser.parse_args(["setup", "--openhold-max-time", "900"])
    assert setup_max.openhold_max_time == 900


def test_build_parser_version_without_action(capsys):
    parser = build_parser("3.0.0")
    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args(["--version"])
    assert exc_info.value.code == 0
    assert capsys.readouterr().out.strip() == "3.0.0"


def test_parse_and_load_env_file(tmp_path):
    env_file = tmp_path / "setup.env"
    env_file.write_text(
        "# comment\n"
        "\n"
        "NUKI_SESAMI_DEVICE='3807B7EC'\n"
        'export NUKI_SESAMI_PASSWORD="p@ss#word=1\\"2"\n'
        "NUKI_SESAMI_PORT=1884 # inline comment\n"
        "NUKI_SESAMI_HOST=raspi-door\n"
    )
    os.chmod(env_file, stat.S_IRUSR | stat.S_IWUSR)

    parsed = parse_env_file(str(env_file))
    assert parsed == {
        "NUKI_SESAMI_DEVICE": "3807B7EC",
        "NUKI_SESAMI_PASSWORD": 'p@ss#word=1"2',
        "NUKI_SESAMI_PORT": "1884",
        "NUKI_SESAMI_HOST": "raspi-door",
    }

    with patch.dict(os.environ, {"NUKI_SESAMI_HOST": "shell-override"}, clear=True):
        loaded_path, loose = load_env_file(str(env_file), required=True)
        assert loaded_path == str(env_file)
        assert loose is False
        assert os.environ["NUKI_SESAMI_DEVICE"] == "3807B7EC"
        assert os.environ["NUKI_SESAMI_PASSWORD"] == 'p@ss#word=1"2'
        # Already-exported shell env var takes precedence
        assert os.environ["NUKI_SESAMI_HOST"] == "shell-override"

    os.chmod(env_file, stat.S_IRUSR | stat.S_IWUSR | stat.S_IROTH)
    with patch.dict(os.environ, {}, clear=True):
        _, loose = load_env_file(str(env_file), required=True)
        assert loose is True

    missing = str(tmp_path / "missing.env")
    assert load_env_file(missing, required=False) == (None, False)
    with pytest.raises(FileNotFoundError, match=r"missing\.env"):
        load_env_file(missing, required=True)


def test_detect_bluetooth_macaddr():
    output = "Controller 11:22:33:44:55:66 secondary\nController b8:27:eb:b9:2a:f0 raspi-door [default]\n"
    completed = subprocess.CompletedProcess(["bluetoothctl", "list"], 0, stdout=output, stderr="")
    with (
        patch("shutil.which", return_value="/usr/bin/bluetoothctl"),
        patch("subprocess.run", return_value=completed),
    ):
        assert detect_bluetooth_macaddr() == "B8:27:EB:B9:2A:F0"

    no_default = subprocess.CompletedProcess(
        ["bluetoothctl", "list"], 0, stdout="Controller 11:22:33:44:55:66 adapter0\n", stderr=""
    )
    with (
        patch("shutil.which", return_value="/usr/bin/bluetoothctl"),
        patch("subprocess.run", return_value=no_default),
    ):
        assert detect_bluetooth_macaddr() == "11:22:33:44:55:66"

    with patch("shutil.which", return_value=None):
        assert detect_bluetooth_macaddr() is None

    failed = subprocess.CompletedProcess(["bluetoothctl", "list"], 1, stdout="", stderr="err")
    with (
        patch("shutil.which", return_value="/usr/bin/bluetoothctl"),
        patch("subprocess.run", return_value=failed),
    ):
        assert detect_bluetooth_macaddr() is None


def test_main_uses_admin_logger_name(tmp_path):
    log_dir = tmp_path / "logs"
    with (
        patch("sys.argv", ["nuki-sesami-admin", "status", "--no-env-file", "--dryrun", "--log-dir", str(log_dir)]),
        patch("nuki_sesami.admin.services_status") as mock_status,
    ):
        main()

    mock_status.assert_called_once()
    logger = mock_status.call_args.args[0]
    assert logger.name == "nuki-sesami-admin"
    assert (log_dir / "nuki-sesami-admin.log").exists()
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()


def test_get_default_env_file_follows_config_path(tmp_path):
    with patch("os.geteuid", return_value=0):
        assert get_default_env_file() == "/etc/nuki-sesami/setup.env"

    xdg_dir = str(tmp_path / "xdg-cfg")
    with (
        patch("os.geteuid", return_value=1000),
        patch.dict(os.environ, {"XDG_CONFIG_HOME": xdg_dir}, clear=False),
    ):
        expected = os.path.join(xdg_dir, "nuki-sesami", "setup.env")
        assert get_default_env_file() == expected

        logger = logging.getLogger("test-admin")
        with patch("nuki_sesami.admin.detect_bluetooth_macaddr", return_value=None):
            created = env_file_create(logger)
        assert created == expected
        assert os.path.isfile(expected)

        with patch.dict(os.environ, {"XDG_CONFIG_HOME": xdg_dir}, clear=True):
            loaded_path, loose = load_env_file(None)
            assert loaded_path == expected
            assert loose is False
            assert os.environ["NUKI_SESAMI_USERNAME"] == "sesami"

    with patch("os.geteuid", return_value=1000), patch.dict(os.environ, {}, clear=True):
        assert get_default_env_file() == os.path.join(os.path.expanduser("~"), ".config", "nuki-sesami", "setup.env")


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["setup"], ("setup", None, False)),
        (["-d", "3807B7EC", "env"], ("env", None, False)),
        (["-H", "env", "setup"], ("setup", None, False)),
        (["--force", "-e", "/tmp/a.env", "env"], ("env", "/tmp/a.env", False)),
        (["--env-file=/tmp/a.env", "--no-env-file", "status"], ("status", "/tmp/a.env", True)),
        (["-e/tmp/a.env", "setup"], ("setup", "/tmp/a.env", False)),
        (["-Vd", "3807B7EC", "env"], ("env", None, False)),
        (["-Ve", "/tmp/a.env", "setup"], ("setup", "/tmp/a.env", False)),
        (["--", "env"], ("env", None, False)),
        ([], (None, None, False)),
    ],
)
def test_extract_env_file_args_with_preceding_flags(argv, expected):
    assert _extract_env_file_args(argv) == expected


def test_main_skips_loading_env_file_when_flags_precede_env_action(tmp_path):
    target_env = str(tmp_path / "new.env")
    with (
        patch("sys.argv", ["nuki-sesami-admin", "-d", "3807B7EC", "-e", target_env, "env", "--dryrun"]),
        patch("nuki_sesami.admin.load_env_file") as mock_load_env,
        patch("nuki_sesami.admin.env_file_create") as mock_create,
    ):
        main()

    mock_load_env.assert_not_called()
    mock_create.assert_called_once()
    assert mock_create.call_args.args[1] == target_env


def test_resolve_service_user_group_uses_target_users_primary_group():
    fake_pw = MagicMock(pw_gid=2000)
    fake_gr = MagicMock(gr_name="sesamigrp")

    with (
        patch("nuki_sesami.admin._default_service_user_group", return_value=("root", "root")),
        patch("pwd.getpwnam", return_value=fake_pw),
        patch("grp.getgrgid", return_value=fake_gr),
    ):
        assert _resolve_service_user_group("sesami", None) == ("sesami", "sesamigrp")
        assert _resolve_service_user_group("sesami", "customgrp") == ("sesami", "customgrp")
        assert _resolve_service_user_group(None, None) == ("root", "root")

    with (
        patch("nuki_sesami.admin._default_service_user_group", return_value=("pi", "pi")),
        patch("pwd.getpwnam", side_effect=KeyError("missing")),
    ):
        assert _resolve_service_user_group("unknownuser", None) == ("unknownuser", "pi")


def test_services_create_chowns_config_files_for_different_service_user(tmp_path):
    logger = logging.getLogger("test-admin")
    args = _make_setup_args(
        username="sesami",
        dryrun=False,
        web=True,
        web_host="127.0.0.1",
        web_port=8080,
        web_username="admin",
        service_user="sesami",
        service_group="sesamigrp",
    )

    call_order: list[str] = []

    def track_run(cmd, *_args, **_kwargs):
        if "chown" in cmd:
            call_order.append("chown")

    def track_service(*_args, **_kwargs):
        call_order.append("service")

    with (
        patch.dict(
            os.environ,
            {"NUKI_SESAMI_PASSWORD": "mqtt-secret", "NUKI_SESAMI_WEB_PASSWORD": "web-secret"},
            clear=False,
        ),
        patch("os.geteuid", return_value=1000),
        patch("nuki_sesami.admin._default_service_user_group", return_value=("pi", "pi")),
        patch("nuki_sesami.admin.run", side_effect=track_run) as mock_run,
        patch("nuki_sesami.admin.systemd_service_create", side_effect=track_service),
    ):
        services_create(logger, str(tmp_path), args)

    expected_paths = [
        str(tmp_path / "config.json"),
        str(tmp_path / "auth.json"),
        str(tmp_path / "clients.json"),
        str(tmp_path / "web-auth.json"),
    ]
    mock_run.assert_any_call(
        ["sudo", "chown", "sesami:sesamigrp", *expected_paths],
        logger,
        check=True,
        dryrun=False,
    )
    assert call_order[0] == "chown"
    assert call_order[1:] == ["service", "service", "service"]


def test_services_create_chown_as_root_and_dryrun(tmp_path):
    logger = MagicMock(spec=logging.Logger)
    args = _make_setup_args(
        username="sesami",
        dryrun=True,
        web=False,
        service_user="sesami",
        service_group="sesamigrp",
    )

    with (
        patch.dict(os.environ, {"NUKI_SESAMI_PASSWORD": "mqtt-secret"}, clear=False),
        patch("os.geteuid", return_value=0),
        patch("nuki_sesami.admin._default_service_user_group", return_value=("root", "root")),
        patch("shutil.which", side_effect=lambda name: f"/usr/local/bin/{name}"),
        patch("subprocess.run") as mock_subproc,
    ):
        services_create(logger, str(tmp_path), args)

    assert list(tmp_path.iterdir()) == []
    mock_subproc.assert_not_called()
    logged = "\n".join(call.args[0] % call.args[1:] for call in logger.info.call_args_list)
    assert f"[dryrun] run 'chown sesami:sesamigrp {tmp_path / 'config.json'}" in logged
    assert str(tmp_path / "auth.json") in logged


def test_services_create_skips_chown_when_service_user_matches_current_user(tmp_path):
    logger = logging.getLogger("test-admin")
    args = _make_setup_args(username="sesami", dryrun=False, service_user="pi", service_group="pi")

    with (
        patch.dict(os.environ, {"NUKI_SESAMI_PASSWORD": "mqtt-secret"}, clear=False),
        patch("nuki_sesami.admin._default_service_user_group", return_value=("pi", "pi")),
        patch("nuki_sesami.admin.systemd_service_create"),
        patch("nuki_sesami.admin.run") as mock_run,
    ):
        services_create(logger, str(tmp_path), args)

    chown_calls = [c for c in mock_run.call_args_list if "chown" in c.args[0]]
    assert chown_calls == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"port": 99999},
        {"blue_macaddr": "not-a-mac"},
        {"gpio_opendoor": 2},  # duplicates gpio_pushbutton=2
        {"door_open_time": 0},
    ],
)
def test_config_file_create_validates_with_sesami_config(tmp_path, overrides):
    logger = logging.getLogger("test-admin")
    args = _make_setup_args(**overrides)

    with pytest.raises(ValidationError):
        config_file_create(logger, str(tmp_path), args)

    assert list(tmp_path.iterdir()) == []


def test_services_create_with_web_requires_web_extra(tmp_path):
    logger = logging.getLogger("test-admin")
    args = _make_setup_args(username="sesami", web=True, web_username="admin")

    with (
        patch.dict(
            os.environ,
            {"NUKI_SESAMI_PASSWORD": "mqtt-secret", "NUKI_SESAMI_WEB_PASSWORD": "web-secret"},
            clear=False,
        ),
        patch("nuki_sesami.admin._web_extra_installed", return_value=False),
        pytest.raises(RuntimeError, match=r"nuki-sesami\[web\]"),
    ):
        services_create(logger, str(tmp_path), args)

    assert list(tmp_path.iterdir()) == []


def test_services_create_without_web_cleans_up_stale_web_auth_and_service(tmp_path):
    logger = MagicMock(spec=logging.Logger)
    web_auth = tmp_path / "web-auth.json"
    web_auth.write_text('{"username": "admin"}')
    args_dry = _make_setup_args(username="sesami", web=False, dryrun=True)

    with (
        patch.dict(os.environ, {"NUKI_SESAMI_PASSWORD": "mqtt-secret"}, clear=False),
        patch("nuki_sesami.admin._web_unit_installed", return_value=True),
        patch("nuki_sesami.admin.systemd_service_create"),
        patch("nuki_sesami.admin.systemd_service_remove") as mock_remove,
        patch("nuki_sesami.admin.run"),
    ):
        services_create(logger, str(tmp_path), args_dry)

    assert web_auth.exists()
    mock_remove.assert_called_once()
    assert mock_remove.call_args.args[2:] == ("nuki-sesami-web", True)

    args_real = _make_setup_args(username="sesami", web=False, dryrun=False)
    with (
        patch.dict(os.environ, {"NUKI_SESAMI_PASSWORD": "mqtt-secret"}, clear=False),
        patch("nuki_sesami.admin._web_unit_installed", return_value=True),
        patch("nuki_sesami.admin.systemd_service_create"),
        patch("nuki_sesami.admin.systemd_service_remove") as mock_remove,
        patch("nuki_sesami.admin.run"),
    ):
        services_create(logger, str(tmp_path), args_real)

    assert not web_auth.exists()
    mock_remove.assert_called_once()
    assert mock_remove.call_args.args[2:] == ("nuki-sesami-web", False)


def test_main_handles_invalid_env_int_cleanly(capsys):
    with (
        patch("sys.argv", ["nuki-sesami-admin", "status", "--no-env-file"]),
        patch.dict(os.environ, {"NUKI_SESAMI_PORT": "not-an-int"}, clear=False),
        pytest.raises(SystemExit) as exc_info,
    ):
        main()

    assert exc_info.value.code == 1
    assert "Invalid integer value for NUKI_SESAMI_PORT" in capsys.readouterr().err

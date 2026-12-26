import json
import logging
import os
import subprocess
from unittest.mock import MagicMock, patch

from nuki_sesami.config import SesamiConfig
from nuki_sesami.doctor import (
    check_bluetooth,
    check_config,
    check_gpio,
    check_mqtt,
    check_permissions,
    check_systemd,
    run_doctor,
)
from nuki_sesami.state import PushbuttonLogic


def _write_valid_config(tmp_path):
    cfg = {
        "nuki": {"device": "3807B7EC"},
        "mqtt": {"host": "localhost", "port": 1883},
        "bluetooth": {"macaddr": "B8:27:EB:B9:2A:F0", "channel": 4},
        "gpio": {"pushbutton": 2, "opendoor": 26, "openhold-mode": 20, "openclose-mode": 21},
        "pushbutton": PushbuttonLogic.openhold.name,
    }
    (tmp_path / "config.json").write_text(json.dumps(cfg))
    auth = tmp_path / "auth.json"
    auth.write_text(json.dumps({"username": "sesami", "password": "secret"}))
    os.chmod(auth, 0o400)
    return SesamiConfig.model_validate(
        {**cfg, "mqtt": {"host": "localhost", "port": 1883, "username": "sesami", "password": "secret"}}
    )


def test_check_config_ok_and_fail(tmp_path):
    _write_valid_config(tmp_path)
    result, config = check_config(str(tmp_path))
    assert result.status == "ok"
    assert config is not None
    assert "3807B7EC" in result.detail

    bad_dir = tmp_path / "missing"
    bad_dir.mkdir()
    bad_result, bad_config = check_config(str(bad_dir))
    assert bad_result.status == "fail"
    assert bad_config is None


def test_check_permissions_ok_and_loose(tmp_path):
    _write_valid_config(tmp_path)
    assert check_permissions(str(tmp_path)).status == "ok"

    os.chmod(tmp_path / "auth.json", 0o644)
    loose = check_permissions(str(tmp_path))
    assert loose.status == "warn"
    assert "auth.json" in loose.detail


def test_check_mqtt_ok_and_fail(tmp_path):
    config = _write_valid_config(tmp_path)

    class OkClient:
        def __init__(self, *_args, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    with patch("nuki_sesami.doctor.aiomqtt.Client", OkClient):
        assert check_mqtt(config).status == "ok"

    class FailClient:
        def __init__(self, *_args, **_kwargs):
            pass

        async def __aenter__(self):
            err_msg = "connection refused"
            raise OSError(err_msg)

        async def __aexit__(self, *_args):
            return False

    with patch("nuki_sesami.doctor.aiomqtt.Client", FailClient):
        res = check_mqtt(config)
        assert res.status == "fail"
        assert "connection refused" in res.detail


def test_check_bluetooth_matches_and_warns(tmp_path):
    config = _write_valid_config(tmp_path)
    proc_ok = subprocess.CompletedProcess(
        ["bluetoothctl", "list"],
        0,
        stdout="Controller B8:27:EB:B9:2A:F0 raspi-door [default]\n",
        stderr="",
    )
    with (
        patch("shutil.which", return_value="/usr/bin/bluetoothctl"),
        patch("subprocess.run", return_value=proc_ok),
    ):
        assert check_bluetooth(config).status == "ok"

    proc_mismatch = subprocess.CompletedProcess(
        ["bluetoothctl", "list"],
        0,
        stdout="Controller AA:BB:CC:DD:EE:FF other [default]\n",
        stderr="",
    )
    with (
        patch("shutil.which", return_value="/usr/bin/bluetoothctl"),
        patch("subprocess.run", return_value=proc_mismatch),
    ):
        res = check_bluetooth(config)
        assert res.status == "warn"
        assert "not found" in res.detail


def test_check_gpio_override():
    with patch.dict(os.environ, {"GPIOZERO_PIN_FACTORY": "mock"}, clear=False):
        res = check_gpio()
        assert res.status == "ok"
        assert "mock" in res.detail


def test_check_systemd_active_and_inactive(tmp_path):
    active = subprocess.CompletedProcess(["systemctl", "is-active"], 0, stdout="active\n", stderr="")
    with (
        patch("shutil.which", return_value="/usr/bin/systemctl"),
        patch("subprocess.run", return_value=active),
        patch("os.path.exists", return_value=False),
    ):
        res = check_systemd(str(tmp_path))
        assert res.status == "ok"
        assert "nuki-sesami=active" in res.detail

    inactive = subprocess.CompletedProcess(["systemctl", "is-active"], 3, stdout="inactive\n", stderr="")
    with (
        patch("shutil.which", return_value="/usr/bin/systemctl"),
        patch("subprocess.run", return_value=inactive),
        patch("os.path.exists", return_value=False),
    ):
        res = check_systemd(str(tmp_path))
        assert res.status == "warn"
        assert "inactive" in res.detail


def test_run_doctor_runs_all_checks(tmp_path):
    _write_valid_config(tmp_path)
    logger = MagicMock(spec=logging.Logger)

    class OkClient:
        def __init__(self, *_args, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    with (
        patch("nuki_sesami.doctor.aiomqtt.Client", OkClient),
        patch("nuki_sesami.doctor.check_bluetooth", return_value=MagicMock(name="bluetooth", status="ok", detail="ok")),
        patch("nuki_sesami.doctor.check_gpio", return_value=MagicMock(name="gpio", status="ok", detail="ok")),
        patch("nuki_sesami.doctor.check_systemd", return_value=MagicMock(name="systemd", status="ok", detail="ok")),
    ):
        results = run_doctor(str(tmp_path), logger)

    assert len(results) == 6
    assert all(r.status == "ok" for r in results)

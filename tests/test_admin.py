import json
import logging
import os
import stat
import subprocess
from unittest.mock import patch

import pytest

from nuki_sesami.admin import (
    auth_file_create,
    services_remove,
    systemd_service_create,
    systemd_service_remove,
)
from nuki_sesami.error import SesamiArgError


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

    with pytest.raises(SesamiArgError):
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

    assert "ExecStart=/usr/local/bin/nuki-sesami -c /etc/nuki-sesami" in captured["content"]
    assert not os.path.exists(captured["tmp_path"])

    install_cmd = ["install"] if os.geteuid() == 0 else ["sudo", "install"]
    systemctl = ["systemctl"] if os.geteuid() == 0 else ["sudo", "systemctl"]
    assert mock_run.call_count == 4
    mock_run.assert_any_call(
        [*install_cmd, "-v", "-m", "0644", captured["tmp_path"], "/lib/systemd/system/nuki-sesami.service"],
        logger,
        check=True,
        dryrun=False,
    )
    mock_run.assert_any_call([*systemctl, "daemon-reload"], logger, check=True, dryrun=False)
    mock_run.assert_any_call([*systemctl, "enable", "nuki-sesami"], logger, check=True, dryrun=False)
    mock_run.assert_any_call([*systemctl, "start", "nuki-sesami"], logger, check=True, dryrun=False)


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
        ["sudo", "rm", "-vf", "/lib/systemd/system/nuki-sesami.service"],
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
        ["rm", "-vf", "/lib/systemd/system/nuki-sesami-bluez.service"],
        logger,
        check=False,
        dryrun=True,
    )


def test_services_remove():
    logger = logging.getLogger("test-admin")
    with patch("os.geteuid", return_value=1000), patch("nuki_sesami.admin.run") as mock_run:
        services_remove(logger, dryrun=True)

    assert mock_run.call_count == 7
    mock_run.assert_any_call(
        ["sudo", "rm", "-vf", "/lib/systemd/system/nuki-sesami.service"],
        logger,
        check=False,
        dryrun=True,
    )
    mock_run.assert_any_call(
        ["sudo", "rm", "-vf", "/lib/systemd/system/nuki-sesami-bluez.service"],
        logger,
        check=False,
        dryrun=True,
    )
    mock_run.assert_any_call(["sudo", "systemctl", "daemon-reload"], logger, check=True, dryrun=True)

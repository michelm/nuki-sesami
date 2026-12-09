import json
import logging
import os
import stat
import subprocess
from unittest.mock import patch

import pytest

from nuki_sesami.admin import (
    create_auth_file,
    create_systemd_service,
    get_systemctl,
    get_systemd_service_fname,
)
from nuki_sesami.error import SesamiArgError


def test_get_systemctl():
    assert get_systemctl() == (["systemctl"] if os.geteuid() == 0 else ["sudo", "systemctl"])


def test_get_systemd_service_fname():
    assert get_systemd_service_fname("/", "nuki-sesami") == "/lib/systemd/system/nuki-sesami.service"
    assert get_systemd_service_fname("/usr", "nuki-sesami-bluez") == "/usr/lib/systemd/system/nuki-sesami-bluez.service"


def test_create_auth_file_creates_and_overwrites(tmp_path):
    logger = logging.getLogger("test-admin")
    cpath = tmp_path / "nested" / "config"

    create_auth_file(logger, str(cpath), "sesami", "secret1")

    auth_file = cpath / "auth.json"
    assert json.loads(auth_file.read_text()) == {"username": "sesami", "password": "secret1"}
    assert stat.S_IMODE(auth_file.stat().st_mode) == stat.S_IRUSR
    assert list(cpath.iterdir()) == [auth_file]

    # Overwriting an existing read-only (0400) auth.json should succeed atomically
    create_auth_file(logger, str(cpath), "sesami", "secret2")

    assert json.loads(auth_file.read_text()) == {"username": "sesami", "password": "secret2"}
    assert stat.S_IMODE(auth_file.stat().st_mode) == stat.S_IRUSR
    assert list(cpath.iterdir()) == [auth_file]


def test_create_auth_file_missing_args(tmp_path):
    logger = logging.getLogger("test-admin")

    with pytest.raises(SesamiArgError):
        create_auth_file(logger, str(tmp_path), None, "secret")

    with pytest.raises(SesamiArgError):
        create_auth_file(logger, str(tmp_path), "sesami", "")


def test_create_auth_file_cleans_up_temp_on_failure(tmp_path):
    logger = logging.getLogger("test-admin")
    create_auth_file(logger, str(tmp_path), "sesami", "original")
    auth_file = tmp_path / "auth.json"

    with patch("os.replace", side_effect=OSError("disk full")), pytest.raises(OSError, match="disk full"):
        create_auth_file(logger, str(tmp_path), "sesami", "updated")

    # Original auth.json remains intact and no temp files are left behind
    assert json.loads(auth_file.read_text()) == {"username": "sesami", "password": "original"}
    assert list(tmp_path.iterdir()) == [auth_file]


def test_create_systemd_service_dryrun(tmp_path):
    logger = logging.getLogger("test-admin")
    with (
        patch("shutil.which", return_value="/usr/local/bin/nuki-sesami"),
        patch("subprocess.run") as mock_run,
    ):
        create_systemd_service(logger, str(tmp_path), "/etc/nuki-sesami", "nuki-sesami", dryrun=True)

    service_file = tmp_path / "lib" / "systemd" / "system" / "nuki-sesami.service"
    assert not service_file.exists()
    assert list(tmp_path.iterdir()) == []
    mock_run.assert_not_called()


def test_create_systemd_service_creates_and_installs(tmp_path):
    logger = logging.getLogger("test-admin")
    with (
        patch("shutil.which", return_value="/usr/local/bin/nuki-sesami"),
        patch("nuki_sesami.admin.run") as mock_run,
    ):
        create_systemd_service(logger, str(tmp_path), "/etc/nuki-sesami", "nuki-sesami", dryrun=False)

    service_file = tmp_path / "lib" / "systemd" / "system" / "nuki-sesami.service"
    assert service_file.exists()
    content = service_file.read_text()
    assert "ExecStart=/usr/local/bin/nuki-sesami -c /etc/nuki-sesami" in content

    mv_cmd = ["mv"] if os.geteuid() == 0 else ["sudo", "mv"]
    systemctl = get_systemctl()
    assert mock_run.call_count == 4
    mock_run.assert_any_call(
        [*mv_cmd, "-v", "-f", str(service_file), "/lib/systemd/system/nuki-sesami.service"],
        logger,
        check=True,
        dryrun=False,
    )
    mock_run.assert_any_call([*systemctl, "daemon-reload"], logger, check=True, dryrun=False)
    mock_run.assert_any_call([*systemctl, "enable", "nuki-sesami"], logger, check=True, dryrun=False)
    mock_run.assert_any_call([*systemctl, "start", "nuki-sesami"], logger, check=True, dryrun=False)


def test_create_systemd_service_mv_error_exits(tmp_path):
    logger = logging.getLogger("test-admin")
    err = subprocess.CalledProcessError(returncode=1, cmd=["mv"], stderr=b"permission denied")
    with (
        patch("shutil.which", return_value="/usr/local/bin/nuki-sesami"),
        patch("nuki_sesami.admin.run", side_effect=err),
        pytest.raises(SystemExit) as exc_info,
    ):
        create_systemd_service(logger, str(tmp_path), "/etc/nuki-sesami", "nuki-sesami", dryrun=False)

    assert exc_info.value.code == 1

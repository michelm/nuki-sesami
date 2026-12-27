import logging
import subprocess
from unittest.mock import MagicMock, patch

import pytest

from nuki_sesami.mosquitto import (
    _file_is_nonempty,
    _service_is_active,
    _user_exists_in_passwords,
    inspect_mosquitto_config,
    mosquitto_setup,
    render_mosquitto_acl,
)


def test_inspect_mosquitto_config_parses_main_and_dropins(tmp_path):
    conf_file = tmp_path / "mosquitto.conf"
    conf_dir = tmp_path / "conf.d"
    conf_dir.mkdir()

    conf_file.write_text("# main config\ninclude_dir /etc/mosquitto/conf.d\nlistener 1883 0.0.0.0\n")
    (conf_dir / "10-auth.conf").write_text(
        "allow_anonymous false\npassword_file /etc/mosquitto/custom_passwd\nacl_file /etc/mosquitto/acl\n"
    )

    info = inspect_mosquitto_config(str(conf_file), str(conf_dir))
    assert info.has_listener(1883) is True
    assert info.has_listener(8883) is False
    assert info.unique_password_files == ["/etc/mosquitto/custom_passwd"]
    assert info.allow_anonymous == [(False, str(conf_dir / "10-auth.conf"))]
    assert info.acl_files == [("/etc/mosquitto/acl", str(conf_dir / "10-auth.conf"))]
    assert info.complex_setup_reason is None


def test_mosquitto_setup_fresh_install_creates_passwords_and_dropin(tmp_path):
    conf_file = tmp_path / "mosquitto.conf"
    conf_dir = tmp_path / "conf.d"
    conf_dir.mkdir()
    conf_file.write_text("include_dir /etc/mosquitto/conf.d\n")
    dropin = conf_dir / "nuki-sesami.conf"

    logger = MagicMock(spec=logging.Logger)
    interactive_cmds: list[list[str]] = []
    installed_content: dict[str, str] = {}

    def fake_run(cmd, *_args, **_kwargs):
        if "install" in cmd and "apt-get" not in cmd:
            with open(cmd[-2], encoding="utf-8") as f:
                installed_content["text"] = f.read()

    with (
        patch("os.geteuid", return_value=1000),
        patch("nuki_sesami.mosquitto._mosquitto_binaries_present", return_value=False),
        patch("nuki_sesami.mosquitto._file_is_nonempty", return_value=False),
        patch("nuki_sesami.mosquitto._user_exists_in_passwords", return_value=False),
        patch(
            "nuki_sesami.mosquitto._run_interactive", side_effect=lambda cmd, *_a, **_kw: interactive_cmds.append(cmd)
        ),
        patch("nuki_sesami.mosquitto.run", side_effect=fake_run) as mock_run,
    ):
        mosquitto_setup(
            logger,
            port=1883,
            sesami_user="sesami",
            dryrun=False,
            conf_file=str(conf_file),
            conf_dir=str(conf_dir),
            dropin_file=str(dropin),
        )

    assert interactive_cmds == [
        ["sudo", "mosquitto_passwd", "-c", "/etc/mosquitto/passwords", "nuki"],
        ["sudo", "mosquitto_passwd", "/etc/mosquitto/passwords", "sesami"],
        ["sudo", "mosquitto_passwd", "/etc/mosquitto/passwords", "android"],
    ]
    assert "listener 1883\n" in installed_content["text"]
    assert "allow_anonymous false\n" in installed_content["text"]
    assert "password_file /etc/mosquitto/passwords\n" in installed_content["text"]

    mock_run.assert_any_call(["sudo", "apt-get", "update"], logger, check=True, dryrun=False)
    mock_run.assert_any_call(
        ["sudo", "apt-get", "install", "-y", "mosquitto", "mosquitto-clients"], logger, check=True, dryrun=False
    )
    mock_run.assert_any_call(
        ["sudo", "chown", "root:mosquitto", "/etc/mosquitto/passwords"], logger, check=True, dryrun=False
    )
    mock_run.assert_any_call(["sudo", "chmod", "0640", "/etc/mosquitto/passwords"], logger, check=True, dryrun=False)
    mock_run.assert_any_call(["sudo", "systemctl", "restart", "mosquitto.service"], logger, check=True, dryrun=False)
    mock_run.assert_any_call(
        ["sudo", "systemctl", "status", "--no-pager", "mosquitto.service"], logger, check=False, dryrun=False
    )


def test_mosquitto_setup_existing_install_is_idempotent_noop(tmp_path):
    conf_file = tmp_path / "mosquitto.conf"
    conf_dir = tmp_path / "conf.d"
    conf_dir.mkdir()
    conf_file.write_text("listener 1883\nallow_anonymous false\npassword_file /etc/mosquitto/passwords\n")
    dropin = conf_dir / "nuki-sesami.conf"

    logger = MagicMock(spec=logging.Logger)
    with (
        patch("os.geteuid", return_value=0),
        patch("nuki_sesami.mosquitto._mosquitto_binaries_present", return_value=True),
        patch("nuki_sesami.mosquitto._file_is_nonempty", return_value=True),
        patch("nuki_sesami.mosquitto._user_exists_in_passwords", return_value=True),
        patch("nuki_sesami.mosquitto._service_is_active", return_value=True),
        patch("nuki_sesami.mosquitto._run_interactive") as mock_interactive,
        patch("nuki_sesami.mosquitto.run") as mock_run,
    ):
        mosquitto_setup(
            logger,
            port=1883,
            sesami_user="sesami",
            dryrun=False,
            conf_file=str(conf_file),
            conf_dir=str(conf_dir),
            dropin_file=str(dropin),
        )

    mock_interactive.assert_not_called()
    assert not dropin.exists()
    called_cmds = [call.args[0] for call in mock_run.call_args_list]
    assert called_cmds == [
        ["systemctl", "enable", "mosquitto.service"],
        ["systemctl", "status", "--no-pager", "mosquitto.service"],
    ]


def test_mosquitto_setup_shared_broker_reuses_password_file_and_reloads(tmp_path):
    conf_file = tmp_path / "mosquitto.conf"
    conf_dir = tmp_path / "conf.d"
    conf_dir.mkdir()
    conf_file.write_text("include_dir /etc/mosquitto/conf.d\n")
    (conf_dir / "homeassistant.conf").write_text(
        "listener 1883\nallow_anonymous false\npassword_file /etc/mosquitto/ha_passwd\nacl_file /etc/mosquitto/acl\n"
    )
    dropin = conf_dir / "nuki-sesami.conf"

    logger = MagicMock(spec=logging.Logger)
    interactive_cmds: list[list[str]] = []

    def user_exists(_path, username, _sudo, _logger, **_kwargs):
        return username == "nuki"

    with (
        patch("os.geteuid", return_value=0),
        patch("nuki_sesami.mosquitto._mosquitto_binaries_present", return_value=True),
        patch("nuki_sesami.mosquitto._file_is_nonempty", return_value=True),
        patch("nuki_sesami.mosquitto._user_exists_in_passwords", side_effect=user_exists),
        patch("nuki_sesami.mosquitto._service_is_active", return_value=True),
        patch(
            "nuki_sesami.mosquitto._run_interactive", side_effect=lambda cmd, *_a, **_kw: interactive_cmds.append(cmd)
        ),
        patch("nuki_sesami.mosquitto.run") as mock_run,
    ):
        mosquitto_setup(
            logger,
            port=1883,
            sesami_user="my-sesami",
            dryrun=False,
            conf_file=str(conf_file),
            conf_dir=str(conf_dir),
            dropin_file=str(dropin),
        )

    # Reused shared password_file and only added missing users (no -c!)
    assert interactive_cmds == [
        ["mosquitto_passwd", "/etc/mosquitto/ha_passwd", "my-sesami"],
        ["mosquitto_passwd", "/etc/mosquitto/ha_passwd", "android"],
    ]
    # Reloaded via SIGHUP instead of restarting; no chown/chmod/install drop-in
    called_cmds = [call.args[0] for call in mock_run.call_args_list]
    assert ["systemctl", "reload", "mosquitto.service"] in called_cmds
    assert ["systemctl", "restart", "mosquitto.service"] not in called_cmds
    assert not any("chown" in cmd or "chmod" in cmd or "install" in cmd for cmd in called_cmds)
    # Warned about existing acl_file
    logger.warning.assert_called_once()
    assert "/etc/mosquitto/acl" in str(logger.warning.call_args)


def test_mosquitto_setup_warns_when_listener_exists_without_password_file(tmp_path):
    conf_file = tmp_path / "mosquitto.conf"
    conf_dir = tmp_path / "conf.d"
    conf_dir.mkdir()
    conf_file.write_text("listener 1883\nallow_anonymous true\n")
    dropin = conf_dir / "nuki-sesami.conf"

    logger = MagicMock(spec=logging.Logger)
    with (
        patch("os.geteuid", return_value=0),
        patch("nuki_sesami.mosquitto._mosquitto_binaries_present", return_value=True),
        patch("nuki_sesami.mosquitto._file_is_nonempty", return_value=True),
        patch("nuki_sesami.mosquitto._user_exists_in_passwords", return_value=True),
        patch("nuki_sesami.mosquitto._service_is_active", return_value=True),
        patch("nuki_sesami.mosquitto._run_interactive"),
        patch("nuki_sesami.mosquitto.run") as mock_run,
    ):
        mosquitto_setup(
            logger,
            port=1883,
            dryrun=False,
            conf_file=str(conf_file),
            conf_dir=str(conf_dir),
            dropin_file=str(dropin),
        )

    logger.warning.assert_called_once()
    assert "without a password_file" in logger.warning.call_args.args[0]
    called_cmds = [call.args[0] for call in mock_run.call_args_list]
    assert not any("install" in cmd for cmd in called_cmds)


@pytest.mark.parametrize(
    ("conf_text", "expected_match"),
    [
        ("auth_plugin /usr/lib/mosquitto_go_auth.so\n", "auth plugin"),
        ("plugin /usr/lib/mosquitto_dynamic_security.so\n", "auth plugin"),
        ("per_listener_settings true\n", "per_listener_settings"),
        ("password_file /etc/mosquitto/a\npassword_file /etc/mosquitto/b\n", "multiple password_file"),
    ],
)
def test_mosquitto_setup_refuses_complex_shared_brokers(tmp_path, conf_text, expected_match):
    conf_file = tmp_path / "mosquitto.conf"
    conf_dir = tmp_path / "conf.d"
    conf_dir.mkdir()
    conf_file.write_text(conf_text)

    logger = MagicMock(spec=logging.Logger)
    with (
        patch("os.geteuid", return_value=0),
        patch("nuki_sesami.mosquitto._mosquitto_binaries_present", return_value=True),
        patch("nuki_sesami.mosquitto._run_interactive") as mock_interactive,
        patch("nuki_sesami.mosquitto.run"),
        pytest.raises(RuntimeError, match=expected_match),
    ):
        mosquitto_setup(
            logger,
            conf_file=str(conf_file),
            conf_dir=str(conf_dir),
            dropin_file=str(conf_dir / "nuki-sesami.conf"),
        )

    mock_interactive.assert_not_called()


def test_mosquitto_setup_rolls_back_dropin_on_restart_failure(tmp_path):
    conf_file = tmp_path / "mosquitto.conf"
    conf_dir = tmp_path / "conf.d"
    conf_dir.mkdir()
    conf_file.write_text("include_dir /etc/mosquitto/conf.d\n")
    dropin = str(conf_dir / "nuki-sesami.conf")

    logger = MagicMock(spec=logging.Logger)
    restart_calls = 0

    def fake_run(cmd, *_args, **kwargs):
        nonlocal restart_calls
        if cmd == ["systemctl", "restart", "mosquitto.service"] and kwargs.get("check"):
            restart_calls += 1
            raise subprocess.CalledProcessError(1, cmd)

    with (
        patch("os.geteuid", return_value=0),
        patch("nuki_sesami.mosquitto._mosquitto_binaries_present", return_value=True),
        patch("nuki_sesami.mosquitto._file_is_nonempty", return_value=True),
        patch("nuki_sesami.mosquitto._user_exists_in_passwords", return_value=True),
        patch("nuki_sesami.mosquitto.run", side_effect=fake_run) as mock_run,
        pytest.raises(subprocess.CalledProcessError),
    ):
        mosquitto_setup(
            logger,
            conf_file=str(conf_file),
            conf_dir=str(conf_dir),
            dropin_file=dropin,
        )

    assert restart_calls == 1
    mock_run.assert_any_call(["rm", "-f", dropin], logger, check=False, dryrun=False)
    mock_run.assert_any_call(["systemctl", "restart", "mosquitto.service"], logger, check=False, dryrun=False)


def test_mosquitto_setup_dryrun_makes_no_changes(tmp_path):
    conf_file = tmp_path / "mosquitto.conf"
    conf_dir = tmp_path / "conf.d"
    conf_dir.mkdir()
    conf_file.write_text("include_dir /etc/mosquitto/conf.d\n")
    dropin = conf_dir / "nuki-sesami.conf"

    logger = MagicMock(spec=logging.Logger)
    with (
        patch("os.geteuid", return_value=0),
        patch("nuki_sesami.mosquitto._mosquitto_binaries_present", return_value=True),
        patch("nuki_sesami.mosquitto._file_is_nonempty", return_value=False),
        patch("subprocess.run") as mock_subproc,
        patch("nuki_sesami.mosquitto.run") as mock_run,
    ):
        mosquitto_setup(
            logger,
            dryrun=True,
            conf_file=str(conf_file),
            conf_dir=str(conf_dir),
            dropin_file=str(dropin),
        )

    mock_subproc.assert_not_called()
    assert not dropin.exists()
    assert all(call.kwargs.get("dryrun") is True for call in mock_run.call_args_list)
    logged = "\n".join(call.args[0] % call.args[1:] for call in logger.info.call_args_list)
    assert f"[dryrun] write '{dropin}' (mode 0644)" in logged
    assert "listener 1883" in logged
    assert "allow_anonymous false" in logged


def test_file_is_nonempty_and_service_is_active_run_without_sudo(tmp_path):
    missing = tmp_path / "missing"
    empty = tmp_path / "empty"
    empty.write_text("")
    nonempty = tmp_path / "passwords"
    nonempty.write_text("nuki:hash\n")

    assert _file_is_nonempty(str(missing)) is False
    assert _file_is_nonempty(str(empty)) is False
    assert _file_is_nonempty(str(nonempty)) is True

    active_proc = subprocess.CompletedProcess(["/usr/bin/systemctl"], 0)
    with (
        patch("shutil.which", return_value="/usr/bin/systemctl"),
        patch("subprocess.run", return_value=active_proc) as mock_run,
    ):
        assert _service_is_active("mosquitto.service") is True
    mock_run.assert_called_once_with(
        ["/usr/bin/systemctl", "is-active", "--quiet", "mosquitto.service"],
        check=False,
        capture_output=True,
    )


def test_user_exists_in_passwords_direct_read_and_sudo_fallback_logging(tmp_path):
    logger = MagicMock(spec=logging.Logger)
    passwords = tmp_path / "passwords"
    passwords.write_text("nuki:hash1\nsesami:hash2\n")

    # Directly readable: checks without sudo or extra log
    assert _user_exists_in_passwords(str(passwords), "sesami", ["sudo"], logger) is True
    assert _user_exists_in_passwords(str(passwords), "android", ["sudo"], logger) is False
    logger.info.assert_not_called()

    # Unreadable (PermissionError): logs clearly before invoking sudo grep
    grep_found = subprocess.CompletedProcess(["sudo", "grep"], 0)
    with (
        patch("builtins.open", side_effect=PermissionError("permission denied")),
        patch("subprocess.run", return_value=grep_found) as mock_run,
    ):
        assert _user_exists_in_passwords("/etc/mosquitto/passwords", "sesami", ["sudo"], logger) is True

    logger.info.assert_called_once_with(
        "checking if user '%s' exists in '%s' (requires sudo)",
        "sesami",
        "/etc/mosquitto/passwords",
    )
    mock_run.assert_called_once_with(
        ["sudo", "grep", "-qE", "--", "^sesami:", "/etc/mosquitto/passwords"],
        check=False,
        capture_output=True,
    )


def test_user_exists_in_passwords_escapes_regex_and_skips_sudo_on_dryrun():
    logger = MagicMock(spec=logging.Logger)
    grep_found = subprocess.CompletedProcess(["sudo", "grep"], 0)

    with (
        patch("builtins.open", side_effect=PermissionError("permission denied")),
        patch("subprocess.run", return_value=grep_found) as mock_run,
    ):
        assert _user_exists_in_passwords("/etc/mosquitto/passwords", "-john.doe[1]+", ["sudo"], logger) is True

    mock_run.assert_called_once_with(
        ["sudo", "grep", "-qE", "--", r"^-john\.doe\[1\]\+:", "/etc/mosquitto/passwords"],
        check=False,
        capture_output=True,
    )

    # Dry-run must never invoke sudo grep when password_file is unreadable
    logger.reset_mock()
    with (
        patch("builtins.open", side_effect=PermissionError("permission denied")),
        patch("subprocess.run") as mock_run,
    ):
        assert _user_exists_in_passwords("/etc/mosquitto/passwords", "sesami", ["sudo"], logger, dryrun=True) is False

    mock_run.assert_not_called()
    logger.info.assert_called_once()
    assert "[dryrun]" in logger.info.call_args.args[0]


def test_mosquitto_setup_warns_when_requested_port_missing_on_existing_config(tmp_path):
    conf_file = tmp_path / "mosquitto.conf"
    conf_dir = tmp_path / "conf.d"
    conf_dir.mkdir()
    conf_file.write_text("listener 1883\nallow_anonymous false\npassword_file /etc/mosquitto/passwords\n")
    dropin = conf_dir / "nuki-sesami.conf"

    logger = MagicMock(spec=logging.Logger)
    with (
        patch("os.geteuid", return_value=0),
        patch("nuki_sesami.mosquitto._mosquitto_binaries_present", return_value=True),
        patch("nuki_sesami.mosquitto._file_is_nonempty", return_value=True),
        patch("nuki_sesami.mosquitto._user_exists_in_passwords", return_value=True),
        patch("nuki_sesami.mosquitto._service_is_active", return_value=True),
        patch("nuki_sesami.mosquitto._run_interactive"),
        patch("nuki_sesami.mosquitto.run") as mock_run,
    ):
        mosquitto_setup(
            logger,
            port=1884,
            dryrun=False,
            conf_file=str(conf_file),
            conf_dir=str(conf_dir),
            dropin_file=str(dropin),
        )

    logger.warning.assert_called_once()
    warning_msg = logger.warning.call_args.args[0] % logger.warning.call_args.args[1:]
    assert "listeners: 1883" in warning_msg
    assert "requested port 1884" in warning_msg
    called_cmds = [call.args[0] for call in mock_run.call_args_list]
    assert not any("install" in cmd for cmd in called_cmds)


def test_mosquitto_setup_writes_tls_listener_in_dropin_dryrun(tmp_path):
    conf_file = tmp_path / "mosquitto.conf"
    conf_dir = tmp_path / "conf.d"
    conf_dir.mkdir()
    conf_file.write_text("include_dir /etc/mosquitto/conf.d\n")
    dropin = conf_dir / "nuki-sesami.conf"

    logger = MagicMock(spec=logging.Logger)
    with (
        patch("os.geteuid", return_value=0),
        patch("nuki_sesami.mosquitto._mosquitto_binaries_present", return_value=True),
        patch("nuki_sesami.mosquitto._file_is_nonempty", return_value=True),
        patch("nuki_sesami.mosquitto._user_exists_in_passwords", return_value=True),
        patch("nuki_sesami.mosquitto.run"),
    ):
        mosquitto_setup(
            logger,
            dryrun=True,
            conf_file=str(conf_file),
            conf_dir=str(conf_dir),
            dropin_file=str(dropin),
            tls_port=8883,
            cafile="/etc/mosquitto/certs/ca.crt",
            certfile="/etc/mosquitto/certs/server.crt",
            keyfile="/etc/mosquitto/certs/server.key",
        )

    logged = "\n".join(call.args[0] % call.args[1:] for call in logger.info.call_args_list)
    assert "listener 8883" in logged
    assert "cafile /etc/mosquitto/certs/ca.crt" in logged
    assert "certfile /etc/mosquitto/certs/server.crt" in logged
    assert "keyfile /etc/mosquitto/certs/server.key" in logged


def test_mosquitto_setup_rejects_tls_port_without_certs(tmp_path):
    conf_file = tmp_path / "mosquitto.conf"
    conf_dir = tmp_path / "conf.d"
    conf_dir.mkdir()
    conf_file.write_text("include_dir /etc/mosquitto/conf.d\n")
    dropin = conf_dir / "nuki-sesami.conf"

    logger = MagicMock(spec=logging.Logger)
    with (
        patch("os.geteuid", return_value=0),
        patch("nuki_sesami.mosquitto._mosquitto_binaries_present", return_value=True),
        patch("nuki_sesami.mosquitto._file_is_nonempty", return_value=True),
        patch("nuki_sesami.mosquitto._user_exists_in_passwords", return_value=True),
        patch("nuki_sesami.mosquitto.run"),
        pytest.raises(ValueError, match="cafile, certfile, and keyfile"),
    ):
        mosquitto_setup(
            logger,
            dryrun=True,
            conf_file=str(conf_file),
            conf_dir=str(conf_dir),
            dropin_file=str(dropin),
            tls_port=8883,
        )


def test_render_mosquitto_acl_least_privilege_and_validation():
    acl = render_mosquitto_acl("3807B7EC", sesami_user="sesami")
    assert "user nuki\ntopic readwrite nuki/3807B7EC/#" in acl
    assert "user sesami\ntopic read nuki/3807B7EC/#\ntopic write nuki/3807B7EC/lockAction" in acl
    assert "topic readwrite sesami/3807B7EC/#" in acl
    assert (
        "user android\ntopic read nuki/3807B7EC/#\ntopic read sesami/3807B7EC/#\ntopic write sesami/3807B7EC/request/state"
        in acl
    )

    with pytest.raises(ValueError, match="Invalid Nuki device ID"):
        render_mosquitto_acl("not-hex!")

    with pytest.raises(ValueError, match="Invalid Mosquitto username"):
        render_mosquitto_acl("3807B7EC", sesami_user="bad user")


def test_mosquitto_setup_writes_acl_file_and_references_in_dropin(tmp_path):
    conf_file = tmp_path / "mosquitto.conf"
    conf_dir = tmp_path / "conf.d"
    conf_dir.mkdir()
    conf_file.write_text("include_dir /etc/mosquitto/conf.d\n")
    dropin = conf_dir / "nuki-sesami.conf"
    acl_path = str(tmp_path / "nuki-sesami.acl")

    logger = MagicMock(spec=logging.Logger)
    with (
        patch("os.geteuid", return_value=0),
        patch("nuki_sesami.mosquitto._mosquitto_binaries_present", return_value=True),
        patch("nuki_sesami.mosquitto._file_is_nonempty", return_value=True),
        patch("nuki_sesami.mosquitto._user_exists_in_passwords", return_value=True),
        patch("nuki_sesami.mosquitto.run"),
    ):
        mosquitto_setup(
            logger,
            dryrun=True,
            conf_file=str(conf_file),
            conf_dir=str(conf_dir),
            dropin_file=str(dropin),
            acl=True,
            device="3807B7EC",
            acl_file=acl_path,
        )

    logged = "\n".join(call.args[0] % call.args[1:] for call in logger.info.call_args_list)
    assert f"[dryrun] write '{acl_path}' (mode 0640)" in logged
    assert "topic write sesami/3807B7EC/request/state" in logged
    assert f"acl_file {acl_path}" in logged


def test_mosquitto_setup_acl_requires_device(tmp_path):
    conf_file = tmp_path / "mosquitto.conf"
    conf_dir = tmp_path / "conf.d"
    conf_dir.mkdir()
    conf_file.write_text("include_dir /etc/mosquitto/conf.d\n")

    logger = MagicMock(spec=logging.Logger)
    with (
        patch("os.geteuid", return_value=0),
        patch("nuki_sesami.mosquitto._mosquitto_binaries_present", return_value=True),
        patch("nuki_sesami.mosquitto.run"),
        pytest.raises(ValueError, match="Nuki device ID"),
    ):
        mosquitto_setup(
            logger,
            dryrun=True,
            conf_file=str(conf_file),
            conf_dir=str(conf_dir),
            dropin_file=str(conf_dir / "nuki-sesami.conf"),
            acl=True,
            device=None,
        )

import json

from nuki_sesami.admin import build_parser
from nuki_sesami.config import SesamiConfig
from nuki_sesami.provisioning import (
    build_provisioning_payload,
    build_provisioning_uri,
    format_provisioning_output,
    render_qr_svg,
    render_qr_terminal,
)
from nuki_sesami.state import PushbuttonLogic


def _make_config(host: str = "192.168.1.50", *, tls: bool = False) -> SesamiConfig:
    return SesamiConfig.model_validate(
        {
            "nuki": {"device": "3807B7EC"},
            "mqtt": {
                "host": host,
                "port": 8883 if tls else 1883,
                "username": "sesami",
                "password": "super-secret-password",
                "tls": tls,
            },
            "bluetooth": {"macaddr": "B8:27:EB:B9:2A:F0", "channel": 4},
            "gpio": {"pushbutton": 2, "opendoor": 26, "openhold-mode": 20, "openclose-mode": 21},
            "pushbutton": PushbuttonLogic.openhold.name,
        }
    )


def test_segno_renders_terminal_and_svg_qr():
    uri = "nuki-sesami://configure?device=3807B7EC&host=192.168.1.50&port=1883&user=android&tls=0"

    terminal_qr = render_qr_terminal(uri)
    lines = terminal_qr.splitlines()
    assert len(lines) >= 10
    assert any(ch in terminal_qr for ch in ("█", "▀", "▄"))

    svg = render_qr_svg(uri)
    assert svg.startswith("<svg")
    assert "</svg>" in svg
    assert "<path" in svg


def test_provisioning_export_excludes_passwords_and_formats_outputs():
    cfg = _make_config(host="192.168.1.50", tls=True)
    payload = build_provisioning_payload(cfg, mqtt_username="android", bluetooth_name="raspi-door")

    assert payload["device"] == "3807B7EC"
    assert payload["transport"] == "auto"
    assert payload["mqtt"] == {
        "host": "192.168.1.50",
        "port": 8883,
        "username": "android",
        "tls": True,
    }
    assert payload["bluetooth"] == {
        "address": "B8:27:EB:B9:2A:F0",
        "name": "raspi-door",
        "channel": 4,
    }
    assert "super-secret-password" not in json.dumps(payload)

    uri = build_provisioning_uri(payload)
    assert uri.startswith("nuki-sesami://configure?")
    assert "device=3807B7EC" in uri
    assert "tls=1" in uri
    assert "super-secret-password" not in uri

    all_out = format_provisioning_output(cfg, output_format="all", bluetooth_name="raspi-door")
    assert uri in all_out
    assert "QR code" in all_out
    assert "super-secret-password" not in all_out

    assert format_provisioning_output(cfg, output_format="uri", bluetooth_name="raspi-door") == uri
    parsed_json = json.loads(format_provisioning_output(cfg, output_format="json", bluetooth_name="raspi-door"))
    assert parsed_json == payload
    assert format_provisioning_output(cfg, output_format="qr", bluetooth_name="raspi-door") == render_qr_terminal(uri)


def test_admin_parser_supports_export_config():
    parser = build_parser("3.1.0")
    args = parser.parse_args(
        ["export-config", "--export-format", "uri", "--export-host", "door.local", "--export-user", "phone"]
    )
    assert args.action == "export-config"
    assert args.export_format == "uri"
    assert args.export_host == "door.local"
    assert args.export_user == "phone"

from __future__ import annotations

import io
import json
import socket
from typing import TYPE_CHECKING
from urllib.parse import urlencode

import segno

if TYPE_CHECKING:
    from nuki_sesami.config import SesamiConfig

LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
PROVISIONING_SCHEME = "nuki-sesami"
PROVISIONING_HOST = "configure"


def _detect_lan_hostname(fallback: str) -> str:
    hostname = socket.gethostname()
    if hostname and hostname not in LOOPBACK_HOSTS:
        return hostname
    return fallback


def render_qr_terminal(text: str) -> str:
    """Renders a compact Unicode terminal QR code using segno."""
    qr = segno.make(text, micro=False)
    buf = io.StringIO()
    qr.terminal(out=buf, compact=True)
    return buf.getvalue().rstrip("\n")


def render_qr_svg(text: str, *, scale: int = 5, border: int = 2) -> str:
    """Renders an SVG QR code string using segno."""
    qr = segno.make(text, micro=False)
    buf = io.BytesIO()
    qr.save(buf, kind="svg", scale=scale, border=border, xmldecl=False, nl=False)
    return buf.getvalue().decode("utf-8")


def build_provisioning_payload(
    config: SesamiConfig,
    *,
    mqtt_host: str | None = None,
    mqtt_username: str = "android",
    bluetooth_name: str | None = None,
    transport: str = "auto",
) -> dict[str, object]:
    """Builds a password-free client provisioning payload from a server SesamiConfig."""
    host = mqtt_host or (
        _detect_lan_hostname(config.mqtt_host) if config.mqtt_host in LOOPBACK_HOSTS else config.mqtt_host
    )
    bt_name = bluetooth_name if bluetooth_name is not None else socket.gethostname()
    return {
        "version": 1,
        "device": config.nuki_device,
        "transport": transport,
        "mqtt": {
            "host": host,
            "port": config.mqtt_port,
            "username": mqtt_username,
            "tls": config.mqtt_tls,
        },
        "bluetooth": {
            "address": config.bluetooth_macaddr,
            "name": bt_name,
            "channel": config.bluetooth_channel,
        },
    }


def build_provisioning_uri(payload: dict[str, object]) -> str:
    """Encodes a provisioning payload as a compact `nuki-sesami://configure?...` deep link."""
    mqtt = payload.get("mqtt")
    bt = payload.get("bluetooth")
    params: list[tuple[str, str]] = []
    if device := payload.get("device"):
        params.append(("device", str(device)))
    if transport := payload.get("transport"):
        params.append(("transport", str(transport)))
    if isinstance(mqtt, dict):
        if host := mqtt.get("host"):
            params.append(("host", str(host)))
        if port := mqtt.get("port"):
            params.append(("port", str(port)))
        if user := mqtt.get("username"):
            params.append(("user", str(user)))
        params.append(("tls", "1" if mqtt.get("tls") else "0"))
    if isinstance(bt, dict):
        if addr := bt.get("address"):
            params.append(("bt_addr", str(addr)))
        if name := bt.get("name"):
            params.append(("bt_name", str(name)))
        if channel := bt.get("channel"):
            params.append(("bt_ch", str(channel)))
    return f"{PROVISIONING_SCHEME}://{PROVISIONING_HOST}?{urlencode(params)}"


def format_provisioning_output(
    config: SesamiConfig,
    *,
    output_format: str = "all",
    mqtt_host: str | None = None,
    mqtt_username: str = "android",
    bluetooth_name: str | None = None,
    transport: str = "auto",
) -> str:
    """Formats provisioning output as deep link, JSON, terminal QR code, or all combined."""
    payload = build_provisioning_payload(
        config,
        mqtt_host=mqtt_host,
        mqtt_username=mqtt_username,
        bluetooth_name=bluetooth_name,
        transport=transport,
    )
    uri = build_provisioning_uri(payload)
    if output_format == "uri":
        return uri
    if output_format == "json":
        return json.dumps(payload, indent=2)
    if output_format == "qr":
        return render_qr_terminal(uri)

    sections = [
        "Deep link (nuki-sesami-app):",
        uri,
        "",
        "QR code (scan in Settings -> Scan QR):",
        render_qr_terminal(uri),
        "",
        "JSON (paste in Settings -> Paste config):",
        json.dumps(payload, indent=2),
        "",
        "Note: MQTT password is intentionally omitted for security; enter it in the app after importing.",
    ]
    return "\n".join(sections)

import copy
import json

import pytest
from pydantic import ValidationError

from nuki_sesami.config import SesamiConfig, get_config
from nuki_sesami.state import PushbuttonLogic


def _base_config() -> dict:
    return {
        "nuki": {
            "device": "12345678",
        },
        "mqtt": {
            "host": "mqtt.example.com",
            "port": 1883,
            "username": "mqttuser",
            "password": "mqttpass",
        },
        "bluetooth": {
            "macaddr": "11:22:33:44:55:66",
            "channel": 1,
        },
        "gpio": {
            "pushbutton": 17,
            "opendoor": 18,
            "openhold-mode": 22,
            "openclose-mode": 23,
        },
        "pushbutton": PushbuttonLogic.openhold.name,
        "door-open-time": 40,
        "door-close-time": 10,
        "lock-unlatch-time": 4,
    }


def test_sesami_config():
    config = _base_config()
    sesami_config = SesamiConfig.model_validate(config)

    assert sesami_config.nuki_device == "12345678"
    assert sesami_config.mqtt_host == "mqtt.example.com"
    assert sesami_config.mqtt_port == 1883
    assert sesami_config.mqtt_username == "mqttuser"
    assert sesami_config.mqtt_password == "mqttpass"
    assert sesami_config.bluetooth_macaddr == "11:22:33:44:55:66"
    assert sesami_config.bluetooth_channel == 1
    assert sesami_config.bluetooth_backlog == 10
    assert sesami_config.gpio_pushbutton == 17
    assert sesami_config.gpio_opendoor == 18
    assert sesami_config.gpio_openhold_mode == 22
    assert sesami_config.gpio_openclose_mode == 23
    assert sesami_config.pushbutton == PushbuttonLogic.openhold
    assert sesami_config.door_open_time == 40
    assert sesami_config.door_close_time == 10
    assert sesami_config.lock_unlatch_time == 4
    assert sesami_config.web_host == "127.0.0.1"
    assert sesami_config.web_port == 8080


def test_sesami_config_custom_web():
    config = _base_config()
    config["web"] = {"host": "0.0.0.0", "port": 9090}
    sesami_config = SesamiConfig.model_validate(config)

    assert sesami_config.web_host == "0.0.0.0"
    assert sesami_config.web_port == 9090


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("mqtt", "port"), 0),
        (("mqtt", "port"), -1),
        (("mqtt", "port"), 65536),
        (("bluetooth", "channel"), 0),
        (("bluetooth", "channel"), 31),
        (("bluetooth", "backlog"), 0),
        (("bluetooth", "backlog"), -5),
        (("gpio", "pushbutton"), -1),
        (("gpio", "opendoor"), -1),
        (("gpio", "openhold-mode"), -1),
        (("gpio", "openclose-mode"), -1),
        (("door-open-time",), 0),
        (("door-open-time",), -1),
        (("door-close-time",), 0),
        (("lock-unlatch-time",), 0),
        (("web", "port"), 0),
        (("web", "port"), 65536),
    ],
)
def test_sesami_config_rejects_out_of_range_values(path, value):
    config = copy.deepcopy(_base_config())
    target = config
    for key in path[:-1]:
        target = target.setdefault(key, {})
    target[path[-1]] = value

    with pytest.raises(ValidationError):
        SesamiConfig.model_validate(config)


@pytest.mark.parametrize(
    "bad_device",
    ["", "   ", "3807B7EC/extra", "3807+7EC", "#", "not-hex!", " 3807B7EC"],
)
def test_sesami_config_rejects_invalid_nuki_device(bad_device):
    config = copy.deepcopy(_base_config())
    config["nuki"]["device"] = bad_device

    with pytest.raises(ValidationError, match="Nuki device ID"):
        SesamiConfig.model_validate(config)


@pytest.mark.parametrize(
    "bad_mac",
    ["", "11:22:33:44:55", "11:22:33:44:55:66:77", "11-22-33-44-55-66", "GG:22:33:44:55:66", "not-a-mac"],
)
def test_sesami_config_rejects_invalid_bluetooth_macaddr(bad_mac):
    config = copy.deepcopy(_base_config())
    config["bluetooth"]["macaddr"] = bad_mac

    with pytest.raises(ValidationError, match="Bluetooth MAC address"):
        SesamiConfig.model_validate(config)


def test_sesami_config_rejects_duplicate_gpio_pins():
    config = copy.deepcopy(_base_config())
    config["gpio"]["opendoor"] = config["gpio"]["pushbutton"]

    with pytest.raises(ValidationError, match="Duplicate GPIO pin assignments"):
        SesamiConfig.model_validate(config)


def test_sesami_config_rejects_empty_hosts():
    for section in ("mqtt", "web"):
        config = copy.deepcopy(_base_config())
        config.setdefault(section, {})["host"] = ""
        with pytest.raises(ValidationError):
            SesamiConfig.model_validate(config)


def test_get_config_missing_mqtt_section_with_auth_file_raises_validation_error(tmp_path):
    config = copy.deepcopy(_base_config())
    del config["mqtt"]
    (tmp_path / "config.json").write_text(json.dumps(config))
    (tmp_path / "auth.json").write_text(json.dumps({"username": "u", "password": "p"}))

    with pytest.raises(ValidationError):
        get_config(str(tmp_path))

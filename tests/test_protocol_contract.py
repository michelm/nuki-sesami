import json
from pathlib import Path

from nuki_sesami.lock import (
    NukiDoorsensorState,
    NukiLockAction,
    NukiLockState,
    NukiLockTrigger,
)
from nuki_sesami.state import DoorMode, DoorRequestState, DoorState

CONTRACT_PATH = Path(__file__).parent / "contracts" / "protocol_contract.json"


def _load_contract() -> dict:
    return json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))


def test_enum_values_match_protocol_contract() -> None:
    contract = _load_contract()["enums"]

    enum_map = {
        "door_state": DoorState,
        "door_mode": DoorMode,
        "door_request_state": DoorRequestState,
        "nuki_lock_state": NukiLockState,
        "nuki_doorsensor_state": NukiDoorsensorState,
        "nuki_lock_action": NukiLockAction,
        "nuki_lock_trigger": NukiLockTrigger,
    }

    for section, enum_cls in enum_map.items():
        expected = contract[section]
        actual = {member.name: int(member) for member in enum_cls}
        assert actual == expected, f"Protocol enum mismatch in '{section}': {actual} != {expected}"


def test_bluetooth_jsonrpc_contract_structure() -> None:
    bt = _load_contract()["bluetooth_jsonrpc"]

    status = bt["status_notification"]
    assert status["jsonrpc"] == "2.0"
    assert status["method"] == "status"
    params = status["params"]
    assert set(params.keys()) == {"nuki", "door", "relay", "version"}
    assert set(params["nuki"].keys()) == {"lock", "doorsensor"}
    assert set(params["door"].keys()) == {"state", "mode"}
    assert set(params["relay"].keys()) == {"openclose", "openhold", "opendoor"}
    assert NukiLockState(params["nuki"]["lock"]) == NukiLockState.locked
    assert NukiDoorsensorState(params["nuki"]["doorsensor"]) == NukiDoorsensorState.door_closed
    assert DoorState(params["door"]["state"]) == DoorState.closed
    assert DoorMode(params["door"]["mode"]) == DoorMode.openclose

    req = bt["set_request"]
    assert req["jsonrpc"] == "2.0"
    assert req["method"] == "set"
    assert DoorRequestState(req["params"]["door_request_state"]) == DoorRequestState.open

    alive = bt["alive_request"]
    assert alive == {"jsonrpc": "2.0", "method": "alive"}

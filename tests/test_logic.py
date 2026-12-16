from unittest.mock import MagicMock

from nuki_sesami.lock import NukiLockState
from nuki_sesami.logic import OpenHoldStrategy, OpenStrategy
from nuki_sesami.state import DoorState


def _make_door(state: DoorState, lock: NukiLockState = NukiLockState.locked) -> MagicMock:
    door = MagicMock()
    door.state = state
    door.lock = lock
    return door


def test_openhold_strategy_opens_and_holds_from_closed():
    door = _make_door(DoorState.closed)

    OpenHoldStrategy().on_pushbutton_pressed(door)

    assert door.state == DoorState.openhold
    door.unlatch.assert_called_once()
    door.close.assert_not_called()
    door.logger.info.assert_called_once_with(
        "[%s.pushbutton_pressed] state=%s, lock=%s", "OpenHoldStrategy", "closed", "locked"
    )


def test_openhold_strategy_closes_from_openhold():
    door = _make_door(DoorState.openhold, lock=NukiLockState.unlocked)

    OpenHoldStrategy().on_pushbutton_pressed(door)

    assert door.state == DoorState.closed
    door.close.assert_called_once()
    door.unlatch.assert_not_called()


def test_open_strategy_opens_from_closed():
    door = _make_door(DoorState.closed)

    OpenStrategy().on_pushbutton_pressed(door)

    assert door.state == DoorState.opened
    door.unlatch.assert_called_once()
    door.close.assert_not_called()

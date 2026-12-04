"""Tests for the manual override switch."""

from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest
from homeassistant.components.switch import SwitchEntityDescription
from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import State
from pytest_homeassistant_custom_component.common import mock_restore_cache

from custom_components.evse_load_balancer.const import Phase
from custom_components.evse_load_balancer.load_balancer_switch import (
    ATTR_LIMIT,
    ATTR_REASON,
    ATTR_SINCE,
    ManualOverrideSwitch,
)
from custom_components.evse_load_balancer.power_allocator import (
    ManualOverride,
    ManualOverrideReason,
)

ENTITY_ID = "switch.evse_load_balancer_manual_override"
SINCE = datetime(2026, 12, 4, 3, 45, tzinfo=UTC)


@pytest.fixture
def coordinator():
    """Create a mock coordinator without an active override."""
    coordinator = MagicMock()
    coordinator.config_entry.entry_id = "entry1"
    coordinator.manual_override = None
    coordinator.manual_override_active = False
    return coordinator


def _make_switch(hass, coordinator) -> ManualOverrideSwitch:
    switch = ManualOverrideSwitch(
        coordinator,
        SwitchEntityDescription(
            key="manual_override", translation_key="evse_manual_override"
        ),
    )
    switch.hass = hass
    switch.entity_id = ENTITY_ID
    return switch


def test_inactive_has_no_attributes(hass, coordinator):
    switch = _make_switch(hass, coordinator)

    assert switch.is_on is False
    assert switch.extra_state_attributes is None


def test_active_shows_reason_since_and_limit(hass, coordinator):
    coordinator.manual_override_active = True
    coordinator.manual_override = ManualOverride(
        reason=ManualOverrideReason.DETECTED,
        since=int(SINCE.timestamp()),
        limit=dict.fromkeys(Phase, 10),
    )
    switch = _make_switch(hass, coordinator)

    assert switch.is_on is True
    assert switch.extra_state_attributes == {
        ATTR_REASON: "detected",
        ATTR_SINCE: SINCE,
        ATTR_LIMIT: 10,
    }


def test_active_without_known_limit_omits_limit(hass, coordinator):
    coordinator.manual_override_active = True
    coordinator.manual_override = ManualOverride(
        reason=ManualOverrideReason.LOCKED, since=int(SINCE.timestamp()), limit=None
    )
    switch = _make_switch(hass, coordinator)

    assert switch.extra_state_attributes == {ATTR_REASON: "locked", ATTR_SINCE: SINCE}


async def test_turn_on_and_off_forward_to_coordinator(hass, coordinator):
    switch = _make_switch(hass, coordinator)
    switch.async_write_ha_state = MagicMock()

    await switch.async_turn_on()
    coordinator.set_manual_override.assert_called_once_with(active=True)

    await switch.async_turn_off()
    coordinator.set_manual_override.assert_called_with(active=False)


async def test_restores_user_lock_after_restart(hass, coordinator):
    mock_restore_cache(
        hass,
        (
            State(
                ENTITY_ID,
                STATE_ON,
                {ATTR_REASON: "locked", ATTR_SINCE: SINCE.isoformat(), ATTR_LIMIT: 10},
            ),
        ),
    )
    switch = _make_switch(hass, coordinator)

    await switch.async_added_to_hass()

    coordinator.set_manual_override.assert_called_once_with(
        active=True,
        limit=dict.fromkeys(Phase, 10),
        since=int(SINCE.timestamp()),
    )


async def test_restores_user_lock_without_limit_or_since(hass, coordinator):
    mock_restore_cache(hass, (State(ENTITY_ID, STATE_ON, {ATTR_REASON: "locked"}),))
    switch = _make_switch(hass, coordinator)

    await switch.async_added_to_hass()

    coordinator.set_manual_override.assert_called_once_with(
        active=True, limit=None, since=None
    )


@pytest.mark.parametrize(
    "last_state",
    [
        State(ENTITY_ID, STATE_ON, {ATTR_REASON: "detected", ATTR_LIMIT: 10}),
        State(ENTITY_ID, STATE_OFF, {}),
    ],
    ids=["detected", "off"],
)
async def test_does_not_restore_detected_override_or_off(
    hass, coordinator, last_state
):
    """Only a user lock survives a restart; the balancer starts from max."""
    mock_restore_cache(hass, (last_state,))
    switch = _make_switch(hass, coordinator)

    await switch.async_added_to_hass()

    coordinator.set_manual_override.assert_not_called()


async def test_nothing_to_restore_on_first_start(hass, coordinator):
    switch = _make_switch(hass, coordinator)

    await switch.async_added_to_hass()

    coordinator.set_manual_override.assert_not_called()

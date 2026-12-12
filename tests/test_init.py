"""Test component setup."""

from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.const import STATE_ON
from homeassistant.core import State
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    mock_restore_cache,
)

from custom_components.evse_load_balancer import config_flow as cf
from custom_components.evse_load_balancer.const import DOMAIN, Phase
from custom_components.evse_load_balancer.load_balancer_switch import (
    ATTR_LIMIT,
    ATTR_REASON,
    ATTR_SINCE,
)
from custom_components.evse_load_balancer.power_allocator import ManualOverrideReason

from .helpers.mock_charger import MockCharger


async def test_async_setup(hass):
    """Test the component gets setup."""
    assert await async_setup_component(hass, DOMAIN, {}) is True


async def test_restored_lock_holds_from_the_first_cycle(hass):
    """
    A lock restored by the switch is in place before the first balancing cycle.

    Platform setup can take longer than a cycle, so time is moved on while the
    platforms are set up. Had the balancing loop been running by then, that
    cycle would have started from the charger's max and raised the charger
    above the lock, and the lock restored afterwards would never lower it.
    """
    entry = MockConfigEntry(
        domain=DOMAIN, data={cf.CONF_FUSE_SIZE: 25, cf.CONF_PHASE_COUNT: 3}
    )
    entry.add_to_hass(hass)

    # As after a restart: the device and the switch exist from an earlier run,
    # and the switch was locked at 16A
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, entry.entry_id)}
    )
    switch_entity_id = (
        er.async_get(hass)
        .async_get_or_create(
            "switch",
            DOMAIN,
            f"{entry.entry_id}_manual_override",
            config_entry=entry,
            suggested_object_id="evse_manual_override",
        )
        .entity_id
    )
    mock_restore_cache(
        hass,
        [
            State(
                switch_entity_id,
                STATE_ON,
                {
                    ATTR_REASON: ManualOverrideReason.LOCKED.value,
                    ATTR_LIMIT: 16,
                    ATTR_SINCE: "2026-12-04T03:45:00+00:00",
                },
            )
        ],
    )

    charger = MockCharger(initial_current=16, max_current=20, charger_id="charger1")
    charger.set_can_charge(True)
    meter = MagicMock()
    meter.get_active_phase_current.return_value = 2  # Plenty of headroom

    forward_entry_setups = hass.config_entries.async_forward_entry_setups

    async def slow_forward_entry_setups(config_entry, platforms):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=5))
        await forward_entry_setups(config_entry, platforms)

    with (
        patch(
            "custom_components.evse_load_balancer.meter_factory",
            AsyncMock(return_value=meter),
        ),
        patch(
            "custom_components.evse_load_balancer.charger_factory",
            AsyncMock(return_value=charger),
        ),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            side_effect=slow_forward_entry_setups,
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    # Run a few balancing cycles with the loop started
    for seconds in (5, 10, 30):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
        await hass.async_block_till_done()

    assert charger.get_current_limit() == dict.fromkeys(Phase, 16)
    switch_state = hass.states.get(switch_entity_id)
    assert switch_state.state == STATE_ON
    assert switch_state.attributes[ATTR_LIMIT] == 16

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

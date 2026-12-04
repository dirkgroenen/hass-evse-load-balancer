"""Load Balancer switch platform."""

import logging
from datetime import datetime
from typing import Any

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.const import STATE_ON
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from .const import DOMAIN, Phase
from .coordinator import EVSELoadBalancerCoordinator
from .power_allocator import ManualOverrideReason

_LOGGER = logging.getLogger(__name__)

# State attributes of the manual override switch
ATTR_REASON = "reason"
ATTR_SINCE = "since"
ATTR_LIMIT = "limit"


class ManualOverrideSwitch(SwitchEntity, RestoreEntity):
    """
    Switch reflecting and controlling the charger's manual override.

    ON while a manual override holds the charger: either detected (the limit
    was changed outside the balancer) or locked by the user. The attributes
    show why, since when and at which limit.

    Turning it ON locks the charger at its current setting so the balancer
    won't auto-increase it (overcurrent cuts still apply). OFF releases the
    override and restores the charger's full requested capacity. A user lock
    is restored after a restart.
    """

    def __init__(
        self,
        coordinator: EVSELoadBalancerCoordinator,
        entity_description: SwitchEntityDescription,
    ) -> None:
        """Initialize the ManualOverrideSwitch."""
        super().__init__()
        self.entity_description = entity_description
        self._coordinator = coordinator
        self._attr_should_poll = False
        self._attr_has_entity_name = True
        self._attr_unique_id = (
            f"{coordinator.config_entry.entry_id}_{entity_description.key}"
        )
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self._coordinator.config_entry.entry_id)},
            name="EVSE Load Balancer",
            manufacturer="EnergyLabs",
            configuration_url=(
                "https://github.com/dirkgroenen/hass-evse-load-balancer"
            ),
        )

        coordinator.register_sensor(self)

    @property
    def is_on(self) -> bool:
        """Return whether a manual override is currently active."""
        return self._coordinator.manual_override_active

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return why and since when the charger is held, and at which limit."""
        override = self._coordinator.manual_override
        if override is None:
            return None

        attributes: dict[str, Any] = {
            ATTR_REASON: override.reason.value,
            ATTR_SINCE: dt_util.utc_from_timestamp(override.since),
        }
        if override.limit:
            # Lowest phase limit: what synced chargers are held at
            attributes[ATTR_LIMIT] = min(override.limit.values())
        return attributes

    async def async_added_to_hass(self) -> None:
        """Restore a user lock after a restart."""
        await super().async_added_to_hass()

        last_state = await self.async_get_last_state()
        if (
            last_state is None
            or last_state.state != STATE_ON
            or last_state.attributes.get(ATTR_REASON) != ManualOverrideReason.LOCKED
        ):
            # Only a user lock is restored. A detected override is not: after a
            # restart the balancer starts from the charger's max again.
            return

        limit = last_state.attributes.get(ATTR_LIMIT)
        since = _parse_since(last_state.attributes.get(ATTR_SINCE))
        self._coordinator.set_manual_override(
            active=True,
            limit=(
                dict.fromkeys(Phase, int(limit))
                if isinstance(limit, int | float) and limit > 0
                else None
            ),
            since=int(since.timestamp()) if since else None,
        )
        _LOGGER.info("Restored manual override lock (limit: %sA)", limit)

    async def async_turn_on(self, **kwargs: Any) -> None:  # noqa: ARG002
        """Lock the charger at its current setting."""
        self._coordinator.set_manual_override(active=True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:  # noqa: ARG002
        """Release the manual override."""
        self._coordinator.set_manual_override(active=False)
        self.async_write_ha_state()

    async def async_will_remove_from_hass(self) -> None:
        """Unregister the switch from the coordinator."""
        await super().async_will_remove_from_hass()
        self._coordinator.unregister_sensor(self)


def _parse_since(value: Any) -> datetime | None:
    """Parse a restored `since` attribute (ISO string after a restart)."""
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        return dt_util.parse_datetime(value)
    return None

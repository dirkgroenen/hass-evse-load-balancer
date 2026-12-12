"""EVSE Load Balancer Integration."""

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv

from . import config_flow as cf
from .chargers import Charger, charger_factory
from .const import DOMAIN
from .coordinator import EVSELoadBalancerCoordinator
from .meters import Meter, meter_factory

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.SENSOR,
    Platform.SWITCH,
]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: dict) -> bool:  # noqa: ARG001
    """Set up the EVSE Load Balancer integration."""
    hass.data.setdefault(DOMAIN, {})
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up EVSE Load Balancer from a config entry."""
    meter: Meter = await meter_factory(
        hass,
        entry,
        entry.data.get(cf.CONF_CUSTOM_PHASE_CONFIG, False),
        entry.data.get(cf.CONF_METER_DEVICE),
    )
    charger: Charger = await charger_factory(
        hass, entry, entry.data.get(cf.CONF_CHARGER_DEVICE)
    )

    _LOGGER.info(
        "Setting up entry with meter '%s' and charger '%s'",
        meter.__class__.__name__,
        charger.__class__.__name__,
    )

    coordinator = EVSELoadBalancerCoordinator(
        hass=hass,
        config_entry=entry,
        meter=meter,
        charger=charger,
    )
    hass.data[DOMAIN][entry.entry_id] = coordinator

    await coordinator.async_setup()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Only start balancing once the entities are added, so that a manual
    # override lock restored by the switch is in place before the first cycle
    coordinator.async_start()

    _LOGGER.debug("EVSE Load Balancer initialized for %s", entry.entry_id)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    coordinator: EVSELoadBalancerCoordinator = hass.data[DOMAIN].get(entry.entry_id)
    await coordinator.async_unload()  # Call coordinator's own unload method

    # Unload platforms
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    if unloaded and coordinator:  # Ensure coordinator was found before trying to pop
        hass.data[DOMAIN].pop(entry.entry_id, None)

    return unloaded  # Return the result of unloading platforms

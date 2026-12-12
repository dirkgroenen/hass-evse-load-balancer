"""Amina Charger implementation using direct MQTT communication."""

import logging
from enum import StrEnum, unique

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntry

from ..const import (  # noqa: TID252
    CHARGER_MANUFACTURER_AMINA,
    HA_INTEGRATION_DOMAIN_MQTT,
    Z2M_DEVICE_IDENTIFIER_DOMAIN,
    Phase,
)
from .charger import Charger, PhaseMode
from .util.zigbee2mqtt import Zigbee2Mqtt


@unique
class AminaPropertyMap(StrEnum):
    """
    Map Amina charger properties.

    @see https://www.zigbee2mqtt.io/devices/amina_S.html
    """

    ChargeLimit = "charge_limit"
    HardwareCurrentLimit = "hardware_current_limit"
    SinglePhase = "single_phase"
    EvConnected = "ev_connected"
    EvStatus = "ev_status"
    Charging = "charging"
    State = "state"

    @staticmethod
    def gettable() -> list[StrEnum]:
        """Define properties that can be fetched via a /get request."""
        return [
            AminaPropertyMap.ChargeLimit,
            AminaPropertyMap.HardwareCurrentLimit,
            AminaPropertyMap.SinglePhase,
            AminaPropertyMap.State,
        ]


@unique
class AminaStatusMap(StrEnum):
    """Map Amina charger statuses to string representations."""

    Charging = "charging"
    ReadyToCharge = "ready_to_charge"


@unique
class AminaStateMap(StrEnum):
    """Map Amina charger states to string representations."""

    On = "ON"
    Off = "OFF"


# Hardware limits for Amina S
AMINA_HW_MAX_CURRENT = 32
AMINA_HW_MIN_CURRENT = 6


class AminaCharger(Zigbee2Mqtt, Charger):
    """Representation of an Amina S Charger using MQTT."""

    _LOGGER = logging.getLogger(__name__)

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        device: DeviceEntry,
    ) -> None:
        """Initialize the Amina Charger instance."""
        Zigbee2Mqtt.__init__(
            self,
            hass=hass,
            z2m_name=device.name,
            state_cache=dict.fromkeys([e.value for e in AminaPropertyMap], None),
            gettable_properties={e.value for e in AminaPropertyMap.gettable()},
        )
        Charger.__init__(self, hass=hass, config_entry=config_entry, device=device)

        # Track what we last commanded to handle hardware normalization
        # Note: See https://github.com/dirkgroenen/hass-evse-load-balancer/pull/72#discussion_r2503237801
        # discussing how this should ideally be removed out of the charger
        # and moved to the coordinator/powerallocator.
        self._last_commanded_limit: dict[Phase, int] | None = None

        # Whether the charger is switched OFF because *we* paused it (sub-6A
        # request). Only then do we switch it back ON: the on/off switch may also
        # be used by other integrations (e.g. a price scheduler), and an external
        # OFF must be respected.
        self._paused_by_us: bool = False

    @staticmethod
    def is_charger_device(device: DeviceEntry) -> bool:
        """Check if the given device is an Amina charger."""
        return any(
            (
                id_domain == HA_INTEGRATION_DOMAIN_MQTT
                and id_value.startswith(Z2M_DEVICE_IDENTIFIER_DOMAIN)
                and device.manufacturer == CHARGER_MANUFACTURER_AMINA
            )
            for id_domain, id_value in device.identifiers
        )

    async def async_setup(self) -> None:
        """Set up the Amina charger."""
        await self.async_setup_mqtt()

    def _on_state_initialized(self) -> None:
        """Act on the initial state, read once MQTT is connected."""
        self._restore_pause_ownership()

    def _restore_pause_ownership(self) -> None:
        """
        Re-claim a pause of ours that survived a restart.

        Pause ownership only lives in memory. OFF with exactly our 6A pause
        floor is the signature of our own pause, so treat it as ours; otherwise
        the charger would never be switched back ON after a restart.
        """
        if (
            self._is_switched_off()
            and self._state_cache.get(AminaPropertyMap.ChargeLimit)
            == AMINA_HW_MIN_CURRENT
        ):
            self._LOGGER.debug(
                "Charger is OFF at the %sA pause floor on startup, "
                "assuming it was paused by us",
                AMINA_HW_MIN_CURRENT,
            )
            self._paused_by_us = True

    async def set_phase_mode(
        self, mode: PhaseMode, _phase: Phase | None = None
    ) -> None:
        """Set the phase mode of the charger."""
        single_phase = "enable" if mode == PhaseMode.SINGLE else "disable"
        await self._async_mqtt_publish(
            topic=self._topic_set, payload={AminaPropertyMap.SinglePhase: single_phase}
        )

    async def set_current_limit(self, limit: dict[Phase, int]) -> None:
        """
        Set the charger limit and manage ON/OFF around the 6A hardware clamp.

        Hardware constraint: Amina cannot go below 6A when ON.
        Solution: pause by sending OFF (+ the 6A floor) when below 6A. Only
        switch the charger back ON if we paused it ourselves; otherwise only the
        charge limit is sent, so an OFF set by someone else (e.g. a price
        scheduler) is respected.
        """
        requested_current = min(limit.values()) if limit else 0

        # Store what we commanded for later normalization
        self._last_commanded_limit = dict(limit)

        # Below hardware minimum: pause by switching OFF
        if requested_current < AMINA_HW_MIN_CURRENT:
            # Take ownership of the pause unless the charger was already
            # switched off by someone else. Unknown state counts as ON, so a
            # pause is never left without a matching resume.
            if not self._is_switched_off():
                self._paused_by_us = True
            self._LOGGER.debug(
                "Requested %sA < %sA minimum, sending OFF + limit=%sA "
                "(paused by us: %s)",
                requested_current,
                AMINA_HW_MIN_CURRENT,
                AMINA_HW_MIN_CURRENT,
                self._paused_by_us,
            )
            await self._async_mqtt_publish(
                topic=self._topic_set,
                payload={
                    AminaPropertyMap.State: AminaStateMap.Off,
                    AminaPropertyMap.ChargeLimit: AMINA_HW_MIN_CURRENT,
                },
            )
            return

        # At or above minimum: send the limit, capped at the hardware max.
        current_value = min(requested_current, self._get_hardware_max_current())
        payload: dict[str, str | int] = {AminaPropertyMap.ChargeLimit: current_value}

        # Resume only a pause we initiated ourselves.
        if self._paused_by_us:
            payload[AminaPropertyMap.State] = AminaStateMap.On
            self._paused_by_us = False

        self._LOGGER.debug(
            "Requested %sA, sending %s",
            requested_current,
            payload,
        )
        await self._async_mqtt_publish(topic=self._topic_set, payload=payload)

    def get_current_limit(self) -> dict[Phase, int] | None:
        """
        Get the current charger limit in amps.

        The on/off switch is deliberately ignored: it may be toggled by other
        integrations (e.g. a price scheduler), which is not a change of the
        charge limit and must not be detected as a manual override.

        When we commanded <6A (pausing the charger, which keeps the 6A floor we
        set), we return what we commanded, not what hardware reports. A real
        change of the charge limit by someone else is still reported as is, so
        it can be detected as a manual override.
        """
        current_limit_val = self._state_cache.get(AminaPropertyMap.ChargeLimit)

        if current_limit_val is None:
            return self._last_commanded_limit

        current_limit_int = int(current_limit_val)

        # Our own sub-6A pause: the charger holds the 6A floor we set.
        if (
            self._last_commanded_limit is not None
            and min(self._last_commanded_limit.values()) < AMINA_HW_MIN_CURRENT
            and current_limit_int == AMINA_HW_MIN_CURRENT
        ):
            return dict(self._last_commanded_limit)

        # The Amina S has synced phase limits, so the allocator only compares
        # min() across phases. Report the limit uniformly on every phase, also in
        # single-phase mode: zeroing the unused phases would force min() to 0,
        # making every reading look like a change (and a manual override).
        return dict.fromkeys(Phase, current_limit_int)

    def _is_switched_off(self) -> bool:
        """Return whether the charger is known to be switched OFF."""
        state_val = self._state_cache.get(AminaPropertyMap.State)
        return state_val is False or (
            isinstance(state_val, str) and state_val.upper() == AminaStateMap.Off
        )

    def get_max_current_limit(self) -> dict[Phase, int] | None:
        """Get the hardware maximum current limit of the charger."""
        return dict.fromkeys(Phase, self._get_hardware_max_current())

    def _get_hardware_max_current(self) -> int:
        """
        Get the charger's configured maximum current (hardware_current_limit).

        Falls back to the absolute Amina S maximum when the value is not (yet)
        known or outside the valid range.
        """
        value = self._state_cache.get(AminaPropertyMap.HardwareCurrentLimit)
        if value is None:
            return AMINA_HW_MAX_CURRENT

        try:
            hw_limit = int(float(value))
        except (TypeError, ValueError):
            self._LOGGER.warning(
                "Invalid hardware_current_limit '%s', assuming %sA",
                value,
                AMINA_HW_MAX_CURRENT,
            )
            return AMINA_HW_MAX_CURRENT

        if not AMINA_HW_MIN_CURRENT <= hw_limit <= AMINA_HW_MAX_CURRENT:
            self._LOGGER.warning(
                "hardware_current_limit %sA outside %s-%sA, assuming %sA",
                hw_limit,
                AMINA_HW_MIN_CURRENT,
                AMINA_HW_MAX_CURRENT,
                AMINA_HW_MAX_CURRENT,
            )
            return AMINA_HW_MAX_CURRENT

        return hw_limit

    def car_connected(self) -> bool:
        """Return whether the car is connected."""
        return bool(self._state_cache.get(AminaPropertyMap.EvConnected, False))

    def is_charging(self) -> bool:
        """Return whether the car is charging."""
        return bool(self._state_cache.get(AminaPropertyMap.Charging, False))

    def can_charge(self) -> bool:
        """Return if car is connected and accepting charge."""
        if not self.car_connected():
            return False

        ev_status = str(
            self._state_cache.get(AminaPropertyMap.EvStatus, "unknown")
        ).lower()

        return (
            ev_status in (AminaStatusMap.Charging, AminaStatusMap.ReadyToCharge)
            or "connected" in ev_status
        )

    def has_synced_phase_limits(self) -> bool:
        """Return whether the charger has synced phase limits."""
        return True

    async def async_unload(self) -> None:
        """Unload the Amina charger."""
        await self.async_unload_mqtt()

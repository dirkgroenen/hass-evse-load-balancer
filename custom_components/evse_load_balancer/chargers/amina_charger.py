"""Amina Charger implementation using direct MQTT communication."""

import logging
from enum import StrEnum, unique
from time import monotonic
from typing import Any

from homeassistant.components.mqtt.models import ReceiveMessage
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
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
    # Measurements, used to detect charging when the status is stale
    TotalActivePower = "total_active_power"  # kW
    CurrentL1 = "current"  # A
    CurrentL2 = "current_phase_b"  # A
    CurrentL3 = "current_phase_c"  # A

    @staticmethod
    def gettable() -> list[StrEnum]:
        """Define properties that can be fetched via a /get request."""
        return [
            AminaPropertyMap.ChargeLimit,
            AminaPropertyMap.HardwareCurrentLimit,
            AminaPropertyMap.SinglePhase,
            AminaPropertyMap.State,
            # Reading ev_status also refreshes ev_connected and charging: Z2M
            # derives all three from the same evStatus bitmap.
            AminaPropertyMap.EvStatus,
        ]


@unique
class AminaStatusMap(StrEnum):
    """
    Map Amina ev_status values, lowercased and without the ", Derated" suffix.

    @see https://github.com/Koenkk/zigbee-herdsman-converters/blob/master/src/devices/amina.ts
    """

    NotConnected = "not connected"
    EvConnected = "ev connected"
    ReadyToCharge = "ready to charge"
    Charging = "charging"
    ChargingPaused = "charging paused"


# ev_status values meaning a car is connected
AMINA_CONNECTED_STATUSES = (
    AminaStatusMap.EvConnected,
    AminaStatusMap.ReadyToCharge,
    AminaStatusMap.Charging,
    AminaStatusMap.ChargingPaused,
)


@unique
class AminaStateMap(StrEnum):
    """Map Amina charger states to string representations."""

    On = "ON"
    Off = "OFF"


# Hardware limits for Amina S
AMINA_HW_MAX_CURRENT = 32
AMINA_HW_MIN_CURRENT = 6

# Measured load that means the charger is delivering current, whatever its
# status says (a single-phase car at the 6A minimum draws ~1.4kW).
AMINA_DRAWING_POWER_THRESHOLD_KW = 1.0
AMINA_DRAWING_CURRENT_THRESHOLD_A = 2.0

# Minimum seconds between re-reads of a status that contradicts the load
AMINA_STATUS_REFRESH_INTERVAL = 60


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

        # A lost Zigbee report can leave ev_status stale ("Not Connected" while
        # charging) for a whole session, as it is only reported on change.
        # Track a status contradicting the measured load, so it is logged once
        # and re-read at a limited rate.
        self._status_mismatch: bool = False
        self._last_status_refresh: float | None = None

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

    @callback
    def message_received(self, msg: ReceiveMessage) -> None:
        """Handle a state message, then check the status against the load."""
        super().message_received(msg)
        self._check_status_matches_load()

    def car_connected(self) -> bool:
        """
        Return whether the car is connected.

        A charger delivering current has a car connected, also when a lost
        Zigbee report left ev_status stale ("Not Connected" while charging).
        """
        return self._status_says_connected() or self._is_drawing_power()

    def is_charging(self) -> bool:
        """Return whether the car is charging (reported, or measured)."""
        return (
            bool(self._state_cache.get(AminaPropertyMap.Charging, False))
            or self._get_status() == AminaStatusMap.Charging
            or self._is_drawing_power()
        )

    def can_charge(self) -> bool:
        """
        Return if car is connected and accepting charge.

        Every status with a car connected counts, also "Charging Paused": the
        balancer must keep managing a paused session to be able to resume it.
        """
        return self.car_connected()

    def _get_status(self) -> str | None:
        """Return ev_status lowercased and without the ", Derated" suffix."""
        status = self._state_cache.get(AminaPropertyMap.EvStatus)
        if not isinstance(status, str):
            return None
        return status.split(",", 1)[0].strip().lower()

    def _status_says_connected(self) -> bool:
        """Return whether the reported status says a car is connected."""
        return (
            bool(self._state_cache.get(AminaPropertyMap.EvConnected, False))
            or self._get_status() in AMINA_CONNECTED_STATUSES
        )

    def _is_drawing_power(self) -> bool:
        """
        Return whether the measured load shows the charger delivering current.

        total_active_power decides when known, as it is re-read along with the
        status when the two disagree; the per-phase currents are only used
        when it is unknown.
        """
        power = self._as_float(self._state_cache.get(AminaPropertyMap.TotalActivePower))
        if power is not None:
            return power >= AMINA_DRAWING_POWER_THRESHOLD_KW
        return any(
            current is not None and current >= AMINA_DRAWING_CURRENT_THRESHOLD_A
            for current in (
                self._as_float(self._state_cache.get(prop))
                for prop in (
                    AminaPropertyMap.CurrentL1,
                    AminaPropertyMap.CurrentL2,
                    AminaPropertyMap.CurrentL3,
                )
            )
        )

    def _check_status_matches_load(self) -> None:
        """
        Detect a status contradicting the measured load.

        The charger is then treated as charging (see car_connected()). Warn
        once, and re-read status and power from the charger at a limited rate:
        either one may be the stale value.
        """
        if self._status_says_connected() or not self._is_drawing_power():
            self._status_mismatch = False
            return

        if not self._status_mismatch:
            self._status_mismatch = True
            self._LOGGER.warning(
                "Amina '%s' is drawing current (total_active_power: %s kW) but "
                "reports ev_status '%s'; treating it as charging and re-reading "
                "its status",
                self._z2m_name,
                self._state_cache.get(AminaPropertyMap.TotalActivePower),
                self._state_cache.get(AminaPropertyMap.EvStatus),
            )
        self._request_status_refresh()

    def _request_status_refresh(self) -> None:
        """Re-read status and power from the charger, at most once per interval."""
        now = monotonic()
        if (
            self._last_status_refresh is not None
            and now - self._last_status_refresh < AMINA_STATUS_REFRESH_INTERVAL
        ):
            return
        self._last_status_refresh = now
        # The response arrives on the state topic and updates the cache
        self.hass.async_create_task(
            self._async_mqtt_publish(
                topic=self._topic_get_base,
                payload={
                    AminaPropertyMap.EvStatus: "",
                    AminaPropertyMap.TotalActivePower: "",
                },
            )
        )

    @staticmethod
    def _as_float(value: Any) -> float | None:
        """Return value as a float, or None when it is not numeric."""
        if isinstance(value, bool) or value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    def has_synced_phase_limits(self) -> bool:
        """Return whether the charger has synced phase limits."""
        return True

    async def async_unload(self) -> None:
        """Unload the Amina charger."""
        await self.async_unload_mqtt()

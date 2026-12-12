"""PowerAllocator for managing charger power allocation."""

import logging
from dataclasses import dataclass
from enum import StrEnum, unique
from math import floor
from time import time

from .chargers.charger import Charger
from .const import Phase

_LOGGER = logging.getLogger(__name__)


@unique
class ManualOverrideReason(StrEnum):
    """Why a charger is held by a manual override."""

    # The charger limit was changed outside the balancer
    DETECTED = "detected"
    # Locked by the user via the manual override switch
    LOCKED = "locked"


@dataclass(frozen=True)
class ManualOverride:
    """
    An active manual override.

    While active the balancer won't raise the charger above `limit`;
    overcurrent cuts still apply.
    """

    reason: ManualOverrideReason
    since: int
    limit: dict[Phase, int] | None


class ChargerState:
    """Tracks internal allocation state for a single charger."""

    def __init__(self, charger: Charger) -> None:
        """Initialize charger state."""
        self.charger = charger
        self.requested_current: dict[Phase, int] | None = None
        self.last_calculated_current: dict[Phase, int] | None = None
        self.last_applied_current: dict[Phase, int] | None = None
        self.last_update_time: int = 0
        self.manual_override_detected: bool = False
        # The manual override holding requested_current, if any. Kept separate
        # from manual_override_detected: that flag is auto-cleared by
        # update_allocation() on any applied change (including safety cuts),
        # while the override lasts until it is lifted: by a new session (a
        # detected override) or by the switch. A user lock is restored after a
        # restart by the switch entity.
        self.override_reason: ManualOverrideReason | None = None
        self.override_since: int | None = None
        self.initialized: bool = False
        self._active_session: bool = False

    @property
    def manual_override_locked(self) -> bool:
        """Return whether the user locked the charger via the switch."""
        return self.override_reason == ManualOverrideReason.LOCKED

    def initialize(self) -> bool:
        """Initialize with current charger settings."""
        if self.initialized:
            _LOGGER.debug("Charger %s already initialized", self.charger.id)
            return True

        current_limits = self.charger.get_current_limit()
        if current_limits:
            if self.manual_override_locked:
                # A lock restored before initialization keeps its limit, or
                # holds the charger at its current setting. A charger set above
                # the lock while we weren't running counts as a change made
                # while locked: the lock moves to the new setting, as in
                # detect_manual_override(). A setting below the lock may be a
                # cut of ours, so the lock is kept.
                lock = self.requested_current
                if lock is None or any(
                    current_limits.get(phase, 0) > limit
                    for phase, limit in lock.items()
                ):
                    lock = current_limits
                self.requested_current = dict(lock)
            else:
                # Start from the charger's max, the same as when a new session
                # starts. Initialization happens on the first allocation after a
                # (re)start, typically in a session that is already running and
                # is therefore never seen as a new one. Taking the current limit
                # as requested would cap that whole session at a possibly
                # reduced value, as we can't tell whether it was set by us
                # before the restart or by the user. The applied limit is left
                # as is, so nothing jumps: the limit is only raised gradually as
                # headroom allows.
                max_limits = self.get_max_current_limit()
                self.requested_current = dict(max_limits or current_limits)
            self.last_applied_current = dict(current_limits)
            self._active_session = self.charger.can_charge()
            _LOGGER.info(
                "Charger initialized with limits: %s, requested: %s",
                current_limits,
                self.requested_current,
            )
            self.initialized = True
            return True

        _LOGGER.warning("Could not initialize charger - no current limits available")
        return False

    def detect_manual_override(self) -> None:
        """Detect and take care of manual override implications."""
        current_setting = self.get_current_limit()

        if not current_setting:
            return

        is_charging = self.charger.can_charge()

        # A deliberate user lock survives session changes; only the switch
        # releases it.
        if is_charging and not self._active_session and self.manual_override_locked:
            self._active_session = True

        elif is_charging and not self._active_session:
            max_limits = self.charger.get_max_current_limit()
            if max_limits:
                self.requested_current = dict(max_limits)
                # A new session lifts a detected override
                self._clear_override()
                _LOGGER.info(
                    "New charging session detected for %s, resetting to maximum: %s",
                    self.charger.id,
                    max_limits,
                )
                self._active_session = True

        # Check if current differs from what we last set
        elif (
            self.last_applied_current
            and current_setting
            and any(
                current_setting[phase] != self.last_applied_current[phase]
                for phase in current_setting
            )
        ):
            self.requested_current = dict(current_setting)
            self.last_applied_current = dict(current_setting)
            self.manual_override_detected = True
            # A user lock stays a lock, now holding the new setting
            if not self.manual_override_locked:
                self._set_override(ManualOverrideReason.DETECTED)
            _LOGGER.info(
                "Manual override detected for charger. New requested current: %s",
                current_setting,
            )

        # Always set active_session
        self._active_session = is_charging

    def set_manual_override(
        self,
        *,
        active: bool,
        limit: dict[Phase, int] | None = None,
        since: int | None = None,
    ) -> None:
        """
        Manually lock or release the charger's requested capacity.

        Locking freezes requested_current at `limit` (given when a lock is
        restored after a restart) or else at the charger's current setting, so
        the balancer won't increase it; overcurrent cuts still apply. Releasing
        restores requested_current to the charger's maximum, mirroring the
        new-session reset in detect_manual_override().
        """
        if active:
            lock_limit = limit or self.get_current_limit()
            if lock_limit:
                self.requested_current = dict(lock_limit)
            self._set_override(ManualOverrideReason.LOCKED, since=since)
        else:
            max_limits = self.charger.get_max_current_limit()
            if max_limits:
                self.requested_current = dict(max_limits)
            self._clear_override()
            self.manual_override_detected = False

    def get_manual_override(self) -> ManualOverride | None:
        """Return the active manual override, if any."""
        if self.override_reason is None or self.override_since is None:
            return None
        return ManualOverride(
            reason=self.override_reason,
            since=self.override_since,
            limit=dict(self.requested_current) if self.requested_current else None,
        )

    def _set_override(
        self, reason: ManualOverrideReason, *, since: int | None = None
    ) -> None:
        self.override_reason = reason
        self.override_since = since if since is not None else int(time())

    def _clear_override(self) -> None:
        self.override_reason = None
        self.override_since = None

    def get_current_limit(self) -> dict[Phase, int] | None:
        """Get the current limit of the charger."""
        if (
            int(time()) - self.last_update_time
            < self.charger.current_change_settle_time
        ):
            return self.last_applied_current

        return self.charger.get_current_limit()

    def get_max_current_limit(self) -> dict[Phase, int] | None:
        """
        Get the charger's max, or None if it can't be read right now.

        Some chargers parse the state of their max entity without checking it,
        so an unavailable entity raises. That must not abort the allocation,
        which also makes the cuts on overcurrent.
        """
        try:
            return self.charger.get_max_current_limit()
        except (TypeError, ValueError) as err:
            _LOGGER.debug(
                "Max current of charger %s can't be read right now: %s",
                self.charger.id,
                err,
            )
            return None


class PowerAllocator:
    """
    Manages power allocation to multiple EV chargers based on available current.

    Responsibilities:
    - Track original requested currents for each charger
    - Distribute available power among chargers using selected strategy
    - Reduce charger power when available current is negative
    - Restore charger power when more current is available
    - Handle manual overrides by users

    All without actually updating the chargers, which is done in the coordinator.
    """

    def __init__(self) -> None:
        """Initialize the power allocator."""
        self._chargers: dict[str, ChargerState] = {}

    def add_charger(self, charger: Charger) -> bool:
        """
        Add a charger to be managed by the allocator.

        Returns True if added successfully, False if charger already exists
        """
        charger_id = charger.id
        if charger_id in self._chargers:
            _LOGGER.warning("Charger %s already exists in PowerAllocator", charger_id)
            return False

        charger_state = ChargerState(charger)
        self._chargers[charger_id] = charger_state
        _LOGGER.info("Added charger %s to PowerAllocator", charger_id)

        return True

    def add_charger_and_initialize(self, charger: Charger) -> bool:
        """Add charger and immediately initialize."""
        if self.add_charger(charger):
            return self._chargers[charger.id].initialize()
        return False

    def remove_charger(self, charger: Charger) -> bool:
        """Remove a charger from the allocator."""
        charger_id = charger.id
        if charger_id in self._chargers:
            del self._chargers[charger_id]
            _LOGGER.info("Removed charger %s from PowerAllocator", charger_id)
            return True
        return False

    @property
    def _active_chargers(self) -> dict[str, ChargerState]:
        """Return a dictionary of chargers that can take a charge."""
        return {
            charger_id: state
            for charger_id, state in self._chargers.items()
            if state.charger.can_charge()
        }

    def should_monitor(self) -> bool:
        """Check if any charger is connected and should be monitored."""
        return len(self._active_chargers) > 0

    def update_allocation(
        self, available_currents: dict[Phase, int]
    ) -> dict[str, dict[Phase, int]]:
        """
        Update power allocation for all chargers based on available current.

        Returns:
            Dict mapping charger_id to new current limits (empty if no updates)

        """
        if not self._active_chargers:
            return {}

        # Check for initialized chargers and manual overrides
        for state in self._chargers.values():
            if not state.initialized and not state.initialize():
                continue

            state.detect_manual_override()

        # Allocate current based on strategy
        allocated_currents = self._allocate_current(available_currents)

        # Create result dictionary for chargers that need updating
        result = {}
        for charger_id, new_limits in allocated_currents.items():
            state = self._chargers[charger_id]
            current_setting = state.get_current_limit()

            if not current_setting:
                continue

            # Check if update is needed
            has_changes = False
            if state.charger.has_synced_phase_limits():
                min_current = min(current_setting.values())
                min_new = min(new_limits.values()) if new_limits else min_current
                has_changes = min_new != min_current
            else:
                has_changes = any(
                    new_limits[phase] != current_setting[phase] for phase in new_limits
                )

            if has_changes:
                result[charger_id] = new_limits
                state.last_calculated_current = dict(new_limits)
                state.manual_override_detected = False

        return result

    def update_applied_current(
        self, charger_id: str, applied_current: dict[Phase, int], timestamp: int
    ) -> None:
        """Update the record of what current was actually applied to the charger."""
        if charger_id not in self._chargers:
            _LOGGER.warning("Charger %s not found in PowerAllocator", charger_id)

        state = self._chargers[charger_id]
        state.last_applied_current = dict(applied_current)
        state.last_update_time = timestamp
        _LOGGER.debug(
            "Updated applied current for charger %s: %s", charger_id, applied_current
        )

    def set_manual_override(
        self,
        charger_id: str,
        *,
        active: bool,
        limit: dict[Phase, int] | None = None,
        since: int | None = None,
    ) -> None:
        """Lock or release the manual override for a specific charger."""
        if charger_id not in self._chargers:
            _LOGGER.warning("Charger %s not found in PowerAllocator", charger_id)
            return

        self._chargers[charger_id].set_manual_override(
            active=active, limit=limit, since=since
        )
        _LOGGER.info(
            "Manual override %s for charger %s",
            "locked" if active else "released",
            charger_id,
        )

    def get_manual_override(self, charger_id: str) -> ManualOverride | None:
        """Return the active manual override for a charger, if any."""
        state = self._chargers.get(charger_id)
        if state is None:
            return None
        return state.get_manual_override()

    def is_manual_override_active(self, charger_id: str) -> bool:
        """Return whether a manual override is currently active for a charger."""
        return self.get_manual_override(charger_id) is not None

    def _allocate_current(
        self, available_currents: dict[Phase, int]
    ) -> dict[str, dict[Phase, int]]:
        """
        Allocate current proportionally to requested currents.

        For negative available current (overcurrent), distribute cuts proportionally.
        For positive available current, distribute increases proportionally.

        Returns a dictionary mapping charger_id to new current limits.
        """
        result: dict[str, dict[Phase, int]] = {}

        # Handle overcurrent and recovery separately for each phase
        for phase, available_current in available_currents.items():
            if available_current < 0:
                # Overcurrent situation - distribute cuts proportionally
                self._distribute_cuts(phase, available_current, result)
            elif available_current > 0:
                # Recovery situation - distribute increases proportionally
                self._distribute_increases(phase, available_current, result)

        # Grab phases that should be processed
        processed_phases = set(available_currents.keys())

        # Flatten synced chargers which expect the current to be equal
        # across all phases
        for charger_id, charger_currents in result.items():
            state = self._active_chargers[charger_id]
            if state.charger.has_synced_phase_limits():
                # For synced chargers, use the minimum of the updated phases,
                # but only consider phases that were actually processed
                processed_currents = {
                    phase: current
                    for phase, current in charger_currents.items()
                    if phase in processed_phases
                }

                if processed_currents:
                    min_current = min(processed_currents.values())
                    result[charger_id] = dict.fromkeys(Phase, min_current)
                else:
                    # If no phases were processed, keep the original values
                    pass

        return result

    def _distribute_cuts(
        self, phase: Phase, deficit: int, result: dict[str, dict[Phase, int]]
    ) -> None:
        """Distribute current cuts proportionally during overcurrent."""
        charger_currents = []
        total_current = 0

        # Collect current settings for active chargers
        for charger_id, state in self._active_chargers.items():
            current_setting = state.get_current_limit()
            if not current_setting:
                continue

            current = current_setting[phase]
            charger_currents.append((charger_id, current))
            total_current += current

        if total_current == 0:
            return  # No active chargers or all at minimum

        # Calculate cuts proportionally
        for charger_id, current in charger_currents:
            # Calculate proportional cut based on current usage
            proportion = current / total_current
            cut = floor(deficit * proportion)

            state = self._chargers[charger_id]
            current_setting = state.get_current_limit()

            if charger_id not in result:
                result[charger_id] = current_setting.copy()

            result[charger_id][phase] = max(0, current_setting[phase] + int(cut))

    def _distribute_increases(
        self, phase: Phase, surplus: int, result: dict[str, dict[Phase, int]]
    ) -> None:
        """Distribute current increases proportionally during recovery."""
        potential_increases = []
        total_potential = 0

        # Calculate potential increases for each charger
        for charger_id, state in self._active_chargers.items():
            current_setting = state.get_current_limit()
            if not current_setting or not state.requested_current:
                continue

            current = current_setting[phase]
            requested = state.requested_current[phase]

            # Never above the charger's current max: it may only become known,
            # or change, after requested_current was set at a session start.
            # Requesting more makes the charger clamp the limit itself.
            max_limits = state.get_max_current_limit()
            phase_max = max_limits.get(phase) if max_limits else None
            if phase_max is not None:
                requested = min(requested, phase_max)

            if requested > current:
                potential = requested - current
                potential_increases.append((charger_id, potential))
                total_potential += potential

        if total_potential == 0:
            return  # No potential increases

        # Calculate increases proportionally
        for charger_id, potential in potential_increases:
            proportion = potential / total_potential
            increase = min(surplus * proportion, potential)

            state = self._chargers[charger_id]
            current_setting = state.get_current_limit()

            if charger_id not in result:
                result[charger_id] = current_setting.copy()

            result[charger_id][phase] = current_setting[phase] + int(increase)

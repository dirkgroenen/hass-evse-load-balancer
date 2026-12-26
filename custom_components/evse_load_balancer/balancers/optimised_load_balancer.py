"""Abstract Balancer Base Class for Load Balancing Algorithms."""

from time import time

from custom_components.evse_load_balancer.balancers.balancer import Balancer
from custom_components.evse_load_balancer.const import OvercurrentMode
from custom_components.evse_load_balancer.meters.meter import Phase


class OptimisedLoadBalancer(Balancer):
    """
    Optimised variant of the default Load Balancer.

    This one is less aggressive in reducing and increasing the limits.
    It allows spikes to happen without immediate action, and is a bit
    more relaxed in increasing the limits again to prevent hysteresis.

    On the other hand, it does put a bit more load on your circuit, as it
    accepts temporary overcurrent situations, and only reduces the limits
    when the risk is high enough.
    """

    def __init__(
        self,
        max_limits: dict[Phase, int],
        trip_risk_threshold: int = 60,
        risk_decay_per_second: float = 1.0,
        overcurrent_mode: OvercurrentMode = OvercurrentMode.OPTIMISED,
    ) -> None:
        """Initialize the load balancer."""
        self._phase_monitors = {
            phase: PhaseMonitor(
                phase=phase,
                max_limit=max_limits[phase],
                trip_risk_threshold=trip_risk_threshold,
                risk_decay_per_second=risk_decay_per_second,
                overcurrent_mode=overcurrent_mode,
            )
            for phase in max_limits
        }

    def compute_availability(
        self,
        available_currents: dict[Phase, int],
        now: float = time(),
    ) -> dict[Phase, int]:
        """Compute available currents."""
        available = {}
        for phase, current in available_currents.items():
            available[phase] = self._phase_monitors[phase].update(
                avail=current, now=now
            )
        return available


class PhaseMonitor:
    """Monitor a single phase."""

    def __init__(
        self,
        phase: Phase,
        max_limit: int,
        trip_risk_threshold: int = 60,
        risk_decay_per_second: float = 1.0,
        overcurrent_mode: OvercurrentMode = OvercurrentMode.OPTIMISED,
    ) -> None:
        """Monitor given phase current availability and return normalised limits."""
        self.phase = phase
        self.max_limit = max_limit
        self.phase_limit = max_limit
        self._trip_risk_threshold = trip_risk_threshold
        self._risk_decay_per_second = risk_decay_per_second
        self._overcurrent_mode = overcurrent_mode

        self._last_compute: int | None = None
        self._cumulative_trip_risk = 0.0

    def update(self, avail: float, now: int) -> float:
        """Update the current availability and compute the new limit."""
        elapsed = now - self._last_compute if self._last_compute is not None else 0

        if avail < 0:
            if self._overcurrent_mode == OvercurrentMode.OPTIMISED:
                risk_increase = self._calculate_trip_risk(avail) * elapsed
                self._cumulative_trip_risk += risk_increase

                if self._cumulative_trip_risk >= self._trip_risk_threshold:
                    self._cumulative_trip_risk = 0.0
                    self.phase_limit = avail
                elif self.phase_limit < 0:
                    # A cut was already triggered and the overcurrent persists.
                    # Follow the current deficit, so the next charger update
                    # doesn't apply the old one again.
                    self.phase_limit = avail
            else:
                # Conservative mode: reduce immediately by emitting the real
                # negative deficit so the PowerAllocator distributes cuts.
                # This is the safer (more aggressive) mode, cutting right away
                # instead of waiting for the cumulative trip risk to build up.
                self._cumulative_trip_risk = 0.0
                self.phase_limit = avail
        else:
            risk_decay = self._risk_decay_per_second * elapsed
            self._cumulative_trip_risk = max(
                0.0, self._cumulative_trip_risk - risk_decay
            )
            self.phase_limit = min(self.max_limit, avail)

        self._last_compute = now

        return self.phase_limit

    def _calculate_trip_risk(self, available: float) -> float:
        """
        Calculate trip risk factor based on overcurrent percentage.

        Overcurrent percentage is a value between 0 and 1
        and the returned value is a fraction of the trip risk threshold
        devided by the number of seconds the overcurrency is allowed.
        the values here are roughly (as in extremely roughly) based on
        the trip risk curve in C-character circuit breakers.
        """
        overcurrent_percentage = abs(available) / self.max_limit
        if overcurrent_percentage <= 0.13:  # noqa: PLR2004
            return self._trip_risk_threshold / 60
        if overcurrent_percentage <= 0.40:  # noqa: PLR2004
            return self._trip_risk_threshold / 30
        if overcurrent_percentage <= 1.0:
            return self._trip_risk_threshold / 10
        return self._trip_risk_threshold

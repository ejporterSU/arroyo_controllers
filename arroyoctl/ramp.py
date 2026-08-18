"""The reinjection-locking temperature ramp.

Jump the TEC setpoint up by a small delta, dwell briefly so the thermal
transient settles, then walk slowly back down to the base setpoint. The slow
descent is the useful part: it sweeps the slave diode's free-running wavelength
across the master's line slowly enough to capture.

Pure Python -- no Qt, no serial, and the clock is injected -- because this is the
one piece of the application that moves a laser's temperature on its own, and
every terminating path has to be provable. The invariant that matters:

    **From every phase, by any route, the last setpoint written is the base
    setpoint the ramp started from.**

Two rules follow from hard-won instrument-GUI experience rather than taste:

* The base setpoint is captured from a *confirmed* readback, never from a UI
  field and never from a value we merely hoped landed. Without that, "restore
  the original setpoint" has no meaning.
* A peak that would exceed the instrument's high-temperature limit is refused,
  not silently truncated. A clipped ramp produces a bogus injection-lock sweep,
  which is worse than an error message.
"""

from __future__ import annotations

from collections import namedtuple
from dataclasses import dataclass
from enum import Enum

from .state import TempLimits

# Stay this far away from a hardware limit, so a rounding difference between us
# and the firmware cannot turn into a refused write mid-ramp.
LIMIT_MARGIN_C = 0.05


class RampPhase(Enum):
    IDLE = "idle"
    ASCEND = "ascend"
    HOLD = "hold"
    DESCEND = "descend"
    STALLED = "stalled"  # link lost mid-ramp; wall clock still running
    DONE = "done"
    ABORTED = "aborted"

    @property
    def is_finished(self) -> bool:
        return self in (RampPhase.DONE, RampPhase.ABORTED)

    @property
    def is_running(self) -> bool:
        return self in (RampPhase.ASCEND, RampPhase.HOLD, RampPhase.DESCEND)


@dataclass(frozen=True)
class RampParams:
    """Shape of the ramp. ``delta_c`` may be negative to ramp downward."""

    delta_c: float = 0.30
    ascend_s: float = 0.0  # 0 means jump straight to the peak
    hold_s: float = 5.0
    descend_s: float = 60.0
    step_quantum_c: float = 0.01  # matches the TEC:T write resolution
    min_write_interval_s: float = 0.25
    stall_grace_s: float = 30.0

    @property
    def total_s(self) -> float:
        return max(0.0, self.ascend_s) + max(0.0, self.hold_s) + max(0.0, self.descend_s)

    @property
    def descend_rate_c_per_min(self) -> float:
        """Descent rate, which is what the physics actually cares about."""
        if self.descend_s <= 0:
            return 0.0
        return abs(self.delta_c) / self.descend_s * 60.0

    @classmethod
    def from_config(cls, config) -> "RampParams":
        """Build from a :class:`arroyoctl.config.RampConfig`."""
        return cls(
            delta_c=config.delta_c,
            ascend_s=config.ascend_s,
            hold_s=config.hold_s,
            descend_s=config.descend_s,
            step_quantum_c=config.step_quantum_c,
            min_write_interval_s=config.min_write_interval_s,
            stall_grace_s=config.stall_grace_s,
        )


RampCommand = namedtuple("RampCommand", "setpoint reason")


def validate(
    base_setpoint_c: float | None,
    params: RampParams,
    limits: TempLimits = TempLimits(),
    *,
    soft_min_c: float | None = None,
    soft_max_c: float | None = None,
) -> str | None:
    """Pre-flight check. Returns None if the ramp may start, else why not.

    Refusing is deliberate. Reducing the delta to fit would run a different
    experiment than the one asked for, without saying so.
    """
    if base_setpoint_c is None:
        return "no confirmed setpoint yet -- waiting for the instrument"
    if params.delta_c == 0.0:
        return "delta is zero: nothing to ramp"
    if params.descend_s <= 0.0:
        return "return time must be greater than zero"

    peak = base_setpoint_c + params.delta_c
    low, high = effective_range(limits, soft_min_c=soft_min_c, soft_max_c=soft_max_c)
    if high is not None and peak > high:
        return (
            f"peak {peak:.2f} C exceeds the limit of {high:.2f} C; "
            f"reduce delta to {high - base_setpoint_c:+.2f} C or less"
        )
    if low is not None and peak < low:
        return (
            f"peak {peak:.2f} C is below the limit of {low:.2f} C; "
            f"reduce delta to {low - base_setpoint_c:+.2f} C or more"
        )
    if high is not None and base_setpoint_c > high:
        return f"base setpoint {base_setpoint_c:.2f} C is already above {high:.2f} C"
    if low is not None and base_setpoint_c < low:
        return f"base setpoint {base_setpoint_c:.2f} C is already below {low:.2f} C"
    return None


def effective_range(
    limits: TempLimits,
    *,
    soft_min_c: float | None = None,
    soft_max_c: float | None = None,
) -> tuple[float | None, float | None]:
    """Intersect hardware limits (less a margin) with per-panel soft limits."""
    low = limits.low_c + LIMIT_MARGIN_C if limits.low_c is not None else None
    high = limits.high_c - LIMIT_MARGIN_C if limits.high_c is not None else None
    if soft_min_c is not None:
        low = soft_min_c if low is None else max(low, soft_min_c)
    if soft_max_c is not None:
        high = soft_max_c if high is None else min(high, soft_max_c)
    return low, high


def suggest_delta(
    base_setpoint_c: float,
    params: RampParams,
    limits: TempLimits = TempLimits(),
    *,
    soft_min_c: float | None = None,
    soft_max_c: float | None = None,
) -> float:
    """The largest delta in the requested direction that would fit."""
    low, high = effective_range(limits, soft_min_c=soft_min_c, soft_max_c=soft_max_c)
    if params.delta_c >= 0:
        if high is None:
            return params.delta_c
        return max(0.0, high - base_setpoint_c)
    if low is None:
        return params.delta_c
    return min(0.0, low - base_setpoint_c)


class TemperatureRamp:
    """One ramp in progress. Drive it by calling :meth:`tick` regularly."""

    def __init__(
        self,
        base_setpoint_c: float,
        params: RampParams,
        limits: TempLimits = TempLimits(),
        now: float = 0.0,
        *,
        soft_min_c: float | None = None,
        soft_max_c: float | None = None,
    ) -> None:
        self.base_setpoint_c = float(base_setpoint_c)
        self.params = params
        self.limits = limits
        self.soft_min_c = soft_min_c
        self.soft_max_c = soft_max_c

        self._t0 = now
        self._phase = RampPhase.ASCEND if params.ascend_s > 0 else RampPhase.HOLD
        self._phase_before_stall = self._phase
        self._stall_started = 0.0
        self._last_written: float | None = None
        self._last_write_t = float("-inf")

    # -- state ----------------------------------------------------------

    @property
    def phase(self) -> RampPhase:
        return self._phase

    @property
    def peak_setpoint_c(self) -> float:
        return self.base_setpoint_c + self.params.delta_c

    @property
    def started_at(self) -> float:
        return self._t0

    def elapsed(self, now: float) -> float:
        return max(0.0, now - self._t0)

    def progress(self, now: float) -> float:
        """0.0 to 1.0 across the whole ramp, for the progress bar."""
        total = self.params.total_s
        if total <= 0:
            return 1.0
        return min(1.0, self.elapsed(now) / total)

    def remaining_s(self, now: float) -> float:
        return max(0.0, self.params.total_s - self.elapsed(now))

    def target_now_c(self, now: float) -> float:
        target, _phase = self._target_at(self.elapsed(now))
        return self._clamp(target)

    @property
    def is_finished(self) -> bool:
        return self._phase.is_finished

    @property
    def last_written_c(self) -> float | None:
        return self._last_written

    # -- driving --------------------------------------------------------

    def tick(self, now: float) -> RampCommand | None:
        """Advance to ``now``. Returns a setpoint to write, or None if not due.

        Returning None most of the time is the point: writes are quantized to
        ``step_quantum_c`` and rate-limited, so a 0.3 C descent over 60 s issues
        about 30 writes no matter how fast this is called.
        """
        if self._phase.is_finished:
            return None

        if self._phase is RampPhase.STALLED:
            # The wall clock keeps running while the link is down; the ramp is a
            # function of real time, not of how much of it we witnessed.
            if now - self._stall_started > self.params.stall_grace_s:
                return self.abort(now, reason="stall_timeout")
            return None

        target, phase = self._target_at(self.elapsed(now))
        self._phase = phase

        if phase is RampPhase.DONE:
            # The restore write is never clamped and never quantized. The base
            # setpoint was read back from the instrument, so it is by definition
            # a value the instrument accepts -- whereas the effective range can
            # have tightened since the ramp started (a soft limit edited
            # mid-session), and clamping here would strand the setpoint at the
            # new bound instead of returning the laser to its lock point.
            value = self.base_setpoint_c
        else:
            value = self._quantize(self._clamp(target))

        # The first write (the jump) and the last write (the return to base) are
        # never skipped: the ramp must not finish a quantum away from where it
        # started.
        forced = self._last_written is None or phase is RampPhase.DONE
        if not forced:
            if abs(value - self._last_written) < self.params.step_quantum_c / 2.0:
                return None
            if now - self._last_write_t < self.params.min_write_interval_s:
                return None

        self._last_written = value
        self._last_write_t = now
        return RampCommand(setpoint=value, reason=phase.value)

    def abort(self, now: float, reason: str = "abort") -> RampCommand:
        """Stop and return to the base setpoint immediately.

        Always returns a command carrying exactly ``base_setpoint_c``, from every
        phase, unconditionally. Abort means "get back to the lock point now", so
        it jumps rather than unwinding the ramp.
        """
        self._phase = RampPhase.ABORTED
        self._last_written = self.base_setpoint_c
        self._last_write_t = now
        return RampCommand(setpoint=self.base_setpoint_c, reason=reason)

    def on_link_lost(self, now: float) -> None:
        """The instrument stopped answering. Suspend, but keep the clock running."""
        if self._phase.is_finished or self._phase is RampPhase.STALLED:
            return
        self._phase_before_stall = self._phase
        self._phase = RampPhase.STALLED
        self._stall_started = now

    def on_link_restored(self, now: float) -> RampCommand | None:
        """Back on the air. Resume at the setpoint appropriate for *now*.

        Beyond the grace period the ramp is abandoned and the base setpoint
        restored -- and the caller is expected to say so loudly, because between
        the link dropping and this moment the instrument's physical setpoint was
        whatever the ramp last managed to write, not the base.
        """
        if self._phase is not RampPhase.STALLED:
            return None
        if now - self._stall_started > self.params.stall_grace_s:
            return self.abort(now, reason="stall_timeout")
        self._phase = self._phase_before_stall
        # Force a write: the instrument may have been power-cycled, so do not
        # assume it still holds whatever we wrote last.
        self._last_written = None
        return self.tick(now)

    def with_params(self, params: RampParams) -> "TemperatureRamp":  # pragma: no cover
        """A copy of this ramp restarted with different parameters."""
        return TemperatureRamp(
            self.base_setpoint_c, params, self.limits, self._t0,
            soft_min_c=self.soft_min_c, soft_max_c=self.soft_max_c,
        )

    # -- geometry -------------------------------------------------------

    def _target_at(self, elapsed: float) -> tuple[float, RampPhase]:
        params = self.params
        ascend = max(0.0, params.ascend_s)
        hold = max(0.0, params.hold_s)
        descend = max(0.0, params.descend_s)
        base = self.base_setpoint_c
        delta = params.delta_c

        if elapsed < ascend:
            return base + delta * (elapsed / ascend), RampPhase.ASCEND
        if elapsed < ascend + hold:
            return base + delta, RampPhase.HOLD
        if elapsed < ascend + hold + descend:
            fraction = (elapsed - ascend - hold) / descend
            return base + delta * (1.0 - fraction), RampPhase.DESCEND
        return base, RampPhase.DONE

    def _quantize(self, celsius: float) -> float:
        """Snap to a grid anchored on the base setpoint.

        Anchoring on the base is what makes the final write land on exactly the
        value the ramp started from, rather than a quantum away from it.
        """
        step = self.params.step_quantum_c
        if step <= 0:
            return celsius
        steps = round((celsius - self.base_setpoint_c) / step)
        return round(self.base_setpoint_c + steps * step, 6)

    def _clamp(self, celsius: float) -> float:
        low, high = effective_range(
            self.limits, soft_min_c=self.soft_min_c, soft_max_c=self.soft_max_c
        )
        value = celsius
        if high is not None:
            value = min(value, high)
        if low is not None:
            value = max(value, low)
        return value

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"<TemperatureRamp base={self.base_setpoint_c:.2f} "
            f"delta={self.params.delta_c:+.2f} {self._phase.value}>"
        )

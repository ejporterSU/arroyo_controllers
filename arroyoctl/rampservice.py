"""Drives every running ramp from one timer on the GUI thread.

Why the GUI thread rather than each device's worker: a ramp has to outlive the
worker reconnecting, has to be serializable for crash recovery, and has to abort
the instant the user clicks. The obvious objection -- that the GUI thread stalls
while a window is being dragged -- does not bite here, because the ramp is a pure
function of ``time.monotonic()``. A late tick computes the setpoint appropriate
for *now* and self-corrects with no accumulated drift, and 100 ms of jitter on a
60 s thermal ramp is orders of magnitude below the TEC's own time constant.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from PySide6.QtCore import QObject, QTimer, Signal

from .config import ActiveRamp
from .device import ChannelSet
from .ramp import RampParams, RampPhase, TemperatureRamp, validate

log = logging.getLogger(__name__)

TICK_MS = 100


@dataclass(frozen=True)
class RampProgress:
    """What the panel needs to draw a running ramp."""

    panel_id: str
    phase: RampPhase
    fraction: float
    remaining_s: float
    live_setpoint_c: float
    base_setpoint_c: float

    @property
    def phase_glyph(self) -> str:
        return {
            RampPhase.ASCEND: "↑",
            RampPhase.HOLD: "–",
            RampPhase.DESCEND: "↓",
            RampPhase.STALLED: "⚠",
        }.get(self.phase, "")


class RampService(QObject):
    """Owns every in-progress ramp. One timer for all of them."""

    progress = Signal(object)  # RampProgress
    started = Signal(str)  # panel_id
    finished = Signal(str, str)  # panel_id, reason
    refused = Signal(str, str)  # panel_id, why
    stranded = Signal(str, float)  # panel_id, base setpoint we could not confirm

    def __init__(self, parent=None, *, clock=time.monotonic, persist=None):
        super().__init__(parent)
        self._clock = clock
        # Called synchronously whenever the set of active ramps changes, so a
        # crash cannot leave a setpoint stranded with no record of where it came
        # from. Deliberately not debounced.
        self._persist = persist

        self._ramps: dict[str, TemperatureRamp] = {}
        self._channels: dict[str, ChannelSet] = {}
        self._records: dict[str, ActiveRamp] = {}

        self._timer = QTimer(self)
        self._timer.setInterval(TICK_MS)
        self._timer.timeout.connect(self._tick_all)

    # ------------------------------------------------------------------
    # Queries
    # ------------------------------------------------------------------

    def is_running(self, panel_id: str) -> bool:
        return panel_id in self._ramps

    def any_running(self) -> bool:
        return bool(self._ramps)

    def running_panel_ids(self) -> list[str]:
        return list(self._ramps)

    def ramp(self, panel_id: str) -> TemperatureRamp | None:
        return self._ramps.get(panel_id)

    def active_records(self) -> list[ActiveRamp]:
        """For writing into the config file."""
        return list(self._records.values())

    # ------------------------------------------------------------------
    # Starting and stopping
    # ------------------------------------------------------------------

    def start(self, channels: ChannelSet, params: RampParams) -> bool:
        """Begin a ramp. Returns False (and emits ``refused``) if it may not run."""
        panel_id = channels.panel_id
        if panel_id in self._ramps:
            return False

        tec = channels.tec
        if tec is None:
            self.refused.emit(panel_id, "this panel has no temperature channel")
            return False
        if not channels.connection.is_usable:
            self.refused.emit(panel_id, "instrument is not connected")
            return False
        if not tec.controllable:
            self.refused.emit(
                panel_id,
                f"instrument is in {tec.mode} mode -- change it on the front panel",
            )
            return False

        # The base setpoint comes from the committed target, which is only ever
        # set from a confirmed readback or a confirmed write. Using the UI field
        # or an unconfirmed value would make "restore the original setpoint"
        # meaningless.
        base = channels.tec_target
        reason = validate(
            base, params, channels.tec_limits,
            soft_min_c=channels.soft_min_c, soft_max_c=channels.soft_max_c,
        )
        if reason is not None:
            self.refused.emit(panel_id, reason)
            return False
        assert base is not None

        now = self._clock()
        ramp = TemperatureRamp(
            base, params, channels.tec_limits, now,
            soft_min_c=channels.soft_min_c, soft_max_c=channels.soft_max_c,
        )
        self._ramps[panel_id] = ramp
        self._channels[panel_id] = channels
        self._records[panel_id] = ActiveRamp(
            panel_id=panel_id,
            base_setpoint_c=base,
            started_utc=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            nickname=channels.name,
        )
        channels.ramp_active = True
        self._save()

        log.info(
            "%s: ramp start base=%.3f delta=%+.3f hold=%.1fs descend=%.1fs",
            panel_id, base, params.delta_c, params.hold_s, params.descend_s,
        )
        self.started.emit(panel_id)
        if not self._timer.isActive():
            self._timer.start()
        self._tick_one(panel_id, now)
        return True

    def abort(self, panel_id: str, reason: str = "aborted") -> None:
        """Stop a ramp and restore its base setpoint immediately."""
        ramp = self._ramps.get(panel_id)
        if ramp is None:
            return
        command = ramp.abort(self._clock(), reason=reason)
        self._write(panel_id, command.setpoint, restore=True)
        self._retire(panel_id, reason)

    def abort_all(self, reason: str = "aborted") -> dict[str, float]:
        """Abort every ramp, returning the base setpoint each one restored to.

        The caller needs the values, not just the panel ids: a ramp writes a new
        setpoint several times a second, so "an acknowledgement for a temperature
        write arrived" is not evidence that *the restore* landed. Only matching
        the acknowledged value against the base setpoint proves that.
        """
        restored: dict[str, float] = {}
        for panel_id in list(self._ramps):
            ramp = self._ramps[panel_id]
            restored[panel_id] = ramp.base_setpoint_c
            self.abort(panel_id, reason)
        return restored

    def forget(self, panel_id: str) -> None:
        """Drop a ramp without writing anything, e.g. when a panel is removed."""
        self._retire(panel_id, "panel removed")

    # ------------------------------------------------------------------
    # The tick
    # ------------------------------------------------------------------

    def _tick_all(self) -> None:
        now = self._clock()
        for panel_id in list(self._ramps):
            self._tick_one(panel_id, now)
        if not self._ramps:
            self._timer.stop()

    def _tick_one(self, panel_id: str, now: float) -> None:
        ramp = self._ramps.get(panel_id)
        channels = self._channels.get(panel_id)
        if ramp is None or channels is None:
            return

        usable = channels.connection.is_usable
        if not usable and ramp.phase is not RampPhase.STALLED:
            log.warning("%s: link lost mid-ramp; suspending", panel_id)
            ramp.on_link_lost(now)
        elif usable and ramp.phase is RampPhase.STALLED:
            command = ramp.on_link_restored(now)
            if command is not None:
                self._apply(panel_id, ramp, command, now)
                return
        else:
            command = ramp.tick(now)
            if command is not None:
                self._apply(panel_id, ramp, command, now)
                return

        self._emit_progress(panel_id, ramp, now)
        if ramp.is_finished:
            self._retire(panel_id, ramp.phase.value)

    def _apply(self, panel_id: str, ramp: TemperatureRamp, command, now: float) -> None:
        finishing = ramp.phase.is_finished
        self._write(panel_id, command.setpoint, restore=finishing)
        self._emit_progress(panel_id, ramp, now)
        if finishing:
            if command.reason == "stall_timeout":
                # Between the link dropping and now, the instrument's physical
                # setpoint was whatever the ramp last managed to write -- not the
                # base. Say so loudly rather than pretending it was restored.
                base = ramp.base_setpoint_c
                log.error(
                    "%s: ramp abandoned after link loss; physical setpoint unknown, "
                    "attempted to restore %.3f", panel_id, base,
                )
                self.stranded.emit(panel_id, base)
            self._retire(panel_id, command.reason)

    def _write(self, panel_id: str, celsius: float, *, restore: bool) -> None:
        channels = self._channels.get(panel_id)
        if channels is None:
            return
        # A restore is written verbatim; an excursion is clamped as a backstop.
        channels.set_tec_setpoint(celsius, clamp=not restore)

    def _emit_progress(self, panel_id: str, ramp: TemperatureRamp, now: float) -> None:
        self.progress.emit(
            RampProgress(
                panel_id=panel_id,
                phase=ramp.phase,
                fraction=ramp.progress(now),
                remaining_s=ramp.remaining_s(now),
                live_setpoint_c=(
                    ramp.last_written_c
                    if ramp.last_written_c is not None
                    else ramp.target_now_c(now)
                ),
                base_setpoint_c=ramp.base_setpoint_c,
            )
        )

    def _retire(self, panel_id: str, reason: str) -> None:
        self._ramps.pop(panel_id, None)
        self._records.pop(panel_id, None)
        channels = self._channels.pop(panel_id, None)
        if channels is not None:
            channels.ramp_active = False
        self._save()
        if not self._ramps:
            self._timer.stop()
        log.info("%s: ramp finished (%s)", panel_id, reason)
        self.finished.emit(panel_id, reason)

    def _save(self) -> None:
        if self._persist is not None:
            try:
                self._persist(self.active_records())
            except Exception:  # pragma: no cover - persistence must not break a ramp
                log.exception("could not record active ramps")

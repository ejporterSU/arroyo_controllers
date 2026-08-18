"""One device panel. One class, four appearances.

TEC-only, current-only, real ComboSource and virtual combo all arrive here as a
:class:`~arroyoctl.device.ChannelSet` with two optional channels, so this widget
builds whichever rows exist and never branches on device type. The only trace of
the distinction is a split status dot and a second health rail for a virtual
combo, so that a single failing link points at the instrument responsible.

Layout, for a combo, at 100% scale::

    +----------------------------------------------------------------+
    | * Repump 780                            6310-COM4          ... |
    | | T  [ 24.500 ]C  [+0.1][+.01]   24.487  +0.09  ^  [ TEC ON ]  |
    | |                 [-0.1][-.01]                                 |
    | | I  [ 128.00 ]mA        127.93               [  LASER ON  ]   |
    +----------------------------------------------------------------+
"""

from __future__ import annotations

import logging
import time

from PySide6.QtCore import QTimer, Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..device import ChannelSet
from ..ramp import RampParams
from ..state import STALE_SOFT_S, ConnectionState, LaserState, TecState
from .style import Metrics, Palette, repolish, set_text_if_changed
from .widgets import (
    EditableLabel,
    HealthRail,
    MeasuredLabel,
    NudgePad,
    OutputToggle,
    ProgressRail,
    RampButton,
    SetpointBox,
    StatusDot,
    format_value,
)

log = logging.getLogger(__name__)

# A TEC that has not converged for this long, without the error shrinking, is
# not settling -- it is railed or fighting something.
STUCK_AFTER_S = 120.0


class DevicePanel(QFrame):
    """Renders one ChannelSet and turns clicks into ChannelSet calls."""

    rename_requested = Signal(str, str)  # panel_id, new nickname
    ramp_requested = Signal(str)  # panel_id
    ramp_settings_requested = Signal(str)  # panel_id
    ramp_abort_requested = Signal(str)  # panel_id
    collapse_toggled = Signal(str, bool)
    remove_requested = Signal(str)

    def __init__(
        self,
        channels: ChannelSet,
        palette: Palette,
        metrics: Metrics,
        *,
        tec_steps: tuple[float, ...] = (0.1, 0.01),
        laser_steps: tuple[float, ...] = (1.0, 0.1),
        ramp_params: RampParams | None = None,
        collapsed: bool = False,
        parent=None,
    ):
        super().__init__(parent)
        self.channels = channels
        self.panel_id = channels.panel_id
        self._palette = palette
        self._metrics = metrics
        self._ramp_params = ramp_params or RampParams()
        self._locked = False
        self._collapsed = collapsed
        self._ramp_running = False
        self._unsettled_since: float | None = None
        self._last_abs_delta: float | None = None
        self._tec_pending = False
        self._laser_pending = False

        self.setObjectName("panel")
        self.setFrameShape(QFrame.NoFrame)
        self.setFixedWidth(metrics.panel_w)
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(metrics.margin + 2, metrics.margin,
                                 metrics.margin + 2, 0)
        outer.setSpacing(metrics.row_gap)

        self._build_header(outer)
        self._build_tec_row(outer, tec_steps)
        self._build_laser_row(outer, laser_steps)
        self._build_collapsed_row(outer)

        self.progress_rail = ProgressRail(palette, self)
        outer.addWidget(self.progress_rail)

        channels.changed.connect(self.refresh)
        channels.clamped.connect(self._on_clamped)
        self.set_collapsed(collapsed)
        self.refresh()

    # ------------------------------------------------------------------
    # Construction
    # ------------------------------------------------------------------

    def _build_header(self, outer: QVBoxLayout) -> None:
        m = self._metrics
        self.header = QWidget(self)
        row = QHBoxLayout(self.header)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(m.gap)

        self.dot = StatusDot(self._palette, m.dot, self)
        self.dot.clicked.connect(self.channels.reconnect)
        row.addWidget(self.dot)

        self.name_label = EditableLabel(self._display_name(), self)
        self.name_label.renamed.connect(
            lambda text: self.rename_requested.emit(self.panel_id, text)
        )
        row.addWidget(self.name_label, 1)

        self.badge = QLabel("", self)
        self.badge.setObjectName("badge")
        self.badge.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        row.addWidget(self.badge)

        self.menu_button = QToolButton(self)
        self.menu_button.setObjectName("icon")
        self.menu_button.setText("⋮")
        self.menu_button.setFixedSize(round(m.icon_btn * 0.7), m.icon_btn)
        self.menu_button.setFocusPolicy(Qt.NoFocus)
        self.menu_button.setPopupMode(QToolButton.InstantPopup)
        self.menu_button.setMenu(self._build_menu())
        row.addWidget(self.menu_button)

        self.header.setFixedHeight(m.header_h)
        outer.addWidget(self.header)

    def _build_menu(self) -> QMenu:
        menu = QMenu(self)
        menu.addAction("Rename", self.name_label.begin_edit)
        self._action_ramp = menu.addAction(
            "Ramp settings…",
            lambda: self.ramp_settings_requested.emit(self.panel_id),
        )
        self._action_abort = menu.addAction(
            "Abort ramp", lambda: self.ramp_abort_requested.emit(self.panel_id)
        )
        menu.addSeparator()
        menu.addAction("Reconnect", self.channels.reconnect)
        menu.addAction("Identify (beep)", self.channels.identify)
        menu.addSeparator()
        self._action_collapse = menu.addAction(
            "Collapse", lambda: self.set_collapsed(not self._collapsed)
        )
        menu.aboutToShow.connect(self._sync_menu)
        return menu

    def _sync_menu(self) -> None:
        self._action_abort.setEnabled(self._ramp_running)
        self._action_ramp.setEnabled(self.channels.has_tec)
        self._action_collapse.setText("Expand" if self._collapsed else "Collapse")

    def _build_tec_row(self, outer: QVBoxLayout, steps: tuple[float, ...]) -> None:
        m = self._metrics
        self.tec_row = QWidget(self)
        if not self.channels.has_tec:
            self.tec_row.hide()
            outer.addWidget(self.tec_row)
            return

        row = QHBoxLayout(self.tec_row)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(m.gap)

        self.tec_rail = HealthRail(self._palette, m.rail, self)
        row.addWidget(self.tec_rail)

        chip = QLabel("T", self)
        chip.setObjectName("chip")
        chip.setFixedWidth(m.unit_w)
        row.addWidget(chip)

        self.tec_setpoint = SetpointBox(3, 0.01, self)
        self.tec_setpoint.setFixedSize(m.setpoint_w, m.ctrl_h)
        self.tec_setpoint.committed.connect(self._on_tec_committed)
        self.tec_setpoint.editing_started.connect(self._on_tec_edit_started)
        row.addWidget(self.tec_setpoint)

        unit = QLabel("°C", self)
        unit.setObjectName("unit")
        row.addWidget(unit)

        self.tec_nudge = NudgePad(steps, m, decimals=2, parent=self)
        self.tec_nudge.nudged.connect(self._on_tec_nudged)
        row.addWidget(self.tec_nudge)

        row.addStretch(1)

        self.tec_meas = MeasuredLabel(m, "000.000", self)
        row.addWidget(self.tec_meas)

        self.tec_delta = QLabel("", self)
        self.tec_delta.setObjectName("delta")
        self.tec_delta.setFixedWidth(m.delta_w)
        self.tec_delta.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        row.addWidget(self.tec_delta)

        self.ramp_button = RampButton(self._palette, m.icon_btn, self)
        self.ramp_button.clicked.connect(self._on_ramp_clicked)
        self.ramp_button.setContextMenuPolicy(Qt.CustomContextMenu)
        self.ramp_button.customContextMenuRequested.connect(
            lambda _pos: self.ramp_settings_requested.emit(self.panel_id)
        )
        row.addWidget(self.ramp_button)

        self.tec_toggle = OutputToggle("TEC", is_laser=False, metrics=m, parent=self)
        self.tec_toggle.toggled_by_user.connect(self.channels.set_tec_output)
        row.addWidget(self.tec_toggle)

        self.tec_row.setFixedHeight(m.row_h_tec)
        outer.addWidget(self.tec_row)
        self._update_ramp_tooltip()

    def _build_laser_row(self, outer: QVBoxLayout, steps: tuple[float, ...]) -> None:
        m = self._metrics
        self.laser_row = QWidget(self)
        if not self.channels.has_laser:
            self.laser_row.hide()
            outer.addWidget(self.laser_row)
            return

        row = QHBoxLayout(self.laser_row)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(m.gap)

        self.laser_rail = HealthRail(self._palette, m.rail, self)
        row.addWidget(self.laser_rail)

        chip = QLabel("I", self)
        chip.setObjectName("chip")
        chip.setFixedWidth(m.unit_w)
        row.addWidget(chip)

        self.laser_setpoint = SetpointBox(2, 0.1, self)
        self.laser_setpoint.setFixedSize(m.setpoint_w, m.ctrl_h)
        self.laser_setpoint.setRange(0.0, 9999.0)
        self.laser_setpoint.committed.connect(self._on_laser_committed)
        self.laser_setpoint.editing_started.connect(self._on_laser_edit_started)
        row.addWidget(self.laser_setpoint)

        self.laser_unit = QLabel("mA", self)
        self.laser_unit.setObjectName("unit")
        row.addWidget(self.laser_unit)

        self.laser_nudge = NudgePad(steps, m, decimals=1, parent=self)
        self.laser_nudge.nudged.connect(self._on_laser_nudged)
        row.addWidget(self.laser_nudge)

        row.addStretch(1)

        self.laser_meas = MeasuredLabel(m, "0000.00", self)
        row.addWidget(self.laser_meas)

        # Stand-in for the temperature row's delta chip and ramp button, so both
        # measured values end at the same x and their decimal points align.
        spacer = QWidget(self)
        spacer.setFixedWidth(m.delta_w + m.gap + m.icon_btn)
        row.addWidget(spacer)

        self.laser_toggle = OutputToggle("LASER", is_laser=True, metrics=m, parent=self)
        self.laser_toggle.toggled_by_user.connect(self.channels.set_laser_output)
        row.addWidget(self.laser_toggle)

        self.laser_row.setFixedHeight(m.row_h_las)
        outer.addWidget(self.laser_row)

    def _build_collapsed_row(self, outer: QVBoxLayout) -> None:
        m = self._metrics
        self.collapsed_row = QWidget(self)
        row = QHBoxLayout(self.collapsed_row)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(m.gap)
        self.collapsed_summary = QLabel("", self)
        self.collapsed_summary.setObjectName("badge")
        row.addWidget(self.collapsed_summary, 1)
        self.collapsed_row.hide()
        outer.addWidget(self.collapsed_row)

    # ------------------------------------------------------------------
    # External control
    # ------------------------------------------------------------------

    def set_locked(self, locked: bool) -> None:
        """Freeze every control. Panels stay readable, just not operable."""
        self._locked = locked
        self.refresh()

    def set_collapsed(self, collapsed: bool) -> None:
        self._collapsed = collapsed
        if self.channels.has_tec:
            self.tec_row.setVisible(not collapsed)
        if self.channels.has_laser:
            self.laser_row.setVisible(not collapsed)
        self.collapsed_row.setVisible(collapsed)
        self.menu_button.setVisible(True)
        self.adjustSize()
        self.updateGeometry()
        self.collapse_toggled.emit(self.panel_id, collapsed)
        self.refresh()

    @property
    def collapsed(self) -> bool:
        return self._collapsed

    def set_ramp_params(self, params: RampParams) -> None:
        self._ramp_params = params
        self._update_ramp_tooltip()

    def set_nudge_steps(self, tec_steps, laser_steps) -> None:
        if self.channels.has_tec:
            self.tec_nudge.set_steps(tuple(tec_steps), decimals=2)
        if self.channels.has_laser:
            self.laser_nudge.set_steps(tuple(laser_steps), decimals=1)

    def set_name(self, name: str) -> None:
        self.channels.name = name
        self.name_label.set_name(self._display_name())

    def on_ramp_progress(self, progress) -> None:
        """Live ramp feedback: four cues, none of which costs layout space."""
        if not self.channels.has_tec:
            return
        self._ramp_running = True
        self.ramp_button.set_running(True, progress.fraction)
        self.progress_rail.set_fraction(progress.fraction)
        self.progress_rail.show()

        # The header's model/port slot is not needed during a ramp, and it is the
        # best-placed text in the panel for this.
        set_text_if_changed(
            self.badge,
            f"RAMP {progress.phase_glyph} {progress.remaining_s:.0f}s",
        )
        repolish(self.badge, ramping="true", fault="false")

        # The field shows the LIVE ramping value, because that is what the
        # instrument is actually commanded to. Showing the base setpoint would
        # display a number that is not in the instrument, which an instrument UI
        # must never do. The base appears as ghost text beside it instead.
        self.tec_setpoint.sync_value(progress.live_setpoint_c)
        self.tec_setpoint.mark_committed(progress.live_setpoint_c)
        self.tec_setpoint.setReadOnly(True)
        repolish(self.tec_setpoint, state="ramping")
        self.tec_nudge.setEnabled(False)
        set_text_if_changed(self.tec_delta, f"→{progress.base_setpoint_c:.2f}")
        self.tec_setpoint.setToolTip(
            f"ramping; returning to {progress.base_setpoint_c:.3f} °C"
        )

    def on_ramp_finished(self) -> None:
        self._ramp_running = False
        self.ramp_button.set_running(False)
        self.progress_rail.hide()
        repolish(self.badge, ramping="false")
        if self.channels.has_tec:
            self.tec_setpoint.setReadOnly(False)
            self.tec_setpoint.setToolTip("")
        self.refresh()

    def flash_rejected(self, channel: str) -> None:
        box = self._box_for(channel)
        if box is not None:
            repolish(box, state="rejected")

    def show_ramp_refusal(self, reason: str) -> None:
        """A ramp would not have done what was asked. Say why, in place."""
        if not self.channels.has_tec:
            return
        self.ramp_button.setToolTip(f"Ramp not started:\n{reason}")
        repolish(self, alarm="true")
        QTimer.singleShot(4000, lambda: repolish(self, alarm="false"))
        QTimer.singleShot(12000, self._update_ramp_tooltip)

    # ------------------------------------------------------------------
    # Rendering
    # ------------------------------------------------------------------

    def refresh(self) -> None:
        now = time.monotonic()
        channels = self.channels
        connection = channels.connection

        self._render_header(connection, now)
        if channels.has_tec:
            self._render_tec(channels.tec, channels.tec_connection, now)
        if channels.has_laser:
            self._render_laser(channels.laser, channels.laser_connection, now)
        if self._collapsed:
            self._render_collapsed(now)

    def _display_name(self) -> str:
        if self.channels.name:
            return self.channels.name
        # Never blank on the panel: fall back to something identifying.
        infos = self.channels.idns
        if infos:
            return f"{infos[0].label} {self.channels.ports[0]}"
        return self.channels.ports[0] if self.channels.ports else self.panel_id

    def _dot_state(self, connection: ConnectionState, age: float | None) -> str:
        if connection is ConnectionState.FAULT:
            return StatusDot.FAULT
        if not connection.is_usable:
            return StatusDot.OFFLINE
        if age is not None and age > STALE_SOFT_S:
            return StatusDot.STALE
        if connection is ConnectionState.DEGRADED:
            return StatusDot.STALE
        return StatusDot.OK

    def _render_header(self, connection: ConnectionState, now: float) -> None:
        channels = self.channels
        self.name_label.set_name(self._display_name())
        self.name_label.setEnabled(not self._locked)

        if channels.link == "virtual":
            left = self._dot_state(
                channels.tec_connection,
                channels.tec.age(now) if channels.tec else None,
            )
            right = self._dot_state(
                channels.laser_connection,
                channels.laser.age(now) if channels.laser else None,
            )
            self.dot.set_states(left, right)
        else:
            age = None
            if channels.tec is not None:
                age = channels.tec.age(now)
            elif channels.laser is not None:
                age = channels.laser.age(now)
            self.dot.set_states(self._dot_state(connection, age))

        self.dot.setToolTip(self._tooltip())

        if self._ramp_running:
            return  # the badge is showing ramp status

        if connection is ConnectionState.FAULT:
            set_text_if_changed(self.badge, "fault")
            repolish(self.badge, fault="true", ramping="false")
        elif not connection.is_usable:
            label = "connecting…" if connection.is_settling else "no response"
            set_text_if_changed(self.badge, label)
            repolish(self.badge, fault="true", ramping="false")
        else:
            infos = channels.idns
            if channels.link == "virtual" and len(infos) == 2:
                text = f"⇔ {infos[0].label}+{infos[1].label}"
            elif infos:
                text = f"{infos[0].label}·{channels.ports[0]}"
            else:
                text = channels.ports[0] if channels.ports else ""
            set_text_if_changed(self.badge, text)
            repolish(self.badge, fault="false", ramping="false")

    def _tooltip(self) -> str:
        channels = self.channels
        lines = []
        roles = ("TEC", "LD") if channels.link == "virtual" else ("",)
        for role, info, port in zip(
            roles + ("",) * 2, channels.idns, channels.ports
        ):
            prefix = f"{role} " if role else ""
            lines.append(
                f"{prefix}{info.model_raw} · {info.serial} · "
                f"fw {info.firmware} · {port}"
            )
        if not lines:
            lines = [f"{port}: not connected" for port in channels.ports]
        if channels.link == "virtual":
            lines.append("virtual combo: two instruments, two links")
        tec = channels.tec
        if tec is not None:
            if tec.limits.known:
                lines.append(f"limits {tec.limits.low_c:.1f} to {tec.limits.high_c:.1f} °C")
            if tec.ite_a is not None and tec.ite_limit_a:
                lines.append(f"TEC drive {tec.ite_a:+.2f} / {tec.ite_limit_a:.2f} A")
            if tec.mode:
                lines.append(f"mode {tec.mode}")
        laser = channels.laser
        if laser is not None:
            if laser.limit_ma is not None:
                lines.append(f"current limit {laser.limit_ma:.1f} {laser.units}")
            if laser.volt_v is not None:
                lines.append(f"forward voltage {laser.volt_v:.2f} V")
        if channels.tec is None and channels.laser is None:
            lines.append("waiting for the first readback")
        return "\n".join(lines)

    def _render_tec(self, tec: TecState | None, connection: ConnectionState,
                    now: float) -> None:
        dead = tec is None or not connection.is_usable or tec.is_stale(now)
        age = tec.age(now) if tec is not None else None
        self.tec_rail.set_state(self._dot_state(connection, age))

        if self._ramp_running:
            return

        if dead:
            # A dead link must not accept commands, and its last number must not
            # keep sitting there as though it were live.
            set_text_if_changed(self.tec_meas, format_value(None, 3, 2))
            repolish(self.tec_meas, state="dead")
            repolish(self.tec_setpoint, state="dead")
            self.tec_setpoint.setEnabled(False)
            self.tec_nudge.setEnabled(False)
            self.tec_toggle.setEnabled(False)
            self.tec_toggle.set_state(None)
            self.ramp_button.setEnabled(False)
            set_text_if_changed(self.tec_delta, "")
            return

        assert tec is not None
        controllable = tec.controllable and not self._locked
        syncing = self.channels.tec_target is None

        set_text_if_changed(self.tec_meas, format_value(tec.temp_c, 3, 2))
        if tec.setpoint_c is not None:
            low, high = self.channels.effective_temp_range()
            self.tec_setpoint.setRange(
                low if low is not None else -99.0, high if high is not None else 199.0
            )
        target = self.channels.tec_target
        if target is not None:
            self.tec_setpoint.sync_value(target)

        self.tec_setpoint.setEnabled(controllable and not syncing)
        self.tec_nudge.setEnabled(controllable and not syncing)
        self.tec_toggle.setEnabled(not self._locked)
        self.tec_toggle.set_state(tec.output_on, pending=self._tec_pending)
        self.ramp_button.setEnabled(controllable and not syncing)

        if not tec.controllable and tec.mode:
            self.tec_setpoint.setToolTip(
                f"instrument is in {tec.mode} mode -- change it on the front panel"
            )
        elif syncing:
            self.tec_setpoint.setToolTip("waiting for the instrument's setpoint")
        else:
            self.tec_setpoint.setToolTip("")

        self._render_settling(tec, age or 0.0, now)

    def _render_settling(self, tec: TecState, age: float, now: float) -> None:
        """Quiet when normal, loud when not."""
        delta = tec.delta_c
        if age > STALE_SOFT_S:
            repolish(self.tec_meas, state="stale")
            set_text_if_changed(self.tec_delta, f"{age:.1f}s")
            return

        if delta is None:
            repolish(self.tec_meas, state="ok")
            set_text_if_changed(self.tec_delta, "")
            return

        if tec.settled:
            self._unsettled_since = None
            self._last_abs_delta = None
            repolish(self.tec_meas, state="ok")
            repolish(self.tec_delta, state="ok")
            set_text_if_changed(self.tec_delta, "")
            return

        # Not converging is a different problem from still converging: a TEC
        # railed at its current limit will sit like this forever, and that is
        # invisible unless it is called out.
        if self._unsettled_since is None:
            self._unsettled_since = now
            self._last_abs_delta = abs(delta)
        stuck = False
        if now - self._unsettled_since > STUCK_AFTER_S:
            previous = self._last_abs_delta
            stuck = previous is not None and abs(delta) >= previous - 0.005
        self._last_abs_delta = min(self._last_abs_delta or abs(delta), abs(delta))

        repolish(self.tec_meas, state="stuck" if stuck else "settling")
        repolish(self.tec_delta, state="stuck" if stuck else "ok")
        set_text_if_changed(self.tec_delta, f"{delta:+.2f}")

    def _render_laser(self, laser: LaserState | None, connection: ConnectionState,
                      now: float) -> None:
        dead = laser is None or not connection.is_usable or laser.is_stale(now)
        age = laser.age(now) if laser is not None else None
        self.laser_rail.set_state(self._dot_state(connection, age))

        if dead:
            set_text_if_changed(self.laser_meas, format_value(None, 2, 3))
            repolish(self.laser_meas, state="dead")
            repolish(self.laser_setpoint, state="dead")
            self.laser_setpoint.setEnabled(False)
            self.laser_nudge.setEnabled(False)
            self.laser_toggle.setEnabled(False)
            self.laser_toggle.set_state(None)
            return

        assert laser is not None
        set_text_if_changed(self.laser_unit, laser.units)
        controllable = laser.controllable and not self._locked
        syncing = self.channels.laser_target is None

        set_text_if_changed(self.laser_meas, format_value(laser.current_ma, 2, 3))
        high = self.channels.effective_current_max()
        self.laser_setpoint.setRange(0.0, high if high is not None else 9999.0)
        target = self.channels.laser_target
        if target is not None:
            self.laser_setpoint.sync_value(target)

        self.laser_setpoint.setEnabled(controllable and not syncing)
        self.laser_nudge.setEnabled(controllable and not syncing)
        self.laser_toggle.setEnabled(not self._locked)
        self.laser_toggle.set_state(laser.output_on, pending=self._laser_pending)

        if not laser.controllable and laser.mode:
            self.laser_setpoint.setToolTip(
                f"instrument is in {laser.mode} mode -- change it on the front panel"
            )
        else:
            self.laser_setpoint.setToolTip("")

        repolish(self.laser_meas, state="stale" if (age or 0) > STALE_SOFT_S else "ok")

    def _render_collapsed(self, now: float) -> None:
        parts = []
        tec = self.channels.tec
        if tec is not None:
            parts.append(f"{format_value(tec.temp_c, 3, 2)} °C")
            parts.append("TEC" + ("▮ON" if tec.output_on else " off"))
        laser = self.channels.laser
        if laser is not None:
            parts.append(f"{format_value(laser.current_ma, 2, 3)} {laser.units}")
            parts.append("LAS" + ("▮ON" if laser.output_on else " off"))
        set_text_if_changed(self.collapsed_summary, "   ".join(parts))

    # ------------------------------------------------------------------
    # Input handling
    # ------------------------------------------------------------------

    def _box_for(self, channel: str):
        if channel == "tec" and self.channels.has_tec:
            return self.tec_setpoint
        if channel == "laser" and self.channels.has_laser:
            return self.laser_setpoint
        return None

    def _on_clamped(self, channel: str, value: float) -> None:
        box = self._box_for(channel)
        if box is None:
            return
        # Never clamp silently: show that the number in the box is not the number
        # that was asked for.
        repolish(box, state="rejected")
        box.setToolTip(f"clamped to {value:g} by the configured limits")

    def _on_tec_edit_started(self) -> None:
        if self._ramp_running:
            # Typing in the field is an unambiguous "stop the ramp".
            self.ramp_abort_requested.emit(self.panel_id)
            return
        repolish(self.tec_setpoint, state="edited")

    def _on_laser_edit_started(self) -> None:
        repolish(self.laser_setpoint, state="edited")

    def _on_tec_committed(self, value: float) -> None:
        if self._locked or self._ramp_running:
            return
        repolish(self.tec_setpoint, state="pending")
        self.channels.set_tec_setpoint(value)

    def _on_laser_committed(self, value: float) -> None:
        if self._locked:
            return
        repolish(self.laser_setpoint, state="pending")
        self.channels.set_laser_current(value)

    def _on_tec_nudged(self, delta: float) -> None:
        if self._locked or self._ramp_running:
            return
        target = self.channels.tec_target
        low, high = self.channels.effective_temp_range()
        if target is not None:
            # Stop auto-repeat dead at the boundary rather than hammering it.
            if delta > 0 and high is not None and target >= high - 1e-9:
                repolish(self.tec_setpoint, state="rejected")
                return
            if delta < 0 and low is not None and target <= low + 1e-9:
                repolish(self.tec_setpoint, state="rejected")
                return
        repolish(self.tec_setpoint, state="pending")
        self.channels.nudge_tec_setpoint(delta)

    def _on_laser_nudged(self, delta: float) -> None:
        if self._locked:
            return
        target = self.channels.laser_target
        high = self.channels.effective_current_max()
        if target is not None and delta > 0 and high is not None and target >= high - 1e-9:
            repolish(self.laser_setpoint, state="rejected")
            return
        repolish(self.laser_setpoint, state="pending")
        self.channels.nudge_laser_current(delta)

    def _on_ramp_clicked(self) -> None:
        if self._locked:
            return
        if self._ramp_running:
            self.ramp_abort_requested.emit(self.panel_id)
        else:
            self.ramp_requested.emit(self.panel_id)

    def on_ack(self, ack) -> None:
        """Reconcile an optimistic edit against what the instrument reported."""
        box = None
        if ack.tag == "tec_setpoint":
            box = self._box_for("tec")
        elif ack.tag == "laser_setpoint":
            box = self._box_for("laser")
        elif ack.tag == "tec_output":
            self._tec_pending = False
        elif ack.tag == "laser_output":
            self._laser_pending = False

        if box is not None:
            if ack.ok and ack.confirmed:
                repolish(box, state="ok")
                box.setToolTip("")
            else:
                # A field that lies is worse than a field that flinches.
                repolish(box, state="rejected")
                box.setToolTip(ack.message or "the instrument did not accept this")
        self.refresh()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape and self._ramp_running:
            self.ramp_abort_requested.emit(self.panel_id)
            return
        super().keyPressEvent(event)

    def focus_setpoint(self) -> None:
        if self.channels.has_tec:
            self.tec_setpoint.setFocus(Qt.ShortcutFocusReason)
            self.tec_setpoint.selectAll()
        elif self.channels.has_laser:
            self.laser_setpoint.setFocus(Qt.ShortcutFocusReason)

    def _update_ramp_tooltip(self) -> None:
        if not self.channels.has_tec:
            return
        params = self._ramp_params
        # A one-click action that moves a laser's temperature must say what it
        # will do before you click it.
        self.ramp_button.setToolTip(
            f"Ramp {params.delta_c:+.2f} °C, return over {params.descend_s:.0f}s "
            f"({params.descend_rate_c_per_min:.2f} °C/min)\n"
            f"right-click for settings"
        )

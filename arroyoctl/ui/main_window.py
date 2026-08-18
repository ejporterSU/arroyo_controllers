"""The main window: toolbar, panel grid, global laser off, Lock UI.

Deliberately without a menu bar or a status bar -- both fold into the gear button
and the right-hand status text, which recovers more vertical space than going
frameless would, and without losing Windows snap, resize grips or DWM shadows.
"""

from __future__ import annotations

import logging
import time

from PySide6.QtCore import QEvent, QTimer, Qt, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QScrollArea,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..config import AppConfig, PanelConfig
from ..device import ChannelSet
from ..ramp import RampParams
from ..rampservice import RampService
from ..state import ConnectionState
from .panel import DevicePanel
from .ramp_popup import RampPopup
from .style import Metrics, Palette, repolish, set_text_if_changed

log = logging.getLogger(__name__)

# How long to wait for a global laser-off to take effect before reporting on it.
GROUP_VERIFY_MS = 1500
UNDO_WINDOW_MS = 6000


class MainWindow(QMainWindow):
    """Hosts the panels and the global controls."""

    config_changed = Signal()

    def __init__(
        self,
        config: AppConfig,
        palette: Palette,
        metrics: Metrics,
        ramp_service: RampService,
        *,
        simulated: bool = False,
        sim_registry=None,
        parent=None,
    ):
        super().__init__(parent)
        self.config = config
        self._palette = palette
        self._metrics = metrics
        self.ramps = ramp_service
        self._simulated = simulated
        self._sim_registry = sim_registry

        self.panels: dict[str, DevicePanel] = {}
        self._columns = config.ui.columns
        self._locked = config.ui.locked
        self._last_activated = 0.0
        self._sticky_until = 0.0
        self._undo_state: dict[str, bool] | None = None
        self._group_prior: dict[str, bool] = {}
        self._popup: RampPopup | None = None

        title = "Arroyo Panel"
        if simulated:
            title += "  [SIM]"
        self.setWindowTitle(title)

        central = QWidget(self)
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self._build_sim_banner(root)
        self._build_recovery_banner(root)
        self._build_toolbar(root)
        self._build_grid(root)
        self._build_shortcuts()

        self.ramps.progress.connect(self._on_ramp_progress)
        self.ramps.finished.connect(self._on_ramp_finished)
        self.ramps.refused.connect(self._on_ramp_refused)
        self.ramps.stranded.connect(self._on_ramp_stranded)

        self._status_timer = QTimer(self)
        self._status_timer.setInterval(1000)
        self._status_timer.timeout.connect(self._update_status)
        self._status_timer.start()

        self.set_always_on_top(config.ui.always_on_top)
        self.set_locked(self._locked)

    # ------------------------------------------------------------------
    # Chrome
    # ------------------------------------------------------------------

    def _build_sim_banner(self, root: QVBoxLayout) -> None:
        # A simulated session mistaken for a real one, in a laser lab, is
        # dangerous. Say so permanently and unmissably.
        self.sim_banner = QLabel("SIMULATOR — NOT CONNECTED TO HARDWARE", self)
        self.sim_banner.setObjectName("simBanner")
        self.sim_banner.setAlignment(Qt.AlignCenter)
        self.sim_banner.setVisible(self._simulated)
        root.addWidget(self.sim_banner)

    def _build_recovery_banner(self, root: QVBoxLayout) -> None:
        self.recovery_banner = QWidget(self)
        self.recovery_banner.setObjectName("recoveryBanner")
        row = QHBoxLayout(self.recovery_banner)
        row.setContentsMargins(6, 3, 6, 3)
        row.setSpacing(6)
        self.recovery_text = QLabel("", self.recovery_banner)
        self.recovery_text.setWordWrap(True)
        row.addWidget(self.recovery_text, 1)
        self.recovery_restore = QToolButton(self.recovery_banner)
        self.recovery_restore.setText("Restore")
        self.recovery_restore.setObjectName("icon")
        row.addWidget(self.recovery_restore)
        dismiss = QToolButton(self.recovery_banner)
        dismiss.setText("Dismiss")
        dismiss.setObjectName("icon")
        dismiss.clicked.connect(self.recovery_banner.hide)
        row.addWidget(dismiss)
        self.recovery_banner.hide()
        root.addWidget(self.recovery_banner)

    def _build_toolbar(self, root: QVBoxLayout) -> None:
        m = self._metrics
        self.toolbar = QWidget(self)
        self.toolbar.setObjectName("toolbar")
        row = QHBoxLayout(self.toolbar)
        row.setContentsMargins(m.margin + 1, m.margin, m.margin + 1, m.margin)
        row.setSpacing(m.gap)

        # One click, no dialog. If someone is reaching for this, a speed bump is
        # the wrong answer -- recovery comes afterwards, as an undo.
        self.all_off = QToolButton(self)
        self.all_off.setObjectName("allOff")
        self.all_off.setText("⏻ ALL LASERS OFF")
        self.all_off.setFixedHeight(m.ctrl_h)
        self.all_off.setFocusPolicy(Qt.NoFocus)
        self.all_off.setToolTip(
            "Turn every laser current output off immediately (Ctrl+Shift+O).\n"
            "TEC outputs are never touched."
        )
        self.all_off.clicked.connect(self.all_lasers_off)
        row.addWidget(self.all_off)

        self.all_on_menu = QToolButton(self)
        self.all_on_menu.setObjectName("icon")
        self.all_on_menu.setText("▾")
        self.all_on_menu.setFixedSize(round(m.icon_btn * 0.7), m.ctrl_h)
        self.all_on_menu.setPopupMode(QToolButton.InstantPopup)
        self.all_on_menu.setFocusPolicy(Qt.NoFocus)
        menu = QMenu(self)
        menu.addAction("Turn all lasers ON…", self.all_lasers_on)
        menu.addSeparator()
        menu.addAction("Reconnect everything", self.reconnect_all)
        self.all_on_menu.setMenu(menu)
        row.addWidget(self.all_on_menu)

        row.addWidget(self._separator())

        self.columns_button = self._icon_button("▦", "Columns: auto / 1 / 2 / 3")
        self.columns_button.clicked.connect(self._cycle_columns)
        row.addWidget(self.columns_button)

        self.collapse_button = self._icon_button("▤", "Collapse or expand all panels")
        self.collapse_button.clicked.connect(self._toggle_collapse_all)
        row.addWidget(self.collapse_button)

        row.addWidget(self._separator())

        self.lock_button = self._icon_button(
            "🔒",
            "Lock the interface: everything stays readable but nothing can be\n"
            "operated. Use it while an experiment is running.",
        )
        self.lock_button.setCheckable(True)
        self.lock_button.toggled.connect(self.set_locked)
        row.addWidget(self.lock_button)

        self.pin_button = self._icon_button("📌", "Keep this window above others")
        self.pin_button.setCheckable(True)
        self.pin_button.toggled.connect(self.set_always_on_top)
        row.addWidget(self.pin_button)

        self.setup_button = self._icon_button("⚙", "Devices and settings (Ctrl+D)")
        row.addWidget(self.setup_button)

        if self._simulated and self._sim_registry is not None:
            self.simdock_button = self._icon_button("🧪", "Simulator controls")
            row.addWidget(self.simdock_button)

        row.addStretch(1)

        self.status = QLabel("", self)
        self.status.setObjectName("status")
        self.status.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        row.addWidget(self.status)

        self.undo_button = QToolButton(self)
        self.undo_button.setObjectName("icon")
        self.undo_button.setText("Undo")
        self.undo_button.setFixedHeight(m.ctrl_h)
        self.undo_button.setFocusPolicy(Qt.NoFocus)
        self.undo_button.clicked.connect(self._undo_group)
        self.undo_button.hide()
        row.addWidget(self.undo_button)

        self.toolbar.setFixedHeight(m.toolbar_h)
        root.addWidget(self.toolbar)

    def _icon_button(self, text: str, tooltip: str) -> QToolButton:
        button = QToolButton(self)
        button.setObjectName("icon")
        button.setText(text)
        button.setToolTip(tooltip)
        button.setFixedSize(self._metrics.icon_btn, self._metrics.ctrl_h)
        button.setFocusPolicy(Qt.NoFocus)
        return button

    def _separator(self) -> QFrame:
        line = QFrame(self)
        line.setFrameShape(QFrame.VLine)
        line.setFixedWidth(1)
        return line

    def _build_grid(self, root: QVBoxLayout) -> None:
        """Columns are independent vertical stacks, not a grid.

        A QGridLayout couples row heights across columns, so a tall combo panel
        in the left column pushes a short current-only panel down in the right
        one and the tops stop lining up. Panels here have three different
        heights, so each column gets its own box layout and packs tightly.
        """
        m = self._metrics
        self.scroll = QScrollArea(self)
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

        self.grid_host = QWidget()
        self.columns_layout = QHBoxLayout(self.grid_host)
        self.columns_layout.setContentsMargins(m.margin, m.margin, m.margin, m.margin)
        self.columns_layout.setSpacing(m.gap)
        self.columns_layout.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        self._column_layouts: list[QVBoxLayout] = []

        self.empty_hint = QLabel(
            "No devices configured.\n\nOpen ⚙ and scan for instruments.",
            self.grid_host,
        )
        self.empty_hint.setAlignment(Qt.AlignCenter)
        self.empty_hint.setObjectName("badge")

        self.scroll.setWidget(self.grid_host)
        root.addWidget(self.scroll, 1)

    def _build_shortcuts(self) -> None:
        # A deliberate chord, no confirmation.
        QShortcut(QKeySequence("Ctrl+Shift+O"), self, self.all_lasers_off)
        QShortcut(QKeySequence("Ctrl+L"), self,
                  lambda: self.lock_button.setChecked(not self._locked))
        for index in range(1, 9):
            QShortcut(
                QKeySequence(f"Ctrl+{index}"), self,
                lambda position=index - 1: self._focus_panel(position),
            )

    # ------------------------------------------------------------------
    # Panels
    # ------------------------------------------------------------------

    def add_panel(self, channels: ChannelSet, panel_config: PanelConfig) -> DevicePanel:
        panel = DevicePanel(
            channels,
            self._palette,
            self._metrics,
            tec_steps=tuple(panel_config.tec_nudges_c),
            laser_steps=tuple(panel_config.laser_nudges_ma),
            ramp_params=RampParams.from_config(panel_config.ramp),
            collapsed=panel_config.collapsed,
            parent=self.grid_host,
        )
        panel.rename_requested.connect(self._on_rename)
        panel.ramp_requested.connect(self._start_ramp)
        panel.ramp_abort_requested.connect(self.ramps.abort)
        panel.ramp_settings_requested.connect(self._open_ramp_popup)
        panel.collapse_toggled.connect(self._on_collapse_toggled)
        channels.ack.connect(panel.on_ack)
        self.panels[panel.panel_id] = panel
        return panel

    def clear_panels(self) -> None:
        for panel in self.panels.values():
            panel.setParent(None)
            panel.deleteLater()
        self.panels.clear()
        self._drop_columns()

    def _drop_columns(self) -> None:
        for column in self._column_layouts:
            while column.count():
                column.takeAt(0)
            self.columns_layout.removeItem(column)
            column.deleteLater()
        self._column_layouts.clear()
        for index in reversed(range(self.columns_layout.count())):
            self.columns_layout.takeAt(index)

    def reflow(self) -> None:
        """Re-lay the panels, column-major so reading order stays vertical."""
        ordered = [
            self.panels[panel.panel_id]
            for panel in self.config.ordered_panels()
            if panel.panel_id in self.panels
        ]
        self._drop_columns()
        self.empty_hint.setParent(None)

        if not ordered:
            self.columns_layout.addWidget(self.empty_hint)
            self.empty_hint.setParent(self.grid_host)
            self.empty_hint.show()
            return

        columns = self._effective_columns(ordered)
        rows = (len(ordered) + columns - 1) // columns
        for index in range(columns):
            column = QVBoxLayout()
            column.setContentsMargins(0, 0, 0, 0)
            column.setSpacing(self._metrics.gap)
            column.setAlignment(Qt.AlignTop)
            self._column_layouts.append(column)
            self.columns_layout.addLayout(column)

        for index, panel in enumerate(ordered):
            self._column_layouts[min(index // rows, columns - 1)].addWidget(panel)
            panel.show()
        for column in self._column_layouts:
            column.addStretch(1)
        self.columns_layout.addStretch(1)
        self._resize_to_content(columns, rows, ordered)

    def _effective_columns(self, ordered) -> int:
        if self._columns > 0:
            return max(1, min(3, self._columns))
        # Auto: use as few columns as fit inside the available screen height.
        screen = self.screen()
        available = screen.availableGeometry().height() if screen else 900
        budget = max(200, available - self._metrics.toolbar_h - 80)
        total = sum(
            panel.sizeHint().height() + self._metrics.gap for panel in ordered
        ) or 1
        return max(1, min(3, -(-total // budget)))

    def _resize_to_content(self, columns: int, rows: int, ordered) -> None:
        m = self._metrics
        width = columns * m.panel_w + (columns - 1) * m.gap + m.margin * 2 + 4
        self.grid_host.setMinimumWidth(width)
        if self.isVisible():
            return
        column_heights = [0] * columns
        for index, panel in enumerate(ordered):
            column_heights[min(index // rows, columns - 1)] += (
                panel.sizeHint().height() + m.gap
            )
        height = max(column_heights or [0]) + m.toolbar_h + m.margin * 2 + 8
        if self._simulated:
            height += self.sim_banner.sizeHint().height()
        self.resize(width + 10, min(height, 1000))

    def _focus_panel(self, position: int) -> None:
        ordered = [
            panel.panel_id for panel in self.config.ordered_panels()
            if panel.panel_id in self.panels
        ]
        if position < len(ordered):
            self.panels[ordered[position]].focus_setpoint()

    # ------------------------------------------------------------------
    # Global controls
    # ------------------------------------------------------------------

    def all_lasers_off(self) -> None:
        """Kill every laser current output. Never touches a TEC output."""
        targets = [panel for panel in self.panels.values() if panel.channels.has_laser]
        if not targets:
            self._set_status("no laser outputs to switch", "warn")
            return

        self._group_prior = {}
        for panel in targets:
            laser = panel.channels.laser
            self._group_prior[panel.panel_id] = bool(laser and laser.output_on)
            panel.channels.panic_laser_off()

        log.warning("ALL LASERS OFF issued for %d device(s)", len(targets))
        self._set_status(f"switching {len(targets)} laser(s) off…", "warn")
        QTimer.singleShot(GROUP_VERIFY_MS, lambda: self._verify_all_off(targets))

    def _verify_all_off(self, targets) -> None:
        """Report honestly, including partial failure.

        Over eight serial links a group command will sometimes not fully
        succeed. Reporting success while one laser is still on would be the worst
        bug this application could have.
        """
        failed = []
        for panel in targets:
            laser = panel.channels.laser
            if laser is not None and laser.output_on:
                failed.append(panel)

        total = len(targets)
        if failed:
            names = ", ".join(panel.channels.name or panel.panel_id for panel in failed)
            self._set_status(f"{total - len(failed)}/{total} off — {names} FAILED",
                             "error")
            for panel in failed:
                repolish(panel, alarm="true")
            self.undo_button.hide()
            log.error("ALL LASERS OFF incomplete: %s still on", names)
            return

        for panel in targets:
            repolish(panel, alarm="false")
        self._undo_state = dict(self._group_prior)
        self._set_status(f"{total} laser(s) off", "warn")
        if any(self._undo_state.values()):
            self.undo_button.show()
            QTimer.singleShot(UNDO_WINDOW_MS, self._expire_undo)

    def _undo_group(self) -> None:
        if not self._undo_state:
            return
        restored = 0
        for panel_id, was_on in self._undo_state.items():
            panel = self.panels.get(panel_id)
            if panel is not None and was_on:
                panel.channels.set_laser_output(True)
                restored += 1
        self._undo_state = None
        self.undo_button.hide()
        self._set_status(f"restored {restored} laser(s)", "warn")

    def _expire_undo(self) -> None:
        self._undo_state = None
        self.undo_button.hide()

    def all_lasers_on(self) -> None:
        """Never a bare button. Energising several beams at once deserves a list."""
        targets = [
            panel for panel in self.panels.values()
            if panel.channels.has_laser and panel.channels.connection.is_usable
        ]
        off = [
            panel for panel in targets
            if panel.channels.laser is not None and not panel.channels.laser.output_on
        ]
        if not off:
            self._set_status("every connected laser is already on", "warn")
            return

        names = "\n".join(
            f"  • {panel.channels.name or panel.panel_id}" for panel in off
        )
        skipped = [
            panel for panel in self.panels.values()
            if panel.channels.has_laser and not panel.channels.connection.is_usable
        ]
        message = f"Enable {len(off)} laser output(s)?\n\n{names}"
        if skipped:
            message += f"\n\n{len(skipped)} device(s) are not connected and will be skipped."
        if self.ramps.any_running():
            message += f"\n\n{len(self.ramps.running_panel_ids())} ramp(s) are running."

        box = QMessageBox(self)
        box.setWindowTitle("Turn lasers on")
        box.setIcon(QMessageBox.Warning)
        box.setText(message)
        box.setStandardButtons(QMessageBox.Cancel | QMessageBox.Yes)
        box.setDefaultButton(QMessageBox.Cancel)
        if box.exec() != QMessageBox.Yes:
            return
        for panel in off:
            panel.channels.set_laser_output(True)
        self._set_status(f"enabling {len(off)} laser(s)", "warn")

    def reconnect_all(self) -> None:
        for panel in self.panels.values():
            panel.channels.reconnect()
        self._set_status("reconnecting…", "warn")

    def set_locked(self, locked: bool) -> None:
        self._locked = locked
        self.lock_button.setChecked(locked)
        repolish(self.toolbar, locked="true" if locked else "false")
        for panel in self.panels.values():
            panel.set_locked(locked)
        self.config.ui.locked = locked
        self.config_changed.emit()

    def set_always_on_top(self, on_top: bool) -> None:
        self.pin_button.setChecked(on_top)
        if bool(self.windowFlags() & Qt.WindowStaysOnTopHint) == on_top:
            self.config.ui.always_on_top = on_top
            return
        self.setWindowFlag(Qt.WindowStaysOnTopHint, on_top)
        if self.isVisible():
            self.show()  # required on Windows for the flag to take effect
        self.config.ui.always_on_top = on_top
        self.config_changed.emit()

    def _cycle_columns(self) -> None:
        self._columns = {0: 1, 1: 2, 2: 3, 3: 0}[self._columns]
        self.config.ui.columns = self._columns
        label = "auto" if self._columns == 0 else str(self._columns)
        self.columns_button.setToolTip(f"Columns: {label} (click to change)")
        self.reflow()
        self.config_changed.emit()

    def _toggle_collapse_all(self) -> None:
        collapse = any(not panel.collapsed for panel in self.panels.values())
        for panel in self.panels.values():
            panel.set_collapsed(collapse)
        self.reflow()

    # ------------------------------------------------------------------
    # Ramps
    # ------------------------------------------------------------------

    def _panel_config(self, panel_id: str) -> PanelConfig | None:
        return self.config.panel(panel_id)

    def _start_ramp(self, panel_id: str) -> None:
        panel = self.panels.get(panel_id)
        entry = self._panel_config(panel_id)
        if panel is None or entry is None:
            return
        self.ramps.start(panel.channels, RampParams.from_config(entry.ramp))

    def _open_ramp_popup(self, panel_id: str) -> None:
        panel = self.panels.get(panel_id)
        entry = self._panel_config(panel_id)
        if panel is None or entry is None:
            return
        popup = RampPopup(RampParams.from_config(entry.ramp),
                          panel.channels.name or panel_id, self)
        popup.save_requested.connect(
            lambda params, apply_all, pid=panel_id: self._save_ramp(pid, params, apply_all)
        )
        popup.start_requested.connect(
            lambda params, pid=panel_id: self._start_with(pid, params)
        )
        self._popup = popup
        popup.show_under(panel.ramp_button)

    def _save_ramp(self, panel_id: str, params: RampParams, apply_all: bool) -> None:
        entry = self._panel_config(panel_id)
        if entry is None:
            return
        entry.ramp.delta_c = params.delta_c
        entry.ramp.ascend_s = params.ascend_s
        entry.ramp.hold_s = params.hold_s
        entry.ramp.descend_s = params.descend_s
        if apply_all:
            self.config.default_ramp.delta_c = params.delta_c
            self.config.default_ramp.ascend_s = params.ascend_s
            self.config.default_ramp.hold_s = params.hold_s
            self.config.default_ramp.descend_s = params.descend_s
        panel = self.panels.get(panel_id)
        if panel is not None:
            panel.set_ramp_params(params)
        self.config_changed.emit()

    def _start_with(self, panel_id: str, params: RampParams) -> None:
        panel = self.panels.get(panel_id)
        if panel is not None:
            self.ramps.start(panel.channels, params)

    def _on_ramp_progress(self, progress) -> None:
        panel = self.panels.get(progress.panel_id)
        if panel is not None:
            panel.on_ramp_progress(progress)

    def _on_ramp_finished(self, panel_id: str, reason: str) -> None:
        panel = self.panels.get(panel_id)
        if panel is not None:
            panel.on_ramp_finished()
        if reason not in ("done", "aborted"):
            self._set_status(f"ramp {reason}", "warn")
        self.config_changed.emit()

    def _on_ramp_refused(self, panel_id: str, reason: str) -> None:
        """Say why, without a modal.

        A refused ramp is a "that would not have done what you wanted" message,
        not an emergency. A modal here would steal focus from whatever else is
        running on the bench, and this app is meant to sit quietly beside other
        lab software. The reason goes to the status line (held there long enough
        to read) and onto the ramp button's tooltip, and the panel flashes.
        """
        log.warning("%s: ramp refused: %s", panel_id, reason)
        self._set_status(f"ramp refused: {reason}", "error", sticky_s=12.0)
        panel = self.panels.get(panel_id)
        if panel is not None:
            panel.show_ramp_refusal(reason)

    def _on_ramp_stranded(self, panel_id: str, base: float) -> None:
        panel = self.panels.get(panel_id)
        name = (panel.channels.name if panel else panel_id) or panel_id
        QMessageBox.warning(
            self,
            "Ramp abandoned",
            f"The ramp on '{name}' was abandoned after the link stayed down.\n\n"
            f"The instrument's physical setpoint is UNKNOWN. A write of "
            f"{base:.3f} °C was attempted, but it could not be confirmed.\n\n"
            f"Check the instrument's front panel.",
        )

    def show_recovery(self, records, on_restore) -> None:
        """A ramp was interrupted by a crash. Offer to put the setpoint back."""
        if not records:
            return
        lines = ", ".join(
            f"'{record.nickname or record.panel_id}' → {record.base_setpoint_c:.3f} °C"
            for record in records
        )
        self.recovery_text.setText(
            f"A ramp was interrupted before it finished: {lines}. "
            f"Restore the original setpoint?"
        )
        try:
            self.recovery_restore.clicked.disconnect()
        except RuntimeError:
            pass
        self.recovery_restore.clicked.connect(
            lambda: (on_restore(records), self.recovery_banner.hide())
        )
        self.recovery_banner.show()

    # ------------------------------------------------------------------
    # Status
    # ------------------------------------------------------------------

    def _set_status(self, text: str, state: str = "", sticky_s: float = 0.0) -> None:
        set_text_if_changed(self.status, text)
        repolish(self.status, state=state)
        if sticky_s > 0:
            # Hold a message long enough to actually be read, instead of letting
            # the once-a-second device count overwrite it.
            self._sticky_until = time.monotonic() + sticky_s

    def _update_status(self) -> None:
        if self.undo_button.isVisible():
            return
        if time.monotonic() < self._sticky_until:
            return
        total = len(self.panels)
        if not total:
            self._set_status("")
            return
        online = sum(
            1 for panel in self.panels.values()
            if panel.channels.connection is ConnectionState.ONLINE
        )
        degraded = sum(
            1 for panel in self.panels.values()
            if panel.channels.connection is ConnectionState.DEGRADED
        )
        state = ""
        text = f"{online}/{total}"
        if degraded:
            text += f" · {degraded} stale"
            state = "warn"
        elif online < total:
            state = "error"
        if self.ramps.any_running():
            text += f" · {len(self.ramps.running_panel_ids())} ramping"
        self._set_status(text, state)

    # ------------------------------------------------------------------
    # Nicknames and layout persistence
    # ------------------------------------------------------------------

    def _on_rename(self, panel_id: str, name: str) -> None:
        entry = self._panel_config(panel_id)
        if entry is None:
            return
        entry.nickname = name
        panel = self.panels.get(panel_id)
        if panel is not None:
            panel.set_name(name)
        self.config_changed.emit()

    def _on_collapse_toggled(self, panel_id: str, collapsed: bool) -> None:
        entry = self._panel_config(panel_id)
        if entry is not None and entry.collapsed != collapsed:
            entry.collapsed = collapsed
            self.config_changed.emit()
        self.reflow()

    # ------------------------------------------------------------------
    # Window events
    # ------------------------------------------------------------------

    def changeEvent(self, event):
        if event.type() == QEvent.ActivationChange and self.isActiveWindow():
            self._last_activated = time.monotonic()
        super().changeEvent(event)

    def activated_recently(self, window_ms: int) -> bool:
        """Used by the output toggles.

        On Windows, clicking an inactive window delivers the click straight to
        the widget under the cursor, so raising the app could otherwise toggle a
        laser.
        """
        return (time.monotonic() - self._last_activated) * 1000.0 < window_ms

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._columns == 0:
            self.reflow()

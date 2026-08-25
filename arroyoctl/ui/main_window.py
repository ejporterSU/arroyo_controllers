"""The main window: toolbar, panel grid, global laser off, Lock UI.

Deliberately without a menu bar or a status bar -- both fold into the gear button
and the right-hand status text, which recovers more vertical space than going
frameless would, and without losing Windows snap, resize grips or DWM shadows.
"""

from __future__ import annotations

import logging
import time

from PySide6.QtCore import QEvent, QKeyCombination, QTimer, Qt, Signal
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
from .console import WireConsole
from .panel import DevicePanel
from .ramp_popup import RampPopup
from .style import Metrics, Palette, repolish, set_text_if_changed

log = logging.getLogger(__name__)

# How long to wait for a global laser-off to take effect before reporting on it.
GROUP_VERIFY_MS = 1500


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
        self._build_toolbar(root)
        self._build_grid(root)
        self._build_console(root)
        self._build_shortcuts()

        self.ramps.progress.connect(self._on_ramp_progress)
        self.ramps.finished.connect(self._on_ramp_finished)
        self.ramps.refused.connect(self._on_ramp_refused)
        self.ramps.stranded.connect(self._on_ramp_stranded)

        self._status_timer = QTimer(self)
        self._status_timer.setInterval(1000)
        self._status_timer.timeout.connect(self._update_status)
        self._status_timer.start()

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
        menu.addAction("Reconnect everything", self.reconnect_all)
        self.all_on_menu.setMenu(menu)
        row.addWidget(self.all_on_menu)

        row.addWidget(self._separator())

        self.columns_button = self._icon_button("▦", "Columns: 1 / 2 / 3")
        self.columns_button.clicked.connect(self._cycle_columns)
        row.addWidget(self.columns_button)

        row.addWidget(self._separator())

        self.lock_button = self._icon_button(
            "🔒",
            "Lock the interface: everything stays readable but nothing can be\n"
            "operated. Use it while an experiment is running.",
        )
        self.lock_button.setCheckable(True)
        self.lock_button.toggled.connect(self.set_locked)
        row.addWidget(self.lock_button)

        self.setup_button = self._icon_button("⚙", "Devices and settings (Ctrl+D)")
        row.addWidget(self.setup_button)

        row.addStretch(1)

        self.status = QLabel("", self)
        self.status.setObjectName("status")
        self.status.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        row.addWidget(self.status)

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

    def _build_console(self, root: QVBoxLayout) -> None:
        """The wire console, under the grid.

        The scroll area above has the layout stretch, so this keeps its own
        natural height and collapses to a single header row.
        """
        self.console = WireConsole(
            self._palette,
            self._metrics,
            opened=self.config.ui.console_open,
            parent=self,
        )
        self.console.state_changed.connect(self._on_console_state_changed)
        root.addWidget(self.console)

    def _on_console_state_changed(self) -> None:
        # Only whether it is open. The polling filter resets each launch on
        # purpose: it is a debugging mode, not a preference.
        if self.config.ui.console_open == self.console.opened:
            return
        self.config.ui.console_open = self.console.opened
        self.config_changed.emit()

    def _build_shortcuts(self) -> None:
        # A deliberate chord, no confirmation.
        QShortcut(QKeySequence("Ctrl+Shift+O"), self, self.all_lasers_off)
        QShortcut(QKeySequence("Ctrl+L"), self,
                  lambda: self.lock_button.setChecked(not self._locked))
        QShortcut(
            QKeySequence(QKeyCombination(Qt.ControlModifier, Qt.Key_QuoteLeft)),
            self,
            lambda: self.console.set_opened(not self.console.opened),
        )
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
            parent=self.grid_host,
        )
        panel.rename_requested.connect(self._on_rename)
        panel.ramp_requested.connect(self._start_ramp)
        panel.ramp_abort_requested.connect(self.ramps.abort)
        panel.ramp_settings_requested.connect(self._open_ramp_popup)
        panel.link_toggle_requested.connect(self._on_link_toggle)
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

        columns = max(1, min(self._columns or 1, len(ordered)))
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

        for panel in targets:
            laser = panel.channels.laser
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
            log.error("ALL LASERS OFF incomplete: %s still on", names)
            return

        for panel in targets:
            repolish(panel, alarm="false")
        self._set_status(f"{total} laser(s) off", "warn")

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

    def _cycle_columns(self) -> None:
        self._columns = {1: 2, 2: 3, 3: 1}.get(self._columns, 1)
        self.config.ui.columns = self._columns
        self.columns_button.setToolTip(f"Columns: {self._columns} (click to change)")
        self.reflow()
        self.config_changed.emit()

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
        # is_parked on the combined state, not channels.parked: for a virtual
        # combo with one half deliberately off and one half genuinely dropped,
        # worse() surfaces the drop -- which is the half that needs attention.
        parked = sum(
            1 for panel in self.panels.values()
            if panel.channels.connection.is_parked
        )
        state = ""
        text = f"{online}/{total}"
        if parked:
            text += f" · {parked} off"
        if degraded:
            text += f" · {degraded} stale"
            state = "warn"
        elif total - online - degraded - parked > 0:
            # Red only for links that are down without being asked to be.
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

    def _on_link_toggle(self, panel_id: str) -> None:
        """Connect or disconnect one panel's link.

        Disconnecting actually releases the serial port, which is the point: on
        Windows the port is exclusive, so this is what lets Arroyo's own software
        take the instrument for a manual tweak.
        """
        panel = self.panels.get(panel_id)
        if panel is None:
            return
        channels = panel.channels
        if channels.parked:
            channels.connect_link()
            self._set_status("connecting…", sticky_s=3.0)
            return
        if self._locked:
            self._set_status("locked — unlock to disconnect", "warn", sticky_s=4.0)
            return
        if self.ramps.is_running(panel_id):
            # Going blind mid-ramp would also trip the stranded-setpoint warning,
            # which is alarming and, for a disconnect the user asked for, untrue.
            self._set_status(
                "abort the ramp before disconnecting", "warn", sticky_s=6.0
            )
            return
        channels.disconnect_link()
        self._set_status("disconnected — port released", sticky_s=6.0)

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


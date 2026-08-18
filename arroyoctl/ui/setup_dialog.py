"""Device setup: scan, rename, pair into virtual combos, reorder.

Edits a copy of the configuration, so Cancel really cancels. Pairing and type
changes tear down connections, so they only take effect on OK.
"""

from __future__ import annotations

import copy
import logging

from PySide6.QtCore import QThread, Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
)

from ..config import AppConfig, DeviceConfig, PanelConfig, config_from_scan
from ..scanner import ScanWorker

log = logging.getLogger(__name__)

COL_NAME, COL_TYPE, COL_MODEL, COL_SERIAL, COL_PORT, COL_STATUS = range(6)
ROLE_PANEL = Qt.UserRole + 1
ROLE_DEVICE = Qt.UserRole + 2

TYPE_CHOICES = (
    ("Auto", None),
    ("TEC", "tec"),
    ("Current", "current"),
    ("Combo", "combo"),
)


class SetupDialog(QDialog):
    """The one place devices are added, named, paired and ordered."""

    def __init__(self, config: AppConfig, backend, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Devices")
        self.config = copy.deepcopy(config)
        self.backend = backend
        self._scan_thread: QThread | None = None
        self._scan_worker: ScanWorker | None = None

        outer = QVBoxLayout(self)
        outer.setSpacing(6)

        self._build_actions(outer)
        self._build_tree(outer)
        self._build_selection_row(outer)
        self._build_settings(outer)

        buttons = QDialogButtonBox(
            QDialogButtonBox.Ok | QDialogButtonBox.Cancel, self
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        outer.addWidget(buttons)

        self.resize(720, 460)
        self.reload()

    # ------------------------------------------------------------------
    # Construction
    # ------------------------------------------------------------------

    def _build_actions(self, outer: QVBoxLayout) -> None:
        row = QHBoxLayout()
        row.setSpacing(4)

        self.scan_button = QPushButton("Scan ports", self)
        self.scan_button.clicked.connect(self._start_scan)
        row.addWidget(self.scan_button)

        row.addStretch(1)

        self.pair_button = QPushButton("⇔ Pair as combo", self)
        self.pair_button.setToolTip(
            "Select one temperature controller and one current controller to\n"
            "present them as a single panel."
        )
        self.pair_button.clicked.connect(self._pair_selected)
        row.addWidget(self.pair_button)

        self.unpair_button = QPushButton("Unpair", self)
        self.unpair_button.clicked.connect(self._unpair_selected)
        row.addWidget(self.unpair_button)

        self.up_button = QPushButton("↑", self)
        self.up_button.setFixedWidth(28)
        self.up_button.clicked.connect(lambda: self._move_selected(-1))
        row.addWidget(self.up_button)

        self.down_button = QPushButton("↓", self)
        self.down_button.setFixedWidth(28)
        self.down_button.clicked.connect(lambda: self._move_selected(1))
        row.addWidget(self.down_button)

        outer.addLayout(row)

    def _build_tree(self, outer: QVBoxLayout) -> None:
        self.tree = QTreeWidget(self)
        self.tree.setColumnCount(6)
        self.tree.setHeaderLabels(
            ["Nickname", "Type", "Model", "USB serial", "Port", "Status"]
        )
        self.tree.setAlternatingRowColors(True)
        self.tree.setRootIsDecorated(True)
        self.tree.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.tree.setEditTriggers(
            QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed
        )
        header = self.tree.header()
        header.setSectionResizeMode(COL_NAME, QHeaderView.Stretch)
        for column in (COL_TYPE, COL_MODEL, COL_SERIAL, COL_PORT, COL_STATUS):
            header.setSectionResizeMode(column, QHeaderView.ResizeToContents)
        self.tree.itemChanged.connect(self._on_item_changed)
        self.tree.itemSelectionChanged.connect(self._sync_buttons)
        outer.addWidget(self.tree, 1)

    def _build_selection_row(self, outer: QVBoxLayout) -> None:
        row = QHBoxLayout()
        row.setSpacing(4)
        self.selection_label = QLabel("", self)
        self.selection_label.setObjectName("badge")
        row.addWidget(self.selection_label, 1)

        # With eight identical boxes in a rack this is the difference between a
        # ten-second job and tracing cables.
        self.identify_button = QPushButton("🔊 Identify (beep)", self)
        self.identify_button.setToolTip("Beep the selected instrument")
        self.identify_button.clicked.connect(self._identify_selected)
        row.addWidget(self.identify_button)

        self.forget_button = QPushButton("Forget", self)
        self.forget_button.setToolTip("Remove this device and its panel from the layout")
        self.forget_button.clicked.connect(self._forget_selected)
        row.addWidget(self.forget_button)
        outer.addLayout(row)

    def _build_settings(self, outer: QVBoxLayout) -> None:
        row = QHBoxLayout()
        row.setSpacing(8)

        row.addWidget(QLabel("Poll interval", self))
        self.poll_box = QSpinBox(self)
        self.poll_box.setRange(100, 5000)
        self.poll_box.setSingleStep(100)
        self.poll_box.setSuffix(" ms")
        self.poll_box.setValue(self.config.polling.fast_ms)
        row.addWidget(self.poll_box)

        row.addWidget(QLabel("Density", self))
        self.density_box = QComboBox(self)
        self.density_box.addItems(["compact", "comfortable"])
        self.density_box.setCurrentText(self.config.ui.density)
        row.addWidget(self.density_box)

        row.addWidget(QLabel("UI scale", self))
        self.scale_box = QComboBox(self)
        for value in (90, 100, 115, 130):
            self.scale_box.addItem(f"{value}%", value)
        index = self.scale_box.findData(self.config.ui.ui_scale)
        self.scale_box.setCurrentIndex(max(0, index))
        row.addWidget(self.scale_box)

        row.addWidget(QLabel("Theme", self))
        self.theme_box = QComboBox(self)
        self.theme_box.addItems(["dark", "light"])
        self.theme_box.setCurrentText(self.config.ui.theme)
        row.addWidget(self.theme_box)

        row.addStretch(1)
        self.restart_note = QLabel("", self)
        self.restart_note.setObjectName("badge")
        row.addWidget(self.restart_note)

        for widget in (self.density_box, self.scale_box, self.theme_box):
            widget.currentIndexChanged.connect(
                lambda _index: self.restart_note.setText(
                    "appearance changes apply on restart"
                )
            )
        outer.addLayout(row)

    # ------------------------------------------------------------------
    # Populating
    # ------------------------------------------------------------------

    def reload(self) -> None:
        self.tree.blockSignals(True)
        self.tree.clear()
        for panel in self.config.ordered_panels():
            self.tree.addTopLevelItem(self._make_panel_item(panel))
        self._add_unassigned_devices()
        self.tree.expandAll()
        self.tree.blockSignals(False)
        self._sync_buttons()

    def _make_panel_item(self, panel: PanelConfig) -> QTreeWidgetItem:
        item = QTreeWidgetItem()
        label = panel.nickname or "(unnamed)"
        if panel.is_virtual_combo:
            label += "  ⇔"
        item.setText(COL_NAME, label)
        item.setData(COL_NAME, ROLE_PANEL, panel.panel_id)
        item.setFlags(item.flags() | Qt.ItemIsEditable)

        if panel.is_virtual_combo:
            item.setText(COL_TYPE, "Virtual")
            item.setText(COL_MODEL, "—")
            item.setText(COL_SERIAL, "—")
            item.setText(COL_PORT, "—")
            tec = self.config.device(panel.tec_device)
            laser = self.config.device(panel.laser_device)
            present = sum(1 for entry in (tec, laser) if entry and entry.last_port)
            item.setText(COL_STATUS, f"{present} of 2 present")
            for role, entry in (("TEC half", tec), ("LD half", laser)):
                child = QTreeWidgetItem()
                child.setText(COL_NAME, f"  {role}")
                self._fill_device_columns(child, entry)
                item.addChild(child)
        else:
            entry = self.config.device(panel.tec_device or panel.laser_device)
            self._fill_device_columns(item, entry)
        return item

    def _fill_device_columns(self, item: QTreeWidgetItem, entry: DeviceConfig | None):
        if entry is None:
            item.setText(COL_TYPE, "—")
            item.setText(COL_STATUS, "⚠ missing")
            return
        item.setData(COL_NAME, ROLE_DEVICE, entry.id)
        item.setText(COL_MODEL, entry.model or "—")
        item.setText(COL_SERIAL, entry.ftdi_serial or entry.serial or "—")
        item.setText(COL_PORT, entry.last_port or "—")
        caps = entry.capabilities()
        inferred = caps.describe()
        if entry.caps_override:
            item.setText(COL_TYPE, entry.caps_override.title())
        else:
            item.setText(COL_TYPE, f"Auto ({inferred})")
        # A remembered-but-absent device stays visible as a disconnected panel,
        # so a missing laser is obvious rather than silently gone.
        item.setText(COL_STATUS, "ok" if entry.last_port else "⚠ not present")

    def _add_unassigned_devices(self) -> None:
        used = self.config.used_device_ids()
        for entry in self.config.devices:
            if entry.id in used:
                continue
            item = QTreeWidgetItem()
            item.setText(COL_NAME, "(no panel)")
            self._fill_device_columns(item, entry)
            item.setText(COL_STATUS, "unassigned")
            self.tree.addTopLevelItem(item)

    # ------------------------------------------------------------------
    # Selection helpers
    # ------------------------------------------------------------------

    def _selected_panels(self) -> list[PanelConfig]:
        out = []
        for item in self.tree.selectedItems():
            panel_id = item.data(COL_NAME, ROLE_PANEL)
            entry = self.config.panel(panel_id) if panel_id else None
            if entry is not None and entry not in out:
                out.append(entry)
        return out

    def _selected_devices(self) -> list[DeviceConfig]:
        out = []
        for item in self.tree.selectedItems():
            device_id = item.data(COL_NAME, ROLE_DEVICE)
            entry = self.config.device(device_id) if device_id else None
            if entry is not None and entry not in out:
                out.append(entry)
        return out

    def _sync_buttons(self) -> None:
        panels = self._selected_panels()
        devices = self._selected_devices()

        pairable, why = self._pairable(panels)
        self.pair_button.setEnabled(pairable)
        # A disabled button with an explanation beats a dialog saying "invalid
        # selection" after the fact.
        self.pair_button.setToolTip(why)

        self.unpair_button.setEnabled(
            len(panels) == 1 and panels[0].is_virtual_combo
        )
        self.identify_button.setEnabled(len(devices) == 1)
        self.forget_button.setEnabled(bool(devices))
        self.up_button.setEnabled(len(panels) == 1)
        self.down_button.setEnabled(len(panels) == 1)

        if len(devices) == 1:
            entry = devices[0]
            self.selection_label.setText(
                f"{entry.model or entry.id} · {entry.serial or 'no serial'} · "
                f"{entry.last_port or 'not present'}"
            )
        elif panels:
            self.selection_label.setText(f"{len(panels)} panel(s) selected")
        else:
            self.selection_label.setText("")

    def _pairable(self, panels: list[PanelConfig]) -> tuple[bool, str]:
        if len(panels) != 2:
            return False, "Select exactly two panels: one TEC and one current source."
        first, second = panels
        if first.is_virtual_combo or second.is_virtual_combo:
            return False, "One of these is already a virtual combo. Unpair it first."
        if first.is_real_combo or second.is_real_combo:
            return False, "A ComboSource already has both channels."

        tec = [panel for panel in panels if panel.tec_device and not panel.laser_device]
        laser = [panel for panel in panels if panel.laser_device and not panel.tec_device]
        if len(tec) == 1 and len(laser) == 1:
            return True, "Present these two instruments as one panel."
        return False, "Need one temperature-only and one current-only panel."

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------

    def _on_item_changed(self, item: QTreeWidgetItem, column: int) -> None:
        if column != COL_NAME:
            return
        panel_id = item.data(COL_NAME, ROLE_PANEL)
        panel = self.config.panel(panel_id) if panel_id else None
        if panel is None:
            return
        text = item.text(COL_NAME).replace("⇔", "").strip()
        if text == "(unnamed)":
            text = ""
        panel.nickname = text

    def _pair_selected(self) -> None:
        panels = self._selected_panels()
        ok, why = self._pairable(panels)
        if not ok:
            return
        tec_panel = next(p for p in panels if p.tec_device and not p.laser_device)
        laser_panel = next(p for p in panels if p.laser_device and not p.tec_device)

        tec_panel.laser_device = laser_panel.laser_device
        if not tec_panel.nickname:
            tec_panel.nickname = laser_panel.nickname
        self.config.panels = [
            panel for panel in self.config.panels
            if panel.panel_id != laser_panel.panel_id
        ]
        self._renumber()
        self.reload()

    def _unpair_selected(self) -> None:
        panels = self._selected_panels()
        if len(panels) != 1 or not panels[0].is_virtual_combo:
            return
        panel = panels[0]
        laser_device = panel.laser_device
        panel.laser_device = None
        new_panel = PanelConfig(
            panel_id=self.config.next_panel_id(),
            order=panel.order + 1,
            nickname="",
            laser_device=laser_device,
            tec_nudges_c=list(panel.tec_nudges_c),
            laser_nudges_ma=list(panel.laser_nudges_ma),
            ramp=copy.deepcopy(self.config.default_ramp),
        )
        self.config.panels.append(new_panel)
        self._renumber()
        self.reload()

    def _move_selected(self, direction: int) -> None:
        panels = self._selected_panels()
        if len(panels) != 1:
            return
        ordered = self.config.ordered_panels()
        index = ordered.index(panels[0])
        target = index + direction
        if not 0 <= target < len(ordered):
            return
        ordered[index], ordered[target] = ordered[target], ordered[index]
        for position, panel in enumerate(ordered):
            panel.order = position
        self.reload()
        self._select_panel(panels[0].panel_id)

    def _select_panel(self, panel_id: str) -> None:
        for index in range(self.tree.topLevelItemCount()):
            item = self.tree.topLevelItem(index)
            if item.data(COL_NAME, ROLE_PANEL) == panel_id:
                self.tree.setCurrentItem(item)
                return

    def _renumber(self) -> None:
        for position, panel in enumerate(self.config.ordered_panels()):
            panel.order = position

    def _identify_selected(self) -> None:
        devices = self._selected_devices()
        if len(devices) != 1:
            return
        entry = devices[0]
        if not entry.last_port:
            QMessageBox.information(self, "Identify",
                                    "That device is not present on any port.")
            return
        # A one-shot open is enough for a beep and avoids disturbing a live
        # worker's transaction stream.
        from ..scpi import BEEP
        from ..transport import SerialTransport, TransportError

        transport = SerialTransport(self.backend.factory, entry.last_port,
                                    read_timeout=0.3, retries=0)
        try:
            transport.open()
            transport.write(BEEP)
            self.selection_label.setText(f"beeped {entry.last_port}")
        except TransportError as exc:
            QMessageBox.warning(self, "Identify", f"Could not beep it:\n{exc}")
        finally:
            transport.close()

    def _forget_selected(self) -> None:
        devices = self._selected_devices()
        if not devices:
            return
        names = ", ".join(entry.model or entry.id for entry in devices)
        if QMessageBox.question(
            self, "Forget devices",
            f"Remove {names} from the layout?\n\n"
            "Nicknames and pairings for these devices will be lost.",
        ) != QMessageBox.Yes:
            return
        gone = {entry.id for entry in devices}
        self.config.devices = [
            entry for entry in self.config.devices if entry.id not in gone
        ]
        remaining = []
        for panel in self.config.panels:
            if panel.tec_device in gone:
                panel.tec_device = None
            if panel.laser_device in gone:
                panel.laser_device = None
            if panel.tec_device or panel.laser_device:
                remaining.append(panel)
        self.config.panels = remaining
        self._renumber()
        self.reload()

    # ------------------------------------------------------------------
    # Scanning
    # ------------------------------------------------------------------

    def _start_scan(self) -> None:
        if self._scan_thread is not None:
            return
        self.scan_button.setEnabled(False)
        self.scan_button.setText("Scanning…")

        transport = self.config.transport
        self._scan_worker = ScanWorker(
            self.backend.factory,
            self.backend.comports,
            vids=transport.vids(),
            patterns=transport.scan_description_patterns,
            explicit_ports=transport.extra_ports,
            baud=transport.baud,
        )
        self._scan_thread = QThread(self)
        self._scan_thread.setObjectName("scan")
        self._scan_worker.moveToThread(self._scan_thread)
        self._scan_thread.started.connect(self._scan_worker.run)
        self._scan_worker.progress.connect(self._on_scan_progress)
        self._scan_worker.finished.connect(self._on_scan_finished)
        self._scan_thread.start()

    def _on_scan_progress(self, done: int, total: int, port: str) -> None:
        self.scan_button.setText(f"Scanning {port}… {done}/{total}")

    def _on_scan_finished(self, results) -> None:
        if self._scan_thread is not None:
            self._scan_thread.quit()
            self._scan_thread.wait(2000)
            self._scan_thread = None
        self._scan_worker = None
        self.scan_button.setEnabled(True)
        self.scan_button.setText("Scan ports")

        before = {entry.serial for entry in self.config.devices}
        self.config = config_from_scan(self.config, results)
        found = [result for result in results if result.ok]
        new = [result for result in found if result.serial not in before]
        self._renumber()
        self.reload()

        if not found:
            failures = [result for result in results if not result.ok]
            detail = "\n".join(f"  {result.describe()}" for result in failures[:8])
            QMessageBox.information(
                self, "Scan complete",
                "No Arroyo instruments answered.\n\n" + (detail or "No candidate ports."),
            )
        else:
            self.selection_label.setText(
                f"found {len(found)} instrument(s), {len(new)} new"
            )

    def closeEvent(self, event):
        if self._scan_worker is not None:
            self._scan_worker.cancel()
        if self._scan_thread is not None:
            self._scan_thread.quit()
            self._scan_thread.wait(2000)
            self._scan_thread = None
        super().closeEvent(event)

    # ------------------------------------------------------------------

    def result_config(self) -> AppConfig:
        self.config.polling.fast_ms = self.poll_box.value()
        self.config.ui.density = self.density_box.currentText()
        self.config.ui.ui_scale = int(self.scale_box.currentData())
        self.config.ui.theme = self.theme_box.currentText()
        self._renumber()
        return self.config

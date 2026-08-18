"""Simulator controls, shown only in simulated mode.

Because the simulator runs in-process this window is nearly free, and it is how
the failure states get exercised offline -- stale readings, reconnects, limit
trips and desync recovery are half the design and are miserable to develop
against real hardware.
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from ..sim import SimFaults


class SimDock(QWidget):
    """Ambient temperature, per-device faults, and forced disconnects."""

    def __init__(self, registry, parent=None):
        super().__init__(parent, Qt.Window)
        self.registry = registry
        self.setWindowTitle("Simulator controls")

        outer = QVBoxLayout(self)
        outer.setSpacing(6)

        ambient = QGroupBox("Environment", self)
        ambient_row = QHBoxLayout(ambient)
        ambient_row.addWidget(QLabel("Ambient", self))
        self.ambient_slider = QSlider(Qt.Horizontal, self)
        self.ambient_slider.setRange(150, 350)  # 15.0 to 35.0 degC
        self.ambient_slider.setValue(220)
        self.ambient_label = QLabel("22.0 °C", self)
        self.ambient_slider.valueChanged.connect(self._on_ambient)
        ambient_row.addWidget(self.ambient_slider, 1)
        ambient_row.addWidget(self.ambient_label)
        outer.addWidget(ambient)

        devices = QGroupBox("Instruments", self)
        grid = QGridLayout(devices)
        grid.setHorizontalSpacing(6)
        grid.setVerticalSpacing(3)
        headers = ("Port", "Model", "", "", "", "")
        for column, text in enumerate(headers):
            label = QLabel(text, self)
            label.setObjectName("badge")
            grid.addWidget(label, 0, column)

        self._fault_boxes: dict[str, QCheckBox] = {}
        for row, (port, instrument) in enumerate(registry.instruments.items(), start=1):
            grid.addWidget(QLabel(port, self), row, 0)
            grid.addWidget(QLabel(instrument.model, self), row, 1)

            drop = QCheckBox("5% reply loss", self)
            drop.toggled.connect(
                lambda on, key=port: self._set_faults(key, drop=on)
            )
            grid.addWidget(drop, row, 2)
            self._fault_boxes[port] = drop

            late = QCheckBox("late replies", self)
            late.setToolTip(
                "Replies that arrive after the read timeout -- the condition that\n"
                "permanently desynchronizes a naive transport."
            )
            late.toggled.connect(
                lambda on, key=port: self._set_faults(key, late=on)
            )
            grid.addWidget(late, row, 3)

            unplug = QPushButton("Unplug 10s", self)
            unplug.clicked.connect(
                lambda _checked=False, key=port: self.registry.force_offline(key, 10.0)
            )
            grid.addWidget(unplug, row, 4)

            if instrument.caps.tec:
                trip = QPushButton("Trip THI", self)
                trip.setToolTip("Force a high-temperature limit trip: output off + error")
                trip.clicked.connect(
                    lambda _checked=False, dev=instrument: dev.trip_high_limit()
                )
                grid.addWidget(trip, row, 5)

        outer.addWidget(devices)
        outer.addStretch(1)
        self.resize(560, 320)

    def _on_ambient(self, value: int) -> None:
        celsius = value / 10.0
        self.ambient_label.setText(f"{celsius:.1f} °C")
        self.registry.set_ambient(celsius)

    def _set_faults(self, port: str, *, drop: bool | None = None,
                    late: bool | None = None) -> None:
        instrument = self.registry.instruments.get(port)
        if instrument is None:
            return
        faults = instrument.faults
        new = SimFaults(
            latency_s=faults.latency_s,
            latency_jitter_s=faults.latency_jitter_s,
            drop_reply_prob=(0.05 if drop else 0.0) if drop is not None
            else faults.drop_reply_prob,
            garbage_prob=faults.garbage_prob,
            truncate_prob=faults.truncate_prob,
            slow_reply_prob=faults.slow_reply_prob,
            late_reply_prob=(0.05 if late else 0.0) if late is not None
            else faults.late_reply_prob,
            raise_prob=faults.raise_prob,
        )
        instrument.faults = new

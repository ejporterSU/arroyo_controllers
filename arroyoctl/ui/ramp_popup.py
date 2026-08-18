"""Per-panel ramp parameters, in a popup rather than a dialog.

A popup has no title bar, dismisses on click-away, and does not steal window
focus -- and because it is per-panel, the numbers you see are the ones that panel
will actually use. It costs zero permanent space on the panel face.
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QDoubleSpinBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..ramp import RampParams


class RampPopup(QFrame):
    """Delta, rise, dwell and return time, with a derived rate readout."""

    start_requested = Signal(object)  # RampParams
    save_requested = Signal(object, bool)  # RampParams, apply_to_all

    def __init__(self, params: RampParams, name: str, parent=None):
        super().__init__(parent, Qt.Popup)
        self.setObjectName("panel")
        self.setFrameShape(QFrame.NoFrame)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(8, 6, 8, 6)
        outer.setSpacing(4)

        title = QLabel(f"Ramp · {name}" if name else "Ramp", self)
        title.setObjectName("nickname")
        outer.addWidget(title)

        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(6)
        grid.setVerticalSpacing(3)

        self.delta = self._spin(params.delta_c, -20.0, 20.0, 2, 0.05, " °C")
        self.delta.setToolTip("how far the setpoint moves; negative ramps downward")
        grid.addWidget(QLabel("Rise Δ", self), 0, 0)
        grid.addWidget(self.delta, 0, 1)

        self.ascend = self._spin(params.ascend_s, 0.0, 600.0, 1, 0.5, " s")
        self.ascend.setToolTip("0 jumps straight to the peak")
        grid.addWidget(QLabel("over", self), 1, 0)
        grid.addWidget(self.ascend, 1, 1)

        self.hold = self._spin(params.hold_s, 0.0, 600.0, 1, 1.0, " s")
        self.hold.setToolTip(
            "dwell at the peak so the thermal transient settles before the\n"
            "useful part of the sweep begins"
        )
        grid.addWidget(QLabel("Dwell", self), 2, 0)
        grid.addWidget(self.hold, 2, 1)

        self.descend = self._spin(params.descend_s, 0.5, 3600.0, 0, 5.0, " s")
        self.descend.setToolTip("the slow return -- this is the segment that captures")
        grid.addWidget(QLabel("Return over", self), 3, 0)
        grid.addWidget(self.descend, 3, 1)

        outer.addLayout(grid)

        # You specify a duration, but you think in a sweep rate -- that is what
        # the capture range cares about. Worth the twelve pixels.
        self.rate = QLabel("", self)
        self.rate.setObjectName("badge")
        self.rate.setAlignment(Qt.AlignRight)
        outer.addWidget(self.rate)

        line = QFrame(self)
        line.setFrameShape(QFrame.HLine)
        outer.addWidget(line)

        self.apply_all = QCheckBox("Set as default for new panels", self)
        outer.addWidget(self.apply_all)

        buttons = QHBoxLayout()
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.addStretch(1)
        save = QPushButton("Save", self)
        save.clicked.connect(self._on_save)
        buttons.addWidget(save)
        start = QPushButton("Start", self)
        start.setDefault(True)
        start.clicked.connect(self._on_start)
        buttons.addWidget(start)
        outer.addLayout(buttons)

        for box in (self.delta, self.descend):
            box.valueChanged.connect(self._update_rate)
        self._update_rate()
        self.setFixedWidth(230)

    def _spin(self, value, low, high, decimals, step, suffix) -> QDoubleSpinBox:
        box = QDoubleSpinBox(self)
        box.setDecimals(decimals)
        box.setRange(low, high)
        box.setSingleStep(step)
        box.setSuffix(suffix)
        box.setValue(value)
        box.setKeyboardTracking(False)
        return box

    def params(self) -> RampParams:
        return RampParams(
            delta_c=self.delta.value(),
            ascend_s=self.ascend.value(),
            hold_s=self.hold.value(),
            descend_s=self.descend.value(),
        )

    def _update_rate(self) -> None:
        params = self.params()
        self.rate.setText(f"= {params.descend_rate_c_per_min:.2f} °C/min return")

    def _on_start(self) -> None:
        params = self.params()
        self.save_requested.emit(params, self.apply_all.isChecked())
        self.start_requested.emit(params)
        self.close()

    def _on_save(self) -> None:
        self.save_requested.emit(self.params(), self.apply_all.isChecked())
        self.close()

    def show_under(self, widget: QWidget) -> None:
        point = widget.mapToGlobal(widget.rect().bottomLeft())
        self.move(point.x() - self.width() + widget.width(), point.y() + 2)
        self.show()

"""The small custom widgets a panel is built from.

Each one exists because the stock widget gets something wrong for an instrument
panel. The recurring theme is that a control must never lie: a stale number must
not look live, an uncommitted edit must not look applied, and a value the
instrument refused must not remain on screen as though it took.
"""

from __future__ import annotations

import math

from PySide6.QtCore import QLocale, QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QDoubleSpinBox,
    QGridLayout,
    QLabel,
    QLineEdit,
    QToolButton,
    QWidget,
)

from .style import Metrics, Palette, mono_family, repolish

# ----------------------------------------------------------------------


class StatusDot(QWidget):
    """Link indicator. Painted, not a unicode bullet in a label.

    States are distinguished by *fill topology* as well as by hue -- filled,
    ringed, hollow, slashed -- because this design is green-and-red heavy and
    roughly 8% of men have some red/green deficiency. A virtual combo paints two
    half-discs, so a single degraded link shows you which of its two instruments
    stopped answering.
    """

    clicked = Signal()

    OK = "ok"
    STALE = "stale"
    OFFLINE = "offline"
    FAULT = "fault"

    def __init__(self, palette: Palette, size: int, parent=None):
        super().__init__(parent)
        self._palette = palette
        self._size = size
        self._left = self.OFFLINE
        self._right: str | None = None  # set for a virtual combo
        self.setFixedSize(size, size)
        self.setCursor(Qt.PointingHandCursor)
        self.setAccessibleName("link status")

    def set_states(self, left: str, right: str | None = None) -> None:
        if (left, right) == (self._left, self._right):
            return
        self._left, self._right = left, right
        self.update()

    def sizeHint(self) -> QSize:
        return QSize(self._size, self._size)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)

    def _color(self, state: str) -> QColor:
        return QColor({
            self.OK: self._palette.green,
            self.STALE: self._palette.amber,
            self.OFFLINE: self._palette.dim,
            self.FAULT: self._palette.red,
        }.get(state, self._palette.dim))

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(1, 1, self.width() - 2, self.height() - 2)

        if self._right is None:
            self._paint_state(painter, rect, self._left, whole=True)
        else:
            self._paint_state(painter, rect, self._left, half="left")
            self._paint_state(painter, rect, self._right, half="right")
            painter.setPen(QPen(QColor(self._palette.panel), 1))
            painter.drawLine(
                QPointF(rect.center().x(), rect.top()),
                QPointF(rect.center().x(), rect.bottom()),
            )
        painter.end()

    def _paint_state(self, painter, rect, state, *, whole=False, half=None):
        color = self._color(state)
        path = QPainterPath()
        if whole:
            path.addEllipse(rect)
        else:
            start = 90 if half == "left" else -90
            path.moveTo(rect.center())
            path.arcTo(rect, start, 180)
            path.closeSubpath()

        if state in (self.OK, self.STALE):
            painter.setBrush(color)
            painter.setPen(Qt.NoPen)
            painter.drawPath(path)
            if state == self.STALE:
                painter.setBrush(Qt.NoBrush)
                painter.setPen(QPen(QColor(self._palette.amber), 1.6))
                painter.drawEllipse(rect.adjusted(-0.8, -0.8, 0.8, 0.8))
        else:
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QPen(color, 1.4))
            painter.drawPath(path)
            if state == self.FAULT:
                painter.drawLine(rect.bottomLeft(), rect.topRight())


# ----------------------------------------------------------------------


class SetpointBox(QDoubleSpinBox):
    """A setpoint field that cannot silently send half-typed values.

    Three behaviours are load-bearing:

    * ``setKeyboardTracking(False)`` -- otherwise typing "2", "5" sends ``2``
      and then ``25`` to the instrument. Commit happens on Enter or focus-out.
    * The mouse wheel is ignored unless the field has focus. Wheel-over-an-
      unfocused-spinbox is the most common way a lab GUI silently changes a
      setpoint: you scroll down to see device 7 and alter device 3 on the way
      past. Unfocused, the wheel scrolls the panel list instead.
    * Arrow keys step by ``singleStep`` and PageUp/PageDown by ten times that,
      which Qt already implements -- so setting the step to 0.01 gives the
      requested 0.01/0.10 keyboard granularity for free.
    """

    committed = Signal(float)
    editing_started = Signal()

    def __init__(self, decimals: int, step: float, parent=None):
        super().__init__(parent)
        self.setObjectName("setpoint")
        self.setButtonSymbols(QAbstractSpinBox.NoButtons)
        self.setDecimals(decimals)
        self.setSingleStep(step)
        self.setKeyboardTracking(False)
        self.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.setAccelerated(True)
        self.setFocusPolicy(Qt.StrongFocus)
        # A comma-decimal system locale would otherwise corrupt parsing.
        self.setLocale(QLocale.c())
        self.setRange(-999.0, 999.0)
        self.setCorrectionMode(QAbstractSpinBox.CorrectToNearestValue)

        self._quiet = False  # suppress signals while syncing from telemetry
        self._committed_value = 0.0
        self.editingFinished.connect(self._on_editing_finished)

    # -- programmatic updates -------------------------------------------

    def sync_value(self, value: float) -> None:
        """Set the displayed value without emitting a command.

        Skipped while the user is typing: pulling the value out from under an
        edit in progress is infuriating and can send a number nobody chose.
        """
        if self.hasFocus():
            return
        if abs(self.value() - value) < 10 ** -(self.decimals() + 1):
            self._committed_value = value
            return
        self._quiet = True
        try:
            self.setValue(value)
        finally:
            self._quiet = False
        self._committed_value = value

    @property
    def committed_value(self) -> float:
        return self._committed_value

    def mark_committed(self, value: float) -> None:
        self._committed_value = value

    @property
    def is_edited(self) -> bool:
        """True when the box shows something the instrument has not been told."""
        return abs(self.value() - self._committed_value) > 10 ** -(self.decimals() + 1)

    # -- input ----------------------------------------------------------

    def wheelEvent(self, event):
        if not self.hasFocus():
            event.ignore()  # let the scroll area have it
            return
        if event.modifiers() & Qt.ControlModifier:
            self.stepBy(10 if event.angleDelta().y() > 0 else -10)
            self._commit()
            return
        super().wheelEvent(event)
        self._commit()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.sync_from_committed()
            self.clearFocus()
            return
        if event.key() in (Qt.Key_Up, Qt.Key_Down, Qt.Key_PageUp, Qt.Key_PageDown):
            multiplier = 1
            if event.modifiers() & Qt.ControlModifier:
                multiplier = 100
            elif event.key() in (Qt.Key_PageUp, Qt.Key_PageDown):
                multiplier = 10
            sign = 1 if event.key() in (Qt.Key_Up, Qt.Key_PageUp) else -1
            self.stepBy(sign * multiplier)
            self._commit()
            return
        super().keyPressEvent(event)
        if event.key() in (Qt.Key_Return, Qt.Key_Enter):
            return  # editingFinished already fired
        self.editing_started.emit()

    def sync_from_committed(self) -> None:
        self._quiet = True
        try:
            self.setValue(self._committed_value)
        finally:
            self._quiet = False

    def _on_editing_finished(self):
        if self.is_edited:
            self._commit()

    def _commit(self):
        if self._quiet:
            return
        value = self.value()
        self._committed_value = value
        self.committed.emit(value)


# ----------------------------------------------------------------------


class NudgePad(QWidget):
    """Four step buttons: rows carry the sign, columns carry the magnitude.

    ``[+0.10][+0.01]``
    ``[-0.10][-0.01]``

    The labels are the literal step values, so nothing has to be decoded from a
    chevron count. Auto-repeat makes a held button sweep, which the caller
    coalesces into one write per burst.
    """

    nudged = Signal(float)

    def __init__(self, steps: tuple[float, ...], metrics: Metrics,
                 decimals: int = 2, parent=None):
        super().__init__(parent)
        self._buttons: list[QToolButton] = []
        grid = QGridLayout(self)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(1)

        coarse, fine = (steps + (0.1, 0.01))[:2]
        layout = (
            (0, 0, +coarse), (0, 1, +fine),
            (1, 0, -coarse), (1, 1, -fine),
        )
        for row, column, delta in layout:
            button = QToolButton(self)
            button.setObjectName("nudge")
            # U+2212 MINUS SIGN, so + and - line up optically.
            sign = "+" if delta > 0 else "−"
            button.setText(f"{sign}{abs(delta):.{decimals}f}".rstrip("0").rstrip("."))
            button.setFixedSize(metrics.nudge_w, metrics.nudge_h)
            # Clicking must not steal focus from the setpoint field.
            button.setFocusPolicy(Qt.NoFocus)
            button.setAutoRepeat(True)
            button.setAutoRepeatDelay(400)
            button.setAutoRepeatInterval(120)
            button.setToolTip(f"step by {delta:+.{decimals}f}")
            button.clicked.connect(lambda _checked=False, d=delta: self.nudged.emit(d))
            grid.addWidget(button, row, column)
            self._buttons.append(button)

        self.setFixedSize(metrics.nudge_pad_w, metrics.nudge_pad_h)

    def set_steps(self, steps: tuple[float, ...], decimals: int = 2) -> None:
        coarse, fine = (steps + (0.1, 0.01))[:2]
        for button, delta in zip(self._buttons, (+coarse, +fine, -coarse, -fine)):
            sign = "+" if delta > 0 else "−"
            button.setText(f"{sign}{abs(delta):.{decimals}f}".rstrip("0").rstrip("."))
            button.setToolTip(f"step by {delta:+.{decimals}f}")
            try:
                button.clicked.disconnect()
            except RuntimeError:  # pragma: no cover - nothing connected
                pass
            button.clicked.connect(lambda _checked=False, d=delta: self.nudged.emit(d))

    def setEnabled(self, enabled: bool) -> None:  # noqa: N802 - Qt naming
        super().setEnabled(enabled)
        for button in self._buttons:
            button.setEnabled(enabled)


# ----------------------------------------------------------------------


class OutputToggle(QToolButton):
    """An output on/off button that is hard to operate by accident.

    Two guards, both bug-prevention rather than friction:

    * Clicks are ignored for a moment after the window is activated. On Windows,
      clicking an inactive window delivers the click to the widget under the
      cursor, so raising the app could otherwise toggle a laser.
    * Double-clicks are swallowed, since otherwise a double-click is on-then-off.
    """

    ACTIVATION_LOCKOUT_MS = 250

    toggled_by_user = Signal(bool)

    def __init__(self, label: str, *, is_laser: bool, metrics: Metrics, parent=None):
        super().__init__(parent)
        self.setObjectName("toggle")
        self._label = label
        self._is_laser = is_laser
        self._state: bool | None = None
        self._pending = False
        self.setCheckable(False)
        # Fixed, and the same for both rows, so the measured values above them
        # keep a shared right edge.
        self.setFixedSize(metrics.toggle_w, metrics.ctrl_h)
        self.setFocusPolicy(Qt.StrongFocus)
        self.clicked.connect(self._on_clicked)
        self._render()

    def set_state(self, on: bool | None, *, pending: bool = False) -> None:
        if (on, pending) == (self._state, self._pending):
            return
        self._state, self._pending = on, pending
        self._render()

    def _render(self):
        if self._pending:
            repolish(self, state="pending")
            self.setText(f"{self._label} …")
            return
        if self._state is None:
            repolish(self, state="unknown")
            self.setText(f"{self._label} ----")
            return
        if self._state:
            repolish(self, state="laser_on" if self._is_laser else "on")
            self.setText(f"{self._label} ON")
        else:
            repolish(self, state="off")
            self.setText(f"{self._label} OFF")
        self.setAccessibleDescription(
            f"{self._label} output is {'on' if self._state else 'off'}"
        )

    def _on_clicked(self):
        window = self.window()
        recent = getattr(window, "activated_recently", None)
        if callable(recent) and recent(self.ACTIVATION_LOCKOUT_MS):
            return
        self.toggled_by_user.emit(not bool(self._state))

    def mouseDoubleClickEvent(self, event):
        event.accept()  # never let a double-click mean on-then-off


# ----------------------------------------------------------------------


class RampButton(QToolButton):
    """Start/stop the reinjection ramp, with a painted trajectory icon.

    The icon is drawn rather than taken from a font: at 16 px a shape reads
    better than any unicode arrow, and it literally depicts what the ramp does --
    steep rise, long shallow fall. When running it becomes a stop square inside a
    progress arc.
    """

    def __init__(self, palette: Palette, size: int, parent=None):
        super().__init__(parent)
        self.setObjectName("icon")
        self._palette = palette
        self._running = False
        self._fraction = 0.0
        self.setFixedSize(size, size)
        self.setFocusPolicy(Qt.NoFocus)

    def set_running(self, running: bool, fraction: float = 0.0) -> None:
        if running == self._running and abs(fraction - self._fraction) < 0.01:
            return
        self._running, self._fraction = running, fraction
        self.update()

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(self.rect()).adjusted(3, 3, -3, -3)
        enabled = self.isEnabled()
        ink = QColor(self._palette.dim if not enabled else self._palette.text)

        if self._running:
            painter.setPen(QPen(QColor(self._palette.border), 1.6))
            painter.drawEllipse(rect)
            painter.setPen(QPen(QColor(self._palette.amber), 1.6))
            painter.drawArc(rect, 90 * 16, -int(360 * 16 * self._fraction))
            side = rect.width() * 0.42
            painter.setBrush(QColor(self._palette.amber))
            painter.setPen(Qt.NoPen)
            painter.drawRect(
                QRectF(rect.center().x() - side / 2, rect.center().y() - side / 2,
                       side, side)
            )
        else:
            painter.setPen(QPen(ink, 1.5, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            path = QPainterPath()
            path.moveTo(rect.left(), rect.bottom())
            path.lineTo(rect.left() + rect.width() * 0.22, rect.top())
            path.lineTo(rect.right(), rect.bottom() - rect.height() * 0.12)
            painter.drawPath(path)
        painter.end()


# ----------------------------------------------------------------------


class EditableLabel(QLineEdit):
    """The panel nickname: reads as a label, edits on demand.

    Read-only by default so a stray click cannot start an edit and it does not
    collect tab focus. Double-click or F2 to rename, Enter to commit, Esc to
    revert.
    """

    renamed = Signal(str)

    def __init__(self, text: str = "", parent=None):
        super().__init__(text, parent)
        self.setObjectName("nickname")
        self.setFrame(False)
        self.setReadOnly(True)
        self.setMaxLength(28)
        self.setCursorPosition(0)
        self.setFocusPolicy(Qt.ClickFocus)
        self._original = text
        self.editingFinished.connect(self._commit)

    def set_name(self, text: str) -> None:
        if self.isReadOnly() and self.text() != text:
            self.setText(text)
            self.setCursorPosition(0)
        self._original = text

    def begin_edit(self):
        if self.isReadOnly():
            self._original = self.text()
            self.setReadOnly(False)
            self.setFrame(True)
            self.setFocus(Qt.OtherFocusReason)
            self.selectAll()

    def mouseDoubleClickEvent(self, event):
        self.begin_edit()
        super().mouseDoubleClickEvent(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_F2:
            self.begin_edit()
            return
        if event.key() == Qt.Key_Escape and not self.isReadOnly():
            self.setText(self._original)
            self._finish()
            return
        super().keyPressEvent(event)

    def _commit(self):
        if self.isReadOnly():
            return
        name = self.text().strip()
        self._finish()
        if name != self._original:
            self._original = name
            self.renamed.emit(name)

    def _finish(self):
        self.setReadOnly(True)
        self.setFrame(False)
        self.setCursorPosition(0)
        self.clearFocus()


# ----------------------------------------------------------------------


class MeasuredLabel(QLabel):
    """The big monospace readout. Fixed width, so the decimal point never moves.

    A column of these at the same width forms a vertical decimal spine down the
    panel list, which is what makes "glance at the strip and read everything"
    work.
    """

    def __init__(self, metrics: Metrics, digits: str = "000.000", parent=None):
        super().__init__(parent)
        self.setObjectName("meas")
        font = QFont(mono_family())
        font.setPointSizeF(metrics.meas_pt)
        font.setBold(True)
        self.setFont(font)
        self.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        from PySide6.QtGui import QFontMetrics

        self.setFixedWidth(QFontMetrics(font).horizontalAdvance(digits) + 4)
        self.setText("--.---")


class ProgressRail(QWidget):
    """A 2 px bar on the panel's bottom edge showing ramp progress.

    On the border, so it costs no layout space at all, and visible from across
    the room.
    """

    def __init__(self, palette: Palette, parent=None):
        super().__init__(parent)
        self._palette = palette
        self._fraction = 0.0
        self.setFixedHeight(2)
        self.hide()

    def set_fraction(self, fraction: float) -> None:
        fraction = max(0.0, min(1.0, fraction))
        if abs(fraction - self._fraction) < 0.004:
            return
        self._fraction = fraction
        self.update()

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(self._palette.hatch))
        width = int(self.width() * self._fraction)
        if width:
            painter.fillRect(0, 0, width, self.height(), QColor(self._palette.amber))
        painter.end()


class HealthRail(QWidget):
    """A 3 px coloured strip beside a row, standing in for a group box border.

    One rail spanning both rows means a real combo; two independently coloured
    rails mean a virtual combo whose halves can fail separately.
    """

    def __init__(self, palette: Palette, width: int, parent=None):
        super().__init__(parent)
        self._palette = palette
        self._color = palette.dim
        self.setFixedWidth(width)

    def set_state(self, state: str) -> None:
        color = {
            StatusDot.OK: self._palette.green,
            StatusDot.STALE: self._palette.amber,
            StatusDot.OFFLINE: self._palette.dim,
            StatusDot.FAULT: self._palette.red,
        }.get(state, self._palette.dim)
        if color != self._color:
            self._color = color
            self.update()

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(self._color))
        painter.end()


def format_value(value: float | None, decimals: int, width: int = 0) -> str:
    """Format a reading, or dashes when it is not known.

    Unknown must be visibly unknown. Showing the last good number without saying
    so is how an instrument GUI lies to you.
    """
    if value is None or math.isnan(value):
        text = "-" * max(1, decimals + 3)
        if decimals:
            text = "-" * (width or 2) + "." + "-" * decimals
        return text
    return f"{value:.{decimals}f}"

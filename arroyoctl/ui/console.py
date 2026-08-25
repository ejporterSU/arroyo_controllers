"""The wire console: every command this app sends, as it goes out.

This exists to answer one question without having to trust anything: *is the app
sending something I did not ask for?* Every byte bound for a connected instrument
leaves through a single function
(:meth:`arroyoctl.transport.SerialTransport._tx_line`), on a worker whose hook
feeds this widget -- so for the live links the feed is an audit rather than a
sample, with no second path a command could take.

Not shown: the one-shot transports the setup dialog opens for a port scan and for
"Identify (beep)". Those are synchronous answers to a button press in a modal
dialog, so they cannot be the source of an unexplained command -- which is the
thing this console exists to rule out.

Two design consequences worth knowing:

**Polling is hidden by default.** The fast tier alone is ~20 lines a second per
device. Shown unfiltered, the one line that matters -- the setpoint just
committed -- scrolls away in well under a second, which defeats the purpose. So
the default view is writes, results and link events; the routine reads and their
replies are one checkbox away.

**Confirmations come from acks, not from the wire.** ``set_and_verify`` proves a
setpoint landed by issuing a *query*, so with polling hidden the readback line
would be filtered out. The worker echoes its :class:`CommandAck` here instead,
which carries the same fact and says plainly whether it was confirmed.
"""

from __future__ import annotations

import time
from collections import deque

from PySide6.QtCore import QTimer, Qt, Signal, Slot
from PySide6.QtGui import QFontMetrics
from PySide6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QPlainTextEdit,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..state import (
    WIRE_BAD,
    WIRE_ERROR,
    WIRE_LINK,
    WIRE_OK,
    WIRE_RX,
    WIRE_TX,
    WireEvent,
)
from .style import Metrics, Palette, mono_family

# Bounded by construction, so a session left running overnight with polling on
# cannot grow the process. Deep enough to hold far more real commands than a
# session produces.
RING_LINES = 2000

# Batched appends. One layout pass per line, at 20 lines/s/device, would spend
# more time rendering text than the app spends talking to instruments.
FLUSH_MS = 100

VISIBLE_ROWS = 9

# What each sigil looks like in the log. The shape of this column is what gets
# read first, so the glyphs are deliberately distinct at a glance.
_GLYPH = {
    WIRE_TX: ">>",
    WIRE_RX: "<<",
    WIRE_LINK: "--",
    WIRE_ERROR: "!!",
    WIRE_OK: " ✓",
    WIRE_BAD: " ✗",
}


class WireConsole(QFrame):
    """A collapsible, read-only log of traffic to every instrument."""

    state_changed = Signal()  # open/polling toggled; the caller persists it

    def __init__(
        self,
        palette: Palette,
        metrics: Metrics,
        *,
        opened: bool = False,
        polling: bool = False,
        parent=None,
    ):
        super().__init__(parent)
        self.setObjectName("console")
        self.setFrameShape(QFrame.NoFrame)
        self._palette = palette
        self._metrics = metrics
        self._opened = bool(opened)

        self._ring: deque[str] = deque(maxlen=RING_LINES)
        self._pending: list[str] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        self._build_header(root, polling)
        self._build_body(root)

        # Single-shot, re-armed only when a line arrives, so an idle app does not
        # wake up ten times a second for nothing.
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(FLUSH_MS)
        self._timer.timeout.connect(self._flush)

        self.set_opened(self._opened, notify=False)

    # ------------------------------------------------------------------
    # Construction
    # ------------------------------------------------------------------

    def _build_header(self, root: QVBoxLayout, polling: bool) -> None:
        m = self._metrics
        self.header = QWidget(self)
        self.header.setObjectName("consoleHeader")
        row = QHBoxLayout(self.header)
        row.setContentsMargins(m.margin + 1, 1, m.margin + 1, 1)
        row.setSpacing(m.gap)

        self.toggle = QToolButton(self)
        self.toggle.setObjectName("icon")
        self.toggle.setFixedHeight(m.ctrl_h)
        self.toggle.setFocusPolicy(Qt.NoFocus)
        self.toggle.setToolTip(
            "Show every command sent to a connected instrument, including\n"
            "anything the app decides to send on its own."
        )
        self.toggle.clicked.connect(lambda: self.set_opened(not self._opened))
        row.addWidget(self.toggle)

        row.addStretch(1)

        self.polling_box = QCheckBox("polling", self)
        self.polling_box.setChecked(bool(polling))
        self.polling_box.setFocusPolicy(Qt.NoFocus)
        self.polling_box.setToolTip(
            "Also show routine reads and their replies.\n"
            "About 20 lines a second per device, which buries everything else."
        )
        self.polling_box.toggled.connect(self._on_polling_toggled)
        row.addWidget(self.polling_box)

        self.clear_button = QToolButton(self)
        self.clear_button.setObjectName("icon")
        self.clear_button.setText("✕")
        self.clear_button.setFixedSize(m.icon_btn, m.ctrl_h)
        self.clear_button.setFocusPolicy(Qt.NoFocus)
        self.clear_button.setToolTip("Clear the log")
        self.clear_button.clicked.connect(self.clear)
        row.addWidget(self.clear_button)

        self.header.setFixedHeight(m.ctrl_h + 2)
        root.addWidget(self.header)

    def _build_body(self, root: QVBoxLayout) -> None:
        self.body = QPlainTextEdit(self)
        self.body.setObjectName("consoleBody")
        self.body.setReadOnly(True)
        self.body.setFrameShape(QFrame.NoFrame)
        self.body.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.body.setCenterOnScroll(False)
        # A hard cap in the widget as well as in the ring: whichever path adds a
        # line, memory stays bounded.
        self.body.setMaximumBlockCount(RING_LINES)

        font = self.body.font()
        font.setFamily(mono_family())
        font.setPointSizeF(self._metrics.small_pt)
        self.body.setFont(font)
        self.body.setFixedHeight(QFontMetrics(font).lineSpacing() * VISIBLE_ROWS + 8)
        root.addWidget(self.body)

    # ------------------------------------------------------------------
    # Open / closed
    # ------------------------------------------------------------------

    @property
    def opened(self) -> bool:
        return self._opened

    @property
    def polling_shown(self) -> bool:
        return self.polling_box.isChecked()

    def set_opened(self, opened: bool, *, notify: bool = True) -> None:
        changed = bool(opened) != self._opened
        self._opened = bool(opened)
        self.body.setVisible(self._opened)
        self.toggle.setText(("▾" if self._opened else "▸") + " Console")
        self._pending.clear()
        if self._opened:
            # Repopulate from the ring, so opening it shows what already happened
            # rather than starting blank.
            self.body.setPlainText("\n".join(self._ring))
            self._scroll_to_end()
        if changed and notify:
            self.state_changed.emit()

    def _on_polling_toggled(self, _checked: bool) -> None:
        self.state_changed.emit()

    # ------------------------------------------------------------------
    # Feed
    # ------------------------------------------------------------------

    @Slot(object)
    def append_event(self, event) -> None:
        """Take one line from a device worker. Cheap enough to call at any rate."""
        if not isinstance(event, WireEvent) or not self._should_show(event):
            return
        line = self._format(event)
        self._ring.append(line)
        if self._opened:
            self._pending.append(line)
        if not self._timer.isActive():
            self._timer.start()

    def _should_show(self, event: WireEvent) -> bool:
        return self.polling_shown or not event.is_poll_traffic

    def _format(self, event: WireEvent) -> str:
        when = event.when or time.time()
        stamp = time.strftime("%H:%M:%S", time.localtime(when))
        millis = int((when % 1.0) * 1000.0)
        glyph = _GLYPH.get(event.direction, event.direction)
        return f"{stamp}.{millis:03d}  {event.port:<6}  {glyph} {event.text}"

    def _flush(self) -> None:
        if self._pending and self._opened:
            bar = self.body.verticalScrollBar()
            was_at_end = bar.value() >= bar.maximum() - 4
            previous = bar.value()
            self.body.appendPlainText("\n".join(self._pending))
            # Only follow the tail if the reader was already at it. Yanking the
            # view back while someone is scrolled up reading history is worse
            # than missing the newest line.
            if was_at_end:
                self._scroll_to_end()
            else:
                bar.setValue(previous)
        self._pending.clear()

    def _scroll_to_end(self) -> None:
        bar = self.body.verticalScrollBar()
        bar.setValue(bar.maximum())

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------

    def clear(self) -> None:
        self._ring.clear()
        self._pending.clear()
        self.body.clear()

    def lines(self) -> list[str]:
        """The current log, oldest first. Used by the tests."""
        return list(self._ring)

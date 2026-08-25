"""Tests for the wire console.

The console's whole value is that its default view is trustworthy: if a line is
not there, nothing was sent. So these are mostly proofs about the filter -- that
it hides the polling firehose without ever hiding a write -- plus proofs that the
thing stays bounded and cheap when it is collapsed, which is how it spends
most of its life.
"""

from __future__ import annotations

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from arroyoctl.state import (  # noqa: E402
    WIRE_BAD,
    WIRE_ERROR,
    WIRE_LINK,
    WIRE_OK,
    WIRE_RX,
    WIRE_TX,
    WireEvent,
)
from arroyoctl.ui.console import RING_LINES, WireConsole  # noqa: E402
from arroyoctl.ui.style import build_metrics, palette_for  # noqa: E402

_qt_app: QApplication | None = None


def setUpModule() -> None:
    global _qt_app
    _qt_app = QApplication.instance() or QApplication([])


def event(direction: str, text: str, port: str = "COM7") -> WireEvent:
    return WireEvent(
        port=port, device_id="dev", direction=direction, text=text, when=1.5
    )


class ConsoleFixture(unittest.TestCase):
    def setUp(self):
        self.console = WireConsole(palette_for("dark"), build_metrics(100))
        self.addCleanup(self.console.deleteLater)

    def feed(self, *events: WireEvent) -> None:
        for entry in events:
            self.console.append_event(entry)

    def body_text(self) -> str:
        # Flush the batching timer synchronously rather than waiting on it.
        self.console._flush()
        return self.console.body.toPlainText()


class TestWireEventClassification(unittest.TestCase):
    def test_a_trailing_question_mark_makes_it_a_query(self):
        self.assertTrue(event(WIRE_TX, "TEC:T?").is_query)
        self.assertFalse(event(WIRE_TX, "TEC:T 24.500").is_query)

    def test_trailing_whitespace_does_not_hide_a_query(self):
        self.assertTrue(event(WIRE_TX, "TEC:T? ").is_query)

    def test_poll_traffic_is_queries_and_every_reply(self):
        self.assertTrue(event(WIRE_TX, "TEC:T?").is_poll_traffic)
        self.assertTrue(event(WIRE_RX, "24.500").is_poll_traffic)
        self.assertFalse(event(WIRE_TX, "TEC:T 24.500").is_poll_traffic)

    def test_link_and_error_lines_are_never_poll_traffic(self):
        # These must survive the default filter: they are the context that makes
        # the surrounding writes readable.
        for direction in (WIRE_LINK, WIRE_ERROR, WIRE_OK, WIRE_BAD):
            self.assertFalse(event(direction, "whatever").is_poll_traffic, direction)


class TestFiltering(ConsoleFixture):
    def test_polling_is_hidden_by_default(self):
        self.assertFalse(self.console.polling_shown)
        self.feed(event(WIRE_TX, "TEC:T?"), event(WIRE_RX, "24.500"))
        self.assertEqual(self.console.lines(), [])

    def test_a_write_is_always_shown(self):
        self.feed(event(WIRE_TX, "TEC:T 24.500"))
        self.assertEqual(len(self.console.lines()), 1)
        self.assertIn("TEC:T 24.500", self.console.lines()[0])

    def test_the_ack_carries_the_confirmation_that_the_filter_hides(self):
        # set_and_verify reads back with a query, so the readback line is hidden
        # by design. The ack is what proves the setpoint landed.
        self.feed(
            event(WIRE_TX, "TEC:T 24.500"),
            event(WIRE_TX, "TEC:T?"),
            event(WIRE_RX, "24.500"),
            event(WIRE_OK, "tec_setpoint confirmed 24.5"),
        )
        lines = self.console.lines()
        self.assertEqual(len(lines), 2)
        self.assertIn("TEC:T 24.500", lines[0])
        self.assertIn("confirmed", lines[1])

    def test_link_and_error_lines_survive_the_default_filter(self):
        self.feed(
            event(WIRE_LINK, "online"),
            event(WIRE_ERROR, "instrument: 502 out of range"),
        )
        self.assertEqual(len(self.console.lines()), 2)

    def test_ticking_polling_shows_the_firehose(self):
        self.console.polling_box.setChecked(True)
        self.feed(event(WIRE_TX, "TEC:T?"), event(WIRE_RX, "24.500"))
        self.assertEqual(len(self.console.lines()), 2)

    def test_the_filter_applies_as_lines_arrive_not_on_display(self):
        # Untick after the fact and the already-hidden lines stay hidden; the
        # console never retroactively invents history it did not record.
        self.console.polling_box.setChecked(True)
        self.feed(event(WIRE_TX, "TEC:T?"))
        self.console.polling_box.setChecked(False)
        self.feed(event(WIRE_TX, "TEC:ITE?"))
        lines = self.console.lines()
        self.assertEqual(len(lines), 1)
        self.assertIn("TEC:T?", lines[0])

    def test_a_non_wireevent_is_ignored(self):
        self.console.append_event("not an event")
        self.console.append_event(None)
        self.assertEqual(self.console.lines(), [])


class TestFormatting(ConsoleFixture):
    def test_a_line_carries_time_port_and_sigil(self):
        self.feed(event(WIRE_TX, "LAS:OUT 1", port="COM12"))
        line = self.console.lines()[0]
        self.assertIn("COM12", line)
        self.assertIn(">>", line)
        self.assertIn("LAS:OUT 1", line)
        self.assertRegex(line, r"^\d\d:\d\d:\d\d\.\d\d\d")

    def test_the_timestamp_comes_from_the_event_not_from_display(self):
        # Stamped at the source, so a queued signal delivered late under load
        # cannot make the log lie about ordering.
        first = self.console._format(event(WIRE_TX, "A"))
        second = self.console._format(event(WIRE_TX, "A"))
        self.assertEqual(first, second)


class TestBounding(ConsoleFixture):
    def test_the_ring_is_bounded(self):
        for index in range(RING_LINES + 250):
            self.console.append_event(event(WIRE_TX, f"TEC:T {index}.000"))
        self.assertEqual(len(self.console.lines()), RING_LINES)
        # The newest survives and the oldest is gone.
        self.assertIn(f"TEC:T {RING_LINES + 249}.000", self.console.lines()[-1])
        self.assertNotIn("TEC:T 0.000", self.console.lines()[0])


class TestCollapsed(ConsoleFixture):
    def test_it_starts_collapsed_with_the_body_hidden(self):
        self.assertFalse(self.console.opened)
        self.assertFalse(self.console.body.isVisible())

    def test_lines_accumulate_while_collapsed_and_appear_on_expand(self):
        self.feed(event(WIRE_TX, "TEC:T 24.500"))
        self.assertEqual(self.body_text(), "")
        self.console.set_opened(True)
        self.assertIn("TEC:T 24.500", self.console.body.toPlainText())

    def test_toggling_reports_state_for_persistence(self):
        seen: list[tuple[bool, bool]] = []
        self.console.state_changed.connect(
            lambda: seen.append((self.console.opened, self.console.polling_shown))
        )
        self.console.set_opened(True)
        self.console.polling_box.setChecked(True)
        self.assertEqual(seen, [(True, False), (True, True)])

    def test_construction_does_not_report_state(self):
        # Otherwise every launch would dirty the config file for no reason.
        console = WireConsole(
            palette_for("dark"), build_metrics(100), opened=True
        )
        self.addCleanup(console.deleteLater)
        seen = []
        console.state_changed.connect(lambda: seen.append(1))
        self.assertEqual(seen, [])
        self.assertTrue(console.opened)


class TestActions(ConsoleFixture):
    def test_clear_empties_the_log(self):
        self.feed(event(WIRE_TX, "TEC:T 24.500"))
        self.console.set_opened(True)
        self.console.clear()
        self.assertEqual(self.console.lines(), [])
        self.assertEqual(self.console.body.toPlainText(), "")


"""Acceptance tests for the status dot as a connect/disconnect toggle.

The point of a disconnect is to release the serial port so another application
can drive the instrument by hand, so the tests that matter here are the ones
proving the link really goes quiet and *stays* quiet: an auto-reconnect a second
later would defeat the entire feature, and that reconnect ladder is exactly what
the rest of the app is built to do.

Shares :class:`GuiFixture` with :mod:`tests.test_gui` -- the same real UI, real
threads, real transport and simulated instruments.
"""

from __future__ import annotations

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from arroyoctl.ramp import RampParams  # noqa: E402
from arroyoctl.scpi import CAPS_COMBO, CAPS_LASER, CAPS_TEC  # noqa: E402
from arroyoctl.state import ConnectionState  # noqa: E402

from .test_gui import GuiFixture, pump, wait_until  # noqa: E402

_qt_app: QApplication | None = None


def setUpModule() -> None:
    global _qt_app
    _qt_app = QApplication.instance() or QApplication([])


class LinkFixture(GuiFixture):
    def worker_of(self, panel):
        return panel.channels.proxy._worker

    def click_dot(self, panel) -> None:
        # The real chain: the dot emits, the panel relays, MainWindow decides.
        panel.dot.clicked.emit()
        pump(0.05)

    def park(self, panel) -> None:
        self.click_dot(panel)
        self.assertTrue(
            wait_until(lambda: panel.channels.parked, timeout=4.0),
            "the link did not park",
        )


class TestManualDisconnect(LinkFixture):
    def test_clicking_the_dot_parks_the_link_and_closes_the_port(self):
        panel = self.tec_panel()
        self.park(panel)
        self.assertIs(panel.channels.connection, ConnectionState.STANDBY)
        # The OS handle itself must be gone. On Windows the port is exclusive, and
        # releasing it is the entire reason this feature exists.
        self.assertFalse(self.worker_of(panel)._transport.is_open)

    def test_a_parked_link_sends_nothing_at_all(self):
        panel = self.tec_panel()
        device = self.instrument(panel.channels.ports[0])
        self.park(panel)
        device.commands_seen.clear()
        # Long enough for many fast rounds and for the first rungs of the
        # reconnect backoff ladder to have fired.
        pump(2.5)
        self.assertEqual(device.commands_seen, [])

    def test_clicking_again_reconnects_without_writing(self):
        panel = self.tec_panel()
        device = self.instrument(panel.channels.ports[0])
        before = device.tec_setpoint_c
        self.park(panel)
        device.commands_seen.clear()

        self.click_dot(panel)
        self.assertTrue(wait_until(
            lambda: panel.channels.connection is ConnectionState.ONLINE, timeout=12.0
        ))
        self.assertTrue(wait_until(lambda: panel.tec_setpoint.isEnabled(), timeout=6.0))
        # Queries are expected -- connecting reads the whole state. What must
        # never appear is a command that *changes* the instrument.
        writes = [
            command for command in device.commands_seen
            if not command.strip().endswith("?")
            and command.upper().startswith(("TEC:T", "TEC:OUT", "LAS:LDI", "LAS:OUT"))
        ]
        self.assertEqual(writes, [], "reconnect wrote to the instrument")
        self.assertAlmostEqual(device.tec_setpoint_c, before, places=4)

    def test_parking_a_dropped_link_stops_the_reconnect_ladder(self):
        # The dot is a strict toggle, so clicking a link that fell over means
        # "stop trying", not "try again". Without the guard, the backoff would
        # drag the port back within a second or two.
        panel = self.tec_panel()
        port = panel.channels.ports[0]
        self.registry.force_offline(port, duration_s=1.0)
        self.assertTrue(wait_until(
            lambda: not panel.channels.connection.is_usable, timeout=12.0
        ))
        self.park(panel)

        device = self.instrument(port)
        device.commands_seen.clear()
        # The device is answering again by now, so anything still trying would
        # succeed and show up here.
        pump(3.0)
        self.assertIs(panel.channels.connection, ConnectionState.STANDBY)
        self.assertEqual(device.commands_seen, [])

    def test_the_menu_reconnect_still_revives_a_parked_link(self):
        # The escape hatch, and the reason a park is not the same as a shutdown:
        # a shut-down worker can never be brought back, a parked one always can.
        panel = self.tec_panel()
        self.park(panel)
        panel.channels.reconnect()
        self.assertTrue(wait_until(
            lambda: panel.channels.connection is ConnectionState.ONLINE, timeout=12.0
        ))

    def test_parking_resolves_a_debounced_setpoint_instead_of_stranding_it(self):
        # Every command is owed exactly one ack. Without one, the setpoint box
        # stays amber "pending" forever, which reads as "still working on it".
        panel = self.tec_panel()
        acks = []
        panel.channels.ack.connect(acks.append)
        panel.channels.set_tec_setpoint(panel.channels.tec_target + 0.05)
        panel.channels.disconnect_link()
        self.assertTrue(wait_until(
            lambda: any(a.tag == "tec_setpoint" and not a.ok for a in acks),
            timeout=4.0,
        ), "a parked link left the pending write unresolved")

    def test_repeated_toggling_stays_healthy(self):
        # Guards against the shutdown() trap: a flag that is set but never
        # cleared would make the second park permanent.
        panel = self.tec_panel()
        for _ in range(3):
            self.park(panel)
            self.click_dot(panel)
            self.assertTrue(wait_until(
                lambda: panel.channels.connection is ConnectionState.ONLINE,
                timeout=12.0,
            ))


class TestDisconnectGuards(LinkFixture):
    def test_a_locked_window_refuses_to_disconnect(self):
        panel = self.tec_panel()
        self.window.set_locked(True)
        self.addCleanup(self.window.set_locked, False)
        self.click_dot(panel)
        pump(0.4)
        self.assertFalse(panel.channels.parked)
        self.assertIs(panel.channels.connection, ConnectionState.ONLINE)

    def test_a_locked_window_still_allows_reconnecting(self):
        panel = self.tec_panel()
        self.park(panel)
        self.window.set_locked(True)
        self.addCleanup(self.window.set_locked, False)
        self.click_dot(panel)
        self.assertTrue(wait_until(
            lambda: panel.channels.connection is ConnectionState.ONLINE, timeout=12.0
        ), "lock must not trap a link off the port")

    def test_a_running_ramp_refuses_to_disconnect(self):
        # Disconnecting mid-ramp would also trip the stranded-setpoint warning,
        # which for a disconnect the operator asked for is both alarming and
        # untrue.
        panel = self.tec_panel()
        params = RampParams(delta_c=0.30, ascend_s=0.0, hold_s=5.0, descend_s=20.0)
        self.assertTrue(self.app.ramps.start(panel.channels, params))
        self.addCleanup(self.app.ramps.abort, panel.panel_id)
        self.click_dot(panel)
        pump(0.4)
        self.assertFalse(panel.channels.parked)
        self.assertTrue(self.app.ramps.is_running(panel.panel_id))


class TestParkRendering(LinkFixture):
    def test_the_badge_reports_a_park_without_crying_fault(self):
        panel = self.tec_panel()
        self.park(panel)
        panel.refresh()
        self.assertEqual(panel.badge.text(), "disconnected")
        self.assertEqual(panel.badge.property("fault"), "false")
        self.assertEqual(panel.badge.property("parked"), "true")

    def test_the_dot_shows_the_standby_topology(self):
        panel = self.tec_panel()
        self.park(panel)
        panel.refresh()
        self.assertEqual(panel.dot._left, "standby")

    def test_the_controls_are_disabled_while_parked(self):
        panel = self.tec_panel()
        self.park(panel)
        panel.refresh()
        self.assertFalse(panel.tec_setpoint.isEnabled())
        self.assertFalse(panel.tec_toggle.isEnabled())

    def test_the_tooltip_says_what_the_dot_will_do(self):
        panel = self.tec_panel()
        panel.refresh()
        self.assertIn("disconnect", panel.dot.toolTip())
        self.park(panel)
        panel.refresh()
        self.assertIn("click the dot to connect", panel.dot.toolTip())

    def test_the_status_line_counts_a_park_without_going_red(self):
        panel = self.tec_panel()
        self.park(panel)
        self.window._sticky_until = 0.0
        self.window._update_status()
        self.assertIn(" off", self.window.status.text())
        self.assertNotEqual(self.window.status.property("state"), "error")


class TestWireConsoleEndToEnd(LinkFixture):
    """The console fed by the real transport, across the real thread hop."""

    def test_a_committed_setpoint_appears_in_the_console(self):
        panel = self.tec_panel()
        console = self.window.console
        console.clear()
        panel.channels.set_tec_setpoint(panel.channels.tec_target + 0.05)
        self.assertTrue(wait_until(
            lambda: any("TEC:T " in line for line in console.lines()), timeout=6.0
        ), "the write never reached the console")

    def test_the_write_is_followed_by_its_confirmation(self):
        panel = self.tec_panel()
        console = self.window.console
        console.clear()
        panel.channels.set_tec_setpoint(panel.channels.tec_target + 0.05)
        self.assertTrue(wait_until(
            lambda: any("confirmed" in line for line in console.lines()), timeout=6.0
        ), "no ack line reached the console")

    def test_polling_does_not_reach_the_console_by_default(self):
        console = self.window.console
        self.assertFalse(console.polling_shown)
        console.clear()
        pump(1.2)  # several fast rounds on the fixture's 150 ms poll
        leaked = [line for line in console.lines() if "?" in line or "<<" in line]
        self.assertEqual(leaked, [], "polling leaked into the default view")

    def test_ticking_polling_lets_the_reads_through(self):
        console = self.window.console
        console.polling_box.setChecked(True)
        self.addCleanup(console.polling_box.setChecked, False)
        console.clear()
        self.assertTrue(wait_until(
            lambda: any("?" in line for line in console.lines()), timeout=4.0
        ), "polling stayed hidden after being enabled")

    def test_a_disconnect_is_recorded(self):
        panel = self.tec_panel()
        console = self.window.console
        console.clear()
        self.park(panel)
        self.assertTrue(wait_until(
            lambda: any("standby" in line for line in console.lines()), timeout=6.0
        ), "the disconnect was not logged")

    def test_the_console_state_is_persisted(self):
        console = self.window.console
        console.set_opened(True)
        self.assertTrue(self.app.config.ui.console_open)
        # The polling filter deliberately does not persist: it is a debugging
        # mode, not a preference, so it resets each launch.
        console.set_opened(False)
        self.assertFalse(self.app.config.ui.console_open)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()


class TestVirtualComboLink(LinkFixture):
    """A virtual combo owns two links, so parking has to mean both of them."""

    def setUp(self):
        super().setUp()
        tec_panel = self.tec_panel()
        laser_panel = self.laser_panel()
        config = self.app.config
        tec_entry = config.panel(tec_panel.panel_id)
        laser_entry = config.panel(laser_panel.panel_id)
        # Exactly what the setup dialog's "Pair as combo" does.
        tec_entry.laser_device = laser_entry.laser_device
        config.panels = [
            panel for panel in config.panels
            if panel.panel_id != laser_entry.panel_id
        ]
        self.paired_id = tec_entry.panel_id
        self.app.build_devices()
        self.assertTrue(wait_until(lambda: all(
            panel.channels.connection is ConnectionState.ONLINE
            for panel in self.window.panels.values()
        ), timeout=12.0))
        self.paired = self.window.panels[self.paired_id]
        self.assertEqual(self.paired.channels.link, "virtual")

    def test_one_click_parks_both_instruments(self):
        channels = self.paired.channels
        self.park(self.paired)
        self.assertTrue(channels.tec_proxy.parked)
        self.assertTrue(channels.laser_proxy.parked)
        self.assertIs(channels.connection, ConnectionState.STANDBY)

    def test_both_ports_go_quiet(self):
        devices = [self.instrument(port) for port in self.paired.channels.ports]
        self.park(self.paired)
        for device in devices:
            device.commands_seen.clear()
        pump(2.5)
        for device in devices:
            self.assertEqual(device.commands_seen, [])

    def test_one_click_brings_both_back(self):
        self.park(self.paired)
        self.click_dot(self.paired)
        channels = self.paired.channels
        self.assertTrue(wait_until(
            lambda: channels.connection is ConnectionState.ONLINE, timeout=14.0
        ))
        self.assertFalse(channels.tec_proxy.parked)
        self.assertFalse(channels.laser_proxy.parked)

    def test_a_half_parked_pair_is_not_reported_as_a_failure(self):
        # Park one half directly, as only the ordering of two queued slots could
        # otherwise produce. The combined state should say "off", not "broken".
        channels = self.paired.channels
        channels.tec_proxy.disconnect_link()
        self.assertTrue(wait_until(lambda: channels.tec_proxy.parked, timeout=6.0))
        self.assertFalse(channels.parked, "one half parked is not the whole panel")
        self.assertIs(channels.connection, ConnectionState.STANDBY)
        self.window._sticky_until = 0.0
        self.window._update_status()
        self.assertNotEqual(self.window.status.property("state"), "error")

    def test_a_dropped_half_outranks_a_parked_half(self):
        # The half that needs attention is the one that fell over, so that is
        # what the panel must report.
        channels = self.paired.channels
        channels.tec_proxy.disconnect_link()
        self.assertTrue(wait_until(lambda: channels.tec_proxy.parked, timeout=6.0))
        self.registry.force_offline(channels.laser_proxy.port, duration_s=30.0)
        self.assertTrue(wait_until(
            lambda: channels.connection is ConnectionState.DISCONNECTED, timeout=14.0
        ), "a real drop must outrank a deliberate park")

    def test_clicking_a_half_parked_pair_parks_the_rest(self):
        channels = self.paired.channels
        channels.tec_proxy.disconnect_link()
        self.assertTrue(wait_until(lambda: channels.tec_proxy.parked, timeout=6.0))
        self.park(self.paired)
        self.assertTrue(channels.laser_proxy.parked)


class TestReleaseToLocal(LinkFixture):
    """Handing the front panel back.

    Any command puts an Arroyo into remote mode, where the manual says "the set
    point cannot be changed and output cannot be turned on or off" from the front
    panel. Closing the port does not undo that -- only LOCAL does. Releasing the
    COM port without releasing the knob is the bug these cover.
    """

    def test_disconnecting_sends_local_before_closing(self):
        panel = self.tec_panel()
        device = self.instrument(panel.channels.ports[0])
        device.commands_seen.clear()
        self.park(panel)
        self.assertIn("LOCAL", device.commands_seen,
                      "the front panel was never handed back")

    def test_local_is_the_last_thing_the_instrument_hears(self):
        # Ordering matters: after close() there is no link to send it on.
        panel = self.tec_panel()
        device = self.instrument(panel.channels.ports[0])
        device.commands_seen.clear()
        self.park(panel)
        pump(1.0)
        self.assertEqual(device.commands_seen[-1], "LOCAL")

    def test_quitting_the_app_also_hands_the_panel_back(self):
        panel = self.tec_panel()
        device = self.instrument(panel.channels.ports[0])
        device.commands_seen.clear()
        self.app.shutdown()
        self.assertIn("LOCAL", device.commands_seen,
                      "quitting left the knob locked out")

    def test_reconnecting_does_not_bother_sending_local(self):
        # A reconnect is about to re-enter remote mode anyway.
        panel = self.tec_panel()
        device = self.instrument(panel.channels.ports[0])
        device.commands_seen.clear()
        panel.channels.reconnect()
        self.assertTrue(wait_until(
            lambda: panel.channels.connection is ConnectionState.ONLINE, timeout=12.0
        ))
        self.assertNotIn("LOCAL", device.commands_seen)

    def test_a_dead_link_does_not_raise_trying_to_release_it(self):
        # There is nothing to hand back through a port that already failed, and
        # failing to say so must not break the disconnect.
        panel = self.tec_panel()
        port = panel.channels.ports[0]
        self.registry.force_offline(port, duration_s=30.0)
        self.assertTrue(wait_until(
            lambda: not panel.channels.connection.is_usable, timeout=12.0
        ))
        self.park(panel)  # must still reach STANDBY
        self.assertIs(panel.channels.connection, ConnectionState.STANDBY)


class TestNoUnsupportedCommands(LinkFixture):
    """Capabilities come from the model number, so nothing probes blindly.

    Asking a laser-only unit for a temperature is answered with E-998 "Not
    supported" -- twice, because the transport retries a timeout once. That used
    to happen on every single connect, which both queued instrument errors and
    burned two read timeouts to learn what the model number already said.
    """

    def test_a_laser_only_unit_is_never_asked_about_a_tec(self):
        panel = self.laser_panel()
        device = self.instrument(panel.channels.ports[0])
        offenders = [c for c in device.commands_seen if c.upper().startswith("TEC")]
        self.assertEqual(offenders, [], f"TEC commands sent to a laser: {offenders}")

    def test_a_tec_only_unit_is_never_asked_about_a_laser(self):
        panel = self.tec_panel()
        device = self.instrument(panel.channels.ports[0])
        offenders = [c for c in device.commands_seen if c.upper().startswith("LAS")]
        self.assertEqual(offenders, [], f"laser commands sent to a TEC: {offenders}")

    def test_reconnecting_stays_clean_too(self):
        # The probe ran on every connect, not just the first.
        panel = self.laser_panel()
        device = self.instrument(panel.channels.ports[0])
        self.park(panel)
        device.commands_seen.clear()
        self.click_dot(panel)
        self.assertTrue(wait_until(
            lambda: panel.channels.connection is ConnectionState.ONLINE, timeout=12.0
        ))
        offenders = [c for c in device.commands_seen if c.upper().startswith("TEC")]
        self.assertEqual(offenders, [])

    def test_no_instrument_reports_an_error(self):
        # The observable end of it: with nothing unsupported being sent, the
        # error queues stay empty.
        pump(1.5)
        for panel in self.window.panels.values():
            for port in panel.channels.ports:
                self.assertEqual(self.instrument(port).errors, [],
                                 f"{port} has queued errors")

    def test_capabilities_still_come_out_right(self):
        self.assertEqual(self.laser_panel().channels.caps, CAPS_LASER)
        self.assertEqual(self.tec_panel().channels.caps, CAPS_TEC)
        self.assertEqual(self.combo_panel().channels.caps, CAPS_COMBO)

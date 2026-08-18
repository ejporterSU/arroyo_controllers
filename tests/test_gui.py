"""End-to-end tests: the real UI, real threads, real transport, simulated devices.

These are the acceptance tests for the features that were actually asked for --
click-nudging by 0.01 degC, the reinjection ramp, one global laser off, and
virtual combos -- driven through the same code paths a user's clicks go through.

They run headless via the offscreen Qt platform, so ``python -m unittest`` needs
no display and no hardware.
"""

from __future__ import annotations

import os
import pathlib
import tempfile
import time
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from arroyoctl import scpi  # noqa: E402
from arroyoctl.__main__ import Backend, build_parser  # noqa: E402
from arroyoctl.config import AppConfig, config_from_scan  # noqa: E402
from arroyoctl.ramp import RampParams  # noqa: E402
from arroyoctl.scanner import scan_ports  # noqa: E402
from arroyoctl.sim import SimRegistry  # noqa: E402
from arroyoctl.state import ConnectionState  # noqa: E402
from arroyoctl.ui.app import Application  # noqa: E402

_qt_app: QApplication | None = None


def setUpModule() -> None:
    global _qt_app
    _qt_app = QApplication.instance() or QApplication([])


def pump(seconds: float) -> None:
    """Run the event loop for a while, so worker threads make progress."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        QApplication.processEvents()
        time.sleep(0.005)


def wait_until(predicate, timeout: float = 6.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


class GuiFixture(unittest.TestCase):
    """Builds the whole application against a simulated roster."""

    roster = "mixed3"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config_path = pathlib.Path(self.temp.name) / "config.json"

        self.registry = SimRegistry(self.roster)
        self.backend = Backend(
            self.registry.port_factory, self.registry.comports,
            self.registry, simulated=True,
        )
        args = build_parser().parse_args(["--simulate", "--sim-roster", self.roster])

        config = AppConfig(backend="sim", sim_roster=self.roster)
        # Poll fast so the tests do not have to wait a second for each round.
        config.polling.fast_ms = 150
        config.polling.slow_ms = 600
        config.ui.always_on_top = False
        results = scan_ports(self.backend.factory, self.backend.comports)
        config = config_from_scan(config, results)

        self.app = Application(args, config, self.config_path, self.backend, "")
        self.addCleanup(self.app.shutdown)
        self.app.build_devices()
        self.window = self.app.window
        self.window.show()
        self.window.reflow()
        self.assertTrue(
            wait_until(lambda: all(
                panel.channels.connection is ConnectionState.ONLINE
                for panel in self.window.panels.values()
            )),
            "devices did not all come online",
        )
        # And wait for the first confirmed setpoint readback, without which
        # nudging is deliberately refused.
        self.assertTrue(
            wait_until(lambda: all(
                panel.channels.tec_target is not None
                for panel in self.window.panels.values() if panel.channels.has_tec
            )),
            "no confirmed setpoint arrived",
        )

    # -- helpers --------------------------------------------------------

    def panel_by_port(self, port: str):
        for panel in self.window.panels.values():
            if port in panel.channels.ports:
                return panel
        raise AssertionError(f"no panel for {port}")

    def instrument(self, port: str):
        return self.registry.instruments[port]

    def combo_panel(self):
        for panel in self.window.panels.values():
            if panel.channels.has_tec and panel.channels.has_laser:
                return panel
        raise AssertionError("no combo panel")

    def tec_panel(self):
        for panel in self.window.panels.values():
            if panel.channels.has_tec and not panel.channels.has_laser:
                return panel
        raise AssertionError("no TEC-only panel")

    def laser_panel(self):
        for panel in self.window.panels.values():
            if panel.channels.has_laser and not panel.channels.has_tec:
                return panel
        raise AssertionError("no laser-only panel")


class TestPanelConstruction(GuiFixture):
    def test_one_panel_per_device_with_the_right_rows(self):
        self.assertEqual(len(self.window.panels), 3)
        combo = self.combo_panel()
        self.assertTrue(combo.tec_row.isVisible())
        self.assertTrue(combo.laser_row.isVisible())
        self.assertEqual(combo.channels.link, "combo")

        tec = self.tec_panel()
        self.assertTrue(tec.tec_row.isVisible())
        self.assertFalse(tec.laser_row.isVisible())

        laser = self.laser_panel()
        self.assertFalse(laser.tec_row.isVisible())
        self.assertTrue(laser.laser_row.isVisible())

    def test_all_panels_are_the_same_width(self):
        widths = {panel.width() for panel in self.window.panels.values()}
        self.assertEqual(len(widths), 1, "a ragged column breaks the decimal spine")

    def test_measured_values_reach_the_labels(self):
        combo = self.combo_panel()
        self.assertRegex(combo.tec_meas.text(), r"^\d+\.\d{3}$")
        self.assertRegex(combo.laser_meas.text(), r"^\d+\.\d{2}$")

    def test_status_shows_everything_online(self):
        self.window._update_status()
        self.assertEqual(self.window.status.text(), "3/3")


class TestLayoutIntegrity(GuiFixture):
    """Guards against silently clipped or misaligned controls.

    A clipped nudge button still exists and still works, so nothing fails --
    it is just unusable, and only a screenshot reveals it. These assertions make
    the geometry a testable property.
    """

    roster = "mixed8"

    def visible_rows(self):
        for panel in self.window.panels.values():
            for name in ("tec_row", "laser_row"):
                row = getattr(panel, name, None)
                if row is not None and row.isVisible():
                    yield panel, name, row

    def test_no_row_clips_its_contents(self):
        offenders = []
        for panel, name, row in self.visible_rows():
            layout = row.layout()
            if layout is None:
                continue
            for index in range(layout.count()):
                widget = layout.itemAt(index).widget()
                if widget is None:
                    continue
                box = widget.geometry()
                if box.right() > row.width() or box.bottom() > row.height():
                    offenders.append(
                        f"{panel.panel_id}.{name}: {type(widget).__name__} "
                        f"{box.right()}x{box.bottom()} in {row.width()}x{row.height()}"
                    )
        self.assertEqual(offenders, [], "clipped controls:\n  " + "\n  ".join(offenders))

    def test_nudge_pads_are_fully_visible(self):
        for panel in self.window.panels.values():
            for name in ("tec_nudge", "laser_nudge"):
                pad = getattr(panel, name, None)
                if pad is None or not pad.isVisible():
                    continue
                self.assertGreaterEqual(
                    pad.parent().height(), pad.height(),
                    f"{panel.panel_id}.{name} does not fit its row",
                )

    def test_both_measured_values_share_a_right_edge(self):
        # The decimal spine: a column of readings all ending at the same x is
        # what makes the strip scannable at a glance.
        for panel in self.window.panels.values():
            if not (panel.channels.has_tec and panel.channels.has_laser):
                continue
            tec_right = panel.tec_meas.mapTo(panel, panel.tec_meas.rect().topRight()).x()
            las_right = panel.laser_meas.mapTo(
                panel, panel.laser_meas.rect().topRight()
            ).x()
            self.assertEqual(
                tec_right, las_right,
                f"{panel.panel_id}: decimal columns differ by "
                f"{abs(tec_right - las_right)} px",
            )

    def test_measured_values_align_across_panels_in_a_column(self):
        rights = set()
        for panel in self.window.panels.values():
            if panel.channels.has_tec:
                label = panel.tec_meas
                rights.add(label.mapTo(panel, label.rect().topRight()).x())
        self.assertEqual(len(rights), 1, f"ragged decimal column: {sorted(rights)}")

    def test_the_window_is_no_wider_than_its_panels_need(self):
        # Absolute pixel counts depend on the font and DPI, which legitimately
        # vary (and the headless platform has no Segoe UI at all). The property
        # that actually matters is that no horizontal space is wasted: the window
        # is the panels plus chrome, and nothing more.
        self.window.reflow()
        QApplication.processEvents()
        metrics = self.app.metrics
        columns = len(self.window._column_layouts)
        self.assertGreaterEqual(columns, 1)
        needed = columns * metrics.panel_w + (columns - 1) * metrics.gap
        slack = self.window.width() - needed
        self.assertGreaterEqual(slack, 0, "panels do not fit the window")
        self.assertLess(slack, 40, f"{slack} px of wasted width")

    def test_a_panel_is_narrow_relative_to_its_own_type_size(self):
        # Font-relative compactness bound, so it means the same thing at any DPI
        # or UI scale. A conventional Qt panel with group boxes runs far wider.
        from PySide6.QtGui import QFont, QFontMetrics

        from arroyoctl.ui.style import ui_family

        font = QFont(ui_family())
        font.setPointSizeF(self.app.metrics.base_pt)
        digit = QFontMetrics(font).horizontalAdvance("0")
        self.assertLessEqual(
            self.app.metrics.panel_w / digit, 62.0,
            f"panel is {self.app.metrics.panel_w / digit:.0f} digit-widths wide",
        )

    def test_panels_in_a_column_do_not_overlap(self):
        for column in self.window._column_layouts:
            previous_bottom = -1
            for index in range(column.count()):
                widget = column.itemAt(index).widget()
                if widget is None:
                    continue
                top = widget.geometry().top()
                self.assertGreater(top, previous_bottom, "panels overlap")
                previous_bottom = widget.geometry().bottom()


class TestNudge(GuiFixture):
    def test_a_single_fine_nudge_moves_the_setpoint_by_exactly_one_step(self):
        panel = self.combo_panel()
        device = self.instrument(panel.channels.ports[0])
        before = device.tec_setpoint_c

        panel._on_tec_nudged(0.01)
        self.assertTrue(wait_until(
            lambda: abs(device.tec_setpoint_c - (before + 0.01)) < 1e-6
        ), f"expected {before + 0.01}, got {device.tec_setpoint_c}")

    def test_a_coarse_nudge_moves_by_a_tenth(self):
        panel = self.combo_panel()
        device = self.instrument(panel.channels.ports[0])
        before = device.tec_setpoint_c

        panel._on_tec_nudged(0.1)
        self.assertTrue(wait_until(
            lambda: abs(device.tec_setpoint_c - (before + 0.1)) < 1e-6
        ))

    def test_ten_rapid_nudges_all_land(self):
        # The point of the host-side accumulator. Reading the setpoint back
        # before each step would repeatedly add to the same stale value, because
        # the setpoint readback is on the slow tier -- so clicks would be lost.
        panel = self.combo_panel()
        device = self.instrument(panel.channels.ports[0])
        before = device.tec_setpoint_c

        for _ in range(10):
            panel._on_tec_nudged(0.01)
        self.assertTrue(wait_until(
            lambda: abs(device.tec_setpoint_c - (before + 0.10)) < 1e-6
        ), f"expected {before + 0.10:.3f}, got {device.tec_setpoint_c:.3f}")

    def test_a_burst_of_nudges_is_coalesced_into_few_writes(self):
        panel = self.combo_panel()
        port = panel.channels.ports[0]
        device = self.instrument(port)
        before = device.tec_setpoint_c
        device.commands_seen.clear()

        for _ in range(20):
            panel._on_tec_nudged(0.01)
        self.assertTrue(wait_until(
            lambda: abs(device.tec_setpoint_c - (before + 0.20)) < 1e-6
        ))
        writes = [c for c in device.commands_seen if c.upper().startswith("TEC:T ")]
        self.assertLess(len(writes), 20,
                        "20 clicks should not become 20 serial writes")
        self.assertGreaterEqual(len(writes), 1)

    def test_nudging_down_works_too(self):
        panel = self.combo_panel()
        device = self.instrument(panel.channels.ports[0])
        before = device.tec_setpoint_c
        panel._on_tec_nudged(-0.1)
        self.assertTrue(wait_until(
            lambda: abs(device.tec_setpoint_c - (before - 0.1)) < 1e-6
        ))

    def test_the_simulated_temperature_follows_the_new_setpoint(self):
        panel = self.tec_panel()
        device = self.instrument(panel.channels.ports[0])
        start_temp = device.tec_temp_c
        for _ in range(5):
            panel._on_tec_nudged(0.1)  # +0.5 degC
        self.assertTrue(wait_until(lambda: device.tec_temp_c > start_temp + 0.05,
                                   timeout=8.0),
                        "the thermal model should start moving toward the setpoint")

    def test_laser_current_nudge(self):
        panel = self.laser_panel()
        device = self.instrument(panel.channels.ports[0])
        before = device.las_setpoint_ma
        panel._on_laser_nudged(1.0)
        self.assertTrue(wait_until(
            lambda: abs(device.las_setpoint_ma - (before + 1.0)) < 1e-6
        ))

    def test_nudge_stops_at_the_high_limit_instead_of_hammering_it(self):
        panel = self.tec_panel()
        channels = panel.channels
        device = self.instrument(channels.ports[0])
        _low, high = channels.effective_temp_range()
        self.assertIsNotNone(high)

        # tec_target updates optimistically, so wait for the instrument itself.
        channels.set_tec_setpoint(high)
        self.assertTrue(wait_until(
            lambda: abs(device.tec_setpoint_c - high) < 0.01
        ), f"setpoint never reached the limit: {device.tec_setpoint_c}")
        at_limit = device.tec_setpoint_c
        panel._on_tec_nudged(0.1)
        pump(0.4)
        self.assertAlmostEqual(device.tec_setpoint_c, at_limit, places=3,
                               msg="a nudge at the limit must not push past it")

    def test_a_request_beyond_the_soft_limit_is_clamped_and_reported(self):
        panel = self.tec_panel()
        channels = panel.channels
        channels.soft_max_c = (channels.tec_target or 24.0) + 0.05
        clamped = []
        channels.clamped.connect(lambda ch, value: clamped.append((ch, value)))

        channels.set_tec_setpoint((channels.tec_target or 24.0) + 5.0)
        pump(0.3)
        self.assertTrue(clamped, "clamping must be announced, never silent")
        self.assertEqual(clamped[0][0], "tec")
        self.assertAlmostEqual(clamped[0][1], channels.soft_max_c, places=3)


class TestOutputs(GuiFixture):
    def test_toggling_a_laser_output_reaches_the_instrument(self):
        panel = self.laser_panel()
        device = self.instrument(panel.channels.ports[0])
        self.assertTrue(device.las_output)

        panel.channels.set_laser_output(False)
        self.assertTrue(wait_until(lambda: device.las_output is False))
        panel.channels.set_laser_output(True)
        self.assertTrue(wait_until(lambda: device.las_output is True))

    def test_toggling_a_tec_output_reaches_the_instrument(self):
        panel = self.tec_panel()
        device = self.instrument(panel.channels.ports[0])
        panel.channels.set_tec_output(False)
        self.assertTrue(wait_until(lambda: device.tec_output is False))

    def test_the_toggle_reflects_a_front_panel_change(self):
        # Output state is on the fast poll tier precisely so this is noticed.
        panel = self.laser_panel()
        device = self.instrument(panel.channels.ports[0])
        device.las_output = False
        self.assertTrue(wait_until(
            lambda: panel.channels.laser is not None
            and panel.channels.laser.output_on is False
        ))

    def test_output_clicks_are_ignored_just_after_the_window_is_activated(self):
        # On Windows a click on an inactive window goes straight to the widget
        # underneath, so raising the app must not be able to toggle a laser.
        panel = self.laser_panel()
        device = self.instrument(panel.channels.ports[0])
        self.window._last_activated = time.monotonic()
        panel.laser_toggle._on_clicked()
        pump(0.4)
        self.assertTrue(device.las_output, "a click right after activation must not act")


class TestGlobalLaserOff(GuiFixture):
    roster = "mixed8"

    def test_all_lasers_off_clears_every_laser_and_leaves_tecs_alone(self):
        lasers = [
            device for device in self.registry.instruments.values()
            if device.caps.laser
        ]
        tecs = [
            device for device in self.registry.instruments.values()
            if device.caps.tec
        ]
        for device in lasers:
            device.las_output = True
        for device in tecs:
            device.tec_output = True
        pump(0.4)

        self.window.all_lasers_off()
        self.assertTrue(wait_until(
            lambda: all(not device.las_output for device in lasers)
        ), "some laser outputs survived ALL LASERS OFF")

        # The requirement is explicit: laser current outputs only.
        self.assertTrue(all(device.tec_output for device in tecs),
                        "ALL LASERS OFF must never touch a TEC output")

    def test_it_reports_success_honestly(self):
        self.window.all_lasers_off()
        self.assertTrue(wait_until(
            lambda: "off" in self.window.status.text()
            and "FAILED" not in self.window.status.text(),
            timeout=8.0,
        ))

    def test_partial_failure_is_reported_rather_than_hidden(self):
        # Reporting success while a laser is still on would be the worst bug
        # this application could have.
        laser_panels = [
            panel for panel in self.window.panels.values() if panel.channels.has_laser
        ]
        victim = laser_panels[0]
        port = victim.channels.ports[-1]
        for panel in laser_panels:
            for device_port in panel.channels.ports:
                device = self.instrument(device_port)
                if device.caps.laser:
                    device.las_output = True
        pump(0.4)

        # Make one device stop responding, so its laser stays on.
        self.registry.force_offline(port, duration_s=30.0)
        self.window.all_lasers_off()
        self.assertTrue(wait_until(
            lambda: "FAILED" in self.window.status.text(), timeout=8.0
        ), f"expected a failure report, got {self.window.status.text()!r}")

    def test_undo_restores_the_lasers_that_were_on(self):
        laser_panels = [
            panel for panel in self.window.panels.values() if panel.channels.has_laser
        ]
        for panel in laser_panels:
            panel.channels.set_laser_output(True)
        self.assertTrue(wait_until(lambda: all(
            panel.channels.laser is not None and panel.channels.laser.output_on
            for panel in laser_panels
        ), timeout=8.0))

        self.window.all_lasers_off()
        self.assertTrue(wait_until(lambda: self.window.undo_button.isVisible(),
                                   timeout=8.0))
        self.window._undo_group()
        self.assertTrue(wait_until(lambda: all(
            panel.channels.laser is not None and panel.channels.laser.output_on
            for panel in laser_panels
        ), timeout=8.0), "undo should put back exactly the lasers that were on")


class TestLockUi(GuiFixture):
    def test_locking_disables_every_control_but_keeps_values_readable(self):
        panel = self.combo_panel()
        self.window.set_locked(True)
        pump(0.3)
        self.assertFalse(panel.tec_setpoint.isEnabled())
        self.assertFalse(panel.tec_nudge.isEnabled())
        self.assertFalse(panel.tec_toggle.isEnabled())
        self.assertFalse(panel.laser_toggle.isEnabled())
        # Still readable: this is a display, not a blank.
        self.assertRegex(panel.tec_meas.text(), r"^\d+\.\d{3}$")

    def test_a_locked_nudge_does_nothing(self):
        panel = self.combo_panel()
        device = self.instrument(panel.channels.ports[0])
        self.window.set_locked(True)
        before = device.tec_setpoint_c
        panel._on_tec_nudged(0.1)
        pump(0.4)
        self.assertAlmostEqual(device.tec_setpoint_c, before, places=4)

    def test_unlocking_restores_control(self):
        panel = self.combo_panel()
        self.window.set_locked(True)
        self.window.set_locked(False)
        pump(0.3)
        self.assertTrue(panel.tec_setpoint.isEnabled())
        self.assertTrue(panel.tec_nudge.isEnabled())


class TestRampEndToEnd(GuiFixture):
    def test_a_ramp_jumps_up_then_returns_to_base(self):
        panel = self.tec_panel()
        channels = panel.channels
        device = self.instrument(channels.ports[0])
        base = channels.tec_target
        self.assertIsNotNone(base)

        params = RampParams(delta_c=0.30, ascend_s=0.0, hold_s=0.3,
                            descend_s=2.0, min_write_interval_s=0.05)
        self.assertTrue(self.app.ramps.start(channels, params))

        # The jump goes out first.
        self.assertTrue(wait_until(
            lambda: abs(device.tec_setpoint_c - (base + 0.30)) < 0.02, timeout=4.0
        ), f"expected the peak {base + 0.30:.3f}, saw {device.tec_setpoint_c:.3f}")

        # Then it walks back down and lands exactly on the base setpoint.
        self.assertTrue(wait_until(
            lambda: not self.app.ramps.is_running(channels.panel_id), timeout=10.0
        ), "the ramp never finished")
        self.assertTrue(wait_until(
            lambda: abs(device.tec_setpoint_c - base) < 1e-6, timeout=4.0
        ), f"base {base:.3f} not restored, instrument holds "
           f"{device.tec_setpoint_c:.3f}")

    def test_the_panel_shows_the_live_ramping_value_during_the_ramp(self):
        panel = self.tec_panel()
        channels = panel.channels
        base = channels.tec_target
        params = RampParams(delta_c=0.30, ascend_s=0.0, hold_s=2.0, descend_s=3.0)
        self.app.ramps.start(channels, params)

        self.assertTrue(wait_until(
            lambda: panel.tec_setpoint.value() > base + 0.2, timeout=4.0
        ), "the setpoint field must show what the instrument is commanded to")
        # And it must be read-only, with the base shown as the goal.
        self.assertTrue(panel.tec_setpoint.isReadOnly())
        self.assertIn("RAMP", panel.badge.text())
        self.assertIn(f"{base:.2f}", panel.tec_delta.text())

        self.app.ramps.abort(channels.panel_id)
        pump(0.3)
        self.assertFalse(panel.tec_setpoint.isReadOnly())

    def test_aborting_mid_descent_restores_the_base_immediately(self):
        panel = self.tec_panel()
        channels = panel.channels
        device = self.instrument(channels.ports[0])
        base = channels.tec_target

        params = RampParams(delta_c=0.30, ascend_s=0.0, hold_s=0.2, descend_s=20.0)
        self.app.ramps.start(channels, params)
        self.assertTrue(wait_until(
            lambda: device.tec_setpoint_c > base + 0.2, timeout=4.0
        ))
        pump(1.0)  # let it get partway down

        self.app.ramps.abort(channels.panel_id)
        self.assertTrue(wait_until(
            lambda: abs(device.tec_setpoint_c - base) < 1e-6, timeout=4.0
        ), "abort must jump straight back to the lock point")
        self.assertFalse(self.app.ramps.is_running(channels.panel_id))

    def test_typing_in_the_setpoint_field_cancels_the_ramp(self):
        panel = self.tec_panel()
        channels = panel.channels
        params = RampParams(delta_c=0.30, ascend_s=0.0, hold_s=5.0, descend_s=20.0)
        self.app.ramps.start(channels, params)
        pump(0.3)
        self.assertTrue(self.app.ramps.is_running(channels.panel_id))

        panel._on_tec_edit_started()  # what typing in the box triggers
        pump(0.3)
        self.assertFalse(self.app.ramps.is_running(channels.panel_id))

    def test_a_ramp_is_refused_when_the_peak_would_exceed_the_limit(self):
        panel = self.tec_panel()
        channels = panel.channels
        refusals = []
        self.app.ramps.refused.connect(lambda pid, why: refusals.append(why))

        _low, high = channels.effective_temp_range()
        huge = RampParams(delta_c=(high - channels.tec_target) + 5.0)
        self.assertFalse(self.app.ramps.start(channels, huge))
        self.assertTrue(refusals)
        self.assertIn("exceeds the limit", refusals[0])

    def test_a_ramp_is_recorded_in_the_config_while_it_runs(self):
        # The only cover for a hard crash: the record says which setpoint moved
        # and what it was before.
        panel = self.tec_panel()
        channels = panel.channels
        base = channels.tec_target
        params = RampParams(delta_c=0.20, ascend_s=0.0, hold_s=5.0, descend_s=10.0)
        self.app.ramps.start(channels, params)
        pump(0.2)

        self.assertTrue(self.config_path.is_file())
        import json

        data = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.assertEqual(len(data["active_ramps"]), 1)
        self.assertAlmostEqual(data["active_ramps"][0]["base_setpoint_c"], base,
                               places=3)

        self.app.ramps.abort(channels.panel_id)
        pump(0.3)
        data = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.assertEqual(data["active_ramps"], [],
                         "a finished ramp must not look interrupted next launch")

    def test_a_ramp_refuses_to_start_on_a_panel_with_no_tec(self):
        panel = self.laser_panel()
        refusals = []
        self.app.ramps.refused.connect(lambda pid, why: refusals.append(why))
        self.assertFalse(self.app.ramps.start(panel.channels, RampParams()))
        self.assertTrue(refusals)

    def test_shutdown_restores_a_running_ramp(self):
        panel = self.tec_panel()
        channels = panel.channels
        device = self.instrument(channels.ports[0])
        base = channels.tec_target

        params = RampParams(delta_c=0.30, ascend_s=0.0, hold_s=10.0, descend_s=30.0)
        self.app.ramps.start(channels, params)
        self.assertTrue(wait_until(
            lambda: device.tec_setpoint_c > base + 0.2, timeout=4.0
        ))

        # Closing the app leaves outputs alone, but a value we moved we put back.
        self.app.shutdown()
        self.assertAlmostEqual(device.tec_setpoint_c, base, places=3,
                               msg="shutdown must restore the ramp's base setpoint")

    def test_shutdown_waits_for_the_restore_not_just_any_ack(self):
        # A ramp writes a new setpoint several times a second, so an ack that
        # merely says "a temperature write finished" may belong to the last ramp
        # step. Accepting one would let shutdown return with the laser still
        # parked at the top of the ramp.
        panel = self.tec_panel()
        channels = panel.channels
        device = self.instrument(channels.ports[0])
        base = channels.tec_target

        # Descend quickly so writes are in flight continuously at shutdown.
        params = RampParams(delta_c=0.30, ascend_s=0.0, hold_s=0.0,
                            descend_s=4.0, min_write_interval_s=0.05)
        self.app.ramps.start(channels, params)
        self.assertTrue(wait_until(
            lambda: device.tec_setpoint_c > base + 0.05, timeout=4.0
        ))
        pump(0.5)  # mid-descent, acks arriving steadily

        self.app.shutdown()
        self.assertAlmostEqual(device.tec_setpoint_c, base, places=3)

    def test_abort_all_reports_the_base_setpoint_it_restored(self):
        panel = self.tec_panel()
        channels = panel.channels
        base = channels.tec_target
        self.app.ramps.start(channels, RampParams(delta_c=0.20, hold_s=5.0))
        restored = self.app.ramps.abort_all()
        self.assertEqual(list(restored), [channels.panel_id])
        self.assertAlmostEqual(restored[channels.panel_id], base, places=6)


class TestVirtualCombo(GuiFixture):
    """A TEC unit and a current unit presented as one panel."""

    def setUp(self):
        super().setUp()
        tec_panel = self.tec_panel()
        laser_panel = self.laser_panel()
        config = self.app.config
        tec_entry = config.panel(tec_panel.panel_id)
        laser_entry = config.panel(laser_panel.panel_id)

        # Exactly what the setup dialog's "Pair as combo" does.
        tec_entry.laser_device = laser_entry.laser_device
        tec_entry.nickname = "MOT slave"
        config.panels = [
            panel for panel in config.panels
            if panel.panel_id != laser_entry.panel_id
        ]
        self.paired_id = tec_entry.panel_id
        self.app.build_devices()
        self.assertTrue(wait_until(lambda: all(
            panel.channels.connection is ConnectionState.ONLINE
            for panel in self.window.panels.values()
        )))

    def test_the_pair_renders_as_a_single_panel_with_both_rows(self):
        self.assertEqual(len(self.window.panels), 2)
        panel = self.window.panels[self.paired_id]
        self.assertEqual(panel.channels.link, "virtual")
        self.assertTrue(panel.channels.has_tec)
        self.assertTrue(panel.channels.has_laser)
        self.assertTrue(panel.tec_row.isVisible())
        self.assertTrue(panel.laser_row.isVisible())

    def test_it_is_the_same_size_as_a_real_combo(self):
        virtual = self.window.panels[self.paired_id]
        real = self.combo_panel()
        self.assertEqual(virtual.width(), real.width())
        self.assertEqual(virtual.height(), real.height())

    def test_it_still_names_both_instruments(self):
        # The panel behaves as one object, but must never hide that a failure
        # belongs to one of two boxes.
        panel = self.window.panels[self.paired_id]
        self.assertEqual(len(panel.channels.ports), 2)
        self.assertEqual(len(panel.channels.idns), 2)
        self.assertIn("⇔", panel.badge.text())
        tooltip = panel._tooltip()
        self.assertIn("TEC", tooltip)
        self.assertIn("LD", tooltip)

    def test_temperature_goes_to_the_tec_unit_and_current_to_the_other(self):
        panel = self.window.panels[self.paired_id]
        tec_port, laser_port = panel.channels.ports
        tec_device = self.instrument(tec_port)
        laser_device = self.instrument(laser_port)
        base_temp = tec_device.tec_setpoint_c
        base_current = laser_device.las_setpoint_ma

        panel._on_tec_nudged(0.1)
        self.assertTrue(wait_until(
            lambda: abs(tec_device.tec_setpoint_c - (base_temp + 0.1)) < 1e-6
        ))
        panel._on_laser_nudged(1.0)
        self.assertTrue(wait_until(
            lambda: abs(laser_device.las_setpoint_ma - (base_current + 1.0)) < 1e-6
        ))

    def test_one_dead_link_shows_a_split_dot_not_a_dead_panel(self):
        panel = self.window.panels[self.paired_id]
        _tec_port, laser_port = panel.channels.ports
        self.registry.force_offline(laser_port, duration_s=30.0)

        self.assertTrue(wait_until(
            lambda: not panel.channels.laser_connection.is_usable, timeout=12.0
        ), "the laser half should have gone offline")
        # The temperature half keeps working.
        self.assertTrue(panel.channels.tec_connection.is_usable)
        self.assertNotEqual(panel.channels.tec_connection,
                            panel.channels.laser_connection)

    def test_a_ramp_on_a_virtual_combo_drives_the_tec_member(self):
        panel = self.window.panels[self.paired_id]
        tec_port = panel.channels.ports[0]
        device = self.instrument(tec_port)
        base = panel.channels.tec_target
        params = RampParams(delta_c=0.20, ascend_s=0.0, hold_s=0.2,
                            descend_s=1.5, min_write_interval_s=0.05)
        self.assertTrue(self.app.ramps.start(panel.channels, params))
        self.assertTrue(wait_until(
            lambda: device.tec_setpoint_c > base + 0.15, timeout=4.0
        ))
        self.assertTrue(wait_until(
            lambda: abs(device.tec_setpoint_c - base) < 1e-6, timeout=10.0
        ))


class TestFailureRendering(GuiFixture):
    def test_a_dead_link_dashes_out_the_reading_and_disables_controls(self):
        panel = self.tec_panel()
        port = panel.channels.ports[0]
        self.registry.force_offline(port, duration_s=30.0)

        self.assertTrue(wait_until(
            lambda: "-" in panel.tec_meas.text(), timeout=12.0
        ), f"stale value still displayed: {panel.tec_meas.text()!r}")
        self.assertFalse(panel.tec_setpoint.isEnabled(),
                         "commands must not be sent into a dead link")
        self.assertFalse(panel.tec_nudge.isEnabled())
        self.assertFalse(panel.tec_toggle.isEnabled())

    def test_it_recovers_when_the_device_comes_back(self):
        panel = self.tec_panel()
        port = panel.channels.ports[0]
        self.registry.force_offline(port, duration_s=1.0)
        self.assertTrue(wait_until(
            lambda: not panel.channels.connection.is_usable, timeout=12.0
        ))
        self.assertTrue(wait_until(
            lambda: panel.channels.connection is ConnectionState.ONLINE, timeout=20.0
        ), "the worker should reconnect on its backoff timer")
        self.assertTrue(wait_until(
            lambda: panel.tec_setpoint.isEnabled(), timeout=6.0
        ))

    def test_reconnecting_does_not_write_a_setpoint(self):
        # The app must never write on connect: there is no way to undo a
        # spurious startup write.
        panel = self.tec_panel()
        port = panel.channels.ports[0]
        device = self.instrument(port)
        before = device.tec_setpoint_c
        device.commands_seen.clear()

        panel.channels.reconnect()
        self.assertTrue(wait_until(
            lambda: panel.channels.connection is ConnectionState.ONLINE, timeout=12.0
        ))
        writes = [
            command for command in device.commands_seen
            if command.upper().startswith(("TEC:T ", "TEC:OUT", "LAS:LDI ", "LAS:OUT"))
        ]
        self.assertEqual(writes, [], f"connect wrote to the instrument: {writes}")
        self.assertAlmostEqual(device.tec_setpoint_c, before, places=4)


class TestModeHandling(GuiFixture):
    def test_a_tec_in_ite_mode_has_its_temperature_field_disabled(self):
        # The app never switches modes -- flipping a running TEC's control mode
        # could jolt a laser -- so it disables the field and says why.
        panel = self.tec_panel()
        device = self.instrument(panel.channels.ports[0])
        device.tec_mode = "ITE"

        self.assertTrue(wait_until(
            lambda: panel.channels.tec is not None
            and panel.channels.tec.mode == "ITE", timeout=6.0
        ))
        pump(0.3)
        self.assertFalse(panel.tec_setpoint.isEnabled())
        self.assertIn("ITE", panel.tec_setpoint.toolTip())

    def test_the_app_never_sends_a_mode_command(self):
        device = self.instrument(self.tec_panel().channels.ports[0])
        pump(1.0)
        modes = [c for c in device.commands_seen if ":MODE:" in c.upper()]
        self.assertEqual(modes, [], f"mode writes are forbidden: {modes}")


class TestNicknames(GuiFixture):
    def test_renaming_persists_to_the_config_file(self):
        panel = self.combo_panel()
        self.window._on_rename(panel.panel_id, "Repump 780")
        self.app.save_now()

        import json

        data = json.loads(self.config_path.read_text(encoding="utf-8"))
        names = {entry["panel_id"]: entry["nickname"] for entry in data["panels"]}
        self.assertEqual(names[panel.panel_id], "Repump 780")

    def test_a_blank_nickname_still_shows_something_identifying(self):
        panel = self.combo_panel()
        panel.set_name("")
        self.assertTrue(panel.name_label.text().strip(),
                        "a panel must never be nameless on screen")


if __name__ == "__main__":
    unittest.main()

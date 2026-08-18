"""Tests for the device setup dialog: scan, pair, unpair, reorder, forget.

The dialog is where a virtual combo is created, so its pairing rules are worth
pinning down. No device threads are needed here -- the dialog only edits a copy of
the configuration.
"""

from __future__ import annotations

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from arroyoctl.__main__ import Backend  # noqa: E402
from arroyoctl.config import AppConfig, config_from_scan  # noqa: E402
from arroyoctl.scanner import scan_ports  # noqa: E402
from arroyoctl.sim import SimRegistry  # noqa: E402
from arroyoctl.ui.setup_dialog import SetupDialog  # noqa: E402

_qt_app: QApplication | None = None


def setUpModule() -> None:
    global _qt_app
    _qt_app = QApplication.instance() or QApplication([])


class SetupFixture(unittest.TestCase):
    roster = "mixed3"

    def setUp(self):
        self.registry = SimRegistry(self.roster)
        self.backend = Backend(
            self.registry.port_factory, self.registry.comports,
            self.registry, simulated=True,
        )
        self.config = AppConfig(backend="sim", sim_roster=self.roster)
        self.dialog = SetupDialog(self.config, self.backend)
        self.addCleanup(self.dialog.close)

    def scan(self) -> None:
        results = scan_ports(self.backend.factory, self.backend.comports)
        self.dialog.config = config_from_scan(self.dialog.config, results)
        self.dialog._renumber()
        self.dialog.reload()

    def panel_with(self, *, tec: bool, laser: bool):
        for panel in self.dialog.config.ordered_panels():
            if bool(panel.tec_device) == tec and bool(panel.laser_device) == laser:
                return panel
        raise AssertionError(f"no panel with tec={tec} laser={laser}")

    def select(self, *panels) -> None:
        self.dialog.tree.clearSelection()
        wanted = {panel.panel_id for panel in panels}
        for index in range(self.dialog.tree.topLevelItemCount()):
            item = self.dialog.tree.topLevelItem(index)
            from arroyoctl.ui.setup_dialog import COL_NAME, ROLE_PANEL

            if item.data(COL_NAME, ROLE_PANEL) in wanted:
                item.setSelected(True)
        self.dialog._sync_buttons()


class TestScan(SetupFixture):
    def test_an_empty_config_starts_with_no_rows(self):
        self.assertEqual(self.dialog.tree.topLevelItemCount(), 0)

    def test_scanning_creates_one_panel_per_instrument(self):
        self.scan()
        self.assertEqual(len(self.dialog.config.devices), 3)
        self.assertEqual(len(self.dialog.config.panels), 3)
        self.assertEqual(self.dialog.tree.topLevelItemCount(), 3)

    def test_capabilities_are_detected_per_topology(self):
        self.scan()
        kinds = sorted(
            entry.capabilities().describe() for entry in self.dialog.config.devices
        )
        self.assertEqual(kinds, ["combo", "current", "tec"])

    def test_a_combo_becomes_one_panel_with_both_channels(self):
        self.scan()
        combo = [
            panel for panel in self.dialog.config.panels if panel.is_real_combo
        ]
        self.assertEqual(len(combo), 1)


class TestPairing(SetupFixture):
    def setUp(self):
        super().setUp()
        self.scan()

    def test_pairing_a_tec_and_a_current_unit_makes_one_virtual_combo(self):
        tec = self.panel_with(tec=True, laser=False)
        laser = self.panel_with(tec=False, laser=True)
        self.select(tec, laser)
        self.assertTrue(self.dialog.pair_button.isEnabled())

        self.dialog._pair_selected()

        self.assertEqual(len(self.dialog.config.panels), 2)
        paired = self.dialog.config.panel(tec.panel_id)
        self.assertTrue(paired.is_virtual_combo)
        self.assertEqual(paired.link, "virtual")
        self.assertEqual(len(paired.device_ids()), 2)
        # Both devices survive; only the second panel is absorbed.
        self.assertEqual(len(self.dialog.config.devices), 3)

    def test_the_paired_row_shows_the_link_marker(self):
        self.select(self.panel_with(tec=True, laser=False),
                    self.panel_with(tec=False, laser=True))
        self.dialog._pair_selected()
        from arroyoctl.ui.setup_dialog import COL_NAME, COL_TYPE

        texts = [
            self.dialog.tree.topLevelItem(i).text(COL_NAME)
            for i in range(self.dialog.tree.topLevelItemCount())
        ]
        self.assertTrue(any("⇔" in text for text in texts))
        types = [
            self.dialog.tree.topLevelItem(i).text(COL_TYPE)
            for i in range(self.dialog.tree.topLevelItemCount())
        ]
        self.assertIn("Virtual", types)

    def test_the_paired_row_has_two_children_naming_both_halves(self):
        self.select(self.panel_with(tec=True, laser=False),
                    self.panel_with(tec=False, laser=True))
        self.dialog._pair_selected()
        for index in range(self.dialog.tree.topLevelItemCount()):
            item = self.dialog.tree.topLevelItem(index)
            from arroyoctl.ui.setup_dialog import COL_NAME

            if "⇔" in item.text(COL_NAME):
                self.assertEqual(item.childCount(), 2)
                labels = [item.child(i).text(COL_NAME) for i in range(2)]
                self.assertIn("TEC half", labels[0])
                self.assertIn("LD half", labels[1])
                return
        self.fail("no paired row found")

    def test_a_nickname_is_inherited_when_the_tec_half_had_none(self):
        tec = self.panel_with(tec=True, laser=False)
        laser = self.panel_with(tec=False, laser=True)
        laser.nickname = "MOT slave"
        self.dialog.reload()
        self.select(tec, laser)
        self.dialog._pair_selected()
        self.assertEqual(self.dialog.config.panel(tec.panel_id).nickname, "MOT slave")

    def test_unpairing_splits_them_back_into_two_panels(self):
        tec = self.panel_with(tec=True, laser=False)
        laser = self.panel_with(tec=False, laser=True)
        laser_device = laser.laser_device
        self.select(tec, laser)
        self.dialog._pair_selected()

        paired = self.dialog.config.panel(tec.panel_id)
        self.select(paired)
        self.assertTrue(self.dialog.unpair_button.isEnabled())
        self.dialog._unpair_selected()

        self.assertEqual(len(self.dialog.config.panels), 3)
        self.assertFalse(self.dialog.config.panel(tec.panel_id).is_virtual_combo)
        laser_panels = [
            panel for panel in self.dialog.config.panels
            if panel.laser_device == laser_device
        ]
        self.assertEqual(len(laser_panels), 1)
        self.assertIsNone(laser_panels[0].tec_device)


class TestPairingRules(SetupFixture):
    def setUp(self):
        super().setUp()
        self.scan()

    def test_one_selection_is_not_pairable(self):
        self.select(self.panel_with(tec=True, laser=False))
        self.assertFalse(self.dialog.pair_button.isEnabled())
        self.assertIn("two panels", self.dialog.pair_button.toolTip())

    def test_a_real_combo_cannot_be_paired(self):
        combo = next(p for p in self.dialog.config.panels if p.is_real_combo)
        self.select(combo, self.panel_with(tec=True, laser=False))
        self.assertFalse(self.dialog.pair_button.isEnabled())
        self.assertIn("already has both", self.dialog.pair_button.toolTip())

    def test_two_tec_units_cannot_be_paired(self):
        # Explanation lives on the disabled button, not in a dialog after the
        # fact.
        from arroyoctl.config import PanelConfig

        extra = PanelConfig(panel_id="pX", order=9, tec_device="dev-tec-1")
        self.dialog.config.devices.append(
            type(self.dialog.config.devices[0])(id="dev-tec-1", caps_tec=True)
        )
        self.dialog.config.panels.append(extra)
        self.dialog.reload()
        self.select(self.panel_with(tec=True, laser=False), extra)
        self.assertFalse(self.dialog.pair_button.isEnabled())
        self.assertIn("current-only", self.dialog.pair_button.toolTip())

    def test_an_existing_virtual_combo_cannot_be_paired_again(self):
        tec = self.panel_with(tec=True, laser=False)
        laser = self.panel_with(tec=False, laser=True)
        self.select(tec, laser)
        self.dialog._pair_selected()
        paired = self.dialog.config.panel(tec.panel_id)
        combo = next(p for p in self.dialog.config.panels if p.is_real_combo)
        self.select(paired, combo)
        self.assertFalse(self.dialog.pair_button.isEnabled())


class TestOrdering(SetupFixture):
    def setUp(self):
        super().setUp()
        self.scan()

    def test_moving_a_panel_up_changes_the_order(self):
        ordered = self.dialog.config.ordered_panels()
        second = ordered[1]
        self.select(second)
        self.dialog._move_selected(-1)
        self.assertEqual(
            self.dialog.config.ordered_panels()[0].panel_id, second.panel_id
        )

    def test_moving_past_the_end_is_a_no_op(self):
        ordered = self.dialog.config.ordered_panels()
        self.select(ordered[0])
        self.dialog._move_selected(-1)
        self.assertEqual(
            [panel.panel_id for panel in self.dialog.config.ordered_panels()],
            [panel.panel_id for panel in ordered],
        )

    def test_orders_stay_contiguous(self):
        self.select(self.dialog.config.ordered_panels()[2])
        self.dialog._move_selected(-1)
        orders = [panel.order for panel in self.dialog.config.ordered_panels()]
        self.assertEqual(orders, list(range(len(orders))))


class TestRenameAndResult(SetupFixture):
    def setUp(self):
        super().setUp()
        self.scan()

    def test_editing_the_name_cell_updates_the_config(self):
        from arroyoctl.ui.setup_dialog import COL_NAME

        item = self.dialog.tree.topLevelItem(0)
        panel_id = item.data(COL_NAME, 0x0100 + 1)
        item.setText(COL_NAME, "Repump 780")
        self.dialog._on_item_changed(item, COL_NAME)
        self.assertEqual(self.dialog.config.panel(panel_id).nickname, "Repump 780")

    def test_the_placeholder_name_is_not_stored_as_a_nickname(self):
        from arroyoctl.ui.setup_dialog import COL_NAME

        item = self.dialog.tree.topLevelItem(0)
        panel_id = item.data(COL_NAME, 0x0100 + 1)
        item.setText(COL_NAME, "(unnamed)")
        self.dialog._on_item_changed(item, COL_NAME)
        self.assertEqual(self.dialog.config.panel(panel_id).nickname, "")

    def test_result_config_carries_the_settings_back(self):
        self.dialog.poll_box.setValue(750)
        self.dialog.theme_box.setCurrentText("light")
        self.dialog.density_box.setCurrentText("comfortable")
        result = self.dialog.result_config()
        self.assertEqual(result.polling.fast_ms, 750)
        self.assertEqual(result.ui.theme, "light")
        self.assertEqual(result.ui.density, "comfortable")

    def test_the_original_config_is_untouched_until_ok(self):
        # Cancel must really cancel, so the dialog edits a copy.
        self.dialog.config.panels[0].nickname = "changed in the dialog"
        self.assertEqual(len(self.config.panels), 0)


class TestIdentify(SetupFixture):
    def setUp(self):
        super().setUp()
        self.scan()

    def test_identify_beeps_the_selected_instrument(self):
        # With eight identical boxes in a rack, this is the difference between a
        # ten-second job and tracing cables.
        from arroyoctl.ui.setup_dialog import COL_NAME, ROLE_DEVICE

        item = self.dialog.tree.topLevelItem(0)
        device_id = item.data(COL_NAME, ROLE_DEVICE)
        entry = self.dialog.config.device(device_id)
        instrument = self.registry.instruments[entry.last_port]
        before = instrument.beeps

        item.setSelected(True)
        self.dialog._sync_buttons()
        self.dialog._identify_selected()
        self.assertEqual(instrument.beeps, before + 1)


class TestForget(SetupFixture):
    def setUp(self):
        super().setUp()
        self.scan()

    def test_forgetting_removes_the_device_and_its_panel(self):
        from arroyoctl.ui.setup_dialog import COL_NAME, ROLE_DEVICE

        item = self.dialog.tree.topLevelItem(0)
        device_id = item.data(COL_NAME, ROLE_DEVICE)
        item.setSelected(True)
        self.dialog._sync_buttons()

        # Bypass the confirmation prompt.
        from PySide6.QtWidgets import QMessageBox

        original = QMessageBox.question
        QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.Yes)
        try:
            self.dialog._forget_selected()
        finally:
            QMessageBox.question = original

        self.assertIsNone(self.dialog.config.device(device_id))
        for panel in self.dialog.config.panels:
            self.assertNotIn(device_id, panel.device_ids())


if __name__ == "__main__":
    unittest.main()

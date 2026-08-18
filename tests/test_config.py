"""Tests for config persistence.

Two properties matter most: a malformed config must never crash the app, and a
device must be identified by its serial number rather than its COM port.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from arroyoctl import scpi
from arroyoctl.config import (
    ActiveRamp,
    AppConfig,
    DeviceConfig,
    PanelConfig,
    RampConfig,
    config_from_scan,
    load_config,
    resolve_config_path,
    save_config,
)
from arroyoctl.scanner import ScanResult


def sample_config() -> AppConfig:
    config = AppConfig(backend="sim", sim_roster="mixed8")
    config.devices = [
        DeviceConfig(id="dev-combo-1", serial="63A-1042", model="6305 ComboSource",
                     last_port="COM4", caps_tec=True, caps_laser=True),
        DeviceConfig(id="dev-tec-1", serial="53A-2211", model="5305 TECSource",
                     last_port="COM7", caps_tec=True),
        DeviceConfig(id="dev-las-1", serial="43A-0091", model="4308 LaserSource",
                     last_port="COM9", caps_laser=True),
    ]
    config.panels = [
        PanelConfig(panel_id="p1", order=0, nickname="Repump 780",
                    tec_device="dev-combo-1", laser_device="dev-combo-1"),
        PanelConfig(panel_id="p2", order=1, nickname="MOT slave",
                    tec_device="dev-tec-1", laser_device="dev-las-1",
                    ramp=RampConfig(delta_c=0.25, descend_s=90.0)),
    ]
    return config


class TestPanelTopology(unittest.TestCase):
    def test_real_combo_names_the_same_device_twice(self):
        panel = PanelConfig(panel_id="p1", tec_device="d1", laser_device="d1")
        self.assertTrue(panel.is_real_combo)
        self.assertFalse(panel.is_virtual_combo)
        self.assertEqual(panel.link, "combo")
        self.assertEqual(panel.device_ids(), ["d1"])

    def test_virtual_combo_names_two_devices(self):
        panel = PanelConfig(panel_id="p1", tec_device="d1", laser_device="d2")
        self.assertTrue(panel.is_virtual_combo)
        self.assertFalse(panel.is_real_combo)
        self.assertEqual(panel.link, "virtual")
        self.assertEqual(panel.device_ids(), ["d1", "d2"])

    def test_single_channel_panels(self):
        tec_only = PanelConfig(panel_id="p1", tec_device="d1")
        self.assertEqual(tec_only.link, "single")
        self.assertEqual(tec_only.device_ids(), ["d1"])

        laser_only = PanelConfig(panel_id="p2", laser_device="d2")
        self.assertEqual(laser_only.link, "single")
        self.assertEqual(laser_only.device_ids(), ["d2"])


class TestDeviceCapabilities(unittest.TestCase):
    def test_from_probed_flags(self):
        self.assertEqual(
            DeviceConfig(id="d", caps_tec=True, caps_laser=True).capabilities(),
            scpi.CAPS_COMBO,
        )
        self.assertEqual(DeviceConfig(id="d", caps_tec=True).capabilities(), scpi.CAPS_TEC)
        self.assertEqual(DeviceConfig(id="d", caps_laser=True).capabilities(),
                         scpi.CAPS_LASER)

    def test_manual_override_wins(self):
        device = DeviceConfig(id="d", caps_tec=True, caps_laser=True,
                              caps_override="tec")
        self.assertEqual(device.capabilities(), scpi.CAPS_TEC)

        device = DeviceConfig(id="d", caps_tec=True, caps_override="combo")
        self.assertEqual(device.capabilities(), scpi.CAPS_COMBO)

        device = DeviceConfig(id="d", caps_tec=True, caps_override="current")
        self.assertEqual(device.capabilities(), scpi.CAPS_LASER)

    def test_unknown_override_is_not_a_crash(self):
        device = DeviceConfig(id="d", caps_tec=True, caps_override="nonsense")
        self.assertEqual(device.capabilities(), scpi.CAPS_NONE)


class TestLookups(unittest.TestCase):
    def setUp(self):
        self.config = sample_config()

    def test_device_and_panel_lookup(self):
        self.assertEqual(self.config.device("dev-tec-1").serial, "53A-2211")
        self.assertIsNone(self.config.device("nope"))
        self.assertIsNone(self.config.device(None))
        self.assertEqual(self.config.panel("p2").nickname, "MOT slave")

    def test_device_by_serial(self):
        self.assertEqual(self.config.device_by_serial("43A-0091").id, "dev-las-1")
        self.assertIsNone(self.config.device_by_serial(""))
        self.assertIsNone(self.config.device_by_serial("unknown"))

    def test_ordered_panels(self):
        self.config.panels[0].order = 5
        order = [panel.panel_id for panel in self.config.ordered_panels()]
        self.assertEqual(order, ["p2", "p1"])

    def test_used_device_ids(self):
        self.assertEqual(
            self.config.used_device_ids(), {"dev-combo-1", "dev-tec-1", "dev-las-1"}
        )

    def test_next_ids_avoid_collisions(self):
        self.assertEqual(self.config.next_panel_id(), "p3")
        self.assertEqual(self.config.next_device_id("dev-tec"), "dev-tec-2")


class TestRoundTrip(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "config.json"

    def test_save_then_load_preserves_everything(self):
        original = sample_config()
        original.ui.always_on_top = False
        original.ui.columns = 1
        original.active_ramps = [
            ActiveRamp(panel_id="p2", base_setpoint_c=24.5, nickname="MOT slave")
        ]
        save_config(original, self.path)

        loaded, path, note = load_config(self.path)
        self.assertEqual(path, self.path)
        self.assertEqual(note, "")
        self.assertEqual(loaded.backend, "sim")
        self.assertEqual(loaded.sim_roster, "mixed8")
        self.assertFalse(loaded.ui.always_on_top)
        self.assertEqual(loaded.ui.columns, 1)
        self.assertEqual(len(loaded.devices), 3)
        self.assertEqual(len(loaded.panels), 2)
        self.assertEqual(loaded.panel("p2").nickname, "MOT slave")
        self.assertAlmostEqual(loaded.panel("p2").ramp.delta_c, 0.25)
        self.assertAlmostEqual(loaded.panel("p2").ramp.descend_s, 90.0)
        self.assertTrue(loaded.panel("p2").is_virtual_combo)
        self.assertTrue(loaded.panel("p1").is_real_combo)
        self.assertEqual(len(loaded.active_ramps), 1)
        self.assertAlmostEqual(loaded.active_ramps[0].base_setpoint_c, 24.5)

    def test_nicknames_survive_a_round_trip(self):
        original = sample_config()
        original.panels[0].nickname = "Cavity ref (780 nm)"
        save_config(original, self.path)
        loaded, _path, _note = load_config(self.path)
        self.assertEqual(loaded.panels[0].nickname, "Cavity ref (780 nm)")

    def test_written_file_is_valid_readable_json(self):
        save_config(sample_config(), self.path)
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(data["schema_version"], 1)
        self.assertIn("devices", data)
        self.assertEqual(data["panels"][0]["tec_device"], "dev-combo-1")

    def test_save_creates_missing_directories(self):
        nested = Path(self.dir.name) / "a" / "b" / "config.json"
        save_config(sample_config(), nested)
        self.assertTrue(nested.is_file())

    def test_save_leaves_no_temp_files_behind(self):
        save_config(sample_config(), self.path)
        save_config(sample_config(), self.path)
        leftovers = [p.name for p in self.path.parent.iterdir() if p.suffix == ".tmp"]
        self.assertEqual(leftovers, [])

    def test_second_save_creates_a_backup(self):
        save_config(sample_config(), self.path)
        second = sample_config()
        second.panels[0].nickname = "changed"
        save_config(second, self.path)
        backup = self.path.with_suffix(self.path.suffix + ".bak")
        self.assertTrue(backup.is_file())


class TestDegradedInput(unittest.TestCase):
    """A bad config must cost you your nicknames, never your ability to work."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "config.json"

    def test_missing_file_yields_defaults_without_complaint(self):
        config, path, note = load_config(self.path)
        self.assertEqual(config.schema_version, 1)
        self.assertEqual(config.panels, [])
        self.assertEqual(note, "")
        self.assertEqual(path, self.path)

    def test_empty_sections_fall_back_to_defaults(self):
        self.path.write_text("{}", encoding="utf-8")
        config, _path, _note = load_config(self.path)
        self.assertEqual(config.polling.fast_ms, 500)
        self.assertEqual(config.transport.baud, 38400)
        self.assertTrue(config.ui.always_on_top)

    def test_wrong_types_fall_back_per_field(self):
        self.path.write_text(
            json.dumps({
                "backend": 17,
                "polling": {"fast_ms": "fast", "slow_ms": None},
                "transport": {"baud": "many", "retries": -4,
                              "reconnect_backoff_s": "soon"},
                "ui": {"columns": [], "always_on_top": "yes"},
            }),
            encoding="utf-8",
        )
        config, _path, _note = load_config(self.path)
        self.assertEqual(config.backend, "hardware")
        self.assertEqual(config.polling.fast_ms, 500)
        self.assertEqual(config.polling.slow_ms, 5000)
        self.assertEqual(config.transport.baud, 38400)
        self.assertEqual(config.transport.retries, 0)
        self.assertEqual(config.transport.reconnect_backoff_s, [1.0, 2.0, 4.0, 8.0, 10.0])
        self.assertEqual(config.ui.columns, 2)
        self.assertTrue(config.ui.always_on_top)

    def test_entries_without_an_id_are_dropped(self):
        self.path.write_text(
            json.dumps({
                "devices": [{"id": "d1"}, {"serial": "orphan"}, "not a dict"],
                "panels": [{"panel_id": "p1"}, {"nickname": "no id"}],
            }),
            encoding="utf-8",
        )
        config, _path, _note = load_config(self.path)
        self.assertEqual([d.id for d in config.devices], ["d1"])
        self.assertEqual([p.panel_id for p in config.panels], ["p1"])

    def test_corrupt_json_falls_back_to_the_backup(self):
        save_config(sample_config(), self.path)
        save_config(sample_config(), self.path)  # now a .bak exists
        self.path.write_text("{not json at all", encoding="utf-8")

        config, _path, note = load_config(self.path)
        self.assertEqual(len(config.panels), 2, "should have recovered from .bak")
        self.assertEqual(note, "recovered from backup")

    def test_corrupt_json_with_no_backup_falls_back_to_defaults(self):
        self.path.write_text("{not json at all", encoding="utf-8")
        config, _path, note = load_config(self.path)
        self.assertEqual(config.panels, [])
        self.assertIn("unreadable", note)

    def test_a_json_list_at_the_top_level_is_survivable(self):
        self.path.write_text("[1, 2, 3]", encoding="utf-8")
        config, _path, note = load_config(self.path)
        self.assertEqual(config.panels, [])
        self.assertIn("unreadable", note)

    def test_single_active_ramp_object_is_accepted_as_a_list(self):
        self.path.write_text(
            json.dumps({"active_ramps": {"panel_id": "p1", "base_setpoint_c": 24.5}}),
            encoding="utf-8",
        )
        config, _path, _note = load_config(self.path)
        self.assertEqual(len(config.active_ramps), 1)
        self.assertAlmostEqual(config.active_ramps[0].base_setpoint_c, 24.5)

    def test_ramp_values_are_bounded(self):
        self.path.write_text(
            json.dumps({"default_ramp": {"descend_s": 0.0, "step_quantum_c": -1.0,
                                         "hold_s": -5.0}}),
            encoding="utf-8",
        )
        config, _path, _note = load_config(self.path)
        self.assertGreater(config.default_ramp.descend_s, 0.0)
        self.assertGreater(config.default_ramp.step_quantum_c, 0.0)
        self.assertGreaterEqual(config.default_ramp.hold_s, 0.0)


class TestVidParsing(unittest.TestCase):
    def test_vids_are_parsed_from_config_strings(self):
        config = AppConfig()
        self.assertEqual(config.transport.vids(), [0x0403])

    def test_unparseable_vid_is_skipped_not_fatal(self):
        config = AppConfig()
        config.transport.scan_vids = ["0x0403", "banana", "1027"]
        self.assertEqual(config.transport.vids(), [0x0403, 0x0403])


class TestConfigPath(unittest.TestCase):
    def test_explicit_path_wins(self):
        self.assertEqual(resolve_config_path("x/y.json"), Path("x/y.json"))

    def test_falls_back_to_the_user_directory(self):
        path = resolve_config_path(None)
        self.assertEqual(path.name, "config.json")


class TestConfigFromScan(unittest.TestCase):
    @staticmethod
    def result(port, serial, model, caps) -> ScanResult:
        info = scpi.parse_idn(f"Arroyo Instruments,{model},{serial},3.02")
        return ScanResult(port=port, usb_serial=f"FT-{serial}",
                          idn=info.with_caps(caps, "probe"), caps=caps,
                          caps_source="probe")

    def test_new_devices_get_a_device_and_a_panel_each(self):
        config = AppConfig()
        results = [
            self.result("COM4", "63A-1042", "6305 ComboSource", scpi.CAPS_COMBO),
            self.result("COM7", "53A-2211", "5305 TECSource", scpi.CAPS_TEC),
            self.result("COM9", "43A-0091", "4308 LaserSource", scpi.CAPS_LASER),
        ]
        merged = config_from_scan(config, results)
        self.assertEqual(len(merged.devices), 3)
        self.assertEqual(len(merged.panels), 3)

        combo_panel = merged.panels[0]
        self.assertTrue(combo_panel.is_real_combo)
        tec_panel = merged.panels[1]
        self.assertIsNotNone(tec_panel.tec_device)
        self.assertIsNone(tec_panel.laser_device)
        laser_panel = merged.panels[2]
        self.assertIsNone(laser_panel.tec_device)
        self.assertIsNotNone(laser_panel.laser_device)

    def test_rescan_rebinds_on_serial_and_keeps_the_nickname(self):
        # Windows renumbers COM ports on replug. The nickname, order and pairing
        # must follow the instrument, not the port.
        config = AppConfig()
        first = self.result("COM4", "63A-1042", "6305 ComboSource", scpi.CAPS_COMBO)
        config = config_from_scan(config, [first])
        config.panels[0].nickname = "Repump 780"
        config.panels[0].order = 3

        moved = self.result("COM11", "63A-1042", "6305 ComboSource", scpi.CAPS_COMBO)
        config = config_from_scan(config, [moved])

        self.assertEqual(len(config.devices), 1, "must not duplicate the device")
        self.assertEqual(len(config.panels), 1, "must not duplicate the panel")
        self.assertEqual(config.devices[0].last_port, "COM11")
        self.assertEqual(config.panels[0].nickname, "Repump 780")
        self.assertEqual(config.panels[0].order, 3)

    def test_rescan_refreshes_capabilities_and_usb_serial(self):
        config = AppConfig()
        config = config_from_scan(
            config, [self.result("COM4", "S1", "5305 TECSource", scpi.CAPS_TEC)]
        )
        self.assertFalse(config.devices[0].caps_laser)
        config = config_from_scan(
            config, [self.result("COM4", "S1", "6305 ComboSource", scpi.CAPS_COMBO)]
        )
        self.assertTrue(config.devices[0].caps_laser)
        self.assertEqual(config.devices[0].ftdi_serial, "FT-S1")

    def test_failed_probes_are_ignored(self):
        config = AppConfig()
        bad = ScanResult(port="COM3", error="not an Arroyo instrument")
        merged = config_from_scan(config, [bad])
        self.assertEqual(merged.devices, [])
        self.assertEqual(merged.panels, [])

    def test_device_ids_reflect_the_kind_of_device(self):
        config = config_from_scan(AppConfig(), [
            self.result("COM4", "S1", "6305 ComboSource", scpi.CAPS_COMBO),
            self.result("COM5", "S2", "5305 TECSource", scpi.CAPS_TEC),
            self.result("COM6", "S3", "4308 LaserSource", scpi.CAPS_LASER),
        ])
        ids = [device.id for device in config.devices]
        self.assertTrue(any("combo" in device_id for device_id in ids))
        self.assertTrue(any("tec" in device_id for device_id in ids))
        self.assertTrue(any("las" in device_id for device_id in ids))
        self.assertEqual(len(set(ids)), 3)


if __name__ == "__main__":
    unittest.main()

"""Tests for the pure SCPI layer: command builders, parsers, identity."""

from __future__ import annotations

import unittest

from arroyoctl import scpi


class TestCommandBuilders(unittest.TestCase):
    def test_temperature_setpoint_formatting(self):
        self.assertEqual(scpi.tec_set_temp(24.5), "TEC:T 24.500")
        self.assertEqual(scpi.tec_set_temp(24.0), "TEC:T 24.000")
        self.assertEqual(scpi.tec_set_temp(-1.234), "TEC:T -1.234")
        self.assertEqual(scpi.tec_set_temp(100), "TEC:T 100.000")

    def test_temperature_setpoint_keeps_three_decimals(self):
        # TEC:SET:T? reports three decimals, so a front-panel setpoint can carry
        # one. Formatting to two would make a value we just read unwritable,
        # which is precisely what restoring a ramp's base setpoint requires.
        self.assertEqual(scpi.tec_set_temp(24.404), "TEC:T 24.404")
        round_tripped = scpi.parse_float("24.404")
        self.assertEqual(scpi.tec_set_temp(round_tripped), "TEC:T 24.404")

    def test_temperature_tolerance_absorbs_a_rounded_third_decimal(self):
        # An instrument with 0.01 C resolution turns our 24.404 into 24.400.
        # Verification must accept that rather than reporting a failed write.
        self.assertLessEqual(abs(24.400 - 24.404), scpi.TEMP_TOLERANCE_C)
        # But it must still reject a genuinely different setpoint.
        self.assertGreater(abs(24.41 - 24.40), scpi.TEMP_TOLERANCE_C)

    def test_current_setpoint_formatting(self):
        self.assertEqual(scpi.las_set_current(128.0), "LAS:LDI 128.00")
        self.assertEqual(scpi.las_set_current(0), "LAS:LDI 0.00")
        self.assertEqual(scpi.las_set_current(62.456), "LAS:LDI 62.46")

    def test_output_commands(self):
        self.assertEqual(scpi.tec_set_output(True), "TEC:OUT 1")
        self.assertEqual(scpi.tec_set_output(False), "TEC:OUT 0")
        self.assertEqual(scpi.las_set_output(True), "LAS:OUT 1")
        self.assertEqual(scpi.las_set_output(False), "LAS:OUT 0")

    def test_no_setters_exist_for_hardware_only_settings(self):
        # Requirement: this app must not be able to change settings the user
        # configures on the front panel. Enforced by omission, asserted here so
        # a future edit that adds one fails a test instead of shipping quietly.
        forbidden = (
            "set_pid",
            "tec_set_pid",
            "set_gain",
            "tec_set_gain",
            "autotune",
            "tec_autotune",
            "set_fan",
            "tec_set_fan",
            "set_tolerance",
            "tec_set_tolerance",
            "set_sensor_constants",
            "tec_set_const",
            "tec_set_lim_thi",
            "tec_set_lim_tlo",
            "tec_set_lim_ite",
            "las_set_lim_ldi",
            "tec_set_mode",
            "las_set_mode",
        )
        for name in forbidden:
            self.assertFalse(
                hasattr(scpi, name),
                f"scpi.{name} must not exist: hardware-only setting",
            )

    def test_query_strings_end_with_question_mark(self):
        # The transport distinguishes queries from writes by the trailing '?'.
        queries = (
            scpi.IDN,
            scpi.ERRSTR,
            scpi.TEC_T_MEAS,
            scpi.TEC_T_SET_Q,
            scpi.TEC_MODE_Q,
            scpi.TEC_OUT_Q,
            scpi.TEC_ITE_MEAS,
            scpi.TEC_V_MEAS,
            scpi.TEC_LIM_THI_Q,
            scpi.TEC_LIM_TLO_Q,
            scpi.TEC_LIM_ITE_Q,
            scpi.LAS_LDI_MEAS,
            scpi.LAS_LDI_SET_Q,
            scpi.LAS_LDV_MEAS,
            scpi.LAS_MODE_Q,
            scpi.LAS_OUT_Q,
            scpi.LAS_LIM_LDI_Q,
        )
        for query in queries:
            self.assertTrue(query.endswith("?"), query)

        writes = (
            scpi.BEEP,
            scpi.tec_set_temp(20.0),
            scpi.tec_set_output(True),
            scpi.las_set_current(10.0),
            scpi.las_set_output(False),
        )
        for write in writes:
            self.assertFalse(write.endswith("?"), write)

    def test_setpoint_read_and_write_are_distinct(self):
        # The asymmetry that is easy to get backwards: TEC:T? is MEASURED,
        # TEC:SET:T? is the setpoint, and TEC:T <v> writes.
        self.assertNotEqual(scpi.TEC_T_MEAS, scpi.TEC_T_SET_Q)
        self.assertTrue(scpi.tec_set_temp(1.0).startswith("TEC:T "))
        self.assertNotEqual(scpi.LAS_LDI_MEAS, scpi.LAS_LDI_SET_Q)


class TestParseFloat(unittest.TestCase):
    def test_valid(self):
        self.assertAlmostEqual(scpi.parse_float("24.487"), 24.487)
        self.assertAlmostEqual(scpi.parse_float("0"), 0.0)
        self.assertAlmostEqual(scpi.parse_float("-1.5"), -1.5)
        self.assertAlmostEqual(scpi.parse_float("1e2"), 100.0)

    def test_whitespace_and_stray_terminator(self):
        self.assertAlmostEqual(scpi.parse_float("  24.487  "), 24.487)
        self.assertAlmostEqual(scpi.parse_float("24.487\r\n"), 24.487)
        self.assertAlmostEqual(scpi.parse_float("\r\n24.487"), 24.487)

    def test_empty_is_none_not_an_exception(self):
        # The vendor library raises ValueError deep inside read_temp() here.
        self.assertIsNone(scpi.parse_float(""))
        self.assertIsNone(scpi.parse_float("   "))
        self.assertIsNone(scpi.parse_float("\r\n"))
        self.assertIsNone(scpi.parse_float(None))

    def test_garbage_is_none(self):
        for reply in ("abc", "24.4.8", "--3", "1,2", "TEC:T?", "\x00\x1b["):
            self.assertIsNone(scpi.parse_float(reply), reply)

    def test_non_finite_is_rejected(self):
        # nan/inf would poison clamping and settle comparisons downstream.
        for reply in ("nan", "NaN", "inf", "-inf", "Infinity"):
            self.assertIsNone(scpi.parse_float(reply), reply)

    def test_multi_value_reply_where_scalar_expected_is_rejected(self):
        # A CSV reply arriving where a scalar was expected means we are out of
        # step with the instrument. Using field 0 would silently show a
        # plausible wrong number, which is the worst possible failure.
        self.assertIsNone(scpi.parse_float("24.5,5.0"))



class TestParseBool(unittest.TestCase):
    def test_valid(self):
        self.assertIs(scpi.parse_bool("1"), True)
        self.assertIs(scpi.parse_bool("0"), False)
        self.assertIs(scpi.parse_bool(" 1 \r\n"), True)

    def test_float_spellings(self):
        self.assertIs(scpi.parse_bool("1.0"), True)
        self.assertIs(scpi.parse_bool("0.0"), False)

    def test_invalid_is_none_not_false(self):
        # None means "unknown"; False would claim the output is off, which for
        # a laser is a dangerous thing to assert on a garbled reply.
        self.assertIsNone(scpi.parse_bool(""))
        self.assertIsNone(scpi.parse_bool("ON"))
        self.assertIsNone(scpi.parse_bool(None))


class TestParseMode(unittest.TestCase):
    def test_tec_modes(self):
        self.assertEqual(scpi.parse_mode("T", scpi.TEC_MODES), "T")
        self.assertEqual(scpi.parse_mode("ITE\r\n", scpi.TEC_MODES), "ITE")
        self.assertEqual(scpi.parse_mode(" r ", scpi.TEC_MODES), "R")

    def test_laser_modes(self):
        self.assertEqual(scpi.parse_mode("ilbw", scpi.LAS_MODES), "ILBW")
        self.assertEqual(scpi.parse_mode("MDP", scpi.LAS_MODES), "MDP")

    def test_unknown_mode_rejected(self):
        self.assertIsNone(scpi.parse_mode("X", scpi.TEC_MODES))
        self.assertIsNone(scpi.parse_mode("", scpi.TEC_MODES))
        self.assertIsNone(scpi.parse_mode(None, scpi.TEC_MODES))
        self.assertIsNone(scpi.parse_mode("ILBW", scpi.TEC_MODES))


class TestParseErrstr(unittest.TestCase):
    def test_clean_queue(self):
        self.assertEqual(scpi.parse_errstr("0"), [])
        self.assertEqual(scpi.parse_errstr(""), [])
        self.assertEqual(scpi.parse_errstr("   "), [])
        self.assertEqual(scpi.parse_errstr(None), [])

    def test_single_and_multiple_errors(self):
        self.assertEqual(scpi.parse_errstr("E101 invalid command"), ["E101 invalid command"])
        self.assertEqual(
            scpi.parse_errstr("E101 invalid command,E204 out of range"),
            ["E101 invalid command", "E204 out of range"],
        )

    def test_trailing_separator_and_whitespace(self):
        self.assertEqual(scpi.parse_errstr(" E1 , E2 ,"), ["E1", "E2"])


class TestCapabilities(unittest.TestCase):
    def test_describe(self):
        self.assertEqual(scpi.CAPS_COMBO.describe(), "combo")
        self.assertEqual(scpi.CAPS_TEC.describe(), "tec")
        self.assertEqual(scpi.CAPS_LASER.describe(), "current")
        self.assertEqual(scpi.CAPS_NONE.describe(), "none")

    def test_flags(self):
        self.assertTrue(scpi.CAPS_COMBO.is_combo)
        self.assertFalse(scpi.CAPS_TEC.is_combo)
        self.assertTrue(scpi.CAPS_TEC.any)
        self.assertFalse(scpi.CAPS_NONE.any)


class TestParseIdn(unittest.TestCase):
    def test_tec_source(self):
        info = scpi.parse_idn("Arroyo Instruments,5305 TECSource,53A-2211,3.02")
        self.assertIsNotNone(info)
        self.assertTrue(info.is_arroyo)
        self.assertEqual(info.vendor, "Arroyo Instruments")
        self.assertEqual(info.model_raw, "5305 TECSource")
        self.assertEqual(info.model_number, "5305")
        self.assertEqual(info.serial, "53A-2211")
        self.assertEqual(info.firmware, "3.02")
        self.assertEqual(info.family, "TECSource")
        self.assertEqual(info.caps, scpi.CAPS_TEC)
        self.assertEqual(info.caps_source, "idn")

    def test_laser_source(self):
        info = scpi.parse_idn("Arroyo Instruments,4308 LaserSource,43A-0091,3.02")
        self.assertEqual(info.caps, scpi.CAPS_LASER)
        self.assertEqual(info.family, "LaserSource")
        self.assertEqual(info.model_number, "4308")

    def test_combo_source(self):
        info = scpi.parse_idn("Arroyo Instruments,6305 ComboSource,63A-1042,3.02")
        self.assertEqual(info.caps, scpi.CAPS_COMBO)
        self.assertEqual(info.family, "ComboSource")

    def test_combo_keyword_wins_over_bare_tec_and_laser(self):
        # "ComboSource" must not be classified by a substring test that would
        # also match a TEC-only or laser-only keyword.
        for model in ("6305 ComboSource", "685-08-26 ComboPak"):
            info = scpi.parse_idn(f"Arroyo Instruments,{model},SN,1.0")
            self.assertEqual(info.caps, scpi.CAPS_COMBO, model)

    def test_tecpak_hyphenated_model_number(self):
        info = scpi.parse_idn("Arroyo Instruments,585-05-12 TECPak,58A-0001,2.11")
        self.assertEqual(info.caps, scpi.CAPS_TEC)
        self.assertEqual(info.family, "TECPak")
        self.assertEqual(info.model_number, "585-05-12")

    def test_laserpak(self):
        info = scpi.parse_idn("Arroyo Instruments,485-05 LaserPak,48A-0001,2.11")
        self.assertEqual(info.caps, scpi.CAPS_LASER)
        self.assertEqual(info.family, "LaserPak")

    def test_missing_trailing_fields(self):
        info = scpi.parse_idn("Arroyo Instruments,5305 TECSource")
        self.assertEqual(info.serial, "")
        self.assertEqual(info.firmware, "")
        self.assertEqual(info.caps, scpi.CAPS_TEC)

    def test_extra_fields_are_tolerated(self):
        info = scpi.parse_idn("Arroyo Instruments,5305 TECSource,SN,1.0,extra,more")
        self.assertEqual(info.serial, "SN")
        self.assertEqual(info.firmware, "1.0")

    def test_whitespace_and_terminator(self):
        info = scpi.parse_idn("  Arroyo Instruments , 5305 TECSource , SN , 1.0 \r\n")
        self.assertEqual(info.vendor, "Arroyo Instruments")
        self.assertEqual(info.model_raw, "5305 TECSource")
        self.assertEqual(info.serial, "SN")

    def test_uncommaed_reply(self):
        info = scpi.parse_idn("Arroyo Instruments 6305 ComboSource")
        self.assertEqual(info.vendor, "Arroyo Instruments")
        self.assertEqual(info.model_raw, "6305 ComboSource")
        self.assertEqual(info.caps, scpi.CAPS_COMBO)

    def test_empty_reply(self):
        self.assertIsNone(scpi.parse_idn(""))
        self.assertIsNone(scpi.parse_idn("   "))
        self.assertIsNone(scpi.parse_idn(None))

    def test_non_arroyo_device_is_parsed_but_flagged(self):
        # Discovery must be able to reject it; parsing itself should not fail.
        info = scpi.parse_idn("FTDI,FT232R USB UART,A50285BI,1.0")
        self.assertIsNotNone(info)
        self.assertFalse(info.is_arroyo)

    def test_malformed_reply_yields_no_capabilities(self):
        info = scpi.parse_idn("garbage without structure")
        self.assertIsNotNone(info)
        self.assertEqual(info.caps, scpi.CAPS_NONE)
        self.assertEqual(info.caps_source, "unknown")
        self.assertEqual(info.family, "unknown")

    def test_unknown_family_falls_back_to_model_prefix(self):
        # An unrecognized description still gets a hint from the part number,
        # marked as such so the probe knows to override it.
        info = scpi.parse_idn("Arroyo Instruments,6301 WidgetSource,SN,1.0")
        self.assertEqual(info.caps, scpi.CAPS_COMBO)
        self.assertEqual(info.caps_source, "prefix")

        info = scpi.parse_idn("Arroyo Instruments,4301 WidgetSource,SN,1.0")
        self.assertEqual(info.caps, scpi.CAPS_LASER)
        self.assertEqual(info.caps_source, "prefix")

        info = scpi.parse_idn("Arroyo Instruments,5301 WidgetSource,SN,1.0")
        self.assertEqual(info.caps, scpi.CAPS_TEC)
        self.assertEqual(info.caps_source, "prefix")

    def test_with_caps_records_the_probe_as_the_source(self):
        info = scpi.parse_idn("Arroyo Instruments,9999 Mystery,SN,1.0")
        self.assertEqual(info.caps, scpi.CAPS_NONE)
        probed = info.with_caps(scpi.CAPS_COMBO, "probe")
        self.assertEqual(probed.caps, scpi.CAPS_COMBO)
        self.assertEqual(probed.caps_source, "probe")
        # Frozen dataclass: the original is untouched.
        self.assertEqual(info.caps, scpi.CAPS_NONE)

    def test_label(self):
        info = scpi.parse_idn("Arroyo Instruments,5305 TECSource,SN,1.0")
        self.assertEqual(info.label, "5305")


if __name__ == "__main__":
    unittest.main()


class TestParseIdnDocumentedFormat(unittest.TestCase):
    """The space-separated form the manual documents and hardware actually sends.

    Fixtures are real replies. `HARDWARE` came off an Arroyo 4205-DR on COM5, and
    it is the case that used to parse with an empty serial -- which silently
    disabled the wrong-instrument guard, since that guard reads
    ``if expected_serial and info.serial``.
    """

    HARDWARE = "Arroyo 4205-DR 230423052 v2.21 253"

    def test_the_real_reply_yields_every_field(self):
        info = scpi.parse_idn(self.HARDWARE)
        self.assertTrue(info.is_arroyo)
        self.assertEqual(info.vendor, "Arroyo")
        self.assertEqual(info.model_raw, "4205-DR")
        self.assertEqual(info.model_number, "4205-DR")
        self.assertEqual(info.label, "4205-DR")
        self.assertEqual(info.serial, "230423052")
        self.assertEqual(info.firmware, "v2.21")

    def test_a_4000_series_is_current_only(self):
        # Straight from the model number, with no probe: asking this unit for a
        # temperature is what produced E-998 "Not supported".
        self.assertEqual(scpi.parse_idn(self.HARDWARE).caps, scpi.CAPS_LASER)

    def test_the_build_number_is_not_mistaken_for_anything(self):
        info = scpi.parse_idn(self.HARDWARE)
        self.assertNotIn("253", info.serial)
        self.assertNotIn("253", info.model_raw)

    def test_a_descriptive_name_is_absorbed_into_the_model(self):
        # An invented serial is worse than a missing one: the guard would compare
        # against it and refuse a good instrument.
        info = scpi.parse_idn("Arroyo 6305 ComboSource 63A-0001 v3.10 253")
        self.assertEqual(info.model_raw, "6305 ComboSource")
        self.assertEqual(info.serial, "63A-0001")
        self.assertEqual(info.caps, scpi.CAPS_COMBO)

    def test_missing_trailing_fields_are_empty_not_wrong(self):
        info = scpi.parse_idn("Arroyo 4205-DR")
        self.assertEqual(info.model_raw, "4205-DR")
        self.assertEqual(info.serial, "")
        self.assertEqual(info.firmware, "")

    def test_the_comma_form_still_parses(self):
        info = scpi.parse_idn("Arroyo Instruments,5305 TECSource,SN123,v3.1")
        self.assertEqual(info.model_raw, "5305 TECSource")
        self.assertEqual(info.serial, "SN123")
        self.assertEqual(info.caps, scpi.CAPS_TEC)

    def test_a_non_arroyo_reply_is_not_claimed(self):
        info = scpi.parse_idn("Keithley 2400 12345 A01")
        self.assertFalse(info.is_arroyo)

    def test_multi_word_vendor_still_finds_the_model(self):
        info = scpi.parse_idn("Arroyo Instruments 5305 SN9 v1.0 7")
        self.assertEqual(info.vendor, "Arroyo Instruments")
        self.assertEqual(info.model_raw, "5305")
        self.assertEqual(info.serial, "SN9")

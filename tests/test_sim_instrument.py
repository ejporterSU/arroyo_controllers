"""Tests for the simulated instrument and its fake serial port.

Everything downstream is tested against this, so it has to be a faithful
instrument: correct replies, correct silence, and physics that actually settle.
"""

from __future__ import annotations

import unittest

from serial import SerialException

from arroyoctl import scpi
from arroyoctl.sim import (
    ArroyoSim,
    SimClock,
    SimFaults,
    SimLimits,
    SimPhysics,
    SimRegistry,
    SimSerial,
)


def combo(**kwargs) -> ArroyoSim:
    return ArroyoSim(model="6305 ComboSource", serial="63A-0001", **kwargs)


def tec_only(**kwargs) -> ArroyoSim:
    return ArroyoSim(model="5305 TECSource", serial="53A-0001", **kwargs)


def laser_only(**kwargs) -> ArroyoSim:
    return ArroyoSim(model="4308 LaserSource", serial="43A-0001", **kwargs)


class TestCapabilitiesFromModel(unittest.TestCase):
    def test_each_topology(self):
        self.assertEqual(combo().caps, scpi.CAPS_COMBO)
        self.assertEqual(tec_only().caps, scpi.CAPS_TEC)
        self.assertEqual(laser_only().caps, scpi.CAPS_LASER)
        self.assertEqual(ArroyoSim(model="585-05-12 TECPak").caps, scpi.CAPS_TEC)


class TestIdentityAndCommon(unittest.TestCase):
    def test_idn_round_trips_through_the_parser(self):
        # The reply is the documented "Arroyo Model SN Ver Build" form, and Model
        # is a bare part number -- real hardware answers "Arroyo 4205-DR
        # 230423052 v2.21 253", with no marketing name in it. The serial is the
        # field that matters: an empty one silently disables the
        # wrong-instrument guard in the worker.
        device = combo()
        reply = device.handle_line(scpi.IDN, 0.0)
        self.assertNotIn(",", reply, "no Arroyo sends a comma-separated *IDN?")
        info = scpi.parse_idn(reply)
        self.assertTrue(info.is_arroyo)
        self.assertEqual(info.model_raw, "6305")
        self.assertEqual(info.serial, "63A-0001")
        self.assertEqual(info.firmware, device.firmware)
        self.assertEqual(info.caps, scpi.CAPS_COMBO)

    def test_serial_and_version_have_dedicated_queries(self):
        device = combo()
        self.assertEqual(device.handle_line("SN?", 0.0), "63A-0001")
        self.assertEqual(device.handle_line("VER?", 0.0), device.firmware)
        self.assertEqual(device.handle_line("EQUIP?", 0.0), "6305")

    def test_local_is_accepted(self):
        # The command that hands the front panel back on disconnect. Nothing to
        # observe here beyond it not being rejected as unknown.
        device = combo()
        device.handle_line("LOCAL", 0.0)
        self.assertEqual(device.errors, [])

    def test_commands_are_case_insensitive(self):
        device = combo()
        self.assertIsNotNone(device.handle_line("tec:t?", 0.0))
        self.assertIsNotNone(device.handle_line("TEC:T?", 0.0))

    def test_trailing_whitespace_tolerated(self):
        # The vendor library sends a trailing space before the terminator.
        device = combo()
        self.assertIsNotNone(device.handle_line("TEC:T? ", 0.0))

    def test_beep_has_no_reply(self):
        device = combo()
        self.assertIsNone(device.handle_line(scpi.BEEP, 0.0))
        self.assertEqual(device.beeps, 1)

    def test_empty_line_is_ignored(self):
        device = combo()
        self.assertIsNone(device.handle_line("   ", 0.0))
        self.assertEqual(device.errors, [])


class TestErrorQueue(unittest.TestCase):
    def test_clean_queue_answers_zero(self):
        device = combo()
        self.assertEqual(device.handle_line(scpi.ERRSTR, 0.0), "0")
        self.assertEqual(scpi.parse_errstr("0"), [])

    def test_unknown_command_queues_an_error_and_answers_nothing(self):
        device = combo()
        self.assertIsNone(device.handle_line("NONSENSE:FOO?", 0.0))
        reply = device.handle_line(scpi.ERRSTR, 0.0)
        self.assertEqual(len(scpi.parse_errstr(reply)), 1)

    def test_reading_errstr_clears_the_queue(self):
        device = combo()
        device.handle_line("NONSENSE?", 0.0)
        self.assertNotEqual(device.handle_line(scpi.ERRSTR, 0.0), "0")
        self.assertEqual(device.handle_line(scpi.ERRSTR, 0.0), "0")

    def test_errors_accumulate_until_read(self):
        device = combo()
        device.handle_line("NONSENSE1?", 0.0)
        device.handle_line("NONSENSE2?", 0.0)
        self.assertEqual(len(scpi.parse_errstr(device.handle_line(scpi.ERRSTR, 0.0))), 2)


class TestSubsystemPresence(unittest.TestCase):
    def test_tec_only_device_is_silent_on_laser_commands(self):
        # The capability probe depends on this exact behaviour: absent
        # subsystems answer nothing and queue an error.
        device = tec_only()
        self.assertIsNone(device.handle_line(scpi.LAS_LDI_MEAS, 0.0))
        self.assertEqual(len(scpi.parse_errstr(device.handle_line(scpi.ERRSTR, 0.0))), 1)
        self.assertIsNotNone(device.handle_line(scpi.TEC_T_MEAS, 0.0))

    def test_laser_only_device_is_silent_on_tec_commands(self):
        device = laser_only()
        self.assertIsNone(device.handle_line(scpi.TEC_T_MEAS, 0.0))
        self.assertIsNotNone(device.handle_line(scpi.LAS_LDI_MEAS, 0.0))

    def test_combo_answers_both(self):
        device = combo()
        self.assertIsNotNone(device.handle_line(scpi.TEC_T_MEAS, 0.0))
        self.assertIsNotNone(device.handle_line(scpi.LAS_LDI_MEAS, 0.0))
        self.assertEqual(device.handle_line(scpi.ERRSTR, 0.0), "0")


class TestEveryCommandRoundTrips(unittest.TestCase):
    """Every command the app can send must parse back on a combo unit."""

    def setUp(self):
        self.device = combo(setpoint_c=24.0, setpoint_ma=100.0, temp_c=24.0)
        self.device.tec_output = True
        self.device.las_output = True
        self.device.advance(5.0)

    def q(self, command: str) -> str | None:
        return self.device.handle_line(command, 5.0)

    def test_float_queries(self):
        for command in (
            scpi.TEC_T_MEAS,
            scpi.TEC_T_SET_Q,
            scpi.TEC_ITE_MEAS,
            scpi.TEC_V_MEAS,
            scpi.TEC_LIM_THI_Q,
            scpi.TEC_LIM_TLO_Q,
            scpi.TEC_LIM_ITE_Q,
            scpi.LAS_LDI_MEAS,
            scpi.LAS_LDI_SET_Q,
            scpi.LAS_LDV_MEAS,
            scpi.LAS_LIM_LDI_Q,
        ):
            self.assertIsNotNone(scpi.parse_float(self.q(command)), command)

    def test_bool_queries(self):
        self.assertIs(scpi.parse_bool(self.q(scpi.TEC_OUT_Q)), True)
        self.assertIs(scpi.parse_bool(self.q(scpi.LAS_OUT_Q)), True)

    def test_mode_queries(self):
        self.assertEqual(scpi.parse_mode(self.q(scpi.TEC_MODE_Q), scpi.TEC_MODES), "T")
        self.assertEqual(scpi.parse_mode(self.q(scpi.LAS_MODE_Q), scpi.LAS_MODES), "ILBW")

    def test_writes_are_silent_and_take_effect(self):
        self.assertIsNone(self.q(scpi.tec_set_temp(25.5)))
        self.assertAlmostEqual(scpi.parse_float(self.q(scpi.TEC_T_SET_Q)), 25.5, places=3)

        self.assertIsNone(self.q(scpi.las_set_current(120.25)))
        self.assertAlmostEqual(scpi.parse_float(self.q(scpi.LAS_LDI_SET_Q)), 120.25, places=2)

        self.assertIsNone(self.q(scpi.tec_set_output(False)))
        self.assertIs(scpi.parse_bool(self.q(scpi.TEC_OUT_Q)), False)

        self.assertIsNone(self.q(scpi.las_set_output(False)))
        self.assertIs(scpi.parse_bool(self.q(scpi.LAS_OUT_Q)), False)

    def test_no_errors_were_queued_by_any_of_it(self):
        for command in (
            scpi.TEC_T_MEAS, scpi.TEC_T_SET_Q, scpi.TEC_MODE_Q, scpi.TEC_OUT_Q,
            scpi.TEC_ITE_MEAS, scpi.TEC_V_MEAS,
            scpi.TEC_LIM_THI_Q, scpi.TEC_LIM_TLO_Q, scpi.TEC_LIM_ITE_Q,
            scpi.LAS_LDI_MEAS, scpi.LAS_LDI_SET_Q, scpi.LAS_LDV_MEAS,
            scpi.LAS_MODE_Q, scpi.LAS_OUT_Q, scpi.LAS_LIM_LDI_Q,
            scpi.IDN, scpi.BEEP,
            scpi.tec_set_temp(24.0), scpi.tec_set_output(True),
            scpi.las_set_current(100.0), scpi.las_set_output(True),
        ):
            self.q(command)
        self.assertEqual(self.q(scpi.ERRSTR), "0")


class TestThermalModel(unittest.TestCase):
    def test_converges_to_setpoint_with_output_on(self):
        device = tec_only(setpoint_c=30.0, temp_c=20.0,
                          physics=SimPhysics(tau_s=5.0, noise_c=0.0))
        device.tec_output = True
        device.advance(60.0)  # 12 time constants
        self.assertAlmostEqual(device.tec_temp_c, 30.0, places=3)

    def test_lags_rather_than_snapping(self):
        device = tec_only(setpoint_c=30.0, temp_c=20.0,
                          physics=SimPhysics(tau_s=5.0, noise_c=0.0))
        device.tec_output = True
        device.advance(5.0)  # one time constant: ~63% of the way
        self.assertGreater(device.tec_temp_c, 25.0)
        self.assertLess(device.tec_temp_c, 27.5)

    def test_large_time_step_does_not_overshoot(self):
        # An Euler step with dt >> tau would fly past the setpoint; the exact
        # exponential step must not, or a paused GUI would look like a fault.
        device = tec_only(setpoint_c=30.0, temp_c=20.0,
                          physics=SimPhysics(tau_s=1.0, noise_c=0.0))
        device.tec_output = True
        device.advance(1000.0)
        self.assertAlmostEqual(device.tec_temp_c, 30.0, places=6)

    def test_drifts_to_ambient_with_output_off(self):
        device = tec_only(setpoint_c=30.0, temp_c=30.0,
                          physics=SimPhysics(tau_ambient_s=10.0, ambient_c=22.0, noise_c=0.0))
        device.tec_output = False
        device.advance(200.0)
        self.assertAlmostEqual(device.tec_temp_c, 22.0, places=3)

    def test_measurement_noise_is_present_but_small(self):
        device = tec_only(setpoint_c=24.0, temp_c=24.0,
                          physics=SimPhysics(noise_c=0.003))
        readings = [scpi.parse_float(device.handle_line(scpi.TEC_T_MEAS, 0.0)) for _ in range(50)]
        self.assertGreater(len(set(readings)), 1, "noise should vary the reading")
        for value in readings:
            self.assertLess(abs(value - 24.0), 0.05)

    def test_noise_does_not_random_walk_the_state(self):
        # Noise is applied at read time, not stored, so a long session cannot
        # drift the modelled temperature away from the physical solution.
        device = tec_only(setpoint_c=24.0, temp_c=24.0)
        device.tec_output = True
        for _ in range(500):
            device.handle_line(scpi.TEC_T_MEAS, 0.0)
        self.assertAlmostEqual(device.tec_temp_c, 24.0, places=9)

    def test_tec_current_saturates_at_the_limit(self):
        device = tec_only(setpoint_c=40.0, temp_c=10.0,
                          limits=SimLimits(t_high_c=45.0, ite_a=2.0),
                          physics=SimPhysics(tau_s=100.0, noise_c=0.0))
        device.tec_output = True
        device.advance(0.1)
        self.assertLessEqual(abs(device.tec_ite_a), 2.0)
        self.assertAlmostEqual(abs(device.tec_ite_a), 2.0, places=6)

    def test_tec_current_is_zero_with_output_off(self):
        device = tec_only(setpoint_c=40.0, temp_c=10.0)
        device.tec_output = False
        device.advance(1.0)
        self.assertEqual(device.tec_ite_a, 0.0)


class TestLaserModel(unittest.TestCase):
    def test_current_follows_setpoint_when_on(self):
        device = laser_only(setpoint_ma=100.0)
        device.las_output = True
        device.advance(1.0)
        self.assertAlmostEqual(device.las_current_ma, 100.0, places=3)

    def test_current_is_zero_when_off(self):
        # advance() takes an absolute time, not a delta.
        device = laser_only(setpoint_ma=100.0)
        device.las_output = True
        device.advance(1.0)
        self.assertAlmostEqual(device.las_current_ma, 100.0, places=3)
        device.las_output = False
        device.advance(2.0)
        self.assertAlmostEqual(device.las_current_ma, 0.0, places=3)
        self.assertAlmostEqual(scpi.parse_float(device.handle_line(scpi.LAS_LDI_MEAS, 2.0)), 0.0)

    def test_forward_voltage_is_zero_when_off(self):
        device = laser_only(setpoint_ma=100.0)
        self.assertEqual(scpi.parse_float(device.handle_line(scpi.LAS_LDV_MEAS, 0.0)), 0.0)

    def test_forward_voltage_is_plausible_when_on(self):
        device = laser_only(setpoint_ma=100.0)
        device.las_output = True
        device.advance(1.0)
        voltage = scpi.parse_float(device.handle_line(scpi.LAS_LDV_MEAS, 1.0))
        self.assertGreater(voltage, 1.0)
        self.assertLess(voltage, 3.0)


class TestSetpointLimits(unittest.TestCase):
    def test_setpoint_above_high_limit_is_refused_not_clamped(self):
        # Silent clamping would make a ramp believe it reached a temperature it
        # never did, which is worse than a visible refusal.
        device = tec_only(setpoint_c=24.0, limits=SimLimits(t_high_c=30.0, t_low_c=5.0))
        self.assertIsNone(device.handle_line(scpi.tec_set_temp(35.0), 0.0))
        self.assertAlmostEqual(device.tec_setpoint_c, 24.0)
        self.assertEqual(len(scpi.parse_errstr(device.handle_line(scpi.ERRSTR, 0.0))), 1)

    def test_setpoint_below_low_limit_is_refused(self):
        device = tec_only(setpoint_c=24.0, limits=SimLimits(t_high_c=30.0, t_low_c=5.0))
        self.assertIsNone(device.handle_line(scpi.tec_set_temp(-10.0), 0.0))
        self.assertAlmostEqual(device.tec_setpoint_c, 24.0)

    def test_setpoint_at_the_limit_is_accepted(self):
        device = tec_only(setpoint_c=24.0, limits=SimLimits(t_high_c=30.0, t_low_c=5.0))
        device.handle_line(scpi.tec_set_temp(30.0), 0.0)
        self.assertAlmostEqual(device.tec_setpoint_c, 30.0)
        self.assertEqual(device.handle_line(scpi.ERRSTR, 0.0), "0")

    def test_laser_current_above_limit_is_refused(self):
        device = laser_only(setpoint_ma=50.0, limits=SimLimits(ldi_ma=150.0))
        self.assertIsNone(device.handle_line(scpi.las_set_current(400.0), 0.0))
        self.assertAlmostEqual(device.las_setpoint_ma, 50.0)

    def test_negative_laser_current_is_refused(self):
        device = laser_only(setpoint_ma=50.0)
        device.handle_line(scpi.las_set_current(-5.0), 0.0)
        self.assertAlmostEqual(device.las_setpoint_ma, 50.0)

    def test_trip_high_limit_turns_the_output_off_with_an_error(self):
        device = tec_only(setpoint_c=24.0, temp_c=24.0)
        device.tec_output = True
        device.trip_high_limit()
        self.assertFalse(device.tec_output)
        self.assertIs(scpi.parse_bool(device.handle_line(scpi.TEC_OUT_Q, 0.0)), False)
        self.assertEqual(len(scpi.parse_errstr(device.handle_line(scpi.ERRSTR, 0.0))), 1)


class TestSimSerialFraming(unittest.TestCase):
    def setUp(self):
        self.clock = SimClock()
        self.device = combo(setpoint_c=24.0, temp_c=24.0, faults=SimFaults(latency_s=0.01,
                                                                           latency_jitter_s=0.0))
        self.port = SimSerial(self.device, timeout=0.25,
                              clock=self.clock.now, sleeper=self.clock.sleep)

    def query(self, command: str) -> bytes:
        self.port.write(command.encode() + b"\r\n")
        return self.port.read_until(b"\r\n")

    def test_query_returns_a_terminated_line(self):
        raw = self.query(scpi.TEC_T_SET_Q)
        self.assertTrue(raw.endswith(b"\r\n"))
        self.assertAlmostEqual(scpi.parse_float(raw.decode()), 24.0, places=3)

    def test_reply_is_not_visible_before_its_latency_elapses(self):
        self.port.write(scpi.TEC_T_SET_Q.encode() + b"\r\n")
        self.assertEqual(self.port.in_waiting, 0)
        self.clock.advance(0.02)
        self.assertGreater(self.port.in_waiting, 0)

    def test_write_only_command_produces_no_reply(self):
        self.port.write(scpi.tec_set_temp(25.0).encode() + b"\r\n")
        self.clock.advance(0.1)
        self.assertEqual(self.port.in_waiting, 0)

    def test_partial_write_is_buffered_until_the_terminator(self):
        self.port.write(b"TEC:")
        self.clock.advance(0.1)
        self.assertEqual(self.port.in_waiting, 0)
        self.port.write(b"SET:T?\r\n")
        self.clock.advance(0.1)
        self.assertGreater(self.port.in_waiting, 0)

    def test_two_commands_in_one_write_produce_two_replies(self):
        self.port.write(b"TEC:SET:T?\r\nTEC:OUT?\r\n")
        self.clock.advance(0.1)
        first = self.port.read_until(b"\r\n")
        second = self.port.read_until(b"\r\n")
        self.assertTrue(first.endswith(b"\r\n"))
        self.assertTrue(second.endswith(b"\r\n"))

    def test_read_until_returns_unterminated_data_on_timeout(self):
        # pyserial semantics, which the transport relies on to distinguish a
        # complete reply from a truncated one.
        self.device.faults = SimFaults(latency_s=10.0, latency_jitter_s=0.0)
        self.port.write(scpi.TEC_T_SET_Q.encode() + b"\r\n")
        raw = self.port.read_until(b"\r\n")
        self.assertFalse(raw.endswith(b"\r\n"))
        self.assertEqual(raw, b"")

    def test_timeout_advances_the_clock_by_the_timeout(self):
        self.device.faults = SimFaults(latency_s=10.0, latency_jitter_s=0.0)
        self.port.write(scpi.TEC_T_SET_Q.encode() + b"\r\n")
        start = self.clock.now()
        self.port.read_until(b"\r\n")
        self.assertGreaterEqual(self.clock.now() - start, 0.25)

    def test_reset_input_buffer_discards_arrived_bytes(self):
        self.port.write(scpi.TEC_T_SET_Q.encode() + b"\r\n")
        self.clock.advance(0.1)
        self.assertGreater(self.port.in_waiting, 0)
        self.port.reset_input_buffer()
        self.assertEqual(self.port.in_waiting, 0)

    def test_reset_input_buffer_does_not_cancel_a_reply_in_flight(self):
        # The real-world condition that desynchronizes a naive transport: a
        # late reply lands after the buffer was flushed.
        self.device.faults = SimFaults(latency_s=0.5, latency_jitter_s=0.0)
        self.port.write(scpi.TEC_T_SET_Q.encode() + b"\r\n")
        self.port.reset_input_buffer()
        self.clock.advance(1.0)
        self.assertGreater(self.port.in_waiting, 0)

    def test_closed_port_raises(self):
        self.port.close()
        with self.assertRaises(SerialException):
            self.port.write(b"TEC:T?\r\n")


class TestSimSerialFaults(unittest.TestCase):
    def setUp(self):
        self.clock = SimClock()

    def make(self, faults: SimFaults) -> SimSerial:
        device = combo(setpoint_c=24.0, temp_c=24.0, faults=faults)
        return SimSerial(device, timeout=0.25, clock=self.clock.now,
                         sleeper=self.clock.sleep)

    def test_dropped_reply_yields_a_timeout(self):
        port = self.make(SimFaults(drop_reply_prob=1.0))
        port.write(scpi.TEC_T_SET_Q.encode() + b"\r\n")
        self.assertEqual(port.read_until(b"\r\n"), b"")
        self.assertEqual(port.dropped_replies, 1)

    def test_garbage_prefixes_the_reply(self):
        port = self.make(SimFaults(latency_s=0.0, latency_jitter_s=0.0, garbage_prob=1.0))
        port.write(scpi.TEC_T_SET_Q.encode() + b"\r\n")
        raw = port.read_until(b"\r\n")
        self.assertTrue(raw.endswith(b"\r\n"))
        self.assertEqual(port.injected_garbage, 1)
        # Decoding must not raise, and the parser must refuse the value rather
        # than returning a plausible wrong number.
        self.assertIsNone(scpi.parse_float(raw.decode("ascii", errors="replace")))

    def test_truncated_reply_has_no_terminator(self):
        port = self.make(SimFaults(latency_s=0.0, latency_jitter_s=0.0, truncate_prob=1.0))
        port.write(scpi.TEC_T_SET_Q.encode() + b"\r\n")
        raw = port.read_until(b"\r\n")
        self.assertFalse(raw.endswith(b"\r\n"))

    def test_slow_reply_exceeds_the_read_timeout(self):
        port = self.make(SimFaults(slow_reply_prob=1.0, slow_reply_s=0.4))
        port.write(scpi.TEC_T_SET_Q.encode() + b"\r\n")
        self.assertEqual(port.read_until(b"\r\n"), b"")
        # It does arrive eventually, which is what corrupts the next query.
        self.clock.advance(0.5)
        self.assertGreater(port.in_waiting, 0)

    def test_raise_prob_raises_serial_exception(self):
        port = self.make(SimFaults(raise_prob=1.0))
        with self.assertRaises(SerialException):
            port.write(b"TEC:T?\r\n")

    def test_forced_offline_breaks_the_link_and_survives_reopen(self):
        device = combo()
        port = SimSerial(device, timeout=0.25, clock=self.clock.now,
                         sleeper=self.clock.sleep)
        device.force_offline(self.clock.now(), duration_s=5.0)
        with self.assertRaises(SerialException):
            port.write(b"TEC:T?\r\n")
        self.assertFalse(port.is_open)
        with self.assertRaises(SerialException):
            port.open()
        self.clock.advance(6.0)
        port.open()
        self.assertTrue(port.is_open)


class TestSimRegistry(unittest.TestCase):
    def test_default_roster_has_one_of_each_topology(self):
        registry = SimRegistry("mixed3")
        caps = sorted(device.caps.describe() for device in registry.instruments.values())
        self.assertEqual(caps, ["combo", "current", "tec"])

    def test_mixed8_has_eight_devices_and_pairable_singles(self):
        registry = SimRegistry("mixed8")
        self.assertEqual(len(registry.instruments), 8)
        tecs = [d for d in registry.instruments.values() if d.caps == scpi.CAPS_TEC]
        lasers = [d for d in registry.instruments.values() if d.caps == scpi.CAPS_LASER]
        self.assertGreaterEqual(min(len(tecs), len(lasers)), 2,
                                "need two TEC+laser pairs for virtual combos")

    def test_combo8_roster(self):
        registry = SimRegistry("combo8")
        self.assertEqual(len(registry.instruments), 8)
        for device in registry.instruments.values():
            self.assertEqual(device.caps, scpi.CAPS_COMBO)

    def test_serial_numbers_are_unique(self):
        for name in ("mixed3", "mixed8", "combo8", "flaky"):
            registry = SimRegistry(name)
            serials = [d.serial for d in registry.instruments.values()]
            self.assertEqual(len(serials), len(set(serials)), name)

    def test_unknown_roster_is_rejected_with_a_helpful_message(self):
        with self.assertRaises(ValueError) as caught:
            SimRegistry("nope")
        self.assertIn("mixed3", str(caught.exception))

    def test_comports_looks_like_pyserial(self):
        registry = SimRegistry("mixed3")
        ports = registry.comports()
        self.assertEqual(len(ports), 3)
        info = ports[0]
        self.assertEqual(info.vid, 0x0403)
        self.assertTrue(info.serial_number)
        # The vendor library indexes port info as a tuple; keep that working.
        self.assertEqual(info[0], info.device)
        self.assertEqual(info[1], info.description)

    def test_port_factory_opens_a_known_port(self):
        clock = SimClock()
        registry = SimRegistry("mixed3", clock=clock.now, sleeper=clock.sleep)
        port = registry.port_factory("SIM1", timeout=0.25)
        port.write(scpi.IDN.encode() + b"\r\n")
        clock.advance(0.1)
        info = scpi.parse_idn(port.read_until(b"\r\n").decode())
        self.assertEqual(info.serial, "63A-1042")

    def test_port_factory_rejects_an_unknown_port(self):
        registry = SimRegistry("mixed3")
        with self.assertRaises(SerialException):
            registry.port_factory("COM99")

    def test_port_factory_accepts_the_real_factory_keywords(self):
        # Both factories must share one signature so the transport is unaware
        # of which one it was handed.
        registry = SimRegistry("mixed3")
        port = registry.port_factory(
            "SIM1", baudrate=38400, timeout=0.25, write_timeout=0.5,
            parity="N", stopbits=1, bytesize=8, xonxoff=False, rtscts=False, dsrdtr=False,
        )
        self.assertTrue(port.is_open)

    def test_instrument_state_persists_across_reopen(self):
        clock = SimClock()
        registry = SimRegistry("mixed3", clock=clock.now, sleeper=clock.sleep)
        first = registry.port_factory("SIM1", timeout=0.25)
        first.write(scpi.tec_set_temp(26.75).encode() + b"\r\n")
        clock.advance(0.1)
        first.close()

        second = registry.port_factory("SIM1", timeout=0.25)
        second.write(scpi.TEC_T_SET_Q.encode() + b"\r\n")
        clock.advance(0.1)
        value = scpi.parse_float(second.read_until(b"\r\n").decode())
        self.assertAlmostEqual(value, 26.75, places=2)

    def test_force_offline_blocks_opening_the_port(self):
        clock = SimClock()
        registry = SimRegistry("mixed3", clock=clock.now, sleeper=clock.sleep)
        registry.force_offline("SIM1", duration_s=5.0)
        with self.assertRaises(SerialException):
            registry.port_factory("SIM1")
        registry.bring_online("SIM1")
        self.assertTrue(registry.port_factory("SIM1").is_open)

    def test_by_serial_lookup(self):
        registry = SimRegistry("mixed3")
        self.assertIsNotNone(registry.by_serial("63A-1042"))
        self.assertIsNone(registry.by_serial("nope"))

    def test_flaky_roster_actually_injects_faults(self):
        registry = SimRegistry("flaky")
        for device in registry.instruments.values():
            self.assertGreater(device.faults.drop_reply_prob, 0.0)


if __name__ == "__main__":
    unittest.main()

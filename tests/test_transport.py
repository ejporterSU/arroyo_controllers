"""Tests for the serial transport, against the simulated port.

The transport is where the vendor library's failure modes get designed out, so
these tests are written as proofs that each one is gone. The most important is
:meth:`TestDesyncRecovery.test_late_reply_does_not_corrupt_the_next_query` --
that bug shows plausible wrong numbers forever, silently, and it is the reason
this layer exists at all.
"""

from __future__ import annotations

import unittest

from serial import SerialException

from arroyoctl import ports, scpi
from arroyoctl.sim import ArroyoSim, SimClock, SimFaults, SimLimits, SimRegistry
from arroyoctl.transport import (
    SerialTransport,
    TransportClosed,
    TransportIOError,
    TransportPortInUse,
    TransportTimeout,
)


class TransportFixture(unittest.TestCase):
    """Opens one simulated combo unit through a real SerialTransport."""

    retries = 1
    faults: SimFaults | None = None

    def setUp(self):
        self.clock = SimClock()
        self.device = ArroyoSim(
            model="6305 ComboSource",
            serial="63A-0001",
            setpoint_c=24.5,
            setpoint_ma=128.0,
            temp_c=24.5,
            limits=SimLimits(t_high_c=45.0, t_low_c=5.0, ldi_ma=250.0),
            faults=self.faults or SimFaults(latency_s=0.01, latency_jitter_s=0.0),
            now=0.0,
        )
        self.device.tec_output = True
        self.device.las_output = True

        def factory(port, **kwargs):
            kwargs.setdefault("clock", self.clock.now)
            kwargs.setdefault("sleeper", self.clock.sleep)
            from arroyoctl.sim import SimSerial

            return SimSerial(self.device, port=port, **kwargs)

        self.transport = SerialTransport(
            factory, "SIM1", read_timeout=0.25, retries=self.retries,
            clock=self.clock.now,
        )
        self.transport.open()
        self.addCleanup(self.transport.close)


class TestHappyPath(TransportFixture):
    def test_query_returns_the_reply(self):
        self.assertEqual(self.transport.query(scpi.TEC_OUT_Q), "1")

    def test_query_strips_the_terminator_and_whitespace(self):
        reply = self.transport.query(scpi.TEC_T_SET_Q)
        self.assertNotIn("\r", reply)
        self.assertNotIn("\n", reply)
        self.assertEqual(reply, reply.strip())

    def test_query_float(self):
        self.assertAlmostEqual(self.transport.query_float(scpi.TEC_T_SET_Q), 24.5, places=3)

    def test_reply_arrives_far_faster_than_a_fixed_sleep(self):
        # The vendor library pays a flat 0.1 s per command. Reading until the
        # terminator must return as soon as the reply lands.
        start = self.clock.now()
        self.transport.query(scpi.TEC_T_SET_Q)
        self.assertLess(self.clock.now() - start, 0.05)

    def test_a_full_poll_round_costs_far_less_than_the_vendor_equivalent(self):
        start = self.clock.now()
        for command in (scpi.TEC_T_MEAS, scpi.TEC_ITE_MEAS, scpi.TEC_OUT_Q,
                        scpi.LAS_LDI_MEAS, scpi.LAS_OUT_Q):
            self.transport.query(command)
        elapsed = self.clock.now() - start
        self.assertLess(elapsed, 0.15, "five queries must not cost five fixed sleeps")

    def test_write_produces_no_reply_and_leaves_no_residue(self):
        self.transport.write(scpi.tec_set_temp(25.0))
        self.clock.advance(0.1)
        self.assertEqual(self.transport.drain(), b"")

    def test_write_then_read_back(self):
        self.transport.write(scpi.tec_set_temp(26.25))
        self.assertAlmostEqual(self.transport.query_float(scpi.TEC_T_SET_Q), 26.25, places=3)

    def test_successful_query_clears_the_failure_counter(self):
        self.device.faults.drop_next = 2  # exhausts one attempt plus the retry
        with self.assertRaises(TransportTimeout):
            self.transport.query(scpi.TEC_T_SET_Q)
        self.assertGreater(self.transport.consecutive_failures, 0)
        self.clock.advance(0.5)
        self.transport.query(scpi.TEC_T_SET_Q)
        self.assertEqual(self.transport.consecutive_failures, 0)


class TestSetAndVerify(TransportFixture):
    def test_confirms_a_good_write(self):
        confirmed, actual = self.transport.set_and_verify(
            scpi.tec_set_temp(27.5), scpi.TEC_T_SET_Q, 27.5, scpi.TEMP_TOLERANCE_C
        )
        self.assertTrue(confirmed)
        self.assertAlmostEqual(actual, 27.5, places=3)

    def test_reports_a_refused_write(self):
        # Above the high limit, so the instrument refuses it. The readback then
        # shows the old value and verification must fail rather than assume.
        confirmed, actual = self.transport.set_and_verify(
            scpi.tec_set_temp(99.0), scpi.TEC_T_SET_Q, 99.0, scpi.TEMP_TOLERANCE_C
        )
        self.assertFalse(confirmed)
        self.assertAlmostEqual(actual, 24.5, places=3)

    def test_tolerance_absorbs_decimal_rounding(self):
        # The instrument returns 3 decimals; we wrote 2. Float equality (what
        # the vendor library uses) would report a spurious failure here.
        confirmed, _ = self.transport.set_and_verify(
            scpi.tec_set_temp(24.57), scpi.TEC_T_SET_Q, 24.57, scpi.TEMP_TOLERANCE_C
        )
        self.assertTrue(confirmed)

    def test_unreadable_verification_raises_rather_than_reporting_failure(self):
        # "Unknown" and "demonstrably wrong" are different outcomes. A dead
        # readback must not be reported as `confirmed=False`, because the write
        # may well have landed -- and the ramp's base-setpoint capture depends
        # on never mistaking unknown for unchanged.
        self.device.faults.drop_next = 3  # kill the readback and its retry
        with self.assertRaises(TransportTimeout):
            self.transport.set_and_verify(
                scpi.tec_set_temp(25.0), scpi.TEC_T_SET_Q, 25.0, scpi.TEMP_TOLERANCE_C
            )
        # The write itself did go out.
        self.clock.advance(0.5)
        self.assertAlmostEqual(self.device.tec_setpoint_c, 25.0, places=3)


class TestTimeoutAndRetry(TransportFixture):
    def test_dropped_reply_is_retried_and_succeeds(self):
        self.device.faults.drop_next = 1
        value = self.transport.query_float(scpi.TEC_T_SET_Q)
        self.assertAlmostEqual(value, 24.5, places=3)
        self.assertEqual(self.transport.retried, 1)

    def test_repeated_failure_raises_after_the_retry_is_exhausted(self):
        self.device.faults.drop_next = 2
        with self.assertRaises(TransportTimeout):
            self.transport.query(scpi.TEC_T_SET_Q)
        self.assertEqual(self.transport.consecutive_failures, 2)

    def test_timeout_message_names_the_command_and_port(self):
        self.device.faults.drop_next = 2
        with self.assertRaises(TransportTimeout) as caught:
            self.transport.query(scpi.TEC_T_SET_Q)
        message = str(caught.exception)
        self.assertIn("TEC:SET:T?", message)
        self.assertIn("SIM1", message)

    def test_truncated_reply_is_a_timeout_not_a_half_number(self):
        # Returning the fragment would put half a reading on screen as if it
        # were real.
        self.device.faults = SimFaults(latency_s=0.0, latency_jitter_s=0.0,
                                       truncate_prob=1.0)
        with self.assertRaises(TransportTimeout):
            self.transport.query(scpi.TEC_T_SET_Q)

    def test_slow_reply_is_recovered_by_the_retry(self):
        # The first attempt times out; the reply then lands during the retry's
        # read window. Because the retry re-sent the *same* query, that value is
        # the right answer -- retry is safe precisely because every command this
        # app sends is a read or an absolute write, never an increment.
        self.device.faults = SimFaults(latency_s=0.0, latency_jitter_s=0.0,
                                       slow_reply_prob=1.0, slow_reply_s=0.4)
        self.assertAlmostEqual(self.transport.query_float(scpi.TEC_T_SET_Q), 24.5, places=3)
        self.assertEqual(self.transport.retried, 1)

    def test_and_the_query_after_a_slow_reply_is_still_correct(self):
        # The second (duplicate) reply is still in flight afterwards; it must be
        # drained rather than answering the next, different query.
        self.device.faults = SimFaults(latency_s=0.0, latency_jitter_s=0.0,
                                       slow_reply_prob=1.0, slow_reply_s=0.4)
        self.transport.query_float(scpi.TEC_T_SET_Q)
        self.device.faults = SimFaults(latency_s=0.0, latency_jitter_s=0.0)
        self.clock.advance(1.0)
        self.assertAlmostEqual(self.transport.query_float(scpi.TEC_LIM_THI_Q), 45.0, places=3)

    def test_consecutive_failures_accumulate_across_queries(self):
        self.device.faults.drop_next = 4
        for _ in range(2):
            with self.assertRaises(TransportTimeout):
                self.transport.query(scpi.TEC_T_SET_Q)
        self.assertEqual(self.transport.consecutive_failures, 4)


class TestDesyncRecovery(TransportFixture):
    """The vendor library's worst bug, proven absent."""

    retries = 0  # isolate the effect of one late reply

    def test_late_reply_does_not_corrupt_the_next_query(self):
        # A reply that arrives after our read timeout is the condition that
        # permanently offsets every subsequent reading by one command. The
        # values here are chosen to be unmistakable if that happens.
        self.device.faults.late_next = 1
        self.device.faults.late_reply_s = 0.6

        with self.assertRaises(TransportTimeout):
            self.transport.query(scpi.TEC_T_SET_Q)  # would answer 24.500

        self.clock.advance(1.0)  # the late reply lands in the input buffer now

        limit = self.transport.query_float(scpi.TEC_LIM_THI_Q)  # answers 45.000
        self.assertAlmostEqual(limit, 45.0, places=3,
                               msg="stale reply leaked into the next query")
        self.assertEqual(self.transport.desyncs, 1, "the stale reply must be drained")

    def test_the_query_after_that_is_also_clean(self):
        self.device.faults.late_next = 1
        with self.assertRaises(TransportTimeout):
            self.transport.query(scpi.TEC_T_SET_Q)
        self.clock.advance(1.0)
        self.assertAlmostEqual(self.transport.query_float(scpi.TEC_LIM_THI_Q), 45.0, places=3)
        self.assertAlmostEqual(self.transport.query_float(scpi.TEC_LIM_TLO_Q), 5.0, places=3)
        self.assertAlmostEqual(self.transport.query_float(scpi.TEC_T_SET_Q), 24.5, places=3)

    def test_a_late_reply_still_in_flight_is_drained_before_the_next_write(self):
        # Here the stale reply has not even arrived when we send the next
        # command, so it lands during that command's read window.
        self.device.faults.late_next = 1
        self.device.faults.late_reply_s = 0.3
        with self.assertRaises(TransportTimeout):
            self.transport.query(scpi.TEC_T_SET_Q)
        limit = self.transport.query_float(scpi.TEC_LIM_THI_Q)
        # Whatever happens, we must not silently report the wrong register's
        # value as the limit.
        self.assertNotAlmostEqual(limit if limit is not None else -1.0, 24.5, places=3)

    def test_drain_reports_and_counts_stale_bytes(self):
        self.transport.write(scpi.TEC_T_SET_Q)  # a query sent as a write: reply unread
        self.clock.advance(0.2)
        junk = self.transport.drain()
        self.assertTrue(junk)
        self.assertEqual(self.transport.desyncs, 1)
        self.assertEqual(self.transport.drain(), b"")

    def test_drain_on_a_closed_port_is_harmless(self):
        self.transport.close()
        self.assertEqual(self.transport.drain(), b"")

    def test_without_a_retry_a_slow_reply_is_reported_as_a_timeout(self):
        # With retries disabled there is no second read window to absorb it, so
        # the caller is correctly told the value is unknown.
        self.device.faults = SimFaults(latency_s=0.0, latency_jitter_s=0.0,
                                       slow_reply_prob=1.0, slow_reply_s=0.4)
        with self.assertRaises(TransportTimeout):
            self.transport.query(scpi.TEC_T_SET_Q)


class TestGarbledReplies(TransportFixture):
    def test_garbage_is_returned_as_text_but_refused_by_the_parser(self):
        # Decoding must not raise, and no plausible-looking number may emerge.
        self.device.faults = SimFaults(latency_s=0.0, latency_jitter_s=0.0,
                                       garbage_prob=1.0)
        self.assertIsNone(self.transport.query_float(scpi.TEC_T_SET_Q))


class TestConnectionLifecycle(TransportFixture):
    def test_open_is_idempotent(self):
        self.transport.open()
        self.transport.open()
        self.assertTrue(self.transport.is_open)

    def test_close_is_idempotent_and_never_raises(self):
        self.transport.close()
        self.transport.close()
        self.assertFalse(self.transport.is_open)

    def test_query_on_a_closed_port_raises_transport_closed(self):
        self.transport.close()
        with self.assertRaises(TransportClosed):
            self.transport.query(scpi.TEC_T_SET_Q)

    def test_write_on_a_closed_port_raises_transport_closed(self):
        self.transport.close()
        with self.assertRaises(TransportClosed):
            self.transport.write(scpi.tec_set_temp(25.0))

    def test_underlying_io_error_becomes_transport_io_error_and_closes(self):
        self.device.faults.raise_next = 1
        with self.assertRaises(TransportIOError):
            self.transport.query(scpi.TEC_T_SET_Q)
        self.assertFalse(self.transport.is_open, "a dead link must not look open")

    def test_reopen_after_io_error_works(self):
        self.device.faults.raise_next = 1
        with self.assertRaises(TransportIOError):
            self.transport.query(scpi.TEC_T_SET_Q)
        self.transport.open()
        self.assertAlmostEqual(self.transport.query_float(scpi.TEC_T_SET_Q), 24.5, places=3)

    def test_unplugged_device_cannot_be_reopened_until_it_returns(self):
        self.transport.close()
        self.device.force_offline(self.clock.now(), duration_s=5.0)
        with self.assertRaises(TransportIOError):
            self.transport.open()
        self.clock.advance(6.0)
        self.transport.open()
        self.assertTrue(self.transport.is_open)

    def test_port_in_use_gets_an_actionable_message(self):
        def busy_factory(port, **kwargs):
            raise SerialException(
                f"could not open port {port}: PermissionError(13, 'Access is denied.')"
            )

        transport = SerialTransport(busy_factory, "COM7")
        with self.assertRaises(TransportPortInUse) as caught:
            transport.open()
        message = str(caught.exception)
        self.assertIn("COM7", message)
        self.assertIn("Arroyo's own application", message)

    def test_missing_port_is_an_io_error_not_a_permission_error(self):
        def missing_factory(port, **kwargs):
            raise SerialException(f"could not open port {port}: FileNotFoundError(2)")

        transport = SerialTransport(missing_factory, "COM99")
        with self.assertRaises(TransportIOError):
            transport.open()

    def test_open_flushes_whatever_the_previous_owner_left_behind(self):
        # The vendor library's __init__ leaves an unread *IDN? reply in the
        # buffer, which corrupts its own first command. Opening must not inherit
        # that.
        self.transport.write(scpi.IDN)
        self.clock.advance(0.2)
        self.transport.close()
        self.transport.open()
        self.assertAlmostEqual(self.transport.query_float(scpi.TEC_T_SET_Q), 24.5, places=3)


class TestAgainstTheRegistry(unittest.TestCase):
    """The transport must work through the same factory the app uses."""

    def test_each_roster_device_identifies(self):
        clock = SimClock()
        registry = SimRegistry("mixed8", clock=clock.now, sleeper=clock.sleep)
        for port in registry.instruments:
            transport = SerialTransport(registry.port_factory, port,
                                        read_timeout=0.25, clock=clock.now)
            transport.open()
            try:
                info = scpi.parse_idn(transport.query(scpi.IDN))
                self.assertTrue(info.is_arroyo, port)
                self.assertTrue(info.caps.any, port)
            finally:
                transport.close()

    def test_capability_probe_distinguishes_the_topologies(self):
        # This is the detection strategy's authoritative stage: query both
        # subsystems and see which one answers.
        clock = SimClock()
        registry = SimRegistry("mixed3", clock=clock.now, sleeper=clock.sleep)
        observed = {}
        for port in registry.instruments:
            transport = SerialTransport(registry.port_factory, port,
                                        read_timeout=0.25, retries=0, clock=clock.now)
            transport.open()
            try:
                has_tec = self._probe(transport, scpi.TEC_T_MEAS)
                has_laser = self._probe(transport, scpi.LAS_LDI_MEAS)
                transport.query(scpi.ERRSTR)  # drain the errors the probe queued
                observed[port] = scpi.Capabilities(tec=has_tec, laser=has_laser)
            finally:
                transport.close()

        self.assertEqual(observed["SIM1"], scpi.CAPS_COMBO)
        self.assertEqual(observed["SIM2"], scpi.CAPS_TEC)
        self.assertEqual(observed["SIM3"], scpi.CAPS_LASER)

    @staticmethod
    def _probe(transport: SerialTransport, command: str) -> bool:
        try:
            return transport.query_float(command) is not None
        except TransportTimeout:
            # Absent subsystem, not a broken link.
            return False


class TestPortFiltering(unittest.TestCase):
    class Info:
        def __init__(self, device, description="", vid=None, pid=None,
                     serial_number="", hwid="", manufacturer="", product=""):
            self.device = device
            self.description = description
            self.vid = vid
            self.pid = pid
            self.serial_number = serial_number
            self.hwid = hwid
            self.manufacturer = manufacturer
            self.product = product

    def test_ftdi_vid_is_a_candidate(self):
        self.assertTrue(ports.is_candidate(self.Info("COM5", "Something odd", vid=0x0403)))

    def test_description_match_is_a_candidate(self):
        self.assertTrue(ports.is_candidate(self.Info("COM5", "USB Serial Port")))
        self.assertTrue(ports.is_candidate(self.Info("COM5", "Arroyo 6305")))

    def test_hwid_and_manufacturer_are_searched_too(self):
        # A renamed port is exactly the case the vendor library's single
        # description match misses.
        self.assertTrue(ports.is_candidate(self.Info("COM5", "Laser box",
                                                     manufacturer="FTDI")))
        self.assertTrue(ports.is_candidate(
            self.Info("COM5", "Laser box", hwid="USB VID:PID=0403:6001")))

    def test_unrelated_port_is_not_a_candidate(self):
        self.assertFalse(ports.is_candidate(
            self.Info("COM1", "Standard Serial over Bluetooth", vid=0x1234)))

    def test_explicitly_listed_port_is_always_a_candidate(self):
        info = self.Info("COM1", "Standard Serial over Bluetooth")
        self.assertFalse(ports.is_candidate(info))
        self.assertTrue(ports.is_candidate(info, explicit_ports=["COM1"]))

    def test_candidate_ports_filters_and_excludes(self):
        infos = [
            self.Info("COM1", "Bluetooth"),
            self.Info("COM5", "USB Serial Port", vid=0x0403),
            self.Info("COM6", "USB Serial Port", vid=0x0403),
        ]
        found = ports.candidate_ports(infos)
        self.assertEqual([info.device for info in found], ["COM5", "COM6"])
        found = ports.candidate_ports(infos, exclude=["COM5"])
        self.assertEqual([info.device for info in found], ["COM6"])

    def test_simulated_ports_pass_the_same_filter(self):
        registry = SimRegistry("mixed3")
        found = ports.candidate_ports(registry.comports())
        self.assertEqual(len(found), 3)

    def test_parse_vid_accepts_config_spellings(self):
        self.assertEqual(ports.parse_vid("0x0403"), 0x0403)
        self.assertEqual(ports.parse_vid("1027"), 0x0403)
        self.assertEqual(ports.parse_vid(0x0403), 0x0403)


if __name__ == "__main__":
    unittest.main()


class TestWireHook(TransportFixture):
    """The hook the wire console feeds on.

    It sits on the single function every byte passes through, so proving it sees
    both directions is what makes the console an audit rather than a sample.
    """

    def setUp(self):
        super().setUp()
        self.seen: list[tuple[str, str]] = []
        self.transport._wire_hook = lambda direction, text: self.seen.append(
            (direction, text)
        )

    def test_it_reports_both_directions_of_a_query(self):
        self.transport.query(scpi.TEC_OUT_Q)
        self.assertEqual(self.seen, [(">>", scpi.TEC_OUT_Q), ("<<", "1")])

    def test_it_reports_a_write_with_no_reply(self):
        self.transport.write(scpi.tec_set_temp(25.0))
        self.assertEqual(self.seen, [(">>", "TEC:T 25.000")])

    def test_a_set_and_verify_reports_the_write_then_the_readback(self):
        self.transport.set_and_verify(
            scpi.tec_set_temp(26.0), scpi.TEC_T_SET_Q, 26.0, scpi.TEMP_TOLERANCE_C
        )
        self.assertEqual(
            [entry[0] for entry in self.seen], [">>", ">>", "<<"]
        )
        self.assertEqual(self.seen[0][1], "TEC:T 26.000")

    def test_nothing_is_reported_without_a_hook(self):
        # The default must stay zero-cost: no hook, no work, no surprises.
        self.transport._wire_hook = None
        self.transport.query(scpi.TEC_OUT_Q)
        self.assertEqual(self.seen, [])

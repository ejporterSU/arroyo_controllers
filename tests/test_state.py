"""Tests for the immutable state snapshots and their derived properties."""

from __future__ import annotations

import unittest

from arroyoctl import scpi
from arroyoctl.state import (
    STALE_HARD_S,
    ConnectionState,
    DeviceSnapshot,
    LaserState,
    TecState,
    TempLimits,
)


class TestConnectionState(unittest.TestCase):
    def test_usable_states(self):
        self.assertTrue(ConnectionState.ONLINE.is_usable)
        self.assertTrue(ConnectionState.DEGRADED.is_usable)
        for state in (
            ConnectionState.DISCONNECTED,
            ConnectionState.OPENING,
            ConnectionState.IDENTIFYING,
            ConnectionState.FAULT,
            ConnectionState.STANDBY,
        ):
            self.assertFalse(state.is_usable, state)

    def test_settling_states(self):
        self.assertTrue(ConnectionState.OPENING.is_settling)
        self.assertTrue(ConnectionState.IDENTIFYING.is_settling)
        self.assertFalse(ConnectionState.ONLINE.is_settling)
        # A park is not a connection attempt in progress: nothing is coming.
        self.assertFalse(ConnectionState.STANDBY.is_settling)

    def test_only_standby_is_parked(self):
        self.assertTrue(ConnectionState.STANDBY.is_parked)
        for state in ConnectionState:
            if state is not ConnectionState.STANDBY:
                self.assertFalse(state.is_parked, state)


class TestTempLimits(unittest.TestCase):
    def test_known(self):
        self.assertTrue(TempLimits(5.0, 45.0).known)
        self.assertFalse(TempLimits(None, 45.0).known)
        self.assertFalse(TempLimits().known)


class TestTecState(unittest.TestCase):
    def test_delta_and_settled(self):
        state = TecState(temp_c=24.51, setpoint_c=24.50)
        self.assertAlmostEqual(state.delta_c, 0.01, places=6)
        self.assertTrue(state.settled)

        state = TecState(temp_c=25.20, setpoint_c=24.50)
        self.assertAlmostEqual(state.delta_c, 0.70, places=6)
        self.assertFalse(state.settled)

    def test_unknown_values_are_never_settled(self):
        # "Not read yet" must not be reported as "on target".
        self.assertIsNone(TecState().delta_c)
        self.assertFalse(TecState().settled)
        self.assertFalse(TecState(temp_c=24.0).settled)
        self.assertFalse(TecState(setpoint_c=24.0).settled)

    def test_controllable_only_in_temperature_mode(self):
        self.assertTrue(TecState(mode="T").controllable)
        self.assertFalse(TecState(mode="R").controllable)
        self.assertFalse(TecState(mode="ITE").controllable)
        self.assertFalse(TecState(mode=None).controllable)

    def test_age_and_staleness(self):
        state = TecState(temp_c=24.0, t_mono=100.0)
        self.assertAlmostEqual(state.age(100.5), 0.5)
        self.assertFalse(state.is_stale(100.5))
        self.assertTrue(state.is_stale(100.0 + STALE_HARD_S + 0.1))

    def test_age_never_goes_negative(self):
        # Clock skew must not produce a negative age that reads as "fresh".
        self.assertEqual(TecState(t_mono=100.0).age(99.0), 0.0)


class TestLaserState(unittest.TestCase):
    def test_delta_and_settled(self):
        self.assertTrue(LaserState(current_ma=128.1, setpoint_ma=128.0).settled)
        self.assertFalse(LaserState(current_ma=100.0, setpoint_ma=128.0).settled)
        self.assertFalse(LaserState().settled)

    def test_controllable_in_constant_current_modes_only(self):
        self.assertTrue(LaserState(mode="ILBW").controllable)
        self.assertTrue(LaserState(mode="IHBW").controllable)
        self.assertFalse(LaserState(mode="MDP").controllable)
        self.assertFalse(LaserState(mode=None).controllable)


class TestDeviceSnapshot(unittest.TestCase):
    def test_defaults_are_disconnected_and_empty(self):
        snapshot = DeviceSnapshot(device_id="d1")
        self.assertEqual(snapshot.connection, ConnectionState.DISCONNECTED)
        self.assertEqual(snapshot.caps, scpi.CAPS_NONE)
        self.assertEqual(snapshot.model, "")
        self.assertEqual(snapshot.serial, "")
        self.assertFalse(snapshot.is_usable)

    def test_derives_identity_from_idn(self):
        info = scpi.parse_idn("Arroyo Instruments,6305 ComboSource,63A-1042,3.02")
        snapshot = DeviceSnapshot(device_id="d1", idn=info,
                                  connection=ConnectionState.ONLINE)
        self.assertEqual(snapshot.model, "6305")
        self.assertEqual(snapshot.serial, "63A-1042")
        self.assertEqual(snapshot.caps, scpi.CAPS_COMBO)
        self.assertTrue(snapshot.is_usable)

    def test_snapshots_are_immutable(self):
        # Immutability is what makes the cross-thread handoff safe without locks.
        snapshot = DeviceSnapshot(device_id="d1")
        with self.assertRaises(Exception):
            snapshot.connection = ConnectionState.ONLINE  # type: ignore[misc]
        with self.assertRaises(Exception):
            TecState().temp_c = 1.0  # type: ignore[misc]


if __name__ == "__main__":
    unittest.main()

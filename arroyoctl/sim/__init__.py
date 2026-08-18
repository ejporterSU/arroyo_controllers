"""Instrument simulator, so the whole app runs and is testable with no hardware.

The simulator plugs in *below* the transport as a fake serial port
(:class:`~arroyoctl.sim.fake_serial.SimSerial`), not as a fake transport. That
choice is deliberate: it means the real framing, terminator search, timeout,
retry and desync-drain code is what the tests exercise -- which is precisely
the code the vendor library got wrong.
"""

from .instrument import ArroyoSim, SimFaults, SimLimits, SimPhysics
from .fake_serial import SimClock, SimSerial
from .registry import DEFAULT_ROSTER, ROSTERS, SimPortInfo, SimRegistry, SimSpec

__all__ = [
    "ArroyoSim",
    "SimFaults",
    "SimLimits",
    "SimPhysics",
    "SimClock",
    "SimSerial",
    "SimRegistry",
    "SimSpec",
    "SimPortInfo",
    "ROSTERS",
    "DEFAULT_ROSTER",
]

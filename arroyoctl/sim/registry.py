"""Simulated device rosters and the port factory that serves them.

A roster is a named set of instruments with fake COM port names. The registry
owns the :class:`ArroyoSim` objects (so their state and physics persist across
the transport closing and reopening a port) and hands out a fresh
:class:`SimSerial` per open.
"""

from __future__ import annotations

import random
import time
from dataclasses import dataclass, field, replace
from typing import Callable

from serial import SerialException

from .fake_serial import SimSerial
from .instrument import ArroyoSim, SimFaults, SimLimits, SimPhysics


@dataclass(frozen=True)
class SimSpec:
    """Declarative description of one simulated instrument."""

    port: str
    model: str
    serial: str
    setpoint_c: float = 24.0
    setpoint_ma: float = 100.0
    temp_c: float | None = None
    tec_output: bool = False
    las_output: bool = False
    limits: SimLimits = field(default_factory=SimLimits)
    physics: SimPhysics = field(default_factory=SimPhysics)
    faults: SimFaults = field(default_factory=SimFaults)


def _tec(port: str, serial: str, **kwargs) -> SimSpec:
    return SimSpec(port=port, model="5305 TECSource", serial=serial, **kwargs)


def _las(port: str, serial: str, **kwargs) -> SimSpec:
    return SimSpec(port=port, model="4308 LaserSource", serial=serial, **kwargs)


def _combo(port: str, serial: str, **kwargs) -> SimSpec:
    return SimSpec(port=port, model="6305 ComboSource", serial=serial, **kwargs)


# A roster with one of each topology, which is also the minimum needed to
# exercise virtual-combo pairing (the TEC and the laser unit can be paired).
_MIXED3: tuple[SimSpec, ...] = (
    _combo("SIM1", "63A-1042", setpoint_c=24.50, setpoint_ma=128.0,
           temp_c=24.50, tec_output=True, las_output=True),
    _tec("SIM2", "53A-2211", setpoint_c=30.00, temp_c=30.00, tec_output=True,
         physics=SimPhysics(tau_s=14.0)),
    _las("SIM3", "43A-0091", setpoint_ma=62.50, las_output=True,
         limits=SimLimits(ldi_ma=150.0)),
)

# Eight devices: enough to check the 2-column grid at full size, with two
# TEC+laser pairs available for virtual combos.
_MIXED8: tuple[SimSpec, ...] = (
    _combo("SIM1", "63A-1042", setpoint_c=24.50, setpoint_ma=128.0,
           temp_c=24.50, tec_output=True, las_output=True),
    _combo("SIM2", "63A-1043", setpoint_c=22.00, setpoint_ma=210.0,
           temp_c=22.00, tec_output=True, las_output=True,
           limits=SimLimits(ldi_ma=300.0), physics=SimPhysics(tau_s=11.0)),
    _tec("SIM3", "53A-2211", setpoint_c=24.40, temp_c=24.40, tec_output=True,
         physics=SimPhysics(tau_s=9.5)),
    _las("SIM4", "43A-0091", setpoint_ma=95.0, las_output=True,
         limits=SimLimits(ldi_ma=200.0)),
    _tec("SIM5", "53A-3390", setpoint_c=30.00, temp_c=30.00, tec_output=True,
         physics=SimPhysics(tau_s=18.0, tau_ambient_s=200.0)),
    _las("SIM6", "43A-0417", setpoint_ma=62.50, las_output=True,
         limits=SimLimits(ldi_ma=150.0)),
    SimSpec(port="SIM7", model="585-05-12 TECPak", serial="58A-0001",
            setpoint_c=18.00, temp_c=18.00, tec_output=True,
            limits=SimLimits(t_high_c=40.0, t_low_c=-5.0, ite_a=5.0),
            physics=SimPhysics(tau_s=25.0)),
    _combo("SIM8", "63A-2001", setpoint_c=26.00, setpoint_ma=44.0, temp_c=22.0),
)

_COMBO8: tuple[SimSpec, ...] = tuple(
    _combo(f"SIM{index}", f"63A-90{index:02d}", setpoint_c=24.0 + index * 0.25,
           setpoint_ma=100.0 + index * 5.0, temp_c=24.0 + index * 0.25,
           tec_output=True, las_output=True,
           physics=SimPhysics(tau_s=6.0 + index))
    for index in range(1, 9)
)

# Mixed3 with a link that misbehaves, for exercising stale/reconnect handling
# without having to unplug anything.
_FLAKY: tuple[SimSpec, ...] = tuple(
    replace(
        spec,
        faults=SimFaults(
            latency_s=0.02,
            latency_jitter_s=0.01,
            drop_reply_prob=0.05,
            garbage_prob=0.01,
            late_reply_prob=0.02,
        ),
    )
    for spec in _MIXED3
)

ROSTERS: dict[str, tuple[SimSpec, ...]] = {
    "mixed3": _MIXED3,
    "mixed8": _MIXED8,
    "combo8": _COMBO8,
    "flaky": _FLAKY,
}

DEFAULT_ROSTER = "mixed3"


@dataclass
class SimPortInfo:
    """Stand-in for ``serial.tools.list_ports.ListPortInfo``."""

    device: str
    description: str
    vid: int | None
    pid: int | None
    serial_number: str
    hwid: str

    def __getitem__(self, index: int) -> str:
        # The vendor library indexes port info as a tuple (p[0], p[1]); keep
        # that working so a sim port is usable anywhere a real one is.
        return (self.device, self.description, self.hwid)[index]


class SimRegistry:
    """Owns the simulated instruments for one roster."""

    def __init__(
        self,
        roster: str | None = None,
        *,
        specs: tuple[SimSpec, ...] | None = None,
        clock: Callable[[], float] | None = None,
        sleeper: Callable[[float], None] | None = None,
        seed: int = 0xA770,
    ) -> None:
        if specs is None:
            name = roster or DEFAULT_ROSTER
            if name not in ROSTERS:
                known = ", ".join(sorted(ROSTERS))
                raise ValueError(f"unknown sim roster {name!r}; known rosters: {known}")
            specs = ROSTERS[name]
            self.roster_name = name
        else:
            self.roster_name = roster or "custom"

        self.specs = specs
        self._clock = clock or time.monotonic
        self._sleeper = sleeper or time.sleep
        self._rng = random.Random(seed)
        self.instruments: dict[str, ArroyoSim] = {}

        now = self._clock()
        for index, spec in enumerate(specs):
            instrument = ArroyoSim(
                model=spec.model,
                serial=spec.serial,
                limits=spec.limits,
                physics=spec.physics,
                faults=spec.faults,
                setpoint_c=spec.setpoint_c,
                setpoint_ma=spec.setpoint_ma,
                temp_c=spec.temp_c,
                rng=random.Random(seed + index * 977),
                now=now,
            )
            instrument.tec_output = spec.tec_output and instrument.caps.tec
            instrument.las_output = spec.las_output and instrument.caps.laser
            if instrument.las_output:
                instrument.las_current_ma = spec.setpoint_ma
            self.instruments[spec.port] = instrument

    # ------------------------------------------------------------------
    # Discovery
    # ------------------------------------------------------------------

    def comports(self) -> list[SimPortInfo]:
        """Enumerate simulated ports, shaped like pyserial's port list."""
        out: list[SimPortInfo] = []
        for spec in self.specs:
            instrument = self.instruments[spec.port]
            out.append(
                SimPortInfo(
                    device=spec.port,
                    description="USB Serial Port (simulated)",
                    vid=0x0403,
                    pid=0x6001,
                    serial_number=instrument.serial,
                    hwid=f"USB VID:PID=0403:6001 SER={instrument.serial}",
                )
            )
        return out

    # ------------------------------------------------------------------
    # Port factory
    # ------------------------------------------------------------------

    def port_factory(self, port: str, **kwargs) -> SimSerial:
        """Open a simulated port. Matches the real factory's signature."""
        instrument = self.instruments.get(port)
        if instrument is None:
            raise SerialException(f"could not open port {port!r}: no such simulated device")
        if instrument.is_offline(self._clock()):
            raise SerialException(f"could not open port {port!r}: device disconnected")
        kwargs.setdefault("clock", self._clock)
        kwargs.setdefault("sleeper", self._sleeper)
        kwargs.setdefault("rng", random.Random(self._rng.randrange(1 << 30)))
        return SimSerial(instrument, port=port, **kwargs)

    # ------------------------------------------------------------------
    # Operator controls, wired to the sim dock
    # ------------------------------------------------------------------

    def by_serial(self, serial: str) -> ArroyoSim | None:
        for instrument in self.instruments.values():
            if instrument.serial == serial:
                return instrument
        return None

    def force_offline(self, port: str, duration_s: float = 10.0) -> None:
        instrument = self.instruments.get(port)
        if instrument is not None:
            instrument.force_offline(self._clock(), duration_s)

    def bring_online(self, port: str) -> None:
        instrument = self.instruments.get(port)
        if instrument is not None:
            instrument.bring_online()

    def set_ambient(self, celsius: float) -> None:
        for instrument in self.instruments.values():
            instrument.set_ambient(celsius)

    def set_faults(self, port: str, faults: SimFaults) -> None:
        instrument = self.instruments.get(port)
        if instrument is not None:
            instrument.faults = faults

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<SimRegistry {self.roster_name} n={len(self.instruments)}>"

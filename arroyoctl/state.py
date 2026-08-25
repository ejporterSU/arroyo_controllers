"""Immutable device state snapshots shared between the I/O threads and the UI.

Every field is optional, so "not read yet" is representable and can never be
confused with a real value -- and every snapshot carries a monotonic timestamp,
so the UI computes staleness itself rather than inferring it from the absence of
a signal. A frozen number that looks live is the most dangerous failure mode an
instrument GUI has.

These types are the payload of cross-thread signals. Being frozen is what makes
that handoff safe without copying or locks.

No Qt here, so all of it is directly testable.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

from .scpi import CAPS_NONE, Capabilities, IdnInfo

# A reading older than this many seconds is dimmed; older than STALE_HARD_S it
# is replaced by dashes and the controls are disabled.
STALE_SOFT_S = 1.5
STALE_HARD_S = 3.0

# Settled means the measured value has been within tolerance of the setpoint.
SETTLE_TOLERANCE_C = 0.05
SETTLE_TOLERANCE_MA = 0.5


class ConnectionState(Enum):
    """Where a link is in its lifecycle."""

    DISCONNECTED = "disconnected"
    OPENING = "opening"
    IDENTIFYING = "identifying"
    ONLINE = "online"
    DEGRADED = "degraded"  # answering, but losing some replies
    FAULT = "fault"  # identified, but unusable (e.g. no subsystem responds)
    STANDBY = "standby"  # off the port on purpose; will not auto-reconnect

    @property
    def is_usable(self) -> bool:
        """May commands be sent?"""
        return self in (ConnectionState.ONLINE, ConnectionState.DEGRADED)

    @property
    def is_settling(self) -> bool:
        """Is a connection attempt in progress?"""
        return self in (ConnectionState.OPENING, ConnectionState.IDENTIFYING)

    @property
    def is_parked(self) -> bool:
        """Off the port on purpose, as opposed to having lost it.

        Kept distinct from DISCONNECTED because the two need different
        behaviour -- a park has no reconnect backoff -- and because "you turned
        it off" and "the cable fell out" must never look the same.
        """
        return self is ConnectionState.STANDBY


@dataclass(frozen=True)
class TempLimits:
    """Temperature limits read from the instrument, in degC."""

    low_c: float | None = None
    high_c: float | None = None

    @property
    def known(self) -> bool:
        return self.low_c is not None and self.high_c is not None


@dataclass(frozen=True)
class TecState:
    """One TEC channel. ``t_mono`` is when the measured values were read."""

    temp_c: float | None = None
    setpoint_c: float | None = None
    ite_a: float | None = None
    volt_v: float | None = None
    output_on: bool | None = None
    mode: str | None = None
    limits: TempLimits = field(default_factory=TempLimits)
    ite_limit_a: float | None = None
    t_mono: float = 0.0

    @property
    def delta_c(self) -> float | None:
        """Measured minus setpoint, or None if either is unknown."""
        if self.temp_c is None or self.setpoint_c is None:
            return None
        return self.temp_c - self.setpoint_c

    @property
    def settled(self) -> bool:
        delta = self.delta_c
        return delta is not None and abs(delta) <= SETTLE_TOLERANCE_C

    @property
    def controllable(self) -> bool:
        """Can the temperature setpoint be written?

        False in resistance or constant-current mode. The app deliberately
        never switches modes -- flipping a running TEC's control mode could jolt
        a laser -- so the UI disables the field instead.
        """
        return self.mode == "T"

    def age(self, now: float) -> float:
        return max(0.0, now - self.t_mono)

    def is_stale(self, now: float, threshold_s: float = STALE_HARD_S) -> bool:
        return self.age(now) > threshold_s


@dataclass(frozen=True)
class LaserState:
    """One laser current channel. Currents are mA unless the device says A."""

    current_ma: float | None = None
    setpoint_ma: float | None = None
    volt_v: float | None = None
    output_on: bool | None = None
    mode: str | None = None
    limit_ma: float | None = None
    units: str = "mA"
    t_mono: float = 0.0

    @property
    def delta_ma(self) -> float | None:
        if self.current_ma is None or self.setpoint_ma is None:
            return None
        return self.current_ma - self.setpoint_ma

    @property
    def settled(self) -> bool:
        delta = self.delta_ma
        return delta is not None and abs(delta) <= SETTLE_TOLERANCE_MA

    @property
    def controllable(self) -> bool:
        """Constant-current modes only; photodiode modes are not ours to drive."""
        return self.mode in ("ILBW", "IHBW")

    def age(self, now: float) -> float:
        return max(0.0, now - self.t_mono)

    def is_stale(self, now: float, threshold_s: float = STALE_HARD_S) -> bool:
        return self.age(now) > threshold_s


@dataclass(frozen=True)
class DeviceSnapshot:
    """Everything the UI knows about one physical instrument at one instant."""

    device_id: str
    port: str = ""
    connection: ConnectionState = ConnectionState.DISCONNECTED
    idn: IdnInfo | None = None
    tec: TecState | None = None
    laser: LaserState | None = None
    last_error: str = ""
    t_mono: float = 0.0
    seq: int = 0

    @property
    def caps(self) -> Capabilities:
        return self.idn.caps if self.idn is not None else CAPS_NONE

    @property
    def model(self) -> str:
        return self.idn.label if self.idn is not None else ""

    @property
    def serial(self) -> str:
        return self.idn.serial if self.idn is not None else ""

    @property
    def is_usable(self) -> bool:
        return self.connection.is_usable

    def age(self, now: float) -> float:
        return max(0.0, now - self.t_mono)


@dataclass(frozen=True)
class CommandAck:
    """Result of one command. Every command gets exactly one of these.

    ``confirmed`` False with ``ok`` True means the command went out but the
    readback disagreed. ``ok`` False means we could not establish anything --
    the write may still have landed, which matters when restoring a setpoint.
    """

    device_id: str
    tag: str
    value: float | bool | None = None
    ok: bool = True
    confirmed: bool = True
    actual: float | bool | None = None
    message: str = ""


# Wire-console line kinds. Kept as short sigils because the console renders them
# verbatim: at a glance the shape of the left-hand column tells you what
# happened, without depending on colour.
WIRE_TX = ">>"  # a command leaving for the instrument
WIRE_RX = "<<"  # a reply arriving
WIRE_LINK = "--"  # a connection-state transition
WIRE_ERROR = "!!"  # a transport failure or an instrument error string
WIRE_OK = "ok"  # a command confirmed by readback
WIRE_BAD = "no"  # a command that went out but was not confirmed


@dataclass(frozen=True)
class WireEvent:
    """One line for the wire console.

    ``when`` is stamped where the event happens, not where it is displayed. The
    hop to the GUI thread is a queued signal, so under exactly the load you
    would be debugging it can be delivered late -- and a console whose
    timestamps drift when things get busy is worse than no console at all.
    """

    port: str
    device_id: str
    direction: str  # one of the WIRE_* sigils above
    text: str
    when: float = 0.0

    @property
    def is_query(self) -> bool:
        """A read, as opposed to something that changes the instrument."""
        return self.direction == WIRE_TX and self.text.rstrip().endswith("?")

    @property
    def is_poll_traffic(self) -> bool:
        """Routine chatter: queries and their replies.

        This is what the console hides by default. Roughly 20 lines a second
        per device, which would bury the handful of lines that actually matter.
        """
        return self.direction == WIRE_RX or self.is_query

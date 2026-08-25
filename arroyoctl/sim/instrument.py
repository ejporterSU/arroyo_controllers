"""A simulated Arroyo instrument: SCPI state machine plus thermal/laser physics.

Pure Python -- no Qt, no serial, no threads. Time is supplied by the caller, so
the physics can be stepped instantly in tests and in real time in the GUI.

The thermal model matters more than it looks. A setpoint that snaps instantly to
its target would make the settling indicators, the delta chip, and the whole
reinjection-locking ramp untestable offline. A first-order lag with realistic
noise makes them behave the way they will in the lab.
"""

from __future__ import annotations

import math
import random
import re
from dataclasses import dataclass

from .. import scpi


@dataclass
class SimLimits:
    """Instrument limits, as reported by ``TEC:LIM:*?`` / ``LAS:LIM:LDI?``."""

    t_high_c: float = 45.0
    t_low_c: float = 5.0
    ite_a: float = 4.0
    ldi_ma: float = 250.0


@dataclass
class SimFaults:
    """Link-level fault injection. Applied by SimSerial, not by the physics.

    These exist to exercise the transport's recovery paths, which are the ones
    that will actually break in the lab and the ones the vendor library got
    wrong. ``late_reply_prob`` is the important one: it produces a reply that
    arrives *after* our read timeout, which is exactly the condition that
    permanently desynchronizes a naive implementation.
    """

    latency_s: float = 0.012
    latency_jitter_s: float = 0.004
    drop_reply_prob: float = 0.0
    garbage_prob: float = 0.0
    truncate_prob: float = 0.0
    slow_reply_prob: float = 0.0
    slow_reply_s: float = 0.40
    late_reply_prob: float = 0.0
    late_reply_s: float = 0.60
    raise_prob: float = 0.0

    # Counted, deterministic variants. The probabilistic knobs above are for
    # soaking the GUI; these are for tests that must pin down exactly which
    # reply misbehaves -- particularly the late reply, whose whole significance
    # is what happens to the *next* command.
    drop_next: int = 0
    late_next: int = 0
    raise_next: int = 0


@dataclass
class SimPhysics:
    """Tunable model constants."""

    tau_s: float = 8.0  # closed-loop thermal time constant
    tau_ambient_s: float = 120.0  # open-loop drift toward ambient
    ambient_c: float = 22.0
    noise_c: float = 0.003
    ite_gain_a_per_c: float = 1.6  # TEC drive per degree of error
    thermal_resistance_v_per_a: float = 2.4
    laser_tau_s: float = 0.05
    laser_noise_frac: float = 0.001


class ArroyoSim:
    """One simulated instrument.

    ``model`` drives both the ``*IDN?`` reply and which subsystems exist, so a
    roster of TEC-only, current-only, and combo units can be built by model
    string alone -- which is how device detection gets tested for every
    topology without hardware.
    """

    def __init__(
        self,
        model: str = "6305 ComboSource",
        serial: str = "SIM-0001",
        firmware: str = "3.02",
        vendor: str = "Arroyo Instruments",
        *,
        limits: SimLimits | None = None,
        physics: SimPhysics | None = None,
        faults: SimFaults | None = None,
        setpoint_c: float = 24.0,
        setpoint_ma: float = 100.0,
        temp_c: float | None = None,
        rng: random.Random | None = None,
        now: float = 0.0,
    ) -> None:
        self.model = model
        # What goes on the wire. Real instruments report a bare part number
        # ("4205-DR"), not the marketing name, so the descriptive `model` stays
        # for this simulator's own capability logic and only this is sent.
        self.model_number = model.split()[0] if model.split() else model
        self.serial = serial
        self.firmware = firmware
        self.vendor = vendor
        self.limits = limits or SimLimits()
        self.physics = physics or SimPhysics()
        self.faults = faults or SimFaults()
        self._rng = rng or random.Random(0xA770)

        self.caps, _family, _source = scpi.caps_from_model(model)

        # TEC state
        self.tec_setpoint_c = setpoint_c
        self.tec_temp_c = self.physics.ambient_c if temp_c is None else temp_c
        self.tec_output = False
        self.tec_mode = "T"
        self.tec_ite_a = 0.0
        self.tec_ite_setpoint_a = 0.0

        # Laser state
        self.las_setpoint_ma = setpoint_ma
        self.las_current_ma = 0.0
        self.las_output = False
        self.las_mode = "ILBW"

        self.errors: list[str] = []
        self.beeps = 0
        self.commands_seen: list[str] = []
        self._t_last = now
        self._t_start = now
        # "Unplugged" lives on the instrument, not on the port object, so a
        # forced disconnect survives the transport closing and reopening the
        # port -- otherwise reconnect would appear to succeed immediately.
        self._offline_until = float("-inf")

    # ------------------------------------------------------------------
    # Physics
    # ------------------------------------------------------------------

    def advance(self, now: float) -> None:
        """Step the model forward to ``now``. Idempotent for a repeated time."""
        dt = now - self._t_last
        if dt <= 0:
            return
        self._t_last = now
        phys = self.physics

        if self.caps.tec:
            if self.tec_output:
                # Exact first-order step, so a large dt stays stable instead of
                # overshooting the way an Euler step would.
                alpha = 1.0 - math.exp(-dt / max(phys.tau_s, 1e-6))
                error = self.tec_setpoint_c - self.tec_temp_c
                self.tec_temp_c += error * alpha
                drive = phys.ite_gain_a_per_c * (self.tec_setpoint_c - self.tec_temp_c)
                self.tec_ite_a = max(-self.limits.ite_a, min(self.limits.ite_a, drive))
            else:
                alpha = 1.0 - math.exp(-dt / max(phys.tau_ambient_s, 1e-6))
                self.tec_temp_c += (phys.ambient_c - self.tec_temp_c) * alpha
                self.tec_ite_a = 0.0

        if self.caps.laser:
            target = self.las_setpoint_ma if self.las_output else 0.0
            alpha = 1.0 - math.exp(-dt / max(phys.laser_tau_s, 1e-6))
            self.las_current_ma += (target - self.las_current_ma) * alpha

    def _noisy_temp(self) -> float:
        # Noise is applied at read time, not stored, so the state does not
        # random-walk away from the physical solution over a long session.
        return self.tec_temp_c + self._rng.gauss(0.0, self.physics.noise_c)

    def _noisy_current(self) -> float:
        if self.las_current_ma <= 0.0:
            return 0.0
        sigma = self.las_current_ma * self.physics.laser_noise_frac
        return max(0.0, self.las_current_ma + self._rng.gauss(0.0, sigma))

    def _laser_voltage(self) -> float:
        if not self.las_output or self.las_current_ma <= 0.0:
            return 0.0
        return 1.5 + 0.002 * self.las_current_ma

    def _tec_voltage(self) -> float:
        return self.tec_ite_a * self.physics.thermal_resistance_v_per_a

    # ------------------------------------------------------------------
    # Operator controls, for the sim dock
    # ------------------------------------------------------------------

    def trip_high_limit(self) -> None:
        """Force a limit trip: output off with a queued error, as hardware does."""
        self.tec_temp_c = self.limits.t_high_c + 0.5
        self.tec_output = False
        self.errors.append("E502 TEC high temperature limit")

    def set_ambient(self, celsius: float) -> None:
        self.physics.ambient_c = celsius

    def force_offline(self, now: float, duration_s: float = 10.0) -> None:
        """Simulate an unplugged cable for ``duration_s``."""
        self._offline_until = now + duration_s

    def bring_online(self) -> None:
        self._offline_until = float("-inf")

    def is_offline(self, now: float) -> bool:
        return now < self._offline_until

    # ------------------------------------------------------------------
    # SCPI dispatch
    # ------------------------------------------------------------------

    def handle_line(self, line: str, now: float) -> str | None:
        """Handle one command line. Returns the reply, or None for no reply.

        Unknown commands, and commands addressed to a subsystem this model does
        not have, queue an error and return None -- which is what makes both the
        capability probe and the transport's timeout paths testable.
        """
        self.advance(now)
        command = line.strip()
        if not command:
            return None
        self.commands_seen.append(command)
        upper = command.upper()

        # Common commands, present on every model.
        if upper == "*IDN?":
            # The documented format, which is what real hardware returns:
            #   Arroyo Model SN Ver Build      e.g. Arroyo 4205-DR 230423052 v2.21 253
            # This used to answer with the comma-separated ILX-compatible shape,
            # which no Arroyo actually sends -- and because every test ran against
            # that, a parse bug that emptied the serial on real hardware was
            # invisible here for the life of the project.
            return f"Arroyo {self.model_number} {self.serial} {self.firmware} 253"
        if upper == "SN?":
            return self.serial
        if upper == "VER?":
            return self.firmware
        if upper == "EQUIP?" or upper == "EQUIPMENT?":
            return self.model_number
        if upper == "LOCAL":
            # Hands the front panel back. Nothing to model beyond accepting it:
            # this simulator has no front panel to unlock.
            return None
        if upper == "ERRSTR?":
            queued, self.errors = self.errors, []
            return ",".join(queued) if queued else "0"
        if upper == "ERR?":
            queued, self.errors = self.errors, []
            codes = [self._error_code(text) for text in queued]
            return ",".join(codes) if codes else "0"
        if upper == "BEEP 1":
            self.beeps += 1
            return None
        if upper == "TIME?":
            elapsed = int(now - self._t_start)
            return f"{elapsed // 3600:02d}:{(elapsed // 60) % 60:02d}:{elapsed % 60:02d}"

        if upper.startswith("TEC:"):
            if not self.caps.tec:
                self.errors.append("E101 TEC subsystem not present")
                return None
            return self._handle_tec(upper)

        if upper.startswith("LAS:"):
            if not self.caps.laser:
                self.errors.append("E101 laser subsystem not present")
                return None
            return self._handle_laser(upper)

        self.errors.append(f"E100 unrecognized command: {command}")
        return None

    @staticmethod
    def _error_code(text: str) -> str:
        match = re.match(r"^E(\d+)", text)
        return match.group(1) if match else "999"

    # -- TEC ------------------------------------------------------------

    _TEC_WRITE_T = re.compile(r"^TEC:T\s+([-+]?[0-9]*\.?[0-9]+)$")
    _TEC_WRITE_OUT = re.compile(r"^TEC:OUT\s+([01])(?:\.0+)?$")
    _TEC_WRITE_ITE = re.compile(r"^TEC:ITE\s+([-+]?[0-9]*\.?[0-9]+)$")
    _TEC_WRITE_MODE = re.compile(r"^TEC:MODE:(T|R|ITE)$")

    def _handle_tec(self, upper: str) -> str | None:
        if upper == "TEC:T?":
            return f"{self._noisy_temp():.3f}"
        if upper == "TEC:SET:T?":
            return f"{self.tec_setpoint_c:.3f}"
        if upper == "TEC:MODE?":
            return self.tec_mode
        if upper == "TEC:OUT?":
            return "1" if self.tec_output else "0"
        if upper == "TEC:ITE?":
            return f"{self.tec_ite_a:.3f}"
        if upper == "TEC:SET:ITE?":
            return f"{self.tec_ite_setpoint_a:.3f}"
        if upper == "TEC:V?":
            return f"{self._tec_voltage():.3f}"
        if upper == "TEC:R?":
            return f"{10.0 - 0.04 * self.tec_temp_c:.3f}"
        if upper == "TEC:LIM:THI?":
            return f"{self.limits.t_high_c:.3f}"
        if upper == "TEC:LIM:TLO?":
            return f"{self.limits.t_low_c:.3f}"
        if upper == "TEC:LIM:ITE?":
            return f"{self.limits.ite_a:.3f}"

        match = self._TEC_WRITE_T.match(upper)
        if match:
            value = float(match.group(1))
            if value > self.limits.t_high_c or value < self.limits.t_low_c:
                # Refuse, do not clamp. A silently clamped setpoint would make
                # the caller believe a ramp reached a temperature it never did.
                self.errors.append("E205 temperature setpoint out of range")
                return None
            self.tec_setpoint_c = value
            return None

        match = self._TEC_WRITE_OUT.match(upper)
        if match:
            self.tec_output = match.group(1) == "1"
            return None

        match = self._TEC_WRITE_ITE.match(upper)
        if match:
            value = float(match.group(1))
            if abs(value) > self.limits.ite_a:
                self.errors.append("E205 TEC current setpoint out of range")
                return None
            self.tec_ite_setpoint_a = value
            return None

        match = self._TEC_WRITE_MODE.match(upper)
        if match:
            self.tec_mode = match.group(1)
            return None

        self.errors.append(f"E100 unrecognized TEC command: {upper}")
        return None

    # -- Laser ----------------------------------------------------------

    _LAS_WRITE_LDI = re.compile(r"^LAS:LDI\s+([-+]?[0-9]*\.?[0-9]+)$")
    _LAS_WRITE_OUT = re.compile(r"^LAS:OUT\s+([01])(?:\.0+)?$")
    _LAS_WRITE_MODE = re.compile(r"^LAS:MODE:(ILBW|IHBW|MDP|MDI)$")

    def _handle_laser(self, upper: str) -> str | None:
        if upper == "LAS:LDI?":
            return f"{self._noisy_current():.2f}"
        if upper == "LAS:SET:LDI?":
            return f"{self.las_setpoint_ma:.2f}"
        if upper == "LAS:LDV?":
            return f"{self._laser_voltage():.3f}"
        if upper == "LAS:MODE?":
            return self.las_mode
        if upper == "LAS:OUT?":
            return "1" if self.las_output else "0"
        if upper == "LAS:LIM:LDI?":
            return f"{self.limits.ldi_ma:.2f}"

        match = self._LAS_WRITE_LDI.match(upper)
        if match:
            value = float(match.group(1))
            if value < 0.0 or value > self.limits.ldi_ma:
                self.errors.append("E205 laser current setpoint out of range")
                return None
            self.las_setpoint_ma = value
            return None

        match = self._LAS_WRITE_OUT.match(upper)
        if match:
            self.las_output = match.group(1) == "1"
            return None

        match = self._LAS_WRITE_MODE.match(upper)
        if match:
            self.las_mode = match.group(1)
            return None

        self.errors.append(f"E100 unrecognized laser command: {upper}")
        return None

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<ArroyoSim {self.model} {self.serial} caps={self.caps.describe()}>"

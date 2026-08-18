"""Arroyo SCPI command strings and reply parsers.

Pure: no serial, no Qt, no I/O. Everything this app can say to an instrument is
declared here, so the whole command surface is auditable by reading one file.

SAFETY BY OMISSION
------------------
There are deliberately NO builders for PID, autotune, fan, tolerance, sensor
constants, limits, or control mode. Those are configured on the hardware front
panel. The absence of the function is the safety mechanism: you can verify that
this application cannot change your PID loop by reading this module.

Command vocabulary cross-checked against the vendor library at
``arroyo_tec/serial_interface.py`` (Arroyo Instruments / K. R. Williamson, MIT).
No vendor code is used.

Watch the read/write asymmetry, which is easy to get backwards:

    TEC:T <v>       writes the temperature setpoint
    TEC:T?          reads the MEASURED temperature
    TEC:SET:T?      reads the SETPOINT

    LAS:LDI <v>     writes the current setpoint
    LAS:LDI?        reads the MEASURED current
    LAS:SET:LDI?    reads the SETPOINT
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace

# --------------------------------------------------------------------------
# Serial link parameters
# --------------------------------------------------------------------------

BAUD = 38400
TERMINATOR = b"\r\n"

# --------------------------------------------------------------------------
# Common
# --------------------------------------------------------------------------

IDN = "*IDN?"
ERRSTR = "ERRSTR?"
BEEP = "BEEP 1"
RUN_TIME = "TIME?"

# --------------------------------------------------------------------------
# TEC subsystem
# --------------------------------------------------------------------------

TEC_T_MEAS = "TEC:T?"  # measured temperature, degC
TEC_T_SET_Q = "TEC:SET:T?"  # temperature setpoint, degC
TEC_MODE_Q = "TEC:MODE?"  # "T" | "R" | "ITE"
TEC_OUT_Q = "TEC:OUT?"  # 0 | 1
TEC_ITE_MEAS = "TEC:ITE?"  # measured TEC current, A
TEC_ITE_SET_Q = "TEC:SET:ITE?"  # TEC current setpoint, A
TEC_V_MEAS = "TEC:V?"  # measured TEC voltage, V
TEC_LIM_THI_Q = "TEC:LIM:THI?"  # high temperature limit, degC
TEC_LIM_TLO_Q = "TEC:LIM:TLO?"  # low temperature limit, degC
TEC_LIM_ITE_Q = "TEC:LIM:ITE?"  # TEC current limit, A

TEC_MODES = ("T", "R", "ITE")


def tec_set_temp(celsius: float) -> str:
    """Command to write the TEC temperature setpoint.

    Three decimals, not two. Most units have 0.01 C setpoint resolution and will
    round the third digit away -- but ``TEC:SET:T?`` reports three decimals, so a
    setpoint dialled in on the front panel can carry one. Formatting to two
    decimals would make it impossible to write back a value we had just read,
    which is exactly what the ramp has to do to restore a base setpoint. Sending
    more precision than the instrument keeps is harmless; the readback tells us
    what it actually holds.
    """
    return f"TEC:T {celsius:.3f}"


def tec_set_output(on: bool) -> str:
    """Command to enable (1) or disable (0) the TEC output."""
    return f"TEC:OUT {1 if on else 0}"


# --------------------------------------------------------------------------
# Laser subsystem
# --------------------------------------------------------------------------

LAS_LDI_MEAS = "LAS:LDI?"  # measured laser current, mA
LAS_LDI_SET_Q = "LAS:SET:LDI?"  # laser current setpoint, mA
LAS_LDV_MEAS = "LAS:LDV?"  # measured forward voltage, V
LAS_MODE_Q = "LAS:MODE?"  # "ILBW" | "IHBW" | "MDP" | "MDI"
LAS_OUT_Q = "LAS:OUT?"  # 0 | 1
LAS_LIM_LDI_Q = "LAS:LIM:LDI?"  # laser current limit, mA

LAS_MODES = ("ILBW", "IHBW", "MDP", "MDI")
LAS_CONSTANT_CURRENT_MODES = ("ILBW", "IHBW")


def las_set_current(milliamps: float) -> str:
    """Command to write the laser current setpoint."""
    return f"LAS:LDI {milliamps:.2f}"


def las_set_output(on: bool) -> str:
    """Command to enable (1) or disable (0) the laser output."""
    return f"LAS:OUT {1 if on else 0}"


# Tolerances used to confirm a write by readback. Float equality on a parsed
# decimal string is unreliable -- the vendor library uses ``==`` and so reports
# spurious failures -- and the instrument may round our third decimal away, so
# the temperature tolerance is set just above half of one 0.01 C step.
TEMP_TOLERANCE_C = 0.0051
CURRENT_TOLERANCE_MA = 0.05

# Decimals the instrument is assumed to keep. Used when rounding a committed
# setpoint so nudges land on predictable values.
TEMP_DECIMALS = 3
CURRENT_DECIMALS = 2


# --------------------------------------------------------------------------
# Reply parsing
# --------------------------------------------------------------------------

# Arroyo replies are single-line ASCII. Parsers return None rather than raising
# so that a garbled reply leaves the corresponding telemetry field unset
# ("not known") instead of tearing down a poll round. Callers log the None.


def parse_float(reply: str | None) -> float | None:
    """Parse a single float reply. None if absent, empty, or not a number."""
    if reply is None:
        return None
    text = reply.strip()
    if not text:
        return None
    # A multi-value reply arriving where a scalar was expected means we are out
    # of step with the instrument; refuse it rather than silently using field 0.
    if "," in text:
        return None
    try:
        value = float(text)
    except ValueError:
        return None
    # Reject NaN/inf: they would poison comparisons and clamping downstream.
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return value


def parse_floats(reply: str | None) -> list[float] | None:
    """Parse a comma-separated float reply, e.g. ``TEC:PID?``. None on failure."""
    if reply is None:
        return None
    text = reply.strip()
    if not text:
        return None
    out: list[float] = []
    for field in text.split(","):
        value = parse_float(field)
        if value is None:
            return None
        out.append(value)
    return out


def parse_bool(reply: str | None) -> bool | None:
    """Parse an output-state reply (``0``/``1``). None on failure.

    Accepts the float spellings some firmware returns ("1.0").
    """
    value = parse_float(reply)
    if value is None:
        return None
    return value != 0.0


def parse_mode(reply: str | None, allowed: tuple[str, ...]) -> str | None:
    """Parse a mode reply, upper-cased and validated against ``allowed``."""
    if reply is None:
        return None
    text = reply.strip().upper()
    if not text:
        return None
    return text if text in allowed else None


def parse_errstr(reply: str | None) -> list[str]:
    """Parse an ``ERRSTR?`` reply into a list of error strings.

    A clean queue answers ``0`` (or nothing at all). Reading ERRSTR? also
    clears the instrument's error queue, so this doubles as the error drain.
    """
    if reply is None:
        return []
    text = reply.strip()
    if not text or text == "0":
        return []
    return [field.strip() for field in text.split(",") if field.strip()]


# --------------------------------------------------------------------------
# Identity and capability detection
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Capabilities:
    """Which subsystems an instrument implements."""

    tec: bool = False
    laser: bool = False

    @property
    def is_combo(self) -> bool:
        return self.tec and self.laser

    @property
    def any(self) -> bool:
        return self.tec or self.laser

    def describe(self) -> str:
        if self.is_combo:
            return "combo"
        if self.tec:
            return "tec"
        if self.laser:
            return "current"
        return "none"


CAPS_NONE = Capabilities()
CAPS_TEC = Capabilities(tec=True)
CAPS_LASER = Capabilities(laser=True)
CAPS_COMBO = Capabilities(tec=True, laser=True)

# Keyword match on the model description. Order matters: "ComboSource" would
# also match a bare "TEC"/"LASER" test, so the combined families come first.
_FAMILY_KEYWORDS: tuple[tuple[str, str, Capabilities], ...] = (
    ("COMBOSOURCE", "ComboSource", CAPS_COMBO),
    ("COMBOPAK", "ComboPak", CAPS_COMBO),
    ("COMBO", "Combo", CAPS_COMBO),
    ("LASERSOURCE", "LaserSource", CAPS_LASER),
    ("LASERPAK", "LaserPak", CAPS_LASER),
    ("LASER", "Laser", CAPS_LASER),
    ("TECSOURCE", "TECSource", CAPS_TEC),
    ("TECPAK", "TECPak", CAPS_TEC),
    ("TEC", "TEC", CAPS_TEC),
)

# Secondary hint from the model number, used only when the description keyword
# is unrecognized. Checked longest-prefix-first. NOT verified against real
# hardware -- the capability probe overrides this, and it is config-overridable.
_MODEL_PREFIX_CAPS: tuple[tuple[str, Capabilities], ...] = (
    ("48", CAPS_LASER),  # LaserPak
    ("58", CAPS_TEC),  # TECPak
    ("68", CAPS_COMBO),  # ComboPak
    ("4", CAPS_LASER),  # 4200/4300 LaserSource
    ("5", CAPS_TEC),  # 5300 TECSource
    ("6", CAPS_COMBO),  # 6300 ComboSource
)

VENDOR_TOKEN = "ARROYO"


@dataclass(frozen=True)
class IdnInfo:
    """Parsed ``*IDN?`` reply."""

    raw: str
    vendor: str = ""
    model_raw: str = ""
    serial: str = ""
    firmware: str = ""
    model_number: str = ""
    family: str = "unknown"
    caps: Capabilities = CAPS_NONE
    caps_source: str = "idn"  # "idn" | "prefix" | "probe" | "config"

    @property
    def is_arroyo(self) -> bool:
        return VENDOR_TOKEN in self.vendor.upper()

    @property
    def label(self) -> str:
        """Short display label, e.g. ``6305``. Falls back to the raw model."""
        return self.model_number or self.model_raw or "unknown"

    def with_caps(self, caps: Capabilities, source: str) -> "IdnInfo":
        return replace(self, caps=caps, caps_source=source)


_LEADING_DIGITS = re.compile(r"^(\d+)")


def _model_number(model_raw: str) -> str:
    """Extract the model designator, e.g. ``5305`` or ``585-05-12``."""
    token = model_raw.strip().split()
    if not token:
        return ""
    first = token[0]
    # Keep it only if it actually starts with a digit; otherwise the
    # description had no leading part number.
    return first if _LEADING_DIGITS.match(first) else ""


def caps_from_model(model_raw: str) -> tuple[Capabilities, str, str]:
    """Infer capabilities from the model description.

    Returns ``(caps, family, source)`` where source is ``"idn"`` when a family
    keyword matched, ``"prefix"`` when only the model number was usable, or
    ``"unknown"`` when neither worked (leaving the probe to decide).
    """
    upper = model_raw.upper().replace(" ", "")
    for keyword, family, caps in _FAMILY_KEYWORDS:
        if keyword in upper:
            return caps, family, "idn"

    number = _model_number(model_raw)
    digits_match = _LEADING_DIGITS.match(number)
    if digits_match:
        digits = digits_match.group(1)
        for prefix, caps in _MODEL_PREFIX_CAPS:
            if digits.startswith(prefix):
                return caps, "unknown", "prefix"

    return CAPS_NONE, "unknown", "unknown"


def parse_idn(reply: str | None) -> IdnInfo | None:
    """Parse ``*IDN?``.

    Expected shape::

        Arroyo Instruments,5305 TECSource,serialnumber,firmwareversion

    Tolerates missing trailing fields and extra fields. Returns None only when
    there is nothing usable at all; the caller decides whether a non-Arroyo
    reply disqualifies the port.
    """
    if reply is None:
        return None
    raw = reply.strip()
    if not raw:
        return None

    fields = [field.strip() for field in raw.split(",")]
    vendor = fields[0] if len(fields) > 0 else ""
    model_raw = fields[1] if len(fields) > 1 else ""
    serial = fields[2] if len(fields) > 2 else ""
    firmware = fields[3] if len(fields) > 3 else ""

    # Some replies put vendor and model in one field ("Arroyo 5305 TECSource").
    # If there is no comma at all, try to split the vendor prefix off.
    if len(fields) == 1 and VENDOR_TOKEN in vendor.upper():
        words = vendor.split()
        for index, word in enumerate(words):
            if _LEADING_DIGITS.match(word):
                vendor = " ".join(words[:index])
                model_raw = " ".join(words[index:])
                break

    caps, family, source = caps_from_model(model_raw)
    return IdnInfo(
        raw=raw,
        vendor=vendor,
        model_raw=model_raw,
        serial=serial,
        firmware=firmware,
        model_number=_model_number(model_raw),
        family=family,
        caps=caps,
        caps_source=source,
    )

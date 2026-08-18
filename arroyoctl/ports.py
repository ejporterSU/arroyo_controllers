"""Serial port enumeration, candidate filtering, and the real port factory.

The port factory is the seam the simulator substitutes at: both
:func:`real_port_factory` and ``SimRegistry.port_factory`` take the same
arguments and return the same duck type, so nothing above this layer knows
whether it is talking to hardware.
"""

from __future__ import annotations

from typing import Iterable, Protocol, runtime_checkable

import serial
import serial.tools.list_ports as list_ports

from . import scpi

# FTDI's vendor ID. Arroyo units present as FTDI USB-serial bridges, which is
# why the vendor library's "USB Serial Port" description match works on
# Windows -- that string is the FTDI driver's name, not anything Arroyo-specific.
FTDI_VID = 0x0403

DEFAULT_SCAN_VIDS: tuple[int, ...] = (FTDI_VID,)
DEFAULT_SCAN_PATTERNS: tuple[str, ...] = ("USB Serial Port", "Arroyo", "FTDI")


@runtime_checkable
class SerialLike(Protocol):
    """The subset of ``serial.Serial`` the transport uses."""

    timeout: float | None

    @property
    def is_open(self) -> bool: ...

    @property
    def in_waiting(self) -> int: ...

    def write(self, data: bytes) -> int | None: ...

    def read(self, size: int = 1) -> bytes: ...

    def read_until(self, expected: bytes = b"\n", size: int | None = None) -> bytes: ...

    def reset_input_buffer(self) -> None: ...

    def reset_output_buffer(self) -> None: ...

    def close(self) -> None: ...


def real_port_factory(
    port: str,
    *,
    baudrate: int = scpi.BAUD,
    timeout: float | None = 0.25,
    write_timeout: float | None = 0.5,
    **_ignored: object,
) -> serial.Serial:
    """Open a real serial port with Arroyo's link settings.

    Flow control is stated explicitly rather than left to pyserial's defaults:
    Arroyo uses none, and an unexpected driver default is the kind of thing that
    makes an instrument mysteriously mute.
    """
    return serial.Serial(
        port=port,
        baudrate=baudrate,
        parity=serial.PARITY_NONE,
        stopbits=serial.STOPBITS_ONE,
        bytesize=serial.EIGHTBITS,
        timeout=timeout,
        write_timeout=write_timeout,
        xonxoff=False,
        rtscts=False,
        dsrdtr=False,
    )


def list_real_comports() -> list:
    """Enumerate real serial ports. Separate function so tests can substitute."""
    return list(list_ports.comports())


def is_candidate(
    info,
    *,
    vids: Iterable[int] = DEFAULT_SCAN_VIDS,
    patterns: Iterable[str] = DEFAULT_SCAN_PATTERNS,
    explicit_ports: Iterable[str] = (),
) -> bool:
    """Should this port be probed with ``*IDN?``?

    Deliberately broader than the vendor library's single description match: a
    user-renamed port, or one whose driver reports a different description,
    would otherwise be invisible. Being generous here is safe because every
    candidate still has to answer ``*IDN?`` as an Arroyo before it is accepted.
    """
    device = getattr(info, "device", "") or ""
    if device in set(explicit_ports):
        return True

    wanted_vids = set(vids)
    vid = getattr(info, "vid", None)
    if vid is not None and vid in wanted_vids:
        return True

    haystack = " ".join(
        str(getattr(info, attribute, "") or "")
        for attribute in ("description", "manufacturer", "product", "hwid")
    ).lower()

    # Some platforms leave `vid` unset but still spell it out in the hwid
    # string, e.g. "USB VID:PID=0403:6001".
    if any(f"vid:pid={wanted:04x}" in haystack for wanted in wanted_vids):
        return True

    return any(pattern.lower() in haystack for pattern in patterns)


def candidate_ports(
    infos: Iterable,
    *,
    vids: Iterable[int] = DEFAULT_SCAN_VIDS,
    patterns: Iterable[str] = DEFAULT_SCAN_PATTERNS,
    explicit_ports: Iterable[str] = (),
    exclude: Iterable[str] = (),
) -> list:
    """Filter a port list down to plausible Arroyo candidates."""
    excluded = set(exclude)
    return [
        info
        for info in infos
        if getattr(info, "device", "") not in excluded
        and is_candidate(info, vids=vids, patterns=patterns, explicit_ports=explicit_ports)
    ]


def parse_vid(value: int | str) -> int:
    """Parse a VID from config, which stores them as strings like ``"0x0403"``."""
    if isinstance(value, int):
        return value
    text = str(value).strip().lower()
    return int(text, 16) if text.startswith("0x") else int(text, 10)

"""Serial transport: framing, timeouts, retry, and desync recovery.

This module exists because the vendor library's transport cannot be repaired by
wrapping it. Three things here are the whole point:

1. **Read until the terminator, with a timeout.** The vendor writes, sleeps a
   fixed 0.1 s, then reads 256 bytes from a port opened with ``timeout=0``
   (non-blocking). That is a race: the FTDI VCP latency timer alone is 16 ms by
   default and USB/thread jitter adds more, so 100 ms usually wins -- and when
   it loses you get ``''`` and a ValueError from ``float('')``. Reading until
   ``\\r\\n`` returns in 15-30 ms *and* can tell a complete reply from a
   truncated one.

2. **Drain before every write.** After any timeout the vendor library is
   permanently desynchronized: the late reply sits in the input buffer and is
   returned as the *next* command's answer, forever, silently, showing
   plausible wrong numbers. Checking ``in_waiting`` before each write costs one
   syscall and makes the link self-heal.

3. **Verify writes by readback with a tolerance**, not by ``==`` on a parsed
   decimal string.

No Qt here: this layer is exercised directly by the tests against the simulator.
"""

from __future__ import annotations

import logging
import time
from collections import deque
from statistics import median

from serial import SerialException

from . import scpi
from .ports import SerialLike

log = logging.getLogger(__name__)
wire_log = logging.getLogger("arroyoctl.wire")


class TransportError(Exception):
    """Base class for every transport failure."""


class TransportClosed(TransportError):
    """The port is not open."""


class TransportTimeout(TransportError):
    """No complete reply arrived within the read timeout."""


class TransportPortInUse(TransportError):
    """The OS refused the port, almost always because another process holds it."""


class TransportIOError(TransportError):
    """The underlying port raised: unplugged cable, driver fault, closed handle."""


def _is_permission_error(exc: BaseException) -> bool:
    if isinstance(exc, PermissionError) or isinstance(exc.__cause__, PermissionError):
        return True
    text = str(exc).lower()
    return "access is denied" in text or "permission" in text


class SerialTransport:
    """A synchronous, single-threaded request/response link to one instrument.

    Not thread-safe by design: each instance is owned by exactly one
    :class:`~arroyoctl.ioworker.DeviceWorker` running on its own thread, so
    serialization is structural and no locks are needed anywhere in the app.
    """

    def __init__(
        self,
        factory,
        port: str,
        *,
        baud: int = scpi.BAUD,
        read_timeout: float = 0.25,
        write_timeout: float = 0.5,
        retries: int = 1,
        clock=time.monotonic,
        log_wire: bool = False,
    ) -> None:
        self._factory = factory
        self.port = port
        self.baud = baud
        self.read_timeout = read_timeout
        self.write_timeout = write_timeout
        self.retries = max(0, retries)
        self._clock = clock
        self._log_wire = log_wire

        self._ser: SerialLike | None = None
        self.consecutive_failures = 0
        self.desyncs = 0
        self.retried = 0
        self.latencies: deque[float] = deque(maxlen=200)

    # ------------------------------------------------------------------
    # Connection
    # ------------------------------------------------------------------

    @property
    def is_open(self) -> bool:
        return self._ser is not None and bool(self._ser.is_open)

    def open(self) -> None:
        """Open the port. Idempotent."""
        if self.is_open:
            return
        try:
            self._ser = self._factory(
                self.port,
                baudrate=self.baud,
                timeout=self.read_timeout,
                write_timeout=self.write_timeout,
            )
        except SerialException as exc:
            self._ser = None
            if _is_permission_error(exc):
                raise TransportPortInUse(
                    f"{self.port} is in use -- is Arroyo's own application running?"
                ) from exc
            raise TransportIOError(f"could not open {self.port}: {exc}") from exc
        except OSError as exc:
            self._ser = None
            if _is_permission_error(exc):
                raise TransportPortInUse(
                    f"{self.port} is in use -- is Arroyo's own application running?"
                ) from exc
            raise TransportIOError(f"could not open {self.port}: {exc}") from exc

        # A freshly opened FTDI port can hold bytes from whatever spoke to the
        # instrument last. The vendor library's __init__ actually leaves an
        # unread *IDN? reply here, which corrupts its own first command.
        try:
            self._ser.reset_input_buffer()
            self._ser.reset_output_buffer()
        except SerialException:  # pragma: no cover - driver dependent
            pass
        self.consecutive_failures = 0
        log.debug("opened %s at %d baud", self.port, self.baud)

    def close(self) -> None:
        """Close the port. Idempotent and never raises."""
        port, self._ser = self._ser, None
        if port is None:
            return
        try:
            port.close()
        except Exception:  # pragma: no cover - closing must never propagate
            log.debug("error closing %s", self.port, exc_info=True)

    # ------------------------------------------------------------------
    # Transactions
    # ------------------------------------------------------------------

    def query(self, command: str) -> str:
        """Send a query and return its single-line reply, terminator stripped.

        Retries once on timeout. Safe because every command this app sends is an
        absolute value or a read -- never a relative increment -- so a duplicate
        can never double-apply.
        """
        attempts = self.retries + 1
        last_error: TransportError | None = None
        for attempt in range(attempts):
            try:
                return self._transact(command)
            except TransportTimeout as exc:
                last_error = exc
                self.consecutive_failures += 1
                if attempt + 1 < attempts:
                    self.retried += 1
                    # Discard anything that landed late before trying again.
                    self.drain()
                    log.debug("retrying %r on %s after timeout", command, self.port)
        assert last_error is not None
        raise last_error

    def write(self, command: str) -> None:
        """Send a command that produces no reply."""
        self._require_open()
        self._tx_line(command)
        self.consecutive_failures = 0

    def query_float(self, command: str) -> float | None:
        """Query and parse as a float. None if the reply was unusable."""
        return scpi.parse_float(self.query(command))

    def set_and_verify(
        self,
        write_command: str,
        query_command: str,
        expected: float,
        tolerance: float,
    ) -> tuple[bool, float | None]:
        """Write a setpoint and confirm it by readback.

        Returns ``(confirmed, actual)``. Two transactions (~40 ms), which both
        verifies the write and paces the link without a blind sleep. Compared
        with a tolerance because float equality on a parsed decimal string
        reports spurious failures.

        A link failure during the readback *raises* rather than returning
        ``False``, because the two mean different things: ``False`` says the
        instrument is demonstrably at some other value, whereas a raise says the
        value is **unknown** -- the write may well have landed. Callers that
        capture a base setpoint (the ramp) must not treat unknown as unchanged.
        """
        self.write(write_command)
        actual = self.query_float(query_command)
        if actual is None:
            return False, None
        return abs(actual - expected) <= tolerance, actual

    def drain(self) -> bytes:
        """Discard and return any pending input."""
        if not self.is_open:
            return b""
        assert self._ser is not None
        try:
            waiting = self._ser.in_waiting
            junk = self._ser.read(waiting) if waiting else b""
            self._ser.reset_input_buffer()
        except SerialException as exc:
            self._fail_io(exc)
            return b""
        if junk:
            self.desyncs += 1
            log.warning("drained %d stale byte(s) from %s: %r", len(junk), self.port, junk)
        return junk

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _require_open(self) -> None:
        if not self.is_open:
            raise TransportClosed(f"{self.port} is not open")

    def _transact(self, command: str) -> str:
        self._require_open()
        started = self._clock()
        self._tx_line(command)
        reply = self._read_line(command)
        self.latencies.append(self._clock() - started)
        self.consecutive_failures = 0
        return reply

    def _tx_line(self, command: str) -> None:
        """Write one command line, draining any stale input first.

        The drain is what makes a timeout recoverable instead of permanently
        offsetting every subsequent reply by one command.
        """
        assert self._ser is not None
        try:
            if self._ser.in_waiting:
                junk = self._ser.read(self._ser.in_waiting)
                self._ser.reset_input_buffer()
                self.desyncs += 1
                log.warning(
                    "desync on %s: discarding %r before %r", self.port, junk, command
                )
            payload = command.strip().encode("ascii", errors="replace") + scpi.TERMINATOR
            if self._log_wire:
                wire_log.debug("%s >> %s", self.port, command.strip())
            self._ser.write(payload)
        except SerialException as exc:
            self._fail_io(exc)

    def _read_line(self, command: str) -> str:
        assert self._ser is not None
        try:
            raw = self._ser.read_until(scpi.TERMINATOR)
        except SerialException as exc:
            self._fail_io(exc)
            raise  # unreachable: _fail_io always raises
        if not raw.endswith(scpi.TERMINATOR):
            # Either nothing came back, or the reply was cut off. Both mean the
            # value is unknown; returning the fragment would risk showing half
            # a number as if it were a reading.
            if self._log_wire:
                wire_log.debug("%s << <timeout> %r", self.port, raw)
            raise TransportTimeout(
                f"no complete reply to {command!r} on {self.port} "
                f"within {self.read_timeout}s (got {raw!r})"
            )
        text = raw[: -len(scpi.TERMINATOR)].decode("ascii", errors="replace").strip()
        if self._log_wire:
            wire_log.debug("%s << %s", self.port, text)
        return text

    def _fail_io(self, exc: BaseException) -> None:
        """An underlying port error means the link is gone; close and report."""
        self.consecutive_failures += 1
        self.close()
        raise TransportIOError(f"I/O error on {self.port}: {exc}") from exc

    # ------------------------------------------------------------------
    # Diagnostics, used by --scan-only at hardware bring-up
    # ------------------------------------------------------------------

    def latency_stats(self) -> dict[str, float] | None:
        """Round-trip latency summary, or None if nothing has been measured.

        Worth reading at bring-up: a median above ~50 ms means the FTDI port's
        Latency Timer is still at its 16 ms default and should be set to 1 ms in
        Device Manager. That single driver setting is the biggest real-world
        performance fix for FTDI-based instruments.
        """
        if not self.latencies:
            return None
        samples = list(self.latencies)
        return {
            "count": float(len(samples)),
            "min_ms": min(samples) * 1000.0,
            "median_ms": median(samples) * 1000.0,
            "max_ms": max(samples) * 1000.0,
        }

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        state = "open" if self.is_open else "closed"
        return f"<SerialTransport {self.port} {state}>"

"""A fake serial port that speaks to a simulated instrument.

Duck-types the subset of ``serial.Serial`` that :mod:`arroyoctl.transport` uses,
so the transport cannot tell it apart from a real port. That is the whole point:
the tests then cover terminator search, incomplete-reply detection, the
``in_waiting`` desync drain, timeouts, retry and reconnect -- the code that
actually breaks in the lab.

Timing is real by default and injectable for tests, so a 0.25 s read timeout
costs 0.25 s in the GUI and nothing at all under ``unittest``.
"""

from __future__ import annotations

import random
import time
from typing import Callable

from serial import SerialException

from .instrument import ArroyoSim


class SimClock:
    """A manually advanced clock, so timeout paths are testable instantly."""

    def __init__(self, start: float = 0.0) -> None:
        self.t = start

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += max(0.0, seconds)

    def advance(self, seconds: float) -> None:
        self.t += max(0.0, seconds)


class SimSerial:
    """Byte-level fake port in front of one :class:`ArroyoSim`."""

    def __init__(
        self,
        instrument: ArroyoSim,
        *,
        port: str = "SIM1",
        baudrate: int = 38400,
        timeout: float | None = 0.25,
        write_timeout: float | None = 0.5,
        clock: Callable[[], float] | None = None,
        sleeper: Callable[[float], None] | None = None,
        poll_step_s: float = 0.002,
        rng: random.Random | None = None,
        **_ignored: object,
    ) -> None:
        # ``**_ignored`` swallows the pyserial keywords the real factory passes
        # (parity, stopbits, bytesize, xonxoff, rtscts, dsrdtr) so both
        # factories share one signature.
        self.instrument = instrument
        self.port = port
        self.baudrate = baudrate
        self.timeout = timeout
        self.write_timeout = write_timeout
        self._clock = clock or time.monotonic
        self._sleep = sleeper or time.sleep
        self._poll_step = poll_step_s
        self._rng = rng or random.Random(0x5EED)

        self._open = True
        self._rx = bytearray()
        self._tx = bytearray()
        # Replies not yet visible to the reader: (due_time, payload).
        self._pending: list[tuple[float, bytes]] = []

        # Observability for tests and the sim dock.
        self.dropped_replies = 0
        self.injected_garbage = 0
        self.raised_errors = 0

        # Opening a port to an unplugged device must fail at construction, the
        # way a real open does -- not later on first use.
        self._check_online()

    # ------------------------------------------------------------------
    # pyserial surface
    # ------------------------------------------------------------------

    @property
    def is_open(self) -> bool:
        return self._open

    @property
    def in_waiting(self) -> int:
        self._deliver_due()
        return len(self._rx)

    def open(self) -> None:
        self._check_online()
        self._open = True

    def close(self) -> None:
        self._open = False
        self._rx.clear()
        self._tx.clear()
        self._pending.clear()

    def reset_input_buffer(self) -> None:
        # Only what has already arrived is discarded. A reply still in flight
        # will land afterwards -- which is precisely the real-world condition
        # that desynchronizes a naive transport, so the sim must reproduce it.
        self._rx.clear()

    def reset_output_buffer(self) -> None:
        self._tx.clear()

    def write(self, data: bytes) -> int:
        self._require_open()
        self._maybe_raise()
        self._tx.extend(data)
        while b"\r\n" in self._tx:
            index = self._tx.index(b"\r\n")
            line = bytes(self._tx[:index])
            del self._tx[: index + 2]
            self._dispatch(line)
        return len(data)

    def read(self, size: int = 1) -> bytes:
        self._require_open()
        self._maybe_raise()
        deadline = self._deadline()
        while True:
            self._deliver_due()
            if len(self._rx) >= size:
                break
            if self._expired(deadline):
                break
            self._advance()
        take = min(size, len(self._rx))
        out = bytes(self._rx[:take])
        del self._rx[:take]
        return out

    def read_until(self, expected: bytes = b"\n", size: int | None = None) -> bytes:
        """Read until ``expected``, ``size`` bytes, or the read timeout.

        Matches pyserial: on timeout it returns whatever has arrived, *without*
        the terminator. The transport relies on that distinction to tell a
        complete reply from a truncated one.
        """
        self._require_open()
        self._maybe_raise()
        deadline = self._deadline()
        while True:
            self._deliver_due()
            index = self._rx.find(expected)
            if index >= 0:
                end = index + len(expected)
                out = bytes(self._rx[:end])
                del self._rx[:end]
                return out
            if size is not None and len(self._rx) >= size:
                out = bytes(self._rx[:size])
                del self._rx[:size]
                return out
            if self._expired(deadline):
                out = bytes(self._rx)
                self._rx.clear()
                return out
            self._advance()

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _require_open(self) -> None:
        if not self._open:
            raise SerialException(f"attempt to use a port that is not open: {self.port}")
        self._check_online()

    def _check_online(self) -> None:
        if self.instrument.is_offline(self._clock()):
            self._open = False
            raise SerialException(f"device disconnected: {self.port}")

    def _maybe_raise(self) -> None:
        faults = self.instrument.faults
        if faults.raise_next > 0:
            faults.raise_next -= 1
            self.raised_errors += 1
            raise SerialException(f"simulated I/O failure on {self.port}")
        if faults.raise_prob and self._rng.random() < faults.raise_prob:
            self.raised_errors += 1
            raise SerialException(f"simulated I/O failure on {self.port}")

    def _deadline(self) -> float | None:
        if self.timeout is None:
            return None
        return self._clock() + max(0.0, self.timeout)

    def _expired(self, deadline: float | None) -> bool:
        if deadline is None:
            return False
        return self._clock() >= deadline

    def _advance(self) -> None:
        """Wait one poll step, letting an injected clock jump instead of sleep."""
        step = self._poll_step
        if self._pending:
            # Do not overshoot the next scheduled reply.
            next_due = min(due for due, _ in self._pending)
            remaining = next_due - self._clock()
            if 0.0 < remaining < step:
                step = remaining
        self._sleep(step)

    def _deliver_due(self) -> None:
        if not self._pending:
            return
        now = self._clock()
        still_pending: list[tuple[float, bytes]] = []
        for due, payload in self._pending:
            if due <= now:
                self._rx.extend(payload)
            else:
                still_pending.append((due, payload))
        self._pending = still_pending

    def _dispatch(self, line: bytes) -> None:
        now = self._clock()
        text = line.decode("ascii", errors="replace")
        reply = self.instrument.handle_line(text, now)
        if reply is None:
            return

        faults = self.instrument.faults
        if faults.drop_next > 0:
            faults.drop_next -= 1
            self.dropped_replies += 1
            return
        if faults.drop_reply_prob and self._rng.random() < faults.drop_reply_prob:
            self.dropped_replies += 1
            return

        payload = reply.encode("ascii", errors="replace") + b"\r\n"

        if faults.garbage_prob and self._rng.random() < faults.garbage_prob:
            self.injected_garbage += 1
            noise = bytes(self._rng.randrange(0x80, 0x100) for _ in range(3))
            payload = noise + payload

        if faults.truncate_prob and self._rng.random() < faults.truncate_prob:
            # Terminator lost: the reader must detect an incomplete reply
            # rather than returning a half number.
            payload = payload[: max(1, len(payload) // 2)]

        delay = max(0.0, self._rng.gauss(faults.latency_s, faults.latency_jitter_s))
        if faults.late_next > 0:
            faults.late_next -= 1
            delay = faults.late_reply_s
        elif faults.late_reply_prob and self._rng.random() < faults.late_reply_prob:
            delay = faults.late_reply_s
        elif faults.slow_reply_prob and self._rng.random() < faults.slow_reply_prob:
            delay = faults.slow_reply_s

        self._pending.append((now + delay, payload))

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        state = "open" if self._open else "closed"
        return f"<SimSerial {self.port} {state} {self.instrument.model}>"

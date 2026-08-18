"""The per-device I/O worker: one QObject living on one QThread per instrument.

Why one thread per device rather than a pool or a shared thread: serialization
per port becomes *structural*. Exactly one transaction is ever in flight on a
port, so there are no locks anywhere in this application. Ports also run
concurrently, so a full poll round costs the slowest device (~100 ms) rather
than the sum over eight devices (~800 ms), and one hung unit stalls only itself.

Two things in here are load-bearing and easy to get wrong:

* **Timers are created in :meth:`DeviceWorker.on_thread_started`, never in
  ``__init__``.** A QTimer constructed on the GUI thread and started from the
  worker thread silently never fires. This is the classic Qt threading bug.

* **The queue is preemptible.** The worker runs one transaction per event-loop
  turn and re-arms itself with ``QTimer.singleShot(0, ...)``, so a setpoint write
  queued from the GUI is delivered *between* poll queries rather than after the
  whole round. User-action latency is one transaction (~25 ms) instead of a full
  poll cycle.
"""

from __future__ import annotations

import heapq
import logging
import time
from dataclasses import dataclass, field
from typing import Callable

from PySide6.QtCore import QObject, QTimer, Signal, Slot

from . import scpi
from .scpi import Capabilities, IdnInfo
from .state import (
    CommandAck,
    ConnectionState,
    DeviceSnapshot,
    LaserState,
    TecState,
    TempLimits,
)
from .transport import (
    SerialTransport,
    TransportError,
    TransportIOError,
    TransportTimeout,
)

log = logging.getLogger(__name__)

# Job priorities. Lower runs first.
PRIO_PANIC = 0  # global laser off
PRIO_USER = 1  # setpoint writes, output toggles, identify
PRIO_SYNC = 2  # connect, readback after a write, slow tier
PRIO_POLL = 3  # routine fast-tier polling

# Poll data is disposable; user commands are not. If the queue has backed up
# this far on a degraded link, drop the whole round rather than growing without
# bound.
MAX_QUEUE_DEPTH = 12

DEGRADE_AFTER_FAILURES = 3
DISCONNECT_AFTER_FAILURES = 6
DEFAULT_BACKOFF_S = (1.0, 2.0, 4.0, 8.0, 10.0)


@dataclass(order=True)
class Job:
    """One queued transaction. Ordered by priority, then FIFO."""

    prio: int
    seq: int
    action: Callable[[], None] = field(compare=False, default=lambda: None)
    label: str = field(compare=False, default="")
    fail_tag: str = field(compare=False, default="")


class DeviceWorker(QObject):
    """Owns the transport for one instrument. Lives on its own QThread."""

    snapshot = Signal(object)  # DeviceSnapshot
    ack = Signal(object)  # CommandAck
    connection_changed = Signal(object, str)  # ConnectionState, detail
    device_error = Signal(str)
    identified = Signal(object)  # IdnInfo

    def __init__(
        self,
        device_id: str,
        port: str,
        factory,
        *,
        expected_serial: str = "",
        caps_override: Capabilities | None = None,
        laser_units: str = "mA",
        fast_ms: int = 500,
        slow_ms: int = 5000,
        errstr_ms: int = 5000,
        read_timeout_s: float = 0.25,
        write_timeout_s: float = 0.5,
        retries: int = 1,
        write_debounce_ms: int = 120,
        backoff_s: tuple[float, ...] = DEFAULT_BACKOFF_S,
        baud: int = scpi.BAUD,
        log_wire: bool = False,
        clock: Callable[[], float] = time.monotonic,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.device_id = device_id
        self.port = port
        self.expected_serial = expected_serial
        self.caps_override = caps_override
        self.laser_units = laser_units
        self._fast_ms = fast_ms
        self._slow_ms = slow_ms
        self._errstr_ms = errstr_ms
        self._write_debounce_ms = write_debounce_ms
        self._backoff_s = backoff_s or DEFAULT_BACKOFF_S
        self._clock = clock

        self._transport = SerialTransport(
            factory,
            port,
            baud=baud,
            read_timeout=read_timeout_s,
            write_timeout=write_timeout_s,
            retries=retries,
            clock=clock,
            log_wire=log_wire,
        )

        self.connection = ConnectionState.DISCONNECTED
        self.idn: IdnInfo | None = None
        self.caps: Capabilities = caps_override or scpi.CAPS_NONE
        self._caps_source = "config" if caps_override is not None else "idn"
        self.last_error = ""

        # Timers, all created on the worker thread in on_thread_started.
        self._fast_timer: QTimer | None = None
        self._slow_timer: QTimer | None = None
        self._errstr_timer: QTimer | None = None
        self._write_timer: QTimer | None = None
        self._reconnect_timer: QTimer | None = None

        self._queue: list[Job] = []
        self._seq = 0
        self._pumping = False
        self._shutting_down = False
        self._polling_enabled = True
        self._reconnect_attempt = 0
        self._snapshot_seq = 0
        self.dropped_rounds = 0

        # Coalesced pending writes: the latest value wins.
        self._pending_tec_setpoint: float | None = None
        self._pending_laser_setpoint: float | None = None

        self._reset_readings()

    # ------------------------------------------------------------------
    # Working state
    # ------------------------------------------------------------------

    def _reset_readings(self) -> None:
        self._t_meas: float | None = None
        self._t_set: float | None = None
        self._t_ite: float | None = None
        self._t_volt: float | None = None
        self._t_out: bool | None = None
        self._t_mode: str | None = None
        self._lim_thi: float | None = None
        self._lim_tlo: float | None = None
        self._lim_ite: float | None = None
        self._t_mono = 0.0

        self._l_meas: float | None = None
        self._l_set: float | None = None
        self._l_volt: float | None = None
        self._l_out: bool | None = None
        self._l_mode: str | None = None
        self._lim_ldi: float | None = None
        self._l_mono = 0.0

    def _build_snapshot(self) -> DeviceSnapshot:
        tec = None
        if self.caps.tec:
            tec = TecState(
                temp_c=self._t_meas,
                setpoint_c=self._t_set,
                ite_a=self._t_ite,
                volt_v=self._t_volt,
                output_on=self._t_out,
                mode=self._t_mode,
                limits=TempLimits(low_c=self._lim_tlo, high_c=self._lim_thi),
                ite_limit_a=self._lim_ite,
                t_mono=self._t_mono,
            )
        laser = None
        if self.caps.laser:
            laser = LaserState(
                current_ma=self._l_meas,
                setpoint_ma=self._l_set,
                volt_v=self._l_volt,
                output_on=self._l_out,
                mode=self._l_mode,
                limit_ma=self._lim_ldi,
                units=self.laser_units,
                t_mono=self._l_mono,
            )
        self._snapshot_seq += 1
        return DeviceSnapshot(
            device_id=self.device_id,
            port=self.port,
            connection=self.connection,
            idn=self.idn,
            tec=tec,
            laser=laser,
            last_error=self.last_error,
            t_mono=self._clock(),
            seq=self._snapshot_seq,
        )

    def _emit_snapshot(self) -> None:
        self.snapshot.emit(self._build_snapshot())

    def _set_connection(self, state: ConnectionState, detail: str = "") -> None:
        if state is self.connection and not detail:
            return
        self.connection = state
        if detail:
            self.last_error = detail
        self.connection_changed.emit(state, detail)
        self._emit_snapshot()

    # ------------------------------------------------------------------
    # Thread lifecycle
    # ------------------------------------------------------------------

    @Slot()
    def on_thread_started(self) -> None:
        """Create timers and start connecting. Runs on the worker thread.

        Timers MUST be created here. One built in __init__ would belong to the
        GUI thread and would never fire once started from this thread.
        """
        self._fast_timer = QTimer(self)
        self._fast_timer.setInterval(self._fast_ms)
        self._fast_timer.timeout.connect(self._enqueue_fast_round)

        self._slow_timer = QTimer(self)
        self._slow_timer.setInterval(self._slow_ms)
        self._slow_timer.timeout.connect(self._enqueue_slow_round)

        self._errstr_timer = QTimer(self)
        self._errstr_timer.setInterval(self._errstr_ms)
        self._errstr_timer.timeout.connect(self._enqueue_errstr)

        self._write_timer = QTimer(self)
        self._write_timer.setSingleShot(True)
        self._write_timer.setInterval(self._write_debounce_ms)
        self._write_timer.timeout.connect(self._flush_pending_writes)

        self._reconnect_timer = QTimer(self)
        self._reconnect_timer.setSingleShot(True)
        self._reconnect_timer.timeout.connect(self._enqueue_connect)

        self._enqueue_connect()

    @Slot()
    def shutdown(self) -> None:
        """Stop everything and close the port. Safe to call more than once."""
        self._shutting_down = True
        for timer in (
            self._fast_timer,
            self._slow_timer,
            self._errstr_timer,
            self._write_timer,
            self._reconnect_timer,
        ):
            if timer is not None:
                timer.stop()
        self._queue.clear()
        self._transport.close()
        self.connection = ConnectionState.DISCONNECTED

    @Slot(bool)
    def set_polling(self, enabled: bool) -> None:
        self._polling_enabled = enabled
        if not enabled:
            if self._fast_timer is not None:
                self._fast_timer.stop()
            if self._slow_timer is not None:
                self._slow_timer.stop()
        elif self.connection.is_usable:
            self._start_poll_timers()

    def _start_poll_timers(self) -> None:
        if not self._polling_enabled:
            return
        for timer in (self._fast_timer, self._slow_timer, self._errstr_timer):
            if timer is not None and not timer.isActive():
                timer.start()

    def _stop_poll_timers(self) -> None:
        for timer in (self._fast_timer, self._slow_timer, self._errstr_timer):
            if timer is not None:
                timer.stop()

    # ------------------------------------------------------------------
    # Queue
    # ------------------------------------------------------------------

    def _enqueue(
        self, prio: int, action: Callable[[], None], label: str = "", fail_tag: str = ""
    ) -> None:
        if self._shutting_down:
            return
        self._seq += 1
        heapq.heappush(self._queue, Job(prio, self._seq, action, label, fail_tag))
        self._kick()

    def _kick(self) -> None:
        if not self._pumping and self._queue:
            self._pumping = True
            QTimer.singleShot(0, self._pump)

    def _pump(self) -> None:
        """Run exactly one transaction, then yield to the event loop.

        Yielding is what makes the queue preemptible: a user command posted from
        the GUI is delivered here, between transactions.
        """
        self._pumping = False
        if self._shutting_down or not self._queue:
            return
        job = heapq.heappop(self._queue)
        try:
            job.action()
        except TransportError as exc:
            self._on_io_error(exc, job)
        except Exception:  # pragma: no cover - a bug, but must not kill the thread
            log.exception("unhandled error in job %r on %s", job.label, self.port)
        if self._queue:
            self._pumping = True
            QTimer.singleShot(0, self._pump)

    # ------------------------------------------------------------------
    # Connect / identify / probe
    # ------------------------------------------------------------------

    def _enqueue_connect(self) -> None:
        self._enqueue(PRIO_SYNC, self._connect, "connect")

    def _connect(self) -> None:
        if self._shutting_down or self.connection.is_usable:
            return
        self._set_connection(ConnectionState.OPENING)
        self._transport.open()

        self._set_connection(ConnectionState.IDENTIFYING)
        info = scpi.parse_idn(self._transport.query(scpi.IDN))
        if info is None or not info.is_arroyo:
            self._transport.close()
            self._set_connection(
                ConnectionState.FAULT,
                f"{self.port} did not identify as an Arroyo instrument",
            )
            return

        # Refuse to bind a panel to a different instrument than the one it was
        # configured for. Windows renumbers COM ports on replug, so without this
        # check a nickname could quietly end up driving the wrong laser.
        if self.expected_serial and info.serial and info.serial != self.expected_serial:
            self._transport.close()
            self._set_connection(
                ConnectionState.FAULT,
                f"{self.port} is serial {info.serial}, expected {self.expected_serial}",
            )
            return

        self.idn = info
        self.caps = self._resolve_caps(info)
        self.idn = info.with_caps(self.caps, self._caps_source)
        self.identified.emit(self.idn)

        if not self.caps.any:
            self._transport.close()
            self._set_connection(
                ConnectionState.FAULT,
                f"{self.port} identified as {info.model_raw} but no subsystem responded",
            )
            return

        self._reconnect_attempt = 0
        self._read_slow_tier()
        self._read_fast_tier()
        self._set_connection(ConnectionState.ONLINE)
        self._start_poll_timers()

    def _resolve_caps(self, info: IdnInfo) -> Capabilities:
        """Decide what this unit can do.

        A manual override wins outright. Otherwise the capability probe is
        authoritative and the model-name heuristic is only a cross-check: a
        model table that has never been run against real hardware is not
        something to trust over the instrument's own answers.
        """
        if self.caps_override is not None:
            self._caps_source = "config"
            return self.caps_override

        probed = self._probe_caps()
        self._caps_source = "probe"
        if probed.any and info.caps.any and probed != info.caps:
            log.warning(
                "%s: capability probe (%s) disagrees with model %r (%s); trusting probe",
                self.port,
                probed.describe(),
                info.model_raw,
                info.caps.describe(),
            )
        if not probed.any:
            # Both probes were silent. Fall back to the name so a working unit
            # is not discarded over an unexpected error reply.
            self._caps_source = info.caps_source
            return info.caps
        return probed

    def _probe_caps(self) -> Capabilities:
        has_tec = self._probe_subsystem(scpi.TEC_T_MEAS)
        has_laser = self._probe_subsystem(scpi.LAS_LDI_MEAS)
        try:
            self._transport.query(scpi.ERRSTR)  # drain what the probe queued
        except TransportError:
            pass
        return Capabilities(tec=has_tec, laser=has_laser)

    def _probe_subsystem(self, command: str) -> bool:
        """True if the subsystem answers. A timeout means absent, not broken."""
        try:
            return self._transport.query_float(command) is not None
        except TransportTimeout:
            return False

    # ------------------------------------------------------------------
    # Polling
    # ------------------------------------------------------------------

    def _enqueue_fast_round(self) -> None:
        if not self.connection.is_usable:
            return
        if len(self._queue) > MAX_QUEUE_DEPTH:
            self.dropped_rounds += 1
            log.debug("%s: dropping a poll round, queue depth %d", self.port, len(self._queue))
            return
        self._enqueue(PRIO_POLL, self._read_fast_tier, "fast")
        self._enqueue(PRIO_POLL, self._emit_snapshot, "emit")

    def _read_fast_tier(self) -> None:
        """The values a user watches change on this cadence.

        ``*:OUT?`` is in the fast tier on purpose: the front-panel switch can
        change it, and a stale output state is a safety issue rather than a
        cosmetic one.

        An unparseable reply keeps the previous value **and** the previous
        timestamp. Both halves matter: blanking a good reading over one garbled
        FTDI frame makes the panel flicker, and refreshing the timestamp without
        a new value would present a stale number as live -- the worse of the two
        failures by far. Leaving the timestamp alone lets it age out honestly.
        """
        if self.caps.tec:
            temp = self._transport.query_float(scpi.TEC_T_MEAS)
            ite = self._transport.query_float(scpi.TEC_ITE_MEAS)
            out = scpi.parse_bool(self._transport.query(scpi.TEC_OUT_Q))
            if temp is not None:
                self._t_meas = temp
                self._t_mono = self._clock()
            else:
                log.debug("%s: unusable reply to %s", self.port, scpi.TEC_T_MEAS)
            if ite is not None:
                self._t_ite = ite
            if out is not None:
                self._t_out = out
        if self.caps.laser:
            current = self._transport.query_float(scpi.LAS_LDI_MEAS)
            out = scpi.parse_bool(self._transport.query(scpi.LAS_OUT_Q))
            if current is not None:
                self._l_meas = current
                self._l_mono = self._clock()
            else:
                log.debug("%s: unusable reply to %s", self.port, scpi.LAS_LDI_MEAS)
            if out is not None:
                self._l_out = out

    def _enqueue_slow_round(self) -> None:
        if not self.connection.is_usable:
            return
        if len(self._queue) > MAX_QUEUE_DEPTH:
            self.dropped_rounds += 1
            return
        self._enqueue(PRIO_SYNC, self._read_slow_tier, "slow")
        self._enqueue(PRIO_SYNC, self._emit_snapshot, "emit")

    def _read_slow_tier(self) -> None:
        """Setpoints, modes and limits.

        These only change from the front panel or from us, so polling them at
        the fast rate would waste bandwidth and fight the user's typing. Five
        seconds is how quickly the GUI notices a front-panel edit.

        As in the fast tier, an unusable reply leaves the previous value alone.
        A setpoint that briefly reads as unknown would make the ChannelSet think
        no setpoint is confirmed and refuse to nudge.
        """
        if self.caps.tec:
            self._t_set = self._keep(
                self._t_set, self._transport.query_float(scpi.TEC_T_SET_Q)
            )
            self._t_mode = self._keep(
                self._t_mode,
                scpi.parse_mode(self._transport.query(scpi.TEC_MODE_Q), scpi.TEC_MODES),
            )
            self._t_volt = self._keep(
                self._t_volt, self._transport.query_float(scpi.TEC_V_MEAS)
            )
            self._lim_thi = self._keep(
                self._lim_thi, self._transport.query_float(scpi.TEC_LIM_THI_Q)
            )
            self._lim_tlo = self._keep(
                self._lim_tlo, self._transport.query_float(scpi.TEC_LIM_TLO_Q)
            )
            self._lim_ite = self._keep(
                self._lim_ite, self._transport.query_float(scpi.TEC_LIM_ITE_Q)
            )
        if self.caps.laser:
            self._l_set = self._keep(
                self._l_set, self._transport.query_float(scpi.LAS_LDI_SET_Q)
            )
            self._l_mode = self._keep(
                self._l_mode,
                scpi.parse_mode(self._transport.query(scpi.LAS_MODE_Q), scpi.LAS_MODES),
            )
            self._l_volt = self._keep(
                self._l_volt, self._transport.query_float(scpi.LAS_LDV_MEAS)
            )
            self._lim_ldi = self._keep(
                self._lim_ldi, self._transport.query_float(scpi.LAS_LIM_LDI_Q)
            )

    @staticmethod
    def _keep(previous, fresh):
        """Prefer a fresh reading, but never discard a good one for a bad reply."""
        return previous if fresh is None else fresh

    def _enqueue_errstr(self) -> None:
        if not self.connection.is_usable:
            return
        self._enqueue(PRIO_POLL, self._read_errors, "errstr")

    def _read_errors(self) -> None:
        errors = scpi.parse_errstr(self._transport.query(scpi.ERRSTR))
        for text in errors:
            self.last_error = text
            log.info("%s reported: %s", self.port, text)
            self.device_error.emit(text)

    # ------------------------------------------------------------------
    # Commands from the GUI
    # ------------------------------------------------------------------

    @Slot(float)
    def set_tec_setpoint(self, celsius: float) -> None:
        """Queue a temperature setpoint write. Coalesced: latest value wins."""
        self._pending_tec_setpoint = celsius
        self._arm_write_timer()

    @Slot(float)
    def set_laser_current(self, milliamps: float) -> None:
        self._pending_laser_setpoint = milliamps
        self._arm_write_timer()

    def _arm_write_timer(self) -> None:
        # Nudge auto-repeat generates ~8 events/s and a held button many more.
        # Coalescing turns a burst into one write of the final value.
        if self._write_timer is not None and not self._write_timer.isActive():
            self._write_timer.start()

    def _flush_pending_writes(self) -> None:
        celsius, self._pending_tec_setpoint = self._pending_tec_setpoint, None
        milliamps, self._pending_laser_setpoint = self._pending_laser_setpoint, None
        if celsius is not None:
            self._enqueue(
                PRIO_USER,
                lambda value=celsius: self._write_tec_setpoint(value),
                "set T",
                fail_tag="tec_setpoint",
            )
        if milliamps is not None:
            self._enqueue(
                PRIO_USER,
                lambda value=milliamps: self._write_laser_setpoint(value),
                "set I",
                fail_tag="laser_setpoint",
            )

    def _write_tec_setpoint(self, celsius: float) -> None:
        confirmed, actual = self._transport.set_and_verify(
            scpi.tec_set_temp(celsius),
            scpi.TEC_T_SET_Q,
            celsius,
            scpi.TEMP_TOLERANCE_C,
        )
        self._t_set = actual if actual is not None else self._t_set
        self.ack.emit(
            CommandAck(
                device_id=self.device_id,
                tag="tec_setpoint",
                value=celsius,
                ok=True,
                confirmed=confirmed,
                actual=actual,
                message="" if confirmed else "instrument did not accept the setpoint",
            )
        )
        self._emit_snapshot()

    def _write_laser_setpoint(self, milliamps: float) -> None:
        confirmed, actual = self._transport.set_and_verify(
            scpi.las_set_current(milliamps),
            scpi.LAS_LDI_SET_Q,
            milliamps,
            scpi.CURRENT_TOLERANCE_MA,
        )
        self._l_set = actual if actual is not None else self._l_set
        self.ack.emit(
            CommandAck(
                device_id=self.device_id,
                tag="laser_setpoint",
                value=milliamps,
                ok=True,
                confirmed=confirmed,
                actual=actual,
                message="" if confirmed else "instrument did not accept the setpoint",
            )
        )
        self._emit_snapshot()

    @Slot(bool)
    def set_tec_output(self, on: bool) -> None:
        self._enqueue(
            PRIO_USER,
            lambda value=on: self._write_output(value, tec=True),
            "TEC out",
            fail_tag="tec_output",
        )

    @Slot(bool)
    def set_laser_output(self, on: bool) -> None:
        self._enqueue(
            PRIO_USER,
            lambda value=on: self._write_output(value, tec=False),
            "LAS out",
            fail_tag="laser_output",
        )

    @Slot()
    def panic_laser_off(self) -> None:
        """Turn the laser output off ahead of everything else in the queue."""
        self._enqueue(PRIO_PANIC, self._do_panic_laser_off, "PANIC off",
                      fail_tag="laser_output")

    def _do_panic_laser_off(self) -> None:
        if not self.caps.laser:
            return
        self._transport.drain()
        self._write_output(False, tec=False)

    def _write_output(self, on: bool, *, tec: bool) -> None:
        if tec:
            write, query, tag = scpi.tec_set_output(on), scpi.TEC_OUT_Q, "tec_output"
        else:
            write, query, tag = scpi.las_set_output(on), scpi.LAS_OUT_Q, "laser_output"
        self._transport.write(write)
        actual = scpi.parse_bool(self._transport.query(query))
        if tec:
            self._t_out = actual
        else:
            self._l_out = actual
        confirmed = actual is not None and actual is on
        self.ack.emit(
            CommandAck(
                device_id=self.device_id,
                tag=tag,
                value=on,
                ok=True,
                confirmed=confirmed,
                actual=actual,
                message="" if confirmed else "output state did not change as commanded",
            )
        )
        self._emit_snapshot()

    @Slot()
    def identify(self) -> None:
        """Beep the instrument, so it can be found in a rack of identical boxes."""
        self._enqueue(PRIO_USER, lambda: self._transport.write(scpi.BEEP), "beep")

    @Slot()
    def reconnect(self) -> None:
        """Drop the link and reconnect now, resetting the backoff."""
        self._stop_poll_timers()
        self._transport.close()
        self._reconnect_attempt = 0
        self._reset_readings()
        self._set_connection(ConnectionState.DISCONNECTED, "reconnecting")
        self._enqueue_connect()

    @Slot(str)
    def send_raw(self, command: str) -> None:
        """Send an arbitrary command. Debug console only."""
        def action() -> None:
            if command.strip().endswith("?"):
                log.info("%s raw %r -> %r", self.port, command, self._transport.query(command))
            else:
                self._transport.write(command)

        self._enqueue(PRIO_USER, action, "raw")

    # ------------------------------------------------------------------
    # Failure handling
    # ------------------------------------------------------------------

    def _on_io_error(self, exc: TransportError, job: Job) -> None:
        self.last_error = str(exc)
        self.device_error.emit(self.last_error)
        if job.fail_tag:
            # Every command gets exactly one ack. A silent success would be
            # indistinguishable from a lost write.
            self.ack.emit(
                CommandAck(
                    device_id=self.device_id,
                    tag=job.fail_tag,
                    ok=False,
                    confirmed=False,
                    message=self.last_error,
                )
            )

        hard = isinstance(exc, TransportIOError) or not self._transport.is_open
        failures = self._transport.consecutive_failures
        if hard or failures >= DISCONNECT_AFTER_FAILURES:
            self._go_disconnected(self.last_error)
        elif failures >= DEGRADE_AFTER_FAILURES:
            self._set_connection(ConnectionState.DEGRADED, self.last_error)

    def _go_disconnected(self, detail: str) -> None:
        self._stop_poll_timers()
        self._transport.close()
        self._queue.clear()
        self._set_connection(ConnectionState.DISCONNECTED, detail)
        self._schedule_reconnect()

    def _schedule_reconnect(self) -> None:
        if self._shutting_down or self._reconnect_timer is None:
            return
        index = min(self._reconnect_attempt, len(self._backoff_s) - 1)
        delay_s = self._backoff_s[index]
        self._reconnect_attempt += 1
        self._reconnect_timer.start(int(delay_s * 1000))
        log.debug("%s: reconnecting in %.1fs (attempt %d)", self.port, delay_s,
                  self._reconnect_attempt)

    # ------------------------------------------------------------------
    # Diagnostics
    # ------------------------------------------------------------------

    def latency_stats(self) -> dict[str, float] | None:
        return self._transport.latency_stats()

    @property
    def desyncs(self) -> int:
        return self._transport.desyncs

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<DeviceWorker {self.device_id} {self.port} {self.connection.value}>"

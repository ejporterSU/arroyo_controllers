"""Port discovery: enumerate, probe ``*IDN?``, detect capabilities.

Runs off the GUI thread. Enumerating ports can take ~1 s and each
``serial.Serial()`` open 100-500 ms, so probing ten ports serially on the GUI
thread would freeze the window for several seconds. Probing is done in parallel
and results are reported as they arrive, so panels appear progressively.

The scan core (:func:`probe_port`, :func:`scan_ports`) is Qt-free and directly
testable; :class:`ScanWorker` is only the Qt wrapper.
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable

from PySide6.QtCore import QObject, Signal, Slot

from . import ports as ports_mod
from . import scpi
from .scpi import CAPS_NONE, Capabilities, IdnInfo
from .transport import SerialTransport, TransportError, TransportTimeout

log = logging.getLogger(__name__)

# Short, because a candidate port that is not an Arroyo should not hold up the
# scan. The instrument answers *IDN? in a few ms when it is there at all.
PROBE_TIMEOUT_S = 0.3
MAX_PARALLEL_PROBES = 8


@dataclass
class ScanResult:
    """What one probed port turned out to be."""

    port: str
    description: str = ""
    usb_serial: str = ""
    idn: IdnInfo | None = None
    caps: Capabilities = CAPS_NONE
    caps_source: str = "unknown"
    error: str = ""
    latency: dict[str, float] | None = field(default=None)

    @property
    def ok(self) -> bool:
        return self.idn is not None and self.idn.is_arroyo and self.caps.any

    @property
    def serial(self) -> str:
        return self.idn.serial if self.idn is not None else ""

    @property
    def model(self) -> str:
        return self.idn.model_raw if self.idn is not None else ""

    def describe(self) -> str:
        if self.ok:
            return f"{self.port}: {self.model} [{self.serial}] {self.caps.describe()}"
        return f"{self.port}: {self.error or 'no Arroyo instrument'}"


def probe_port(
    factory,
    port: str,
    *,
    description: str = "",
    usb_serial: str = "",
    timeout_s: float = PROBE_TIMEOUT_S,
    baud: int = scpi.BAUD,
    measure_latency: bool = False,
) -> ScanResult:
    """Open one port, identify it, and work out what it can do."""
    result = ScanResult(port=port, description=description, usb_serial=usb_serial)
    transport = SerialTransport(
        factory, port, baud=baud, read_timeout=timeout_s, retries=0
    )
    try:
        transport.open()
    except TransportError as exc:
        result.error = str(exc)
        return result

    try:
        info = scpi.parse_idn(transport.query(scpi.IDN))
        if info is None:
            result.error = "no reply to *IDN?"
            return result
        if not info.is_arroyo:
            result.error = f"not an Arroyo instrument ({info.vendor or info.raw!r})"
            result.idn = info
            return result

        caps = _probe_caps(transport)
        source = "probe"
        if not caps.any:
            # Both subsystems silent. Fall back on the model name rather than
            # discarding a unit over an unexpected error reply.
            caps, source = info.caps, info.caps_source
        elif info.caps.any and caps != info.caps:
            log.warning(
                "%s: probe says %s but model %r says %s; trusting the probe",
                port, caps.describe(), info.model_raw, info.caps.describe(),
            )

        result.idn = info.with_caps(caps, source)
        result.caps = caps
        result.caps_source = source
        if not caps.any:
            result.error = f"identified as {info.model_raw} but no subsystem responded"

        if measure_latency:
            for _ in range(10):
                try:
                    transport.query(scpi.IDN)
                except TransportError:
                    break
            result.latency = transport.latency_stats()
    except TransportError as exc:
        result.error = str(exc)
    finally:
        transport.close()
    return result


def _probe_caps(transport: SerialTransport) -> Capabilities:
    has_tec = _responds(transport, scpi.TEC_T_MEAS)
    has_laser = _responds(transport, scpi.LAS_LDI_MEAS)
    try:
        transport.query(scpi.ERRSTR)  # drain the errors the probe just queued
    except TransportError:
        pass
    return Capabilities(tec=has_tec, laser=has_laser)


def _responds(transport: SerialTransport, command: str) -> bool:
    """True if the subsystem answers. A timeout means absent, not broken."""
    try:
        return transport.query_float(command) is not None
    except TransportTimeout:
        return False


def scan_ports(
    factory,
    comports_fn: Callable[[], list] = ports_mod.list_real_comports,
    *,
    vids=ports_mod.DEFAULT_SCAN_VIDS,
    patterns=ports_mod.DEFAULT_SCAN_PATTERNS,
    explicit_ports=(),
    exclude=(),
    timeout_s: float = PROBE_TIMEOUT_S,
    baud: int = scpi.BAUD,
    measure_latency: bool = False,
    max_workers: int = MAX_PARALLEL_PROBES,
    progress: Callable[[int, int, str], None] | None = None,
    found: Callable[[ScanResult], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> list[ScanResult]:
    """Enumerate candidate ports and probe them in parallel."""
    candidates = ports_mod.candidate_ports(
        comports_fn(), vids=vids, patterns=patterns,
        explicit_ports=explicit_ports, exclude=exclude,
    )
    total = len(candidates)
    if total == 0:
        return []

    def probe(info) -> ScanResult:
        return probe_port(
            factory,
            info.device,
            description=str(getattr(info, "description", "") or ""),
            usb_serial=str(getattr(info, "serial_number", "") or ""),
            timeout_s=timeout_s,
            baud=baud,
            measure_latency=measure_latency,
        )

    results: list[ScanResult] = []
    workers = max(1, min(max_workers, total))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="scan") as pool:
        futures = {pool.submit(probe, info): info for info in candidates}
        done = 0
        for future in futures:
            if should_cancel is not None and should_cancel():
                break
            info = futures[future]
            try:
                result = future.result()
            except Exception as exc:  # pragma: no cover - defensive
                log.exception("probe of %s failed", info.device)
                result = ScanResult(port=info.device, error=str(exc))
            done += 1
            results.append(result)
            if progress is not None:
                progress(done, total, info.device)
            if found is not None and result.ok:
                found(result)
    results.sort(key=lambda item: item.port)
    return results


class ScanWorker(QObject):
    """Qt wrapper: run a scan on its own thread and report progress."""

    progress = Signal(int, int, str)  # done, total, port
    found = Signal(object)  # ScanResult, as each Arroyo is identified
    finished = Signal(list)  # list[ScanResult]

    def __init__(self, factory, comports_fn=ports_mod.list_real_comports, **scan_kwargs):
        super().__init__()
        self._factory = factory
        self._comports_fn = comports_fn
        self._scan_kwargs = scan_kwargs
        self._cancelled = False

    @Slot()
    def cancel(self) -> None:
        self._cancelled = True

    @Slot()
    def run(self) -> None:
        try:
            results = scan_ports(
                self._factory,
                self._comports_fn,
                progress=self.progress.emit,
                found=self.found.emit,
                should_cancel=lambda: self._cancelled,
                **self._scan_kwargs,
            )
        except Exception as exc:  # pragma: no cover - defensive
            log.exception("port scan failed")
            results = [ScanResult(port="", error=str(exc))]
        self.finished.emit(results)

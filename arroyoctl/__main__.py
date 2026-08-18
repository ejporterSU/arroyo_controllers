"""Entry point: ``python run_arroyo.py [options]``.

Three modes, all usable with no hardware:

``--scan-only``          enumerate, identify, and report latency; run this first
                         at hardware bring-up, before the GUI touches anything
``--headless-monitor``   drive the threading layer and print telemetry, with no
                         UI at all -- how the I/O layer was validated
(default)                the GUI
"""

from __future__ import annotations

import argparse
import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from . import __version__
from .config import AppConfig, load_config
from .ports import list_real_comports, real_port_factory


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="run_arroyo.py",
        description="Compact controller for Arroyo Instruments TEC / laser sources.",
    )
    parser.add_argument(
        "--simulate", action="store_true",
        help="use simulated instruments instead of hardware (no devices needed)",
    )
    parser.add_argument(
        "--sim-roster", default=None, metavar="NAME",
        help="which simulated roster to use: mixed3, mixed8, combo8, flaky",
    )
    parser.add_argument(
        "--config", default=None, metavar="PATH",
        help="config file to use (default: ./config.json, else %%APPDATA%%)",
    )
    parser.add_argument(
        "--scan-only", action="store_true",
        help="probe every candidate port, print what it is, and exit",
    )
    parser.add_argument(
        "--headless-monitor", type=float, default=None, metavar="SECONDS",
        help="run the I/O layer with no GUI and print telemetry for SECONDS",
    )
    parser.add_argument(
        "--log-wire", action="store_true",
        help="log every command and reply to a rotating file",
    )
    parser.add_argument(
        "--verbose", "-v", action="count", default=0,
        help="more logging (repeatable)",
    )
    parser.add_argument("--version", action="version", version=f"arroyoctl {__version__}")
    return parser


def log_dir() -> Path:
    import os

    base = os.environ.get("LOCALAPPDATA")
    root = Path(base) if base else Path.home() / ".cache"
    return root / "ArroyoPanel" / "logs"


def setup_logging(verbosity: int, wire: bool) -> None:
    level = logging.WARNING
    if verbosity == 1:
        level = logging.INFO
    elif verbosity >= 2:
        level = logging.DEBUG

    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stderr,
    )

    if wire:
        directory = log_dir()
        try:
            directory.mkdir(parents=True, exist_ok=True)
            handler = RotatingFileHandler(
                directory / "wire.log", maxBytes=4_000_000, backupCount=3,
                encoding="utf-8",
            )
            handler.setFormatter(
                logging.Formatter("%(relativeCreated)9.1f %(message)s")
            )
            traffic = logging.getLogger("arroyoctl.wire")
            traffic.setLevel(logging.DEBUG)
            traffic.addHandler(handler)
            traffic.propagate = False
            print(f"wire log: {directory / 'wire.log'}")
        except OSError as exc:
            print(f"could not open wire log: {exc}", file=sys.stderr)


class Backend:
    """Whichever set of instruments we are talking to, real or simulated."""

    def __init__(self, factory, comports_fn, registry=None, simulated=False):
        self.factory = factory
        self.comports = comports_fn
        self.registry = registry
        self.simulated = simulated


def make_backend(args, config: AppConfig) -> Backend:
    simulated = bool(args.simulate) or config.backend == "sim"
    if not simulated:
        return Backend(real_port_factory, list_real_comports, simulated=False)

    from .sim import SimRegistry

    roster = args.sim_roster or config.sim_roster
    registry = SimRegistry(roster)
    return Backend(registry.port_factory, registry.comports, registry, simulated=True)


# ----------------------------------------------------------------------
# --scan-only
# ----------------------------------------------------------------------


def run_scan(args, config: AppConfig, backend: Backend) -> int:
    from .scanner import scan_ports

    label = f"simulated ({backend.registry.roster_name})" if backend.simulated else "hardware"
    print(f"Scanning for Arroyo instruments -- {label}\n")

    def progress(done: int, total: int, port: str) -> None:
        print(f"  [{done}/{total}] probed {port}")

    results = scan_ports(
        backend.factory,
        backend.comports,
        vids=config.transport.vids(),
        patterns=config.transport.scan_description_patterns,
        explicit_ports=config.transport.extra_ports,
        baud=config.transport.baud,
        measure_latency=True,
        progress=progress,
    )

    if not results:
        print("\nNo candidate ports found.")
        if not backend.simulated:
            print("Try --simulate to run without hardware.")
        return 1

    print()
    header = f"{'Port':<8} {'Model':<22} {'Serial':<14} {'Type':<8} Latency (min/med/max ms)"
    print(header)
    print("-" * len(header))
    found = 0
    for result in results:
        if not result.ok:
            print(f"{result.port:<8} {'--':<22} {'--':<14} {'--':<8} {result.error}")
            continue
        found += 1
        stats = result.latency
        latency = (
            f"{stats['min_ms']:.1f} / {stats['median_ms']:.1f} / {stats['max_ms']:.1f}"
            if stats
            else "--"
        )
        print(
            f"{result.port:<8} {result.model:<22} {result.serial:<14} "
            f"{result.caps.describe():<8} {latency}"
        )

    print(f"\n{found} Arroyo instrument(s) found.")
    _latency_advice(results, backend.simulated)
    return 0 if found else 1


def _latency_advice(results, simulated: bool) -> None:
    if simulated:
        return
    medians = [
        result.latency["median_ms"] for result in results if result.latency
    ]
    if not medians:
        return
    worst = max(medians)
    if worst > 50.0:
        print(
            f"\nNote: median round trip is {worst:.0f} ms. That is the FTDI driver's\n"
            "16 ms Latency Timer, not the instrument. Set it to 1 ms in\n"
            "Device Manager -> Ports -> (the COM port) -> Properties ->\n"
            "Port Settings -> Advanced -> Latency Timer. It is the single biggest\n"
            "real-world speed-up for FTDI-based instruments."
        )


# ----------------------------------------------------------------------
# --headless-monitor
# ----------------------------------------------------------------------


def run_headless(args, config: AppConfig, backend: Backend) -> int:
    """Exercise the threading layer with no UI.

    This is how the I/O layer was validated before a single widget existed: eight
    simulated devices, real threads, real timers, real transport, and a printed
    telemetry table.
    """
    from PySide6.QtCore import QCoreApplication, QTimer

    from .device import DeviceProxy
    from .scanner import scan_ports

    app = QCoreApplication(sys.argv)

    results = [
        result
        for result in scan_ports(
            backend.factory, backend.comports,
            vids=config.transport.vids(),
            patterns=config.transport.scan_description_patterns,
            explicit_ports=config.transport.extra_ports,
            baud=config.transport.baud,
        )
        if result.ok
    ]
    if not results:
        print("No instruments found.")
        return 1

    proxies: list[DeviceProxy] = []
    for index, result in enumerate(results):
        proxy = DeviceProxy(
            f"d{index}",
            result.port,
            backend.factory,
            expected_serial=result.serial,
            fast_ms=config.polling.fast_ms,
            slow_ms=config.polling.slow_ms,
            errstr_ms=config.polling.errstr_ms,
            read_timeout_s=config.transport.read_timeout_s,
            retries=config.transport.retries,
            baud=config.transport.baud,
            log_wire=args.log_wire,
        )
        proxy.error.connect(
            lambda text, port=result.port: print(f"  ! {port}: {text}")
        )
        proxies.append(proxy)
        proxy.start()

    print(f"Monitoring {len(proxies)} device(s) for {args.headless_monitor:.0f}s. "
          "Ctrl+C to stop.\n")

    def report() -> None:
        parts = []
        for proxy in proxies:
            snapshot = proxy.snapshot
            fields = [f"{proxy.port}:{snapshot.connection.value[:4]}"]
            if snapshot.tec is not None and snapshot.tec.temp_c is not None:
                fields.append(f"T={snapshot.tec.temp_c:7.3f}")
                if snapshot.tec.setpoint_c is not None:
                    fields.append(f"->{snapshot.tec.setpoint_c:6.2f}")
                fields.append("TEC" + ("+" if snapshot.tec.output_on else "-"))
            if snapshot.laser is not None and snapshot.laser.current_ma is not None:
                fields.append(f"I={snapshot.laser.current_ma:7.2f}mA")
                fields.append("LAS" + ("+" if snapshot.laser.output_on else "-"))
            parts.append(" ".join(fields))
        print(" | ".join(parts))

    ticker = QTimer()
    ticker.setInterval(500)
    ticker.timeout.connect(report)
    ticker.start()

    QTimer.singleShot(int(args.headless_monitor * 1000), app.quit)

    try:
        app.exec()
    except KeyboardInterrupt:  # pragma: no cover - interactive
        pass

    print("\nShutting down...")
    total_desyncs = 0
    total_dropped = 0
    for proxy in proxies:
        info = proxy.diagnostics()
        stats = info["latency"]
        total_desyncs += info["desyncs"]
        total_dropped += info["dropped_rounds"]
        latency = (
            f"{stats['median_ms']:.1f} ms median over {int(stats['count'])}"
            if stats
            else "no transactions"
        )
        print(f"  {info['port']}: {latency}")
        proxy.stop()
    print(f"  desyncs recovered: {total_desyncs}, poll rounds dropped: {total_dropped}")
    return 0


# ----------------------------------------------------------------------


def run_gui(args, config: AppConfig, config_path, backend: Backend, note: str) -> int:
    from .ui.app import run

    return run(args, config, config_path, backend, note)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    setup_logging(args.verbose, args.log_wire)

    config, config_path, note = load_config(args.config)
    if note:
        print(f"config: {note}", file=sys.stderr)
    if args.log_wire:
        config.transport.wire_log = True

    try:
        backend = make_backend(args, config)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.scan_only:
        return run_scan(args, config, backend)
    if args.headless_monitor is not None:
        return run_headless(args, config, backend)
    return run_gui(args, config, config_path, backend, note)


if __name__ == "__main__":
    sys.exit(main())

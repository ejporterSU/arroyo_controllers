"""Entry point: ``python run_arroyo.py [options]``.

Runs the GUI, against real hardware or against the simulator (``--simulate``),
which needs no instruments attached.
"""

from __future__ import annotations

import argparse
import logging
import sys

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
        "--verbose", "-v", action="count", default=0,
        help="more logging (repeatable)",
    )
    parser.add_argument("--version", action="version", version=f"arroyoctl {__version__}")
    return parser


def setup_logging(verbose: int) -> None:
    """Log to stderr. WARNING by default, -v for INFO, -vv for DEBUG.

    There used to be a --log-wire mode writing every command to a rotating file.
    The in-app console shows the same traffic where it can actually be seen, so
    the file and its handler are gone.
    """
    level = logging.WARNING
    if verbose == 1:
        level = logging.INFO
    elif verbose >= 2:
        level = logging.DEBUG
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stderr,
    )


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


def run_gui(args, config: AppConfig, config_path, backend: Backend, note: str) -> int:
    from .ui.app import run

    return run(args, config, config_path, backend, note)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    setup_logging(args.verbose)

    config, config_path, note = load_config(args.config)
    if note:
        print(f"config: {note}", file=sys.stderr)

    try:
        backend = make_backend(args, config)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    return run_gui(args, config, config_path, backend, note)


if __name__ == "__main__":
    sys.exit(main())

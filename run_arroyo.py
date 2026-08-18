#!/usr/bin/env python
"""Launcher for Arroyo Panel.

    python run_arroyo.py                       # GUI, real hardware
    python run_arroyo.py --simulate            # GUI, simulated instruments
    python run_arroyo.py --scan-only           # identify what is plugged in
    python run_arroyo.py --help
"""

import sys

from arroyoctl.__main__ import main

if __name__ == "__main__":
    sys.exit(main())

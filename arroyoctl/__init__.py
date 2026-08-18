"""Arroyo Panel - compact controller for Arroyo Instruments TEC / laser sources.

Layered so the control path imports without Qt:

    scpi        pure command strings + reply parsers      (no serial, no Qt)
    transport   serial framing, retry, desync recovery    (no Qt)
    ramp        temperature ramp state machine            (no Qt, injected clock)
    config      JSON persistence                          (no Qt)
    sim         instrument simulator behind a fake port   (no Qt)
    ioworker    per-device QThread worker                 (Qt)
    device      ChannelSet abstraction for the UI         (Qt)
    ui          widgets                                   (Qt)
"""

__version__ = "0.1.0"

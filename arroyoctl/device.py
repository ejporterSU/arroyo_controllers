"""The seam that makes every device topology look the same to the UI.

A panel binds to a :class:`ChannelSet`, which has an optional temperature
channel and an optional current channel. That single indirection collapses four
cases into one widget:

===================  ==========================================================
TEC-only unit        one worker, ``laser`` is None
Current-only unit    one worker, ``tec`` is None
Real ComboSource     one worker, both channels, one serial port
**Virtual combo**    **two workers** -- temperature from one, current from the
                     other -- presented as a single panel
===================  ==========================================================

:class:`DevicePanel` never branches on device type. The only visible difference
for a virtual combo is a split status dot and a second health rail, so that when
one of its two links degrades you can see *which box* stopped answering.
"""

from __future__ import annotations

import logging

from PySide6.QtCore import QMetaObject, QObject, QThread, Qt, Signal

from . import scpi
from .ioworker import DeviceWorker
from .scpi import CAPS_NONE, Capabilities, IdnInfo
from .state import (
    CommandAck,
    ConnectionState,
    DeviceSnapshot,
    LaserState,
    TecState,
    TempLimits,
)

log = logging.getLogger(__name__)

# Keep this margin away from a hardware limit when clamping, so a rounding
# difference between us and the firmware cannot produce a refused write.
LIMIT_MARGIN_C = 0.05
LIMIT_MARGIN_MA = 0.5

# Worst-first, for reporting a pair's combined health.
_BADNESS = {
    ConnectionState.FAULT: 6,
    ConnectionState.DISCONNECTED: 5,
    ConnectionState.STANDBY: 4,
    ConnectionState.OPENING: 3,
    ConnectionState.IDENTIFYING: 2,
    ConnectionState.DEGRADED: 1,
    ConnectionState.ONLINE: 0,
}


def worse(a: ConnectionState, b: ConnectionState) -> ConnectionState:
    return a if _BADNESS[a] >= _BADNESS[b] else b


class DeviceProxy(QObject):
    """GUI-thread handle on one physical instrument.

    Owns the QThread and the worker, holds the most recent snapshot, and turns
    UI calls into queued slot invocations. Nothing above this class touches a
    thread or a serial port.
    """

    snapshot_changed = Signal(object)  # DeviceSnapshot
    ack = Signal(object)  # CommandAck
    connection_changed = Signal(object, str)
    error = Signal(str)
    identified = Signal(object)  # IdnInfo
    wire = Signal(object)  # WireEvent, for the console

    # Requests, connected to worker slots. Using signals rather than direct
    # calls is what makes the thread hop automatic and safe.
    _request_tec_setpoint = Signal(float)
    _request_laser_current = Signal(float)
    _request_tec_output = Signal(bool)
    _request_laser_output = Signal(bool)
    _request_panic_off = Signal()
    _request_identify = Signal()
    _request_reconnect = Signal()
    _request_disconnect = Signal()
    _request_connect = Signal()
    _request_shutdown = Signal()

    def __init__(self, device_id: str, port: str, factory, parent=None, **worker_kwargs):
        super().__init__(parent)
        self.device_id = device_id
        self.port = port
        self._snapshot = DeviceSnapshot(device_id=device_id, port=port)

        self._thread = QThread()
        self._thread.setObjectName(f"dev-{device_id}")
        self._worker = DeviceWorker(device_id, port, factory, **worker_kwargs)
        self._worker.moveToThread(self._thread)

        self._thread.started.connect(self._worker.on_thread_started)
        self._worker.snapshot.connect(self._on_snapshot)
        self._worker.ack.connect(self.ack)
        self._worker.connection_changed.connect(self.connection_changed)
        self._worker.device_error.connect(self.error)
        self._worker.identified.connect(self.identified)
        self._worker.wire.connect(self.wire)

        self._request_tec_setpoint.connect(self._worker.set_tec_setpoint)
        self._request_laser_current.connect(self._worker.set_laser_current)
        self._request_tec_output.connect(self._worker.set_tec_output)
        self._request_laser_output.connect(self._worker.set_laser_output)
        self._request_panic_off.connect(self._worker.panic_laser_off)
        self._request_identify.connect(self._worker.identify)
        self._request_reconnect.connect(self._worker.reconnect)
        self._request_disconnect.connect(self._worker.disconnect_link)
        self._request_connect.connect(self._worker.connect_link)
        self._request_shutdown.connect(self._worker.shutdown)

    # -- lifecycle ------------------------------------------------------

    def start(self) -> None:
        self._thread.start()

    def stop(self, timeout_ms: int = 2000) -> None:
        """Shut the worker down and join its thread.

        The shutdown is invoked *blocking* rather than emitted as a queued
        signal, because a queued invocation races quit(): the event loop can exit
        with the slot still sitting in its queue, so the worker never runs it at
        all. That was invisible while shutdown only closed a port the OS would
        close anyway -- it stopped being invisible once shutdown had to send
        LOCAL to hand the front panel back.

        Bounded, despite blocking: _pump runs exactly one transaction per
        event-loop turn, so this waits for one transaction at most.
        """
        if not self._thread.isRunning():
            return
        QMetaObject.invokeMethod(
            self._worker, "shutdown", Qt.BlockingQueuedConnection
        )
        self._thread.quit()
        if not self._thread.wait(timeout_ms):  # pragma: no cover - shutdown race
            log.warning("worker thread for %s did not stop; terminating", self.port)
            self._thread.terminate()
            self._thread.wait(500)

    # -- state ----------------------------------------------------------

    @property
    def snapshot(self) -> DeviceSnapshot:
        return self._snapshot

    def _on_snapshot(self, snapshot: DeviceSnapshot) -> None:
        self._snapshot = snapshot
        self.snapshot_changed.emit(snapshot)

    # -- commands -------------------------------------------------------

    def set_tec_setpoint(self, celsius: float) -> None:
        self._request_tec_setpoint.emit(float(celsius))

    def set_laser_current(self, milliamps: float) -> None:
        self._request_laser_current.emit(float(milliamps))

    def set_tec_output(self, on: bool) -> None:
        self._request_tec_output.emit(bool(on))

    def set_laser_output(self, on: bool) -> None:
        self._request_laser_output.emit(bool(on))

    def panic_laser_off(self) -> None:
        self._request_panic_off.emit()

    def identify(self) -> None:
        self._request_identify.emit()

    def reconnect(self) -> None:
        self._request_reconnect.emit()

    def disconnect_link(self) -> None:
        self._request_disconnect.emit()

    def connect_link(self) -> None:
        self._request_connect.emit()

    @property
    def parked(self) -> bool:
        return self._snapshot.connection.is_parked

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<DeviceProxy {self.device_id} {self.port}>"


class ChannelSet(QObject):
    """What one panel binds to. Uniform across every device topology."""

    changed = Signal()  # any state changed; the panel re-reads properties
    ack = Signal(object)  # CommandAck
    error = Signal(str)
    clamped = Signal(str, float)  # channel ("tec"/"laser"), the value used

    def __init__(
        self,
        panel_id: str,
        name: str = "",
        expected_caps: Capabilities = CAPS_NONE,
        parent=None,
    ):
        super().__init__(parent)
        self.panel_id = panel_id
        self.name = name
        # What config says this panel is. Panel geometry comes from here, not
        # from the live snapshot, so a device that is absent or still connecting
        # still renders its rows -- greyed out -- instead of appearing to have
        # vanished.
        self.expected_caps = expected_caps

        # Host-side committed targets. These, not the last readback, are what
        # nudges accumulate against -- see nudge_tec_setpoint.
        self._tec_target: float | None = None
        self._laser_target: float | None = None
        self._tec_dirty = False
        self._laser_dirty = False
        self.ramp_active = False


    # -- capability -----------------------------------------------------

    @property
    def has_tec(self) -> bool:
        return self.expected_caps.tec or self.tec is not None

    @property
    def has_laser(self) -> bool:
        return self.expected_caps.laser or self.laser is not None

    @property
    def link(self) -> str:
        """``"single"``, ``"combo"`` or ``"virtual"``."""
        raise NotImplementedError

    @property
    def caps(self) -> Capabilities:
        raise NotImplementedError

    # -- state ----------------------------------------------------------

    @property
    def tec(self) -> TecState | None:
        raise NotImplementedError

    @property
    def laser(self) -> LaserState | None:
        raise NotImplementedError

    @property
    def connection(self) -> ConnectionState:
        raise NotImplementedError

    @property
    def tec_connection(self) -> ConnectionState:
        return self.connection

    @property
    def laser_connection(self) -> ConnectionState:
        return self.connection

    @property
    def idns(self) -> list[IdnInfo]:
        raise NotImplementedError

    @property
    def ports(self) -> list[str]:
        raise NotImplementedError

    @property
    def device_ids(self) -> list[str]:
        raise NotImplementedError

    @property
    def tec_limits(self) -> TempLimits:
        tec = self.tec
        return tec.limits if tec is not None else TempLimits()

    @property
    def tec_target(self) -> float | None:
        """The committed temperature setpoint, or None until one is confirmed."""
        return self._tec_target

    @property
    def laser_target(self) -> float | None:
        return self._laser_target

    # -- clamping -------------------------------------------------------

    def effective_temp_range(self) -> tuple[float | None, float | None]:
        """Hardware limits, less a margin that absorbs rounding."""
        limits = self.tec_limits
        low = limits.low_c + LIMIT_MARGIN_C if limits.low_c is not None else None
        high = limits.high_c - LIMIT_MARGIN_C if limits.high_c is not None else None
        return low, high

    def effective_current_max(self) -> float | None:
        laser = self.laser
        high = None
        if laser is not None and laser.limit_ma is not None:
            high = laser.limit_ma - LIMIT_MARGIN_MA
        return high

    def clamp_temp(self, celsius: float) -> tuple[float, bool]:
        """Clamp to the effective range. Returns ``(value, was_clamped)``."""
        low, high = self.effective_temp_range()
        value = celsius
        if high is not None:
            value = min(value, high)
        if low is not None:
            value = max(value, low)
        return value, abs(value - celsius) > 1e-9

    def clamp_current(self, milliamps: float) -> tuple[float, bool]:
        value = max(0.0, milliamps)
        high = self.effective_current_max()
        if high is not None:
            value = min(value, high)
        return value, abs(value - milliamps) > 1e-9

    # -- commands -------------------------------------------------------

    def set_tec_setpoint(self, celsius: float, *, clamp: bool = True) -> None:
        """Write a temperature setpoint.

        ``clamp=False`` is for restoring a ramp's base setpoint. That value was
        read back from the instrument, so it is by definition acceptable to it,
        whereas the effective range can have tightened since -- and clamping the
        restore would park the laser at the new bound instead of returning it to
        its lock point.
        """
        value = celsius
        if clamp:
            value, was_clamped = self.clamp_temp(celsius)
            if was_clamped:
                # Never clamp silently: the panel flashes the field so the user
                # knows the number they asked for is not the number in the box.
                log.info("%s: temperature request %.3f clamped to %.3f",
                         self.panel_id, celsius, value)
                self.clamped.emit("tec", value)
        self._tec_target = round(value, scpi.TEMP_DECIMALS)
        self._tec_dirty = True
        self._send_tec_setpoint(self._tec_target)
        self.changed.emit()

    def nudge_tec_setpoint(self, delta_c: float) -> None:
        """Step the setpoint by ``delta_c``.

        The step accumulates against the committed target, not against the last
        readback. Reading back first would lose clicks: the setpoint readback is
        on the 5 s slow tier, so rapid nudging would repeatedly add to the same
        stale value. If no setpoint has been confirmed yet there is nothing safe
        to add to, so the nudge is refused and the panel shows "syncing".
        """
        if self._tec_target is None:
            log.debug("%s: nudge ignored, no confirmed setpoint yet", self.panel_id)
            return
        self.set_tec_setpoint(round(self._tec_target + delta_c, 4))

    def set_laser_current(self, milliamps: float) -> None:
        value, was_clamped = self.clamp_current(milliamps)
        if was_clamped:
            log.info("%s: current request %.2f clamped to %.2f",
                     self.panel_id, milliamps, value)
            self.clamped.emit("laser", value)
        self._laser_target = round(value, scpi.CURRENT_DECIMALS)
        self._laser_dirty = True
        self._send_laser_current(self._laser_target)
        self.changed.emit()

    def nudge_laser_current(self, delta_ma: float) -> None:
        if self._laser_target is None:
            return
        self.set_laser_current(round(self._laser_target + delta_ma, 4))

    def set_tec_output(self, on: bool) -> None:
        raise NotImplementedError

    def set_laser_output(self, on: bool) -> None:
        raise NotImplementedError

    def identify(self) -> None:
        raise NotImplementedError

    def reconnect(self) -> None:
        raise NotImplementedError

    def disconnect_link(self) -> None:
        """Release the port(s) and stay off until connect_link()."""
        raise NotImplementedError

    def connect_link(self) -> None:
        raise NotImplementedError

    @property
    def parked(self) -> bool:
        """True only when every link this panel owns is deliberately off."""
        raise NotImplementedError

    # -- subclass hooks -------------------------------------------------

    def _send_tec_setpoint(self, celsius: float) -> None:
        raise NotImplementedError

    def _send_laser_current(self, milliamps: float) -> None:
        raise NotImplementedError

    # -- shared plumbing ------------------------------------------------

    def _absorb_snapshot(self) -> None:
        """Re-sync committed targets from readback when nothing is in flight.

        Adopting a front-panel change is desirable -- that is how the GUI
        notices someone turning the knob on the box. What must not happen is
        adopting a stale reading while our own write is still on the wire, or
        while a ramp is driving the setpoint.
        """
        tec = self.tec
        if tec is not None and tec.setpoint_c is not None:
            if not self._tec_dirty and not self.ramp_active:
                self._tec_target = tec.setpoint_c
        laser = self.laser
        if laser is not None and laser.setpoint_ma is not None:
            if not self._laser_dirty:
                self._laser_target = laser.setpoint_ma
        self.changed.emit()

    def _absorb_ack(self, ack: CommandAck) -> None:
        if ack.tag == "tec_setpoint":
            self._tec_dirty = False
            if ack.ok and ack.confirmed and isinstance(ack.actual, float):
                self._tec_target = ack.actual
        elif ack.tag == "laser_setpoint":
            self._laser_dirty = False
            if ack.ok and ack.confirmed and isinstance(ack.actual, float):
                self._laser_target = ack.actual
        self.ack.emit(ack)
        self.changed.emit()

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<{type(self).__name__} {self.panel_id} {self.link}>"


class SingleDeviceChannels(ChannelSet):
    """One physical unit: TEC-only, current-only, or a real ComboSource."""

    def __init__(
        self,
        panel_id: str,
        proxy: DeviceProxy,
        name: str = "",
        expected_caps: Capabilities = CAPS_NONE,
        parent=None,
    ):
        super().__init__(panel_id, name, expected_caps, parent)
        self.proxy = proxy
        proxy.snapshot_changed.connect(lambda _s: self._absorb_snapshot())
        proxy.ack.connect(self._absorb_ack)
        proxy.error.connect(self.error)

    @property
    def link(self) -> str:
        return "combo" if (self.has_tec and self.has_laser) else "single"

    @property
    def caps(self) -> Capabilities:
        return self.proxy.snapshot.caps

    @property
    def tec(self) -> TecState | None:
        return self.proxy.snapshot.tec

    @property
    def laser(self) -> LaserState | None:
        return self.proxy.snapshot.laser

    @property
    def connection(self) -> ConnectionState:
        return self.proxy.snapshot.connection

    @property
    def idns(self) -> list[IdnInfo]:
        info = self.proxy.snapshot.idn
        return [info] if info is not None else []

    @property
    def ports(self) -> list[str]:
        return [self.proxy.port]

    @property
    def device_ids(self) -> list[str]:
        return [self.proxy.device_id]

    def _send_tec_setpoint(self, celsius: float) -> None:
        self.proxy.set_tec_setpoint(celsius)

    def _send_laser_current(self, milliamps: float) -> None:
        self.proxy.set_laser_current(milliamps)

    def set_tec_output(self, on: bool) -> None:
        self.proxy.set_tec_output(on)

    def set_laser_output(self, on: bool) -> None:
        self.proxy.set_laser_output(on)

    def panic_laser_off(self) -> None:
        if self.has_laser:
            self.proxy.panic_laser_off()

    def identify(self) -> None:
        self.proxy.identify()

    def reconnect(self) -> None:
        self.proxy.reconnect()

    def disconnect_link(self) -> None:
        self.proxy.disconnect_link()

    def connect_link(self) -> None:
        self.proxy.connect_link()

    @property
    def parked(self) -> bool:
        return self.proxy.parked


class PairedChannels(ChannelSet):
    """A virtual combo: temperature from one unit, current from another.

    Deliberately identical to a real combo in geometry and interaction -- from
    an operating standpoint they *are* the same object. What it does not hide is
    that there are two instruments and two links, because when one drops, "the
    panel is red" is not actionable but "the current controller on COM9 stopped
    responding" is.
    """

    def __init__(
        self,
        panel_id: str,
        tec_proxy: DeviceProxy,
        laser_proxy: DeviceProxy,
        name: str = "",
        parent=None,
    ):
        # A pair has both channels by construction.
        super().__init__(panel_id, name, Capabilities(tec=True, laser=True), parent)
        self.tec_proxy = tec_proxy
        self.laser_proxy = laser_proxy

        for proxy in (tec_proxy, laser_proxy):
            proxy.snapshot_changed.connect(lambda _s: self._absorb_snapshot())
            proxy.ack.connect(self._absorb_ack)
        tec_proxy.error.connect(lambda text: self.error.emit(f"[TEC] {text}"))
        laser_proxy.error.connect(lambda text: self.error.emit(f"[LAS] {text}"))

    @property
    def link(self) -> str:
        return "virtual"

    @property
    def caps(self) -> Capabilities:
        return self.expected_caps

    @property
    def tec(self) -> TecState | None:
        return self.tec_proxy.snapshot.tec

    @property
    def laser(self) -> LaserState | None:
        return self.laser_proxy.snapshot.laser

    @property
    def connection(self) -> ConnectionState:
        return worse(self.tec_connection, self.laser_connection)

    @property
    def tec_connection(self) -> ConnectionState:
        return self.tec_proxy.snapshot.connection

    @property
    def laser_connection(self) -> ConnectionState:
        return self.laser_proxy.snapshot.connection

    @property
    def idns(self) -> list[IdnInfo]:
        return [
            info
            for info in (self.tec_proxy.snapshot.idn, self.laser_proxy.snapshot.idn)
            if info is not None
        ]

    @property
    def ports(self) -> list[str]:
        return [self.tec_proxy.port, self.laser_proxy.port]

    @property
    def device_ids(self) -> list[str]:
        return [self.tec_proxy.device_id, self.laser_proxy.device_id]

    def _send_tec_setpoint(self, celsius: float) -> None:
        self.tec_proxy.set_tec_setpoint(celsius)

    def _send_laser_current(self, milliamps: float) -> None:
        self.laser_proxy.set_laser_current(milliamps)

    def set_tec_output(self, on: bool) -> None:
        self.tec_proxy.set_tec_output(on)

    def set_laser_output(self, on: bool) -> None:
        self.laser_proxy.set_laser_output(on)

    def panic_laser_off(self) -> None:
        self.laser_proxy.panic_laser_off()

    def identify(self) -> None:
        self.tec_proxy.identify()
        self.laser_proxy.identify()

    def reconnect(self) -> None:
        self.tec_proxy.reconnect()
        self.laser_proxy.reconnect()

    def disconnect_link(self) -> None:
        self.tec_proxy.disconnect_link()
        self.laser_proxy.disconnect_link()

    def connect_link(self) -> None:
        self.tec_proxy.connect_link()
        self.laser_proxy.connect_link()

    @property
    def parked(self) -> bool:
        """Both halves, so a half-parked pair parks the rest on the next click."""
        return self.tec_proxy.parked and self.laser_proxy.parked

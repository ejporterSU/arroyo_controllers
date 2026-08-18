"""Application bootstrap: build the object graph, wire it, run the event loop.

Also the home of the shutdown sequence, which has one job that must not be
skipped: a ramp changed a setpoint, so the ramp has to put it back. Outputs are
deliberately left alone (Arroyo hardware holds its own state, and closing a
control window should not kill running lasers), but a value *we* moved is a value
we owe back.
"""

from __future__ import annotations

import logging
import sys
import time

from PySide6.QtCore import QByteArray, QEventLoop, QLockFile, QTimer
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication, QMessageBox

from .. import scpi
from ..config import AppConfig, DeviceConfig, PanelConfig, save_config
from ..device import DeviceProxy, PairedChannels, SingleDeviceChannels
from ..rampservice import RampService
from ..scpi import CAPS_NONE, Capabilities
from .main_window import MainWindow
from .style import build_metrics, palette_for, stylesheet, ui_family

log = logging.getLogger(__name__)

CONFIG_SAVE_DEBOUNCE_MS = 1000
# Generous, because it is a hard cap rather than a delay: the wait ends as soon
# as every restore is acknowledged, which normally takes ~200 ms.
SHUTDOWN_RESTORE_TIMEOUT_MS = 4000


class Application:
    """Holds the wiring so nothing has to be a module-level global."""

    def __init__(self, args, config: AppConfig, config_path, backend, note: str):
        self.args = args
        self.config = config
        self.config_path = config_path
        self.backend = backend
        self.note = note

        self.qt = QApplication.instance() or QApplication(sys.argv)
        self.qt.setApplicationName("Arroyo Panel")
        self.qt.setOrganizationName("Kasevich Group")

        font = QFont(ui_family())
        font.setPointSizeF(config.ui.ui_scale * 8.5 / 100.0)
        self.qt.setFont(font)

        self.palette = palette_for(config.ui.theme)
        self.metrics = build_metrics(config.ui.ui_scale, config.ui.density)
        self.qt.setStyleSheet(stylesheet(self.palette, self.metrics))

        self.proxies: dict[str, DeviceProxy] = {}
        self.channel_sets: dict[str, object] = {}
        self._shutting_down = False

        self.ramps = RampService(persist=self._persist_active_ramps)
        self.window = MainWindow(
            config, self.palette, self.metrics, self.ramps,
            simulated=backend.simulated, sim_registry=backend.registry,
        )
        self.window.config_changed.connect(self._schedule_save)
        self.window.setup_button.clicked.connect(self.open_setup)
        if hasattr(self.window, "simdock_button"):
            self.window.simdock_button.clicked.connect(self.open_simdock)

        self._save_timer = QTimer(self.window)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(CONFIG_SAVE_DEBOUNCE_MS)
        self._save_timer.timeout.connect(self.save_now)

        self.qt.aboutToQuit.connect(self._on_about_to_quit)
        try:
            # Windows logoff / shutdown, so a session ending does not strand a
            # ramped setpoint.
            self.qt.commitDataRequest.connect(lambda _manager: self.shutdown())
        except (AttributeError, TypeError):  # pragma: no cover - platform dependent
            pass

    # ------------------------------------------------------------------
    # Device graph
    # ------------------------------------------------------------------

    def build_devices(self) -> None:
        """Create one proxy per configured instrument and one panel per entry."""
        self.window.clear_panels()
        for proxy in self.proxies.values():
            proxy.stop()
        self.proxies.clear()
        self.channel_sets.clear()

        needed = self.config.used_device_ids()
        for entry in self.config.devices:
            if entry.id in needed and entry.enabled:
                self.proxies[entry.id] = self._make_proxy(entry)

        for panel_config in self.config.ordered_panels():
            channels = self._make_channels(panel_config)
            if channels is None:
                continue
            self.channel_sets[panel_config.panel_id] = channels
            self.window.add_panel(channels, panel_config)

        self.window.reflow()
        for proxy in self.proxies.values():
            proxy.start()

    def _make_proxy(self, entry: DeviceConfig) -> DeviceProxy:
        transport = self.config.transport
        override = entry.capabilities() if entry.caps_override else None
        return DeviceProxy(
            entry.id,
            entry.last_port,
            self.backend.factory,
            expected_serial=entry.serial,
            caps_override=override,
            laser_units=entry.laser_units,
            fast_ms=self.config.polling.fast_ms,
            slow_ms=self.config.polling.slow_ms,
            errstr_ms=self.config.polling.errstr_ms,
            read_timeout_s=transport.read_timeout_s,
            write_timeout_s=transport.write_timeout_s,
            retries=transport.retries,
            write_debounce_ms=transport.write_debounce_ms,
            backoff_s=tuple(transport.reconnect_backoff_s),
            baud=transport.baud,
            log_wire=transport.wire_log,
        )

    def _make_channels(self, panel_config: PanelConfig):
        """Pick the ChannelSet flavour. This is the whole combo abstraction."""
        tec_id, laser_id = panel_config.tec_device, panel_config.laser_device
        tec_proxy = self.proxies.get(tec_id) if tec_id else None
        laser_proxy = self.proxies.get(laser_id) if laser_id else None
        if tec_proxy is None and laser_proxy is None:
            log.warning("panel %s references no available device", panel_config.panel_id)
            return None

        name = panel_config.nickname
        if tec_proxy is not None and laser_proxy is not None and tec_id != laser_id:
            channels = PairedChannels(
                panel_config.panel_id, tec_proxy, laser_proxy, name
            )
        else:
            proxy = tec_proxy or laser_proxy
            expected = self._expected_caps(panel_config)
            channels = SingleDeviceChannels(
                panel_config.panel_id, proxy, name, expected
            )

        channels.soft_min_c = panel_config.safety.tec_soft_min_c
        channels.soft_max_c = panel_config.safety.tec_soft_max_c
        channels.soft_max_ma = panel_config.safety.laser_soft_max_ma
        return channels

    def _expected_caps(self, panel_config: PanelConfig) -> Capabilities:
        """What the panel should show before anything has connected."""
        tec = self.config.device(panel_config.tec_device)
        laser = self.config.device(panel_config.laser_device)
        has_tec = bool(panel_config.tec_device) and (
            tec is None or tec.capabilities().tec
        )
        has_laser = bool(panel_config.laser_device) and (
            laser is None or laser.capabilities().laser
        )
        if not (has_tec or has_laser):
            return CAPS_NONE
        return Capabilities(tec=has_tec, laser=has_laser)

    # ------------------------------------------------------------------
    # Dialogs
    # ------------------------------------------------------------------

    def open_setup(self) -> None:
        from .setup_dialog import SetupDialog

        dialog = SetupDialog(self.config, self.backend, self.window)
        if dialog.exec():
            self.config = dialog.result_config()
            self.window.config = self.config
            self.save_now()
            self.build_devices()

    def open_simdock(self) -> None:
        from .simdock import SimDock

        if getattr(self, "_simdock", None) is None:
            self._simdock = SimDock(self.backend.registry, self.window)
        self._simdock.show()
        self._simdock.raise_()

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def _schedule_save(self) -> None:
        if not self._save_timer.isActive():
            self._save_timer.start()

    def save_now(self) -> None:
        try:
            save_config(self.config, self.config_path)
        except OSError as exc:
            log.error("could not save config to %s: %s", self.config_path, exc)

    def _persist_active_ramps(self, records) -> None:
        """Written synchronously, bypassing the debounce.

        This is the only cover for a hard crash or a power cut, where none of the
        shutdown code runs: on the next launch the record says which setpoint was
        moved and what it was before.
        """
        self.config.active_ramps = list(records)
        self.save_now()

    # ------------------------------------------------------------------
    # Crash recovery
    # ------------------------------------------------------------------

    def offer_recovery(self) -> None:
        records = [
            record for record in self.config.active_ramps
            if self.config.panel(record.panel_id) is not None
        ]
        if not records:
            if self.config.active_ramps:
                self.config.active_ramps = []
                self._schedule_save()
            return
        log.warning("%d interrupted ramp(s) found in config", len(records))
        self.window.show_recovery(records, self._restore_recorded)

    def _restore_recorded(self, records) -> None:
        for record in records:
            channels = self.channel_sets.get(record.panel_id)
            if channels is None:
                continue
            if not channels.connection.is_usable:
                log.warning("%s not connected; cannot restore %.3f",
                            record.panel_id, record.base_setpoint_c)
                continue
            # clamp=False: the recorded value came from the instrument.
            channels.set_tec_setpoint(record.base_setpoint_c, clamp=False)
            log.info("restored %s to %.3f", record.panel_id, record.base_setpoint_c)
        self.config.active_ramps = []
        self.save_now()

    # ------------------------------------------------------------------
    # Shutdown
    # ------------------------------------------------------------------

    def shutdown(self) -> None:
        """Restore ramp setpoints, save, and stop every worker thread.

        Outputs are left as they are, by design. But a ramp moved a setpoint, so
        the restore is unconditional -- and it waits for the acknowledgement,
        inside a nested event loop rather than a blocking wait, so paint events
        still process and the window does not look hung.
        """
        if self._shutting_down:
            return
        self._shutting_down = True

        running = self.ramps.abort_all(reason="shutdown")
        if running:
            log.info("restoring base setpoints for %d ramp(s)", len(running))
            self._await_restores(running, SHUTDOWN_RESTORE_TIMEOUT_MS)

        self.config.active_ramps = []
        self._save_timer.stop()
        self.save_now()

        for proxy in self.proxies.values():
            proxy.stop()
        self.proxies.clear()

    def _await_restores(self, restored: dict, timeout_ms: int) -> None:
        """Wait for each restore write to be acknowledged, with a hard time cap.

        Waiting on acknowledgements rather than on worker-thread internals keeps
        this on the right side of the thread boundary -- and a nested event loop
        rather than a blocking wait means paint events still process, so the
        window does not look hung while it finishes.

        The acknowledged *value* has to match the base setpoint. A ramp writes a
        new setpoint several times a second, so an ack that merely says "a
        temperature write completed" may well belong to the last ramp step rather
        than to the restore -- and accepting it would let shutdown proceed with the
        laser still parked at the top of the ramp.
        """
        outstanding = dict(restored)
        connections = []

        def note(ack, panel_id: str) -> None:
            if ack.tag != "tec_setpoint" or panel_id not in outstanding:
                return
            expected = outstanding[panel_id]
            value = ack.value
            if isinstance(value, (int, float)) and (
                abs(float(value) - expected) <= scpi.TEMP_TOLERANCE_C
            ):
                del outstanding[panel_id]

        for panel_id in list(outstanding):
            channels = self.channel_sets.get(panel_id)
            if channels is None:
                del outstanding[panel_id]
                continue
            handler = (lambda ack, pid=panel_id: note(ack, pid))
            channels.ack.connect(handler)
            connections.append((channels, handler))

        loop = QEventLoop()
        deadline = time.monotonic() + timeout_ms / 1000.0
        while outstanding and time.monotonic() < deadline:
            loop.processEvents(QEventLoop.AllEvents, 20)

        for channels, handler in connections:
            try:
                channels.ack.disconnect(handler)
            except (RuntimeError, TypeError):  # pragma: no cover - already gone
                pass
        if outstanding:
            log.warning(
                "%d setpoint restore(s) were not confirmed before shutdown: %s",
                len(outstanding), ", ".join(sorted(outstanding)),
            )

    def _on_about_to_quit(self) -> None:
        self.shutdown()

    # ------------------------------------------------------------------

    def run(self) -> int:
        self.build_devices()
        geometry = self.config.ui.window_geometry_b64
        if geometry:
            self.window.restoreGeometry(QByteArray.fromBase64(geometry.encode()))
        self.window.show()
        self.window.reflow()
        self.offer_recovery()

        if not self.config.devices:
            QTimer.singleShot(300, self._first_run_hint)

        exit_code = self.qt.exec()

        saved = self.window.saveGeometry().toBase64().data().decode()
        self.config.ui.window_geometry_b64 = saved
        self.save_now()
        return exit_code

    def _first_run_hint(self) -> None:
        if self.backend.simulated:
            self.open_setup()
            return
        QMessageBox.information(
            self.window,
            "No devices yet",
            "No instruments are configured.\n\n"
            "Open the ⚙ button to scan for Arroyo devices, or start with\n"
            "--simulate to try the interface without hardware.",
        )
        self.open_setup()


def run(args, config: AppConfig, config_path, backend, note: str) -> int:
    """Entry point used by ``arroyoctl.__main__``."""
    # Two copies fighting over eight COM ports is a real hazard, and on Windows
    # the loser gets opaque PermissionErrors rather than anything diagnosable.
    from ..config import default_config_dir

    lock_dir = default_config_dir()
    try:
        lock_dir.mkdir(parents=True, exist_ok=True)
        lock = QLockFile(str(lock_dir / "arroyo_panel.lock"))
        lock.setStaleLockTime(30_000)
        if not lock.tryLock(100):
            app = QApplication.instance() or QApplication(sys.argv)
            QMessageBox.warning(
                None,
                "Arroyo Panel is already running",
                "Another copy of Arroyo Panel is already running.\n\n"
                "Two copies would fight over the same serial ports.",
            )
            return 1
    except OSError:  # pragma: no cover - unwritable config dir
        lock = None

    application = Application(args, config, config_path, backend, note)
    try:
        return application.run()
    finally:
        if lock is not None:
            lock.unlock()

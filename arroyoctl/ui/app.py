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
SHUTDOWN_RESTORE_MS = 400


class Application:
    """Holds the wiring so nothing has to be a module-level global."""

    def __init__(self, args, config: AppConfig, config_path, backend, note: str):
        self.config = config
        self.config_path = config_path
        self.backend = backend

        self.qt = QApplication.instance() or QApplication(sys.argv)
        self.qt.setApplicationName("Arroyo Panel")
        self.qt.setOrganizationName("Kasevich Group")

        font = QFont(ui_family())
        font.setPointSizeF(config.ui.ui_scale * 8.5 / 100.0)
        self.qt.setFont(font)

        self.palette = palette_for()
        self.metrics = build_metrics(config.ui.ui_scale)
        self.qt.setStyleSheet(stylesheet(self.palette, self.metrics))

        self.proxies: dict[str, DeviceProxy] = {}
        self.channel_sets: dict[str, object] = {}
        self._shutting_down = False

        self.ramps = RampService()
        self.window = MainWindow(
            config, self.palette, self.metrics, self.ramps,
            simulated=backend.simulated, sim_registry=backend.registry,
        )
        self.window.config_changed.connect(self._schedule_save)
        self.window.setup_button.clicked.connect(self.open_setup)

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
                proxy = self._make_proxy(entry)
                proxy.wire.connect(self.window.console.append_event)
                self.proxies[entry.id] = proxy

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

    # ------------------------------------------------------------------
    # Shutdown
    # ------------------------------------------------------------------

    def shutdown(self) -> None:
        """Restore ramp setpoints, save, and stop every worker thread.

        Outputs are left as they are, by design. But a ramp moved a setpoint, so
        abort_all writes the original back; the pause after it is for those writes
        to reach the instruments, since stopping the workers first would discard
        them. A flat wait rather than matching acknowledgements: the write is one
        queued transaction, and 400 ms is many times what it takes.
        """
        if self._shutting_down:
            return
        self._shutting_down = True

        restored = self.ramps.abort_all(reason="shutdown")
        if restored:
            log.info("restoring base setpoints for %d ramp(s)", len(restored))
            loop = QEventLoop()
            deadline = time.monotonic() + SHUTDOWN_RESTORE_MS / 1000.0
            while time.monotonic() < deadline:
                loop.processEvents(QEventLoop.AllEvents, 20)

        self._save_timer.stop()
        self.save_now()

        for proxy in self.proxies.values():
            proxy.stop()
        self.proxies.clear()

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

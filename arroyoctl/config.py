"""Configuration: dataclasses plus atomic JSON persistence.

Qt-free, so it imports into a notebook and is directly testable.

Two decisions here carry real weight:

**Devices are identified by their instrument serial number, not by COM port.**
Windows renumbers FTDI COM assignments on replug and reboot. A port-keyed roster
eventually binds a nickname to the wrong laser, which is the one failure mode in
this application that could damage hardware. ``last_port`` is only a cache to
make startup instant.

**A real combo and a virtual combo are the same shape.** A panel names a
temperature device and a current device. If they are the same id it is one
physical ComboSource; if they differ it is an independent TEC paired with an
independent current source. There is no special case anywhere else in the app.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

log = logging.getLogger(__name__)

SCHEMA_VERSION = 1
APP_DIR_NAME = "ArroyoPanel"
CONFIG_NAME = "config.json"


# ----------------------------------------------------------------------
# Safe typed readers. A malformed config must degrade to defaults, never
# crash the app -- losing your nicknames is annoying, not being able to
# turn a laser off is not.
# ----------------------------------------------------------------------


def _dict(data, key: str) -> dict:
    value = data.get(key)
    return value if isinstance(value, dict) else {}


def _str(data, key: str, default: str = "") -> str:
    value = data.get(key, default)
    return value if isinstance(value, str) else default


def _float(data, key: str, default: float | None) -> float | None:
    value = data.get(key, default)
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _int(data, key: str, default: int) -> int:
    try:
        return int(data.get(key, default))
    except (TypeError, ValueError):
        return default


def _bool(data, key: str, default: bool) -> bool:
    value = data.get(key, default)
    return value if isinstance(value, bool) else default


def _str_list(data, key: str, default: tuple[str, ...]) -> list[str]:
    value = data.get(key)
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return list(value)
    return list(default)


def _float_list(data, key: str, default: tuple[float, ...]) -> list[float]:
    value = data.get(key)
    if isinstance(value, list):
        try:
            return [float(item) for item in value]
        except (TypeError, ValueError):
            pass
    return list(default)


# ----------------------------------------------------------------------
# Sections
# ----------------------------------------------------------------------


@dataclass
class UiConfig:
    window_geometry_b64: str = ""
    columns: int = 2  # 0 means auto
    always_on_top: bool = True
    locked: bool = False
    density: str = "compact"
    ui_scale: int = 100
    theme: str = "dark"

    @classmethod
    def from_dict(cls, data: dict) -> "UiConfig":
        return cls(
            window_geometry_b64=_str(data, "window_geometry_b64"),
            columns=_int(data, "columns", 2),
            always_on_top=_bool(data, "always_on_top", True),
            locked=_bool(data, "locked", False),
            density=_str(data, "density", "compact"),
            ui_scale=_int(data, "ui_scale", 100),
            theme=_str(data, "theme", "dark"),
        )


@dataclass
class PollingConfig:
    fast_ms: int = 500
    slow_ms: int = 5000
    errstr_ms: int = 5000

    @classmethod
    def from_dict(cls, data: dict) -> "PollingConfig":
        return cls(
            fast_ms=max(100, _int(data, "fast_ms", 500)),
            slow_ms=max(500, _int(data, "slow_ms", 5000)),
            errstr_ms=max(500, _int(data, "errstr_ms", 5000)),
        )


@dataclass
class TransportConfig:
    baud: int = 38400
    read_timeout_s: float = 0.25
    write_timeout_s: float = 0.5
    retries: int = 1
    write_debounce_ms: int = 120
    reconnect_backoff_s: list[float] = field(
        default_factory=lambda: [1.0, 2.0, 4.0, 8.0, 10.0]
    )
    scan_vids: list[str] = field(default_factory=lambda: ["0x0403"])
    scan_description_patterns: list[str] = field(
        default_factory=lambda: ["USB Serial Port", "Arroyo", "FTDI"]
    )
    extra_ports: list[str] = field(default_factory=list)
    wire_log: bool = False

    @classmethod
    def from_dict(cls, data: dict) -> "TransportConfig":
        return cls(
            baud=_int(data, "baud", 38400),
            read_timeout_s=_float(data, "read_timeout_s", 0.25) or 0.25,
            write_timeout_s=_float(data, "write_timeout_s", 0.5) or 0.5,
            retries=max(0, _int(data, "retries", 1)),
            write_debounce_ms=max(0, _int(data, "write_debounce_ms", 120)),
            reconnect_backoff_s=_float_list(
                data, "reconnect_backoff_s", (1.0, 2.0, 4.0, 8.0, 10.0)
            ),
            scan_vids=_str_list(data, "scan_vids", ("0x0403",)),
            scan_description_patterns=_str_list(
                data, "scan_description_patterns",
                ("USB Serial Port", "Arroyo", "FTDI"),
            ),
            extra_ports=_str_list(data, "extra_ports", ()),
            wire_log=_bool(data, "wire_log", False),
        )

    def vids(self) -> list[int]:
        from .ports import parse_vid

        out = []
        for entry in self.scan_vids:
            try:
                out.append(parse_vid(entry))
            except (TypeError, ValueError):
                log.warning("ignoring unparseable scan_vid %r", entry)
        return out


@dataclass
class RampConfig:
    """Reinjection-locking ramp: jump up, then walk slowly back down."""

    delta_c: float = 0.30
    ascend_s: float = 0.0  # 0 means jump
    hold_s: float = 5.0  # dwell at the top so the transient settles first
    descend_s: float = 60.0
    step_quantum_c: float = 0.01
    min_write_interval_s: float = 0.25
    stall_grace_s: float = 30.0

    @classmethod
    def from_dict(cls, data: dict) -> "RampConfig":
        return cls(
            delta_c=_float(data, "delta_c", 0.30) or 0.30,
            ascend_s=max(0.0, _float(data, "ascend_s", 0.0) or 0.0),
            hold_s=max(0.0, _float(data, "hold_s", 5.0) or 0.0),
            descend_s=max(0.1, _float(data, "descend_s", 60.0) or 60.0),
            step_quantum_c=max(0.001, _float(data, "step_quantum_c", 0.01) or 0.01),
            min_write_interval_s=max(
                0.0, _float(data, "min_write_interval_s", 0.25) or 0.0
            ),
            stall_grace_s=max(0.0, _float(data, "stall_grace_s", 30.0) or 0.0),
        )


@dataclass
class SafetyConfig:
    """Per-panel soft limits, always tighter than the instrument's own."""

    tec_soft_min_c: float | None = None
    tec_soft_max_c: float | None = None
    laser_soft_max_ma: float | None = None

    @classmethod
    def from_dict(cls, data: dict) -> "SafetyConfig":
        return cls(
            tec_soft_min_c=_float(data, "tec_soft_min_c", None),
            tec_soft_max_c=_float(data, "tec_soft_max_c", None),
            laser_soft_max_ma=_float(data, "laser_soft_max_ma", None),
        )


@dataclass
class DeviceConfig:
    """One physical instrument, identified by its own serial number."""

    id: str
    serial: str = ""
    model: str = ""
    last_port: str = ""
    ftdi_serial: str = ""
    caps_tec: bool = False
    caps_laser: bool = False
    caps_source: str = "probe"
    caps_override: str | None = None  # None | "tec" | "current" | "combo"
    laser_units: str = "mA"
    enabled: bool = True

    @classmethod
    def from_dict(cls, data: dict) -> "DeviceConfig":
        caps = _dict(data, "caps")
        override = data.get("caps_override")
        return cls(
            id=_str(data, "id"),
            serial=_str(data, "serial"),
            model=_str(data, "model"),
            last_port=_str(data, "last_port"),
            ftdi_serial=_str(data, "ftdi_serial"),
            caps_tec=_bool(caps, "tec", False),
            caps_laser=_bool(caps, "laser", False),
            caps_source=_str(data, "caps_source", "probe"),
            caps_override=override if isinstance(override, str) else None,
            laser_units=_str(data, "laser_units", "mA"),
            enabled=_bool(data, "enabled", True),
        )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "serial": self.serial,
            "model": self.model,
            "last_port": self.last_port,
            "ftdi_serial": self.ftdi_serial,
            "caps": {"tec": self.caps_tec, "laser": self.caps_laser},
            "caps_source": self.caps_source,
            "caps_override": self.caps_override,
            "laser_units": self.laser_units,
            "enabled": self.enabled,
        }

    def capabilities(self):
        """Effective capabilities, honouring a manual override."""
        from .scpi import CAPS_COMBO, CAPS_LASER, CAPS_NONE, CAPS_TEC, Capabilities

        mapping = {
            "tec": CAPS_TEC,
            "current": CAPS_LASER,
            "laser": CAPS_LASER,
            "combo": CAPS_COMBO,
            "none": CAPS_NONE,
        }
        if self.caps_override:
            return mapping.get(self.caps_override.lower(), CAPS_NONE)
        return Capabilities(tec=self.caps_tec, laser=self.caps_laser)


@dataclass
class PanelConfig:
    """One panel. Names up to two devices; that is what makes combos uniform."""

    panel_id: str
    order: int = 0
    nickname: str = ""
    tec_device: str | None = None
    laser_device: str | None = None
    tec_nudges_c: list[float] = field(default_factory=lambda: [0.1, 0.01])
    laser_nudges_ma: list[float] = field(default_factory=lambda: [1.0, 0.1])
    ramp: RampConfig = field(default_factory=RampConfig)
    safety: SafetyConfig = field(default_factory=SafetyConfig)
    collapsed: bool = False

    @classmethod
    def from_dict(cls, data: dict) -> "PanelConfig":
        tec = data.get("tec_device")
        laser = data.get("laser_device")
        return cls(
            panel_id=_str(data, "panel_id"),
            order=_int(data, "order", 0),
            nickname=_str(data, "nickname"),
            tec_device=tec if isinstance(tec, str) and tec else None,
            laser_device=laser if isinstance(laser, str) and laser else None,
            tec_nudges_c=_float_list(data, "tec_nudges_c", (0.1, 0.01)),
            laser_nudges_ma=_float_list(data, "laser_nudges_ma", (1.0, 0.1)),
            ramp=RampConfig.from_dict(_dict(data, "ramp")),
            safety=SafetyConfig.from_dict(_dict(data, "safety")),
            collapsed=_bool(data, "collapsed", False),
        )

    @property
    def is_virtual_combo(self) -> bool:
        """Two different instruments presented as one panel."""
        return (
            self.tec_device is not None
            and self.laser_device is not None
            and self.tec_device != self.laser_device
        )

    @property
    def is_real_combo(self) -> bool:
        return (
            self.tec_device is not None
            and self.tec_device == self.laser_device
        )

    @property
    def link(self) -> str:
        if self.is_virtual_combo:
            return "virtual"
        if self.is_real_combo:
            return "combo"
        return "single"

    def device_ids(self) -> list[str]:
        out = []
        for device_id in (self.tec_device, self.laser_device):
            if device_id and device_id not in out:
                out.append(device_id)
        return out


@dataclass
class ActiveRamp:
    """A ramp in progress, recorded so a crash cannot strand a setpoint.

    Written synchronously at ramp start and removed on clean finish. If one of
    these survives to the next launch, the app offers to restore the recorded
    base setpoint -- the only cover for a hard crash or power loss, where none of
    our shutdown code runs.
    """

    panel_id: str
    base_setpoint_c: float
    started_utc: str = ""
    nickname: str = ""

    @classmethod
    def from_dict(cls, data: dict) -> "ActiveRamp":
        return cls(
            panel_id=_str(data, "panel_id"),
            base_setpoint_c=_float(data, "base_setpoint_c", 0.0) or 0.0,
            started_utc=_str(data, "started_utc"),
            nickname=_str(data, "nickname"),
        )


@dataclass
class AppConfig:
    schema_version: int = SCHEMA_VERSION
    backend: str = "hardware"  # "hardware" | "sim"
    sim_roster: str = "mixed3"
    ui: UiConfig = field(default_factory=UiConfig)
    polling: PollingConfig = field(default_factory=PollingConfig)
    transport: TransportConfig = field(default_factory=TransportConfig)
    default_ramp: RampConfig = field(default_factory=RampConfig)
    devices: list[DeviceConfig] = field(default_factory=list)
    panels: list[PanelConfig] = field(default_factory=list)
    active_ramps: list[ActiveRamp] = field(default_factory=list)

    # -- lookups --------------------------------------------------------

    def device(self, device_id: str | None) -> DeviceConfig | None:
        if not device_id:
            return None
        for entry in self.devices:
            if entry.id == device_id:
                return entry
        return None

    def device_by_serial(self, serial: str) -> DeviceConfig | None:
        if not serial:
            return None
        for entry in self.devices:
            if entry.serial == serial:
                return entry
        return None

    def panel(self, panel_id: str) -> PanelConfig | None:
        for entry in self.panels:
            if entry.panel_id == panel_id:
                return entry
        return None

    def ordered_panels(self) -> list[PanelConfig]:
        return sorted(self.panels, key=lambda panel: (panel.order, panel.panel_id))

    def used_device_ids(self) -> set[str]:
        used: set[str] = set()
        for panel in self.panels:
            used.update(panel.device_ids())
        return used

    def next_panel_id(self) -> str:
        taken = {panel.panel_id for panel in self.panels}
        index = 1
        while f"p{index}" in taken:
            index += 1
        return f"p{index}"

    def next_device_id(self, hint: str = "dev") -> str:
        taken = {entry.id for entry in self.devices}
        index = 1
        while f"{hint}-{index}" in taken:
            index += 1
        return f"{hint}-{index}"

    # -- serialization --------------------------------------------------

    @classmethod
    def from_dict(cls, data: dict) -> "AppConfig":
        if not isinstance(data, dict):
            return cls()
        devices = [
            DeviceConfig.from_dict(entry)
            for entry in data.get("devices", [])
            if isinstance(entry, dict) and _str(entry, "id")
        ]
        panels = [
            PanelConfig.from_dict(entry)
            for entry in data.get("panels", [])
            if isinstance(entry, dict) and _str(entry, "panel_id")
        ]
        raw_ramps = data.get("active_ramps") or []
        if isinstance(raw_ramps, dict):
            raw_ramps = [raw_ramps]
        ramps = [
            ActiveRamp.from_dict(entry)
            for entry in raw_ramps
            if isinstance(entry, dict) and _str(entry, "panel_id")
        ]
        return cls(
            schema_version=_int(data, "schema_version", SCHEMA_VERSION),
            backend=_str(data, "backend", "hardware"),
            sim_roster=_str(data, "sim_roster", "mixed3"),
            ui=UiConfig.from_dict(_dict(data, "ui")),
            polling=PollingConfig.from_dict(_dict(data, "polling")),
            transport=TransportConfig.from_dict(_dict(data, "transport")),
            default_ramp=RampConfig.from_dict(_dict(data, "default_ramp")),
            devices=devices,
            panels=panels,
            active_ramps=ramps,
        )

    def to_dict(self) -> dict:
        return {
            "schema_version": SCHEMA_VERSION,
            "backend": self.backend,
            "sim_roster": self.sim_roster,
            "ui": asdict(self.ui),
            "polling": asdict(self.polling),
            "transport": asdict(self.transport),
            "default_ramp": asdict(self.default_ramp),
            "devices": [entry.to_dict() for entry in self.devices],
            "panels": [
                {
                    "panel_id": panel.panel_id,
                    "order": panel.order,
                    "nickname": panel.nickname,
                    "tec_device": panel.tec_device,
                    "laser_device": panel.laser_device,
                    "tec_nudges_c": list(panel.tec_nudges_c),
                    "laser_nudges_ma": list(panel.laser_nudges_ma),
                    "ramp": asdict(panel.ramp),
                    "safety": asdict(panel.safety),
                    "collapsed": panel.collapsed,
                }
                for panel in self.panels
            ],
            "active_ramps": [asdict(entry) for entry in self.active_ramps],
        }


# ----------------------------------------------------------------------
# Persistence
# ----------------------------------------------------------------------


def default_config_dir() -> Path:
    appdata = os.environ.get("APPDATA")
    base = Path(appdata) if appdata else Path.home() / ".config"
    return base / APP_DIR_NAME


def resolve_config_path(explicit: str | os.PathLike | None = None) -> Path:
    """Where the config lives.

    A repo-local ``config.json`` wins over the per-user one, so a rig's layout
    can sit next to the code on a shared lab machine.
    """
    if explicit:
        return Path(explicit)
    local = Path.cwd() / CONFIG_NAME
    if local.is_file():
        return local
    return default_config_dir() / CONFIG_NAME


def load_config(path: str | os.PathLike | None = None) -> tuple[AppConfig, Path, str]:
    """Load config, falling back to the backup and then to defaults.

    Returns ``(config, path, note)`` where ``note`` is a human-readable
    description of any fallback that happened, for surfacing in the UI.
    """
    target = resolve_config_path(path)
    backup = target.with_suffix(target.suffix + ".bak")

    for candidate, description in ((target, ""), (backup, "recovered from backup")):
        if not candidate.is_file():
            continue
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.warning("could not read %s: %s", candidate, exc)
            continue
        if not isinstance(data, dict):
            # Valid JSON but the wrong shape. Silently returning defaults here
            # would discard the whole roster without telling anyone.
            log.warning("%s is not a config object (got %s)", candidate,
                        type(data).__name__)
            continue
        try:
            return AppConfig.from_dict(data), target, description
        except Exception as exc:  # pragma: no cover - defensive
            log.warning("could not interpret %s: %s", candidate, exc)
            continue

    note = ""
    if target.is_file() or backup.is_file():
        note = "config was unreadable; started from defaults"
    return AppConfig(), target, note


def save_config(config: AppConfig, path: str | os.PathLike) -> None:
    """Write the config atomically, keeping the previous version as ``.bak``.

    Temp file plus ``os.replace``, which is atomic on NTFS, so an interrupted
    write cannot leave a truncated config behind.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(config.to_dict(), indent=2, sort_keys=False)

    handle, temp_name = tempfile.mkstemp(
        dir=str(target.parent), prefix=target.name + ".", suffix=".tmp"
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        if target.is_file():
            try:
                backup = target.with_suffix(target.suffix + ".bak")
                backup.write_text(
                    target.read_text(encoding="utf-8"), encoding="utf-8"
                )
            except OSError as exc:  # pragma: no cover - best effort
                log.debug("could not refresh backup for %s: %s", target, exc)
        os.replace(temp_path, target)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise


def config_from_scan(
    config: AppConfig, results, *, keep_existing: bool = True
) -> AppConfig:
    """Merge scan results into a config, binding on serial number.

    Existing devices keep their nickname, order, pairing and overrides; only the
    port and model are refreshed. New instruments are appended with a panel each.
    """
    devices = list(config.devices) if keep_existing else []
    panels = list(config.panels) if keep_existing else []

    for result in results:
        if not getattr(result, "ok", False):
            continue
        serial = result.serial
        existing = None
        for entry in devices:
            if serial and entry.serial == serial:
                existing = entry
                break
        if existing is not None:
            index = devices.index(existing)
            devices[index] = replace(
                existing,
                last_port=result.port,
                model=result.model or existing.model,
                caps_tec=result.caps.tec,
                caps_laser=result.caps.laser,
                caps_source=result.caps_source,
                ftdi_serial=result.usb_serial or existing.ftdi_serial,
            )
            continue

        hint = "dev-combo" if result.caps.is_combo else (
            "dev-tec" if result.caps.tec else "dev-las"
        )
        device_id = _unique_device_id(devices, hint)
        devices.append(
            DeviceConfig(
                id=device_id,
                serial=serial,
                model=result.model,
                last_port=result.port,
                ftdi_serial=result.usb_serial,
                caps_tec=result.caps.tec,
                caps_laser=result.caps.laser,
                caps_source=result.caps_source,
            )
        )
        panels.append(
            PanelConfig(
                panel_id=_unique_panel_id(panels),
                order=len(panels),
                nickname="",
                tec_device=device_id if result.caps.tec else None,
                laser_device=device_id if result.caps.laser else None,
                ramp=replace(config.default_ramp),
            )
        )

    return replace(config, devices=devices, panels=panels)


def _unique_device_id(devices: list[DeviceConfig], hint: str) -> str:
    taken = {entry.id for entry in devices}
    index = 1
    while f"{hint}-{index}" in taken:
        index += 1
    return f"{hint}-{index}"


def _unique_panel_id(panels: list[PanelConfig]) -> str:
    taken = {panel.panel_id for panel in panels}
    index = 1
    while f"p{index}" in taken:
        index += 1
    return f"p{index}"

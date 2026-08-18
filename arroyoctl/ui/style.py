"""Palette, metrics and stylesheet -- every size in the app comes from here.

Two ideas do the work:

**Sizes are derived from font metrics, never hardcoded.** ``CTRL_H`` is a
multiple of the font height, panel width is a multiple of digit width, and so on.
One "UI scale" setting then rescales the whole application coherently, and
Windows display scaling at 125% needs no per-widget audit.

**No QGroupBox anywhere.** A titled group box costs roughly 25 px per section --
14 for the title and 9 of padding each side -- which is the single biggest reason
a conventional Qt panel needs three times the space this one does. A 1 px framed
QFrame with the nickname as its header row replaces it, and sections are
separated by a coloured health rail rather than by whitespace.
"""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtGui import QColor, QFont, QFontMetrics

# ----------------------------------------------------------------------
# Palette
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class Palette:
    window: str
    panel: str
    panel_alt: str
    border: str
    text: str
    dim: str
    field: str
    field_disabled: str
    green: str
    amber: str
    red: str
    blue: str
    hatch: str
    toggle_on_text: str


DARK = Palette(
    window="#1a1b1e",
    panel="#24262b",
    panel_alt="#202226",
    border="#34373d",
    text="#e8e8ea",
    dim="#9298a1",
    field="#15161a",
    field_disabled="#1e2024",
    green="#2ecc71",
    amber="#f5a623",
    red="#ff5252",
    blue="#5aa9ff",
    hatch="#2a2c31",
    toggle_on_text="#10120f",
)

LIGHT = Palette(
    window="#f2f3f5",
    panel="#ffffff",
    panel_alt="#f7f8fa",
    border="#c8ccd2",
    text="#1c1e21",
    dim="#5d646e",
    field="#ffffff",
    field_disabled="#eceef1",
    green="#12864a",
    amber="#a86500",
    red="#c62828",
    blue="#1667c8",
    hatch="#e4e6ea",
    toggle_on_text="#ffffff",
)


def palette_for(theme: str) -> Palette:
    return LIGHT if theme == "light" else DARK


# ----------------------------------------------------------------------
# Metrics
# ----------------------------------------------------------------------

# Monospace is not cosmetic here. Proportional digits have varying advance
# widths, so a value refreshing twice a second visibly shimmers and its decimal
# point walks left and right. Consolas ships with Windows 11 and guarantees
# tabular figures.
MONO_FAMILIES = ("Consolas", "Cascadia Mono", "DejaVu Sans Mono", "Courier New")
UI_FAMILIES = ("Segoe UI", "Inter", "Helvetica Neue")


@dataclass(frozen=True)
class Metrics:
    """Every dimension the widgets use, in logical pixels."""

    base_pt: float
    ctrl_h: int
    small_pt: float
    setpoint_pt: float
    meas_pt: float
    nudge_w: int
    nudge_h: int
    setpoint_w: int
    meas_w: int
    unit_w: int
    delta_w: int
    dot: int
    rail: int
    header_h: int
    row_h_tec: int
    row_h_las: int
    panel_w: int
    collapsed_h: int
    toggle_w: int
    icon_btn: int
    toolbar_h: int
    margin: int
    gap: int
    row_gap: int

    # The four buttons are laid out 2x2: rows carry the sign, columns carry the
    # magnitude. Up is up, so direction needs no decoding, and the two coarse
    # buttons end up vertically adjacent -- one 13 px hop apart rather than at
    # opposite ends of a 102 px strip. It is also 40 px narrower than four in a
    # row, which is what lets the whole temperature row fit in 300 px.
    @property
    def nudge_pad_w(self) -> int:
        return self.nudge_w * 2 + 1

    @property
    def nudge_pad_h(self) -> int:
        return self.nudge_h * 2 + 1


def _pick_family(candidates: tuple[str, ...], fallback: str) -> str:
    from PySide6.QtGui import QFontDatabase

    available = set(QFontDatabase.families())
    for family in candidates:
        if family in available:
            return family
    return fallback


def ui_family() -> str:
    return _pick_family(UI_FAMILIES, "sans-serif")


def mono_family() -> str:
    return _pick_family(MONO_FAMILIES, "monospace")


def build_metrics(scale_percent: int = 100, density: str = "compact") -> Metrics:
    """Derive every size from the fonts, so one scale knob rescales the app.

    Each element is measured against the *widest string it will ever show*, and
    the panel width is then the sum of the widest row. Sizing the panel from a
    guess and hoping the contents fit is how a "compact" panel ends up 600 px
    wide; sizing it from the contents makes it exactly as small as the fonts
    allow and guarantees nothing overflows.
    """
    comfortable = density == "comfortable"
    scale = max(50, min(200, scale_percent)) / 100.0
    base_pt = (9.5 if comfortable else 8.5) * scale
    small_pt = base_pt - (1.0 if comfortable else 1.5)
    setpoint_pt = base_pt + 0.5
    meas_pt = base_pt + (3.0 if comfortable else 2.5)

    ui, mono = ui_family(), mono_family()

    base_font = QFont(ui)
    base_font.setPointSizeF(base_pt)
    fm = QFontMetrics(base_font)
    height = fm.height()

    small_font = QFont(ui)
    small_font.setPointSizeF(small_pt)
    fms = QFontMetrics(small_font)

    setpoint_font = QFont(mono)
    setpoint_font.setPointSizeF(setpoint_pt)
    fmsp = QFontMetrics(setpoint_font)

    meas_font = QFont(mono)
    meas_font.setPointSizeF(meas_pt)
    meas_font.setBold(True)
    fmm = QFontMetrics(meas_font)

    gap = 4 if comfortable else 3
    margin = 4 if comfortable else 3
    rail = 3

    ctrl_h = round(height * (1.75 if comfortable else 1.55))
    nudge_h = max(11, height - (0 if comfortable else 2))
    # "-0.10" is the widest nudge label.
    nudge_w = fms.horizontalAdvance("−0.10") + 6
    # Widest setpoint either row will show: "-00.000" degC or "0000.00" mA.
    setpoint_w = max(
        fmsp.horizontalAdvance("-00.000"), fmsp.horizontalAdvance("0000.00")
    ) + 10
    # Temperature shows 3 decimals, current 2 with an extra integer digit, so
    # one width serves both and the decimal points line up between rows.
    meas_w = max(
        fmm.horizontalAdvance("000.000"), fmm.horizontalAdvance("0000.00")
    ) + 4
    unit_w = fms.horizontalAdvance("mA") + 3
    delta_w = fms.horizontalAdvance("+00.00") + 2
    chip_w = fms.horizontalAdvance("T") + 5
    # One toggle width for both rows. Different widths would push the two
    # measured values to different right edges, and their decimal points would
    # stop lining up -- which is the readability property the whole layout is
    # built around.
    toggle_w = max(
        fms.horizontalAdvance("TEC OFF"), fms.horizontalAdvance("LASER OFF")
    ) + 14
    icon_btn = ctrl_h
    nudge_pad_w = nudge_w * 2 + 1

    # Both rows have the same trailing structure -- the current row reserves the
    # space the temperature row uses for its delta chip and ramp button -- so one
    # width serves both.
    content_w = (
        rail + chip_w + setpoint_w + unit_w + nudge_pad_w + meas_w + delta_w
        + icon_btn + toggle_w + gap * 8
    )
    panel_w = content_w + 2 * (margin + 2) + 2

    return Metrics(
        base_pt=base_pt,
        ctrl_h=ctrl_h,
        small_pt=small_pt,
        setpoint_pt=setpoint_pt,
        meas_pt=meas_pt,
        nudge_w=nudge_w,
        nudge_h=nudge_h,
        setpoint_w=setpoint_w,
        meas_w=meas_w,
        unit_w=unit_w,
        delta_w=delta_w,
        dot=max(9, round(height * 0.72)),
        rail=rail,
        header_h=round(height * 1.35),
        # Both rows carry a 2x2 nudge pad, so both must clear its full height.
        # Sizing the current row from the control height alone clipped the
        # bottom row of nudge buttons.
        row_h_tec=max(ctrl_h + 3, nudge_h * 2 + 3),
        row_h_las=max(ctrl_h + 2, nudge_h * 2 + 3),
        panel_w=panel_w,
        collapsed_h=round(height * 1.7),
        toggle_w=toggle_w,
        icon_btn=icon_btn,
        toolbar_h=ctrl_h + 6,
        margin=margin,
        gap=gap,
        row_gap=3 if comfortable else 2,
    )


# ----------------------------------------------------------------------
# Stylesheet
# ----------------------------------------------------------------------


def stylesheet(palette: Palette, metrics: Metrics) -> str:
    """One stylesheet for the whole app, applied once at startup.

    Static chrome only. Anything that changes with telemetry is driven by
    dynamic properties (see :func:`repolish`) or painted directly -- calling
    ``setStyleSheet`` on a widget reparses and re-polishes its entire subtree,
    which at eight panels twice a second is visible stutter.
    """
    p, m = palette, metrics
    ui, mono = ui_family(), mono_family()
    return f"""
    QWidget {{
        background: {p.window};
        color: {p.text};
        font-family: "{ui}";
        font-size: {m.base_pt:.1f}pt;
    }}
    QToolTip {{
        background: {p.panel};
        color: {p.text};
        border: 1px solid {p.border};
        padding: 3px;
    }}

    /* ---- panel shell ---- */
    QFrame#panel {{
        background: {p.panel};
        border: 1px solid {p.border};
        border-radius: 4px;
    }}
    QFrame#panel[alt="true"] {{ background: {p.panel_alt}; }}
    QFrame#panel[selected="true"] {{ border: 1px solid {p.blue}; }}
    QFrame#panel[alarm="true"] {{ border: 1px solid {p.red}; }}
    QFrame#panel QWidget {{ background: transparent; }}

    QLabel#nickname, QLineEdit#nickname {{
        font-weight: 600;
        background: transparent;
        border: none;
        padding: 0px;
    }}
    QLineEdit#nickname:focus {{
        background: {p.field};
        border: 1px solid {p.blue};
    }}
    QLabel#badge {{ color: {p.dim}; font-size: {m.small_pt:.1f}pt; }}
    QLabel#badge[ramping="true"] {{ color: {p.amber}; font-weight: 600; }}
    QLabel#badge[fault="true"] {{ color: {p.red}; }}
    QLabel#chip {{ color: {p.dim}; font-size: {m.small_pt:.1f}pt; }}
    QLabel#unit {{ color: {p.dim}; font-size: {m.small_pt:.1f}pt; }}

    /* ---- measured values: biggest thing on the panel ---- */
    QLabel#meas {{
        font-family: "{mono}";
        font-size: {m.meas_pt:.1f}pt;
        font-weight: 700;
        color: {p.text};
    }}
    QLabel#meas[state="settling"] {{ color: {p.amber}; }}
    QLabel#meas[state="stuck"]    {{ color: {p.red}; }}
    QLabel#meas[state="stale"]    {{ color: {p.dim}; font-style: italic; }}
    QLabel#meas[state="dead"]     {{ color: {p.dim}; }}

    QLabel#delta {{ font-size: {m.small_pt:.1f}pt; color: {p.amber}; }}
    QLabel#delta[state="stuck"] {{ color: {p.red}; font-weight: 700; }}

    /* ---- setpoint field ---- */
    QDoubleSpinBox#setpoint {{
        font-family: "{mono}";
        font-size: {m.setpoint_pt:.1f}pt;
        background: {p.field};
        color: {p.text};
        border: 1px solid {p.border};
        border-radius: 2px;
        padding: 0px 2px 0px 2px;
        selection-background-color: {p.blue};
    }}
    QDoubleSpinBox#setpoint:focus     {{ border: 1px solid {p.blue}; }}
    QDoubleSpinBox#setpoint:disabled  {{
        background: {p.field_disabled};
        color: {p.dim};
    }}
    QDoubleSpinBox#setpoint[state="edited"]  {{ border-left: 2px solid {p.blue}; }}
    QDoubleSpinBox#setpoint[state="pending"] {{ border-left: 2px solid {p.amber}; }}
    QDoubleSpinBox#setpoint[state="rejected"]{{ border: 1px solid {p.red}; }}
    QDoubleSpinBox#setpoint[state="ramping"] {{
        color: {p.amber};
        font-style: italic;
        border-left: 2px solid {p.amber};
    }}
    QDoubleSpinBox#setpoint[state="dead"] {{
        background: {p.hatch};
        color: {p.dim};
    }}

    /* ---- nudge buttons ---- */
    QToolButton#nudge {{
        background: {p.panel_alt};
        color: {p.text};
        border: 1px solid {p.border};
        border-radius: 2px;
        font-size: {m.small_pt:.1f}pt;
        padding: 0px;
    }}
    QToolButton#nudge:hover    {{ background: {p.border}; }}
    QToolButton#nudge:pressed  {{ background: {p.blue}; color: {p.toggle_on_text}; }}
    QToolButton#nudge:disabled {{ color: {p.dim}; background: {p.hatch}; }}

    /* ---- output toggles ---- */
    QToolButton#toggle {{
        border: 1px solid {p.border};
        border-radius: 2px;
        color: {p.dim};
        background: transparent;
        font-size: {m.small_pt:.1f}pt;
        font-weight: 600;
    }}
    QToolButton#toggle:hover {{ border: 1px solid {p.dim}; }}
    QToolButton#toggle[state="on"] {{
        background: {p.green};
        border: 1px solid {p.green};
        color: {p.toggle_on_text};
    }}
    QToolButton#toggle[state="laser_on"] {{
        background: {p.red};
        border: 1px solid {p.red};
        color: #ffffff;
    }}
    QToolButton#toggle[state="pending"] {{
        background: {p.amber};
        border: 1px solid {p.amber};
        color: {p.toggle_on_text};
    }}
    QToolButton#toggle:disabled {{ color: {p.dim}; background: {p.hatch}; }}

    /* ---- small icon buttons ---- */
    QToolButton#icon {{
        border: 1px solid transparent;
        border-radius: 2px;
        color: {p.dim};
        background: transparent;
    }}
    QToolButton#icon:hover  {{ border: 1px solid {p.border}; color: {p.text}; }}
    QToolButton#icon:checked {{ color: {p.amber}; border: 1px solid {p.amber}; }}
    QToolButton#icon:disabled {{ color: {p.hatch}; }}

    /* ---- toolbar ---- */
    QWidget#toolbar {{ background: {p.window}; }}
    QWidget#toolbar[locked="true"] {{ border-top: 2px solid {p.amber}; }}
    QToolButton#allOff {{
        background: rgba(255, 82, 82, 0.16);
        border: 1px solid {p.red};
        border-radius: 3px;
        color: {p.red};
        font-weight: 700;
        padding: 0px 6px 0px 6px;
    }}
    QToolButton#allOff:hover   {{ background: rgba(255, 82, 82, 0.30); }}
    QToolButton#allOff:pressed {{ background: {p.red}; color: #ffffff; }}
    QLabel#status {{ color: {p.dim}; font-size: {m.small_pt:.1f}pt; }}
    QLabel#status[state="warn"]  {{ color: {p.amber}; }}
    QLabel#status[state="error"] {{ color: {p.red}; font-weight: 600; }}

    QLabel#simBanner {{
        background: {p.amber};
        color: #17130a;
        font-weight: 700;
        padding: 2px;
    }}
    QLabel#recoveryBanner {{
        background: rgba(90, 169, 255, 0.18);
        border: 1px solid {p.blue};
        color: {p.text};
        padding: 3px;
    }}

    QScrollArea, QScrollArea > QWidget > QWidget {{ background: {p.window}; }}
    QScrollBar:vertical {{
        background: {p.window};
        width: 10px;
        margin: 0px;
    }}
    QScrollBar::handle:vertical {{
        background: {p.border};
        border-radius: 5px;
        min-height: 24px;
    }}
    QScrollBar::add-line, QScrollBar::sub-line {{ height: 0px; }}

    /* ---- dialogs ---- */
    QTreeWidget, QTableWidget {{
        background: {p.panel};
        alternate-background-color: {p.panel_alt};
        border: 1px solid {p.border};
    }}
    QHeaderView::section {{
        background: {p.panel_alt};
        color: {p.dim};
        border: none;
        border-bottom: 1px solid {p.border};
        padding: 2px;
    }}
    QPushButton {{
        background: {p.panel_alt};
        border: 1px solid {p.border};
        border-radius: 3px;
        padding: 3px 8px 3px 8px;
    }}
    QPushButton:hover    {{ background: {p.border}; }}
    QPushButton:disabled {{ color: {p.dim}; }}
    QComboBox, QLineEdit, QSpinBox {{
        background: {p.field};
        border: 1px solid {p.border};
        border-radius: 2px;
        padding: 1px 3px 1px 3px;
    }}
    QGroupBox {{
        border: 1px solid {p.border};
        border-radius: 3px;
        margin-top: 8px;
        padding-top: 6px;
    }}
    QGroupBox::title {{ subcontrol-origin: margin; left: 6px; padding: 0 3px; }}
    QSlider::groove:horizontal {{ height: 3px; background: {p.border}; }}
    QSlider::handle:horizontal {{
        background: {p.blue}; width: 9px; margin: -4px 0; border-radius: 4px;
    }}
    """


def repolish(widget, **properties) -> None:
    """Set dynamic properties and restyle, but only when something changed.

    Guarding on the previous value is what keeps this cheap enough to call from
    a telemetry handler: a re-polish walks the widget's subtree, so doing it
    unconditionally eight times a second is wasted work the user can see.
    """
    dirty = False
    for name, value in properties.items():
        if widget.property(name) != value:
            widget.setProperty(name, value)
            dirty = True
    if dirty:
        style = widget.style()
        style.unpolish(widget)
        style.polish(widget)


def set_text_if_changed(label, text: str) -> None:
    """Avoid a repaint when the text is identical.

    Eight panels writing six unchanged labels twice a second is a hundred
    needless repaints a second.
    """
    if label.text() != text:
        label.setText(text)


def color(value: str) -> QColor:
    return QColor(value)

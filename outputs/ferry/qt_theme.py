"""PySide6 semantic palette and stylesheet faithfully matching Ferry's Linux GTK design."""
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QGuiApplication

COLORS = {
    "canvas":       ("#f5f5f7", "#1c1c1e"),
    "toolbar":      ("#f9f9fb", "#262628"),
    "sidebar":      ("#edeef2", "#252528"),
    "surface":      ("#ffffff", "#2c2c2e"),
    "inset":        ("#f1f2f5", "#37373b"),
    "hover":        ("#e5e9ef", "#424247"),
    "segment":      ("#e5e6eb", "#36363a"),
    "segment_on":   ("#ffffff", "#55555a"),
    "ink":          ("#1d1d1f", "#f4f4f6"),
    "muted":        ("#555963", "#c4c5ca"),
    "secondary":    ("#606571", "#b0b2ba"),
    "stroke":       ("#d7d9df", "#4b4b51"),
    "line":         ("#e8e9ed", "#404045"),
    "blue":         ("#005bc2", "#82baff"),
    "primary":      ("#0068d6", "#166cce"),
    "pressed":      ("#0054b5", "#125ab2"),
    "selected":     ("#e1edff", "#263d5b"),
    "sel_ink":      ("#073e84", "#d8eaff"),
    "good":         ("#247249", "#80d6a4"),
    "warning":      ("#7e5616", "#f6cb84"),
    "warn_bg":      ("#fff4df", "#423623"),
    "trend_gemini": ("#4269ce", "#92b4ff"),
    "trend_claude": ("#ab563b", "#f2a384"),
    "trend_openai": ("#227864", "#75cdb4"),
}


def is_dark(mode="system"):
    if mode == "dark":
        return True
    if mode == "light":
        return False
    hints = QGuiApplication.styleHints() if QGuiApplication.instance() else None
    if hints is not None and hasattr(hints, "colorScheme"):
        return hints.colorScheme() == Qt.ColorScheme.Dark
    return False


def _mix(hex_a, hex_b, weight_b):
    ca, cb = QColor(hex_a), QColor(hex_b)
    w = max(0.0, min(1.0, float(weight_b)))
    r = round(ca.red() * (1.0 - w) + cb.red() * w)
    g = round(ca.green() * (1.0 - w) + cb.green() * w)
    b = round(ca.blue() * (1.0 - w) + cb.blue() * w)
    return f"#{r:02x}{g:02x}{b:02x}"


def _rgba(hex_color, alpha):
    c = QColor(hex_color)
    return f"rgba({c.red()}, {c.green()}, {c.blue()}, {alpha:.3f})"


def palette(mode="system"):
    idx = 1 if is_dark(mode) else 0
    c = {key: pair[idx] for key, pair in COLORS.items()}
    c["hover_wash"] = _rgba(c["blue"], 0.085)
    c["hover_edge"] = _rgba(c["blue"], 0.42)
    c["hover_surface"] = _mix(c["surface"], c["blue"], 0.075)
    c["hover_selected"] = _mix(c["selected"], c["blue"], 0.10)
    c["primary_hover"] = _mix(c["primary"], c["pressed"], 0.35)
    c["good_bg"] = _rgba(c["good"], 0.11)
    c["seg_border"] = _rgba(c["blue"], 0.35)
    c["scroll_thumb"] = _rgba(c["muted"], 0.36)
    c["scroll_thumb_hover"] = _rgba(c["muted"], 0.55)
    c["trend_bg_gemini"] = _mix(c["surface"], c["trend_gemini"], 0.06)
    c["trend_bg_claude"] = _mix(c["surface"], c["trend_claude"], 0.06)
    c["trend_bg_openai"] = _mix(c["surface"], c["trend_openai"], 0.06)
    return c


def stylesheet(mode="system"):
    c = palette(mode)
    return f"""
QMainWindow, QDialog {{
    background-color: {c['canvas']};
    color: {c['ink']};
    font-family: "Segoe UI", "Microsoft YaHei UI", "Noto Sans CJK SC", sans-serif;
    font-size: 13.5px;
}}
QWidget {{
    font-family: "Segoe UI", "Microsoft YaHei UI", "Noto Sans CJK SC", sans-serif;
}}
QWidget#FerryHeader {{
    background-color: {c['toolbar']};
    border-bottom: 1px solid {c['stroke']};
}}
QWidget#FerrySidebar {{
    background-color: {c['sidebar']};
    border-right: 1px solid {c['stroke']};
}}
QWidget#FerryPageBody {{
    background-color: {c['canvas']};
}}
QLabel {{
    color: {c['ink']};
    background: transparent;
}}
QLabel[role="brand"] {{
    font-size: 15px;
    font-weight: 600;
    color: {c['ink']};
}}
QLabel[role="pageTitle"] {{
    font-size: 26px;
    font-weight: 700;
    color: {c['ink']};
}}
QLabel[role="heroTitle"] {{
    font-size: 22px;
    font-weight: 700;
    color: {c['ink']};
}}
QLabel[role="standbyTitle"] {{
    font-size: 18px;
    font-weight: 600;
    color: {c['muted']};
}}
QLabel[role="homePrimary"] {{
    font-size: 17px;
    font-weight: 600;
    color: {c['ink']};
}}
QLabel[role="sectionTitle"] {{
    font-size: 15.5px;
    font-weight: 600;
    color: {c['ink']};
}}
QLabel[role="settingsHeading"] {{
    font-size: 15px;
    font-weight: 700;
    color: {c['ink']};
}}
QLabel[role="navCaption"] {{
    font-size: 12px;
    font-weight: 600;
    color: {c['secondary']};
}}
QLabel[role="navName"] {{
    font-size: 13.5px;
    font-weight: 600;
    color: {c['ink']};
}}
QLabel[role="number"] {{
    font-size: 22px;
    font-weight: 600;
    color: {c['ink']};
}}
QLabel[role="muted"] {{
    color: {c['muted']};
}}
QLabel[role="kicker"] {{
    color: {c['secondary']};
    font-size: 12px;
}}
QLabel[role="value"] {{
    font-size: 15px;
    font-weight: 600;
    color: {c['ink']};
}}
QLabel[role="warning"] {{
    background-color: {c['warn_bg']};
    color: {c['warning']};
    border: none;
    border-radius: 8px;
    padding: 8px 12px;
}}
QLabel[role="chip"] {{
    background-color: {c['inset']};
    color: {c['muted']};
    border: none;
    border-radius: 12px;
    padding: 4px 10px;
    font-size: 12px;
    font-weight: 500;
}}
QLabel[role="chip"][state="good"] {{
    background-color: {c['good_bg']};
    color: {c['good']};
}}
QLabel[role="chip"][state="warning"] {{
    background-color: {c['warn_bg']};
    color: {c['warning']};
}}
QLabel[role="trendService"] {{
    color: {c['ink']};
    font-size: 13px;
    font-weight: 600;
}}
QLabel[role="trendStamp"] {{
    color: {c['secondary']};
    font-size: 11px;
}}
QLabel[role="trendReading"] {{
    color: {c['ink']};
    font-size: 24px;
    font-weight: 600;
}}
QLabel[role="trendReading"][state="missing"] {{
    color: {c['muted']};
    font-size: 15px;
    font-weight: 600;
}}
QLabel[role="trendReading"][state="failed"] {{
    color: {c['warning']};
    font-size: 15px;
    font-weight: 600;
}}
QLabel[role="trendUnit"] {{
    color: {c['muted']};
    font-size: 12px;
}}
QLabel[role="noteBar"] {{
    color: {c['muted']};
    font-size: 12px;
    background-color: {c['surface']};
    border-top: 1px solid {c['line']};
    border-bottom-left-radius: 14px;
    border-bottom-right-radius: 14px;
    padding: 8px 14px;
}}

/* Cards and panels */
QFrame[role="card"] {{
    background-color: {c['surface']};
    border: 1px solid {c['line']};
    border-radius: 14px;
}}
QFrame[role="panelPad"] {{
    background-color: {c['surface']};
    border: 1px solid {c['stroke']};
    border-radius: 13px;
}}
QFrame[role="controlsBar"] {{
    background-color: {c['surface']};
    border: 1px solid {c['line']};
    border-radius: 10px;
}}
QFrame[role="settingsGroup"] {{
    background-color: {c['surface']};
    border: 1px solid {c['line']};
    border-radius: 10px;
}}
QFrame[role="sectionHead"] {{
    background: transparent;
    border: none;
    border-bottom: 1px solid {c['line']};
}}
QFrame[role="trendTile"] {{
    border: none;
    border-radius: 10px;
}}
QFrame[role="trendTile"][service="gemini"] {{
    background-color: {c['trend_bg_gemini']};
}}
QFrame[role="trendTile"][service="claude"] {{
    background-color: {c['trend_bg_claude']};
}}
QFrame[role="trendTile"][service="openai"] {{
    background-color: {c['trend_bg_openai']};
}}
QFrame[role="divider"] {{
    background-color: {c['line']};
    border: none;
    max-height: 1px;
    min-height: 1px;
}}
QFrame[role="sidebarDivider"] {{
    background-color: {c['stroke']};
    border: none;
    max-height: 1px;
    min-height: 1px;
}}

/* Buttons */
QPushButton {{
    background-color: {c['surface']};
    color: {c['blue']};
    border: 1px solid {c['stroke']};
    border-radius: 7px;
    padding: 5px 12px;
    min-height: 20px;
    font-weight: 500;
}}
QPushButton:hover {{
    background-color: {c['hover_surface']};
    border-color: {c['hover_edge']};
}}
QPushButton:pressed {{
    background-color: {c['selected']};
}}
QPushButton:disabled {{
    color: {c['secondary']};
    background-color: {c['inset']};
    border-color: {c['line']};
}}
QPushButton[role="primary"] {{
    background-color: {c['primary']};
    color: #ffffff;
    border: 1px solid rgba(0, 0, 0, 0.06);
    border-radius: 9px;
    padding: 5px 14px;
    min-height: 22px;
    font-weight: 600;
}}
QPushButton[role="primary"]:hover {{
    background-color: {c['primary_hover']};
    border-color: rgba(0, 0, 0, 0.08);
}}
QPushButton[role="primary"]:pressed {{
    background-color: {c['pressed']};
}}
QPushButton[role="primary"]:disabled {{
    color: {c['secondary']};
    background-color: {c['inset']};
    border-color: {c['line']};
}}
QPushButton[role="nav"] {{
    background-color: transparent;
    color: {c['ink']};
    border: none;
    border-radius: 9px;
    padding: 8px 10px;
    min-height: 22px;
    text-align: left;
    font-size: 13.5px;
    font-weight: 600;
}}
QPushButton[role="nav"]:hover {{
    background-color: {c['hover_wash']};
    color: {c['blue']};
}}
QPushButton[role="nav"]:checked {{
    background-color: {c['selected']};
    color: {c['sel_ink']};
    font-weight: 600;
}}
QPushButton[role="nav"]:checked:hover {{
    background-color: {c['hover_selected']};
    color: {c['sel_ink']};
}}
QPushButton[role="navCompact"] {{
    background-color: transparent;
    color: {c['ink']};
    border: none;
    border-radius: 9px;
    padding: 6px 4px;
    font-size: 11px;
    font-weight: 500;
}}
QPushButton[role="navCompact"]:hover {{
    background-color: {c['hover_wash']};
    color: {c['blue']};
}}
QPushButton[role="navCompact"]:checked {{
    background-color: {c['selected']};
    color: {c['sel_ink']};
    font-weight: 600;
}}
QPushButton[role="settingsLink"] {{
    background-color: transparent;
    color: {c['ink']};
    border: none;
    border-radius: 6px;
    padding: 7px 6px;
    text-align: left;
    font-weight: 400;
}}
QPushButton[role="settingsLink"]:hover {{
    background-color: {c['hover_wash']};
    color: {c['blue']};
}}

/* Segmented controls */
QFrame[role="pillSegment"] {{
    background-color: {c['segment']};
    border: none;
    border-radius: 9px;
    padding: 3px;
}}
QFrame[role="pillSegment"] QPushButton {{
    background-color: transparent;
    color: {c['muted']};
    border: 1px solid transparent;
    border-radius: 7px;
    padding: 4px 12px;
    min-height: 18px;
    font-weight: 500;
}}
QFrame[role="pillSegment"] QPushButton:hover {{
    color: {c['blue']};
    background-color: {c['hover_surface']};
}}
QFrame[role="pillSegment"] QPushButton:checked {{
    background-color: {c['segment_on']};
    color: {c['ink']};
    border: 1px solid rgba(0, 0, 0, 0.06);
    font-weight: 600;
}}
QFrame[role="outlineSegment"] {{
    background-color: transparent;
    border: none;
}}
QFrame[role="outlineSegment"] QPushButton {{
    background-color: {c['surface']};
    color: {c['blue']};
    border: 1px solid {c['seg_border']};
    border-radius: 0px;
    padding: 4px 11px;
    min-height: 18px;
    font-size: 12px;
    font-weight: 500;
}}
QFrame[role="outlineSegment"] QPushButton[segPos="first"] {{
    border-top-left-radius: 6px;
    border-bottom-left-radius: 6px;
}}
QFrame[role="outlineSegment"] QPushButton[segPos="last"] {{
    border-top-right-radius: 6px;
    border-bottom-right-radius: 6px;
}}
QFrame[role="outlineSegment"] QPushButton:hover {{
    background-color: {c['hover_surface']};
    color: {c['blue']};
}}
QFrame[role="outlineSegment"] QPushButton:checked {{
    background-color: {c['primary']};
    color: #ffffff;
    border-color: {c['primary']};
    font-weight: 600;
}}

/* Inputs and combo boxes */
QLineEdit {{
    background-color: {c['surface']};
    color: {c['ink']};
    border: 1px solid {c['stroke']};
    border-radius: 7px;
    padding: 5px 10px;
    min-height: 20px;
}}
QLineEdit:hover {{
    border-color: {c['hover_edge']};
}}
QLineEdit:focus {{
    border: 1px solid {c['primary']};
}}
QComboBox {{
    background-color: {c['surface']};
    color: {c['ink']};
    border: 1px solid {c['stroke']};
    border-radius: 7px;
    padding: 4px 28px 4px 10px;
    min-height: 20px;
}}
QComboBox:hover {{
    border-color: {c['hover_edge']};
}}
QComboBox:focus {{
    border: 1px solid {c['primary']};
}}
QComboBox:disabled {{
    background-color: {c['inset']};
    color: {c['secondary']};
    border-color: {c['line']};
}}
QComboBox::drop-down {{
    border: none;
    width: 24px;
    background: transparent;
}}
QComboBox::down-arrow {{
    image: none;
    width: 0px;
    height: 0px;
}}
QComboBox QAbstractItemView {{
    background-color: {c['surface']};
    color: {c['ink']};
    border: 1px solid {c['stroke']};
    border-radius: 8px;
    selection-background-color: {c['selected']};
    selection-color: {c['sel_ink']};
    outline: none;
    padding: 4px;
}}

/* Tables */
QTableWidget {{
    background-color: {c['surface']};
    color: {c['ink']};
    border: none;
    gridline-color: transparent;
    selection-background-color: {c['selected']};
    selection-color: {c['sel_ink']};
    outline: none;
}}
QTableWidget::item {{
    padding: 5px 8px;
    border: none;
}}
QTableWidget::item:hover {{
    background-color: {c['hover_surface']};
}}
QTableWidget::item:selected {{
    background-color: {c['selected']};
    color: {c['sel_ink']};
}}
QTableWidget::item:selected:hover {{
    background-color: {c['hover_selected']};
    color: {c['sel_ink']};
}}
QHeaderView {{
    background-color: {c['toolbar']};
    border: none;
}}
QHeaderView::section {{
    background-color: {c['toolbar']};
    color: {c['secondary']};
    border: none;
    border-bottom: 1px solid {c['line']};
    padding: 6px 8px;
    font-size: 12px;
    font-weight: 500;
}}
QHeaderView::section:hover {{
    background-color: {c['hover_surface']};
    color: {c['blue']};
}}

/* Progress bars */
QProgressBar {{
    background-color: {c['inset']};
    border: none;
    border-radius: 3px;
    min-height: 6px;
    max-height: 6px;
}}
QProgressBar::chunk {{
    background-color: {c['primary']};
    border-radius: 3px;
}}
QProgressBar[role="quota"] {{
    min-height: 5px;
    max-height: 5px;
    border-radius: 2px;
}}
QProgressBar[role="quota"]::chunk {{
    border-radius: 2px;
}}

/* Scroll areas and thin scrollbars */
QScrollArea {{
    border: none;
    background: transparent;
}}
QScrollBar:vertical {{
    background: transparent;
    width: 8px;
    margin: 2px 1px 2px 1px;
}}
QScrollBar::handle:vertical {{
    background: {c['scroll_thumb']};
    border-radius: 3px;
    min-height: 24px;
}}
QScrollBar::handle:vertical:hover {{
    background: {c['scroll_thumb_hover']};
}}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical,
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
    background: transparent;
    height: 0px;
}}
QScrollBar:horizontal {{
    background: transparent;
    height: 8px;
    margin: 1px 2px 1px 2px;
}}
QScrollBar::handle:horizontal {{
    background: {c['scroll_thumb']};
    border-radius: 3px;
    min-width: 24px;
}}
QScrollBar::handle:horizontal:hover {{
    background: {c['scroll_thumb_hover']};
}}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal,
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{
    background: transparent;
    width: 0px;
}}

/* Menus & Tooltips */
QMenu {{
    background-color: {c['surface']};
    color: {c['ink']};
    border: 1px solid {c['stroke']};
    border-radius: 8px;
    padding: 4px;
}}
QMenu::item {{
    padding: 6px 18px;
    border-radius: 5px;
}}
QMenu::item:selected {{
    background-color: {c['selected']};
    color: {c['sel_ink']};
}}
QToolTip {{
    background-color: {c['surface']};
    color: {c['ink']};
    border: 1px solid {c['stroke']};
    border-radius: 6px;
    padding: 5px 8px;
    font-size: 12px;
}}
"""

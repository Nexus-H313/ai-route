"""PySide6 semantic palette and stylesheet matching Ferry's visual identity."""
from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication

COLORS = {
    "canvas":       ("#f5f5f7", "#1c1c1e"),
    "toolbar":      ("#f9f9fb", "#262628"),
    "sidebar":      ("#edeef2", "#252528"),
    "surface":      ("#ffffff", "#2c2c2e"),
    "inset":        ("#f1f2f5", "#37373b"),
    "hover":        ("#e5e9ef", "#424247"),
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


def palette(mode="system"):
    idx = 1 if is_dark(mode) else 0
    return {key: pair[idx] for key, pair in COLORS.items()}


def stylesheet(mode="system"):
    c = palette(mode)
    return f"""
QMainWindow, QDialog {{
    background-color: {c['canvas']};
    color: {c['ink']};
    font-family: "Segoe UI", "Microsoft YaHei UI", "Noto Sans CJK SC", sans-serif;
    font-size: 13px;
}}
QWidget#FerryHeader {{
    background-color: {c['toolbar']};
    border-bottom: 1px solid {c['line']};
}}
QWidget#FerrySidebar {{
    background-color: {c['sidebar']};
    border-right: 1px solid {c['line']};
}}
QLabel {{
    color: {c['ink']};
    background: transparent;
}}
QLabel[role="brand"] {{
    font-size: 17px;
    font-weight: 700;
}}
QLabel[role="pageTitle"] {{
    font-size: 20px;
    font-weight: 700;
}}
QLabel[role="sectionTitle"] {{
    font-size: 14px;
    font-weight: 600;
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
}}
QLabel[role="warning"] {{
    background-color: {c['warn_bg']};
    color: {c['warning']};
    border: 1px solid {c['stroke']};
    border-radius: 8px;
    padding: 8px 12px;
}}
QFrame[role="card"] {{
    background-color: {c['surface']};
    border: 1px solid {c['stroke']};
    border-radius: 12px;
}}
QPushButton {{
    background-color: {c['surface']};
    color: {c['ink']};
    border: 1px solid {c['stroke']};
    border-radius: 8px;
    padding: 6px 14px;
    font-weight: 500;
}}
QPushButton:hover {{
    background-color: {c['hover']};
}}
QPushButton:disabled {{
    color: {c['secondary']};
    background-color: {c['inset']};
}}
QPushButton[role="primary"] {{
    background-color: {c['primary']};
    color: #ffffff;
    border: none;
    font-weight: 600;
}}
QPushButton[role="primary"]:hover {{
    background-color: {c['pressed']};
}}
QPushButton[role="primary"]:disabled {{
    background-color: {c['stroke']};
    color: {c['muted']};
}}
QPushButton[role="nav"] {{
    background-color: transparent;
    border: none;
    border-radius: 8px;
    padding: 8px 12px;
    text-align: left;
    font-weight: 500;
}}
QPushButton[role="nav"]:hover {{
    background-color: {c['hover']};
}}
QPushButton[role="nav"]:checked {{
    background-color: {c['selected']};
    color: {c['sel_ink']};
    font-weight: 600;
}}
QLineEdit, QComboBox {{
    background-color: {c['surface']};
    color: {c['ink']};
    border: 1px solid {c['stroke']};
    border-radius: 7px;
    padding: 6px 10px;
}}
QLineEdit:focus, QComboBox:focus {{
    border: 1px solid {c['primary']};
}}
QComboBox::drop-down {{
    border: none;
    width: 22px;
}}
QTableWidget {{
    background-color: {c['surface']};
    color: {c['ink']};
    gridline-color: {c['line']};
    border: 1px solid {c['stroke']};
    border-radius: 10px;
    selection-background-color: {c['selected']};
    selection-color: {c['sel_ink']};
}}
QHeaderView::section {{
    background-color: {c['inset']};
    color: {c['muted']};
    border: none;
    border-bottom: 1px solid {c['line']};
    padding: 6px 8px;
    font-weight: 600;
}}
QProgressBar {{
    background-color: {c['inset']};
    border: 1px solid {c['stroke']};
    border-radius: 6px;
    text-align: center;
    color: {c['ink']};
    min-height: 20px;
}}
QProgressBar::chunk {{
    background-color: {c['primary']};
    border-radius: 5px;
}}
QScrollArea {{
    border: none;
    background: transparent;
}}
QCheckBox {{
    spacing: 8px;
    color: {c['ink']};
}}
"""

"""Pro dark-mode AV stylesheet: #121212 base, high contrast text, no glare."""

from __future__ import annotations

import sys

from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import QApplication

BG = "#121212"
PANEL = "#1a1a1a"
PANEL_ALT = "#202020"
INPUT = "#262626"
BORDER = "#2e2e2e"
TEXT = "#ececec"
TEXT_MUTED = "#8c8c8c"
ACCENT = "#3b82f6"  # selection / focus
GO = "#16a34a"
GO_HOVER = "#22c55e"
STANDBY = "#facc15"
LIVE = "#22c55e"
WARN = "#f59e0b"
DANGER = "#dc2626"
DANGER_HOVER = "#ef4444"

if sys.platform == "darwin":
    UI_FONT, MONO_FONT = "Helvetica Neue", "Menlo"
elif sys.platform.startswith("win"):
    UI_FONT, MONO_FONT = "Segoe UI", "Consolas"
else:
    UI_FONT, MONO_FONT = "Noto Sans", "DejaVu Sans Mono"


def mono_font(point_size: int, bold: bool = True) -> QFont:
    font = QFont(MONO_FONT, point_size)
    font.setStyleHint(QFont.StyleHint.Monospace)
    font.setBold(bold)
    return font


STYLESHEET = f"""
* {{
    font-family: "{UI_FONT}";
    font-size: 10pt;
    color: {TEXT};
}}
QMainWindow, QWidget#centralWidget, QDialog {{ background: {BG}; }}
QToolTip {{ background: {PANEL_ALT}; color: {TEXT}; border: 1px solid {BORDER}; padding: 4px; }}

QMenuBar {{ background: {BG}; border-bottom: 1px solid {BORDER}; }}
QMenuBar::item:selected {{ background: {PANEL_ALT}; }}
QMenu {{ background: {PANEL}; border: 1px solid {BORDER}; }}
QMenu::item {{ padding: 6px 24px 6px 18px; }}
QMenu::item:selected {{ background: {ACCENT}; color: white; }}
QMenu::separator {{ height: 1px; background: {BORDER}; margin: 4px 8px; }}
QStatusBar {{ background: {BG}; color: {TEXT_MUTED}; border-top: 1px solid {BORDER}; }}

QFrame#panel, QGroupBox {{
    background: {PANEL};
    border: 1px solid {BORDER};
    border-radius: 6px;
}}
QGroupBox {{ margin-top: 16px; padding-top: 10px; font-weight: 600; }}
QGroupBox::title {{
    subcontrol-origin: margin; left: 10px; padding: 0 4px;
    color: {TEXT_MUTED};
}}
QLabel {{ background: transparent; }}
QLabel#sectionTitle {{
    color: {TEXT_MUTED}; font-size: 9pt; font-weight: 700;
}}
QLabel#muted {{ color: {TEXT_MUTED}; }}

QLineEdit, QDoubleSpinBox, QSpinBox, QComboBox, QPlainTextEdit {{
    background: {INPUT};
    border: 1px solid {BORDER};
    border-radius: 4px;
    padding: 4px 6px;
    selection-background-color: {ACCENT};
}}
QLineEdit:focus, QDoubleSpinBox:focus, QComboBox:focus, QPlainTextEdit:focus {{
    border: 1px solid {ACCENT};
}}
QLineEdit:disabled, QDoubleSpinBox:disabled, QComboBox:disabled {{ color: #555; }}
QComboBox QAbstractItemView {{
    background: {PANEL}; border: 1px solid {BORDER};
    selection-background-color: {ACCENT};
}}

QPushButton {{
    background: {PANEL_ALT};
    border: 1px solid {BORDER};
    border-radius: 5px;
    padding: 6px 12px;
    font-weight: 600;
}}
QPushButton:hover {{ background: #2a2a2a; border-color: #3a3a3a; }}
QPushButton:pressed {{ background: #333; }}
QPushButton:disabled {{ color: #555; background: #181818; }}
QPushButton:checked {{ background: {WARN}; color: #111; border-color: {WARN}; }}

QPushButton#transportButton {{
    min-height: 54px; font-size: 12pt; padding: 6px 14px;
}}
QPushButton#goButton {{
    min-height: 54px; min-width: 150px; font-size: 20pt; font-weight: 800;
    background: {GO}; color: white; border: 1px solid #15803d;
}}
QPushButton#goButton:hover {{ background: {GO_HOVER}; }}
QPushButton#goButton:pressed {{ background: #15803d; }}
QPushButton#panicButton {{
    min-height: 54px; font-size: 11pt; font-weight: 800;
    background: {DANGER}; color: white; border: 1px solid #991b1b;
}}
QPushButton#panicButton:hover {{ background: {DANGER_HOVER}; }}

QTableView {{
    background: {PANEL};
    alternate-background-color: #1d1d1d;
    border: 1px solid {BORDER};
    border-radius: 6px;
    gridline-color: {BORDER};
    selection-background-color: #1e3a5f;
    selection-color: {TEXT};
}}
QHeaderView::section {{
    background: {PANEL_ALT};
    color: {TEXT_MUTED};
    border: none;
    border-right: 1px solid {BORDER};
    border-bottom: 1px solid {BORDER};
    padding: 6px;
    font-weight: 700;
    font-size: 9pt;
}}
QTableCornerButton::section {{ background: {PANEL_ALT}; border: none; }}

QScrollBar:vertical {{ background: {PANEL}; width: 12px; margin: 0; }}
QScrollBar::handle:vertical {{ background: #3a3a3a; min-height: 24px; border-radius: 5px; margin: 2px; }}
QScrollBar:horizontal {{ background: {PANEL}; height: 12px; margin: 0; }}
QScrollBar::handle:horizontal {{ background: #3a3a3a; min-width: 24px; border-radius: 5px; margin: 2px; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}

QSlider::groove:horizontal {{ height: 6px; background: {INPUT}; border-radius: 3px; }}
QSlider::sub-page:horizontal {{ background: {ACCENT}; border-radius: 3px; }}
QSlider::handle:horizontal {{
    background: {TEXT}; width: 14px; margin: -5px 0; border-radius: 7px;
}}
QProgressBar {{
    background: {INPUT}; border: none; border-radius: 3px; max-height: 8px;
}}
QProgressBar::chunk {{ background: {LIVE}; border-radius: 3px; }}
QSplitter::handle {{ background: {BG}; }}

QFrame#banner {{
    background: #3b2a06; border: 1px solid {WARN}; border-radius: 6px;
}}
QFrame#banner QLabel {{ color: #fde68a; }}
QLabel#previewScreen {{
    background: #000; border: 1px solid {BORDER}; border-radius: 4px; color: #555;
}}
QLabel#timecodeElapsed {{ color: {TEXT}; }}
QLabel#timecodeRemaining {{ color: {LIVE}; }}
QLabel#timecodeRemaining[warn="true"] {{ color: {WARN}; }}
QLabel#timecodeRemaining[critical="true"] {{ color: {DANGER_HOVER}; }}
QLabel#nowPlaying {{ font-size: 13pt; font-weight: 700; }}
QLabel#standbyLabel {{ color: {STANDBY}; font-size: 11pt; font-weight: 600; }}
"""


def apply_dark_theme(app: QApplication) -> None:
    app.setStyle("Fusion")
    pal = QPalette()
    roles = {
        QPalette.ColorRole.Window: BG,
        QPalette.ColorRole.WindowText: TEXT,
        QPalette.ColorRole.Base: PANEL,
        QPalette.ColorRole.AlternateBase: "#1d1d1d",
        QPalette.ColorRole.Text: TEXT,
        QPalette.ColorRole.Button: PANEL_ALT,
        QPalette.ColorRole.ButtonText: TEXT,
        QPalette.ColorRole.Highlight: ACCENT,
        QPalette.ColorRole.HighlightedText: "#ffffff",
        QPalette.ColorRole.ToolTipBase: PANEL_ALT,
        QPalette.ColorRole.ToolTipText: TEXT,
        QPalette.ColorRole.PlaceholderText: TEXT_MUTED,
        QPalette.ColorRole.Link: ACCENT,
    }
    for role, color in roles.items():
        pal.setColor(role, QColor(color))
    pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, QColor("#555"))
    pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, QColor("#555"))
    app.setPalette(pal)
    app.setStyleSheet(STYLESHEET)

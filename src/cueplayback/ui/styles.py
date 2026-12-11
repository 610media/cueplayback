"""Pro dark-mode AV console stylesheet.

Surface hierarchy: #14161A base canvas, #1C1F24 panels, #252930 cards / headers,
#2F353F hairline borders, #0E1013 recessed readouts. High-contrast text, no glare.
"""

from __future__ import annotations

import sys

from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import QApplication

BG = "#14161A"  # base canvas
PANEL = "#1C1F24"  # column panels
PANEL_ALT = "#252930"  # cards, headers, buttons
CARD = PANEL_ALT
INPUT = "#2A2F37"
BORDER = "#2F353F"  # subtle 1px borders
RECESSED = "#0E1013"  # timecode readouts, scrubber well
TEXT = "#ECEEF1"
TEXT_MUTED = "#8B93A1"
ACCENT = "#3b82f6"  # selection / focus
GO = "#16a34a"
GO_HOVER = "#22c55e"
STANDBY = "#facc15"
LIVE = "#22c55e"
WARN = "#f59e0b"
DANGER = "#dc2626"
DANGER_HOVER = "#ef4444"
AMBER = "#f59e0b"
PANIC = "#e1452b"  # amber-red: unmistakable, not the same red as "critical"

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
QPushButton:hover {{ background: #2E333B; border-color: #3B424D; }}
QPushButton:pressed {{ background: #363C46; }}
QPushButton:disabled {{ color: #555; background: #191B1F; }}
QPushButton:checked {{ background: {WARN}; color: #111; border-color: {WARN}; }}

QPushButton#transportButton {{
    min-height: 34px; font-size: 10pt; padding: 4px 8px;
}}
QPushButton#transportToggle {{ min-height: 24px; padding: 2px 8px; font-size: 8.5pt; }}
QPushButton#goButton {{
    min-height: 44px; min-width: 96px; font-size: 18pt; font-weight: 800;
    background: {GO}; color: white; border: 1px solid #15803d;
}}
QPushButton#goButton:hover {{ background: {GO_HOVER}; }}
QPushButton#goButton:pressed {{ background: #15803d; }}
QPushButton#panicButton {{
    min-height: 34px; font-size: 10pt; font-weight: 800; letter-spacing: 1px;
    background: {PANIC}; color: white; border: 1px solid #9a2a17;
}}
QPushButton#panicButton:hover {{ background: {DANGER_HOVER}; }}
QPushButton#addButton {{ padding: 3px 4px; font-size: 9pt; }}

QTableView {{
    background: {PANEL};
    alternate-background-color: #20242A;
    border: 1px solid {BORDER};
    border-radius: 6px;
    gridline-color: {BORDER};
    selection-background-color: #1e3a5f;
    selection-color: {TEXT};
}}
QTableView#cueCards {{ background: {PANEL}; border: none; }}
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
QScrollBar::handle:vertical {{ background: #3B424D; min-height: 24px; border-radius: 5px; margin: 2px; }}
QScrollBar:horizontal {{ background: {PANEL}; height: 12px; margin: 0; }}
QScrollBar::handle:horizontal {{ background: #3B424D; min-width: 24px; border-radius: 5px; margin: 2px; }}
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
QSplitter::handle:horizontal {{ width: 6px; }}
QSplitter::handle:hover {{ background: {BORDER}; }}

QFrame#column {{ background: {PANEL}; border: 1px solid {BORDER}; border-radius: 6px; }}
QFrame#columnHeader {{
    background: {PANEL_ALT}; border: none; border-bottom: 1px solid {BORDER};
    border-top-left-radius: 6px; border-top-right-radius: 6px;
}}
QFrame#readout {{ background: {RECESSED}; border: 1px solid {BORDER}; border-radius: 6px; }}
QLabel#readoutCaption {{ color: {TEXT_MUTED}; font-size: 8pt; font-weight: 700; letter-spacing: 1px; }}
QLabel#statusChip {{
    background: {PANEL_ALT}; border: 1px solid {BORDER}; border-radius: 9px;
    padding: 1px 8px; font-size: 8.5pt; font-weight: 700; color: {TEXT_MUTED};
}}
QLabel#statusChip[state="live"] {{ color: #0b0b0b; background: {LIVE}; border-color: {LIVE}; }}
QLabel#statusChip[state="paused"] {{ color: #0b0b0b; background: {AMBER}; border-color: {AMBER}; }}
QLabel#statusChip[state="loading"] {{ color: white; background: #1d4ed8; border-color: #1d4ed8; }}
QLabel#hwBadge {{
    background: rgba(0, 0, 0, 160); color: #cfd6e0; border-radius: 3px;
    padding: 1px 6px; font-family: "{MONO_FONT}"; font-size: 8pt;
}}
QToolButton#sectionToggle {{
    background: {PANEL_ALT}; border: none; border-bottom: 1px solid {BORDER};
    padding: 6px 8px; font-size: 9pt; font-weight: 700; color: {TEXT}; text-align: left;
}}
QToolButton#sectionToggle:hover {{ background: #2E333B; }}
QWidget#sectionBody {{ background: {PANEL}; }}

QFrame#banner {{
    background: #3b2a06; border: 1px solid {WARN}; border-radius: 6px;
}}
QFrame#banner QLabel {{ color: #fde68a; }}
QLabel#previewScreen {{ background: transparent; border: none; color: #555; }}
QLabel#timecodeElapsed {{ color: {TEXT}; }}
QLabel#timecodeRemaining {{ color: {TEXT}; }}
QLabel#timecodeRemaining[warn="true"] {{ color: {AMBER}; }}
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
        QPalette.ColorRole.AlternateBase: "#20242A",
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

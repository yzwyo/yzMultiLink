"""视觉主题：色值、字号、QSS 全部取自需求说明书 3.4 / 3.5。

浅色 / 深色两套 token，同一份 QSS 模板替换变量，保证语义色不硬编码。
"""
from __future__ import annotations

from dataclasses import dataclass

LIGHT = {
    "bg": "#f6f7f9",
    "frame": "#eef1f5",
    "card": "#ffffff",
    "muted": "#eef1f5",
    "muted2": "#fafbfc",
    "secondary": "#e8edf4",
    "fg": "#1f2328",
    "fg_muted": "#5c6672",
    "dim": "#9aa1ab",
    "border": "#d8dee6",
    "primary": "#2563eb",
    "primary_hover": "#1d4ed8",
    "primary_surface": "#e8f0fe",
    "success": "#15803d",
    "success_surface": "#e7f6ec",
    "warning": "#a16207",
    "warning_surface": "#fdf6e3",
    "danger": "#b91c1c",
    "danger_surface": "#fdebec",
    "series1": "#2563eb",
    "series2": "#0d9488",
    "series3": "#a855f7",
    "series4": "#ea580c",
    "input": "#ffffff",
    "shadow": "rgba(15,23,42,0.10)",
}

DARK = {
    "bg": "#15171c",
    "frame": "#101216",
    "card": "#1c1f26",
    "muted": "#23272f",
    "muted2": "#191c22",
    "secondary": "#2a303a",
    "fg": "#e7eaf0",
    "fg_muted": "#9aa3b2",
    "dim": "#6b7482",
    "border": "#333a46",
    "primary": "#3b82f6",
    "primary_hover": "#2f6fdc",
    "primary_surface": "#1b2b45",
    "success": "#4ade80",
    "success_surface": "#132a1d",
    "warning": "#fbbf24",
    "warning_surface": "#2c2312",
    "danger": "#f87171",
    "danger_surface": "#2e1a1b",
    "series1": "#3b82f6",
    "series2": "#2dd4bf",
    "series3": "#c084fc",
    "series4": "#fb923c",
    "input": "#23272f",
    "shadow": "rgba(0,0,0,0.45)",
}

SERIES_KEYS = ["series1", "series2", "series3", "series4"]
FONT_SANS = '"Microsoft YaHei UI", "Segoe UI", sans-serif'
FONT_MONO = 'Consolas, "Cascadia Mono", monospace'


@dataclass
class Theme:
    name: str = "light"

    @property
    def t(self) -> dict:
        return DARK if self.name == "dark" else LIGHT

    def color(self, key: str) -> str:
        return self.t.get(key, "#000000")

    def series(self, idx: int) -> str:
        return self.t[SERIES_KEYS[idx % len(SERIES_KEYS)]]

    # ------------------------------------------------------------------ QSS
    def qss(self) -> str:
        c = self.t
        return f"""
* {{
    font-family: {FONT_SANS};
    font-size: 13px;
    outline: none;
}}
QWidget {{
    color: {c['fg']};
    background: transparent;
}}
QMainWindow, #Shell {{
    background: {c['frame']};
}}
#TopBar, #BottomBar, #Nav {{
    background: {c['card']};
}}
#TopBar {{ border-bottom: 1px solid {c['border']}; }}
#BottomBar {{ border-top: 1px solid {c['border']}; }}
#Nav {{ border-right: 1px solid {c['border']}; }}
#AlertBar {{
    background: {c['warning_surface']};
    border-bottom: 1px solid {c['border']};
}}
#AlertBar[danger="true"] {{ background: {c['danger_surface']}; }}
#Content {{ background: {c['bg']}; }}

QLabel#AppTitle {{ font-size: 15px; font-weight: 500; }}
QLabel#NavGroup {{ font-size: 11px; color: {c['dim']}; padding: 10px 12px 4px; }}
QLabel.Muted {{ color: {c['fg_muted']}; font-size: 11px; }}
QLabel.Empty {{ color: {c['fg_muted']}; font-size: 12px; padding: 26px 12px; }}
QLabel#CardTitle {{ font-size: 13px; font-weight: 500; }}
QLabel#SectionTitle {{ font-size: 15px; font-weight: 500; }}
QLabel#BigNum {{ font-size: 24px; font-weight: 500; }}
QLabel#RateNum {{ font-size: 17px; font-weight: 500; }}
QLabel.Mono {{ font-family: {FONT_MONO}; }}
QLabel.MonoSmall {{ font-family: {FONT_MONO}; font-size: 11px; color: {c['fg_muted']}; }}

QFrame#Card {{
    background: {c['card']};
    border: 1px solid {c['border']};
    border-radius: 8px;
}}
QFrame#FlatCard {{
    background: {c['card']};
    border: 1px solid {c['border']};
    border-radius: 8px;
}}
QFrame#SubCard {{
    background: {c['muted2']};
    border: 1px solid {c['border']};
    border-radius: 8px;
}}
QFrame#Rule {{
    background: {c['border']};
    border: none;
}}
QFrame#WarningBox {{
    background: {c['warning_surface']};
    border: 1px solid {c['warning_surface']};
    border-radius: 8px;
}}

QPushButton {{
    font-size: 12px;
    padding: 6px 14px;
    border-radius: 6px;
    border: 1px solid {c['border']};
    background: transparent;
    color: {c['fg']};
}}
QPushButton:hover {{ background: {c['muted']}; }}
QPushButton:pressed {{ background: {c['secondary']}; }}
QPushButton:disabled {{ color: {c['dim']}; border-color: {c['muted']}; }}
QPushButton#Primary {{
    background: {c['primary']};
    border-color: {c['primary']};
    color: #ffffff;
    font-weight: 500;
}}
QPushButton#Primary:hover {{ background: {c['primary_hover']}; border-color: {c['primary_hover']}; }}
QPushButton#Primary:disabled {{ background: {c['muted']}; border-color: {c['muted']}; color: {c['dim']}; }}
QPushButton#Danger {{
    border-color: {c['danger']};
    color: {c['danger']};
}}
QPushButton#Danger:hover {{ background: {c['danger_surface']}; }}
QPushButton#Small {{ font-size: 11px; padding: 4px 10px; }}
/* 顶部「聚合方案」切换按钮：比普通小按钮更大更醒目，圆角胶囊状（UX-31） */
QPushButton#ModeSwitch {{
    font-size: 12.5px;
    font-weight: 500;
    padding: 6px 16px;
    min-height: 22px;
    border: 1px solid {c['border']};
    border-radius: 16px;
    background: {c['card']};
    color: {c['fg']};
}}
QPushButton#ModeSwitch:hover {{
    border-color: {c['primary']};
    color: {c['primary']};
    background: {c['primary_surface']};
}}
QPushButton#ModeSwitch:pressed {{ background: {c['secondary']}; }}
QLabel#ModeHint {{ color: {c['dim']}; font-size: 11px; }}
QPushButton#Link {{
    border: none;
    background: transparent;
    color: {c['primary']};
    padding: 2px 4px;
}}
QPushButton#Link:hover {{ text-decoration: underline; }}

QLineEdit, QSpinBox, QComboBox {{
    background: {c['input']};
    border: 1px solid {c['border']};
    border-radius: 6px;
    padding: 5px 8px;
    color: {c['fg']};
    selection-background-color: {c['primary']};
}}
QLineEdit:focus, QSpinBox:focus, QComboBox:focus {{ border-color: {c['primary']}; }}
QComboBox::drop-down {{ border: none; width: 18px; }}
QComboBox QAbstractItemView {{
    background: {c['card']};
    border: 1px solid {c['border']};
    selection-background-color: {c['primary_surface']};
    selection-color: {c['fg']};
    outline: none;
}}

QCheckBox {{ font-size: 12px; spacing: 7px; }}
QCheckBox::indicator {{
    width: 14px; height: 14px; border-radius: 3px;
    border: 1px solid {c['border']}; background: {c['input']};
}}
QCheckBox::indicator:checked {{
    background: {c['primary']}; border-color: {c['primary']};
}}

QScrollArea {{ border: none; background: transparent; }}
QScrollBar:vertical {{ background: transparent; width: 8px; margin: 2px; }}
QScrollBar::handle:vertical {{
    background: {c['border']}; border-radius: 4px; min-height: 26px;
}}
QScrollBar::handle:vertical:hover {{ background: {c['dim']}; }}
QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; }}
QScrollBar:horizontal {{ background: transparent; height: 8px; }}
QScrollBar::handle:horizontal {{ background: {c['border']}; border-radius: 4px; min-width: 26px; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}

QTableWidget, QTableView {{
    background: {c['card']};
    border: none;
    gridline-color: {c['muted']};
    selection-background-color: {c['primary_surface']};
    selection-color: {c['fg']};
}}
QHeaderView::section {{
    background: {c['card']};
    color: {c['fg_muted']};
    border: none;
    border-bottom: 1px solid {c['border']};
    padding: 6px 10px;
    font-size: 11px;
    font-weight: 400;
}}
QTableWidget::item {{ padding: 4px 8px; }}
QTableWidget::item:selected {{ background: {c['primary_surface']}; color: {c['fg']}; }}

QListWidget {{
    background: {c['card']};
    border: 1px solid {c['border']};
    border-radius: 6px;
    padding: 4px;
}}
QListWidget::item {{ padding: 5px 7px; border-radius: 4px; }}
QListWidget::item:selected {{ background: {c['primary_surface']}; color: {c['fg']}; }}

QMenu {{
    background: {c['card']};
    border: 1px solid {c['border']};
    border-radius: 8px;
    padding: 5px;
}}
QMenu::item {{ padding: 6px 18px; border-radius: 4px; font-size: 12px; }}
QMenu::item:selected {{ background: {c['muted']}; }}
QMenu::separator {{ height: 1px; background: {c['border']}; margin: 4px 6px; }}

QDialog {{ background: {c['card']}; }}
QToolTip {{
    background: {c['card']};
    color: {c['fg']};
    border: 1px solid {c['border']};
    padding: 5px 8px;
}}
QProgressBar {{
    background: {c['muted']}; border: none; border-radius: 2px; height: 4px;
}}
QProgressBar::chunk {{ background: {c['primary']}; border-radius: 2px; }}
"""

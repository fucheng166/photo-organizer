"""界面主题：使用开源库 PyQtDarkTheme（pyqtdarktheme-fork，MIT 许可）提供的扁平化浅色/深色主题，
再叠加本软件自己的少量样式（步骤编号、主按钮、卡片、去向框等）。

外观可选：跟随系统 / 浅色 / 深色（工具 → 外观），保存在 QSettings。
主题库缺失或出错时退回 Qt 自带的 Fusion 风格，不影响使用。
"""
from __future__ import annotations

import logging
import sys

from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication

log = logging.getLogger(__name__)

ACCENT = "#1f6feb"
MODES = [("auto", "跟随系统"), ("light", "浅色"), ("dark", "深色")]

_current = {"dark": False}


def system_is_dark() -> bool:
    try:
        import darkdetect
        return bool(darkdetect.isDark())
    except Exception:  # noqa: BLE001
        return False


def is_dark() -> bool:
    return _current["dark"]


def _extra_qss(dark: bool) -> str:
    card_bg = "#25282d" if dark else "#ffffff"
    card_border = "#3a3f46" if dark else "#dfe3e8"
    sub = "#9aa4af" if dark else "#5f6b76"
    dest_bg, dest_fg, dest_bd = (("#132b4a", "#dbe9ff", "#2f5f9e") if dark
                                 else ("#eef5ff", "#102a43", "#9ec5fe"))
    return f"""
QGroupBox#card {{
    background: {card_bg};
    border: 1px solid {card_border};
    border-radius: 8px;
    margin-top: 6px;
    padding: 8px 10px;
}}
QGroupBox#card::title {{
    subcontrol-origin: margin;
    left: 12px;
    padding: 0 4px;
    font-weight: bold;
}}
QLabel#step {{
    background: {ACCENT};
    color: white;
    border-radius: 12px;
    min-width: 24px; max-width: 24px;
    min-height: 24px; max-height: 24px;
    font-weight: bold;
    qproperty-alignment: AlignCenter;
}}
QLabel#stepTitle {{
    font-weight: bold;
}}
QLabel#sub {{
    color: {sub};
}}
QLabel#appTitle {{
    font-size: 16pt;
    font-weight: bold;
}}
QPushButton#primary {{
    background: {ACCENT};
    color: white;
    border: none;
    border-radius: 6px;
    padding: 6px 18px;
    font-weight: bold;
}}
QPushButton#primary:hover {{ background: #3b82f6; }}
QPushButton#primary:pressed {{ background: #1858c7; }}
QPushButton#primary:disabled {{
    background: {"#3a3f46" if dark else "#c9d3df"};
    color: {"#7d8590" if dark else "#f5f7fa"};
}}
QLabel#destBox {{
    background: {dest_bg};
    color: {dest_fg};
    border: 1px solid {dest_bd};
    border-radius: 6px;
    padding: 8px;
}}
QLabel#imageBox {{
    background: #1b1d21;
    color: #9aa4af;
    border-radius: 8px;
}}
QLabel#hintWarn {{
    color: {"#ffb454" if dark else "#c76b00"};
    font-weight: bold;
}}
QTableWidget {{
    gridline-color: transparent;
}}
QHeaderView::section {{
    font-weight: bold;
    padding: 4px 6px;
}}
"""


def apply_theme(app: QApplication | None = None, mode: str = "auto") -> bool:
    """应用主题；返回当前是否为深色。"""
    app = app or QApplication.instance()
    if app is None:
        return False
    dark = system_is_dark() if mode == "auto" else mode == "dark"
    _current["dark"] = dark
    f = QFont("Microsoft YaHei UI" if sys.platform == "win32" else app.font().family())
    f.setPointSize(10 if sys.platform == "win32" else max(app.font().pointSize(), 10))
    app.setFont(f)
    try:
        import qdarktheme
        # 固定为 light/dark（不用库自带的 auto 监听线程），跟随系统由我们在启动时判断
        qdarktheme.setup_theme("dark" if dark else "light", corner_shape="rounded",
                               custom_colors={"primary": ACCENT if not dark else "#58a6ff"},
                               additional_qss=_extra_qss(dark))
    except Exception as e:  # noqa: BLE001
        log.warning("加载界面主题失败，改用默认风格：%s", e)
        app.setStyle("Fusion")
        app.setStyleSheet(_extra_qss(dark))
    return dark

"""yzMultiLink — 多链路聚合客户端.

纯标准库实现的多链路聚合内核 + PySide6 原生界面。
"""

import sys
from pathlib import Path

__version__ = "1.8.5"
__author__ = "yzwyo"
__source__ = "https://github.com/yzwyo/yzMultiLink"
__license__ = "GPL-3.0-or-later"
__copyright__ = "Copyright (C) 2026 yzwyo"
APP_NAME = "yzMultiLink"
APP_ID = "yzMultiLink"
APP_DESC = "多链路聚合"

DEFAULT_PORT = 7890
MIN_WINDOW = (1000, 660)
DEFAULT_WINDOW = (1120, 700)


def resource_path(name: str) -> Path:
    """资源文件路径（name 相对包目录，如 "assets/app.ico"、"tools/sing-box.exe"）。

    打包后资源在 `_MEIPASS/multilink/...`；源码运行时相对 `src/multilink/...`。
    """
    base = getattr(sys, "_MEIPASS", None)
    if base:
        for root in (Path(base) / "multilink", Path(base)):
            cand = root / name
            if cand.exists():
                return cand
    return Path(__file__).resolve().parent / name

"""打包脚本：PyInstaller 单文件 Windows 客户端。

    python 开发工具/build.py            # 打包到 客户端/
    python 开发工具/build.py --onedir   # 目录形态（启动更快）

产物：客户端/yzMultiLink.exe（单文件，已内嵌 sing-box 与图标）
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from typing import Optional
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
OUT = ROOT / "客户端"
APP_NAME = "yzMultiLink"


def prepare_icon(dst: Path) -> Path:
    """沿用 src/multilink/assets/app.ico（源码与 exe 用同一张图，避免两套 logo）。"""
    src = SRC / "multilink" / "assets" / "app.ico"
    if src.exists():
        shutil.copy2(src, dst)
        return dst
    print("警告：未找到 app.ico，使用无图标打包")
    return dst


def build(onedir: bool = False, dist: Optional[Path] = None) -> int:
    out = dist or OUT
    out.mkdir(parents=True, exist_ok=True)
    icon = prepare_icon(OUT / "app.ico")
    entry = ROOT / "run_app.py"
    args = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean",
        "--onedir" if onedir else "--onefile",
        "--windowed",
        "--name", APP_NAME,
        "--paths", str(SRC),
        "--distpath", str(out),
        "--workpath", str(ROOT / "开发工具" / "build"),
        "--specpath", str(ROOT / "开发工具" / "build"),
        "--collect-submodules", "multilink",
        "--add-data", f"{SRC / 'multilink' / 'assets'};multilink/assets",
        "--exclude-module", "tkinter",
        "--exclude-module", "PySide6.QtWebEngineCore",
        "--exclude-module", "PySide6.QtQml",
        "--exclude-module", "PySide6.Qt3DCore",
        "--exclude-module", "PySide6.QtMultimedia",
        "--exclude-module", "PySide6.QtQuick",
    ]
    if icon.exists():
        args += ["--icon", str(icon)]
    # 版本信息（资源管理器"属性→详细信息"里的产品名/版本/版权）
    ver = ROOT / "开发工具" / "version_info.txt"
    if ver.exists():
        args += ["--version-file", str(ver)]
    # 内嵌 sing-box（用户要求单文件自带 TUN 组件）；GPLv3，随包附许可说明
    singbox = OUT / "run" / "tools" / "sing-box.exe"
    if singbox.exists():
        args += ["--add-binary", f"{singbox};multilink/tools"]
        print(f"内嵌 sing-box：{singbox.stat().st_size / 1e6:.1f} MB")
    else:
        print("未找到 sing-box.exe，网卡模式将需要用户下载组件")
    args.append(str(entry))
    print("执行：", " ".join(args))
    cp = subprocess.run(args)
    if cp.returncode != 0:
        return cp.returncode
    exe = out / (f"{APP_NAME}.exe" if not onedir else f"{APP_NAME}/{APP_NAME}.exe")
    if exe.exists():
        size = exe.stat().st_size / 1e6
        print(f"\n打包完成：{exe}  ({size:.1f} MB)")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--onedir", action="store_true", help="目录形态，启动更快")
    ap.add_argument("--dist", default="",
                    help="输出目录（默认 客户端/）。程序正在运行时打包到临时目录，关掉后再替换")
    a = ap.parse_args()
    sys.exit(build(a.onedir, Path(a.dist) if a.dist else None))

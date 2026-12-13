"""验证"程序正在运行时卸载"是否会把进程一起结束（用户实测：卸完托盘图标还在）。

    python 测试/test_nsis_running_uninstall.py
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SETUP = ROOT / "图" / "_setup_test" / "yzMultiLink_Setup_test.exe"
DST = Path(r"D:\tmp\nsis_run")
EXE = "yzMultiLink.exe"


def procs() -> list[str]:
    out = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {EXE}", "/NH"],
                         capture_output=True, text=True, errors="ignore")
    return [ln for ln in out.stdout.splitlines() if EXE.lower() in ln.lower()]


def main() -> int:
    if not SETUP.exists():
        print("缺少测试包:", SETUP)
        return 2
    shutil.rmtree(DST, ignore_errors=True)

    print("1) 静默安装 ->", DST)
    subprocess.run([str(SETUP), "/S", f"/D={DST}"], timeout=180,
                   creationflags=0x00000008)
    for _ in range(60):
        if (DST / EXE).exists():
            break
        time.sleep(0.5)
    if not (DST / EXE).exists():
        print("   安装失败")
        return 1
    print("   安装完成")

    print("2) 启动安装后的程序（模拟用户卸载时程序还在跑）")
    subprocess.Popen([str(DST / EXE), "--minimized"], cwd=str(DST),
                     creationflags=0x00000008)
    for _ in range(40):
        if procs():
            break
        time.sleep(0.5)
    before = procs()
    print("   运行中进程数:", len(before))
    if not before:
        print("   程序没起来，测试无效")
        return 1

    print("3) 程序运行中直接卸载")
    subprocess.run([str(DST / "Uninstall.exe"), "/S"], timeout=180,
                   creationflags=0x00000008)
    for _ in range(40):
        if not procs() and not (DST / EXE).exists():
            break
        time.sleep(0.5)
    after = procs()
    print("   卸载后进程数:", len(after))
    print("   主程序存在:", (DST / EXE).exists())
    print("   目录存在:", DST.exists())
    ok = (not after) and (not (DST / EXE).exists())
    print("\n结论:", "通过（进程被结束、文件已删）" if ok else "失败：还有进程或文件残留")
    if after:
        for ln in after:
            print("   残留:", ln.strip())
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

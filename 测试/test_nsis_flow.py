"""NSIS 安装包静默安装/卸载自测（用 TEST_USER 版，不需要提权）。

    python 测试/test_nsis_flow.py
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import time
import winreg
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SETUP = ROOT / "图" / "_setup_test" / "yzMultiLink_Setup_test.exe"
DST = Path(r"D:\tmp\nsis_t")
KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\yzMultiLink"


def wait_for(pred, seconds: float = 60.0) -> bool:
    end = time.time() + seconds
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.5)
    return False


def report(tag: str) -> None:
    print(f"\n=== {tag}")
    for f in ("yzMultiLink.exe", "Uninstall.exe", "run/运行目录说明.txt",
              "run/logs", "run/tools"):
        p = DST / f
        print(f"  {f}: {'OK' if p.exists() else '-'}")
    print("  桌面快捷方式:", (Path.home() / "Desktop" / "yzMultiLink.lnk").exists())
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, KEY) as k:
            print("  注册表:", winreg.QueryValueEx(k, "DisplayName")[0],
                  "|", winreg.QueryValueEx(k, "InstallLocation")[0])
    except OSError:
        print("  注册表: MISSING")


def main() -> int:
    if not SETUP.exists():
        print("缺少测试安装包:", SETUP)
        return 2
    shutil.rmtree(DST, ignore_errors=True)

    args = ["/S", f"/D={DST}"]
    print("安装:", SETUP, args)
    cp = subprocess.run([str(SETUP), *args], timeout=180,
                        creationflags=0x00000008)  # DETACHED_PROCESS
    print("安装进程退出码:", cp.returncode)
    ok = wait_for(lambda: (DST / "Uninstall.exe").exists())
    print("安装完成:", ok)
    report("安装后")
    if not ok:
        return 1

    print("\n卸载:", DST / "Uninstall.exe", "/S")
    cp2 = subprocess.run([str(DST / "Uninstall.exe"), "/S"], timeout=180,
                         creationflags=0x00000008)
    print("卸载进程退出码:", cp2.returncode)
    gone = wait_for(lambda: not (DST / "yzMultiLink.exe").exists())
    time.sleep(1.0)
    print("主程序已删:", gone, "| 目录还在:", DST.exists(),
          "| run 还在:", (DST / "run").exists())
    report("卸载后")
    return 0 if (gone and not (DST / "run").exists()) else 1


if __name__ == "__main__":
    sys.exit(main())

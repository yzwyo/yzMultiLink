"""安装器静默流程自测（不进 unittest，供手动/脚本验证）。

    python 测试/test_installer_flow.py
"""
from __future__ import annotations

import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "安装器"))

import installer  # noqa: E402

DST = Path("D:/tmp/ml_install_selftest")


def show(title: str) -> None:
    print(f"\n=== {title}")
    print("安装目录存在:", DST.exists())
    for sub in ("", "run", "run/logs", "run/tools"):
        p = DST / sub if sub else DST
        print(f"  {p}: {'OK' if p.exists() else 'MISSING'}")
    exe = DST / installer.EXE_NAME
    print("  主程序:", exe.exists(), exe.stat().st_size if exe.exists() else "-")
    print("  桌面快捷方式:", (installer.desktop_dir() / "yzMultiLink.lnk").exists())
    print("  开始菜单快捷方式:", (installer.start_menu_dir() / "yzMultiLink.lnk").exists())
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, installer.UNINSTALL_KEY) as k:
            print("  卸载注册项:", winreg.QueryValueEx(k, "DisplayName")[0],
                  winreg.QueryValueEx(k, "InstallLocation")[0])
    except OSError:
        print("  卸载注册项: MISSING")


def main() -> int:
    if sys.platform != "win32":
        print("仅 Windows")
        return 1
    shutil.rmtree(DST, ignore_errors=True)
    t0 = time.time()
    ok, err = installer.do_install(DST, desktop=True, startmenu=True,
                                   log=lambda s: print("  >", s))
    print(f"\n安装结果 ok={ok} err={err} 用时 {time.time() - t0:.1f}s")
    show("安装后")

    if not ok:
        return 1
    # 卸载（保留 run）
    ok2, err2 = installer.do_uninstall(keep_run=True, log=lambda s: print("  >", s))
    print(f"\n卸载结果 ok={ok2} err={err2}")
    print("  主程序还在:", (DST / installer.EXE_NAME).exists())
    print("  run 目录保留:", (DST / "run").exists())
    print("  桌面快捷方式:", (installer.desktop_dir() / "yzMultiLink.lnk").exists())
    return 0 if (ok2 and not (DST / installer.EXE_NAME).exists()) else 1


if __name__ == "__main__":
    sys.exit(main())

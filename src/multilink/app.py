"""程序入口：GUI / 无窗口控制面 / 独立自检子进程。

用法：
  MultiLink.exe                        启动界面
  MultiLink.exe --demo                 演示模式（模拟数据，界面标注）
  MultiLink.exe --minimized            启动后最小化到托盘（供开机自启）
  MultiLink.exe --serve --serve-port 7891   仅启动控制面，供脚本调用
  MultiLink.exe --selfcheck-json        独立进程自检（由主进程调用）
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
from pathlib import Path


def _bootstrap_path() -> None:
    here = Path(__file__).resolve()
    if getattr(sys, "frozen", False):
        return
    src = here.parent
    if (src / "multilink").exists() and str(src) not in sys.path:
        sys.path.insert(0, str(src))


_bootstrap_path()

from multilink import APP_NAME, __version__          # noqa: E402
from multilink.core.config import (Config, app_dir, log_dir,               # noqa: E402
                                   log_dir_fallback)


def _parse(argv) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="MultiLink", add_help=True)
    ap.add_argument("--demo", action="store_true", help="演示模式：使用模拟网卡数据")
    ap.add_argument("--minimized", action="store_true", help="启动后最小化到托盘")
    ap.add_argument("--port", type=int, default=0, help="覆盖本地代理端口")
    ap.add_argument("--selfcheck-json", action="store_true", help="内部：独立进程自检")
    ap.add_argument("--serve", action="store_true", help="无窗口模式，仅启动 HTTP 控制面")
    ap.add_argument("--serve-port", type=int, default=7891, help="控制面端口")
    ap.add_argument("--smoke", action="store_true",
                    help="内部：隐藏窗口自动点一次「启动聚合」并把结果写到 run/smoke.json")
    ap.add_argument("--version", action="store_true")
    return ap.parse_args(argv)


def setup_logging(level: str = "INFO"):
    """初始化日志；返回一条需要提示给用户的说明（正常时 None）。

    OPT-23：日志写不进去**绝不能让程序起不来**，也不能静默 —— 旧实现直接 new
    RotatingFileHandler 且没有 try，遇到权限问题整段会话零日志。
    """
    import logging
    from logging.handlers import RotatingFileHandler
    root = logging.getLogger()
    if root.handlers:
        return None
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    note = None
    try:
        handler = RotatingFileHandler(log_dir() / "multilink.log", maxBytes=2 * 1024 * 1024,
                                      backupCount=3, encoding="utf-8")
    except OSError as exc:                     # 权限/磁盘/占用
        note = f"日志文件无法写入（{type(exc).__name__}），本次不落盘"
        handler = (logging.StreamHandler(sys.stderr) if sys.stderr is not None
                   else logging.NullHandler())
    else:
        if log_dir_fallback():
            note = f"程序目录不可写，日志已改写到 {log_dir()}"
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s %(threadName)s %(message)s"))
    root.addHandler(handler)
    return note


def make_logger():
    import logging
    lg = logging.getLogger("multilink.engine")
    return lambda msg: lg.info(msg)


def main(argv=None) -> int:
    args = _parse(argv if argv is not None else sys.argv[1:])
    if args.version:
        from multilink import __author__, __source__
        print(f"{APP_NAME} {__version__}  ·  {__author__}  ·  {__source__}")
        return 0

    if args.selfcheck_json:
        from multilink.core.selfcheck import run_payload
        try:
            payload = json.loads(sys.stdin.read() or "{}")
        except Exception:                              # noqa: BLE001
            payload = {}
        return run_payload(payload)

    cfg = Config()
    if args.port:
        cfg.set("port", int(args.port))
        cfg.save()

    log_note = setup_logging(str(cfg.get("settings.log_level", "INFO")))
    from multilink.core.engine import Engine
    engine = Engine(cfg, log=make_logger(), demo=True if args.demo else None)
    if log_note:
        engine.emit(log_note, "warn")

    if args.serve:
        from multilink.serve import serve
        return serve(engine, cfg, port=args.serve_port)

    from PySide6.QtCore import Qt
    from PySide6.QtGui import QFont
    from PySide6.QtWidgets import QApplication
    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    app = QApplication(sys.argv[:1])
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(__version__)
    # 不要再设 applicationDisplayName：Windows 平台会把它拼到 windowTitle 后面，
    # 而 windowTitle 已含 "- yzwyo"，会变成 "yzMultiLink · 多链路聚合 - yzwyo - yzMultiLink - yzwyo"。
    app.setApplicationDisplayName("")
    try:
        from multilink import resource_path
        ico = resource_path("assets/app.ico")
        if ico.exists():
            from PySide6.QtGui import QIcon
            app.setWindowIcon(QIcon(str(ico)))
    except Exception:                                  # noqa: BLE001
        pass
    app.setQuitOnLastWindowClosed(False)
    font = QFont("Microsoft YaHei UI")
    font.setPixelSize(13)
    app.setFont(font)

    from multilink.client.main_window import MainWindow, _system_dark
    from multilink.client.theme import Theme
    key = str(cfg.get("settings.theme", "light"))
    theme = Theme("dark" if (key == "dark" or (key == "system" and _system_dark())) else "light")

    # 单实例互斥：已有一个实例时，把它的窗口激活后直接退出
    if not args.smoke and not _acquire_single_instance():
        return 0

    win = MainWindow(engine, theme, cfg)
    _bind_single_instance(win)
    if args.smoke:
        return _smoke(win, engine, app)
    if args.minimized and bool(cfg.get("settings.minimize_to_tray", True)):
        win.hide()
        from PySide6.QtWidgets import QSystemTrayIcon
        if QSystemTrayIcon.isSystemTrayAvailable():
            win.tray.showMessage(APP_NAME, "已最小化到托盘，聚合在后台运行",
                                 QSystemTrayIcon.Information, 3000)
    else:
        win.show()

    def _excepthook(etype, value, tb) -> None:
        text = "".join(traceback.format_exception(etype, value, tb))
        try:
            with open(log_dir() / "crash.log", "a", encoding="utf-8") as fh:
                fh.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} ===\n{text}")
        except OSError:
            pass
        engine.emit(f"界面异常：{value}", "danger")

    sys.excepthook = _excepthook
    return app.exec()


_SINGLE_NAME = "yzMultiLink-single-instance"
_single_server = None
_MUTEX_NAME = "Local\\yzMultiLink-single-instance"
_mutex_handle = None


def _acquire_global_mutex() -> bool:
    """跨权限级别的单实例判定（管理员实例 vs 普通实例都要互相看得见）。

    实测踩到的坑：QLocalServer 的命名管道在「提权进程 vs 普通进程」之间连不上，
    旧逻辑把"连不上"当成"没有实例"→ removeServer 抢锁 → 两个窗口并存。
    改用 Win32 互斥体：句柄随进程退出自动释放，没有可以被抢的残留。
    """
    import ctypes
    from ctypes import wintypes
    global _mutex_handle
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        k32.CreateMutexW.restype = wintypes.HANDLE
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = k32.CreateMutexW(None, True, _MUTEX_NAME)
        err = ctypes.get_last_error()
        if not handle:
            # ERROR_ACCESS_DENIED(5)：同名互斥体已存在，但由**更高完整性级别**（管理员）
            # 的实例持有，中完整性进程拿不到 ALL_ACCESS。这不是"创建失败"，而是"已有实例"。
            if err == 5:
                return False
            return True                          # 其它异常不该拦住用户启动
        if err == 183:                           # ERROR_ALREADY_EXISTS
            k32.CloseHandle(handle)
            return False
        _mutex_handle = handle
        return True
    except Exception:                            # noqa: BLE001
        return True


def _other_instance_running() -> bool:
    """进程名兜底（仅冻结版）：mutex 万一拿不到时的最后一道判断。

    排除自己、父进程（PyInstaller bootloader）与自己派生的子进程。
    源码运行时 exe 名是 python.exe，会误伤其它脚本，所以只在打包版启用。
    """
    if not getattr(sys, "frozen", False):
        return False
    import ctypes
    from ctypes import wintypes

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
            ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        snap = k32.CreateToolhelp32Snapshot(0x2, 0)      # TH32CS_SNAPPROCESS
        if snap in (-1, 0xFFFFFFFFFFFFFFFF):
            return False
        me = os.getpid()
        rows = []
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        ok = k32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            rows.append((entry.th32ProcessID, entry.th32ParentProcessID, entry.szExeFile))
            ok = k32.Process32NextW(snap, ctypes.byref(entry))
        k32.CloseHandle(snap)
        parent = next((pp for pid, pp, _ in rows if pid == me), -1)
        mine = os.path.basename(sys.executable).lower()
        for pid, ppid, name in rows:
            if pid in (me, parent) or ppid == me:
                continue
            if name.lower() == mine:
                return True
    except Exception:                            # noqa: BLE001
        return False
    return False


def _activate_existing_window() -> bool:
    """管道连不上时（跨权限级别），直接找窗口标题把它拉到前台。"""
    import ctypes
    from ctypes import wintypes
    u32 = ctypes.WinDLL("user32", use_last_error=True)
    hits = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _cb(hwnd, _lparam):
        n = u32.GetWindowTextLengthW(hwnd)
        if n:
            buf = ctypes.create_unicode_buffer(n + 1)
            u32.GetWindowTextW(hwnd, buf, n + 1)
            if "yzMultiLink" in buf.value:
                hits.append(hwnd)
        return True

    try:
        u32.EnumWindows(_cb, 0)
    except Exception:                            # noqa: BLE001
        return False
    for hwnd in hits:
        try:
            u32.ShowWindow(hwnd, 9)              # SW_RESTORE
            u32.SetForegroundWindow(hwnd)
        except Exception:                        # noqa: BLE001
            pass
    return bool(hits)


def release_single_instance() -> None:
    """提权重启**之前**必须先放掉互斥体。

    否则新进程启动时判定「已有实例」，走激活旧窗口然后自己退出的分支；
    而本进程随即也退出 —— 用户看到的是程序直接消失了（提权重启必踩这个坑）。
    只在确认新进程已经拉起（ShellExecuteW 返回 > 32）之后才调用。
    """
    global _mutex_handle
    if not _mutex_handle:
        return
    try:
        ctypes.windll.kernel32.CloseHandle(_mutex_handle)
    except Exception:                                  # noqa: BLE001
        pass
    _mutex_handle = None


def _notify_existing() -> None:
    """通知已有实例显示窗口：先走命名管道，失败则按窗口标题激活。"""
    try:
        from PySide6.QtNetwork import QLocalSocket
        sock = QLocalSocket()
        sock.connectToServer(_SINGLE_NAME)
        if sock.waitForConnected(1200):
            sock.write(b"show")
            sock.flush()
            sock.waitForBytesWritten(500)
            sock.disconnectFromServer()
            return
    except Exception:                            # noqa: BLE001
        pass
    _activate_existing_window()


def _acquire_single_instance() -> bool:
    """本机只允许一个 GUI 实例；已有实例则激活它并返回 False。"""
    if not _acquire_global_mutex():
        _notify_existing()
        return False
    if _other_instance_running():                # mutex 异常时的兜底
        _notify_existing()
        return False
    # 已拿到互斥体 = 确定没有其它实例，此时清残留管道是安全的
    from PySide6.QtNetwork import QLocalServer
    QLocalServer.removeServer(_SINGLE_NAME)
    global _single_server
    _single_server = QLocalServer()
    _single_server.listen(_SINGLE_NAME)          # 失败不阻塞（只影响"激活窗口"）
    return True


def _bind_single_instance(win) -> None:
    """收到第二个实例的请求时，把主窗口拉到前台。"""
    if _single_server is None:
        return

    def on_new() -> None:
        while _single_server.hasPendingConnections():
            conn = _single_server.nextPendingConnection()
            try:
                conn.readyRead.connect(lambda c=conn: (c.readAll(), _activate(win)))
            except Exception:                    # noqa: BLE001
                pass
            _activate(win)

    def _activate(w) -> None:
        try:
            w.showNormal()
            w.show()
            w.raise_()
            w.activateWindow()
            w.toast("已有一个 yzMultiLink 在运行，已为你切回该窗口", "info", 3000)
        except Exception:                        # noqa: BLE001
            pass

    _single_server.newConnection.connect(on_new)


def _smoke(win, engine, app) -> int:
    """打包产物自检：真实点击按钮，验证 UI→引擎链路可用（结果写 run/smoke.json）。"""
    import json as _json
    from PySide6.QtCore import QTimer, Qt
    win.setAttribute(Qt.WA_DontShowOnScreen, True)
    win.show()
    out = {}

    attempts = {"n": 0}

    def pick() -> None:
        """等扫描出链路再点：onefile 首次启动时扫描可能比定时器晚到。"""
        try:
            links = engine.links()
            if not links and attempts["n"] < 40:
                attempts["n"] += 1
                QTimer.singleShot(400, pick)
                return
            engine.emit(f"冒烟自检：枚举到 {len(links)} 条链路，开始选路", "info")
            for link in links:
                if link["state"] != "down" and not link["metered"]:
                    engine.set_role(link["identity"], "aggregate")
            out["selected"] = engine.snapshot().get("selected", 0)
            out["picked"] = True
            engine.emit(f"冒烟自检：已选 {out['selected']} 条，模拟点击「启动聚合」", "info")
            win.start_btn.click()
        except Exception as exc:                        # noqa: BLE001
            out["pick_error"] = f"{type(exc).__name__}: {exc}"
            engine.emit(f"冒烟自检异常：{out['pick_error']}", "danger")

    def finish() -> None:
        snap = engine.snapshot()
        tun = engine.tun_state()
        out.update({"state": snap["state"], "mode": snap["mode"],
                    "mode_name": snap.get("mode_name", ""),
                    "selected": snap.get("selected", 0),
                    "btn": win.start_btn.text(), "busy": win._busy,
                    "btn_enabled": win.start_btn.isEnabled(),
                    "error": snap.get("error", ""),
                    "theme": win.theme.name,
                    "pages": len(win.pages),
                    "tun_running": bool(tun.get("running")),
                    "tun_adapter": tun.get("adapter", "")})
        try:
            from multilink.core.config import app_dir
            (app_dir() / "smoke.json").write_text(
                _json.dumps(out, ensure_ascii=False, indent=2), "utf-8")
            win.grab().save(str(app_dir() / "smoke.png"), "PNG")
        except Exception:                              # noqa: BLE001
            pass
        if out.get("state") in ("running", "degraded"):
            out["force_stopped"] = True
        engine.stop()
        app.quit()

    def theme_dark() -> None:
        try:
            win.goto_page("settings")
            win.pages["settings"].theme_box.setCurrentIndex(1)     # 深色
            out["theme_switch"] = "clicked-dark"
        except Exception as exc:                       # noqa: BLE001
            out["theme_error"] = f"{type(exc).__name__}: {exc}"

    def theme_back() -> None:
        try:
            win.pages["settings"].theme_box.setCurrentIndex(0)     # 浅色
            win.goto_page("aggregate")
            out["theme_after"] = win.theme.name
        except Exception as exc:                       # noqa: BLE001
            out["theme_error2"] = f"{type(exc).__name__}: {exc}"

    def stop_click() -> None:
        """第二次点击：运行中应显示「停止聚合」，点下去必须真的停（用户痛点）。"""
        try:
            out["btn_before_stop"] = win.start_btn.text()
            out["btn_enabled_before_stop"] = win.start_btn.isEnabled()
            win.start_btn.click()
            out["stop_clicked"] = True
        except Exception as exc:                       # noqa: BLE001
            out["stop_error"] = f"{type(exc).__name__}: {exc}"

    QTimer.singleShot(3500, pick)
    QTimer.singleShot(7000, theme_dark)
    QTimer.singleShot(9500, theme_back)
    QTimer.singleShot(11000, stop_click)
    QTimer.singleShot(20000, finish)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())

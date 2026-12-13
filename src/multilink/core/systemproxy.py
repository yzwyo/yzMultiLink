"""系统代理（WinINET）快照 / 写入 / 还原。

MS-6 + T22：启动前先快照，退出或崩溃后必须还原。
崩溃场景靠 %APPDATA%\\MultiLink\\sysproxy_snapshot.json 兜底：
下次启动发现快照仍标记 active，且当前系统代理指向本程序端口时自动还原。
"""
from __future__ import annotations

import json
import threading
import time
from typing import Dict, Optional

try:
    import winreg
except ImportError:                                    # pragma: no cover
    winreg = None                                      # type: ignore

from .config import app_dir

KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
INTERNET_OPTION_REFRESH = 37
INTERNET_OPTION_SETTINGS_CHANGED = 39


def _notify() -> None:
    try:
        import ctypes
        wininet = ctypes.WinDLL("wininet")
        wininet.InternetSetOptionW(None, INTERNET_OPTION_SETTINGS_CHANGED, None, 0)
        wininet.InternetSetOptionW(None, INTERNET_OPTION_REFRESH, None, 0)
    except Exception:                                  # noqa: BLE001
        pass


def read_current() -> Dict[str, object]:
    if not winreg:
        return {}
    out: Dict[str, object] = {}
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, KEY_PATH, 0, winreg.KEY_READ) as k:
            for name in ("ProxyEnable", "ProxyServer", "ProxyOverride", "AutoConfigURL"):
                try:
                    out[name] = winreg.QueryValueEx(k, name)[0]
                except FileNotFoundError:
                    pass
    except OSError:
        pass
    return out


def _write(values: Dict[str, object]) -> None:
    if not winreg:
        return
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, KEY_PATH, 0, winreg.KEY_WRITE) as k:
        for name, val in values.items():
            if val is None:
                try:
                    winreg.DeleteValue(k, name)
                except FileNotFoundError:
                    pass
                continue
            kind = winreg.REG_DWORD if isinstance(val, int) else winreg.REG_SZ
            winreg.SetValueEx(k, name, 0, kind, val)
    _notify()


class SystemProxy:
    """系统代理控制器（单例式使用，线程安全）。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._snapshot: Optional[Dict[str, object]] = None
        self._applied = False
        self._path = app_dir() / "sysproxy_snapshot.json"

    # ---------- 快照 ----------
    def snapshot(self) -> Dict[str, object]:
        with self._lock:
            self._snapshot = read_current()
            try:
                self._path.write_text(json.dumps(
                    {"active": False, "at": time.time(), "values": self._snapshot},
                    ensure_ascii=False, indent=2), "utf-8")
            except OSError:
                pass
            return dict(self._snapshot)

    def _persist_active(self, active: bool) -> None:
        try:
            self._path.write_text(json.dumps(
                {"active": active, "at": time.time(), "values": self._snapshot or {}},
                ensure_ascii=False, indent=2), "utf-8")
        except OSError:
            pass

    # ---------- 应用 / 还原 ----------
    def conflict(self) -> str:
        """返回冲突描述；无冲突返回空串。"""
        cur = read_current()
        if int(cur.get("ProxyEnable", 0) or 0) == 1:
            server = str(cur.get("ProxyServer", "") or "")
            if server and "127.0.0.1" not in server and "localhost" not in server:
                return f"系统代理已被其它程序占用：{server}"
        if cur.get("AutoConfigURL"):
            return f"检测到 PAC 自动配置：{cur['AutoConfigURL']}"
        return ""

    def apply(self, port: int, override: str = "") -> None:
        with self._lock:
            if not self._snapshot:
                self.snapshot()
            server = f"127.0.0.1:{port}"
            values: Dict[str, object] = {"ProxyEnable": 1, "ProxyServer": server}
            values["ProxyOverride"] = override or "<local>;127.*;10.*;172.16.*;192.168.*"
            _write(values)
            self._applied = True
            self._persist_active(True)

    def restore(self) -> bool:
        with self._lock:
            snap = self._snapshot or {}
            if not snap:
                self._applied = False
                return False
            values: Dict[str, object] = {
                "ProxyEnable": int(snap.get("ProxyEnable", 0) or 0),
                "ProxyServer": snap.get("ProxyServer"),
                "ProxyOverride": snap.get("ProxyOverride"),
                "AutoConfigURL": snap.get("AutoConfigURL"),
            }
            try:
                _write(values)
            except OSError:
                return False
            self._applied = False
            self._persist_active(False)
            return True

    @property
    def applied(self) -> bool:
        return self._applied

    # ---------- 崩溃恢复 ----------
    def recover_if_needed(self, our_port: int) -> str:
        """进程启动时调用：上次异常退出且代理仍指向本程序端口时还原。"""
        try:
            if not self._path.exists():
                return ""
            data = json.loads(self._path.read_text("utf-8"))
        except Exception:                              # noqa: BLE001
            return ""
        if not data.get("active"):
            return ""
        cur = read_current()
        server = str(cur.get("ProxyServer", "") or "")
        if int(cur.get("ProxyEnable", 0) or 0) == 1 and f":{our_port}" in server \
                and "127.0.0.1" in server:
            self._snapshot = dict(data.get("values") or {})
            ok = self.restore()
            return ("已恢复上次异常退出留下的系统代理设置" if ok
                    else "检测到残留系统代理，但自动还原失败")
        self._persist_active(False)
        return ""

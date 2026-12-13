"""配置与持久化（LS-7 / UX-4 / AW-7 / RD-*）。

运行期数据统一放在**程序同级目录的 run/ 子目录**（RD-1）：
  单文件 exe  → <exe所在目录>/run/
  源码运行    → <项目根>/run/
  不可写时    → 回落到 %APPDATA%\\MultiLink（并记录原因）

配置以 JSON 落盘：run/config.json
链路选择按「适配器名 + 本机 IP」作为稳定标识；网卡数量或出口变化时
由引擎判定为「需要重新确认」，但不覆盖用户已有的角色/占比。
"""
from __future__ import annotations

import json
import os
import sys
import threading
from copy import deepcopy
from pathlib import Path
from typing import Any, Dict, List, Optional

APP_DIR_NAME = "MultiLink"
RUN_DIR_NAME = "run"

DEFAULT_CONFIG: Dict[str, Any] = {
    "version": 4,
    # 首次运行默认「系统代理」：不需要管理员、不改路由、崩溃不影响系统网络（UX-31）。
    # 之后一律跟随用户上次选择的模式（配置里存了 mode 就不会再回到默认值）。
    "mode": "system",
    "listen_host": "127.0.0.1",
    "port": 7890,
    "auto_weight": True,
    "allow_single": False,           # 单链路启动需用户显式确认
    "allow_shared_egress": False,    # 同源（共享出口）聚合，默认关闭（L10）
    "links": {},                     # identity -> {role, share, manual_share, metered}
    "ignored": [],
    "rules": {
        "direct_processes": [],
        "forced_egress": [],         # [{"process": "", "target": "", "link": ""}]
    },
    "settings": {
        "autostart": False,
        "tray": True,
        "minimize_to_tray": True,
        "start_minimized": False,
        "log_level": "INFO",
        "theme": "light",            # light | dark | system
        "close_confirm": True,
        "sample_interval_ms": 1000,
        "chart_seconds": 60,
        "tun_component": "",         # 用户自备 sing-box.exe 路径（空=用 run/tools）
    },
    "ui": {
        "demo": False,
        "last_page": "aggregate",
        # 尺寸留空由 __init__.DEFAULT_WINDOW 决定（v1.4.8 收紧为 1120×700），
        # 这里若写死数字会覆盖掉代码里的默认值，窗口又变回旧尺寸。
        "window": {"w": None, "h": None, "x": None, "y": None},
    },
    "stats": {
        "gain": None,
        "gain_at": None,
        "last_session": None,
    },
}


def _writable(path: Path) -> bool:
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / ".write_test"
        probe.write_text("ok", "utf-8")
        probe.unlink()
        return True
    except OSError:
        return False


def _base_dir() -> Path:
    """exe 所在目录；源码运行时为项目根（含 run_app.py 的目录）。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "run_app.py").exists():
            return parent
    return here.parent


_base_cache: Dict[str, Path] = {}


def app_dir() -> Path:
    """运行目录：<exe同级>/run；不可写则回落 APPDATA。"""
    key = str(_base_dir())
    if key in _base_cache:
        return _base_cache[key]
    preferred = _base_dir() / RUN_DIR_NAME
    if _writable(preferred):
        chosen = preferred
    else:
        fallback = Path(os.environ.get("APPDATA") or Path.home()) / APP_DIR_NAME
        fallback.mkdir(parents=True, exist_ok=True)
        chosen = fallback
    _base_cache[key] = chosen
    return chosen


_log_dir_cache: Dict[str, Path] = {}


def _log_file_writable(p: Path) -> bool:
    """日志是否真能落盘：除了能建临时文件，**还要能追加已存在的 multilink.log**。

    OPT-23：装到 C:////Program Files 后，run/logs 目录本身是可写的（所以 app_dir 的目录探测
    通过、不会回退），但由管理员创建的那个 multilink.log 属主是管理员，
    普通权限打开追加会 PermissionError —— 只探目录会漏掉这种情况。
    实测：普通权限运行整段会话零日志（排障只能靠外部指标反推）。
    """
    target = p / "multilink.log"
    if not target.exists():
        return True
    try:
        with target.open("ab"):
            pass
    except OSError:
        return False
    return True


def log_dir() -> Path:
    """日志目录：优先 <exe同级>/run/logs（便携）；不可写则回退 %LOCALAPPDATA%\\MultiLink\\logs。"""
    key = str(app_dir())
    if key in _log_dir_cache:
        return _log_dir_cache[key]
    preferred = app_dir() / "logs"
    if _writable(preferred) and _log_file_writable(preferred):
        chosen = preferred
    else:
        fallback = (Path(os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
                         or Path.home()) / APP_DIR_NAME / "logs")
        fallback.mkdir(parents=True, exist_ok=True)
        chosen = fallback
    _log_dir_cache[key] = chosen
    return chosen


def log_dir_fallback() -> bool:
    """日志是否被回退到了程序目录之外（用于启动时提示一次）。"""
    return log_dir() != app_dir() / "logs"


def tools_dir() -> Path:
    p = app_dir() / "tools"
    p.mkdir(parents=True, exist_ok=True)
    return p


def config_path() -> Path:
    return app_dir() / "config.json"


def _migrate_dir() -> None:
    """把旧版放在 %APPDATA%\\MultiLink 的配置搬到 run/（一次性，不删原文件）。"""
    try:
        legacy = Path(os.environ.get("APPDATA") or "") / APP_DIR_NAME
        cur = app_dir()
        if not legacy.exists() or legacy.resolve() == cur.resolve():
            return
        src = legacy / "config.json"
        dst = cur / "config.json"
        if src.exists() and not dst.exists():
            dst.write_text(src.read_text("utf-8"), "utf-8")
    except Exception:                                  # noqa: BLE001
        pass


def _deep_merge(base: Dict[str, Any], patch: Dict[str, Any]) -> Dict[str, Any]:
    out = deepcopy(base)
    for k, v in (patch or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


class Config:
    """线程安全的配置对象。"""

    def __init__(self, path: Optional[Path] = None) -> None:
        if path is None:
            _migrate_dir()
        self.path = Path(path) if path else config_path()
        self._lock = threading.RLock()
        self._dirty = False
        self.data: Dict[str, Any] = deepcopy(DEFAULT_CONFIG)
        self.load()

    # ---------- 读写 ----------
    def load(self) -> None:
        with self._lock:
            if self.path.exists():
                try:
                    raw = json.loads(self.path.read_text("utf-8"))
                    self.data = _deep_merge(DEFAULT_CONFIG, raw)
                except Exception:
                    try:
                        self.path.rename(self.path.with_suffix(".bad.json"))
                    except OSError:
                        pass
                    self.data = deepcopy(DEFAULT_CONFIG)
            else:
                self.data = deepcopy(DEFAULT_CONFIG)
            self._upgrade()

    def _upgrade(self) -> None:
        """v3（权重 1~5）→ v4（占比 %）迁移。"""
        if int(self.data.get("version", 0) or 0) < 4:
            links = self.data.get("links") or {}
            aggs = [k for k, v in links.items()
                    if isinstance(v, dict) and v.get("role") == "aggregate"] or list(links)
            for key, pref in links.items():
                if not isinstance(pref, dict) or "share" in pref:
                    continue
                share = int(round(100 / max(1, len(aggs))))
                pref["share"] = share
                pref["manual_share"] = share
            self.data["version"] = 4
            self._dirty = True

    def save(self, force: bool = False) -> None:
        with self._lock:
            if not (self._dirty or force):
                return
            tmp = self.path.with_suffix(".tmp")
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), "utf-8")
                os.replace(tmp, self.path)
                self._dirty = False
            except Exception:
                self._dirty = True

    def touch(self) -> None:
        with self._lock:
            self._dirty = True

    # ---------- 便捷访问 ----------
    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            cur: Any = self.data
            for part in key.split("."):
                if not isinstance(cur, dict) or part not in cur:
                    return default
                cur = cur[part]
            return cur

    def set(self, key: str, value: Any) -> None:
        with self._lock:
            cur = self.data
            parts = key.split(".")
            for part in parts[:-1]:
                cur = cur.setdefault(part, {})
            cur[parts[-1]] = value
            self._dirty = True

    # ---------- 链路选择 ----------
    def link_pref(self, identity: str) -> Dict[str, Any]:
        with self._lock:
            item = self.data["links"].get(identity)
            if not isinstance(item, dict):
                item = {"role": "unused", "share": 50, "manual_share": 50, "metered": False}
                self.data["links"][identity] = item
                self._dirty = True
            for k, v in (("role", "unused"), ("share", 50), ("manual_share", 50),
                         ("metered", False)):
                item.setdefault(k, v)
            return dict(item)

    def set_link_pref(self, identity: str, **kw: Any) -> Dict[str, Any]:
        with self._lock:
            item = self.data["links"].setdefault(
                identity, {"role": "unused", "share": 50, "manual_share": 50, "metered": False})
            for k, v in kw.items():
                item[k] = v
            self._dirty = True
            return dict(item)

    def all_link_prefs(self) -> Dict[str, Dict[str, Any]]:
        with self._lock:
            return deepcopy(self.data["links"])

    def prune_links(self, alive_identities: List[str]) -> List[str]:
        with self._lock:
            return [i for i in self.data["links"] if i not in set(alive_identities)]

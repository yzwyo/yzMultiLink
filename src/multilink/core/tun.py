"""网卡模式（TUN）：基于随包/自备的 sing-box 作为 TUN 数据面（MS-5 / MS-4）。

设计取舍（写进文档，避免"TUN 只吞不出"重演）：
1. **不自己写 TCP/IP 栈**：TUN 里把 TCP 流量交给 sing-box 的 socks 出站，
   再由本程序的多链路代理分流——这样"聚合"逻辑只有一份。
2. **UDP 走直连**：本程序是 TCP 代理，不做 UDP ASSOCIATE；
   `network: udp` 规则把 UDP 交给物理网卡直连，保证游戏/语音不被黑洞，
   但**不叠加**（界面与文档都如实标注）。
3. **自身进程直连**：把本程序 exe / python / sing-box 加入 `process_name` 直连规则，
   防止代理自己的出站流量再次被 TUN 抓走形成回环。
4. **优雅退出**：用 CTRL_BREAK 让 sing-box 自己清理路由与网卡；
   超时才强杀，并给出可执行的人工清理命令。
5. **能力不伪装**：缺组件 / 非管理员 / 有第三方 TUN 冲突时直接阻断，
   `component_state()` 给出可操作的原因。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from . import net
from .config import app_dir, tools_dir

SINGBOX = "sing-box.exe"
TUN_NAME = "MultiLink"
TUN_ADDRESS = "172.31.250.1/30"
MIRRORS = [
    "https://ghfast.top/{url}",
    "https://gh-proxy.com/{url}",
    "https://ghproxy.net/{url}",
    "{url}",
]
RELEASE_API = "https://api.github.com/repos/SagerNet/sing-box/releases/latest"

# 只排除"本程序自己"与 sing-box。**不要按进程名排除 python.exe**：
# 用户自己的脚本（如模型下载器）也是 python，一并排除会让它们永远不走聚合
# （v1.6.0 实测：drive_install_q3.py 下载只有 0.5~2 MB/s，因为命中了这条直连规则）。
SELF_NAMES = ["yzMultiLink.exe", "多链路聚合客户端.exe", "MultiLink.exe",
              "sing-box.exe"]


def embedded_component() -> Optional[Path]:
    """打包进 exe 的 sing-box（PyInstaller --add-binary 到 multilink/tools）。

    单文件模式会解包到临时目录；首次找到时复制一份到 run/tools，
    这样后续启动不再依赖临时目录，用户也能直接看到组件位置。
    """
    try:
        from .. import resource_path
    except Exception:                                  # noqa: BLE001
        return None
    for name in ("tools/sing-box.exe", "sing-box.exe"):
        try:
            src = resource_path(name)
        except Exception:                              # noqa: BLE001
            continue
        if not src.exists() or src.stat().st_size < 1_000_000:
            continue
        dst = tools_dir() / SINGBOX
        if dst.exists() and dst.stat().st_size == src.stat().st_size:
            return dst
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            return dst
        except OSError:
            return src          # 复制失败也能直接用临时路径
    return None


def component_path(cfg=None) -> Optional[Path]:
    """返回可用的 sing-box.exe 路径（run/tools → exe 同级 → 内嵌 → PATH）。"""
    candidates: List[Path] = []
    if cfg is not None:
        custom = str(cfg.get("settings.tun_component", "") or "")
        if custom:
            p = Path(custom)
            candidates.append(p if p.is_file() else p / SINGBOX)
    candidates.append(tools_dir() / SINGBOX)
    candidates.append(app_dir() / SINGBOX)
    if getattr(sys, "frozen", False):
        candidates.append(Path(sys.executable).parent / "tools" / SINGBOX)
    embedded = embedded_component()
    if embedded:
        candidates.append(embedded)
    which = shutil.which(SINGBOX)
    if which:
        candidates.append(Path(which))
    for p in candidates:
        try:
            if p and p.is_file() and p.stat().st_size > 1_000_000:
                return p
        except OSError:
            continue
    return None


def _tun_adapters() -> List[net.Adapter]:
    out = []
    for a in net.list_adapters():
        hay = f"{a.name}{a.desc}".lower()
        if "multilink" in hay or a.iftype == 131 or any(
                k in hay for k in ("wintun", "wireguard", "tailscale", "clash",
                                   "sing-box", "tun")):
            if "sectap" in hay:
                continue
            out.append(a)
    return out


def component_state(cfg=None) -> Dict:
    """网卡模式能力：组件 / 权限 / 冲突。"""
    exe = component_path(cfg)
    reasons: List[str] = []
    if not exe:
        reasons.append("缺少 TUN 组件 sing-box（可在网卡模式面板一键下载）")
    if not net.is_admin():
        # 现在选网卡模式会自动请求提权（UX-31），所以不再让用户手动找按钮；
        # 仍保留设置页的手动按钮作为兜底（UAC 被策略拦截时用）。
        reasons.append("需要管理员权限（选择后会自动请求提权）")
    conflicts = [a for a in _tun_adapters()
                 if TUN_NAME.lower() not in f"{a.name}{a.desc}".lower()]
    if conflicts:
        names = "、".join(f"{a.name}({a.desc[:24]})" for a in conflicts[:3])
        reasons.append(f"检测到第三方 TUN/VPN 网卡冲突：{names}")
    return {
        "component": str(exe) if exe else "",
        "component_ok": bool(exe),
        "admin": net.is_admin(),
        "conflicts": [a.name for a in conflicts],
        "reasons": reasons,
        "downloadable": not bool(exe),
        "udp_aggregated": False,
        "note": "TCP 走聚合；UDP 默认直连（可在聚合页开启 UDP 走代理链路）",
    }


# ---------------------------------------------------------------- 组件下载
def _http_get(url: str, out: Path, progress: Optional[Callable[[int, int], None]] = None,
              timeout: float = 60.0) -> bool:
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "MultiLink/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp, open(out, "wb") as fh:
        total = int(resp.headers.get("Content-Length") or 0)
        got = 0
        while True:
            chunk = resp.read(256 * 1024)
            if not chunk:
                break
            fh.write(chunk)
            got += len(chunk)
            if progress:
                progress(got, total)
            if total and got >= total:
                break
    return out.exists() and out.stat().st_size > 1_000_000


def download_component(progress: Optional[Callable[[int, int], None]] = None,
                       timeout: float = 900.0) -> Tuple[bool, str]:
    """下载并解压 sing-box（默认走 ghfast 镜像），返回 (成功, 说明)。"""
    import urllib.request
    tmp = tools_dir() / "_download"
    tmp.mkdir(parents=True, exist_ok=True)
    try:
        with urllib.request.urlopen(RELEASE_API, timeout=30) as resp:
            meta = json.loads(resp.read().decode("utf-8"))
        url = ""
        for asset in meta.get("assets", []):
            name = asset.get("name", "")
            if "windows-amd64" in name and name.endswith(".zip"):
                url = asset["browser_download_url"]
                break
        if not url:
            return False, "未找到 Windows amd64 版本"
        zip_path = tmp / "sing-box.zip"
        last_err = ""
        for tpl in MIRRORS:
            target = tpl.format(url=url)
            try:
                if _http_get(target, zip_path, progress, timeout=timeout):
                    break
                last_err = f"镜像返回空文件：{target}"
            except Exception as exc:                    # noqa: BLE001
                last_err = f"{type(exc).__name__}: {exc}"
                continue
        else:
            return False, f"所有下载源均失败（{last_err}）"
        with zipfile.ZipFile(zip_path) as zf:
            member = next((m for m in zf.namelist()
                           if m.lower().endswith("sing-box.exe")), "")
            if not member:
                return False, "压缩包里没有 sing-box.exe"
            with zf.open(member) as src, open(tools_dir() / SINGBOX, "wb") as dst:
                shutil.copyfileobj(src, dst)
        exe = tools_dir() / SINGBOX
        try:
            cp = subprocess.run([str(exe), "version"], capture_output=True, timeout=15,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            ver = (cp.stdout or b"").decode("utf-8", "ignore").splitlines()
            return True, (ver[0] if ver else f"已安装 {exe.name}")
        except Exception as exc:                        # noqa: BLE001
            return False, f"组件无法执行：{type(exc).__name__}: {exc}"
    except Exception as exc:                            # noqa: BLE001
        return False, f"下载失败：{type(exc).__name__}: {exc}"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- 服务
class TunService:
    def __init__(self, cfg, port: int, log: Optional[Callable[[str], None]] = None) -> None:
        self.cfg = cfg
        self.port = int(port)
        self._log = log or (lambda m: None)
        self.proc: Optional[subprocess.Popen] = None
        self.running = False
        self.last_error = ""
        self.clash_port = 19090          # 仅本机；start() 会挑可用端口
        self._dir = app_dir() / "tun"

    # ---------- 配置 ----------
    def _self_paths(self) -> List[str]:
        """需要直连的进程完整路径：本程序自身 + sing-box（避免 TUN 回环）。

        用进程路径而不是进程名：开发期本程序就是 python.exe，按名字排除会连带
        排除用户自己的 python 脚本（下载器），让它们永远不走聚合。
        """
        out: List[str] = []
        exe = getattr(sys, "executable", "")
        if exe:
            out.append(exe)
        comp = component_path(self.cfg)
        if comp is not None:
            out.append(str(comp))
        return out

    def _write_config(self) -> Path:
        self._dir.mkdir(parents=True, exist_ok=True)
        # 打包版：进程名就是本程序 exe，按名字排除没问题；
        # 开发期 sys.executable 是 python.exe，按名字排除会误伤所有 python 进程
        # （用户的下载脚本就不走聚合了），所以开发期只靠下面的 process_path 精确排除自身。
        exe_name = Path(sys.executable).name if getattr(sys, "frozen", False) else ""
        # 规则顺序有意义（自上而下匹配）：
        # 1) 本程序/sing-box 自身 → 直连，防回环（否则出站被 TUN 再抓回来）
        # 2) 内网地址 → 直连
        # 3) **QUIC（UDP 443）→ reject**：浏览器/Steam 会大量用 HTTP/3，UDP 无法经
        #    本程序的 TCP 代理聚合，不阻断就永远只有部分流量走聚合。reject 后
        #    应用会回落到 TCP，从而进入 agg 出站（用户实测"浏览器下载没聚合"的主因）
        # 4) 其余 UDP → 直连（游戏联机/语音：能用但不叠加，明确不抢）
        rules = [
            {"action": "sniff"},          # 嗅探域名（TLS SNI / HTTP Host），用于进程归属匹配
            # 进程名兜底 + 进程路径精确排除自身（开发期 sys.executable 是 python.exe 全路径，
            # 只排除这一个进程，不影响用户其它 python 程序）
            {"action": "route",
             "process_name": [n for n in (SELF_NAMES + [exe_name]) if n], "outbound": "direct"},
            {"action": "route", "process_path": self._self_paths(), "outbound": "direct"},
            {"action": "route", "ip_is_private": True, "outbound": "direct"},
        ]
        if bool(self.cfg.get("tun.block_quic", True)):
            rules.append({"action": "reject", "network": "udp", "port": 443})
        # UDP 出站：默认直连；开启「UDP 走聚合链路」后交给 agg（socks5 UDP ASSOCIATE），
        # 由本程序按目标固定一条链路转发。单条 UDP 流无法拆分，所以不叫"叠加"。
        if bool(self.cfg.get("tun.udp_via_proxy", False)):
            rules.append({"action": "route", "network": "udp", "outbound": "agg"})
        else:
            rules.append({"action": "route", "network": "udp", "outbound": "direct"})
        cfg = {
            "log": {"level": "warn", "timestamp": True,
                    "output": str(self._dir / "sing-box.log")},
            "inbounds": [{
                "type": "tun", "tag": "tun-in", "interface_name": TUN_NAME,
                "address": [TUN_ADDRESS], "mtu": 1500,
                "auto_route": True, "strict_route": True, "stack": "mixed",
            }],
            "outbounds": [
                {"type": "socks", "tag": "agg", "server": "127.0.0.1",
                 "server_port": self.port, "version": "5"},
                {"type": "direct", "tag": "direct"},
            ],
            "route": {"rules": rules, "final": "agg", "auto_detect_interface": True,
                      "find_process": True},
            # Clash API：本程序从这里读「连接 → 真实进程」。
            # 否则 TUN 模式下所有连接都由 sing-box 发起，连接表只能显示 sing-box.exe。
            "experimental": {"clash_api": {
                "external_controller": f"127.0.0.1:{self.clash_port}"}},
        }
        path = self._dir / "config.json"
        path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), "utf-8")
        return path

    # ---------- 启停 ----------
    def start(self) -> Tuple[bool, str]:
        if self.running:
            return True, ""
        state = component_state(self.cfg)
        if state["reasons"]:
            return False, "；".join(state["reasons"])
        exe = Path(state["component"])
        for candidate in range(19090, 19100):
            if not net.port_in_use("127.0.0.1", candidate):
                self.clash_port = candidate
                break
        conf = self._write_config()
        try:
            self.proc = subprocess.Popen(
                [str(exe), "run", "-c", str(conf)],
                cwd=str(self._dir), stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                creationflags=(getattr(subprocess, "CREATE_NO_WINDOW", 0)
                               | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)))
        except Exception as exc:                        # noqa: BLE001
            self.last_error = f"无法启动 sing-box：{type(exc).__name__}: {exc}"
            return False, self.last_error
        deadline = time.time() + 8.0
        while time.time() < deadline:
            if self.proc.poll() is not None:
                self.last_error = self._log_tail() or "sing-box 启动后立即退出"
                return False, self.last_error
            if any(TUN_NAME.lower() in a.name.lower() for a in net.list_adapters()):
                self.running = True
                self._log(f"TUN 网卡 {TUN_NAME} 已创建，sing-box pid={self.proc.pid}")
                return True, ""
            time.sleep(0.3)
        self.stop()
        self.last_error = ("TUN 网卡 8 秒内未创建（可能被安全软件拦截），已回滚。"
                           + (("日志：" + self._log_tail(6)) if self._log_tail() else ""))
        return False, self.last_error

    def _log_tail(self, lines: int = 4) -> str:
        p = self._dir / "sing-box.log"
        try:
            text = p.read_text("utf-8", "ignore").strip().splitlines()
            return " | ".join(text[-lines:])
        except OSError:
            return ""

    def stop(self) -> None:
        proc, self.proc = self.proc, None
        self.running = False
        if not proc:
            return
        try:
            if proc.poll() is None:
                proc.send_signal(signal.CTRL_BREAK_EVENT)
                for _ in range(40):
                    if proc.poll() is not None:
                        break
                    time.sleep(0.1)
        except Exception:                               # noqa: BLE001
            pass
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=4)
            except Exception:                           # noqa: BLE001
                pass
        self._log("TUN 已停止（sing-box 退出，路由由它自行清理）")

    # ---------- 进程映射（TUN 模式的连接归属） ----------
    def process_map(self) -> Dict[Tuple[str, int], str]:
        """从 sing-box Clash API 取「目标 → 真实进程名」。

        返回 {(目标IP, 端口): 进程, (目标域名, 端口): 进程}；失败返回 {}，
        调用方回落到 sing-box.exe。
        """
        if not self.running:
            return {}
        import json as _json
        import urllib.request
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{self.clash_port}/connections",
                headers={"User-Agent": "yzMultiLink/1.0"})
            with urllib.request.urlopen(req, timeout=1.5) as resp:
                data = _json.loads(resp.read().decode("utf-8", "ignore"))
        except Exception:                              # noqa: BLE001
            return {}
        out: Dict[Tuple[str, int], str] = {}
        for conn in data.get("connections") or []:
            meta = conn.get("metadata") or {}
            proc = meta.get("process") or ""
            if not proc and meta.get("processPath"):
                proc = str(meta["processPath"]).replace(chr(92), "/").rsplit("/", 1)[-1]
            if not proc:
                continue
            dst_ip = meta.get("destinationIP") or ""
            dst_port = int(meta.get("destinationPort") or 0)
            host = meta.get("host") or ""
            if dst_ip and dst_port:
                out[(dst_ip, dst_port)] = proc
            if host and dst_port:
                out[(host, dst_port)] = proc
        return out

    # ---------- 状态 ----------
    def alive(self) -> bool:
        """运行期健康检查：sing-box 进程在跑且 MultiLink 网卡仍存在。

        用于采样线程每 30 秒一次的自检。枚举网卡较慢，不要放进每秒刷新路径。
        """
        if not self.running:
            return False
        if not self.proc or self.proc.poll() is not None:
            return False
        try:
            return any(TUN_NAME.lower() in a.name.lower() for a in net.list_adapters())
        except Exception:                              # noqa: BLE001
            return False

    def snapshot(self) -> Dict:
        return {
            "running": self.running,
            "pid": self.proc.pid if self.proc and self.proc.poll() is None else 0,
            "adapter": TUN_NAME if self.running else "",
            "error": self.last_error,
        }

    def emergency_cleanup(self) -> str:
        """清理残留：结束 sing-box、删掉 MultiLink 网卡（用于异常退出后）。"""
        done = []
        try:
            subprocess.run(["taskkill", "/F", "/IM", SINGBOX], capture_output=True,
                           timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            done.append("已结束 sing-box 进程")
        except Exception:                               # noqa: BLE001
            pass
        for a in net.list_adapters():
            if TUN_NAME.lower() in a.name.lower():
                try:
                    subprocess.run(["netsh", "interface", "set", "interface",
                                    f"name={a.name}", "admin=disable"],
                                   capture_output=True, timeout=10,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                    done.append(f"已禁用 {a.name}")
                except Exception:                       # noqa: BLE001
                    pass
        return "；".join(done) or "没有发现残留"

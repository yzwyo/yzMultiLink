"""连通性自检（L3 / E-5 / T30）。

自检在**独立子进程**中执行，避免「自己证明自己通」。
子进程入口由 app.py 的 `--selfcheck-json` 参数提供，通过 stdout 返回 JSON。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

# 三个异构目标：两家公共 DNS 的 TCP 443 + 一家 CDN/门户的 80，避免单点同源
# 体检/自检目标：必须是"全国各地都基本可达"的大厂入口。
# v1.4.6 移除 119.29.29.29:443（DNSPod DoH 端口在很多宽带上被限制，
# 用户实测长期 Timeout → 每次都误判"部分失败"）。
TARGETS: List[Tuple[str, int, str]] = [
    ("223.5.5.5", 443, "阿里DNS·443"),
    ("www.qq.com", 443, "腾讯门户·443"),
    ("www.baidu.com", 80, "百度门户·80"),
]

SELFCHECK_TIMEOUT = 8.0


@dataclass
class TargetResult:
    target: str
    ok: bool
    ms: int
    detail: str = ""

    def to_dict(self) -> Dict:
        return {"target": self.target, "ok": self.ok, "ms": self.ms, "detail": self.detail}


@dataclass
class LinkCheck:
    link: str
    local_ip: str
    ok: bool
    egress: str = ""
    ms: int = 0
    targets: List[TargetResult] = field(default_factory=list)
    error: str = ""

    def to_dict(self) -> Dict:
        return {"link": self.link, "local_ip": self.local_ip, "ok": self.ok,
                "egress": self.egress, "ms": self.ms,
                "targets": [t.to_dict() for t in self.targets], "error": self.error}


def check_link(name: str, local_ip: str, per_target_timeout: float = 3.0,
               ifindex: int = 0) -> LinkCheck:
    """在子进程内执行：逐目标 TCP 握手 + 出口 IP 探测。

    ifindex 用于**固定出接口**：同网段双 WAN 时只 bind 源 IP 会走错网卡。
    """
    from .net import probe_egress, tcp_probe
    results: List[TargetResult] = []
    ok_any = False
    ok_ms: List[int] = []
    for host, port, label in TARGETS:
        ok, ms, err = tcp_probe(local_ip, host, port, timeout=per_target_timeout,
                                ifindex=ifindex)
        results.append(TargetResult(f"{host}:{port}", ok, ms, err))
        if ok:
            ok_ms.append(ms)          # 只统计成功目标的握手时延，超时不算进"延迟"
        ok_any = ok_any or ok
    egress, egress_ms, egress_err = probe_egress(local_ip, timeout=per_target_timeout,
                                                 ifindex=ifindex)
    err_txt = ""
    if not ok_any:
        failed = [r for r in results if not r.ok]
        err_txt = "；".join(f"{r.target} {r.detail.split(':')[0]}" for r in failed[:3])
    avg_ms = int(sum(ok_ms) / len(ok_ms)) if ok_ms else 0
    return LinkCheck(link=name, local_ip=local_ip, ok=ok_any, egress=egress,
                     ms=avg_ms, targets=results, error=err_txt or egress_err)


def run_payload(payload: Dict) -> int:
    """子进程入口：读 payload，逐链路自检，输出 JSON 到 stdout。"""
    links = payload.get("links") or []
    out = {"ok": False, "checks": [], "started": time.time()}
    threads: List[threading.Thread] = []
    results: Dict[str, LinkCheck] = {}

    def worker(name: str, ip: str, ifindex: int) -> None:
        try:
            results[name] = check_link(name, ip, ifindex=ifindex)
        except Exception as exc:                       # noqa: BLE001
            results[name] = LinkCheck(link=name, local_ip=ip, ok=False,
                                      error=f"{type(exc).__name__}: {exc}")

    for item in links:
        t = threading.Thread(target=worker, args=(item.get("name", "?"),
                                                 item.get("ip", ""),
                                                 int(item.get("ifindex", 0) or 0)),
                             daemon=True)
        t.start()
        threads.append(t)
    deadline = time.time() + SELFCHECK_TIMEOUT
    for t in threads:
        t.join(max(0.1, deadline - time.time()))
    out["checks"] = [results[i.get("name", "?")].to_dict() if i.get("name") in results
                     else LinkCheck(link=i.get("name", "?"), local_ip=i.get("ip", ""),
                                    ok=False, error="自检超时").to_dict()
                     for i in links]
    out["ok"] = all(c["ok"] for c in out["checks"]) and bool(out["checks"])
    out["elapsed_ms"] = int((time.time() - out["started"]) * 1000)
    sys.stdout.write(json.dumps(out, ensure_ascii=False))
    sys.stdout.flush()
    return 0 if out["ok"] else 1


def _selfcheck_cmd() -> List[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "--selfcheck-json"]
    root = os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.dirname(os.path.abspath(__file__)))))
    entry = os.path.join(root, "run_app.py")
    if os.path.exists(entry):
        return [sys.executable, entry, "--selfcheck-json"]
    src = os.path.join(root, "src")
    env_hint = f"-c import sys; sys.path.insert(0, {src!r}); "
    return [sys.executable, "-c",
            f"import sys; sys.path.insert(0, {src!r}); "
            "from multilink.core.selfcheck import run_payload; "
            "import json; run_payload(json.loads(sys.stdin.read()))"]


def run_selfcheck(links: List[Dict[str, str]], timeout: float = SELFCHECK_TIMEOUT + 4) -> Dict:
    """主进程侧：拉起独立子进程执行自检，超时即判失败（不静默）。"""
    payload = json.dumps({"links": links}, ensure_ascii=False)
    cmd = _selfcheck_cmd()
    t0 = time.time()
    try:
        cp = subprocess.run(cmd, input=payload.encode("utf-8"),
                            capture_output=True, timeout=timeout,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        raw = (cp.stdout or b"").decode("utf-8", "ignore").strip()
        data = json.loads(raw) if raw else {}
        if not data.get("checks"):
            err = (cp.stderr or b"").decode("utf-8", "ignore")[-400:]
            return {"ok": False, "elapsed_ms": int((time.time() - t0) * 1000),
                    "checks": [], "error": f"自检子进程无有效输出 {err}".strip()}
        data["elapsed_ms"] = int((time.time() - t0) * 1000)
        return data
    except subprocess.TimeoutExpired:
        return {"ok": False, "elapsed_ms": int((time.time() - t0) * 1000),
                "checks": [], "error": f"自检超时（>{timeout:.0f}s）"}
    except Exception as exc:                           # noqa: BLE001
        return {"ok": False, "elapsed_ms": int((time.time() - t0) * 1000),
                "checks": [], "error": f"{type(exc).__name__}: {exc}"}

"""盯 IP 变化：验证 ADDRSTALE（地址失效不误熔断、能自动恢复）。

日志写不进 Program Files（OPT-23），所以纯靠外部指标：
  1) 三条网卡 IP / ifindex 是否变化（变化点即事件时刻）
  2) 每条网卡 dwInOctets 增量（该链路是否还在承载）
  3) 代理进程上游连接源地址分布（现在实际用哪几个出口）

同时开 2 条低强度持续流量，保证"链路恢复后能立刻看出字节增长"。

    python 测试/watch_ip_change.py --minutes 6
"""
from __future__ import annotations

import argparse
import ctypes
import os
import subprocess
import sys
import threading
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from multilink.core import net                                  # noqa: E402

PROXY = "http://127.0.0.1:7890"
URL = ("https://mirrors.tuna.tsinghua.edu.cn/ubuntu-releases/22.04/"
       "ubuntu-22.04.5-desktop-amd64.iso")

_stop = threading.Event()


def traffic_worker() -> None:
    """持续低强度流量：让"链路恢复"能从字节增量上直接看出来。"""
    while not _stop.is_set():
        try:
            subprocess.run(["curl", "-s", "-o", os.devnull, "--max-time", "5",
                            "-r", "0-3000000", "-x", PROXY, URL],
                           capture_output=True, timeout=8)
        except Exception:                                      # noqa: BLE001
            time.sleep(0.5)


def iface_snapshot() -> dict:
    """name -> (ifindex, ip, in_octets)，只取真实上行网卡。"""
    out = {}
    for a in net.list_adapters(False):
        if not a.speed_mbps or "Loopback" in a.name or a.is_virtual:
            continue
        if a.name == "MultiLink":
            continue
        row = net.MIB_IFROW()
        row.dwIndex = a.ifindex
        oct_in = -1
        if net.iphlpapi.GetIfEntry(ctypes.byref(row)) == net.NO_ERROR:
            oct_in = int(row.dwInOctets)
        out[a.name] = (a.ifindex, a.ip or "", oct_in, bool(a.up))
    return out


def proxy_sources() -> Counter:
    """代理进程当前上游连接的源地址分布（= 实际在用哪些出口）。"""
    n = subprocess.run(["netstat", "-ano"], capture_output=True, text=True,
                       errors="ignore").stdout
    t = subprocess.run(["tasklist", "/FI", "IMAGENAME eq yzMultiLink.exe", "/NH"],
                       capture_output=True, text=True, errors="ignore").stdout
    pids = {l.split()[1] for l in t.splitlines()
            if len(l.split()) > 1 and l.split()[0].lower().startswith("yzmultilink")}
    c = Counter()
    for line in n.splitlines():
        if "ESTABLISHED" not in line:
            continue
        p = line.split()
        if len(p) < 5 or p[-1] not in pids:
            continue
        host = p[1].rsplit(":", 1)[0]
        if not host.startswith("127."):
            c[host] += 1
    return c


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=6.0)
    ap.add_argument("--interval", type=float, default=1.0)
    ap.add_argument("--no-traffic", action="store_true",
                    help="只采样、不产生任何测试流量（用户实测时用）")
    args = ap.parse_args()

    if not args.no_traffic:
        th = threading.Thread(target=traffic_worker, daemon=True)
        th.start()
    else:
        print("（纯采样模式：不产生任何流量）", flush=True)

    t0 = time.time()
    end = t0 + args.minutes * 60
    prev = iface_snapshot()
    prev_t = t0
    print(f"开始盯（{args.minutes:.0f} 分钟，每 {args.interval:.0f}s 采样）", flush=True)
    print("基线:")
    for name, (idx, ip, oct_in, up) in sorted(prev.items()):
        print(f"  {name:12s} if={idx:3d} up={up} ip={ip or '-':16s}")
    print("-" * 78, flush=True)

    events = []
    while time.time() < end:
        time.sleep(args.interval)
        now = time.time()
        cur = iface_snapshot()

        # 1) IP / ifindex / 上下线 变化
        for name, (idx, ip, oct_in, up) in cur.items():
            old = prev.get(name)
            if old is None:
                events.append((time.strftime("%H:%M:%S"), f"{name} 出现 if={idx} ip={ip}"))
                print(f"[{time.strftime('%H:%M:%S')}] ★ {name} 出现  if={idx} ip={ip}", flush=True)
                continue
            o_idx, o_ip, _, o_up = old
            if ip != o_ip or idx != o_idx or up != o_up:
                events.append((time.strftime("%H:%M:%S"),
                               f"{name} 变化 ip {o_ip}->{ip} if {o_idx}->{idx} up {o_up}->{up}"))
                print(f"[{time.strftime('%H:%M:%S')}] ★ {name} 变化  "
                      f"ip {o_ip}→{ip}  if {o_idx}→{idx}  up {o_up}→{up}", flush=True)
        for name in set(prev) - set(cur):
            events.append((time.strftime("%H:%M:%S"), f"{name} 消失"))
            print(f"[{time.strftime('%H:%M:%S')}] ★ {name} 消失", flush=True)

        # 2) 每 5 秒打一次字节增量与源地址
        if now - prev_t >= 4.9:
            dt = now - prev_t
            parts = []
            for name in sorted(cur):
                idx, ip, oct_in, up = cur[name]
                base = prev.get(name)
                if base is None or base[2] < 0 or oct_in < 0:
                    parts.append(f"{name}=?")
                    continue
                # dwInOctets 是 32 位，超 4 GB 会回绕（Steam 下载很容易过）
                d = (oct_in - base[2]) & 0xFFFFFFFF
                rate = d / dt / 1e6
                parts.append(f"{name}={rate:5.2f}MB/s")
            src = proxy_sources()
            src_s = " ".join(f"{k}:{v}" for k, v in src.most_common(3)) or "-"
            print(f"[{time.strftime('%H:%M:%S')}] {', '.join(parts)}  | 出口 {src_s}", flush=True)
            prev_t = now
        prev = cur

    _stop.set()
    print("-" * 78)
    print(f"共 {len(events)} 个网卡变化事件")
    for ts, desc in events:
        print(f"  {ts}  {desc}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

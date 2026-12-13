"""系统代理模式真实吞吐测试（只测不改）：逐网卡字节 + 单链路基线 + 聚合吞吐。

用法：
    python 测试/measure_sysproxy.py base        # 单链路基线（curl --interface 逐个网卡）
    python 测试/measure_sysproxy.py agg  [秒]   # 走 127.0.0.1:7890 的多连接聚合吞吐（默认 12 秒）
    python 测试/measure_sysproxy.py snap        # 只打印各网卡累计字节
"""
from __future__ import annotations

import ctypes
import json
import random
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

PROXY = "http://127.0.0.1:7890"
ISO = "ubuntu-releases/22.04/ubuntu-22.04.5-desktop-amd64.iso"
HOSTS = [   # 仅保留本轮实测返回 206 的源（其余 403/000，会污染吞吐）
    "mirrors.tuna.tsinghua.edu.cn",
    "mirrors.bfsu.edu.cn",
    "mirrors.sjtug.sjtu.edu.cn",
    "mirrors.nju.edu.cn",
]
LINKS = {"以太网": (11, "192.168.2.13"), "WLAN": (7, "192.168.0.12"), "以太网 3": (46, "10.198.164.11")}


# ---------------- 网卡计数器（GetIfEntry，与应用内一致） ----------------
class MIB_IFROW(ctypes.Structure):
    _fields_ = [
        ("wszName", ctypes.c_wchar * 256),
        ("dwIndex", ctypes.c_uint32),
        ("dwType", ctypes.c_uint32),
        ("dwMtu", ctypes.c_uint32),
        ("dwSpeed", ctypes.c_uint32),
        ("dwPhysAddrLen", ctypes.c_uint32),
        ("bPhysAddr", ctypes.c_ubyte * 8),
        ("dwAdminStatus", ctypes.c_uint32),
        ("dwOperStatus", ctypes.c_uint32),
        ("dwLastChange", ctypes.c_uint32),
        ("dwInOctets", ctypes.c_uint32),
        ("dwOutOctets", ctypes.c_uint32),
        ("dwInUcastPkts", ctypes.c_uint32),
        ("dwInNUcastPkts", ctypes.c_uint32),
        ("dwInDiscards", ctypes.c_uint32),
        ("dwInErrors", ctypes.c_uint32),
        ("dwInUnknownProtos", ctypes.c_uint32),
        ("dwOutUcastPkts", ctypes.c_uint32),
        ("dwOutNUcastPkts", ctypes.c_uint32),
        ("dwOutDiscards", ctypes.c_uint32),
        ("dwOutErrors", ctypes.c_uint32),
        ("dwOutQLen", ctypes.c_uint32),
        ("dwDescrLen", ctypes.c_uint32),
        ("bDescr", ctypes.c_char * 256),
    ]


def read_counters() -> dict[int, tuple[int, int]]:
    out: dict[int, tuple[int, int]] = {}
    for _name, (idx, _ip) in LINKS.items():
        row = MIB_IFROW()
        row.dwIndex = idx
        if ctypes.windll.iphlpapi.GetIfEntry(ctypes.byref(row)) == 0:
            out[idx] = (row.dwInOctets, row.dwOutOctets)
    return out


def snap() -> None:
    for name, (idx, ip) in LINKS.items():
        row = MIB_IFROW()
        row.dwIndex = idx
        rc = ctypes.windll.iphlpapi.GetIfEntry(ctypes.byref(row))
        if rc == 0:
            print(f"{name:8s} if={idx:3d} {ip:15s} in={row.dwInOctets/1e6:12.1f} MB "
                  f"out={row.dwOutOctets/1e6:9.1f} MB oper={row.dwOperStatus} speed={row.dwSpeed/1e6:.0f}Mbps")
        else:
            print(f"{name:8s} if={idx:3d} GetIfEntry rc={rc}")


# ---------------- 下载器 ----------------
CLEAN_ENV = {k: v for k, v in __import__("os").environ.items()
             if k.lower() not in ("http_proxy", "https_proxy", "all_proxy", "no_proxy")}


def one_curl(host: str, secs: int, iface: str | None, via_proxy: bool) -> tuple[int, str]:
    off = random.randint(0, 400) * 1024 * 1024
    url = f"https://{host}/{ISO}"
    cmd = ["curl", "-L", "-s", "-o", "NUL", "--max-time", str(secs),
           "-r", f"{off}-{off + 60 * 1024 * 1024}",
           "-w", "%{size_download} %{http_code}",
           "--connect-timeout", "6"]
    if via_proxy:
        cmd += ["-x", PROXY, "--noproxy", ""]
    else:
        cmd += ["--noproxy", "*"]
        if iface:
            cmd += ["--interface", iface]
    cmd.append(url)
    try:
        cp = subprocess.run(cmd, capture_output=True, text=True, errors="ignore",
                            timeout=secs + 12, env=CLEAN_ENV)
        p = (cp.stdout or "0 000").split()
        return int(float(p[0] or 0)), (p[1] if len(p) > 1 else "000")
    except Exception:                                        # noqa: BLE001
        return 0, "err"


def run_base(secs: int = 8, workers: int = 4) -> None:
    print(f"=== 单链路基线（每卡 {workers} 并发，{secs}s，curl --interface 钉源地址）===")
    total = 0.0
    for name, (_idx, ip) in LINKS.items():
        t0 = time.time()
        with ThreadPoolExecutor(max_workers=workers) as ex:
            res = list(ex.map(lambda i: one_curl(HOSTS[i % len(HOSTS)], secs, ip, False), range(workers)))
        dt = time.time() - t0
        got = sum(r[0] for r in res)
        codes = ",".join(sorted({r[1] for r in res}))
        mbps = got / 1e6 / dt
        total += mbps
        print(f"{name:8s} {ip:15s} 下载 {got/1e6:8.1f} MB / {dt:5.1f}s = {mbps:6.2f} MB/s  (码 {codes})")
    print(f"三卡理论合计（各自独立测，非同时）: {total:.2f} MB/s")


def run_agg(secs: int = 12, workers: int = 18) -> None:
    print(f"=== 聚合（经 {PROXY}，{workers} 并发，{secs}s）===")
    before = read_counters()
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=workers) as ex:
        res = list(ex.map(lambda i: one_curl(HOSTS[i % len(HOSTS)], secs, None, True), range(workers)))
    dt = time.time() - t0
    after = read_counters()
    got = sum(r[0] for r in res)
    codes = sorted({r[1] for r in res})
    print(f"curl 合计 {got/1e6:.1f} MB / {dt:.1f}s = {got/1e6/dt:.2f} MB/s  状态码 {codes}")
    tin = tout = 0
    for name, (idx, ip) in LINKS.items():
        b = before.get(idx)
        a = after.get(idx)
        if not a:
            print(f"{name:8s} 计数器不可用")
            continue
        din = ((a[0] - (b[0] if b else 0)) & 0xFFFFFFFF) if b else 0
        dout = ((a[1] - (b[1] if b else 0)) & 0xFFFFFFFF) if b else 0
        tin += din
        tout += dout
        pct = 100.0 * din / tin if tin else 0
        print(f"{name:8s} {ip:15s} 收 {din/1e6:8.1f} MB ({din/1e6/dt:6.2f} MB/s)"
              f" 发 {dout/1e6:7.2f} MB 占比 {pct:5.1f}%")
    live = sum(1 for name, (idx, _ip) in LINKS.items() if before.get(idx) and
               ((after[idx][0] - before[idx][0]) & 0xFFFFFFFF) > 1_000_000)
    print(f"网卡收包合计 {tin/1e6:.1f} MB = {tin/1e6/dt:.2f} MB/s；有实质流量的链路 {live}/{len(LINKS)}")


def watch(secs: int = 25) -> None:
    """逐秒采样三条链路的瞬时速率，用于看聚合过程中各卡是否持续有流量。"""
    prev = read_counters()
    t0 = time.time()
    print("sec  以太网     WLAN     以太网3   (MB/s)")
    while time.time() - t0 < secs:
        time.sleep(1.0)
        cur = read_counters()
        rates = []
        for _name, (idx, _ip) in LINKS.items():
            if idx in cur and idx in prev:
                d = (cur[idx][0] - prev[idx][0]) & 0xFFFFFFFF
                rates.append(d / 1e6)
            else:
                rates.append(0.0)
        print(f"{int(time.time()-t0):3d}  {rates[0]:8.2f} {rates[1]:8.2f} {rates[2]:8.2f}")
        prev = cur


def main() -> int:
    what = sys.argv[1] if len(sys.argv) > 1 else "snap"
    if what == "snap":
        snap()
    elif what == "base":
        run_base()
    elif what == "agg":
        run_agg(int(sys.argv[2]) if len(sys.argv) > 2 else 12,
                int(sys.argv[3]) if len(sys.argv) > 3 else 18)
    elif what == "watch":
        watch(int(sys.argv[2]) if len(sys.argv) > 2 else 25)
    else:
        print(__doc__)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""独立实例测速：每条链路单独能力 + 三条聚合 + 同目标落点分布。

不碰用户正在运行的实例（用独立端口与临时配置），只读真实网卡。
    python 测试/bench_iso.py
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import ctypes                                                     # noqa: E402

from multilink.core import net                                    # noqa: E402
from multilink.core.config import Config                          # noqa: E402
from multilink.core.engine import Engine                          # noqa: E402

PORT = 18099
URL = "https://mirrors.tuna.tsinghua.edu.cn/ubuntu-releases/22.04/ubuntu-22.04.5-desktop-amd64.iso"
MAP = [("以太网", "以太网"), ("WLAN", "WLAN"), ("手机", "以太网 3")]


def oct_in(idx: int):
    row = net.MIB_IFROW()
    row.dwIndex = idx
    if net.iphlpapi.GetIfEntry(ctypes.byref(row)) != net.NO_ERROR:
        return None
    return int(row.dwInOctets)


def counters(ads):
    return {tag: oct_in(a.ifindex) for tag, a in ads.items()}


def one_curl(*_a):
    r = subprocess.run(
        ["curl", "-s", "-o", os.devnull, "-w", "%{size_download} %{http_code}",
         "--max-time", str(SEC), "-x", f"http://127.0.0.1:{PORT}", URL],
        capture_output=True, text=True, errors="ignore")
    p = (r.stdout or "0 000").split()
    return int(float(p[0] or 0)), (p[1] if len(p) > 1 else "000")


def measure(eng, ads, n: int, sec: int, label: str) -> None:
    global SEC
    SEC = sec
    before = counters(ads)
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=n) as ex:
        res = list(ex.map(one_curl, range(n)))
    el = time.time() - t0
    after = counters(ads)
    total = sum(r[0] for r in res)
    codes = {}
    for _, c in res:
        codes[c] = codes.get(c, 0) + 1
    print(f"\n【{label}】{n} 条 × {el:.0f}s：应用层 {total/1e6:.1f} MB = {total/el/1e6:.2f} MB/s  HTTP={codes}")
    nic_sum = 0
    rows = []
    for tag, a in ads.items():
        d = (after[tag] - before[tag]) & 0xFFFFFFFF if (after[tag] is not None and before[tag] is not None) else 0
        nic_sum += d
        rows.append((tag, d))
    for tag, d in rows:
        share = d / nic_sum * 100 if nic_sum else 0
        print(f"   {tag:6s} {d/1e6:8.1f} MB  {d/el/1e6:6.2f} MB/s  {share:5.1f}%")


def main() -> int:
    cfg = Config(Path(tempfile.mkdtemp(prefix="ml_iso_")) / "config.json")
    cfg.set("mode", "proxy")
    cfg.set("ui.demo", False)
    cfg.set("port", PORT)
    eng = Engine(cfg, demo=False)
    eng.scan()
    for _ in range(80):
        s = eng.snapshot()
        if not s.get("scanning") and (s.get("total") or 0) >= 2:
            break
        time.sleep(0.25)

    ads = {}
    for tag, name in MAP:
        a = next((x for x in net.list_adapters(False) if x.name == name and x.up and x.ip), None)
        if a is not None:
            ads[tag] = a
    print("参与链路的网卡:", {k: (v.ip, v.ifindex) for k, v in ads.items()})

    eng.select_all()
    ok, err = eng.start()
    if not ok:
        print("启动失败:", err)
        return 1
    time.sleep(1.2)

    # A 三条聚合
    measure(eng, ads, 18, 10, "A 三条聚合 · 18 条并发")

    # B/C/D 单链路（其它设为 unused）
    for tag in list(ads):
        for ln in eng._links:
            ln.role = "aggregate" if ln.name == MAP[[t for t, _ in MAP].index(tag)][1] else "unused"
        time.sleep(1.0)
        measure(eng, ads, 8, 8, f"{tag} 单链路 · 8 条并发")

    # 恢复三条，测同目标落点
    for ln in eng._links:
        ln.role = "aggregate"
    time.sleep(1.0)
    from collections import Counter
    c = Counter()
    for _ in range(60):
        ln = eng.aggregator.pick_link("", "mirrors.tuna.tsinghua.edu.cn:443")
        c[ln.name if ln else None] += 1
    print("\n【E pick_link 60 次分布】", dict(c))

    eng.stop()
    return 0


SEC = 10
if __name__ == "__main__":
    sys.exit(main())

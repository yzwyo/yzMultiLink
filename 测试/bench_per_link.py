"""按链路统计带宽：起一个临时聚合实例（真实网卡），压测期间采样每链路速率。

    python 测试/bench_per_link.py [并发=24] [秒数=10]

为什么需要：用户实例没有开启本地 API（7891），读不到每链路字节。
这里另起一个独立实例（端口 17990），用真实网卡跑同样负载，直接读 snapshot 的
每链路 rate_in / bytes_in，从而看出"哪条链路在干活、哪条几乎为 0"。
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

PORT = 17990
SOURCES = [
    "https://mirrors.tuna.tsinghua.edu.cn/ubuntu-releases/22.04/ubuntu-22.04.5-desktop-amd64.iso",
    "https://mirrors.bfsu.edu.cn/ubuntu-releases/22.04/ubuntu-22.04.5-desktop-amd64.iso",
]


def fetch(url: str, secs: int) -> tuple[int, str]:
    cmd = ["curl", "-L", "-o", os.devnull, "-s", "-w", "%{size_download} %{http_code}",
           "--max-time", str(secs), "-x", f"http://127.0.0.1:{PORT}", url]
    try:
        cp = subprocess.run(cmd, capture_output=True, text=True, errors="ignore",
                            timeout=secs + 10)
        p = (cp.stdout or "0 000").split()
        return int(float(p[0] or 0)), (p[1] if len(p) > 1 else "000")
    except Exception:                                    # noqa: BLE001
        return 0, "err"


def main() -> int:
    total_conn = int(sys.argv[1]) if len(sys.argv) > 1 else 24
    secs = int(sys.argv[2]) if len(sys.argv) > 2 else 10

    from multilink.core.config import Config
    from multilink.core.engine import Engine

    cfg = Config(Path(tempfile.mkdtemp(prefix="ml_perlink_")) / "config.json")
    cfg.set("mode", "proxy")
    cfg.set("ui.demo", False)
    cfg.set("port", PORT)
    eng = Engine(cfg, demo=False)
    eng.scan()
    for _ in range(40):
        s = eng.snapshot()
        if s.get("total", 0) >= 1 and not s.get("scanning"):
            break
        time.sleep(0.25)
    n, names = eng.select_all()
    ok, err = eng.start()
    print(f"临时实例 {PORT}：链路 {n} 条 {names} 启动 {ok} {err}", flush=True)
    if not ok:
        return 2
    time.sleep(1.0)

    links = [l for l in eng.snapshot()["links"] if l["role"] == "aggregate"]
    print("参与聚合：", [(l["name"], f"{l['share']:.0f}%") for l in links], flush=True)
    base = {l["identity"]: l["bytes_in"] for l in links}

    per = max(1, total_conn // len(SOURCES))
    tasks = [u for u in SOURCES for _ in range(per)]
    print(f"压测 {len(tasks)} 条（{len(SOURCES)} 源 × {per}），{secs}s", flush=True)

    peak = {l["identity"]: 0.0 for l in links}
    stop = time.time() + secs
    with ThreadPoolExecutor(max_workers=len(tasks)) as ex:
        futs = [ex.submit(fetch, u, secs) for u in tasks]
        while time.time() < stop:
            snap = eng.snapshot()
            for l in snap["links"]:
                if l["identity"] in peak:
                    peak[l["identity"]] = max(peak[l["identity"]], l["rate_in"])
            time.sleep(0.5)
        res = [f.result() for f in futs]

    snap = eng.snapshot()
    rows = []
    total_bytes = 0
    for l in snap["links"]:
        if l["identity"] not in base:
            continue
        delta = l["bytes_in"] - base[l["identity"]]
        total_bytes += delta
        rows.append((l["name"], delta, peak[l["identity"]], l["share"], l.get("conns", 0),
                     l.get("latency_ms"), l.get("nic_rate_in", 0)))
    el = max(0.1, time.time() - (stop - secs))
    ok_n = sum(1 for _, code in res if code == "200")
    got = sum(nb for nb, _ in res)

    print(f"\n客户端侧：{ok_n}/{len(tasks)} 条 200，收到 {got/1e6:.1f} MB，{got/el/1e6:.2f} MB/s")
    print(f"\n{'链路':<14}{'字节':>10}{'均速':>10}{'峰值':>10}{'占比':>7}{'活动':>6}{'延迟':>8}{'网卡层':>9}")
    for name, delta, pk, share, act, lat, nic in rows:
        avg = delta / el / 1e6
        print(f"{name:<14}{delta/1e6:>8.1f}MB{avg:>9.2f}{pk/1e6:>9.2f}{share:>6.0f}%{act:>6}"
              f"{(str(lat)+'ms') if lat else '—':>8}{nic/1e6:>10.2f}")
    print(f"\n代理侧合计 {total_bytes/el/1e6:.2f} MB/s（客户端实收 {got/el/1e6:.2f} MB/s）")
    eng.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())

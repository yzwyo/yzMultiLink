"""找国内可用镜像源并做多源并发压测（走本机聚合代理）。

    python 测试/find_mirrors.py [每源并发=4] [秒数=10]

两步：
  1. 探测：每个候选源取 2 MB（Range 请求，限时 4 秒），记录状态码与瞬时速度；
  2. 压测：只对探测通过的源并发下载，汇总总吞吐与各源贡献。
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

PORT = 7890
PROXY = f"http://127.0.0.1:{PORT}"
ISO = "ubuntu-releases/22.04/ubuntu-22.04.5-desktop-amd64.iso"
HOSTS = [
    ("清华", "mirrors.tuna.tsinghua.edu.cn"),
    ("北外", "mirrors.bfsu.edu.cn"),
    ("上海交大", "mirrors.sjtug.sjtu.edu.cn"),
    ("南开", "mirrors.nankai.edu.cn"),
    ("华中科大", "mirrors.hust.edu.cn"),
    ("南京大学", "mirrors.nju.edu.cn"),
    ("兰州大学", "mirrors.lzu.edu.cn"),
    ("重庆大学", "mirrors.cqu.edu.cn"),
    ("哈工大", "mirrors.hit.edu.cn"),
    ("山东大学", "mirrors.sdu.edu.cn"),
    ("华南理工", "mirrors.scut.edu.cn"),
    ("中科大", "mirrors.ustc.edu.cn"),
]


def probe(host: str) -> tuple[str, str, float]:
    url = f"https://{host}/{ISO}"
    cmd = ["curl", "-L", "-s", "-o", os.devnull, "--max-time", "4", "-r", "0-2097152",
           "-w", "%{http_code} %{speed_download}", "-x", PROXY, url]
    try:
        cp = subprocess.run(cmd, capture_output=True, text=True, errors="ignore", timeout=10)
        p = (cp.stdout or "000 0").split()
        return p[0] if p else "000", p[1] if len(p) > 1 else "0", float(p[1]) if len(p) > 1 else 0.0
    except Exception:                                    # noqa: BLE001
        return "err", "0", 0.0


def fetch(url: str, secs: int) -> tuple[int, str]:
    cmd = ["curl", "-L", "-o", os.devnull, "-s", "-w", "%{size_download} %{http_code}",
           "--max-time", str(secs), "-x", PROXY, url]
    try:
        cp = subprocess.run(cmd, capture_output=True, text=True, errors="ignore", timeout=secs + 10)
        p = (cp.stdout or "0 000").split()
        return int(float(p[0] or 0)), (p[1] if len(p) > 1 else "000")
    except Exception:                                    # noqa: BLE001
        return 0, "err"


def main() -> int:
    per = int(sys.argv[1]) if len(sys.argv) > 1 else 4
    secs = int(sys.argv[2]) if len(sys.argv) > 2 else 10

    print("① 探测可用源（每源 2 MB，限时 4 秒）")
    with ThreadPoolExecutor(max_workers=len(HOSTS)) as ex:
        probes = list(ex.map(lambda h: (h,) + probe(h[1]), HOSTS))
    good = []
    for (label, host), code, spd, spd_f in probes:
        ok = code in ("200", "206") and spd_f > 200_000   # Range 请求返回 206 也算通
        print(f"  {label:6s} {host:34s} http={code:4s} {spd_f/1e6:6.2f} MB/s "
              f"{'✓' if ok else '✗'}")
        if ok:
            good.append((label, f"https://{host}/{ISO}"))

    if not good:
        print("\n没有可用源")
        return 1

    print(f"\n② 压测 {len(good)} 个可用源 × {per} 并发，{secs}s")
    tasks = [(lb, u) for lb, u in good for _ in range(per)]
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=len(tasks)) as ex:
        res = list(ex.map(lambda t: (t[0],) + fetch(t[1], secs), tasks))
    el = time.time() - t0
    by: dict[str, int] = {}
    codes: dict[str, int] = {}
    for label, nb, code in res:
        by[label] = by.get(label, 0) + nb
        codes[code] = codes.get(code, 0) + 1
    total = sum(by.values())
    print(f"\n用时 {el:.1f}s  总计 {total/1e6:.1f} MB  **{total/el/1e6:.2f} MB/s**")
    for k, v in sorted(by.items(), key=lambda x: -x[1]):
        print(f"  {k:6s} {v/1e6:7.1f} MB  {v/el/1e6:6.2f} MB/s")
    print("  HTTP:", codes)
    return 0


if __name__ == "__main__":
    sys.exit(main())

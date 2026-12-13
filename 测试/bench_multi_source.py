"""多源并发压测：多个国内镜像同时下载，验证「多源叠加 + 两条链路分担」。

    python 测试/bench_multi_source.py [每源并发] [秒数]

与本机回环压测的分工：
  bench_proxy         → 测转发面上限（回环，不占带宽）
  bench_multi_source  → 测真实链路上的多源叠加（占带宽，这是聚合的真实价值场景）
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

PORT = 17970
SOURCES = [
    ("清华", "https://mirrors.tuna.tsinghua.edu.cn/ubuntu-releases/22.04/ubuntu-22.04.5-desktop-amd64.iso"),
    ("中科大", "https://mirrors.ustc.edu.cn/ubuntu-releases/22.04/ubuntu-22.04.5-desktop-amd64.iso"),
    ("华为云", "https://mirrors.huaweicloud.com/ubuntu-releases/22.04/ubuntu-22.04.5-desktop-amd64.iso"),
]


def one(url: str, secs: int) -> tuple[str, int]:
    cmd = ["curl", "-L", "-o", os.devnull, "-s", "-w", "%{size_download} %{http_code}",
           "--max-time", str(secs), "-x", f"http://127.0.0.1:{PORT}", url]
    try:
        cp = subprocess.run(cmd, capture_output=True, text=True, errors="ignore",
                            timeout=secs + 10)
        parts = (cp.stdout or "0 000").split()
        return parts[1] if len(parts) > 1 else "000", int(float(parts[0] or 0))
    except Exception:                                    # noqa: BLE001
        return "err", 0


def main() -> int:
    per = int(sys.argv[1]) if len(sys.argv) > 1 else 6
    secs = int(sys.argv[2]) if len(sys.argv) > 2 else 12

    from multilink.core.config import Config
    from multilink.core.engine import Engine

    cfg = Config(Path(tempfile.mkdtemp(prefix="ml_multi_")) / "config.json")
    cfg.set("mode", "proxy")
    cfg.set("ui.demo", False)
    cfg.set("port", PORT)
    eng = Engine(cfg, demo=False)
    eng.scan()
    for _ in range(40):                      # 等扫描完成（慢机/网关探测可能 >2.5s）
        snap0 = eng.snapshot()
        if snap0.get("total", 0) >= 1 and not snap0.get("scanning"):
            break
        time.sleep(0.25)
    print(f"扫描到链路 {eng.snapshot().get('total')} 条（忽略 {eng.snapshot().get('ignored')} 个虚拟口）",
          flush=True)
    n, names = eng.select_all()
    ok, err = eng.start()
    print(f"链路 {n} 条 {names} | 启动 {ok} {err}", flush=True)
    if not ok:
        return 2
    time.sleep(1.2)

    tasks = [(label, url) for label, url in SOURCES for _ in range(per)]
    print(f"并发：{len(SOURCES)} 源 × {per} 连接 = {len(tasks)} 条，跑 {secs}s", flush=True)
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=len(tasks)) as ex:
        res = list(ex.map(lambda t: (t[0], *one(t[1], secs)), tasks))
    el = time.time() - t0

    snap = eng.snapshot()
    by_src: dict[str, int] = {}
    codes: dict[str, int] = {}
    for label, code, nbytes in res:
        by_src[label] = by_src.get(label, 0) + nbytes
        codes[code] = codes.get(code, 0) + 1
    total = sum(by_src.values())

    print(f"\n用时 {el:.1f}s  总下载 {total/1e6:.1f} MB  合计 {total/el/1e6:.2f} MB/s")
    for label, nb in by_src.items():
        print(f"  {label:6s} {nb/1e6:8.1f} MB  {nb/el/1e6:6.2f} MB/s")
    print("  HTTP 状态分布:", codes)
    links = [l for l in snap.get("links", []) if l["role"] == "aggregate"]
    print("  链路分担：", [(l["name"], round(l["rate_in"] / 1e6, 2), f"{l['share']:.0f}%")
                          for l in links])
    active = [l for l in links if (l.get("rate_in") or 0) > 1e6]
    print(f"  → 实际承载链路数：{len(active)}；合计速率 "
          f"{sum(l['rate_in'] for l in links)/1e6:.2f} MB/s")

    out = ROOT / "开发文档" / "多源并发压测_20261212.md"
    md = ["# 多源并发压测（真实链路）", "",
          f"- 方法：`测试/bench_multi_source.py`，{len(SOURCES)} 个国内镜像 × {per} 并发 = {len(tasks)} 条连接，"
          f"经聚合代理跑 {secs} 秒",
          "- 目的：验证「多源/多连接能否叠加」——这是聚合的真实价值场景（单源单连接无法叠加）", "",
          "| 源 | 下载量 | 速率 |", "|---|---|---|"]
    for label, nb in by_src.items():
        md.append(f"| {label} | {nb/1e6:.1f} MB | {nb/el/1e6:.2f} MB/s |")
    md += ["", f"**合计 {total/el/1e6:.2f} MB/s（{total/1e6:.1f} MB / {el:.1f}s）**", "",
           "| 链路 | 速率 | 分配占比 |", "|---|---|---|"]
    for l in links:
        md.append(f"| {l['name']} | {l['rate_in']/1e6:.2f} MB/s | {l['share']:.0f}% |")
    md += ["", f"- 实际承载链路数：**{len(active)}**",
           f"- HTTP 状态分布：`{codes}`"]
    out.write_text("\n".join(md) + "\n", encoding="utf-8")
    print("报告:", out)
    eng.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())

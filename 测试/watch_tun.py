"""TUN/网卡模式在线监控：按网卡名称动态解析 ifIndex（手机换口/IP 后仍能跟上）。

用法：python 测试/watch_tun.py [总秒数=900] [输出间隔秒=5]

输出每行：三条物理网卡的收包速率（MB/s）与合计；日志侧只报熔断/失效/权重/启停。
注意：TUN 适配器只是隧道，真实流量落在物理网卡上，因此只统计物理网卡。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from multilink.core import net                                  # noqa: E402

WANT = ("以太网", "WLAN", "以太网 3")   # 按名称匹配（顺序即输出顺序）
_CANDS = [Path(r"E:\多链路聚合开发\客户端\run\logs\multilink.log"),
          Path(r"C:\Program Files\yzMultiLink\run\logs\multilink.log")]
LOG = max((p for p in _CANDS if p.exists()), key=lambda p: p.stat().st_mtime, default=_CANDS[0])
STEAM_LOG = Path(r"C:\Program Files (x86)\Steam\logs\content_log.txt")


def resolve() -> dict[str, tuple[int, str]]:
    """名称 -> (ifIndex, ip)。每次采样都重新解析，兼容换口/换 IP。"""
    mapping: dict[str, tuple[int, str]] = {}
    for a in net.list_adapters(include_down=True):
        name = a.name.strip()
        if name in WANT and name not in mapping:
            mapping[name] = (a.ifindex, a.ip)
    return mapping


def read(map_: dict[str, tuple[int, str]]) -> dict[str, int]:
    idxs = [idx for idx, _ip in map_.values()]
    counters = net.interface_counters(idxs)
    out: dict[str, int] = {}
    for name, (idx, _ip) in map_.items():
        c = counters.get(idx)
        out[name] = c[0] if isinstance(c, tuple) else (c or 0)
    return out


def main() -> int:
    total = int(sys.argv[1]) if len(sys.argv) > 1 else 900
    step = int(sys.argv[2]) if len(sys.argv) > 2 else 5
    pos = LOG.stat().st_size if LOG.exists() else 0
    spos = STEAM_LOG.stat().st_size if STEAM_LOG.exists() else 0
    amap = resolve()
    prev = read(amap)
    print(f"[{time.strftime('%H:%M:%S')}] 监控开始 {total}s | " +
          " | ".join(f"{n}={v[0]}/{v[1]}" for n, v in amap.items()), flush=True)
    t0 = time.time()
    tick = 0
    win_t0 = time.perf_counter()
    acc = {n: 0 for n in amap}
    while time.time() - t0 < total:
        time.sleep(1.0)
        amap = resolve()
        cur = read(amap)
        for n in cur:
            d = (cur[n] - prev.get(n, cur[n])) & 0xFFFFFFFF
            acc[n] = acc.get(n, 0) + d
        prev = cur
        tick += 1
        if tick % step == 0:
            span = max(0.5, time.perf_counter() - win_t0)   # 按真实跨度换算，别再犯固定除数
            parts = [f"{n} {acc.get(n,0)/1e6/span:6.2f}" for n in WANT if n in cur]
            tot = sum(acc.get(n, 0) for n in cur) / 1e6 / span
            print(f"[{time.strftime('%H:%M:%S')}] " + " | ".join(parts) + f" | 合计 {tot:6.2f}", flush=True)
            acc = {n: 0 for n in cur}
            win_t0 = time.perf_counter()
        if LOG.exists():
            size = LOG.stat().st_size
            if size > pos:
                with LOG.open("r", encoding="utf-8", errors="ignore") as fh:
                    fh.seek(pos)
                    for line in fh:
                        if any(k in line for k in ("熔断", "已失效", "自动权重调整", "聚合已启动", "聚合已停止", "TUN 已")):
                            print("   LOG " + line.strip(), flush=True)
                pos = size
        # Steam 自己的分钟速率（content_log 每分钟一条），与网卡实测并排打印
        if STEAM_LOG.exists():
            ssize = STEAM_LOG.stat().st_size
            if ssize > spos:
                with STEAM_LOG.open("r", encoding="utf-8", errors="ignore") as fh:
                    fh.seek(spos)
                    for line in fh:
                        if "Current download rate" in line:
                            print("   STEAM " + line.strip(), flush=True)
                spos = ssize
    print(f"[{time.strftime('%H:%M:%S')}] 监控结束", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

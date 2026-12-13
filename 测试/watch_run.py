"""聚合运行观察：只读采样，记录线程/内存/连接数/日志事件，用于长跑跟踪。

    python 测试/watch_run.py --minutes 15 --interval 10

输出：
  开发文档/运行观察_20261211.md   （时间线 + 事件摘要）
  测试/报告/watch_run.csv          （原始采样）
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUN_DIRS = [ROOT / "客户端" / "run", Path(r"C:\Program Files\yzMultiLink\run")]
OUT_MD = ROOT / "开发文档" / "运行观察_20261211.md"
OUT_CSV = ROOT / "测试" / "报告" / "watch_run.csv"

EVENT_PATTERNS = {
    "timeout": re.compile(r"TimeoutError|timed out"),
    "target_dead": re.compile(r"目标 .* 均失败"),
    "code5": re.compile(r"code=5"),
    "got72": re.compile(r"got 72"),
    "unicode": re.compile(r"UnicodeError|idna"),
    "refused": re.compile(r"WSAECONNREFUSED|积极拒绝"),
    "dns": re.compile(r"DNS 失败"),
    "start": re.compile(r"聚合已启动"),
    "stop": re.compile(r"聚合已停止|TUN 已停止"),
}


def procs() -> list[dict]:
    ps = ("Get-Process yzMultiLink,sing-box -ErrorAction SilentlyContinue | "
          "Select-Object Id,ProcessName,@{n='Threads';e={$_.Threads.Count}},"
          "@{n='MemMB';e={[int]($_.WorkingSet64/1MB)}} | ConvertTo-Json -Compress")
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                             capture_output=True, text=True, timeout=20)
        raw = (out.stdout or "").strip()
        if not raw:
            return []
        data = json.loads(raw)
        return data if isinstance(data, list) else [data]
    except Exception:                                    # noqa: BLE001
        return []


def established(port: int = 7890) -> int:
    try:
        out = subprocess.run(["netstat", "-ano"], capture_output=True, text=True,
                             errors="ignore", timeout=20).stdout
    except Exception:                                    # noqa: BLE001
        return -1
    n = 0
    for line in out.splitlines():
        if f":{port}" in line and "ESTABLISHED" in line:
            n += 1
    return n


def log_files() -> list[Path]:
    out = []
    for d in RUN_DIRS:
        logs = d / "logs"
        if logs.exists():
            out += sorted(logs.glob("multilink.log"))
        tun = d / "tun" / "sing-box.log"
        if tun.exists():
            out.append(tun)
    return out


def tail_new(path: Path, pos: int) -> tuple[int, str]:
    try:
        with path.open("rb") as fh:
            fh.seek(pos)
            data = fh.read().decode("utf-8", "ignore")
            return fh.tell(), data
    except OSError:
        return pos, ""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=15)
    ap.add_argument("--interval", type=float, default=10)
    a = ap.parse_args()

    OUT_CSV.parent.mkdir(parents=True, exist_ok=True)
    positions = {p: p.stat().st_size for p in log_files()}
    events: Counter = Counter()
    samples: list[dict] = []
    snippets: list[str] = []

    t_end = time.time() + a.minutes * 60
    print(f"开始观察 {a.minutes:.0f} 分钟，每 {a.interval:.0f}s 采样；日志 {len(positions)} 个", flush=True)
    while time.time() < t_end:
        ts = datetime.now().strftime("%H:%M:%S")
        ps = procs()
        yz = [p for p in ps if p.get("ProcessName", "").lower().startswith("yzmulti")]
        sb = [p for p in ps if p.get("ProcessName", "").lower() == "sing-box"]
        threads = sum(int(p.get("Threads", 0)) for p in yz)
        mem = sum(int(p.get("MemMB", 0)) for p in yz)
        sb_threads = sum(int(p.get("Threads", 0)) for p in sb)
        conns = established()

        new_events = Counter()
        for path, pos in list(positions.items()):
            newpos, text = tail_new(path, pos)
            positions[path] = newpos
            for line in text.splitlines():
                for name, pat in EVENT_PATTERNS.items():
                    if pat.search(line):
                        new_events[name] += 1
                        if len(snippets) < 40 and name not in ("timeout",):
                            snippets.append(f"`{ts}` {line.strip()[:160]}")
        events.update(new_events)

        row = {"t": ts, "yz_threads": threads, "yz_mem_mb": mem,
               "singbox_threads": sb_threads, "est_7890": conns,
               **{f"ev_{k}": v for k, v in new_events.items()}}
        samples.append(row)
        print(f"{ts}  线程={threads:4d}  内存={mem:4d}MB  sb线程={sb_threads:3d}  "
              f"连接={conns:3d}  " + (" ".join(f"{k}+{v}" for k, v in new_events.items()) or "-"),
              flush=True)
        time.sleep(a.interval)

    # 落盘
    keys = ["t", "yz_threads", "yz_mem_mb", "singbox_threads", "est_7890"]
    ev_keys = sorted({k for s in samples for k in s if k.startswith("ev_")})
    with OUT_CSV.open("w", encoding="utf-8") as fh:
        fh.write(",".join(keys + ev_keys) + "\n")
        for s in samples:
            fh.write(",".join(str(s.get(k, 0)) for k in keys + ev_keys) + "\n")

    th = [s["yz_threads"] for s in samples if s["yz_threads"] > 0]
    mem = [s["yz_mem_mb"] for s in samples if s["yz_mem_mb"] > 0]
    cn = [s["est_7890"] for s in samples if s["est_7890"] >= 0]
    md = [
        "# 聚合运行观察（只读采样）",
        "",
        f"- 观察窗口：{samples[0]['t'] if samples else '-'} ~ {samples[-1]['t'] if samples else '-'}",
        f"- 采样点：{len(samples)}（间隔 {a.interval:.0f}s）",
        f"- 线程数：最小 {min(th) if th else '-'} / 最大 {max(th) if th else '-'}",
        f"- 内存：最小 {min(mem) if mem else '-'}MB / 最大 {max(mem) if mem else '-'}MB",
        f"- 7890 ESTABLISHED：最小 {min(cn) if cn else '-'} / 最大 {max(cn) if cn else '-'}"
        f" / 末值 {cn[-1] if cn else '-'}",
        "",
        "## 事件统计",
        "",
        "| 事件 | 次数 |",
        "|---|---|",
    ]
    if events:
        for k, v in events.most_common():
            md.append(f"| {k} | {v} |")
    else:
        md.append("| （无） | 0 |")
    if snippets:
        md += ["", "## 样例（最多 40 条）", ""] + [f"- {s}" for s in snippets]
    md += ["", "## 逐点数据", "", "见 `测试/报告/watch_run.csv`。"]
    OUT_MD.write_text("\n".join(md), encoding="utf-8")
    print("\n报告:", OUT_MD)
    print("CSV :", OUT_CSV)
    print("事件:", dict(events))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

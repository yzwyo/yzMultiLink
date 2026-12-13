"""转发面基线压测：本机 HTTP 服务 + 单线程 selectors 客户端，测吞吐/线程/CPU。

    python 测试/bench_proxy.py            # 跑 100/500/1000/2000 四档
    python 测试/bench_proxy.py 500        # 只跑一档

为什么要本机服务：公网源（清华/hf-mirror）有单连接限速，测不出转发面的能力。
本机回环没有远端限速，能直接量出"代理能转多快、每连接占多少线程/内存"。
"""
from __future__ import annotations

import argparse
import http.server
import selectors
import socket
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from multilink.core.proxy import Aggregator, LinkRuntime, RuleSet   # noqa: E402

PORT = 17960
CHUNK = b"M" * 65536
FILE_MB = 2                     # 每条连接下载 2 MB


class Bench(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):                                   # noqa: N802
        total = FILE_MB * 1024 * 1024
        self.send_response(200)
        self.send_header("Content-Length", str(total))
        self.send_header("Content-Type", "application/octet-stream")
        self.end_headers()
        sent = 0
        while sent < total:
            n = min(len(CHUNK), total - sent)
            self.wfile.write(CHUNK[:n])
            sent += n

    def log_message(self, *a):
        pass


def client_batch(host: str, port: int, n: int, tasks: int = 0) -> tuple[int, int, float, int]:
    """Windows select() 单次最多 512 个 socket，超过要拆组并发。"""
    from concurrent.futures import ThreadPoolExecutor
    groups = []
    left = n
    while left > 0:
        take = min(480, left)
        groups.append(take)
        left -= take
    if len(groups) <= 1:
        return _batch_group(host, port, n)
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=len(groups)) as ex:
        parts = list(ex.map(lambda g: _batch_group(host, port, g), groups))
    done = sum(p[0] for p in parts)
    nbytes = sum(p[1] for p in parts)
    peak = max(p[3] for p in parts)
    return done, nbytes, time.time() - t0, peak


def _batch_group(host: str, port: int, n: int) -> tuple[int, int, float, int]:
    """单线程 selectors 管 n 条连接；每条做 CONNECT + GET + 收完。返回 (完成数, 字节, 秒)。"""
    sel = selectors.DefaultSelector()
    state: dict[socket.socket, dict] = {}
    started = time.time()

    def open_one(i: int) -> None:
        try:
            s = socket.create_connection((host, port), timeout=20)
            req = (f"GET http://{host}:{http_port}/bench HTTP/1.1\r\n"
                   f"Host: {host}:{http_port}\r\nConnection: close\r\n\r\n").encode()
            s.sendall(req)          # 阻塞发出，避免非阻塞下部分发送
        except OSError:
            try:
                s.close()
            except Exception:                        # noqa: BLE001
                pass
            return
        s.setblocking(False)
        state[s] = {"got": 0}
        sel.register(s, selectors.EVENT_READ)

    http_port = tasks_port
    done = 0
    total_bytes = 0
    peak = threading.active_count()
    for i in range(n):
        open_one(i)
    while state and time.time() - started < 60:
        peak = max(peak, threading.active_count())
        for key, _ in sel.select(timeout=0.2):
            peak = max(peak, threading.active_count())
            s = key.fileobj
            try:
                data = s.recv(65536)
            except OSError:
                data = b""
            if not data:
                sel.unregister(s)
                s.close()
                st = state.pop(s, {})
                if st.get("got", 0) > 0:
                    done += 1
                    total_bytes += st["got"]
                continue
            st = state.get(s)
            if st is None:
                continue
            st["got"] += len(data)
    for s in list(state):
        try:
            sel.unregister(s)
            s.close()
        except Exception:                                    # noqa: BLE001
            pass
    sel.close()
    return done, total_bytes, time.time() - started, peak


tasks_port = 0


def _serve(port_holder) -> None:
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Bench)
    port_holder.value = srv.server_address[1]
    srv.serve_forever()


def run_once(n: int) -> dict:
    import multiprocessing as mp
    holder = mp.Value("i", 0)
    proc = mp.Process(target=_serve, args=(holder,), daemon=True)
    proc.start()
    for _ in range(100):
        if holder.value:
            break
        time.sleep(0.05)
    global tasks_port
    tasks_port = holder.value
    if not tasks_port:
        print("HTTP 服务未就绪")
        return {}

    agg = Aggregator(host="127.0.0.1", port=PORT, links=[
        LinkRuntime(id=1, identity="a|loop", name="A", local_ip=""),
        LinkRuntime(id=2, identity="b|loop", name="B", local_ip="")])
    agg.rules = RuleSet({}, [])
    agg._log = lambda m: None
    for ln in agg.links:
        ln.role = "aggregate"
        ln.share = 50.0
    ok, err = agg.start()
    if not ok:
        print("代理启动失败:", err)
        return {}

    base_threads = threading.active_count()
    cpu0 = time.process_time()
    t0 = time.time()
    done, nbytes, el, peak_in_run = client_batch("127.0.0.1", PORT, n, n)
    wall = time.time() - t0
    cpu = time.process_time() - cpu0
    peak_threads = max(peak_in_run, threading.active_count(), base_threads)
    agg.stop()
    proc.terminate()

    mb = nbytes / 1e6
    return {
        "n": n, "done": done, "mb": mb, "wall": wall,
        "throughput": mb / wall if wall else 0,
        "threads_base": base_threads, "threads_peak": peak_threads,
        "cpu_pct": (cpu / wall * 100) if wall else 0,
        "dropped": agg.dropped_conns,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("ns", nargs="*", type=int)
    a = ap.parse_args()
    sizes = a.ns or [100, 500, 1000, 2000]
    print(f"本机回环压测：每条连接 {FILE_MB} MB，代理 127.0.0.1:{PORT}\n")
    rows = []
    for n in sizes:
        r = run_once(n)
        if not r:
            continue
        rows.append(r)
        print(f"N={r['n']:5d}  完成={r['done']:5d}  吞吐={r['throughput']:8.1f} MB/s  "
              f"线程 基线{r['threads_base']:4d}→峰值{r['threads_peak']:5d}  "
              f"CPU={r['cpu_pct']:5.1f}%  拒={r['dropped']}", flush=True)
        time.sleep(1.0)

    if rows:
        out = ROOT / "开发文档" / "转发面压测_20261211.md"
        md = ["# 转发面基线压测（本机回环）", "",
              f"- 方法：`测试/bench_proxy.py`，本机 ThreadingHTTPServer + selectors 客户端，"
              f"每条连接下载 {FILE_MB} MB，代理走 127.0.0.1 回环（排除公网限速干扰）",
              "- 关键注意：**回环流量不经过物理网卡**，所以这个测试量的是「转发面能力 + 每连接资源开销」，"
              "不是「双链路叠加」（后者见 `real_download.py`）", "",
              "| 并发连接 | 完成 | 总吞吐 MB/s | 线程（基线→峰值） | CPU | 被拒 |",
              "|---|---|---|---|---|---|"]
        for r in rows:
            md.append(f"| {r['n']} | {r['done']} | {r['throughput']:.1f} | "
                      f"{r['threads_base']} → {r['threads_peak']} | {r['cpu_pct']:.1f}% | {r['dropped']} |")
        md += ["", "## 怎么读这张表", "",
               "- **线程峰值 − 基线** ≈ 同时在跑的连接数（每连接 1 线程的实证）",
               "- 吞吐随连接数上升直到某个点后**不再涨** → 那个点就是转发面（Python 单进程）的上限",
               "- CPU 接近 100% 说明瓶颈在 Python 解释器，不在网络"]
        out.write_text("\n".join(md), encoding="utf-8")
        print("\n报告:", out)
    return 0


if __name__ == "__main__":
    sys.exit(main())

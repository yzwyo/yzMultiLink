"""真实聚合下载测试（QA-3）：两条真实网卡 + 真实外网多连接下载。

做法：
1. 用临时配置启动引擎，勾选本机**所有在线物理网卡**，占比均分；
2. 走完整启动流程（独立进程自检），代理监听 127.0.0.1:<port>；
3. 开 N 条并发 HTTP Range 连接经代理解析下载，持续 T 秒；
4. 每秒采样引擎快照，统计每条链路承载的字节与峰值速率；
5. finally：停止聚合、断言端口释放。

运行：python 测试/real_download.py [--workers 8] [--seconds 12]
"""
from __future__ import annotations

import argparse
import os
import socket
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from multilink.core.config import Config                      # noqa: E402
from multilink.core.engine import Engine                       # noqa: E402

PORT = 17897
# 支持 Range 的国内镜像大文件（ls-lR.gz 约 39MB，足够多连接跑满）
URL_HOST = "mirrors.nju.edu.cn"
URL_PATH = "/ubuntu/ls-lR.gz"
CHUNK = 6 * 1024 * 1024


def wait_scan(engine: Engine, timeout: float = 15.0) -> None:
    end = time.time() + timeout
    while time.time() < end:
        if not engine._scanning and engine.links():
            return
        time.sleep(0.2)
    raise SystemExit("网卡扫描超时")


def worker(idx: int, stop: threading.Event, stats: dict) -> None:
    start = idx * CHUNK
    try:
        s = socket.create_connection(("127.0.0.1", PORT), timeout=10)
        req = (f"GET http://{URL_HOST}{URL_PATH} HTTP/1.1\r\n"
               f"Host: {URL_HOST}\r\n"
               f"Range: bytes={start}-{start + CHUNK - 1}\r\n"
               "User-Agent: MultiLinkRealTest/1.0\r\nConnection: close\r\n\r\n")
        s.sendall(req.encode())
        while not stop.is_set():
            data = s.recv(65536)
            if not data:
                break
            stats[idx] = stats.get(idx, 0) + len(data)
        s.close()
    except Exception as exc:                                   # noqa: BLE001
        stats[idx] = stats.get(idx, 0)
        stats[f"err{idx}"] = f"{type(exc).__name__}: {exc}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--seconds", type=float, default=12.0)
    ap.add_argument("--port", type=int, default=PORT)
    args = ap.parse_args()

    import tempfile
    cfg = Config(Path(tempfile.mkdtemp(prefix="ml_real_")) / "config.json")
    cfg.set("mode", "proxy")      # 默认配置已改为网卡模式；本测试走代理模式，不需要管理员
    cfg.set("ui.demo", False)
    cfg.set("port", args.port)
    engine = Engine(cfg)
    engine.scan()
    wait_scan(engine)

    links = [l for l in engine.links() if l["state"] != "down"]
    print("可用网卡：", [(l["name"], l["ip"], l["egress"], l["speed_mbps"]) for l in links])
    if len(links) < 2:
        print("！本机在线物理网卡不足 2 条，无法验证聚合")
        return 2

    for l in links:
        if l["metered"]:
            continue
        ok, err = engine.set_role(l["identity"], "aggregate")
        print(f"  选择 {l['name']}: {ok} {err}")
    engine.equalize_shares()

    ok, err = engine.start()
    print("启动聚合：", ok, err)
    if not ok:
        return 3
    try:
        s = engine.snapshot()
        print("参与链路占比：", [(l["name"], l["share"]) for l in s["links"]
                              if l["role"] == "aggregate"])
        stop = threading.Event()
        stats: dict = {}
        threads = [threading.Thread(target=worker, args=(i, stop, stats), daemon=True)
                   for i in range(args.workers)]
        for t in threads:
            t.start()
        peak = {"total": 0.0, "per_link": {}}
        end = time.time() + args.seconds
        while time.time() < end:
            time.sleep(1.0)
            snap = engine.snapshot()
            peak["total"] = max(peak["total"], snap["total_in"])
            for l in snap["links"]:
                if l["role"] == "aggregate":
                    peak["per_link"][l["name"]] = max(peak["per_link"].get(l["name"], 0),
                                                      l["rate_in"])
        stop.set()
        for t in threads:
            t.join(timeout=5)
        got = sum(v for k, v in stats.items() if isinstance(k, int))
        snap = engine.snapshot()
        print("\n=== 结果 ===")
        print(f"经代理下载字节：{got / 1e6:.1f} MB，用时 {args.seconds:.0f}s"
              f"（平均 {got / 1e6 / args.seconds:.2f} MB/s）")
        for l in snap["links"]:
            if l["role"] == "aggregate":
                print(f"  {l['name']:<8} 累计 {l['bytes_in'] / 1e6:8.2f} MB  "
                      f"峰值 {peak['per_link'].get(l['name'], 0) / 1e6:6.2f} MB/s  "
                      f"占比 {l['share']:.0f}%  连接 {l['conns_total']}")
        used = [l for l in snap["links"] if l["role"] == "aggregate" and l["bytes_in"] > 0]
        total_peak = peak["total"] / 1e6
        single_peak = max(peak["per_link"].values(), default=0) / 1e6
        print(f"合计峰值 {total_peak:.2f} MB/s，最大单链路 {single_peak:.2f} MB/s，"
              f"实测比值 {total_peak / single_peak:.2f}x" if single_peak else "无单链峰值")
        print("承载链路数：", len(used), [l["name"] for l in used])
        print("错误：", {k: v for k, v in stats.items() if isinstance(k, str)})
        if len(used) < 2:
            print("！未验证到双链路同时承载流量")
            return 4
        print("结论：两条真实链路同时承载，代理聚合生效")
        return 0
    finally:
        engine.stop()
        print("停止后端口占用：", end="")
        print("是（异常）" if _busy(args.port) else "否（已释放）")
        engine.shutdown()


def _busy(port: int) -> bool:
    s = socket.socket()
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        s.bind(("127.0.0.1", port))
        return False
    except OSError:
        return True
    finally:
        s.close()


if __name__ == "__main__":
    sys.exit(main())

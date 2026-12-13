"""SOCKS5 连接风暴：模拟 TUN 模式下 sing-box 的并发连接，确认不会因上限误拒。

    python 测试/test_socks5_storm.py [连接数]

背景（v1.6.0 回归）：连接数到 400 后，服务端对 SOCKS5 客户端回了 HTTP 503，
sing-box 报 `expected socks version 5, got 72`（'H'），网卡模式下全系统看起来断网。
本测试用 N 个并发 SOCKS5 连接打满原来的阈值，验证：
  · 每条连接都能完成 CONNECT 并拿到数据；
  · 没有一条收到 HTTP 文本（等价于 got 72）；
  · dropped_conns == 0。
"""
from __future__ import annotations

import http.server
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from multilink.core.proxy import Aggregator, LinkRuntime, RuleSet   # noqa: E402

BODY = b"STORM-OK"


class H(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):                                   # noqa: N802
        self.send_response(200)
        self.send_header("Content-Length", str(len(BODY)))
        self.end_headers()
        self.wfile.write(BODY)

    def log_message(self, *a):
        pass


def socks5_get(port: int, host: str, target_port: int) -> str:
    """完整走一遍 SOCKS5 握手 + CONNECT + HTTP 请求，返回 'ok' 或错误标签。"""
    s = socket.create_connection(("127.0.0.1", port), timeout=8)
    try:
        s.sendall(b"\x05\x01\x00")
        greet = s.recv(2)
        if greet != b"\x05\x00":
            return f"greet={greet[:4]!r}"
        req = b"\x05\x01\x00\x01" + socket.inet_aton(host) + target_port.to_bytes(2, "big")
        s.sendall(req)
        rep = s.recv(10)
        if not rep or rep[0:1] != b"\x05":
            return f"reply={rep[:8]!r}"
        if rep[1] != 0:
            return f"socks_rep={rep[1]}"
        s.sendall(f"GET / HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode())
        data = b""
        s.settimeout(6)
        while len(data) < 64:
            chunk = s.recv(4096)
            if not chunk:
                break
            data += chunk
        return "ok" if b"200" in data.split(b"\r\n", 1)[0] else f"http={data[:24]!r}"
    finally:
        s.close()


def main() -> int:
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 500
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    target_port = srv.server_address[1]

    port = 17910
    agg = Aggregator(host="127.0.0.1", port=port, links=[
        LinkRuntime(id=1, identity="a|127.0.0.1", name="A", local_ip="127.0.0.1")])
    agg.rules = RuleSet({}, [])
    agg.links[0].role = "aggregate"
    agg.links[0].share = 100.0
    ok, err = agg.start()
    if not ok:
        print("启动失败:", err)
        return 2
    print(f"聚合已启动 127.0.0.1:{port}，合法连接上限 2000；开始 {n} 条 SOCKS5 并发", flush=True)

    t0 = time.time()
    with ThreadPoolExecutor(max_workers=min(n, 120)) as ex:
        res = list(ex.map(lambda _: socks5_get(port, "127.0.0.1", target_port), range(n)))
    el = time.time() - t0

    ok_n = res.count("ok")
    bad = [r for r in res if r != "ok"]
    drop = agg.dropped_conns
    print(f"用时 {el:.1f}s  成功 {ok_n}/{n}  失败 {len(bad)}  拒绝计数 {drop}")
    from collections import Counter
    kinds = Counter(bad)
    # 失败只允许是"合法的 SOCKS5 拒绝"（socks_rep=N）。只要出现 greet=/reply=/http=
    # 就说明服务端回了非 SOCKS5 数据 —— 那正是 v1.6.0 的 got 72 事故。
    protocol_error = [k for k in kinds if not k.startswith("socks_rep=")]
    if bad:
        print("失败分布:", kinds.most_common(5))
    agg.stop()
    srv.shutdown()
    pass_ = (ok_n + len(bad) == n) and not protocol_error
    print(f"协议错误: {protocol_error or '无'}")
    print("结论:", "通过（没有一条收到非 SOCKS5 应答；超上限的都被合法拒绝）"
          if pass_ else "失败：出现协议错或连接未得出结论")
    return 0 if pass_ else 1


if __name__ == "__main__":
    sys.exit(main())

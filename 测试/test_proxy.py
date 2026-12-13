"""转发面功能测试：HTTP / CONNECT / SOCKS5 / 错误可读 / 字节统计。

不依赖外网：使用本机 HTTP 服务作为上游，链路绑 127.0.0.1。
运行：PYTHONPATH=src python 测试/test_proxy.py
"""
from __future__ import annotations

import http.server
import socket
import sys
import threading
import time
import unittest

sys.path.insert(0, __file__.rsplit("测试", 1)[0] + "src")

from multilink.core.proxy import Aggregator, LinkRuntime, RuleSet  # noqa: E402

BODY = b"MULTILINK-OK"


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):                                   # noqa: N802
        self.send_response(200)
        self.send_header("Content-Length", str(len(BODY)))
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(BODY)

    def do_POST(self):                                  # noqa: N802
        n = int(self.headers.get("Content-Length") or 0)
        data = self.rfile.read(n)
        payload = b"ECHO:" + data
        self.send_response(200)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *a):                          # 静音
        pass


def start_upstream() -> tuple[http.server.HTTPServer, int]:
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, srv.server_address[1]


def recv_all(sock: socket.socket, limit: int = 65536) -> bytes:
    buf = b""
    sock.settimeout(5)
    while len(buf) < limit:
        try:
            chunk = sock.recv(4096)
        except socket.timeout:
            break
        if not chunk:
            break
        buf += chunk
        if b"\r\n\r\n" in buf and b"Content-Length" not in buf:
            break
    return buf


class ProxyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.up, cls.up_port = start_upstream()
        cls.link = LinkRuntime(id=1, identity="lo|127.0.0.1", name="回环测试链路",
                               local_ip="127.0.0.1", role="aggregate", share=75,
                               speed_mbps=1000)
        cls.link2 = LinkRuntime(id=2, identity="lo|127.0.0.1#2", name="回环测试链路B",
                                local_ip="127.0.0.1", role="aggregate", share=25,
                                speed_mbps=1000)
        cls.port = 17890
        cls.agg = Aggregator("127.0.0.1", cls.port, [cls.link, cls.link2],
                             RuleSet(["direct-test.exe"], []))
        ok, err = cls.agg.start()
        assert ok, err
        time.sleep(0.2)

    @classmethod
    def tearDownClass(cls):
        cls.agg.stop()
        cls.up.shutdown()

    def _req(self, raw: bytes, read_all: bool = True) -> bytes:
        s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        s.sendall(raw)
        data = recv_all(s) if read_all else s.recv(4096)
        s.close()
        return data

    def test_plain_http(self):
        raw = (f"GET http://127.0.0.1:{self.up_port}/ HTTP/1.1\r\n"
               f"Host: 127.0.0.1:{self.up_port}\r\n\r\n").encode()
        resp = self._req(raw)
        self.assertIn(b"200", resp.split(b"\r\n")[0])
        self.assertIn(BODY, resp)

    def test_post_body_forwarded(self):
        raw = (f"POST http://127.0.0.1:{self.up_port}/ HTTP/1.1\r\n"
               f"Host: 127.0.0.1:{self.up_port}\r\nContent-Length: 5\r\n\r\n").encode() + b"abcde"
        resp = self._req(raw)
        self.assertIn(b"ECHO:abcde", resp)

    def test_connect_tunnel(self):
        s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        s.sendall((f"CONNECT 127.0.0.1:{self.up_port} HTTP/1.1\r\n\r\n").encode())
        head = s.recv(4096)
        self.assertIn(b"200", head.split(b"\r\n")[0])
        s.sendall((f"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n").encode())
        data = b""
        while BODY not in data:
            chunk = s.recv(4096)
            if not chunk:
                break
            data += chunk
        s.close()
        self.assertIn(BODY, data)

    def test_socks5(self):
        s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        s.sendall(b"\x05\x01\x00")
        self.assertEqual(s.recv(2), b"\x05\x00")
        req = (b"\x05\x01\x00\x01" + socket.inet_aton("127.0.0.1")
               + self.up_port.to_bytes(2, "big"))
        s.sendall(req)
        rep = s.recv(10)
        self.assertEqual(rep[:2], b"\x05\x00")
        s.sendall((f"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n").encode())
        data = b""
        while BODY not in data:
            chunk = s.recv(4096)
            if not chunk:
                break
            data += chunk
        s.close()
        self.assertIn(BODY, data)

    def test_error_is_readable(self):
        raw = "GET http://127.0.0.1:1/ HTTP/1.1\r\nHost: 127.0.0.1:1\r\n\r\n".encode()
        resp = self._req(raw)
        self.assertIn(b"502", resp.split(b"\r\n")[0])
        self.assertIn(b"\xe5\xa4\x9a\xe9\x93\xbe\xe8\xb7\xaf", resp)  # “多链路”

    def test_bytes_accounted(self):
        self._req((f"GET http://127.0.0.1:{self.up_port}/ HTTP/1.1\r\n"
                   f"Host: 127.0.0.1:{self.up_port}\r\n\r\n").encode())
        time.sleep(1.1)
        self.agg.sample()
        snap = self.agg.snapshot()
        self.assertGreater(sum(l["bytes_in"] for l in snap["links"]), 0)

    def test_weighted_round_robin(self):
        picks = [self.agg.pick_link("", "") for _ in range(40)]
        names = [p.name for p in picks if p]
        self.assertEqual(len(set(names)), 2, "两条聚合链路都应被分配")
        a = names.count("回环测试链路")
        b = names.count("回环测试链路B")
        self.assertGreater(a, b, "占比 75:25 时高占比链路应获得更多连接")

    def test_second_listener_rejected(self):
        """同一端口不允许双监听（Windows SO_REUSEADDR 语义陷阱）。"""
        other = Aggregator("127.0.0.1", self.port, [self.link], RuleSet([], []))
        ok, err = other.start()
        self.assertFalse(ok, "同一端口被两个实例同时监听")
        self.assertIn("占用", err)
        other.stop()

    def test_direct_rule_bypasses_aggregation(self):
        self.assertIsNone(self.agg.pick_link("direct-test.exe", ""))


if __name__ == "__main__":
    unittest.main(verbosity=2)

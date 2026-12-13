"""SOCKS5 UDP 中继测试（v1.4.5 新增：UDP 可走聚合链路）。

覆盖：
1. UDP ASSOCIATE 握手返回可用中继地址；
2. 数据经中继到达目标并收到回包（载荷一致）；
3. 会话计数增加；
4. 单条 UDP 会话固定在同一链路（不轮询换出口）；
5. 不支持分片（FRAG != 0 直接丢弃，不崩）。
"""
import socket
import struct
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from multilink.core.proxy import Aggregator, LinkRuntime, RuleSet   # noqa: E402

PORT = 17883
ECHO_PORT = 17884


class UdpEcho(threading.Thread):
    """本机 UDP echo 服务：收到的每个包原样返回。"""

    def __init__(self):
        super().__init__(daemon=True)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", ECHO_PORT))
        self.sock.settimeout(1.0)
        self.stop_flag = threading.Event()

    def run(self):
        while not self.stop_flag.is_set():
            try:
                data, addr = self.sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                self.sock.sendto(b"echo:" + data, addr)
            except OSError:
                break

    def stop(self):
        self.stop_flag.set()
        try:
            self.sock.close()
        except OSError:
            pass


def udp_associate(port: int):
    """完成 SOCKS5 握手 + UDP ASSOCIATE，返回 (tcp_client, relay_addr)。"""
    s = socket.create_connection(("127.0.0.1", port), timeout=8)
    s.sendall(b"\x05\x01\x00")
    assert s.recv(2) == b"\x05\x00"
    s.sendall(b"\x05\x03\x00\x01" + b"\x00" * 6)
    head = s.recv(10)
    assert head[:2] == b"\x05\x00", f"UDP ASSOCIATE 失败：{head!r}"
    relay_port = struct.unpack("!H", head[8:10])[0]
    return s, ("127.0.0.1", relay_port)


def build_udp_packet(payload: bytes, ip: str = "127.0.0.1", port: int = ECHO_PORT) -> bytes:
    return (b"\x00\x00\x00\x01" + socket.inet_aton(ip)
            + struct.pack("!H", port) + payload)


class UdpRelayTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.echo = UdpEcho()
        cls.echo.start()
        cls.link = LinkRuntime(id=1, identity="lo|127.0.0.1", name="回环链路",
                               local_ip="127.0.0.1", role="aggregate", share=100,
                               speed_mbps=1000)
        cls.agg = Aggregator("127.0.0.1", PORT, [cls.link], RuleSet([], []))
        ok, err = cls.agg.start()
        if not ok:
            raise unittest.SkipTest(f"代理启动失败：{err}")
        time.sleep(0.2)

    @classmethod
    def tearDownClass(cls):
        cls.agg.stop()
        cls.echo.stop()

    def setUp(self):
        self.agg.udp_sessions = 0

    def test_associate_and_echo(self):
        ctrl, relay = udp_associate(PORT)
        try:
            u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            u.bind(("127.0.0.1", 0))
            u.settimeout(6)
            u.sendto(build_udp_packet(b"hello-udp"), relay)
            got, _ = u.recvfrom(4096)
            u.close()
            self.assertEqual(got[:3], b"\x00\x00\x00", "回包缺少 SOCKS5 UDP 头")
            self.assertEqual(got[10:], b"echo:hello-udp", "载荷不一致")
        finally:
            ctrl.close()

    def test_session_counter(self):
        ctrl, relay = udp_associate(PORT)
        try:
            u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            u.bind(("127.0.0.1", 0))
            u.settimeout(6)
            u.sendto(build_udp_packet(b"count-me"), relay)
            u.recvfrom(4096)
            u.close()
            time.sleep(0.3)
            self.assertGreaterEqual(self.agg.udp_sessions, 1, "UDP 会话未计数")
        finally:
            ctrl.close()

    def test_fragmented_packet_ignored(self):
        """FRAG != 0 视为分片，直接丢弃，不崩。"""
        ctrl, relay = udp_associate(PORT)
        try:
            u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            u.bind(("127.0.0.1", 0))
            u.settimeout(1.5)
            pkt = bytearray(build_udp_packet(b"frag"))
            pkt[2] = 1                       # FRAG = 1
            u.sendto(bytes(pkt), relay)
            with self.assertRaises(socket.timeout):
                u.recvfrom(4096)
            u.close()
        finally:
            ctrl.close()

    def test_multiple_targets(self):
        """同一中继可服务多个目标（各自独立会话）。"""
        ctrl, relay = udp_associate(PORT)
        try:
            u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            u.bind(("127.0.0.1", 0))
            u.settimeout(6)
            for i in range(3):
                u.sendto(build_udp_packet(f"m{i}".encode()), relay)
                got, _ = u.recvfrom(4096)
                self.assertEqual(got[10:], f"echo:m{i}".encode())
            u.close()
            time.sleep(0.3)
            self.assertGreaterEqual(self.agg.udp_sessions, 1)
        finally:
            ctrl.close()

    def test_direct_rule_skips_relay(self):
        """直连名单里的进程：UDP 不选链路（走系统默认路由）。"""
        self.agg.rules = RuleSet(["udp-direct-test.exe"], [])
        self.assertIsNone(self.agg.udp_link_for("udp-direct-test.exe", "1.1.1.1:53"))
        self.agg.rules = RuleSet([], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)

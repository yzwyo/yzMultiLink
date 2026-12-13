"""v1.8 多链路修复回归：B（超时分级）+ P1~P5 + A（目标失败记忆）。

    python 测试/test_multilink_v18.py
"""
from __future__ import annotations

import socket
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from multilink.core import net                                    # noqa: E402
from multilink.core.proxy import (Aggregator, CONNECT_RETRY_TIMEOUT, CONNECT_TIMEOUT,
                                  LinkRuntime, RuleSet, TARGET_DEAD_TTL)  # noqa: E402


def make_agg(n: int = 3) -> Aggregator:
    links = [LinkRuntime(id=i + 1, identity=f"l{i}|10.0.0.{i + 1}", name=f"L{i}",
                         local_ip=f"10.0.0.{i + 1}", ifindex=0) for i in range(n)]
    agg = Aggregator(host="127.0.0.1", port=0, links=links)
    agg.rules = RuleSet({}, [])
    agg._log = lambda m: None
    for ln in links:
        ln.role = "aggregate"
        ln.share = 100.0 / n
    return agg


class TimeoutTest(unittest.TestCase):
    def test_b_timeouts_reduced(self):
        """B：首链 3s、后续 2s（原来 8s+3s=11s）。"""
        self.assertLessEqual(CONNECT_TIMEOUT, 3.0)
        self.assertLessEqual(CONNECT_RETRY_TIMEOUT, 3.0)
        self.assertGreater(CONNECT_RETRY_TIMEOUT, 0)


class FullFailoverTest(unittest.TestCase):
    def test_p1_tries_all_links(self):
        """P1：三条链路全都要试（旧实现只试前两条，第 3 条永远不用）。"""
        agg = make_agg(3)
        tried: list[str] = []

        def fake_open(host, port, local_ip, timeout, ifindex=0):
            tried.append(local_ip)
            if local_ip == "10.0.0.3":          # 只有第 3 条能通
                return socket.socket(), ""
            return None, "timed out"

        with mock.patch("multilink.core.proxy._open", side_effect=fake_open):
            link, sock, err = agg._connect("example.com", 443, "", "example.com:443")
        try:
            self.assertIsNotNone(sock, f"没连上，试过 {tried}，err={err}")
            self.assertEqual(link.name, "L2")
            self.assertEqual(len(tried), 3, f"应尝试全部 3 条，实际 {tried}")
        finally:
            if sock:
                sock.close()


class UnreachableCriteriaTest(unittest.TestCase):
    def test_p2_needs_all_links(self):
        """P2：3 条链路时，只有 2 条失败**不**能判目标不可达。"""
        agg = make_agg(3)
        agg.record_failure(agg.links[0], "timed out", target="x:443")
        agg.record_failure(agg.links[1], "timed out", target="x:443")
        self.assertNotIn("x:443", agg._target_dead, "2/3 就判不可达 → 会误杀第 3 条链路")
        agg.record_failure(agg.links[2], "timed out", target="x:443")
        self.assertIn("x:443", agg._target_dead, "3/3 都失败才应判不可达")

    def test_p2_two_links_still_works(self):
        """2 条链路时行为不变：两条都失败即判不可达。"""
        agg = make_agg(2)
        agg.record_failure(agg.links[0], "timed out", target="y:443")
        agg.record_failure(agg.links[1], "timed out", target="y:443")
        self.assertIn("y:443", agg._target_dead)


class OffsetTest(unittest.TestCase):
    def test_p3_offsets_earliest_link(self):
        """P3：抵消的是**最早**失败那条链路的计数（原来抵当前链路，先失败者会累积）。"""
        agg = make_agg(2)
        a, b = agg.links
        a.fail_count = 3
        agg.record_failure(a, "timed out", target="z:443")     # a 走计数分支 → 4
        self.assertEqual(a.fail_count, 4)
        before_b = b.fail_count
        agg.record_failure(b, "timed out", target="z:443")     # 两条都失败 → 判不可达
        self.assertIn("z:443", agg._target_dead)
        self.assertEqual(a.fail_count, 3, f"最早失败的 L0 应被抵消，实际 {a.fail_count}")
        self.assertEqual(b.fail_count, before_b, "后失败者不应被 +1（本次不计入）")


class TargetDeadMemoryTest(unittest.TestCase):
    def test_a_short_circuit(self):
        """A：判不可达后，同目标再次连接应立刻失败（0 秒）。"""
        agg = make_agg(2)
        for ln in agg.links:
            agg.record_failure(ln, "timed out", target="dead:443")
        self.assertIn("dead:443", agg._target_dead)

        t0 = time.time()
        link, sock, err = agg._connect("dead", 443, "", "dead:443")
        cost = time.time() - t0
        self.assertIsNone(sock)
        self.assertLess(cost, 0.1, f"应立刻失败，实际耗时 {cost*1000:.0f}ms")
        self.assertIn("近期不可达", err)

    def test_a_expires(self):
        """A：TTL 过期后会重新尝试；一旦成功，记忆立刻清除。"""
        agg = make_agg(2)
        agg._target_dead["old:443"] = time.time() - 1
        fake_sock = socket.socket()
        try:
            with mock.patch("multilink.core.proxy._open", return_value=(fake_sock, "")):
                link, sock, err = agg._connect("old", 443, "", "old:443")
            self.assertIsNotNone(sock, "过期后应重新尝试并成功")
            self.assertNotIn("old:443", agg._target_dead, "成功后必须清除失败记忆")
        finally:
            fake_sock.close()
        self.assertGreater(TARGET_DEAD_TTL, 5)


class IfAliveTest(unittest.TestCase):
    def test_p5_if_alive(self):
        """P5：拔掉的接口 / 不存在的索引必须判死。"""
        self.assertFalse(net.if_alive(9999), "不存在的 ifindex 应判死")
        online = [a for a in net.list_adapters(False) if a.up and a.ip and a.speed_mbps]
        self.assertTrue(online, "本机应至少有一块在线网卡")
        for a in online[:3]:
            self.assertTrue(net.if_alive(a.ifindex), f"{a.name} if#{a.ifindex} 应判活")


class DeadInterfaceSkipTest(unittest.TestCase):
    def test_p5_connect_skips_dead_interface(self):
        """P5：接口已消失的链路不应被尝试（直接跳过，不浪费超时）。"""
        agg = make_agg(2)
        agg.links[0].ifindex = 9999          # 不存在
        tried: list[str] = []

        def fake_open(host, port, local_ip, timeout, ifindex=0):
            tried.append(local_ip)
            return socket.socket(), ""

        with mock.patch("multilink.core.proxy._open", side_effect=fake_open), \
             mock.patch.object(agg, "pick_link", return_value=agg.links[0]):
            link, sock, err = agg._connect("a.com", 443, "", "a.com:443")
        try:
            self.assertIsNotNone(sock)
            self.assertEqual(agg.links[0].state, "down", "死接口应被标记 down")
            self.assertNotIn("10.0.0.1", tried, "死接口不应被尝试连接")
        finally:
            if sock:
                sock.close()

class AddrStaleTest(unittest.TestCase):
    """OPT-21：本机地址失效（WSAEADDRNOTAVAIL）不是链路故障，不得计数/熔断。"""

    def test_open_reports_addr_stale(self):
        from multilink.core import proxy
        sock = mock.MagicMock()
        sock.bind.side_effect = OSError(10049, "invalid address")
        with mock.patch.object(proxy.socket, "socket", return_value=sock):
            s, err = proxy._open("example.com", 443, "10.0.0.9", 1.0, 46)
        self.assertIsNone(s)
        self.assertTrue(err.startswith("ADDRSTALE"), f"实际 {err!r}")
        sock.close.assert_called()

    def test_addr_stale_not_counted(self):
        agg = make_agg(2)
        link = agg.links[0]
        before = link.fail_count
        with mock.patch("multilink.core.proxy._open",
                        return_value=(None, "ADDRSTALE: 本机地址 1.1.1.1 已失效，需刷新接口")):
            agg._connect("h", 443, "", "h:443")
        self.assertEqual(link.fail_count, before, "地址失效不得计入链路失败")
        self.assertEqual(link.state, "down", "地址失效应把链路标下，等接口刷新")

    def test_other_error_still_counted(self):
        """对照组：普通超时仍要计失败（避免把 OPT-21 写成"永不计数"）。"""
        agg = make_agg(1)          # 单链路：避免"两条都失败"被判目标不可达而抵消计数
        link = agg.links[0]
        before = link.fail_count
        with mock.patch("multilink.core.proxy._open", return_value=(None, "TimeoutError: timed out")):
            agg._connect("h2", 443, "", "h2:443")
        self.assertEqual(link.fail_count, before + 1, "普通超时必须计失败")

class LinkIdUniquenessTest(unittest.TestCase):
    """链路 id 必须唯一：`_rr` 以 id 为键，撞车会让加权轮询退化成只走一条。

    实测现场：先用 [以太网, WLAN] 建好 id=[1,2]；手机插上后 adapters 顺序变成
    [以太网, 手机, WLAN] → 手机新建拿到 2、WLAN 复用保持 2 → id=[1,2,2]，
    于是 60 条连接全被分到同一条链路。
    """

    def _mk(self, base, name, ip, ifindex):
        import copy
        a = copy.copy(base)
        a.name, a.ip, a.ifindex = name, ip, ifindex
        return a

    def test_id_unique_after_adapter_reorder(self):
        import copy, tempfile
        sys.path.insert(0, str(ROOT / "src"))
        from multilink.core import net
        from multilink.core.config import Config
        from multilink.core.engine import Engine

        ads = [x for x in net.list_adapters(False)
               if x.speed_mbps and x.up and x.ip and "Loopback" not in x.name]
        if not ads:
            self.skipTest("本机无可用网卡")
        base = ads[0]
        a1 = self._mk(base, "TA", "10.9.0.1", 901)
        a2 = self._mk(base, "TB", "10.9.0.2", 902)
        a3 = self._mk(base, "TC", "10.9.0.3", 903)

        cfg = Config(Path(tempfile.mkdtemp(prefix="ml_idt_")) / "config.json")
        cfg.set("mode", "proxy"); cfg.set("ui.demo", False)
        eng = Engine(cfg, demo=False)

        eng._adapters = [a1, a2]; eng._apply_adapters()
        first = {ln.identity: ln.id for ln in eng._links}
        # 新增一条并改变顺序（模拟手机插上）
        eng._adapters = [a1, a3, a2]; eng._apply_adapters()
        ids = [ln.id for ln in eng._links]
        self.assertEqual(len(ids), len(set(ids)), f"id 冲突：{[(ln.id, ln.name) for ln in eng._links]}")
        # 复用的链路 id 不能变（_rr 与 _fail_events 依赖它）
        for ln in eng._links:
            if ln.identity in first:
                self.assertEqual(ln.id, first[ln.identity], f"{ln.name} 的 id 被改了")



if __name__ == "__main__":
    unittest.main(verbosity=2)


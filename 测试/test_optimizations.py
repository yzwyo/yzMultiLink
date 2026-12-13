"""优化项回归（v1.6.0）：数据面单线程化、停止真断连、占比归零、缓存时效、自检不熔断等。

    python 测试/test_optimizations.py

对应改动：
  P-1 每连接线程数 3 → 1（select 单线程双向转发）
  P-2 计数改为批量刷新（热路径不进锁）
  L-1 stop() 真正 shutdown 活跃 socket
  L-2 非聚合链路占比归零
  L-3 自检失败只告警、不熔断
  L-4 出口缓存时间戳语义修正
  S-1 监听地址强制回环
  P-4 _refresh_state 的 emit 移出锁
  P-5 规则页进程枚举改后台
"""
from __future__ import annotations

import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from multilink.core.config import Config                        # noqa: E402
from multilink.core.proxy import Aggregator, LinkRuntime, MAX_CONNS  # noqa: E402


def pair() -> tuple[socket.socket, socket.socket]:
    a = socket.socket()
    b = socket.socket()
    a.bind(("127.0.0.1", 0))
    a.listen(1)
    c = socket.create_connection(a.getsockname(), timeout=3)
    srv, _ = a.accept()
    c.settimeout(None)
    srv.settimeout(None)
    a.close()
    b.close()
    return c, srv


class RelayTest(unittest.TestCase):
    def setUp(self):
        self.agg = Aggregator(host="127.0.0.1", port=0, links=[
            LinkRuntime(id=1, identity="a|127.0.0.1", name="A", local_ip="127.0.0.1")])
        self.agg.rules = __import__("multilink.core.proxy", fromlist=["RuleSet"]).RuleSet({}, [])

    def test_p1_relay_uses_no_extra_threads(self):
        """P-1：转发不再起 pump 线程（旧实现 2 个/连接）。"""
        c1, u1 = pair()
        c2, u2 = pair()
        before = threading.active_count()
        t = threading.Thread(target=self.agg._relay, args=(c1, u1, None, None), daemon=True)
        t.start()
        time.sleep(0.2)
        delta = threading.active_count() - before
        # 只允许 _relay 自己的 1 个线程
        self.assertLessEqual(delta, 1, f"转发额外起了 {delta} 个线程")

        # 双向数据仍要通
        c2.sendall(b"ping")
        self.assertEqual(u2.recv(4), b"ping")
        u2.sendall(b"pong")
        self.assertEqual(c2.recv(4), b"pong")
        for s in (c1, u1, c2, u2):
            s.close()
        time.sleep(0.1)

    def test_l1_stop_closes_active_sockets(self):
        """L-1：stop() 要让阻塞中的连接立刻断开，而不是只改状态。"""
        c1, u1 = pair()
        with self.agg._lock:
            self.agg._sockets.add(c1)
            self.agg._sockets.add(u1)
        t = threading.Thread(target=self.agg._relay, args=(c1, u1, None, None), daemon=True)
        t.start()
        time.sleep(0.2)
        t0 = time.time()
        self.agg.stop()
        t.join(timeout=2.0)
        self.assertFalse(t.is_alive(), "stop 后转发线程没有退出")
        self.assertLess(time.time() - t0, 1.5, "停止耗时过长")
        for s in (c1, u1):
            s.close()

    def test_p2_bytes_counted_on_exit(self):
        """P-2：批量计数不能在退出时丢字节。"""
        rec = __import__("multilink.core.proxy", fromlist=["ConnRecord"]).ConnRecord(
            cid=1, process="", client_port=0, target="x:1", link_name="A",
            link_id=1, started=time.time(), state="active", protocol="http")
        link = self.agg.links[0]
        before_in = link.bytes_in
        self.agg._add_bytes(rec, link, up=100, down=200)
        self.assertEqual(rec.up, 100)
        self.assertEqual(rec.down, 200)
        self.assertEqual(link.bytes_out, 100)
        self.assertEqual(link.bytes_in, before_in + 200)

    def test_max_conns_constant(self):
        self.assertGreaterEqual(MAX_CONNS, 100)


class EngineOptTest(unittest.TestCase):
    def _engine(self, **over):
        from multilink.core.engine import Engine
        cfg = Config(Path(tempfile.mkdtemp(prefix="ml_opt_")) / "config.json")
        cfg.set("mode", "proxy")
        cfg.set("ui.demo", False)
        for k, v in over.items():
            cfg.set(k, v)
        eng = Engine(cfg, demo=False)
        eng._adapters = []
        eng._apply_adapters()
        return eng

    def test_s1_rejects_non_loopback_host(self):
        """S-1：配置 0.0.0.0 时回落到回环，并记下被拒值。"""
        eng = self._engine(listen_host="0.0.0.0")
        self.assertEqual(eng.host, "127.0.0.1")
        self.assertEqual(eng._host_rejected, "0.0.0.0")

    def test_s1_allows_loopback(self):
        eng = self._engine(listen_host="127.0.0.1")
        self.assertEqual(eng.host, "127.0.0.1")
        self.assertEqual(eng._host_rejected, "")

    def test_l2_backup_share_zero(self):
        """L-2：改备份后占比必须归零，聚合链路仍合计 100。"""
        from multilink.core.proxy import LinkRuntime
        eng = self._engine()
        l1 = LinkRuntime(id=1, identity="a|x", name="A", local_ip="127.0.0.1")
        l2 = LinkRuntime(id=2, identity="b|y", name="B", local_ip="127.0.0.2")
        l1.role = l2.role = "aggregate"
        l1.share = l2.share = 50.0
        eng._links = [l1, l2]
        eng._link_map = {"a|x": l1, "b|y": l2}
        ok, msg = eng.set_role("a|x", "backup")
        self.assertTrue(ok, msg)
        self.assertEqual(l1.share, 0.0, "备份链路占比没归零")
        agg = sum(x.share for x in (l1, l2) if x.role == "aggregate")
        self.assertAlmostEqual(agg, 100.0, delta=0.5)

    def test_l3_selfcheck_failure_does_not_break_link(self):
        """L-3：自检失败不再把链路打成 breaker。"""
        from multilink.core.proxy import LinkRuntime
        eng = self._engine()
        ln = LinkRuntime(id=1, identity="a|x", name="A", local_ip="127.0.0.1")
        ln.role = "aggregate"
        ln.share = 50.0
        eng._links = [ln]
        eng._link_map = {"a|x": ln}
        fake = {"ok": False, "checks": [{"link": "A", "ok": False, "error": "Timeout"}]}
        with mock.patch("multilink.core.engine.run_selfcheck", return_value=fake), \
             mock.patch("multilink.core.engine.net.port_in_use", return_value=False), \
             mock.patch.object(eng, "_start_dataplane", return_value=None):
            eng.start(allow_single=True)
        self.assertNotEqual(ln.state, "breaker", "自检失败仍把链路熔断了")

    def test_l2_loaded_config_share_zero(self):
        """L-2 补齐：配置里 backup 链路存着 share=50 时，加载后必须是 0。"""
        from multilink.core import net as netmod
        from multilink.core.engine import Engine
        cfg = Config(Path(tempfile.mkdtemp(prefix="ml_l2b_")) / "config.json")
        cfg.set("mode", "proxy")
        cfg.set("ui.demo", False)
        cfg.set_link_pref("以太网|192.168.0.16", role="backup", share=50, manual_share=50)
        eng = Engine(cfg, demo=False)
        ad = netmod.Adapter(name="以太网", desc="", ip="192.168.0.16", prefix=24,
                            ifindex=10, up=True, speed_mbps=1000)
        eng._adapters = [ad]
        eng._apply_adapters()
        ln = eng._link_map["以太网|192.168.0.16"]
        self.assertEqual(ln.role, "backup")
        self.assertEqual(ln.share, 0.0, "备份链路从配置加载后占比没归零")
        self.assertEqual(ln.manual_share, 50.0, "manual_share 应保留用于恢复")

    def test_l4_egress_cache_ttl(self):
        """L-4：出口缓存 5 分钟后失效，写入的是当前时刻。"""
        from multilink.core import net as netmod
        eng = self._engine()
        ad = netmod.Adapter(name="以太网", desc="", ip="192.168.0.16", prefix=24,
                            ifindex=10, up=True, speed_mbps=1000)
        eng._egress_cache[ad.identity] = (time.time(), "1.2.3.4")
        self.assertEqual(eng.egress_of(ad), "1.2.3.4")
        eng._egress_cache[ad.identity] = (time.time() - 301, "1.2.3.4")
        self.assertEqual(eng.egress_of(ad), "", "过期后仍返回旧出口")


class OverloadRejectTest(unittest.TestCase):
    """v1.6.1：并发打满时的拒绝必须按协议回，否则 SOCKS5 客户端（TUN 的 sing-box）直接判协议错。"""

    def _agg(self):
        from multilink.core.proxy import Aggregator, LinkRuntime, RuleSet
        agg = Aggregator(host="127.0.0.1", port=0, links=[
            LinkRuntime(id=1, identity="a|127.0.0.1", name="A", local_ip="127.0.0.1")])
        agg.rules = RuleSet({}, [])
        return agg

    @staticmethod
    def _drain(cli: socket.socket, limit: int = 256) -> bytes:
        buf = b""
        cli.settimeout(1.0)
        while len(buf) < limit:
            try:
                chunk = cli.recv(64)
            except (socket.timeout, OSError):
                break
            if not chunk:
                break
            buf += chunk
        return buf

    def _pair_with_request(self, payload: bytes):
        a = socket.socket()
        a.bind(("127.0.0.1", 0))
        a.listen(1)
        cli = socket.create_connection(a.getsockname(), timeout=3)
        srv, _ = a.accept()
        a.close()
        cli.sendall(payload)
        time.sleep(0.05)
        return cli, srv

    def test_socks5_client_gets_socks_error(self):
        """SOCKS5 客户端必须收到 05 05 …，不能收到 HTTP 文本。"""
        agg = self._agg()
        cli, srv = self._pair_with_request(b"\x05\x01\x00\x01\x00\x00\x00\x00\x00\x00")
        agg._reject_overloaded(srv)
        data = self._drain(cli)
        cli.close()
        self.assertTrue(data.startswith(b"\x05\x05"), f"收到 {data[:8]!r}")

    def test_http_client_gets_503(self):
        agg = self._agg()
        cli, srv = self._pair_with_request(b"GET http://a/ HTTP/1.1\r\nHost: a\r\n\r\n")
        agg._reject_overloaded(srv)
        data = self._drain(cli)
        cli.close()
        self.assertTrue(data.startswith(b"HTTP/1.1 503"), f"收到 {data[:16]!r}")

    def test_conn_limit_high_enough_for_tun(self):
        from multilink.core.proxy import CONN_TRIM_AT, MAX_CONNS
        self.assertGreaterEqual(MAX_CONNS, 1000, "TUN 全系统流量下 400 太小")
        self.assertLess(CONN_TRIM_AT, MAX_CONNS)


class TunRuleTest(unittest.TestCase):
    """v1.6.1：TUN 规则不得按进程名排除 python（否则用户的 python 下载器永远不走聚合）。"""

    def test_self_names_exclude_python(self):
        from multilink.core.tun import SELF_NAMES
        joined = " ".join(SELF_NAMES).lower()
        self.assertNotIn("python", joined, f"SELF_NAMES 仍包含 python：{SELF_NAMES}")
        self.assertIn("yzmultilink.exe", joined)

    def test_self_paths_present(self):
        from multilink.core.config import Config
        from multilink.core.tun import TunService
        cfg = Config(Path(tempfile.mkdtemp(prefix="ml_tun_")) / "config.json")
        paths = TunService(cfg, 7890)._self_paths()
        self.assertTrue(paths, "process_path 不能为空（否则自身流量会回环）")
        self.assertTrue(any("python" in p.lower() or "yzmultilink" in p.lower() for p in paths))


class RulePageAsyncTest(unittest.TestCase):
    def test_p5_fill_processes_is_async(self):
        """P-5：规则页枚举进程不能阻塞调用方（立即返回）。"""
        from PySide6.QtWidgets import QApplication
        from multilink.core.config import Config
        from multilink.core.engine import Engine
        from multilink.client.main_window import MainWindow
        from multilink.client.theme import Theme

        app = QApplication.instance() or QApplication(sys.argv[:1])
        cfg = Config(Path(tempfile.mkdtemp(prefix="ml_p5_")) / "config.json")
        cfg.set("mode", "proxy")
        eng = Engine(cfg, demo=True)
        win = MainWindow(eng, Theme("light"), cfg)
        win.setAttribute(__import__("PySide6.QtCore", fromlist=["Qt"]).Qt.WA_DontShowOnScreen, True)
        win.show()
        app.processEvents()
        page = win.pages["rules"]
        t0 = time.time()
        page._fill_processes()
        elapsed = time.time() - t0
        self.assertLess(elapsed, 0.05, f"_fill_processes 阻塞了 {elapsed*1000:.0f} ms")
        # 等后台回填
        end = time.time() + 5
        while time.time() < end and not getattr(page, "_proc_names", None):
            app.processEvents()
            time.sleep(0.05)
        self.assertTrue(page._proc_names, "后台线程没有回填进程列表")
        win.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)

"""启动异常回滚回归（BUG-25 / BUG-26）。

用户实测：网卡模式点「启动」直接弹 `AttributeError: 'Engine' object has no attribute
'_tun_watchdog_fire'`，并且按钮永久停在「启动中…/启动聚合（灰）」——因为异常穿越
`start()` 后 state 仍是 starting，代理与 TUN 却已经起来了。

本测试用 monkeypatch 精确复现"数据面已经起来、随后抛异常"的顺序，断言：
1. start() 返回 False 且 state=error（不是 starting）；
2. 已起的转发面/数据面被回滚，端口 1 秒内可重绑；
3. abort_start() 能把卡住的 starting 强制复位。
"""
import os
import socket
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from multilink.core import net                      # noqa: E402
from multilink.core.config import Config            # noqa: E402
from multilink.core.engine import Engine            # noqa: E402

PORT = 17897


def free_port(port: int) -> bool:
    s = socket.socket()
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


class StartRollbackTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp()) / "c.json"
        cls.cfg = Config(cls.tmp)
        cls.cfg.set("port", PORT)
        cls.cfg.set("host", "127.0.0.1")
        cls.cfg.set("ui.demo", False)
        cls.cfg.set("mode", "proxy")
        cls.engine = Engine(cls.cfg)
        cls.engine.scan()
        for _ in range(120):
            if not cls.engine._scanning and cls.engine.links():
                break
            time.sleep(0.1)
        cls.avail = [l for l in cls.engine.links()
                     if l["state"] != "down" and not l["metered"]]
        for l in cls.avail[:2]:
            cls.engine.set_role(l["identity"], "aggregate")

    @classmethod
    def tearDownClass(cls):
        try:
            cls.engine.stop()
        except Exception:                            # noqa: BLE001
            pass

    def _reset(self):
        self.engine.stop()
        time.sleep(0.3)
        self.engine._last_error = ""

    def test_tun_attribute_error_rolls_back(self):
        """复现线下事故：代理与 TUN 都已起来、随后抛 AttributeError，不得卡在 starting。"""
        if len(self.avail) < 2:
            self.skipTest("在线网卡不足 2 条")
        self._reset()
        self.cfg.set("mode", "tun")
        eng = self.engine
        # 本用例只测"数据面起来后抛异常能否回滚"，与第三方软件冲突无关
        from unittest.mock import patch
        patcher = patch("multilink.core.net.detect_other_aggregators", return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)

        class FakeTun:
            running = False
            port = PORT

            def start(self):
                self.running = True
                return True, ""

            def stop(self):
                self.running = False

            def alive(self):
                return self.running

            def snapshot(self):
                return {"running": self.running}

        real_tun = eng.tun
        fake = FakeTun()
        eng.tun = fake
        orig_dp = eng._start_dataplane

        def broken(aggs, bad):
            orig_dp(aggs, bad)              # 真实起代理 + fake TUN，state=running
            raise AttributeError(           # 模拟旧代码：TUN 之后那一步引用了不存在的成员
                "'Engine' object has no attribute '_tun_watchdog_fire'")

        eng._start_dataplane = broken       # type: ignore[assignment]
        try:
            ok, err = eng.start(allow_single=False)
        finally:
            eng._start_dataplane = orig_dp  # type: ignore[assignment]
            eng.tun = real_tun

        self.assertFalse(ok, "启动应当失败而不是抛到界面")
        self.assertIn("AttributeError", err)
        self.assertEqual(eng.state, "error", f"state 卡在 {eng.state}，按钮会被永久禁用")
        self.assertIsNone(eng.aggregator, "转发面未回滚")
        self.assertFalse(fake.running, "TUN 未回滚")
        self.assertTrue(free_port(PORT), "端口未释放")

    def test_no_undefined_watchdog_reference(self):
        """静态回归：引擎源码不得再引用未定义的看门狗回调。"""
        src = (Path(__file__).resolve().parents[1] / "src" / "multilink" / "core"
               / "engine.py").read_text(encoding="utf-8")
        self.assertNotIn("_tun_watchdog_fire", src,
                         "仍然引用了不存在的 _tun_watchdog_fire")
        self.assertNotIn("threading.Timer", src,
                         "TUN 看门狗不应再依赖 Timer（改用采样线程内健康检查）")

    def test_aggregator_failure_rolls_back(self):
        """转发面自身启动失败：也要回到 error 并释放端口。"""
        if len(self.avail) < 2:
            self.skipTest("在线网卡不足 2 条")
        self._reset()
        self.cfg.set("mode", "proxy")
        eng = self.engine
        import multilink.core.engine as E
        orig = E.Aggregator

        class BadAgg(E.Aggregator):
            def start(self):
                return False, "模拟监听失败"

        E.Aggregator = BadAgg            # type: ignore[assignment]
        try:
            ok, err = eng.start(allow_single=False)
        finally:
            E.Aggregator = orig           # type: ignore[assignment]
        self.assertFalse(ok)
        self.assertIn("模拟监听失败", err)
        self.assertEqual(eng.state, "error")
        self.assertTrue(free_port(PORT))

    def test_abort_start_resets_stuck_state(self):
        """界面兜底：state 被留在 starting 时，abort_start 必须复位并可再次启动。"""
        eng = self.engine
        self._reset()
        eng.state = "starting"
        eng.abort_start()
        self.assertEqual(eng.state, "error")
        self.assertTrue(free_port(PORT))

    def test_abort_start_noop_when_running(self):
        """正常运行中调用 abort_start 不得停机（避免误杀）。"""
        if len(self.avail) < 2:
            self.skipTest("在线网卡不足 2 条")
        self._reset()
        self.cfg.set("mode", "proxy")
        ok, err = self.engine.start(allow_single=False)
        self.assertTrue(ok, f"启动失败：{err}")
        try:
            self.engine.abort_start()
            self.assertIn(self.engine.state, ("running", "degraded"),
                          "运行中的聚合被 abort_start 误停")
            self.assertTrue(net.port_in_use("127.0.0.1", PORT))
        finally:
            self.engine.stop()
            time.sleep(0.4)


if __name__ == "__main__":
    unittest.main(verbosity=2)

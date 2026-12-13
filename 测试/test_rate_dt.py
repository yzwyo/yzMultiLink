"""BUG-41 回归：速率必须按真实采样间隔换算，读不到计数必须清零。

旧实现把「两次采样之间的增量」直接当「每秒字节」，采样循环一旦被阻塞调用
拖到 2~3 秒，速率就虚高 2~3 倍（用户实测：Steam 33 MB/s，界面 100.55 MB/s）。

运行：python 测试/test_rate_dt.py
"""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from multilink.core import engine as engine_mod, net          # noqa: E402
from multilink.core.proxy import Aggregator, LinkRuntime      # noqa: E402


class SampleDtTest(unittest.TestCase):
    def _agg(self) -> Aggregator:
        agg = Aggregator.__new__(Aggregator)
        agg.links = []
        agg._lock = __import__("threading").RLock()
        agg._conns = {}
        return agg

    def test_link_rate_divides_by_dt(self) -> None:
        agg = self._agg()
        ln = LinkRuntime(id=1, identity="测试|127.0.0.1", name="测试", local_ip="127.0.0.1", ifindex=1)
        ln.bytes_in, ln.bytes_out = 0, 0
        ln._prev_in, ln._prev_out = 0, 0
        agg.links = [ln]
        ln.bytes_in += 6_000_000            # 6 MB
        agg.sample(2.0)                     # 跨了 2 秒
        self.assertAlmostEqual(ln.rate_in, 3_000_000.0, delta=1.0)

    def test_rate_not_inflated_when_dt_long(self) -> None:
        agg = self._agg()
        ln = LinkRuntime(id=1, identity="测试|127.0.0.1", name="测试", local_ip="127.0.0.1", ifindex=1)
        ln._prev_in = ln._prev_out = 0
        agg.links = [ln]
        ln.bytes_in = 9_000_000
        agg.sample(3.0)
        # 旧实现会得到 9 MB/s（3 倍虚高），新实现应为 3 MB/s
        self.assertAlmostEqual(ln.rate_in, 3_000_000.0, delta=1.0)

    def test_default_dt_keeps_one_second(self) -> None:
        agg = self._agg()
        ln = LinkRuntime(id=1, identity="测试|127.0.0.1", name="测试", local_ip="127.0.0.1", ifindex=1)
        ln._prev_in = ln._prev_out = 0
        agg.links = [ln]
        ln.bytes_in = 5_000_000
        agg.sample()
        self.assertAlmostEqual(ln.rate_in, 5_000_000.0, delta=1.0)


class SampleNicTest(unittest.TestCase):
    def _engine(self) -> engine_mod.Engine:
        eng = engine_mod.Engine.__new__(engine_mod.Engine)
        eng._lock = __import__("threading").RLock()
        eng._demo = False
        ln = LinkRuntime(id=1, identity="测试|127.0.0.1", name="测试", local_ip="127.0.0.1", ifindex=99)
        ln.nic_ready = False
        eng._links = [ln]
        return eng

    def test_nic_rate_divides_by_dt(self) -> None:
        eng = self._engine()
        ln = eng._links[0]
        with mock.patch.object(net, "interface_counters", return_value={99: (1000, 100)}):
            eng._sample_nic(time.time(), 1.0)          # 建立基线
        with mock.patch.object(net, "interface_counters", return_value={99: (7_001_000, 100)}):
            eng._sample_nic(time.time(), 2.0)          # 7 MB / 2 s
        self.assertAlmostEqual(ln.nic_rate_in, 3_500_000.0, delta=1.0)

    def test_missing_counter_resets_rate(self) -> None:
        eng = self._engine()
        ln = eng._links[0]
        with mock.patch.object(net, "interface_counters", return_value={99: (1000, 100)}):
            eng._sample_nic(time.time(), 1.0)
        with mock.patch.object(net, "interface_counters", return_value={99: (2_001_000, 100)}):
            eng._sample_nic(time.time(), 1.0)
        self.assertGreater(ln.nic_rate_in, 0)
        with mock.patch.object(net, "interface_counters", return_value={}):   # 网卡消失
            eng._sample_nic(time.time(), 1.0)
        self.assertEqual(ln.nic_rate_in, 0.0)          # 必须清零，不能冻结
        self.assertFalse(ln.nic_ready)                 # 回来时重新取基线


if __name__ == "__main__":
    unittest.main(verbosity=2)

"""网卡系统计数器回归（BUG-23：界面只看代理字节，系统有流量时仍显示 0）。

覆盖：
  NIC-C1 GetIfEntry 能取到在线网卡的计数
  NIC-C2 32 位计数器回绕增量正确
  NIC-C3 引擎快照带 nic_rate_in / nic_total_in，且与"聚合转发"分开
运行：python 测试/test_net_counters.py
"""
from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from multilink.core import net                                      # noqa: E402
from multilink.core.config import Config                            # noqa: E402
from multilink.core.engine import Engine                           # noqa: E402


class CountersTest(unittest.TestCase):
    def test_NIC_C1_reads_online_adapters(self):
        ups = [a for a in net.list_adapters() if a.up and a.ip]
        if not ups:
            self.skipTest("本机没有在线网卡")
        counters = net.interface_counters([a.ifindex for a in ups])
        self.assertTrue(counters, "未能读取任何网卡计数器")
        for a in ups:
            if a.ifindex in counters:
                total_in, total_out = counters[a.ifindex]
                self.assertIsInstance(total_in, int)
                self.assertGreaterEqual(total_out, 0)

    def test_NIC_C2_wrap_safe_delta(self):
        wrap = 2 ** 32
        self.assertEqual(net.counter_delta(wrap - 3, wrap - 5), 2)
        self.assertEqual(net.counter_delta(5, wrap - 3), 8, "回绕增量计算错误")
        self.assertEqual(net.counter_delta(100, 100), 0)
        self.assertEqual(net.counter_delta(wrap - 1, 0), wrap - 1)

    def test_NIC_C3_snapshot_fields(self):
        cfg = Config(Path(tempfile.mkdtemp()) / "c.json")
        cfg.set("ui.demo", True)          # 只为快速拿到链路对象，字段结构一致
        eng = Engine(cfg)
        eng.scan()
        for _ in range(60):
            if not eng._scanning and eng.links():
                break
            time.sleep(0.1)
        eng.start(allow_single=True)
        time.sleep(1.3)
        snap = eng.snapshot()
        try:
            self.assertIn("nic_total_in", snap)
            self.assertIn("nic_rate_in", snap["links"][0])
            self.assertIn("nic_rate_out", snap["links"][0])
            # 两个口径必须分开：网卡吞吐与聚合转发是不同字段
            self.assertIsNot(snap["nic_total_in"], snap["total_in"])
        finally:
            eng.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)

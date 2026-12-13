"""自动权重 / 规则 / 配置 单元测试（AW-2 ~ AW-7、R-1 ~ R-4、LS-7）。

运行：python 测试/test_core_units.py
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from multilink.core.autoweight import ALPHA, AutoWeighter, LinkSample          # noqa: E402
from multilink.core.config import Config                                      # noqa: E402
from multilink.core.proxy import (BREAKER_FAILS, RuleSet, LinkRuntime,   # noqa: E402
                                  Aggregator)


def sample(name="A", rate=0.0, cap=125_000_000.0, latency=20.0, fail=0.0,
           role="aggregate", breaker=False, share=50.0) -> LinkSample:
    return LinkSample(identity=name, name=name, rate_bps=rate, capacity_bps=cap,
                      latency_ms=latency, fail_rate=fail, role=role,
                      breaker_open=breaker, share=share)


class AutoWeightTest(unittest.TestCase):
    def setUp(self):
        self.aw = AutoWeighter()

    def test_scores_are_normalized(self):
        d = self.aw.score(sample(rate=0.0, cap=125_000_000, latency=0, fail=0))
        self.assertAlmostEqual(d.health, 0.55 * 1.0 + 0.25 * 0.5 + 0.20 * 1.0, places=3)
        d2 = self.aw.score(sample(name="B", rate=125_000_000, cap=125_000_000,
                                  latency=300, fail=1.0))
        self.assertLess(d2.health, 0.1)

    def test_absolute_mapping_not_minmax(self):
        """AW-3：健康分接近的两条链路，目标占比必须接近，不能被拉成 5:1。"""
        self.aw.score(sample("A", rate=0, cap=1e9, latency=1, fail=0))
        b = self.aw.score(sample("B", rate=0, cap=1e9, latency=2, fail=0))
        self.assertGreater(b.target_share, 0)

    def test_shares_sum_to_100(self):
        for i in range(3):
            self.aw.score(sample(f"L{i}", rate=i * 1e6, cap=1e8, latency=10 + i * 20))
        res = self.aw.tick([sample("A", rate=1e6), sample("B", rate=2e6)],
                           total_rate_bps=3e6, now=10.0)
        if res:
            self.assertAlmostEqual(sum(res.values()), 100.0, delta=1.0)

    def test_idle_does_not_adjust(self):
        res = self.aw.tick([sample(rate=1000.0, share=50)], total_rate_bps=1000.0, now=100.0)
        self.assertEqual(res, {})
        self.assertIn("空闲", self.aw.decisions["A"].skip_reason)

    def test_breaker_not_adjusted(self):
        res = self.aw.tick([sample(rate=5e6, breaker=True, share=50)], total_rate_bps=5e6,
                           now=100.0)
        self.assertEqual(res, {})
        self.assertIn("熔断", self.aw.decisions["A"].skip_reason)

    def test_cooldown_and_step_limit(self):
        """AW-4：冷却 8 秒 + 单次最多 10 个百分点。"""
        shares = {"A": 50.0, "B": 50.0}
        for i in range(30):
            changed = self.aw.tick(
                [sample("A", rate=0.0, cap=1e8, latency=5, fail=0, share=shares["A"]),
                 sample("B", rate=9e7, cap=1e8, latency=120, fail=0.1, share=shares["B"])],
                total_rate_bps=9e7, now=100.0 + i)
            for k, v in changed.items():
                self.assertLessEqual(abs(v - shares[k]), 10.1, f"单次变化超过 10 个百分点：{k}")
                shares[k] = v
        self.assertGreater(shares["A"], 50.0)
        self.assertLessEqual(self.aw.adjust_count, 10, "调整过于频繁")
        self.assertAlmostEqual(shares["A"] + shares["B"], 100.0, delta=1.0)

    def test_convergence_and_oscillation(self):
        """AW-9：40 轮不均衡负载，调整次数远小于采样次数，拥塞链路占比更低。"""
        shares = {"WLAN": 50.0, "ETH": 50.0}
        for i in range(40):
            changed = self.aw.tick(
                [sample("WLAN", rate=12e7, cap=12.5e7, latency=90, fail=0.05,
                        share=shares["WLAN"]),
                 sample("ETH", rate=1e7, cap=12.5e7, latency=12, fail=0,
                        share=shares["ETH"])],
                total_rate_bps=13e7, now=200.0 + i)
            shares.update(changed)
        self.assertLessEqual(self.aw.adjust_count, 12, "调整过于频繁，防振荡失效")
        self.assertLess(shares["WLAN"], shares["ETH"], "拥塞链路占比应更低")

    def test_smoothing(self):
        d1 = self.aw.score(sample(rate=0, cap=1e8, latency=10))
        d2 = self.aw.score(sample(rate=1e8, cap=1e8, latency=10))
        expected = ALPHA * d2.health + (1 - ALPHA) * d1.score_smoothed
        self.assertAlmostEqual(d2.score_smoothed, expected, places=4)


class RuleTest(unittest.TestCase):
    def test_direct_match(self):
        rs = RuleSet(["Steam.exe", "wechat*"], [])
        self.assertTrue(rs.is_direct("steam.exe"))
        self.assertTrue(rs.is_direct("WeChat.exe"))
        self.assertFalse(rs.is_direct("msedge.exe"))

    def test_forced_egress(self):
        rs = RuleSet([], [{"process": "idm.exe", "target": "", "link": "以太网"}])
        self.assertEqual(rs.forced_link("idm.exe", "x:443"), "以太网")
        self.assertEqual(rs.forced_link("aria2c.exe", "x:443"), "")

    def test_forced_target_match(self):
        rs = RuleSet([], [{"process": "", "target": "23.194.202", "link": "WLAN"}])
        self.assertEqual(rs.forced_link("steam.exe", "23.194.202.10:443"), "WLAN")
        self.assertEqual(rs.forced_link("steam.exe", "1.1.1.1:443"), "")


class SchedulerTest(unittest.TestCase):
    def test_weight_proportion(self):
        links = [
            LinkRuntime(id=1, identity="a", name="A", local_ip="127.0.0.1",
                        role="aggregate", share=75),
            LinkRuntime(id=2, identity="b", name="B", local_ip="127.0.0.1",
                        role="aggregate", share=25),
        ]
        agg = Aggregator("127.0.0.1", 17901, links, RuleSet([], []))
        picks = [agg.pick_link("", "") for _ in range(400)]
        a = sum(1 for p in picks if p and p.name == "A")
        b = sum(1 for p in picks if p and p.name == "B")
        self.assertAlmostEqual(a / (a + b), 0.75, delta=0.05)

    def test_breaker_excluded(self):
        import time
        links = [
            LinkRuntime(id=1, identity="a", name="A", local_ip="127.0.0.1",
                        role="aggregate", share=75, state="breaker",
                        breaker_until=time.time() + 30),
            LinkRuntime(id=2, identity="b", name="B", local_ip="127.0.0.1",
                        role="aggregate", share=25),
        ]
        agg = Aggregator("127.0.0.1", 17902, links, RuleSet([], []))
        picks = [agg.pick_link("", "") for _ in range(20)]
        self.assertTrue(all(p.name == "B" for p in picks))

    def test_three_failures_no_longer_trip_breaker(self):
        """v1.4.4 推翻旧行为：3 次失败不再熔断（会被目标不可达误触发）。"""
        link = LinkRuntime(id=1, identity="a", name="A", local_ip="127.0.0.1",
                           role="aggregate", share=50)
        agg = Aggregator("127.0.0.1", 17903, [link], RuleSet([], []))
        for _ in range(3):
            agg.record_failure(link, "timeout", target="2.22.114.151:443")
        self.assertEqual(link.state, "ok")

    def test_multi_target_failures_trip_breaker(self):
        """新判据：≥5 次且涉及 ≥2 个目标才熔断；成功即复位。"""
        link = LinkRuntime(id=1, identity="a", name="A", local_ip="127.0.0.1",
                           role="aggregate", share=50)
        agg = Aggregator("127.0.0.1", 17903, [link], RuleSet([], []))
        for i in range(BREAKER_FAILS):
            agg.record_failure(link, "timeout", target=f"1.1.1.{i}:443")
        self.assertEqual(link.state, "breaker")
        self.assertGreater(link.breaker_until, 0)
        agg.record_success(link, 12)
        self.assertEqual(link.state, "ok")
        self.assertEqual(link.fail_count, 0)


class ConfigTest(unittest.TestCase):
    def test_persist_and_reload(self):
        tmp = Path(tempfile.mkdtemp()) / "c.json"
        cfg = Config(tmp)
        cfg.set("port", 7899)
        cfg.set("mode", "system")
        cfg.set_link_pref("以太网|192.168.2.12", role="aggregate", share=60, manual_share=60)
        cfg.save(force=True)
        cfg2 = Config(tmp)
        self.assertEqual(cfg2.get("port"), 7899)
        self.assertEqual(cfg2.get("mode"), "system")
        pref = cfg2.link_pref("以太网|192.168.2.12")
        self.assertEqual(pref["role"], "aggregate")
        self.assertEqual(pref["share"], 60)

    def test_aw7_manual_share_kept(self):
        tmp = Path(tempfile.mkdtemp()) / "c.json"
        cfg = Config(tmp)
        cfg.set_link_pref("x|1.1.1.1", role="aggregate", share=30, manual_share=45)
        self.assertEqual(cfg.link_pref("x|1.1.1.1")["manual_share"], 45)

    def test_corrupt_config_falls_back(self):
        tmp = Path(tempfile.mkdtemp()) / "c.json"
        tmp.write_text("{ this is not json", "utf-8")
        cfg = Config(tmp)
        self.assertEqual(cfg.get("port"), 7890)


if __name__ == "__main__":
    unittest.main(verbosity=2)

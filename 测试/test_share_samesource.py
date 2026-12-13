"""占比（百分比）、同源聚合、网卡数量、运行目录 的回归测试。

v1.4 新增：
  WT-1 占比合计恒为 100%
  WT-2 手动改一条，其余按比例吃掉剩余
  WT-3 均分：每条在线聚合网卡相同百分比
  SA-1 同源默认只允许一条；开启后允许同时参与并标注共享出口
  SA-2 关闭同源聚合同源链路退回备份
  NIC-1 列数：1/2/3/4/5+ 自适应，不限制数量
  RD-1 运行目录在程序同级 run/ 下
运行：python 测试/test_share_samesource.py
"""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from multilink.core.config import Config, app_dir, config_path, log_dir           # noqa: E402
from multilink.core.engine import Engine                                          # noqa: E402
from multilink.core.tun import component_state                                    # noqa: E402
from multilink.client.pages import columns_for                                    # noqa: E402

import tempfile                                                                   # noqa: E402


def wait_scan(engine: Engine, timeout: float = 8.0) -> None:
    end = time.time() + timeout
    while time.time() < end:
        if not engine._scanning and engine.links():
            return
        time.sleep(0.1)
    raise AssertionError("扫描超时")


class ShareTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cfg = Config(Path(tempfile.mkdtemp()) / "config.json")
        cls.cfg.set("ui.demo", True)
        cls.engine = Engine(cls.cfg)
        cls.engine.scan()
        wait_scan(cls.engine)
        # 演示数据：以太网 / WLAN 为聚合，以太网2 与以太网共用出口
        cls.a = cls.engine.links()[0]["identity"]
        cls.b = cls.engine.links()[1]["identity"]

    def tearDown(self):
        for link in self.engine.links():
            if link["role"] == "aggregate":
                self.engine.set_role(link["identity"], "unused")
        self.engine.stop()

    def _aggs(self):
        return [l for l in self.engine.links() if l["role"] == "aggregate"]

    def _sum(self):
        return round(sum(float(l["share"]) for l in self._aggs()), 1)

    def test_WT1_default_equal_and_100(self):
        for ident in (self.a, self.b):
            self.engine.set_role(ident, "aggregate")
        self.engine.equalize_shares()
        aggs = self._aggs()
        self.assertEqual(len(aggs), 2)
        self.assertAlmostEqual(self._sum(), 100.0, delta=0.5)
        self.assertAlmostEqual(float(aggs[0]["share"]), 50.0, delta=1.0)
        self.assertAlmostEqual(float(aggs[1]["share"]), 50.0, delta=1.0)

    def test_WT2_manual_share_redistributes(self):
        for ident in (self.a, self.b):
            self.engine.set_role(ident, "aggregate")
        self.engine.equalize_shares()
        ok, err = self.engine.set_share(self.a, 70)
        self.assertTrue(ok, err)
        a = next(l for l in self._aggs() if l["identity"] == self.a)
        b = next(l for l in self._aggs() if l["identity"] == self.b)
        self.assertAlmostEqual(float(a["share"]), 70.0, delta=1.0)
        self.assertAlmostEqual(float(b["share"]), 30.0, delta=1.0)
        self.assertAlmostEqual(self._sum(), 100.0, delta=0.5)

    def test_WT3_three_links_equal(self):
        self.engine.set_allow_shared_egress(True)
        for link in self.engine.links():
            if link["state"] != "down" and not link["metered"]:
                self.engine.set_role(link["identity"], "aggregate")
        self.engine.equalize_shares()
        aggs = self._aggs()
        self.assertGreaterEqual(len(aggs), 3)
        self.assertAlmostEqual(self._sum(), 100.0, delta=1.0)
        vals = [float(l["share"]) for l in aggs]
        self.assertLessEqual(max(vals) - min(vals), 2.0, f"均分不均：{vals}")
        self.engine.set_allow_shared_egress(False)

    def test_SA1_allow_shared_keeps_both(self):
        self.engine.set_allow_shared_egress(False)
        self.engine.equalize_shares()
        shared_ident = next(l["identity"] for l in self.engine.links() if l.get("same_peer"))
        ok, err = self.engine.set_role(shared_ident, "aggregate")
        self.assertFalse(ok, "未开启同源聚合时不应允许同源同时参与")
        self.assertIn("同源", err)

        ok, _ = self.engine.set_allow_shared_egress(True)
        self.assertTrue(ok)
        for link in self.engine.links():
            if link["state"] != "down" and not link["metered"]:
                self.engine.set_role(link["identity"], "aggregate")
        shared = [l for l in self._aggs() if l.get("shared")]
        self.assertTrue(shared, "开启后应有链路被标记为共享出口")
        self.assertAlmostEqual(self._sum(), 100.0, delta=1.0)

    def test_SA2_disable_demotes(self):
        self.engine.set_allow_shared_egress(True)
        for link in self.engine.links():
            if link["state"] != "down" and not link["metered"]:
                self.engine.set_role(link["identity"], "aggregate")
        self.engine.set_allow_shared_egress(False)
        groups = self.engine.shared_groups()
        for egress, names in groups.items():
            roles = {l["name"]: l["role"] for l in self.engine.links() if l["name"] in names}
            self.assertLessEqual(sum(1 for r in roles.values() if r == "aggregate"), 1,
                                 f"关闭同源后仍有多个聚合：{roles}")


class PersistShareTest(unittest.TestCase):
    """角色变更后落盘的占比必须是规整后的值（BUG-20：出现过 100/50）。"""

    def test_role_change_persists_even_shares(self):
        tmp = Path(tempfile.mkdtemp()) / "c.json"
        cfg = Config(tmp)
        eng = Engine(cfg)
        eng.scan()
        for _ in range(100):
            if not eng._scanning and eng.links():
                break
            time.sleep(0.1)
        avail = [l for l in eng.links() if l["state"] != "down" and not l["metered"]]
        if len(avail) < 2:
            self.skipTest("本机在线网卡不足 2 条")
        ids = [l["identity"] for l in avail[:2]]
        for ident in ids:
            eng.set_role(ident, "aggregate")
        reloaded = Config(tmp)
        shares = [reloaded.link_pref(i)["share"] for i in ids]
        roles = [reloaded.link_pref(i)["role"] for i in ids]
        self.assertEqual(roles, ["aggregate", "aggregate"])
        self.assertEqual(sum(shares), 100, f"落盘占比合计应为 100，实际 {shares}")
        self.assertLessEqual(max(shares) - min(shares), 1, f"应均分，实际 {shares}")
        eng.stop()


class NicCountTest(unittest.TestCase):
    def test_columns_adaptive(self):
        self.assertEqual(columns_for(1), 1)
        self.assertEqual(columns_for(2), 2)
        self.assertEqual(columns_for(3), 3)
        self.assertEqual(columns_for(4), 2)
        for n in (5, 6, 7, 9, 13):
            self.assertEqual(columns_for(n), 3, f"{n} 条链路应三列并可滚动")


class RunDirTest(unittest.TestCase):
    def test_run_dir_next_to_exe(self):
        root_hint = ROOT.resolve()
        d = app_dir().resolve()
        self.assertEqual(d.name, "run", f"运行目录应为 run/，实际 {d}")
        if getattr(sys, "frozen", False):
            self.assertEqual(d.parent, Path(sys.executable).resolve().parent)
        else:
            self.assertEqual(d.parent, root_hint, "源码运行时 run/ 应在项目根")
        self.assertTrue(str(config_path()).endswith("run\\config.json")
                        or str(config_path()).endswith("run/config.json"))
        self.assertTrue(log_dir().is_dir())


class TunCapabilityTest(unittest.TestCase):
    def test_state_has_actionable_reasons(self):
        cfg = Config(Path(tempfile.mkdtemp()) / "c.json")
        st = component_state(cfg)
        self.assertIn("reasons", st)
        self.assertIn("admin", st)
        if not st["component_ok"]:
            self.assertTrue(any("sing-box" in r for r in st["reasons"]))
        if not st["admin"]:
            self.assertTrue(any("管理员" in r for r in st["reasons"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)

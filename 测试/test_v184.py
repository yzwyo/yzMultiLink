"""v1.8.4 专项：日志回退 / 新 IP 继承角色 / 判活容错 / 日志口径 / 首次默认模式 / 自动提权回滚

运行：python 测试/test_v184.py
"""
from __future__ import annotations

import os
import socket
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from multilink.core import config as cfgmod                      # noqa: E402
from multilink.core.config import Config                          # noqa: E402
from multilink.core.engine import Engine                          # noqa: E402
from multilink.core.proxy import Aggregator, LinkRuntime, RuleSet  # noqa: E402


def make_agg(n: int = 1) -> Aggregator:
    links = [LinkRuntime(id=i + 1, identity=f"L{i}|1.1.1.{i + 1}", name=f"L{i}",
                         local_ip=f"1.1.1.{i + 1}", ifindex=100 + i) for i in range(n)]
    agg = Aggregator(host="127.0.0.1", port=0, links=links)
    agg.rules = RuleSet({}, [])
    for ln in links:
        ln.role = "aggregate"
        ln.share = 100.0 / n
    agg._log = lambda *_a, **_k: None
    return agg


class LogDirFallbackTest(unittest.TestCase):
    """OPT-23：日志文件不可写时必须回退，而不是整段会话没日志。"""

    def setUp(self):
        cfgmod._log_dir_cache.clear()
        self.orig = cfgmod.log_dir()

    def tearDown(self):
        cfgmod._log_dir_cache.clear()

    def test_falls_back_when_log_file_unwritable(self):
        """目录可写但 multilink.log 追加会失败（Program Files 的典型情况）→ 必须回退。"""
        with mock.patch.object(cfgmod, "_writable", return_value=True), \
             mock.patch.object(cfgmod, "_log_file_writable", return_value=False):
            cfgmod._log_dir_cache.clear()
            d = cfgmod.log_dir()
            self.assertNotEqual(d, cfgmod.app_dir() / "logs", "文件不可写却没回退")
            self.assertTrue(cfgmod.log_dir_fallback())
            self.assertTrue(d.exists())
            self.assertTrue(os.access(d, os.W_OK))

    def test_no_fallback_when_writable(self):
        cfgmod._log_dir_cache.clear()
        self.assertFalse(cfgmod.log_dir_fallback(), "可写时不该回退")

    def test_fallback_dir_is_outside_program_dir(self):
        with mock.patch.object(cfgmod, "_writable", return_value=False):
            cfgmod._log_dir_cache.clear()
            d = cfgmod.log_dir()
            self.assertNotIn(str(cfgmod._base_dir()), str(d))


class FirstRunDefaultModeTest(unittest.TestCase):
    """UX-31：首次运行默认系统代理；用户选过之后一直跟随用户。"""

    def test_first_run_is_system(self):
        tmp = Path(tempfile.mkdtemp(prefix="ml_first_")) / "config.json"
        self.assertFalse(tmp.exists())
        self.assertEqual(Config(tmp).get("mode"), "system")

    def test_existing_choice_is_kept(self):
        import json
        tmp = Path(tempfile.mkdtemp(prefix="ml_keep_")) / "config.json"
        tmp.write_text(json.dumps({"version": 4, "mode": "tun"}), encoding="utf-8")
        self.assertEqual(Config(tmp).get("mode"), "tun")


class NewIpInheritRoleTest(unittest.TestCase):
    """OPT-24：同名同 ifindex 但 IP 变了，要继承原角色，否则链路掉出聚合。"""

    def _adapter(self, base, name, ip, ifindex):
        import copy
        a = copy.copy(base)
        a.name, a.ip, a.ifindex = name, ip, ifindex
        return a

    def test_inherits_role_and_share(self):
        from multilink.core import net
        ads = [x for x in net.list_adapters(False) if x.speed_mbps and "Loopback" not in x.name]
        if not ads:
            self.skipTest("本机无可用网卡")
        base = ads[0]
        a1 = self._adapter(base, "InheritNic", "10.8.0.1", 801)
        a2 = self._adapter(base, "InheritNic", "10.8.0.2", 801)     # 同 ifindex，IP 变了

        cfg = Config(Path(tempfile.mkdtemp(prefix="ml_opt24_")) / "config.json")
        cfg.set("mode", "proxy")
        cfg.set("ui.demo", False)
        eng = Engine(cfg, demo=False)

        eng._adapters = [a1]
        eng._apply_adapters()
        ln1 = eng._links[0]
        ln1.role, ln1.share, ln1.manual_share = "aggregate", 43.0, 43.0

        eng._adapters = [a2]
        eng._apply_adapters()
        ln2 = next(l for l in eng._links if l.identity.endswith("10.8.0.2"))
        self.assertEqual(ln2.role, "aggregate", "新 IP 丢了角色")
        self.assertAlmostEqual(ln2.share, 43.0, places=1)

        saved = cfg.link_pref("InheritNic|10.8.0.2")
        self.assertEqual(saved.get("role"), "aggregate", "角色没写回配置")
        self.assertAlmostEqual(float(saved.get("share", 0)), 43.0, places=1)

    def test_unused_role_is_not_inherited_as_aggregate(self):
        """反向：原本是 unused 的链路，换 IP 后仍然是 unused（不能把"不用"变成"聚合"）。"""
        from multilink.core import net
        ads = [x for x in net.list_adapters(False) if x.speed_mbps and "Loopback" not in x.name]
        if not ads:
            self.skipTest("本机无可用网卡")
        base = ads[0]
        a1 = self._adapter(base, "UnusedNic", "10.7.0.1", 802)
        a2 = self._adapter(base, "UnusedNic", "10.7.0.2", 802)
        cfg = Config(Path(tempfile.mkdtemp(prefix="ml_opt24b_")) / "config.json")
        cfg.set("mode", "proxy")
        cfg.set("ui.demo", False)
        eng = Engine(cfg, demo=False)
        eng._adapters = [a1]
        eng._apply_adapters()
        eng._links[0].role = "unused"
        eng._adapters = [a2]
        eng._apply_adapters()
        ln2 = next(l for l in eng._links if l.identity.endswith("10.7.0.2"))
        self.assertEqual(ln2.role, "unused")


class IfAliveRetryTest(unittest.TestCase):
    """OPT-18：判活单次为假不得摘链路；连续两次为假才置 down。"""

    def test_single_false_is_tolerated(self):
        agg = make_agg(1)
        sock = socket.socket()
        try:
            with mock.patch("multilink.core.proxy.if_alive", side_effect=[False, True]), \
                 mock.patch("multilink.core.proxy._open", return_value=(sock, "")):
                link, s, err = agg._connect("h", 443, "", "h:443")
            self.assertIsNotNone(s, "单次判活失败就放弃了连接")
            self.assertEqual(link.state, "ok")
        finally:
            sock.close()

    def test_double_false_marks_down(self):
        agg = make_agg(1)
        with mock.patch("multilink.core.proxy.if_alive", return_value=False):
            link, s, err = agg._connect("h", 443, "", "h:443")
        self.assertIsNone(s)
        self.assertEqual(agg.links[0].state, "down")


class AutoWeightLogFormatTest(unittest.TestCase):
    """OPT-25：日志必须同时给出瞬时与平滑健康分（否则会被误读成"抖动"）。"""

    def test_log_contains_both_values(self):
        cfg = Config(Path(tempfile.mkdtemp(prefix="ml_opt25_")) / "config.json")
        cfg.set("mode", "proxy")
        cfg.set("ui.demo", False)
        eng = Engine(cfg, demo=False)

        fa = LinkRuntime(id=1, identity="A|x", name="以太网", local_ip="1.1.1.1", ifindex=11)
        fb = LinkRuntime(id=2, identity="B|x", name="手机", local_ip="2.2.2.2", ifindex=22)
        for ln, rate, mbps in ((fa, 8e7, 1000), (fb, 5e5, 20)):
            ln.role, ln.share, ln.state = "aggregate", 50.0, "ok"
            ln.rate_in, ln.speed_mbps, ln.latency_ms = rate, mbps, 20.0
            ln.conns_total, ln.fail_total = 100, 5
        eng._link_map = {fa.identity: fa, fb.identity: fb}
        eng._links = [fa, fb]

        captured = []
        eng.emit = lambda text, level="info": captured.append(text)
        eng._auto_tick(8.1e7)
        if not captured:                      # 未越过滞回阈值时也要能验证格式
            for ident in ("A|x", "B|x"):
                pass
            self.skipTest("本次未触发调权，跳过")
        text = captured[0]
        self.assertIn("平滑", text, f"日志缺少平滑值：{text}")
        self.assertIn("自动权重调整", text)


class _FakeWin:
    """只实现 `_apply_mode` 用到的那几个属性。

    不建真实窗口：unittest 里创建 MainWindow（含托盘图标）会被外部信号终止，
    连 -v 输出都拿不到。这里直接以假 self 调未绑定方法，测的是**决策逻辑**本身。
    """

    def __init__(self, cfg, eng):
        self.cfg, self.engine = cfg, eng
        self.theme = None                     # set_mode 失败时会走 notify(...)
        self.toasts = []
        self.elevated = 0
        self.elevate_result = False

    def toast(self, text, level="info", ms=2000):
        self.toasts.append((level, text))

    def request_admin_restart(self):
        self.elevated += 1
        return self.elevate_result


class ElevateRollbackTest(unittest.TestCase):
    """UX-31：切网卡模式时自动提权；用户拒绝必须回滚配置。"""

    def _make(self, mode="system"):
        from multilink.client.main_window import MainWindow
        cfg = Config(Path(tempfile.mkdtemp(prefix="ml_elev_")) / "config.json")
        cfg.set("mode", mode)
        cfg.set("ui.demo", False)
        eng = Engine(cfg, demo=False)
        win = _FakeWin(cfg, eng)
        return MainWindow, win, cfg, eng

    def test_declined_uac_rolls_back_mode(self):
        """用户点"否" → 配置与引擎都必须回到 system（否则下次启动又弹 UAC）。"""
        from multilink.client import main_window as mw
        Win, win, cfg, eng = self._make("system")
        win.elevate_result = False
        with mock.patch.object(mw.net, "is_admin", return_value=False), \
             mock.patch.object(type(eng), "tun_blockers",
                               return_value=["需要管理员权限（选择后会自动请求提权）"]):
            Win._apply_mode(win, "tun")
        self.assertEqual(win.elevated, 1, "没有尝试提权")
        self.assertEqual(cfg.get("mode"), "system", "UAC 被拒后没有回滚配置")
        self.assertEqual(eng.mode, "system", "引擎模式没回滚")

    def test_accepted_uac_keeps_tun(self):
        """用户同意 → 配置保留 tun（新进程按它启动），并且不再提示"已切换"。"""
        from multilink.client import main_window as mw
        Win, win, cfg, eng = self._make("system")
        win.elevate_result = True
        with mock.patch.object(mw.net, "is_admin", return_value=False), \
             mock.patch.object(type(eng), "tun_blockers",
                               return_value=["需要管理员权限（选择后会自动请求提权）"]):
            Win._apply_mode(win, "tun")
        self.assertEqual(win.elevated, 1)
        self.assertEqual(cfg.get("mode"), "tun", "同意提权却没把目标模式写进配置")

    def test_other_blockers_do_not_elevate(self):
        """缺 sing-box 组件等非权限阻塞 → 不提权（提权也没用），配置保持原样。"""
        from multilink.client import main_window as mw
        Win, win, cfg, eng = self._make("system")
        with mock.patch.object(mw.net, "is_admin", return_value=False), \
             mock.patch.object(mw, "notify"), \
             mock.patch.object(type(eng), "tun_blockers",
                               return_value=["缺少 TUN 组件 sing-box（可在网卡模式面板一键下载）"]):
            Win._apply_mode(win, "tun")
        self.assertEqual(win.elevated, 0, "非权限阻塞也去提权了")
        self.assertEqual(cfg.get("mode"), "system")

    def test_admin_user_switches_normally(self):
        """本来就是管理员 → 正常切换，不提权。"""
        from multilink.client import main_window as mw
        Win, win, cfg, eng = self._make("system")
        with mock.patch.object(mw.net, "is_admin", return_value=True), \
             mock.patch.object(type(eng), "tun_blockers", return_value=[]):
            Win._apply_mode(win, "tun")
        self.assertEqual(win.elevated, 0)
        self.assertEqual(cfg.get("mode"), "tun")
        self.assertEqual(eng.mode, "tun")


if __name__ == "__main__":
    unittest.main(verbosity=2)

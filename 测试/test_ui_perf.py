"""界面响应性能回归（PF-1 ~ PF-4 / T28）。

断言：五个页面单次刷新 < 50 ms；刷新路径不得调用网卡枚举（慢操作）。
运行：python 测试/test_ui_perf.py
"""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from PySide6.QtCore import Qt                              # noqa: E402
from PySide6.QtWidgets import QApplication                 # noqa: E402

from multilink.core.config import Config                   # noqa: E402
from multilink.core.engine import Engine                   # noqa: E402
from multilink.client.main_window import MainWindow        # noqa: E402
from multilink.client.theme import Theme                   # noqa: E402

THRESHOLD_MS = 50.0


class UIPerf(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])
        cls.cfg = Config()
        cls.cfg.set("ui.demo", True)          # 4 张卡片，验证多网卡布局
        cls.engine = Engine(cls.cfg)
        cls.win = MainWindow(cls.engine, Theme("light"), cls.cfg)
        cls.win.setAttribute(Qt.WA_DontShowOnScreen, True)
        cls.win.resize(1180, 760)
        cls.win.show()
        cls.engine.start(allow_single=True)
        for _ in range(20):
            cls.app.processEvents()
            time.sleep(0.05)

    @classmethod
    def tearDownClass(cls):
        cls.engine.stop()
        cls.win.close()

    def _time_page(self, key: str, rounds: int = 5) -> float:
        page = self.win.pages[key]
        snap = self.engine.snapshot()
        page.refresh(snap)                    # 预热
        self.app.processEvents()
        worst = 0.0
        for _ in range(rounds):
            t0 = time.perf_counter()
            page.refresh(self.engine.snapshot())
            self.app.processEvents()
            worst = max(worst, (time.perf_counter() - t0) * 1000)
        return worst

    def test_all_pages_fast(self):
        results = {}
        for key in ("aggregate", "connections", "health", "rules", "settings"):
            results[key] = self._time_page(key)
        print("\n各页刷新耗时(ms)：", {k: round(v, 2) for k, v in results.items()})
        for key, ms in results.items():
            self.assertLess(ms, THRESHOLD_MS, f"{key} 页刷新 {ms:.1f} ms 超过阈值")

    def test_no_adapter_enumeration_in_refresh(self):
        """PF-2：刷新路径出现网卡枚举即失败。"""
        calls = {"n": 0}
        import multilink.core.net as net_mod
        real = net_mod.list_adapters

        def spy(*a, **kw):
            calls["n"] += 1
            return real(*a, **kw)

        net_mod.list_adapters = spy
        try:
            for key in ("aggregate", "connections", "health", "rules", "settings"):
                self.win.pages[key].refresh(self.engine.snapshot())
            self.app.processEvents()
            self.assertEqual(calls["n"], 0, "刷新路径调用了网卡枚举")
        finally:
            net_mod.list_adapters = real

    def test_layout_not_clipped(self):
        """PF-5：4 张卡片全部可见且高度一致。"""
        page = self.win.pages["aggregate"]
        snap = self.engine.snapshot()
        page.refresh(snap)
        self.assertEqual(len(page._cards), 4)
        heights = {c.height() for c in page._cards.values()}
        self.assertEqual(len(heights), 1, f"卡片高度不一致：{heights}")
        self.assertGreaterEqual(min(heights), 120, "卡片被压缩")
        for card in page._cards.values():
            self.assertTrue(card.isVisible(), "卡片不可见")
            self.assertGreaterEqual(card.width(), 380, "卡片宽度被压缩")


if __name__ == "__main__":
    unittest.main(verbosity=2)

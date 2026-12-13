"""界面点击回归：启动按钮必须真的能启动/停止（BUG-19）。

背景：`QPushButton.clicked` 会附带 `checked=False`，直接连到带 `force=None`
默认参的槽会把 False 当成「停止」指令，导致点击毫无反应、日志里什么都没有。
本测试用 QTest 真点按钮，确保：
  1. 点击后引擎进入 starting → running（不再是空操作）；
  2. 按钮文案在启动中/停止中/停止聚合之间正确切换；
  3. 再点一次能正常停止，端口释放。

运行：python 测试/test_ui_click.py
"""
from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from PySide6.QtCore import Qt                                      # noqa: E402
from PySide6.QtTest import QTest                                    # noqa: E402
from PySide6.QtWidgets import QApplication                          # noqa: E402

from multilink.core import net                                      # noqa: E402
from multilink.core.config import Config                            # noqa: E402
from multilink.core.engine import Engine                           # noqa: E402
from multilink.client.main_window import MainWindow                 # noqa: E402
from multilink.client.theme import Theme                            # noqa: E402

PORT = 17896


def pump(app, seconds: float) -> None:
    end = time.time() + seconds
    while time.time() < end:
        app.processEvents()
        time.sleep(0.05)


class ClickStartTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])
        cls.cfg = Config(Path(tempfile.mkdtemp(prefix="ml_click_")) / "config.json")
        cls.cfg.set("mode", "proxy")      # 本测试只验证按钮链路，不涉及 TUN
        cls.cfg.set("port", PORT)
        cls.cfg.set("allow_single", True)
        cls.engine = Engine(cls.cfg)
        cls.win = MainWindow(cls.engine, Theme("light"), cls.cfg)
        cls.win.setAttribute(Qt.WA_DontShowOnScreen, True)
        cls.win.resize(1180, 760)
        cls.win.show()
        end = time.time() + 12
        while time.time() < end and (cls.engine._scanning or not cls.engine.links()):
            pump(cls.app, 0.2)
        for link in cls.engine.links():
            if link["state"] != "down" and not link["metered"]:
                cls.engine.set_role(link["identity"], "aggregate")
        pump(cls.app, 0.6)

    @classmethod
    def tearDownClass(cls):
        try:
            cls.engine.stop()
        finally:
            cls.win.close()

    def test_click_starts_and_stops(self):
        self.assertGreaterEqual(self.engine.snapshot()["selected"], 1, "没有可选链路")
        btn = self.win.start_btn
        self.assertEqual(btn.text(), "启动聚合")
        QTest.mouseClick(btn, Qt.LeftButton)
        pump(self.app, 0.3)
        # 点击必须产生动作：进入启动中，或已经跑起来
        self.assertTrue(self.win._busy == "start" or
                        self.engine.state in ("starting", "running", "degraded"),
                        f"点击后没有任何动作（state={self.engine.state}，busy={self.win._busy}）")

        end = time.time() + 25
        while time.time() < end:
            pump(self.app, 0.2)
            st = self.engine.state
            if st in ("running", "degraded", "error"):
                break
        st = self.engine.state
        self.assertIn(st, ("running", "degraded"), f"启动失败：{self.engine._last_error}")
        self.assertTrue(net.port_in_use("127.0.0.1", PORT), "端口 17896 未被监听")
        pump(self.app, 1.6)      # 等异步结果回到主线程、忙状态清掉
        self.assertIsNone(self.win._busy, "忙状态未清除")
        self.assertEqual(btn.text(), "停止聚合", "启动后按钮文案未切换")

        # 停止
        QTest.mouseClick(btn, Qt.LeftButton)
        end = time.time() + 15
        while time.time() < end:
            pump(self.app, 0.2)
            if self.engine.state == "stopped":
                break
        self.assertEqual(self.engine.state, "stopped")
        pump(self.app, 1.2)
        self.assertFalse(net.port_in_use("127.0.0.1", PORT), "停止后端口未释放")
        self.assertEqual(btn.text(), "启动聚合", "停止后按钮文案未恢复")

    def test_force_false_is_stop(self):
        """force=False 是"停止"语义：未运行时应当是安全空操作，不得报错。"""
        self.win._async_result = None
        self.win._busy = None
        self.engine.stop()
        pump(self.app, 0.8)
        before = self.engine.state
        self.win.on_start_stop(False)
        pump(self.app, 0.4)
        self.assertEqual(self.engine.state, before, "未运行时收到停止指令不应改变状态")
        self.assertIsNone(self.win._busy)


if __name__ == "__main__":
    unittest.main(verbosity=2)

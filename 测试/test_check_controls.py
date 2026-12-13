"""勾选控件回归（v1.4.8）：一次点击只能翻转一次。

背景（用户实测）：
  `MiniCheck` 是 QAbstractButton（checkable），点击时它自己已经调过
  `nextCheckState()`，而 `CheckRow._on_click` 又执行
  `setChecked(not isChecked())` → 翻转两次 = 净变化 0。
  表现：设置页「关闭窗口时最小化到托盘」「运行中二次确认」勾不上；
  聚合页「允许同源聚合」点一下就弹「已关闭同源聚合」。

运行：python 测试/test_check_controls.py
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from PySide6.QtCore import Qt                                          # noqa: E402
from PySide6.QtTest import QTest                                       # noqa: E402
from PySide6.QtWidgets import QApplication                             # noqa: E402

from multilink.client.theme import Theme                               # noqa: E402
from multilink.client.widgets import CheckRow                          # noqa: E402


def pump(app, seconds: float) -> None:
    end = time.time() + seconds
    while time.time() < end:
        app.processEvents()
        time.sleep(0.02)


class CheckRowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])
        cls.theme = Theme("light")

    def test_01_click_flips_once(self):
        row = CheckRow(self.theme, "允许同源聚合", "")
        seen = []
        row.toggled.connect(lambda v: seen.append(v))
        row.show()
        self.assertFalse(row.isChecked())
        row.box.click()
        self.assertTrue(row.isChecked(), "点击后方块必须变成选中（旧实现翻两次=没反应）")
        self.assertEqual(seen, [True], f"toggled 应只发一次且值为 True，实际 {seen}")
        row.close()

    def test_02_two_clicks_back_to_original(self):
        row = CheckRow(self.theme, "关闭窗口时最小化到托盘", "")
        seen = []
        row.toggled.connect(lambda v: seen.append(v))
        row.box.click()
        row.box.click()
        self.assertFalse(row.isChecked())
        self.assertEqual(seen, [True, False], seen)

    def test_03_label_click_works(self):
        """整行可点：点文字也算。"""
        row = CheckRow(self.theme, "运行中关闭窗口需二次确认", "")
        row.show()
        pump(self.app, 0.05)
        QTest.mouseClick(row, Qt.LeftButton, pos=row.rect().center())
        self.assertTrue(row.isChecked(), "点整行没反应")

    def test_04_programmatic_set_does_not_emit_user_toggle(self):
        """程序回填状态（blockSignals）不得反过来触发用户操作。"""
        row = CheckRow(self.theme, "x", "")
        seen = []
        row.toggled.connect(lambda v: seen.append(v))
        row.blockSignals(True)
        row.setChecked(True)
        row.blockSignals(False)
        self.assertEqual(seen, [])


class SettingsToggleTest(unittest.TestCase):
    """真实设置页：两个勾选项能改配置（用户截图点不动的那两个）。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])
        from multilink.core.config import Config
        from multilink.core.engine import Engine
        from multilink.client.main_window import MainWindow
        cls.cfg = Config(Path(tempfile.mkdtemp(prefix="ml_chk_")) / "config.json")
        cls.cfg.set("mode", "proxy")
        cls.cfg.set("settings.minimize_to_tray", True)
        cls.cfg.set("settings.close_confirm", True)
        cls.win = MainWindow(Engine(cls.cfg, demo=True), Theme("light"), cls.cfg)
        cls.win.setAttribute(Qt.WA_DontShowOnScreen, True)
        cls.win.show()
        cls.win.goto_page("settings")
        pump(cls.app, 1.2)
        cls.page = cls.win.pages["settings"]

    @classmethod
    def tearDownClass(cls):
        cls.win.close()

    def test_05_tray_toggle_saves(self):
        row = self.page.tray
        self.assertTrue(row.isChecked())
        row.box.click()
        pump(self.app, 0.2)
        self.assertFalse(row.isChecked(), "取消「最小化到托盘」没生效")
        self.assertFalse(bool(self.cfg.get("settings.minimize_to_tray")), "配置没写回")

    def test_06_close_confirm_toggle_saves(self):
        row = self.page.alert_confirm
        before = row.isChecked()
        row.box.click()
        pump(self.app, 0.2)
        self.assertNotEqual(row.isChecked(), before)
        self.assertEqual(bool(self.cfg.get("settings.close_confirm")), row.isChecked())

    def test_07_shared_egress_toggle_not_stuck(self):
        """聚合页「允许同源聚合」：点一次必须真的变成选中（用户实测点不动）。

        注意：这个控件的 toggled 会弹确认框（模态），测试里先 blockSignals，
        只验证控件本身不再"自己翻两次"。
        """
        self.win.timer.stop()          # 否则每秒 refresh 会把勾选状态回填掉
        self.win.goto_page("aggregate")
        pump(self.app, 0.3)
        page = self.win.pages["aggregate"]
        row = page.shared_chk
        before = row.isChecked()
        row.blockSignals(True)
        row.box.click()
        pump(self.app, 0.1)
        row.blockSignals(False)
        self.assertNotEqual(row.isChecked(), before, "点击后状态没变化（双重翻转还在）")


if __name__ == "__main__":
    unittest.main(verbosity=2)

"""进程选择器回归（v1.4.7）：搜索 / 通配 / 多选 / 主题配色 / 尺寸受限。

用户实测的三个缺陷：
  BUG-34 规则页每 10 秒重扫进程，旧实现重建 QMenu 会把用户刚输入的通配冲掉；
  UI-17 旧 QMenu 无搜索框，几百个进程时撑满整个屏幕并分多列（"太丑、太大"）；
  UI-18 旧下拉在系统深色模式下弹出列表黑底黑字（"白色 UI 出现黑色候选框"）。

运行：python 测试/test_process_picker.py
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
from PySide6.QtGui import QColor                                       # noqa: E402
from PySide6.QtWidgets import QApplication                             # noqa: E402

from multilink.client.pages import ProcessMultiPicker                  # noqa: E402
from multilink.client.theme import Theme                               # noqa: E402

NAMES = ["WeChatAppEx.exe", "WeChat.exe", "chrome.exe", "msedge.exe",
         "steam.exe", "Thunder.exe", "sing-box.exe", "explorer.exe"]


def pump(app, seconds: float) -> None:
    end = time.time() + seconds
    while time.time() < end:
        app.processEvents()
        time.sleep(0.02)


def make_picker(app, theme_name="light"):
    picker = ProcessMultiPicker(Theme(theme_name), "选择进程")
    picker.set_processes(NAMES)
    picker.show()
    pump(app, 0.05)
    pop = picker.open_popup()
    pump(app, 0.05)
    return picker, pop


class PickerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def setUp(self):
        self.picker, self.pop = make_picker(self.app)

    def tearDown(self):
        try:
            self.pop.close()
            self.picker.close()
            self.picker.deleteLater()
        except RuntimeError:
            pass
        pump(self.app, 0.02)

    # ---- 尺寸与外观 -------------------------------------------------
    def test_01_popup_is_compact(self):
        """弹层不得撑满屏幕：固定宽 348，总高远小于屏幕高度。"""
        scr_h = self.app.primaryScreen().availableGeometry().height() \
            if self.app.primaryScreen() else 1080
        self.assertEqual(self.pop.width(), 348)
        h = self.pop.sizeHint().height()
        self.assertLess(h, min(460, scr_h * 0.6), f"弹层过高：{h}px")

    def test_02_list_rows_are_compact(self):
        """列表行高 26px（旧 QMenu 一项就 30+ 且整屏高度）。"""
        self.assertGreater(self.pop.list.count(), 3)
        self.assertEqual(self.pop.list.item(0).sizeHint().height(), 26)

    def test_03_light_theme_not_black(self):
        """浅色主题下弹层必须是浅色（BUG：黑底黑字候选框）。"""
        img = self.pop.grab().toImage()
        px = img.pixelColor(img.width() // 2, img.height() // 2)
        self.assertGreater(px.lightness(), 150, f"弹层出现深色底：{px.name()}")

    def test_04_dark_theme_not_white(self):
        """深色主题下弹层是深色，且文字用主题前景色（不能白底黑字）。"""
        picker, pop = make_picker(self.app, "dark")
        try:
            img = pop.grab().toImage()
            px = img.pixelColor(img.width() // 2, img.height() // 2)
            self.assertLess(px.lightness(), 110, f"深色主题出现白底：{px.name()}")
            self.assertEqual(pop.search.text(), "")
        finally:
            pop.close()
            picker.close()

    # ---- 搜索 / 通配 ------------------------------------------------
    def test_05_search_filters(self):
        self.pop.search.setText("wechat")
        pump(self.app, 0.05)
        texts = [self.pop.list.item(i).data(Qt.UserRole) for i in range(self.pop.list.count())]
        self.assertTrue(texts, "搜索 wechat 没有任何结果")
        self.assertTrue(all("wechat" in t.lower() for t in texts), texts)
        self.assertEqual(len(texts), 2, texts)

    def test_06_wildcard_search_keeps_limit_row(self):
        """输入 wechat* 既有命中项，也能直接加通配规则。"""
        self.pop.search.setText("wechat*")
        pump(self.app, 0.05)
        labels = [self.pop.list.item(i).text() for i in range(self.pop.list.count())]
        self.assertTrue(any("WeChat" in t for t in labels), labels)
        self.assertTrue(any("用通配" in t for t in labels), labels)

    def test_07_no_match_offers_wildcard(self):
        self.pop.search.setText("zzz-no-such.exe")
        pump(self.app, 0.05)
        self.assertEqual(self.pop.list.count(), 1)
        item = self.pop.list.item(0)
        self.assertEqual(item.data(Qt.UserRole), "zzz-no-such.exe")
        self.assertTrue(item.data(Qt.UserRole + 1), "无匹配时应提供加通配项")

    # ---- 勾选 / 提交 ------------------------------------------------
    def test_08_click_toggles_and_counts(self):
        item = self.pop.list.item(0)
        name = item.data(Qt.UserRole)
        self.pop._on_clicked(item)
        self.assertIn(name, self.picker.selected())
        self.assertEqual(self.picker.text(), name)
        self.assertIn("已选 1", self.pop.count.text())

        item2 = self.pop.list.item(1)
        name2 = item2.data(Qt.UserRole)
        self.pop._on_clicked(item2)
        self.assertEqual(len(self.picker.selected()), 2)
        self.assertEqual(self.picker.text(), "已选 2 个进程")

        # 再点一次取消
        self.pop._on_clicked(self.pop.list.item(0))
        self.assertNotIn(name2, [])          # 占位，避免误用变量
        self.assertEqual(len(self.picker.selected()), 1)

    def test_09_enter_adds_wildcard(self):
        self.pop.search.setText("wechat*")
        pump(self.app, 0.05)
        self.pop._on_enter()
        pump(self.app, 0.05)
        self.assertIn("wechat*", self.picker.selected())
        self.assertEqual(self.pop.search.text(), "", "回车后搜索框应清空，继续下一次选择")

    def test_10_clear_empties_selection(self):
        self.pop._on_clicked(self.pop.list.item(0))
        self.assertTrue(self.picker.selected())
        self.pop._clear()
        self.assertEqual(self.picker.selected(), [])
        self.assertEqual(self.picker.text(), "选择进程")

    def test_11_rescan_keeps_custom_glob(self):
        """BUG-34：10 秒重扫进程时，用户输入的通配不能被冲掉。"""
        self.pop.search.setText("wechat*")
        self.pop._on_enter()
        self.assertIn("wechat*", self.picker.selected())
        # 模拟规则页 refresh → _fill_processes（进程列表变了）
        self.picker.set_processes(["chrome.exe", "notepad.exe"])
        self.assertIn("wechat*", self.picker.selected(), "重扫把用户的通配项冲掉了")
        self.picker.set_processes([])
        self.assertIn("wechat*", self.picker.selected())

    def test_12_selected_order_and_pool(self):
        """已选顺序按通配在前、进程在后，便于写进规则表。"""
        self.pop.search.setText("wechat*")
        self.pop._on_enter()
        self.pop.search.setText("")
        pump(self.app, 0.05)
        target = None
        for i in range(self.pop.list.count()):
            it = self.pop.list.item(i)
            if it.data(Qt.UserRole) != "wechat*":
                target = it
                break
        self.assertIsNotNone(target)
        self.pop._on_clicked(target)
        sel = self.picker.selected()
        self.assertEqual(sel[0], "wechat*", sel)
        self.assertEqual(len(sel), 2, sel)


class RulesFlowTest(unittest.TestCase):
    """规则页真实链路：勾选 → 点「添加」→ 名单出现 → 保存进配置。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])
        from multilink.core.config import Config
        from multilink.core.engine import Engine
        from multilink.client.main_window import MainWindow
        cls.cfg = Config(Path(tempfile.mkdtemp(prefix="ml_rules_")) / "config.json")
        cls.cfg.set("mode", "proxy")
        cls.engine = Engine(cls.cfg, demo=True)
        cls.win = MainWindow(cls.engine, Theme("light"), cls.cfg)
        cls.win.setAttribute(Qt.WA_DontShowOnScreen, True)
        cls.win.show()
        cls.win.goto_page("rules")
        pump(cls.app, 2.2)

    @classmethod
    def tearDownClass(cls):
        cls.win.close()

    def _btn(self, page, text):
        from PySide6.QtWidgets import QPushButton
        for b in page.findChildren(QPushButton):
            if b.text() == text:
                return b
        return None

    def test_15_add_button_compact(self):
        page = self.win.pages["rules"]
        btn = self._btn(page, "添加")
        self.assertIsNotNone(btn)
        self.assertLessEqual(btn.width(), 70, f"「添加」按钮仍被撑宽：{btn.width()}px")
        self.assertGreater(page.proc_input.width(), btn.width() * 2,
                           "进程选择框应为主控件，按钮只占小角")

    def test_16_add_and_save_rules(self):
        page = self.win.pages["rules"]
        page.proc_input.open_popup()
        pop = page.proc_input._popup
        pump(self.app, 0.05)
        self.assertGreater(pop.list.count(), 0, "进程列表为空，无法验证添加链路")
        target = pop.list.item(0).data(Qt.UserRole)
        pop._on_clicked(pop.list.item(0))
        pump(self.app, 0.05)
        from PySide6.QtTest import QTest
        QTest.mouseClick(self._btn(page, "添加"), Qt.LeftButton)
        pump(self.app, 0.1)
        names = [page.proc_list.item(i).text() for i in range(page.proc_list.count())]
        self.assertIn(target, names, names)

        QTest.mouseClick(self._btn(page, "保存并热更新"), Qt.LeftButton)
        pump(self.app, 0.3)
        saved = self.cfg.get("rules.direct_processes") or []
        self.assertIn(target, saved, saved)


class WindowChromeTest(unittest.TestCase):
    """标题不重复 + 窗口尺寸按屏幕收敛。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def test_13_fit_to_screen(self):
        from multilink import MIN_WINDOW
        from multilink.client.main_window import MainWindow
        w, h = MainWindow._fit_to_screen(3000, 2400)
        scr = self.app.primaryScreen()
        if scr is not None:
            geo = scr.availableGeometry()
            self.assertLessEqual(w, max(MIN_WINDOW[0], int(geo.width() * 0.92)))
            self.assertLessEqual(h, max(MIN_WINDOW[1], int(geo.height() * 0.84)))
            self.assertLess(h / w, 0.95, f"窗口仍被拉长：{w}x{h}")
        w2, h2 = MainWindow._fit_to_screen(600, 200)
        self.assertGreaterEqual(w2, MIN_WINDOW[0])
        self.assertGreaterEqual(h2, MIN_WINDOW[1])

    def test_14_legacy_window_migrates(self):
        """老配置的 1180×760 必须迁移成新默认，用户手动设的尺寸不动。"""
        from multilink import DEFAULT_WINDOW
        from multilink.client.main_window import LEGACY_WINDOW, MainWindow
        self.assertEqual(MainWindow._migrate_window(*LEGACY_WINDOW), DEFAULT_WINDOW)
        self.assertEqual(MainWindow._migrate_window(1300, 820), (1300, 820))
        self.assertEqual(MainWindow._migrate_window(1180, 800), (1180, 800))

    def test_15_window_title_single_signature(self):
        """标题里 yzwyo 只能出现一次（旧版被 DisplayName 拼成两遍）。"""
        from multilink.core.config import Config
        from multilink.core.engine import Engine
        from multilink.client.main_window import MainWindow
        cfg = Config(Path(tempfile.mkdtemp(prefix="ml_title_")) / "config.json")
        cfg.set("mode", "proxy")
        win = MainWindow(Engine(cfg, demo=True), Theme("light"), cfg)
        win.setAttribute(Qt.WA_DontShowOnScreen, True)
        try:
            self.assertEqual(win.windowTitle().count("yzwyo"), 1, win.windowTitle())
            self.assertEqual(win.windowTitle().count("yzMultiLink"), 1, win.windowTitle())
            self.assertIn("多链路聚合", win.windowTitle())
        finally:
            win.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)

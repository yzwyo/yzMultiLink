"""深色主题切换回归（BUG-22）：必须不崩溃、不丢页面。

背景：主题下拉框的 currentIndexChanged 里同步重建整个界面，会销毁正在发信号的
sender（设置页/下拉框），Qt 在信号返回时访问已释放对象 → 进程直接闪退。
修复方式是 QTimer.singleShot(0, ...) 推迟重建 + `_rebuilding` 互斥。
硬崩溃（段错误）无法在主进程内捕获，因此本测试用**子进程**执行切换并检查退出码。

运行：python 测试/test_theme_switch.py
"""
from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CHILD = Path(__file__).resolve()

CHILD_CODE = r'''
import sys, tempfile, time
from pathlib import Path
sys.path.insert(0, r"{root}\src")
from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication
from multilink.core.config import Config
from multilink.core.engine import Engine
from multilink.client.main_window import MainWindow
from multilink.client.theme import Theme

app = QApplication(sys.argv[:1])
app.setFont(QFont("Microsoft YaHei UI", 9))
cfg = Config(Path(tempfile.mkdtemp(prefix="ml_theme_")) / "config.json")
cfg.set("mode", "proxy")              # 主题测试不需要 TUN，避免被冲突检测阻断
cfg.set("port", 17894)
cfg.set("allow_single", True)
engine = Engine(cfg)
win = MainWindow(engine, Theme("light"), cfg)
win.setAttribute(Qt.WA_DontShowOnScreen, True)
win.resize(1180, 760)
win.show()


def pump(sec=1.0):
    end = time.time() + sec
    while time.time() < end:
        app.processEvents()
        time.sleep(0.03)


# 等扫描
end = time.time() + 12
while time.time() < end and (engine._scanning or not engine.links()):
    pump(0.2)
win.goto_page("settings")
pump(0.4)
print("READY", flush=True)

# 运行状态下切主题（用户实际路径：设置页下拉框）
for link in engine.links():
    if link["state"] != "down" and not link["metered"]:
        engine.set_role(link["identity"], "aggregate")
pump(0.3)
ok, err = engine.start(allow_single=True)
print("START", ok, err.splitlines()[0] if err else "", flush=True)
pump(2.0)

win.goto_page("settings")
pump(0.4)
win.pages["settings"].theme_box.setCurrentIndex(1)   # 深色
pump(2.0)
assert win.theme.name == "dark", win.theme.name
assert len(win.pages) == 5
print("DARK_OK", flush=True)

win.pages["settings"].theme_box.setCurrentIndex(0)   # 浅色
pump(2.0)
assert win.theme.name == "light", win.theme.name
print("LIGHT_OK", flush=True)

# 再切系统主题（走另一条分支）
win.pages["settings"].theme_box.setCurrentIndex(2)
pump(2.0)
print("SYSTEM_OK", win.theme.name, flush=True)

engine.stop()
pump(0.5)
print("DONE", flush=True)
'''


class ThemeSwitchTest(unittest.TestCase):
    def test_switch_theme_via_combobox_does_not_crash(self):
        code = CHILD_CODE.format(root=str(ROOT))
        cp = subprocess.run([sys.executable, "-c", code],
                            capture_output=True, text=True, timeout=120)
        out = (cp.stdout or "") + (cp.stderr or "")
        self.assertEqual(cp.returncode, 0, f"子进程异常退出（疑似崩溃）:\n{out[-1500:]}")
        for marker in ("READY", "START True", "DARK_OK", "LIGHT_OK", "SYSTEM_OK", "DONE"):
            self.assertIn(marker, out, f"缺少标记 {marker}:\n{out[-1200:]}")


if __name__ == "__main__":
    unittest.main(verbosity=2)

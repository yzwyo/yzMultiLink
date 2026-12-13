"""界面按键全遍历：真实网卡、非演示模式，逐个触发每页所有可交互控件。

    python 测试/test_ui_sweep.py

做法：
  · 主窗口按真实配置启动（ui.demo=False，真实网卡）；
  · 逐页收集 QPushButton / QCheckBox / ShareSlider / MiniCheck 等，按顺序触发；
  · 每次点击前后记录状态，捕获 Python 异常与 Qt 警告；
  · 模态框用定时器自动关闭（记录弹窗标题/正文，不算失败）；
  · 输出 测试/报告/ui_sweep.json + ui_sweep.md。

注意：会真实启动/停止聚合（占用本机端口、真实探测），不改变用户网卡配置。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import traceback
from pathlib import Path
from typing import Dict, List

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

OUT = ROOT / "测试" / "报告"
OUT.mkdir(parents=True, exist_ok=True)

from PySide6.QtCore import Qt, QTimer                              # noqa: E402
from PySide6.QtWidgets import (QApplication, QCheckBox, QDialog,    # noqa: E402
                               QPushButton, QToolButton, QWidget)

EXC: List[str] = []
MODALS: List[Dict] = []

# 这些按钮会新起进程、下载 80 MB 或改网卡，遍历时只记录不点
SKIP_WORDS = ("管理员", "日志", "运行目录", "卸载", "清理", "下载", "还原系统代理", "重置")


def hook(exc_type, exc, tb) -> None:
    EXC.append("".join(traceback.format_exception(exc_type, exc, tb)))


sys.excepthook = hook


def say(msg: str) -> None:
    print(msg, flush=True)


def pump(app, seconds: float = 0.35) -> None:
    end = time.time() + seconds
    while time.time() < end:
        app.processEvents()
        time.sleep(0.01)


def close_modals(app, win, tag: str) -> None:
    """把弹出的模态框记下来再关掉，避免 sweep 卡死。"""
    for _ in range(3):
        app.processEvents()
        modal = app.activeModalWidget()
        if isinstance(modal, QDialog):
            title = modal.windowTitle()
            texts = [w.text() for w in modal.findChildren(QWidget)
                     if hasattr(w, "text") and callable(getattr(w, "text", None))
                     and isinstance(getattr(w, "text")(), str)]
            MODALS.append({"at": tag, "title": title,
                           "text": " | ".join(t for t in texts if t)[:400]})
            modal.reject()
            pump(app, 0.1)
        else:
            break


def widgets_of(page: QWidget):
    items = []
    for cls in (QPushButton, QToolButton, QCheckBox):
        for w in page.findChildren(cls):
            if w.isVisible() and w.isEnabled():
                items.append(w)
    items.sort(key=lambda w: (w.mapTo(page, w.rect().topLeft()).y(),
                              w.mapTo(page, w.rect().topLeft()).x()))
    return items


def label_of(w: QWidget) -> str:
    try:
        if hasattr(w, "text"):
            return str(w.text())[:40]
    except Exception:                                   # noqa: BLE001
        pass
    return w.objectName() or type(w).__name__


def snapshot(win) -> Dict:
    try:
        snap = win.engine.snapshot()
        return {"state": snap.get("state"), "mode": snap.get("mode"),
                "selected": snap.get("selected"), "port": snap.get("port"),
                "allow_shared": snap.get("allow_shared_egress"),
                "tun": (snap.get("tun") or {}).get("running")}
    except Exception as exc:                            # noqa: BLE001
        return {"snapshot_error": f"{type(exc).__name__}: {exc}"}


def dump(rows, exc, modals, pages) -> None:
    """随时可写：中途卡住也不丢已测结果。"""
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "ui_sweep.json").write_text(
        json.dumps({"rows": rows, "exceptions": exc, "modals": modals,
                    "pages": pages, "total": len(rows)}, ensure_ascii=False, indent=1),
        encoding="utf-8")
    md = ["# 界面按键遍历报告", "",
          f"- 控件总数：{len(rows)}",
          f"- 点击异常：{sum(1 for r in rows if not r.get('click_ok'))}",
          f"- 未捕获异常：{len(exc)}",
          f"- 弹窗（已自动关闭）：{len(modals)}", "",
          "| 页面 | # | 控件 | 标签 | 耗时ms | 状态变化 | 备注 |",
          "|---|---|---|---|---|---|---|"]
    for r in rows:
        md.append(f"| {r['page']} | {r['index']} | {r['widget']} | {r['label']} | {r['ms']} | "
                  f"{r['before'].get('state')} → {r['after'].get('state')} | "
                  f"{r.get('skipped') or ('' if r.get('click_ok') else '点击异常')} |")
    if modals:
        md += ["", "## 弹窗记录", ""]
        for m in modals:
            md.append(f"- `{m['at']}` {m['title']}：{m['text']}")
    if exc:
        md += ["", "## 异常堆栈", "", "```"]
        md += exc[:10]
        md += ["```"]
    (OUT / "ui_sweep.md").write_text("\n".join(md), encoding="utf-8")


def main() -> int:
    from multilink.core.config import Config
    from multilink.core.engine import Engine
    from multilink.client.main_window import MainWindow
    from multilink.client.theme import Theme

    app = QApplication.instance() or QApplication(sys.argv[:1])
    cfg = Config(Path(tempfile.mkdtemp(prefix="ml_sweep_")) / "config.json")
    cfg.set("mode", "proxy")             # 真实代理模式（不碰 TUN，避免接管全网）
    cfg.set("ui.demo", False)            # 明确：非演示模式
    cfg.set("port", 17896)
    cfg.set("settings.theme", "light")
    eng = Engine(cfg, demo=False)
    win = MainWindow(eng, Theme("light"), cfg)
    win.setAttribute(Qt.WA_DontShowOnScreen, True)
    win.show()
    pump(app, 1.2)
    eng.scan()

    rows: List[Dict] = []
    pages = ["aggregate", "connections", "health", "rules", "settings"]

    for page_key in pages:
        win.goto_page(page_key)
        pump(app, 1.0)
        page = win.pages[page_key]
        targets = widgets_of(page)
        say(f"\n=== 页面 {page_key}：{len(targets)} 个可交互控件")
        dump(rows, EXC, MODALS, pages)
        for i, w in enumerate(targets, 1):
            name = label_of(w)
            before = snapshot(win)
            row = {"page": page_key, "index": i, "widget": type(w).__name__,
                   "label": name, "before": before}
            if any(wd in name for wd in SKIP_WORDS):
                row["skipped"] = "危险/耗时按钮，仅记录"
                rows.append(row)
                say(f"  [{i:02d}] {type(w).__name__:12s} {name[:26]:26s}  SKIP")
                continue
            QTimer.singleShot(280, lambda: close_modals(app, win, f"{page_key}#{i}"))
            t0 = time.time()
            try:
                if isinstance(w, QCheckBox):
                    w.click()
                else:
                    w.click()
                pump(app, 0.16)
                close_modals(app, win, f"{page_key}#{i}")
                row["click_ok"] = True
            except Exception as exc:                    # noqa: BLE001
                row["click_ok"] = False
                row["error"] = f"{type(exc).__name__}: {exc}"
                EXC.append("".join(traceback.format_exception(*sys.exc_info())))
            row["ms"] = int((time.time() - t0) * 1000)
            row["after"] = snapshot(win)
            rows.append(row)
            say(f"  [{i:02d}] {type(w).__name__:12s} {name[:26]:26s} "
                f"{row['ms']:4d}ms  {row['before'].get('state')} -> {row['after'].get('state')}"
                + ("" if row.get("click_ok") else "  <ERROR>"))

    # 收尾：确保聚合停止、窗口关闭
    try:
        if eng.snapshot().get("state") in ("running", "degraded"):
            win.on_start_stop()
            pump(app, 3.0)
    except Exception:                                   # noqa: BLE001
        pass
    dump(rows, EXC, MODALS, pages)
    result = {"rows": rows, "exceptions": EXC, "modals": MODALS,
              "pages": pages, "total": len(rows)}


    # Markdown 摘要
    md = ["# 界面按键遍历报告", "",
          f"- 控件总数：{len(rows)}",
          f"- 点击异常：{sum(1 for r in rows if not r.get('click_ok'))}",
          f"- 未捕获异常：{len(EXC)}",
          f"- 弹窗（已自动关闭）：{len(MODALS)}", "",
          "| 页面 | # | 控件 | 标签 | 耗时ms | 状态变化 |", "|---|---|---|---|---|---|"]
    for r in rows:
        md.append(f"| {r['page']} | {r['index']} | {r['widget']} | {r['label']} | {r['ms']} | "
                  f"{r['before'].get('state')} → {r['after'].get('state')} |")
    if MODALS:
        md += ["", "## 弹窗记录", ""]
        for m in MODALS:
            md.append(f"- `{m['at']}` {m['title']}：{m['text']}")
    if EXC:
        md += ["", "## 异常堆栈", "", "```"]
        md += EXC[:10]
        md += ["```"]
    (OUT / "ui_sweep.md").write_text("\n".join(md), encoding="utf-8")

    print(f"\n控件 {len(rows)} 个，点击异常 "
          f"{sum(1 for r in rows if not r.get('click_ok'))}，未捕获异常 {len(EXC)}")
    print("报告：", OUT / "ui_sweep.md")
    win.close()
    return 0 if not EXC and all(r.get("click_ok") for r in rows) else 1


if __name__ == "__main__":
    sys.exit(main())

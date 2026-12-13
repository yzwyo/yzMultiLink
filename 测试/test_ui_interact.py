"""关键交互的真实链路测试（非演示模式）：启动/停止、开关、规则、主题、关闭、端口冲突。

    python 测试/test_ui_interact.py

与 test_ui_sweep.py 的分工：
  sweep  → 遍历所有按钮，查"点了会不会崩"；
  interact → 走关键业务的真实流程（起代理、真请求、落配置、回滚），查"点了对不对"。
"""
from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import time
from pathlib import Path
from typing import Dict, List

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from PySide6.QtCore import Qt                                      # noqa: E402
from PySide6.QtWidgets import QApplication, QDialog                # noqa: E402

PORT = 17899
results: List[Dict] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append({"case": name, "ok": bool(ok), "detail": detail})
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail else ""), flush=True)


def pump(app, seconds: float = 0.4) -> None:
    end = time.time() + seconds
    while time.time() < end:
        app.processEvents()
        time.sleep(0.02)


def wait_scan(eng, seconds: float = 25.0) -> bool:
    """等异步扫描真正结束（含出口探测，单条最长 4s）。

    踩过的坑：原来 eng.scan() 后固定 pump(1.5s) 就调 select_all()，
    扫描没完成时 _links 为空 → 返回 0 条，5 个用例连锁 FAIL（假红）。
    """
    end = time.time() + seconds
    while time.time() < end:
        snap = eng.snapshot()
        if not snap.get("scanning") and (snap.get("total") or 0) > 0:
            return True
        time.sleep(0.2)
    return False


def wait_state(win, want, seconds: float = 20.0) -> str:
    end = time.time() + seconds
    st = ""
    while time.time() < end:
        st = win.engine.snapshot().get("state", "")
        if st in want:
            return st
        pump_of = 0.15
        time.sleep(pump_of)
    return st


def http_via_proxy(port: int, url_host: str = "www.baidu.com", path: str = "/") -> int:
    """经本地代理发一次普通 HTTP 请求，返回状态码（0=失败）。"""
    try:
        s = socket.create_connection(("127.0.0.1", port), timeout=8)
        req = (f"GET http://{url_host}{path} HTTP/1.1\r\nHost: {url_host}\r\n"
               "Connection: close\r\nUser-Agent: ml-test\r\n\r\n")
        s.sendall(req.encode())
        data = s.recv(200)
        s.close()
        head = data.split(b"\r\n", 1)[0].decode("latin-1", "ignore")
        parts = head.split()
        return int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
    except OSError:
        return 0


def main() -> int:
    from multilink.core.config import Config
    from multilink.core.engine import Engine
    from multilink.client.main_window import MainWindow
    from multilink.client.theme import Theme

    app = QApplication.instance() or QApplication(sys.argv[:1])
    tmp = Path(tempfile.mkdtemp(prefix="ml_interact_"))
    cfg = Config(tmp / "config.json")
    cfg.set("mode", "proxy")
    cfg.set("ui.demo", False)
    cfg.set("port", PORT)
    cfg.set("settings.minimize_to_tray", True)
    cfg.set("settings.close_confirm", False)
    eng = Engine(cfg, demo=False)
    win = MainWindow(eng, Theme("light"), cfg)
    win.setAttribute(Qt.WA_DontShowOnScreen, True)
    win.show()
    pump(app, 1.0)
    eng.scan()
    assert wait_scan(eng), "扫描超时：链路线程没有产出结果"
    pump(app, 0.4)

    # ---------------- 1. 选链路
    n, names = eng.select_all()
    pump(app, 0.4)
    check("全选可用链路", n >= 2, f"{n} 条：{names}")

    # ---------------- 2. 启动聚合（真实）
    win.on_start_stop()
    st = wait_state(win, ("running", "degraded"), 40)
    check("启动聚合", st in ("running", "degraded"), f"state={st}")

    snap = eng.snapshot()
    links = snap.get("links") or []
    agg_share = sum(l["share"] for l in links if l["role"] == "aggregate")
    check("聚合链路占比合计 100", abs(agg_share - 100) < 1.5,
          f"合计 {agg_share}：{[(l['name'], l['share'], l['role']) for l in links]}")

    codes = [http_via_proxy(PORT) for _ in range(6)]
    check("经代理真实 HTTP 请求", all(c in (200, 301, 302) for c in codes), f"statuses={codes}")

    # 等采样，看两条链路是否都有字节
    pump(app, 3.0)
    snap = eng.snapshot()
    active = [l for l in snap.get("links", []) if (l.get("bytes_in") or 0) > 0]
    check("两条链路都有转发字节", len(active) >= 2,
          str([(l["name"], l.get("bytes_in")) for l in snap.get("links", [])]))

    # ---------------- 3. 自动权重开关
    before = eng.auto_enabled
    win.on_auto_weight_toggled(not before)
    pump(app, 0.3)
    check("自动权重可切换", eng.auto_enabled != before, f"{before} -> {eng.auto_enabled}")
    win.on_auto_weight_toggled(before)

    # ---------------- 4. 占比设置（先测，改角色会改变聚合集合）
    second = links[1]["identity"]
    ok2, msg2 = eng.set_share_percent(second, 70)
    pump(app, 0.3)
    snap2 = eng.snapshot()
    agg = {l["name"]: l["share"] for l in snap2.get("links", []) if l["role"] == "aggregate"}
    check("占比设为 70 且聚合合计 100", ok2 and abs(sum(agg.values()) - 100) < 1.5,
          f"{msg2 or 'ok'} {agg}")

    # ---------------- 5. 角色切换（运行中改角色应不立即生效但落盘）
    first = links[0]["identity"]
    ok, msg = eng.set_role(first, "backup")
    pump(app, 0.3)
    roles = {l["name"]: (l["role"], l["share"]) for l in eng.snapshot().get("links", [])}
    check("角色改备份（运行中锁定）", ok, f"{msg or 'ok'} {roles}")

    # ---------------- 6. 同源聚合开关（会自动弹确认框）
    def auto_yes() -> None:
        dlg = app.activeModalWidget()
        if isinstance(dlg, QDialog):
            for btn in dlg.findChildren(type(dlg.findChild(type(dlg)))):  # 占位，下面按文本找
                pass
    from PySide6.QtCore import QTimer

    def click_yes() -> None:
        dlg = app.activeModalWidget()
        if isinstance(dlg, QDialog):
            from PySide6.QtWidgets import QPushButton
            for b in dlg.findChildren(QPushButton):
                if "开启" in b.text():
                    b.click()
                    return
            dlg.reject()

    QTimer.singleShot(600, click_yes)
    win.pages["aggregate"].shared_chk.box.click()
    pump(app, 1.2)
    check("同源聚合开关可开启", bool(eng.allow_shared), f"allow_shared={eng.allow_shared}")
    if eng.allow_shared:
        eng.set_allow_shared_egress(False)

    # ---------------- 7. 停止聚合
    win.on_start_stop()
    st = wait_state(win, ("stopped", "error"), 25)
    check("停止聚合", st in ("stopped", "error"), f"state={st}")
    time.sleep(0.5)
    check("停止后端口释放", not _port_open(PORT), "port free")

    # ---------------- 8. 端口冲突场景
    blocker = socket.socket()
    blocker.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    try:
        blocker.bind(("127.0.0.1", PORT))
        blocker.listen(1)
        eng.select_all()
        ok3, err3 = eng.start()
        pump(app, 1.0)
        check("端口被占用时拒绝启动", (not ok3) and "占用" in (err3 or ""), err3[:80])
        state = eng.snapshot().get("state")
        check("端口冲突后状态已复位", state in ("error", "stopped"), f"state={state}")
    finally:
        blocker.close()
        try:
            eng.stop()
        except Exception:                               # noqa: BLE001
            pass

    # ---------------- 9. 主题切换
    for key in ("dark", "light"):
        win.apply_theme(key)
        pump(app, 1.2)
    check("主题切换不崩", win.theme.name == "light", f"theme={win.theme.name}")

    # ---------------- 10. 关闭窗口行为（minimize_to_tray）
    win.close()
    pump(app, 0.6)
    check("关闭窗口最小化到托盘（不退出）", win.isHidden(), f"hidden={win.isHidden()}")

    out = ROOT / "测试" / "报告" / "ui_interact.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    passed = sum(1 for r in results if r["ok"])
    print(f"\n{passed}/{len(results)} 通过；明细 {out}")
    return 0 if passed == len(results) else 1


def _port_open(port: int) -> bool:
    try:
        s = socket.create_connection(("127.0.0.1", port), timeout=0.6)
        s.close()
        return True
    except OSError:
        return False


if __name__ == "__main__":
    sys.exit(main())

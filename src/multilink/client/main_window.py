"""主窗口：顶栏 + 警示条 + 左侧导航 + 页面栈 + 底栏 + 托盘。

界面线程只读引擎快照；所有交互都调用引擎方法，不经 HTTP（UI-2）。
"""
from __future__ import annotations

import os
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Dict, List, Optional

from PySide6.QtCore import QPoint, QPointF, QRectF, QSize, Qt, QTimer, QUrl
from PySide6.QtGui import (QAction, QBrush, QColor, QFont, QIcon, QLinearGradient, QPainter,
                           QPainterPath, QPen, QPixmap)
from PySide6.QtWidgets import (QApplication, QDialog, QFrame, QHBoxLayout, QLabel, QMainWindow,
                               QMenu, QPushButton, QSizePolicy, QSystemTrayIcon, QVBoxLayout,
                               QWidget)

from .. import APP_NAME, DEFAULT_WINDOW, MIN_WINDOW, __version__, resource_path
from ..core import net
from ..core.config import Config, log_dir
from ..core.engine import (MODE_NAMES, STATE_DEGRADED, STATE_ERROR, STATE_RUNNING,
                           STATE_STARTING, STATE_STOPPED, Engine)
from .dialogs import AwDialog, MessageDialog, ModePopover, confirm, notify
from .pages import (AggregatePage, ConnectionsPage, HealthPage, PageBase, RulesPage,
                    SettingsPage)
from .theme import FONT_MONO, Theme
from .widgets import Badge, Toast

NAV_ITEMS = [("aggregate", "聚合"), ("connections", "连接"), ("health", "体检"),
             ("rules", "规则"), ("settings", "设置")]

LEGACY_WINDOW = (1180, 760)      # v1.4.7 之前的默认窗口，用于一次性迁移


class Logo(QWidget):
    """顶栏品牌图标：直接缩放 assets/app.png，保证与 exe/安装包图标**完全同源**。

    之前用手绘 QPainter 画了一遍，视觉上总跟 ico 差一点（线条粗细、辉光范围），
    用户会看到"桌面一个样、窗口里另一个样"。
    """

    _cache: dict = {}

    def __init__(self, theme: Theme, size: int = 22):
        super().__init__()
        self.theme = theme
        self.setFixedSize(size, size)

    def _pixmap(self) -> QPixmap:
        size = self.width()
        pm = self._cache.get(size)
        if pm is not None and not pm.isNull():
            return pm
        pm = QPixmap(resource_path("assets/app.png"))
        if pm.isNull():
            return pm
        pm = pm.scaled(size, size, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        Logo._cache[size] = pm
        return pm

    def paintEvent(self, _ev) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        pm = self._pixmap()
        if pm.isNull():
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(self.theme.color("primary")))
            p.drawRoundedRect(QRectF(0, 0, 22, 22), 6, 6)
            return
        p.drawPixmap(0, 0, pm)


class NavButton(QPushButton):
    def __init__(self, theme: Theme, key: str, text: str):
        super().__init__(text)
        self.theme = theme
        self.key = key
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedHeight(32)
        self.setStyleSheet(self._qss(False))

    def _qss(self, active: bool) -> str:
        t = self.theme.t
        if active:
            return (f"QPushButton{{background:{t['secondary']};color:{t['fg']};"
                    f"border:none;border-left:2px solid {t['primary']};border-radius:6px;"
                    f"text-align:left;padding-left:10px;font-size:13px;font-weight:500;}}")
        return (f"QPushButton{{background:transparent;color:{t['fg_muted']};border:none;"
                f"border-left:2px solid transparent;border-radius:6px;text-align:left;"
                f"padding-left:10px;font-size:13px;}}"
                f"QPushButton:hover{{background:{t['muted']};}}")

    def set_active(self, active: bool) -> None:
        self.setChecked(active)
        self.setStyleSheet(self._qss(active))


class MainWindow(QMainWindow):
    def __init__(self, engine: Engine, theme: Theme, cfg: Config):
        super().__init__()
        self.engine = engine
        self.cfg = cfg
        self.theme = theme
        self._current_page = str(cfg.get("ui.last_page", "aggregate")) or "aggregate"
        self._page_dirty = set()
        self._last_state = ""
        self._close_choice = ""
        self._busy: Optional[str] = None
        self._busy_at = 0.0
        self._async_result = None
        self._async_thread: Optional[threading.Thread] = None

        self.setWindowTitle(f"{APP_NAME} · 多链路聚合 - yzwyo")
        self.setMinimumSize(*MIN_WINDOW)
        w = int(cfg.get("ui.window.w", DEFAULT_WINDOW[0]) or DEFAULT_WINDOW[0])
        h = int(cfg.get("ui.window.h", DEFAULT_WINDOW[1]) or DEFAULT_WINDOW[1])
        w, h = self._migrate_window(w, h)
        w, h = self._fit_to_screen(w, h)
        self.resize(w, h)

        self._build_ui()
        self._build_tray()

        self.timer = QTimer(self)
        self.timer.setInterval(int(cfg.get("settings.sample_interval_ms", 1000) or 1000))
        self.timer.timeout.connect(self.tick)
        self.timer.start()

        self.engine.scan()
        QTimer.singleShot(400, self.tick)
        if self.engine._drain_recovery:
            self.toast(self.engine._drain_recovery, "success", 4200)

    # ------------------------------------------------------------------ UI
    @staticmethod
    def _migrate_window(w: int, h: int) -> tuple:
        """老配置迁移：v1.4.7 之前默认是 1180×760。

        用户没手动改过就一直存着这个值，直接换成新默认（1120×700），
        否则"窗口改紧凑"对老用户永远不生效（v1.4.8 踩过）。
        """
        return DEFAULT_WINDOW if (w, h) == LEGACY_WINDOW else (w, h)

    @staticmethod
    def _fit_to_screen(w: int, h: int) -> tuple:
        """按屏幕可用区收敛窗口尺寸。

        旧配置可能存着 1180x760 这类值，在小屏/缩放下会把窗口拉得又长又宽
        （用户截图反馈"比例不好看"）。统一限制到可用宽 92%、高 84%。
        """
        scr = QApplication.primaryScreen()
        if scr is None:
            return max(MIN_WINDOW[0], w), max(MIN_WINDOW[1], h)
        avail = scr.availableGeometry()
        max_w = max(MIN_WINDOW[0], int(avail.width() * 0.92))
        max_h = max(MIN_WINDOW[1], int(avail.height() * 0.84))
        return min(max(MIN_WINDOW[0], w), max_w), min(max(MIN_WINDOW[1], h), max_h)

    def _build_ui(self) -> None:
        app = QApplication.instance()
        if app:
            app.setStyleSheet(self.theme.qss())
        shell = QWidget()
        shell.setObjectName("Shell")
        self.setCentralWidget(shell)
        root = QVBoxLayout(shell)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        root.addWidget(self._build_topbar())

        self.alert = QFrame()
        self.alert.setObjectName("AlertBar")
        self.alert.setVisible(False)
        al = QHBoxLayout(self.alert)
        al.setContentsMargins(16, 6, 16, 6)
        al.setSpacing(10)
        self.alert_dot = QLabel("!")
        self.alert_dot.setFixedSize(18, 18)
        self.alert_dot.setAlignment(Qt.AlignCenter)
        self.alert_title = QLabel("")
        self.alert_title.setStyleSheet("font-size:12px;font-weight:500;")
        self.alert_desc = QLabel("")
        self.alert_desc.setStyleSheet(
            f"color:{self.theme.color('fg_muted')};font-size:11px;")
        al.addWidget(self.alert_dot, 0, Qt.AlignVCenter)
        al.addWidget(self.alert_title)
        al.addWidget(self.alert_desc, 1, Qt.AlignVCenter)
        self.alert_retry = QPushButton("立即重试")
        self.alert_retry.setObjectName("Small")
        self.alert_retry.clicked.connect(self.on_alert_retry)
        self.alert_logs = QPushButton("查看日志")
        self.alert_logs.setObjectName("Small")
        self.alert_logs.clicked.connect(self.open_logs)
        al.addWidget(self.alert_retry, 0, Qt.AlignVCenter)
        al.addWidget(self.alert_logs, 0, Qt.AlignVCenter)
        root.addWidget(self.alert)

        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)
        body.addWidget(self._build_nav())
        self.stack = QWidget()
        self.stack.setObjectName("Content")
        self.stack_lay = QVBoxLayout(self.stack)
        self.stack_lay.setContentsMargins(0, 0, 0, 0)
        self.stack_lay.setSpacing(0)
        body.addWidget(self.stack, 1)
        root.addLayout(body, 1)

        self.pages: Dict[str, PageBase] = {
            "aggregate": AggregatePage(self),
            "connections": ConnectionsPage(self),
            "health": HealthPage(self),
            "rules": RulesPage(self),
            "settings": SettingsPage(self),
        }
        for page in self.pages.values():
            page.setVisible(False)
            self.stack_lay.addWidget(page)
        self.pages["rules"].load()          # type: ignore[attr-defined]
        self.goto_page(self._current_page, initial=True)

        root.addWidget(self._build_bottombar())

        self.toast_label = Toast(shell, self.theme)
        self.refresh_port_labels()

    def _build_topbar(self) -> QWidget:
        bar = QFrame()
        bar.setObjectName("TopBar")
        bar.setFixedHeight(56)
        lay = QHBoxLayout(bar)
        lay.setContentsMargins(16, 0, 16, 0)
        lay.setSpacing(10)
        lay.addWidget(Logo(self.theme))
        title = QLabel(APP_NAME)
        title.setObjectName("AppTitle")
        lay.addWidget(title)
        self.state_badge = Badge("未运行", "muted", self.theme)
        lay.addWidget(self.state_badge)
        self.mode_badge = QPushButton("系统代理 ▾")
        self.mode_badge.setCursor(Qt.PointingHandCursor)
        self.mode_badge.setObjectName("ModeSwitch")      # 比普通小按钮更大、胶囊状（UX-31）
        self.mode_badge.setToolTip("点击切换聚合方案（需先停止聚合）")
        self.mode_badge.clicked.connect(self.open_mode_popover)
        lay.addWidget(self.mode_badge)
        # 旁边一句小字引导：告诉用户网卡模式覆盖更全，但不喧宾夺主
        self.mode_hint = QLabel("网卡模式更稳定")
        self.mode_hint.setObjectName("ModeHint")
        self.mode_hint.setToolTip(
            "网卡模式由 sing-box 建虚拟网卡接管全部 TCP，不依赖程序是否跟随系统代理；\n"
            "实测吞吐与系统代理相差 1.4% 以内，拔插网卡/换 WiFi 后也能自动恢复。")
        lay.addWidget(self.mode_hint)
        # 演示模式必须在**所有页面**都看得见（QA-6）：以前只有聚合页有徽标，
        # 规则页/设置页截图拿出去当证据时完全看不出是模拟数据。
        self.demo_badge = Badge("演示数据", "warning", self.theme)
        self.demo_badge.setVisible(False)
        lay.addWidget(self.demo_badge)
        lay.addStretch(1)
        self.top_down = QLabel("0.0")
        self.top_up = QLabel("0.0")
        for lbl in (self.top_down, self.top_up):
            lbl.setObjectName("RateNum")
            lbl.setStyleSheet(
                f"font-size:17px;font-weight:500;color:{self.theme.color('fg_muted')};")
        def rate_block(caption: str, num: QLabel) -> QHBoxLayout:
            row = QHBoxLayout()
            row.setSpacing(5)
            c = QLabel(caption)
            c.setStyleSheet(f"color:{self.theme.color('fg_muted')};font-size:11px;")
            u = QLabel("MB/s")
            u.setStyleSheet(f"color:{self.theme.color('fg_muted')};font-size:11px;")
            agg = QLabel("聚合 0.0")
            agg.setStyleSheet(f"color:{self.theme.color('fg_muted')};font-size:10px;")
            if caption == "下行":
                self.top_down_agg = agg
            else:
                self.top_up_agg = agg
            row.addWidget(c)
            row.addWidget(num)
            row.addWidget(u)
            row.addWidget(agg)
            return row
        lay.addLayout(rate_block("下行", self.top_down))
        lay.addSpacing(12)
        lay.addLayout(rate_block("上行", self.top_up))
        return bar

    def _build_nav(self) -> QWidget:
        nav = QFrame()
        nav.setObjectName("Nav")
        nav.setFixedWidth(128)
        lay = QVBoxLayout(nav)
        lay.setContentsMargins(6, 8, 6, 8)
        lay.setSpacing(2)
        self.nav_buttons: Dict[str, NavButton] = {}
        for key, text in NAV_ITEMS:
            btn = NavButton(self.theme, key, text)
            btn.clicked.connect(lambda _=False, k=key: self.goto_page(k))
            lay.addWidget(btn)
            self.nav_buttons[key] = btn
        lay.addStretch(1)
        foot = QFrame()
        foot.setObjectName("Rule")
        foot.setFixedHeight(1)
        lay.addWidget(foot)
        cap = QLabel("代理端口")
        cap.setStyleSheet(f"color:{self.theme.color('fg_muted')};font-size:11px;"
                          f"padding:8px 10px 0;")
        self.port_label = QLabel("127.0.0.1:7890")
        self.port_label.setStyleSheet(
            f"color:{self.theme.color('fg')};font-size:11px;font-family:{FONT_MONO};"
            f"padding:0 10px 6px;")
        ver = QLabel(f"v{__version__}")
        ver.setStyleSheet(f"color:{self.theme.color('dim')};font-size:10px;padding:0 10px 2px;")
        lay.addWidget(cap)
        lay.addWidget(self.port_label)
        lay.addWidget(ver)
        return nav

    def _build_bottombar(self) -> QWidget:
        bar = QFrame()
        bar.setObjectName("BottomBar")
        bar.setFixedHeight(48)
        lay = QHBoxLayout(bar)
        lay.setContentsMargins(16, 0, 16, 0)
        lay.setSpacing(8)
        self.start_btn = QPushButton("启动聚合")
        self.start_btn.setObjectName("Primary")
        self.start_btn.setMinimumWidth(112)
        # QPushButton.clicked 会带一个 checked=False，若直接连到带默认参
        # 数的槽会把 False 当成"停止"指令导致点击无反应——这里用 lambda 隔离。
        self.start_btn.clicked.connect(lambda: self.on_start_stop())
        lay.addWidget(self.start_btn)
        # 「打开系统代理设置」已移除（v1.4.8）：os.system 唤起 ms-settings:network-proxy
        # 在部分机器上会卡住/弹 UAC，用户实测要求删掉。系统代理怎么设写在方案弹窗与使用说明里。
        lay.addStretch(1)
        self.gain_label = QLabel("增益 —")
        self.mode_label = QLabel("模式 未启动")
        for lbl in (self.gain_label, self.mode_label):
            lbl.setStyleSheet(f"color:{self.theme.color('fg_muted')};font-size:11px;")
        self.unlimited = Badge("不限速", "success", self.theme)
        lay.addWidget(self.gain_label)
        lay.addSpacing(14)
        lay.addWidget(self.mode_label)
        lay.addSpacing(10)
        lay.addWidget(self.unlimited)
        return bar

    def _build_tray(self) -> None:
        self.tray = QSystemTrayIcon(self._make_tray_icon(), self)
        self.tray.setToolTip(f"{APP_NAME} · 未运行")
        menu = QMenu()
        menu.addAction(QAction("显示主界面", self, triggered=self.show_main))
        menu.addSeparator()
        menu.addAction(QAction("启动聚合", self, triggered=lambda: self.on_start_stop(True)))
        menu.addAction(QAction("停止聚合", self, triggered=lambda: self.on_start_stop(False)))
        menu.addSeparator()
        menu.addAction(QAction("退出", self, triggered=self.quit_app))
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(
            lambda reason: self.show_main() if reason == QSystemTrayIcon.Trigger else None)
        if bool(self.cfg.get("settings.tray", True)):
            self.tray.show()

    def _make_tray_icon(self) -> QIcon:
        try:
            from .. import resource_path
            ico = resource_path("assets/app.ico")
            if ico.exists():
                return QIcon(str(ico))
        except Exception:                              # noqa: BLE001
            pass
        pm = QPixmap(64, 64)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(self.theme.color("primary")))
        p.drawRoundedRect(QRectF(2, 2, 60, 60), 14, 14)
        p.setBrush(QColor("#ffffff"))
        for x, h in ((12, 22), (28, 34), (44, 16)):
            p.drawRoundedRect(QRectF(x, 54 - h, 9, h), 3, 3)
        p.end()
        return QIcon(pm)

    # ------------------------------------------------------------------ 页面
    def goto_page(self, key: str, initial: bool = False) -> None:
        if key not in self.pages:
            return
        for k, page in self.pages.items():
            page.setVisible(k == key)
        for k, btn in self.nav_buttons.items():
            btn.set_active(k == key)
        self._current_page = key
        if key == "settings":
            self.engine.refresh_tun_state()
        self.cfg.set("ui.last_page", key)
        self._page_dirty.add(key)
        self.pages[key].refresh(self.engine.snapshot())

    def refresh_port_labels(self) -> None:
        host = self.engine.host
        self.port_label.setText(f"{host}:{self.engine.port}")

    # ------------------------------------------------------------------ 定时刷新
    def _maybe_rescan(self) -> None:
        """每 30 秒重扫一次网卡。

        没有这个，拔掉 USB 网卡/手机共享后链路表仍是启动时的快照：
        UI 继续显示"正常"、占比继续分给已消失的链路，每条连接白等一个超时。
        （用户实测：拔掉手机后仍显示「以太网 3 · 正常 · 23ms · 31%」）
        """
        now = time.time()
        if now - getattr(self, "_last_rescan", 0.0) < 30.0:
            return
        snap = self.engine.snapshot()
        if snap.get("scanning"):
            return
        self._last_rescan = now
        self.engine.scan()

    def tick(self) -> None:
        if self._async_result is not None:
            self._finish_busy()
        elif self._busy and self._busy_at and time.time() - self._busy_at > 30:
            # 后台线程卡死/被强杀的兜底：超过 30 秒仍未回结果，复位忙态与引擎状态
            kind = self._busy
            self._busy = None
            self._busy_at = 0.0
            self.engine.abort_start()
            self.toast(("启动" if kind == "start" else "停止") +
                       "超时未完成，已强制复位；请查看日志后重试", "danger", 5200)
            self._log_event({"text": f"异步{kind}超时 30 秒，已强制复位", "level": "danger",
                             "at": time.strftime("%H:%M:%S")})
        self._maybe_rescan()
        snap = self.engine.snapshot()
        self._update_chrome(snap)
        page = self.pages.get(self._current_page)
        if page:
            page.refresh(snap)
        for ev in self.engine.drain_events():
            level = ev.get("level", "info")
            if level in ("danger", "warn"):
                self.toast(ev["text"], "danger" if level == "danger" else "warning",
                           3600 if level == "danger" else 2800)
            self._log_event(ev)

    def _update_chrome(self, snap: Dict) -> None:
        state = snap["state"]
        text = snap["state_text"]
        variant = {"running": "success", "degraded": "warning", "error": "danger",
                   "starting": "info", "stopping": "info"}.get(state, "muted")
        clock = time.strftime("%H:%M", time.localtime(self.engine.state_since))
        if state in (STATE_RUNNING, STATE_DEGRADED):
            self.state_badge.apply(variant, f"{text} · {clock}")
        else:
            self.state_badge.apply(variant, text)

        self.mode_badge.setText(f"{snap['mode_name']} ▾")
        # 已经是网卡模式就不必再劝（提示只对 system/proxy 有意义）
        if hasattr(self, "mode_hint"):
            self.mode_hint.setVisible(snap.get("mode") != "tun")
        if getattr(self, "demo_badge", None) is not None:
            self.demo_badge.setVisible(bool(snap.get("demo")))
        down = snap.get("total_in", 0.0) / 1e6
        up = snap.get("total_out", 0.0) / 1e6
        nic_down = float(snap.get("nic_total_in") or 0.0) / 1e6
        nic_up = float(snap.get("nic_total_out") or 0.0) / 1e6
        running = state in (STATE_RUNNING, STATE_DEGRADED)
        # 顶栏大数字 = 选定网卡的系统吞吐（对齐任务管理器直觉）
        # 小字 = 本程序聚合转发量（真实叠加部分）
        self.top_down.setText(f"{nic_down:.1f}" if running else "0.0")
        self.top_up.setText(f"{nic_up:.1f}" if running else "0.0")
        self.top_down_agg.setText(f"聚合 {down:.1f}")
        self.top_up_agg.setText(f"聚合 {up:.1f}")
        for lbl in (self.top_down, self.top_up):
            lbl.setToolTip("左侧大数字是所选网卡的系统的真实吞吐（含未经代理的流量）；"
                           "小字是经过聚合转发的量")
        for lbl in (self.top_down, self.top_up):
            lbl.setStyleSheet(
                f"font-size:17px;font-weight:500;"
                f"color:{self.theme.color('fg' if running else 'fg_muted')};")

        if self._busy == "start":
            self.start_btn.setText("启动中…")
            self.start_btn.setObjectName("Primary")
        elif self._busy == "stop":
            self.start_btn.setText("停止中…")
            self.start_btn.setObjectName("Danger")
        elif running:
            self.start_btn.setText("停止聚合")
            self.start_btn.setObjectName("Danger")
        elif state == STATE_STARTING:
            # 引擎报 starting 但没有进行中的任务：说明上一次启动异常中断
            self.start_btn.setText("重新启动")
            self.start_btn.setObjectName("Primary")
        else:
            self.start_btn.setText("启动聚合")
            self.start_btn.setObjectName("Primary")
        self.start_btn.setStyleSheet("")     # 让 QSS 按新 objectName 生效
        self.start_btn.style().unpolish(self.start_btn)
        self.start_btn.style().polish(self.start_btn)
        # 只由忙态决定：state 是引擎内部状态，若启动流程异常中断而 state 仍是 starting，
        # 按旧逻辑按钮会永久禁用，用户既停不了也重启不了（真实事故）。
        self.start_btn.setEnabled(self._busy is None)

        gain = snap.get("gain")
        if gain is None:
            self.gain_label.setText("增益 —")
            self.gain_label.setStyleSheet(
                f"color:{self.theme.color('fg_muted')};font-size:11px;")
        else:
            low = gain < 1.15
            self.gain_label.setText(
                f"增益 {gain:.2f}x" + ("" if low else " · " + str(snap.get("gain_src"))))
            self.gain_label.setStyleSheet(
                f"color:{self.theme.color('warning' if low else 'fg')};font-size:11px;"
                f"font-weight:{'500' if not low else '400'};")
        mode_label = self.engine.mode_label()
        self.mode_label.setText(f"模式 {mode_label}")
        self.mode_label.setStyleSheet(
            f"color:{self.theme.color('warning' if mode_label == '主备' else 'fg_muted')};"
            f"font-size:11px;")

        # 警示条
        show = state == STATE_DEGRADED or state == STATE_ERROR
        self.alert.setVisible(show)
        if show:
            danger = state == STATE_ERROR
            self.alert.setProperty("danger", "true" if danger else "false")
            self.alert.style().unpolish(self.alert)
            self.alert.style().polish(self.alert)
            self.alert_dot.setStyleSheet(
                f"background:{self.theme.color('danger' if danger else 'warning')};"
                f"color:#fff;border-radius:9px;font-size:11px;")
            broken = [l for l in snap.get("links", []) if l.get("state") == "breaker"]
            if danger:
                err = snap.get("error") or ""
                self.alert_title.setText("聚合已停止分配新连接" if running_started(self)
                                         else "启动未完成")
                self.alert_desc.setText(
                    snap.get("degrade_reason") or err or
                    "全部链路不可用，界面不再宣称聚合。")
                self.alert_title.setStyleSheet(
                    f"font-size:12px;font-weight:500;color:{self.theme.color('danger')};")
            else:
                who = "、".join(l["name"] for l in broken) or "未知链路"
                left = max([int(l.get("breaker_left", 0)) for l in broken] or [0])
                self.alert_title.setText(f"{who} 已熔断，其余链路独自承担流量")
                self.alert_desc.setText(
                    f"{snap.get('degrade_reason') or ''}当前为「主备」模式，不是聚合。"
                    + (f"{left} 秒后自动重试。" if left else ""))
                self.alert_title.setStyleSheet(
                    f"font-size:12px;font-weight:500;color:{self.theme.color('warning')};")
            self.alert_retry.setVisible(bool(broken))
        self.tray.setToolTip(f"{APP_NAME} · {text}")

    def _log_event(self, ev: Dict) -> None:
        try:
            p = log_dir() / f"app-{time.strftime('%Y%m%d')}.log"
            with open(p, "a", encoding="utf-8") as fh:
                fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [{ev.get('level')}] "
                         f"{ev.get('text')}\n")
        except OSError:
            pass

    # ------------------------------------------------------------------ 交互
    def toast(self, text: str, level: str = "info", ms: int = 2600) -> None:
        if hasattr(self, "toast_label"):
            self.toast_label.show_message(text, level, ms)

    def save_setting(self, key: str, value) -> None:
        self.cfg.set(key, value)
        self.cfg.save()

    def on_start_stop(self, force: Optional[bool] = None) -> None:
        """按钮 / 托盘 / 菜单共用入口。

        注意：Qt 的 clicked 会附带 checked 参数，本函数只认 force is True / False，
        其他值（含 None）一律视为"按当前状态切换"。
        """
        if not isinstance(force, bool):
            force = None
        if self._busy:
            self.toast("正在" + ("启动" if self._busy == "start" else "停止") + "，请稍候…",
                       "info", 1500)
            return
        running = self.engine.state in (STATE_RUNNING, STATE_DEGRADED, STATE_STARTING)
        if force is True and running:
            return
        if force is False and not running:
            return
        if running:
            self._begin_busy("stop")
            self._run_async("stop", self.engine.stop)
            return
        snap = self.engine.snapshot()
        n = snap.get("selected", 0)
        if n <= 0:
            self.toast("请先勾选至少 2 条网卡再启动", "warning")
            return
        single = n == 1
        if single and not confirm(
                self, self.theme, "只选了 1 条链路",
                "仅 1 条链路无法聚合，将退化为单链路直通，没有叠加收益。",
                "这不会提升速度，也不会有「聚合」标识。仍要继续吗？",
                "仍要启动", "取消"):
            return
        self._begin_busy("start")
        allow = True if single else None
        self._run_async("start", lambda: self.engine.start(allow_single=allow))

    # ------------------------------------------------------------------ 忙状态
    def _begin_busy(self, kind: str) -> None:
        self._busy = kind
        self._busy_at = time.time()
        self.start_btn.setEnabled(False)
        self.start_btn.setText("启动中…" if kind == "start" else "停止中…")
        if kind == "start":
            self.toast("正在启动：先做独立进程自检（最长 8 秒），期间界面仍可操作…",
                       "info", 5000)
        else:
            self.toast("正在停止聚合并恢复网络…", "info", 3000)

    def _run_async(self, kind: str, fn) -> None:
        """在后台线程执行启停，结果通过 _async_result 交回主线程。"""
        def work() -> None:
            try:
                self._async_result = (kind, fn())
            except Exception as exc:                    # noqa: BLE001
                log = traceback.format_exc()
                try:
                    with open(log_dir() / "crash.log", "a", encoding="utf-8") as fh:
                        fh.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} {kind} ===\n{log}")
                except OSError:
                    pass
                self._async_result = (kind, (False, f"{type(exc).__name__}: {exc}"))
        self._async_thread = threading.Thread(target=work, daemon=True, name="ui-async")
        self._async_thread.start()

    def _finish_busy(self) -> None:
        result = self._async_result
        self._async_result = None
        kind = self._busy
        self._busy = None
        self.start_btn.setEnabled(True)
        if not result:
            return
        kind, (ok, err) = result
        if kind == "stop":
            if ok:
                self.toast("聚合已停止，系统网络已恢复", "success", 3200)
            else:
                notify(self, self.theme, "停止失败", err or "未知原因",
                       f"日志目录：{log_dir()}\n可点设置页「清理残留」或「还原系统代理」。",
                       danger=True)
            self.tick()
            return
        if ok:
            self.toast("聚合已启动，请把应用代理指向 "
                       f"{self.engine.host}:{self.engine.port}", "success", 4200)
        else:
            # 异常路径：确保引擎不停在 starting，否则按钮会被永久禁用（BUG-26）
            self.engine.abort_start()
            self._update_chrome(self.engine.snapshot())    # 先让按钮回到「启动聚合」
            notify(self, self.theme, "启动失败", str(err).split("\n")[0],
                   "\n".join(str(err).split("\n")[1:]) or
                   f"日志目录：{log_dir()}\n可先到「体检」页确认网卡是否真的能出网。",
                   danger=True, blocking=False)
        self.tick()

    def on_role_requested(self, identity: str, role: str) -> None:
        link = next((l for l in self.engine.links() if l["identity"] == identity), None)
        if not link:
            return
        if role == "aggregate" and link.get("metered"):
            if not confirm(self, self.theme, "计费链路确认",
                           f"「{link['name']}」按流量计费，参与聚合会消耗手机流量。",
                           "热点/手机网络建议只设为「备份」，仅在主链路全挂时接管。",
                           "确认参与聚合", "取消"):
                return
        ok, err = self.engine.set_role(identity, role)
        if not ok:
            self.toast(err, "warning", 3600)
            return
        self.toast("已保存，重启聚合后生效", "success", 1800)
        self.tick()

    def on_weight_requested(self, identity: str, percent: int) -> None:
        ok, err = self.engine.set_share(identity, float(percent))
        if not ok:
            self.toast(err, "warning", 2400)
            return
        link = next((l for l in self.engine.links() if l["identity"] == identity), None)
        share = int(round(float(link.get("share", percent)))) if link else percent
        self.toast(f"占比已设为 {share}%（其余链路自动分配剩余部分）", "success", 1800)
        self.tick()

    def show_shared_help(self) -> None:
        notify(
            self, self.theme, "同源聚合（共享出口）说明",
            "同源 = 两条链路最终走同一个公网出口 IP。默认只允许一条参与，因为"
            "「同一出口同时跑两条」并不总能变快。",
            "什么情况有效：\n"
            "• 2000M 宽带，但有线网卡只有 1000M、无线空口 866M —— 瓶颈在各自网卡/空口，"
            "两条叠加可以接近 2000M。\n"
            "• 两条链路走同一个光猫的不同 LAN 口/不同频段，上行带宽确有富余。\n\n"
            "什么情况无效：\n"
            "• 共享上行本身已经跑满（例如 1000M 宽带里两条各 500M）。\n"
            "• 同一条网卡被拆成多个虚拟接口。\n\n"
            "诚实边界：程序不会把共享出口算作独立出口，体检里的「理论增益上限」"
            "与底栏增益都按真实字节/独立出口计算。")
        self.tick()

    def on_equalize_shares(self) -> None:
        self.engine.equalize_shares()
        self.toast("占比已均分给所有参与聚合的网卡", "success", 2000)
        self.tick()

    def on_allow_shared_toggled(self, enabled: bool) -> None:
        if enabled and not confirm(
                self, self.theme, "允许同源聚合（共享出口）",
                "同源链路共用同一个公网出口，默认只允许一条参与。"
                "开启后两条会同时参与，但增益取决于真正的瓶颈在哪里。",
                "典型有效场景：2000M 宽带 + 有线网卡只有 1000M + 无线 866M，"
                "两条链路各自受限于网卡/空口，此时叠加可以跑满上行。\n"
                "无效场景：共享上行本身已经跑满，或同一网卡被拆成两条虚拟链路。\n"
                "程序不会把共享出口算作独立出口，增益仍按真实字节计算。",
                "开启同源聚合", "取消"):
            snap = self.engine.snapshot()
            self.pages["aggregate"].shared_chk.blockSignals(True)
            self.pages["aggregate"].shared_chk.setChecked(
                bool(snap.get("allow_shared_egress")))
            self.pages["aggregate"].shared_chk.blockSignals(False)
            return
        ok, err = self.engine.set_allow_shared_egress(enabled)
        if not ok:
            self.toast(err, "warning", 3000)
        else:
            self.toast("已允许同源聚合" if enabled else "已关闭同源聚合", "success", 2400)
        self.tick()

    def request_admin_restart(self) -> bool:
        """以管理员身份重启（UAC 弹窗由系统显示）。返回是否已成功发起。

        注意两点（都是踩过的）：
        1. 不能带 `--minimized`：用户刚切了方案，期望看到窗口，而不是缩到托盘；
        2. 发起成功后**必须放掉单实例互斥体**，否则新进程判定"已有实例"自己退出、
           本进程也退出 → 程序凭空消失。
        """
        import ctypes
        if self.engine.state in ("running", "degraded"):
            self.engine.stop()
        try:
            if getattr(sys, "frozen", False):
                exe, params = sys.executable, ""
            else:
                entry = str(Path(__file__).resolve().parents[2] / "run_app.py")
                exe, params = sys.executable, f'"{entry}"'
            rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, params, None, 1)
            if rc <= 32:                    # 5 = ERROR_ACCESS_DENIED（用户点了"否"）
                self.toast("未能请求管理员权限（UAC 被拒绝或系统策略限制）", "danger", 4200)
                return False
            try:
                from ..app import release_single_instance
                release_single_instance()
            except Exception:                            # noqa: BLE001
                pass
            self.toast("已请求管理员权限，请在弹窗中确认", "info", 3200)
            QTimer.singleShot(600, self.quit_app)
            return True
        except Exception as exc:                        # noqa: BLE001
            self.toast(f"提权失败：{type(exc).__name__}: {exc}", "danger", 4200)
            return False

    def on_check_requested(self, identity: str) -> None:
        link = next((l for l in self.engine.links() if l["identity"] == identity), None)
        if not link:
            return
        target = "unused" if link["role"] == "aggregate" else "aggregate"
        self.on_role_requested(identity, target)

    def on_auto_weight_toggled(self, on: bool) -> None:
        self.engine.set_auto_weight(on)
        self.toast("自动权重已" + ("开启" if on else "关闭，权重已恢复手动值"), "success")
        self.tick()

    def on_select_all(self) -> None:
        n, msgs = self.engine.select_all()
        self.toast(f"已选择 {n} 条链路" + (f"；{'；'.join(msgs)}" if msgs else ""),
                   "success" if n >= 2 else "warning", 3800)
        self.tick()

    def on_clear_selection(self) -> None:
        self.engine.clear_selection()
        self.toast("已清除全部选择", "info")
        self.tick()

    def on_rescan(self) -> None:
        self.engine.scan()
        self.toast("正在重新检测网卡（约 1~3 秒）", "info")

    def on_run_health(self) -> None:
        self.engine.run_health()
        self.toast("体检进行中：逐条网卡访问 3 个异构目标…", "info", 3200)

    def on_alert_retry(self) -> None:
        snap = self.engine.snapshot()
        broken = [l for l in snap.get("links", []) if l.get("state") == "breaker"]
        if not broken:
            self.toast("当前没有处于熔断的链路", "info")
            return
        for link in broken:
            self.engine.retry_link(link["id"])
        self.toast(f"已重试 {len(broken)} 条链路", "success")
        self.tick()

    def open_mode_popover(self) -> None:
        pop = ModePopover(self.theme, self.engine.mode, self.engine.port,
                          self.engine.tun_blockers(), self,
                          udp_via_proxy=bool(self.cfg.get("tun.udp_via_proxy", False)),
                          block_quic=bool(self.cfg.get("tun.block_quic", True)))
        pop.applied.connect(self._apply_mode)
        pop.applied.connect(lambda _m: self._save_udp_settings(pop))
        # 居中显示：从徽标下方弹出会压住左侧卡片与选择行，用户反馈"遮挡"
        pop.adjustSize()
        geo = self.geometry()
        x = geo.x() + (geo.width() - pop.width()) // 2
        y = geo.y() + max(72, (geo.height() - pop.height()) // 2 - 20)
        pop.move(x, y)
        pop.exec()

    def _save_udp_settings(self, pop) -> None:
        """UDP / QUIC 开关写入配置；需要重启聚合才会重写 sing-box 规则。"""
        udp, quic = pop.udp_settings()
        changed = (bool(self.cfg.get("tun.udp_via_proxy", False)) != udp
                   or bool(self.cfg.get("tun.block_quic", True)) != quic)
        self.cfg.set("tun.udp_via_proxy", udp)
        self.cfg.set("tun.block_quic", quic)
        self.cfg.save()
        if changed:
            self.toast(("UDP 走聚合链路" if udp else "UDP 直连")
                       + ("，阻断 QUIC" if quic else "")
                       + "：重启聚合后生效", "success", 3400)

    def _apply_mode(self, mode: str) -> None:
        if mode == self.engine.mode:
            self.toast(f"当前已是 {MODE_NAMES.get(mode, mode)}", "info")
            return
        before = self.engine.mode
        # 选网卡模式但没有管理员权限 → 自动请求提权重启（UAC 弹窗即确认），
        # 省掉用户手动右键「以管理员身份运行」。
        # 前置判断：阻塞原因**只有权限**才提权；缺 sing-box 组件/有冲突软件时提权也没用。
        if mode == "tun" and not net.is_admin():
            others = [r for r in self.engine.tun_blockers() if "管理员" not in r]
            if not others:
                # set_mode 会被 tun_blockers 挡住（它要检查权限），所以直接写配置，
                # 让提权后的新进程按 mode=tun 启动。
                self.cfg.set("mode", "tun")
                self.cfg.save(force=True)
                self.toast("网卡模式需要管理员权限，正在请求提权…", "info", 3000)
                if self.request_admin_restart():
                    return
                # 用户拒绝 UAC / 策略限制 → **必须回滚**，否则配置里留下 tun，
                # 下次启动又会弹一次 UAC，而普通权限下 TUN 根本起不来。
                self.cfg.set("mode", before)
                self.cfg.save(force=True)
                self.toast("已取消提权，保持" + MODE_NAMES.get(before, before), "warning", 3800)
                return
        ok, err = self.engine.set_mode(mode)
        if not ok:
            notify(self, self.theme, "无法切换方案", err,
                   "切换方案必须先在底栏停止聚合，然后重试。", danger=True)
            return
        self.toast(f"方案已切换为 {MODE_NAMES.get(mode, mode)}，重启聚合后生效", "success")

    def show_aw_detail(self) -> None:
        snap = self.engine.snapshot()
        by_id = {l["identity"]: l for l in snap.get("links", [])}
        rows = []
        for item in snap.get("auto_table", []):
            link = by_id.get(item["identity"], {})
            rows.append({
                "name": item["name"], "current_share": item.get("current_share"),
                "health": item["health"], "rate": link.get("rate_in", 0),
                "latency": link.get("latency_ms", 0),
                "fail_rate": 0 if link.get("conns_total") in (None, 0)
                else link.get("fail_total", 0) / max(1, link.get("conns_total", 1)),
                "target_share": item.get("target_share"),
            })
        if not rows:
            for link in snap.get("links", []):
                if link["role"] == "aggregate":
                    rows.append({"name": link["name"], "current_share": link.get("share"),
                                 "health": 0.0, "rate": link.get("rate_in", 0),
                                 "latency": link.get("latency_ms", 0),
                                 "fail_rate": 0, "target_share": link.get("share")})
        AwDialog(self.theme, rows, snap.get("auto_adjusts", 0),
                 snap.get("auto_weight", False), self).exec()

    def open_logs(self) -> None:
        from PySide6.QtGui import QDesktopServices
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(log_dir())))

    def open_proxy_settings(self) -> None:
        """保留空实现以兼容旧调用点（v1.4.8 起界面已撤掉按钮）。"""
        return

    def apply_theme(self, key: str) -> None:
        if getattr(self, "_rebuilding", False):
            return
        if key == "system":
            key_name = "dark" if _system_dark() else "light"
        else:
            key_name = key
        if key_name == self.theme.name:
            self.toast("外观未变化", "info", 1200)
            return
        self._rebuilding = True
        try:
            self.theme.name = key_name
            current = self._current_page
            # 重建界面：旧控件在 setCentralWidget 时被销毁，必须在信号栈之外执行
            QTimer.singleShot(0, lambda: self._rebuild_after_theme(current))
        except Exception as exc:                        # noqa: BLE001
            self._rebuilding = False
            self.toast(f"切换外观失败：{exc}", "danger", 3000)

    def _rebuild_after_theme(self, current: str) -> None:
        try:
            self._build_ui()
            self.goto_page(current, initial=True)
            self.tick()
            self.toast("外观已切换", "success", 1600)
        except Exception as exc:                        # noqa: BLE001
            import traceback
            with open(log_dir() / "crash.log", "a", encoding="utf-8") as fh:
                fh.write(f"\n=== theme rebuild ===\n{traceback.format_exc()}")
            self.toast(f"切换外观失败：{type(exc).__name__}: {exc}", "danger", 3600)
        finally:
            self._rebuilding = False

    def show_main(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    # ------------------------------------------------------------------ 关闭 / 退出
    def closeEvent(self, ev) -> None:
        running = self.engine.state in (STATE_RUNNING, STATE_DEGRADED)
        minimize_to_tray = bool(self.cfg.get("settings.minimize_to_tray", True)) and \
            self.tray.isVisible()
        if running and bool(self.cfg.get("settings.close_confirm", True)):
            dlg = _CloseDialog(self.theme, self, minimize_to_tray)
            choice = dlg.exec()
            if dlg.choice == "tray" and minimize_to_tray:
                ev.ignore()
                self.hide()
                self.toast("已最小化到托盘，聚合仍在运行", "info")
                return
            if dlg.choice != "quit":
                ev.ignore()
                return
        elif not running and minimize_to_tray:
            ev.ignore()
            self.hide()
            return
        self.quit_app()

    def quit_app(self) -> None:
        self._save_geometry()
        self.engine.shutdown()
        if self.tray:
            self.tray.hide()
        QApplication.quit()

    def _save_geometry(self) -> None:
        g = self.geometry()
        self.cfg.set("ui.window", {"w": g.width(), "h": g.height(), "x": g.x(), "y": g.y()})
        self.cfg.save(force=True)


class _CloseDialog(QDialog):
    def __init__(self, theme: Theme, parent: QWidget, tray: bool):
        super().__init__(parent)
        self.choice = "cancel"
        t = theme.t
        self.setWindowTitle("聚合仍在运行")
        self.setMinimumWidth(460)
        self.setStyleSheet(f"QDialog{{background:{t['card']};}}")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 18, 20, 16)
        lay.setSpacing(10)
        head = QLabel("聚合仍在运行")
        head.setStyleSheet("font-size:15px;font-weight:500;")
        body = QLabel("直接关闭会让指向本程序的代理失效。若要关闭，请先停止聚合并恢复网络。")
        body.setWordWrap(True)
        body.setStyleSheet(f"color:{t['fg_muted']};font-size:12px;")
        lay.addWidget(head)
        lay.addWidget(body)
        row = QHBoxLayout()
        row.addStretch(1)
        stay = QPushButton("取消")
        stay.clicked.connect(self.reject)
        stop_quit = QPushButton("停止并退出")
        stop_quit.setObjectName("Danger")
        stop_quit.clicked.connect(lambda: self._done("quit"))
        row.addWidget(stay)
        if tray:
            tray_btn = QPushButton("最小化到托盘")
            tray_btn.setObjectName("Primary")
            tray_btn.clicked.connect(lambda: self._done("tray"))
            row.addWidget(tray_btn)
        row.addWidget(stop_quit)
        lay.addLayout(row)

    def _done(self, choice: str) -> None:
        self.choice = choice
        self.accept()


def running_started(win: "MainWindow") -> bool:
    return win.engine.state in (STATE_RUNNING, STATE_DEGRADED)


def _system_dark() -> bool:
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
            return winreg.QueryValueEx(k, "AppsUseLightTheme")[0] == 0
    except Exception:                                  # noqa: BLE001
        return False

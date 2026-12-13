"""五个页面：聚合 / 连接 / 体检 / 规则 / 设置。"""
from __future__ import annotations

import csv
import fnmatch
import os
import threading
import time
from typing import Dict, List, Optional

from PySide6.QtCore import QPoint, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QColor, QDesktopServices, QFont
from PySide6.QtCore import QUrl
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox, QCompleter,
                               QFileDialog, QFrame, QMenu,
                               QGridLayout, QHBoxLayout, QHeaderView, QLabel, QLayout, QLineEdit,
                               QListWidget, QListWidgetItem, QProgressDialog, QPushButton,
                               QScrollArea, QSizePolicy, QSpinBox, QTableWidget, QToolButton,
                               QTableWidgetItem, QVBoxLayout, QWidget)

from ..core import net
from ..core.config import app_dir, log_dir, tools_dir


def _rel_path(p) -> str:
    """把运行目录内的路径显示成 .\\run\\xxx（真正的绝对路径放 tooltip）。

    绝对路径是运行时按 exe 位置算出来的，不是硬编码；界面显示相对形式，
    换台电脑/换目录也不会让人以为写死了 E://。
    """
    try:
        return ".\\" + str(p.relative_to(app_dir()))
    except (ValueError, AttributeError):
        return str(p)
from .dialogs import AwDialog, MessageDialog, confirm, notify
from .theme import FONT_MONO, Theme
from .widgets import (Badge, Card, CheckRow, Dot, Legend, LinkCard, MiniCheck, Pill,
                      RateChart, ToggleSwitch, Toast, apply_shadow)

def columns_for(n: int) -> int:
    """链路卡片列数：不限网卡数量，按可读宽度给列数。

    1→1，2→2，3→3，4→2×2（最平衡），5 及以上→3 列 + 纵向滚动。
    """
    if n <= 1:
        return 1
    if n == 2:
        return 2
    if n == 3:
        return 3
    if n == 4:
        return 2
    return 3


class PageBase(QWidget):
    def __init__(self, ctx, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.ctx = ctx
        self.theme: Theme = ctx.theme
        self.setObjectName("Content")
        root = QVBoxLayout(self)
        root.setContentsMargins(14, 10, 14, 8)
        root.setSpacing(8)
        self.root = root

    def scroll_wrap(self) -> QVBoxLayout:
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        inner = QWidget()
        lay = QVBoxLayout(inner)
        lay.setContentsMargins(0, 0, 4, 0)
        lay.setSpacing(8)
        area.setWidget(inner)
        self.root.addWidget(area, 1)
        return lay

    def small_btn(self, text: str, slot=None, primary: bool = False) -> QPushButton:
        btn = QPushButton(text)
        btn.setObjectName("Primary" if primary else "Small")
        if slot:
            btn.clicked.connect(slot)
        return btn


# ------------------------------------------------------------------ 聚合页
class AggregatePage(PageBase):
    def __init__(self, ctx, parent=None):
        super().__init__(ctx, parent)
        self._cards: Dict[str, LinkCard] = {}
        self._order: List[str] = []
        self._grid_cols = 2
        inner = self.scroll_wrap()

        # ---- 自动权重条
        aw = QFrame()
        aw.setObjectName("FlatCard")
        awl = QHBoxLayout(aw)
        awl.setContentsMargins(12, 8, 12, 8)
        awl.setSpacing(10)
        self.aw_switch = ToggleSwitch(self.theme, self.ctx.engine.auto_enabled)
        self.aw_switch.toggled.connect(self.ctx.on_auto_weight_toggled)
        self.aw_title = QLabel("自动权重")
        self.aw_title.setStyleSheet("font-size:13px;font-weight:500;")
        self.aw_status = QLabel("")
        self.aw_status.setStyleSheet(
            f"color:{self.theme.color('fg_muted')};font-size:11px;")
        basis = QLabel("依据：吞吐余量 55% + 延迟 25% + 失败率 20%")
        basis.setStyleSheet(f"color:{self.theme.color('fg_muted')};font-size:11px;")
        detail = self.small_btn("查看依据", self.ctx.show_aw_detail)
        awl.addWidget(self.aw_switch)
        awl.addWidget(self.aw_title)
        awl.addWidget(self.aw_status)
        awl.addStretch(1)
        awl.addWidget(basis)
        awl.addWidget(detail)
        inner.addWidget(aw)

        # ---- 选择提示行
        hint_row = QHBoxLayout()
        hint_row.setSpacing(8)
        self.sel_pill = Pill("已选 0 / 共 0", "bad", self.theme)
        self.sel_hint = QLabel("")
        self.sel_hint.setStyleSheet(f"color:{self.theme.color('fg_muted')};font-size:11px;")
        hint_row.addWidget(self.sel_pill)
        hint_row.addWidget(self.sel_hint)
        self.demo_label = Badge("演示数据", "warning", self.theme)
        self.demo_label.setVisible(False)
        hint_row.addWidget(self.demo_label)
        self.ignored_label = QLabel("")
        self.ignored_label.setStyleSheet(
            f"color:{self.theme.color('fg_muted')};font-size:11px;")
        hint_row.addWidget(self.ignored_label)
        hint_row.addStretch(1)
        hint_row.addWidget(self.small_btn("全选可用", self.ctx.on_select_all))
        hint_row.addWidget(self.small_btn("均分占比", self.ctx.on_equalize_shares))
        hint_row.addWidget(self.small_btn("清除", self.ctx.on_clear_selection))
        hint_row.addWidget(self.small_btn("重新检测", self.ctx.on_rescan))
        inner.addLayout(hint_row)

        self.hint_box = QFrame()
        self.hint_box.setObjectName("HintBox")
        self.hint_box.setStyleSheet(
            f"QFrame#HintBox{{background:{self.theme.color('primary_surface')};"
            f"border:1px solid {self.theme.color('primary_surface')};border-radius:8px;}}")
        hl = QHBoxLayout(self.hint_box)
        hl.setContentsMargins(12, 4, 12, 4)
        self.hint_text = QLabel("")
        self.hint_text.setWordWrap(False)      # 单行：多行会挤掉活动连接表（实测）
        self.hint_text.setStyleSheet(
            f"color:{self.theme.color('primary')};font-size:11px;")
        hl.addWidget(self.hint_text)
        self.hint_box.setVisible(False)
        inner.addWidget(self.hint_box)

        # ---- 同源聚合（共享出口）开关：检测到同出口链路或已开启时出现
        self.shared_box = QFrame()
        self.shared_box.setObjectName("WarningBox")
        self.shared_box.setVisible(False)
        sl = QHBoxLayout(self.shared_box)
        sl.setContentsMargins(12, 8, 12, 8)
        sl.setSpacing(10)
        icon = QLabel("!")
        icon.setFixedSize(18, 18)
        icon.setAlignment(Qt.AlignCenter)
        icon.setObjectName("WarnDot")
        self.shared_title = QLabel("同源聚合（共享出口）")
        self.shared_title.setStyleSheet("font-size:12px;font-weight:500;")
        self.shared_title.setWordWrap(True)
        self.shared_chk = CheckRow(self.theme, "允许同源聚合", "")
        self.shared_chk.toggled.connect(self.ctx.on_allow_shared_toggled)
        help_btn = QPushButton("了解风险")
        help_btn.setObjectName("Link")
        help_btn.clicked.connect(self.ctx.show_shared_help)
        sl.addWidget(icon, 0, Qt.AlignVCenter)
        sl.addWidget(self.shared_title, 1)
        sl.addWidget(help_btn, 0, Qt.AlignVCenter)
        sl.addWidget(self.shared_chk, 0, Qt.AlignVCenter)
        inner.addWidget(self.shared_box)

        # ---- 链路卡片网格
        self.grid_host = QWidget()
        self.grid = QGridLayout(self.grid_host)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setHorizontalSpacing(10)
        self.grid.setVerticalSpacing(10)
        self.grid_host.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Maximum)
        inner.addWidget(self.grid_host)

        self.empty_card = QFrame()
        self.empty_card.setObjectName("FlatCard")
        el = QVBoxLayout(self.empty_card)
        el.setContentsMargins(14, 22, 14, 22)
        self.empty_title = QLabel("正在检测网卡…")
        self.empty_title.setStyleSheet("font-size:13px;font-weight:500;")
        self.empty_desc = QLabel("首次扫描需要枚举网卡并探测出口，约 1~3 秒。")
        self.empty_desc.setWordWrap(True)
        self.empty_desc.setStyleSheet(
            f"color:{self.theme.color('fg_muted')};font-size:11px;")
        el.addWidget(self.empty_title)
        el.addWidget(self.empty_desc)
        self.empty_card.setVisible(False)
        inner.addWidget(self.empty_card)

        # ---- 速率曲线
        chart_card = Card(self.theme)
        head = QHBoxLayout()
        head.setSpacing(10)
        title = QLabel("实时速率 · 最近 60 秒")
        title.setObjectName("CardTitle")
        self.legend = Legend(self.theme)
        self.chart_note = QLabel("")
        self.chart_note.setStyleSheet(
            f"color:{self.theme.color('fg_muted')};font-size:11px;")
        head.addWidget(title)
        head.addStretch(1)
        head.addWidget(self.chart_note)
        head.addWidget(self.legend)
        chart_card.body.addLayout(head)
        self.chart = RateChart(self.theme)
        self.chart.setMinimumHeight(56)
        self.chart.setMaximumHeight(64)
        chart_card.body.addWidget(self.chart)
        inner.addWidget(chart_card)

        # ---- 活动连接
        conn_card = Card(self.theme)
        ch = QHBoxLayout()
        ctitle = QLabel("活动连接")
        ctitle.setObjectName("CardTitle")
        self.conn_meta = QLabel("0 条")
        self.conn_meta.setStyleSheet(
            f"color:{self.theme.color('fg_muted')};font-size:11px;")
        allbtn = QPushButton("查看全部 →")
        allbtn.setObjectName("Link")
        allbtn.clicked.connect(lambda: self.ctx.goto_page("connections"))
        ch.addWidget(ctitle)
        ch.addStretch(1)
        ch.addWidget(self.conn_meta)
        ch.addWidget(allbtn)
        conn_card.body.addLayout(ch)
        self.conn_table = self._make_conn_table()
        conn_card.body.addWidget(self.conn_table, 1)
        # 连接卡吃掉剩余高度：窗口大时多显示几行，而不是在底部留一大片空白
        inner.addWidget(conn_card, 1)

    def _make_conn_table(self) -> QTableWidget:
        t = QTableWidget(0, 4)
        t.setHorizontalHeaderLabels(["进程", "目标", "出口", "速率"])
        t.verticalHeader().setVisible(False)
        t.setEditTriggers(QAbstractItemView.NoEditTriggers)
        t.setSelectionMode(QAbstractItemView.NoSelection)
        t.setShowGrid(False)
        t.setFocusPolicy(Qt.NoFocus)
        t.horizontalHeader().setSectionResizeMode(0, QHeaderView.Fixed)
        t.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        t.horizontalHeader().setSectionResizeMode(2, QHeaderView.Fixed)
        t.horizontalHeader().setSectionResizeMode(3, QHeaderView.Fixed)
        t.setColumnWidth(0, 120)
        t.setColumnWidth(2, 92)
        t.setColumnWidth(3, 92)
        t.horizontalHeader().setFixedHeight(22)
        t.setMinimumHeight(23 + 20 * 2 + 2)      # 至少显示 2 行（矮窗口不塌）
        t.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        t.verticalHeader().setDefaultSectionSize(20)
        return t

    # ------------------------------------------------------------------
    def rebuild_cards(self, links: List[Dict]) -> None:
        order = [l["identity"] for l in links]
        if order != self._order:
            self._order = order
            while self.grid.count():
                item = self.grid.takeAt(0)
                w = item.widget()
                if w:
                    w.deleteLater()
            self._cards.clear()
            cols = columns_for(len(links))
            self._grid_cols = cols
            for idx, link in enumerate(links):
                card = LinkCard(self.theme, link)
                card.roleRequested.connect(self.ctx.on_role_requested)
                card.weightRequested.connect(self.ctx.on_weight_requested)
                card.checkRequested.connect(self.ctx.on_check_requested)
                self.grid.addWidget(card, idx // cols, idx % cols)
                self._cards[link["identity"]] = card
            for c in range(cols):
                self.grid.setColumnStretch(c, 1)

    def refresh(self, snap: Dict) -> None:
        links = snap.get("links", [])
        self.rebuild_cards(links)
        has_links = bool(links)
        self.grid_host.setVisible(has_links)
        self.empty_card.setVisible(not has_links)
        if not has_links:
            scanning = snap.get("scanning")
            self.empty_title.setText("正在检测网卡…" if scanning else "没有可用链路")
            self.empty_desc.setText(
                "正在枚举物理网卡并探测公网出口，约 1~3 秒。"
                if scanning else
                "未找到已连接的物理网卡（虚拟网卡与未连接接口已自动排除）。"
                "请确认网线或 Wi-Fi 已连接后点「重新检测」。")
        running = snap.get("state") in ("running", "degraded")
        n, total = snap.get("selected", 0), snap.get("total", 0)
        total_share = sum(float(l.get("share", 0) or 0) for l in links
                          if l["role"] == "aggregate")
        for link in links:
            card = self._cards.get(link["identity"])
            if card:
                card.update_data(link, running)

        self.sel_pill.apply("bad" if n == 0 else ("warning" if n == 1 else "success"),
                            f"已选 {n} / 共 {total}")
        if n == 0:
            text, color = "未选择任何链路：无法启动聚合", self.theme.color("danger")
        elif n == 1:
            text, color = "只选了 1 条链路：将退化为单链路，无聚合收益", \
                self.theme.color("warning")
        else:
            text, color = "勾选网卡即可参与聚合，改动自动保存（重启聚合后生效）", \
                self.theme.color("fg_muted")
        if n:
            text += f" · 占比合计 {total_share:.0f}%"
        self.sel_hint.setText(text)
        self.sel_hint.setStyleSheet(f"color:{color};font-size:11px;")
        ignored = snap.get("ignored", 0)
        self.ignored_label.setText(f"已忽略 {ignored} 个接口" if ignored else "")

        groups = snap.get("shared_groups") or {}
        allow_shared = bool(snap.get("allow_shared_egress"))
        show_shared = bool(groups) or allow_shared
        self.shared_box.setVisible(show_shared)
        if show_shared:
            self.shared_chk.blockSignals(True)
            self.shared_chk.setChecked(allow_shared)
            self.shared_chk.blockSignals(False)
            if groups:
                detail = "；".join(f"{ip}（{'、'.join(names)}）" for ip, names in groups.items())
                self.shared_title.setText(f"共用出口 {detail} · 默认只允许一条参与")
            else:
                self.shared_title.setText("同源聚合已开启，当前未检测到共用出口")
        self.demo_label.setVisible(bool(snap.get("demo")))
        no_traffic = running and not snap.get("conn_count")
        started = float(snap.get("tun_started_at") or 0.0)
        # 只在启动后 60 秒内提示"需重启程序"，之后收起，避免长期挤占布局
        tun_fresh = running and snap.get("mode") == "tun" and (
            not started or time.time() - started < 60)
        same = snap.get("same_subnet") or []
        self.hint_box.setVisible(bool(same) or tun_fresh or no_traffic)
        # 同网段属于"要处理的问题"，用警示色而不是普通提示色
        if bool(same) != bool(getattr(self, "_hint_warn", False)):
            self._hint_warn = bool(same)
            key = "warning_surface" if same else "primary_surface"
            txt = "warning" if same else "primary"
            self.hint_box.setStyleSheet(
                f"QFrame#HintBox{{background:{self.theme.color(key)};"
                f"border:1px solid {self.theme.color(key)};border-radius:8px;}}")
            self.hint_text.setStyleSheet(
                f"color:{self.theme.color(txt)};font-size:11px;")
        if same:
            g = same[0]
            gws = g.get("gateways") or []
            if len(gws) == 1:
                self.hint_text.setText(
                    f"同网段同网关：{'、'.join(g['names'])} 都在 {g['network']} → {gws[0]}，"
                    "两台路由器抢同一网关，聚合会时好时坏；"
                    "建议把其中一台路由器 LAN 改成 192.168.1.1 后重连")
            else:
                self.hint_text.setText(
                    f"同网段：{'、'.join(g['names'])} 都在 {g['network']}，"
                    "Windows 只有一条优选路由（程序已固定出接口）；"
                    "若两者其实是同一路由器/同一上行，叠加不会有增益")
        elif tun_fresh:
            # 用户实测痛点："Steam 只有重启后才生效，没有任何提醒"
            self.hint_text.setText(
                "网卡模式只接管新连接：已运行的 Steam / 浏览器需重启一次才全走聚合；"
                "UDP 直连不叠加，QUIC 已阻断回落 TCP")
        elif no_traffic:
            self.hint_text.setText(
                "聚合已就绪，但还没有程序经过代理：把浏览器/下载工具的 HTTP 代理设为 "
                f"{snap.get('host', '127.0.0.1')}:{snap.get('port', 7890)}"
                "（SOCKS5 同端口也可）；想让所有程序都走聚合，请用顶栏「网卡模式」。")

        on = snap.get("auto_weight")
        if self.aw_switch.isChecked() != on:
            self.aw_switch.blockSignals(True)
            self.aw_switch.setChecked(on)
            self.aw_switch.blockSignals(False)
        if on:
            self.aw_status.setText(f"已启用 · 已调整 {snap.get('auto_adjusts', 0)} 次")
            self.aw_status.setStyleSheet(
                f"color:{self.theme.color('success')};font-size:11px;")
        else:
            self.aw_status.setText("未启用：使用手动设定的占比")
            self.aw_status.setStyleSheet(
                f"color:{self.theme.color('fg_muted')};font-size:11px;")
        self.aw_switch.setEnabled(snap.get("state") in ("running", "degraded", "stopped", "error"))

        # 曲线
        aggs = [l for l in links if l["role"] == "aggregate"]
        hist = snap.get("history", {})
        series = []
        legend = []
        for link in aggs:
            color = self.theme.series(link["id"] - 1)
            series.append({"name": link["name"], "color": color,
                           "data": hist.get(link["identity"], [])})
            legend.append((link["name"], color))
        self.legend.set_items(legend)
        running = snap.get("state") in ("running", "degraded")
        total_in = snap.get("total_in", 0.0) / 1e6
        total_out = snap.get("total_out", 0.0) / 1e6
        self.chart.set_series(
            series if running else [],
            "启动聚合后显示实时速率曲线" if not running else "数据不足，正在采集…")
        nic_in = snap.get("nic_total_in", 0.0) / 1e6
        nic_out = snap.get("nic_total_out", 0.0) / 1e6
        self.chart_note.setText(
            f"网卡 {nic_in:.1f}↓/{nic_out:.1f}↑ · 聚合 {total_in:.1f}↓/{total_out:.1f}↑ MB/s"
            if running else "")

        # 活动连接：行数随卡片高度自适应（窗口大就多显示，最小 2 行）
        t = self.conn_table
        rows = max(2, min(12, (t.height() - 25) // 20))
        conns = snap.get("conns", [])[:rows]
        t.setRowCount(max(1, len(conns)))
        if not conns:
            t.setRowCount(1)
            item = QTableWidgetItem("暂无活动连接" if not running else "等待连接…")
            item.setForeground(QColor(self.theme.color("fg_muted")))
            t.setItem(0, 0, item)
            t.setSpan(0, 0, 1, 4)
        else:
            if t.rowSpan(0, 0):
                t.setSpan(0, 0, 1, 1)
            for r, conn in enumerate(conns):
                vals = [conn.get("process", ""), conn.get("target", ""),
                        conn.get("link", ""),
                        f"{conn.get('down_rate', 0) / 1e6:.1f} MB/s"]
                for cidx, val in enumerate(vals):
                    item = QTableWidgetItem(val)
                    if cidx == 1:
                        f = QFont(FONT_MONO.split(",")[0].strip('"'))
                        f.setPixelSize(11)
                        item.setFont(f)
                        item.setForeground(QColor(self.theme.color("fg_muted")))
                    elif cidx in (2, 3):
                        item.setForeground(QColor(self.theme.color("fg_muted")))
                    t.setItem(r, cidx, item)
        self.conn_meta.setText(f"{snap.get('conn_count', 0)} 条 · 显示前 {len(conns)}")

# ------------------------------------------------------------------ 连接页
class ConnectionsPage(PageBase):
    def __init__(self, ctx, parent=None):
        super().__init__(ctx, parent)
        bar = QHBoxLayout()
        bar.setSpacing(8)
        title = QLabel("连接")
        title.setObjectName("SectionTitle")
        self.meta = QLabel("")
        self.meta.setStyleSheet(f"color:{self.theme.color('fg_muted')};font-size:11px;")
        # v1.4.6：移除「按进程聚合」（用户反馈用途不明；连接表本身已按进程分列）
        export = self.small_btn("导出 CSV", self.export_csv)
        bar.addWidget(title)
        bar.addWidget(self.meta)
        bar.addStretch(1)
        bar.addWidget(export)
        self.root.addLayout(bar)

        card = Card(self.theme)
        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels(
            ["进程", "目标", "出口", "下行", "上行", "时长", "协议"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setShowGrid(False)
        self.table.setSortingEnabled(True)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        for i in (0, 2, 3, 4, 5, 6):
            self.table.horizontalHeader().setSectionResizeMode(i, QHeaderView.Fixed)
        for i, w in ((0, 130), (2, 100), (3, 100), (4, 90), (5, 80), (6, 80)):
            self.table.setColumnWidth(i, w)
        self.table.itemSelectionChanged.connect(self._show_detail)
        card.body.addWidget(self.table, 1)
        self.root.addWidget(card, 1)

        detail_row = QHBoxLayout()
        detail_row.setSpacing(10)
        copy = self.small_btn("复制详情", self.copy_detail)
        self.detail = QLabel("选择一条连接查看详情")
        self.detail.setStyleSheet(
            f"color:{self.theme.color('fg_muted')};font-size:11px;font-family:{FONT_MONO};")
        detail_row.addWidget(copy)
        detail_row.addWidget(self.detail, 1)
        self.root.addLayout(detail_row)
        self._rows: List[Dict] = []

    def refresh(self, snap: Dict) -> None:
        conns = snap.get("conns", [])
        self._rows = conns
        self.meta.setText(f"{len(conns)} 条活动 · 累计 {snap.get('total_conns', 0)} 条"
                          f" · 直连 {snap.get('direct_conns', 0)} 条")
        if not conns:
            self.table.setSortingEnabled(False)
            self.table.setRowCount(1)
            msg = ("当前没有连接经过代理：把浏览器/下载工具的代理设为 127.0.0.1:7890，"
                   "或用网卡模式接管。直连的下载工具不会出现在这里。"
                   if snap.get("state") in ("running", "degraded")
                   else "未启动聚合：启动后这里会显示每条连接走的是哪条链路。")
            item = QTableWidgetItem(msg)
            item.setForeground(QColor(self.theme.color("fg_muted")))
            self.table.setItem(0, 0, item)
            self.table.setSpan(0, 0, 1, 7)
            self.table.setSortingEnabled(True)
            return
        if self.table.rowSpan(0, 0):
            self.table.setSpan(0, 0, 1, 1)
        self.table.setSortingEnabled(False)
        self.table.setRowCount(len(conns))
        for r, c in enumerate(conns):
            vals = [c.get("process", ""), c.get("target", ""), c.get("link", ""),
                    f"{c.get('down_rate', 0) / 1e6:.2f} MB/s",
                    f"{c.get('up_rate', 0) / 1e6:.2f} MB/s",
                    f"{c.get('duration', 0):.0f}s", c.get("protocol", "")]
            for cidx, val in enumerate(vals):
                item = QTableWidgetItem(val)
                if cidx == 1:
                    item.setForeground(QColor(self.theme.color("fg_muted")))
                if cidx in (3, 4, 5):
                    item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                self.table.setItem(r, cidx, item)
        self.table.setSortingEnabled(True)

    def _current(self) -> Optional[Dict]:
        row = self.table.currentRow()
        if 0 <= row < len(self._rows):
            return self._rows[row]
        return None

    def _show_detail(self) -> None:
        c = self._current()
        if not c:
            self.detail.setText("选择一条连接查看详情")
            return
        self.detail.setText(
            f"#{c.get('cid')} {c.get('process')} → {c.get('target')} · 出口 {c.get('link')}"
            f" · 下 {c.get('down', 0) / 1e6:.2f} MB · 上 {c.get('up', 0) / 1e6:.2f} MB"
            f" · 建立于 {c.get('started_at')}")

    def copy_detail(self) -> None:
        c = self._current()
        if not c:
            self.ctx.toast("请先选择一条连接", "info")
            return
        from PySide6.QtGui import QGuiApplication
        text = (f"进程 {c.get('process')}\n目标 {c.get('target')}\n出口 {c.get('link')}\n"
                f"下行 {c.get('down_rate', 0) / 1e6:.2f} MB/s\n"
                f"上行 {c.get('up_rate', 0) / 1e6:.2f} MB/s\n"
                f"累计 下 {c.get('down', 0)} / 上 {c.get('up', 0)} 字节\n"
                f"建立 {c.get('started_at')} · 时长 {c.get('duration', 0):.0f}s")
        QGuiApplication.clipboard().setText(text)
        self.ctx.toast("连接详情已复制", "success")

    def export_csv(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self, "导出连接列表", os.path.expanduser(
                f"~/connections_{time.strftime('%Y%m%d_%H%M%S')}.csv"), "CSV (*.csv)")
        if not path:
            return
        with open(path, "w", newline="", encoding="utf-8-sig") as fh:
            w = csv.writer(fh)
            w.writerow(["进程", "目标", "出口", "下行B/s", "上行B/s", "时长s", "协议", "建立时间"])
            for c in self._rows:
                w.writerow([c.get("process"), c.get("target"), c.get("link"),
                            int(c.get("down_rate", 0)), int(c.get("up_rate", 0)),
                            c.get("duration"), c.get("protocol"), c.get("started_at")])
        self.ctx.toast(f"已导出 {len(self._rows)} 条连接", "success")


# ------------------------------------------------------------------ 体检页
class HealthPage(PageBase):
    def __init__(self, ctx, parent=None):
        super().__init__(ctx, parent)
        bar = QHBoxLayout()
        bar.setSpacing(8)
        title = QLabel("链路体检")
        title.setObjectName("SectionTitle")
        self.meta = QLabel("尚未体检")
        self.meta.setStyleSheet(f"color:{self.theme.color('fg_muted')};font-size:11px;")
        self.run_btn = self.small_btn("立即体检", self.ctx.on_run_health, primary=True)
        self.txt_btn = self.small_btn("导出 TXT", lambda: self.export("txt"))
        self.json_btn = self.small_btn("导出 JSON", lambda: self.export("json"))
        bar.addWidget(title)
        bar.addWidget(self.meta)
        bar.addStretch(1)
        bar.addWidget(self.run_btn)
        bar.addWidget(self.txt_btn)
        bar.addWidget(self.json_btn)
        self.root.addLayout(bar)

        card = Card(self.theme)
        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels(
            ["链路", "本机 IP", "状态", "公网出口", "IPv6", "延迟 / 丢包",
             "说明（NAT / 失败原因 / 同源）"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setShowGrid(False)
        self.table.setWordWrap(True)
        self.table.horizontalHeader().setSectionResizeMode(6, QHeaderView.Stretch)
        for i in (0, 1, 2, 3, 4, 5):
            self.table.horizontalHeader().setSectionResizeMode(i, QHeaderView.Fixed)
        for i, w in ((0, 84), (1, 112), (2, 132), (3, 136), (4, 46), (5, 118)):
            self.table.setColumnWidth(i, w)
        card.body.addWidget(self.table, 1)
        hint = QLabel("体检会逐条网卡访问 3 个异构目标（阿里DNS / DNSPod / 百度门户），"
                      "只发 TCP 握手，不下载内容；同源链路会被标注为不可同时参与。")
        hint.setWordWrap(True)
        hint.setStyleSheet(f"color:{self.theme.color('fg_muted')};font-size:11px;")
        card.body.addWidget(hint)
        self.root.addWidget(card, 1)

        self.summary = QLabel("提示：估计增益只有在选出 2 条以上独立出口后才有效。")
        self.summary.setWordWrap(True)
        self.summary.setStyleSheet(f"color:{self.theme.color('fg_muted')};font-size:11px;")
        self.root.addWidget(self.summary)
        self._data: Dict = {}

    def refresh(self, snap: Dict) -> None:
        running = snap.get("health_running")
        self.run_btn.setEnabled(not running)
        self.run_btn.setText("体检中…" if running else "立即体检")
        data = snap.get("health") or {}
        if not data or data is self._data:
            return
        self._data = data
        rows = data.get("rows", [])
        if not rows:
            self.table.setRowCount(1)
            item = QTableWidgetItem("尚未体检：点右上「立即体检」检查拓扑、出口、IPv6、质量与 NAT")
            item.setForeground(QColor(self.theme.color("fg_muted")))
            self.table.setItem(0, 0, item)
            self.table.setSpan(0, 0, 1, 7)
            return
        self.table.setSpan(0, 0, 1, 1)
        self.meta.setText(f"{data.get('at', '')} · 耗时 {data.get('elapsed_ms', 0)} ms")
        self.table.setRowCount(len(rows))
        for r, row in enumerate(rows):
            status = str(row.get("status", ""))
            note = str(row.get("note", "") or "")
            if "同源" in note:
                status = status + " · 同源"
            elif "计费" in note:
                status = status + " · 计费"
            detail = str(row.get("detail", "") or row.get("note", "") or "")
            topo = str(row.get("topology", ""))
            nat = str(row.get("nat", "") or "")
            delay = str(row.get("quality", "") or "—")
            loss = str(row.get("loss", "") or "")
            detail_full = "；".join(x for x in (f"NAT {nat}" if nat and nat != "—" else "",
                                               detail) if x)
            vals = [row.get("name", ""), row.get("ip", ""), status,
                    row.get("egress", ""), row.get("ipv6", ""),
                    f"{delay} · {loss}" if loss else delay,
                    detail_full]
            for cidx, val in enumerate(vals):
                item = QTableWidgetItem(str(val))
                if cidx == 2:
                    if "同源" in str(val) or "计费" in str(val):
                        item.setForeground(QColor(self.theme.color("warning")))
                    else:
                        if str(val).startswith("正常"):
                            color = "success"
                        elif "部分" in str(val):
                            color = "warning"
                        elif "离线" in str(val):
                            color = "fg_muted"
                        else:
                            color = "danger"
                        item.setForeground(QColor(self.theme.color(color)))
                if cidx == 4:
                    item.setForeground(QColor(self.theme.color("fg_muted")))
                if cidx == 6:
                    item.setForeground(QColor(self.theme.color(
                        "warning" if detail else "fg_muted")))
                    if detail_full:
                        item.setToolTip(detail_full)
                if cidx == 1:
                    item.setToolTip(topo)          # 完整子网 + 网关
                if cidx == 3:
                    item.setForeground(QColor(self.theme.color("fg_muted")))
                self.table.setItem(r, cidx, item)
        self.table.resizeRowsToContents()      # 说明列可换行，行高随内容
        indep = data.get("independent", 0)
        same = data.get("same_source") or {}
        same_txt = ("；同源：" + "、".join(f"{k}（{'/'.join(v)}）" for k, v in same.items())) if same else ""
        self.summary.setText(
            f"独立出口 {indep} 条 · 理论增益上限 {data.get('gain_bound', 0)}x{same_txt}。"
            f" 理论值来自出口独立性，实际增益以运行时实测为准（低于 1.15x 只显示「主备」）。")

    def export(self, fmt: str) -> None:
        if not self._data:
            self.ctx.toast("请先执行体检", "warning")
            return
        default = os.path.expanduser(
            f"~/multilink_health_{time.strftime('%Y%m%d_%H%M%S')}.{fmt}")
        path, _ = QFileDialog.getSaveFileName(self, "导出体检报告", default,
                                              f"{fmt.upper()} (*.{fmt})")
        if not path:
            return
        try:
            self.ctx.engine.export_health(path, fmt)
            self.ctx.toast(f"报告已导出：{os.path.basename(path)}", "success")
        except Exception as exc:                       # noqa: BLE001
            notify(self, self.theme, "导出失败", f"{type(exc).__name__}: {exc}", danger=True)


# ------------------------------------------------------------------ 规则页
class ProcessPickerPopup(QFrame):
    """进程多选浮层：搜索框（支持 wechat* 通配）+ 勾选列表 + 限高滚动。

    为什么不用 QComboBox / QMenu（两次踩坑）：
      1. 系统深色模式下 QComboBox 的 popup 被系统调色板覆盖成黑底黑字
         （用户截图："白色 UI 搜索后出现黑色候选框"）；
      2. 进程数百个时 QMenu 会撑满整个屏幕并自动分成多列（用户拍照反馈
         "弹出 UI 太丑、太大"）。
    这里全部用主题 QSS 自绘、固定宽高，浅色/深色都稳定。
    """

    WIDTH = 348
    LIST_H = 216

    def __init__(self, picker: "ProcessMultiPicker"):
        super().__init__(picker, Qt.Popup | Qt.FramelessWindowHint)
        self.picker = picker
        self.theme = picker.theme
        t = self.theme.t
        # 不透明窗口：早先用 WA_TranslucentBackground + QGraphicsDropShadowEffect，
        # 在部分机器上阴影残影会糊成一块灰、边框看着像"透明框"（用户截图）。
        # 这里跟方案弹窗一样直接给背景色 + 1px 边框，渲染最稳。
        self.setObjectName("PickRoot")
        self.setStyleSheet(
            f"QFrame#PickRoot{{background:{t['card']};"
            f"border:1px solid {t['border']};}}")
        self.setFixedWidth(self.WIDTH)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 10, 10, 9)
        lay.setSpacing(7)

        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索进程，或输入通配（如 wechat*）回车")
        self.search.setFixedHeight(30)
        self.search.setStyleSheet(
            f"QLineEdit{{background:{t['input']};border:1px solid {t['border']};"
            f"border-radius:6px;padding:0 8px;font-size:12px;color:{t['fg']};}}"
            f"QLineEdit:focus{{border-color:{t['primary']};}}")
        self.search.textChanged.connect(self._reload)
        self.search.returnPressed.connect(self._on_enter)
        lay.addWidget(self.search)

        self.list = QListWidget()
        self.list.setFixedHeight(self.LIST_H)
        self.list.setUniformItemSizes(True)
        self.list.setFocusPolicy(Qt.NoFocus)
        self.list.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.list.setStyleSheet(
            f"QListWidget{{background:{t['card']};border:none;outline:none;}}"
            f"QListWidget::item{{border-radius:5px;"
            f"color:{t['fg']};font-size:12px;}}"
            f"QListWidget::item:hover{{background:{t['muted']};}}"
            f"QListWidget::item:selected{{background:{t['secondary']};color:{t['fg']};}}")
        self.list.itemClicked.connect(self._on_clicked)
        lay.addWidget(self.list)

        foot = QHBoxLayout()
        foot.setSpacing(6)
        self.count = QLabel("")
        self.count.setStyleSheet(f"color:{t['fg_muted']};font-size:11px;")
        clear = QPushButton("清空")
        clear.setObjectName("Small")
        clear.setFixedHeight(26)
        clear.clicked.connect(self._clear)
        ok = QPushButton("确定")
        ok.setObjectName("Primary")
        ok.setFixedHeight(26)
        ok.clicked.connect(self.close)
        foot.addWidget(self.count)
        foot.addStretch(1)
        foot.addWidget(clear)
        foot.addWidget(ok)
        lay.addLayout(foot)

        self._reload()

    # ------------------------------------------------------------------ 列表
    def _hit(self, name: str, pat: str) -> bool:
        """通配匹配：wechat* 走 fnmatch，普通词也能按子串命中。"""
        low = pat.lower()
        return fnmatch.fnmatch(name.lower(), low) or low in name.lower()

    def _pool(self) -> List[str]:
        return list(dict.fromkeys(list(self.picker._custom) + list(self.picker._names)))

    def _reload(self) -> None:
        pat = self.search.text().strip()
        self.list.clear()
        shown = 0
        for name in self._pool():
            if pat and not self._hit(name, pat):
                continue
            self._add_item(name, name)
            shown += 1
        # 输入带通配符时，即使已有命中项也让用户能加通配规则（如 wechat*）
        if pat and (shown == 0 or any(ch in pat for ch in "*?[]")):
            self._add_item(f'＋ 用通配 "{pat}"', pat, new=True)
        # 结果少时列表收窄，避免留一大片空白；窗口高度只在打开时 adjustSize 一次，
        # 搜索过程中不再改窗口尺寸（反复 resize 在个别机器上会留下残影/压缩）。
        rows = max(1, self.list.count())
        self.list.setFixedHeight(min(self.LIST_H, rows * 26 + 8))
        self._update_foot()

    def _add_item(self, label: str, name: str, new: bool = False) -> None:
        on = bool(self.picker._selected.get(name))
        item = QListWidgetItem(("●  " if on else "○  ") + label)
        item.setData(Qt.UserRole, name)
        item.setData(Qt.UserRole + 1, new)
        item.setSizeHint(QSize(0, 26))
        item.setToolTip(name if not new else "回车即添加这个通配")
        if on:
            item.setForeground(QColor(self.theme.color("primary")))
        self.list.addItem(item)

    def _on_clicked(self, item) -> None:
        name = item.data(Qt.UserRole)
        if not name:
            return
        was_new = bool(item.data(Qt.UserRole + 1))
        on = bool(self.picker._selected.get(name))
        self.picker._selected[name] = not on
        if not on and name not in self.picker._names and name not in self.picker._custom:
            self.picker._custom.append(name)
        if was_new:
            self.search.blockSignals(True)
            self.search.clear()
            self.search.blockSignals(False)
        self._reload()
        self.picker._update_text()

    def _on_enter(self) -> None:
        pat = self.search.text().strip()
        if not pat:
            return
        pool = self._pool()
        if pat in pool:
            self.picker._selected[pat] = True
        elif any(ch in pat for ch in "*?[]"):
            if pat not in self.picker._custom:
                self.picker._custom.append(pat)
            self.picker._selected[pat] = True
        elif self.list.count():
            name = self.list.item(0).data(Qt.UserRole)
            self.picker._selected[name] = True
        else:
            return
        self.search.blockSignals(True)
        self.search.clear()
        self.search.blockSignals(False)
        self._reload()
        self.picker._update_text()

    def _clear(self) -> None:
        for key in list(self.picker._selected):
            self.picker._selected[key] = False
        self.search.clear()
        self._reload()
        self.picker._update_text()

    def _update_foot(self) -> None:
        n = len(self.picker.selected())
        self.count.setText(f"已选 {n} 项" if n else "未选")

    def popup_at(self, btn: QWidget) -> None:
        self.search.blockSignals(True)
        self.search.clear()
        self.search.blockSignals(False)
        self._reload()
        self.adjustSize()
        gp = btn.mapToGlobal(QPoint(0, btn.height() + 4))
        scr = QApplication.screenAt(gp) or QApplication.primaryScreen()
        if scr is not None:
            geo = scr.availableGeometry()
            w, h = self.width(), self.height()
            x = max(geo.left() + 8, min(gp.x(), geo.right() - w - 8))
            y = gp.y()
            if y + h > geo.bottom() - 8:
                y = max(geo.top() + 8, btn.mapToGlobal(QPoint(0, 0)).y() - h - 4)
            self.move(x, y)
        else:
            self.move(gp)
        self.show()
        self.search.setFocus(Qt.PopupFocusReason)


class ProcessMultiPicker(QToolButton):
    """进程多选按钮：点开是带搜索/通配的弹层，可一次勾多个。

    「添加」按钮只负责把已勾选项写入名单，选择动作本身在弹层里完成。
    """

    def __init__(self, theme, placeholder: str = "选择进程", parent=None):
        super().__init__(parent)
        self.theme = theme
        self._placeholder = placeholder
        self._names: List[str] = []
        self._selected: Dict[str, bool] = {}
        self._custom: List[str] = []
        self._popup: Optional[ProcessPickerPopup] = None
        self.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.setArrowType(Qt.DownArrow)
        self.setCursor(Qt.PointingHandCursor)
        self.setMinimumHeight(30)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setToolTip("点开可搜索进程名，支持 wechat* 这类通配；勾选可多选")
        self.clicked.connect(self.open_popup)
        self._update_text()

    def set_processes(self, names) -> None:
        """只更新候选池。

        已勾选项和手输通配必须保留 —— 规则页每 10 秒重扫进程，
        旧实现重建菜单会把用户刚输入的通配冲掉（BUG-34）。
        """
        self._names = list(names)
        for name, on in self._selected.items():
            if on and name not in self._names and name not in self._custom:
                self._custom.append(name)
        self._update_text()

    def selected(self) -> List[str]:
        order = list(dict.fromkeys(self._custom + self._names))
        picked = [n for n in order if self._selected.get(n)]
        picked += [n for n, on in self._selected.items() if on and n not in order]
        return picked

    def clear_selection(self) -> None:
        for key in list(self._selected):
            self._selected[key] = False
        self._update_text()

    def set_empty(self) -> None:
        self._names = []
        self._update_text()

    def open_popup(self) -> "ProcessPickerPopup":
        if self._popup is None:
            self._popup = ProcessPickerPopup(self)
        self._popup.popup_at(self)
        return self._popup

    def _update_text(self) -> None:
        sel = self.selected()
        if not sel:
            self.setText(self._placeholder)
        elif len(sel) == 1:
            self.setText(sel[0])
        else:
            self.setText(f"已选 {len(sel)} 个进程")


class RulesPage(PageBase):
    def __init__(self, ctx, parent=None):
        super().__init__(ctx, parent)
        bar = QHBoxLayout()
        title = QLabel("分流规则")
        title.setObjectName("SectionTitle")
        self.meta = QLabel("保存后 2 秒内对新连接生效，已有连接不断开")
        self.meta.setStyleSheet(f"color:{self.theme.color('fg_muted')};font-size:11px;")
        save = self.small_btn("保存并热更新", self.save, primary=True)
        bar.addWidget(title)
        bar.addWidget(self.meta)
        bar.addStretch(1)
        bar.addWidget(save)
        self.root.addLayout(bar)

        cols = QHBoxLayout()
        cols.setSpacing(10)

        left = Card(self.theme)
        left.add_title_row("进程直连名单")
        hint = QLabel("名单内进程不经过代理，走系统默认路由（抓包可验证）。可多选，也支持 wechat* 这类通配。")
        hint.setWordWrap(True)
        hint.setStyleSheet(f"color:{self.theme.color('fg_muted')};font-size:11px;")
        left.body.addWidget(hint)
        add_row = QHBoxLayout()
        add_row.setSpacing(6)
        self.proc_input = self._proc_picker("点此选择进程（可搜索）")
        add_row.addWidget(self.proc_input, 1)
        add = self.small_btn("添加", self.add_process)
        add.setFixedWidth(64)           # 旧版被布局撑到 115px，把选择框挤窄了
        add_row.addWidget(add)
        left.body.addLayout(add_row)
        self.proc_list = QListWidget()
        self.proc_list.setStyleSheet("")
        left.body.addWidget(self.proc_list, 1)
        self.proc_hint = QLabel("尚未添加：被列入的进程不经过代理，源 IP 为默认路由出口")
        self.proc_hint.setStyleSheet(
            f"color:{self.theme.color('fg_muted')};font-size:11px;")
        left.body.addWidget(self.proc_hint)
        del_row = QHBoxLayout()
        del_row.addStretch(1)
        del_row.addWidget(self.small_btn("删除选中", self.remove_process))
        left.body.addLayout(del_row)
        cols.addWidget(left, 1)

        right = Card(self.theme)
        right.add_title_row("强制单出口名单")
        hint2 = QLabel("命中的连接源 IP 恒定：指定进程或目标走固定链路，不参与轮询。")
        hint2.setWordWrap(True)
        hint2.setStyleSheet(f"color:{self.theme.color('fg_muted')};font-size:11px;")
        right.body.addWidget(hint2)
        form = QGridLayout()
        form.setHorizontalSpacing(8)
        form.setVerticalSpacing(7)
        self.f_proc = self._proc_picker("点此选择进程（可搜索 / 可空）")
        self.f_target = QLineEdit()
        self.f_target.setPlaceholderText("目标包含，可空，例如 23.194.202")
        self.f_link = QComboBox()
        for row, (label, widget) in enumerate((("进程", self.f_proc),
                                              ("目标", self.f_target),
                                              ("出口", self.f_link))):
            lb = QLabel(label)
            lb.setFixedWidth(34)
            lb.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            lb.setStyleSheet(f"color:{self.theme.color('fg_muted')};font-size:11px;")
            form.addWidget(lb, row, 0)
            form.addWidget(widget, row, 1)
        addbtn = self.small_btn("添加规则", self.add_forced)
        form.addWidget(addbtn, 2, 2, alignment=Qt.AlignRight | Qt.AlignVCenter)
        form.setColumnStretch(1, 1)
        right.body.addLayout(form)
        self.forced_table = QTableWidget(0, 3)
        self.forced_table.setHorizontalHeaderLabels(["进程", "目标包含", "出口"])
        self.forced_table.setStyleSheet(
            f"QTableWidget{{border:1px solid {self.theme.color('border')};"
            f"border-radius:6px;}}")
        self.forced_table.verticalHeader().setVisible(False)
        self.forced_table.setShowGrid(False)
        self.forced_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.forced_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.forced_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        right.body.addWidget(self.forced_table, 1)
        self.forced_hint = QLabel(
            "暂无规则：先在上方勾选进程（可多选）/ 填目标，再点「添加规则」")
        self.forced_hint.setWordWrap(True)
        self.forced_hint.setStyleSheet(
            f"color:{self.theme.color('fg_muted')};font-size:11px;")
        right.body.addWidget(self.forced_hint)
        del2 = QHBoxLayout()
        del2.addStretch(1)
        del2.addWidget(self.small_btn("删除选中", self.remove_forced))
        right.body.addLayout(del2)
        cols.addWidget(right, 1)
        self.root.addLayout(cols, 1)

    def load(self) -> None:
        cfg = self.ctx.engine.cfg
        self.proc_list.clear()
        for p in cfg.get("rules.direct_processes") or []:
            QListWidgetItem(p, self.proc_list)
        self.forced_table.setRowCount(0)
        for item in cfg.get("rules.forced_egress") or []:
            self._append_forced_row(item)
        self.f_link.clear()
        self.f_link.addItem("（自动选择）", "")
        for link in self.ctx.engine.links():
            self.f_link.addItem(link["name"], link["name"])

    def _append_forced_row(self, item: Dict) -> None:
        r = self.forced_table.rowCount()
        self.forced_table.insertRow(r)
        for c, key in enumerate(("process", "target", "link")):
            self.forced_table.setItem(r, c, QTableWidgetItem(str(item.get(key, "") or "")))

    def _proc_picker(self, placeholder: str) -> ProcessMultiPicker:
        return ProcessMultiPicker(self.theme, placeholder)

    def _fill_processes(self) -> None:
        """把当前进程填进两个下拉框（保留用户已输入的文字）。

        枚举进程要走 QueryFullProcessImageName，几百个进程要 100~300 ms，
        放在主线程会让"进入规则页/点重新扫描"卡一下（P-5），因此丢到后台线程，
        回来只更新候选池（ProcessMultiPicker.set_processes 不会动用户已选项）。
        """
        import threading

        def work() -> None:
            try:
                procs = [name for _pid, name in net.list_processes()]
            except Exception:                          # noqa: BLE001
                return
            self._proc_names = procs
            for box in (getattr(self, "proc_input", None), getattr(self, "f_proc", None)):
                if box is not None:
                    box.set_processes(procs)

        threading.Thread(target=work, daemon=True, name="proc-list").start()

    def add_process(self) -> None:
        names = self.proc_input.selected()
        if not names:
            self.ctx.toast("请先在下拉里勾选进程（可多选，也可手动输入通配）", "warning", 2600)
            return
        added = 0
        for text in names:
            if any(self.proc_list.item(i).text().lower() == text.lower()
                   for i in range(self.proc_list.count())):
                continue
            QListWidgetItem(text, self.proc_list)
            added += 1
        if not added:
            self.ctx.toast("所选进程都已在名单中", "warning", 2200)
            return
        self.proc_input.clear_selection()
        self.ctx.toast(f"已添加 {added} 条直连规则（记得点右上「保存并热更新」）",
                       "success", 3000)

    def remove_process(self) -> None:
        for item in self.proc_list.selectedItems():
            self.proc_list.takeItem(self.proc_list.row(item))

    def add_forced(self) -> None:
        procs = self.f_proc.selected() or [""]
        target = self.f_target.text().strip()
        if not any(procs) and not target:
            self.ctx.toast("进程与目标至少选一项", "warning", 2200)
            return
        added = 0
        for proc in procs:
            self._append_forced_row({"process": proc, "target": target,
                                     "link": self.f_link.currentData()})
            added += 1
        self.f_proc.clear_selection()
        self.f_target.clear()
        self.ctx.toast(f"已添加 {added} 条强制出口规则（记得点「保存并热更新」）",
                       "success", 3000)

    def remove_forced(self) -> None:
        rows = {i.row() for i in self.forced_table.selectedIndexes()}
        for r in sorted(rows, reverse=True):
            self.forced_table.removeRow(r)
        self._sync_hints()

    def _sync_hints(self) -> None:
        self.forced_hint.setVisible(self.forced_table.rowCount() == 0)

    def save(self) -> None:
        direct = [self.proc_list.item(i).text() for i in range(self.proc_list.count())]
        forced = []
        for r in range(self.forced_table.rowCount()):
            forced.append({
                "process": self.forced_table.item(r, 0).text() if self.forced_table.item(r, 0) else "",
                "target": self.forced_table.item(r, 1).text() if self.forced_table.item(r, 1) else "",
                "link": self.forced_table.item(r, 2).text() if self.forced_table.item(r, 2) else "",
            })
        ok, err = self.ctx.engine.update_rules(direct, forced)
        if not ok:
            notify(self, self.theme, "规则未保存", err, danger=True)
            return
        self.ctx.toast("规则已保存，2 秒内对新连接生效", "success")

    def refresh(self, snap: Dict) -> None:
        now = time.time()
        if now - getattr(self, "_procs_at", 0.0) > 10:
            self._procs_at = now
            self._fill_processes()
        if self.proc_list.count() == 0:
            self.proc_hint.setVisible(not self.proc_input.selected())
        else:
            self.proc_hint.setVisible(False)
        self._sync_hints()
        if self.f_link.count() != len(snap.get("links", [])) + 1:
            current = self.f_link.currentData()
            self.f_link.clear()
            self.f_link.addItem("（自动选择）", "")
            for link in snap.get("links", []):
                self.f_link.addItem(link["name"], link["name"])
            idx = self.f_link.findData(current)
            if idx >= 0:
                self.f_link.setCurrentIndex(idx)


# ------------------------------------------------------------------ 设置页
class SettingsPage(PageBase):
    def __init__(self, ctx, parent=None):
        super().__init__(ctx, parent)
        inner = self.scroll_wrap()
        title = QLabel("设置")
        title.setObjectName("SectionTitle")
        inner.addWidget(title)
        tip = QLabel("这里只放低频配置。链路选择、方案切换、自动权重、启停都在聚合页首页直达。")
        tip.setStyleSheet(f"color:{self.theme.color('fg_muted')};font-size:11px;")
        inner.addWidget(tip)

        run = Card(self.theme)
        run.add_title_row("运行")
        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)
        self.port = QSpinBox()
        self.port.setRange(1024, 65535)
        self.port.setFixedWidth(110)
        self.port.setValue(int(self.ctx.engine.port))
        self.port.valueChanged.connect(self.on_port_changed)
        testbtn = self.small_btn("检查占用", self.check_port)
        testbtn.setFixedWidth(92)
        note = QLabel("改端口后需重启聚合；被占用时启动会直接报错并提示换端口。")
        note.setStyleSheet(f"color:{self.theme.color('fg_muted')};font-size:11px;")
        grid.addWidget(QLabel("本地代理端口"), 0, 0)
        grid.addWidget(self.port, 0, 1, alignment=Qt.AlignLeft)
        grid.addWidget(testbtn, 0, 2, alignment=Qt.AlignLeft)
        grid.addWidget(note, 0, 3, 1, 1)
        grid.setColumnStretch(3, 1)
        self.autostart = CheckRow(self.theme, "开机自启", "写入 HKCU Run，仅当前用户")
        self.autostart.toggled.connect(self.on_autostart)
        self.tray = CheckRow(self.theme, "关闭窗口时最小化到托盘", "聚合继续在后台运行")
        self.tray.toggled.connect(lambda v: self.ctx.save_setting("settings.minimize_to_tray", v))
        self.alert_confirm = CheckRow(self.theme, "运行中关闭窗口需二次确认",
                                      "避免误关导致代理指向死端口")
        self.alert_confirm.toggled.connect(lambda v: self.ctx.save_setting("settings.close_confirm", v))
        grid.addWidget(self.autostart, 1, 0, 1, 3)
        grid.addWidget(self.tray, 2, 0, 1, 3)
        grid.addWidget(self.alert_confirm, 3, 0, 1, 3)
        run.body.addLayout(grid)
        inner.addWidget(run)

        logs = Card(self.theme)
        logs.add_title_row("日志")
        lrow = QHBoxLayout()
        self.log_level = QComboBox()
        self.log_level.addItems(["DEBUG", "INFO", "WARNING", "ERROR"])
        lrow.addWidget(QLabel("级别"))
        lrow.addWidget(self.log_level)
        lrow.addStretch(1)
        lrow.addWidget(self.small_btn("打开日志目录", self.open_logs))
        logs.body.addLayout(lrow)
        self.log_path = QLabel(f"日志目录：{_rel_path(log_dir())}")
        self.log_path.setToolTip(str(log_dir()))
        self.log_path.setStyleSheet(
            f"color:{self.theme.color('fg_muted')};font-size:11px;font-family:{FONT_MONO};")
        logs.body.addWidget(self.log_path)
        self.run_path = QLabel(f"运行目录：{_rel_path(app_dir())}"
                               "（相对 exe 所在位置，配置 / 日志 / 快照 / TUN 组件都在这里）")
        self.run_path.setToolTip(str(app_dir()))
        self.run_path.setWordWrap(True)
        self.run_path.setStyleSheet(
            f"color:{self.theme.color('fg_muted')};font-size:11px;")
        logs.body.addWidget(self.run_path)
        rrow = QHBoxLayout()
        rrow.addWidget(self.small_btn("打开运行目录", self.open_run_dir))
        rrow.addStretch(1)
        logs.body.addLayout(rrow)
        inner.addWidget(logs)

        look = Card(self.theme)
        look.add_title_row("外观")
        trow = QHBoxLayout()
        self.theme_box = QComboBox()
        self.theme_box.addItems(["浅色", "深色", "跟随系统"])
        self.theme_box.currentIndexChanged.connect(self.on_theme)
        trow.addWidget(QLabel("主题"))
        trow.addWidget(self.theme_box)
        trow.addStretch(1)
        look.body.addLayout(trow)
        inner.addWidget(look)

        tun = Card(self.theme)
        tun.add_title_row("网卡模式（TUN）")
        tun_hint = QLabel(
            "让不认代理的程序（游戏、微信、企业软件）也走聚合：由 sing-box 建虚拟网卡接管 TCP，"
            "出口仍由本程序按占比分配。UDP（游戏联机/语音）走直连，不叠加。")
        tun_hint.setWordWrap(True)
        tun_hint.setStyleSheet(f"color:{self.theme.color('fg_muted')};font-size:11px;")
        tun.body.addWidget(tun_hint)
        self.tun_status = QLabel("")
        self.tun_status.setWordWrap(True)
        self.tun_status.setStyleSheet(f"font-size:12px;color:{self.theme.color('fg')};")
        tun.body.addWidget(self.tun_status)
        self.tun_reasons = QLabel("")
        self.tun_reasons.setWordWrap(True)
        self.tun_reasons.setStyleSheet(f"font-size:11px;color:{self.theme.color('warning')};")
        tun.body.addWidget(self.tun_reasons)
        trow = QHBoxLayout()
        trow.setSpacing(8)
        self.tun_download = self.small_btn("下载 TUN 组件（约 33MB）", self.on_download_tun)
        self.tun_admin = self.small_btn("以管理员身份重启", self.ctx.request_admin_restart)
        self.tun_clean = self.small_btn("清理残留", self.on_tun_cleanup)
        trow.addWidget(self.tun_download)
        trow.addWidget(self.tun_admin)
        trow.addWidget(self.tun_clean)
        trow.addStretch(1)
        tun.body.addLayout(trow)
        self.root.addWidget(tun)

        adv = Card(self.theme)
        adv.add_title_row("高级 / 清理")
        advtxt = QLabel("演示模式使用模拟网卡数据（界面会标注「演示数据」），不会真实转发流量，用于界面验收与截图。")
        advtxt.setWordWrap(True)
        advtxt.setStyleSheet(f"color:{self.theme.color('fg_muted')};font-size:11px;")
        adv.body.addWidget(advtxt)
        self.demo = CheckRow(self.theme, "启用演示模式", "模拟网卡数据，重启后生效")
        self.demo.toggled.connect(self.on_demo)
        adv.body.addWidget(self.demo)
        brow = QHBoxLayout()
        brow.addWidget(self.small_btn("还原系统代理", self.restore_proxy))
        brow.addWidget(self.small_btn("清理系统残留", self.cleanup))
        brow.addStretch(1)
        adv.body.addLayout(brow)
        inner.addWidget(adv)

        about = Card(self.theme)
        about.add_title_row("关于")
        from .. import __version__
        info = QLabel(
            f"yzMultiLink v{__version__} · Windows 原生窗口（PySide6 / Qt 6）\n"
            "转发面：内置 HTTP + SOCKS5 代理，出站按网卡 IP 绑定，加权轮询分流。\n"
            "不做全局 VPN，不设任何默认限速；显示的数字全部来自真实转发字节。\n"
            "开发者：yzwyo    https://github.com/yzwyo/yzMultiLink\n"
            "内嵌 sing-box（GPLv3）用于网卡模式，来源 github.com/SagerNet/sing-box。")
        info.setWordWrap(True)
        info.setStyleSheet(f"color:{self.theme.color('fg_muted')};font-size:11px;")
        about.body.addWidget(info)
        inner.addWidget(about)
        inner.addStretch(1)
        self.load()

    def load(self) -> None:
        cfg = self.ctx.engine.cfg
        self.autostart.blockSignals(True)
        self.autostart.setChecked(_autostart_enabled())
        self.autostart.blockSignals(False)
        self.tray.blockSignals(True)
        self.tray.setChecked(bool(cfg.get("settings.minimize_to_tray", True)))
        self.tray.blockSignals(False)
        self.alert_confirm.blockSignals(True)
        self.alert_confirm.setChecked(bool(cfg.get("settings.close_confirm", True)))
        self.alert_confirm.blockSignals(False)
        lvl = str(cfg.get("settings.log_level", "INFO"))
        self.log_level.setCurrentText(lvl if lvl in ("DEBUG", "INFO", "WARNING", "ERROR") else "INFO")
        theme = str(cfg.get("settings.theme", "light"))
        self.theme_box.setCurrentIndex({"light": 0, "dark": 1, "system": 2}.get(theme, 0))
        self.demo.blockSignals(True)
        self.demo.setChecked(bool(cfg.get("ui.demo", False)))
        self.demo.blockSignals(False)
        self.port.setValue(int(self.ctx.engine.port))

    # ------------------------------------------------------------------
    def on_port_changed(self, value: int) -> None:
        if self.ctx.engine.state in ("running", "degraded"):
            self.ctx.toast("运行中不能改端口，请先停止聚合", "warning")
            self.port.blockSignals(True)
            self.port.setValue(int(self.ctx.engine.port))
            self.port.blockSignals(False)
            return
        self.ctx.engine.port = int(value)
        self.ctx.engine.cfg.set("port", int(value))
        self.ctx.engine.cfg.save()
        self.ctx.refresh_port_labels()
        self.ctx.toast(f"端口已改为 {value}，重启聚合后生效", "success")

    def check_port(self) -> None:
        port = int(self.port.value())
        if net.port_in_use("127.0.0.1", port):
            owner = net.who_uses_port(port)
            notify(self, self.theme, "端口被占用",
                   f"127.0.0.1:{port} 已被占用" + (f"（{owner}）" if owner else ""),
                   "请换一个端口，例如 7891，再点「检查占用」确认。", danger=True)
        else:
            notify(self, self.theme, "端口可用", f"127.0.0.1:{port} 当前可绑定。")

    def on_autostart(self, on: bool) -> None:
        ok, msg = _set_autostart(on)
        self.ctx.toast(msg, "success" if ok else "danger")

    def open_logs(self) -> None:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(log_dir())))

    def open_run_dir(self) -> None:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(app_dir())))

    def on_download_tun(self) -> None:
        if not confirm(self, self.theme, "下载 TUN 组件",
                       "需要下载 sing-box（GPLv3，约 33 MB）到运行目录的 tools 子目录，"
                       "仅用于网卡模式的 TUN 数据面。",
                       f"目标目录：{tools_dir()}\n下载源：GitHub + ghfast 镜像\n"
                       "不随程序分发该组件，下载由你确认后执行。",
                       "开始下载", "取消"):
            return
        dlg = QProgressDialog("正在下载 TUN 组件…", "取消", 0, 100, self)
        dlg.setWindowTitle("下载 TUN 组件")
        dlg.setMinimumDuration(0)
        dlg.setAutoClose(False)
        dlg.setValue(0)
        state = {"got": 0, "total": 0, "result": None}
        result: List = []

        def progress(got: int, total: int) -> None:
            state["got"], state["total"] = got, total

        def work() -> None:
            try:
                result.append(self.ctx.engine.download_tun_component(progress))
            except Exception as exc:                    # noqa: BLE001
                result.append((False, f"{type(exc).__name__}: {exc}"))

        threading.Thread(target=work, daemon=True).start()
        poll = QTimer(self)
        poll.setInterval(250)

        def tick() -> None:
            if result:
                poll.stop()
                dlg.close()
                ok, msg = result[0]
                if ok:
                    self.ctx.toast(f"TUN 组件就绪：{msg}", "success", 3600)
                else:
                    notify(self, self.theme, "组件下载失败", msg,
                           "可手动把 sing-box.exe 放到运行目录的 tools 文件夹，再重新打开本页。",
                           danger=True)
                self.load()
                self.ctx.tick()
                return
            if state["total"]:
                mb = state["got"] / 1e6
                total_mb = state["total"] / 1e6
                dlg.setLabelText(f"正在下载 TUN 组件… {mb:.1f} / {total_mb:.1f} MB")
                dlg.setValue(min(100, int(state["got"] * 100 / max(1, state["total"]))))
            else:
                dlg.setLabelText(f"正在下载 TUN 组件… {state['got'] / 1e6:.1f} MB")
            if dlg.wasCanceled():
                poll.stop()

        poll.timeout.connect(tick)
        poll.start()
        dlg.show()

    def on_tun_cleanup(self) -> None:
        msg = self.ctx.engine.tun.emergency_cleanup()
        self.ctx.toast(msg, "success" if "没有发现" not in msg else "info", 3600)

    def _refresh_tun(self, snap: Dict) -> None:
        if not hasattr(self, "tun_status"):
            return
        st = snap.get("tun") or {}
        reasons = st.get("reasons") or []
        comp = st.get("component") or ""
        admin = "管理员" if st.get("admin") else "普通权限"
        if not reasons:
            self.tun_status.setText("可用" + (f" · 组件 {comp}" if comp else "") + f" · {admin}")
            self.tun_status.setStyleSheet(
                f"font-size:12px;color:{self.theme.color('success')};")
        else:
            self.tun_status.setText("当前不可用 · " + admin)
            self.tun_status.setStyleSheet(
                f"font-size:12px;color:{self.theme.color('warning')};")
        self.tun_reasons.setText("；".join(reasons) if reasons else
                                 "说明：TCP 走聚合；UDP 走直连，不叠加。")
        self.tun_download.setEnabled(not comp)
        self.tun_download.setText("已安装 TUN 组件" if comp else "下载 TUN 组件（约 33MB）")
        self.tun_admin.setEnabled(not st.get("admin"))

    def on_theme(self, idx: int) -> None:
        key = {0: "light", 1: "dark", 2: "system"}[idx]
        self.ctx.engine.cfg.set("settings.theme", key)
        self.ctx.engine.cfg.save()
        # 关键：切主题会重建整个界面，而本函数正处于下拉框自己的信号里。
        # 若同步重建，sender（本页/本下拉框）会在信号返回前被销毁 → 直接崩溃。
        # 因此推迟到事件循环下一拍再执行。
        QTimer.singleShot(0, lambda: self.ctx.apply_theme(key))

    def on_demo(self, on: bool) -> None:
        self.ctx.engine.cfg.set("ui.demo", bool(on))
        self.ctx.engine.cfg.save()
        self.ctx.toast("演示模式已" + ("开启，重启程序后生效" if on else "关闭，重启程序后生效"), "info")

    def restore_proxy(self) -> None:
        ok = self.ctx.engine.sysproxy.restore()
        self.ctx.toast("系统代理已还原" if ok else "没有可还原的快照", "success" if ok else "info")

    def cleanup(self) -> None:
        if not confirm(self, self.theme, "清理系统残留",
                       "将停止聚合、还原系统代理、移除开机自启，并清空本程序日志。"
                       "不会删除程序目录与配置。",
                       "第三方软件的代理设置不在处理范围内。", "开始清理", "取消"):
            return
        eng = self.ctx.engine
        if eng.state in ("running", "degraded"):
            eng.stop()
        eng.sysproxy.restore()
        _set_autostart(False)
        self.autostart.setChecked(False)
        removed = 0
        for f in log_dir().glob("*.log*"):
            try:
                f.unlink()
                removed += 1
            except OSError:
                pass
        notify(self, self.theme, "清理完成",
               f"已还原系统代理、移除开机自启、删除 {removed} 个日志文件。")
        self.load()

    def refresh(self, snap: Dict) -> None:
        self._refresh_tun(snap)


def _autostart_key():
    import winreg
    return winreg, r"Software\Microsoft\Windows\CurrentVersion\Run", "MultiLink"


def _autostart_enabled() -> bool:
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _autostart_key()[1]) as k:
            winreg.QueryValueEx(k, "MultiLink")
            return True
    except Exception:                                  # noqa: BLE001
        return False


def _set_autostart(on: bool):
    try:
        import sys
        import winreg
        _, sub, name = _autostart_key()
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, sub, 0, winreg.KEY_WRITE) as k:
            if on:
                if getattr(sys, "frozen", False):
                    cmd = f'"{sys.executable}" --minimized'
                else:
                    entry = os.path.join(os.path.dirname(os.path.dirname(
                        os.path.dirname(os.path.abspath(__file__)))), "run_app.py")
                    cmd = f'"{sys.executable}" "{entry}" --minimized'
                winreg.SetValueEx(k, name, 0, winreg.REG_SZ, cmd)
                return True, "已设置开机自启"
            try:
                winreg.DeleteValue(k, name)
            except FileNotFoundError:
                pass
        return True, "已取消开机自启"
    except Exception as exc:                           # noqa: BLE001
        return False, f"设置失败：{type(exc).__name__}: {exc}"

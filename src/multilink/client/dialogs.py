"""弹层与对话框：方案选择浮层、自动权重依据、确认/错误对话框。"""
from __future__ import annotations

from typing import Callable, Dict, List, Optional

from PySide6.QtCore import QPoint, Qt, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (QCheckBox, QDialog, QFrame, QHBoxLayout, QHeaderView, QLabel, QPushButton,
                               QScrollArea, QSizePolicy, QTableWidget, QTableWidgetItem,
                               QVBoxLayout, QWidget)

from .theme import Theme
from .widgets import Card, apply_shadow

MODE_INFO = [
    {
        "key": "proxy", "name": "代理模式", "badge": "手动配置", "variant": "muted",
        "principle": "本地起 HTTP/SOCKS5 代理，应用主动指向它。端口 {port}",
        "plus": ["零残留，不改路由", "崩溃不影响系统网络"],
        "minus": ["需手动给应用配代理", "Steam 等要自行指向该端口"],
        "covers": "浏览器 · IDM · 迅雷",
    },
    {
        "key": "tun", "name": "网卡模式", "badge": "需管理员", "variant": "warning",
        "principle": "用 sing-box 建虚拟网卡接管 TCP，出口仍由本程序按占比分配；UDP 默认直连。",
        # 文案修正：Steam 是**跟随系统代理**的（实测 steam.exe / steamwebhelper.exe
        # 都出现在 7890 连接里），所以它不该被列成"不认代理"。真正不认系统代理的是
        # 多数游戏客户端（裸 socket）、微信 PC 版（自带网络库）、部分企业软件。
        "plus": ["覆盖不认系统代理的程序（多数游戏 / 微信 / 企业软件）", "TCP 仍按占比分流"],
        "minus": ["UDP 需手动开启", "需管理员与组件"],
        "covers": "游戏 · 微信 · 企业软件",
    },
    {
        "key": "system", "name": "系统代理", "badge": "推荐", "variant": "success",
        "principle": "写入 Windows 系统代理，多数应用自动跟随，退出时恢复。",
        "plus": ["无需逐个配置应用（含 Steam）", "退出自动还原"],
        "minus": ["只管 HTTP(S)", "P2P/语音等 UDP 不管"],
        "covers": "浏览器 · 网盘 · Steam(HTTP)",
    },
]


class ModeTile(QFrame):
    clicked = Signal(str)

    def __init__(self, theme: Theme, info: Dict, selected: bool, blockers: List[str],
                 parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.theme = theme
        self.info = info
        self.selected = selected
        self.blockers = blockers
        t = theme.t
        self.setObjectName("ModeTile")
        self.setCursor(Qt.PointingHandCursor if not blockers else Qt.ArrowCursor)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.setMinimumHeight(232)      # 保证 covers 与阻断提示都完整显示
        lay = QVBoxLayout(self)
        lay.setContentsMargins(11, 10, 11, 10)
        lay.setSpacing(6)

        head = QHBoxLayout()
        name = QLabel(info["name"])
        name.setStyleSheet("font-size:13px;font-weight:500;")
        badge = QLabel(info["badge"])
        variant = info["variant"]
        bg_key = {"info": "primary_surface", "warning": "warning_surface",
                  "success": "success_surface", "muted": "muted"}.get(variant, "muted")
        fg_key = {"info": "primary", "warning": "warning",
                  "success": "success", "muted": "fg_muted"}.get(variant, "fg_muted")
        bg = t.get(bg_key) or t["muted"]
        fg = t.get(fg_key) or t["fg_muted"]
        badge.setStyleSheet(f"background:{bg};color:{fg};border-radius:9px;"
                            f"padding:1px 7px;font-size:11px;")
        head.addWidget(name)
        head.addStretch(1)
        head.addWidget(badge)
        lay.addLayout(head)

        pr = QLabel(info["principle"])
        pr.setWordWrap(True)
        pr.setStyleSheet(f"color:{t['fg_muted']};font-size:11px;")
        lay.addWidget(pr)

        for txt in info["plus"]:
            lay.addWidget(self._point("＋", txt, t["success"]))
        for txt in info["minus"]:
            lay.addWidget(self._point("－", txt, t["warning"]))

        covers = QLabel(info["covers"])
        covers.setWordWrap(True)
        covers.setStyleSheet(f"color:{t['fg_muted']};font-size:11px;"
                             f"border-top:1px solid {t['border']};padding-top:6px;")
        lay.addWidget(covers)

        if blockers:
            box = QLabel("阻断：" + "\n阻断：".join(blockers))
            box.setWordWrap(True)
            box.setStyleSheet(f"background:{t['danger_surface']};color:{t['danger']};"
                              f"border-radius:6px;padding:6px 8px;font-size:11px;")
            lay.addWidget(box)

        self._restyle()

    def _point(self, mark: str, text: str, color: str) -> QLabel:
        lbl = QLabel(f"{mark} {text}")
        lbl.setStyleSheet(f"color:{color};font-size:11px;")
        return lbl

    def _restyle(self) -> None:
        t = self.theme.t
        if self.selected:
            border = f"2px solid {t['primary']}"
            margin = "1px"
        else:
            border = f"1px solid {t['border']}"
            margin = "1px"
        self.setStyleSheet(f"QFrame#ModeTile{{background:{t['card']};border:{border};"
                           f"border-radius:8px;margin:{margin};}}")

    def mousePressEvent(self, ev) -> None:
        if self.blockers:
            return
        self.clicked.emit(self.info["key"])


class ModePopover(QDialog):
    """点顶栏方案徽标展开的三方案对比浮层（MS-1 / MS-3）。"""

    applied = Signal(str)

    def __init__(self, theme: Theme, current: str, port: int, tun_blockers: List[str],
                 parent: Optional[QWidget] = None, udp_via_proxy: bool = False,
                 block_quic: bool = True):
        super().__init__(parent)
        self.theme = theme
        self.setWindowFlags(Qt.Popup | Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground, False)
        self.setMinimumWidth(680)
        self.setMaximumWidth(760)
        t = theme.t
        self.setStyleSheet(f"QDialog{{background:{t['card']};border:1px solid {t['border']};}}")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(10)

        head = QHBoxLayout()
        title = QLabel("选择聚合方案")
        title.setStyleSheet("font-size:14px;font-weight:500;")
        hint = QLabel("同一时间只能启用一种方案")
        hint.setStyleSheet(f"color:{t['fg_muted']};font-size:11px;")
        head.addWidget(title)
        head.addStretch(1)
        head.addWidget(hint)
        lay.addLayout(head)

        grid = QHBoxLayout()
        grid.setSpacing(9)
        self.tiles = []
        for info in MODE_INFO:
            blockers = tun_blockers if info["key"] == "tun" else []
            tile = ModeTile(theme, {**info, "principle": info["principle"].format(port=port)},
                            info["key"] == current, blockers)
            tile.clicked.connect(self._select)
            grid.addWidget(tile)
            self.tiles.append(tile)
        lay.addLayout(grid)

        warn = QLabel("切换方案需重启聚合。网卡模式启动会做连通性自检，8 秒内失败自动回滚并恢复原网络；"
                      "与其它 TUN 类代理同时运行时会先提示冲突，不会静默接管。")
        warn.setWordWrap(True)
        warn.setStyleSheet(f"background:{t['warning_surface']};color:{t['fg_muted']};"
                           f"border-radius:8px;padding:8px 10px;font-size:11px;")
        lay.addWidget(warn)

        # UDP 开关（用户要求：放在方案窗口底部，并配小字说明）
        udp_row = QHBoxLayout()
        udp_row.setSpacing(8)
        self.udp_chk = QCheckBox("UDP 也走聚合链路")
        self.udp_chk.setChecked(bool(udp_via_proxy))
        self.udp_chk.setStyleSheet("font-size:12px;")
        self.quic_chk = QCheckBox("阻断 QUIC（推荐）")
        self.quic_chk.setChecked(bool(block_quic))
        self.quic_chk.setStyleSheet("font-size:12px;")
        udp_row.addWidget(self.udp_chk)
        udp_row.addWidget(self.quic_chk)
        udp_row.addStretch(1)
        lay.addLayout(udp_row)

        self.udp_note = QLabel("")
        self.udp_note.setWordWrap(True)
        self.udp_note.setMinimumHeight(46)
        self.udp_note.setStyleSheet(f"color:{t['fg_muted']};font-size:11px;")
        lay.addWidget(self.udp_note)
        self.udp_chk.toggled.connect(self._sync_udp_note)
        self._sync_udp_note()

        foot = QHBoxLayout()
        cur = QLabel("当前方案：<b style='color:%s'>%s</b> · 不限速" % (
            t["fg"], {"proxy": "代理模式", "system": "系统代理", "tun": "网卡模式"}.get(current, current)))
        cur.setStyleSheet(f"color:{t['fg_muted']};font-size:11px;")
        cancel = QPushButton("取消")
        cancel.setObjectName("Small")
        cancel.clicked.connect(self.close)
        apply_btn = QPushButton("应用方案")
        apply_btn.setObjectName("Primary")
        apply_btn.setProperty("class", "Small")
        apply_btn.clicked.connect(self._apply)
        foot.addWidget(cur)
        foot.addStretch(1)
        foot.addWidget(cancel)
        foot.addWidget(apply_btn)
        lay.addLayout(foot)
        from .widgets import apply_shadow
        apply_shadow(self, theme, blur=36, dy=10)
        self._pending = current

    def _sync_udp_note(self) -> None:
        if self.udp_chk.isChecked():
            self.udp_note.setText(
                "已开启：UDP 经代理转发，每条会话固定一条出口（不拆分、不叠加）。"
                "适合必须经代理才能联网的应用；游戏 NAT 可能变严。"
                "两个开关互相独立，可同时开启：QUIC 阻断后浏览器会自动回落 TCP，"
                "其余 UDP 走聚合链路。")
        else:
            self.udp_note.setText(
                "默认关闭：UDP（游戏联机、语音、QUIC 视频）直接走物理网卡，能用但不叠加。"
                "两个开关互相独立，可同时开启；只有需要 UDP 也经代理出网时才打开左边那个。")

    def _select(self, key: str) -> None:
        self._pending = key
        for tile in self.tiles:
            tile.selected = tile.info["key"] == key
            tile._restyle()

    def _apply(self) -> None:
        self.applied.emit(self._pending)
        self.close()

    def udp_settings(self):
        """返回 (UDP 走代理, 阻断 QUIC)，由主窗口写入配置。"""
        return self.udp_chk.isChecked(), self.quic_chk.isChecked()


class AwDialog(QDialog):
    """自动权重 · 决策依据（AW-8）。"""

    def __init__(self, theme: Theme, rows: List[Dict], adjusts: int, enabled: bool,
                 parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.theme = theme
        t = theme.t
        self.setWindowTitle("自动权重 · 决策依据")
        self.setMinimumWidth(720)
        self.setStyleSheet(f"QDialog{{background:{t['card']};}}")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)

        head = QLabel(("已启用" if enabled else "未启用") + f" · 已调整 {adjusts} 次")
        head.setStyleSheet(f"color:{t['fg_muted']};font-size:12px;")
        lay.addWidget(head)

        table = QTableWidget(len(rows), 7)
        table.setHorizontalHeaderLabels(["链路", "当前占比", "健康分", "实时速率", "延迟",
                                        "失败率", "目标占比"])
        table.verticalHeader().setVisible(False)
        table.setEditTriggers(QTableWidget.NoEditTriggers)
        table.setSelectionMode(QTableWidget.NoSelection)
        table.setShowGrid(False)
        table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        table.setFixedHeight(min(260, 42 + 30 * max(1, len(rows))))
        for r, row in enumerate(rows):
            rate = row.get("rate")
            vals = [
                row.get("name", ""),
                f"{float(row.get('current_share') or 0):.0f}%",
                f"{row.get('health', 0):.3f}",
                f"{float(rate or 0) / 1e6:.1f} MB/s" if rate is not None else "—",
                f"{row.get('latency', 0):.0f} ms" if row.get("latency") else "—",
                f"{float(row.get('fail_rate', 0)) * 100:.1f}%",
                f"{float(row.get('target_share') or 0):.0f}%",
            ]
            for col, val in enumerate(vals):
                item = QTableWidgetItem(val)
                item.setTextAlignment(Qt.AlignLeft | Qt.AlignVCenter)
                if col == 0:
                    f = QFont()
                    f.setPixelSize(12)
                    item.setFont(f)
                table.setItem(r, col, item)
        lay.addWidget(table)

        notes = QLabel(
            "依据：吞吐余量 55% + 延迟 25% + 失败率 20%，换算为各链路的占比（合计 100%）\n"
            "防振荡：指数平滑（α=0.3）、冷却 8 秒、单次最多 10 个百分点、滞回 4 个百分点\n"
            "边界：不改链路角色、不绕过熔断、单链路最低 5%、总速率低于 32 KB/s 时不调整")
        notes.setStyleSheet(f"color:{t['fg_muted']};font-size:11px;")
        lay.addWidget(notes)

        foot = QHBoxLayout()
        foot.addStretch(1)
        btn = QPushButton("知道了")
        btn.setObjectName("Primary")
        btn.clicked.connect(self.accept)
        foot.addWidget(btn)
        lay.addLayout(foot)


class MessageDialog(QDialog):
    """统一确认 / 提示 / 错误对话框，避免系统原生弹窗与主题不一致。"""

    def __init__(self, theme: Theme, title: str, message: str, detail: str = "",
                 ok_text: str = "确定", cancel_text: str = "", danger: bool = False,
                 parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.theme = theme
        t = theme.t
        self.setWindowTitle(title)
        self.setMinimumWidth(480)
        self.setStyleSheet(f"QDialog{{background:{t['card']};}}")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 18, 20, 16)
        lay.setSpacing(10)

        head = QLabel(title)
        head.setStyleSheet("font-size:15px;font-weight:500;")
        lay.addWidget(head)

        body = QLabel(message)
        body.setWordWrap(True)
        body.setTextInteractionFlags(Qt.TextSelectableByMouse)
        body.setStyleSheet(f"color:{t['fg']};font-size:13px;")
        lay.addWidget(body)

        if detail:
            box = QLabel(detail)
            box.setWordWrap(True)
            box.setTextInteractionFlags(Qt.TextSelectableByMouse)
            box.setStyleSheet(
                f"background:{t['muted2']};border:1px solid {t['border']};border-radius:6px;"
                f"padding:8px 10px;color:{t['fg_muted']};font-size:11px;"
                f"font-family:Consolas,monospace;")
            lay.addWidget(box)

        foot = QHBoxLayout()
        foot.addStretch(1)
        if cancel_text:
            cancel = QPushButton(cancel_text)
            cancel.clicked.connect(self.reject)
            foot.addWidget(cancel)
        ok = QPushButton(ok_text)
        ok.setObjectName("Danger" if danger else "Primary")
        ok.clicked.connect(self.accept)
        ok.setDefault(True)
        foot.addWidget(ok)
        lay.addLayout(foot)


def confirm(parent: QWidget, theme: Theme, title: str, message: str, detail: str = "",
            ok_text: str = "确定", cancel_text: str = "取消", danger: bool = False) -> bool:
    dlg = MessageDialog(theme, title, message, detail, ok_text, cancel_text, danger, parent)
    return dlg.exec() == QDialog.Accepted


def notify(parent: QWidget, theme: Theme, title: str, message: str, detail: str = "",
           danger: bool = False, blocking: bool = True) -> None:
    """错误/提示对话框。

    blocking=False 用于"启动失败"这类场景：模态 exec() 会阻塞界面刷新定时器，
    导致按钮停在「启动中…」且 30 秒超时保护也失效（用户必须点掉弹窗才恢复）。
    """
    dlg = MessageDialog(theme, title, message, detail, "知道了", "", danger, parent)
    if blocking:
        dlg.exec()
        return
    from PySide6.QtCore import Qt
    dlg.setAttribute(Qt.WA_DeleteOnClose, True)
    dlg.show()
    dlg.raise_()
    dlg.activateWindow()

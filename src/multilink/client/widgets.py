"""可复用控件：卡片、徽标、开关、权重条、角色分段、链路卡片、速率曲线等。

全部自绘或轻量组合，不依赖第三方 UI 库；颜色一律取自 Theme token。
"""
from __future__ import annotations

import math
from typing import Dict, List, Optional

from PySide6.QtCore import (Property, QEasingCurve, QPointF, QPropertyAnimation, QRectF,
                            QSize, Qt, QTimer, Signal)
from PySide6.QtGui import (QBrush, QColor, QFont, QFontMetrics, QLinearGradient, QPainter,
                           QPainterPath, QPen, QPolygonF)
from PySide6.QtWidgets import (QAbstractButton, QFrame, QGraphicsDropShadowEffect, QHBoxLayout,
                               QLabel, QSizePolicy, QVBoxLayout, QWidget)

from .theme import FONT_MONO, FONT_SANS, Theme

ROLE_ORDER = ["aggregate", "backup", "emergency", "unused"]
ROLE_NAMES = {"aggregate": "聚合", "backup": "备份", "emergency": "应急", "unused": "不用"}


def c(theme: Theme, key: str) -> QColor:
    return QColor(theme.color(key))


def apply_shadow(widget: QWidget, theme: Theme, blur: int = 28, dy: int = 8) -> None:
    eff = QGraphicsDropShadowEffect(widget)
    eff.setBlurRadius(blur)
    eff.setOffset(0, dy)
    eff.setColor(QColor(0, 0, 0, 45 if theme.name == "light" else 120))
    widget.setGraphicsEffect(eff)


class Card(QFrame):
    def __init__(self, theme: Theme, object_name: str = "Card", parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.theme = theme
        self.setObjectName(object_name)
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(12, 11, 12, 11)
        self.body.setSpacing(8)

    def add_title_row(self, title: str, right: Optional[QWidget] = None) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(8)
        lbl = QLabel(title)
        lbl.setObjectName("CardTitle")
        row.addWidget(lbl)
        row.addStretch(1)
        if right is not None:
            row.addWidget(right)
        self.body.addLayout(row)
        return row


class Badge(QLabel):
    """状态徽标。variant: muted / success / warning / danger / info / outline"""

    def __init__(self, text: str, variant: str = "muted", theme: Optional[Theme] = None,
                 parent: Optional[QWidget] = None):
        super().__init__(text, parent)
        self.theme = theme
        self._variant = variant
        self.setAlignment(Qt.AlignCenter)
        self.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        if theme:
            self.apply(variant)

    def apply(self, variant: str, text: Optional[str] = None) -> None:
        self._variant = variant
        if text is not None:
            self.setText(text)
        if not self.theme:
            return
        t = self.theme.t
        bg, fg, border = t["muted"], t["fg_muted"], "transparent"
        if variant == "success":
            bg, fg = t["success_surface"], t["success"]
        elif variant == "warning":
            bg, fg = t["warning_surface"], t["warning"]
        elif variant == "danger":
            bg, fg = t["danger_surface"], t["danger"]
        elif variant == "info":
            bg, fg = t["primary_surface"], t["primary"]
        elif variant == "outline":
            bg, fg, border = "transparent", t["fg_muted"], t["border"]
        self.setStyleSheet(
            f"QLabel{{background:{bg};color:{fg};border:1px solid {border};"
            f"border-radius:9px;padding:1px 8px;font-size:11px;}}")


class Pill(Badge):
    def __init__(self, text: str, variant: str = "success", theme: Optional[Theme] = None):
        super().__init__(text, variant, theme)
        self.setStyleSheet(self.styleSheet().replace("border-radius:9px", "border-radius:10px"))


class ToggleSwitch(QAbstractButton):
    def __init__(self, theme: Theme, checked: bool = False, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.theme = theme
        self.setCheckable(True)
        self.setChecked(checked)
        self.setFixedSize(36, 20)
        self.setCursor(Qt.PointingHandCursor)
        self._offset = 1.0 if checked else 0.0
        self._anim = QPropertyAnimation(self, b"offset", self)
        self._anim.setDuration(140)
        self._anim.setEasingCurve(QEasingCurve.OutCubic)
        self.toggled.connect(self._animate)

    def _get_offset(self) -> float:
        return self._offset

    def _set_offset(self, v: float) -> None:
        self._offset = v
        self.update()

    offset = Property(float, _get_offset, _set_offset)

    def _animate(self, on: bool) -> None:
        self._anim.stop()
        self._anim.setStartValue(self._offset)
        self._anim.setEndValue(1.0 if on else 0.0)
        self._anim.start()

    def paintEvent(self, _ev) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(0.5, 0.5, self.width() - 1, self.height() - 1)
        off_color = c(self.theme, "border")
        on_color = c(self.theme, "primary")
        col = QColor(off_color)
        col.setRedF(off_color.redF() + (on_color.redF() - off_color.redF()) * self._offset)
        col.setGreenF(off_color.greenF() + (on_color.greenF() - off_color.greenF()) * self._offset)
        col.setBlueF(off_color.blueF() + (on_color.blueF() - off_color.blueF()) * self._offset)
        p.setPen(Qt.NoPen)
        p.setBrush(col)
        p.drawRoundedRect(r, r.height() / 2, r.height() / 2)
        knob = 16.0
        x = 2 + self._offset * (self.width() - knob - 4)
        p.setBrush(QColor("#ffffff"))
        p.drawEllipse(QRectF(x, 2, knob, knob))


class MiniCheck(QAbstractButton):
    def __init__(self, theme: Theme, checked: bool = False, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.theme = theme
        self.setCheckable(True)
        self.setChecked(checked)
        self.setFixedSize(16, 16)
        self.setCursor(Qt.PointingHandCursor)

    def paintEvent(self, _ev) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(0.5, 0.5, 14, 14)
        if self.isChecked():
            p.setPen(Qt.NoPen)
            p.setBrush(c(self.theme, "primary"))
            p.drawRoundedRect(r, 3, 3)
            pen = QPen(QColor("#ffffff"), 1.8, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
            p.setPen(pen)
            path = QPainterPath(QPointF(3.6, 8.0))
            path.lineTo(6.4, 11.0)
            path.lineTo(11.4, 5.2)
            p.drawPath(path)
        else:
            p.setBrush(c(self.theme, "card"))
            p.setPen(QPen(c(self.theme, "border"), 1))
            p.drawRoundedRect(r, 3, 3)


class CheckRow(QWidget):
    """自绘勾选项：14px 方块 + 说明文字，整行可点。"""

    toggled = Signal(bool)

    def __init__(self, theme: Theme, text: str, hint: str = "", checked: bool = False,
                 parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.theme = theme
        self.setCursor(Qt.PointingHandCursor)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 2, 0, 2)
        lay.setSpacing(8)
        self.box = MiniCheck(theme, checked)
        label = QLabel(text)
        label.setStyleSheet(f"font-size:12px;color:{theme.color('fg')};")
        lay.addWidget(self.box)
        lay.addWidget(label)
        if hint:
            h = QLabel(hint)
            h.setStyleSheet(f"font-size:11px;color:{theme.color('fg_muted')};")
            lay.addWidget(h)
        lay.addStretch(1)
        # MiniCheck 是 QAbstractButton（checkable）：点击时它已经自己翻转过了，
        # 这里只能「读结果再上报」，绝不能再 setChecked(not …)，否则翻两次等于没动，
        # 而且 toggled 会发出旧值（用户实测：勾不上、还弹"已关闭"）。
        self.box.clicked.connect(self._on_box_clicked)
        label.mousePressEvent = lambda ev: self.box.click()   # type: ignore[assignment]

    def mousePressEvent(self, ev) -> None:      # 整行（含右侧空白）都可点
        super().mousePressEvent(ev)
        self.box.click()

    def _on_box_clicked(self, checked: bool) -> None:
        self.toggled.emit(bool(checked))

    def apply_state(self, checked: bool) -> None:
        self.box.setChecked(checked)

    def isChecked(self) -> bool:
        return self.box.isChecked()

    def setChecked(self, checked: bool) -> None:
        self.box.setChecked(checked)


class ShareSlider(QWidget):
    """可拖动的占比滑块（0~100%）。总占比由引擎保证合计 100%。"""

    preview = Signal(int)
    committed = Signal(int)

    def __init__(self, theme: Theme, value: float = 50.0, enabled: bool = True,
                 parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.theme = theme
        self.value = float(value)
        self.enabled = enabled
        self.dragging = False
        self.setMinimumWidth(96)
        self.setFixedHeight(20)
        self.setCursor(Qt.PointingHandCursor if enabled else Qt.ArrowCursor)
        self.setToolTip("占比决定新连接的分配比例，不是限速；所有聚合链路合计 100%")

    def set_state(self, value: float, enabled: bool) -> None:
        if abs(value - self.value) < 0.05 and enabled == self.enabled:
            return
        self.value = float(value)
        self.enabled = enabled
        self.setCursor(Qt.PointingHandCursor if enabled else Qt.ArrowCursor)
        self.update()

    def _value_at(self, x: int) -> int:
        w = max(1, self.width() - 2)
        v = (x - 1) / w * 100
        return int(max(1, min(99, round(v))))

    def mousePressEvent(self, ev) -> None:
        if not self.enabled:
            return
        self.dragging = True
        self.value = self._value_at(int(ev.position().x()))
        self.preview.emit(int(self.value))
        self.update()

    def mouseMoveEvent(self, ev) -> None:
        if not self.dragging or not self.enabled:
            return
        v = self._value_at(int(ev.position().x()))
        if v != self.value:
            self.value = v
            self.preview.emit(int(v))
            self.update()

    def mouseReleaseEvent(self, ev) -> None:
        if not self.dragging:
            return
        self.dragging = False
        if self.enabled:
            self.committed.emit(int(self.value))

    def paintEvent(self, _ev) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w = self.width() - 2
        track_y = 8
        t = self.theme.t
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(t["muted"]))
        p.drawRoundedRect(QRectF(1, track_y, w, 4), 2, 2)
        frac = 0.0 if not self.enabled else max(0.0, min(1.0, self.value / 100.0))
        if frac > 0:
            p.setBrush(QColor(t["primary"]))
            p.drawRoundedRect(QRectF(1, track_y, max(3.0, w * frac), 4), 2, 2)
        knob_x = 1 + w * frac
        p.setBrush(QColor("#ffffff"))
        p.setPen(QPen(QColor(t["primary"] if self.enabled else t["border"]), 1.6))
        p.drawEllipse(QRectF(knob_x - 5, track_y - 3.5, 11, 11))


class RoleSeg(QWidget):
    roleChanged = Signal(str)

    def __init__(self, theme: Theme, role: str = "unused", parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.theme = theme
        self.role = role
        self.hover = ""
        self.setFixedHeight(22)
        self.setMinimumWidth(148)
        self.setCursor(Qt.PointingHandCursor)

    def set_role(self, role: str) -> None:
        if role != self.role:
            self.role = role
            self.update()

    def _segments(self) -> List[tuple]:
        w = self.width() / 4
        return [(ROLE_ORDER[i], QRectF(i * w, 0, w, self.height())) for i in range(4)]

    def mousePressEvent(self, ev) -> None:
        x = ev.position().x()
        for role, rect in self._segments():
            if rect.contains(QPointF(x, self.height() / 2)):
                self.roleChanged.emit(role)
                return

    def mouseMoveEvent(self, ev) -> None:
        x = ev.position().x()
        hit = ""
        for role, rect in self._segments():
            if rect.contains(QPointF(x, self.height() / 2)):
                hit = role
        if hit != self.hover:
            self.hover = hit
            self.update()

    def leaveEvent(self, _ev) -> None:
        self.hover = ""
        self.update()

    def paintEvent(self, _ev) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(QPen(c(self.theme, "border"), 1))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(QRectF(0.5, 0.5, self.width() - 1, self.height() - 1), 6, 6)
        font = QFont(FONT_SANS)
        font.setPixelSize(11)
        p.setFont(font)
        for role, rect in self._segments():
            active = role == self.role
            if active:
                bg = c(self.theme, "warning_surface") if role == "emergency" \
                    else c(self.theme, "secondary")
                p.setPen(Qt.NoPen)
                p.setBrush(bg)
                p.drawRoundedRect(rect.adjusted(2, 2, -2, -2), 4, 4)
            elif role == self.hover:
                p.setPen(Qt.NoPen)
                p.setBrush(c(self.theme, "muted"))
                p.drawRoundedRect(rect.adjusted(2, 2, -2, -2), 4, 4)
            if active and role == "emergency":
                p.setPen(c(self.theme, "warning"))
            elif active:
                p.setPen(c(self.theme, "fg"))
            else:
                p.setPen(c(self.theme, "fg_muted"))
            p.drawText(rect, Qt.AlignCenter, ROLE_NAMES[role])


class Dot(QWidget):
    def __init__(self, theme: Theme, state: str = "ok", parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.theme = theme
        self.state = state
        self.setFixedSize(8, 8)

    def set_state(self, state: str) -> None:
        if state != self.state:
            self.state = state
            self.update()

    def paintEvent(self, _ev) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        col = {"ok": "success", "breaker": "danger", "down": "danger",
               "warn": "warning"}.get(self.state, "border")
        p.setBrush(c(self.theme, col))
        p.drawEllipse(QRectF(0.5, 0.5, 7, 7))


class LinkCard(QFrame):
    """链路卡片：勾选 / 名称 / 速率 / 连接数 / 延迟 / 出口 / 角色 / 权重。"""

    roleRequested = Signal(str, str)      # identity, role
    weightRequested = Signal(str, int)    # identity, weight
    checkRequested = Signal(str)          # identity

    def __init__(self, theme: Theme, data: Dict, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.theme = theme
        self.setObjectName("LinkCard")
        self.identity = data["identity"]
        self.role = data.get("role", "unused")
        self.weight = float(data.get("share", 50) or 50)
        self.enabled_weight = self.role == "aggregate"
        self.state = data.get("state", "ok")
        self.rate = float(data.get("rate_in", 0.0))
        self.capacity = float(data.get("capacity_mbps", 0) or 0)
        self.setFixedHeight(140)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 7, 12, 7)
        root.setSpacing(4)

        top = QHBoxLayout()
        top.setSpacing(7)
        self.check = MiniCheck(theme, self.role == "aggregate")
        self.check.clicked.connect(lambda: self.checkRequested.emit(self.identity))
        self.dot = Dot(theme, "ok" if self.role == "aggregate" else "idle")
        self.name = QLabel(data.get("name", ""))
        self.name.setStyleSheet("font-size:13px;font-weight:500;")
        self.metered = Badge("计费", "warning", theme)
        self.metered.setVisible(bool(data.get("metered")))
        self.shared = Badge("同源", "warning", theme)
        self.shared.setVisible(bool(data.get("shared")))
        self.shared.setToolTip("与其他链路共用公网出口：只有在每条链路自身瓶颈"
                               "低于共享上行时才有叠加收益")
        self.speed = QLabel(_speed_label(self.capacity))
        self.speed.setProperty("class", "Muted")
        self.speed.setStyleSheet(f"color:{theme.color('fg_muted')};font-size:11px;")
        top.addWidget(self.check)
        top.addWidget(self.dot)
        top.addWidget(self.name)
        top.addWidget(self.shared)
        top.addWidget(self.metered)
        top.addStretch(1)
        top.addWidget(self.speed)
        root.addLayout(top)

        rate_row = QHBoxLayout()
        rate_row.setSpacing(5)
        self.rate_num = QLabel("0.0")
        self.rate_num.setObjectName("BigNum")
        self.rate_unit = QLabel("MB/s")
        self.rate_unit.setStyleSheet(f"color:{theme.color('fg_muted')};font-size:11px;")
        self.state_badge = Badge("正常", "success", theme)
        rate_row.addWidget(self.rate_num)
        rate_row.addWidget(self.rate_unit)
        rate_row.addStretch(1)
        rate_row.addWidget(self.state_badge)
        root.addLayout(rate_row)
        self.bar = _Bar(theme)
        root.addWidget(self.bar)
        foot = QHBoxLayout()
        foot.setSpacing(8)
        self.conns = QLabel("0 活动 / 0 累计")
        self.conns.setStyleSheet(f"color:{theme.color('fg_muted')};font-size:11px;")
        self.latency = QLabel("—")
        self.latency.setStyleSheet(f"color:{theme.color('fg_muted')};font-size:11px;")
        foot.addWidget(self.conns)
        foot.addStretch(1)
        foot.addWidget(self.latency)
        root.addLayout(foot)

        self.meta_line = QLabel("")
        self.meta_line.setStyleSheet(f"color:{theme.color('fg_muted')};font-size:11px;"
                                     f"font-family:{FONT_MONO};")
        root.addWidget(self.meta_line)

        sep = QFrame()
        sep.setObjectName("Rule")
        sep.setFixedHeight(1)
        root.addWidget(sep)

        ctrl = QHBoxLayout()
        ctrl.setSpacing(8)
        self.seg = RoleSeg(theme, self.role)
        self.seg.roleChanged.connect(lambda r: self.roleRequested.emit(self.identity, r))
        self.bars = ShareSlider(theme, self.weight, self.enabled_weight)
        self.bars.preview.connect(lambda v: self.weight_label.setText(f"{v}%"))
        self.bars.committed.connect(lambda v: self.weightRequested.emit(self.identity, v))
        self.weight_label = QLabel(f"{self.weight:.0f}%" if self.enabled_weight else "—")
        self.weight_label.setStyleSheet(f"color:{theme.color('fg_muted')};font-size:11px;")
        self.weight_label.setMinimumWidth(38)
        self.weight_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        ctrl.addWidget(self.seg)
        ctrl.addSpacing(6)
        ctrl.addWidget(self.bars, 1)
        ctrl.addWidget(self.weight_label)
        root.addLayout(ctrl)

        self.update_data(data)

    # ------------------------------------------------------------------
    def update_data(self, data: Dict, running: bool = True) -> None:
        t = self.theme.t
        role = data.get("role", "unused")
        state = data.get("state", "ok")
        role_changed = role != self.role
        self.role = role
        self.state = state
        self.rate = float(data.get("rate_in", 0.0))
        self.capacity = float(data.get("capacity_mbps", 0) or 0)
        share = float(data.get("share", 50) or 0)
        aggregated = role == "aggregate"
        if abs(share - self.weight) > 0.05:
            self.weight = share
            if not self.bars.dragging:
                self.weight_label.setText(f"{share:.0f}%" if aggregated else "—")
        if role_changed:
            self.seg.set_role(role)
            self.check.setChecked(aggregated)
            self.weight_label.setText(f"{share:.0f}%" if aggregated else "—")
            self.metered.setVisible(bool(data.get("metered")))
        self.shared.setVisible(bool(data.get("shared")))
        if aggregated and self.bars.dragging:
            self.bars.set_state(self.bars.value, aggregated)
        else:
            self.bars.set_state(share, aggregated)

        nic_in = float(data.get("nic_rate_in") or 0.0)
        nic_ready = bool(data.get("nic_ready"))
        shown = nic_in if nic_ready else self.rate
        self.rate_num.setText(f"{shown / 1e6:.1f}")
        self.rate_unit.setText("MB/s 网卡" if nic_ready else "MB/s 聚合")
        idle_rate = shown <= 0
        self.rate_num.setStyleSheet(
            f"font-size:24px;font-weight:500;color:"
            f"{self.theme.color('fg_muted') if idle_rate else self.theme.color('fg')};")
        self.speed.setText(_speed_label(self.capacity))
        self.conns.setText(
            f"聚合 {self.rate / 1e6:.1f} MB/s · {data.get('conns', 0)} 活动")
        self.latency.setText(f"{data.get('latency_ms', 0):.0f} ms" if aggregated and
                             data.get("latency_ms") else ("—" if not aggregated else "—"))
        egress = data.get("egress") or ""
        if state == "breaker":
            meta = (f"链路连续失败，已暂停分流 · {int(data.get('breaker_left', 0))} 秒后自动重试")
            meta_color = t["danger"]
            self.warn_tip = ("这是链路自保护，不是程序故障：\n"
                             "• 同一目标在两条链路上都连不上 → 判定为目标不可达，不算链路故障\n"
                             "• 需连续 5 次失败且涉及 ≥2 个不同目标才会暂停\n"
                             "• 暂停 60 秒后半开探测，通了立即恢复；也可点「立即重试」")
        elif state == "down":
            meta, meta_color = "网卡未连接，无法参与分流", t["danger"]
        elif data.get("same_peer") and data.get("shared"):
            meta = f"出口 {egress or data.get('ip', '')} · 同源聚合（共享出口）"
            meta_color = t["warning"]
        elif data.get("same_peer"):
            meta = f"出口 {egress or data.get('ip', '')} · 与「{data['same_peer']}」同源"
            meta_color = t["warning"]
        elif data.get("metered"):
            meta = f"出口 {egress or '—'} · 按流量计费，默认不参与聚合"
            meta_color = t["warning"]
        elif aggregated:
            meta = f"出口 {egress}" if egress else f"本机 {data.get('ip', '')}"
            meta_color = t["fg_muted"]
        else:
            meta = f"本机 {data.get('ip', '')}" + (f" · 出口 {egress}" if egress else "")
            meta_color = t["fg_muted"]
        self.meta_line.setText(meta)
        self.meta_line.setStyleSheet(
            f"color:{meta_color};font-size:11px;font-family:{FONT_MONO};")
        self.meta_line.setToolTip(getattr(self, "warn_tip", "") or meta)

        # 状态徽标：未启动时不得显示「正常」，避免误以为已在聚合
        if state == "down":
            self.state_badge.apply("danger", "离线")
        elif state == "breaker":
            left = int(data.get("breaker_left", 0))
            self.state_badge.apply("warning", f"异常 {left}s")
        elif not running and aggregated:
            self.state_badge.apply("muted", "未启动")
        elif not running:
            self.state_badge.apply("muted", ROLE_NAMES.get(role, role))
        elif aggregated:
            self.state_badge.apply("success", "正常")
        else:
            self.state_badge.apply("muted", ROLE_NAMES.get(role, role))

        # 卡片外框与背景
        if state == "down":
            border, bg = t["danger"], t["muted2"]
        elif state == "breaker":
            border, bg = t["danger"], t["card"]
        elif aggregated:
            border, bg = t["primary"], t["card"]
        else:
            border, bg = t["muted"], t["muted2"]
        self.setStyleSheet(
            f"QFrame#LinkCard{{background:{bg};border:1px solid {border};border-radius:8px;}}")
        self.name.setStyleSheet(
            f"font-size:13px;font-weight:500;color:"
            f"{t['fg_muted'] if not aggregated else t['fg']};")
        self.dot.set_state("danger" if state in ("breaker", "down")
                           else ("ok" if (aggregated and running) else "idle"))
        self.check.setChecked(aggregated)

        # 填充条：当前速率 / 链路带宽
        pct = 0.0
        base_rate = (nic_in if nic_ready else self.rate)
        if self.capacity > 0 and aggregated and base_rate > 0:
            pct = min(1.0, (base_rate * 8 / 1e6) / self.capacity)
        self.bar.set_value(pct, self.theme.series(self._series_index(data)))

    def _series_index(self, data: Dict) -> int:
        try:
            return max(0, int(data.get("id", 1)) - 1)
        except (TypeError, ValueError):
            return 0


def _speed_label(capacity: float) -> str:
    if capacity <= 0:
        return "速率未知"
    return f"{capacity / 1000:g} Gbps" if capacity >= 1000 else f"{capacity:.0f} Mbps"


class _Bar(QWidget):
    def __init__(self, theme: Theme):
        super().__init__()
        self.theme = theme
        self.value = 0.0
        self.color_key = theme.color("primary")
        self.setFixedHeight(4)

    def set_value(self, value: float, color: str) -> None:
        self.value = value
        self.color_key = color
        self.update()

    def paintEvent(self, _ev) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(c(self.theme, "muted"))
        p.drawRoundedRect(QRectF(0, 0, self.width(), 4), 2, 2)
        if self.value > 0:
            p.setBrush(QColor(self.color_key))
            p.drawRoundedRect(QRectF(0, 0, max(4, self.width() * self.value), 4), 2, 2)


class RateChart(QWidget):
    """实时速率 · 最近 60 秒（每条聚合链路一条折线）。"""

    def __init__(self, theme: Theme, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.theme = theme
        self.setMinimumHeight(96)
        self.series: List[Dict] = []          # [{"name":..,"color":..,"data":[...]}]
        self.empty_text = "启动聚合后显示实时速率曲线"
        self.note_text = ""
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

    def set_series(self, series: List[Dict], empty_text: str = "",
                   note: str = "") -> None:
        self.series = series
        if empty_text:
            self.empty_text = empty_text
        self.note_text = note
        self.update()

    def paintEvent(self, _ev) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, h = self.width(), self.height()
        pad_l, pad_r, pad_t, pad_b = 42, 8, 8, 16
        plot = QRectF(pad_l, pad_t, max(10, w - pad_l - pad_r), max(10, h - pad_t - pad_b))
        t = self.theme.t
        has_data = any(len(s["data"]) > 1 for s in self.series)
        if not has_data:
            p.setPen(QColor(t["fg_muted"]))
            f = QFont(FONT_SANS)
            f.setPixelSize(12)
            p.setFont(f)
            p.drawText(plot, Qt.AlignCenter, self.empty_text)
            p.setPen(QPen(QColor(t["muted"]), 1))
            p.drawLine(QPointF(plot.left(), plot.bottom()), QPointF(plot.right(), plot.bottom()))
            return

        peak = max([max(s["data"] or [0]) for s in self.series] + [0.05])
        peak = _nice_ceiling(peak)
        font = QFont(FONT_SANS)
        font.setPixelSize(10)
        p.setFont(font)
        # 网格 + Y 轴刻度
        for i in range(4):
            y = plot.top() + plot.height() * i / 3
            p.setPen(QPen(QColor(t["border"]), 1, Qt.DotLine))
            p.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))
            val = peak * (3 - i) / 3
            p.setPen(QColor(t["dim"]))
            p.drawText(QRectF(0, y - 7, pad_l - 6, 14),
                       Qt.AlignRight | Qt.AlignVCenter, _fmt_tick(val))
        # 折线（只给第一条铺很淡的底，避免多条互相遮盖）
        for si, s in enumerate(self.series):
            data = s["data"][-60:]
            if len(data) < 2:
                continue
            pts = []
            n = len(data)
            for i, v in enumerate(data):
                x = plot.left() + plot.width() * (i / max(1, n - 1))
                y = plot.bottom() - plot.height() * min(1.0, v / peak)
                pts.append(QPointF(x, y))
            base = QColor(s["color"])
            if si == 0:
                fill = QPainterPath(pts[0])
                for pt in pts[1:]:
                    fill.lineTo(pt)
                fill.lineTo(pts[-1].x(), plot.bottom())
                fill.lineTo(pts[0].x(), plot.bottom())
                fill.closeSubpath()
                grad = QLinearGradient(0, plot.top(), 0, plot.bottom())
                top = QColor(base)
                top.setAlpha(26)
                bot = QColor(base)
                bot.setAlpha(2)
                grad.setColorAt(0, top)
                grad.setColorAt(1, bot)
                p.setPen(Qt.NoPen)
                p.setBrush(QBrush(grad))
                p.drawPath(fill)
                p.setBrush(Qt.NoBrush)
            p.setPen(QPen(base, 1.6, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            p.drawPolyline(QPolygonF(pts))
            p.setPen(Qt.NoPen)
            p.setBrush(base)
            p.drawEllipse(pts[-1], 2.4, 2.4)

        if self.note_text:
            p.setPen(QColor(t["fg_muted"]))
            p.drawText(QRectF(plot.left(), plot.top() + 2, plot.width() - 4, 14),
                       Qt.AlignRight | Qt.AlignVCenter, self.note_text)
        p.setPen(QColor(t["dim"]))
        p.drawText(QRectF(plot.left(), plot.bottom() + 2, 60, 14),
                   Qt.AlignLeft | Qt.AlignVCenter, "60 秒前")
        p.drawText(QRectF(plot.right() - 60, plot.bottom() + 2, 60, 14),
                   Qt.AlignRight | Qt.AlignVCenter, "现在")


def _fmt_tick(v: float) -> str:
    if v <= 0:
        return "0"
    if v >= 10:
        return f"{v:.0f}"
    if v >= 1:
        return f"{v:.1f}"
    return f"{v:.2f}"


def _nice_ceiling(v: float) -> float:
    if v <= 0:
        return 1.0
    exp = math.floor(math.log10(v))
    base = 10 ** exp
    for mult in (1, 2, 2.5, 5, 10):
        if v <= base * mult:
            return base * mult
    return base * 10


class Legend(QWidget):
    def __init__(self, theme: Theme, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.theme = theme
        self.items: List[tuple] = []
        self.setFixedHeight(16)

    def set_items(self, items: List[tuple]) -> None:
        self.items = items
        self.update()

    def paintEvent(self, _ev) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        f = QFont(FONT_SANS)
        f.setPixelSize(11)
        p.setFont(f)
        x = 0
        for name, color in self.items:
            p.setPen(QPen(QColor(color), 2, Qt.SolidLine, Qt.RoundCap))
            p.drawLine(QPointF(x, 8), QPointF(x + 9, 8))
            x += 13
            p.setPen(QColor(self.theme.color("fg_muted")))
            tw = QFontMetrics(f).horizontalAdvance(name)
            p.drawText(QRectF(x, 0, tw + 2, 16), Qt.AlignLeft | Qt.AlignVCenter, name)
            x += tw + 14


class Toast(QLabel):
    """底部提示，2.6 秒自动消失。"""

    def __init__(self, parent: QWidget, theme: Theme):
        super().__init__(parent)
        self.theme = theme
        self.setVisible(False)
        self.setAlignment(Qt.AlignCenter)
        self.setWordWrap(False)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(lambda: self.setVisible(False))
        self.setStyleSheet(
            f"QLabel{{background:{theme.color('card')};color:{theme.color('fg')};"
            f"border:1px solid {theme.color('border')};border-radius:8px;"
            f"padding:8px 16px;font-size:12px;}}")
        apply_shadow(self, theme, 20, 6)

    def show_message(self, text: str, level: str = "info", ms: int = 2600) -> None:
        t = self.theme.t
        fg = {"info": t["fg"], "success": t["success"], "warning": t["warning"],
              "danger": t["danger"]}.get(level, t["fg"])
        self.setStyleSheet(
            f"QLabel{{background:{t['card']};color:{fg};border:1px solid {t['border']};"
            f"border-radius:8px;padding:8px 16px;font-size:12px;}}")
        self.setText(text)
        self.adjustSize()
        self.move(max(12, (self.parent().width() - self.width()) // 2),
                  self.parent().height() - self.height() - 58)
        self.show()
        self.raise_()
        self._timer.start(ms)

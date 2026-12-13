"""自动权重（AW-2 ~ AW-9，v1.4 改为百分比占比）。

评分 = 吞吐余量 55% + 延迟 25% + 成功 20%，三项归一化到 0~1。
目标占比 = 平滑后的健康分占全部参与链路健康分之和的比例（绝对分差映射，
不做 min-max——AW-3），再按防振荡四件套限幅：α=0.3、冷却 8 秒、
单次最多 10 个百分点、滞回 4 个百分点。总占比恒为 100%。
空闲（总速率 < 32 KB/s）不调整（AW-5）；熔断链路不参与（AW-6）。
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Dict, List, Optional

W_THROUGHPUT = 0.55
W_LATENCY = 0.25
W_SUCCESS = 0.20

ALPHA = 0.3
COOLDOWN_S = 8.0
STEP_PP = 10.0          # 单次最多变 10 个百分点
HYSTERESIS_PP = 4.0     # 目标与当前差小于 4 个百分点不动
MIN_SHARE = 5.0
IDLE_BYTES_PER_S = 32 * 1024
LATENCY_CEIL_MS = 150.0


@dataclass
class LinkSample:
    """引擎每秒喂入一条采样。"""
    identity: str
    name: str
    rate_bps: float = 0.0            # 该链路当前吞吐（字节/秒）
    capacity_bps: float = 0.0        # 链路理论带宽（字节/秒），0 表示未知
    latency_ms: float = 0.0          # 0 表示无观测
    fail_rate: float = 0.0           # 0~1
    role: str = "unused"
    breaker_open: bool = False
    share: float = 50.0              # 当前占比（%）


@dataclass
class LinkDecision:
    identity: str
    name: str
    health: float = 0.0
    score_smoothed: float = 0.0
    headroom: float = 0.0
    latency_score: float = 0.0
    success_score: float = 1.0
    current_share: float = 50.0
    target_share: float = 50.0
    last_change: float = 0.0
    skip_reason: str = ""

    def to_dict(self) -> Dict:
        return {
            "identity": self.identity, "name": self.name,
            "health": round(self.health, 3), "smoothed": round(self.score_smoothed, 3),
            "headroom": round(self.headroom, 3),
            "latency_score": round(self.latency_score, 3),
            "success_score": round(self.success_score, 3),
            "current_share": round(self.current_share, 1),
            "target_share": round(self.target_share, 1),
            "skip_reason": self.skip_reason,
        }


class AutoWeighter:
    """可单测的调权器：输入每链路采样与当前占比，输出新占比。"""

    def __init__(self) -> None:
        self.alpha = ALPHA
        self.cooldown_s = COOLDOWN_S
        self.step_pp = STEP_PP
        self.hysteresis_pp = HYSTERESIS_PP
        self.min_share = MIN_SHARE
        self.adjust_count = 0
        self.decisions: Dict[str, LinkDecision] = {}
        self.events: List[Dict] = []
        self._last_adjust: Dict[str, float] = {}

    # ---------- 单次评分 ----------
    def score(self, s: LinkSample) -> LinkDecision:
        prev = self.decisions.get(s.identity)
        headroom = 0.5
        if s.capacity_bps and s.capacity_bps > 0:
            headroom = 1.0 - min(1.0, s.rate_bps / s.capacity_bps)
        elif prev is not None:
            headroom = prev.headroom
        if s.latency_ms > 0:
            latency_score = max(0.0, min(1.0, (LATENCY_CEIL_MS - s.latency_ms) / LATENCY_CEIL_MS))
        else:
            latency_score = prev.latency_score if prev else 0.5
        success = max(0.0, min(1.0, 1.0 - s.fail_rate))
        health = W_THROUGHPUT * headroom + W_LATENCY * latency_score + W_SUCCESS * success
        smoothed = health if prev is None or prev.score_smoothed <= 0 \
            else self.alpha * health + (1 - self.alpha) * prev.score_smoothed
        d = LinkDecision(
            identity=s.identity, name=s.name, health=health, score_smoothed=smoothed,
            headroom=headroom, latency_score=latency_score, success_score=success,
            current_share=float(s.share if s.share else (prev.current_share if prev else 50.0)),
            target_share=float(prev.target_share if prev else s.share),
            last_change=(prev.last_change if prev else 0.0),
        )
        self.decisions[s.identity] = d
        return d

    @staticmethod
    def _normalize(values: Dict[str, float]) -> Dict[str, float]:
        """按最小值 5% 约束，规整到合计 100%。"""
        keys = list(values)
        if not keys:
            return {}
        total = sum(max(0.01, v) for v in values.values())
        scaled = {k: 100.0 * max(0.01, v) / total for k, v in values.items()}
        for _ in range(4):
            low = [k for k, v in scaled.items() if v < MIN_SHARE]
            if not low:
                break
            deficit = sum(MIN_SHARE - scaled[k] for k in low)
            rest = {k: v for k, v in scaled.items() if k not in low}
            rest_sum = sum(rest.values()) or 1.0
            for k in low:
                scaled[k] = MIN_SHARE
            for k in rest:
                scaled[k] = max(MIN_SHARE, scaled[k] - deficit * scaled[k] / rest_sum)
        out = {k: round(v, 1) for k, v in scaled.items()}
        diff = round(100.0 - sum(out.values()), 1)
        if out and abs(diff) >= 0.1:
            first = max(out, key=lambda k: out[k])
            out[first] = round(max(MIN_SHARE, out[first] + diff), 1)
        return out

    # ---------- 周期性调权 ----------
    def tick(self, samples: List[LinkSample], total_rate_bps: float,
             now: Optional[float] = None) -> Dict[str, float]:
        """返回 {identity: 新占比}，仅包含本次真正变化的链路。"""
        now = now if now is not None else time.time()
        eligible = [s for s in samples if s.role == "aggregate" and not s.breaker_open]
        for s in samples:
            if s.role != "aggregate":
                continue
            d = self.score(s)
            if s.breaker_open:
                d.skip_reason = "熔断中不调权"
        if not eligible:
            return {}
        if total_rate_bps < IDLE_BYTES_PER_S:
            for s in eligible:
                self.decisions[s.identity].skip_reason = "空闲（<32 KB/s）不调权"
            return {}
        if len(eligible) == 1:
            self.decisions[eligible[0].identity].skip_reason = "只有一条链路"
            return {}

        desired = self._normalize({s.identity: max(0.05, self.decisions[s.identity].score_smoothed)
                                   for s in eligible})
        max_delta = max(abs(desired[s.identity] - self.decisions[s.identity].current_share)
                        for s in eligible)
        if max_delta < self.hysteresis_pp:
            for s in eligible:
                self.decisions[s.identity].skip_reason = "未越过滞回阈值"
            return {}
        cooling = [s for s in eligible
                   if now - self._last_adjust.get(s.identity, 0.0) < self.cooldown_s]
        if cooling:
            for s in cooling:
                left = self.cooldown_s - (now - self._last_adjust.get(s.identity, 0.0))
                self.decisions[s.identity].skip_reason = f"冷却中（剩 {left:.0f}s）"
            return {}

        stepped: Dict[str, float] = {}
        for s in eligible:
            cur = self.decisions[s.identity].current_share
            want = desired[s.identity]
            delta = max(-self.step_pp, min(self.step_pp, want - cur))
            stepped[s.identity] = max(self.min_share, cur + delta)
        new_shares = self._normalize(stepped)

        changed: Dict[str, float] = {}
        for s in eligible:
            d = self.decisions[s.identity]
            nv = new_shares[s.identity]
            d.target_share = round(desired[s.identity], 1)
            if abs(nv - d.current_share) >= 0.5:
                d.current_share = nv
                d.last_change = now
                self._last_adjust[s.identity] = now
                changed[s.identity] = nv
                self.events.append({"at": now, "link": s.name,
                                    "share": nv, "health": round(d.health, 3)})
                del self.events[:-200]
            else:
                d.skip_reason = "变化不足 0.5%"
        if changed:
            self.adjust_count += 1
        return changed

    # ---------- 展示 ----------
    def table(self) -> List[Dict]:
        return [d.to_dict() for d in self.decisions.values()]

    def reset(self) -> None:
        self.decisions.clear()
        self._last_adjust.clear()
        self.adjust_count = 0
        self.events.clear()

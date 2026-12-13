"""聚合引擎：状态机 + 网卡扫描 + 自检 + 采样 + 自动权重 + 熔断恢复。

界面只与本模块交互（UI-2：不经过 HTTP），所有耗时操作都在工作线程执行，
界面线程只读取 `snapshot()` 的缓存结果（PF-1 ~ PF-4）。
"""
from __future__ import annotations

import itertools
import os
import threading
import time
import traceback
from collections import deque
from typing import Callable, Dict, List, Optional, Tuple

from . import net
from .autoweight import AutoWeighter, LinkSample
from .config import Config, log_dir
from .proxy import Aggregator, LinkRuntime, RuleSet
from .selfcheck import run_selfcheck
from .systemproxy import SystemProxy
from .tun import TunService, component_state, download_component

# 链路 id 全局自增（只增不回收），保证 pick_link 的轮询键永不重复
_LINK_SEQ = itertools.count(1)

STATE_STOPPED = "stopped"
STATE_STARTING = "starting"
STATE_RUNNING = "running"
STATE_DEGRADED = "degraded"
STATE_STOPPING = "stopping"
STATE_ERROR = "error"


def _short_err(err: str) -> str:
    """把底层错误压成两三个字，便于表格一列内显示。"""
    e = (err or "").lower()
    if "timed out" in e or "timeout" in e:
        return "超时"
    if "refused" in e or "10061" in e:
        return "拒绝"
    if "unreachable" in e or "10051" in e or "10065" in e:
        return "不可达"
    if "dns" in e or "11001" in e:
        return "DNS失败"
    if "reset" in e or "10054" in e:
        return "被重置"
    return (err or "失败")[:12]


class _StartAborted(Exception):
    """启动阶段主动中止（已由 _fail 记录原因），用于跳出 _start_dataplane。"""

MODE_NAMES = {"proxy": "代理模式", "system": "系统代理", "tun": "网卡模式"}
ROLE_NAMES = {"aggregate": "聚合", "backup": "备份", "emergency": "应急", "unused": "不用"}

SAME_SOURCE_HINT = "同源：与「{other}」共用出口 {egress}，同时参与无增益"


class Engine:
    def __init__(self, cfg: Config, log: Optional[Callable[[str], None]] = None,
                 demo: Optional[bool] = None) -> None:
        self.cfg = cfg
        self._log = log or (lambda m: None)
        self._lock = threading.RLock()
        self.state = STATE_STOPPED
        self.state_since = time.time()
        self.mode = str(cfg.get("mode", "proxy"))
        self.port = int(cfg.get("port", 7890))
        # 代理无鉴权：只允许回环监听。配置被改成 0.0.0.0/局域网地址时拒绝，
        # 否则等于把"不限速、无认证"的代理开放给同网段（S-1）。
        raw_host = str(cfg.get("listen_host", "127.0.0.1") or "127.0.0.1").strip()
        self._host_rejected = ""
        if raw_host not in ("127.0.0.1", "localhost", "::1"):
            self._host_rejected = raw_host
            raw_host = "127.0.0.1"
        self.host = raw_host

        self._links: List[LinkRuntime] = []          # 就地变更，Aggregator 持有同一引用
        self._link_map: Dict[str, LinkRuntime] = {}
        self._adapters: List[net.Adapter] = []
        self._ignored_adapters: List[net.Adapter] = []
        self._egress_cache: Dict[str, Tuple[float, str]] = {}
        self._scanning = False
        self._scan_at = 0.0
        self._last_error = ""
        self._start_errors: List[str] = []

        self.rules = RuleSet(cfg.get("rules.direct_processes") or [],
                             cfg.get("rules.forced_egress") or [])
        self.sysproxy = SystemProxy()
        self.auto = AutoWeighter()
        self.auto_enabled = bool(cfg.get("auto_weight", True))
        self.aggregator: Optional[Aggregator] = None

        self._stop_flag = threading.Event()
        self._sampler: Optional[threading.Thread] = None
        self._events: deque = deque(maxlen=400)
        self._hist_total: deque = deque(maxlen=180)
        self._hist_links: Dict[str, deque] = {}
        self._peak_total = 0.0
        self._peak_single: Dict[str, float] = {}
        self._session_start = 0.0
        self._selfcheck: Dict = {}
        self._health: Dict = {}
        self._health_running = False
        self._stats: Dict = {"total_in": 0.0, "total_out": 0.0, "conns": [], "links": []}
        # demo=None 时读配置；命令行 --demo 传入 True 只影响本次运行，不落盘
        self._demo = bool(cfg.get("ui.demo", False)) if demo is None else bool(demo)
        self._demo_t = 0.0
        self._degrade_reason = ""
        self._same_subnet: List[Dict] = []
        self._same_subnet_note = ""
        self._recovered_at: Dict[str, float] = {}
        self._net_dirty = True
        self._zero_seconds = 0
        self._zero_hint_at = 0.0
        self._tun_started_at = 0.0
        # TUN 模式的「目标 → 真实进程」映射（来自 sing-box Clash API）
        self._tun_proc_map: Dict[Tuple[str, int], str] = {}
        self._dns_cache: Dict[str, Tuple[float, str]] = {}
        self._proc_sync_at = 0.0
        self._other_agg: List[str] = []
        self._other_agg_at = 0.0
        self._shared_groups: Dict[str, List[str]] = {}
        self.tun = TunService(self.cfg, self.port, log=self._log)
        # TUN 能力探测含网卡枚举（慢操作），只在构造/切到设置页/下载后刷新，
        # 不放进每秒刷新路径（PF-2）。
        self._tun_state: Dict = component_state(self.cfg)

        self._drain_recovery = self.sysproxy.recover_if_needed(self.port)

    # ---------------------------------------------------------------- 事件
    def emit(self, text: str, level: str = "info") -> None:
        with self._lock:
            self._events.append({"at": time.time(), "text": text, "level": level,
                                 "clock": time.strftime("%H:%M:%S")})
        self._log(f"[{level}] {text}")

    def drain_events(self) -> List[Dict]:
        with self._lock:
            items = list(self._events)
            self._events.clear()
        return items

    def log_history(self) -> List[Dict]:
        with self._lock:
            return list(self._events)[-200:]

    # ---------------------------------------------------------------- 扫描
    def scan(self) -> None:
        """异步扫描网卡（慢操作按需触发，PF-3）。"""
        with self._lock:
            if self._scanning:
                return
            self._scanning = True
        threading.Thread(target=self._scan_work, daemon=True, name="scan").start()

    def _scan_work(self) -> None:
        try:
            if self._demo:
                self._apply_adapters(demo=True)
                self._detect_same_source()
                self.emit("演示模式：使用模拟网卡数据，不会真实转发流量", "warn")
                return
            adapters = net.enrich_with_gateways(net.list_adapters())
            physical = [a for a in adapters if not a.is_virtual]
            pool = [a for a in physical if a.up and a.ip]
            offline = [a for a in physical if not (a.up and a.ip)]
            virtual = [a for a in adapters if a.is_virtual]
            self._ignored_adapters = virtual + offline
            # 出口探测：只在本次扫描中做一次，单条最长 4 秒，并发执行
            cand = list(pool)
            threads = []
            for a in cand:
                hit = self._egress_cache.get(a.identity)
                if hit and time.time() - hit[0] < 300:
                    continue
                t = threading.Thread(target=self._probe_egress_one, args=(a,), daemon=True)
                t.start()
                threads.append(t)
            for t in threads:
                t.join(timeout=5.0)
            self._adapters = pool
            self._apply_adapters()
            if virtual:
                self.emit(f"已忽略 {len(virtual)} 个虚拟接口，不进入可选链路池", "info")
            if offline:
                self.emit("未连接、不进入链路池：" + "、".join(a.name for a in offline), "info")
            self._detect_same_source()
            self._detect_same_subnet()
            self.emit(f"链路扫描完成：{len(pool)} 条在线可参与", "info")
        except Exception as exc:                       # noqa: BLE001
            self.emit(f"扫描网卡失败：{type(exc).__name__}: {exc}", "danger")
        finally:
            with self._lock:
                self._scanning = False
                self._scan_at = time.time()

    def _probe_egress_one(self, a: net.Adapter) -> None:
        ip, ms, err = net.probe_egress(a.ip, timeout=4.0, ifindex=a.ifindex)
        if ip:
            self._egress_cache[a.identity] = (time.time(), ip)
        else:
            self._egress_cache[a.identity] = (time.time(), "")

    def egress_of(self, adapter: net.Adapter) -> str:
        """出口缓存 5 分钟内有效（写入的是探测时刻，不再是"未来时间戳"）。"""
        hit = self._egress_cache.get(adapter.identity)
        if hit and time.time() - hit[0] < 300:
            return hit[1]
        return ""

    def _apply_adapters(self, demo: bool = False) -> None:
        adapters = self._demo_adapters() if demo else self._adapters
        with self._lock:
            alive = []
            used_ids = {ln.id for ln in self._links}
            for idx, a in enumerate(adapters, start=1):
                ident = a.identity
                pref = self.cfg.link_pref(ident) if not demo else demo_pref(idx)
                ln = self._link_map.get(ident)
                if ln is None:
                    # OPT-20：同名同 ifindex 但 IP 变了 → identity 变了，而 active 是启动快照。
                    # 不同步的话这条链路会被 _aggregate_links() 永久过滤（用户实测：
                    # 手机链路 role=aggregate/share=29%，代理上游连接里该 IP 0 条）。
                    stale = next((x for x in self._links
                                  if x.name == a.name and x.ifindex == a.ifindex
                                  and x.identity != ident), None)
                    if (stale is not None and self.aggregator is not None
                            and self.aggregator.active is not None
                            and stale.identity in self.aggregator.active):
                        self.aggregator.active.discard(stale.identity)
                        self.aggregator.active.add(ident)
                        self._log(f"「{a.name}」IP 变更 {stale.local_ip} → {a.ip}，"
                                  "已同步到本次运行的分流集合")
                    # OPT-24：新身份在配置里没有记录，link_pref 会返回 role="unused"，
                    # 于是换 WiFi / 换 IP 后这条链路直接掉出聚合，要用户手动重勾。
                    # 同名 + 同 ifindex + 只是 IP 变了 → 继承旧身份的角色与占比。
                    if stale is not None and not demo and stale.role != "unused":
                        inherit = float(getattr(stale, "manual_share", stale.share) or stale.share or 50)
                        pref = self.cfg.set_link_pref(ident, role=stale.role, share=inherit,
                                                      manual_share=inherit,
                                                      metered=bool(getattr(stale, "metered", False)))
                        self._log(f"「{a.name}」新 IP 继承原角色 {stale.role}（{inherit:.0f}%），无需手动重设")
                    share = float(pref.get("share", 50) or 50)
                    # id 必须**全局唯一且不复用**：原来用 enumerate 序号，链路复用旧对象
                    # 保持旧 id、新链路又拿当前序号 → 两条链路 id 相同 → pick_link 的
                    # 加权轮询累加器（_rr 按 id 做键）被共享，三条链路退化成只走一条。
                    # 实测：先 [以太网,WLAN] → id [1,2]；手机插上后顺序变化 → id [1,2,2]。
                    new_id = next(_LINK_SEQ)
                    while new_id in used_ids:
                        new_id = next(_LINK_SEQ)
                    used_ids.add(new_id)
                    ln = LinkRuntime(
                        id=new_id, identity=ident, name=a.name, local_ip=a.ip,
                        role=str(pref["role"]), share=share,
                        manual_share=float(pref.get("manual_share", share) or share),
                        paused_share=share,
                        speed_mbps=a.speed_mbps, metered=bool(pref.get("metered")),
                        egress=self.egress_of(a), ifindex=a.ifindex)
                    self._link_map[ident] = ln
                    self._hist_links.setdefault(ident, deque([0.0] * 0, maxlen=180))
                else:
                    ln.name, ln.local_ip = a.name, a.ip
                    ln.speed_mbps = a.speed_mbps
                    ln.ifindex = a.ifindex
                    ln.egress = self.egress_of(a)
                ln.state = "down" if (not a.up or not a.ip) else (
                    "breaker" if ln.state == "breaker" else "ok")
                # L-2 补齐：非聚合链路不参与分流，占比必须为 0。
                # 旧配置里 backup/unused 条目可能还存着 50，界面会显示"不用 50%"。
                if ln.role != "aggregate" and ln.share > 0:
                    ln.manual_share = ln.manual_share or ln.share
                    ln.share = 0.0
                alive.append(ln)
            # 保持列表对象不变（Aggregator 持有引用）
            self._links[:] = alive
            for ident in list(self._link_map):
                if ident not in {ln.identity for ln in alive}:
                    self._link_map.pop(ident, None)
            if self.aggregator:
                self.aggregator.links = self._links
            self._net_dirty = False
            # 角色补齐：同源互斥（LS-3）
            for ln in self._links:
                if ln.role == "aggregate" and ln.state == "down":
                    self.emit(f"「{ln.name}」已离线，将不参与分流", "warn")

    def _detect_same_subnet(self) -> None:
        """同网段多出口告警（v1.4.8 用户实测：两条宽带都在 192.168.0.x/24）。

        同网段时 Windows 路由表里该网段只对应一条接口：仅 bind 源 IP 无法决定
        从哪张网卡发出，包可能从另一张出去对端直接丢弃 —— 表现就是"一条链路永远
        连不上、所有连接全挤在另一条"（用户截图：以太网异常、44 条连接全在 WLAN）。
        出站已改用 IP_UNICAST_IF 固定接口，这里负责把场景说清楚。
        """
        groups: Dict[str, List[net.Adapter]] = {}
        for a in self._adapters:
            if not (a.up and a.ip):
                continue
            groups.setdefault(a.subnet, []).append(a)
        self._same_subnet = []
        for subnet, group in groups.items():
            if len(group) < 2:
                continue
            self._same_subnet.append({
                "network": subnet,
                "names": [a.name for a in group],
                "gateways": sorted({a.gateway for a in group if a.gateway}),
            })
        if not self._same_subnet:
            self._same_subnet_note = ""
            return
        g = self._same_subnet[0]
        names = "、".join(g["names"])
        if len(g["gateways"]) == 1:
            # 事件流只放短句（toast 太宽会被截断），详细处理建议在聚合页常驻提示条里
            text = (f"同网段同网关：{names} → {g['network']} / {g['gateways'][0]}，"
                    "聚合可能时好时坏，详见聚合页提示")
        else:
            text = (f"同网段多出口：{names} → {g['network']}（网关 "
                    f"{'/'.join(g['gateways'])}），已固定出接口")
        if text != self._same_subnet_note:
            self._same_subnet_note = text
            self.emit(text, "warn")

    def _detect_same_source(self) -> None:
        """同源（共用公网出口）处理。

        默认（L10）：同源链路不允许同时参与，后选者自动降为备份并说明原因。
        用户显式开启「允许同源聚合」后（SA-1）：允许同时参与，但必须标注
        「共享出口」，且体检/理论增益不得把共享出口计为独立出口。
        """
        groups: Dict[str, List[LinkRuntime]] = {}
        for ln in self._links:
            if ln.egress and ln.state != "down":
                groups.setdefault(ln.egress, []).append(ln)
        allow = self.allow_shared
        changed = False
        self._shared_groups = {}
        for egress, group in groups.items():
            for ln in group:
                ln.shared_egress = False
                ln.same_peer = ""
            if len(group) < 2:
                continue
            self._shared_groups[egress] = [ln.name for ln in group]
            primary = next((g for g in group if g.role == "aggregate"), group[0])
            for ln in group:
                if ln is not primary:
                    ln.same_peer = primary.name
                if not allow:
                    if ln is not primary and ln.role == "aggregate":
                        ln.role = "backup"
                        if not self._demo:
                            self.cfg.set_link_pref(ln.identity, role="backup")
                        changed = True
                        self.emit(f"「{ln.name}」与「{primary.name}」同源，已自动降为备份"
                                  "（可在聚合页开启「允许同源聚合」）", "warn")
                else:
                    ln.shared_egress = True
        if allow and self._shared_groups:
            names = "；".join(f"{egress}（{'/'.join(v)}）"
                             for egress, v in self._shared_groups.items())
            self.emit(f"同源聚合已开启，共享出口：{names}。"
                      "只有当每条链路自身瓶颈低于共享上行时才有叠加收益", "warn")
        if changed and not self._demo:
            self.cfg.save()
            self._normalize_shares()

    # ------------------------------------------------------- 占比（百分比）
    def _aggregate_links_locked(self) -> List[LinkRuntime]:
        return [ln for ln in self._links if ln.role == "aggregate" and ln.state != "down"]

    def _normalize_shares(self, equal: bool = False) -> None:
        """把聚合链路的占比规整到合计 100%；equal=True 时均分。"""
        with self._lock:
            links = self._aggregate_links_locked()
            if not links:
                return
            if equal:
                base = int(100 // len(links))
                rem = 100 - base * len(links)
                for i, ln in enumerate(links):
                    ln.share = float(base + (1 if i < rem else 0))
                    ln.manual_share = ln.share
                    ln.paused_share = ln.share
            else:
                total = sum(max(1.0, ln.share) for ln in links)
                acc = 0
                for i, ln in enumerate(links):
                    if i == len(links) - 1:
                        ln.share = float(max(1, 100 - acc))
                    else:
                        val = int(round(max(1.0, ln.share) / total * 100))
                        ln.share = float(max(1, min(99, val)))
                        acc += int(ln.share)
            if not self._demo:
                for ln in links:
                    self.cfg.set_link_pref(ln.identity, share=int(ln.share),
                                           manual_share=int(ln.manual_share))

    def equalize_shares(self) -> None:
        """均分：每个参与聚合的在线网卡拿相同百分比。"""
        self._normalize_shares(equal=True)
        if not self._demo:
            self.cfg.save()
        n = len(self._aggregate_links_locked())
        if n:
            self.emit(f"占比已均分：{n} 条链路，各 {int(100 / n) if 100 % n == 0 else round(100 / n, 1)}%", "info")
        if self.auto_enabled and self.state in (STATE_RUNNING, STATE_DEGRADED):
            self.auto.reset()

    def set_share(self, identity: str, percent: float) -> Tuple[bool, str]:
        """手动设定某条链路的占比，其余链路按比例吃掉剩余部分，合计恒为 100。"""
        ln = self._link_map.get(identity)
        if not ln:
            return False, "链路不存在"
        if ln.role != "aggregate":
            return False, "只有参与聚合的链路才能设置占比"
        with self._lock:
            links = self._aggregate_links_locked()
            if len(links) <= 1:
                ln.share = ln.manual_share = 100.0
                return True, "只有一条链路，占比 100%"
            # 单条最高 95%，保证其余链路至少各 1%，合计仍为 100%
            pct = max(1.0, min(95.0, float(percent)))
            others = [x for x in links if x is not ln]
            rest = 100.0 - pct
            total_others = sum(max(1.0, x.share) for x in others)
            acc = 0.0
            for i, x in enumerate(others):
                if i == len(others) - 1:
                    x.share = round(max(1.0, rest - acc), 1)
                else:
                    val = round(max(1.0, x.share) / total_others * rest, 1)
                    x.share = val
                    acc += val
            ln.share = ln.manual_share = round(pct, 1)
        if not self._demo:
            for x in links:
                self.cfg.set_link_pref(x.identity, share=int(round(x.share)),
                                       manual_share=int(round(x.manual_share)))
            self.cfg.save()
        if self.auto_enabled and self.state in (STATE_RUNNING, STATE_DEGRADED):
            self.emit(f"已手动设定「{ln.name}」占比 {ln.share:.0f}%；自动权重开启时会按负载调整", "info")
        return True, ""

    @property
    def allow_shared(self) -> bool:
        return bool(self.cfg.get("allow_shared_egress", False))

    def shared_groups(self) -> Dict[str, List[str]]:
        return dict(getattr(self, "_shared_groups", {}) or {})

    def set_allow_shared_egress(self, enabled: bool) -> Tuple[bool, str]:
        """开启/关闭同源聚合（SA-1）。关闭时把同源的后选链路退回备份。"""
        enabled = bool(enabled)
        self.cfg.set("allow_shared_egress", enabled)
        self.cfg.save()
        if enabled:
            self.emit("已允许同源聚合：共享出口的链路可同时参与；"
                      "程序不会把共享出口算作独立出口", "warn")
            for ln in self._links:
                if ln.same_peer:
                    ln.shared_egress = True
            self._normalize_shares(equal=True)
            if not self._demo:
                self.cfg.save()
            return True, ""
        demoted = []
        with self._lock:
            seen: Dict[str, LinkRuntime] = {}
            for ln in self._links:
                if ln.state == "down" or ln.role != "aggregate":
                    continue
                key = ln.egress or ln.identity
                if key in seen:
                    ln.role = "backup"
                    demoted.append(ln.name)
                    if not self._demo:
                        self.cfg.set_link_pref(ln.identity, role="backup")
                else:
                    seen[key] = ln
            for ln in self._links:
                ln.shared_egress = False
        self._normalize_shares(equal=True)
        if not self._demo:
            self.cfg.save()
        self.emit("已关闭同源聚合" + (f"，{'、'.join(demoted)} 退回备份" if demoted else ""),
                  "warn" if demoted else "info")
        return True, ""

    def _demo_adapters(self) -> List[net.Adapter]:
        data = [
            ("以太网", "演示·Realtek 2.5GbE", "192.168.2.12", 23, 10, 1000, "203.0.113.11", True),
            ("WLAN", "演示·Wi-Fi 6E", "192.168.0.12", 24, 6, 867, "203.0.113.12", True),
            ("以太网 2", "演示·USB 网卡", "192.168.2.13", 23, 12, 1000, "203.0.113.11", True),
            ("手机热点", "演示·USB 共享网络", "172.20.10.2", 28, 18, 150, "18.32.33.91", True),
        ]
        out = []
        for name, desc, ip, prefix, ifindex, speed, egress, up in data:
            a = net.Adapter(name=name, desc=desc, ip=ip, prefix=prefix, ifindex=ifindex,
                            speed_mbps=speed, up=up, iftype=6, mac="", ipv6s=[])
            self._egress_cache[a.identity] = (time.time() + 3600, egress)
            out.append(a)
        return out

    # ---------------------------------------------------------------- 选择
    def links(self) -> List[Dict]:
        with self._lock:
            out = []
            for ln in self._links:
                d = ln.snapshot()
                d["role_name"] = ROLE_NAMES.get(ln.role, ln.role)
                d["capacity_mbps"] = ln.speed_mbps
                out.append(d)
            return out

    def selected(self) -> List[LinkRuntime]:
        return [ln for ln in self._links if ln.role == "aggregate"]

    def set_role(self, identity: str, role: str) -> Tuple[bool, str]:
        if role not in ROLE_NAMES:
            return False, "未知角色"
        ln = self._link_map.get(identity)
        if not ln:
            return False, "链路不存在"
        if role == "aggregate":
            if ln.state == "down":
                return False, f"「{ln.name}」当前离线，无法参与聚合"
            if ln.same_peer and not self.allow_shared:
                return False, (f"「{ln.name}」与「{ln.same_peer}」共用出口，"
                               "如需同时参与请在聚合页开启「允许同源聚合」")
            if ln.metered:
                return False, f"「{ln.name}」按流量计费，需先确认计费风险"
        with self._lock:
            ln.role = role
            if role == "aggregate":
                # 从备份/应急改回聚合：恢复上次手动占比（没有就等 _normalize 均分）
                if ln.share <= 0 and ln.manual_share > 0:
                    ln.share = ln.manual_share
            else:
                # 非聚合链路不参与分流，占比必须归零，否则界面会显示"备份 50% + 聚合 100%"
                if ln.share > 0:
                    ln.manual_share = ln.manual_share or ln.share
                    ln.paused_share = 0.0
                ln.share = 0.0
                ln.shared_egress = False
        if not self._demo:
            self.cfg.set_link_pref(identity, role=role)
        self._normalize_shares(equal=True)
        if not self._demo:
            self.cfg.save()
        self._net_dirty = True
        self.emit(f"「{ln.name}」角色改为 {ROLE_NAMES[role]}，已保存，重启聚合后生效", "info")
        return True, ""

    def set_metered(self, identity: str, metered: bool) -> None:
        ln = self._link_map.get(identity)
        if not ln:
            return
        ln.metered = metered
        if not self._demo:
            self.cfg.set_link_pref(identity, metered=metered)
            self.cfg.save()

    def set_weight(self, identity: str, weight: int) -> None:
        """兼容入口：旧文档里的 1~5 档映射到百分比（1→20% … 5→100% 归一）。"""
        self.set_share(identity, float(max(1, min(5, int(weight))) / 5 * 100))

    def set_share_percent(self, identity: str, percent: float) -> Tuple[bool, str]:
        return self.set_share(identity, percent)

    def select_all(self) -> Tuple[int, List[str]]:
        n, msgs = 0, []
        primary_by_egress: Dict[str, str] = {}
        for ln in self._links:
            if ln.state == "down":
                continue
            if ln.metered:
                msgs.append(f"「{ln.name}」按流量计费，已跳过")
                continue
            key = ln.egress or ln.identity
            if key in primary_by_egress and not self.allow_shared:
                msgs.append(f"「{ln.name}」与「{primary_by_egress[key]}」同源，已跳过")
                continue
            primary_by_egress[key] = ln.name
            ok, err = self.set_role(ln.identity, "aggregate")
            if ok:
                n += 1
            elif err:
                msgs.append(err)
        return n, msgs

    def clear_selection(self) -> None:
        for ln in list(self._links):
            if ln.role == "aggregate":
                self.set_role(ln.identity, "unused")

    def set_auto_weight(self, enabled: bool) -> None:
        with self._lock:
            self.auto_enabled = enabled
        self.cfg.set("auto_weight", enabled)
        self.cfg.save()
        if not enabled:
            # AW-7：关闭后恢复用户手动占比
            with self._lock:
                for ln in self._links:
                    if ln.role == "aggregate":
                        ln.share = ln.manual_share
            self._normalize_shares()
            self.auto.reset()
            self.emit("自动权重已关闭，占比恢复为手动设定值", "info")
        else:
            self.auto.reset()
            self.emit("自动权重已开启：按吞吐余量 55% + 延迟 25% + 失败率 20% 动态调整", "info")

    def set_mode(self, mode: str) -> Tuple[bool, str]:
        if mode not in MODE_NAMES:
            return False, "未知方案"
        if self.state in (STATE_RUNNING, STATE_DEGRADED):
            return False, "切换方案需先停止聚合（禁止热切换）"
        if mode == "tun":
            reasons = self.tun_blockers()
            if reasons:
                return False, "网卡模式当前不可用：" + "；".join(reasons)
        with self._lock:
            self.mode = mode
        self.cfg.set("mode", mode)
        self.cfg.save()
        self.emit(f"方案已切换为 {MODE_NAMES[mode]}", "info")
        return True, ""

    def tun_blockers(self) -> List[str]:
        """网卡模式能力探测（真实检测，不写死）+ 与其它聚合软件的冲突检测。"""
        reasons = list(component_state(self.cfg).get("reasons", []))
        now = time.time()
        if now - self._other_agg_at > 5:
            self._other_agg_at = now
            exclude = ["sing-box.exe"] if self.tun.running else []
            self._other_agg = net.detect_other_aggregators(exclude)
        if self._other_agg:
            reasons.append("检测到其它聚合/代理软件正在运行："
                           + "、".join(self._other_agg)
                           + "（同时接管路由会互相打架，请先退出它）")
        if (not self.tun.running
                and any("multilink" in a.name.lower() for a in net.list_adapters())):
            reasons.append("已存在 MultiLink 虚拟网卡但本程序未运行网卡模式"
                           "（上次残留或其它软件占用），请点设置页「清理残留」")
        return reasons

    def tun_state(self) -> Dict:
        st = dict(self._tun_state)
        st["running"] = self.tun.running
        st["adapter"] = "MultiLink" if self.tun.running else ""
        return st

    def refresh_tun_state(self) -> Dict:
        """按需重新探测（网卡枚举约几毫秒，只允许在切页/下载后调用）。"""
        self._tun_state = component_state(self.cfg)
        return self.tun_state()

    def download_tun_component(self, progress=None) -> Tuple[bool, str]:
        ok, msg = download_component(progress)
        self.refresh_tun_state()
        self.emit(("网卡模式组件就绪：" if ok else "组件下载失败：") + msg,
                  "info" if ok else "danger")
        return ok, msg

    # ---------------------------------------------------------------- 启停
    def start(self, allow_single: Optional[bool] = None) -> Tuple[bool, str]:
        if self.state in (STATE_RUNNING, STATE_DEGRADED, STATE_STARTING):
            return False, "聚合已在运行"
        allow_single = self.cfg.get("allow_single", False) if allow_single is None else allow_single
        with self._lock:
            self.state = STATE_STARTING
            self.state_since = time.time()
            self._start_errors = []
        aggs = [ln for ln in self._links if ln.role == "aggregate" and ln.state != "down"
                and ln.local_ip]
        if not aggs:
            self._fail("未选择任何可用链路：请在聚合页勾选至少 2 条网卡")
            return False, self._last_error
        if len(aggs) < 2 and not allow_single:
            self._fail("仅选择 1 条链路：将退化为单链路，无聚合收益")
            return False, self._last_error
        if self.mode == "tun":
            reasons = self.tun_blockers()
            if reasons:
                self._fail("网卡模式不可用：" + "；".join(reasons))
                return False, self._last_error
        if self._demo:
            self._begin_demo()
            return True, ""
        self._normalize_shares()
        if getattr(self, "_host_rejected", ""):
            self.emit(f"配置的监听地址 {self._host_rejected} 不被允许（代理无鉴权），"
                      "已回落到 127.0.0.1", "warn")
        if net.port_in_use(self.host, self.port):
            owner = net.who_uses_port(self.port)
            hint = f"（占用者：{owner}）" if owner else ""
            self._fail(f"端口 {self.host}:{self.port} 已被占用{hint}，请换一个端口")
            return False, self._last_error
        if self.mode == "system":
            conflict = self.sysproxy.conflict()
            if conflict:
                self._fail(conflict)
                return False, self._last_error

        # 1) 独立进程自检（L3 / E-5）
        self.emit("正在连通性自检（独立进程访问 3 个异构目标）…", "info")
        result = run_selfcheck([{"name": ln.name, "ip": ln.local_ip,
                                 "ifindex": ln.ifindex} for ln in aggs])
        with self._lock:
            self._selfcheck = result
        bad: List[str] = []
        for item in result.get("checks", []):
            ln = next((x for x in aggs if x.name == item.get("link")), None)
            if ln is None:
                continue
            if item.get("ok"):
                ln.latency_ms = float(item.get("ms") or 0)
                if item.get("egress"):
                    self._egress_cache[ln.identity] = (time.time(), item["egress"])
                    ln.egress = item["egress"]
            else:
                detail = item.get("error") or "未知原因"
                bad.append(f"{ln.name}（{ln.local_ip}）：{detail}")
                # 自检失败只提示、不熔断（L-3）：自检目标是固定的 3 个外网站点，
                # 公司网/运营商拦截会让健康链路被直接判死，用户看到"启动后只剩一条"。
                # 真正的链路故障交给运行期连续失败判定（BUG-27 的判据）。
                self.emit(f"自检未通过（不影响参与）：{ln.name} — {detail}", "warn")
        if not result.get("checks"):
            self._fail(f"自检未能执行：{result.get('error', '未知错误')}")
            return False, self._last_error
        if len(bad) >= len(aggs):
            self._fail("自检全部失败，已停止并回滚：\n" + "\n".join(bad))
            return False, self._last_error

        # 2) 起转发面 + 数据面：任何异常都必须回滚，不允许卡在 starting（BUG-25）
        try:
            self._start_dataplane(aggs, bad)
        except _StartAborted:
            self._rollback_start(self._last_error or "启动已中止")
            return False, self._last_error
        except Exception as exc:                        # noqa: BLE001
            try:
                with open(log_dir() / "crash.log", "a", encoding="utf-8") as fh:
                    fh.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} start ===\n"
                             f"{traceback.format_exc()}")
            except OSError:
                pass
            self._rollback_start(f"启动过程异常：{type(exc).__name__}: {exc}")
            return False, self._last_error

        self.emit(f"聚合已启动：{MODE_NAMES[self.mode]}，端口 {self.host}:{self.port}"
                  f"，{len(aggs) - len(bad)} 条链路参与", "info")
        if bad:
            self.emit("部分链路自检未通过，已按主备降级运行：" + "；".join(bad), "warn")
        return True, ""

    # ------------------------------------------------------------ 起转发面
    def _start_dataplane(self, aggs: List[LinkRuntime], bad: List[str]) -> None:
        """起代理 → 系统代理/Microsoft 代理 → TUN → 状态与采样线程。

        失败一律 `self._fail(...)` 后抛 `_StartAborted`，由 start() 统一回滚。
        """
        rules = RuleSet(self.cfg.get("rules.direct_processes") or [],
                        self.cfg.get("rules.forced_egress") or [])
        self.rules = rules
        ag = Aggregator(self.host, self.port, self._links, rules, log=self._log,
                        process_lookup=self.lookup_process if self.mode == "tun" else None)
        ok, err = ag.start()
        if not ok:
            self._fail(f"启动失败：{err}")
            raise _StartAborted(err)
        self.aggregator = ag
        ag.set_active([ln.identity for ln in aggs])
        # 排障用：把本次实际参与分流的链路身份落盘（含 ifindex / local_ip / share）
        self._log("参与链路明细：" + " | ".join(
            f"{ln.name} ip={ln.local_ip} if={ln.ifindex} share={ln.share:.0f}% "
            f"state={ln.state} role={ln.role}" for ln in aggs))

        # 系统代理（MS-6 先快照）
        if self.mode == "system":
            try:
                self.sysproxy.snapshot()
                self.sysproxy.apply(self.port,
                                    str(self.cfg.get("settings.proxy_override", "") or ""))
            except Exception as exc:                   # noqa: BLE001
                self._fail(f"写入系统代理失败：{type(exc).__name__}: {exc}")
                raise _StartAborted(str(exc)) from exc

        # TUN：本地代理必须先就绪，sing-box 的 socks 出站指向它
        if self.mode == "tun":
            self.tun.port = self.port
            tun_ok, tun_err = self.tun.start()
            if not tun_ok:
                self._fail(f"网卡模式启动失败：{tun_err}")
                raise _StartAborted(tun_err)
            self._tun_started_at = time.time()
            self.emit("网卡模式只接管**新建立**的连接：已经在运行的 Steam、浏览器、"
                      "下载工具需要重启后才会全部走聚合；UDP（游戏联机/语音/QUIC）走直连不叠加。",
                      "warn")

        with self._lock:
            self.state = STATE_DEGRADED if bad else STATE_RUNNING
            self.state_since = time.time()
            self._session_start = time.time()
            self._degrade_reason = ("；".join(bad) if bad else "")
            self._peak_total = 0.0
            self._peak_single.clear()
            self._hist_total.clear()
            for h in self._hist_links.values():
                h.clear()
        self._stop_flag.clear()
        self._sampler = threading.Thread(target=self._sample_loop, daemon=True, name="sampler")
        self._sampler.start()
        threading.Thread(target=self._proc_loop, daemon=True, name="proc-map").start()

    def lookup_process(self, host: str, port: int) -> str:
        """TUN 模式：按目标还原真实进程名（数据来自 sing-box Clash API）。

        先按域名匹配（Clash 嗅探到 SNI/Host 时会带 host），
        再按解析后的 IP 匹配；解析结果缓存 120 秒，避免每次连接都查 DNS。
        """
        if not host or not port:
            return ""
        hit = self._tun_proc_map.get((host, port))
        if hit:
            return hit
        now = time.time()
        cached = self._dns_cache.get(host)
        ips: List[str] = []
        if cached and now - cached[0] < 120:
            ips = [cached[1]] if cached[1] else []
        else:
            try:
                ips = net.resolve_v4_all(host) if hasattr(net, "resolve_v4_all") else []
            except Exception:                          # noqa: BLE001
                ips = []
            if ips:
                self._dns_cache[host] = (now, ips[0])
        for ip in ips:
            hit = self._tun_proc_map.get((ip, port))
            if hit:
                return hit
        # 仍未命中：可能是刚建立、还没被 2 秒轮询覆盖的短连接。
        # 同步拉一次 Clash API（限流 0.4 秒，避免每连接一次 HTTP）。
        now2 = time.time()
        if now2 - self._proc_sync_at > 0.4:
            self._proc_sync_at = now2
            self._refresh_tun_processes()
            hit = self._tun_proc_map.get((host, port))
            if hit:
                return hit
            for ip in ips:
                hit = self._tun_proc_map.get((ip, port))
                if hit:
                    return hit
        return ""

    def _refresh_tun_processes(self) -> None:
        if self.mode != "tun" or not self.tun.running:
            return
        try:
            m = self.tun.process_map()
        except Exception:                              # noqa: BLE001
            return
        if m:
            self._tun_proc_map = m

    def _proc_loop(self) -> None:
        """TUN 模式下后台刷新「目标→进程」映射（每 1.5 秒）。

        BUG-41：Clash API 的 /connections 在连接多时要 1~1.5 秒才返回，
        以前它跟速率采样挤在同一个 1 秒循环里，把节拍拖长 → 速率虚高。
        拆出来以后采样循环只做计数，节拍稳定在 1 秒。
        """
        while not self._stop_flag.is_set():
            if self.mode == "tun" and self.tun.running:
                self._refresh_tun_processes()
            self._stop_flag.wait(1.5)

    def _rollback_start(self, msg: str) -> None:
        """启动失败后的统一回滚：停 TUN → 停代理 → 还原系统代理 → 状态置 error。"""
        if self.tun.running:
            try:
                self.tun.stop()
            except Exception:                          # noqa: BLE001
                pass
        ag = self.aggregator
        self.aggregator = None
        if ag:
            try:
                ag.stop()
            except Exception:                          # noqa: BLE001
                pass
        if self.mode == "system" and self.sysproxy.applied:
            try:
                self.sysproxy.restore()
            except Exception:                          # noqa: BLE001
                pass
        self._stop_flag.set()
        self._fail(msg)

    def abort_start(self) -> None:
        """界面侧兜底：请求结束后若仍卡在 starting/stopping，强制复位并清理残留。

        只在异常路径调用；正常启动完成时 state 已是 running，本方法不动。
        """
        if self.state not in (STATE_STARTING, STATE_STOPPING):
            return
        self._rollback_start(self._last_error or "启动流程异常中断，已自动复位（请查看日志）")
        self.emit("启动流程异常中断：已回滚转发面与数据面，可以重新启动", "warn")

    def _fail(self, msg: str) -> None:
        with self._lock:
            self._last_error = msg
            self._start_errors.append(msg)
            self.state = STATE_ERROR
            self.state_since = time.time()
        self.emit(msg, "danger")

    def stop(self) -> Tuple[bool, str]:
        if self.state in (STATE_STOPPED, STATE_STOPPING):
            return True, ""
        with self._lock:
            self.state = STATE_STOPPING
        self._stop_flag.set()
        wd = getattr(self, "_tun_watchdog", None)
        if wd:                                     # 兼容可能存在的旧 Timer（已停用）
            try:
                wd.cancel()
            except Exception:                      # noqa: BLE001
                pass
        self._tun_started_at = 0.0
        if self.tun.running:
            self.tun.stop()
        ag = self.aggregator
        self.aggregator = None
        if ag:
            ag.stop()
        if self.mode == "system" and self.sysproxy.applied:
            self.sysproxy.restore()
        with self._lock:
            self.state = STATE_STOPPED
            self.state_since = time.time()
            dur = int(time.time() - self._session_start) if self._session_start else 0
            peak = self._peak_total
            self._stats["total_in"] = 0.0
            self._stats["total_out"] = 0.0
            self._degrade_reason = ""
        stats = {
            "at": time.strftime("%Y-%m-%d %H:%M:%S"), "duration_s": dur,
            "peak_total": round(peak / 1e6, 2), "mode": MODE_NAMES.get(self.mode, self.mode),
            "links": [{"name": ln.name, "in": ln.bytes_in, "out": ln.bytes_out,
                       "conns": ln.conns_total} for ln in self._links],
        }
        self.cfg.set("stats.last_session", stats)
        self.cfg.save()
        self.emit(f"聚合已停止，本次会话 {dur}s，峰值合计 {peak / 1e6:.1f} MB/s", "info")
        return True, ""

    def retry_link(self, link_id: int) -> bool:
        ok = False
        if self.aggregator:
            ok = self.aggregator.retry_breaker(link_id)
        else:
            for ln in self._links:
                if ln.id == link_id:
                    ln.state, ln.fail_count, ln.breaker_until = "ok", 0, 0.0
                    ok = True
        if ok:
            self.emit("已清除熔断状态并立即重试该链路", "info")
            self._refresh_state()
        return ok

    def allow_single(self) -> Tuple[bool, str]:
        self.cfg.set("allow_single", True)
        self.cfg.save()
        return self.start(allow_single=True)

    # ---------------------------------------------------------------- 采样
    def _sample_loop(self) -> None:
        """采样线程外壳：内层异常绝不能让线程死掉。

        BUG-41（v1.8.5）：原来这里只有一个 while，抛一次异常线程就静默退出
        （windowed exe 的 stderr 被丢弃），三条链路速率和顶栏大数字会永久冻结在
        最后一帧 —— 用户实测下载已停 42 秒，界面仍显示 93.4 MB/s。
        """
        bad = 0
        while not self._stop_flag.is_set():
            try:
                self._sample_tick_loop()
                return                              # 正常退出（收到停止信号）
            except Exception as exc:                # noqa: BLE001
                bad += 1
                if bad in (1, 10, 100):
                    self.emit(f"采样线程异常（第 {bad} 次）：{type(exc).__name__}: {exc}；已自动继续",
                              "warn")
                self._stop_flag.wait(1.0)

    def _sample_tick_loop(self) -> None:
        last_breaker = 0.0
        last_tun_check = time.time()
        last_tick = time.perf_counter()
        while not self._stop_flag.is_set():
            t0 = time.perf_counter()
            # BUG-41：速率必须按**真实间隔**换算。同一轮里若夹着阻塞调用
            # （Clash API / 熔断探活）把节拍拖到 2~3 秒，旧代码仍按 1 秒算，
            # 这一帧的速率就虚高 2~3 倍，峰值也被记成假的。
            dt = t0 - last_tick
            last_tick = t0
            if dt < 0.05:                           # 时钟回拨/首拍保护
                dt = 0.05
            tick_started = time.time()
            if self._demo:
                self._demo_step()
            elif self.aggregator:
                self.aggregator.sample(dt)
            self._sample_nic(tick_started, dt)
            with self._lock:
                links = list(self._links)
                total = sum(ln.rate_in for ln in links if ln.role == "aggregate")
                total_out = sum(ln.rate_out for ln in links if ln.role == "aggregate")
                self._stats = self.aggregator.snapshot() if (self.aggregator and not self._demo) else self._stats
                self._stats["total_in"] = total
                self._stats["total_out"] = total_out
                self._hist_total.append(total / 1e6)
                for ln in links:
                    h = self._hist_links.setdefault(ln.identity, deque(maxlen=180))
                    h.append((ln.nic_rate_in if ln.nic_ready else ln.rate_in) / 1e6)
                if total > self._peak_total:
                    self._peak_total = total
                for ln in links:
                    if ln.role == "aggregate":
                        cur = self._peak_single.get(ln.identity, 0.0)
                        if ln.rate_in > cur:
                            self._peak_single[ln.identity] = ln.rate_in
            # E-6（v1.4.4 修正）：只在"确实有流量但没走代理"时提示。
            # 旧判据只看 conn_count>0 && 聚合=0，但 keep-alive/长连接会让 conn_count
            # 恒大于 0，用户只是没在用网络也会被反复提示"去体检"（误报）。
            # 新判据：网卡真有吞吐（>32 KB/s）而聚合为 0 → 流量绕过代理，才值得提示；
            # 且同类提示 5 分钟内只出现一次。
            if not self._demo and self.state in (STATE_RUNNING, STATE_DEGRADED):
                has_conn = int(self._stats.get("conn_count", 0)) > 0
                nic_now = sum(ln.nic_rate_in for ln in links
                              if ln.role == "aggregate" and ln.nic_ready)
                if total >= 1024 or not has_conn or nic_now < 32 * 1024:
                    self._zero_seconds = 0
                else:
                    self._zero_seconds += 1
                    if (self._zero_seconds >= 10
                            and time.time() - self._zero_hint_at > 300):
                        self._zero_hint_at = time.time()
                        self.emit(
                            f"网卡有 {nic_now / 1e6:.1f} MB/s 流量，但聚合为 0：这些流量没经过代理。"
                            "常见原因：QUIC/UDP（浏览器 HTTP/3、游戏）、启动聚合前已建立的连接、"
                            "或程序自己直连。浏览器可在设置里关闭 QUIC，或改用网卡模式。",
                            "danger")
            if self.auto_enabled and not self._demo:
                self._auto_tick(total)
            if not self._demo and self.aggregator and time.time() - last_breaker > 5:
                last_breaker = time.time()
                recovered = self.aggregator.probe_breakers()
                for name in recovered:
                    self.emit(f"「{name}」探活成功，已恢复分配（30 秒防抖）", "info")
                if recovered:
                    self._refresh_state()
            # TUN 存活检查：数据面悄悄退出（被安全软件杀掉/驱动异常）时必须显式降级，
            # 不能用 Timer + 未定义回调（BUG-25 的根因），也不能静默。
            # 「目标→进程」映射已移到独立线程 _proc_loop（BUG-41）：
            # Clash API /connections 在连接多时要 1~1.5 秒才返回，
            # 挤在采样循环里会把 1 秒节拍拖长，直接导致速率虚高。
            if (self.mode == "tun" and not self._demo
                    and time.time() - last_tun_check > 30):
                last_tun_check = time.time()
                if not self.tun.alive():
                    self.emit("网卡模式的数据面已退出（sing-box 不在运行或 MultiLink 网卡消失），"
                              "正在停止聚合并恢复网络…", "danger")
                    self.stop()
                    break
            elapsed = (time.perf_counter() - t0) * 1000
            self._stop_flag.wait(max(0.05, 1.0 - elapsed / 1000))
            if self._stop_flag.is_set():
                break

    def _sample_nic(self, now: float, dt: float = 1.0) -> None:
        """每秒读一次系统网卡计数器，换算成每条链路的网卡吞吐。

        与"本程序转发字节"区分：网卡计数包含系统全部流量（迅雷/系统更新等），
        用于界面上的"网卡实际占用"；聚合转发仍只统计经过 7890 的字节。
        dt 是本拍的真实间隔（秒），速度一律 = 增量 / dt。
        """
        dt = max(0.05, float(dt or 1.0))
        if self._demo:
            with self._lock:
                for ln in self._links:
                    base = ln.rate_in if ln.role == "aggregate" else 0.0
                    ln.nic_rate_in = base * 1.25
                    ln.nic_rate_out = ln.rate_out * 1.3
                    ln.nic_ready = True
            return
        with self._lock:
            targets = [(ln.ifindex, ln) for ln in self._links if ln.ifindex]
        if not targets:
            return
        counters = net.interface_counters([idx for idx, _ in targets])
        with self._lock:
            for idx, ln in targets:
                hit = counters.get(idx)
                if not hit:
                    # 读不到计数（网卡被拔/驱动 Unknown）：必须清零，
                    # 否则这条链路会永远停在最后一次的速率上（BUG-41）。
                    ln.nic_rate_in = 0.0
                    ln.nic_rate_out = 0.0
                    ln.nic_ready = False
                    continue
                cur_in, cur_out = hit
                if not ln.nic_ready:
                    ln._prev_nic_in, ln._prev_nic_out = cur_in, cur_out
                    ln.nic_ready = True
                    continue
                d_in = net.counter_delta(cur_in, ln._prev_nic_in)
                d_out = net.counter_delta(cur_out, ln._prev_nic_out)
                ln._prev_nic_in, ln._prev_nic_out = cur_in, cur_out
                ln.nic_in += d_in
                ln.nic_out += d_out
                ln.nic_rate_in = float(d_in) / dt
                ln.nic_rate_out = float(d_out) / dt

    def _auto_tick(self, total_rate: float) -> None:
        samples = []
        with self._lock:
            for ln in self._links:
                samples.append(LinkSample(
                    identity=ln.identity, name=ln.name, rate_bps=ln.rate_in,
                    capacity_bps=ln.capacity_bps(), latency_ms=ln.latency_ms,
                    fail_rate=(ln.fail_total / max(1, ln.conns_total)),
                    role=ln.role, breaker_open=(ln.state == "breaker"),
                    share=ln.share))
        changed = self.auto.tick(samples, total_rate)
        if not changed:
            return
        with self._lock:
            for ident, pct in changed.items():
                ln = self._link_map.get(ident)
                if ln and ln.role == "aggregate" and ln.state not in ("breaker", "down"):
                    ln.share = float(pct)
            self._normalize_shares()
        names = "，".join(f"{self._link_map[i].name}→{v:.0f}%" for i, v in changed.items()
                          if i in self._link_map)
        # OPT-25：必须同时打平滑值。参与调权的是 score_smoothed（α=0.3），
        # 只打瞬时 health 会让人误以为"健康分在剧烈抖动"（曾据此误判为算法缺陷）。
        detail = "/".join("%.3f(平滑%.3f)" % (self.auto.decisions[i].health,
                                             self.auto.decisions[i].score_smoothed)
                          for i in changed)
        self.emit("自动权重调整：%s（健康分 %s）" % (names, detail), "info")

    def _demo_step(self) -> None:
        import math
        import random
        self._demo_t += 1.0
        t = self._demo_t
        with self._lock:
            rates = {1: 46.2, 2: 41.2, 3: 0.0, 4: 0.0}
            for ln in self._links:
                base = rates.get(ln.id, 0.0)
                if ln.role != "aggregate":
                    ln.rate_in = 0.0
                    ln.rate_out = 0.0
                    ln.conns_active = 0
                    continue
                wave = 0.82 + 0.18 * math.sin(t / 7 + ln.id)
                ln.rate_in = base * 1e6 * wave * (0.97 + 0.06 * random.random())
                ln.rate_out = ln.rate_in * 0.037
                ln.bytes_in += int(ln.rate_in)
                ln.conns_active = 18 + ln.id * 6
                ln.conns_total += 0
                ln.latency_ms = 16 + ln.id * 5
            total = sum(ln.rate_in for ln in self._links if ln.role == "aggregate")
            self._stats = {
                "links": [ln.snapshot() for ln in self._links],
                "conns": self._demo_conns(),
                "total_in": total, "total_out": total * 0.037,
                "conn_count": 42, "total_conns": 706, "direct_conns": 3,
                "last_error": "", "uptime": int(t),
            }

    def _demo_conns(self) -> List[Dict]:
        rows = [
            ("steam.exe", "23.194.202.10:443", "以太网", 18.4, 1),
            ("steam.exe", "23.194.202.9:443", "WLAN", 17.9, 2),
            ("msedge.exe", "110.242.68.66:443", "以太网", 0.4, 1),
            ("aria2c.exe", "151.101.1.140:443", "WLAN", 6.1, 2),
            ("WeChat.exe", "101.226.20.15:443", "以太网", 0.1, 1),
        ]
        out = []
        for i, (proc, target, link, rate, lid) in enumerate(rows, start=1):
            out.append({"cid": i, "process": proc, "target": target, "link": link,
                        "link_id": lid, "state": "active", "protocol": "https",
                        "up_rate": rate * 0.03 * 1e6, "down_rate": rate * 1e6,
                        "up": int(rate * 0.03 * 1e6), "down": int(rate * 1e6),
                        "duration": 30 + i * 17, "started_at": "20:33:%02d" % (10 + i)})
        return out

    def _begin_demo(self) -> None:
        self._stop_flag.clear()
        with self._lock:
            self.state = STATE_RUNNING
            self.state_since = time.time()
            self._session_start = time.time()
            self._demo_t = 0.0
            self._degrade_reason = ""
        self._sampler = threading.Thread(target=self._sample_loop, daemon=True, name="demo")
        self._sampler.start()
        self.emit("演示模式已启动：界面数据为模拟值，转发面未启用", "warn")

    def _refresh_state(self) -> None:
        # 事件先攒着，出锁再发：emit 会写日志文件，之前是在锁内做的，
         # 日志盘慢（杀软扫描）时会把转发线程一起拖住（P-4）。
        events: List[str] = []
        with self._lock:
            if self.state not in (STATE_RUNNING, STATE_DEGRADED):
                return
            aggs = [ln for ln in self._links if ln.role == "aggregate"]
            healthy = [ln for ln in aggs if ln.state != "breaker" and ln.state != "down"]
            for ln in aggs:
                if ln.state in ("breaker", "down") and ln.share > 0:
                    ln.paused_share = ln.share
                    ln.share = 0.0
                elif ln.state == "ok" and ln.share <= 0 and ln.paused_share > 0:
                    ln.share = ln.paused_share
                    events.append(f"「{ln.name}」恢复参与，占比回到 {ln.paused_share:.0f}%")
            if healthy:
                self._normalize_shares()
            if len(healthy) < len(aggs) and len(healthy) >= 1:
                self.state = STATE_DEGRADED
                broken = [ln.name for ln in aggs if ln.state in ("breaker", "down")]
                self._degrade_reason = (f"{'、'.join(broken)} 不可用，"
                                        f"{healthy[0].name} 独自承担流量。")
            elif len(healthy) == 0:
                self.state = STATE_ERROR
                self._degrade_reason = "全部链路不可用，已停止分配新连接"
            else:
                self.state = STATE_RUNNING
                self._degrade_reason = ""
        for text in events:
            self.emit(text, "info")

    # ---------------------------------------------------------------- 快照
    def snapshot(self) -> Dict:
        with self._lock:
            links = [ln.snapshot() for ln in self._links]
            stats = self._stats if isinstance(self._stats, dict) else {}
            gain, gain_src = self._gain_locked()
            history = {ln.identity: list(self._hist_links.get(ln.identity, []))
                       for ln in self._links}
            return {
                "state": self.state,
                "state_text": self.state_text(),
                "mode": self.mode,
                "mode_name": MODE_NAMES.get(self.mode, self.mode),
                "port": self.port,
                "host": self.host,
                "uptime": int(time.time() - self.state_since) if self.state_since else 0,
                "links": links,
                "selected": len([l for l in links if l["role"] == "aggregate"]),
                "total": len(links),
                "total_in": stats.get("total_in", 0.0),
                "total_out": stats.get("total_out", 0.0),
                "nic_total_in": sum(l.nic_rate_in for l in self._links
                                    if l.role == "aggregate" and l.nic_ready),
                "nic_total_out": sum(l.nic_rate_out for l in self._links
                                     if l.role == "aggregate" and l.nic_ready),
                "conns": stats.get("conns", []),
                "conn_count": stats.get("conn_count", 0),
                "total_conns": stats.get("total_conns", 0),
                "udp_sessions": stats.get("udp_sessions", 0),
                "direct_conns": stats.get("direct_conns", 0),
                "gain": gain,
                "gain_src": gain_src,
                "history": history,
                "hist_total": list(self._hist_total),
                "auto_weight": self.auto_enabled,
                "allow_shared_egress": self.allow_shared,
                "shared_groups": self.shared_groups(),
                "same_subnet": list(self._same_subnet),
                "tun": self.tun_state(),
                "tun_started_at": self._tun_started_at,
                "auto_adjusts": self.auto.adjust_count,
                "auto_table": self.auto.table(),
                "error": self._last_error,
                "degrade_reason": self._degrade_reason,
                "demo": self._demo,
                "ignored": len(self._ignored_adapters),
                "selfcheck": self._selfcheck,
                "health": self._health,
                "health_running": self._health_running,
                "scanning": self._scanning,
                "unlimited": True,
                "sysproxy_applied": self.sysproxy.applied,
            }

    def _gain_locked(self) -> Tuple[Optional[float], str]:
        aggs = [ln for ln in self._links if ln.role == "aggregate"]
        peak_single = max(self._peak_single.values(), default=0.0)
        if len(aggs) >= 2 and peak_single > 500_000 and self._peak_total > 1_500_000:
            return self._peak_total / peak_single, "本次实测"
        stored = self.cfg.get("stats.gain")
        if stored:
            return float(stored), "上次体检"
        return None, "—"

    def state_text(self) -> str:
        st = self.state
        if st == STATE_RUNNING:
            return "运行中"
        if st == STATE_DEGRADED:
            return "降级运行"
        if st == STATE_STARTING:
            return "启动中"
        if st == STATE_STOPPING:
            return "停止中"
        if st == STATE_ERROR:
            return "异常"
        return "未运行"

    def mode_label(self) -> str:
        """运行中且健康链路 < 2 时不得使用「聚合」字样（L10 / A-7）。"""
        if self.state not in (STATE_RUNNING, STATE_DEGRADED):
            return "未启动"
        healthy = [ln for ln in self._links
                   if ln.role == "aggregate" and ln.state != "breaker"]
        gain, _ = self._gain_locked()
        if len(healthy) < 2:
            return "主备"
        if gain is not None and gain < 1.15:
            return "主备"
        return "聚合"

    # ---------------------------------------------------------------- 规则
    def update_rules(self, direct: List[str], forced: List[Dict]) -> Tuple[bool, str]:
        direct = [d.strip() for d in direct if d and d.strip()]
        seen = set()
        for d in direct:
            if d.lower() in seen:
                return False, f"重复条目：{d}"
            seen.add(d.lower())
        for item in forced:
            if not item.get("process") and not item.get("target"):
                return False, "强制单出口规则至少要填进程或目标之一"
        self.rules.update(direct, forced)
        self.cfg.set("rules.direct_processes", direct)
        self.cfg.set("rules.forced_egress", forced)
        self.cfg.save()
        self.emit(f"规则已热更新：直连 {len(direct)} 条，强制单出口 {len(forced)} 条（2 秒内生效）", "info")
        return True, ""

    # ---------------------------------------------------------------- 体检
    def run_health(self) -> None:
        if self._health_running:
            return
        if self._demo:
            self._demo_health()
            return
        self._health_running = True
        threading.Thread(target=self._health_work, daemon=True, name="health").start()

    def _demo_health(self) -> None:
        names = [ln.name for ln in self._links]
        rows = [
            {"name": "以太网", "ip": "192.168.2.12", "status": "正常",
             "topology": "192.168.2.0/23 · 网关 192.168.2.1", "egress": "203.0.113.11",
             "ipv6": "有", "quality": "16 ms", "nat": "端口映射可达", "loss": "0%",
             "rtt": "16 ms", "note": ""},
            {"name": "WLAN", "ip": "192.168.0.12", "status": "正常",
             "topology": "192.168.0.0/24 · 网关 192.168.0.1", "egress": "203.0.113.12",
             "ipv6": "无", "quality": "24 ms", "nat": "端口映射可达", "loss": "0%",
             "rtt": "24 ms", "note": ""},
            {"name": "以太网 2", "ip": "192.168.2.13", "status": "正常",
             "topology": "192.168.2.0/23 · 网关 192.168.2.1", "egress": "203.0.113.11",
             "ipv6": "有", "quality": "15 ms", "nat": "端口映射可达", "loss": "0%",
             "rtt": "15 ms", "note": "与「以太网」同源，不可同时参与聚合"},
            {"name": "手机热点", "ip": "172.20.10.2", "status": "正常",
             "topology": "172.20.10.0/28 · 网关 172.20.10.1", "egress": "18.32.33.91",
             "ipv6": "无", "quality": "52 ms", "nat": "对称/多层 NAT", "loss": "0%",
             "rtt": "52 ms", "note": "按流量计费，建议仅作备份"},
        ]
        rows = [r for r in rows if r["name"] in names] or rows
        result = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "elapsed_ms": 1180, "rows": rows,
                  "same_source": {"203.0.113.11": ["以太网", "以太网 2"]},
                  "independent": 3, "gain_bound": 2.55,
                  "targets": ["阿里公共DNS·TCP443", "DNSPod·TCP443", "百度门户·HTTP80"],
                  "demo": True}
        with self._lock:
            self._health = result
        self.emit("体检完成（演示数据）：3 条独立出口，理论增益上限 2.55x", "info")

    def _health_work(self) -> None:
        from .selfcheck import TARGETS
        rows = []
        t0 = time.time()
        adapters = list(self._adapters)
        for a in adapters:
            if not (a.up and a.ip):
                rows.append({"name": a.name, "ip": a.ip, "status": "离线",
                             "topology": a.subnet, "egress": "—", "ipv6": "—",
                             "quality": "—", "nat": "—", "loss": "—", "rtt": "—",
                             "note": a.ignored_reason or "媒体未连接",
                             "detail": a.ignored_reason or "媒体未连接",})
                continue
            egress, _, err = net.probe_egress(a.ip, timeout=4.0, ifindex=a.ifindex)
            if egress:
                self._egress_cache[a.identity] = (time.time(), egress)
            oks, rtts, fails = 0, [], []
            for host, port, label in TARGETS:
                ok, ms, e = net.tcp_probe(a.ip, host, port, timeout=2.5,
                                          ifindex=a.ifindex)
                oks += 1 if ok else 0
                if ok:
                    rtts.append(ms)
                else:
                    fails.append(f"{label} {_short_err(e)}")
            loss = int(round((1 - oks / len(TARGETS)) * 100))
            rtt = int(sum(rtts) / len(rtts)) if rtts else 0
            # 判据（v1.4.5）：单个目标被运营商限制是常态，不能因此判整条链路异常。
            #   ≥2 个目标通 → 正常；仅 1 个 → 部分失败（附原因）；0 个 → 不通
            if oks >= 2:
                status = "正常" if oks == len(TARGETS) else "正常（个别目标不通）"
            elif oks == 1:
                status = "部分失败"
            else:
                status = "不通"
            nat = net.stun_nat_hint(a.ip) if hasattr(net, "stun_nat_hint") else "未检测"
            rows.append({
                "name": a.name, "ip": a.ip,
                "status": "正常" if oks == len(TARGETS) else ("部分失败" if oks else "不通"),
                "topology": f"{a.subnet} · 网关 {a.gateway or '—'}",
                "egress": egress or (f"探测失败：{err}" if err else "—"),
                "ipv6": ("有" if a.has_ipv6 else "无"),
                "quality": f"{rtt} ms" if rtt else "—",
                "nat": nat, "loss": f"{loss}%", "rtt": f"{rtt} ms" if rtt else "—",
                "note": "", "detail": "；".join(fails),
            })
        # 同源分组与增益上限
        groups: Dict[str, List[str]] = {}
        for row in rows:
            if row["egress"] and row["egress"] not in ("—",) and "失败" not in str(row["egress"]):
                groups.setdefault(str(row["egress"]), []).append(row["name"])
        for row in rows:
            peers = [n for n in groups.get(str(row["egress"]), []) if n != row["name"]]
            if peers:
                extra = f"与「{'、'.join(peers)}」同源，不可同时参与聚合"
                row["note"] = (row["note"] + " " if row["note"] else "") + extra
                row["detail"] = (row["detail"] + "；" if row["detail"] else "") + extra
        same_source = {k: v for k, v in groups.items() if len(v) > 1}
        independent = len(groups) if groups else 0
        gain_bound = min(2.6, 0.85 * independent + 0.15) if independent >= 2 else 1.0
        result = {
            "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "elapsed_ms": int((time.time() - t0) * 1000),
            "rows": rows, "same_source": same_source,
            "independent": independent, "gain_bound": round(gain_bound, 2),
            "targets": [t[2] for t in TARGETS],
        }
        with self._lock:
            self._health = result
            self._health_running = False
            if independent >= 2:
                self.cfg.set("stats.gain", round(gain_bound, 2))
                self.cfg.set("stats.gain_at", result["at"])
                self.cfg.save()
        self.emit(f"体检完成：{independent} 条独立出口，理论增益上限 {gain_bound:.2f}x"
                  f"（{result['elapsed_ms']} ms）", "info")

    def health(self) -> Dict:
        with self._lock:
            return dict(self._health)

    def export_health(self, path: str, fmt: str = "json") -> str:
        import json
        data = self.health()
        if fmt == "json":
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
        else:
            lines = [f"多链路聚合 · 体检报告 {data.get('at', '')}",
                     f"独立出口 {data.get('independent', 0)} 条 · 理论增益上限 "
                     f"{data.get('gain_bound', 0)}x", ""]
            for row in data.get("rows", []):
                lines.append(f"[{row['status']}] {row['name']} ({row['ip']})")
                lines.append(f"    拓扑 {row['topology']}")
                lines.append(f"    出口 {row['egress']} · IPv6 {row['ipv6']}")
                lines.append(f"    质量 {row['quality']} · 丢包 {row['loss']} · NAT {row['nat']}")
                if row["note"]:
                    lines.append(f"    备注 {row['note']}")
                lines.append("")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("\n".join(lines))
        return path

    # ---------------------------------------------------------------- 退出
    def shutdown(self) -> None:
        try:
            if self.state in (STATE_RUNNING, STATE_DEGRADED):
                self.stop()
        finally:
            self._stop_flag.set()
            if self.mode == "system":
                self.sysproxy.restore()
            self.cfg.save(force=True)


def demo_pref(idx: int) -> Dict:
    prefs = {
        1: {"role": "aggregate", "share": 55, "manual_share": 55, "metered": False},
        2: {"role": "aggregate", "share": 45, "manual_share": 45, "metered": False},
        3: {"role": "backup", "share": 50, "manual_share": 50, "metered": False},
        4: {"role": "unused", "share": 50, "manual_share": 50, "metered": True},
    }
    return prefs.get(idx, {"role": "unused", "share": 50, "manual_share": 50, "metered": False})


def _find_wintun() -> str:
    for base in (os.path.dirname(os.path.abspath(__file__)), os.getcwd()):
        for name in ("wintun.dll", "Wintun.dll"):
            p = os.path.join(base, name)
            if os.path.exists(p):
                return p
    return ""

"""代理聚合转发面（纯标准库）。

一个监听端口同时接受 HTTP（CONNECT / 普通请求）与 SOCKS5（首字节 0x05）：
- 每条连接**建立时**按加权轮询选定一条链路，全程不换源 IP（L7）；
- 出站用 `bind((链路本机IP, 0))` 固定源地址；
- 每条链路独立的字节计数、连接数、失败计数；
- 连续 3 次失败熔断，60 秒后半开探测（E-1 / E-4）；
- 规则命中直连名单时走系统默认路由，不参与聚合（R-1）。
"""
from __future__ import annotations

import errno
import select
import socket
import struct
import threading
import time
import zlib
from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

from .net import if_alive, pid_by_local_port, pin_interface, process_name

BUFSIZE = 64 * 1024
HEADER_LIMIT = 64 * 1024
CONNECT_TIMEOUT = 3.0            # 首条链路（正常握手 <200ms，3 秒足够）
CONNECT_RETRY_TIMEOUT = 2.0      # 后续链路（前一条已失败，不值得再久等）
TARGET_DEAD_TTL = 25.0           # 目标被判不可达后，这段时间内直接快速失败
# 熔断判据（v1.4.4 修正）：只看"链路坏了"，不看"目标连不上"
#   - 门槛提到 5 次，且必须涉及 ≥2 个不同目标（真故障会波及多个目标）
#   - 同一目标被 ≥2 条链路判定失败 → 目标不可达，不计入任何链路
BREAKER_FAILS = 5
BREAKER_SECONDS = 60.0
FAIL_WINDOW = 30.0            # 失败事件的统计窗口（秒）
MAX_CONNS = 2000             # 并发连接硬上限；TUN 接管全系统流量，几百连接属常态
CONN_TRIM_AT = 1600          # 超过这个数就清理最老的记录（只从显示表移除，不影响转发）


@dataclass
class LinkRuntime:
    id: int
    identity: str
    name: str
    local_ip: str
    role: str = "unused"
    share: float = 50.0            # 占比（%），聚合链路之间合计 100
    manual_share: float = 50.0     # 用户手动占比，自动权重关闭时恢复
    paused_share: float = 50.0     # 熔断前的占比，恢复时归还
    shared_egress: bool = False    # 与其他链路共用公网出口（同源聚合）
    speed_mbps: int = 0
    metered: bool = False
    egress: str = ""
    same_peer: str = ""            # 与哪条链路同源
    ifindex: int = 0

    state: str = "ok"              # ok / breaker / down
    fail_count: int = 0
    breaker_until: float = 0.0
    latency_ms: float = 0.0

    bytes_in: int = 0              # 下行（服务端 → 客户端）
    bytes_out: int = 0             # 上行（客户端 → 服务端）
    conns_active: int = 0
    conns_total: int = 0
    fail_total: int = 0
    rate_in: float = 0.0
    rate_out: float = 0.0
    _prev_in: int = 0
    _prev_out: int = 0

    # 网卡系统计数器（与"本程序转发字节"分开，用于显示网卡真实占用）
    nic_in: int = 0
    nic_out: int = 0
    nic_rate_in: float = 0.0
    nic_rate_out: float = 0.0
    _prev_nic_in: int = 0
    _prev_nic_out: int = 0
    nic_ready: bool = False

    def capacity_bps(self) -> float:
        return self.speed_mbps * 1_000_000 / 8.0 if self.speed_mbps else 0.0

    def health_state(self) -> str:
        if self.state == "down":
            return "down"
        if self.state == "breaker":
            return "breaker"
        if self.role != "aggregate":
            return "idle"
        return "ok"

    def snapshot(self) -> Dict:
        return {
            "id": self.id, "identity": self.identity, "name": self.name,
            "ip": self.local_ip, "role": self.role,
            "share": round(self.share, 1), "manual_share": round(self.manual_share, 1),
            "shared": self.shared_egress, "speed_mbps": self.speed_mbps,
            "capacity_mbps": self.speed_mbps,
            "metered": self.metered, "egress": self.egress, "same_peer": self.same_peer,
            "state": self.health_state(), "fail_count": self.fail_count,
            "breaker_left": max(0, int(self.breaker_until - time.time())),
            "latency_ms": round(self.latency_ms, 1),
            "rate_in": round(self.rate_in, 1), "rate_out": round(self.rate_out, 1),
            "nic_rate_in": round(self.nic_rate_in, 1),
            "nic_rate_out": round(self.nic_rate_out, 1),
            "nic_ready": self.nic_ready,
            "bytes_in": self.bytes_in, "bytes_out": self.bytes_out,
            "conns": self.conns_active, "conns_total": self.conns_total,
            "fail_total": self.fail_total, "ifindex": self.ifindex,
        }


@dataclass
class ConnRecord:
    cid: int
    process: str
    client_port: int
    target: str
    link_name: str
    link_id: int
    started: float
    state: str = "active"           # active / closed / direct
    up: int = 0
    down: int = 0
    protocol: str = "http"
    _prev_up: int = 0
    _prev_down: int = 0
    rate_up: float = 0.0
    rate_down: float = 0.0

    def snapshot(self) -> Dict:
        return {
            "cid": self.cid, "process": self.process or "未知进程",
            "target": self.target, "link": self.link_name, "link_id": self.link_id,
            "state": self.state, "protocol": self.protocol,
            "up_rate": round(self.rate_up, 1), "down_rate": round(self.rate_down, 1),
            "up": self.up, "down": self.down,
            "duration": round(time.time() - self.started, 1),
            "started_at": time.strftime("%H:%M:%S", time.localtime(self.started)),
        }


class RuleSet:
    """直连 / 强制单出口规则（R-1 / R-2 / R-3）。"""

    def __init__(self, direct: Optional[List[str]] = None,
                 forced: Optional[List[Dict]] = None) -> None:
        self._lock = threading.RLock()
        self.direct = [p.strip().lower() for p in (direct or []) if p and p.strip()]
        self.forced = list(forced or [])

    def update(self, direct: List[str], forced: List[Dict]) -> None:
        with self._lock:
            self.direct = [p.strip().lower() for p in (direct or []) if p and p.strip()]
            self.forced = list(forced or [])

    def is_direct(self, process: str) -> bool:
        p = (process or "").lower()
        if not p:
            return False
        with self._lock:
            return any(rule == p or (rule.endswith("*") and p.startswith(rule[:-1]))
                       for rule in self.direct)

    def forced_link(self, process: str, target: str) -> str:
        p = (process or "").lower()
        t = (target or "")
        with self._lock:
            for item in self.forced:
                proc = str(item.get("process", "")).lower()
                tgt = str(item.get("target", ""))
                if proc and not (proc == p or (proc.endswith("*") and p.startswith(proc[:-1]))):
                    continue
                if tgt and tgt not in t:
                    continue
                if item.get("link"):
                    return str(item["link"])
        return ""


class Aggregator:
    """监听端口 + 加权轮询 + 字节统计 + 熔断。"""

    def __init__(self, host: str, port: int, links: List[LinkRuntime],
                 rules: Optional[RuleSet] = None,
                 log: Optional[Callable[[str], None]] = None,
                 process_lookup: Optional[Callable[[str, int], str]] = None) -> None:
        self.host = host
        # TUN 模式下连接都由 sing-box 发起，需要外部（Clash API）告知真实进程
        self.process_lookup = process_lookup
        self.port = port
        self.links = links
        self.rules = rules or RuleSet()
        self._log = log or (lambda msg: None)
        self._lock = threading.RLock()
        self._conns: Dict[int, ConnRecord] = {}
        self._conn_seq = 0
        self._listener: Optional[socket.socket] = None
        self._accept_thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._rr: Dict[int, float] = {}
        self.running = False
        self.active: Optional[set] = None      # 启动时的角色快照（身份集合）
        self.total_conns = 0
        # (时间戳, 链路 id, 目标 host:port)：用于区分"目标不可达"与"链路故障"
        self._fail_events: deque = deque(maxlen=2000)
        self.udp_sessions = 0          # 累计 UDP 中继会话（验证 UDP 是否真的经代理）
        self._target_dead: Dict[str, float] = {}
        self.direct_conns = 0
        self.dropped_conns = 0     # 因超并发上限被拒的连接
        self._sockets: set = set()  # 活跃 socket，stop() 时统一 shutdown
        self.last_error = ""
        self.started_at = 0.0

    # ------------------------------------------------------------ 生命周期
    def start(self) -> Tuple[bool, str]:
        try:
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            # Windows 上 SO_REUSEADDR 语义与 Linux 相反：两个都设 REUSEADDR 的
            # socket 可以同时 bind 成功（双监听）。这里用独占绑定，保证端口唯一。
            try:
                srv.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind((self.host, self.port))
            srv.listen(128)
            srv.settimeout(0.5)
        except OSError as exc:
            code = getattr(exc, "winerror", None) or exc.errno
            if code in (10048, errno.EADDRINUSE):
                self.last_error = (f"端口 {self.host}:{self.port} 已被占用，"
                                   "请换一个端口后重试")
            elif code in (10013, errno.EACCES):
                self.last_error = (f"端口 {self.host}:{self.port} 被系统或安全软件"
                                   "拒绝访问（需要权限或放行）")
            else:
                self.last_error = (f"端口 {self.host}:{self.port} 无法监听："
                                   f"{errno.errorcode.get(exc.errno, code)}")
            return False, self.last_error
        self._listener = srv
        self._stop.clear()
        self.running = True
        self.started_at = time.time()
        self._accept_thread = threading.Thread(target=self._accept_loop, name="accept",
                                               daemon=True)
        self._accept_thread.start()
        return True, ""

    def stop(self) -> None:
        self.running = False
        self._stop.set()
        if self._listener:
            try:
                self._listener.close()
            except OSError:
                pass
            self._listener = None
        if self._accept_thread and self._accept_thread.is_alive():
            self._accept_thread.join(timeout=1.0)
        # 主动断开活动连接，避免停止后仍有流量走聚合（5.4 ①）。
        # 只把状态置 closed 是不够的：连接可能正阻塞在 recv 上（settimeout(None)），
        # 要等对端发数据才会退出，用户会看到"已停止但连接数不降、流量还在走"。
        with self._lock:
            conns = list(self._conns.values())
            socks = list(self._sockets)
        for c in conns:
            c.state = "closed"
        for s in socks:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    # ------------------------------------------------------------ 选路
    def set_active(self, identities) -> None:
        """锁定本次运行参与的链路：运行中改角色不立即改变分流（重启后生效）。"""
        self.active = set(identities)

    def _aggregate_links(self) -> List[LinkRuntime]:
        now = time.time()
        out = []
        for ln in self.links:
            if ln.role != "aggregate":
                continue
            if self.active is not None and ln.identity not in self.active:
                continue
            if ln.state == "breaker" and ln.breaker_until > now:
                continue
            out.append(ln)
        return out

    def pick_link(self, process: str = "", target: str = "") -> Optional[LinkRuntime]:
        """平滑加权轮询（nginx 算法）。返回 None 表示应直连。"""
        if self.rules.is_direct(process):
            return None
        if process or target:
            forced = self.rules.forced_link(process, target)
            if forced:
                for ln in self._aggregate_links():
                    if ln.name == forced or ln.identity == forced:
                        return ln
        cands = self._aggregate_links()
        if not cands:
            return None
        with self._lock:
            total = 0.0
            best = None
            best_score = -1e18
            for ln in cands:
                w = max(0.5, float(ln.share or 0.0))
                cur = self._rr.get(ln.id, 0.0) + w
                self._rr[ln.id] = cur
                total += w
                if cur > best_score:
                    best_score, best = cur, ln
            if best is not None:
                self._rr[best.id] = best_score - total
            return best

    def record_failure(self, link: LinkRuntime, reason: str = "", target: str = "",
                       tried: int = 0) -> None:
        """记录一次上游连接失败。

        **目标不可达 ≠ 链路故障**（BUG-27，用户实测 Steam CDN 导致双链路轮流熔断）：
        1. 同一 target 在 `FAIL_WINDOW` 内被 **≥2 条链路**判定失败 → 判定目标不可达，
           本次不计入链路失败（链路其实健康）；
        2. 单条链路熔断需同时满足：失败次数 ≥ `BREAKER_FAILS` **且** 涉及 ≥2 个不同目标
           —— 真链路坏了会连累多个目标，只在某一个目标上失败说明是这个目标的问题。
        """
        now = time.time()
        with self._lock:
            link.fail_total += 1
            if reason.startswith("DNS 失败"):
                # 域名解析不出来 = 目标/本地 DNS 的问题，跟这条链路好坏无关。
                # 用户机器上 disabled.invalid（代理软件的空域名）会反复解析失败，
                # 旧逻辑把它算成链路故障，直接把健康链路熔断（v1.4.8 用户实测）。
                self._log(f"忽略一次解析失败（不计链路故障）：{reason}")
                return
            if target and self._target_dead.get(target, 0.0) > now:
                # 该目标已被判定"不可达"（失败记忆里还有效）：这次失败与链路好坏无关，
                # 既不计数也不记事件 —— 否则已知死目标的失败会把 fail_count 抬高（回归用例盯着）
                return
            if target:
                self._fail_events.append((now, link.id, target))
                while self._fail_events and now - self._fail_events[0][0] > FAIL_WINDOW:
                    self._fail_events.popleft()
                self._prune_target_dead(now)

                # P4：只统计"尚未被判不可达"的目标，避免两个都不可达的目标把链路凑成熔断条件
                live = [(ts, lid, tg) for ts, lid, tg in self._fail_events
                        if self._target_dead.get(tg, 0.0) <= now]
                link_ids = {lid for _ts, lid, tg in live if tg == target}

                # P2：判据不能写死 2 —— 3 网卡时"两条失败"并不等于"目标不可达"。
                # 只有当前可用链路**全部**失败过，才判定目标不可达。
                # P2：以"本次实际尝试过几条链路"为准；没传时退回当前可用数。
                # 不能用 max(2, 可用数)：链路降级到 1 条时会把 1 条也当"未全试"，
                # 结果永远判不了目标不可达，计数一路累积 → 误熔断（有回归用例盯着）。
                # 下限固定为 2：单链路时"一条失败"不构成"目标不可达"（否则永不熔断）。
                # 上限跟随本次实际尝试数（N 条链路时要求 N 条都失败）。
                usable = max(2, tried or len(self._aggregate_links()))
                if len(link_ids) >= usable:
                    # P3：抵消"最早失败"那条链路的计数（原来抵的是当前/后失败这条，
                    # 导致先失败者持续累积 → Steam 那种多 CDN IP 场景会误熔断健康链路）
                    earliest = min(((ts, lid) for ts, lid, tg in self._fail_events if tg == target),
                                   default=None)
                    if earliest:
                        victim = next((ln for ln in self.links if ln.id == earliest[1]), None)
                        if victim is not None and victim.fail_count > 0:
                            victim.fail_count -= 1
                    self._target_dead[target] = now + TARGET_DEAD_TTL     # A：记入失败记忆
                    self._log(f"目标 {target} 在 {len(link_ids)}/{usable} 条链路上均失败，"
                              f"判定为目标不可达，{int(TARGET_DEAD_TTL)}s 内直接快速失败")
                    return

            link.fail_count += 1
            if link.fail_count < BREAKER_FAILS or link.state == "breaker":
                return
            # P4：熔断统计同样排除已判不可达的目标
            targets = {tg for _ts, lid, tg in self._fail_events
                       if lid == link.id and tg and self._target_dead.get(tg, 0.0) <= now}
            if len(targets) < 2:
                # 0 个：该链路失败过的目标全被判为"目标不可达"（不是链路的问题），不能熔断
                # 1 个：只在单一目标上反复失败，等出现第二个目标再判断（BUG-27）
                return
            link.state = "breaker"
            link.breaker_until = now + BREAKER_SECONDS
            self._log(f"链路 {link.name} 连续 {link.fail_count} 次失败"
                      f"（涉及 {len(targets)} 个目标），已熔断 "
                      f"{int(BREAKER_SECONDS)}s（{reason}）")

    def _prune_target_dead(self, now: float) -> None:
        """清掉过期的失败记忆（顺便防止字典长期增长）。"""
        if len(self._target_dead) < 64:
            return
        for k, exp in list(self._target_dead.items()):
            if exp <= now:
                self._target_dead.pop(k, None)

    def record_success(self, link: LinkRuntime, latency_ms: float) -> None:
        with self._lock:
            link.fail_count = 0
            if link.state == "breaker":
                link.state = "ok"
                link.breaker_until = 0.0
            if latency_ms > 0:
                link.latency_ms = (latency_ms if link.latency_ms <= 0
                                   else 0.7 * link.latency_ms + 0.3 * latency_ms)

    def retry_breaker(self, link_id: int) -> bool:
        """手动立即重试：清熔断计时并允许再次参与。"""
        with self._lock:
            for ln in self.links:
                if ln.id == link_id:
                    ln.state = "ok"
                    ln.breaker_until = 0.0
                    ln.fail_count = 0
                    return True
        return False

    def probe_breakers(self) -> List[str]:
        """60 秒到期的熔断链路做半开探测；恢复则回到 ok（30 秒防抖由引擎标记）。"""
        recovered = []
        now = time.time()
        for ln in self.links:
            if ln.state != "breaker" or ln.breaker_until > now:
                continue
            from .net import tcp_probe
            ok, ms = False, 0
            for probe_host in ("223.5.5.5", "www.baidu.com", "1.12.12.12"):
                ok, ms, _ = tcp_probe(ln.local_ip, probe_host, 443, timeout=2.0,
                                      ifindex=getattr(ln, "ifindex", 0))
                if ok:
                    break
            with self._lock:
                if ok:
                    ln.state = "ok"
                    ln.fail_count = 0
                    ln.breaker_until = 0.0
                    ln.latency_ms = ms
                    recovered.append(ln.name)
                else:
                    ln.breaker_until = now + BREAKER_SECONDS / 2
        return recovered

    # ------------------------------------------------------------ 接受连接
    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                client, _addr = self._listener.accept()      # type: ignore[union-attr]
            except socket.timeout:
                continue
            except OSError:
                break
            except Exception:                                # noqa: BLE001
                continue
            if len(self._conns) >= MAX_CONNS:
                self.dropped_conns += 1
                self._reject_overloaded(client)
                continue
            t = threading.Thread(target=self._handle, args=(client,), daemon=True)
            t.start()

    def _reject_overloaded(self, client: socket.socket) -> None:
        """并发打满时的拒绝：**必须按协议回**。

        踩过的坑（v1.6.0 回归）：一律回 HTTP 503，而 TUN 的 sing-box 是用 SOCKS5 连过来的，
        它只认 0x05，收到 'H'（HTTP）就报 `expected socks version 5, got 72`，
        结果网卡模式下 13:41-13:44 有 577 条连接被判协议错，全系统看起来"断网"。
        """
        try:
            first = client.recv(1, socket.MSG_PEEK)
        except OSError:
            first = b""
        try:
            if first == b"\x05":
                # SOCKS5 失败应答：VER=5, REP=0x05（连接被拒）, RSV=0, ATYP=IPv4, 0.0.0.0:0
                client.sendall(b"\x05\x05\x00\x01\x00\x00\x00\x00\x00\x00")
            elif first:
                client.sendall(b"HTTP/1.1 503 Service Unavailable\r\n"
                               b"Content-Length: 0\r\nConnection: close\r\n\r\n")
        except OSError:
            pass
        finally:
            # 先半关再 close：直接 close 会让对端收到 RST，读不到刚才的拒绝应答
            try:
                client.shutdown(socket.SHUT_WR)
            except OSError:
                pass
            try:
                client.close()
            except OSError:
                pass
        if self.dropped_conns % 200 == 1:
            self._log(f"并发连接已达上限 {MAX_CONNS}，开始拒绝新连接"
                      f"（累计 {self.dropped_conns} 条）")

    def _new_conn(self, client_port: int, target: str, link: Optional[LinkRuntime],
                  process: str, protocol: str) -> ConnRecord:
        # 进程名兜底：反查不到，或反查到的是 sing-box（TUN 模式）时，
        # 用「目标 → 进程」映射还原真实应用（用户反馈：连接页全是本程序名）
        if self.process_lookup and (not process or "sing-box" in process.lower()
                                    or "多链路聚合" in process):
            host, _, port_s = (target or "").rpartition(":")
            try:
                real = self.process_lookup(host, int(port_s or 0))
            except Exception:                          # noqa: BLE001
                real = ""
            if real:
                process = real
        with self._lock:
            self._conn_seq += 1
            rec = ConnRecord(
                cid=self._conn_seq, process=process, client_port=client_port,
                target=target, link_name=link.name if link else "直连",
                link_id=link.id if link else 0, started=time.time(),
                state="active" if link else "direct", protocol=protocol)
            self._conns[rec.cid] = rec
            self.total_conns += 1
            if link:
                link.conns_active += 1
                link.conns_total += 1
            else:
                self.direct_conns += 1
            # 显示表超阈值时淘汰最老的记录（**不论是否 active**）：只从表里移除，
            # 不影响 _relay 继续转发（rec 只是 Optional 统计对象）。
            # 旧逻辑只删非 active，高峰时前 500 条都在传数据 → 一条都删不掉（P-7）。
            if len(self._conns) > CONN_TRIM_AT:
                for key in sorted(self._conns)[:500]:
                    self._conns.pop(key, None)
            return rec

    def _close_conn(self, rec: Optional[ConnRecord], link: Optional[LinkRuntime]) -> None:
        if not rec:
            return
        with self._lock:
            rec.state = "closed"
            if link and link.conns_active > 0:
                link.conns_active -= 1

    def _handle(self, client: socket.socket) -> None:
        rec: Optional[ConnRecord] = None
        link: Optional[LinkRuntime] = None
        upstream: Optional[socket.socket] = None
        try:
            client.settimeout(20)
            try:
                first = client.recv(1, socket.MSG_PEEK)
            except OSError:
                return
            if not first:
                return
            # 反查进程必须用**对端源端口**（client.getpeername），
            # 用 getsockname 拿到的是代理自己的监听端口，反查结果永远是本程序
            # —— 这就是连接页一直显示"多链路聚合客户端.exe"的原因。
            client_port = 0
            try:
                client_port = client.getpeername()[1]
            except OSError:
                client_port = 0
            proc = process_name(pid_by_local_port(client_port)) if client_port else ""

            if first == b"\x05":
                rec, link, upstream = self._socks5(client, proc, client_port)
            else:
                rec, link, upstream = self._http(client, proc, client_port)
            if upstream is None:
                return
            with self._lock:
                self._sockets.add(client)
                self._sockets.add(upstream)
            client.settimeout(None)
            upstream.settimeout(None)
            self._relay(client, upstream, rec, link)
        except Exception as exc:                           # noqa: BLE001
            self._log(f"连接处理异常：{type(exc).__name__}: {exc}")
        finally:
            with self._lock:
                self._sockets.discard(client)
                if upstream is not None:
                    self._sockets.discard(upstream)
            for s in (upstream, client):
                try:
                    if s:
                        s.close()
                except OSError:
                    pass
            self._close_conn(rec, link)

    # ------------------------------------------------------------ HTTP
    def _read_head(self, sock: socket.socket, max_bytes: int = HEADER_LIMIT) -> bytes:
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
            if len(buf) > max_bytes:
                break
        return buf

    def _http(self, client: socket.socket,
              proc: str, client_port: int) -> Tuple[Optional[ConnRecord], Optional[LinkRuntime],
                                                    Optional[socket.socket]]:
        head = self._read_head(client)
        if not head:
            return None, None, None
        header_part, _, rest = head.partition(b"\r\n\r\n")
        lines = header_part.split(b"\r\n")
        try:
            method, target, version = lines[0].decode("latin-1").split(" ", 2)
        except ValueError:
            self._fail_http(client, 400, "无法解析请求行")
            return None, None, None

        if method.upper() == "CONNECT":
            host, _, port_s = target.rpartition(":")
            port = int(port_s) if port_s.isdigit() else 443
            link, upstream, err = self._connect(host, port, proc, target)
            if upstream is None:
                self._fail_http(client, 502, err or "上游连接失败", target)
                return None, None, None
            rec = self._new_conn(client_port, target, link, proc, "https")
            try:
                client.sendall(b"HTTP/1.1 200 Connection Established\r\n"
                               b"Proxy-Agent: MultiLink/1.0\r\n\r\n")
                if rest:
                    upstream.sendall(rest)
                    rec.up += len(rest)
                    if link:
                        link.bytes_out += len(rest)
            except OSError:
                return None, None, None
            return rec, link, upstream

        # 普通 HTTP：绝对 URI → 源站请求
        host, port, path = _split_uri(target)
        if not host:
            host = _header_value(header_part, b"host").decode("latin-1").strip()
            path = target if target.startswith("/") else "/" + target
            port = 80
        link, upstream, err = self._connect(host, port, proc, target)
        if upstream is None:
            self._fail_http(client, 502, err or "上游连接失败", target)
            return None, None, None
        rec = self._new_conn(client_port, f"{host}:{port}", link, proc, "http")
        keep = [ln for ln in lines[1:]
                if not ln.lower().startswith((b"proxy-connection", b"proxy-authorization"))]
        new_head = (f"{method} {path} {version}\r\n".encode("latin-1") + b"\r\n".join(keep)
                    + b"\r\n\r\n")
        try:
            upstream.sendall(new_head + rest)
            rec.up += len(new_head) + len(rest)
            if link:
                link.bytes_out += len(new_head) + len(rest)
        except OSError:
            return None, None, None
        return rec, link, upstream

    def _fail_http(self, client: socket.socket, code: int, msg: str,
                   target: str = "") -> None:
        body = (f"多链路聚合：{msg}" + (f"\n目标：{target}" if target else "")).encode("utf-8")
        try:
            client.sendall(
                f"HTTP/1.1 {code} Bad Gateway\r\nContent-Type: text/plain; charset=utf-8\r\n"
                f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("latin-1") + body)
        except OSError:
            pass
        self.last_error = msg

    # ------------------------------------------------------------ SOCKS5
    def _socks5(self, client: socket.socket, proc: str, client_port: int
                ) -> Tuple[Optional[ConnRecord], Optional[LinkRuntime], Optional[socket.socket]]:
        def recvn(n: int) -> bytes:
            buf = b""
            while len(buf) < n:
                chunk = client.recv(n - len(buf))
                if not chunk:
                    raise ConnectionError("SOCKS 握手中断")
                buf += chunk
            return buf

        try:
            ver_n = recvn(2)
            nmethods = ver_n[1]
            methods = recvn(nmethods)
            if 0x00 not in methods:
                client.sendall(b"\x05\xff")
                return None, None, None
            client.sendall(b"\x05\x00")
            head = recvn(4)
            cmd, atyp = head[1], head[3]
            if cmd == 0x03:
                # UDP ASSOCIATE：sing-box 把 UDP 报文封装成 SOCKS5 UDP 格式发来，
                # 本程序按目标固定一条链路转发（UDP 是单流，无法拆分到多条链路）
                self._udp_associate(client, proc)
                return None, None, None
            if cmd != 0x01:
                client.sendall(b"\x05\x07\x00\x01" + b"\x00" * 6)
                return None, None, None
            if atyp == 0x01:
                host = socket.inet_ntoa(recvn(4))
            elif atyp == 0x03:
                ln = recvn(1)[0]
                host = recvn(ln).decode("utf-8", "ignore")   # idna codec 不接受 errors 参数，用 utf-8
            elif atyp == 0x04:
                host = socket.inet_ntop(socket.AF_INET6, recvn(16))
            else:
                client.sendall(b"\x05\x08\x00\x01" + b"\x00" * 6)
                return None, None, None
            port = int.from_bytes(recvn(2), "big")
            link, upstream, err = self._connect(host, port, proc, f"{host}:{port}")
            if upstream is None:
                client.sendall(b"\x05\x05\x00\x01" + b"\x00" * 6)
                return None, None, None
            rec = self._new_conn(client_port, f"{host}:{port}", link, proc, "socks5")
            client.sendall(b"\x05\x00\x00\x01" + b"\x00" * 6)
            return rec, link, upstream
        except (ConnectionError, OSError):
            return None, None, None

    # ------------------------------------------------------------ UDP（TUN 用）
    def udp_link_for(self, proc: str, target: str) -> Optional[LinkRuntime]:
        """UDP 用的链路选择：按 (进程, 目标) 固定，保证同一会话不乱序/不换出口。"""
        links = self._aggregate_links()
        if not links:
            return None
        if self.rules.is_direct(proc):
            return None
        forced = self.rules.forced_link(proc, target) if (proc or target) else ""
        if forced:
            for ln in links:
                if ln.identity == forced or ln.name == forced:
                    return ln
        idx = zlib.crc32(f"{proc}|{target}".encode("utf-8")) % len(links)
        return links[idx]

    def _udp_associate(self, client: socket.socket, proc: str) -> None:
        """处理 SOCKS5 UDP ASSOCIATE：开一个 UDP 中继，直到控制连接断开。

        每个 (目标) 一个 UDP socket，绑定所选链路的本机 IP，源 IP 恒定；
        目标会话 60 秒无流量自动回收。
        """
        relay = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        relay.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
        relay.bind((self.host, 0))
        relay_port = relay.getsockname()[1]
        client.sendall(b"\x05\x00\x00\x01" + socket.inet_aton(self.host)
                       + struct.pack("!H", relay_port))
        relay.settimeout(1.0)
        sessions: Dict[Tuple[str, int], Dict] = {}
        last_clean = time.time()
        try:
            while not self._stop.is_set():
                try:
                    data, addr = relay.recvfrom(65535)
                except socket.timeout:
                    data = b""
                    addr = None
                except OSError:
                    break
                if data and len(data) >= 10:
                    parsed = _parse_udp_header(data)
                    if parsed:
                        host, dport, payload, _, _ = parsed
                        link = self.udp_link_for(proc, f"{host}:{dport}")
                        key = (host, dport)
                        sess = sessions.get(key)
                        if sess is None or sess["sock"].getsockname()[0] != (
                                link.local_ip if link else "0.0.0.0"):
                            if sess is not None:
                                try:
                                    sess["sock"].close()
                                except OSError:
                                    pass
                            try:
                                us = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                                us.bind((link.local_ip, 0) if link else ("0.0.0.0", 0))
                                us.connect((host, dport))
                                us.settimeout(0.5)
                            except OSError:
                                continue
                            sess = {"sock": us, "key": key, "client": addr,
                                    "link": link.name if link else "直连",
                                    "last": time.time(), "up": 0, "down": 0}
                            sessions[key] = sess
                            self.udp_sessions += 1
                            threading.Thread(target=self._udp_reply, args=(sess, relay),
                                             daemon=True).start()
                        try:
                            sess["sock"].send(payload)
                            sess["up"] += len(payload)
                            sess["last"] = time.time()
                            sess["client"] = addr
                            if sess["link"] != "直连":
                                for ln in self.links:
                                    if ln.name == sess["link"]:
                                        ln.bytes_out += len(payload)
                        except OSError:
                            pass
                # 清理 60 秒无活动的会话
                if time.time() - last_clean > 15:
                    last_clean = time.time()
                    for key, sess in list(sessions.items()):
                        if time.time() - sess["last"] > 60:
                            try:
                                sess["sock"].close()
                            except OSError:
                                pass
                            sessions.pop(key, None)
        finally:
            for sess in sessions.values():
                try:
                    sess["sock"].close()
                except OSError:
                    pass
            try:
                relay.close()
            except OSError:
                pass

    def _udp_reply(self, sess: Dict, relay: socket.socket) -> None:
        us = sess["sock"]
        host, dport = sess["key"]
        while not self._stop.is_set():
            try:
                data = us.recv(65535)
            except socket.timeout:
                if time.time() - sess["last"] > 60:
                    break
                continue
            except OSError:
                break
            if not data:
                continue
            sess["down"] += len(data)
            sess["last"] = time.time()
            if sess["link"] != "直连":
                for ln in self.links:
                    if ln.name == sess["link"]:
                        ln.bytes_in += len(data)
            try:
                ip = socket.gethostbyname(host)
            except OSError:
                ip = host
            header = b"\x00\x00\x00\x01" + socket.inet_aton(ip) + struct.pack("!H", dport)
            try:
                relay.sendto(header + data, sess["client"])
            except OSError:
                break

    # ------------------------------------------------------------ 建链
    def _connect(self, host: str, port: int, proc: str, target: str
                 ) -> Tuple[Optional[LinkRuntime], Optional[socket.socket], str]:
        """按选路结果建立上游连接，失败换**另一条**链路重试（每链路最多一次）。

        每条链路单次连接只记一次失败，避免一次请求把熔断计数打满。
        """
        key = f"{host}:{port}"
        # 目标失败记忆（A）：刚被判不可达的目标直接放弃，不让每条连接再等一轮超时
        hit = self._target_dead.get(key)
        if hit:
            if hit > time.time():
                return None, None, f"目标 {key} 近期不可达（{int(hit - time.time())}s 后再试）"
            self._target_dead.pop(key, None)

        first = self.pick_link(proc, target)
        if first is None:
            if self.rules.is_direct(proc):
                direct, err = _open(host, port, "", CONNECT_TIMEOUT)
                if direct:
                    return None, direct, ""
                return None, None, f"直连 {host}:{port} 失败：{err}"
            return None, None, "无可用聚合链路（已选链路均熔断或未连接）"

        # P1：把**全部**可用链路排进重试计划（原来只试前两条，3 网卡时第 3 条永远不用）。
        # 顺序：轮询结果优先，其余按占比降序（占比大的通常是主力，命中率高）。
        ordered = [first] + sorted((ln for ln in self._aggregate_links() if ln is not first),
                                   key=lambda l: -(l.share or 0))
        last_err = ""
        tried = 0
        for link in ordered:
            # P5：链路对应的系统接口可能已经消失（拔了 USB 网卡/手机共享），先查一下
            ifidx = getattr(link, "ifindex", 0)
            if ifidx and not if_alive(ifidx):
                # OPT-18：GetIfEntry 偶发单次失败会让健康链路被误判"接口已消失"
                # （实测：日志写 WLAN 消失，同一分钟它跑了 14.95 MB/s；事后 600 次采样零异常）。
                # 置 down 后会一直跳过、要等 30 秒重扫才回来，所以间隔 100ms 重查一次。
                time.sleep(0.1)
            if ifidx and not if_alive(ifidx):
                if link.state != "down":
                    link.state = "down"
                    self._log(f"「{link.name}」接口已消失（if#{ifidx}），本次跳过")
                continue
            timeout = CONNECT_TIMEOUT if tried == 0 else CONNECT_RETRY_TIMEOUT
            tried += 1
            t0 = time.perf_counter()
            sock, err = _open(host, port, link.local_ip, timeout,
                              getattr(link, "ifindex", 0))
            if sock:
                ms = (time.perf_counter() - t0) * 1000
                self.record_success(link, ms)
                self._target_dead.pop(key, None)      # A：一成功就清记忆
                return link, sock, ""
            last_err = f"{link.name} → {host}:{port} 失败：{err}"
            if err.startswith("ADDRSTALE"):
                # 地址失效：不计链路失败（不是链路坏），标记待刷新，靠 30s 重扫换 IP
                if link.state != "down":
                    link.state = "down"
                self._log(f"「{link.name}」本机地址已失效（{link.local_ip}），"
                          "本次跳过；接口刷新后自动恢复")
                continue
            self.record_failure(link, err, target=key, tried=tried)
            self._log(last_err)
        if tried == 0:
            return None, None, "所有链路接口均已失效（请检查网卡是否被拔掉）"
        return None, None, last_err

    # ------------------------------------------------------------ 转发
    def _relay(self, client: socket.socket, upstream: socket.socket,
               rec: Optional[ConnRecord], link: Optional[LinkRuntime]) -> None:
        """单线程 select 双向转发（原来是 2 个 pump 线程）。

        改动点（P-1 / P-2 / L-1）：
          · 每连接线程数 3 → 1（_handle 里不再起两个 pump）；
          · 计数改成"攒够 256 KB 或每 1 秒"才进一次锁，转发热路径不再每 64 KB 抢锁；
          · 停止时 stop() 会 shutdown 这些 socket，select 立刻返回并退出。
        """
        pending_up = pending_down = 0
        last_flush = time.time()
        socks = [client, upstream]
        try:
            while not self._stop.is_set():
                try:
                    readable, _, errored = select.select(socks, [], socks, 0.5)
                except (OSError, ValueError):
                    break
                if errored:
                    break
                if not readable:
                    continue
                if upstream in readable:
                    data = upstream.recv(BUFSIZE)
                    if not data:                       # 上游关闭：整体结束
                        break
                    client.sendall(data)
                    pending_down += len(data)
                if client in readable:
                    data = client.recv(BUFSIZE)
                    if not data:
                        break
                    upstream.sendall(data)
                    pending_up += len(data)
                now = time.time()
                if pending_up + pending_down >= 256 * 1024 or now - last_flush >= 1.0:
                    self._add_bytes(rec, link, pending_up, pending_down)
                    pending_up = pending_down = 0
                    last_flush = now
        except OSError:
            pass
        finally:
            self._add_bytes(rec, link, pending_up, pending_down)
            for s in (client, upstream):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def _add_bytes(self, rec: Optional[ConnRecord], link: Optional[LinkRuntime],
                   up: int, down: int) -> None:
        if not up and not down:
            return
        with self._lock:
            if up:
                if rec:
                    rec.up += up
                if link:
                    link.bytes_out += up
            if down:
                if rec:
                    rec.down += down
                if link:
                    link.bytes_in += down

    # ------------------------------------------------------------ 统计
    def sample(self, dt: float = 1.0) -> None:
        """把累计字节折算成速率。

        dt 是本次采样与上次之间的**真实间隔（秒）**（BUG-41）：
        旧实现默认间隔正好 1 秒，一旦采样循环被阻塞调用拖到 2~3 秒，
        这一帧速率就会虚高 2~3 倍，峰值也跟着失真。
        """
        dt = max(0.05, float(dt or 1.0))
        with self._lock:
            for ln in self.links:
                ln.rate_in = max(0.0, float(ln.bytes_in - ln._prev_in)) / dt
                ln.rate_out = max(0.0, float(ln.bytes_out - ln._prev_out)) / dt
                ln._prev_in = ln.bytes_in
                ln._prev_out = ln.bytes_out
            for rec in self._conns.values():
                rec.rate_up = max(0.0, float(rec.up - rec._prev_up)) / dt
                rec.rate_down = max(0.0, float(rec.down - rec._prev_down)) / dt
                rec._prev_up, rec._prev_down = rec.up, rec.down

    def snapshot(self) -> Dict:
        with self._lock:
            links = [ln.snapshot() for ln in self.links]
            conns = [c.snapshot() for c in self._conns.values() if c.state == "active"]
        total_in = sum(float(ln["rate_in"]) for ln in links if ln["role"] == "aggregate")
        total_out = sum(float(ln["rate_out"]) for ln in links if ln["role"] == "aggregate")
        return {
            "links": links, "conns": sorted(conns, key=lambda c: -(c["down_rate"] + c["up_rate"])),
            "total_in": total_in, "total_out": total_out,
            "conn_count": len(conns), "total_conns": self.total_conns,
            "udp_sessions": self.udp_sessions,
            "direct_conns": self.direct_conns,
            "dropped_conns": self.dropped_conns,
            "last_error": self.last_error,
            "uptime": int(time.time() - self.started_at) if self.started_at else 0,
        }


def _parse_udp_header(data: bytes):
    """解析 SOCKS5 UDP 请求头：返回 (host, port, payload, atyp, header_len)。"""
    try:
        if len(data) < 10 or data[0] != 0 or data[1] != 0:
            return None
        frag = data[2]
        if frag != 0:               # 不支持分片
            return None
        atyp = data[3]
        if atyp == 1:
            host = socket.inet_ntoa(data[4:8])
            off = 8
        elif atyp == 3:
            ln = data[4]
            host = data[5:5 + ln].decode("utf-8", "ignore")
            if not host:            # 非法字节被 ignore 掉 → 空主机，直接丢弃
                return None
            off = 5 + ln
        elif atyp == 4:
            host = socket.inet_ntop(socket.AF_INET6, data[4:20])
            off = 20
        else:
            return None
        port = struct.unpack("!H", data[off:off + 2])[0]
        off += 2
        return host, port, data[off:], atyp, off
    except (IndexError, struct.error, OSError, ValueError):
        # OSError：atyp=4 但数据不足 16 字节时 inet_ntop 会抛（len 检查只保证 ≥10）
        # ValueError：异常长度/非法地址族
        return None


def _open(host: str, port: int, local_ip: str,
          timeout: float = CONNECT_TIMEOUT, ifindex: int = 0
          ) -> Tuple[Optional[socket.socket], str]:
    """建立上游连接：固定源 IP + **固定出接口**。

    只 bind 源 IP 在同网段双 WAN 场景下不够用：Windows 会按路由表选接口，
    可能从另一张网卡发出，导致该链路 100% 连接失败（用户实测 44 条连接全挤在一条）。
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        pin_interface(sock, ifindex)
        if local_ip:
            sock.bind((local_ip, 0))
        sock.connect((host, port))
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        return sock, ""
    except socket.gaierror as exc:
        sock.close()
        return None, f"DNS 失败（{exc.errno}）"
    except OSError as exc:
        sock.close()
        code = exc.errno or 0
        # OPT-21：WSAEADDRNOTAVAIL(10049) 表示"要绑的本机地址已不存在"（换 WiFi / DHCP 换了 IP），
        # 这不是链路故障 —— 旧逻辑连记 5 次就把健康链路熔断 60 秒。
        if code == 10049:
            return None, f"ADDRSTALE: 本机地址 {local_ip or '-'} 已失效，需刷新接口"
        name = errno.errorcode.get(code, "")
        return None, f"{name or type(exc).__name__}: {exc.strerror or exc}"
    except BaseException:
        sock.close()
        raise


def _split_uri(target: str) -> Tuple[str, int, str]:
    if "://" not in target:
        return "", 0, target
    scheme, _, rest = target.partition("://")
    hostport, _, path = rest.partition("/")
    port = 443 if scheme.lower() == "https" else 80
    if ":" in hostport:
        h, _, p = hostport.rpartition(":")
        if p.isdigit():
            hostport, port = h, int(p)
    return hostport, port, "/" + path


def _header_value(head: bytes, name: bytes) -> bytes:
    for line in head.split(b"\r\n")[1:]:
        k, _, v = line.partition(b":")
        if k.strip().lower() == name:
            return v
    return b""

"""Windows 网络探测层：网卡枚举、出口探测、TCP 时延、端口占用、连接归属进程。

全部基于 ctypes 与标准库，不引入第三方依赖。
慢操作（网卡枚举 / 出口探测）由调用方放在工作线程执行（PF-2 / PF-3）。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import ipaddress
import json
import os
import socket
import struct
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

# ---------------------------------------------------------------- Windows API
iphlpapi = ctypes.WinDLL("iphlpapi", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
ws2_32 = ctypes.WinDLL("ws2_32", use_last_error=True)

AF_UNSPEC, AF_INET, AF_INET6 = 0, 2, 23
GAA_FLAG_INCLUDE_GATEWAYS = 0x0080
ERROR_BUFFER_OVERFLOW = 111
NO_ERROR = 0

IF_TYPE_ETHERNET = 6
IF_TYPE_IEEE80211 = 71
IF_TYPE_TUNNEL = 131
IF_TYPE_PPP = 23
IF_TYPE_LOOPBACK = 24

IF_OPER_UP = 1

TCP_TABLE_OWNER_PID_ALL = 5


class SOCKET_ADDRESS(ctypes.Structure):
    _fields_ = [("lpSockaddr", ctypes.c_void_p), ("iSockaddrLength", ctypes.c_int)]


class IP_ADAPTER_UNICAST_ADDRESS(ctypes.Structure):
    pass


IP_ADAPTER_UNICAST_ADDRESS._fields_ = [
    ("Length", wt.ULONG),
    ("Flags", wt.ULONG),
    ("Next", ctypes.POINTER(IP_ADAPTER_UNICAST_ADDRESS)),
    ("Address", SOCKET_ADDRESS),
    ("PrefixOrigin", ctypes.c_int),
    ("SuffixOrigin", ctypes.c_int),
    ("DadState", ctypes.c_int),
    ("ValidLifetime", wt.ULONG),
    ("PreferredLifetime", wt.ULONG),
    ("LeaseLifetime", wt.ULONG),
    ("OnLinkPrefixLength", ctypes.c_ubyte),
]


class IP_ADAPTER_ADDRESSES(ctypes.Structure):
    pass


IP_ADAPTER_ADDRESSES._fields_ = [
    ("Length", wt.ULONG),
    ("IfIndex", wt.ULONG),
    ("Next", ctypes.POINTER(IP_ADAPTER_ADDRESSES)),
    ("AdapterName", ctypes.c_char_p),
    ("FirstUnicastAddress", ctypes.POINTER(IP_ADAPTER_UNICAST_ADDRESS)),
    ("FirstAnycastAddress", ctypes.c_void_p),
    ("FirstMulticastAddress", ctypes.c_void_p),
    ("FirstDnsServerAddress", ctypes.c_void_p),
    ("DnsSuffix", wt.LPWSTR),
    ("Description", wt.LPWSTR),
    ("FriendlyName", wt.LPWSTR),
    ("PhysicalAddress", ctypes.c_ubyte * 8),
    ("PhysicalAddressLength", wt.ULONG),
    ("Flags", wt.ULONG),
    ("Mtu", wt.ULONG),
    ("IfType", wt.ULONG),
    ("OperStatus", ctypes.c_int),
    ("Ipv6IfIndex", wt.ULONG),
    ("ZoneIndices", wt.ULONG * 16),
    ("FirstPrefix", ctypes.c_void_p),
    ("TransmitLinkSpeed", ctypes.c_ulonglong),
    ("ReceiveLinkSpeed", ctypes.c_ulonglong),
]


class MIB_IFROW(ctypes.Structure):
    """GetIfTable 的行结构（32 位字节计数器，需调用方处理回绕）。"""
    _fields_ = [
        ("wszName", wt.WCHAR * 256),
        ("dwIndex", wt.DWORD),
        ("dwType", wt.DWORD),
        ("dwMtu", wt.DWORD),
        ("dwSpeed", wt.DWORD),
        ("dwPhysAddrLen", wt.DWORD),
        ("bPhysAddr", ctypes.c_ubyte * 8),
        ("dwAdminStatus", wt.DWORD),
        ("dwOperStatus", wt.DWORD),
        ("dwLastChange", wt.DWORD),
        ("dwInOctets", wt.DWORD),
        ("dwInUcastPkts", wt.DWORD),
        ("dwInNUcastPkts", wt.DWORD),
        ("dwInDiscards", wt.DWORD),
        ("dwInErrors", wt.DWORD),
        ("dwInUnknownProtos", wt.DWORD),
        ("dwOutOctets", wt.DWORD),
        ("dwOutUcastPkts", wt.DWORD),
        ("dwOutNUcastPkts", wt.DWORD),
        ("dwOutDiscards", wt.DWORD),
        ("dwOutErrors", wt.DWORD),
        ("dwOutQLen", wt.DWORD),
        ("dwDescrLen", wt.DWORD),
        ("bDescr", ctypes.c_ubyte * 256),
    ]


class MIB_IFTABLE(ctypes.Structure):
    _fields_ = [("dwNumEntries", wt.DWORD), ("table", MIB_IFROW * 1)]


class MIB_TCPROW_OWNER_PID(ctypes.Structure):
    _fields_ = [
        ("dwState", wt.DWORD),
        ("dwLocalAddr", wt.DWORD),
        ("dwLocalPort", wt.DWORD),
        ("dwRemoteAddr", wt.DWORD),
        ("dwRemotePort", wt.DWORD),
        ("dwOwningPid", wt.DWORD),
    ]


class MIB_TCPTABLE_OWNER_PID(ctypes.Structure):
    _fields_ = [("dwNumEntries", wt.DWORD), ("table", MIB_TCPROW_OWNER_PID * 1)]


# ---------------------------------------------------------------- 数据模型
VIRTUAL_PATTERNS = (
    "tap", "tap-windows", "tun", "wintun", "wireguard", "tailscale", "zerotier",
    "vmware", "virtualbox", "hyper-v", "vethernet", "loopback", "bluetooth",
    "蓝牙", "sectap", "npcap", "openvpn", "clash", "meta tunnel", "teredo",
    "isatap", "6to4", "pseudo", "wan miniport", "本地连接*", "virtual",
    "vpn", "kaspersky", "自环", "miniport",
)


@dataclass
class Adapter:
    name: str
    desc: str
    ip: str = ""
    prefix: int = 24
    ifindex: int = 0
    speed_mbps: int = 0
    up: bool = False
    iftype: int = 0
    mac: str = ""
    ipv6s: List[str] = field(default_factory=list)
    gateway: str = ""
    is_virtual: bool = False
    ignored_reason: str = ""

    @property
    def identity(self) -> str:
        return f"{self.name}|{self.ip}"

    @property
    def subnet(self) -> str:
        try:
            return str(ipaddress.ip_network(f"{self.ip}/{self.prefix}", strict=False))
        except ValueError:
            return ""

    @property
    def has_ipv6(self) -> bool:
        return any(not a.lower().startswith("fe80") for a in self.ipv6s)

    @property
    def speed_label(self) -> str:
        if self.speed_mbps <= 0:
            return "速率未知"
        if self.speed_mbps >= 1000:
            return f"{self.speed_mbps / 1000:g} Gbps"
        return f"{self.speed_mbps} Mbps"

    def to_dict(self) -> Dict:
        return {
            "name": self.name, "desc": self.desc, "ip": self.ip, "prefix": self.prefix,
            "ifindex": self.ifindex, "speed_mbps": self.speed_mbps, "up": self.up,
            "iftype": self.iftype, "mac": self.mac, "ipv6": self.has_ipv6,
            "gateway": self.gateway, "virtual": self.is_virtual,
        }


def _sockaddr_to_str(ptr: int) -> Tuple[str, int]:
    """把 sockaddr 指针转成 (ip, port)。"""
    if not ptr:
        return "", 0
    family = ctypes.cast(ptr, ctypes.POINTER(ctypes.c_ushort))[0]
    if family == AF_INET:
        raw = ctypes.string_at(ptr, 16)
        ip = socket.inet_ntoa(raw[4:8])
        port = struct.unpack("!H", raw[2:4])[0]
        return ip, port
    if family == AF_INET6:
        raw = ctypes.string_at(ptr, 28)
        ip = socket.inet_ntop(socket.AF_INET6, raw[8:24])
        port = struct.unpack("!H", raw[2:4])[0]
        return ip, port
    return "", 0


def _guess_virtual(a: Adapter) -> bool:
    hay = f"{a.name} {a.desc}".lower()
    if a.iftype in (IF_TYPE_TUNNEL, IF_TYPE_LOOPBACK):
        return True
    return any(p in hay for p in VIRTUAL_PATTERNS)


def list_adapters(include_down: bool = True) -> List[Adapter]:
    """枚举网卡。约 3~8 ms，但仍不建议在每帧刷新里调用。"""
    flags = GAA_FLAG_INCLUDE_GATEWAYS
    size = wt.ULONG(15000)
    buf = ctypes.create_string_buffer(size.value)
    ret = iphlpapi.GetAdaptersAddresses(
        AF_UNSPEC, flags, None, buf, ctypes.byref(size))
    if ret == ERROR_BUFFER_OVERFLOW:
        buf = ctypes.create_string_buffer(size.value)
        ret = iphlpapi.GetAdaptersAddresses(
            AF_UNSPEC, flags, None, buf, ctypes.byref(size))
    if ret != NO_ERROR:
        return []

    out: List[Adapter] = []
    ptr = ctypes.cast(buf, ctypes.POINTER(IP_ADAPTER_ADDRESSES))
    while ptr:
        raw = ptr.contents
        name = raw.FriendlyName or ""
        desc = raw.Description or ""
        ip, prefix, ipv6s = "", 24, []
        uni = raw.FirstUnicastAddress
        while uni:
            u = uni.contents
            addr, _ = _sockaddr_to_str(u.Address.lpSockaddr)
            if addr and ":" not in addr:
                if not ip:
                    ip, prefix = addr, int(u.OnLinkPrefixLength or 24)
            elif addr:
                ipv6s.append(addr)
            uni = u.Next
        mac = "-".join(f"{b:02X}" for b in raw.PhysicalAddress[:raw.PhysicalAddressLength]) \
            if raw.PhysicalAddressLength else ""
        # 断链网卡常报未初始化的链速（>= 1e12），按未知处理而不是显示假数字
        speed = int(raw.ReceiveLinkSpeed // 1_000_000) if raw.ReceiveLinkSpeed else 0
        if speed < 0 or speed > 400_000:
            speed = 0
        up = (raw.OperStatus == IF_OPER_UP)
        link_local = ip.startswith("169.254.")
        if link_local:
            up = False
        a = Adapter(
            name=name or desc or f"网卡{raw.IfIndex}",
            desc=desc,
            ip=ip,
            prefix=prefix or 24,
            ifindex=int(raw.IfIndex),
            speed_mbps=speed,
            up=up,
            iftype=int(raw.IfType),
            mac=mac,
            ipv6s=ipv6s,
        )
        a.is_virtual = _guess_virtual(a)
        if a.is_virtual:
            a.ignored_reason = "虚拟/隧道接口"
        elif link_local:
            a.ignored_reason = "仅链路本地地址（未连接）"
        if not ip and not a.is_virtual:
            a.ignored_reason = a.ignored_reason or "无 IPv4 地址"
        out.append(a)
        ptr = raw.Next
    return out


_gateway_cache: Dict[str, Tuple[float, Dict[int, str]]] = {}
_gateway_lock = threading.Lock()


def gateways(max_age: float = 90.0) -> Dict[int, str]:
    """默认网关（按 ifIndex）。带缓存，供同源判定。"""
    with _gateway_lock:
        hit = _gateway_cache.get("v")
        if hit and time.time() - hit[0] < max_age:
            return dict(hit[1])
    table: Dict[int, str] = {}
    try:
        cmd = ("$ProgressPreference='SilentlyContinue';"
               "Get-NetRoute -AddressFamily IPv4 -DestinationPrefix '0.0.0.0/0' "
               "-ErrorAction SilentlyContinue | ForEach-Object { "
               "'{0} {1}' -f $_.ifIndex, $_.NextHop }")
        cp = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", cmd],
                            capture_output=True, timeout=6,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        for line in (cp.stdout or b"").decode("utf-8", "ignore").splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0].isdigit():
                table[int(parts[0])] = parts[1]
    except Exception:
        table = {}
    with _gateway_lock:
        _gateway_cache["v"] = (time.time(), dict(table))
    return table


def enrich_with_gateways(adapters: List[Adapter]) -> List[Adapter]:
    gw = gateways()
    for a in adapters:
        a.gateway = gw.get(a.ifindex, "")
    return adapters


def interface_counters(ifindexes: Optional[List[int]] = None
                       ) -> Dict[int, Tuple[int, int]]:
    """读取每块网卡的系统字节计数器：ifIndex -> (入字节, 出字节)。

    GetIfTable 的行长度在不同 Windows 版本上不完全一致（实测本机 860 对齐不可靠，
    会读出重复行），因此改用**逐网卡 GetIfEntry**：结构固定、每次只取一条，
    网卡数量个位数时开销可忽略。
    """
    indexes = ifindexes
    if indexes is None:
        indexes = [a.ifindex for a in list_adapters()]
    out: Dict[int, Tuple[int, int]] = {}
    for idx in indexes:
        row = MIB_IFROW()
        row.dwIndex = int(idx)
        try:
            if iphlpapi.GetIfEntry(ctypes.byref(row)) == NO_ERROR:
                out[int(idx)] = (int(row.dwInOctets), int(row.dwOutOctets))
        except Exception:                              # noqa: BLE001
            continue
    return out


def if_alive(ifindex: int) -> bool:
    """接口是否仍存在且已连接。

    拔掉 USB 网卡/手机共享后，ifIndex 会消失或 dwOperStatus 变为断开，
    但我们的链路表是启动时的快照 —— 不查这一下，就会继续把连接分给它，
    每条白等一个超时才换链路（用户实测：拔卡后 UI 仍显示"正常 23ms"）。
    """
    if not ifindex or os.name != "nt":
        return True
    row = MIB_IFROW()
    row.dwIndex = int(ifindex)
    try:
        if iphlpapi.GetIfEntry(ctypes.byref(row)) != NO_ERROR:
            return False                            # 索引不存在 = 网卡已移除
        # 注意：本机实测在线网卡报的是 5(dormant) 而不是 1(up)，
        # 所以不能用 ==1 判断；已拔掉的网卡是 2(down)。
        return int(row.dwOperStatus) in (1, 5)      # 1=up, 5=dormant，都算可用
    except Exception:                              # noqa: BLE001
        return False


def counter_delta(new: int, old: int) -> int:
    """32 位计数器回绕安全的增量。"""
    if old is None:
        return 0
    return (int(new) - int(old)) & 0xFFFFFFFF


def list_processes() -> List[Tuple[int, str]]:
    """枚举当前进程 (pid, 可执行文件名)，用于规则页选择。

    用 Toolhelp32Snapshot，不引入第三方依赖；同名进程只保留一个。
    """
    TH32CS_SNAPPROCESS = 0x00000002

    class PROCESSENTRY32(ctypes.Structure):
        _fields_ = [("dwSize", wt.DWORD), ("cntUsage", wt.DWORD),
                    ("th32ProcessID", wt.DWORD), ("th32DefaultHeapID", ctypes.c_void_p),
                    ("th32ModuleID", wt.DWORD), ("cntThreads", wt.DWORD),
                    ("th32ParentProcessID", wt.DWORD), ("pcPriClassBase", ctypes.c_long),
                    ("dwFlags", wt.DWORD), ("szExeFile", wt.WCHAR * 260)]

    out: Dict[str, Tuple[int, str]] = {}
    try:
        snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if snap == -1:
            return []
        entry = PROCESSENTRY32()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32)
        ok = kernel32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            name = entry.szExeFile
            if name and name.lower() not in out:
                out[name.lower()] = (int(entry.th32ProcessID), name)
            ok = kernel32.Process32NextW(snap, ctypes.byref(entry))
        kernel32.CloseHandle(snap)
    except Exception:                                  # noqa: BLE001
        return []
    return sorted(out.values(), key=lambda x: x[1].lower())


# 其它会接管系统路由/代理的软件：同时运行必然互相打架
OTHER_AGGREGATORS = {
    "hypomux.exe", "clash.exe", "clash-win64.exe", "clash-verge.exe",
    "clash-meta.exe", "clash-nyanpasu.exe", "mihomo.exe", "v2ray.exe",
    "v2raya.exe", "xray.exe", "netch.exe", "nekoray.exe", "qv2ray.exe",
    "winsw.exe", "sing-box.exe", "tun2socks.exe", "wireguard.exe",
}


def detect_other_aggregators(exclude=()) -> List[str]:
    """返回正在运行、且会与聚合冲突的其它软件名（去重、按字母序）。"""
    skip = {x.lower() for x in exclude}
    hit = []
    for _pid, name in list_processes():
        low = name.lower()
        if low in OTHER_AGGREGATORS and low not in skip and name not in hit:
            hit.append(name)
    return sorted(hit)


def resolve_v4(host: str) -> str:
    """解析域名为 IPv4（失败返回空串）。仅用于把 Clash API 的目标 IP 对上连接目标。"""
    try:
        return socket.gethostbyname(host)
    except OSError:
        return ""


def resolve_v4_all(host: str) -> List[str]:
    """解析出全部 IPv4（CDN 常有多个 IP，进程匹配需要逐个试）。"""
    try:
        infos = socket.getaddrinfo(host, None, socket.AF_INET)
    except OSError:
        return []
    out: List[str] = []
    for info in infos:
        ip = info[4][0]
        if ip not in out:
            out.append(ip)
    return out


def port_in_use(host: str, port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if os.name == "nt":
        s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    try:
        s.bind((host, port))
        return False
    except OSError:
        return True
    finally:
        s.close()


def who_uses_port(port: int) -> str:
    """返回占用指定本地端口的进程名（尽力而为）。"""
    pid = pid_by_local_port(port)
    if not pid:
        return ""
    return process_name(pid)


# ---------------------------------------------------------------- 出口与时延
def probe_egress(local_ip: str, timeout: float = 4.0,
                 endpoints: Optional[List[str]] = None,
                 ifindex: int = 0) -> Tuple[str, int, str]:
    """经指定网卡探测公网出口 IP。返回 (ip, 毫秒, 错误)。

    直接使用裸 HTTP，避免证书与代理环境影响；失败逐级降级。
    """
    endpoints = endpoints or [
        "http://ip.3322.net/",
        "http://myip.ipip.net/s",
        "http://members.3322.org/dyndns/getip",
    ]
    last_err = ""
    for url in endpoints:
        t0 = time.perf_counter()
        host, _, path = url.split("/")[2], "/", "/".join(url.split("/")[3:])
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                pin_interface(s, ifindex)
                if local_ip:
                    s.bind((local_ip, 0))
                s.settimeout(timeout)
                s.connect((host, 80))
                req = (f"GET /{path} HTTP/1.1\r\nHost: {host}\r\n"
                       "User-Agent: MultiLinkProbe/1.0\r\nConnection: close\r\n\r\n")
                s.sendall(req.encode())
                chunks = []
                while len(b"".join(chunks)) < 8192:
                    data = s.recv(2048)
                    if not data:
                        break
                    chunks.append(data)
            body = b"".join(chunks).split(b"\r\n\r\n", 1)[-1].decode("utf-8", "ignore")
            ip = _extract_ip(body)
            if ip:
                return ip, int((time.perf_counter() - t0) * 1000), ""
            last_err = "响应中未找到 IP"
        except Exception as exc:                       # noqa: BLE001
            last_err = f"{type(exc).__name__}: {exc}"
    return "", 0, last_err


def _extract_ip(text: str) -> str:
    import re
    for m in re.finditer(r"(\d{1,3}(?:\.\d{1,3}){3})", text or ""):
        cand = m.group(1)
        try:
            ip = ipaddress.ip_address(cand)
        except ValueError:
            continue
        if ip.is_global:
            return cand
    return ""


IP_UNICAST_IF = 31   # Windows ws2ipdef.h；Python 未导出这个常量


def pin_interface(sock, ifindex: int) -> bool:
    """把 socket 的**出站接口**钉死在指定网卡（Windows `IP_UNICAST_IF`）。

    为什么需要：两条链路在**同一网段**（例如都是 192.168.0.x/24、网关都是
    192.168.0.1）时，Windows 路由表里该网段只对应一条接口，单纯
    `bind(源IP)` 并不决定从哪张网卡发出去 —— 绑定错了照样从另一张网卡出，
    对端直接丢包，表现为"其中一条链路永远连不上、连接全挤在另一条"。
    """
    if not ifindex or os.name != "nt":
        return False
    try:
        sock.setsockopt(socket.IPPROTO_IP, IP_UNICAST_IF,
                        struct.pack("!I", int(ifindex)))
        return True
    except OSError:
        return False


def tcp_probe(local_ip: str, host: str, port: int,
              timeout: float = 3.0, ifindex: int = 0) -> Tuple[bool, int, str]:
    t0 = time.perf_counter()
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_STREAM) as s:
            if family == socket.AF_INET:
                pin_interface(s, ifindex)
            if local_ip:
                s.bind((local_ip, 0))
            s.settimeout(timeout)
            s.connect((host, port))
        return True, int((time.perf_counter() - t0) * 1000), ""
    except Exception as exc:                           # noqa: BLE001
        return False, int((time.perf_counter() - t0) * 1000), f"{type(exc).__name__}: {exc}"


def resolve(host: str) -> List[str]:
    try:
        info = socket.getaddrinfo(host, None, AF_INET, socket.SOCK_STREAM)
        return [i[4][0] for i in info]
    except Exception:                                  # noqa: BLE001
        return []


# ---------------------------------------------------------------- 进程归属
_adopted: set = set()


def pid_by_local_port(port: int) -> int:
    """通过 GetExtendedTcpTable 反查占用本地端口的 PID。"""
    size = wt.DWORD(0)
    iphlpapi.GetExtendedTcpTable(None, ctypes.byref(size), False, AF_INET,
                                 TCP_TABLE_OWNER_PID_ALL, 0)
    if size.value <= 0:
        return 0
    buf = ctypes.create_string_buffer(size.value)
    ret = iphlpapi.GetExtendedTcpTable(buf, ctypes.byref(size), False, AF_INET,
                                       TCP_TABLE_OWNER_PID_ALL, 0)
    if ret != NO_ERROR:
        return 0
    table = ctypes.cast(buf, ctypes.POINTER(MIB_TCPTABLE_OWNER_PID)).contents
    n = int(table.dwNumEntries)
    rows = ctypes.cast(ctypes.byref(table.table),
                       ctypes.POINTER(MIB_TCPROW_OWNER_PID * n)).contents
    for row in rows:
        if socket.ntohs(int(row.dwLocalPort) & 0xFFFF) == port:
            return int(row.dwOwningPid)
    return 0


def process_name(pid: int) -> str:
    if not pid or pid <= 0:
        return ""
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wt.DWORD(1024)
        if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value)
    finally:
        kernel32.CloseHandle(h)
    return ""


def listening_tun_adapters() -> List[Adapter]:
    """检测可能冲突的 TUN/VPN 网卡（MS-4）。"""
    return [a for a in list_adapters() if a.iftype == IF_TYPE_TUNNEL
            or any(k in f"{a.name}{a.desc}".lower()
                   for k in ("tun", "tap", "wireguard", "tailscale", "clash", "openvpn"))]


def stun_nat_hint(local_ip: str, timeout: float = 2.0) -> str:
    """用最小 STUN Binding 请求判断出口 NAT 情况。失败如实返回「未检测」。

    只做一次 12+20 字节的 UDP 往返，不产生持续流量。
    """
    import secrets
    servers = [("stun.miwifi.com", 3478), ("stun.l.google.com", 19302)]
    magic = 0x2112A442
    for host, port in servers:
        try:
            addrs = resolve(host)
            if not addrs:
                continue
            txid = secrets.token_bytes(12)
            req = struct.pack("!HHI", 0x0001, 0, magic) + txid
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                if local_ip:
                    s.bind((local_ip, 0))
                s.settimeout(timeout)
                s.sendto(req, (addrs[0], port))
                data, _ = s.recvfrom(1024)
            if len(data) < 20 or struct.unpack("!H", data[0:2])[0] != 0x0101:
                continue
            pos, end = 20, min(len(data), 20 + struct.unpack("!H", data[2:4])[0])
            while pos + 4 <= end:
                atype, alen = struct.unpack("!HH", data[pos:pos + 4])
                val = data[pos + 4:pos + 4 + alen]
                if atype in (0x0020, 0x0001) and len(val) >= 8:
                    port_v = struct.unpack("!H", val[2:4])[0]
                    ipraw = bytearray(val[4:8])
                    if atype == 0x0020:
                        port_v ^= magic >> 16
                        key = struct.pack("!I", magic)
                        for i in range(4):
                            ipraw[i] ^= key[i]
                    mapped = socket.inet_ntoa(bytes(ipraw))
                    if mapped.startswith(("10.", "172.", "192.168.", "169.254.")):
                        return f"对称/多层 NAT（映射 {mapped}:{port_v}）"
                    return f"端口映射可达（{mapped}:{port_v}）"
                pos += 4 + alen + ((4 - alen % 4) % 4)
        except Exception:                              # noqa: BLE001
            continue
    return "未检测（STUN 不可达）"


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:                                  # noqa: BLE001
        return False


def machine_uuid() -> str:
    try:
        subprocess.run(["cmd", "/c", "ver"], capture_output=True, timeout=3)
    except Exception:                                  # noqa: BLE001
        pass
    return f"{os.environ.get('COMPUTERNAME', '')}-{os.environ.get('USERNAME', '')}"


if __name__ == "__main__":                             # 手动自检
    for ad in enrich_with_gateways(list_adapters()):
        print(json.dumps(ad.to_dict(), ensure_ascii=False))

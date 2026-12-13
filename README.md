<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/lockup_dark.png">
  <img src="docs/images/lockup_light.png" alt="yzMultiLink" width="460">
</picture>

[![Platform](https://img.shields.io/badge/platform-Windows%2010%2F11%20x64-0078D4?style=flat-square)](#系统要求)
[![Version](https://img.shields.io/badge/version-1.8.5-2ea44f?style=flat-square)](#下载与安装)
[![Size](https://img.shields.io/badge/exe-67.7%20MB-lightgrey?style=flat-square)](#下载与安装)
[![License](https://img.shields.io/badge/license-GPL--3.0-blue?style=flat-square)](#许可与合规)
[![Telemetry](https://img.shields.io/badge/telemetry-none-success?style=flat-square)](#免责声明)
</div>

**中文** | [English](#english)

> 作者 / Author：**yzwyo** · 仓库 / Repo：https://github.com/yzwyo/yzMultiLink · 首次发布 2026-12-13
> 依据 GPL-3.0，fork 与改名都可以，但请保留 `NOTICE`、`LICENSE` 与源码中的版权声明（详见 [NOTICE](NOTICE)）。

把手上已有的多条网络，合成一条更快、更稳的通道。

一台电脑常同时插着好几条网络：千兆有线、Wi-Fi 6、手机 USB 共享（5G）。但绝大多数软件只会用**其中一条**。
yzMultiLink 在本机起一个代理，把每个新连接按权重分到不同网卡出去，于是下载、更新、看视频的吞吐可以接近几条链路之和。

> 不是 VPN，不劫持全局流量（网卡模式除外），不设限速，也不把你的流量转发到任何第三方服务器——数据只经过你自己的网卡。

![聚合页](docs/screenshots/01-aggregate.png)

---

## 为什么会有 yzMultiLink

家里/办公室常有这种情况：一条千兆有线、一条 866M 无线、再加手机 5G 共享，三条都在线，可迅雷、Steam、浏览器永远只跑一条。

市面上"叠加速率"的工具大多踩两个坑：**要么把同一根宽带的两个口当成两条算，虚报 2 倍**；要么一家 CDN 连不上就把你的好网判成"故障"摘掉，越用越慢。

这个项目只做一件事，并且把它做诚实：**按连接分摊、显示的数字都是真的、判定链路故障前先确认不是目标不可达。**

## 它解决什么问题

| 原生做法 / 常见困境 | yzMultiLink 的做法 |
|---|---|
| 第二条网线、Wi-Fi、手机共享只能闲着 | 按连接加权轮询，N 条链路同时承载，网卡数量不限 |
| "叠加速率"软件把同一根宽带的两个口当两条，虚报 2x | **识别同源出口**（公网 IP + 网关 MAC），默认只让一条参与、不虚报；需要时可显式开启 |
| 一家 CDN 连不上，健康链路被误判摘除 | **目标不可达不算链路故障**；链路熔断需 ≥5 次失败且涉及 ≥2 个不同目标 |
| 换 IP / 拔网线 / 手机关共享，链路就掉出去 | 30 秒重扫；地址失效只跳过该次，不熔断、不误报 |
| "速度"数字和任务管理器对不上 | 网卡吞吐与聚合转发**分开显示**，速率按真实采样间隔换算 |
| 不知道哪个程序在走代理 | 连接页按对端端口反查真实进程（TUN 下经 Clash API） |

## 五大核心能力

### 1. 多链路聚合（按连接，不骗人）

![链路卡片](docs/screenshots/02-cards.png)

- 加权轮询按占比把**新连接**分到各链路，占比可拖（合计恒 100%，一键均分）
- 自动权重：健康分 = 吞吐余量 55% + 延迟 25% + 失败率 20%，平滑 + 冷却 + 滞回，慢链路自动少分
- 两个数字分开给：**网卡吞吐**（整机流量，含不经代理的程序）与**聚合转发**（实际经过代理的字节）
- 单条 TCP 连接不会被拆分——这是 TCP 的物理限制，不吹成"单线程也能翻倍"

### 2. 同源聚合（本项目最特别的一点）

1000M 有线 + 866M 无线接同一台光猫时，两条链路出口是**同一个公网 IP**。多数工具会算出 2 倍增益，但那根宽带的总带宽并没有变。

这里的处理是：

1. **识别**：出口公网 IP + 网关 MAC 双判据；
2. **默认保守**：同源时只让一条参与聚合，另一条标为「备份」，增益按真实字节算，不虚报；
3. **允许显式开启**：勾选「允许同源聚合」后两条可同时参与——它们确实是同一根宽带的两个通道，合起来能更充分地吃满这根线的上限（实测由 1.00x 提升到 **1.69x**）。

### 3. 三种接入方式，按场景选

![方案选择](docs/screenshots/03-mode-dialog.png)

| | 代理模式 | 系统代理 | 网卡模式 TUN |
|---|---|---|---|
| 谁走聚合 | 手动配了代理的程序 | 跟随系统代理的程序 | **全部程序**（含游戏、系统更新） |
| 需要管理员 | 否 | 否 | **是**（自动提权） |
| 转发路径 | 1 跳 | **1 跳** | 3 跳（多一层 sing-box） |
| 实测稳定性 | 高 | **最高**（波动 1.2 倍） | 中（2.4 倍，覆盖最全） |

> 追求平稳下载用系统代理，追求全覆盖用网卡模式。首次启动默认系统代理。

### 4. 失败熔断与热插拔

- 熔断判据：同链路连续失败 ≥5 次**且**涉及 ≥2 个不同目标；单目标失败不计数
- 同一目标被 ≥2 条链路判失败 → 判定"目标不可达"，25 秒内快速失败，**不动链路**
- 拔网线、关 Wi-Fi、换 IP、手机重开共享：30 秒重扫；地址失效（`WSAEADDRNOTAVAIL`）只跳过不熔断

### 5. 真实进程与体检

- 连接页显示「进程 → 目标 → 出口 → 速率」，按对端源端口反查，不再把自己的监听端口当成进程
- 一键体检：三个异构目标并发探测，≥2 通即判正常，失败原因（超时/拒绝/不可达/NAT）写进说明列
- 单实例互斥（跨权限 Win32 互斥体），不会开出两个窗口抢同一个端口

## 实测数据

**测试条件**：2 条 **100M** 宽带（有线 + Wi-Fi）+ 1 部手机 USB 共享（≈100M）。
所以下面的数字是**这套线路的上限**，不是软件上限——单链路受 100M 限制约 14.9 MB/s，三条理论上限 ≈37.5 MB/s。

| 场景 | 条件 | 结果 |
|---|---|---|
| 单链路 | 1 条 100M 有线 | 14.2 ~ 15.0 MB/s |
| 双链路 | 2 条 100M（有线 + Wi-Fi） | 30 ~ 34.7 MB/s，**1.71x ~ 1.85x** |
| 三链路 | 2 条 100M + 手机共享 ≈100M | 38.2 MB/s（已到线路顶），峰值 **43.4 MB/s**，**2.56x** |
| 同源双链路 | 共用同一出口 | **1.69x**（不虚报 2x） |
| 与 Steam 自报速率对账 | 同分钟比对 | 偏差 **≤3%** |

> **链路数量不设上限**（N 条网卡均可参与），本次实测 3 条；更高带宽的线路（千兆/多千兆）未做实测，不作速率承诺。
> 实际增益取决于每条线路的真实带宽与源站限速，单条 TCP 连接不会被拆分。

对账口径：程序「网卡吞吐」= 系统网卡计数器（`GetIfEntry`），「聚合转发」= 实际转发字节，与任务管理器、Steam 三方互相校验。

## 系统要求

| 项 | 要求 |
|---|---|
| 系统 | Windows 10 / 11 x64 |
| 权限 | 系统代理 / 代理模式：普通用户；网卡模式：管理员（程序自动请求） |
| 端口 | 默认 `127.0.0.1:7890`（HTTP 与 SOCKS5 同端口），可改 |
| 依赖 | 无。PySide6 与 sing-box 均已内嵌进单文件 exe |

## 下载与安装

| 附件（点名字直接下载） | 大小 | 说明 |
|---|---|---|
| [`yzMultiLink_Setup.exe`](https://github.com/yzwyo/yzMultiLink/releases/download/v1.8.5/yzMultiLink_Setup.exe) | 67.7 MB | **推荐**：NSIS 安装包，装到 `Program Files`，含卸载项与快捷方式 |
| [`yzMultiLink.exe`](https://github.com/yzwyo/yzMultiLink/releases/download/v1.8.5/yzMultiLink.exe) | 67.7 MB | 绿色版：双击即用，配置写在同级 `run/`，可整个目录搬移 |

SHA-256 校验：

```text
yzMultiLink.exe        35cae14a2f75d400802d30af2ac2216c1900e121efc9e576217feedbc38f3bac
yzMultiLink_Setup.exe  e0415d150aa5bc6f84fef15989978e3efb33fed25f64c181090966373aef97dc
```

安装步骤：

1. 运行安装包（会请求一次管理员权限）
2. 首页勾选要参与聚合的网卡，拖动占比滑块
3. 顶栏选「系统代理」或「网卡模式」，点「启动聚合」

> 自签名证书未过 SmartScreen 白名单，首次运行会看到"未知发布者"提示——只影响信任提示，不影响功能。
> 检测到 Clash / mihomo 等其他 TUN 类软件在运行时，网卡模式会阻断并点名（两套路由同时接管会互相打架）。

## 技术要点

- **转发面零第三方依赖**：标准库 `select` 单线程转发，HTTP CONNECT + SOCKS5（含 UDP ASSOCIATE）同端口
- **出站钉接口**：Windows 用 `IP_UNICAST_IF` 固定出接口，解决"两条宽带同网段时 `bind(源IP)` 不决定出网卡"的坑
- **速率按真实间隔换算**：采样循环用 `perf_counter` 记真实 `dt`，被阻塞调用拖长也不会虚高
- **采样线程有兜底**：内层异常不致死，读不到网卡计数时清零而不是冻结在最后一帧
- **系统代理快照**：启动前记录原值，退出或崩溃后自动还原
- **零残留**：配置、日志、TUN 组件全在 exe 同级 `run/`，卸载连 `run/` 一起删

## 从源码构建

```bat
python -m pip install -r requirements.txt
python 开发工具/build.py          :: 打包 → 客户端/yzMultiLink.exe
python run_app.py                 :: 源码运行（真实网卡）
python run_app.py --serve         :: 无窗口控制面 http://127.0.0.1:7891
```

安装包：`cd 安装器 && makensis installer.nsi`（需 NSIS 3.x）。

测试（112 项）：

```bat
python 测试/test_core_units.py          :: 自动权重 / 规则 / 调度 / 配置
python 测试/test_proxy.py               :: HTTP / CONNECT / SOCKS5 / 拒绝 / 统计 / 轮询
python 测试/test_breaker_semantics.py   :: 目标不可达不熔断、多目标才熔断
python 测试/test_rate_dt.py             :: 速率按真实采样间隔换算
python 测试/test_multilink_v18.py       :: N 链路选路、故障转移、热插拔
python 测试/real_download.py            :: 真实多链路并发下载
```

## 目录结构

```text
yzMultiLink/
├─ src/multilink/          源码：core 转发与引擎 / client 界面
├─ 测试/                   112 项自动化用例 + 真实流量脚本
├─ 开发工具/               打包脚本、版本信息
├─ 安装器/                 NSIS 安装脚本
├─ docs/                   README 用图与截图
├─ requirements.txt
└─ run_app.py              源码入口
```

## 常见问题

**为什么单线程下载没有变快？**
聚合是按连接分摊的。下载器开 16 条连接就能吃到 16 条的效果；只用 1 条连接的软件，上限就是单链路速度——这是 TCP 的物理限制。

**两条宽带接同一台路由器，增益只有 1.6x？**
那就是同源出口。勾选「允许同源聚合」可以更充分地吃满那根线的上限，但不会超过宽带本身。

**网卡模式启动失败？**
需要管理员权限与 sing-box 组件（已内嵌）。若检测到其他 TUN 软件在运行会阻断——先退出它们。启动 8 秒内自检失败会自动回滚并恢复原网络。

**任务管理器网络页空白？**
TUN 网卡反复创建/销毁、网卡热插拔后，Windows 的性能计数器实例可能错乱。可执行 `lodctr /R`（管理员）后重启；程序自身读数走 `GetIfEntry`，不受影响。

**UDP 走不走聚合？**
默认直连。方案里可开启 UDP 中继，但按设计固定一条出口（单流不拆分、不叠加）。

## 许可与合规

- 本项目代码：**GPL-3.0**（见 `LICENSE`）——因为内嵌的 sing-box 采用 GPLv3，分发需遵循同一许可
- [sing-box](https://github.com/SagerNet/sing-box) **1.14.8**：GPL-3.0，未修改，源码可从上游 `v1.14.8` 标签获取（发行版内提供书面源码提供声明）
- Wintun（WireGuard LLC）：GPL-2.0 + 链接例外，随 sing-box 分发
- Qt for Python / PySide6 6.12.1：LGPL-3.0，动态链接，可解包替换
- 完整清单与合规说明见 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)

## 免责声明

本项目为个人开发的网络工具，不提供任何网络接入服务，不绕过任何计费或地域限制。
使用者需遵守所在地区法律与运营商协议。因使用本工具产生的任何后果由使用者自行承担。

---

# English

**Combine the networks you already have into one faster, steadier pipe.**

Most machines already have several networks at once: gigabit Ethernet, Wi-Fi 6, and a phone shared over USB. Almost every app uses only **one** of them. yzMultiLink runs a local proxy and spreads new connections across those NICs by weight, so downloads and updates can approach the sum of your links.

> Not a VPN. No global traffic hijacking (except in TUN mode), no throttling, and your traffic never touches a third-party server — it only leaves through **your own** network cards.

![Aggregate page](docs/screenshots/01-aggregate.png)

## Why it exists

"Speed stacking" tools usually fail in two ways: they count two ports of the **same** broadband as two links and report a fake 2×, or they blame your healthy NIC when one CDN is unreachable. This project does one thing and does it honestly: **per-connection scheduling, truthful numbers, and no link removal until it is proven to be the link's fault.**

## What it solves

| Common pain | yzMultiLink |
|---|---|
| Second cable, Wi-Fi and phone tether sit idle | Weighted round-robin per connection; any number of links |
| Tools report a fake 2× on a shared egress | **Same-egress detection** (public IP + gateway MAC); conservative by default, opt-in to use both |
| A dead CDN gets a healthy link removed | **"Target unreachable" is never a link failure**; breaking a link needs ≥5 failures across ≥2 targets |
| New IP / unplugged cable drops the link | Rescan every 30 s; a stale address is skipped, not tripped |
| Speed numbers disagree with Task Manager | NIC throughput and aggregated bytes shown **separately**, rates scaled by the real sampling interval |

## Core capabilities

1. **Multi-link aggregation** — smoothed weighted round-robin per connection; share sliders always sum to 100%; adaptive weights from a health score (headroom 55% + latency 25% + failures 20%). A single TCP connection is never split — that is a TCP limit, not marketing.
2. **Same-egress aggregation** — when two links share one public IP (typical 1000M wired + 866M wireless on one ONT), both can be enabled explicitly to saturate that single line; measured 1.00× → **1.69×** without inflating the gain.
3. **Three modes** — Proxy mode (per-app), System proxy (one click, auto-restored), TUN (everything, admin). Measured: system proxy is the smoothest (1.2× jitter), TUN covers the most (2.4× jitter).
4. **A breaker that understands CDNs** — link removal requires ≥5 failures across ≥2 targets; a target failing on ≥2 links is marked unreachable for 25 s and never blames a link.
5. **Real process names & health check** — the connection list maps each flow to its owning process; one-click check probes three heterogeneous targets and explains why a probe failed.

## Measured

| Scenario | Result |
|---|---|
| Single link | 14.2 – 15.0 MB/s |
| Two links | 30 – 34.7 MB/s, **1.71× – 1.85×** |
| Three links (Ethernet + Wi-Fi + 5G) | 38.2 MB/s, peak **43.4 MB/s**, **2.56×** |
| Same-egress pair | **1.69×** |
| Cross-check vs Steam's own rate | within **3%** |

## Requirements

Windows 10/11 x64 · admin only for TUN mode (requested automatically) · default port `127.0.0.1:7890` (HTTP + SOCKS5) · no runtime dependencies (PySide6 and sing-box are embedded).

## Downloads

| Asset (click to download) | Size | Notes |
|---|---|---|
| [`yzMultiLink_Setup.exe`](https://github.com/yzwyo/yzMultiLink/releases/download/v1.8.5/yzMultiLink_Setup.exe) | 67.7 MB | **Recommended**: NSIS installer, installs to `Program Files`, ships an uninstaller and shortcuts |
| [`yzMultiLink.exe`](https://github.com/yzwyo/yzMultiLink/releases/download/v1.8.5/yzMultiLink.exe) | 67.7 MB | Portable: run directly; settings live in `run/` beside it |

SHA-256: `35cae14a…3bac` (portable) / `e0415d15…97dc` (installer).
Quick start: install → pick NICs → press Start. The build is self-signed, so SmartScreen shows "unknown publisher" on first run.

## Technical notes

- The forwarding core has **zero third-party dependencies**: single-threaded `select`, HTTP CONNECT + SOCKS5 (with UDP ASSOCIATE) on one port
- Outbound sockets are pinned with `IP_UNICAST_IF` (binding a source IP does not choose the NIC when two links share a subnet)
- Rates are divided by the **real sampling interval** (`perf_counter`), so a slow tick cannot inflate them
- The sampling thread is wrapped so an exception cannot silently freeze the display
- The system proxy is snapshotted before apply and restored on exit or crash
- Everything lives in `run/` next to the exe; uninstalling removes it

## Build from source

```bat
python -m pip install -r requirements.txt
python 开发工具/build.py
cd 安装器 && makensis installer.nsi
```

## License

**GPL-3.0** for this project (the embedded sing-box is GPLv3). Wintun (WireGuard LLC) provides the TUN adapter; PySide6/Qt is LGPLv3.

## Disclaimer

A personal networking tool. It does not provide any network access service and does not bypass billing or regional restrictions. Use it in compliance with local law and your carrier's terms.

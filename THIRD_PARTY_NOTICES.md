# 第三方组件与合规声明 / Third-Party Notices

本仓库（yzMultiLink 源码）与官方发行包（`yzMultiLink.exe` / `yzMultiLink_Setup.exe`）中包含以下第三方组件。
所有组件均按其原始许可证分发，本项目不对其做任何修改。

---

## 1. sing-box（TUN 数据面）

| 项 | 内容 |
|---|---|
| 组件 | sing-box（`run/tools/sing-box.exe`，已内嵌进发行版 exe） |
| 版本 | **1.14.8**（官方 release 构建，go1.26.11 windows/amd64） |
| 许可证 | **GPL-3.0** |
| 上游仓库 | https://github.com/SagerNet/sing-box |
| 对应源码 | https://github.com/SagerNet/sing-box/tree/v1.14.8 |
| 修改情况 | **未修改**，直接使用官方构建产物 |

GPL-3.0 要求分发二进制时提供对应源码。本项目通过上述上游仓库地址提供：
若你无法访问该地址，可通过仓库 Issue 联系作者，我们会以相同渠道提供 sing-box 1.14.8 的完整源码副本（含构建脚本），费用不超过实际分发成本。

本项目自身代码亦采用 GPL-3.0，见 `LICENSE`。

## 2. Wintun（虚拟网卡驱动）

| 项 | 内容 |
|---|---|
| 组件 | Wintun（`wintun.dll`，由 sing-box 自带并随其分发） |
| 版权 | © WireGuard LLC |
| 许可证 | GPL-2.0（含 WireGuard 项目的链接例外条款） |
| 上游 | https://www.wintun.net/ · https://git.zx2c4.com/wintun/ |

本项目不直接链接 Wintun，仅随 sing-box 一并分发。

## 3. Qt for Python / PySide6

| 项 | 内容 |
|---|---|
| 组件 | PySide6 6.12.1（Qt 6 运行库，已打包进发行版 exe） |
| 许可证 | **LGPL-3.0**（Qt 本体为 LGPLv3 / 商业双许可） |
| 上游 | https://www.qt.io/qt-for-python · https://code.qt.io/cgit/pyside/pyside-setup.git |
| 合规说明 | 本项目以**动态链接**方式使用 Qt（PyInstaller 打包为单文件，运行时解包到临时目录）。LGPLv3 允许此用法；如需替换 Qt 库，可解包 exe（`pyinstaller --onefile` 产物可用 7-Zip 解出）后替换对应 DLL。本项目未修改 Qt 源码 |

## 4. Python 运行时

| 项 | 内容 |
|---|---|
| 组件 | CPython 3.11.9 |
| 许可证 | PSF License 2.0 |
| 上游 | https://www.python.org |

## 5. 开发与测试期依赖（不随发行版分发）

| 组件 | 许可证 | 用途 |
|---|---|---|
| PyInstaller 6.22 | GPL-2.0 + 打包例外 | 生成单文件 exe |
| NSIS 3.10 | zlib/libpng | 生成安装包 |

---

## 数据与隐私

- 程序**不收集任何遥测**，不含账号系统、不联网校验、不上报使用数据。
- 代理仅监听 `127.0.0.1`，不对局域网开放。
- 流量只经用户本机物理网卡发出，不经过本项目作者或任何第三方服务器。
- 配置与日志全部保存在 exe 同级 `run/` 目录（或 `%LOCALAPPDATA%\MultiLink` 回退目录），卸载时一并删除。

## 使用限制与免责

- 本工具为**本地网络工具**，不提供任何网络接入服务，不绕过任何计费、认证或地域限制。
- 部分运营商协议可能限制多链路并发或共享；企业/校园网络使用前请确认内部规定。
- 在竞技类网游、反作弊环境、企业 VPN 环境中使用可能触发策略拦截，请自行评估。
- 软件按“原样”提供，作者不对使用后果承担责任。详见 `LICENSE` 中的免责条款。

---

# English (summary)

This repository and the official builds bundle:

- **sing-box 1.14.8** — GPL-3.0, unmodified, from https://github.com/SagerNet/sing-box (source for v1.14.8: `.../tree/v1.14.8`). A written offer to supply the corresponding source is made here.
- **Wintun** (shipped inside sing-box) — © WireGuard LLC, GPL-2.0 with linking exception.
- **PySide6 6.12.1 / Qt 6** — LGPL-3.0, dynamically linked; the one-file exe can be unpacked to replace Qt libraries.
- **CPython 3.11.9** — PSF License 2.0.

The project itself is licensed **GPL-3.0**. No telemetry, no account, no third-party servers; the proxy binds to `127.0.0.1` only. This tool provides no network access service and does not bypass billing or regional restrictions.

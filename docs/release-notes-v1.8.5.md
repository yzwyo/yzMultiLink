## yzMultiLink v1.8.5

把手上已有的多条网络，合成一条更快、更稳的通道。Windows 10/11 x64，单文件 exe，无账号、无遥测。

### 本次修复

- **速率虚高（BUG-41）**：采样循环被 Clash API、熔断探活拖到 2~3 秒时，速率仍按「1 秒」换算，峰值虚高 2~3 倍（实测界面 95.0 MB/s，Steam 自报 27.6 MB/s）。现在统一按 `perf_counter` 实测间隔换算，链路与连接速率、峰值全部归真。
- **采样线程冻结**：采样循环整段无异常兜底，任何一次异常都会让线程静默退出，三条链路速率与顶栏大数字永久冻结在最后一帧（实测下载已停 42 秒，界面仍显示 93.4 MB/s）。现在内层异常自动恢复并提示。
- **链路速率不清零**：读不到网卡计数器时（网卡被拔/驱动 Unknown）该链路速率会冻结，现改为清零并重置基线。
- **Clash API 移出采样循环**：`/connections` 在连接多时要 1~1.5 秒返回，已改由独立线程每 1.5 秒刷新，采样节拍稳定在 1 秒。

### 界面

- 关于页：`开发者：yzwyo    https://github.com/yzwyo/yzMultiLink`

### 实测（2026-12-13，Steam 真实下载）

| 场景 | 结果 |
|---|---|
| 单链路 | 14.9 MB/s |
| 双链路 | 30.0 MB/s · 2.01x |
| 三链路（三条 100M 宽带） | 38.2 MB/s，峰值 43.4 MB/s · 2.56x |
| 与 Steam 自报速率对账 | 偏差 ≤3% |

### 校验

```text
yzMultiLink.exe        35cae14a2f75d400802d30af2ac2216c1900e121efc9e576217feedbc38f3bac
yzMultiLink_Setup.exe  e0415d150aa5bc6f84fef15989978e3efb33fed25f64c181090966373aef97dc
```

### 安装

下载 `yzMultiLink_Setup.exe` 安装，或直接用绿色版 `yzMultiLink.exe`（配置写在同级 `run/`）。
自签名证书，首次运行 SmartScreen 会提示"未知发布者"，属预期。

---

## yzMultiLink v1.8.5 (English)

Combine the networks you already have into one faster, steadier pipe. Windows 10/11 x64, single-file exe, no account, no telemetry.

**Fixed**
- **Inflated rates (BUG-41)**: rates were assumed to be per-second while the sampling tick could stretch to 2–3 s, inflating peaks by 2–3× (UI showed 95.0 MB/s while Steam reported 27.6 MB/s). Rates are now divided by the real `perf_counter` interval.
- **Frozen sampling thread**: the loop had no exception guard, so a single error silently killed it and froze every number on screen. It now recovers and reports.
- **Stale per-link rates**: when a NIC counter becomes unreadable the rate now resets to zero instead of freezing.
- **Clash API moved out of the sampling loop** into its own thread (1.5 s cadence), keeping the tick at 1 s.

**Measured** (Steam download, 2026-12-13): single 14.9 MB/s · dual 30.0 MB/s (2.01×) · triple 38.2 MB/s, peak 43.4 MB/s (2.56×) · within 3% of Steam's own reported rate.

Self-signed build: SmartScreen will show "unknown publisher" on first run.

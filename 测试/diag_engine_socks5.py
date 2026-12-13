"""真实引擎 + SOCKS5 + TLS 大文件下载（复现"TUN 下下载卡住"的最后一步定位）。

    python 测试/diag_engine_socks5.py
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

PORT = 17930
URL = "https://mirrors.tuna.tsinghua.edu.cn/ubuntu-releases/22.04/ubuntu-22.04.5-desktop-amd64.iso"


def main() -> int:
    from multilink.core.config import Config
    from multilink.core.engine import Engine

    cfg = Config(Path(tempfile.mkdtemp(prefix="ml_diag_")) / "config.json")
    cfg.set("mode", "proxy")
    cfg.set("ui.demo", False)
    cfg.set("port", PORT)
    eng = Engine(cfg, demo=False)
    eng.scan()
    time.sleep(2.5)
    n, names = eng.select_all()
    print(f"链路 {n} 条：{names}", flush=True)
    ok, err = eng.start()
    print("启动:", ok, err, "| state:", eng.snapshot().get("state"), flush=True)
    if not ok:
        return 2
    time.sleep(1.5)

    for label, extra in (("HTTP代理", ["-x", f"http://127.0.0.1:{PORT}"]),
                         ("SOCKS5域名", ["--socks5-hostname", f"127.0.0.1:{PORT}"]),
                         ("SOCKS5-IP", ["--socks5", f"127.0.0.1:{PORT}"])):
        t0 = time.time()
        cp = subprocess.run(["curl", "-L", "-o", "/dev/null", "-s",
                             "-w", "%{http_code} %{speed_download} %{size_download}",
                             "--max-time", "12", *extra, URL],
                            capture_output=True, text=True, errors="ignore")
        p = (cp.stdout or "").split()
        code = p[0] if p else "-"
        spd = float(p[1]) / 1e6 if len(p) > 1 else 0.0
        bts = int(float(p[2])) if len(p) > 2 else 0
        snap = eng.snapshot()
        print(f"{label:10s} http={code:4s} {time.time()-t0:5.1f}s {spd:6.2f}MB/s "
              f"字节={bts/1e6:.1f}MB | 聚合速率 {snap.get('total_in', 0)/1e6:.1f}MB/s "
              f"连接 {snap.get('conn_count')}", flush=True)
    tail = [l for l in (eng.log_tail(12) if hasattr(eng, "log_tail") else [])]
    for l in tail:
        print("  log:", l)
    eng.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())

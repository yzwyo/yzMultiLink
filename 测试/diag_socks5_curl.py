"""用 curl 的 SOCKS5 通道测 hf-mirror（模拟 TUN 里 sing-box 的用法）。

    python 测试/diag_socks5_curl.py
"""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

PORT = 17921
URL = "https://mirrors.tuna.tsinghua.edu.cn/ubuntu-releases/22.04/ubuntu-22.04.5-desktop-amd64.iso"


def main() -> int:
    from multilink.core.proxy import Aggregator, LinkRuntime, RuleSet

    for ip in ("", ):
        agg = Aggregator(host="127.0.0.1", port=PORT, links=[
            LinkRuntime(id=1, identity="a|any", name="A", local_ip=ip)])
        agg.rules = RuleSet({}, [])
        agg._log = lambda m: print("[agg]", m, flush=True)
        agg.links[0].role = "aggregate"
        agg.links[0].share = 100.0
        ok, err = agg.start()
        if not ok:
            print("启动失败:", err)
            return 2
        print(f"聚合 127.0.0.1:{PORT}（local_ip={ip!r}）", flush=True)

        for label, extra in (("HTTP 代理（对照）", ["-x", f"http://127.0.0.1:{PORT}"]),
                             ("socks5-hostname", ["--socks5-hostname", f"127.0.0.1:{PORT}"]),
                             ("socks5（本地解析）", ["--socks5", f"127.0.0.1:{PORT}"])):
            print(f"\n=== {label}", flush=True)
            t0 = time.time()
            cp = subprocess.run(["curl", "-L", "-o", "/dev/null", "-s",
                                 "-w", "%{http_code} %{speed_download} %{size_download}",
                                 "--max-time", "12", *extra, URL],
                                capture_output=True, text=True)
            parts = (cp.stdout or "").split()
            code = parts[0] if parts else "-"
            print(f"  http={code} 用时={time.time()-t0:.1f}s "
                  f"速度={float(parts[1])/1e6 if len(parts) > 1 else 0:.2f}MB/s "
                  f"字节={parts[2] if len(parts) > 2 else 0}")
            snap = agg.snapshot()
            print(f"  代理侧：连接 {snap['conn_count']}，上 {snap['total_in']/1e6:.2f}MB，"
                  f"下 {snap['total_out']/1e6:.2f}MB，丢弃 {snap.get('dropped_conns')}")
        agg.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())

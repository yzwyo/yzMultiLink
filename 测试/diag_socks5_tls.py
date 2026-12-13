"""分层定位：用 SOCKS5 客户端（模拟 TUN 里的 sing-box）做 TLS 下载，看是否复现 bad mac。

    python 测试/diag_socks5_tls.py [url] [字节数]

如果这里正常 → 问题在 TUN/sing-box 层（路由、sniff、direct 出站回环）；
如果这里也报 SSL: DECRYPTION_FAILED_OR_BAD_RECORD_MAC → 问题在我们的代理转发。
"""
from __future__ import annotations

import socket
import ssl
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

PORT = 17920


def main() -> int:
    url = sys.argv[1] if len(sys.argv) > 1 else \
        "https://hf-mirror.com/openai-community/gpt2/resolve/main/pytorch_model.bin"
    want = int(sys.argv[2]) if len(sys.argv) > 2 else 8_000_000

    from multilink.core.proxy import Aggregator, LinkRuntime, RuleSet
    agg = Aggregator(host="127.0.0.1", port=PORT, links=[
        LinkRuntime(id=1, identity="a|any", name="A", local_ip="")])
    agg.rules = RuleSet({}, [])
    agg._log = lambda m: print("[agg]", m, flush=True)
    agg.links[0].role = "aggregate"
    agg.links[0].share = 100.0
    ok, err = agg.start()
    if not ok:
        print("启动聚合失败:", err)
        return 2
    print(f"聚合已启动 127.0.0.1:{PORT}", flush=True)

    host = "hf-mirror.com"
    # 1) SOCKS5 握手（与 sing-box 完全一样的字节序列）
    s = socket.create_connection(("127.0.0.1", PORT), timeout=10)
    s.sendall(b"\x05\x01\x00")
    print("greet:", s.recv(2))
    s.sendall(b"\x05\x01\x00\x03" + bytes([len(host)]) + host.encode() + (443).to_bytes(2, "big"))
    rep = s.recv(10)
    print("connect reply:", rep[:4])

    # 2) TLS 握手 + 下载
    ctx = ssl.create_default_context()
    tls = ctx.wrap_socket(s, server_hostname=host)
    print("TLS:", tls.version(), tls.cipher()[0])

    path = "/openai-community/gpt2/resolve/main/pytorch_model.bin"
    tls.sendall((f"GET {path} HTTP/1.1\r\nHost: {host}\r\n"
                 "User-Agent: diag\r\nAccept: */*\r\nConnection: close\r\n\r\n").encode())
    got = 0
    t0 = time.time()
    err_msg = ""
    try:
        while got < want:
            chunk = tls.recv(65536)
            if not chunk:
                break
            got += len(chunk)
    except ssl.SSLError as exc:
        err_msg = f"SSLError: {exc}"
    except OSError as exc:
        err_msg = f"OSError: {exc}"
    finally:
        try:
            tls.close()
        except OSError:
            pass
    el = max(0.01, time.time() - t0)
    print(f"下载 {got/1e6:.2f} MB，用时 {el:.1f}s，{got/el/1e6:.2f} MB/s")
    print("SSL/连接错误:", err_msg or "无")
    agg.stop()
    return 0 if not err_msg and got > 1_000_000 else 1


if __name__ == "__main__":
    sys.exit(main())

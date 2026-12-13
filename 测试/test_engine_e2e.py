"""端到端测试（真实流量 / 不跳过自检 / 测后清理）。

覆盖：
  T02 代理模式经浏览器路径访问外网（这里用 curl 等价）
  T03 多连接并发时链路连接数 > 0
  T08 端口占用时启动给出可读错误
  T09 启动自检失败 → 8 秒内失败并回滚
  T17 单链路启动需显式确认
  T22 系统代理模式退出后还原 WinINET
  QA-1 不使用 skip_selfcheck 等跳过参数
  QA-4 finally 强制清理：停聚合、还原系统代理、释放端口

运行：python 测试/test_engine_e2e.py
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from multilink.core import net                                     # noqa: E402
from multilink.core.config import Config                           # noqa: E402
from multilink.core.engine import Engine                          # noqa: E402

PORT = 17899


def wait_scan(engine: Engine, timeout: float = 12.0) -> None:
    end = time.time() + timeout
    while time.time() < end:
        if not engine._scanning and engine.links():
            return
        time.sleep(0.2)
    raise AssertionError("网卡扫描超时")


def http_via_proxy(port: int, url: str = "http://www.baidu.com/",
                   timeout: float = 12.0) -> int:
    host_part = url.split("//", 1)[1].split("/")[0]
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as s:
        s.sendall(f"GET {url} HTTP/1.1\r\nHost: {host_part}\r\n"
                  "User-Agent: MultiLinkTest/1.0\r\nConnection: close\r\n\r\n".encode())
        data = s.recv(4096)
    line = data.split(b"\r\n", 1)[0].decode("latin-1", "ignore")
    parts = line.split()
    return int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0


class E2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="multilink_test_")
        cls.cfg = Config(Path(cls.tmp) / "config.json")
        cls.cfg.set("port", PORT)
        # 显式指定代理模式：v1.4.6 起默认是网卡模式，
        # 且机器上若跑着 clash-verge 等软件会被冲突检测正确阻断（非本测试目标）
        cls.cfg.set("mode", "proxy")
        cls.cfg.set("settings.close_confirm", False)
        cls.orig_proxy = net_proxy_state()
        cls.engine = Engine(cls.cfg)
        cls.engine.scan()
        wait_scan(cls.engine)
        cls.physical = [l for l in cls.engine.links() if l["state"] != "down"]
        assert cls.physical, "本机没有可用物理网卡，端到端测试无法进行"
        cls.link = cls.physical[0]

    @classmethod
    def tearDownClass(cls):
        try:
            cls.engine.stop()
            cls.engine.shutdown()
        finally:
            restore_env(cls.orig_proxy)
            import shutil
            shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        # 每个用例前复位为单链路选择，保证可重复
        for link in self.engine.links():
            self.engine.set_role(link["identity"],
                                 "aggregate" if link["identity"] == self.link["identity"]
                                 else "unused")

    def test_T17_single_link_requires_confirm(self):
        ok, err = self.engine.start()
        self.assertFalse(ok, "单链路未确认时不应启动")
        self.assertIn("1 条链路", err)

    def test_T08_port_in_use_readable(self):
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.bind(("127.0.0.1", PORT))
        blocker.listen(1)
        try:
            ok, err = self.engine.start(allow_single=True)
            self.assertFalse(ok)
            self.assertIn("占用", err)
        finally:
            blocker.close()

    def test_T02_T03_real_traffic(self):
        ok, err = self.engine.start(allow_single=True)
        self.assertTrue(ok, f"启动失败：{err}")
        try:
            code = http_via_proxy(PORT)
            self.assertEqual(code, 200, "经代理访问外网失败")
            # 保活连接：验证连接表、进程归属与出口链路
            s = socket.create_connection(("127.0.0.1", PORT), timeout=12)
            s.sendall(b"GET http://www.baidu.com/ HTTP/1.1\r\nHost: www.baidu.com\r\n"
                      b"User-Agent: MultiLinkTest/1.0\r\nConnection: keep-alive\r\n\r\n")
            head = s.recv(2048)
            self.assertIn(b"200", head.split(b"\r\n")[0])
            time.sleep(1.3)
            snap = self.engine.snapshot()
            self.assertGreater(snap["conn_count"], 0, "连接表为空")
            # 用**累计字节**判断是否真转发：total_in 是瞬时速率，
            # 单次 keep-alive 请求结束后采样窗口可能刚好为 0（旧断言会假红）
            got_bytes = sum(l["bytes_in"] + l["bytes_out"] for l in snap["links"])
            self.assertGreater(got_bytes, 0, f"链路累计字节为 0：{[ (l['name'], l['bytes_in']) for l in snap['links'] ]}")
            used = [l for l in snap["links"] if l["bytes_in"] > 0]
            self.assertTrue(used, "没有任何链路记录到字节")
            conns = snap["conns"]
            self.assertTrue(all(c["link"] != "直连" for c in conns),
                            "聚合中的连接不应走直连")
            self.assertTrue(any(c["process"] for c in conns), "未识别出连接归属进程")
            # 不比较 total_in 与 rate_in 的数值：两者口径不同（汇总速率 vs 本周期字节），
            # 采样时刻不同步时会假红。只验证"确实有链路在转发"
            self.assertTrue(any(l["rate_in"] > 0 or l["bytes_in"] > 0 for l in snap["links"]),
                            "所有链路都没有速率/字节")
            s.close()
        finally:
            self.engine.stop()
        self.assertFalse(net.port_in_use("127.0.0.1", PORT), "停止后端口未释放")

    def test_T09_selfcheck_failure_rolls_back(self):
        # 用一个不可路由的本机地址伪装链路，自检必然失败，必须在 8 秒内失败回滚
        link = self.engine._link_map.get(self.link["identity"])
        real_ip = link.local_ip
        link.local_ip = "192.0.2.123"          # TEST-NET-1，不可达
        try:
            t0 = time.time()
            ok, err = self.engine.start(allow_single=True)
            elapsed = time.time() - t0
            self.assertFalse(ok, "自检失败仍启动成功")
            self.assertLess(elapsed, 9.5, f"回滚耗时 {elapsed:.1f}s 超过 8 秒量级")
            self.assertFalse(net.port_in_use("127.0.0.1", PORT), "失败后端口未释放")
            self.assertIn("自检", err)
        finally:
            link.local_ip = real_ip
            self.engine.stop()

    def test_T22_system_proxy_restore(self):
        ok, err = self.engine.set_mode("system")
        self.assertTrue(ok, err)
        try:
            ok, err = self.engine.start(allow_single=True)
            self.assertTrue(ok, f"系统代理模式启动失败：{err}")
            st = net_proxy_state()
            self.assertEqual(int(st.get("ProxyEnable", 0)), 1)
            self.assertIn(f":{PORT}", str(st.get("ProxyServer", "")))
        finally:
            self.engine.stop()
        after = net_proxy_state()
        self.assertEqual(int(after.get("ProxyEnable", 0)),
                         int(self.orig_proxy.get("ProxyEnable", 0)))
        self.assertEqual(str(after.get("ProxyServer", "")),
                         str(self.orig_proxy.get("ProxyServer", "")))


def net_proxy_state() -> dict:
    from multilink.core.systemproxy import read_current
    return read_current()


def restore_env(orig: dict) -> None:
    import winreg
    from multilink.core.systemproxy import KEY_PATH, _notify
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, KEY_PATH, 0, winreg.KEY_WRITE) as k:
        for name in ("ProxyEnable", "ProxyServer", "ProxyOverride", "AutoConfigURL"):
            val = orig.get(name)
            if val is None:
                try:
                    winreg.DeleteValue(k, name)
                except FileNotFoundError:
                    pass
            else:
                kind = winreg.REG_DWORD if isinstance(val, int) else winreg.REG_SZ
                winreg.SetValueEx(k, name, 0, kind, val)
    _notify()


if __name__ == "__main__":
    unittest.main(verbosity=2)

"""熔断语义回归（BUG-27）：目标不可达 ≠ 链路故障。

用户实测：Steam 下载时 `2.22.114.151:443` 在**两条链路**上都超时，
旧逻辑把每条链路的 3 次失败都算成链路故障 → 双链路轮流熔断 60 秒
→ 卡片显示"熔断倒计时"、变单网卡、总速率 0、反复弹"去体检"。

新判据：
1. 同一目标被 ≥2 条链路判定失败 → 目标不可达，不计入任何链路的失败计数；
2. 单条链路熔断需「失败 ≥5 次」且「涉及 ≥2 个不同目标」；
3. 只在一个目标上反复失败 → 不熔断（这只是那个目标连不上）。
"""
import socket
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from multilink.core import proxy as P                  # noqa: E402
from multilink.core.proxy import Aggregator, LinkRuntime, RuleSet   # noqa: E402


def make_link(idx: int, name: str) -> LinkRuntime:
    return LinkRuntime(id=idx, identity=f"lo|127.0.0.1#{idx}", name=name,
                       local_ip="127.0.0.1", role="aggregate", share=50,
                       speed_mbps=1000)


class BreakerSemanticsTest(unittest.TestCase):
    def setUp(self):
        self.l1 = make_link(1, "以太网")
        self.l2 = make_link(2, "WLAN")
        self.agg = Aggregator("127.0.0.1", 17880, [self.l1, self.l2],
                              RuleSet([], []), log=lambda *_: None)

    def tearDown(self):
        self.agg.stop()

    # ---------------- 目标不可达：不得熔断任何链路 ----------------
    def test_same_dead_target_on_both_links_does_not_break(self):
        target = "2.22.114.151:443"          # Steam CDN，用户实测不可达
        for _ in range(8):
            self.agg.record_failure(self.l1, "TimeoutError", target=target)
            self.agg.record_failure(self.l2, "TimeoutError", target=target)
        self.assertEqual(self.l1.state, "ok", "以太网被目标不可达误熔断")
        self.assertEqual(self.l2.state, "ok", "WLAN 被目标不可达误熔断")
        self.assertEqual(self.l1.fail_count, 0)
        self.assertEqual(self.l2.fail_count, 0)
        self.assertGreater(self.l1.fail_total, 0, "失败总数仍应统计（用于诊断）")

    def test_single_target_repeated_failures_do_not_break(self):
        """只有一条链路在跑时：单目标反复失败也不熔断（目标问题）。"""
        for _ in range(12):
            self.agg.record_failure(self.l1, "TimeoutError", target="1.2.3.4:443")
        self.assertEqual(self.l1.state, "ok",
                         "单目标失败被误判为链路故障（会直接把链路摘掉）")

    # ---------------- 真链路故障：必须熔断 ----------------
    def test_multi_target_failures_break_link(self):
        for i in range(P.BREAKER_FAILS):
            self.agg.record_failure(self.l1, "TimeoutError",
                                    target=f"10.0.0.{i}:443")
        self.assertEqual(self.l1.state, "breaker", "多目标连续失败应熔断")
        self.assertGreater(self.l1.breaker_until, time.time())

    def test_breaker_not_applied_to_healthy_peer(self):
        for i in range(P.BREAKER_FAILS):
            self.agg.record_failure(self.l1, "TimeoutError", target=f"10.0.0.{i}:443")
        self.assertEqual(self.l2.state, "ok", "另一条健康链路不应受影响")

    def test_success_resets_counter(self):
        for i in range(P.BREAKER_FAILS - 1):
            self.agg.record_failure(self.l1, "TimeoutError", target=f"10.0.0.{i}:443")
        self.agg.record_success(self.l1, 30.0)
        self.assertEqual(self.l1.fail_count, 0)
        self.assertEqual(self.l1.state, "ok")

    # ---------------- 熔断准入：熔断链路不参与选路 ----------------
    def test_broken_link_not_selected(self):
        self.l2.state = "breaker"
        self.l2.breaker_until = time.time() + 60
        picked = {self.agg.pick_link("", "x").id for _ in range(20)}
        self.assertEqual(picked, {1}, "熔断链路仍在被选路")

    # ---------------- 窗口过期：旧失败不应参与判定 ----------------
    def test_fail_events_window_expires(self):
        self.agg.record_failure(self.l1, "TimeoutError", target="9.9.9.9:443")
        # 手工把事件时间推到窗口外
        with self.agg._lock:
            self.agg._fail_events.clear()
        for i in range(P.BREAKER_FAILS):
            self.agg.record_failure(self.l1, "TimeoutError", target=f"10.1.0.{i}:443")
        self.assertEqual(self.l1.state, "breaker")


class BreakerRealNetworkTest(unittest.TestCase):
    """真实代理链路上的熔断行为：连不上的目标要把请求失败掉，但不能熔断链路。"""

    @classmethod
    def setUpClass(cls):
        cls.l1 = make_link(1, "真实链路")
        cls.port = 17881
        cls.agg = Aggregator("127.0.0.1", cls.port, [cls.l1], RuleSet([], []))
        ok, err = cls.agg.start()
        if not ok:
            raise unittest.SkipTest(f"代理启动失败：{err}")
        time.sleep(0.2)

    @classmethod
    def tearDownClass(cls):
        cls.agg.stop()

    def test_dead_target_fails_request_without_breaking(self):
        for _ in range(4):
            s = socket.create_connection(("127.0.0.1", self.port), timeout=8)
            s.sendall(b"GET http://127.0.0.1:1/ HTTP/1.1\r\n"
                      b"Host: 127.0.0.1:1\r\nConnection: close\r\n\r\n")
            try:
                data = s.recv(512)
                self.assertIn(b"502", data.split(b"\r\n")[0],
                              "不可达目标应返回 502 而不是挂起")
            finally:
                s.close()
            time.sleep(0.2)
        self.assertEqual(self.l1.state, "ok",
                         "真实请求失败把链路熔断了（用户看到的倒计时就是这样来的）")


if __name__ == "__main__":
    unittest.main(verbosity=2)

"""单实例互斥（v1.8.1）：管理员实例与普通实例必须互相看得见。

背景（用户实测）：一个以管理员启动、一个普通启动 → 两个窗口并存。
根因：QLocalServer 命名管道在跨完整性级别时连不上，旧逻辑把"连不上"当"没有实例"
→ removeServer 抢锁。现改为 Win32 互斥体，句柄随进程退出自动释放。

    python 测试/test_single_instance.py
"""
from __future__ import annotations

import ctypes
import os
import sys
import unittest
from ctypes import wintypes
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from multilink import app                                    # noqa: E402


class MutexSemanticsTest(unittest.TestCase):
    """用**测试专用**互斥体名，避免与正在运行的正式实例互相干扰。

    踩过的坑：直接用生产名跑测试，只要用户开着软件，首个用例就拿不到句柄 →
    3 项假红。测试必须与环境隔离。
    """

    def setUp(self):
        self._orig_name = app._MUTEX_NAME
        app._MUTEX_NAME = f"Local\\yzMultiLink-selftest-{os.getpid()}"
        # 释放上一个用例可能留下的句柄，保证从"无实例"开始
        from ctypes import wintypes as _w
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CloseHandle.argtypes = [_w.HANDLE]
        if app._mutex_handle:
            try:
                k32.CloseHandle(app._mutex_handle)
            except Exception:                                # noqa: BLE001
                pass
        app._mutex_handle = None

    def tearDown(self):
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        if app._mutex_handle:
            try:
                k32.CloseHandle(app._mutex_handle)
            except Exception:                                # noqa: BLE001
                pass
        app._mutex_handle = None
        app._MUTEX_NAME = self._orig_name

    def test_first_acquire_true(self):
        self.assertTrue(app._acquire_global_mutex(), "首个实例应拿到互斥体")

    def test_second_acquire_false(self):
        """同名互斥体已存在 → 必须判为"已有实例"（这是修跨权限并存的核心）。"""
        self.assertTrue(app._acquire_global_mutex())
        self.assertFalse(app._acquire_global_mutex(), "第二个实例必须被拒绝")

    def test_release_allows_restart(self):
        """进程退出（句柄关闭）后必须能重新启动，不留死锁。"""
        self.assertTrue(app._acquire_global_mutex())
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle(app._mutex_handle)
        app._mutex_handle = None
        self.assertTrue(app._acquire_global_mutex(), "关闭句柄后应能重新获取")

    def test_mutex_name_is_local_session(self):
        """生产名用 Local\\ 前缀：UAC 提权不换 session，跨权限也能互相看见。"""
        self.assertTrue(self._orig_name.startswith("Local\\"),
                        f"互斥体名应为 Local\\ 前缀，实际 {self._orig_name}")


class ProcessFallbackTest(unittest.TestCase):
    def test_source_mode_does_not_scan_processes(self):
        """源码运行时 exe 名是 python.exe，不能启用进程名兜底（会误伤其它脚本）。"""
        self.assertFalse(getattr(sys, "frozen", False))
        self.assertFalse(app._other_instance_running(), "源码模式必须返回 False")


if __name__ == "__main__":
    unittest.main(verbosity=2)

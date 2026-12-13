#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""日志隔离契约测试：确保跑单测绝不污染生产文件（永不复发）。

本文件自检「隔离机制本身」：
- 测试环境下 runtime_paths.is_test_mode() 必须为 True；
- path_for(生产路径) 必须返回临时目录路径，绝不返回原生产路径；
- 已是临时目录的路径原样返回（测试自行 patch 的场景不二次改写）；
- 真实调用业务 log() 后，生产 run.log 的 (size, mtime_ns) 不变。

conftest.py 在 pytest 会话开始就设了 BISTRO_TEST_MODE=1；unittest discover
则由 test_bot_engine.setUpModule 设置。这里再做模块级兜底，保证单独跑本文件也生效。
"""

import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

os.environ["BISTRO_TEST_MODE"] = "1"

from core import runtime_paths  # noqa: E402
from core import bot_engine  # noqa: E402


class TestLogIsolation(unittest.TestCase):
    def setUp(self):
        runtime_paths.reset_for_tests()

    def test_test_mode_detected(self):
        self.assertTrue(runtime_paths.is_test_mode())

    def test_prod_log_redirected_to_tmp(self):
        real = os.path.join(ROOT, "run.log")
        got = runtime_paths.path_for(real)
        self.assertNotEqual(got, real, "测试模式绝不能返回生产路径")
        self.assertTrue(os.path.isabs(got))

    def test_prod_config_paths_redirected(self):
        for real in (
            os.path.join(ROOT, "data", "learned_fixes.json"),
            os.path.join(ROOT, "data", "click_calibration.json"),
            os.path.join(ROOT, "ending_progress.json"),
        ):
            self.assertNotEqual(runtime_paths.path_for(real), real)

    def test_existing_tmp_path_untouched(self):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "click_calibration.json")
            self.assertEqual(runtime_paths.path_for(p), p)

    def test_business_log_does_not_touch_prod_run_log(self):
        prod = os.path.join(ROOT, "run.log")
        if not os.path.exists(prod):
            self.skipTest("生产 run.log 不存在（已重置）")
        before = os.stat(prod)
        before_key = (before.st_size, before.st_mtime_ns)
        # 真实调用业务日志 20 次（合成数据）——绝不能落到生产
        for i in range(20):
            bot_engine.log("ISOLATION_TEST_FAKE_DATA_%d" % i)
        after = os.stat(prod)
        after_key = (after.st_size, after.st_mtime_ns)
        self.assertEqual(after_key, before_key, "业务 log() 污染了生产 run.log")

    def test_redirected_log_file_actually_written(self):
        # 正向确认：合成数据确实写进了隔离临时文件（隔离有效而非日志被吞）
        target = runtime_paths.path_for(os.path.join(ROOT, "run.log"))
        if os.path.exists(target):
            os.remove(target)
        bot_engine.log("ISOLATION_PROOF_LINE")
        self.assertTrue(os.path.exists(target), "隔离文件应存在")
        with open(target, encoding="utf-8") as f:
            self.assertIn("ISOLATION_PROOF_LINE", f.read())


if __name__ == "__main__":
    unittest.main(verbosity=2)

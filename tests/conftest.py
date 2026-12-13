#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""pytest 全局闸门：测试进程绝不允许写任何生产文件。

这是「测试/生产硬隔离」的第二层（第一层在 core/runtime_paths.py）：
- 设 BISTRO_TEST_MODE=1 → 所有经 path_for() 的生产写入自动重定向到临时目录；
- autouse fixture 再兜底断言生产 run.log 的 mtime/size 在整个测试会话中不变。

即使将来新增测试文件忘了做隔离，本 conftest 也会被 pytest 自动加载，
env 变量在收集用例前就生效，业务 log() 第一帧就会走临时路径。
"""

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# 必须在任何业务模块写入发生前设置（conftest 导入时机最早）
os.environ["BISTRO_TEST_MODE"] = "1"

from core import runtime_paths  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def _isolate_production_files():
    """会话级兜底：生产 run.log 的 (size, mtime_ns) 必须全程不变。"""
    run_log = os.path.join(ROOT, "run.log")
    before = None
    if os.path.exists(run_log):
        st = os.stat(run_log)
        before = (st.st_size, st.st_mtime_ns)
    yield
    if before is None:
        return
    st = os.stat(run_log)
    after = (st.st_size, st.st_mtime_ns)
    assert after == before, (
        "单测污染了生产 run.log！before=%s after=%s" % (before, after)
    )

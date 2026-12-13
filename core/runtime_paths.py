#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生产文件写入的**唯一闸门**：测试环境自动重定向到临时目录。

背景（实机事故）：
    单测直接调用业务 log() / save_fixes() 等，把合成数据写进了生产 run.log，
    复盘实机现场时真假混杂（如「point_screen==point_ref / 三杯=[1,5,5] / 36 上限41」）。
    旧防线只在个别测试类里手动改 bot_engine.BASE_DIR，新增测试类或换运行方式即失效。

设计原则（两层硬隔离，永不复发）：
    1. 本模块在**每个生产文件写入点**被调用（log/diag/self_heal/vision/endings_data）。
       只要检测到测试环境，path_for() 返回的永远不是生产路径，而是进程级临时目录。
    2. 测试框架层（tests/conftest.py + setUpModule）再设 BISTRO_TEST_MODE=1 兜底，
       即使将来新增测试忘了做任何隔离，也会命中这里的环境检测。

测试环境检测（任一命中即为测试）：
    - 环境变量 BISTRO_TEST_MODE=1
    - PYTEST_CURRENT_TEST 存在（pytest）
    - unittest / pytest 在 sys.modules 且当前进程由测试 runner 启动
    生产进程（PukeyTrainer.exe / python PukeyTrainer.py）都不满足，写回真实路径。
"""

import os
import sys
import tempfile
from typing import Optional

# 进程级一次性临时目录（测试模式下懒创建，所有生产文件写这里）
_TMP_ROOT: Optional[str] = None


def is_test_mode() -> bool:
    """是否处于测试环境。生产运行必须为 False。"""
    if os.environ.get("BISTRO_TEST_MODE") == "1":
        return True
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return True
    # pytest/unittest 可能只被 import 但并非 runner（如业务代码误 import unittest），
    # 因此再加「主程序是测试 runner」判定，避免生产误判。
    mods = sys.modules
    if "pytest" in mods and _is_test_runner():
        return True
    if "unittest" in mods and _is_test_runner():
        return True
    return False


def _is_test_runner() -> bool:
    argv0 = os.path.basename(sys.argv[0] or "").lower()
    if "pytest" in argv0 or "unittest" in argv0:
        return True
    # python -m unittest / python -m pytest
    if len(sys.argv) >= 2 and sys.argv[1] in ("unittest", "pytest"):
        return True
    # 测试文件作为脚本直接运行
    if "test_" in argv0:
        return True
    return False


def test_tmp_dir() -> str:
    """测试模式下所有生产文件的统一落盘根目录（单例、进程内稳定）。"""
    global _TMP_ROOT
    if _TMP_ROOT is None:
        _TMP_ROOT = tempfile.mkdtemp(prefix="bistro_test_isolated_")
    return _TMP_ROOT


def path_for(real_path: str) -> str:
    """把生产路径按环境改写：生产原样返回；测试重定向到临时目录同名文件。

    保留原文件名，便于排查时知道原本要写哪个文件。
    **已在临时目录下的路径原样返回**——测试常自行 patch 到 tmp 目录（本就安全），
    二次重定向会让它读不到自己写的文件。只拦真正的生产路径。
    """
    if not is_test_mode():
        return real_path
    try:
        abs_path = os.path.abspath(real_path)
        tmp_root = os.path.abspath(tempfile.gettempdir())
        if os.path.commonpath([abs_path, tmp_root]) == tmp_root:
            return real_path  # 测试自有临时路径，不二次改写
    except (ValueError, OSError):
        pass
    name = os.path.basename(real_path)
    # 同名但加前缀，避免不同子目录的同名文件互相覆盖（如两个 run.log）
    parent = os.path.basename(os.path.dirname(real_path))
    safe = ("%s__%s" % (parent, name)).strip("_") if parent else name
    return os.path.join(test_tmp_dir(), safe)


def reset_for_tests() -> str:
    """测试框架的显式入口：强制进入测试模式并返回临时目录（便于断言）。"""
    os.environ["BISTRO_TEST_MODE"] = "1"
    return test_tmp_dir()

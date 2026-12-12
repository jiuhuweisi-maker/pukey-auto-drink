#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""兼容入口：保留原有 CLI 调用方式，内部委托给 core.bot_engine 与 core.vision。"""

from core.bot_engine import *  # noqa: F401,F403
from core.vision import *  # noqa: F401,F403
from core.bot_engine import log, main


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("已手动停止。")

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""《酒鬼女神的酒诡》核心模块包。"""

from core.endings_data import (
    ENDINGS_GUIDE,
    RECOMMEND_INDEX,
    RECOMMENDED_ORDER,
    STAGE_META,
    STRATEGY_LABELS,
    STRATEGY_SHORT_TAGS,
    count_unlocked,
    get_app_data_dir,
    get_ending_keys,
    load_ending_progress,
    next_recommended,
    save_ending_progress,
)

__all__ = [
    "ENDINGS_GUIDE",
    "RECOMMEND_INDEX",
    "RECOMMENDED_ORDER",
    "STAGE_META",
    "STRATEGY_LABELS",
    "STRATEGY_SHORT_TAGS",
    "count_unlocked",
    "get_app_data_dir",
    "get_ending_keys",
    "load_ending_progress",
    "next_recommended",
    "save_ending_progress",
]

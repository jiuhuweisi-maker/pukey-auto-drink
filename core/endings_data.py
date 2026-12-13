#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""全 11 结局配置字典与本地解锁进度读写。"""

import json
import os
import sys
from typing import Dict, List, Optional, Tuple


def get_app_data_dir() -> str:
    """返回可写持久化数据目录（兼容 PyInstaller 打包与源码运行）。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


PROGRESS_FILE = os.path.join(get_app_data_dir(), "ending_progress.json")

ENDINGS_GUIDE: Dict[str, dict] = {
    "00_free_mode": {
        "title": "00. 自由模式（常规核爆推图）",
        "mode": "super_win",
        "auto_toggles": {3: False},
        "steps": [
            "1. 默认采用【超醉核爆胜】策略，优先攒祝福+双杯双饮/呕吐之吻",
            "2. 遇到「是否跳过过场？」时默认暂停，防止误跳过未看过的剧情",
            "3. 可在上方下拉框切换任意 11 结局专属攻略路线"
        ],
        "highlight_words": [],
    },
    "01_eternal_fall": {
        "title": "01. 永劫沉沦 (成就#05)",
        "mode": "fast_lose",
        "auto_toggles": {3: False, 4: False},
        "steps": [
            "1. 确保剩余蜡烛(LP)为 0（新存档 Lv.1~2 默认 0 蜡烛）",
            "2. 开启 Num 1 代打，脚本会自动专挑高度酒喝爆",
            "3. 输掉任意一局即触发结局"
        ],
        "highlight_words": [],
    },
    "02_intoxicated_by_you": {
        "title": "02. 为你沉醉 (成就#06)",
        "mode": "super_win",
        "auto_toggles": {3: False},
        "steps": [
            "1. 推到主线等级 3 或 4，以【超醉】(超上限+10) 赢下梵",
            "2. 回酒吧调查吧台后门进入【里间】",
            "3. 选择「继续留在这里」，累计满 3 次触发（跨周目保留）"
        ],
        "highlight_words": ["继续留在这里"],
    },
    "03_see_stars_again": {
        "title": "03. 重见繁星 (成就#07)",
        "mode": "normal_win",
        "auto_toggles": {3: False},
        "steps": [
            "1. 赢满等级 3 的 3 场对局，拿到白银+黄金双钥匙",
            "2. ★注意：本局不要买齐 3 阶厕所【受诅咒之魂】",
            "3. 钥匙分歧对话时，点击「想开门」"
        ],
        "highlight_words": ["想开门"],
    },
    "04_hell_in_heart": {
        "title": "04. 心生地狱 (成就#08)",
        "mode": "fast_lose",
        "auto_toggles": {3: False, 4: False},
        "steps": [
            "1. 需角色 Lv.10+（拥有 3 根蜡烛）",
            "2. 先输 3 局，分 3 次去厕所镜子花 10 币买齐「受诅咒之魂 I→II→III」",
            "3. 切回【稳健普通胜】打完等级 3 拿双钥匙 -> 选「想开门」"
        ],
        "highlight_words": ["想开门"],
    },
    "05_sweetheart_dead": {
        "title": "05. 甜心已死 (成就#09)",
        "mode": "super_lose",
        "auto_toggles": {3: False, 4: False},
        "steps": [
            "1. 需角色 Lv.3+ 且身上有蜡烛（建议趁初始上限低时刷）",
            "2. 让梵以【超醉】(超过你上限+10) 将你灌倒落败",
            "3. 醒来在【厕所】，走楼梯回吧台时概率摔死触发(约50%)"
        ],
        "highlight_words": [],
    },
    "06_self_blasphemy": {
        "title": "06. 自我亵渎 (成就#10)",
        "mode": "spam_calm",
        "auto_toggles": {3: False, 4: True},
        "steps": [
            "★ 警告：会永久削减上限，建议留到最后打！且勿升级【冷静】",
            "1. 已自动开启 Num 4(永不超限)，留着 Lv.1「冷静」狂用",
            "2. 将自身醉酒上限削减到 <= 0 后，再进入选杯即触发"
        ],
        "highlight_words": [],
    },
    "07_pandoras_box": {
        "title": "07. 潘多拉魔盒 (成就#11)",
        "mode": "super_win",
        "auto_toggles": {3: False},
        "steps": [
            "主线内严格按 ①→②→③ 顺序调查 3 幅画（跨周目保留）：",
            "① 等级 3/4 超醉胜梵 -> 进吧台后门【里间】看第 1 幅画",
            "② 前往【厕所】调查第 2 幅画（赢后或输一局进均可）",
            "③ 赢局后在【酒吧大厅】盔甲旁调查第 3 幅画并确认"
        ],
        "highlight_words": [],
    },
    "08_frozen_hell": {
        "title": "08. 极寒冰狱 (成就#12)",
        "mode": "normal_win",
        "auto_toggles": {3: False},
        "steps": [
            "1. 等级 3 赢满 3 场拿回白银+黄金双钥匙",
            "2. 路线分歧时选择「想封闭地狱」",
            "3. 若持有女神碎片，后续选「畏惧现实的痛苦」触发"
        ],
        "highlight_words": ["想封闭地狱", "畏惧现实的痛苦"],
    },
    "09_goddess_return": {
        "title": "09. 女神重临 [真结局] (成就#13)",
        "mode": "super_win",
        "auto_toggles": {2: True, 3: False},
        "steps": [
            "1. 集齐 3 钥匙(白银+黄金+女神碎片) -> 选「想封闭地狱」",
            "2. 抉择选「吞下现实的痛苦」进等级 4，赢满 3 场终局对决",
            "3. 终局二选一：喝【左边酒杯】「封闭地狱」"
        ],
        "highlight_words": ["想封闭地狱", "吞下现实的痛苦", "封闭地狱"],
    },
    "10_paradise_lost": {
        "title": "10. 失乐园 (成就#14)",
        "mode": "super_win",
        "auto_toggles": {2: True, 3: False},
        "steps": [
            "1. 与真结局 09 相同，打通等级 4 全部 3 场终局对决",
            "2. 终局二选一：喝【右边酒杯】「继续干杯」",
            "3. 通关后将解锁标题画面「地狱的 99 场对决」"
        ],
        "highlight_words": ["继续干杯"],
    },
    "11_toast_to_hell": {
        "title": "11. 为地狱干杯 (99层挑战结局)",
        "mode": "farm",
        "auto_toggles": {3: True, 4: True, 5: True},
        "steps": [
            "1. 从标题画面进入「地狱的 99 场对决」",
            "2. 已自动开启永不超限 + 3倍速，按 Num 7 可无限加币",
            "3. 局内花 800 硬币直接跳 +10 轮，速通第 99 轮触发"
        ],
        "highlight_words": [],
    },
}


def get_ending_keys() -> List[str]:
    """返回全部 11 个正式结局的有序 Key 列表（不含 00_free_mode）。"""
    return [k for k in ENDINGS_GUIDE.keys() if k != "00_free_mode"]


# ---------------------------------------------------------------------------
# 6 套结局专属策略 + 三阶段推荐攻略顺序（不改动 ENDINGS_GUIDE 既有字段）
# ---------------------------------------------------------------------------
STRATEGY_LABELS = {
    "steady_win": "稳健普通胜",
    "super_nuke": "超醉核爆胜",
    "fast_lose": "速刷战败",
    "self_bomb": "自爆灌穿(甜心已死)",
    "spam_calm": "狂用冷静(自我亵渎)",
    "grind": "刷级/刷魂",
}

# 下拉框里的简短策略标签（如 [自爆灌穿] / [狂用冷静] / [超醉核爆]）
STRATEGY_SHORT_TAGS = {
    "steady_win": "稳健",
    "super_nuke": "超醉核爆",
    "fast_lose": "速刷战败",
    "self_bomb": "自爆灌穿",
    "spam_calm": "狂用冷静",
    "grind": "刷级/刷魂",
}

# 每条结局绑定策略 + 局外提示；顺序角标推荐 #1~#11
RECOMMENDED_ORDER: List[dict] = [
    # 阶段一：纯局内机制速收（无需复杂前置，进局即刷）
    {"key": "01_eternal_fall", "strategy": "fast_lose",
     "hint": "需先将蜡烛耗至 0 后正常战败", "stage": 1},
    {"key": "05_sweetheart_dead", "strategy": "self_bomb",
     "hint": "纯局内触发：垫血后一口自灌超醉（>=自身上限+11），防普通死", "stage": 1},
    {"key": "06_self_blasphemy", "strategy": "spam_calm",
     "hint": "纯局内触发：拖回合反复拍「冷静」将自身上限削至 0", "stage": 1},
    # 阶段二：主线收集与剧情分叉连收（开启过场暂停，局外手动交互）
    {"key": "02_intoxicated_by_you", "strategy": "super_nuke",
     "hint": "多次超醉击倒梵，并在战后多次进入「里间」推进", "stage": 2},
    {"key": "03_see_stars_again", "strategy": "steady_win",
     "hint": "推至等级 3 拿回钥匙，结合厕所诅咒之魂收集与关键抉择", "stage": 2},
    {"key": "04_hell_in_heart", "strategy": "fast_lose",
     "hint": "等级 3 钥匙与诅咒之魂节点走负面/战败分支", "stage": 2},
    {"key": "07_pandoras_box", "strategy": "super_nuke",
     "hint": "局外按特定顺序调查「三幅画」解锁隐藏分支", "stage": 2},
    {"key": "08_frozen_hell", "strategy": "steady_win",
     "hint": "围绕「女神碎片」相关收集与抉择分支触发", "stage": 2},
    {"key": "09_goddess_return", "strategy": "super_nuke",
     "hint": "集齐三把钥匙推至终局，手动选择真结局对应酒杯", "stage": 2},
    {"key": "10_paradise_lost", "strategy": "super_nuke",
     "hint": "集齐三把钥匙推至终局，手动改选另一杯酒分叉收割", "stage": 2},
    # 阶段三：终局爬塔收尾
    {"key": "11_toast_to_hell", "strategy": "grind",
     "hint": "99层长线挑战；建议配合左侧「快捷修改」速通", "stage": 3},
]

STAGE_META = {
    1: {"name": "阶段一 · 纯局内机制速收", "sub": "无需复杂前置，进局即刷"},
    2: {"name": "阶段二 · 主线收集与剧情分叉连收", "sub": "开启过场暂停，局外手动交互"},
    3: {"name": "阶段三 · 终局爬塔收尾", "sub": "长线挑战速通"},
}

# key -> {order, strategy, hint, stage} 便于前端按 key 查
RECOMMEND_INDEX: Dict[str, dict] = {}


def _build_recommend_index() -> None:
    for i, item in enumerate(RECOMMENDED_ORDER, start=1):
        RECOMMEND_INDEX[item["key"]] = {
            "order": i,
            "strategy": item["strategy"],
            "strategy_label": STRATEGY_LABELS.get(item["strategy"], item["strategy"]),
            "hint": item["hint"],
            "stage": item["stage"],
        }


_build_recommend_index()


def next_recommended(progress: Dict[str, bool]) -> Optional[str]:
    """返回推荐顺序中第一个未解锁的结局 key；全解锁返回 None。"""
    for item in RECOMMENDED_ORDER:
        if not bool(progress.get(item["key"], False)):
            return item["key"]
    return None


def load_ending_progress(path: str = None) -> Dict[str, bool]:
    """读取本地已解锁结局进度字典。"""
    from core.runtime_paths import path_for as _prod_path

    target = _prod_path(path or PROGRESS_FILE)
    if not os.path.exists(target):
        return {k: False for k in get_ending_keys()}
    try:
        with open(target, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {k: False for k in get_ending_keys()}
        return {k: bool(data.get(k, False)) for k in get_ending_keys()}
    except Exception:
        return {k: False for k in get_ending_keys()}


def save_ending_progress(progress: Dict[str, bool], path: str = None) -> None:
    """原子保存结局解锁进度到本地 JSON。"""
    from core.runtime_paths import path_for as _prod_path

    target = _prod_path(path or PROGRESS_FILE)
    clean = {k: bool(progress.get(k, False)) for k in get_ending_keys()}
    tmp = target + ".tmp"
    os.makedirs(os.path.dirname(os.path.abspath(target)), exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(clean, f, ensure_ascii=False, indent=2)
    os.replace(tmp, target)


def count_unlocked(progress: Dict[str, bool]) -> Tuple[int, int]:
    """返回 (已解锁数量, 总结局数)。"""
    keys = get_ending_keys()
    unlocked = sum(1 for k in keys if progress.get(k, False))
    return unlocked, len(keys)

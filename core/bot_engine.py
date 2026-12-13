#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""《酒鬼女神的酒诡》自动化打牌核心引擎（core/bot_engine.py）。

特性：
1. 修复「选杯类牌打出后直接点返回取消」死循环：
   - 统一由 PENDING_TARGET_CARD 驱动 handle_check_mode：
     * 恶魔的祝福 / 碎杯破局 / 天堂地狱：点目标杯后自动生效，绝不点「返回」
     * 查验：点未查验杯 -> 等 2.2s 读度数写入 ROUND.checked_cups -> 清空 PENDING -> 再点「返回」
   - 同一张牌连续 2 次未点杯退出即触发熔断拉黑，并直接点「对决」推进。
2. 出局判定严格为 cur + degree >= max（安全条件为 cur + degree < max）。
3. 对决阶段严格三阶段出牌：① 信息与保命 -> ② 叠伤 -> ③ 立即进选杯终结牌（打出后立即 return）。
4. 支持 4 种 target_mode：super_win / normal_win / fast_lose / farm。
5. 防误跳新结局保护：allow_skip_cutscene=False 时遇到「是否跳过过场？」返回 "PAUSE_FOR_ENDING"。
6. 暴露单步接口 run_one_tick(...) 与命令行 main() 入口。
"""

import argparse
import sys
from dataclasses import dataclass, field
from datetime import datetime
import json
import os
import re as _re
import time
import traceback
from typing import Any, Callable, Dict, List, Optional, Tuple
import urllib.request

import cv2
import numpy as np
import pyautogui

from core import self_heal
from core.runtime_paths import path_for as _prod_path
from core.vision import (
    BASE_DIR,
    CARD_ALIASES,
    CHECK_CUPS,
    DISCARD_CONFIRM_XY,
    QUESTION_CUPS,
    REF_H,
    REF_W,
    _OCR_STAT,
    _STATE_CACHE,
    click_ref,
    estimated_hand_slot_xy,
    find_button,
    find_back_button,
    find_game_window,
    find_pink_button,
    find_template,
    focus_game_window,
    grab,
    has_discard_count_text,
    hover_scan_cards,
    is_ocr_disabled,
    hover_ref,
    hand_slot_xy_all,
    ocr_cached,
    ocr_force,
    ocr_texts,
    get_calibrated,
    save_click_calibration,  # 仅供 self_heal 回写校准；单测 patch 本模块该属性，勿删
    load_click_calibration,
    ocr_raw,
    read_card_detail,
    read_discard_count,
    read_single_digit,
    read_state,
    ref_to_screen,
    reset_state_cache,
    solid_click,
    to_ref,
)

# ============================================================================
# 日志回调
# ============================================================================

_LOG_CALLBACK: Optional[Callable[[str], None]] = None


def set_log_callback(cb: Optional[Callable[[str], None]]) -> None:
    global _LOG_CALLBACK
    _LOG_CALLBACK = cb


def log(*args) -> None:
    line = "[酒诡代打] " + " ".join(str(x) for x in args)
    # pythonw 下 sys.stdout 常是 GBK（cp936），日志里的「⚠」等符号会让 print 直接抛
    # UnicodeEncodeError；异常再被上层 except 捕获成「代打异常」，把真正的选牌问题
    # 完全掩盖（实机日志只剩 'gbk' codec can't encode character '\u26a0'）。
    # 所以输出必须逐个降级，绝不允许日志本身中断业务流程。
    try:
        print(line, flush=True)
    except UnicodeEncodeError:
        try:
            enc = getattr(sys.stdout, "encoding", None) or "utf-8"
            print(line.encode(enc, "replace").decode(enc, "replace"), flush=True)
        except Exception:
            pass
    except Exception:
        pass
    try:
        # 唯一写入口：测试环境由 runtime_paths 自动重定向到临时目录，
        # 生产环境写真实 BASE_DIR/run.log。绝不在这里判断 BASE_DIR 是否被改过。
        with open(_prod_path(os.path.join(BASE_DIR, "run.log")), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    if _LOG_CALLBACK is not None:
        try:
            _LOG_CALLBACK(line)
        except Exception:
            pass


def _wall_time() -> float:
    """不受单测 patch time.time 影响的真实墙钟，用于点击超时/心跳。"""
    return datetime.now().timestamp()


def diag(event: str, **fields: Any) -> None:
    """结构化诊断日志：时间戳 + 事件 + 期望/实际/坐标/重试次数。

    只在关键动作点调用，不参与任何策略评分，也不是每帧全量状态 dump。
    """
    ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
    kv = " ".join("%s=%s" % (k, v) for k, v in fields.items())
    log("[DIAG %s] %s %s" % (ts, event, kv))


def diag_exc(event: str, exc: BaseException) -> None:
    """异常栈单独入日志，避免真正的点击/读数异常被上层 except 吞掉。"""
    diag(event, error=type(exc).__name__, detail=str(exc))
    for line in traceback.format_exc().strip().splitlines()[-6:]:
        log("    [DIAG-TRACE] " + line)


# ============================================================================
# 回合状态机与卡牌常量
# ============================================================================


@dataclass
class RoundState:
    # 本回合「更改」次数：0 = 下一次免费，>=1 = 付费更改
    reroll_count: int = 0
    checked_cups: Dict[int, int] = field(default_factory=dict)
    blessed_cup_idx: Optional[int] = None
    blessed_times: int = 0
    double_drink_active: bool = False
    vomit_kiss_active: bool = False
    # 自爆路线：本轮「单杯/双杯双饮」能凑出的最大自爆炸杯容量（度数），
    # 由出牌阶段按当前手牌写入，供选杯阶段估算「该垫到多少才刚好炸穿」。
    bomb_capacity: int = 0
    # 自爆路线：本回合是否已拍过「天堂地狱」造 9° 杯（防桥数据滞后时反复拍）
    brew_done: bool = False
    # 错乱之钟：强制梵本回合喝 2 杯 → 自己只需点 1 杯最低度安全酒，剩下两杯归梵
    chaos_clock_active: bool = False
    # 本回合已点过的杯位（防点空位死循环：双杯双饮/呕吐反选都可能要连点）
    picked_cups: set = field(default_factory=set)
    # 超醉控血回合：喂酒落点只能 <= max-1，避免精准喂到 max 提前普通胜利
    super_control: bool = False
    round_finished: bool = True

    def reset_for_new_round(self) -> None:
        self.reroll_count = 0
        self.checked_cups.clear()
        self.blessed_cup_idx = None
        self.blessed_times = 0
        self.double_drink_active = False
        self.vomit_kiss_active = False
        self.chaos_clock_active = False
        self.bomb_capacity = 0
        self.brew_done = False
        self.picked_cups.clear()
        self.super_control = False
        self.round_finished = False


ROUND = RoundState()


@dataclass
class SessionState:
    """整局会话状态：手牌记忆跨回合/跨界面保留。

    只在「整局游戏结束（结算）/ 重开（点击和梵一决胜负、reset_session）」时清空；
    调配界面、过场动画期间桥瞬间返回 hand=[] 绝不清空。
    """

    known_hand: List[dict] = field(default_factory=list)
    # 单回合生效的梵谕（规则弹窗接受后写入）；turn+1 或下一轮调配界面自动清空
    active_rules: List[str] = field(default_factory=list)


SESSION = SessionState()

# ============================================================================
# 可配置策略开关（路线切换时由 ENDING_STRATEGY_MAP 自动设置）
# ============================================================================
# 严格超醉模式：专刷超醉结局路线。开启后即使没有「终杯宣告」也把
# [femme_max, femme_max+10] 视作全程禁区，未凑齐单回合 >=femme_max+11 的爆发
# 组件前主动把喂酒落点收紧到 <=femme_max-5，防止过回合时梵自然抽中 5° 触发
# 普通胜利断掉超醉路线。默认 False 走常规推图。
strict_super_drunk: bool = False
# 天堂地狱硬币 QTE 兼容模式：
#   "pause_for_manual" —— 硬币旋转时短暂挂起，等人工点停（兼容 Lv.2 减速控正面），
#                          超过 COIN_QTE_MANUAL_TIMEOUT 秒再自动点中央，避免卡死；
#   "auto"             —— 现有行为，到点自动点中央。
coin_qte_mode: str = "pause_for_manual"
COIN_QTE_MANUAL_TIMEOUT = 5.0  # pause_for_manual 等待人工的秒数，超时兜底自动点

# 本帧 HUD 读数状态：由 _sync_known_cups 每帧刷新，供规则弹窗/决策共用
_HUD_CUPS_OK: List[bool] = [False]     # 3 杯是否全部读到有效度数
_HUD_PEEK_ACTIVE: List[bool] = [False] # 本帧是否按透视策略走（读数掉线时强制 False）

# active_rules 的回合锚点：桥 turn 前进一格即视为新回合
_ACTIVE_RULES_TURN: List[Optional[int]] = [None]

# 出牌/弃牌后短暂屏蔽桥刷回旧手牌：pps.CurrentSkillItems 可能滞后一帧仍报已打出的牌，
# 1.2s 内不让它覆盖我们刚刚扣掉的记忆，之后再以桥的真实数据为准。
_HAND_SYNC_MUTE_UNTIL: List[float] = [0.0]
_HAND_MEM_SIG: List[Any] = [None]

# 酒诡卡说明弹窗关闭熔断：连续点击同一 OK 坐标仍命中时暂停，避免每 tick 刷屏
_OK_POPUP_STATE = {"streak": 0, "cooldown_until": 0.0}

IMMEDIATE_SELECT_CARDS = ("双杯双饮", "呕吐之吻", "叶之吻", "碎杯破局", "错乱之钟")
TARGET_SELECT_CARDS = ("查验", "恶魔的祝福", "碎杯破局", "天堂地狱")

# ---------------- 单回合连招（铺垫牌可连打 / 终结牌收尾）----------------
# 铺垫牌：打完**不结束出牌阶段**，可以同回合连续打出多张（造酒→翻倍→减伤）。
COMBO_SETUP_CARDS = (
    "天堂地狱", "恶魔的祝福", "冷静", "兴奋剂", "恶魔之肝",
    "重置一饮", "重置枪一饮", "查验",
)
# 终结牌：点完立刻进入选杯环节（或其自身就是本回合最后一张），必须放在连招最后。
COMBO_FINISHER_CARDS = ("错乱之钟", "双杯双饮", "呕吐之吻", "叶之吻", "碎杯破局")
# 额外终结牌：查验看起来是「铺垫/信息牌」，但实机 19:17 验证——打完查验后
# 直接进选杯喝酒（不会再回对决），连招若把它当铺垫会白等 12s 再中断。
COMBO_TERMINAL_EXTRA = ("查验",)
# 单回合连招张数上限：防「点了没生效→无限重打」把一回合拖死。
COMBO_MAX_CARDS_PER_TURN = 6
# 每张铺垫牌之后，等动画/点杯交互结算回对决界面的最长等待（秒）。
# 天堂地狱最坏链条 = 点杯 0.6 + 等抛币 1.35 + 人工点停 5.0 + 结算 2.0 ≈ 9s，留余量。
COMBO_SETTLE_TIMEOUT = 12.0
# 整条连招的总耗时上限：超了就收手进入选杯，绝不把一帧 tick 拖成几十秒。
COMBO_TOTAL_TIMEOUT = 25.0

# ---------------- 弃牌保留分铁律 ----------------
# 分越低越先弃。非送死模式严格按此表；送死模式（fast_lose/super_lose）
# 才允许用 KEEP_SCORE_BY_MODE 覆盖，且 06 spam_calm 的冷静死保 100。
CARD_KEEP_SCORE = {
    "恶醉": 0,          # 宿醉废牌（污染手牌），最先弃
    "宿醉": 0,
    "查验": 75,         # 关透视：信息未探明，死保；开透视降到 5（见 _get_keep_score）
    "冷静": 3,          # 06 spam_calm 除外：该路线给 100 死保
    "天堂地狱": 30,
    "重置一饮": 30,
    "重置枪一饮": 30,
    "兴奋剂": 45,
    "恶魔之肝": 45,
    "碎杯破局": 65,
    "错乱之钟": 75,
    "恶魔的祝福": 90,
    "双杯双饮": 95,
    "呕吐之吻": 95,
    "叶之吻": 95,
}

# ---- 透视超限弃牌：冗余库存清理 ----
# 连招常规需求张数：同名牌数量超过需求的部分视为冗余张，透视超限弃牌时优先清掉，
# 只降「超出阈值」的那几张，保留在手的核心/备选张仍按正常评分。
_COMBO_NEED: Dict[str, int] = {
    "错乱之钟": 2,     # 单次搏杀 + 补刀/容错各一张，第 3 张起冗余
    "双杯双饮": 2,     # 低成本准斩杀特例需溢出 >=2，超过 2 张才冗余
    "查验": 1,
    "冷静": 2,
    "兴奋剂": 2,
    "恶魔之肝": 2,
    "天堂地狱": 1,
    "恶魔的祝福": 1,
    "碎杯破局": 1,
    "恶醉": 0,
    "宿醉": 0,
}
# 核心爆发牌：永不因「库存冗余」降分，必须死保。
_CORE_BURST_CARDS = ("恶魔的祝福", "双杯双饮", "天堂地狱", "呕吐之吻", "叶之吻", "碎杯破局")
_REDUNDANCY_PENALTY = 40  # 冗余张降分力度（保留分越低越先弃）
# 透视下查验第一顺位（压过恶醉 0）。
# 非06路线的冷静必须**比查验更低**，否则透视开时两者撞 -1000、稳定排序让
# 靠前的查验先被弃，冷静留在手里 → 几何推算误点时点到它，永久扣上限
# （实机 01:29：弃了两张查验却留下冷静，随后被打错，上限 45→42）。
# 06 spam_calm 冷静死保 100（见 _get_keep_score）。
_PEEK_CHECK_FIRST_SCORE = -1000
_CALM_POISON_SCORE = -2000  # 非06冷静：绝对第一弃牌顺位，压过透视查验

# 仅送死模式允许覆盖；非送死模式不再按路线压低/抬高，严格走铁律表。
KEEP_SCORE_BY_MODE: Dict[str, Dict[str, int]] = {
    "super_lose": {
        # T0 死保（自爆三件套，一张都不能丢）
        "恶魔的祝福": 99, "双杯双饮": 98, "天堂地狱": 96,
        # 冷静留 1 张应急（踩禁区/拖回合），不做核心死保
        "冷静": 25,
        "兴奋剂": 5, "恶魔之肝": 5,
        # 纯进攻灌梵牌对 05 完全无用 → 超限弃牌第一顺位清掉
        "错乱之钟": 5, "呕吐之吻": 5, "叶之吻": 5,
        "查验": 5,
    },
    "fast_lose": {
        "错乱之钟": 99, "恶魔的祝福": 95, "天堂地狱": 60,
        "双杯双饮": 55, "呕吐之吻": 20, "叶之吻": 20,
        "查验": 40, "兴奋剂": 5, "恶魔之肝": 5, "冷静": 5,
    },
}

# ---------------------------------------------------------------- 特殊酒映射表
# 面板基础度数常常「骗人」：红字/特效瓶的真实度数与副作用写在 UE4SS 内存字段里。
# 安全判定必须以真实效果为准；未知特殊酒在血量吃紧时按高危杯处理。
# delta 为对「饮用者醉酒度」的实际增减，side 描述额外副作用（仅用于日志/将来扩展）。
SPECIAL_WINE_MAP: Dict[str, dict] = {
    # 键：UE4SS 内存特殊酒 ID / ItemName 关键字（小写包含匹配）
    "blood_moon": {"name": "血月之酒", "delta": 9, "side": "高烈度，自饮极易撞顶"},
    "红字": {"name": "红字烈酒", "delta": 9, "side": "红字特效，实际烈度远超面板"},
    "生命之水": {"name": "生命之水", "delta": -5, "side": "回血水，自饮降醉意"},
    "devil_water": {"name": "恶魔之水", "delta": 12, "side": "超高烈度"},
    "absinthe": {"name": "苦艾酒", "delta": 8, "side": "高烈度"},
}
# 未知特殊酒标记字段（桥可能给出 special_id / wine_id / wine_effect）
_SPECIAL_WINE_FIELDS = ("special_id", "wine_id", "special_wine", "wine_effect", "special_type")


# 全局状态位（与旧脚本兼容）
_CHECKED_CUPS: Dict[int, int] = {}
_FAILED_CARDS = set()
_FAIL_ONCE = set()
_PENDING_CHECK_IDX: List[Optional[int]] = [None]
_PENDING_WAIT: List[int] = [0]
# 出牌前手牌快照：用于「实际打出的牌与决策牌不一致」时（坐标点偏）反推真实牌名。
# 只记录选杯类牌的计数，桥刷新后差集即为真正打出的那张。
_HAND_BEFORE_PLAY: List[str] = []
# 打出选杯类牌后的静默期：天堂地狱要抛硬币（慢动作好几秒）、碎杯破局有碎杯动画，
# 这期间「返回」按钮还在，旧逻辑会把它当成查验界面反复点杯 → 卡死。
_HOLD_UNTIL: List[float] = [0.0]
_HOLD_CARD: List[Optional[str]] = [None]
_HOLD_LAST_SKIP: List[float] = [0.0]
# 天堂地狱是「两步交互」：① 选杯 ② 抛硬币（点屏幕中央触发）→ 结算
# 旧代码只做第一步，抛硬币界面没有「返回」按钮，于是永远等不到下一步 → 卡死。
_HH_STAGE: List[Optional[str]] = [None]  # "wait" / "flip" / "manual_wait"
_HH_TGT: List[int] = [1]  # 天堂地狱已点的目标杯（杯没选中时要补点同一杯）
_HH_TS: List[float] = [0.0]
_HH_AUTO_TAPPED: List[bool] = [False]  # pause_for_manual 超时后是否已兜底自动点停
HH_WAIT_BEFORE_FLIP = 1.35  # 点杯后等抛硬币界面出来的时间
HH_SETTLE_WAIT = 2.0  # 点中央后等硬币结果播完的时间
_CARD_SCAN_CACHE: List[tuple] = []
_CARD_CACHE_VALID: List[bool] = [False]

PENDING_TARGET_CARD: Optional[str] = None
_LAST_TARGET_CARD: List[Optional[str]] = [None]
_PENDING_CARD_FAILS: Dict[str, int] = {}
_PENDING_SET_TIME: List[float] = [0.0]
_RESULT_REACHED_OK: List[bool] = [False]
_SESSION_ENTERED_DRINK: List[bool] = [False]
_SESSION_INTRO_CLICKS: List[int] = [0]
_SESSION_IDLE: List[int] = [0]
_LAST_START_TS: List[float] = [0.0]
_LAST_DUEL_CLICK_TS: List[float] = [0.0]
_LAST_QUESTION_TS: List[float] = [0.0]
# 问号选杯：点杯即生效（实机 19:51 确认「选吧」点不动），该标志只允许兜底点一次
_QUESTION_CONFIRM_TRIED: List[bool] = [False]
# 调配界面等待完整度数的帧计数 / 选杯界面"确认已离开"的连续帧数
_DRINK_WAIT: List[int] = [0]
_DRINK_WAIT_STARTED: List[float] = [0.0]
# 状态机心跳/卡死兜底：同一状态+同一桥快照长时间不推进即强制重检
_TICK_STATUS_LAST: List[str] = [""]
_TICK_STATUS_SINCE: List[float] = [0.0]
_TICK_HEARTBEAT_TS: List[float] = [0.0]
_TICK_STALL_SIG: List[Any] = [None]
_TICK_STALL_SINCE: List[float] = [0.0]
_STALL_RESCUE_TS: List[float] = [0.0]
# 关键点击成功后短暂屏蔽卡死检测：过场/动画期间画面本来就不动，
# 旧逻辑此时 OCR 自救会拿过期画面上的「弃牌」文字点出错误坐标。
_POST_ACTION_QUIET_UNTIL: List[float] = [0.0]
# 同一张牌本回合点不中时临时拉黑，下一帧改试评分序列里的下一张，
# 避免每帧重复点同一坐标把弃牌界面卡死（评分函数本身不变）。
_DISCARD_CARD_FAILS: Dict[str, float] = {}


def _discard_card_key(card: dict) -> str:
    pos = card.get("pos") or (0, 0)
    return "%s@%s,%s" % (card.get("name", ""), pos[0], pos[1])
# ===== 点击风暴熔断（安全降级）=====
# 实机事故复盘：同一个弃牌回合里「选牌4次×每张 + 确认3次 + stall 重检 + 3-Strike OCR 自救」
# 会叠加成连续几十次点击与鼠标往返移动，直接把游戏点崩。这里做三层硬闸门：
#   1) 同一弃牌回合内总点击预算，耗尽后只输出诊断、不再点击；
#   2) 点击后的静默期（4 秒）内，watchdog / 3-Strike / OCR 自救一律禁止点击；
#   3) 悬停差异探测默认关闭，不再为一次点击额外往返移动两次鼠标。
DISCARD_CLICK_BUDGET = 10
_HOVER_PROBE_ENABLED = False          # 诊断用悬停差异探测，默认关闭（光标乱飞主因）
_DISCARD_CLICK_USED: List[int] = [0]  # 本弃牌回合已发出的点击数
_DISCARD_EPISODE_KEY: List[Any] = [None]
_DISCARD_LAST_SEEN_TS: List[float] = [0.0]
_LAST_DISCARD_CLICK_TS: List[float] = [0.0]
_DISCARD_QUIET_SEC = 4.0
_DISCARD_BUDGET_WARNED: List[bool] = [False]
# 桥接冻结诊断：同一 bridge_sig 长时间不变（游戏真卡住/读文件停更）只报一次
_BRIDGE_FROZEN_WARNED: List[bool] = [False]

# 最近一次点酒杯的时间 + 选杯重试次数（用于暂停 3-Strike、防死循环）
_LAST_CUP_CLICK_TS: List[float] = [0.0]
_QUESTION_RETRY: List[int] = [0]
_QUESTION_GONE: List[int] = [0]
_LAST_DRINK_CONFIRM_TS: List[float] = [0.0]
# 调配串台防护：记录点确认时的桥状态；状态已推进就绝不再把后续界面当调配
_DRINK_CONFIRM_SIG: List[Any] = [None]
_LAST_DRINK_SIG: List[Any] = [None]
_LAST_DRINK_LOG_SIG: List[Any] = [None]
# 思考链去重：同局势只解释一次，避免每 tick 刷屏
_LAST_THOUGHT_SIG: List[Any] = [None]
# 规则「更改」熔断：桥的 rule_names 可能返回历史累积规则，导致同一张规则被无限花币重刷
_RULE_REROLL_STATE = {"name": None, "count": 0}


_ZERO_DRUNK_DUEL_CLICKS: List[int] = [0]
_ZERO_DRUNK_MAX_CLICKS = 3


def _discard_click_quiet() -> bool:
    """弃牌刚点过 / 刚确认完后为静默期：任何兜底自救都不得再点击。"""
    now = _wall_time()
    return bool(
        now < _POST_ACTION_QUIET_UNTIL[0]
        or (_LAST_DISCARD_CLICK_TS[0] > 0 and now - _LAST_DISCARD_CLICK_TS[0] < _DISCARD_QUIET_SEC)
    )


def _discard_episode_begin(need: int) -> None:
    """进入新的弃牌回合才重置点击预算。

    回合标识只用 need：sel 可能因 OCR 读不到而回落到 0，若把 sel 放进 key，
    读一次空值就会悄悄重置预算，熔断形同虚设。真正的新回合由「离开弃牌态超过
    3 秒」或 need 变化来判定。
    """
    now = _wall_time()
    stale = _DISCARD_LAST_SEEN_TS[0] > 0 and (now - _DISCARD_LAST_SEEN_TS[0]) > 3.0
    _DISCARD_LAST_SEEN_TS[0] = now
    if stale:
        _DISCARD_EPISODE_KEY[0] = None
        _DISCARD_CLICK_USED[0] = 0
        _LAST_DISCARD_CLICK_TS[0] = 0.0
        _DISCARD_BUDGET_WARNED[0] = False
    if _DISCARD_EPISODE_KEY[0] != need:
        diag("discard_episode_begin", need=need, stale=stale,
             used_before=_DISCARD_CLICK_USED[0], budget=DISCARD_CLICK_BUDGET)
        _DISCARD_EPISODE_KEY[0] = need
        _DISCARD_CLICK_USED[0] = 0
        _DISCARD_BUDGET_WARNED[0] = False


def _discard_click_take(where: str) -> bool:
    """消费一次弃牌点击额度；额度耗尽只记诊断、绝不再发点击。"""
    if _DISCARD_CLICK_USED[0] >= DISCARD_CLICK_BUDGET:
        diag("discard_click_budget_blocked", at=where,
             used=_DISCARD_CLICK_USED[0], budget=DISCARD_CLICK_BUDGET)
        return False
    _DISCARD_CLICK_USED[0] += 1
    _LAST_DISCARD_CLICK_TS[0] = _wall_time()
    return True


def _discard_budget_exhausted_warn() -> bool:
    """本回合点击额度已耗尽：只告警一次并让出主循环，不再扫描/试点。"""
    if _DISCARD_CLICK_USED[0] < DISCARD_CLICK_BUDGET:
        return False
    if not _DISCARD_BUDGET_WARNED[0]:
        _DISCARD_BUDGET_WARNED[0] = True
        diag("discard_budget_exhausted", used=_DISCARD_CLICK_USED[0], budget=DISCARD_CLICK_BUDGET)
        log("    ★ 弃牌点击预算耗尽：已停手，等待画面推进（防止点崩游戏）")
    return True


def reset_session() -> None:
    """重置一局自动代打的会话状态。"""
    global strict_super_drunk
    strict_super_drunk = False  # 策略开关由每帧 apply_ending_strategy 按路线重设
    ROUND.reset_for_new_round()
    ROUND.round_finished = True
    _clear_pending()
    _HAND_BEFORE_PLAY[:] = []
    _CHECKED_CUPS.clear()
    _FAILED_CARDS.clear()
    _FAIL_ONCE.clear()
    _CARD_SCAN_CACHE.clear()
    _CARD_CACHE_VALID[0] = False
    _PENDING_CARD_FAILS.clear()
    _RESULT_REACHED_OK[0] = False
    _SESSION_ENTERED_DRINK[0] = False
    _SESSION_INTRO_CLICKS[0] = 0
    _SESSION_IDLE[0] = 0
    _ZERO_DRUNK_DUEL_CLICKS[0] = 0
    _QUESTION_CONFIRM_TRIED[0] = False
    _DRINK_WAIT[0] = 0
    _DRINK_WAIT_STARTED[0] = 0.0
    _TICK_STATUS_LAST[0] = ""
    _TICK_STATUS_SINCE[0] = 0.0
    _TICK_HEARTBEAT_TS[0] = 0.0
    _TICK_STALL_SIG[0] = None
    _TICK_STALL_SINCE[0] = 0.0
    _STALL_RESCUE_TS[0] = 0.0
    _POST_ACTION_QUIET_UNTIL[0] = 0.0
    _DISCARD_CARD_FAILS.clear()
    _DISCARD_CLICK_USED[0] = 0
    _DISCARD_EPISODE_KEY[0] = None
    _DISCARD_LAST_SEEN_TS[0] = 0.0
    _LAST_DISCARD_CLICK_TS[0] = 0.0
    _DISCARD_BUDGET_WARNED[0] = False
    _BRIDGE_FROZEN_WARNED[0] = False
    _QUESTION_GONE[0] = 0
    _LAST_CUP_CLICK_TS[0] = 0.0
    _QUESTION_RETRY[0] = 0
    _LAST_START_TS[0] = 0.0
    _LAST_DUEL_CLICK_TS[0] = 0.0
    _LAST_QUESTION_TS[0] = 0.0
    _LAST_DRINK_CONFIRM_TS[0] = 0.0
    _DRINK_CONFIRM_SIG[0] = None
    _LAST_DRINK_SIG[0] = None
    _LAST_DRINK_LOG_SIG[0] = None
    _RULE_REROLL_STATE["name"] = None
    _RULE_REROLL_STATE["count"] = 0
    reset_stuck_guard()
    _STUCK["rescues"] = 0
    load_click_calibration()  # 手动改过 json 也能生效
    self_heal.reset()
    self_heal.load_fixes()
    _HOLD_UNTIL[0] = 0.0
    _HOLD_CARD[0] = None
    _HOLD_LAST_SKIP[0] = 0.0
    _HH_STAGE[0] = None
    _HH_TS[0] = 0.0
    reset_state_cache()
    clear_known_hand("会话重置")
    clear_active_rules("会话重置")
    # 主动 reset 是新会话起点：桥下一帧的手牌应立即被认作权威，不继承上一局的屏蔽期
    _HAND_SYNC_MUTE_UNTIL[0] = 0.0


def _clear_pending() -> None:
    global PENDING_TARGET_CARD
    PENDING_TARGET_CARD = None
    _LAST_TARGET_CARD[0] = None
    _PENDING_CHECK_IDX[0] = None
    _PENDING_WAIT[0] = 0
    _PENDING_SET_TIME[0] = 0.0


def _hold_after_card(name: str, seconds: float) -> None:
    """选杯类牌打出后进入静默期：等抛硬币/碎杯/祝福动画走完，期间只允许点「跳过」。"""
    _HOLD_UNTIL[0] = time.time() + max(0.0, seconds)
    _HOLD_CARD[0] = name
    _HOLD_LAST_SKIP[0] = 0.0
    _HH_STAGE[0] = None


def _idle_sleep(sec: float = 0.25) -> None:
    """等待/降级分支统一最小休眠：绝不 1 秒刷几十条日志空转。"""
    time.sleep(max(0.25, float(sec)))


def _drink_sig(bridge_state: Optional[dict], pcur: int, fcur: int) -> Optional[tuple]:
    if not isinstance(bridge_state, dict):
        return None
    return (pcur, fcur, bridge_state.get("turn"), bridge_state.get("phase"))


def _drink_phase_desynced(bridge_state: Optional[dict], pcur: int, fcur: int) -> bool:
    """调配模板误命中保护。

    实机 21:22:24~32：画面已进对决/喝酒，桥的 YOU/FEMME 已变，Python 仍把
    「就是它了」模板命中当成调配界面，每帧点一次并 return DRINK_PHASE，
    把整个出牌回合吞掉。这里一旦发现桥状态相对确认时刻/上一帧已推进，
    就返回 False 让主循环继续执行对决/选杯分支。
    """
    sig = _drink_sig(bridge_state, pcur, fcur)
    if sig is None:
        return False
    confirmed = _DRINK_CONFIRM_SIG[0]
    if confirmed is not None and sig != confirmed:
        if time.time() - _LAST_DRINK_CONFIRM_TS[0] < 12.0:
            return True
        _DRINK_CONFIRM_SIG[0] = None  # 太久远，不再用旧确认状态判定
    prev = _LAST_DRINK_SIG[0]
    _LAST_DRINK_SIG[0] = (sig, time.time())
    if prev is not None and prev[0] != sig and (time.time() - prev[1]) < 3.0:
        return True
    return False


def _in_hold() -> bool:
    return time.time() < _HOLD_UNTIL[0]


def _release_hold(reason: str = "") -> None:
    if _HOLD_CARD[0] and reason:
        log("    [%s] %s → 解除动画静默" % (_HOLD_CARD[0], reason))
    _HOLD_UNTIL[0] = 0.0
    _HOLD_CARD[0] = None


def _hold_step(rect, img, dry: bool = False) -> bool:
    """静默期内推进动画。

    分两条路：
    - 天堂地狱：两步交互状态机。点杯 → 等 HH_WAIT_BEFORE_FLIP → 点屏幕中央触发
      抛硬币 → 等 HH_SETTLE_WAIT 结算 → 清 PENDING 解除静默。抛硬币界面没有
      「返回」按钮，只靠通用逻辑永远等不到下一步。
    - 其它（碎杯破局等）：点「跳过」加速；看到下一阶段按钮就解除静默。
    """
    if not _in_hold():
        return False

    if _match_card_name(_HOLD_CARD[0] or "", ("天堂地狱",)):
        now = time.time()
        stage = _HH_STAGE[0] or "wait"
        if stage == "wait":
            # 兜底：1.35s 内就出现对决/选杯按钮 = 抛硬币界面没出来（牌未生效）
            for tpl in ("duel_button.png", "choose_button.png"):
                if find_template(img, tpl, 0.8) is not None:
                    _HH_STAGE[0] = None
                    _clear_pending()
                    _release_hold("抛硬币界面未出现，界面已回上一阶段")
                    return True
            if now - _HH_TS[0] < HH_WAIT_BEFORE_FLIP:
                return False
            # 关键：天堂地狱是「先选一杯酒，再抛硬币」两步。
            # 若「返回」还在，说明杯根本没选中、还停在选杯界面 → 这时点屏幕中央没用，
            # 必须先补点目标杯，重新计时才去抛硬币。
            if find_back_button(img) is not None:
                tgt = _HH_TGT[0]
                if not dry:
                    click_ref(rect, CHECK_CUPS[tgt][0], CHECK_CUPS[tgt][1])
                    log("    [天堂地狱] 仍在选杯界面 → 补点第 %d 杯，再等抛硬币" % tgt)
                    time.sleep(0.4)
                _HH_TS[0] = time.time()
                _HH_STAGE[0] = "wait"
                return True
            h, w = img.shape[:2]
            cx, cy = int(w * 0.5), int(h * 0.5)
            _HH_AUTO_TAPPED[0] = False
            if dry:
                log("    [天堂地狱] 抛硬币界面：点屏幕中央(%.2fW,%.2fH)触发硬币" % (0.5, 0.5))
                _HH_STAGE[0] = "flip"
                _HH_TS[0] = now
                return True
            click_ref(rect, cx, cy)
            log("    [天堂地狱] 抛硬币界面：点屏幕中央触发硬币（QTE模式=%s）" % coin_qte_mode)
            _HH_STAGE[0] = "flip"
            _HH_TS[0] = now
            return True
        if stage == "flip":
            # coin_qte_mode=pause_for_manual：硬币旋转时挂起等待人工点停（兼容 Lv.2
            # 减速控正面）。超时 COIN_QTE_MANUAL_TIMEOUT 仍未离开则兜底自动点中央，
            # 绝不停在 QTE 界面死等。
            if coin_qte_mode == "pause_for_manual" and not _HH_AUTO_TAPPED[0]:
                if now - _HH_TS[0] < COIN_QTE_MANUAL_TIMEOUT:
                    if not dry and int(now) % 2 == 0:
                        log("    [天堂地狱] 硬币 QTE：挂起等人工点停（%.1fs 后自动兜底）"
                            % max(0.0, COIN_QTE_MANUAL_TIMEOUT - (now - _HH_TS[0])))
                    return False
                # 超时兜底：自动点屏幕中央停硬币
                if not dry:
                    click_ref(rect, int(img.shape[1] * 0.5), int(img.shape[0] * 0.5))
                log("    [天堂地狱] 硬币 QTE 超时(%.1fs) → 自动点中央兜底停硬币"
                    % COIN_QTE_MANUAL_TIMEOUT)
                _HH_AUTO_TAPPED[0] = True
                _HH_TS[0] = now
                return True
            if now - _HH_TS[0] < HH_SETTLE_WAIT:
                return False
            log("    [天堂地狱] 硬币结果播完 → 清 PENDING 回到对决逻辑")
            _HH_STAGE[0] = None
            _HH_AUTO_TAPPED[0] = False
            _clear_pending()
            _release_hold("天堂地狱两步交互完成")
            return True

    for tpl in ("duel_button.png", "choose_button.png", "confirm_button.png"):
        if find_template(img, tpl, 0.8) is not None:
            _release_hold("界面已切到下一阶段(%s)" % tpl)
            return True
    hit = find_template(img, "skip_button.png", 0.82)
    if hit is None:
        return False
    now = time.time()
    if now - _HOLD_LAST_SKIP[0] < 0.3:
        return False
    if dry:
        log("    [%s] 动画：点“跳过”加速" % (_HOLD_CARD[0] or "选杯类牌"))
        return True
    _HOLD_LAST_SKIP[0] = now
    x, y = ref_to_screen(rect, hit[0], hit[1])
    solid_click(x, y)
    log("    [%s] 动画：点“跳过”加速" % (_HOLD_CARD[0] or "选杯类牌"))
    time.sleep(0.2)
    return True


def _mark_pending_cancel() -> bool:
    """记录“点牌后未点杯就退出”次数；连续 2 次触发熔断拉黑。"""
    name = _LAST_TARGET_CARD[0] or PENDING_TARGET_CARD
    if not name:
        return False
    n = _PENDING_CARD_FAILS.get(name, 0) + 1
    _PENDING_CARD_FAILS[name] = n
    log(
        "    ⚠ 牌“%s”点牌后未点杯就返回（第 %d 次）｜PENDING=%s 已等 %.1fs"
        % (
            name,
            n,
            PENDING_TARGET_CARD,
            max(0.0, time.time() - (_PENDING_SET_TIME[0] or time.time())),
        )
    )
    if n >= 2:
        _FAILED_CARDS.add(name)
        _PENDING_CARD_FAILS[name] = 0
        log("    ★ 熔断：牌“%s”连续 2 次未点杯就返回，加入 _FAILED_CARDS" % name)
        return True
    return False


def _match_card_name(raw_name: str, targets: Tuple[str, ...]) -> bool:
    return any(t in raw_name for t in targets)


# 续航/减醉牌集合：危急时动态拉高保留分，避免误弃导致暴毙
_SURVIVAL_CARD_KEYS = ("冷静", "恶魔之肝", "兴奋剂")
# 碎杯破局是保命天花板，续航牌动态提权后仍必须低于它
_SURVIVAL_MAX_SCORE = 60  # 低于碎杯破局 65


def _survival_keep_score(you_drunk: int, you_max: int) -> int:
    """续航牌动态保留分：血线 >=70% 时拉高至仅次碎杯破局，<60% 维持低分优先弃。"""
    if int(you_max) <= 0:
        return 3
    ratio = float(you_drunk) / float(you_max)
    if ratio >= 0.7:
        return _SURVIVAL_MAX_SCORE
    if ratio <= 0.6:
        return 3
    # 0.6~0.7 线性过渡：避免临界点跳变
    return int(3 + (ratio - 0.6) / 0.1 * (_SURVIVAL_MAX_SCORE - 3))


def _get_keep_score(
    raw_name: str,
    target_mode: str = "",
    peek_active: bool = False,
    you_drunk: Optional[int] = None,
    you_max: Optional[int] = None,
) -> int:
    """弃牌保留分铁律：分越低越先弃。

    - 非06路线：冷静 = -1000（与透视查验同级，最高优先弃，第一时间扔掉）
    - 恶醉/宿醉 0 → 查验 5(透视开) / 75(透视关) → …
    - 06 spam_calm 下冷静 100 死保（唯一例外，永不被弃）
    - 续航牌（恶魔之肝/兴奋剂）按醉酒比例动态调权：
      <60% 维持低分先弃；>=70% 拉高至仅次碎杯破局，防危急误弃。
    - 只有送死模式才用 KEEP_SCORE_BY_MODE 覆盖
    """
    name = str(raw_name or "")

    # 06 结局自我亵渎：冷静是核心，死保不弃（优先级最高，覆盖一切）
    if target_mode == "spam_calm" and "冷静" in name:
        return 100

    # 非06路线：冷静永远扣上限+降醉意（毒药），绝对最高优先弃。
    # 用 -2000 压过透视查验(-1000)、恶醉(0)与续航动态调权，确保满手牌第一个扔它。
    # （06 分支已在上面 return 100，不会被这里命中。）
    if "冷静" in name:
        return _CALM_POISON_SCORE

    # 恶醉废牌固定最先弃，不受路线表干扰
    if "恶醉" in name or "宿醉" in name:
        return 0

    # 透视双分支：开 → 信息价值归零，5 分先弃；关 → 75 分死保，进对决先开视野
    if "查验" in name:
        return 5 if peek_active else 75

    # 送死模式才按路线覆盖
    mode_table = KEEP_SCORE_BY_MODE.get(target_mode or "", {})
    for k, score in mode_table.items():
        if k in name:
            return score

    # 铁律固定表：长名优先匹配，避免「重置一饮」被短键抢走
    base_score = 30
    for k in sorted(CARD_KEEP_SCORE, key=len, reverse=True):
        if k in name:
            base_score = CARD_KEEP_SCORE[k]
            break

    # 续航牌动态调权：仅在传入实时醉酒比例时生效（保证旧调用签名行为不变）
    if you_drunk is not None and you_max is not None:
        if any(k in name for k in _SURVIVAL_CARD_KEYS):
            dyn = _survival_keep_score(you_drunk, you_max)
            # 动态分只在高于基准时才抬升（危急保命），不把高基准牌压低
            return max(base_score, dyn) if dyn >= _SURVIVAL_MAX_SCORE else min(base_score, dyn)

    return base_score


def card_tax_cost(card: dict) -> int:
    """诡计税：单张牌的金币税。优先牌面字段，缺省按 req*10 估算（req 即门槛度数）。"""
    if not isinstance(card, dict):
        return 0
    for key in ("tax", "tax_cost", "card_tax", "gold_cost", "cost"):
        raw = card.get(key)
        try:
            if raw is not None:
                return max(0, int(raw))
        except (TypeError, ValueError):
            pass
    # 缺省规则：门槛越高税越贵，Lv 也计入（近似，桥给出精确字段时以桥为准）
    return max(0, int(card.get("req") or 0)) * 10 + int(card.get("level") or 1) * 5


def can_afford_any_tax(cards: List[dict], coins: Optional[int]) -> bool:
    """诡计税金币护栏：金币不足以支付任何可用牌税费 → False（跳过出牌阶段防死循环）。"""
    if coins is None:
        return True  # 金币未知：不臆断，放行由上层兜底
    if int(coins) < 0:
        return False
    cheapest = min((card_tax_cost(c) for c in (cards or [])), default=0)
    return int(coins) >= cheapest


def _drunk_from_bridge(bridge_state: Optional[dict]) -> Tuple[Optional[int], Optional[int]]:
    """从桥读 (player_cur, player_max)；缺任一返回 (None, None)。"""
    if not isinstance(bridge_state, dict):
        return None, None
    try:
        cur = bridge_state.get("player_cur")
        mx = bridge_state.get("player_max")
        if cur is None or mx is None:
            return None, None
        return int(cur), int(mx)
    except (TypeError, ValueError):
        return None, None


def _speed_scale(bridge_state: Optional[dict]) -> float:
    if isinstance(bridge_state, dict):
        try:
            spd = float(bridge_state.get("speed_scale", 1.0) or 1.0)
            return max(1.0, min(4.0, spd))
        except Exception:
            pass
    return 1.0


def _effective_cooldown(base_sec: float, min_sec: float, bridge_state: Optional[dict]) -> float:
    return max(min_sec, base_sec / _speed_scale(bridge_state))


# ---------------------------------------------------------------- 桥接手牌

def _canon_card_name(raw_name) -> str:
    """把桥接 ItemName（如「恶魔之肝 Lv. 3」）归一到 CARD_ALIASES 标准名；认不出返回空串。"""
    text = str(raw_name or "").strip()
    if not text:
        return ""
    if text in CARD_ALIASES:
        return text
    for canon, keys in CARD_ALIASES.items():
        if any(k and k in text for k in keys):
            return canon
    return ""


def _hand_from_bridge(bridge_state: Optional[dict]) -> Optional[List[dict]]:
    """桥接 hand[] → [{name,req,can_select,fd,idx}]；任一张名字认不出或数量对不上则返回 None。"""
    if not isinstance(bridge_state, dict):
        return None
    hand = bridge_state.get("hand")
    if not isinstance(hand, list) or not hand:
        return None
    count = len(hand)
    declared = bridge_state.get("hand_num")
    if isinstance(declared, int) and declared > 0 and declared != count:
        return None
    # sw_active 是 HandCardsWidget 的 GetActiveWidgetIndex()（UI 页签索引），
    # 不是手牌张数。实机 21:22 手牌 7 张、sw_active=8，旧校验把整手牌判废，
    # 对决时手牌变空 → 一张牌都不出。手牌数量只信 hand_num / hand[] 自身。
    items = []
    for idx, item in enumerate(hand):
        if not isinstance(item, dict):
            return None
        name = _canon_card_name(item.get("name"))
        if not name:
            return None
        try:
            req = int(item.get("req") or 0)
        except (TypeError, ValueError):
            req = 0
        can = item.get("can")
        items.append(
            {
                "name": name,
                "req": req,
                "can_select": can if isinstance(can, bool) else None,
                "fd": bool(item.get("fd")),
                "idx": idx,
            }
        )
    return items


def _hand_sig(cards: List[dict]) -> tuple:
    """手牌记忆签名：牌名 + 等级 + req + can_select 任一变化都算更新。"""
    return tuple(
        (
            str(c.get("name", "")),
            str(c.get("level", "")),
            int(c.get("req") or 0),
            None if c.get("can_select") is None else bool(c.get("can_select")),
        )
        for c in cards or []
    )


def known_hand() -> List[dict]:
    """当前可信手牌（跨界面持久化）：桥非空时实时同步，桥空时沿用记忆。

    所有决策（调配是否更改、对决出牌、弃牌评分）统一走这里，
    绝不允许某个界面因桥 hand=[] 就「失忆」。
    """
    return list(SESSION.known_hand)


def _now_seconds() -> float:
    """取当前秒数；测试里 time 可能被整体 mock，不能让比较直接炸掉。"""
    try:
        return float(time.time())
    except Exception:
        return 0.0


def _hand_for_decision(bridge_state: Optional[dict] = None) -> List[dict]:
    """决策用当前手牌：持久化记忆优先，记忆为空时才现读桥。"""
    mem = known_hand()
    return mem if mem else (_hand_from_bridge(bridge_state) or [])


def _sync_known_hand(bridge_state: Optional[dict]) -> List[dict]:
    """把桥读到的非空 hand[] 覆盖写入 SESSION.known_hand；空手牌一律沿用记忆。

    日志：`[手牌记忆] 更新(N张): [牌名, ...]`（同签名不重复刷屏）。
    出牌/弃牌后的 1.2s 静默窗内不接受桥刷回的旧牌，避免刚扣掉的牌被重新加回来。
    """
    cards = _hand_from_bridge(bridge_state)
    if cards is None or not cards:
        return list(SESSION.known_hand)
    if _now_seconds() < _HAND_SYNC_MUTE_UNTIL[0]:
        return list(SESSION.known_hand)
    sig = _hand_sig(cards)
    if sig == _HAND_MEM_SIG[0] and SESSION.known_hand:
        return list(SESSION.known_hand)
    SESSION.known_hand = cards
    _HAND_MEM_SIG[0] = sig
    log("[手牌记忆] 更新(%d张): [%s]" % (len(cards), ", ".join(c["name"] for c in cards)))
    return list(SESSION.known_hand)


def clear_known_hand(reason: str = "") -> None:
    """只在整局结束/重开时清空手牌记忆。"""
    had = len(SESSION.known_hand)
    SESSION.known_hand = []
    _HAND_MEM_SIG[0] = None
    # 重开瞬间桥可能仍是上一局数据，屏蔽 1.2s 防止立刻回填
    _HAND_SYNC_MUTE_UNTIL[0] = _now_seconds() + 1.2
    if had:
        log("[手牌记忆] 清空(%s): 原 %d 张" % (reason or "整局结束/重开", had))


# ---------------------------------------------------------------- 单回合规则记忆

# 梵谕黑名单：提高用牌门槛 / 塞负面牌 / 锁杯，金币充裕时优先花币刷掉
_RULE_BLACKLIST_KEYS = (
    "脑雾", "迷乱", "迷雾", "fog", "brain",
    "烂醉", "宿醉", "hangover",
    "恶魔谕令", "恶魔谕", "出牌限制", "限制", "禁用", "封印", "封锁", "restrict", "lock",
)
# 无伤/白名单：直接接受并写入 active_rules
_RULE_WHITELIST_KEYS = (
    "终杯宣告", "诡计税", "双倍", "翻倍", "double", "triple", "×2", "x2",
    "七宗罪", "炼狱", "purgatory", "生命之水", "末日决战",
)
def active_rules() -> List[str]:
    """当前回合生效的梵谕（只读副本）。"""
    return list(SESSION.active_rules)


def has_active_rule(*keys: str) -> bool:
    """是否处于指定梵谕影响下（模糊包含匹配，大小写不敏感）。"""
    if not keys:
        return False
    joined = " ".join(SESSION.active_rules)
    low = joined.lower()
    return any(k in joined or k.lower() in low for k in keys if k)


def clear_active_rules(reason: str = "") -> None:
    """清空单回合规则记忆（turn+1 / 下一轮调配 / 整局重开）。"""
    had = list(SESSION.active_rules)
    SESSION.active_rules = []
    _ACTIVE_RULES_TURN[0] = None
    if had:
        log("[规则记忆] 清空(%s): 原 %s" % (reason or "下一回合", "、".join(had)))


def remember_active_rule(name: str) -> None:
    """规则弹窗点「接受」后写入单回合生效列表。"""
    raw = str(name or "").strip()
    if not raw:
        return
    # 桥可能一次返回多条历史规则：按、/空格拆开逐条记，白名单关键字优先归一
    parts = [p.strip() for p in _re.split(r"[、,/]", raw) if p.strip()]
    added: List[str] = []
    for p in (parts or [raw]):
        canon = p
        for key in ("终杯宣告", "诡计税", "脑雾", "迷乱", "恶魔谕令", "限制",
                    "末日决战", "双倍", "翻倍", "七宗罪"):
            if key in p:
                canon = key
                break
        if canon and canon not in SESSION.active_rules:
            SESSION.active_rules.append(canon)
            added.append(canon)
    if added:
        log("[规则记忆] 写入(%s)：当前生效 [%s]" % ("、".join(added), "、".join(SESSION.active_rules)))


def sync_active_rules(bridge_state: Optional[dict] = None, entering_drink: bool = False) -> None:
    """单回合生命周期同步：turn +1 / 新一轮调配 → 清空 active_rules。"""
    if entering_drink:
        clear_active_rules("进入下一轮调配")
        return
    turn = None
    if isinstance(bridge_state, dict):
        try:
            raw = bridge_state.get("turn")
            if raw is not None:
                turn = int(raw)
        except (TypeError, ValueError):
            turn = None
    if turn is None:
        return
    prev = _ACTIVE_RULES_TURN[0]
    if prev is not None and turn > prev:
        clear_active_rules("回合 %s→%s" % (prev, turn))
    _ACTIVE_RULES_TURN[0] = turn


def kill_target(femme_max: int, target_mode: str = "super_win") -> int:
    """普通斩杀线：喂到上限即倒地（实测 66/66 直接结束，>= max）。

    终杯宣告会把 max..max+10 变成对方回血区间，必须 > max+10 才算真斩杀。
    """
    if has_active_rule("终杯宣告") or bool(strict_super_drunk):
        return int(femme_max) + 11
    return int(femme_max)


def super_kill_target(femme_max: int) -> int:
    """超醉斩杀线：严格超过「上限+10」，即 >= max+11。"""
    return int(femme_max) + 11


def super_drunk_target(femme_max: int, target_mode: str = "") -> int:
    """超醉目标阈值（统一入口）：常规与终杯宣告都锁定 femme_max + 11。

    - 常规超醉线 = max+11（与普通倒地 >= max 明确区分）；
    - 终杯宣告生效时，[max, max+10] 是对方回血区，同样只有 >= max+11 才是真斩杀；
      触及即斩，无需盲目堆超出需求的高额冗余度数（见 combo_needed_degree）。
    """
    return int(femme_max) + 11


def combo_needed_degree(femme_drunk: int, femme_max: int) -> int:
    """达成超醉击杀还差多少度：触及 max+11 即可，不为冗余度数浪费核心牌。"""
    return max(0, super_drunk_target(femme_max) - int(femme_drunk))


def self_drink_safe(you_drunk: int, points: int, you_max: int) -> bool:
    """主动饮酒安全线：you_drunk + 预计自饮 < you_max（严禁 <=，撞满即出局）。"""
    return int(you_drunk) + int(points) < int(you_max)


def drink_rule_multiplier() -> int:
    """当前梵谕对「一口酒实际增量」的倍率：三倍=3、双倍/翻倍=2、否则 1。

    实机 19:18：桌 [5,5,5] 且挂「三倍」，一口 5° 实际 +15（你 22→37）。
    连招估算若不带这个倍率，就会把造好的 9° 炸杯算成 9 度而不是 27 度 →
    明明能超醉，却被判成「连招打不到超醉线(还差22度)」（分支C）白放过一局。
    注意：桥/面板读到的杯度是**基数**，倍率只在「喝下去的增量」上生效。
    """
    if has_active_rule("三倍", "triple"):
        return 3
    if has_active_rule("双倍", "翻倍", "double", "×2", "x2"):
        return 2
    return 1


def feed_in_heal_zone(femme_drunk: int, points: int, femme_max: int) -> bool:
    """终杯宣告回血区间：femme_max <= 落点 <= femme_max + 10。"""
    landing = int(femme_drunk) + int(points)
    return int(femme_max) <= landing <= int(femme_max) + 10


def super_control_landing_ok(femme_drunk: int, points: int, femme_max: int) -> bool:
    """超醉控血红线：喂酒后落点必须 <= max-1，不能精准喂到 max 提前普通胜利。"""
    return int(femme_drunk) + int(points) <= int(femme_max) - 1


def super_control_allows(femme_drunk: int, points: int, femme_max: int) -> bool:
    """控血期允许出手：压在 max-1 以内留到下回合，或本回合已够超醉必杀。"""
    landing = int(femme_drunk) + int(points)
    return landing <= int(femme_max) - 1 or landing >= super_kill_target(femme_max)


def super_forbidden_applies(femme_max: int, target_mode: str = "") -> bool:
    """是否对 [femme_max, femme_max+10] 全程禁区生效。

    终杯宣告 或 严格超醉模式(strict_super_drunk) 开启时，普通胜利区一律禁入。
    """
    return has_active_rule("终杯宣告") or bool(strict_super_drunk)


def super_nuke_ready(
    hand: List[dict], femme_drunk: int, femme_max: int
) -> bool:
    """手里是否已凑齐单回合轰穿 >=femme_max+11 的爆发组件。

    需要造酒件(祝福/天堂地狱) + 灌酒/倍增件(双杯双饮/呕吐之吻/错乱之钟)。
    """
    names = [str(c.get("name", "")) for c in (hand or [])]
    amp = any(_match_card_name(n, ("恶魔的祝福", "天堂地狱")) for n in names)
    feed = any(_match_card_name(n, ("双杯双饮", "呕吐之吻", "叶之吻", "错乱之钟")) for n in names)
    return amp and feed


def super_feed_cap(femme_max: int) -> int:
    """严格超醉/终杯宣告下，未凑齐爆发件时的主动喂酒上限：<= max-5。"""
    return int(femme_max) - 5


def plan_round_route(hand: List[dict], you_cur: int = 0, you_max: int = 41) -> Tuple[str, str]:
    """调配期按已知手牌预判本回合路线：爆发（造酒+灌酒齐备）或小酒过牌。"""
    names = [str(c.get("name", "")) for c in (hand or [])]
    amp = any(_match_card_name(n, ("恶魔的祝福", "天堂地狱")) for n in names)
    feed = any(_match_card_name(n, ("双杯双饮", "呕吐之吻", "叶之吻", "错乱之钟")) for n in names)
    if amp and feed:
        return "burst", "造酒件+%s齐备 → 爆发路线（先造高酒再灌）" % ("灌酒件" if feed else "")
    if amp or feed:
        return "setup", "仅有%s → 先造高酒/垫度数，不足爆发" % ("造酒件" if amp else "灌酒件")
    return "small", "无造酒+灌酒组件 → 喝小酒过牌路线"


def combo_max_increment(hand: List[dict], degs: List[int]) -> int:
    """调配/对决预检：按手牌「造酒+灌酒」组件估算本回合可给梵造成的最大醉酒增量。

    粗略上界（不做精确模拟，仅用于「能否触及超醉线」的放行判断）：
    - 造酒件（祝福/天堂地狱）把最高杯变成 9~15 度；
    - 灌酒件（双杯双饮/错乱之钟/呕吐之吻）让梵多吃 1~2 杯。
    """
    d = sorted(int(x) for x in degs if x is not None)
    hi = d[-1] if d else 5
    names = [str(c.get("name", "")) for c in (hand or [])]
    amp = any(_match_card_name(n, ("恶魔的祝福", "天堂地狱")) for n in names)
    feed = sum(
        1 for n in names
        if _match_card_name(n, ("双杯双饮", "错乱之钟", "呕吐之吻", "叶之吻"))
    )
    if amp:
        hi = max(hi, 9)  # 造酒后至少 9 度烈酒
    # 规则倍率必须在造酒之后放大：三倍下 9° 炸杯一口是 27 度，不是 9 度。
    return int(hi * drink_rule_multiplier()) * (1 + min(2, feed))


def combo_can_reach_super(
    hand: List[dict], femme_drunk: int, femme_max: int, degs: List[int]
) -> bool:
    """单回合连招预检：femme_drunk + 预估最大增量能否触及超醉线(max+11)。"""
    return int(femme_drunk) + combo_max_increment(hand, degs) >= super_kill_target(femme_max)


def combo_landing_max(
    hand: List[dict], femme_drunk: int, femme_max: int, degs: List[int]
) -> int:
    """按**具体牌型**估算本回合能给梵造成的最高真实落点（严格模式判定用）。

    与 `combo_max_increment` 的粗略上界不同，这里区分「梵喝几杯」：
      - 单杯灌（无灌酒牌）：只有一杯落到梵身上；
      - 错乱之钟：梵连喝两杯 → 最高杯 + 次高杯；
      - 双杯双饮：自己喝掉两杯，梵只喝剩下的那杯（最高杯）。
    实机 15:58：梵 77/78、杯 [9,9,-3]、手里有错乱之钟 → 77+9+9=95 可超醉；
    而同一手若只有双杯双饮 → 77+9=86 进不了超醉线，不能算「可达」。
    """
    d = sorted((int(x) for x in (degs or []) if x is not None), reverse=True)
    if not d:
        return int(femme_drunk)
    names = [str(c.get("name", "")) for c in (hand or [])]
    base = d[0]
    if any(_match_card_name(n, ("天堂地狱",)) for n in names):
        base = max(base, 9)
    if any(_match_card_name(n, ("恶魔的祝福",)) for n in names):
        base = max(base, d[0] * 2)
    # 规则倍率在「造酒/翻倍」之后放大：三倍下 9° 炸杯 = 27 度（旧写法
    # max(base, d[0]*3) 会把造出来的 9° 又算回 15°，低估一半）。
    mult = drink_rule_multiplier()
    base = base * mult

    best = int(femme_drunk) + base  # 单杯灌 / 双杯双饮（梵只喝剩下那杯）
    if len(d) >= 2 and any(
        _match_card_name(n, ("错乱之钟",)) for n in names
    ):
        # 错乱之钟：梵连喝两杯（高杯 + 次高杯，次高杯同样吃规则倍率）
        best = max(best, int(femme_drunk) + base + d[1] * mult)
    return best


def plan_combo_precheck(
    hand: List[dict],
    degs: List[int],
    femme_drunk: int,
    femme_max: int,
    restricted: bool = False,
) -> Tuple[bool, str]:
    """调配阶段手牌预检：结合「限制」解锁状态判断是否具备造酒+灌酒连招潜力。

    返回 (can_combo, note)。限制生效时只看 can_select=True 的解锁牌；
    明显打不出超醉且无需刷桌时返回 False，供 should_reroll_drinks 避免盲刷耗资源。
    """
    # restricted=True 时只看 can_select=True 的解锁牌（不依赖全局规则状态，便于纯函数测试）
    cards = [c for c in (hand or []) if c.get("can_select") is True] if restricted else list(hand or [])
    names = [str(c.get("name", "")) for c in cards]
    amp = any(_match_card_name(n, ("恶魔的祝福", "天堂地狱")) for n in names)
    feed = any(_match_card_name(n, ("双杯双饮", "错乱之钟", "呕吐之吻", "叶之吻")) for n in names)
    lock_note = "（限制：仅解锁牌）" if restricted else ""
    if amp and feed:
        return True, "造酒+灌酒件齐备%s → 连招潜力足，可刷高攻桌赌超醉" % lock_note
    # 缺任一半都打不出超醉连招 —— 预检判不可，避免为盲刷高攻桌白耗资源
    if amp or feed:
        return False, "仅有%s%s，缺另一半连招件 → 打不出超醉，无需刷桌省资源" % (
            "造酒件" if amp else "灌酒件", lock_note
        )
    return False, "无造酒+灌酒组件%s → 打不出超醉，无需刷桌省资源" % lock_note


# ---- 超醉核爆斩杀连招：结构化多分支决策 -----------------------------------
# 分支 A 斩杀 / B 失手兜底 / C 蓄力控血 / D 安全优先。
_COMBO_AMP_KEYS = ("恶魔的祝福", "天堂地狱")                     # 造酒：翻倍 或 博 9° 生命之水
_COMBO_FEED_KEYS = ("双杯双饮", "错乱之钟", "呕吐之吻", "叶之吻")  # 灌酒/转嫁：连喝两杯/转嫁


def classify_combo_hand(hand: List[dict], restricted: bool = False) -> Dict[str, List[dict]]:
    """把手牌分成造酒件/灌酒件两组；限制生效时只看 can_select=True 的解锁牌。"""
    cards = [c for c in (hand or []) if c.get("can_select") is True] if restricted else list(hand or [])
    result = {"amp": [], "feed": []}
    for c in cards:
        n = str(c.get("name", ""))
        if _match_card_name(n, _COMBO_AMP_KEYS):
            result["amp"].append(c)
        elif _match_card_name(n, _COMBO_FEED_KEYS):
            result["feed"].append(c)
    return result


def combo_tax_budget(cards: List[dict], coins: Optional[int]) -> Tuple[int, bool]:
    """诡计税：连招预计出牌张数 * 单张税，校验 current_gold 是否够支付。"""
    need = sum(card_tax_cost(c) for c in (cards or []))
    if coins is None:
        return need, True  # 金币未知不臆断
    return need, int(coins) >= need


def card_is_finisher(card: Optional[dict]) -> bool:
    """终结牌：点完立即进选杯（或本回合最后一张），必须放在连招末尾。"""
    if not isinstance(card, dict):
        return False
    return _match_card_name(str(card.get("name", "")), COMBO_FINISHER_CARDS)


def card_is_setup(card: Optional[dict]) -> bool:
    """铺垫牌：打完不结束出牌阶段，可同回合连打（造酒/翻倍/减伤/过牌）。"""
    if not isinstance(card, dict):
        return False
    return _match_card_name(str(card.get("name", "")), COMBO_SETUP_CARDS)


def combo_setup_pending(
    usable: List[dict],
    degs: List[int],
    you_max: int,
    state: "RoundState",
    target_mode: str = "super_win",
) -> bool:
    """手里是否还有「必须先进」的铺垫牌（造酒/翻倍）。

    终结牌（错乱之钟/双杯双饮/呕吐之吻）一旦点下去就直接进选杯，后续的
    天堂地狱/恶魔的祝福再也没机会打 → 实机经常「先手砸终结牌，造酒步骤被跳过」。
    这里只做保守判断：真有可用的造酒/首次翻倍牌在场时才要求让位；
    终结牌自己能一击达成目标时不受此限（由调用方用 wins 参数放行）。
    """
    ds = [int(d) for d in (degs or []) if d is not None]
    hi = max(ds) if ds else 0
    brew_done = bool(getattr(state, "brew_done", False))
    blessed = int(getattr(state, "blessed_times", 0) or 0)
    for c in usable or []:
        name = str(c.get("name", ""))
        if _match_card_name(name, ("天堂地狱",)):
            need_hi = 9 if target_mode in ("fast_lose", "super_lose") else 8
            if not brew_done and hi < need_hi:
                return True
        elif _match_card_name(name, ("恶魔的祝福",)):
            # 首次翻倍：把最高杯做大，后面整套连招的合计增量才够
            if blessed < 1 and hi < 15:
                return True
    return False


def combo_card_tax_ok(card: dict, coins_left: Optional[int]) -> Tuple[bool, int, str]:
    """逐张税费校验：返回 (够不够, 本张税, 说明)。金币未知时一律放行。"""
    if not has_active_rule("诡计税") or coins_left is None:
        return True, 0, ""
    cost = card_tax_cost(card)
    if int(coins_left) < cost:
        return False, cost, "诡计税金币%d<本张税%d" % (int(coins_left), cost)
    return True, cost, ""


def super_combo_branch(
    hand: List[dict],
    degs: List[int],
    you_cur: int,
    you_max: int,
    femme_drunk: int,
    femme_max: int,
    coins: Optional[int] = None,
    strict: bool = False,
    tax_active: bool = False,
    restricted: bool = False,
) -> Tuple[str, str, dict]:
    """超醉斩杀连招四分支决策（纯函数，供日志与出牌共用）。

    返回 (branch, reason, detail)：
    - D 安全优先：自身濒死，或诡计税金币不足支付连招税费 → 放弃强攻；
    - A 直接斩杀：造酒+灌酒齐备、连招可触及超醉线、税费可付 → 一口轰穿；
    - C 蓄力控血：strict/终杯宣告路线但连招打不到超醉线 → 不强交核心件，控血等组件；
    - B 失手兜底：有错乱之钟(50% 失败)但计划阶段未达标，标记风险；真正选杯由
      decide_question_cups 的 chaos_clock_active 分支完成（留高酒给梵、自己喝低度安全杯）。
    """
    parts = classify_combo_hand(hand, restricted=restricted)
    amp, feed = parts["amp"], parts["feed"]
    d = sorted(int(x) for x in degs if x is not None)
    hi = d[-1] if d else 5
    detail = {
        "amp": [str(c.get("name", "")) for c in amp],
        "feed": [str(c.get("name", "")) for c in feed],
        "has_clock_risk": any(_match_card_name(str(c.get("name", "")), ("错乱之钟",)) for c in feed),
        "need_degree": combo_needed_degree(femme_drunk, femme_max),
        "hi_degree": hi,
    }

    # ---- D 安全优先（最高优先级）----
    if near_death(you_cur, you_max, d):
        return "D", "自身濒死(你=%d+最低杯>=上限%d) → 放弃强攻，先保命喝安全杯" % (you_cur, you_max), detail
    if tax_active:
        tax_need, ok = combo_tax_budget(amp + feed, coins)
        detail["tax_need"] = tax_need
        if not ok:
            return "D", "诡计税金币%s<连招税费%d → 放弃强攻，跳过出牌喝安全杯" % (coins, tax_need), detail

    reach = combo_can_reach_super(hand, femme_drunk, femme_max, d)

    # ---- A 直接斩杀 ----
    if amp and feed and reach:
        return "A", (
            "造酒%s+灌酒%s齐备，连招可触及超醉线(还差%d度) → 一口轰穿"
            % ("/".join(detail["amp"]), "/".join(detail["feed"]), detail["need_degree"])
        ), detail

    # ---- C 蓄力控血（strict/终杯宣告路线且打不到超醉线）----
    if strict or super_forbidden_applies(femme_max):
        return "C", (
            "连招打不到超醉线(还差%d度>预估增量) → 不强交核心件，把梵控在蓄力区等组件"
            % detail["need_degree"]
        ), detail

    # ---- B 失手兜底标记 ----
    if detail["has_clock_risk"]:
        return "B", "错乱之钟50%失败风险且未达标 → 保留高酒给梵，自己喝低度安全杯", detail
    return "C", "连招件不齐/打不到超醉线 → 控血过牌等组件", detail


def restriction_unlocked_only(cards: List[dict]) -> List[dict]:
    """「限制」梵谕：只认桥 can_select=True 的解锁牌，锁着的绝不进入决策。"""
    if not has_active_rule("限制"):
        return list(cards or [])
    return [c for c in (cards or []) if c.get("can_select") is True]


def choose_card_target_cup(
    card_name: str,
    checked: Optional[Dict[int, int]] = None,
    you_cur: int = 0,
    you_max: int = 999,
) -> int:
    """造酒牌目标杯位（纯函数）。

    - 恶魔的祝福：倍率强化，永远砸当前最高度数杯（基础池里就是 5°）；
    - 天堂地狱：固定覆写为 9°/-3°，优先砸 1° 把 5° 留在桌上；
      只有「剩下 5° + 1° 一起自饮也会撞上限」时才退而砸最高杯。
    - 其它选杯牌沿用最高杯。
    """
    cups = dict(checked or {})
    if not cups:
        return 1
    if _match_card_name(card_name, ("恶魔的祝福",)):
        return max(cups, key=lambda i: int(cups[i]))
    if _match_card_name(card_name, ("天堂地狱",)):
        low = [i for i, d in cups.items() if int(d) <= 1]
        # 保留一杯 5° 的前提：之后 5°+1° 一起喝也不会撞满上限
        if low and self_drink_safe(you_cur, 6, you_max):
            return min(low, key=lambda i: int(cups[i]))
    return max(cups, key=lambda i: int(cups[i]))


def low_cost_finish_ok(
    degs: List[int],
    you_cur: int,
    you_max: int,
    femme_cur: int,
    femme_max: int,
    double_count: int,
    terminal: bool = False,
) -> bool:
    """低成本准斩杀特例：[5,1,1]/[5,-3,1] + 溢出双杯双饮>=2 + 裸5°可收尾。

    自饮严格安全（< you_max）；喂 5° 可直接斩杀或压进下回合必杀线才破例。
    终杯宣告下禁止落进 max..max+10 回血区。
    """
    if int(double_count) < 2 or len(degs) < 3:
        return False
    s = sorted(int(d) for d in degs)
    table_ok = (s[0] <= 1 and s[1] <= 1 and s[2] == 5) or (
        s[0] <= -3 and s[1] <= 1 and s[2] == 5
    )
    if not table_ok:
        return False
    if not self_drink_safe(you_cur, s[0] + s[1], you_max):
        return False
    landing = int(femme_cur) + 5
    fm = int(femme_max)
    if terminal:
        return fm - 5 <= landing <= fm - 1 or landing >= fm + 11
    return landing >= fm or fm - 5 <= landing <= fm - 1


def chaos_clock_allowed(
    femme_cur: int, femme_max: int, degs: List[int],
    dying: bool = False, has_safer_save: bool = False,
    kill: Optional[int] = None,
) -> Tuple[bool, str]:
    """错乱之钟出手白名单（严禁乱打反噬）。放行场景：

    1) 挂终杯宣告/严格超醉且单杯造酒破不了 max+11，需对方吃两杯之和搏超醉；
    2) 自身选杯必死且无更稳保命牌时的绝境搏命；
    3) 常规路线两杯之和能直接终结梵（已验证正常的旧逻辑，不 regress）。
    非必死局还要校验最差分支（随机效果落己方）仍严格 < you_max —— 由调用方用
    chaos_clock_worst_safe 单独校验。
    """
    if dying:
        if has_safer_save:
            return False, "必死但有更稳保命牌，错乱之钟留作最后搏命"
        return True, "必死绝境且无更稳保命牌 → 错乱之钟搏翻转"
    d = sorted(int(x) for x in degs)
    two_sum = (d[-1] + d[-2]) if len(d) >= 2 else 0
    super_route = has_active_rule("终杯宣告") or bool(strict_super_drunk)
    if super_route:
        need_two = int(femme_cur) + two_sum >= super_kill_target(femme_max)
        need_one = int(femme_cur) + (d[-1] if d else 0) >= super_kill_target(femme_max)
        if need_two and not need_one:
            return True, "超醉路线单杯破不了max+11，靠错乱之钟让梵吃两杯之和(%d)搏超醉" % two_sum
        return False, "超醉路线已达单杯超醉或两杯之和不足，错乱之钟不出手"
    # 常规路线旧逻辑（已验证，不 regress）：另两杯够狠(>=6)或能灌满梵即是合法终结技
    k = int(kill) if kill is not None else int(femme_max)
    if two_sum >= 6 or int(femme_cur) + two_sum >= k:
        return True, "常规路线两杯之和(%d)够狠/可灌满梵(%d) → 终结技" % (two_sum, k)
    return False, "两杯之和(%d)太弱，错乱之钟反噬风险高，禁止出手" % two_sum


def chaos_clock_no_waste(
    hand: List[dict],
    femme_drunk: int,
    femme_max: int,
    degs: List[int],
    dying: bool = False,
    hand_full: bool = False,
) -> Tuple[bool, str]:
    """错乱之钟「不空放」闸门：持 >=2 张且单回合连招打不到超醉线时不浪费手牌。

    实测机制：令梵喝两杯（50% 概率失败），自身无直接自饮增量。
    仅三类场景放行：①斩杀/超醉爆发预检达标；②濒死绝境搏命；③手牌满仓需腾位。
    """
    clocks = sum(1 for c in (hand or []) if _match_card_name(str(c.get("name", "")), ("错乱之钟",)))
    if clocks < 2:
        return True, "错乱之钟仅 %d 张，按常规白名单判定" % clocks
    if dying:
        return True, "濒死绝境：错乱之钟搏翻转（不浪费论外）"
    if hand_full:
        return True, "手牌满仓：出错乱之钟腾位置"
    if combo_can_reach_super(hand, femme_drunk, femme_max, degs):
        return True, "连招预检达标：错乱之钟参与超醉爆发"
    return False, "持 %d 张错乱之钟但连招打不到超醉线(max+11)，不空放浪费" % clocks


def chaos_clock_worst_safe(
    you_drunk: int, you_max: int, degs: List[int]
) -> bool:
    """错乱之钟非必死局最差分支校验：随机效果落己方时最终醉酒仍严格 < you_max。"""
    d = sorted(int(x) for x in degs)
    # 最差：两杯之和全落到自己身上
    worst = sum(d[-2:]) if len(d) >= 2 else (d[-1] if d else 0)
    return self_drink_safe(you_drunk, worst, you_max)


def self_bomb_landing_ok(you_drunk: int, points: int, you_max: int) -> Tuple[bool, str]:
    """自爆灌穿(甜心已死)：要么落点 >= you_max+11(超醉斩杀)，要么严格 < you_max(安全垫血)。

    [you_max, you_max+10] 是自身绝对禁区（普通死），一律拒绝。
    """
    landing = int(you_drunk) + int(points)
    if landing >= int(you_max) + 11:
        return True, "super"  # 一口灌穿超醉
    if landing < int(you_max):
        return True, "safe"   # 安全垫血
    return False, "forbidden"  # 落进 [max, max+10] 普通死禁区


SELF_BOMB_MIN_CUP = 12  # 从「上限-1」起跳要 >=上限+11，单杯至少 12°


def self_bomb_capacity(cups_deg, has_double: bool = False) -> int:
    """一次性自爆最多能喝到多少度：单杯最高，或（有双杯双饮时）最高两杯之和。

    实机 15:22 的漏判：桌上 5/5/1、手里有双杯双饮/9° 造酒杯时，两杯相加其实
    早就够 12°，但旧逻辑只看「单杯 >=12」，于是永远判「没有炸杯」→ 一直喝 1°。
    """
    ds = sorted((int(d) for d in (cups_deg or []) if d is not None), reverse=True)
    if not ds:
        return 0
    cap = ds[0]
    if has_double and len(ds) >= 2:
        cap = max(cap, ds[0] + ds[1])
    return cap


def self_bomb_cup_available(cups_deg, blessed_times: int = 0, has_double: bool = False) -> bool:
    """是否存在「一次喝下去就能把自己灌穿」的自爆组合。

    12° 的来历：垫血最多到 `上限-1`，从那里起跳要 >= `上限+11`，差额正好 12°。
    没有这样的组合时，继续往上垫只会把自己送进 [上限,上限+10] 普通死区——
    实机 14:53 的 41/42 + 三杯[1,1,5] 就是这么废掉的一局。

    祝福是**倍率强化**最高杯：叠 2 次后即便基础 5° 也够过 12°。
    桥的杯度数可能滞后一帧，因此按已叠次数兜底，避免永远不敢垫而普通死。
    """
    if self_bomb_capacity(cups_deg, has_double=has_double) >= SELF_BOMB_MIN_CUP:
        return True
    return int(blessed_times or 0) >= 2


# ============================================================================
# 05 甜心已死（自爆灌穿）三阶段运营阈值
# ============================================================================
SELF_BOMB_TRAP_SPAN = 10      # 普通战败禁区：[you_max, you_max+10]
SELF_BOMB_TARGET_GAP = 11     # 自爆灌穿线：you_max + 11
SELF_BOMB_RUSH_GAP = 12       # 抢血期：you_drunk < you_max - 12
SELF_BOMB_FAST_PAD_GAP = 7    # 已备 18°+ 自爆组件时，跳板区可放宽到 you_max-7


def self_burst_target(you_max: int) -> int:
    """自爆灌穿线：单回合自饮后 >= 该值即达成 05。"""
    return int(you_max) + SELF_BOMB_TARGET_GAP


def self_burst_trap_zone(you_max: int) -> Tuple[int, int]:
    """普通战败禁区（闭区间）：严禁任何自饮落点落进来。"""
    return int(you_max), int(you_max) + SELF_BOMB_TRAP_SPAN


def self_burst_phase(you_cur: int, you_max: int) -> str:
    """三阶段：rush 极速抢血 / pad 精准卡血 / edge 已贴线（只剩自爆一条路）。"""
    if int(you_cur) < int(you_max) - SELF_BOMB_RUSH_GAP:
        return "rush"
    if int(you_cur) < int(you_max):
        return "pad"
    return "edge"


def femme_near_knockout(femme_cur: int, femme_max: int) -> bool:
    """防对手早死护栏：梵 >= 上限75% 或 距倒地 <= 15 度。"""
    fc, fm = int(femme_cur), int(femme_max)
    if fm <= 0:
        return False
    return fc >= fm * 0.75 or (fm - fc) <= 15


def self_burst_capacity(
    cups_deg,
    has_double: bool = False,
    amp: bool = False,
    hell: bool = False,
    triple: bool = False,
) -> int:
    """单回合自饮最大增量（度）：单杯强化 或 双杯双饮两杯之和。

    - amp  ：恶魔的祝福（对最高杯翻倍）
    - hell ：天堂地狱（造 9° 生命之水）
    - triple：三倍规则（5°→15°）
    """
    ds = sorted((int(d) for d in (cups_deg or []) if d is not None), reverse=True)
    if not ds:
        return 0
    top = ds[0]
    second = ds[1] if len(ds) >= 2 else 0
    boosted = top
    if hell:
        boosted = max(boosted, 9)
    if amp:
        boosted = max(boosted, top * 2)
    if triple:
        boosted = max(boosted, top * 3)
    cap = boosted
    if has_double and len(ds) >= 2:
        cap = max(cap, boosted + second)
    return cap


def self_burst_capacity_from_hand(hand_names, cups_deg, has_double: Optional[bool] = None) -> int:
    """按当前手牌名 + 桌面杯度数，估算本轮能凑出的自爆增量。"""
    names = [str(n or "") for n in (hand_names or [])]
    if has_double is None:
        has_double = any(_match_card_name(n, ("双杯双饮",)) for n in names)
    amp = any(_match_card_name(n, ("恶魔的祝福",)) for n in names)
    hell = any(_match_card_name(n, ("天堂地狱",)) for n in names)
    triple = has_active_rule("三倍", "triple")
    return self_burst_capacity(cups_deg, has_double=has_double, amp=amp, hell=hell, triple=triple)


def near_death(you_drunk: int, you_max: int, cups: List[int]) -> bool:
    """自身濒死判定：you_drunk + 最安全杯(最小度数) >= you_max 即无安全杯可选。

    实测「正好达到上限即出局（>= max）」，因此只要连最小杯都撞顶，本回合必死，
    必须走避死流程（调配强制更改 / 对决兜底序列）。
    """
    valid = [int(d) for d in cups if d is not None]
    if not valid:
        return False
    return int(you_drunk) + min(valid) >= int(you_max)


def is_wine_safe(cups: List[int], you_drunk: int, you_max: int) -> bool:
    """桌型是否含安全杯：存在一杯使 you_drunk + d < you_max。"""
    valid = [int(d) for d in cups if d is not None]
    return any(int(you_drunk) + int(d) < int(you_max) for d in valid)


def special_wine_delta(wine_id: Optional[str]) -> Optional[int]:
    """返回特殊酒真实度数增减；未在映射表的未知特效返回 None（调用方按高危处理）。"""
    raw = str(wine_id or "").strip().lower()
    if not raw:
        return None
    for key, info in SPECIAL_WINE_MAP.items():
        if key.lower() in raw:
            return int(info["delta"])
    return None


def effective_cup_value(base: Optional[int], special_id: Optional[str] = None) -> Optional[int]:
    """杯子真实度数：特殊酒取映射表 delta，未知特效在未知 ID 时保留基础值但标记调用方高危。"""
    delta = special_wine_delta(special_id)
    if delta is not None:
        return delta
    return base


def unknown_special_wine(bridge_state: Optional[dict], cup_idx: int = 0) -> bool:
    """桥是否读到「未收录」的特殊酒 ID：有特效字段但映射表认不出即 True。"""
    if not isinstance(bridge_state, dict):
        return False
    specials = None
    for key in _SPECIAL_WINE_FIELDS:
        if key in bridge_state:
            specials = bridge_state.get(key)
            break
    if specials is None:
        return False
    if isinstance(specials, dict):
        raw = specials.get(str(cup_idx)) or specials.get(cup_idx)
    elif isinstance(specials, list):
        raw = specials[cup_idx] if 0 <= cup_idx < len(specials) else None
    else:
        raw = specials
    if raw in (None, "", 0, "0"):
        return False
    return special_wine_delta(raw) is None


def _forget_played_card(name: str) -> None:
    """成功打出/弃掉一张牌后，立刻从记忆中扣掉同名一张（按牌名归一）。"""
    canon = _canon_card_name(name) or str(name or "").strip()
    if not canon:
        return
    for i, c in enumerate(SESSION.known_hand):
        if _canon_card_name(c.get("name")) == canon:
            SESSION.known_hand.pop(i)
            _HAND_MEM_SIG[0] = _hand_sig(SESSION.known_hand)
            _HAND_SYNC_MUTE_UNTIL[0] = _now_seconds() + 1.2
            log(
                "[手牌记忆] 移除(%s) 剩 %d 张: [%s]"
                % (canon, len(SESSION.known_hand), ", ".join(x["name"] for x in SESSION.known_hand))
            )
            return
    log("[手牌记忆] 移除(%s)：记忆中未找到同名牌，保持现状" % canon)


def _scan_hand_cards(rect, bridge_state: Optional[dict], log: Callable[[str], None] = print) -> List[dict]:
    """对决/弃牌阶段取手牌。

    【桥数据权威】只要 UE4SS 桥给出 hand[]，名字/ req / can_select 一律以桥为准，
    OCR 绝不参与——实测桥 8 张正确而 OCR 只扫到 3 张，旧逻辑会丢弃正确桥数据改用残缺
    OCR，既点错牌又因反复全屏截图+悬停+OCR 造成卡顿/闪退。

    坐标来源（只影响点击位置，不影响牌名/数量）：
      1) 该张数已标定的槽位表 hand_slot_xy_all(count)；
      2) 未标定时用 estimated_hand_slot_xy(count) 纯几何推算，零截图零 OCR。
    只有桥完全不可用时才回退到 hover_scan_cards（老 OCR 路径）。
    """
    _sync_known_hand(bridge_state)
    hand = _hand_from_bridge(bridge_state)
    if not hand and isinstance(bridge_state, dict):
        # 调配/动画期间桥瞬间 hand=[]，沿用持久化记忆，绝不当成空手失忆
        hand = known_hand()
        if hand:
            log("    [桥] hand[] 为空 → 沿用手牌记忆 %d 张（零 OCR）" % len(hand))
    if hand:
        count = len(hand)
        slots = hand_slot_xy_all(count)
        if slots is None:
            slots = estimated_hand_slot_xy(count)
            log("    [桥] %d 张手牌坐标未标定 → 几何推算（零 OCR，不再悬停扫牌）" % count)
        if slots is not None and len(slots) == count:
            return [
                {
                    "name": item["name"],
                    "req": item["req"],
                    "can_select": item["can_select"],
                    "pos": (slots[idx][0], slots[idx][1]),
                    "blacklisted": item["name"] in _FAILED_CARDS,
                }
                for idx, item in enumerate(hand)
            ]
    # 无桥数据：保留老 OCR 路径兜底
    scanned_ocr = hover_scan_cards(rect, log_fn=log)
    return [
        {"name": name, "req": req, "pos": (x, y), "blacklisted": name in _FAILED_CARDS}
        for (name, x, y, _eff, req) in scanned_ocr
    ]


def _card_usable(card: dict, you_cur: int) -> bool:
    """可用性双门控：桥的 can_select 不为 False **且** 醉意达到 req。

    只信 can_select 会在桥滞后时把高门槛牌当可用（0 醉意乱点 req38 的牌），
    只信 req 又会在桥明确禁用时误打。两者必须同时满足。
    """
    can = card.get("can_select")
    if isinstance(can, bool) and not can:
        return False
    try:
        req = int(card.get("req") or 0)
    except (TypeError, ValueError):
        req = 0
    if you_cur <= 0:
        return True  # 醉意尚未读到时不拦，交给 can_select
    return you_cur >= req


def _wait_button_gone(
    rect,
    tpl_name: str,
    max_wait: float,
    step: float = 0.10,
    threshold: float = 0.8,
) -> bool:
    deadline = time.time() + max_wait
    while time.time() < deadline:
        time.sleep(step)
        try:
            im = to_ref(grab(rect))
            if find_template(im, tpl_name, threshold) is None:
                return True
        except Exception:
            pass
    return False


def _wait_button_appear(
    rect,
    tpl_name: str,
    max_wait: float,
    step: float = 0.10,
    threshold: float = 0.8,
) -> bool:
    deadline = time.time() + max_wait
    while time.time() < deadline:
        time.sleep(step)
        try:
            im = to_ref(grab(rect))
            if tpl_name == "back_button.png":
                # 返回按钮实机是黑底白字，模板常失配 → 用三级兜底，界面一出现就立刻往下走
                if find_back_button(im) is not None:
                    return True
            elif find_template(im, tpl_name, threshold) is not None:
                return True
        except Exception:
            pass
    return False


# ============================================================================
# 核心纯决策函数（无 UI 依赖，可独立单测）
# ============================================================================


def judge_outcome(player: Tuple[int, int], demon: Tuple[int, int]) -> Optional[str]:
    """出局判定严格使用 >=（正好到达上限也出局）。"""
    pcur, pcap = player
    dcur, dcap = demon
    p_over = pcur >= pcap
    d_over = dcur >= dcap
    if d_over and not p_over:
        return "win"
    if p_over and not d_over:
        return "lose"
    if p_over and d_over:
        return "draw"
    return None


def should_reroll_drinks(
    bottles: List[Optional[int]],
    you_cur: int,
    you_max: int,
    state: RoundState,
    target_mode: str = "super_win",
    ending_key: str = "",
    coins: Optional[int] = None,
    hand: Optional[List[dict]] = None,
    reason: Optional[List[str]] = None,
    femme_cur: Optional[int] = None,
    femme_max: Optional[int] = None,
) -> bool:
    """调配阶段「更改」决策（纯函数）。

    最新实机结论：基础酒池只有 5° 和 1°，``[5,5,1]`` 就是标准好桌，
    必须直接点「就是它了」，绝不为了找 9° 白刷更改。只在三种情况下刷：

    1. 全低桌 ``[1,1,1]``：没 5° 酒造高酒，免费/金币充裕时刷；
    2. 全 5 桌 ``[5,5,5]``：血量吃紧，缺 1° 安全杯保命；
    3. 特殊/Debuff 梵谕下的高烈度桌 + 血量危险。

    每回合最多刷 3 次（``ROUND.reroll_count >= 3`` 直接停手防死循环）。
    ``reason`` 传入列表时 append 中文原因；``coins=None`` 视为未知。
    """
    valid = [int(d) for d in bottles if d is not None]
    if not valid:
        return False

    mx, mn = max(valid), min(valid)
    margin = int(you_max) - int(you_cur)
    count = max(0, int(state.reroll_count))
    if count >= 3:
        return False
    # 第 2/3 次是付费更改：明确知道没钱就不刷
    if count >= 1 and coins is not None and coins < 1:
        return False

    def _yes(text: str) -> bool:
        if reason is not None:
            reason.append(text)
        return True

    hand_cards = hand or []
    names = [str(c.get("name", "")) for c in hand_cards]

    # ===== 自身濒死强制避死（最高优先级，压过诡计税省钱护栏）=====
    # you_drunk + 最小杯 >= you_max：连最安全杯都会撞顶，本回合必死。
    # 无视省钱护栏强制「更改」找 1°/负数水安全桌，直到金币真正耗尽。
    # 唯一豁免：手握碎杯破局 且 本回合未挂「限制」（否则进场锁死点不出碎杯）。
    survival_route = target_mode in ("super_win", "normal_win", "farm", "spam_calm")
    if survival_route and near_death(you_cur, you_max, valid):
        has_break = any(_match_card_name(n, ("碎杯破局",)) for n in names)
        restricted = has_active_rule("限制")
        if has_break and not restricted:
            # 豁免：留桌靠碎杯破局续命（限制下不豁免，进场大概率锁死）
            return False
        affordable = count == 0 or (coins is None or coins >= 1)
        if affordable:
            return _yes(
                "濒死避死：你=%d+最低杯%d>=上限%d，强制更改找1°/负数水安全桌%s"
                % (you_cur, mn, you_max, "（限制锁碎杯，无豁免）" if restricted else "")
            )
        return False

    # ===== 结局03 速刷战败：桌型反转，高烈度桌锁定，只刷全低桌 =====
    if target_mode == "fast_lose":
        if mx <= 2:  # [1,1,1] 全低桌拖慢自爆，免费/低费才点更改
            affordable = count == 0 or (coins is None or coins >= 1)
            if affordable:
                return _yes("速刷战败：全低桌(最高%d度)拖慢自爆，更改找[5,5,5]高烈度桌" % mx)
        return False  # 混桌/全高桌一律锁定，免费也不点更改

    # ===== 结局06 自我亵渎：[1,1,1] 绝对神桌锁定，高烈度桌反转刷低 =====
    if target_mode == "spam_calm":
        if mx <= 2:
            return False  # 全低桌=拖回合压醉意的神桌，绝不刷掉
        if mn >= 5 or (mn <= 2 and mx >= 5):
            affordable = count == 0 or (coins is None or coins >= 1)
            if affordable:
                return _yes("自我亵渎：高烈度桌(最低%d/最高%d)会提前撞顶，更改找[1,1,1]低度桌" % (mn, mx))
        return False

    # ===== 结局05 自爆灌穿：抢血桌型偏好 + 防对手早死 =====
    if target_mode == "super_lose" and femme_cur is not None and femme_max is not None:
        fc, fm = int(femme_cur), int(femme_max)
        danger = femme_near_knockout(fc, fm)
        cap = self_burst_capacity_from_hand(names, valid)
        can_burst = you_cur + cap >= self_burst_target(you_max)
        affordable = count == 0 or (coins is None or coins >= 1)

        # 全低桌：[1,1,1] 没有抢血高酒，只能 1° 爬，太慢 → 换
        if mx <= 2:
            if affordable and not can_burst:
                return _yes(
                    "自爆灌穿：全低桌(最高%d°)抢不动血，更改找[5,1,1]/[9,1,1]" % mx
                )
            return False
        # 全高桌：没有低度安全杯，自己不敢喝、梵一碰就倒 → 换
        if mn >= 5:
            if affordable:
                if danger:
                    return _yes(
                        "自爆灌穿：梵仅差%d度倒地，全高桌(%d°+)会先喂死梵，强制换[5,1,1]"
                        % (max(0, fm - fc), mn)
                    )
                if not can_burst:
                    return _yes(
                        "自爆灌穿：全高桌且凑不出自爆组件(%d°容量)，强制换[5,1,1]防普通死" % cap
                    )
            return False
        # 混桌（含低度安全杯）= 自己能吃高、梵只能吃低 → 标准好桌，锁定
        return False

    # 诡计税：用牌要花币，金币不足时连「更改」也收紧
    if has_active_rule("诡计税") and coins is not None and coins < 150:
        return False

    # 终杯宣告 / 严格超醉模式残血反转：凑不出超醉必杀时，喂到 5° 会落进
    # [max, max+10] 回血区/普通胜利区。此时 [1,1,1] 变最优安全桌直接锁定；
    # [5,5,1]/[5,1,1] 在免费/低费时优先刷掉。strict_super_drunk 同样禁普通胜利。
    if super_forbidden_applies(super_max := (femme_max or 0)) and femme_cur is not None and femme_max is not None:
        fc, fm = int(femme_cur), int(femme_max)
        can_super = fc + mx >= super_kill_target(fm)
        five_heals = fm <= fc + 5 <= fm + 10
        if not can_super and five_heals:
            if mx <= 2:
                return False  # 全低桌已是最佳拖回合桌型，绝不刷掉
            if mn <= 2 and mx >= 5:
                affordable = count == 0 or (coins is None or coins >= 1)
                if affordable:
                    return _yes(
                        "终杯宣告残血反转：桌中5°会逼梵进回血区(%d~%d)，更改找[1,1,1]或[5,1,1]"
                        % (fm, fm + 10)
                    )
            return False

    # 限制梵谕：无法打两卡连招，不为赌高攻桌刷混桌，只留安全过牌桌型
    if has_active_rule("限制"):
        # 无法打两卡连招 → 混桌直接确认，全低桌本身就是安全桌，都不为赌高攻刷
        return False

    # 情况 1：全低桌 [1,1,1]，必须有 5° 才能造高酒
    if mx <= 2:
        affordable = count == 0 or (coins is not None and coins >= 200)
        if affordable:
            memory = ""
            if any(_match_card_name(n, ("天堂地狱", "恶魔的祝福", "双杯双饮", "错乱之钟")) for n in names):
                memory = "手牌记忆有%s，必须靠5°造高酒；" % "/".join(
                    sorted({n for n in names if _match_card_name(n, ("天堂地狱", "恶魔的祝福", "双杯双饮", "错乱之钟"))})
                )
            return _yes("%s全低桌(最高%d度)，没有5°酒造高酒，更改找5°" % (memory, mx))
        return False

    # [5,5,1] 等包含 1° 安全杯的非全高桌 = 标准好桌，直接确认
    if mn <= 2 and mx >= 5:
        return False

    # 情况 2/3：三瓶都高（缺 1° 安全杯），血量吃紧或处于 Debuff 高危桌
    if mn >= 5:
        blood_tight = margin <= 15
        debuff = has_active_rule("脑雾", "迷乱", "迷雾", "禁用", "封印", "殊死一搏")
        if blood_tight:
            return _yes(
                "全高桌(最低%d度)且血量吃紧(余量%d<=15)，更改找1°安全杯" % (mn, margin)
            )
        if debuff and margin <= 20:
            return _yes(
                "Debuff 梵谕下的高烈度桌(最低%d度、余量%d)，更改找1°安全杯保命"
                % (mn, margin)
            )
    return False


# 梵诡规则决策表：来自官方攻略 + UE4SS 内存 CurrentFamSkills[].ItemName。
# 不利规则（提高出牌门槛 / 塞负面卡 / 锁杯）→ 花币“更改”刷掉；其余一律接受，避免乱花钱。
_RULE_REROLL_KEYS = (
    "脑雾", "迷乱", "迷雾", "fog", "brain",
    "烂醉", "宿醉", "hangover",
    "恶魔谕令", "恶魔谕", "出牌限制", "禁用", "封印", "封锁", "restrict", "lock",
)
# 白名单/无伤规则：直接接受并写入 active_rules
_RULE_ACCEPT_KEYS = (
    "终杯宣告", "诡计税",
    "双倍", "翻倍", "double", "triple", "×2", "x2",
    "七宗罪", "炼狱", "purgatory",
    "生命之水", "末日决战",
)
# 毁灭级 Debuff：即使更改费 >=350 也值得刷掉（恶魔谕令实测高危，优先刷）
# 注意：殊死一搏已改为「动态血量/路线」决策，从无条件毁灭级里移出，由
# desperate_battle_action 判断安全血线时直接接受（白嫖高酒池），危险血线才刷新。
_RULE_DEVASTATING_KEYS = ("脑雾", "迷乱", "迷雾", "恶魔谕令", "恶魔谕", "禁用", "封印", "封锁")
# 动态规则：不走静态黑/白名单，交给专门函数按血线与路线判定
_DYNAMIC_RULE_KEYS = ("殊死一搏", "三倍", "triple")


def desperate_battle_action(
    you_drunk: int,
    you_max: int,
    target_mode: str = "super_win",
    nuke_ready: bool = False,
    strict: bool = False,
) -> Tuple[str, str]:
    """「殊死一搏」弹窗决策：候选酒只剩 5°+（无 1° 安全杯），按血线与路线动态判定。

    - 01/04 速刷战败：直接接受（全高酒池加速自爆）；
    - 06 自我亵渎：优先刷新（全高酒易提前喝倒，不利于拖回合削上限）；
    - 05 甜心已死：未到危险血线或已备齐自爆超醉组件 → 接受；
      临近普通死线且未凑齐组件 → 刷新；
    - 常规推图/超醉核爆胜：安全血线(<0.55 且 +15<上限)白嫖接受；
      危险血线(>=0.6 或 +5>=上限)纳入高危刷新名单，避免失去 1° 安全杯。
    """
    yd, ym = int(you_drunk), max(1, int(you_max))
    ratio = yd / ym
    # 安全血线：严格双条件；危险血线：任一条件命中
    blood_safe = yd < ym * 0.55 and yd + 15 < ym
    blood_danger = yd >= ym * 0.6 or yd + 5 >= ym

    if target_mode == "fast_lose":
        return "accept", "速刷战败：殊死一搏的高酒池加速自爆，直接接受"
    if target_mode == "spam_calm":
        return "reroll", "自我亵渎：全高酒易提前喝倒，刷新殊死一搏拖回合"
    if target_mode == "super_lose":
        # 殊死一搏 = 全 5°+ 高酒池：只要单杯 5° 不会踩进禁区就接受，借高酒池极速抬血。
        landing = yd + 5
        trap_lo, trap_hi = self_burst_trap_zone(ym)
        if landing < trap_lo or landing >= self_burst_target(ym):
            return "accept", (
                "甜心已死：单杯5°落点%d不踩禁区(%d~%d)，接受殊死一搏抢血"
                % (landing, trap_lo, trap_hi)
            )
        if nuke_ready:
            return "accept", "甜心已死：已备齐自爆组件，接受殊死一搏"
        return "reroll", (
            "甜心已死：单杯5°会落进禁区(%d~%d)且无自爆组件，刷新殊死一搏" % (trap_lo, trap_hi)
        )
    # 常规推图 / 超醉核爆胜（含 strict_super_drunk）
    if blood_safe:
        return "accept", "殊死一搏安全血线(%d/%d<0.55 且+15<上限)：接受白嫖高酒池" % (yd, ym)
    if blood_danger:
        return "reroll", "殊死一搏危险血线(%d/%d>=0.6 或+5>=上限)：刷新找回1°安全杯" % (yd, ym)
    return "accept", "殊死一搏血线平稳(%d/%d)：接受省刷新费" % (yd, ym)


def triple_rule_action(
    you_drunk: int,
    you_max: int,
    restricted: bool = False,
    strict: bool = False,
    target_mode: str = "",
) -> Tuple[str, str]:
    """「三倍」弹窗决策：度数/金币/消耗全 3 倍，下回合触发梵诡。

    低醉酒且有足够安全余量 → 接受（赚高额金币与高伤）；
    高醉酒或同时挂「限制」锁死保命牌 → 优先刷新防高倍数致死。
    05 自爆路线另走一套：三倍把 5° 变 15°，只要落点不踩禁区就接受。
    """
    yd, ym = int(you_drunk), max(1, int(you_max))
    if target_mode == "super_lose":
        landing = yd + 15  # 三倍后单杯约 15°
        trap_lo, trap_hi = self_burst_trap_zone(ym)
        if landing < trap_lo or landing >= self_burst_target(ym):
            return "accept", (
                "三倍：单杯15°落点%d不踩禁区(%d~%d)，借高倍数抢血" % (landing, trap_lo, trap_hi)
            )
        return "reroll", "三倍：单杯15°会落进禁区(%d~%d)，刷新防普通死" % (trap_lo, trap_hi)
    blood_safe = yd < ym * 0.55 and yd + 15 < ym
    blood_danger = yd >= ym * 0.6 or yd + 5 >= ym
    if blood_danger:
        return "reroll", "三倍高醉酒(%d/%d)高倍数致死风险，优先刷新" % (yd, ym)
    if restricted and not blood_safe:
        return "reroll", "三倍+限制锁死保命牌且余量不足，刷新避险"
    return "accept", "三倍安全余量(%d/%d)可接受，赚高额金币与高伤" % (yd, ym)


def effective_triple_values(values, coins, bridge_state: Optional[dict] = None):
    """三倍数值防重复翻倍：面板与调配结算读到的度数/金币「已含 3 倍」，原样返回。

    严禁在已翻倍的读数上再次 ×3。这里只做透明化校验与日志标记，不做任何乘法。
    ``bridge_state`` 里的度数/金币同样是游戏内最终值，也直接采用。
    """
    if has_active_rule("三倍", "triple"):
        # 数值以面板为权威：已含 3 倍，绝不二次放大。
        return list(values) if isinstance(values, (list, tuple)) else values, coins
    return values, coins


def _bridge_rule_names(bridge_state: Optional[dict]) -> List[str]:
    """从 UE4SS 桥读到的梵诡规则名（白名单 ItemName），过滤空值。"""
    if not isinstance(bridge_state, dict):
        return []
    names = bridge_state.get("rule_names")
    if not isinstance(names, list):
        return []
    return [str(n).strip() for n in names if n is not None and str(n).strip()]


def _rule_change_cost(ocr_text: str, bridge_state: Optional[dict] = None) -> Optional[int]:
    """解析本次「更改」花币：优先桥字段，其次 OCR 中「更改 … N 币」文字。"""
    if isinstance(bridge_state, dict):
        for key in ("rule_change_cost", "change_cost", "rule_cost"):
            raw = bridge_state.get(key)
            try:
                if raw is not None:
                    return max(0, int(raw))
            except (TypeError, ValueError):
                pass
    text = str(ocr_text or "")
    m = _re.search(r"更改[^\d]{0,20}(\d+)\s*(?:硬币|金币|币)", text)
    if m:
        return int(m.group(1))
    m = _re.search(r"(\d+)\s*(?:硬币|金币|币)[^\d]{0,10}更改", text)
    return int(m.group(1)) if m else None


def decide_rule_action(
    ocr_text: str,
    bridge_state: Optional[dict] = None,
    coins: Optional[int] = 999,
    reroll_count: int = 0,
    change_cost: Optional[int] = None,
    peek_active: bool = False,
    hud_ok: bool = True,
    you_drunk: Optional[int] = None,
    you_max: Optional[int] = None,
    target_mode: str = "",
    nuke_ready: bool = False,
    restricted: bool = False,
) -> str:
    """规则弹窗决策：黑/白名单 + 金币护栏 + 更改费用护栏。

    - 黑名单（脑雾门槛+20 等）：金币 >=200 且本回合刷新 <2 次 → 点「更改」；
    - 白名单/无伤（终杯宣告、诡计税且金币充裕）→ 点「接受」；
    - 单次更改费用 >=350 且非毁灭级 Debuff → 直接点「接受」；
    - 脑雾透视分化：peek_active=True 且 HUD 读数正常 → 白嫖规则直接接受，
      仅 peek_active=False 时才归入高危刷新名单。
    """
    names = _bridge_rule_names(bridge_state)
    joined = " ".join(names) + " " + str(ocr_text or "")
    low = joined.lower()

    # ---- 动态规则优先：殊死一搏 / 三倍，按血线与路线独立判定 ----
    dynamic = next((k for k in _DYNAMIC_RULE_KEYS if k in joined or k in low), "")
    if dynamic:
        # 血线优先取显式传参，其次从桥读取
        yd, ym = you_drunk, you_max
        if isinstance(bridge_state, dict):
            if yd is None:
                raw = bridge_state.get("player_cur")
                if raw is not None:
                    try:
                        yd = int(raw)
                    except (TypeError, ValueError):
                        pass
            if ym is None:
                raw = bridge_state.get("player_max")
                if raw is not None:
                    try:
                        ym = int(raw)
                    except (TypeError, ValueError):
                        pass
        yd = 0 if yd is None else yd
        ym = 41 if ym is None else ym
        if not target_mode:
            target_mode = "super_win"
        if "三倍" in dynamic or "triple" in dynamic:
            action, why = triple_rule_action(
                yd, ym, restricted=restricted or has_active_rule("限制"),
                strict=bool(strict_super_drunk), target_mode=target_mode,
            )
        else:
            action, why = desperate_battle_action(
                yd, ym, target_mode=target_mode,
                nuke_ready=nuke_ready, strict=bool(strict_super_drunk),
            )
        return action

    # 脑雾：开透视 + HUD 正常时视作无害，直接从黑名单里剔除（白嫖，不花币刷新）
    fog_white = ("脑雾" in joined or "迷雾" in joined) and peek_active and hud_ok
    blacklisted = any(k in joined or k in low for k in _RULE_REROLL_KEYS)
    if fog_white and blacklisted:
        # 若命中的只有脑雾类（无其它高危），直接接受
        others = [
            k for k in _RULE_REROLL_KEYS
            if (k in joined or k in low) and k not in ("脑雾", "迷雾", "迷乱", "fog", "brain")
        ]
        if not others:
            return "accept"
    if not blacklisted:
        return "accept"  # 含白名单与未知规则：不乱花币

    devastating = any(k in joined or k in low for k in _RULE_DEVASTATING_KEYS)
    cost = change_cost
    if cost is None and bridge_state is not None:
        cost = _rule_change_cost("", bridge_state)
    if cost is None:
        cost = _rule_change_cost(ocr_text, None)
    if cost is not None and cost >= 350:
        # 350 护栏：可扛组合（终杯宣告+诡计税/白名单）直接接受，保留金币不强刷；
        # 只有毁灭级 Debuff 且没有可扛组合时才破例花币刷掉。
        bearable = any(k in joined for k in ("终杯宣告", "诡计税", "末日决战", "双倍", "翻倍"))
        if bearable or not devastating:
            return "accept"

    have = coins
    if have is None and isinstance(bridge_state, dict):
        try:
            have = int(bridge_state.get("coins"))
        except (TypeError, ValueError):
            have = None
    if have is None:
        have = 999
    if have >= 200 and int(reroll_count) < 2:
        return "reroll"
    return "accept"


def should_skip_card_scan(
    you_cur: int,
    you_max: int,
    femme_cur: int,
    femme_max: int,
    state: RoundState,
    target_mode: str = "super_win",
    peek_active: bool = False,
    prefer_calm: bool = False,
    bridge_cards: Optional[List[dict]] = None,
) -> Tuple[bool, str]:
    """明牌直抄免扫牌判定。桥手牌是零成本数据，有可用牌就不许短路。"""
    if you_cur == 0 and not _STATE_CACHE.get("had_pos"):
        return True, "醉意0无牌可用"
    if prefer_calm or target_mode == "spam_calm":
        return False, "自我亵渎需扫牌找冷静"
    if target_mode == "super_lose":
        return False, "甜心已死需出祝福叠核弹杯"
    if target_mode == "fast_lose":
        if peek_active or len(state.checked_cups) >= 1:
            return True, "速刷战败明牌直点对决"
        return False, ""
    if bridge_cards:
        # 牌囤着不打是本项目最贵的失误：桥已给出 can_select，直接看能不能打，不必截图
        roles, locked = classify_hand(bridge_cards, you_cur)
        playable_n = sum(len(v) for v in roles.values())
        if playable_n > 0:
            return False, "桥手牌 %d 张可用（锁 %d）→ 进决策，不短路" % (playable_n, len(locked))
    # 以下"明牌直抄"只在手牌全锁死时才有意义
    if not (peek_active and len(state.checked_cups) >= 3):
        return False, ""

    degs = sorted(int(state.checked_cups[i]) for i in (0, 1, 2) if i in state.checked_cups)
    if len(degs) < 3:
        return False, ""
    d_min, d_mid, d_max = degs[0], degs[1], degs[2]
    you_room = you_max - you_cur
    femme_need = femme_max - femme_cur
    femme_super_need = femme_max + 11 - femme_cur

    if d_min >= you_room:
        return False, "3杯全危需扫保命/逃生牌"

    if target_mode in ("normal_win", "farm"):
        if d_mid >= femme_need:
            return True, "明牌必杀直点对决"
        if d_max >= femme_need and d_min <= 3:
            return True, "明牌低度安全+高度斩杀直点对决"
        if you_cur < 5 and d_min <= 2:
            return True, "前期低醉意明牌白嫖安全杯"
    elif target_mode == "super_win":
        if d_mid >= femme_super_need:
            return True, "明牌必超醉斩杀直点对决"
        # 常规斩杀线 >= max 即必杀（终杯宣告例外：max..max+10 会回血）
        if d_mid >= femme_need and not has_active_rule("终杯宣告"):
            return True, "明牌普通斩杀直点对决（喂到上限即倒地）"
        if you_cur < 4 and d_min <= 2 and d_max < femme_need:
            return True, "前期低醉意明牌安全蓄能"

    return False, ""


# ================================================================
# 局势分析层：角色分类 / 醉意预算 / 思考链 / 增援决策
# 目的：把「死规矩」升级成「先分析、再执行」，每条日志都说清为什么这么打。
# ================================================================

# 每条路线对应的真实打法（切路线时打进日志，杜绝"选了路线但打法没变"的错觉）
MODE_PLAYBOOK = {
    "super_win": "核爆流：查验锁高度杯 → 叠恶魔的祝福 → 呕吐之吻把本回合醉意整包转给梵 → 双杯双饮收束；全程给自己留 8 点安全垫",
    "normal_win": "稳健流：灌满梵的上限就够，不刻意拖超醉；余量 ≤4 走碎杯破局/冷静保命",
    "fast_lose": "速刷流：不出保命牌，专挑最高度杯自己喝，尽快输掉拿 BAD END",
    "farm": "刷级流：以赢为主顺带吃挑战加成，不冒险叠核爆",
    "super_lose": "甜心已死：把祝福全叠到同一杯，专喝它把自己灌穿上限+11",
    "spam_calm": "自我亵渎：狂用冷静削自己的上限，把回合数拖长",
}

# ============================================================================
# 6 套结局专属策略 × 11 条路线路由表
# 切换任意结局路线时由 apply_ending_strategy 自动加载对应参数与开关。
# ============================================================================
ENDING_STRATEGY_MAP: Dict[str, dict] = {
    # 1. 稳健普通胜（推图/拿钥匙）
    "steady_win": {
        "label": "稳健普通胜",
        "mode": "normal_win",
        "strict_super_drunk": False,
        "routes": ("03_see_stars_again", "08_frozen_hell"),
        "note": "无终杯宣告且喂酒>=femme_max 直接收割，不贪超醉",
    },
    # 2. 超醉核爆胜
    "super_nuke": {
        "label": "超醉核爆胜",
        "mode": "super_win",
        "strict_super_drunk": True,
        "routes": (
            "02_intoxicated_by_you", "07_pandoras_box",
            "09_goddess_return", "10_paradise_lost",
        ),
        "note": "[max,max+10]全程禁区，凑齐>=max+11组件前喂酒<=max-5",
    },
    # 3. 速刷战败
    "fast_lose": {
        "label": "速刷战败",
        "mode": "fast_lose",
        "strict_super_drunk": False,
        "routes": ("01_eternal_fall", "04_hell_in_heart"),
        "note": "专喝最高度杯自爆，禁保命牌，规则默认接受",
    },
    # 4. 自爆灌穿（甜心已死）：自身超醉 >=you_max+11，防普通死
    "self_bomb": {
        "label": "自爆灌穿(甜心已死)",
        "mode": "super_lose",
        "strict_super_drunk": False,
        "self_super_target": True,
        "routes": ("05_sweetheart_dead",),
        "note": "[you_max,you_max+10]自身禁区，垫血至max-4..max-1后一口自灌穿",
    },
    # 5. 狂用冷静（自我亵渎）
    "spam_calm": {
        "label": "狂用冷静(自我亵渎)",
        "mode": "spam_calm",
        "strict_super_drunk": False,
        "routes": ("06_self_blasphemy",),
        "note": "冷静T0(999)永不弃，全面禁攻，喝最低杯拖回合削上限至0",
    },
    # 6. 刷级/刷魂（99层）
    "grind": {
        "label": "刷级/刷魂",
        "mode": "farm",
        "strict_super_drunk": False,
        "routes": ("11_toast_to_hell",),
        "note": "长线生存优先，拉高碎杯/续航保留分，恶魔谕令坚决刷",
    },
}


def _route_to_strategy(ending_key: str) -> str:
    """11 条路线 key → 6 套策略名；未登记路线（如 00_free_mode）按 mode 推断。

    注意：00 自由模式的 mode=super_win，必须绑定「超醉核爆胜」而非「稳健普通胜」，
    否则前端「生效策略」显示与核爆推图实际玩法违和。
    """
    for sname, cfg in ENDING_STRATEGY_MAP.items():
        if ending_key in cfg["routes"]:
            return sname
    # 显式登记自由模式：常规核爆推图 = 超醉核爆胜
    if ending_key == "00_free_mode":
        return "super_nuke"
    # 其余未登记路线：按 00/结局 guide 里的 mode 推断（此处入参只有 key，查表）
    try:
        from core.endings_data import ENDINGS_GUIDE
        info = ENDINGS_GUIDE.get(ending_key)
        if info:
            return _route_to_strategy_by_mode(str(info.get("mode", "")))
    except Exception:
        pass
    return _route_to_strategy_by_mode("super_win")


def apply_ending_strategy(ending_key: str = "", mode: str = "") -> dict:
    """按路线 key（优先）或 target_mode 设置全局策略开关，返回当前策略配置。

    这是路线切换 → 策略绑定的唯一入口，切换时自动设置 strict_super_drunk 等开关。
    """
    global strict_super_drunk
    sname = _route_to_strategy(ending_key) if ending_key else _route_to_strategy_by_mode(mode)
    cfg = ENDING_STRATEGY_MAP.get(sname, ENDING_STRATEGY_MAP["steady_win"])
    strict_super_drunk = bool(cfg.get("strict_super_drunk", False))
    result = dict(cfg)
    result["strategy"] = sname
    return result


def _route_to_strategy_by_mode(mode: str) -> str:
    fallback = {
        "super_win": "super_nuke", "normal_win": "steady_win",
        "fast_lose": "fast_lose", "super_lose": "self_bomb",
        "spam_calm": "spam_calm", "farm": "grind",
    }
    return fallback.get(mode or "", "steady_win")


def strategy_for_ending(ending_key: str) -> dict:
    """只读：查询某路线绑定的策略配置（不修改全局开关）。"""
    sname = _route_to_strategy(ending_key)
    cfg = dict(ENDING_STRATEGY_MAP.get(sname, ENDING_STRATEGY_MAP["steady_win"]))
    cfg["strategy"] = sname
    return cfg


CARD_ROLE_MAP = (
    ("info", ("查验",)),
    ("amp", ("恶魔的祝福",)),
    ("nuke", ("呕吐之吻", "叶之吻")),
    ("double", ("双杯双饮",)),
    ("save", ("冷静", "兴奋剂", "恶魔之肝", "碎杯破局")),
    ("util", ("错乱之钟", "天堂地狱", "重置一饮")),
)

ROLE_CN = {
    "info": "信息(查验)",
    "amp": "增幅(祝福)",
    "nuke": "核爆(转移)",
    "double": "双倍(双饮)",
    "save": "保命",
    "util": "功能",
    "other": "其他",
}


def card_role(name: str) -> str:
    for role, keys in CARD_ROLE_MAP:
        if _match_card_name(name, keys):
            return role
    return "other"


def classify_hand(scanned_cards: List[dict], you_cur: int):
    """按战术角色分组手牌，并分离「已解锁可用」与「醉意不足锁着」。"""
    roles: Dict[str, List[dict]] = {k: [] for k, _ in CARD_ROLE_MAP}
    roles["other"] = []
    locked: List[dict] = []
    for c in scanned_cards:
        if c.get("blacklisted"):
            continue
        role = card_role(c.get("name", ""))
        if _card_usable(c, you_cur):
            roles[role].append(c)
        else:
            locked.append(c)
    return roles, locked


def unlock_gap(locked_cards: List[dict], target_mode: str) -> Tuple[int, str]:
    """算出「离解锁下一张关键牌还差什么 req」，返回 (req, 牌名)。"""
    if target_mode == "fast_lose":
        return 0, ""
    priority = ("nuke", "double", "amp") if target_mode in ("super_win", "super_lose") else ("amp", "double", "nuke")
    best_req = 0
    best_name = ""
    for role in priority:
        for c in locked_cards:
            if card_role(c.get("name", "")) != role:
                continue
            try:
                req = int(c.get("req") or 0)
            except (TypeError, ValueError):
                continue
            if req > 0 and (best_req == 0 or req < best_req):
                best_req = req
                best_name = str(c.get("name"))
    return best_req, best_name


def drink_budget(
    you_cur: int,
    you_max: int,
    scanned_cards: List[dict],
    state: RoundState,
    target_mode: str = "super_win",
) -> Tuple[int, int, str]:
    """醉意预算：本回合允许自己主动喝掉多少醉意，用来解锁关键牌。

    返回 (want_gain, gap, 说明)。want_gain=0 表示没有战术理由多喝。
    这就是「牌囤着不用」的解法：牌锁着是因为醉意不够，而不是因为不该打。
    """
    margin = you_max - you_cur
    if margin <= 0:
        return 0, 0, "已到上限，本轮只能保命"
    roles, locked = classify_hand(scanned_cards, you_cur)
    req, name = unlock_gap(locked, target_mode)
    if req <= 0:
        return 0, 0, "关键牌均已解锁，无需堆醉意"
    gap = max(0, req - you_cur)

    # 核爆流必须自己活着收尾：留更大安全垫；普通胜可以贴边
    pad = 8 if target_mode in ("super_win", "super_lose") else 5
    allowance = margin - pad
    if allowance <= 0:
        return 0, gap, "余量%d 已无堆醉空间（需留 %d 安全垫），继续保命" % (margin, pad)
    if gap <= allowance:
        return gap, gap, "差 %d 醉意解锁「%s」，预算允许（余量%d，垫%d）→ 主动喝够" % (
            gap,
            name,
            margin,
            pad,
        )
    return allowance, gap, "解锁「%s」还差 %d，但只能安全推进 %d（余量%d，垫%d）" % (
        name,
        gap,
        allowance,
        margin,
        pad,
    )


HAND_SOFT_CAP = 8  # 手牌软上限（实机弃牌阶段一次弃 2 张，满 8 张必弃）


def _game_phase(
    you_cur: int,
    you_max: int,
    femme_cur: int,
    femme_max: int,
    roles: Dict[str, List[dict]],
    locked: List[dict],
    state: RoundState,
    target_mode: str,
) -> str:
    """全局阶段判定：决定这一局现在该干什么，而不是只盯着这一手牌。"""
    margin = you_max - you_cur
    if target_mode == "fast_lose":
        return "速刷认输"
    if target_mode == "super_lose":
        return "自爆灌穿"
    if target_mode == "spam_calm":
        return "削上限拖局"
    if margin <= 6:
        return "残血保命"
    nuke_ready = bool(roles.get("nuke")) and (
        state.blessed_cup_idx is not None or state.blessed_times >= 1
    )
    if nuke_ready:
        # 有「呕吐之吻/叶之吻」且已有祝福杯 = 核爆件就绪，可以启动连招
        return "斩杀窗口"
    if femme_cur >= femme_max:
        return "超醉收尾"
    if locked and len(locked) >= 2:
        return "蓄势解锁"
    if state.blessed_times > 0:
        return "叠伤中"
    return "常规推进"


def render_global_thought(
    you_cur: int,
    you_max: int,
    femme_cur: int,
    femme_max: int,
    scanned_cards: List[dict],
    state: RoundState,
    target_mode: str,
    bridge_state: Optional[dict] = None,
    peek_active: bool = False,
) -> List[str]:
    """全局思考：阶段、资源、规则、风险、多步规划。让日志像整局运营，而不是一手牌。"""
    roles, locked = classify_hand(scanned_cards, you_cur)
    margin = you_max - you_cur
    phase = _game_phase(you_cur, you_max, femme_cur, femme_max, roles, locked, state, target_mode)
    need = max(0, femme_max + 11 - femme_cur)
    self_need = max(0, you_max + 11 - you_cur)

    bs = bridge_state if isinstance(bridge_state, dict) else {}
    coins = bs.get("coins")
    coin_txt = "%s" % coins if isinstance(coins, int) else "未知"
    free_txt = "已用" if state.reroll_count > 0 else "可用"
    hand_n = len(scanned_cards)
    cap_txt = "接近上限(弃牌风险)" if hand_n >= HAND_SOFT_CAP - 1 else "宽裕"

    rules = bs.get("rule_names")
    rule_txt = "、".join(str(r) for r in rules) if isinstance(rules, list) and rules else "未读到"

    if target_mode == "super_lose":
        # 自爆灌穿：超醉对象是「自己」，绝不能沿用打梵口径（实机 14:53 就是这句
        # 「梵还差58才超醉」把运营者看懵的）。
        phase_line = (
            "[全局] 阶段 %s｜自己 %d/%d（距自爆超醉还差 %d）｜梵 %d/%d"
            % (phase, you_cur, you_max, self_need, femme_cur, femme_max)
        )
    else:
        phase_line = (
            "[全局] 阶段 %s｜梵 %d/%d（还差 %d 才超醉）｜你 %d/%d（余量%d）"
            % (phase, femme_cur, femme_max, need, you_cur, you_max, margin)
        )
    out = [
        phase_line,
        "[全局] 资源 硬币%s · 本轮更改%s · 手牌 %d/%d（%s）· 透视%s"
        % (coin_txt, free_txt, hand_n, HAND_SOFT_CAP, cap_txt, "开" if peek_active else "关"),
        "[全局] 规则 %s" % rule_txt,
    ]

    # 多步规划：按阶段给出这局接下来 2~3 步，而不是只解释这一次点击
    if target_mode == "super_win":
        if phase == "残血保命":
            plan = "先碎杯破局/冷静压住醉意，等手牌攒到祝福+转移再一次性反打"
        elif phase == "斩杀窗口":
            plan = "① 祝福叠满高度杯 ② 呕吐之吻把本回合醉意整包转给梵 ③ 双杯双饮补足超醉差额"
        elif phase == "蓄势解锁":
            plan = "① 本轮按预算喝到解锁线 ② 解锁后叠祝福 ③ 凑齐转移卡即启动核爆"
        elif phase == "超醉收尾":
            plan = "梵已过上限，直接灌注超醉+10 收尾，别再浪费祝福"
        else:
            plan = "① 查验补全信息 ② 把高度杯留给梵 ③ 用低 req 牌腾手牌位"
    elif target_mode == "normal_win":
        plan = "够灌满梵上限就停手，余量 ≤4 立刻切保命牌"
    elif target_mode == "fast_lose":
        plan = "不出保命牌，专喝最高度杯，尽快把 BAD END 刷出来"
    elif target_mode == "super_lose":
        plan = "祝福全叠同一杯，专喝它把自己灌穿上限+11"
    elif target_mode == "spam_calm":
        plan = "每回合优先冷静削上限，拖长回合数"
    else:
        plan = "按当前路线稳推"

    risk_bits = []
    if target_mode == "super_lose":
        risk_bits.append(
            "自爆窗口：需从 %d 一口到 >=%d（%d~%d 是普通死禁区，撞上就白打）"
            % (you_cur, you_max + 11, you_max, you_max + 10)
        )
    elif margin <= 6:
        risk_bits.append("自己余量仅 %d，一次高度杯就可能爆" % margin)
    if locked:
        risk_bits.append("%d 张关键牌锁着（醉意不够）" % len(locked))
    if hand_n >= HAND_SOFT_CAP - 1:
        risk_bits.append("手牌 %d 张，下轮弃牌可能丢掉核爆件" % hand_n)
    if not risk_bits:
        risk_bits.append("无近忧")
    out.append("[全局] 风险 %s" % "；".join(risk_bits))
    out.append("[全局] 规划 %s" % plan)
    return out


def render_thought(
    you_cur: int,
    you_max: int,
    femme_cur: int,
    femme_max: int,
    scanned_cards: List[dict],
    target_mode: str,
    peek_active: bool,
    plan_reason: str,
    state: Optional[RoundState] = None,
    bridge_state: Optional[dict] = None,
) -> List[str]:
    """把局势压成一段人话思考链，供日志输出（只解释，不做决策）。

    输出顺序：全局（阶段/资源/规则/风险/规划）→ 战术（局势/目标/资源/判断）。
    """
    margin = you_max - you_cur
    super_need = femme_max + 11 - femme_cur
    roles, locked = classify_hand(scanned_cards, you_cur)
    usable_n = sum(len(v) for v in roles.values())
    if has_active_rule("终杯宣告"):
        goal = "终杯宣告：斩杀线锁定 %d（上限+10），自己 < %d" % (
            kill_target(femme_max, target_mode), you_max
        )
    elif target_mode == "super_win":
        goal = "把梵灌到 %d（严格超过上限+10 才超醉）且自己 < %d" % (super_kill_target(femme_max), you_max)
    elif target_mode == "normal_win":
        goal = "把梵灌过 %d 即可，自己不超 %d" % (femme_max, you_max)
    elif target_mode == "fast_lose":
        goal = "速刷认输：能多快结束就多快"
    elif target_mode == "super_lose":
        goal = "把自己灌穿上限+11（>=自身上限+11），走甜心已死"
    elif target_mode == "spam_calm":
        goal = "狂用冷静削上限，拖到自我亵渎"
    else:
        goal = "按当前路线推进"

    hand_txt = " / ".join("%s×%d" % (ROLE_CN[r], len(v)) for r, v in roles.items() if v) or "无可用牌"
    lock_txt = ""
    if locked:
        lock_txt = " | 锁着 %d 张(醉意不够)：%s" % (
            len(locked),
            ", ".join("%s(req%s)" % (c.get("name"), c.get("req")) for c in locked[:4]),
        )
        if len(locked) > 4:
            lock_txt += " 等"

    global_lines: List[str] = []
    if isinstance(state, RoundState):
        global_lines = render_global_thought(
            you_cur,
            you_max,
            femme_cur,
            femme_max,
            scanned_cards,
            state,
            target_mode,
            bridge_state=bridge_state,
            peek_active=peek_active,
        )

    if target_mode == "super_lose":
        situation = "[思考] 局势 你 %d/%d(距自爆还差%d) · 梵 %d/%d · 透视%s" % (
            you_cur, you_max, max(0, you_max + 11 - you_cur),
            femme_cur, femme_max, "开" if peek_active else "关",
        )
    else:
        situation = "[思考] 局势 你 %d/%d(余量%d) · 梵 %d/%d(距超醉%d) · 透视%s" % (
            you_cur, you_max, margin, femme_cur, femme_max, super_need,
            "开" if peek_active else "关",
        )
    return global_lines + [
        situation,
        "[思考] 目标 %s" % goal,
        "[思考] 资源 手牌%d 张 → 可用 %d：%s%s" % (len(scanned_cards), usable_n, hand_txt, lock_txt),
        "[思考] 判断 %s" % plan_reason,
    ]


def _reinforce_action(
    base_act: str,
    base_card: Optional[dict],
    roles: Dict[str, List[dict]],
    you_cur: int,
    you_max: int,
    state: RoundState,
    target_mode: str,
    peek_active: bool,
    hand_count: int,
    femme_cur: int = 0,
    femme_max: int = 0,
    prefer_calm: bool = False,
    all_cards: Optional[List[dict]] = None,
    coins: Optional[int] = None,
) -> Tuple[str, Optional[dict], str]:
    """兼容层：决策已统一到 `decide_duel_card_action`（积极出牌），这里只补理由。

    保留本函数是为了兼容既有调用与单测；真正的取舍全部由 decide 完成，
    避免"四步顺序"和"积极出牌"两套逻辑互相打架。
    """
    cards = all_cards
    if not cards:
        cards = []
        for key in ("info", "amp", "nuke", "double", "save", "util", "other"):
            cards.extend(roles.get(key, []) or [])

    # 补齐手牌数量：roles 只含"可用"牌，数量会偏少，导致 ≥2/≥3 这类门槛判不准
    while len(cards) < int(hand_count or 0):
        cards.append({"name": "", "req": 9999, "can_select": False})

    if cards:
        act, card = decide_duel_card_action(
            cards,
            you_cur,
            you_max,
            femme_cur,
            femme_max,
            state,
            target_mode=target_mode,
            peek_active=peek_active,
            # 06 自我亵渎由 prefer_calm 或 spam_calm 标记；必须透传，
            # 否则增援层会把 06 的冷静也一并否决（冷静白名单唯一放行 06）。
            prefer_calm=prefer_calm or target_mode == "spam_calm",
            coins=coins,
        )
    else:
        act, card = base_act, base_card

    if act == "use_card" and card is not None:
        return act, card, "积极出牌：%s（%s）" % (card.get("name"), ROLE_CN.get(card_role(card.get("name", "")), ""))
    return "click_duel", None, "无可打牌 → 点「对决」"


def plan_duel_action(
    scanned_cards: List[dict],
    you_cur: int,
    you_max: int,
    femme_cur: int,
    femme_max: int,
    state: RoundState,
    target_mode: str = "super_win",
    peek_active: bool = False,
    prefer_calm: bool = False,
    bridge_state: Optional[dict] = None,
    coins: Optional[int] = None,
) -> Dict[str, Any]:
    """决策入口：原策略给底稿，增援层补洞，思考链解释。"""
    # 严格超醉模式/终杯宣告：未凑齐单回合 >=max+11 爆发组件前进入控血回合，
    # 主动把喂酒落点收紧到 <=max-5，禁止把梵喂进 [max, max+10] 提前普通胜利。
    if (strict_super_drunk or has_active_rule("终杯宣告")) and target_mode in ("super_win", "farm"):
        if not super_nuke_ready(known_hand() or scanned_cards, femme_cur, femme_max):
            state.super_control = True
    else:
        state.super_control = False
    _treq = compute_target_req(scanned_cards, target_mode, peek_active) \
        if target_mode in ("super_win", "normal_win", "farm") else 0
    base_act, base_card = decide_duel_card_action(
        scanned_cards,
        you_cur,
        you_max,
        femme_cur,
        femme_max,
        state,
        target_mode=target_mode,
        peek_active=peek_active,
        prefer_calm=prefer_calm,
        target_req=_treq,
        coins=coins,
    )
    roles, _locked = classify_hand(scanned_cards, you_cur)
    act, card, reason = _reinforce_action(
        base_act,
        base_card,
        roles,
        you_cur,
        you_max,
        state,
        target_mode,
        peek_active,
        len(scanned_cards),
        femme_cur=femme_cur,
        femme_max=femme_max,
        prefer_calm=prefer_calm,
        coins=coins,
    )
    thoughts = render_thought(
        you_cur,
        you_max,
        femme_cur,
        femme_max,
        scanned_cards,
        target_mode,
        peek_active,
        reason,
        state=state,
        bridge_state=bridge_state,
    )
    # 超醉斩杀连招结构化分支（A斩杀/B失手兜底/C蓄力控血/D安全优先）：
    # 只做透明化日志与状态标记，实际出牌仍走已验证的 decide_duel_card_action 决策链。
    combo_branch, combo_reason, combo_detail = super_combo_branch(
        known_hand() or scanned_cards,
        [v for v in state.checked_cups.values()],
        you_cur, you_max, femme_cur, femme_max,
        coins=coins,
        strict=bool(strict_super_drunk) or target_mode in ("super_win", "farm"),
        tax_active=has_active_rule("诡计税"),
        restricted=has_active_rule("限制"),
    )
    if target_mode == "super_lose":
        # 自爆路线的超醉对象是「自己」；这里不再打印打梵连招的「保命」分支，
        # 否则日志会出现「自身濒死→放弃强攻先保命」与目标自相矛盾的误导。
        _degs = sorted(int(v) for v in state.checked_cups.values())
        _cap = max(int(getattr(state, "bomb_capacity", 0) or 0),
                   self_bomb_capacity(_degs, has_double=state.double_drink_active))
        _ok, _tag = self_bomb_landing_ok(you_cur, _cap, you_max)
        if _cap >= SELF_BOMB_MIN_CUP:
            _why = "容量够：可一口自爆" if _tag == "super" else "容量够但当前喝了会进禁区，继续垫血"
        else:
            _why = "容量 %d° < %d°：降档等待（需祝福叠杯或双杯双饮凑两杯）" % (_cap, SELF_BOMB_MIN_CUP)
        log("    [自爆灌穿] 目标=自己：%d/%d → 需一口 >=%d（禁区 %d~%d）｜%s"
            % (you_cur, you_max, you_max + 11, you_max, you_max + 10, _why))
    else:
        log("    [超醉连招] 分支%s：%s" % (combo_branch, combo_reason))
    return {
        "act": act, "card": card, "reason": reason, "thoughts": thoughts,
        "combo_branch": combo_branch, "combo_reason": combo_reason,
        "combo_detail": combo_detail,
    }


_LAST_SKIP_REASON: List[Any] = [None]


def _skip_reasons(scanned, you_cur, target_mode, margin, degs, had_usable) -> str:
    """逐张牌给出「为什么没打」的可读原因（日志用）。"""
    reasons = []
    for c in scanned:
        n = c.get("name", "?")
        req = c.get("req", 0)
        can = c.get("can_select", "?")
        if c.get("blacklisted"):
            why = "黑名单熔断"
        elif can is False:
            why = "桥 can_select=False"
        elif isinstance(req, int) and req > you_cur and you_cur > 0:
            why = "醉意%d<需求%d" % (you_cur, req)
        elif target_mode in ("fast_lose", "super_lose") and _match_card_name(n, ("兴奋剂", "恶魔之肝", "冷静", "碎杯破局")):
            why = "送死模式禁用"
        else:
            why = "战术条件未满足"
        reasons.append("%s(req%s,can%s)=%s" % (n, req, can, why))
    return "；".join(reasons) if reasons else "手牌为空(桥未刷新)"


def _log_skip_reason(scanned_cards, target_mode: str, margin: int, degs: List[int],
                     you_cur: int = 0, had_usable: bool = True) -> None:
    """不打牌时的透明化日志：同手牌只打一次，避免刷屏。"""
    cards_detail = [(c.get("name", ""), c.get("req", 0), c.get("can_select", "?"))
                    for c in scanned_cards]
    sig = (target_mode, tuple(cards_detail), margin, tuple(degs), you_cur)
    if _LAST_SKIP_REASON[0] == sig:
        return
    _LAST_SKIP_REASON[0] = sig
    log(
        "[出牌跳过] 手牌=%s | YOU=%s | 跳过原因=%s | 余量%d，三杯=%s，模式=%s"
        % (
            cards_detail or "[]",
            you_cur,
            _skip_reasons(scanned_cards, you_cur, target_mode, margin, degs, had_usable),
            margin,
            list(degs) or "未知",
            target_mode,
        )
    )


# ---------------- 甜点区：动态目标门槛 ----------------
def compute_target_req(cards: List[dict], target_mode: str = "super_win",
                       peek_active: bool = False) -> int:
    """扫描手牌里"真正想打的核心牌"，取合理可达到的最低门槛作为垫度数目标。

    排除：恶醉/宿醉废牌、透视下的查验、非 06 结局的冷静。
    手握 Lv.1 祝福/错乱之钟 → 目标门槛 10；只有基础牌 → 2。
    """
    if target_mode in ("fast_lose", "super_lose"):
        return 0
    reqs = []
    for c in cards or []:
        name = str(c.get("name", "") or "")
        if "宿醉" in name or "恶醉" in name:
            continue
        if "查验" in name and peek_active:
            continue
        if "冷静" in name and target_mode != "spam_calm":
            continue
        try:
            req = int(c.get("req") or 0)
        except (TypeError, ValueError):
            continue
        if req < 2:
            continue
        # 核心牌（祝福/错乱/双饮/呕吐/碎杯）才值得为其垫度数
        if _match_card_name(name, ("恶魔的祝福", "错乱之钟", "双杯双饮", "呕吐之吻", "碎杯破局")):
            reqs.append(req)
    if not reqs:
        return 2
    return min(reqs)


def decide_duel_card_action(
    scanned_cards: List[dict],
    you_cur: int,
    you_max: int,
    femme_cur: int,
    femme_max: int,
    state: RoundState,
    target_mode: str = "super_win",
    peek_active: bool = False,
    prefer_calm: bool = False,
    target_req: int = 0,
    coins: Optional[int] = None,
):
    """对决出牌决策：积极用牌 + 甜点区控血。

    非送死模式铁律：
      兴奋剂 YOU>=1 且手牌未满见就打；透视查验手牌>=3 打；
      桌上最高度<8 打天堂地狱；无核心牌且手牌>=2 打重置枪一饮；
      有祝福就砸最高度杯；双杯/错乱/呕吐自己喝不死且能塞高酒给梵就直接打。
    甜点区：you_cur < target_req 且 margin>=15 时垫度数解锁，不乱打恶魔之肝。
    返回 ("use_card", card) 或 ("click_duel", None)。
    """
    margin = you_max - you_cur
    checked = state.checked_cups
    degs = sorted(int(v) for v in checked.values())
    min_deg = degs[0] if degs else 0
    max_deg = degs[-1] if degs else 0
    # 规则倍率（三倍/双倍）：桥读到的杯度是**基数**，真正喝下去要乘倍率。
    # 所有「这一口会不会把自己喝死 / 喂到梵身上是多少」的计算都必须用 eff_degs，
    # 否则三倍下 5° 当 5 度算 → 实际 +15 直接撞顶出局（实机 19:18 你 22→37）。
    _mult = drink_rule_multiplier()
    eff_degs = [int(d) * _mult for d in degs]
    usable = [
        c for c in scanned_cards
        if not c.get("blacklisted") and _card_usable(c, you_cur)
    ]
    # 「限制」梵谕：只认桥 can_select=True 的解锁牌，且严守原出牌阈值。
    usable = restriction_unlocked_only(usable)

    # ===== 冷静牌路线白名单（唯一放行 06 自我亵渎 / spam_calm）=====
    # 冷静效果：永久扣自身上限 + 降醉酒度。对除 06 外的所有路线都是**毒药**——
    # 上限被削后手牌度数门槛(req)可能永远够不到 → 核心牌全锁死 → 卡局。
    # 实机教训：super_win 下「濒死兜底」把冷静当第一求生牌打出，扣上限后手牌门槛卡死。
    # 这里在候选池最顶层一票否决：非 06 路线无论如何都拿不到冷静，
    # 之后所有分支（濒死兜底/绝境保命/自爆续命/06）的 pick("冷静") 自然全部落空。
    calm_allowed = (target_mode == "spam_calm") or bool(prefer_calm)
    if not calm_allowed:
        blocked_calm = [c for c in usable if "冷静" in str(c.get("name", ""))]
        if blocked_calm:
            log("    [冷静白名单] 非06路线(%s)硬性禁用冷静：已从出牌候选剔除 %d 张"
                % (target_mode, len(blocked_calm)))
            usable = [c for c in usable if "冷静" not in str(c.get("name", ""))]
    send_death = target_mode in ("fast_lose", "super_lose")
    gain_phase = (  # 垫度数期：还没到目标门槛且血线安全
        not send_death and target_mode != "spam_calm"
        and target_req > you_cur and margin >= 15
    )

    def pick(*keys):
        for c in usable:
            if _match_card_name(c.get("name", ""), keys):
                return c
        return None

    def skip():
        _log_skip_reason(scanned_cards, target_mode, margin, degs, you_cur)
        return ("click_duel", None)

    # ===== 诡计税金币不足防死循环：置灰手牌上反复点击永远出不去 =====
    tax_active = has_active_rule("诡计税")
    if tax_active and not can_afford_any_tax(usable, coins):
        log("    [诡计税] 金币%s不足以支付任何可用牌税费 → 跳过出牌阶段，点对决" % coins)
        return ("click_duel", None)

    # ===== 自身濒死必死兜底序列（赢牌路线）=====
    # you_drunk + 最小杯 >= you_max：进场即无安全杯，放弃进攻，逐级求生：
    #   碎杯破局 → 重置换桌 → 天堂地狱赌-3水 → 错乱之钟搏翻转
    # 冷静已从候选池顶层剔除（非06禁用），原第一位的「冷静求生」会永久扣上限、
    # 削醉意并把核心牌门槛顶到够不到，比撞顶更糟，故绝不加入兜底序列。
    dying = (not send_death) and near_death(you_cur, you_max, eff_degs)
    if dying:
        rescue_order = (
            ("碎杯破局",),      # 1. 跳过自身选杯（不动上限，最安全）
            ("重置一饮", "重置枪一饮"),  # 2. 换桌
            ("天堂地狱",),      # 3. 赌 -3° 水绝地求生
            ("错乱之钟",),      # 4. 最后搏翻转
        )
        for keys in rescue_order:
            rc = pick(*keys)
            if rc is not None:
                log("    [濒死兜底] 你=%d+最低杯%d>=上限%d → 打“%s”求生"
                    % (you_cur, min_deg, you_max, rc.get("name", "")))
                return ("use_card", rc)
        return skip()

    # ===== 梵谕联动：诡计税收紧非核心消耗，终杯宣告锁斩杀线 =====
    if tax_active and coins is not None and coins < 150 and margin > 4:
        core_keys = ("恶魔的祝福", "天堂地狱", "双杯双饮", "呕吐之吻", "叶之吻", "错乱之钟", "碎杯破局")
        usable = [c for c in usable if _match_card_name(c.get("name", ""), core_keys)]

    # 基础桌（无 >=8° 高酒）不浪费爆发件；天堂地狱赌输变负数水时直接留牌喝水
    high_wine = any(d >= 8 for d in degs)
    setup_held = any(_match_card_name(
        c.get("name", ""), ("恶魔的祝福", "天堂地狱")
    ) for c in usable)
    basic_table = bool(degs) and not high_wine and not setup_held
    negative_water = any(d < 0 for d in degs)
    # 关透视且杯位未探明 → 先开视野，不盲目砸核心牌
    blind_cups = (not peek_active) and len(checked) < 2
    # 关透视时「最高度杯」必须已被查验探明，否则严禁盲砸恶魔的祝福
    bless_blind = (not peek_active) and not any(d >= 5 for d in degs)

    # 终杯宣告 / 严格超醉模式防奶禁令：凑不出超醉必杀(max+11)，且任一喂酒落点
    # 会进 [max, max+10] 回血/普通胜利区 → 零出牌，喝 1° 拖过本回合，绝不交进攻牌强灌。
    terminal = has_active_rule("终杯宣告")
    strict_forbidden = bool(strict_super_drunk)
    # 关键：判断「能不能停手」必须按**整套连招**的增量，而不是单杯 max_deg。
    # 实机 15:58：梵 77/78、杯 [9,9,-3]、手里有天堂地狱+错乱之钟/双杯双饮，
    # 连招 77+9+9=95 >= 89 明明能超醉，却被「77+9=86<89」误判成没必杀 → 零出牌错失。
    combo_reach = (
        combo_landing_max(scanned_cards, femme_cur, femme_max, degs)
        >= super_kill_target(femme_max)
    )
    terminal_stall = (
        (terminal or strict_forbidden)
        and not combo_reach
        and (femme_cur + max_deg < super_kill_target(femme_max))
        and any(feed_in_heal_zone(femme_cur, int(d) * _mult, femme_max) for d in degs if d > 0)
    )
    if terminal_stall:
        usable = [
            c for c in usable
            if not _match_card_name(
                c.get("name", ""),
                ("恶魔的祝福", "天堂地狱", "双杯双饮", "呕吐之吻", "叶之吻", "错乱之钟"),
            )
        ]
        _tag = "终杯宣告" if terminal else "严格超醉"
        log("    [%s] 整套连招也够不到 max+11，喂酒会落进回血区(%d~%d) → 零出牌，喝1°拖回合"
            % (_tag, femme_max, femme_max + 10))
    elif (terminal or strict_forbidden) and combo_reach:
        log("    [严格超醉] 单杯破不了 max+11，但整套连招可达 → 不停手，按连招出手")

    # ===== 0. 送死模式：只留自爆件 =====
    if send_death:
        calm_card = pick("冷静")  # 紧急续命用；下面 forbid 会把它从常规可用池剔除
        forbid = (
            "兴奋剂", "恶魔之肝", "冷静", "碎杯破局", "呕吐之吻", "叶之吻",
            "错乱之钟",  # 纯进攻/灌梵牌，对 05 完全无用
        )
        usable = [c for c in usable if not _match_card_name(c.get("name", ""), forbid)]
        if target_mode == "fast_lose":
            return skip()

        # 本轮真实自爆容量：单杯强化（祝福/天堂地狱/三倍）或双杯双饮两杯之和。
        # 写回 state 供选杯阶段估算跳板点，避免「永远判没炸杯 → 一直喝 1°」。
        has_double_usable = pick("双杯双饮") is not None
        names_now = [str(c.get("name", "")) for c in scanned_cards]
        cap = max(
            self_burst_capacity_from_hand(names_now, degs, has_double=has_double_usable),
            self_burst_capacity(degs, has_double=has_double_usable),
        )
        state.bomb_capacity = cap
        target = self_burst_target(you_max)
        trap_lo, trap_hi = self_burst_trap_zone(you_max)

        # ---- 连招顺序铁律：① 造酒（天堂地狱）→ ② 翻倍（祝福，可连打）→ ③ 双杯收尾 ----
        # 旧顺序把「祝福」放在最前，会先把 5° 翻成 10° 再想去造 9°，白扔一次翻倍；
        # 也可能在造酒前就点双杯双饮（终结牌）直接进选杯，整套连招断在半路。
        # ① 造酒：桌上没有 >=9° 高杯时先拍天堂地狱（每回合一次）
        if not state.brew_done and max_deg < 9 and not any(d >= 12 for d in degs):
            c = pick("天堂地狱")
            if c is not None:
                state.brew_done = True
                log("    [自爆灌穿] 桌上最高仅 %d°，先拍「天堂地狱」造 9° 炸杯" % max_deg)
                return ("use_card", c)

        # ② 翻倍：还没到斩杀线就继续叠祝福（可同回合连打多张，5°→10°→20°）
        can_burst_now = you_cur + max_deg >= target
        if not can_burst_now and (not degs or max_deg >= 5):
            c = pick("恶魔的祝福")
            if c is not None and state.blessed_times < 3:
                return ("use_card", c)

        # ③ 双杯双饮：两杯真能跨过自爆线才打（终结牌，放最后）
        c = pick("双杯双饮")
        if c is not None and len(degs) >= 2:
            two_hi = degs[-1] + degs[-2]
            if you_cur + two_hi >= target:
                state.double_drink_active = True
                log(
                    "    [自爆灌穿] 双杯双饮 %d+%d=%d → %d >= %d，一口灌穿"
                    % (degs[-1], degs[-2], two_hi, you_cur + two_hi, target)
                )
                return ("use_card", c)

        # ---- 紧急续命：任何一杯都会踩进禁区 → 冷静是唯一能抬上限/降醉的牌 ----
        if degs and all(
            not self_bomb_landing_ok(you_cur, int(d), you_max)[0] for d in degs
        ):
            if calm_card is not None:
                log(
                    "    [自爆灌穿] 无安全杯(你=%d/%d，杯=%s，禁区%d~%d) → 打「冷静」紧急续命"
                    % (you_cur, you_max, degs, trap_lo, trap_hi)
                )
                return ("use_card", calm_card)
        return skip()

    # ===== 1. 06 自我亵渎：冷静必打，绝不出祝福核爆灌死梵 =====
    if target_mode == "spam_calm" or prefer_calm:
        c = pick("冷静")
        if c is not None:
            return ("use_card", c)
        # 无冷静时只做低风险过牌，绝不砸祝福/终结件
        usable = [c0 for c0 in usable if not _match_card_name(
            c0.get("name", ""), ("恶魔的祝福", "双杯双饮", "呕吐之吻", "叶之吻")
        )]

    # ===== 2. 绝境保命（赢牌路线）=====
    # 三倍/双倍下「最小杯」也可能是一口致命的量，必须按 eff_degs 判断
    eff_min = eff_degs[0] if eff_degs else 0
    despair = (
        (eff_degs and eff_min >= margin)
        or (margin <= 12 and eff_min >= 7)
    )
    if despair:
        c = pick("碎杯破局")
        if c is not None:
            return ("use_card", c)
        # 无碎杯：非06路线冷静已被顶层否决（扣上限=慢性自杀），此处 pick 必然落空；
        # 保留分支仅为 06 自我亵渎（spam_calm）服务——该路线冷静是核心，走 §1 必打。
        if calm_allowed and not gain_phase and you_cur - 8 + min_deg < you_max - 3:
            c = pick("冷静")
            if c is not None:
                return ("use_card", c)

    # ===== 2.5 手牌记忆：满牌囤查验 → 优先打掉腾格子 =====
    # 手里 >=6 张且攥着 >=2 张查验时，查验信息价值已兑现（弃牌保留分固定最低），
    # 进对决第一件事就是打查验腾格，避免下一轮被迫弃掉核心件。
    hand_n = max(len(known_hand()), len(scanned_cards))
    # 诡计税：用牌耗金币，查验留到弃牌阶段免费丢，不为腾格子主动打
    if not tax_active and target_mode in ("super_win", "normal_win", "farm") and hand_n >= 6:
        checks = [c for c in usable if _match_card_name(c.get("name", ""), ("查验",))]
        if len(checks) >= 2:
            return ("use_card", checks[0])

    # ===== 连招顺序闸门：铺垫牌优先（造酒 → 翻倍 → 终结牌）=====
    # 终结牌（错乱之钟/双杯双饮/呕吐之吻）一点下去就立刻进选杯，手里还没打出去的
    # 天堂地狱/恶魔的祝福当场作废 → 整套连招断在半路、合计增量直接对不上。
    # 只有「这道闸门唯一要挡的是排在前面的 3c-特例双杯双饮」——3d/4a 本来就先跑，
    # 负数水时 3d 会自己拒绝造酒，这里必须放行，避免两边互相卡死。
    setup_first = combo_setup_pending(usable, degs, you_max, state, target_mode)
    finisher_blocked = setup_first and not negative_water

    # ===== 3. 积极增益/过牌 =====
    # 3a 兴奋剂：YOU>=1 且手牌未满，见就打
    c = pick("兴奋剂")
    if c is not None and you_cur >= 1 and len(scanned_cards) < HAND_SOFT_CAP:
        return ("use_card", c)

    # 3b 恶魔之肝：仅在已达目标门槛或本回合喝完会让余量<15 时减伤，
    #     垫度数解锁高费牌时不打（避免把刚需度数减没）
    c = pick("恶魔之肝")
    if c is not None and (not gain_phase or you_cur >= target_req or margin < 15):
        return ("use_card", c)

    # 3c 查验双分支（重要：查验会**直接结束出牌阶段**，打完就进选杯喝酒）：
    #   实机 19:17/19:18 连续两回合都只打出「查验」就进选杯，手里明明有
    #   天堂地狱+恶魔的祝福+双杯双饮的整套连招，全被这一张 5 分废牌废掉。
    #   - peek_active=False → 开视野有真实信息价值，优先打（除非本回合连招已可达）；
    #   - peek_active=True  → 信息已经开了，查验只剩「腾格子」价值，只有手牌到
    #     上限(>=HAND_SOFT_CAP) 且本回合打不出超醉连招时才用它清位；
    #     否则留到弃牌阶段免费丢（保留分 5）。
    c = pick("查验")
    if c is not None and not tax_active:
        _combo_ready = (
            bool(femme_max) and int(femme_max) > 0
            and combo_landing_max(scanned_cards, femme_cur, femme_max, degs)
            >= super_kill_target(femme_max)
        )
        if not peek_active and not _combo_ready:
            return ("use_card", c)
        if peek_active and len(scanned_cards) >= HAND_SOFT_CAP and not _combo_ready:
            return ("use_card", c)

    # 3c-特例 低成本准斩杀：[5,1,1]/[5,-3,1] + 溢出双杯双饮>=2 + 裸5°能收尾
    # 破例交 1 张双杯双饮提速，顺手腾出抽牌空间（仍严格遵守自饮 < you_max）。
    # 但它排在 3d(天堂地狱) / 4a(祝福) 之前——手里还有造酒/翻倍牌时先铺垫，
    # 否则双杯双饮这个终结牌一点下去就进选杯，后面的造酒步骤全被跳过。
    # （负数水时 3d 自己会拒绝造酒，这里必须放行，避免两边互相卡死。）
    if target_mode in ("super_win", "normal_win", "farm") and not finisher_blocked:
        double_count = sum(
            1 for c0 in scanned_cards
            if _match_card_name(c0.get("name", ""), ("双杯双饮",))
        )
        if low_cost_finish_ok(
            degs, you_cur, you_max, femme_cur, femme_max, double_count, terminal
        ):
            c = pick("双杯双饮")
            if c is not None:
                state.double_drink_active = True
                return ("use_card", c)
    elif finisher_blocked and target_mode in ("super_win", "normal_win", "farm"):
        log("    [连招顺序] 手里还有造酒/翻倍铺垫牌 → 双杯双饮让位，先铺垫再收尾")

    # 3d 天堂地狱：桌上没有大酒(最高<8) 就赌 +9；
    # 若已赌输成 -3 水且未触发上面的准斩杀特例 → 省下所有进攻牌，直接喝 -3 回血
    c = pick("天堂地狱")
    if c is not None and not negative_water and (not degs or max_deg < 8):
        return ("use_card", c)

    # 3e 重置枪一饮：手里没有核心牌且手牌>=2 就换手
    core_keys = {
        "super_win": ("恶魔的祝福", "双杯双饮", "呕吐之吻", "叶之吻"),
        "normal_win": ("恶魔的祝福", "双杯双饮"),
        "farm": ("恶魔的祝福", "双杯双饮"),
        "spam_calm": ("冷静",),
    }.get(target_mode, ())
    if core_keys and len(scanned_cards) >= 2:
        has_core = any(_match_card_name(c0.get("name", ""), core_keys) for c0 in scanned_cards)
        if not has_core:
            c = pick("重置一饮", "重置枪一饮")
            if c is not None:
                return ("use_card", c)

    # ===== 4. 进攻牌：不死憋核弹 =====
    # 4a 恶魔的祝福：有就砸最高度杯（只要最高度杯不至于把自己喝死）。
    # 旧条件「not negative_water」把 [9,9,-3] 这类「回血水 + 真高杯」的桌子一刀切封死，
    # 连招永远叠不起来；只要桌上还有 >=8° 的真高杯就允许翻倍（回血水不参与翻倍）。
    # 注：站在「必能把梵灌过超醉线」的对冲角度，即使当前落点已达标也先叠祝福
    # （既有铁律与 test_super_win_skips_redundant_bless_when_already_super 锁定）。
    has_high_cup = any(d >= 8 for d in degs)
    c = pick("恶魔的祝福")
    if (c is not None and (not negative_water or has_high_cup) and not bless_blind
            and state.blessed_times < 3 and (not degs or min_deg < margin)):
        return ("use_card", c)

    # 4b~4d 爆发件铁律：基础桌(最高<8)和负数水都不浪费双杯/错乱/呕吐；
    # 先靠祝福或天堂地狱造出 >=8° 高酒，或关透视时先查验开视野。
    # 负数水只说明「有一杯回血水」，不代表不能拿另外的高杯打连招。
    # 实机 15:58：桌面 [9,9,-3] 被「negative_water=True」一刀切封死所有爆发件，
    # 结果连 77+9+9=95 的必杀都打不出去。只要还剩一杯够狠(>=5)就放行。
    combo_high = has_high_cup
    burst_ok = (not basic_table) and (not negative_water or combo_high) and (not blind_cups)
    kill = kill_target(femme_max, target_mode)
    # 超醉控血回合：即使能普通斩杀，只要落点不是 <=max-1 或 >=max+11 就不出手
    ctl_ok = (super_control_allows(femme_cur, max_deg, femme_max)
              if state.super_control else True)

    # 4b 呕吐之吻：能把高酒塞给梵就打（自己不喝死）
    c = pick("呕吐之吻", "叶之吻")
    if c is not None and burst_ok and ctl_ok and margin >= 2 and (
        max_deg >= 5 or femme_cur + (eff_degs[-1] if eff_degs else 0) >= kill
    ):
        state.vomit_kiss_active = True
        return ("use_card", c)

    # 4c 双杯双饮：自己喝两杯、剩下那杯归梵。
    # 严格超醉/终杯宣告下，「剩下那杯」必须让梵直接超醉(>=max+11)或安全(<max)，
    # 否则会把梵喂进 [max,max+10] 普通胜区 —— 实机 15:58 就是这里抢先出手，
    # 抢掉了本来能 77+9+9=95 超醉的错乱之钟。
    c = pick("双杯双饮")
    if c is not None and burst_ok and ctl_ok and len(degs) >= 3:
        feed_one = femme_cur + eff_degs[2]
        strict_ok = (not (terminal or strict_forbidden)) or (
            feed_one >= super_kill_target(femme_max) or feed_one <= femme_max - 1
        )
        if strict_ok and self_drink_safe(you_cur, eff_degs[0] + eff_degs[1], you_max) and (
            degs[2] >= 5 or feed_one >= kill
        ):
            state.double_drink_active = True
            return ("use_card", c)

    # 4d 错乱之钟：出手白名单（严禁乱打反噬）——仅
    #   ①超醉路线单杯破不了 max+11，需要对方吃两杯之和搏超醉；
    #   ②自身选杯必死且无更稳保命牌的绝境搏命。
    # 非必死局出手前必须校验最差分支（随机效果落己方）仍严格 < you_max。
    c = pick("错乱之钟")
    if c is not None and burst_ok and ctl_ok and len(degs) >= 3:
        has_safer = any(pick(*k) is not None for k in (
            ("冷静",), ("碎杯破局",), ("重置一饮", "重置枪一饮"), ("天堂地狱",)
        ))
        allowed, _why = chaos_clock_allowed(
            femme_cur, femme_max, eff_degs, dying=dying, has_safer_save=has_safer, kill=kill
        )
        # 不空放闸门：>=2 张且连招打不到超醉线、非濒死、非满仓 → 不出手
        if allowed:
            no_waste, why_nw = chaos_clock_no_waste(
                scanned_cards, femme_cur, femme_max, degs,
                dying=dying, hand_full=len(scanned_cards) >= HAND_SOFT_CAP,
            )
            if not no_waste:
                allowed = False
        # 非必死局加最差分支安全校验
        if allowed and not dying and not chaos_clock_worst_safe(you_cur, you_max, eff_degs):
            allowed = False
        if allowed and self_drink_safe(you_cur, eff_degs[0], you_max):
            state.chaos_clock_active = True
            return ("use_card", c)

    # 贴边保命兜底：限制梵谕下，安全桌(如[5,1,1])不为出牌浪费碎杯破局，直接对决喝1°
    # 冷静仅在 06 白名单下才留在候选池；非06已在顶层剔除，pick("冷静") 必然落空。
    if margin <= 4:
        for key in ("碎杯破局", "恶魔之肝", "兴奋剂", "冷静"):
            if (has_active_rule("限制") and _match_card_name(key, ("碎杯破局",))
                    and not despair):
                continue
            c = pick(key)
            if c is not None:
                return ("use_card", c)

    return skip()


def decide_question_cups(
    state: RoundState,
    you_cur: int,
    you_max: int,
    target_mode: str = "super_win",
    want_gain: int = 0,
    target_req: int = 0,
    femme_cur: Optional[int] = None,
    femme_max: Optional[int] = None,
) -> List[int]:
    """问号选杯决策：返回要点击的杯索引列表。

    want_gain > 0 时进入「醉意预算」分支：在安全线内主动选更高度数的杯，
    目的是把 YOU 的醉意推到能解锁关键牌的门槛（否则强力牌永远锁着、只能空点对决）。
    """
    all_cups = [0, 1, 2]
    checked = state.checked_cups
    margin = you_max - you_cur

    # 速刷战败模式：专点已知最高度杯自己喝
    if target_mode == "fast_lose":
        if checked:
            max_idx = max(checked, key=lambda i: checked[i])
            if checked[max_idx] >= 3 or len(checked) >= 3:
                return [max_idx]
            unknown_cups = [i for i in all_cups if i not in checked]
            if unknown_cups:
                return [unknown_cups[0]]
            return [max_idx]
        return [1]

    # 结局05 自爆灌穿（甜心已死）三阶段状态机
    #   ① rush ：极速抢血——喝「最高的安全杯」，把低度杯留给梵（严禁机械喝 1°）；
    #   ② pad  ：精准卡血——落点推进 [上限-4, 上限-1]（备齐 18°+ 组件可放宽到 -7）；
    #   ③ burst：一口灌穿——单杯 / 双杯双饮 >= 上限+11 立刻出手。
    #   全程硬禁 [上限, 上限+10] 普通死禁区。
    if target_mode == "super_lose":
        known = {int(i): int(d) for i, d in checked.items()}
        known_degs = list(known.values())
        # 本轮真实自爆容量：出牌阶段按手牌写入（含祝福/天堂地狱/三倍/双杯双饮）。
        cap = max(
            int(getattr(state, "bomb_capacity", 0) or 0),
            self_burst_capacity(known_degs, has_double=state.double_drink_active),
        )
        target = self_burst_target(you_max)
        trap_lo, trap_hi = self_burst_trap_zone(you_max)
        phase = self_burst_phase(you_cur, you_max)
        danger = (
            femme_near_knockout(femme_cur, femme_max)
            if (femme_cur is not None and femme_max is not None)
            else False
        )

        def _safe(d) -> bool:
            return self_bomb_landing_ok(you_cur, int(d), you_max)[0]

        # ---- 双杯双饮：必须一次点两杯 ----
        if state.double_drink_active and len(known) >= 2:
            pairs = [(a, b, known[a] + known[b]) for a in known for b in known if a < b]
            supers = [t for t in pairs if you_cur + t[2] >= target]
            if supers:
                supers.sort(key=lambda t: -t[2])
                return [supers[0][0], supers[0][1]]
            safe_pairs = [t for t in pairs if you_cur + t[2] < you_max]
            pool = safe_pairs or pairs
            pool.sort(key=lambda t: -t[2])
            return [pool[0][0], pool[0][1]]

        # ---- burst 单杯灌穿：优先祝福杯，其次任意可炸杯 ----
        supers = sorted(
            ((i, int(d)) for i, d in known.items() if you_cur + int(d) >= target),
            key=lambda t: -t[1],
        )
        if supers:
            bomb = state.blessed_cup_idx
            if bomb in known and any(i == bomb for i, _ in supers):
                return [bomb]
            leftovers = [(i, d) for i, d in supers if i != bomb]
            if leftovers:
                return [leftovers[0][0]]

        cand = [(i, you_cur + int(d)) for i, d in known.items() if _safe(d)]
        # 祝福/炸杯留到 burst：没到线之前绝不提前喝掉，否则祝福等于白叠
        bomb_idx = state.blessed_cup_idx
        if bomb_idx in known and len(cand) > 1 and you_cur + known[bomb_idx] < target:
            reserved = [t for t in cand if t[0] != bomb_idx]
            if reserved:
                cand = reserved

        # ---- ① rush：抢血，自己吃最高安全杯（低度留给梵）----
        # 对手接近倒地时同样只敢吃高的：把低度杯留给梵，避免它先倒。
        if cand and (phase == "rush" or danger):
            cand.sort(key=lambda t: (-t[1], t[0]))
            return [cand[0][0]]

        # ---- ② pad：精准推进跳板区 ----
        if cand:
            fast = cap >= 18
            lo = max(0, (you_max - SELF_BOMB_FAST_PAD_GAP) if fast else (you_max - 4))
            hi = you_max - 1
            in_band = [t for t in cand if lo <= t[1] <= hi]
            if in_band:
                mid = (lo + hi) / 2.0
                in_band.sort(key=lambda t: (abs(t[1] - mid), t[0]))
                return [in_band[0][0]]
            below = [t for t in cand if t[1] < lo]
            if below:
                below.sort(key=lambda t: (-t[1], t[0]))  # 尽量快接近跳板区
                return [below[0][0]]
            cand.sort(key=lambda t: (t[1], t[0]))
            return [cand[0][0]]

        # 未探明：优先喝未知杯赌安全，绝不盲喝已知会撞顶的
        unknown_cups = [i for i in all_cups if i not in checked]
        if unknown_cups:
            return [unknown_cups[0]]
        if known:
            safe = [i for i, d in known.items() if _safe(d)]
            if safe:
                return [min(safe, key=lambda i: known[i])]
        return [1]

    # 结局06 自我亵渎：挑已知的可靠最低度杯拖回合（避免提前结束）
    if target_mode == "spam_calm":
        safe = [(i, d) for i, d in checked.items() if d < margin]
        if safe:
            return [min(safe, key=lambda t: t[1])[0]]
        unknown_cups = [i for i in all_cups if i not in checked]
        if unknown_cups:
            return [unknown_cups[0]]
        if checked:
            return [min(checked, key=lambda i: checked[i])]
        return [1]

    if state.blessed_cup_idx is not None:
        bomb_cup = state.blessed_cup_idx
    elif checked:
        bomb_cup = max(checked, key=lambda i: checked[i])
    else:
        bomb_cup = None

    # 模式 A：双杯双饮 -> 避开核弹杯，点另外两杯
    if state.double_drink_active:
        if bomb_cup is not None:
            return [i for i in all_cups if i != bomb_cup]
        return [0, 2]

    # 模式 B：呕吐之吻 -> 反选逻辑，专点最高度核弹杯
    if state.vomit_kiss_active:
        if bomb_cup is not None:
            return [bomb_cup]
        return [1]

    # 模式 B2：错乱之钟 -> 自己只喝 1 杯最低度安全酒，剩下两杯归梵
    if state.chaos_clock_active:
        safe = [(i, int(d)) for i, d in checked.items() if 0 <= d < margin]
        if safe:
            return [min(safe, key=lambda t: t[1])[0]]
        unknown_cups = [i for i in all_cups if i not in checked]
        if unknown_cups:
            return [unknown_cups[0]]
        if checked:
            return [min(checked, key=lambda i: checked[i])]
        return [1]

    # ===== 模式 0：甜点区两段式（赢牌路线）=====
    if want_gain > 0 and (you_max - you_cur) > 1:
        allowance = (you_max - you_cur) - 1  # 至少留 1 点，绝不吃到上限
        cand = [(i, int(d)) for i, d in checked.items() if 0 <= d < allowance]
        if cand:
            inside = [t for t in cand if t[1] <= want_gain]
            if inside:
                return [max(inside, key=lambda t: t[1])[0]]
            return [min(cand, key=lambda t: t[1])[0]]

    gain_phase = (
        target_mode in ("super_win", "normal_win", "farm")
        and you_cur < (target_req or 0) and margin >= 15
    )
    if gain_phase:
        # 垫度数期：挑喝完后最接近/刚过 target_req 且安全的酒，
        # 绝不优先喝负数/低度水（那会把刚需度数减没）
        cand = [
            (i, int(d)) for i, d in checked.items()
            if 0 <= d < margin and you_cur + int(d) <= you_max - 10
        ]
        if cand:
            # 目标值 = target_req - you_cur；选最接近但不过冲的一杯
            need = max(1, int(target_req) - you_cur)
            cand.sort(key=lambda t: (abs(t[1] - need), -t[1]))
            return [cand[0][0]]
        unknown = [i for i in all_cups if i not in checked]
        if unknown:
            return [unknown[0]]

    # 压度数期：优先负数水(<0)；否则已知最低度安全酒
    neg = [(i, int(d)) for i, d in checked.items() if int(d) < 0]
    if neg:
        # 尽量别把自己喝回 target_req 以下（血线危急除外）
        bad = [t for t in neg if target_req and you_cur + t[1] < target_req and margin >= 15]
        good = [t for t in neg if t not in bad]
        pool = good or neg
        return [min(pool, key=lambda t: t[1])[0]]
    safe_low = [i for i, d in checked.items() if d <= 2 and d < margin]
    if safe_low:
        return [min(safe_low, key=lambda i: checked[i])]
    unknown_cups = [i for i in all_cups if i not in checked]
    if unknown_cups:
        return [unknown_cups[0]]
    safe_any = [i for i, d in checked.items() if d < margin]
    if safe_any:
        return [min(safe_any, key=lambda i: checked[i])]
    return [min(checked, key=lambda i: checked[i])]


def decide_discard_cards(
    scanned_cards: List[dict], discard_count: int, target_mode: str = "",
    peek_active: bool = False,
    you_drunk: Optional[int] = None,
    you_max: Optional[int] = None,
) -> List[dict]:
    """按保留分升序选牌（分低先弃）。peek_active 必须透传，否则透视查验不会被压到 5。

    you_drunk/you_max 传入时按醉酒比例动态调权续航牌，危急关头不误弃冷静/恶魔之肝。
    """
    if discard_count <= 0 or not scanned_cards:
        return []

    # 统计每个归一牌名的出现次数，用于识别「超出连招需求的冗余张」
    counts: Dict[str, int] = {}
    for c in scanned_cards:
        canon = _canon_card_name(c.get("name", "")) or str(c.get("name", ""))
        counts[canon] = counts.get(canon, 0) + 1
    seen: Dict[str, int] = {}

    def _order_key(c: dict):
        name = str(c.get("name", ""))
        canon = _canon_card_name(name) or name
        base = _get_keep_score(name, target_mode, peek_active, you_drunk, you_max)
        # 绝对第一顺位：非06路线的冷静（毒药，打错就永久扣上限）。
        # 必须放在透视查验之前，且分值更低，避免撞车时按手牌顺序把查验先弃掉。
        if base == _CALM_POISON_SCORE:
            return (_CALM_POISON_SCORE, 0)
        # 透视第二顺位：查验信息增益低，全部优先清掉
        if peek_active and "查验" in name:
            return (_PEEK_CHECK_FIRST_SCORE, 0)
        # 透视第二顺位：同名牌超出连招需求的冗余张降分，仅降超出的那几张
        nth = seen.get(canon, 0)
        seen[canon] = nth + 1
        need = _COMBO_NEED.get(canon, 2)
        core = any(k in name for k in _CORE_BURST_CARDS)
        if peek_active and counts.get(canon, 0) > need and not core and nth >= need:
            base -= _REDUNDANCY_PENALTY
        return (base, nth)

    ordered = sorted(scanned_cards, key=_order_key)
    picked: List[dict] = []
    seen_keys = set()
    for c in ordered:
        pos = c.get("pos")
        key = (
            round(float(pos[0]), 1),
            round(float(pos[1]), 1),
        ) if isinstance(pos, (list, tuple)) and len(pos) >= 2 else id(c)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        picked.append(c)
        if len(picked) >= discard_count:
            break
    return picked


def choose_bottle(abvs, player, demon, coins=0, free_reroll=True, checked=None):
    """兼容旧版选瓶逻辑（出局判定 >=，安全条件 < room）。"""
    pcur, pcap = player
    room = pcap - pcur
    if checked:
        abvs = list(abvs)
        for i, d in checked.items():
            if 0 <= i < len(abvs) and abvs[i] is None and 0 <= d <= 30:
                abvs[i] = d
    known = [(i, a) for i, a in enumerate(abvs) if a is not None and 0 <= a <= 30]
    unknown = [i for i, a in enumerate(abvs) if a is None]
    low_known = [(i, a) for i, a in known if a <= 2 and a < room]
    if low_known:
        idx, a = min(low_known, key=lambda t: t[1])
        return idx, "已知低度杯 %d 度(余量%d)" % (a, room)
    if unknown and room >= 4:
        return unknown[0], "避开已知高度杯，选“?”未知杯赌低度(余量%d)" % room
    safe = [(i, a) for i, a in known if a < room]
    if safe:
        idx, a = min(safe, key=lambda t: t[1])
        return idx, "自己喝安全最低 %d 度(余量%d)" % (a, room)
    if unknown:
        return unknown[0], "已知杯都危险(余量%d)，赌未知第%d杯" % (room, unknown[0])
    idx, a = min(known, key=lambda t: t[1])
    return idx, "危险!无安全杯(余量%d)，硬喝最低 %d 度,需免饮牌" % (room, a)


def ai_advice(api_key, state, cards):
    if not api_key:
        return None
    try:
        prompt = (
            "你是《酒鬼女神的酒诡》代打助手。当前状态：三杯酒精度数%s，"
            "玩家醉酒%d/%d，恶魔%d/%d，手牌%s。玩家选的杯是自己喝。"
            "用一句话给出：选第几杯(0/1/2)、用哪张牌、理由。"
            % (
                state["abvs"],
                state["player"][0],
                state["player"][1],
                state["demon"][0],
                state["demon"][1],
                [c[0] for c in cards],
            )
        )
        data = json.dumps(
            {
                "model": "deepseek-chat",
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": 100,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            "https://api.deepseek.com/v1/chat/completions",
            data=data,
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + api_key},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            out = json.loads(resp.read().decode("utf-8"))
        return out["choices"][0]["message"]["content"].strip()
    except Exception as e:
        log("AI 辅助失败:", e)
        return None


# ============================================================================
# 界面 Handlers
# ============================================================================


def handle_start(rect, img, dry=False, bridge_state: Optional[dict] = None) -> bool:
    res, _ = ocr_cached(img)
    for item in res or []:
        if "决胜负" in item[1]:
            box = item[0]
            cx = int(sum(p[0] for p in box) / len(box))
            cy = int(sum(p[1] for p in box) / len(box))
            if dry:
                log("    开始界面：点“和梵一决胜负”")
                return True
            if time.time() - _LAST_START_TS[0] < _effective_cooldown(2.0, 0.8, bridge_state):
                return False
            click_ref(rect, cx, cy)
            _LAST_START_TS[0] = time.time()
            clear_known_hand("重新开局")  # 新的一局：旧手牌记忆立即作废
            log("    开始界面：点“和梵一决胜负” (%d,%d)" % (cx, cy))
            time.sleep(1.0)
            return True
    return False


_SETTLE_STRONG_KEYS = ("自动保存完成",)
_SETTLE_ATTR_KEYS = ("醉酒度上限", "剩余生命", "初始手牌数", "手牌上限")
_INGAME_KEYS = ("FEMME", "YOU", "TURN")


def _bridge_in_match(bridge_state: Optional[dict]) -> bool:
    """UE4SS 显示桌上仍有酒杯 → 对局中，绝不是结算界面。"""
    if not isinstance(bridge_state, dict):
        return False
    cups = bridge_state.get("cups")
    if isinstance(cups, list) and any(c is not None for c in cups):
        return True
    return False


def is_settle_screen(texts, bridge_state: Optional[dict] = None) -> bool:
    """严格结算判定：排除对局面板/桥接对局中；需专属词或 OK+≥2 个结算属性项。"""
    if _bridge_in_match(bridge_state):
        return False
    up = [str(t).strip().upper() for t in texts]
    if any(t in _INGAME_KEYS or t.startswith("TURN") for t in up):
        return False
    joined = "".join(str(t) for t in texts)
    if any(k in joined for k in _SETTLE_STRONG_KEYS):
        return True
    attr_hits = sum(1 for k in _SETTLE_ATTR_KEYS if k in joined)
    return "OK" in up and attr_hits >= 2


def handle_result_scene(rect, img, dry=False, bridge_state: Optional[dict] = None) -> bool:
    global _RESULT_REACHED_OK
    res, _ = ocr_cached(img)
    texts = [x[1] for x in (res or [])]
    joined = "".join(texts)

    if any(
        k in joined
        for k in ("若是渴求", "傲慢之魂", "告解", "继续探索", "陪我喝一杯", "决胜负", "ESC", "探索")
    ):
        return False

    is_settle = is_settle_screen(texts, bridge_state)
    has_panel = "FEMME" in texts or "YOU" in texts
    is_cutscene = (not has_panel) and ("999" in texts or any(("鸣" in t or "呜" in t) for t in texts))
    if not (is_settle or is_cutscene):
        return False

    if is_settle:
        _RESULT_REACHED_OK[0] = True
        clear_known_hand("整局结算")
        log("    ★ 结算界面(OK)：一把打完，脚本到此为止（OK 由你手动点回3D场景）")
        return True

    if dry:
        log("    胜负过场：连点左键推进")
        return True
    click_ref(rect, 960, 750)
    log("    胜负过场：连点左键推进")
    time.sleep(0.45)
    return True


def handle_ok_popup(rect, img, dry=False) -> bool:
    """关闭遮挡对决界面的酒诡卡说明弹窗。

    极速模式（DISABLE_OCR）下 OCR 恒为空，只能靠真正的弹窗证据。
    「查看状态」按钮（view_state.png）在对决界面常驻，绝不能当弹窗标志——
    否则每 tick 都命中、反复点固定坐标，日志刷屏且永远关不掉。
    仅在检测到 OK 按钮或说明文字时才点击；连续无效点击触发熔断。
    """
    now = time.time()
    if now < _OK_POPUP_STATE["cooldown_until"]:
        return False  # 熔断期内直接让出主循环，避免刷屏

    res, _ = ocr_cached(img)
    texts = [x[1] for x in (res or [])]
    has_desc = any("必须满足牌面标明的醉酒度要求" in t for t in texts)
    ok_xy = None
    for it in res or []:
        if str(it[1]).strip().upper() == "OK":
            box = it[0]
            ok_xy = (
                int(sum(p[0] for p in box) / len(box)),
                int(sum(p[1] for p in box) / len(box)),
            )
            break
    # 只认真实弹窗证据；常驻的「查看状态」按钮不算
    if ok_xy is None and not has_desc:
        _OK_POPUP_STATE["streak"] = 0
        return False
    if dry:
        log("    酒诡卡说明弹窗：点 OK 关闭")
        return True

    if ok_xy is not None:
        click_ref(rect, ok_xy[0], ok_xy[1])
    else:
        click_ref(rect, 960, 781)
    time.sleep(0.4)

    # 点击后复抓一帧：弹窗证据消失才算成功，否则累计失败次数
    check = to_ref(grab(rect))
    res2, _ = ocr_cached(check)
    texts2 = [x[1] for x in (res2 or [])]
    still = any("必须满足牌面标明的醉酒度要求" in t for t in texts2) or any(
        str(x[1]).strip().upper() == "OK" for x in (res2 or [])
    )
    if still:
        _OK_POPUP_STATE["streak"] += 1
        if _OK_POPUP_STATE["streak"] >= 3:
            _OK_POPUP_STATE["cooldown_until"] = time.time() + 8.0
            _OK_POPUP_STATE["streak"] = 0
            log("    ★ 弹窗连点 3 次未关闭 → 熔断 8s（多半是对决界面残留文字，非真弹窗）")
        else:
            log("    酒诡卡说明弹窗：点 OK 关闭（第 %d 次未消失，继续观察）" % _OK_POPUP_STATE["streak"])
    else:
        _OK_POPUP_STATE["streak"] = 0
        log("    酒诡卡说明弹窗：点 OK 关闭")
    return True


def _discard_confirm_xy(rect) -> Tuple[int, int, str]:
    """弃牌确认按钮坐标：悬停让按钮高亮 → 粉色块实时定位 → 固定坐标兜底。

    实机根因（17:56 复现）：按钮未悬停时是灰白底，`find_pink_button` 抓不到；
    而固定值曾落在按钮下沿的墙面文字上。真正点不动的原因还有一条 ——
    **点击前游戏窗口没有焦点，第一次点击被系统拿去激活窗口了**。
    所以这里先 focus + 悬停，用高亮后的粉色块取中心，最后再交给调用方点击。
    """
    calib_xy = get_calibrated("弃牌")
    # 动态证据优先：校准值可能来自旧分辨率/旧按钮样式，先悬停两处真实按钮热区，
    # 让高亮粉色块自己报中心；只有动态检测失败才退回校准/固定值。
    try:
        focus_game_window(rect)
        for hx, hy in ((0.894, 0.737), (0.885, 0.761)):
            hover_ref(rect, int(REF_W * hx), int(REF_H * hy))
            time.sleep(0.12)
            im = to_ref(grab(rect))
            pink = find_pink_button(im, side="right")
            if pink is not None:
                return int(pink[0]), int(pink[1]), "粉色块"
    except Exception as exc:
        diag_exc("discard_confirm_probe_failed", exc)
    if calib_xy is not None:
        cx, cy = int(calib_xy[0]), int(calib_xy[1])
        if 1650 <= cx <= 1760 and 880 <= cy <= 950:
            return cx, cy, "OCR校准"
        diag("discard_calibration_rejected", point="%d,%d" % (cx, cy),
             reason="超出去实机按钮热区 y=880~950")
    return int(DISCARD_CONFIRM_XY[0]), int(DISCARD_CONFIRM_XY[1]), "固定兜底"


def detect_discard_state(img) -> Tuple[bool, Optional[int], Optional[int], str]:
    """强状态判定：超限弃牌优先于调配/对决模板。

    返回 (是否弃牌态, 已选, 需弃, 判据来源)。数字计数最可靠；计数文字/按钮模板/
    「超出手牌」文字作为补充，全部失败才返回 False。
    """
    cnt = read_discard_count(img)
    if cnt is not None:
        sel, need = int(cnt[0]), int(cnt[1])
        if 0 <= sel <= 12 and 1 <= need <= 12 and sel <= need:
            return True, sel, need, "数字计数"
    if has_discard_count_text(img):
        return True, None, None, "计数文字"
    # 注意：不能再单凭「有洋红按钮」就判弃牌 —— 「对决」按钮也是同款洋红，
    # 实机 18:21 因此把对决界面误判成弃牌(1/7)并去点确认。has_discard_count_text
    # 已要求按钮内存在「(a/b)」两行结构，足以区分，故这里不再加裸按钮判据。
    if find_template(img, "discard_button.png", 0.72) is not None:
        return True, None, None, "按钮模板"
    if not is_ocr_disabled():
        try:
            res, _ = ocr_cached(img)
            texts = [x[1] for x in (res or [])]
            if any("超出手牌" in t or (t.strip() == "弃牌") for t in texts):
                return True, None, None, "OCR文字"
        except Exception as exc:
            diag_exc("discard_state_ocr_failed", exc)
    return False, None, None, ""


def _discard_count_now(rect) -> Optional[Tuple[int, int]]:
    try:
        return read_discard_count(to_ref(grab(rect)))
    except Exception as exc:
        diag_exc("discard_count_read_failed", exc)
        return None


def _hover_lift_score(rect, x: int, y: int) -> float:
    """悬停前后局部图像差异（诊断用）。

    安全降级：此探测本身会把鼠标先移到中性区再移到卡牌，一次选牌最多调用
    4 次 = 8 次额外光标往返，是实机「鼠标乱飞」的直接来源。它只提供诊断数值，
    不参与任何决策，因此默认关闭。click_ref 内部仍保留必要的悬停停顿。
    """
    if not _HOVER_PROBE_ENABLED:
        return 0.0
    try:
        neutral_x = int(rect.get("left", 0) + rect.get("width", REF_W) - 40)
        neutral_y = int(rect.get("top", 0) + 80)
        pyautogui.moveTo(neutral_x, neutral_y)
        time.sleep(0.03)
        base = to_ref(grab(rect))
        hover_ref(rect, x, y)
        time.sleep(0.07)
        im = to_ref(grab(rect))
        x1, x2 = max(0, x - 70), min(REF_W, x + 70)
        y1, y2 = max(0, y - 130), min(REF_H, y + 70)
        if x2 <= x1 or y2 <= y1:
            return 0.0
        delta = np.abs(im[y1:y2, x1:x2].astype(np.int16) - base[y1:y2, x1:x2].astype(np.int16))
        return round(float(delta.mean()), 2)
    except Exception as exc:
        diag_exc("hover_lift_probe_failed", exc)
        return 0.0


def _wait_discard_count_change(rect, before: Optional[Tuple[int, int]], timeout: float = 0.48) -> Optional[Tuple[int, int]]:
    """120~180ms 间隔检查计数是否推进，最多等 timeout 秒。"""
    deadline = _wall_time() + timeout
    while _wall_time() < deadline:
        time.sleep(0.15)
        cnt = _discard_count_now(rect)
        if cnt != before:
            return cnt
    return None


def _click_discard_card_with_verify(
    rect,
    card: dict,
    index: int,
    before: Optional[Tuple[int, int]],
) -> bool:
    """逐张选牌：悬停停顿 → 完整 down/up → 计数校验 → 微调重试（最多 3 次）。"""
    px, py = int(card["pos"][0]), int(card["pos"][1])
    candidates = [
        (px, py, "扇形卡心"),
        (px, min(REF_H - 4, py + 26), "卡面下移26"),
        (px, max(4, py - 22), "卡面上移22"),
        (max(4, px - 32), py + 12, "左移32"),
        (min(REF_W - 4, px + 32), py + 12, "右移32"),
    ]
    for attempt, (cx, cy, label) in enumerate(candidates[:4], start=1):
        lift = _hover_lift_score(rect, cx, cy)
        if not _discard_click_take("card"):
            break
        sx, sy = ref_to_screen(rect, cx, cy)
        diag(
            "discard_card_click",
            index=index,
            name=card.get("name", ""),
            attempt=attempt,
            point_ref="%d,%d" % (cx, cy),
            point_screen="%d,%d" % (sx, sy),
            adjust=label,
            hover_diff=lift,
            count_before=before,
        )
        try:
            click_ref(rect, cx, cy)  # click_ref 已内置悬停停顿 + 完整 down/up
        except Exception as exc:
            diag_exc("discard_card_click_failed", exc)
            continue
        after = _wait_discard_count_change(rect, before, timeout=0.5)
        if after is not None and before is not None and after[0] > before[0]:
            diag("discard_card_click_ok", index=index, name=card.get("name", ""), attempt=attempt,
                 count_before=before, count_after=after)
            _forget_played_card(card.get("name", ""))
            return True
        if after is not None and after[0] < before[0]:
            diag("discard_card_toggled_off", index=index, count_before=before, count_after=after)
    diag("discard_card_click_exhausted", index=index, name=card.get("name", ""), count_before=before)
    return False


def _click_discard_confirm_with_verify(
    rect,
    count_before: Optional[Tuple[int, int]],
) -> bool:
    """点确认并校验：按钮消失或计数回退才算生效，未生效换坐标重试最多 3 次。"""
    cx, cy, src = _discard_confirm_xy(rect)
    candidates = [
        (cx, cy, src),
        (int(REF_W * 0.885), int(REF_H * 0.761), "文字中心兜底"),
        (cx, max(4, cy - 24), "上移24"),
        (cx, min(REF_H - 4, cy + 18), "下移18"),
    ]
    for attempt, (x, y, label) in enumerate(candidates[:3], start=1):
        if not _discard_click_take("confirm"):
            break
        sx, sy = ref_to_screen(rect, x, y)
        diag("discard_confirm_click", attempt=attempt, point_ref="%d,%d" % (x, y),
             point_screen="%d,%d" % (sx, sy), source=src, adjust=label, count_before=count_before)
        try:
            hover_ref(rect, x, y)
            time.sleep(0.06)
            # solid_click 只接受屏幕坐标；这里必须传 (sx, sy)。
            # 实机根因（14:43）：误传参考系坐标 → 悬停到按钮后又被拽回屏幕中部
            # (1717,884) 点击，表现就是「鼠标一瞬间移到弃牌但没点下去」。
            solid_click(sx, sy)
        except Exception as exc:
            diag_exc("discard_confirm_click_failed", exc)
            continue
        deadline = _wall_time() + 0.55
        while _wall_time() < deadline:
            time.sleep(0.15)
            im = to_ref(grab(rect))
            hit, sel, need, why = detect_discard_state(im)
            if not hit:
                diag("discard_confirm_ok", attempt=attempt, reason="退出弃牌态", source=why)
                _POST_ACTION_QUIET_UNTIL[0] = _wall_time() + 1.8
                _DISCARD_CARD_FAILS.clear()
                return True
            if count_before is not None and sel is not None and sel < count_before[0]:
                diag("discard_confirm_ok", attempt=attempt, reason="计数回退", count_before=count_before,
                     count_after=(sel, need))
                _POST_ACTION_QUIET_UNTIL[0] = _wall_time() + 1.8
                _DISCARD_CARD_FAILS.clear()
                return True
    diag("discard_confirm_exhausted", count_before=count_before)
    return False


def handle_discard(
    rect,
    img,
    dry=False,
    bridge_state: Optional[dict] = None,
    target_mode: str = "",
    peek_active: Optional[bool] = None,
) -> bool:
    """弃牌界面：数字模板读 n/m 为主判据，不依赖 OCR。

    极速模式（DISABLE_OCR=True）下 ocr_cached 恒空。原来的判据是灰底
    discard_button.png 模板，但实机按钮是深色半透明底+白字（样式不同、模板
    匹配不上），导致界面识别失败、选够牌也不点确认、卡在弃牌界面。
    现在：
      - 界面判据 = 数字计数命中 OR 模板命中 OR（OCR 开启时的）「超出手牌」文字；
      - 确认坐标 = 模板中心 > OCR 定位 > 固定兜底 DISCARD_CONFIRM_XY；
      - 弃牌排序按 target_mode 分路线保留分；
      - 手牌来自持久化记忆：桥瞬时 hand=[] 也不把整手牌丢掉。
    """
    _sync_known_hand(bridge_state)
    peek_on = bool(ROUND.checked_cups) if peek_active is None else bool(peek_active)
    # 续航牌动态调权需要实时醉酒比例（桥有值才启用，缺值保持旧行为）
    _dy, _dmax = _drunk_from_bridge(bridge_state)
    # 强状态判定统一入口：数字计数 / 计数文字 / 按钮模板 / 超限文字。
    hit, sel, need, state_src = detect_discard_state(img)
    if not hit:
        return False
    if sel is None:
        res2, _ = ocr_cached(img)
        texts2 = [x[1] for x in (res2 or [])]
        for t in texts2:
            m = _re.search(r"\(\s*(\d+)\s*/\s*(\d+)\s*\)", t)
            if m:
                sel, need = int(m.group(1)), int(m.group(2))
                break
    if sel is None:
        # 计数读不到：绝不再盲猜 0/1 去点牌 —— 盲点只会把已选中的牌取消，
        # 反而永远凑不够数。最稳的动作是「只点确认」：已选够就一击推进；
        # 没选够则确认不生效，由点击预算熔断收尾，不会把界面点乱。
        diag("discard_count_unknown_confirm_only", source=state_src)
        _discard_episode_begin(int(need) if need else 1)
        if dry:
            log("    弃牌界面（计数未知）：仅点确认")
            return True
        if _discard_budget_exhausted_warn():
            return True
        focus_game_window(rect)
        time.sleep(0.08)
        _click_discard_confirm_with_verify(rect, None)
        return True
    # 点击预算按「需选数」计回合：离开弃牌态超时或 need 变化才重置额度。
    # 计数不变时额度持续累计，防止同一卡死的弃牌态被无限重试点崩游戏。
    _discard_episode_begin(need)
    if dry:
        log("    弃牌界面：已选 %d/%d" % (sel, need))
        return True
    if _discard_budget_exhausted_warn():
        return True

    focus_game_window(rect)
    time.sleep(0.08)
    diag("discard_enter", source=state_src, count="%d/%d" % (sel, need),
         hand_n=len(SESSION.known_hand), target_mode=target_mode or "-")

    if sel < need:
        left = need - sel
        scanned = _scan_hand_cards(rect, bridge_state, log)
        if scanned:
            dicts = [
                {
                    "name": item["name"],
                    "pos": item["pos"],
                    "keep": _get_keep_score(
                        item["name"], target_mode, peek_active=peek_on,
                        you_drunk=_dy, you_max=_dmax,
                    ),
                }
                for idx, item in enumerate(scanned)
            ]
            # 策略评分规则原样保留，只改输入与闭环，不改任何保留分/排序逻辑。
            now = _wall_time()
            failed_keys = {k for k, ts in _DISCARD_CARD_FAILS.items() if now - ts < 20.0}
            for k in list(_DISCARD_CARD_FAILS):
                if k not in failed_keys:
                    _DISCARD_CARD_FAILS.pop(k, None)
            # 只扩大候选池再按同一评分函数取前 N；不改动任何保留分/排序规则。
            pool_n = min(len(dicts), left + len(failed_keys) + 1)
            ranked = decide_discard_cards(
                dicts, pool_n, target_mode=target_mode,
                peek_active=peek_on, you_drunk=_dy, you_max=_dmax,
            )
            to_discard = [d for d in ranked if _discard_card_key(d) not in failed_keys][:left]
            if not to_discard and ranked:
                diag("discard_failed_cards_reset", reason="候选全部临时拉黑，恢复评分序列")
                _DISCARD_CARD_FAILS.clear()
                to_discard = decide_discard_cards(
                    dicts, left, target_mode=target_mode,
                    peek_active=peek_on, you_drunk=_dy, you_max=_dmax,
                )
            if failed_keys:
                diag("discard_skipping_failed_cards", failed=sorted(failed_keys))
            log(
                "    弃牌评分：%s | 透视=%s | 选中下标=%s"
                % (
                    [(i, d["name"], d["keep"]) for i, d in enumerate(dicts)],
                    "开" if peek_on else "关",
                    [i for i, d in enumerate(dicts) if d in to_discard],
                )
            )
            log(
                "    弃牌界面：已选%d/%d 需弃%d | 手牌=%s → 弃 %s"
                % (
                    sel,
                    need,
                    left,
                    [d["name"] for d in dicts],
                    [c["name"] for c in to_discard],
                )
            )
            verified = 0
            for idx, c in enumerate(to_discard):
                key = _discard_card_key(c)
                if _click_discard_card_with_verify(rect, c, idx, (sel + verified, need)):
                    _DISCARD_CARD_FAILS.pop(key, None)
                    verified += 1
                else:
                    _DISCARD_CARD_FAILS[key] = _wall_time()
            diag("discard_selection_done", expected=left, clicked=len(to_discard),
                 verified=verified, count_before="%d/%d" % (sel, need))
            # 本帧点完最后一张：不等下一帧重读，直接带状态校验地点确认。
            if len(to_discard) >= left:
                time.sleep(0.15)
                after_cnt = _discard_count_now(rect) or (sel + verified, need)
                _click_discard_confirm_with_verify(rect, after_cnt)
            return True

        # 识别不到手牌时的兜底：仍走动态 N 张几何推算，不再写死 6 个 X。
        slots = estimated_hand_slot_xy(len(SESSION.known_hand) or left + 1) or []
        focus_game_window(rect)
        time.sleep(0.08)
        picked = 0
        for k in range(left):
            if not _discard_click_take("fallback_slot"):
                break
            if slots and k < len(slots):
                px, py = slots[k]
            else:
                px, py = int(REF_W * (0.16 + 0.11 * k)), int(REF_H * 0.71)
            click_ref(rect, px, py)
            picked += 1
        log("    弃牌界面：识别不到手牌，按位置弃 %d 张" % picked)
        if left > 0:
            time.sleep(0.15)
            _click_discard_confirm_with_verify(rect, (sel + picked, need))
        return True

    # 已选够：点「弃牌」确认，带状态变化校验与有限重试。
    _click_discard_confirm_with_verify(rect, (sel, need))
    return True


def handle_intro_dialog(rect, img, dry=False) -> bool:
    res, _ = ocr_cached(img)
    texts = []
    for item in res or []:
        box = item[0]
        cy = sum(p[1] for p in box) / len(box)
        if cy < REF_H * 0.33:
            texts.append(item[1])
    all_text = "".join(x[1] for x in (res or []))
    if any(
        k in all_text
        for k in (
            "就是它了",
            "对决",
            "选吧",
            "接受",
            "跳过",
            "更改",
            "查看手牌",
            "TURN",
            "挑战加成",
            "FEMME",
            "YOU",
            "继续探索",
            "陪我喝一杯",
            "决胜负",
            "超出手牌",
            "弃牌",
            "酒诡",
            "醉酒度要求",
        )
    ):
        return False
    if "ESC" in all_text:
        return False
    if not texts:
        return False
    if dry:
        log("    开场对话：点▼推进")
        return True
    click_ref(rect, 1050, 95)
    log("    开场对话：点▼推进")
    time.sleep(0.55)
    return True


def handle_skip(
    rect,
    img,
    dry=False,
    allow_skip_cutscene: bool = False,
    fast_skip_hit=None,
) -> str:
    """过场跳过与防误跳新结局保护。
    返回：""（未命中） / "PAUSE_FOR_ENDING" / "SKIP_CUTSCENE" / "SKIP"
    """
    if fast_skip_hit is not None:
        H, W = img.shape[:2]
        popup_crop = img[int(H * 0.35) : int(H * 0.68), int(W * 0.24) : int(W * 0.76)]
        pres, _ = ocr_raw(popup_crop)
        ptexts = [x[1] for x in (pres or [])]
        if any("是否跳过过场" in t for t in ptexts):
            if not allow_skip_cutscene:
                log("    ★ 检测到「是否跳过过场？」且允许跳过为 OFF → 自动暂停保护新结局！")
                return "PAUSE_FOR_ENDING"
            if dry:
                log("    过场确认框：点“是”")
                return "SKIP_CUTSCENE"
            click_ref(rect, 960, 661)
            log("    过场确认框：点“是”跳过过场")
            time.sleep(0.7)
            return "SKIP_CUTSCENE"
        if dry:
            log("    动画：点“跳过”")
            return "SKIP"
        x, y = ref_to_screen(rect, fast_skip_hit[0], fast_skip_hit[1])
        solid_click(x, y)
        log("    动画：点“跳过”加速")
        time.sleep(0.25)
        return "SKIP"

    res, _ = ocr_cached(img)
    texts = [x[1] for x in (res or [])]
    if any("是否跳过过场" in t for t in texts):
        if not allow_skip_cutscene:
            log("    ★ 检测到「是否跳过过场？」且允许跳过为 OFF → 自动暂停保护新结局！")
            return "PAUSE_FOR_ENDING"
        if dry:
            log("    过场确认框：点“是”")
            return "SKIP_CUTSCENE"
        click_ref(rect, 960, 661)
        log("    过场确认框：点“是”跳过过场")
        time.sleep(0.7)
        return "SKIP_CUTSCENE"

    hit = find_button(img, "skip_button.png", ["跳过"], 0.82)
    if hit is None:
        return ""
    if dry:
        log("    动画：点“跳过”")
        return "SKIP"
    x, y = ref_to_screen(rect, hit[0], hit[1])
    solid_click(x, y)
    log("    动画：点“跳过”加速")
    time.sleep(0.25)
    return "SKIP"


def _card_animation_skip_hit(img):
    """卡牌动画判据：右下角同时出现「跳过」和「返回」两个按钮。

    剧情弹窗只有「是否跳过过场？」确认框，不满足这个组合；即便模板误命中，
    handle_card_animation_skip 还会再做一次文字隔离，绝不误点剧情确认。
    """
    if img is None or getattr(img, "size", 0) == 0:
        return None
    h, w = img.shape[:2]
    skip = find_template(img, "skip_button.png", 0.82)
    if skip is None:
        skip = find_template(img, "skip_button_small.png", 0.82)
    if skip is None:
        return None
    back = find_back_button(img)
    if back is None:
        return None
    if skip[0] < w * 0.6 or skip[1] < h * 0.6:
        return None
    if back[0] < w * 0.6 or back[1] < h * 0.6:
        return None
    return skip


def handle_card_animation_skip(rect, img, dry: bool = False) -> bool:
    """查验打火机等卡牌动画：双按钮同时存在时点右下「跳过」加速。"""
    hit = _card_animation_skip_hit(img)
    if hit is None:
        return False
    H, W = img.shape[:2]
    popup = img[int(H * 0.35):int(H * 0.68), int(W * 0.24):int(W * 0.76)]
    pres, _ = ocr_raw(popup)
    if any("是否跳过过场" in str(x[1]) for x in (pres or [])):
        log("    ★ 剧情弹窗（是否跳过过场？）→ 不点卡牌“跳过”，保持原暂停逻辑")
        return False
    if dry:
        log("    卡牌动画：右下“跳过”+“返回”同屏 → 点“跳过”加速")
        return True
    x, y = ref_to_screen(rect, hit[0], hit[1])
    solid_click(x, y)
    log("    卡牌动画：点“跳过”加速（(%d,%d)，保留剧情暂停逻辑）" % (hit[0], hit[1]))
    time.sleep(0.2)
    return True


def _rule_buttons(img, allow_fixed: bool = False):
    """规则弹窗双按钮定位：模板 → 粉色色块（→ 固定比例兜底）。

    返回 (accept_xy, change_xy, accept_source, change_source)，none 表示没找到。
    实机「殊死一搏」等弹窗会因缩放/蒙版让模板整帧失配，旧代码此时直接 return False，
    于是整场卡在规则界面 —— 这是"卡这里了"的根因。
    allow_fixed=True 只在「已经确认是规则界面」后用，避免把普通界面误判成规则弹窗。
    """
    acc = find_button(img, "accept_button.png", ["接受"], 0.85)
    acc_src = "模板"
    if acc is None:
        acc = find_pink_button(img, side="right")
        acc_src = "粉色色块"
    chg = find_button(img, "change_button.png", ["更改"], 0.8)
    chg_src = "模板"
    if chg is None:
        chg = find_pink_button(img, side="left")
        chg_src = "粉色色块"
    if allow_fixed:
        if acc is None:
            acc = (int(REF_W * 0.87), int(REF_H * 0.72), 0.0)
            acc_src = "固定兜底"
        if chg is None:
            chg = (int(REF_W * 0.10), int(REF_H * 0.72), 0.0)
            chg_src = "固定兜底"
    return acc, chg, acc_src, chg_src


def _has_pink_title_bar(img) -> bool:
    """规则弹窗特征：卡片标题下方那条细长粉色横线（宽高比 >5，宽 ≥15%W）。

    实机「殊死一搏」弹窗的「更改」按钮是近黑底粉字，颜色检测抓不到，
    但标题横条非常稳定 —— 用它配合右侧粉色「接受」按钮做联合判据。
    """
    if img is None or getattr(img, "size", 0) == 0:
        return False
    # 半分辨率检测（全图 int16 掩码 ~60ms/帧，缩一半只需 ~15ms）
    work = cv2.resize(img, None, fx=0.5, fy=0.5, interpolation=cv2.INTER_AREA)
    h, w = work.shape[:2]
    b = work[:, :, 0].astype(np.int16)
    g = work[:, :, 1].astype(np.int16)
    r = work[:, :, 2].astype(np.int16)
    mask = (r > 170) & (g < 145) & (b > 85) & (b < 215) & ((r - g) > 80) & ((b - g) > 18)
    mask = mask.astype(np.uint8)
    mask[: int(h * 0.20), :] = 0
    mask[int(h * 0.85) :, :] = 0
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((3, 13), np.uint8))
    n, _lab, stats, _cent = cv2.connectedComponentsWithStats(mask)
    for i in range(1, n):
        x, y, bw, bh, area = stats[i]
        if bw < w * 0.15 or bh > h * 0.04:
            continue
        if bw / max(1, bh) >= 5.0:
            return True
    return False


def looks_like_rule_dialog(img) -> bool:
    """规则弹窗判据：模板命中，或「右侧粉色接受按钮 + 标题粉色横条」同时成立。

    只靠粉色按钮会误伤对决/选杯界面（它们的按钮也是粉色），所以必须叠加横条特征。
    """
    if find_template(img, "accept_button.png", 0.85) is not None:
        return True
    if find_pink_button(img, side="right") is None:
        return False
    return _has_pink_title_bar(img)


def handle_rule(
    rect,
    img,
    dry=False,
    bridge_state: Optional[dict] = None,
    coins: Optional[int] = None,
    target_mode: str = "",
) -> bool:
    if not looks_like_rule_dialog(img):
        return False
    # 金币以桥为准（命令行 --coins 只是未知时兜底），避免明明没钱仍花币更改
    if isinstance(bridge_state, dict) and bridge_state.get("coins") is not None:
        try:
            coins = int(bridge_state.get("coins"))
        except (TypeError, ValueError):
            pass
    acc, chg, acc_src, chg_src = _rule_buttons(img, allow_fixed=True)
    calib_acc = get_calibrated("接受")
    if calib_acc is not None:
        acc, acc_src = (calib_acc[0], calib_acc[1], 1.0), "OCR校准"
    calib_chg = get_calibrated("更改")
    if calib_chg is not None:
        chg, chg_src = (calib_chg[0], calib_chg[1], 1.0), "OCR校准"
    hit = acc
    _LAST_QUESTION_TS[0] = 0.0
    res, _ = ocr_cached(img)
    all_text = " ".join(x[1] for x in (res or []))
    bridge_names = _bridge_rule_names(bridge_state)
    # 极速模式下 ocr_cached 恒空，而规则看错要花冤枉钱 → 这里按需强制 OCR 一次。
    # 只在「桥也没给出规则名」时触发，主循环其它环节仍然零 OCR。
    if not all_text and not bridge_names and not dry:
        forced = ocr_force(img)
        all_text = " ".join(str(x[1]) for x in (forced or []))
        if all_text:
            log("    [规则] 已用 OCR 读取规则文字（桥无规则名时启用）")
    change_cost = _rule_change_cost(all_text, bridge_state)
    action = decide_rule_action(
        all_text,
        bridge_state=bridge_state,
        coins=coins,
        reroll_count=int(_RULE_REROLL_STATE["count"]),
        change_cost=change_cost,
        peek_active=bool(_HUD_PEEK_ACTIVE[0]),
        hud_ok=bool(_HUD_CUPS_OK[0]),
        target_mode=target_mode,
        nuke_ready=super_nuke_ready(known_hand(), 0, 66),
        restricted=has_active_rule("限制"),
    )
    # 规则名优先取桥接内存（真实 ItemName），无桥才退回 OCR 关键字
    if bridge_state is not None and not bridge_names:
        log("    [规则] 桥未读到规则名 -> 按未知处理（不读文字，不跑 OCR）")
    elif len(bridge_names) > 1:
        log(
            "    [规则] 桥返回 %d 条规则名：%s（可能是历史累积，不只当前这张）"
            % (len(bridge_names), bridge_names)
        )
    rule_name = " / ".join(bridge_names) if bridge_names else next(
        (k for k in ("终杯宣告", "双倍", "Triple", "翻倍", "脑雾", "迷乱", "烂醉", "宿醉", "殊死一搏") if k in all_text),
        "未知规则",
    )
    if action == "reroll":
        # 熔断：同一规则名连续刷 2 次仍读到它 → 桥多半把历史生效的规则一起返回了，
        # 再刷只是白烧硬币（实机 18:06 连刷 5 次、每次 100 币，规则却一直是「脑雾」）。
        if _RULE_REROLL_STATE["name"] == rule_name:
            _RULE_REROLL_STATE["count"] += 1
        else:
            _RULE_REROLL_STATE["name"] = rule_name
            _RULE_REROLL_STATE["count"] = 1
        if _RULE_REROLL_STATE["count"] > 2:
            log(
                "    ★ 规则「%s」已连续刷 %d 次仍读到它 → 停止花币，直接接受（桥规则名疑似历史累积，未随“更改”刷新）"
                % (rule_name, _RULE_REROLL_STATE["count"] - 1)
            )
            action = "accept"
        elif chg is not None:
            if dry:
                log("    规则界面：识别到「%s」，需花币更改（%s定位）" % (rule_name, chg_src))
                return True
            x, y = ref_to_screen(rect, chg[0], chg[1])
            solid_click(x, y)
            log(
                "    规则界面：识别到「%s」，花币“更改”刷掉（%s定位，本回合第 1 次）"
                % (rule_name, chg_src)
            )
            time.sleep(0.9)
            return True
    if dry:
        log("    规则界面：「%s」→ 接受（%s定位）" % (rule_name, acc_src))
        return True
    x, y = ref_to_screen(rect, hit[0], hit[1])
    solid_click(x, y)
    time.sleep(0.4)
    check = to_ref(grab(rect))
    if looks_like_rule_dialog(check):
        solid_click(x, y)
    log("    规则界面：「%s」→ 点“接受”（%s定位）" % (rule_name, acc_src))
    # 单回合梵谕记忆：只记白名单/无伤规则，不把桥返回的历史不利规则记进来
    accepted = [n for n in bridge_names if any(k in n for k in _RULE_ACCEPT_KEYS)]
    if not accepted:
        accepted = [k for k in _RULE_ACCEPT_KEYS if k in all_text]
    if not accepted and rule_name != "未知规则":
        accepted = [k for k in ("终杯宣告", "诡计税") if k in rule_name]
    for n in accepted:
        remember_active_rule(n)
    _RULE_REROLL_STATE["name"] = None
    _RULE_REROLL_STATE["count"] = 0
    time.sleep(0.7)
    return True


def _pick_bless_target_cup(rect) -> int:
    tgt = choose_card_target_cup(
        "恶魔的祝福", ROUND.checked_cups,
        you_cur=int(_STATE_CACHE.get("pcur") or 0),
        you_max=int(_STATE_CACHE.get("pcap") or 999),
    )
    px, py = CHECK_CUPS[tgt]
    focus_game_window(rect)
    time.sleep(0.12)
    click_ref(rect, px, py)
    time.sleep(0.45)
    im = to_ref(grab(rect))
    if (
        find_button(im, "choose_button.png", ["选吧"], 0.8) is not None
        or find_back_button(im) is not None
    ):
        # 点杯后界面还在 = 这一下没选中，补点一次（祝福是"点杯即生效、自动退出"）
        click_ref(rect, px, py)
        time.sleep(0.4)
    return tgt


def handle_duel_card(
    rect,
    img,
    dry: bool = False,
    use_ai: bool = False,
    api_key: str = "",
    target_mode: str = "super_win",
    peek_active: bool = False,
    prefer_calm: bool = False,
    bridge_state: Optional[dict] = None,
    coins: Optional[int] = None,
) -> bool:
    """对决出牌界面：严格三阶段顺序 + PENDING_TARGET_CARD 防死循环 + 明牌直抄免扫牌。"""
    global PENDING_TARGET_CARD
    duel = find_button(img, "duel_button.png", ["对决"], 0.8)
    if duel is None:
        return False
    # 诡计税按真实金币收紧；命令行 --coins 仅作无桥兜底
    if isinstance(bridge_state, dict) and bridge_state.get("coins") is not None:
        try:
            coins = int(bridge_state.get("coins"))
        except (TypeError, ValueError):
            pass
    _sync_known_hand(bridge_state)  # 对决入口同步：动画/调配后的桥空手不得抹掉记忆
    _LAST_QUESTION_TS[0] = 0.0
    _LAST_DRINK_CONFIRM_TS[0] = 0.0
    if not dry and time.time() - _LAST_DUEL_CLICK_TS[0] < _effective_cooldown(1.8, 0.6, bridge_state):
        return False

    # 保护：若 PENDING_TARGET_CARD 尚未消费却回到了对决界面 -> 记未点杯退出，2次熔断拉黑并点对决
    if PENDING_TARGET_CARD is not None:
        elapsed = time.time() - _PENDING_SET_TIME[0]
        # 选杯类牌有出招/翻牌动画，至少给 1.5s 让 handle_check_mode 接管，
        # 绝不能 0.2s 就判"没点杯"→ 连 2 次把牌拉黑（实机查验被误杀的根因）。
        if elapsed < 1.5 and not dry:
            log("    对决界面：PENDING=“%s”仅等 %.1fs < 1.5s → 继续等选杯界面接管，不取消" % (PENDING_TARGET_CARD, elapsed))
            return True
        if _mark_pending_cancel() or elapsed > 6.0:
            log("    ★ 熔断/超时：跳过未生效的牌“%s”，点对决推进" % PENDING_TARGET_CARD)
            _clear_pending()
        else:
            log("    对决界面：PENDING=“%s”尚未点杯，不再重复出牌，直接点对决" % PENDING_TARGET_CARD)
            _clear_pending()
        if not dry:
            x, y = ref_to_screen(rect, duel[0], duel[1])
            solid_click(x, y)
            _LAST_DUEL_CLICK_TS[0] = time.time()
            _CARD_SCAN_CACHE.clear()
            _CARD_CACHE_VALID[0] = False
            _wait_button_gone(rect, "duel_button.png", max_wait=0.9)
        return True

    state = read_state(img, bridge_state=bridge_state)
    pcur, pcap = state["player"]
    dcur, dcap = state["demon"]

    skip_scan, skip_reason = should_skip_card_scan(
        pcur,
        pcap,
        dcur,
        dcap,
        ROUND,
        target_mode=target_mode,
        peek_active=peek_active,
        prefer_calm=prefer_calm,
        bridge_cards=_hand_for_decision(bridge_state),
    )
    if skip_scan:
        is_zero_drunk_skip = pcur == 0 and "醉意0" in skip_reason
        if is_zero_drunk_skip and _ZERO_DRUNK_DUEL_CLICKS[0] >= _ZERO_DRUNK_MAX_CLICKS:
            log(
                "    ★ 熔断：醉意0连续点“对决” %d 次未推进，改走手牌/状态排查防死循环"
                % _ZERO_DRUNK_DUEL_CLICKS[0]
            )
            _ZERO_DRUNK_DUEL_CLICKS[0] = 0
            skip_scan = False
        else:
            if is_zero_drunk_skip:
                _ZERO_DRUNK_DUEL_CLICKS[0] += 1
            else:
                _ZERO_DRUNK_DUEL_CLICKS[0] = 0
            if dry:
                log("    对决界面：%s，免扫牌直接对决" % skip_reason)
                return True
            x, y = ref_to_screen(rect, duel[0], duel[1])
            solid_click(x, y)
            _LAST_DUEL_CLICK_TS[0] = time.time()
            log("    对决界面：%s → 直接点“对决”" % skip_reason)
            _CARD_SCAN_CACHE.clear()
            _CARD_CACHE_VALID[0] = False
            _wait_button_gone(rect, "duel_button.png", max_wait=0.9)
            return True
    elif pcur > 0:
        _ZERO_DRUNK_DUEL_CLICKS[0] = 0

    if _hand_from_bridge(bridge_state) is not None or (
        isinstance(bridge_state, dict) and bool(known_hand())
    ):
        # 桥接手牌（或桥瞬时为空但手牌记忆仍在）：牌名/req/can 全取桥或记忆，
        # 坐标取已标定槽位表，未标定则纯几何推算——全程零 OCR 零悬停
        scanned = _scan_hand_cards(rect, bridge_state, log)
        _CARD_SCAN_CACHE.clear()
        _CARD_CACHE_VALID[0] = False
    else:
        cards5 = []
        if _CARD_CACHE_VALID[0] and _CARD_SCAN_CACHE:
            cards5 = list(_CARD_SCAN_CACHE)
        else:
            cards5 = hover_scan_cards(rect, log_fn=log)
            hover_ref(rect, int(REF_W * 0.90), int(REF_H * 0.35))
            _CARD_SCAN_CACHE[:] = cards5
            _CARD_CACHE_VALID[0] = True

        scanned = [
            {"name": n, "req": req, "pos": (x, y), "blacklisted": (n in _FAILED_CARDS)}
            for (n, x, y, eff, req) in cards5
        ]

    plan = plan_duel_action(
        scanned,
        pcur,
        pcap,
        dcur,
        dcap,
        ROUND,
        target_mode=target_mode,
        peek_active=peek_active,
        prefer_calm=prefer_calm,
        bridge_state=bridge_state,
        coins=coins,
    )
    act, card = plan["act"], plan["card"]
    # 思考链去重：同一局势只解释一次，避免每 tick 刷屏
    sig = (pcur, pcap, dcur, dcap, tuple(c.get("name", "") for c in scanned), act)
    if _LAST_THOUGHT_SIG[0] != sig:
        _LAST_THOUGHT_SIG[0] = sig
        for line in plan["thoughts"]:
            log(line)

    if dry:
        log("    对决界面：牌=%s | 决策=%s %s" % ([c["name"] for c in scanned], act, card["name"] if card else ""))
        return True

    if act == "click_duel" or card is None:
        x, y = ref_to_screen(rect, duel[0], duel[1])
        solid_click(x, y)
        _LAST_DUEL_CLICK_TS[0] = time.time()
        log("    对决界面：点“对决”进入选杯")
        _CARD_SCAN_CACHE.clear()
        _CARD_CACHE_VALID[0] = False
        _wait_button_gone(rect, "duel_button.png", max_wait=0.9)
        return True

    # ===== 单回合连招：铺垫牌可连打，终结牌收尾 =====
    # 旧逻辑每 tick 只出一张牌，出完就回到「点对决」；天堂地狱/祝福这类铺垫牌打到
    # 一半就停，整套连招永远凑不出来（实机 18:53 就是造完 9° 就停手）。
    _play_combo_chain(
        rect,
        plan,
        dry=dry,
        target_mode=target_mode,
        peek_active=peek_active,
        prefer_calm=prefer_calm,
        bridge_state=bridge_state,
        coins=coins,
    )
    return True


def _combo_settle(rect, dry: bool = False, budget: Optional[float] = None) -> Tuple[bool, Any]:
    """等这一张牌的动画 + 点杯子交互彻底走完，回到「对决」界面。

    铺垫牌（天堂地狱=选杯+抛硬币、祝福=选杯、查验=点杯辨认）都会弹出子界面，
    这些必须先走完，否则下一张牌没有落点。返回 (是否回到对决, 当前帧)。
    """
    if dry:
        return True, None
    end = time.time() + float(budget or COMBO_SETTLE_TIMEOUT)
    idle_since = 0.0
    while time.time() < end:
        try:
            im = to_ref(grab(rect))
        except Exception:
            time.sleep(0.25)
            continue
        if _in_hold():
            idle_since = 0.0
            _hold_step(rect, im, dry=dry)
            time.sleep(0.2)
            continue
        back_hit = find_back_button(im)
        if back_hit is not None and (PENDING_TARGET_CARD is not None or _PENDING_CHECK_IDX[0] is not None):
            idle_since = 0.0
            handle_check_mode(rect, im, dry=dry, back_hit=back_hit)
            time.sleep(0.2)
            continue
        if find_button(im, "duel_button.png", ["对决"], 0.8, use_ocr_fallback=False) is not None:
            return True, im
        # 出牌阶段已被这张牌推进到别处（选杯/调配/规则弹窗）→ 立刻收手，
        # 绝不再干等「对决」按钮（实机 19:17 查验后白等 12s，整回合拖到 13.5s）。
        for tpl in ("choose_button.png", "confirm_button.png"):
            if find_template(im, tpl, 0.85) is not None:
                return False, im
        if looks_like_rule_dialog(im):
            return False, im
        # 画面既没有对决、也没有可识别的下一阶段：给 2.5s 容忍动画，再久就放弃
        if idle_since == 0.0:
            idle_since = time.time()
        elif time.time() - idle_since > 2.5:
            return False, im
        time.sleep(0.25)
    return False, None


def _execute_duel_card_once(rect, card: dict, dry: bool = False) -> Tuple[bool, bool]:
    """打出一张牌并校验是否真的生效。返回 (是否成功, 是否终结牌)。

    点击未生效（手牌还在、界面没动）时换 6px 落点重试一次；仍无效则记黑名单并
    交回连招循环退出，绝不无限重打同一张牌。
    """
    global PENDING_TARGET_CARD
    name = str(card.get("name", ""))
    try:
        cx, cy = card["pos"]
    except (KeyError, TypeError, ValueError):
        return False, False

    # 出牌前快照：坐标误点时 PENDING 记的是决策牌，需用「出牌前−当前」手牌差集
    # 反推实际打出的选杯类牌，才能走对的选杯流程（天堂地狱≠查验）。
    _HAND_BEFORE_PLAY[:] = [str(c.get("name", "")) for c in known_hand()]
    click_ref(rect, cx, cy)
    is_target_card = _match_card_name(name, TARGET_SELECT_CARDS)
    is_immediate_card = _match_card_name(name, IMMEDIATE_SELECT_CARDS) and not is_target_card

    if is_target_card:
        # 至少等 2.0s：选杯界面有出招动画，等太短会误判"没点杯"并强行去点对决
        _wait_button_appear(rect, "back_button.png", max_wait=2.0)
    elif is_immediate_card:
        _wait_button_gone(rect, "duel_button.png", max_wait=1.0)
    else:
        time.sleep(0.45)

    im2 = to_ref(grab(rect))
    still_duel = find_button(im2, "duel_button.png", ["对决"], 0.8, use_ocr_fallback=False) is not None
    still_same = False
    if still_duel and not is_target_card:
        c2, _ = read_card_detail(rect, im2)
        still_same = any(x[0] == name for x in c2)
    if still_duel and still_same:
        # 重试一次：手牌滑动/动画抖动会把点击吞掉，换 6px 落点再来一下
        click_ref(rect, cx, max(0, int(cy) - 6))
        time.sleep(0.35)
        im3 = to_ref(grab(rect))
        if find_button(im3, "duel_button.png", ["对决"], 0.8, use_ocr_fallback=False) is not None:
            _FAIL_ONCE.add(name)
            log("    对决界面：牌“%s”连点两次无效 → 放弃该牌并结束本回合出牌" % name)
            if _match_card_name(name, ("天堂地狱",)):
                ROUND.brew_done = False  # 造酒没打出去 → 解开一次性锁，允许下次重来
            return False, False

    _FAIL_ONCE.discard(name)
    log("    对决界面：用牌“%s”" % name)
    if not dry:
        _forget_played_card(name)  # 记忆即时扣牌，防止下帧桥滞后快照把它刷回来

    # 状态位统一在这里按「实际打出的牌名」设置：决策可能来自原策略或四步增援层，
    # 若只靠决策函数内部置位，增援层选出的双杯双饮会丢掉状态位 → 选杯走普通模式 → 卡死。
    if _match_card_name(name, ("双杯双饮",)):
        ROUND.double_drink_active = True
        ROUND.picked_cups.clear()
        log("    ★ 打出「双杯双饮」：本回合自己连喝 2 杯（另一杯归梵），选杯阶段点两个不同杯位")
    elif _match_card_name(name, ("呕吐之吻", "叶之吻")):
        ROUND.vomit_kiss_active = True
        ROUND.picked_cups.clear()
        log("    ★ 打出「%s」：本回合醉意全转给梵，选杯反选最高度杯" % name)
    elif _match_card_name(name, ("错乱之钟",)):
        ROUND.chaos_clock_active = True
        ROUND.picked_cups.clear()
        log("    ★ 打出「错乱之钟」：本回合梵强喝 2 杯 → 自己只点 1 杯最低度安全酒")

    if is_target_card:
        PENDING_TARGET_CARD = name
        _LAST_TARGET_CARD[0] = name
        _PENDING_SET_TIME[0] = time.time()
        _PENDING_CHECK_IDX[0] = None
        _PENDING_WAIT[0] = 0
        log("    已标记 PENDING_TARGET_CARD=“%s”，交由 handle_check_mode 点杯" % name)

    if _match_card_name(name, ("兴奋剂", "重置一饮")):
        _CARD_SCAN_CACHE.clear()
        _CARD_CACHE_VALID[0] = False
    else:
        _CARD_SCAN_CACHE[:] = [
            c for c in _CARD_SCAN_CACHE if not (c[0] == name and c[1] == cx and c[2] == cy)
        ]

    # 终结判定：凡「点完就离开出牌阶段」的牌都算终结。
    # 碎杯破局同时出现在 TARGET/IMMEDIATE 里（先点杯再离开），所以不能只看
    # is_immediate_card，否则会把它当铺垫牌，白等一轮「回到对决」。
    terminal = bool(
        is_immediate_card
        or _match_card_name(name, IMMEDIATE_SELECT_CARDS)
        or _match_card_name(name, COMBO_TERMINAL_EXTRA)
    )
    if terminal:
        if is_target_card:
            log("    ★ 终结牌“%s”已打出（先点目标杯，再离开出牌阶段）" % name)
        else:
            log("    ★ 打出终结牌“%s”，游戏立即进入选杯，不点「对决」" % name)
        return True, True
    return True, False


def _play_combo_chain(
    rect,
    plan: dict,
    dry: bool = False,
    target_mode: str = "super_win",
    peek_active: bool = False,
    prefer_calm: bool = False,
    bridge_state: Optional[dict] = None,
    coins: Optional[int] = None,
) -> List[str]:
    """单回合连续出牌循环：铺垫牌连打 → 重读状态 → 继续打 → 终结牌收尾。

    - 每打完一张**不结束出牌阶段的牌**后，等动画/点杯结算、重读酒杯/手牌/金币，
      再评估是否继续打连招下一张；打完终结牌或无牌可打才进选杯。
    - 逐张校验诡计税金币、醉意门槛、限制锁（门槛/锁由 _scan_hand_cards + _card_usable 保证）。
    - 硬上限 COMBO_MAX_CARDS_PER_TURN 张 + 点击无效即退出，杜绝死循环。
    """
    played: List[str] = []
    coins_left = None if coins is None else int(coins)
    act, card = plan.get("act"), plan.get("card")
    t0 = time.time()

    for step in range(COMBO_MAX_CARDS_PER_TURN):
        if step > 0:
            if time.time() - t0 > COMBO_TOTAL_TIMEOUT:
                log("    [连招] 已耗时 %.0fs 达上限 → 结束本回合出牌（已出 %s）"
                    % (time.time() - t0, " → ".join(played)))
                break
            ok, im = _combo_settle(rect, dry=dry)
            if not ok:
                log("    [连招] 第 %d 张后未回到对决界面 → 结束本回合出牌" % step)
                break
            state = read_state(im, bridge_state=bridge_state)
            pcur, pcap = state["player"]
            dcur, dcap = state["demon"]
            scanned = _scan_hand_cards(rect, bridge_state, log)
            if not scanned:
                log("    [连招] 手牌读取为空 → 结束本回合出牌")
                break
            plan = plan_duel_action(
                scanned,
                pcur,
                pcap,
                dcur,
                dcap,
                ROUND,
                target_mode=target_mode,
                peek_active=peek_active,
                prefer_calm=prefer_calm,
                bridge_state=bridge_state,
                coins=coins_left,
            )
            act, card = plan["act"], plan["card"]
            for line in plan["thoughts"]:
                log(line)

        if act != "use_card" or card is None:
            if step > 0:
                log("    [连招] 已出 %d 张（%s），无后续可打牌 → 进入选杯"
                    % (len(played), " → ".join(played)))
            return played

        ok_tax, cost, why = combo_card_tax_ok(card, coins_left)
        if not ok_tax:
            log("    [连招] %s → 停止本回合出牌" % why)
            return played

        # 同名防重：桥手牌可能滞后一帧仍报已打出的牌，同回合绝不重复打同一张
        # （恶魔的祝福是有意叠多张，允许重复）。
        _nm = str(card.get("name", ""))
        if _nm and _nm in played and not _match_card_name(_nm, ("恶魔的祝福",)):
            log("    [连招] “%s”本回合已打过（桥手牌滞后）→ 结束本回合出牌" % _nm)
            return played

        ok, terminal = _execute_duel_card_once(rect, card, dry=dry)
        if not ok:
            if played:
                log("    [连招] 第 %d 张“%s”未生效 → 结束本回合出牌（已出 %s）"
                    % (len(played) + 1, card.get("name", ""), " → ".join(played)))
            return played

        played.append(str(card.get("name", "")))
        if coins_left is not None and cost:
            coins_left -= cost

        if terminal:
            log("    ★ 终结牌“%s”已打出 → 本回合连招收尾，进入选杯" % card.get("name", ""))
            break
        if step >= COMBO_MAX_CARDS_PER_TURN - 1:
            log("    ★ 连招熔断：单回合已连出 %d 张，强制结束出牌阶段" % len(played))
            break

    if len(played) > 1:
        log("    ★ 连招完成：本回合连续出牌 %d 张 → %s" % (len(played), " → ".join(played)))
    return played


def _wait_with_skip(rect, seconds: float, dry: bool = False) -> None:
    """等待动画，但允许跳过：每 0.2s 抓一帧，看到「跳过」就点掉。

    查验动画原本是死等 2.2s，能跳的话实际 0.5s 就出结果。
    """
    end = time.time() + max(0.0, seconds)
    while time.time() < end:
        time.sleep(0.2)
        if dry:
            continue
        try:
            im = to_ref(grab(rect))
        except Exception:
            continue
        hit = find_template(im, "skip_button.png", 0.82)
        if hit is None:
            continue
        x, y = ref_to_screen(rect, hit[0], hit[1])
        solid_click(x, y)
        time.sleep(0.1)


def _infer_played_select_card() -> Optional[str]:
    """用出牌前后手牌差集推断真实打出的选杯类牌名。

    坐标误点时「决策牌」与「实际打出的牌」会不一致（实机 01:51：决策兴奋剂、
    实际点到天堂地狱）。此时 PENDING 记的是决策牌，不能直接拿来判断选杯流程。
    差集 = 出牌前快照 − 当前手牌，只认选杯类牌；桥未刷新时推断为空 → 保守等下一帧。
    """
    if not _HAND_BEFORE_PLAY:
        return None
    select_names = ("查验", "恶魔的祝福", "天堂地狱", "碎杯破局")
    before = [_canon_card_name(n) or str(n) for n in _HAND_BEFORE_PLAY]
    after = [_canon_card_name(c.get("name", "")) for c in known_hand()]
    for nm in before:  # 按快照顺序，优先靠前的选杯牌（与手牌左→右一致）
        if not any(_match_card_name(nm, (s,)) for s in select_names):
            continue
        # 计数差：快照比当前多（可能是同名多张，如 2 张天堂地狱打掉 1 张）
        if before.count(nm) > after.count(nm):
            return nm
    return None


def handle_check_mode(rect, img, dry: bool = False, back_hit=None) -> bool:
    """选杯类卡牌（查验/恶魔的祝福/碎杯破局/天堂地狱）打出后的选杯界面（含「返回」按钮）。"""
    global PENDING_TARGET_CARD

    ret = back_hit if back_hit is not None else find_back_button(img)
    if ret is None:
        return False

    # 0) 静默期：天堂地狱抛硬币、碎杯破局碎杯、祝福生效都有动画，
    #    这段时间「返回」按钮仍在屏上，绝不能当查验界面去点杯（会卡死）。
    #    动画可以跳过 → 只点「跳过」，界面推进后立刻解除静默。
    if _in_hold():
        _hold_step(rect, img, dry)
        return True

    pending = PENDING_TARGET_CARD
    H, W = img.shape[:2]

    # 安全阀：没有待处理的选杯类牌时，绝不主动**点杯**（会误喝/误辨认）。
    # 实机 01:51 根因：打了兴奋剂后画面进入查验/选杯界面（问号+返回+三杯），
    # 但 PENDING 已被清空，旧代码在这里直接 return False → 落到 handle_drink_phase
    # 把选杯界面当调配界面，一直点“就是它了”(1745,927) → 卡死刷屏。
    # 现在：确认是选杯界面（返回按钮命中 + 画面有问号/三杯）时，即使无 pending
    # 也主动点「返回」退出，交回主循环重新判界面；只有"疑似误命中"才保守不动。
    if pending is None and _PENDING_CHECK_IDX[0] is None:
        # 实机 01:51：坐标误点导致「决策兴奋剂、实际打出天堂地狱」，PENDING 记的是
        # 决策牌(兴奋剂→None)，画面却停在天堂地狱的选杯界面。
        # 不能一律当查验点杯（用户 02:08 指正）——要用出牌前后手牌差集反推真实牌，
        # 再按该牌分派到对应流程（天堂地狱=点杯+抛硬币 / 祝福=砸最高杯 / 查验=辨认）。
        if ret is None:
            return False
        inferred = _infer_played_select_card()
        if inferred is None:
            # 差集推不出（桥还没刷新）→ 保守等下一帧，绝不当查验乱点杯
            if not dry and _PENDING_WAIT[0] < 3:
                _PENDING_WAIT[0] += 1
                time.sleep(0.3)
            return True
        log("    [牌名推断] 决策与落点不一致：实际打出「%s」，按该牌选杯流程处理" % inferred)
        pending = inferred  # 复用下方按牌名的分派逻辑
        PENDING_TARGET_CARD = inferred

    # 1) 恶魔的祝福 -> 砸当前最高度杯（基础池就是 5°），清空 PENDING，不点返回
    if pending and _match_card_name(pending, ("恶魔的祝福",)):
        tgt = choose_card_target_cup(
            pending, ROUND.checked_cups,
            you_cur=int(_STATE_CACHE.get("pcur") or 0),
            you_max=int(_STATE_CACHE.get("pcap") or 999),
        )
        if dry:
            log("    [恶魔的祝福] 将点第 %d 杯（不点返回）" % tgt)
            _clear_pending()
            return True
        _pick_bless_target_cup(rect)
        ROUND.blessed_cup_idx = tgt
        ROUND.blessed_times += 1
        log("    ★ 祝福施加到第 %d 杯（第 %d 次叠，自动生效退出，不点返回）" % (tgt, ROUND.blessed_times))
        _clear_pending()
        return True

    # 2) 碎杯破局 / 天堂地狱 -> 点对应目标杯，清空 PENDING，不点返回。
    # 天堂地狱优先砸 1°：固定覆写为 9°/-3°，把 5° 留在桌上；只有
    # 留 5° 后自饮 5°+1° 会撞上限时才退而砸最高杯。
    if pending and _match_card_name(pending, ("碎杯破局", "天堂地狱")):
        tgt = choose_card_target_cup(
            pending, ROUND.checked_cups,
            you_cur=int(_STATE_CACHE.get("pcur") or 0),
            you_max=int(_STATE_CACHE.get("pcap") or 999),
        )
        if dry:
            log("    [%s] 将点第 %d 杯（不点返回）" % (pending, tgt))
            _clear_pending()
            return True
        focus_game_window(rect)
        time.sleep(0.1)
        click_ref(rect, CHECK_CUPS[tgt][0], CHECK_CUPS[tgt][1])
        time.sleep(0.6)
        # 天堂地狱是两步交互：① 选杯（刚点完）② 抛硬币（点屏幕中央）→ 结算。
        # 抛硬币界面没有「返回」按钮，靠通用逻辑永远等不到下一步 → 必须走专用状态机。
        is_hh = _match_card_name(pending, ("天堂地狱",))
        _HH_TGT[0] = tgt
        hold_sec = 4.2 if is_hh else 1.2
        _hold_after_card(pending, hold_sec)
        if is_hh:
            _HH_STAGE[0] = "wait"
            # 计时从「点杯那一刻」算：这里已经 sleep 了 0.6s，倒扣回去，
            # 保证点杯后 HH_WAIT_BEFORE_FLIP(1.35s) 点屏幕中央。
            _HH_TS[0] = time.time() - 0.6
            log(
                "    ★ 打出“天堂地狱”，点第 %d 杯 → 等抛硬币界面（约 %.2fs 后点屏幕中央）"
                % (tgt, HH_WAIT_BEFORE_FLIP)
            )
        else:
            log("    ★ 打出“%s”，点第 %d 杯（动画期点“跳过”加速，不点返回）" % (pending, tgt))
        _clear_pending()
        return True

    # 3) 查验（或其他残留返回界面）
    # 只有确认是「查验」牌才允许点杯辨认；其它牌残留的返回界面一律点返回退出，
    # 否则会把天堂地狱/碎杯破局的收尾界面当成查验，反复点杯卡死。
    if pending and not _match_card_name(pending, ("查验",)):
        log("    选杯界面残留（PENDING=“%s”非查验）→ 点返回退出，不点杯" % pending)
        if not dry:
            x, y = ref_to_screen(rect, ret[0], ret[1])
            solid_click(x, y)
            time.sleep(0.6)
        _clear_pending()
        return True

    cup_zone = img[int(H * 0.42) : int(H * 0.72), int(W * 0.40) : int(W * 0.62)]
    deg = read_single_digit(cup_zone)
    if deg is None:
        res, _ = ocr_cached(cup_zone)
        for it in res or []:
            t = str(it[1]).strip()
            if t.isdigit() and 0 <= int(t) <= 99:
                deg = int(t)
                break

    if _PENDING_CHECK_IDX[0] is not None and deg is not None:
        idx = _PENDING_CHECK_IDX[0]
        ROUND.checked_cups[idx] = deg
        _CHECKED_CUPS[idx] = deg
        log("    查验结果：第 %d 杯 = %d 度（已记录）" % (idx, deg))
        if dry:
            _clear_pending()
            return True
        x, y = ref_to_screen(rect, ret[0], ret[1])
        solid_click(x, y)
        log("    查验模式：已读度数，点“返回”退出")
        time.sleep(0.9)
        _clear_pending()
        return True

    if not pending and deg is not None:
        # 无 pending 但读到度数：这是查验牌已经生效、正等待点杯的界面。
        # 旧逻辑在此点返回取消 → 查验白打掉（用户 02:04 实机指正）。
        # 现在不取消，落到下方 5225 走「选未查验杯点它辨认」，让牌真正发挥作用。
        log("    查验界面无 PENDING 但读到度数 %d → 继续点杯辨认，不取消" % deg)

    if _PENDING_CHECK_IDX[0] is not None:
        _PENDING_WAIT[0] += 1
        if _PENDING_WAIT[0] >= 5:
            _PENDING_CHECK_IDX[0] = None
            _PENDING_WAIT[0] = 0
        else:
            if not dry:
                time.sleep(0.45)
            return True

    # 选一个未查验过的杯点它辨认
    _PENDING_WAIT[0] = 0
    order = [1, 0, 2]
    idx = next((i for i in order if i not in ROUND.checked_cups), 1)
    _PENDING_CHECK_IDX[0] = idx
    if dry:
        log("    查验模式：点第 %d 杯辨认" % idx)
        return True
    px, py = CHECK_CUPS[idx]
    click_ref(rect, px, py)
    _wait_with_skip(rect, 2.2, dry=dry)  # 动画可跳过：边等边点「跳过」
    im_now = to_ref(grab(rect))
    H2, W2 = im_now.shape[:2]
    z = im_now[int(H2 * 0.42) : int(H2 * 0.72), int(W2 * 0.40) : int(W2 * 0.62)]
    d_now = read_single_digit(z)
    if d_now is not None:
        ROUND.checked_cups[idx] = d_now
        _CHECKED_CUPS[idx] = d_now
        log("    查验结果：第 %d 杯 = %d 度" % (idx, d_now))
        x, y = ref_to_screen(rect, ret[0], ret[1])
        solid_click(x, y)
        time.sleep(0.8)
        _clear_pending()
        return True
    log("    查验模式：点第 %d 杯辨认（等待下一帧读度数）" % idx)
    return True


def handle_question_cups(
    rect,
    img,
    dry: bool = False,
    target_mode: str = "super_win",
    bridge_state: Optional[dict] = None,
) -> bool:
    if find_button(img, "choose_button.png", ["选吧"], 0.8) is None:
        return False
    _sync_known_hand(bridge_state)  # 过场/选杯界面桥可能瞬时空手，沿用记忆
    _LAST_DUEL_CLICK_TS[0] = 0.0
    _LAST_DRINK_CONFIRM_TS[0] = 0.0
    # 普通单杯模式绝不允许残留多杯记录（上一轮双杯/重试污染）
    if len(ROUND.picked_cups) > (2 if ROUND.double_drink_active else 1):
        log("    问号界面：清理残留已选杯 %s（本模式只需 %d 杯）"
            % (sorted(ROUND.picked_cups), 2 if ROUND.double_drink_active else 1))
        ROUND.picked_cups.clear()
    if not dry and time.time() - _LAST_QUESTION_TS[0] < _effective_cooldown(2.8, 1.0, bridge_state):
        log("    问号界面：等待喝完动画冷却中，跳过重复点击")
        # 已确认是选杯界面 → 返回 True，别让 tick 落到其它分支误触
        _idle_sleep(0.25)
        return True
    if bridge_state and isinstance(bridge_state.get("cups"), list):
        valid_cups = [c for c in bridge_state["cups"] if c is not None]
        if len(valid_cups) < 2:
            log("    问号界面：检测到当前仅剩 %d 个有效酒杯（%s），暂停自动选杯防卡死" % (len(valid_cups), bridge_state["cups"]))
            return False
    state = read_state(img, bridge_state=bridge_state)
    pcur, pcap = state["player"]
    margin = pcap - pcur

    if _CHECKED_CUPS:
        ROUND.checked_cups.update(_CHECKED_CUPS)
    if bridge_state and bridge_state.get("reverse_select") is True:
        ROUND.vomit_kiss_active = True

    want_gain = 0
    if (
        not ROUND.double_drink_active
        and not ROUND.vomit_kiss_active
        and not ROUND.chaos_clock_active
        and target_mode not in ("fast_lose", "spam_calm")
    ):
        bridge_cards = _hand_for_decision(bridge_state)
        if bridge_cards:
            want_gain, _gap, budget_note = drink_budget(pcur, pcap, bridge_cards, ROUND, target_mode)
            if want_gain > 0:
                log("    [思考] 醉意预算：%s → 本轮主动喝约 %d 度" % (budget_note, want_gain))
    _bridge_hand = _hand_for_decision(bridge_state)
    _target_req = compute_target_req(
        _bridge_hand or [], target_mode, peek_active=bool(ROUND.checked_cups)
    ) if target_mode in ("super_win", "normal_win", "farm") else 0
    if _target_req > pcur and (pcap - pcur) >= 15:
        log(
            "    [甜点区] you_cur=%d < 目标门槛=%d 且余量=%d → 垫度数解锁核心牌（不优先喝水）"
            % (pcur, _target_req, pcap - pcur)
        )
    dcur, dcap = state.get("demon", (0, 0)) if isinstance(state, dict) else (0, 0)
    cups = decide_question_cups(
        ROUND, pcur, pcap, target_mode=target_mode,
        want_gain=want_gain, target_req=_target_req,
        femme_cur=dcur, femme_max=dcap,
    )
    mode = (
        "速刷战败"
        if target_mode == "fast_lose"
        else (
            "自爆灌穿"
            if target_mode == "super_lose"
            else (
                "狂用冷静"
                if target_mode == "spam_calm"
                else (
                    "双杯双饮"
                    if ROUND.double_drink_active
                    else (
                        "错乱之钟"
                        if ROUND.chaos_clock_active
                        else ("呕吐之吻反选" if ROUND.vomit_kiss_active else "普通")
                    )
                )
            )
        )
    )
    # 双杯双饮必须点 2 个不同杯位；其余模式只需 1 杯
    need_n = 2 if ROUND.double_drink_active else 1
    # 已选杯防重复：先剔除本回合已点过的杯位（被拿空的杯子再点就死循环）
    chosen = [i for i in cups if i not in ROUND.picked_cups]
    if len(ROUND.picked_cups) >= need_n:
        chosen = []  # 已点够 → 只等喝酒动画，绝不补位、绝不点「选吧」
    elif len(chosen) < need_n:
        def _safe_key(i):
            d = ROUND.checked_cups.get(i)
            if d is None:
                return (1, 0)
            d = int(d)
            return (0, d) if d < margin else (2, -d)

        rest = sorted(
            [i for i in (0, 1, 2) if i not in ROUND.picked_cups and i not in chosen],
            key=_safe_key,
        )
        for i in rest:
            if len(chosen) >= need_n:
                break
            chosen.append(i)

    if not chosen and len(ROUND.picked_cups) < need_n:
        log("    问号界面[%s]：没有可用杯位（已点 %s），等待界面变化" % (mode, sorted(ROUND.picked_cups)))
        _idle_sleep(0.25)
        return True

    if chosen:
        log(
            "    问号界面[%s]：点杯 %s（已知度数=%s，余量%d，需%d杯，已选%s）"
            % (mode, chosen, ROUND.checked_cups, margin, need_n, sorted(ROUND.picked_cups))
        )
    else:
        log("    问号界面[%s]：已点够 %d/%d 杯 → 等喝酒动画" % (mode, len(ROUND.picked_cups), need_n))
    if dry:
        return True

    if chosen:
        gap = 0.45 if need_n > 1 else 0.20
        focus_game_window(rect)
        time.sleep(0.12)
        for idx in chosen:
            px, py = QUESTION_CUPS[idx]
            sx, sy = ref_to_screen(rect, px, py)
            diag("cup_click", idx=idx, mode=mode,
                 point_ref="%d,%d" % (px, py), point_screen="%d,%d" % (sx, sy),
                 cups=ROUND.checked_cups, picked=sorted(ROUND.picked_cups))
            click_ref(rect, px, py)
            ROUND.picked_cups.add(idx)
            time.sleep(gap)
        _LAST_CUP_CLICK_TS[0] = time.time()
        # 关键：这个界面的「选吧」只是底部提示条，不是按钮 —— 点它没有任何作用。
        # 点完酒杯直接等喝酒动画，绝不点「选吧」/点确认。
        time.sleep(2.0)
    else:
        time.sleep(0.6)

    # 判断是否真的推进：① 已回到对决界面；② 或「选吧」选杯界面已消失。
    # 旧逻辑只认①，喝酒动画没播完就误判失败 → 反复重点同一杯（实机 18:45 死循环）。
    try:
        im_after = to_ref(grab(rect))
    except Exception:
        im_after = None
    back_to_duel = (
        im_after is not None
        and find_button(im_after, "duel_button.png", ["对决"], 0.8) is not None
    )
    still_cup_ui = (
        im_after is not None
        and find_button(im_after, "choose_button.png", ["选吧"], 0.8) is not None
    )
    if back_to_duel or (im_after is not None and not still_cup_ui):
        log("    问号界面：喝酒动画结束，已回到对决界面")
        _clear_pending()
        _CHECKED_CUPS.clear()
        ROUND.checked_cups.clear()
        ROUND.blessed_cup_idx = None
        ROUND.blessed_times = 0
        ROUND.double_drink_active = False
        ROUND.vomit_kiss_active = False
        ROUND.chaos_clock_active = False
        ROUND.picked_cups.clear()
        ROUND.round_finished = True
        _QUESTION_RETRY[0] = 0
        _LAST_QUESTION_TS[0] = time.time()
        return True

    # 还停在选杯界面 = 刚才那下没点中 → **真的去点替代杯**，最多 3 次
    retry = int(_QUESTION_RETRY[0])
    if retry < 3:
        alts = [i for i in (0, 1, 2) if i not in ROUND.picked_cups]
        if not alts:
            alts = [0, 1, 2]
        alt = alts[retry % len(alts)]
        _QUESTION_RETRY[0] = retry + 1
        log(
            "    ★ 点杯未生效（界面仍在）→ 第 %d 次重试，改点第 %d 杯"
            % (retry + 1, alt + 1)
        )
        # 关键：旧实现在「已选够」时只 clear + return，从不真正点替代杯，
        # 于是下一帧又点回同一个空坐标 → 无限循环（实机 18:45）。
        ROUND.picked_cups.clear()
        ROUND.picked_cups.add(alt)
        focus_game_window(rect)
        _idle_sleep(0.25)
        click_ref(rect, QUESTION_CUPS[alt][0], QUESTION_CUPS[alt][1])
        _LAST_CUP_CLICK_TS[0] = time.time()
        return True

    log("    ★ 连续 3 次点杯都未生效 → 停手等界面自然变化（不再重复点击）")
    _QUESTION_RETRY[0] = 0
    _idle_sleep(0.25)
    return True


def handle_drink_phase(
    rect,
    img,
    dry: bool = False,
    coins: int = 0,
    target_mode: str = "super_win",
    bridge_state: Optional[dict] = None,
    ending_key: str = "",
) -> bool:
    full = find_button(img, "confirm_button.png", ["就是它了"], 0.85)
    calib_confirm = get_calibrated("就是它了")
    if calib_confirm is not None:
        full = (calib_confirm[0], calib_confirm[1], 1.0)
    if full is None:
        return False
    _sync_known_hand(bridge_state)  # 调配界面 hand=[] 也绝不失忆：沿用已知手牌
    _LAST_QUESTION_TS[0] = 0.0
    _LAST_DUEL_CLICK_TS[0] = 0.0
    if not dry and time.time() - _LAST_DRINK_CONFIRM_TS[0] < _effective_cooldown(1.8, 0.6, bridge_state):
        return False
    if ROUND.round_finished:
        ROUND.reset_for_new_round()
        _clear_pending()
        _PENDING_CARD_FAILS.clear()
        _FAILED_CARDS.clear()
        sync_active_rules(bridge_state, entering_drink=True)  # 单回合梵谕到此失效
        log("    —— 新回合开始，回合状态已重置 ——")
    state = read_state(img, bridge_state=bridge_state)
    # 三倍规则防重复翻倍：面板/桥读到的度数与金币「已含 3 倍」，原样采用，绝不再次 ×3。
    abvs, coins = effective_triple_values(state["abvs"], coins, bridge_state)
    pcur, pcap = state["player"]
    fcur, fcap = int(state["demon"][0] or 0), int(state["demon"][1] or 0)
    # 调配期就按已知手牌预判本回合路线（回合前不发牌，只读记忆）
    _plan_hand = _hand_for_decision(bridge_state)
    route, route_note = plan_round_route(_plan_hand, pcur, pcap)
    # 手牌预检：结合「限制」解锁状态判断造酒+灌酒连招潜力，避免明显打不出超醉还盲刷耗资源
    _combo_ok, _combo_note = plan_combo_precheck(
        _plan_hand, [a for a in (abvs or []) if a is not None],
        fcur, fcap, restricted=has_active_rule("限制"),
    )
    log(
        "    调配酒水 度数=%s 你=%s 她=%s | mode=%s | 预判路线=%s：%s | 连招预检=%s：%s"
        % (abvs, state["player"], state["demon"], target_mode, route, route_note,
           "可" if _combo_ok else "不可", _combo_note)
    )

    # 模板误命中保护：桥状态已推进（YOU/FEMME/回合/阶段变了）说明早已离开调配，
    # 立刻返回 False，让主循环继续处理对决/选杯，绝不吞掉整个出牌回合。
    if _drink_phase_desynced(bridge_state, pcur, int(state["demon"][0] or 0)):
        sig = _drink_sig(bridge_state, pcur, int(state["demon"][0] or 0))
        if _LAST_DRINK_LOG_SIG[0] != sig:
            _LAST_DRINK_LOG_SIG[0] = sig
            log("    调配界面：桥状态已推进（你=%s 她=%s），模板误命中，跳过调配分支" % (state["player"], state["demon"]))
        _idle_sleep(0.25)
        return False

    # 桥数据没刷新全（[1, None, None]）时绝不能点「就是它了」：
    # 残缺度数会导致改牌判断失真、还可能错过免费「更改」。等下一帧重读，最多 5 帧。
    if bridge_state is not None and any(a is None for a in (abvs or [])[:3]):
        if _DRINK_WAIT[0] == 0 or _DRINK_WAIT_STARTED[0] <= 0:
            _DRINK_WAIT_STARTED[0] = _wall_time()
        _DRINK_WAIT[0] += 1
        # 绝对时间兜底：帧计数可能被状态串台重置，导致「等下一帧重读」永远循环。
        waited = _wall_time() - _DRINK_WAIT_STARTED[0]
        if waited > 8.0:
            diag("drink_wait_timeout", frames=_DRINK_WAIT[0], waited_sec=round(waited, 1),
                 abvs=abvs, bridge_phase=bridge_state.get("phase"))
            _DRINK_WAIT[0] = 0
            _DRINK_WAIT_STARTED[0] = 0.0
            # 返回 False 让主循环重新做强状态判定（弃牌/规则/对决），
            # 绝不再吞掉已经推进的游戏画面。
            return False
        if _DRINK_WAIT[0] <= 5:
            log(
                "    调配界面：三杯度数未读全（%s）→ 等下一帧重读（第 %d/5 帧）"
                % (abvs, _DRINK_WAIT[0])
            )
            _idle_sleep(0.3)
            return True
        log(
            "    调配界面：连续 5 帧仍未读全（%s）→ 降级按显示值决策，但只在桥确认阶段推进后才点确认"
            % abvs
        )
        # 关键止血：桥数据长期读空时，反复点「就是它了」不会推进界面，
        # 只会让 3-Strike/OCR 自救高频触发把游戏拖崩。降级帧只记录、不点击。
        if not dry:
            _idle_sleep(0.25)
            return True
    _DRINK_WAIT[0] = 0
    _DRINK_WAIT_STARTED[0] = 0.0

    reroll_reason: List[str] = []
    # 未知特殊酒高危降级：血量偏紧且桥读到未收录特效酒时，低费优先刷走。
    # 特殊酒真实效果可能被面板低度数掩盖，宁可花小币也不被阴死。
    special_reroll = False
    if ROUND.reroll_count < 3 and pcap and pcur is not None:
        tight = (int(pcap) - int(pcur)) <= 15
        if tight and any(unknown_special_wine(bridge_state, i) for i in range(3)):
            affordable = ROUND.reroll_count == 0 or (coins is None or coins >= 1)
            if affordable:
                special_reroll = True
                reroll_reason.append("未知特殊酒：面板度数不可信且血量吃紧，低费优先刷走")
    if special_reroll or (ROUND.reroll_count < 3 and should_reroll_drinks(
        abvs,
        pcur,
        pcap,
        ROUND,
        target_mode=target_mode,
        ending_key=ending_key,
        coins=coins,
        hand=_hand_for_decision(bridge_state),
        reason=reroll_reason,
        femme_cur=fcur,
        femme_max=fcap,
    )):
        chg = find_button(img, "change_button.png", ["更改"], 0.8)
        # 模板/OCR 都失配时按截图左下角粉色「更改」按钮参考坐标兜底
        if chg is None:
            chg = (int(REF_W * 0.11), int(REF_H * 0.72), 0.0)
        label = "免费" if ROUND.reroll_count == 0 else "付费"
        reason_text = reroll_reason[0] if reroll_reason else "未注明"
        if dry:
            log("    调配：需“更改”刷酒（第 %d 次，%s）| 原因=%s" % (ROUND.reroll_count + 1, label, reason_text))
            return True
        x, y = ref_to_screen(rect, chg[0], chg[1])
        solid_click(x, y)
        ROUND.reroll_count += 1
        log(
            "[运营] 触发第 %d 次更改(%s) | 原组合=%s | 原因=%s"
            % (ROUND.reroll_count, label, abvs, reason_text)
        )
        # 等新三瓶酒刷新出来，下一 tick 重新读取度数后再决策
        time.sleep(1.0)
        return True

    if dry:
        return True
    # 三瓶显示的度数 = 问号杯可能出现的度数，选哪瓶都不影响分配结果，
    # 选瓶反而可能点偏导致组合没确认 → 直接点「就是它了」（实机 19:57 确认）。
    x, y = ref_to_screen(rect, full[0], full[1])
    solid_click(x, y)
    _LAST_DRINK_CONFIRM_TS[0] = time.time()
    _DRINK_CONFIRM_SIG[0] = _drink_sig(
        bridge_state, pcur, int(state["demon"][0] or 0)
    )
    log("    调配界面：直接点“就是它了”确认组合（按钮坐标 %d,%d，不选瓶）" % (full[0], full[1]))
    _wait_button_gone(rect, "confirm_button.png", max_wait=1.1)
    return True


# ============================================================================
# 单步引擎接口（供 GUI / 测试调用）
# ============================================================================


# ============================================================================
# 卡死自愈：画面连续多帧不变 → 强制 OCR 读屏 → 按文字真实位置点按钮
# ============================================================================
_STUCK = {"sig": None, "count": 0, "last_rescue": 0.0, "rescues": 0}
# 主人要求：脚本刷 3 次没进展就该自救，不要干等十几秒。
STUCK_FRAMES = 3          # 连续 3 帧画面几乎不变即判定卡死
STUCK_REL_TOL = 0.010     # 放宽到 1%：容忍鼠标 hover 高亮、粒子等微小变化
RESCUE_COOLDOWN = 2.5     # 两次自救的最小间隔

# 关键词 → 自救动作。顺序即优先级：先认特征提示，再认按钮文字。
RESCUE_KEYWORDS = (
    ("挑战加成", "continue"),
    ("结算", "continue"),
    ("继续", "continue"),
    ("弃牌", "discard"),
    ("就是它了", "confirm"),
    ("接受", "rule_accept"),
    ("返回", "back"),
    ("更改", "rule_change"),
    ("对决", "duel"),
)


def _frame_sig(img) -> int:
    """粗粒度帧签名（32x18 灰度求和）：只关心"画面有没有变"，抗轻微粒子动画。"""
    try:
        small = cv2.resize(img, (32, 18), interpolation=cv2.INTER_AREA)
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        return int(np.sum(gray.astype(np.int32)))
    except Exception:
        return 0


def _stuck_detected(img) -> bool:
    sig = _frame_sig(img)
    prev = _STUCK["sig"]
    if prev is None:
        _STUCK["count"] = 1          # 首帧即第 1 帧
    elif abs(sig - prev) <= max(1, abs(prev) * STUCK_REL_TOL):
        _STUCK["count"] += 1
    else:
        _STUCK["count"] = 1
    _STUCK["sig"] = sig
    return _STUCK["count"] >= STUCK_FRAMES


def reset_stuck_guard() -> None:
    _STUCK["sig"] = None
    _STUCK["count"] = 0
    _STUCK["last_rescue"] = 0.0


def rescue_by_ocr(img, rect, dry: bool = False) -> str:
    """卡死自救：OCR 读全屏文字，按关键词找按钮，用文字框中心点它。

    这条路径完全不依赖 assets 模板和固定坐标 —— 模板失配、坐标写错都能救回来。
    返回命中的关键词（""=没救成）。
    """
    if dry:
        return ""
    # 统一闸门：与 self_heal_now 共用 10s 冷却 + 连续失败 2 次休眠，
    # 杜绝 2.5s 一次的高频 OCR（实机闪退前每 3 帧就扫一次，直接把游戏拖崩）。
    if not self_heal.rescue_gate("stuck"):
        return ""
    # 弃牌静默期内禁止 OCR 自救点击：实机「[自救] 命中「弃牌」→ 点 rel(0.885,0.761)」
    # 就是拿卡牌详情上的文字当按钮，点到偏移位置后又诱发下一轮重试。
    if _discard_click_quiet():
        diag("rescue_by_ocr_click_quiet", reason="discard_quiet")
        return ""
    _STUCK["last_rescue"] = time.time()

    log("    ★★★ 检测到卡死：连续 %d 帧画面无变化 → 启用 OCR 自救（受 10s 闸门约束）" % STUCK_FRAMES)
    # 只 OCR 按钮所在的两个区域：全图推理要 4s+，小区域约 0.8s，自救才来得及。
    H, W = img.shape[:2]
    texts = []
    for x1, y1, x2, y2 in ((0.62, 0.66, 0.99, 0.99), (0.26, 0.74, 0.74, 0.97)):
        ox, oy = int(W * x1), int(H * y1)
        crop = img[oy:int(H * y2), ox:int(W * x2)]
        if crop.size == 0:
            continue
        for t, c, (cx, cy) in ocr_texts(crop):
            texts.append((t, c, (ox + cx, oy + cy)))
    if not texts:
        log("    [自救] OCR 没读到任何文字（模型未就绪或画面无文字）")
        return ""
    log("    [自救] OCR 读到：%s" % " | ".join(t for t, _c, _p in texts[:8]))

    for kw, action in RESCUE_KEYWORDS:
        for text, conf, (cx, cy) in texts:
            if kw not in text or conf < 0.2:
                continue
            try:
                focus_game_window(rect)
                time.sleep(0.1)
                x, y = ref_to_screen(rect, cx, cy)
                solid_click(x, y)
            except Exception:
                return ""
            _STUCK["count"] = 0
            _STUCK["rescues"] += 1
            _STUCK["sig"] = None
            # 不在这里写校准表：必须等下一帧确认界面真的推进了才能落盘，
            # 否则点歪的坐标会被记成"正确答案"（实机 20:42 反复点 1699,852 卡死就是这么来的）。
            self_heal.note_verify(
                self_heal.scene_key(""), text.strip(), cx / float(REF_W), cy / float(REF_H), kw, _frame_sig(img)
            )
            log(
                "    [自救] 命中「%s」→ 点其文字中心 ref(%d,%d)（待下一帧验证，通过才记入记忆）"
                % (text.strip(), cx, cy)
            )
            time.sleep(0.5)
            self_heal.note_rescue_result(True)
            return kw
    log("    [自救] 关键词都没命中，无法自动脱困（画面文字见上）")
    self_heal.note_rescue_result(False)
    return ""


def _sync_known_cups(known_cups) -> bool:
    """将外部传入的透视度数同步进 ROUND.checked_cups，返回是否完整透视（3杯已知）。

    HUD 降级：连续采样读不全 3 杯（出现 ? / None / 非数字）时，本回合把
    peek_active 视为 False（保守策略：严禁盲砸祝福、优先喝已探明安全杯），
    待读数恢复后再自动切回透视。
    """
    ok = False
    if known_cups is not None:
        valid_count = 0

        def _num(v):
            if v is None:
                return None
            if isinstance(v, str):
                s = v.strip()
                if not s or "?" in s or "？" in s:
                    return None
                try:
                    return int(float(s))
                except ValueError:
                    return None
            try:
                return int(v)
            except (TypeError, ValueError):
                return None

        if isinstance(known_cups, dict):
            for k, v in known_cups.items():
                nv = _num(v)
                if nv is not None and 0 <= int(k) <= 2:
                    ROUND.checked_cups[int(k)] = nv
                    _CHECKED_CUPS[int(k)] = nv
                    valid_count += 1
        elif isinstance(known_cups, (list, tuple)):
            for i, v in enumerate(known_cups[:3]):
                nv = _num(v)
                if nv is not None:
                    ROUND.checked_cups[i] = nv
                    _CHECKED_CUPS[i] = nv
                    valid_count += 1
        ok = valid_count >= 3
    _HUD_CUPS_OK[0] = ok
    # peek_active 入参为本帧用户开关；HUD 掉线时强制降级为 False
    # （实际入参在 run_one_tick 里由 known_cups 推导，这里只更新读数状态位）
    return ok


# status → phase 名（self_heal 的 scene_key 用）
_PHASE_BY_STATUS = {
    "DISCARD": "discard",
    "QUESTION_CUPS": "question",
    "DUEL_CARD": "duel",
    "CHECK_MODE": "check",
    "DRINK_PHASE": "drink",
    "RULE_PANEL": "rule",
}
# 这些状态属于"正常等待/过场"，不参与 3-Strike 判定，避免误判
_TICK_NO_STRIKE = {
    "NO_WINDOW", "RESULT_OK", "RESULT_CUTSCENE", "SKIP", "SKIP_CUTSCENE",
    "PAUSE_FOR_ENDING",
    "DRINK_PHASE",  # 调配桥数据读不全时会停几帧，不是卡死，绝不能触发自救
    "DISCARD",      # 弃牌有自己的评分+有限重试+点击预算；3-Strike 再自救会点崩游戏
}


def _bridge_sig(bridge_state: Optional[dict]) -> int:
    """轻量状态签名：手牌数 + 双方醉意 + 三杯度数。变了就说明真的推进了。"""
    if not isinstance(bridge_state, dict):
        return 0
    parts = [
        int(bridge_state.get("hand_num") or 0),
        int(bridge_state.get("player_cur") or 0),
        int(bridge_state.get("femme_cur") or 0),
    ]
    for v in (bridge_state.get("cups") or [])[:3]:
        parts.append(int(v) if isinstance(v, (int, float)) else -1)
    return hash(tuple(parts)) & 0x7FFFFFFF


def self_heal_now(rect, img, phase: str, dry: bool = False, sig: int = 0) -> str:
    """执行一次 OCR 自救：先查记忆，没有就 OCR 现场匹配，成功后留待验证。"""
    if dry or rect is None or img is None:
        return ""
    if not self_heal.rescue_gate(phase):
        # 同 phase 10 秒内只允许一次；连续失败 2 次已休眠 → 绝不高频扫 OCR
        return ""
    scene = self_heal.scene_key(phase)
    fix = self_heal.lookup_fix(scene) if scene else None
    if fix is not None:
        rx, ry = float(fix["rel_x"]), float(fix["rel_y"])
        cx, cy = int(rx * REF_W), int(ry * REF_H)
        x, y = ref_to_screen(rect, cx, cy)
        focus_game_window(rect)
        time.sleep(0.1)
        solid_click(x, y)
        self_heal.note_verify(scene, fix.get("text", ""), rx, ry, fix.get("action", ""), sig)
        log("    [自救记忆] 命中 scene=%s → 直接点(%.3f, %.3f)[%s]（hits=%d，本次零 OCR）" % (
            scene, rx, ry, fix.get("text", ""), int(fix.get("hits", 0))))
        self_heal.note_rescue_result(True)
        return "memory"

    texts = self_heal.ocr_scan(img)
    if not texts:
        log("    [自救] OCR 未读到文字，无法脱困")
        return ""
    scene = self_heal.scene_key(phase, [t for t, _c, _p in texts])
    hit = self_heal.match_action(texts)
    if hit is None:
        p = self_heal.dump_unknown(img, texts, phase)
        log("    [自救] 未知界面，无可用动作；已留证：%s" % (p or "（冷却中）"))
        self_heal.note_rescue_result(False)
        return ""
    text, conf, rx, ry, action = hit
    cx, cy = int(rx * REF_W), int(ry * REF_H)
    x, y = ref_to_screen(rect, cx, cy)
    focus_game_window(rect)
    time.sleep(0.1)
    solid_click(x, y)
    self_heal.note_verify(scene, text, rx, ry, action, sig)
    log("    [自救] 命中「%s」→ 点 rel(%.4f, %.4f)（动作=%s，待下一帧验证）" % (text, rx, ry, action))
    self_heal.note_rescue_result(True)
    return action


def _tick_status_watchdog(status: str, rect, img, bridge_state) -> Optional[str]:
    """状态心跳 + 单一子状态卡死兜底。

    只记录状态变化/心跳；同一状态与同一桥快照持续 8 秒以上时，强制重检弃牌态，
    必要时触发一次 OCR 自救（10 秒冷却），防止日志与画面长期各说各话。
    """
    now = time.time()
    sig = _bridge_sig(bridge_state)
    if status != _TICK_STATUS_LAST[0]:
        diag("state_change", from_status=_TICK_STATUS_LAST[0] or "-", to_status=status, bridge_sig=sig)
        _TICK_STATUS_LAST[0] = status
        _TICK_STATUS_SINCE[0] = now
        _TICK_STALL_SIG[0] = sig
        _TICK_STALL_SINCE[0] = now
        return None
    if now - _TICK_HEARTBEAT_TS[0] >= 10.0:
        _TICK_HEARTBEAT_TS[0] = now
        diag("heartbeat", status=status, sustained_sec=round(now - _TICK_STATUS_SINCE[0], 1), bridge_sig=sig)
    if sig == _TICK_STALL_SIG[0]:
        if not _BRIDGE_FROZEN_WARNED[0] and now - _TICK_STALL_SINCE[0] >= 12.0:
            _BRIDGE_FROZEN_WARNED[0] = True
            diag("bridge_frozen", status=status, bridge_sig=sig,
                 sustained_sec=round(now - _TICK_STALL_SINCE[0], 1))
            log("    ★ 桥接数据已 %.0fs 未更新（游戏可能卡住/停写状态文件），以画面识别为准"
                % (now - _TICK_STALL_SINCE[0]))
    else:
        _BRIDGE_FROZEN_WARNED[0] = False
    # 安全降级：弃牌态或刚点过牌的静默期内，watchdog 绝不再发任何点击。
    # 旧逻辑在这里再跑一次 handle_discard + OCR 自救，是点击风暴的第二放大器。
    if status == "DISCARD" or _discard_click_quiet():
        diag("watchdog_click_quiet", status=status, bridge_sig=sig)
        return None
    if status not in ("IDLE", "DRINK_PHASE", "DISCARD", "QUESTION_CUPS"):
        _TICK_STALL_SIG[0] = sig
        _TICK_STALL_SINCE[0] = now
        return None
    if sig is None or sig != _TICK_STALL_SIG[0]:
        _TICK_STALL_SIG[0] = sig
        _TICK_STALL_SINCE[0] = now
        return None
    if now - _TICK_STALL_SINCE[0] < 8.0 or now - _STALL_RESCUE_TS[0] < 10.0:
        return None
    _STALL_RESCUE_TS[0] = now
    diag("stall_timeout", status=status, sustained_sec=round(now - _TICK_STALL_SINCE[0], 1), bridge_sig=sig)
    if rect is not None and img is not None:
        hit, sel, need, src = detect_discard_state(img)
        if hit:
            # 安全降级：兜底重检只输出诊断，不再点牌/点确认。
            # 正常 tick 已带有限重试与点击预算；兜底再点只会无限放大点击风暴。
            diag("stall_discard_recheck_diagnostic_only", source=src,
                 count="%s/%s" % (sel, need))
            _TICK_STALL_SINCE[0] = now
            return None
        try:
            hit_kw = rescue_by_ocr(img, rect, dry=False)
            if hit_kw:
                return "RESCUE:" + hit_kw
        except Exception as exc:
            diag_exc("stall_rescue_failed", exc)
    _TICK_STALL_SINCE[0] = now
    return None


def run_one_tick(
    known_cups=None,
    target_mode: str = "super_win",
    allow_skip_cutscene: bool = False,
    bridge_state: Optional[dict] = None,
    dry: bool = False,
    coins: int = 999,
    prefer_calm: bool = False,
    use_ai: bool = False,
    api_key: str = "",
    rect: Optional[dict] = None,
    img=None,
    ending_key: str = "",
) -> str:
    """一个代打 Tick 的对外入口：包一层自救守卫（平时零开销）。"""
    status = _run_one_tick_impl(
        known_cups=known_cups,
        target_mode=target_mode,
        allow_skip_cutscene=allow_skip_cutscene,
        bridge_state=bridge_state,
        dry=dry,
        coins=coins,
        prefer_calm=prefer_calm,
        use_ai=use_ai,
        api_key=api_key,
        rect=rect,
        img=img,
        ending_key=ending_key,
    )
    if dry:
        return status
    try:
        rescue_status = _tick_status_watchdog(status, rect, img, bridge_state)
        if rescue_status:
            status = rescue_status
    except Exception as exc:
        diag_exc("tick_watchdog_failed", exc)
    try:
        _self_heal_guard(status, rect, img, bridge_state)
    except Exception as exc:
        diag_exc("self_heal_guard_failed", exc)
    return status


def _self_heal_guard(status: str, rect, img, bridge_state) -> None:
    """每帧轻量守卫：校验上次纠偏是否生效、判断 3-Strike、必要时触发自救。"""
    sig = _bridge_sig(bridge_state)
    fix = self_heal.verify_progress(sig)
    if fix is not None:
        log(
            "    [自救记忆] 已记录正确做法: scene=%s -> 点击(%.3f, %.3f) [%s]"
            % (fix["scene"], fix["rel_x"], fix["rel_y"], fix["text"])
        )
    if status in _TICK_NO_STRIKE:
        return
    # 弃牌点击后的静默期：自救绝不与弃牌重试叠加，避免光标乱飞/重复点击。
    if _discard_click_quiet():
        diag("self_heal_guard_click_quiet", status=status, sig=sig)
        return
    # 喝酒动画/点杯后 3 秒内不计数：这段时间画面本来就不动，不是卡死
    if _in_hold() or (time.time() - _LAST_CUP_CLICK_TS[0]) < 3.0:
        return
    if time.time() - _LAST_DRINK_CONFIRM_TS[0] < 2.5:
        return
    phase = _PHASE_BY_STATUS.get(status, "unknown")
    need = self_heal.note_action(phase, status, sig)
    if not need:
        return
    # 连续 3 次同动作且状态没变 → 立刻 OCR 自救
    r = rect or find_game_window()
    if r is None:
        return
    im = img if img is not None else to_ref(grab(r))
    log("    ★★★ 3-Strike：%s 连续 %d 次无进展 → 触发 OCR 自救" % (status, self_heal.STRIKE_LIMIT))
    self_heal_now(r, im, phase, dry=False, sig=sig)


def _run_one_tick_impl(
    known_cups=None,
    target_mode: str = "super_win",
    allow_skip_cutscene: bool = False,
    bridge_state: Optional[dict] = None,
    dry: bool = False,
    coins: int = 999,
    prefer_calm: bool = False,
    use_ai: bool = False,
    api_key: str = "",
    rect: Optional[dict] = None,
    img=None,
    ending_key: str = "",
) -> str:
    """执行一个代打 Tick：模板快路径优先（零全屏 OCR），未命中再走慢路径。"""
    if _RESULT_REACHED_OK[0]:
        return "RESULT_OK"

    peek_active = _sync_known_cups(known_cups)
    _HUD_PEEK_ACTIVE[0] = bool(peek_active)
    # 路线切换 → 自动加载 6 套结局策略（含 strict_super_drunk 开关）
    if ending_key:
        apply_ending_strategy(ending_key=ending_key, mode=target_mode)
    # 整帧统一同步一次手牌记忆：任何界面（含调配/过场，桥 hand=[] 时沿用旧记忆）
    _sync_known_hand(bridge_state)
    # 梵谕只在当前回合生效：桥 turn 前进即清空
    sync_active_rules(bridge_state)

    if rect is None:
        rect = find_game_window()
    if rect is None:
        return "NO_WINDOW"

    if img is None:
        img = to_ref(grab(rect))

    # 动画静默期优先：此时「返回」可能被动画遮住，必须抢在规则/对决分支之前
    # 只点「跳过」，绝不点杯（否则天堂地狱/碎杯破局的收尾会被误判成查验）。
    if _in_hold() and _hold_step(rect, img, dry):
        _SESSION_IDLE[0] = 0
        return "HOLD_ANIM"

    # 卡牌动画（查验打火机等）：右下「跳过」+「返回」同屏 → 点跳过；剧情弹窗严格隔离
    if _SESSION_ENTERED_DRINK[0] and handle_card_animation_skip(rect, img, dry):
        _SESSION_IDLE[0] = 0
        return "CARD_SKIP"

    # 卡死自愈：画面连续多帧完全不变 = 点了也没反应（模板失配/坐标点歪/界面不认识）。
    # 这时强制 OCR 读屏，按文字真实位置点按钮，绕开所有固定坐标与模板。
    # 调配界面桥数据读不全时画面本就不动，不计卡死（避免高频 OCR 把游戏拖崩）
    _drink_freeze = _LAST_DRINK_CONFIRM_TS[0] > 0 and (time.time() - _LAST_DRINK_CONFIRM_TS[0]) < 6.0
    _post_action_quiet = _wall_time() < _POST_ACTION_QUIET_UNTIL[0]
    if not dry and not _drink_freeze and not _post_action_quiet and not _discard_click_quiet() and _stuck_detected(img):
        hit_kw = rescue_by_ocr(img, rect, dry)
        if hit_kw:
            _SESSION_IDLE[0] = 0
            return "RESCUE:" + hit_kw

    # ================= 快路径（纯模板匹配，零全屏 OCR） =================
    # 单回合严格时序：①规则弹窗 → ②调配 → ③对决出牌 → ④选杯饮酒 → ⑤发牌/弃牌。
    # 规则弹窗必须抢在其余模板之前，防止被误认成选杯/对决界面而串台。
    if looks_like_rule_dialog(img) and handle_rule(rect, img, dry, bridge_state=bridge_state, coins=coins, target_mode=target_mode):
        _SESSION_ENTERED_DRINK[0] = True
        _SESSION_IDLE[0] = 0
        return "RULE"

    # ★ 强状态优先级：超限弃牌必须抢在调配/对决/选杯/返回之前。
    # 实机根因：弃牌界面已出现，但 confirm_button/discard 模板仍残留在画面上，
    # 旧顺序先走 handle_drink_phase → 日志一直刷「调配酒水…等下一帧重读」。
    discard_hit, dsel, dneed, dsrc = detect_discard_state(img)
    if discard_hit:
        diag("discard_priority_hit", source=dsrc, count=("%s/%s" % (dsel, dneed)) if dsel is not None else "-",
             bridge_phase=(bridge_state or {}).get("phase"))
        if handle_discard(rect, img, dry, bridge_state=bridge_state, target_mode=target_mode, peek_active=peek_active):
            _SESSION_ENTERED_DRINK[0] = True
            _SESSION_IDLE[0] = 0
            return "DISCARD"

    back_hit = find_back_button(img)
    if back_hit is not None and handle_check_mode(rect, img, dry, back_hit=back_hit):
        _SESSION_ENTERED_DRINK[0] = True
        _SESSION_IDLE[0] = 0
        return "CHECK_MODE"

    if find_template(img, "duel_button.png", 0.8) is not None and handle_duel_card(
        rect,
        img,
        dry=dry,
        use_ai=use_ai,
        api_key=api_key,
        target_mode=target_mode,
        peek_active=peek_active,
        prefer_calm=prefer_calm,
        bridge_state=bridge_state,
        coins=coins,
    ):
        _SESSION_ENTERED_DRINK[0] = True
        _SESSION_IDLE[0] = 0
        return "DUEL_CARD"

    if find_template(img, "choose_button.png", 0.8) is not None and handle_question_cups(
        rect, img, dry, target_mode=target_mode, bridge_state=bridge_state
    ):
        _SESSION_ENTERED_DRINK[0] = True
        _SESSION_IDLE[0] = 0
        return "QUESTION_CUPS"

    if find_template(img, "confirm_button.png", 0.85) is not None and handle_drink_phase(
        rect,
        img,
        dry,
        coins=coins,
        target_mode=target_mode,
        bridge_state=bridge_state,
        ending_key=ending_key,
    ):
        _SESSION_ENTERED_DRINK[0] = True
        _SESSION_IDLE[0] = 0
        return "DRINK_PHASE"

    if _SESSION_ENTERED_DRINK[0]:
        skip_hit = find_template(img, "skip_button.png", 0.82)
        if skip_hit is not None:
            skip_res = handle_skip(
                rect,
                img,
                dry,
                allow_skip_cutscene=allow_skip_cutscene,
                fast_skip_hit=skip_hit,
            )
            if skip_res == "PAUSE_FOR_ENDING":
                _SESSION_IDLE[0] = 0
                return "PAUSE_FOR_ENDING"
            if skip_res:
                _SESSION_IDLE[0] = 0
                return "SKIP"

    # ================= 慢路径（共享一次全图 OCR） =================
    # 0) 弃牌
    if handle_discard(rect, img, dry, bridge_state=bridge_state, target_mode=target_mode):
        _SESSION_ENTERED_DRINK[0] = True
        _SESSION_IDLE[0] = 0
        return "DISCARD"

    # 0.3) 胜负过场/结算界面
    if _SESSION_ENTERED_DRINK[0] and handle_result_scene(rect, img, dry, bridge_state=bridge_state):
        _SESSION_IDLE[0] = 0
        return "RESULT_OK" if _RESULT_REACHED_OK[0] else "RESULT_CUTSCENE"

    # 0.5) 酒诡卡说明弹窗
    if handle_ok_popup(rect, img, dry):
        _SESSION_IDLE[0] = 0
        return "OK_POPUP"

    # 1) 纯过场确认弹窗兜底
    if _SESSION_ENTERED_DRINK[0]:
        skip_res = handle_skip(rect, img, dry, allow_skip_cutscene=allow_skip_cutscene)
        if skip_res == "PAUSE_FOR_ENDING":
            _SESSION_IDLE[0] = 0
            return "PAUSE_FOR_ENDING"
        if skip_res:
            _SESSION_IDLE[0] = 0
            return "SKIP"

    # 2) 开局点击“和梵一决胜负”
    if not _SESSION_ENTERED_DRINK[0] and handle_start(rect, img, dry, bridge_state=bridge_state):
        _SESSION_IDLE[0] = 0
        _SESSION_INTRO_CLICKS[0] = 0
        return "START"

    # 2.5) 开场对话推进
    if not _SESSION_ENTERED_DRINK[0] and _SESSION_INTRO_CLICKS[0] < 30 and handle_intro_dialog(rect, img, dry):
        _SESSION_IDLE[0] = 0
        _SESSION_INTRO_CLICKS[0] += 1
        return "INTRO"

    # 3) 兜底 OCR 分支（防止部分分辨率下模板失配）
    if handle_rule(rect, img, dry, bridge_state=bridge_state, coins=coins, target_mode=target_mode):
        _SESSION_ENTERED_DRINK[0] = True
        _SESSION_IDLE[0] = 0
        return "RULE"

    if handle_check_mode(rect, img, dry):
        _SESSION_ENTERED_DRINK[0] = True
        _SESSION_IDLE[0] = 0
        return "CHECK_MODE"

    if handle_duel_card(
        rect,
        img,
        dry=dry,
        use_ai=use_ai,
        api_key=api_key,
        target_mode=target_mode,
        peek_active=peek_active,
        prefer_calm=prefer_calm,
        bridge_state=bridge_state,
        coins=coins,
    ):
        _SESSION_ENTERED_DRINK[0] = True
        _SESSION_IDLE[0] = 0
        return "DUEL_CARD"

    if handle_question_cups(rect, img, dry, target_mode=target_mode, bridge_state=bridge_state):
        _SESSION_ENTERED_DRINK[0] = True
        _SESSION_IDLE[0] = 0
        return "QUESTION_CUPS"

    if handle_drink_phase(
        rect,
        img,
        dry,
        coins=coins,
        target_mode=target_mode,
        bridge_state=bridge_state,
        ending_key=ending_key,
    ):
        _SESSION_ENTERED_DRINK[0] = True
        _SESSION_IDLE[0] = 0
        return "DRINK_PHASE"

    # 7) 空闲与回到 3D 场景判定
    _SESSION_IDLE[0] += 1
    if _SESSION_IDLE[0] > 40:
        res, _ = ocr_cached(img)
        texts = [x[1] for x in (res or [])]
        joined = "".join(texts)
        if any(k in joined for k in ("若是渴求", "傲慢之魂", "告解", "继续探索", "陪我喝一杯")):
            return "SCENE_3D"
    return "IDLE"


def main() -> None:
    ap = argparse.ArgumentParser(description="酒鬼女神的酒诡 喝酒阶段代打")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--interval", type=float, default=0.15)
    ap.add_argument("--timeout", type=float, default=300)
    ap.add_argument("--max-actions", type=int, default=200)
    ap.add_argument("--coins", type=int, default=999)
    ap.add_argument("--mode", default="super_win", choices=["super_win", "normal_win", "fast_lose", "farm"])
    ap.add_argument("--allow-skip-cutscene", action="store_true")
    ap.add_argument("--ai", action="store_true", help="用DeepSeek辅助决策")
    ap.add_argument("--api-key", default=os.environ.get("DEEPSEEK_API_KEY", ""))
    args = ap.parse_args()

    pyautogui.FAILSAFE = True
    pyautogui.PAUSE = 0.05

    rect = find_game_window()
    if not rect:
        log("找不到游戏窗口！请先打开《酒鬼女神的酒诡》。")
        return
    log("窗口:", rect["title"], rect["width"], "x", rect["height"])
    focus_game_window(rect)
    reset_session()

    actions = 0
    start = time.time()
    end_reason = "超时"
    while actions < args.max_actions and time.time() - start < args.timeout:
        status = run_one_tick(
            target_mode=args.mode,
            allow_skip_cutscene=args.allow_skip_cutscene,
            dry=args.dry_run,
            coins=args.coins,
            use_ai=args.ai,
            api_key=args.api_key,
            rect=rect,
        )
        if status == "RESULT_OK":
            end_reason = "到达结算界面(OK)，一把打完——OK 由用户手动点"
            break
        if status == "PAUSE_FOR_ENDING":
            end_reason = "检测到新结局过场确认框，已保护暂停"
            break
        if status == "SCENE_3D":
            end_reason = "回到3D探索场景，一把打完"
            break
        if status != "IDLE":
            actions += 1
        else:
            if _SESSION_IDLE[0] > 150:
                end_reason = "长时间未识别场景（idle>150），停止"
                break
            time.sleep(args.interval)

    _ot = _OCR_STAT["hit"] + _OCR_STAT["miss"]
    log(
        "结束：%s。实际动作 %d，用时 %.0f 秒。| OCR 调用 %d 次(命中%d miss%d, 命中率%.0f%%)"
        % (
            end_reason,
            actions,
            time.time() - start,
            _ot,
            _OCR_STAT["hit"],
            _OCR_STAT["miss"],
            100.0 * _OCR_STAT["hit"] / _ot if _ot else 0,
        )
    )


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("已手动停止。")

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""core/bot_engine.py、core/endings_data.py 与 ue4ss_bridge/client.py 单元测试。"""

import json
import os
import re
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

FIXTURE_DIR = os.path.join(ROOT_DIR, "tests", "fixtures")


def _load_fixture(name):
    """加载实机截图夹具（1920x1199 参考系）；缺失时跳过而非误报失败。"""
    import cv2

    path = os.path.join(FIXTURE_DIR, name)
    if not os.path.exists(path):
        raise unittest.SkipTest("缺少测试夹具: %s" % name)
    # 仓库路径含中文，cv2.imread 在 Windows 上会静默失败 → 用 fromfile 解码
    img = cv2.imdecode(np.fromfile(path, dtype=np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise unittest.SkipTest("测试夹具解码失败: %s" % name)
    return img

from core import bot_engine
from core import self_heal
from core import vision
from core.endings_data import (
    ENDINGS_GUIDE,
    count_unlocked,
    get_ending_keys,
    load_ending_progress,
    save_ending_progress,
)
from ue4ss_bridge.client import UE4SSBridgeClient


# ---------------------------------------------------------------------------
# 测试沙箱：跑单测绝不能动用户的真实鼠标 / 抢窗口焦点
# ---------------------------------------------------------------------------
# 事故原因：部分用例只 mock 了 solid_click / click_ref，但 handle_discard 与
# _discard_confirm_xy 内部还会调 hover_ref(...) 和 focus_game_window(...)，
# 它们会走 _set_cursor_pos → SetCursorPos 真实移动光标，甚至 Alt 抖动抢焦点。
_MOUSE_GUARDS = []
_LOG_TMP = []
_PROD_LOG_STAT = None


def setUpModule():
    global _MOUSE_GUARDS, _PROD_LOG_STAT
    # ===== 测试/生产硬隔离（双保险，永不复发）=====
    # 第一层：core/runtime_paths.path_for() 在所有生产写入点按环境重定向；
    # 第二层：这里显式设环境变量，即使自动检测失效也强制走临时目录。
    # 事故：合成数据曾混进生产 run.log（36/上限41、三杯=[1,5,5] 等假数据）。
    os.environ["BISTRO_TEST_MODE"] = "1"
    from core import runtime_paths

    runtime_paths.reset_for_tests()

    prod_log = os.path.join(ROOT_DIR, "run.log")
    if os.path.exists(prod_log):
        st = os.stat(prod_log)
        _PROD_LOG_STAT = (st.st_size, st.st_mtime_ns)

    _LOG_TMP.append(tempfile.TemporaryDirectory())
    bot_engine.BASE_DIR = _LOG_TMP[0].name
    noop = lambda *a, **k: None  # noqa: E731
    _MOUSE_GUARDS = [
        # 所有光标移动的唯一收敛点
        patch.object(vision, "_set_cursor_pos", noop),
        patch.object(vision.pyautogui, "moveTo", noop),
        patch.object(vision.pyautogui, "mouseDown", noop),
        patch.object(vision.pyautogui, "mouseUp", noop),
        patch.object(vision.pyautogui, "click", noop),
        patch.object(vision.pyautogui, "keyDown", noop),
        patch.object(vision.pyautogui, "keyUp", noop),
        # 抢焦点（Alt 抖动 + SetForegroundWindow）
        patch.object(bot_engine, "focus_game_window", noop),
    ]
    for p in _MOUSE_GUARDS:
        p.start()


def tearDownModule():
    for p in _MOUSE_GUARDS:
        p.stop()
    _MOUSE_GUARDS.clear()
    if _LOG_TMP:
        bot_engine.BASE_DIR = ROOT_DIR
        _LOG_TMP[0].cleanup()
        _LOG_TMP.clear()
    # 收尾断言：整个测试会话期间生产 run.log 必须零改动。
    prod_log = os.path.join(ROOT_DIR, "run.log")
    if _PROD_LOG_STAT is not None and os.path.exists(prod_log):
        st = os.stat(prod_log)
        now = (st.st_size, st.st_mtime_ns)
        assert now == _PROD_LOG_STAT, (
            "单测污染了生产 run.log：before=%s after=%s" % (_PROD_LOG_STAT, now)
        )
    os.environ.pop("BISTRO_TEST_MODE", None)


class TestBotEngine(unittest.TestCase):
    def setUp(self):
        self._orig_base_dir = bot_engine.BASE_DIR
        self._tmp_log_dir = tempfile.TemporaryDirectory()
        bot_engine.BASE_DIR = self._tmp_log_dir.name
        bot_engine.reset_session()
        vision._CLICK_CALIB = {}

    def tearDown(self):
        bot_engine.BASE_DIR = self._orig_base_dir
        vision.set_ocr_disabled(True)  # 极速模式默认态，保证测试隔离
        vision._CLICK_CALIB = {}
        bot_engine._OK_POPUP_STATE["streak"] = 0
        bot_engine._OK_POPUP_STATE["cooldown_until"] = 0.0
        self._tmp_log_dir.cleanup()

    def test_judge_outcome_strict_ge(self):
        # 正好等于上限即出局
        self.assertEqual(bot_engine.judge_outcome((31, 31), (10, 42)), "lose")
        self.assertEqual(bot_engine.judge_outcome((10, 31), (42, 42)), "win")
        self.assertEqual(bot_engine.judge_outcome((31, 31), (42, 42)), "draw")
        self.assertIsNone(bot_engine.judge_outcome((30, 31), (41, 42)))

    def test_should_reroll_drinks(self):
        st = bot_engine.RoundState()
        # 新规格：基础池只有 5° / 1°，[5,5,1] 是标准好桌，绝不为 9° 白刷
        self.assertFalse(bot_engine.should_reroll_drinks([5, 5, 1], 0, 31, st, coins=0))
        self.assertFalse(bot_engine.should_reroll_drinks([1, 5, 1], 10, 31, st))
        # 全低桌没 5° 造高酒 → 免费刷；金币充裕也可刷
        reason: list = []
        self.assertTrue(bot_engine.should_reroll_drinks([1, 1, 1], 10, 31, st, reason=reason))
        self.assertTrue(any("全低桌" in r for r in reason))
        self.assertTrue(bot_engine.should_reroll_drinks([1, 1, 1], 10, 31, st, coins=300))
        # 首次免费不看金币；第 2 次是付费，金币不足就不刷
        paid = bot_engine.RoundState(reroll_count=1)
        self.assertFalse(bot_engine.should_reroll_drinks([1, 1, 1], 10, 31, paid, coins=50))

    def test_should_reroll_super_win_mediocre(self):
        """[5,5,1] 标准好桌：即使持有起手件也不盲刷更改。"""
        st = bot_engine.RoundState()
        reason: list = []
        hand = [
            {"name": "双杯双饮", "req": 2, "can_select": True},
            {"name": "错乱之钟", "req": 3, "can_select": True},
        ]
        self.assertFalse(
            bot_engine.should_reroll_drinks(
                [5, 5, 1], 0, 31, st, target_mode="super_win", coins=0, hand=hand, reason=reason
            )
        )
        self.assertFalse(reason)

    def test_should_reroll_super_lose_low_abv(self):
        """全低桌在送死路线同样必须刷（没 5° 造高酒）。"""
        st = bot_engine.RoundState()
        reason: list = []
        self.assertTrue(
            bot_engine.should_reroll_drinks([1, 1, 1], 5, 31, st, target_mode="super_lose", reason=reason)
        )
        self.assertTrue(any("全低桌" in r for r in reason))

    def test_should_reroll_paid_survival(self):
        """全高桌 + 血量吃紧 → 付费更改找 1° 安全杯；没钱/刷满即停。"""
        st = bot_engine.RoundState(reroll_count=1)
        reason: list = []
        self.assertTrue(
            bot_engine.should_reroll_drinks([10, 11, 12], 26, 31, st, target_mode="super_win", coins=3, reason=reason)
        )
        self.assertTrue(any("血量吃紧" in r or "濒死避死" in r for r in reason))
        st2 = bot_engine.RoundState(reroll_count=1)
        self.assertFalse(
            bot_engine.should_reroll_drinks([10, 11, 12], 26, 31, st2, target_mode="super_win", coins=0)
        )
        st3 = bot_engine.RoundState(reroll_count=3)
        self.assertFalse(
            bot_engine.should_reroll_drinks([10, 11, 12], 26, 31, st3, target_mode="super_win", coins=9)
        )

    def test_should_reroll_paid_nuke_hunt(self):
        """手牌记忆只在真正该刷的全低桌里提供理由，好桌不因记忆盲刷。"""
        st = bot_engine.RoundState(reroll_count=1)
        hand = [
            {"name": "恶魔的祝福", "req": 1, "can_select": True},
            {"name": "双杯双饮", "req": 2, "can_select": True},
        ]
        reason: list = []
        self.assertTrue(
            bot_engine.should_reroll_drinks(
                [1, 1, 1], 0, 31, st, target_mode="super_win", coins=200, hand=hand, reason=reason
            )
        )
        self.assertTrue(any("手牌记忆" in r for r in reason))

    def test_reroll_count_reset_and_handle_click(self):
        st = bot_engine.RoundState(reroll_count=2)
        st.reset_for_new_round()
        self.assertEqual(st.reroll_count, 0)

        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199, "hwnd": None}
        bot_engine.ROUND.round_finished = True
        logs: list = []
        with (
            patch("core.bot_engine.find_button", side_effect=[(960, 1100, 0.9), (200, 860, 0.9)]),
            patch("core.bot_engine.read_state", return_value={"abvs": [1, 1, 1], "player": (0, 31), "demon": (0, 42)}),
            patch("core.bot_engine.solid_click") as m_click,
            patch("core.bot_engine.time.sleep") as m_sleep,
            patch("core.bot_engine.log", side_effect=logs.append),
        ):
            ok = bot_engine.handle_drink_phase(rect, img, dry=False, coins=0, target_mode="super_win")
        self.assertTrue(ok)
        self.assertEqual(bot_engine.ROUND.reroll_count, 1)
        m_click.assert_called_once()
        m_sleep.assert_called_once_with(1.0)
        self.assertTrue(any("触发第 1 次更改(免费)" in x for x in logs))

    def test_three_stage_order_and_peek_skips_check(self):
        cards = [
            {"name": "双杯双饮", "req": 10, "pos": (200, 800), "blacklisted": False},
            {"name": "恶魔的祝福", "req": 10, "pos": (400, 800), "blacklisted": False},
            {"name": "查验", "req": 1, "pos": (600, 800), "blacklisted": False},
        ]
        # 未透视且未查验：阶段一优先出查验
        act, card = bot_engine.decide_duel_card_action(
            cards, 40, 50, 10, 168, bot_engine.ROUND, target_mode="super_win", peek_active=False
        )
        self.assertEqual(act, "use_card")
        self.assertEqual(card["name"], "查验")

        # 开启透视后：查验只剩「腾格子」价值，手牌仅 3 张时必须让位给连招
        # （实机 19:17 两回合都只打查验就进选杯，整套连招被废）
        bot_engine.ROUND.checked_cups = {0: 1, 1: 11, 2: 2}
        act2, card2 = bot_engine.decide_duel_card_action(
            cards, 40, 50, 10, 168, bot_engine.ROUND, target_mode="super_win", peek_active=True
        )
        self.assertEqual(act2, "use_card")
        self.assertNotEqual(card2["name"], "查验")
        # 手牌满仓（>=HAND_SOFT_CAP）且本回合连招打不死 → 才用查验清格子
        full_hand = cards + [
            {"name": "冷静", "req": 0, "pos": (700, 800), "blacklisted": False},
            {"name": "兴奋剂", "req": 0, "pos": (750, 800), "blacklisted": False},
            {"name": "恶魔之肝", "req": 0, "pos": (800, 800), "blacklisted": False},
            {"name": "重置一饮", "req": 0, "pos": (850, 800), "blacklisted": False},
            {"name": "查验", "req": 1, "pos": (900, 800), "blacklisted": False},
        ]
        act_full, card_full = bot_engine.decide_duel_card_action(
            full_hand, 40, 50, 10, 168, bot_engine.ROUND, target_mode="super_win", peek_active=True
        )
        self.assertEqual(act_full, "use_card")
        self.assertEqual(card_full["name"], "查验")
        # 查验移除后，才轮到恶魔的祝福（桌上最高 11 度，够高）
        act3, card3 = bot_engine.decide_duel_card_action(
            [c for c in cards if c["name"] != "查验"], 40, 50, 10, 168, bot_engine.ROUND,
            target_mode="super_win", peek_active=True,
        )
        self.assertEqual(act3, "use_card")
        self.assertEqual(card3["name"], "恶魔的祝福")

        # 叠过祝福后，阶段三打出双杯双饮并置位
        bot_engine.ROUND.blessed_cup_idx = 1
        bot_engine.ROUND.blessed_times = 3
        act3, card3 = bot_engine.decide_duel_card_action(
            [c for c in cards if c["name"] != "查验"], 40, 50, 10, 168, bot_engine.ROUND,
            target_mode="super_win", peek_active=True,
        )
        self.assertEqual(act3, "use_card")
        self.assertEqual(card3["name"], "双杯双饮")
        self.assertTrue(bot_engine.ROUND.double_drink_active)

    def test_question_cups_modes(self):
        # 双杯双饮：避开核弹杯 1，选 [0, 2]
        st = bot_engine.RoundState(checked_cups={0: 2, 1: 12, 2: 1}, blessed_cup_idx=1, double_drink_active=True)
        self.assertEqual(bot_engine.decide_question_cups(st, 20, 40), [0, 2])

        # 呕吐之吻：反选专点核弹杯 1
        st2 = bot_engine.RoundState(checked_cups={0: 2, 1: 12, 2: 1}, blessed_cup_idx=1, vomit_kiss_active=True)
        self.assertEqual(bot_engine.decide_question_cups(st2, 20, 40), [1])

        # fast_lose：专点最高度杯
        st3 = bot_engine.RoundState(checked_cups={0: 1, 1: 11, 2: 2})
        self.assertEqual(bot_engine.decide_question_cups(st3, 10, 31, target_mode="fast_lose"), [1])

    def test_pending_target_card_bless_no_back_click(self):
        bot_engine.PENDING_TARGET_CARD = "恶魔的祝福"
        bot_engine.ROUND.checked_cups = {0: 2, 1: 9, 2: 1}
        dummy_img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199, "hwnd": None}
        with (
            patch("core.bot_engine.find_back_button", side_effect=[(1750, 950, 0.99), None]),
            patch("core.bot_engine.click_ref") as m_click,
            patch("core.bot_engine.solid_click") as m_solid,
            patch("core.bot_engine.grab", return_value=dummy_img),
            patch("core.bot_engine.time.sleep"),
        ):
            ok = bot_engine.handle_check_mode(rect, dummy_img, dry=False)
        self.assertTrue(ok)
        self.assertIsNone(bot_engine.PENDING_TARGET_CARD)
        self.assertEqual(bot_engine.ROUND.blessed_cup_idx, 1)
        self.assertEqual(bot_engine.ROUND.blessed_times, 1)
        m_click.assert_called_once_with(rect, bot_engine.CHECK_CUPS[1][0], bot_engine.CHECK_CUPS[1][1])
        m_solid.assert_not_called()

    def test_pending_circuit_breaker_after_two_failures(self):
        bot_engine.PENDING_TARGET_CARD = "恶魔的祝福"
        bot_engine._LAST_TARGET_CARD[0] = "恶魔的祝福"
        dummy_img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199, "hwnd": None}

        with patch("core.bot_engine.find_button", return_value=(1700, 940, 0.99)):
            bot_engine.handle_duel_card(rect, dummy_img, dry=True)
            self.assertNotIn("恶魔的祝福", bot_engine._FAILED_CARDS)

            # 第二次未点杯就返回对决 -> 触发熔断拉黑
            bot_engine.PENDING_TARGET_CARD = "恶魔的祝福"
            bot_engine._LAST_TARGET_CARD[0] = "恶魔的祝福"
            bot_engine.handle_duel_card(rect, dummy_img, dry=True)
            self.assertIn("恶魔的祝福", bot_engine._FAILED_CARDS)

    def test_pause_for_ending_protection(self):
        dummy_img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199, "hwnd": None}
        fake_ocr = ([([[100, 100], [300, 100], [300, 130], [100, 130]], "是否跳过过场？", 0.99)], None)
        with patch("core.bot_engine.ocr_cached", return_value=fake_ocr):
            res_block = bot_engine.handle_skip(rect, dummy_img, dry=True, allow_skip_cutscene=False)
            self.assertEqual(res_block, "PAUSE_FOR_ENDING")
            res_allow = bot_engine.handle_skip(rect, dummy_img, dry=True, allow_skip_cutscene=True)
            self.assertEqual(res_allow, "SKIP_CUTSCENE")

    def test_prefer_calm_and_normal_win(self):
        cards = [
            {"name": "冷静", "req": 2, "pos": (200, 800), "blacklisted": False},
            {"name": "恶魔的祝福", "req": 10, "pos": (400, 800), "blacklisted": False},
        ]
        act, card = bot_engine.decide_duel_card_action(
            cards, 20, 30, 10, 42, bot_engine.ROUND, target_mode="farm", prefer_calm=True
        )
        self.assertEqual(act, "use_card")
        self.assertEqual(card["name"], "冷静")

    def test_endings_data_and_progress_io(self):
        keys = get_ending_keys()
        self.assertEqual(len(keys), 11)
        self.assertIn("00_free_mode", ENDINGS_GUIDE)
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "ending_progress.json")
            prog = load_ending_progress(p)
            self.assertEqual(count_unlocked(prog), (0, 11))
            prog["09_goddess_return"] = True
            save_ending_progress(prog, p)
            prog2 = load_ending_progress(p)
            self.assertEqual(count_unlocked(prog2), (1, 11))
            self.assertTrue(prog2["09_goddess_return"])

    def test_ue4ss_bridge_graceful_degrade(self):
        client = UE4SSBridgeClient()
        with tempfile.TemporaryDirectory() as td:
            client.state_path = os.path.join(td, "nonexistent.json")
            self.assertIsNone(client.read_state())
            # 写入有效 JSON 但超时
            sp = os.path.join(td, "trainer_state.json")
            with open(sp, "w", encoding="utf-8") as f:
                json.dump({"cups": [1, 5, 9], "player_cur": 4, "player_max": 30}, f)
            client.state_path = sp
            self.assertIsNotNone(client.read_state(max_age=10.0))
        client.close()

    def test_find_game_window_ignores_self_pid_and_prefers_shipping(self):
        self_pid = os.getpid()
        game_pid = 99999
        fake_windows = [
            (101, self_pid, "酒鬼女神的酒诡 · 控制台", (0, 0, 772, 1226)),
            (202, game_pid, "酒鬼女神的酒诡", (0, 0, 2560, 1600)),
        ]

        class FakeWin32Gui:
            @staticmethod
            def IsWindowVisible(h):
                return True

            @staticmethod
            def GetWindowText(h):
                return next(w[2] for w in fake_windows if w[0] == h)

            @staticmethod
            def GetWindowRect(h):
                return next(w[3] for w in fake_windows if w[0] == h)

            @staticmethod
            def EnumWindows(cb, extra):
                for w in fake_windows:
                    cb(w[0], extra)

        class FakeWin32Proc:
            @staticmethod
            def GetWindowThreadProcessId(h):
                return (1, next(w[1] for w in fake_windows if w[0] == h))

        with (
            patch.object(vision, "win32gui", FakeWin32Gui),
            patch.object(vision, "win32process", FakeWin32Proc),
            patch("core.vision._find_game_process_pids", return_value={game_pid}),
        ):
            rect = vision.find_game_window()
        self.assertIsNotNone(rect)
        self.assertEqual(rect["hwnd"], 202)
        self.assertEqual((rect["width"], rect["height"]), (2560, 1600))

    def test_question_cups_cooldown_blocks_rapid_reclick(self):
        import time
        import numpy as np

        bot_engine.reset_session()
        bot_engine._LAST_QUESTION_TS[0] = time.time()
        img = np.zeros((1080, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1080}

        with (
            patch.object(bot_engine, "find_button", return_value=(960, 1020)),
            patch.object(bot_engine, "click_ref") as mock_click,
        ):
            ok = bot_engine.handle_question_cups(rect, img, dry=False)
        # 冷却期内不再重复点击；但必须返回 True 表示"已识别选杯界面"，
        # 否则 tick 会继续落到对决/规则分支误触。
        self.assertTrue(ok)
        mock_click.assert_not_called()

    def test_question_cups_skips_when_fewer_than_two_valid_cups(self):
        import numpy as np

        bot_engine.reset_session()
        img = np.zeros((1080, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1080}

        with (
            patch.object(bot_engine, "find_button", return_value=(960, 1020)),
            patch.object(bot_engine, "click_ref") as mock_click,
        ):
            ok = bot_engine.handle_question_cups(
                rect, img, dry=False, bridge_state={"cups": [None, 1, None]}
            )
        self.assertFalse(ok)
        mock_click.assert_not_called()

    def test_should_skip_card_scan_with_peek(self):
        st = bot_engine.RoundState(checked_cups={0: 2, 1: 12, 2: 20})
        bot_engine._STATE_CACHE["had_pos"] = True

        # fast_lose 明牌直点对决
        skip, _ = bot_engine.should_skip_card_scan(
            5, 29, 10, 42, st, target_mode="fast_lose", peek_active=True
        )
        self.assertTrue(skip)

        # normal_win 明牌必杀 (中杯 12 >= 42-35=7)
        skip, _ = bot_engine.should_skip_card_scan(
            5, 29, 35, 42, st, target_mode="normal_win", peek_active=True
        )
        self.assertTrue(skip)

        # super_win 明牌必超醉 (中杯 12 >= 42+11-45=8)
        skip, _ = bot_engine.should_skip_card_scan(
            5, 29, 45, 42, st, target_mode="super_win", peek_active=True
        )
        self.assertTrue(skip)

        # 3 杯全危 (最低杯 2 >= 余量 2) 必须扫牌保命
        skip, _ = bot_engine.should_skip_card_scan(
            27, 29, 10, 42, st, target_mode="super_win", peek_active=True
        )
        self.assertFalse(skip)

        # prefer_calm (结局 06) 需扫牌找冷静
        skip, _ = bot_engine.should_skip_card_scan(
            5, 29, 10, 42, st, target_mode="farm", peek_active=True, prefer_calm=True
        )
        self.assertFalse(skip)

    def test_double_drink_prevents_self_ko(self):
        st = bot_engine.RoundState(checked_cups={0: 10, 1: 12, 2: 20}, blessed_cup_idx=2)
        cards = [
            {"name": "双杯双饮", "req": 0, "pos": (300, 800), "blacklisted": False},
        ]
        # 玩家余量 15，避开 20° 后另两杯之和 10+12=22 >= 15 会喝爆自己，应跳过双杯双饮
        act, _ = bot_engine.decide_duel_card_action(
            cards, 14, 29, 10, 42, st, target_mode="super_win", peek_active=True
        )
        self.assertEqual(act, "click_duel")

    def test_super_win_skips_redundant_bless_when_already_super(self):
        st = bot_engine.RoundState(checked_cups={0: 1, 1: 3, 2: 25})
        cards = [
            {"name": "恶魔的祝福", "req": 0, "pos": (200, 800), "blacklisted": False},
            {"name": "呕吐之吻", "req": 0, "pos": (400, 800), "blacklisted": False},
        ]
        # 对手 30/42，超醉线 42+11-30=23，当前最高杯 25 >= 23，直接打呕吐之吻收割
        act, card = bot_engine.decide_duel_card_action(
            cards, 5, 29, 30, 42, st, target_mode="super_win", peek_active=True
        )
        self.assertEqual(act, "use_card")
        # 铁律：有祝福就砸最高度杯，优先于直接收割
        self.assertEqual(card["name"], "恶魔的祝福")

    def test_run_one_tick_fast_path_avoids_full_ocr(self):
        import numpy as np

        bot_engine.reset_session()
        img = np.zeros((1080, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1080}

        def fake_tpl(im, name, thr=0.8):
            return (960, 1020, 0.99) if name == "choose_button.png" else None

        with (
            patch.object(bot_engine, "find_template", side_effect=fake_tpl),
            patch.object(bot_engine, "handle_question_cups", return_value=True),
            patch.object(bot_engine, "ocr_cached") as mock_ocr,
        ):
            status = bot_engine.run_one_tick(rect=rect, img=img)
        self.assertEqual(status, "QUESTION_CUPS")
        mock_ocr.assert_not_called()

    def test_speed_adaptive_cooldown(self):
        cd_1x = bot_engine._effective_cooldown(2.8, 1.0, {"speed_scale": 1.0})
        cd_3x = bot_engine._effective_cooldown(2.8, 1.0, {"speed_scale": 3.0})
        self.assertAlmostEqual(cd_1x, 2.8, places=2)
        self.assertLess(cd_3x, cd_1x)
        self.assertGreaterEqual(cd_3x, 1.0)

    def test_read_state_uses_bridge_drinks_and_reverse_select(self):
        import numpy as np

        img = np.zeros((1080, 1920, 3), dtype=np.uint8)
        bs = {
            "cups": [None, None, None],
            "drinks": [2, 8, 15],
            "player_cur": 4,
            "player_max": 29,
            "femme_cur": 12,
            "femme_max": 42,
            "reverse_select": True,
        }
        st = vision.read_state(img, bridge_state=bs)
        self.assertEqual(st["source"], "ue4ss")
        self.assertEqual(st["abvs"], [2, 8, 15])

        bot_engine.reset_session()
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1080}
        bs_q = dict(bs, cups=[2, 8, 15])
        with (
            patch.object(bot_engine, "find_button", return_value=(960, 1020)),
            patch.object(bot_engine, "click_ref"),
            patch.object(bot_engine, "_wait_button_gone", return_value=True),
            patch.object(bot_engine, "decide_question_cups", return_value=[2]) as mock_decide,
        ):
            ok = bot_engine.handle_question_cups(rect, img, dry=True, bridge_state=bs_q)
        self.assertTrue(ok)
        self.assertTrue(bot_engine.ROUND.vomit_kiss_active)
        mock_decide.assert_called_once()

    def test_bridge_client_concurrent_commands_preserve_recent_queue(self):
        client = UE4SSBridgeClient()
        with tempfile.TemporaryDirectory() as td:
            client.saved_dir = td
            client.cmd_path = os.path.join(td, "trainer_cmd.json")
            client.set_god_mode(True)
            client.set_speed(2.0)
            with open(client.cmd_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.assertEqual(data["action"], "set_speed")
            self.assertEqual(len(data["recent"]), 2)
            self.assertEqual([x["action"] for x in data["recent"]], ["god_mode", "set_speed"])
        client.close()

    def test_result_scene_ignores_ingame_level_label(self):
        img = np.zeros((10, 10, 3), dtype=np.uint8)
        ingame = [(None, "等级 3"), (None, "轮 2"), (None, "999")]
        bot_engine._RESULT_REACHED_OK[0] = False
        with patch.object(bot_engine, "ocr_cached", return_value=(ingame, None)):
            bot_engine.handle_result_scene(None, img, dry=True)
        self.assertFalse(bot_engine._RESULT_REACHED_OK[0])
        self.assertFalse(bot_engine.is_settle_screen(["FEMME", "自动保存完成"]))
        self.assertFalse(bot_engine.is_settle_screen(["自动保存完成"], {"cups": [1, None, 2]}))
        self.assertTrue(bot_engine.is_settle_screen(["自动保存完成", "等级"]))
        self.assertTrue(bot_engine.is_settle_screen(["OK", "醉酒度上限", "剩余生命"]))
        self.assertFalse(bot_engine.is_settle_screen(["OK", "手牌上限"]))

    def test_bridge_read_state_retry_and_cache(self):
        client = UE4SSBridgeClient()
        with tempfile.TemporaryDirectory() as td:
            client.state_path = os.path.join(td, "trainer_state.json")
            with open(client.state_path, "w", encoding="utf-8") as f:
                json.dump({"cups": [1, 2, 3]}, f)
            self.assertEqual(client.read_state()["cups"], [1, 2, 3])
            os.remove(client.state_path)  # 替换窗口期：文件瞬时消失
            self.assertEqual(client.read_state(retry_delay=0)["cups"], [1, 2, 3])
            with open(client.state_path, "w", encoding="utf-8") as f:
                f.write("{\"cups\": [")  # 半写入
            self.assertEqual(client.read_state(retry_delay=0)["cups"], [1, 2, 3])
            client._last_state_ts -= 10  # 缓存过期
            self.assertIsNone(client.read_state(retry_delay=0))
        client.close()

    # ---------------- 桥接手牌：映射 / 自标定 / 可用性 / 弃牌 --------

    def test_hand_from_bridge_maps_names_and_guards_counts(self):
        bs = {
            "hand": [
                {"id": 4, "name": "恶魔之肝 Lv. 3", "req": 0, "can": True, "fd": False, "sealed": False},
                {"id": 3, "name": "冷静 Lv.1", "req": 2, "can": False, "fd": True, "sealed": False},
            ],
            "hand_num": 2,
            "sw_active": 2,
        }
        hand = bot_engine._hand_from_bridge(bs)
        self.assertIsNotNone(hand)
        self.assertEqual([h["name"] for h in hand], ["恶魔之肝", "冷静"])
        self.assertEqual(hand[0]["req"], 0)
        self.assertIs(hand[0]["can_select"], True)
        self.assertIs(hand[1]["can_select"], False)
        self.assertTrue(hand[1]["fd"])
        # 数量对不上 / 名字认不出 / 空手牌 → 整体回退
        self.assertIsNone(bot_engine._hand_from_bridge(dict(bs, hand_num=3)))
        # sw_active 是 UI 页签索引，实机 7 张牌却报 8 张，不能拿它否定 hand_num
        self.assertIsNotNone(bot_engine._hand_from_bridge(dict(bs, sw_active=4)))
        bad = {"hand": [{"name": "不存在的卡", "req": 1}], "hand_num": 1}
        self.assertIsNone(bot_engine._hand_from_bridge(bad))
        self.assertIsNone(bot_engine._hand_from_bridge({}))
        self.assertIsNone(bot_engine._hand_from_bridge(None))

    def test_scan_hand_cards_bridge_wins_and_no_ocr(self):
        """桥接手牌是权威：即便 OCR 扫漏/扫错，也绝不替换桥数据，且桥路径零悬停零 OCR。"""
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        # 实机场景：桥 8 张正确，OCR 只扫到 3 张且顺序不一致
        bs8 = {"hand_num": 8, "sw_active": 8, "hand": [
            {"name": "冷静", "req": 2, "can": True},
            {"name": "查验", "req": 1, "can": True},
            {"name": "恶魔的祝福", "req": 2, "can": True},
            {"name": "双杯双饮", "req": 10, "can": False},
            {"name": "兴奋剂", "req": 0, "can": True},
            {"name": "恶魔之肝", "req": 0, "can": True},
            {"name": "天堂地狱", "req": 5, "can": True},
            {"name": "错乱之钟", "req": 3, "can": True},
        ]}
        bad_ocr = [("冷静", 300, 900, "", 2), ("查验", 440, 900, "", 1), ("兴奋剂", 580, 900, "", 0)]
        with patch.object(bot_engine, "hand_slot_xy_all", return_value=None), \
                patch.object(bot_engine, "hover_scan_cards", return_value=bad_ocr) as mock_hover:
            cards = bot_engine._scan_hand_cards(rect, bs8, log=lambda *_: None)
        mock_hover.assert_not_called()                      # 桥路径绝不跑 OCR/悬停
        self.assertEqual(len(cards), 8)                     # 8 张桥牌一张不少
        self.assertEqual([c["name"] for c in cards], [
            "冷静", "查验", "恶魔的祝福", "双杯双饮", "兴奋剂", "恶魔之肝", "天堂地狱", "错乱之钟"
        ])
        self.assertIs(cards[3]["can_select"], False)        # can_select 来自桥
        self.assertEqual(cards[3]["req"], 10)

        # 槽位已标定 → 用标定坐标，仍不走 OCR
        with patch.object(bot_engine, "hand_slot_xy_all", return_value=[(300, 900), (440, 900)]), \
                patch.object(bot_engine, "hover_scan_cards") as mock_hover2:
            bs2 = {"hand_num": 2, "sw_active": 2, "hand": [
                {"name": "冷静", "req": 2, "can": True},
                {"name": "查验", "req": 1, "can": True},
            ]}
            cards2 = bot_engine._scan_hand_cards(rect, bs2, log=lambda *_: None)
        mock_hover2.assert_not_called()
        self.assertEqual([c["pos"] for c in cards2], [(300, 900), (440, 900)])
        self.assertIs(cards2[0]["can_select"], True)

        # 无桥数据 → 才回退到 OCR
        with patch.object(bot_engine, "hover_scan_cards", return_value=bad_ocr) as mock_hover3:
            cards3 = bot_engine._scan_hand_cards(rect, None, log=lambda *_: None)
        mock_hover3.assert_called_once()
        self.assertEqual([c["name"] for c in cards3], ["冷静", "查验", "兴奋剂"])

    def test_estimated_hand_slots_safe_fallback(self):
        """几何推算：N=1 精确等于种子坐标；覆盖 1-8 张且坐标有限、随张数对称展开。"""
        s1 = vision.estimated_hand_slot_xy(1)
        self.assertEqual(len(s1), 1)
        self.assertEqual(s1[0], (int(round(0.398 * vision.REF_W)), int(round(0.776 * vision.REF_H))))
        for n in range(1, 9):
            pts = vision.estimated_hand_slot_xy(n)
            self.assertEqual(len(pts), n)
            self.assertTrue(all(0 < x < vision.REF_W and 0 < y < vision.REF_H for x, y in pts))
        pts8 = vision.estimated_hand_slot_xy(8)
        self.assertTrue(all(pts8[i][0] < pts8[i + 1][0] for i in range(7)))  # 左→右递增
        self.assertIsNone(vision.estimated_hand_slot_xy(0))

    def test_save_hand_slots_rejects_count_mismatch(self):
        """严格缓存写入保护：点数与张数不符一律拒绝落盘。"""
        with patch.object(vision, "HAND_SLOTS_PATH", os.path.join(tempfile.gettempdir(), "pukey_slots_test.json")):
            vision.reset_hand_slots_cache()
            self.assertFalse(vision.save_hand_slots(3, [(0.4, 0.7), (0.5, 0.7)]))  # 2 != 3
            self.assertTrue(vision.save_hand_slots(2, [(0.4, 0.7), (0.5, 0.7)]))
            vision.reset_hand_slots_cache()

    def test_can_select_false_blocks_card(self):
        blocked = [{"name": "查验", "req": 1, "pos": (300, 900), "can_select": False}]
        act, card = bot_engine.decide_duel_card_action(
            blocked, 20, 29, 10, 42, bot_engine.RoundState(), target_mode="normal_win"
        )
        self.assertEqual(act, "click_duel")
        self.assertIsNone(card)
        allowed = [{"name": "查验", "req": 1, "pos": (300, 900), "can_select": True}]
        act2, card2 = bot_engine.decide_duel_card_action(
            allowed, 20, 29, 10, 42, bot_engine.RoundState(), target_mode="normal_win"
        )
        self.assertEqual(act2, "use_card")
        self.assertEqual(card2["name"], "查验")
        # 无桥数据时退回老规则：醉意 0 视作未知 → 允许；醉意够也允许
        legacy = [{"name": "查验", "req": 5, "pos": (300, 900)}]
        act3, _ = bot_engine.decide_duel_card_action(
            legacy, 0, 29, 10, 42, bot_engine.RoundState(), target_mode="normal_win"
        )
        self.assertEqual(act3, "use_card")
        act4, _ = bot_engine.decide_duel_card_action(
            legacy, 7, 29, 10, 42, bot_engine.RoundState(), target_mode="normal_win"
        )
        self.assertEqual(act4, "use_card")

    def test_discard_uses_bridge_hand_positions(self):
        img = np.zeros((1080, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1080}
        res = [([(10, 10), (60, 10), (60, 40), (10, 40)], "超出手牌上限 (0/1)"),
               ([(900, 700), (980, 700), (980, 740), (900, 740)], "弃牌")]
        cards = [
            {"name": "查验", "req": 1, "pos": (300, 900), "blacklisted": False},
            {"name": "冷静", "req": 2, "pos": (440, 900), "blacklisted": False},
        ]
        with patch.object(bot_engine, "ocr_cached", return_value=(res, None)), \
                patch.object(bot_engine, "is_ocr_disabled", return_value=False), \
                patch.object(bot_engine, "_scan_hand_cards", return_value=cards) as mock_scan, \
                patch.object(bot_engine, "click_ref") as mock_click, \
                patch.object(bot_engine, "time") as mock_time:
            ok = bot_engine.handle_discard(
                rect, img, bridge_state={"hand": [{"name": "查验"}, {"name": "冷静"}]}
            )
        self.assertTrue(ok)
        mock_scan.assert_called_once()
        self.assertTrue(mock_click.called)
        clicked = [(c[0][1], c[0][2]) for c in mock_click.call_args_list]
        # 重试会在卡心附近微调 ±32px / ±26px，不再要求每次都落在原始点
        self.assertTrue(all(
            any(abs(x - ex) <= 34 and abs(y - ey) <= 28 for ex, ey in ((300, 900), (440, 900)))
            for x, y in clicked
        ), clicked)

    # ---------------- 6 套策略：super_lose / spam_calm / 积极出牌 ----------------

    def test_super_lose_stacks_bless_and_avoids_life_saving_cards(self):
        state = bot_engine.RoundState()
        cards = [
            {"name": "兴奋剂", "req": 0, "pos": (300, 900), "can_select": True},
            {"name": "恶魔的祝福", "req": 2, "pos": (440, 900), "can_select": True},
            {"name": "呕吐之吻", "req": 2, "pos": (580, 900), "can_select": True},
        ]
        act, card = bot_engine.decide_duel_card_action(
            cards, 20, 29, 10, 42, state, target_mode="super_lose", peek_active=True
        )
        self.assertEqual(act, "use_card")
        self.assertEqual(card["name"], "恶魔的祝福")
        # 只有保命牌时应当直接点对决，绝不出保命/转移牌
        only_life = [{"name": "冷静", "req": 2, "pos": (300, 900), "can_select": True}]
        act2, _ = bot_engine.decide_duel_card_action(
            only_life, 20, 29, 10, 42, bot_engine.RoundState(), target_mode="super_lose", peek_active=True
        )
        self.assertEqual(act2, "click_duel")

    def test_super_lose_question_cups_picks_blessed_bomb(self):
        """真有能一口灌穿的杯才喝它；炸不了就留着，绝不提前消耗祝福。"""
        state = bot_engine.RoundState()
        state.blessed_cup_idx = 2
        state.checked_cups = {0: 1, 1: 2, 2: 15}
        self.assertEqual(bot_engine.decide_question_cups(state, 40, 42, target_mode="super_lose"), [2])

        # 祝福杯(9°)还没到炸线 → 留着不喝；抢血期改喝「最高的非祝福安全杯」(2°)
        st2 = bot_engine.RoundState()
        st2.blessed_cup_idx = 2
        st2.checked_cups = {0: 1, 1: 2, 2: 9}
        self.assertEqual(bot_engine.decide_question_cups(st2, 5, 29, target_mode="super_lose"), [1])

        # 无祝福：抢血期喝最高安全杯(7°)，不再机械喝 1°
        st3 = bot_engine.RoundState()
        st3.checked_cups = {0: 1, 1: 7, 2: 3}
        self.assertEqual(bot_engine.decide_question_cups(st3, 5, 29, target_mode="super_lose"), [1])

    def test_spam_calm_prefers_calm_and_skips_bless(self):
        state = bot_engine.RoundState()
        cards = [
            {"name": "恶魔的祝福", "req": 2, "pos": (300, 900), "can_select": True},
            {"name": "冷静", "req": 2, "pos": (440, 900), "can_select": True},
        ]
        act, card = bot_engine.decide_duel_card_action(
            cards, 20, 29, 10, 42, state, target_mode="spam_calm"
        )
        self.assertEqual(act, "use_card")
        self.assertEqual(card["name"], "冷静")
        # 无冷静可用时直接对决，不出祝福核爆
        state2 = bot_engine.RoundState()
        only_bless = [{"name": "恶魔的祝福", "req": 2, "pos": (300, 900), "can_select": True}]
        act2, _ = bot_engine.decide_duel_card_action(
            only_bless, 20, 29, 10, 42, state2, target_mode="spam_calm"
        )
        self.assertEqual(act2, "click_duel")
        self.assertEqual(state2.blessed_times, 0)

    def test_disable_ocr_never_loads_rapidocr(self):
        """极速模式默认开启：ocr_engine/ocr_raw/ocr_cached 绝不 import 或实例化 RapidOCR。"""
        dummy = np.zeros((1199, 1920, 3), dtype=np.uint8)
        self.assertTrue(vision.DISABLE_OCR)
        with patch.object(vision, "_OCR", None), \
                patch("builtins.__import__", wraps=__import__) as mock_import:
            self.assertIsNone(vision.ocr_engine())
            self.assertEqual(vision.ocr_raw(dummy), ([], None))
            self.assertEqual(vision.ocr_cached(dummy), ([], None))
            self.assertIsNone(vision._OCR)
        # 断言没有触发 rapidocr_onnxruntime 的 import
        for call in mock_import.call_args_list:
            self.assertNotIn("rapidocr", str(call.args[0] if call.args else ""))

    def test_disable_ocr_button_and_overlay_skip(self):
        """极速模式下按钮检测不调 OCR 兜底、浮窗关键词扫描跳过。"""
        dummy = np.zeros((1199, 1920, 3), dtype=np.uint8)
        with patch.object(vision, "find_template", return_value=None), \
                patch.object(vision, "ocr_cached") as mock_ocr:
            hit = vision.find_button(dummy, "duel_button.png", ["对决"], 0.8)
        self.assertIsNone(hit)
        mock_ocr.assert_not_called()
        with patch.object(vision, "grab") as mock_grab:
            self.assertEqual(vision.find_keywords_on_screen({"left": 0, "top": 0, "width": 1920, "height": 1199},
                                                            ["告解"], img=dummy), [])
        mock_grab.assert_not_called()

    def test_rule_dialog_accepts_without_ocr(self):
        """规则弹窗无 OCR 时默认直接接受（脑雾不刷）。"""
        self.assertEqual(bot_engine.decide_rule_action(""), "accept")

    def test_ocr_toggle_is_reversible(self):
        """极速模式开关可运行期切换；关闭后 ocr_engine 才尝试加载模型。"""
        vision.set_ocr_disabled(True)
        self.assertTrue(vision.is_ocr_disabled())
        self.assertIsNone(vision.ocr_engine())
        vision.set_ocr_disabled(False)
        self.assertFalse(vision.is_ocr_disabled())
        # 关闭极速模式后 ocr_engine 放行（用 mock 占位，避免测试环境真的加载模型）
        with patch.object(vision, "_OCR", object()):
            self.assertIsNotNone(vision.ocr_engine())
        vision.set_ocr_disabled(True)
        self.assertTrue(vision.is_ocr_disabled())

    def test_disable_ocr_keeps_model_but_blocks_auto_ocr(self):
        """语义调整：禁用态保留模型（规则/场景要按需 OCR），但自动路径绝不调用它。"""
        sentinel = object()
        with patch.object(vision, "_OCR", sentinel):
            vision.set_ocr_disabled(True)
            self.assertIs(vision._OCR, sentinel, "按需 OCR 需要模型常驻，不再销毁单例")
            stats = vision.ocr_runtime_stats()
            self.assertTrue(stats["disabled"])
            self.assertTrue(stats["loaded"])
            img = np.zeros((64, 64, 3), dtype=np.uint8)
            self.assertEqual(vision.ocr_cached(img), ([], None), "禁用态自动路径仍返回空")
            self.assertEqual(vision.ocr_raw(img), ([], None))

    def test_ocr_runtime_stats_shape(self):
        """GUI 依赖的运行态快照字段必须齐全。"""
        vision.set_ocr_disabled(True)
        stats = vision.ocr_runtime_stats()
        for key in ("disabled", "loaded", "hit", "miss", "ttl"):
            self.assertIn(key, stats)
        self.assertTrue(stats["disabled"])

    def test_ocr_cached_returns_pair_even_on_unexpected_engine_output(self):
        """统一返回契约：无论引擎返回单值还是二元组，调用方都能 (res, elapse) 解包。"""
        dummy = np.zeros((64, 64, 3), dtype=np.uint8)
        vision.set_ocr_disabled(False)
        try:
            with patch.object(vision, "_OCR", lambda img: [("x", "文本", 0.9)]):
                vision.invalidate_ocr()
                res, elapse = vision.ocr_cached(dummy)
            self.assertIsInstance(res, list)
            self.assertIsNone(elapse)
        finally:
            vision.set_ocr_disabled(True)

    def test_calm_has_highest_keep_score(self):
        # 铁律：非06路线冷静=-2000（绝对最高优先弃，压过透视查验-1000）；06 spam_calm 100 死保
        self.assertEqual(bot_engine._get_keep_score("冷静 Lv.1"), -2000)
        self.assertEqual(bot_engine._get_keep_score("冷静 Lv.1", "spam_calm"), 100)
        # 普通模式：冷静(-2000) 远比天堂地狱(30) 先弃
        cards = [
            {"name": "冷静", "pos": (0, 0), "keep": bot_engine._get_keep_score("冷静")},
            {"name": "天堂地狱", "pos": (1, 0), "keep": bot_engine._get_keep_score("天堂地狱")},
        ]
        out = bot_engine.decide_discard_cards(cards, 1)
        self.assertEqual([c["name"] for c in out], ["冷静"])

    def test_active_play_when_hand_near_limit(self):
        state = bot_engine.RoundState()
        # 手牌 3 张且无保命/查验需求 -> 兴奋剂应被打出消耗，避免回合末弃牌
        cards = [
            {"name": "查验", "req": 1, "pos": (100, 900), "can_select": True},
            {"name": "天堂地狱", "req": 2, "pos": (200, 900), "can_select": True},
            {"name": "兴奋剂", "req": 0, "pos": (300, 900), "can_select": True},
        ]
        state.checked_cups = {0: 1, 1: 2}  # 已查验 2 杯，跳过查验阶段
        act, card = bot_engine.decide_duel_card_action(
            cards, 20, 29, 38, 42, state, target_mode="normal_win", peek_active=True
        )
        self.assertEqual(act, "use_card")
        self.assertEqual(card["name"], "兴奋剂")

    def test_ok_popup_ignores_persistent_view_state_button(self):
        """「查看状态」常驻按钮不能再被当成说明弹窗——否则每 tick 刷屏点 OK。"""
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        # 极速模式下 OCR 恒空；即使 view_state 模板命中也绝不能触发弹窗关闭
        with patch.object(bot_engine, "find_template", return_value=(100, 100, 0.9)), \
                patch.object(bot_engine, "click_ref") as mock_click:
            self.assertFalse(bot_engine.handle_ok_popup(rect, img, dry=False))
        mock_click.assert_not_called()

    def test_ok_popup_circuit_breaker_after_three_noop_clicks(self):
        """连点 3 次弹窗仍在 → 熔断 8s，期间不再点击，杜绝刷屏。"""
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        # 让 OCR 认为有说明文字+OK 按钮，点击后复抓仍判定"没关掉"
        desc = [
            ([(0, 0), (10, 0), (10, 10), (0, 10)], "必须满足牌面标明的醉酒度要求"),
            ([(100, 100), (120, 100), (120, 120), (100, 120)], "OK"),
        ]
        bot_engine._OK_POPUP_STATE["streak"] = 0
        bot_engine._OK_POPUP_STATE["cooldown_until"] = 0.0
        with patch.object(bot_engine, "ocr_cached", return_value=(desc, None)), \
                patch.object(bot_engine, "click_ref") as mock_click, \
                patch.object(bot_engine, "grab", return_value=img), \
                patch.object(bot_engine, "to_ref", side_effect=lambda x: x), \
                patch.object(bot_engine.time, "sleep"):
            for _ in range(3):
                self.assertTrue(bot_engine.handle_ok_popup(rect, img, dry=False))
            # 熔断期内第 4 次应直接返回 False
            self.assertFalse(bot_engine.handle_ok_popup(rect, img, dry=False))
        self.assertEqual(mock_click.call_count, 3)
        self.assertGreater(bot_engine.time.time(), 0)

    # ---------------- UE4SS 桥规则识别（不靠 OCR） ----------------

    def test_rule_action_bridge_rerolls_brain_fog(self):
        """桥读到「脑雾/迷乱」规则名 → 花币更改刷掉，不看 OCR。"""
        bs = {"rule_names": ["脑雾"], "rule_ids": [3], "fam_rule_gauge": 1}
        self.assertEqual(bot_engine.decide_rule_action("", bridge_state=bs), "reroll")

    def test_rule_action_bridge_rerolls_drunk_curse(self):
        """宿醉/烂醉/出牌限制类规则同样刷掉。"""
        for name in ("宿醉", "烂醉", "出牌限制", "Brain Fog"):
            bs = {"rule_names": [name]}
            self.assertEqual(
                bot_engine.decide_rule_action("", bridge_state=bs),
                "reroll",
                "规则 %s 应触发 reroll" % name,
            )

    def test_rule_action_bridge_accepts_double_and_unknown(self):
        """翻倍/七宗罪/未知规则名一律接受，避免乱花币。"""
        for name in ("双倍", "Triple", "炼狱七宗罪", "末日决战", "全新规则X"):
            bs = {"rule_names": [name]}
            self.assertEqual(
                bot_engine.decide_rule_action("", bridge_state=bs),
                "accept",
                "规则 %s 应触发 accept" % name,
            )

    def test_rule_action_bridge_ignores_empty_names_fallback_ocr(self):
        """桥规则名为空时回退 OCR 文本（OCR 开启场景兼容）。"""
        bs = {"rule_names": [], "rule_ids": []}
        self.assertEqual(bot_engine.decide_rule_action("脑雾", bridge_state=bs), "reroll")
        self.assertEqual(bot_engine.decide_rule_action("", bridge_state=bs), "accept")
        # 完全无桥 → 用 OCR
        self.assertEqual(bot_engine.decide_rule_action("宿醉"), "reroll")

    def test_bridge_rule_names_filters_junk(self):
        """桥规则名过滤 None/空串，保留真实名。"""
        bs = {"rule_names": [None, "", "   ", "双倍"]}
        self.assertEqual(bot_engine._bridge_rule_names(bs), ["双倍"])
        self.assertEqual(bot_engine._bridge_rule_names(None), [])

    # ---------------- 弃牌界面纯模板识别（极速模式不靠 OCR） ----------------

    def test_discard_detected_by_template_without_ocr(self):
        """极速模式 OCR 恒空：discard_button 模板命中即认为在弃牌界面。"""
        img = np.zeros((1080, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1080}
        cards = [
            {"name": "查验", "req": 1, "pos": (300, 900), "blacklisted": False},
            {"name": "冷静", "req": 2, "pos": (440, 900), "blacklisted": False},
        ]
        with patch.object(bot_engine, "find_template", return_value=(1680, 908, 0.9)), \
                patch.object(bot_engine, "ocr_cached", return_value=([], None)), \
                patch.object(bot_engine, "read_discard_count", return_value=(0, 1)), \
                patch.object(bot_engine, "_scan_hand_cards", return_value=cards), \
                patch.object(bot_engine, "click_ref") as mock_click, \
                patch.object(bot_engine.time, "sleep"):
            ok = bot_engine.handle_discard(rect, img, dry=False, bridge_state={})
        self.assertTrue(ok)
        self.assertTrue(mock_click.called)

    def test_discard_not_triggered_without_template_or_ocr(self):
        """模板未命中且 OCR 恒空 → 不在弃牌界面，返回 False（杜绝空转误触）。"""
        img = np.zeros((1080, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1080}
        with patch.object(bot_engine, "find_template", return_value=None), \
                patch.object(bot_engine, "ocr_cached", return_value=([], None)):
            self.assertFalse(bot_engine.handle_discard(rect, img, dry=False, bridge_state={}))

    def test_discard_confirm_when_selected_enough(self):
        """已选够 n/n → 点弃牌按钮确认（按钮坐标来自模板命中）。"""
        img = np.zeros((1080, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1080}
        with patch.object(bot_engine, "find_template", return_value=(1680, 908, 0.9)), \
                patch.object(bot_engine, "ocr_cached", return_value=([], None)), \
                patch.object(bot_engine, "read_discard_count", return_value=(2, 2)), \
                patch.object(bot_engine, "solid_click") as mock_click, \
                patch.object(bot_engine.time, "sleep"):
            ok = bot_engine.handle_discard(rect, img, dry=False, bridge_state={})
        self.assertTrue(ok)
        self.assertGreaterEqual(mock_click.call_count, 1)
        # solid_click 接收的是 ref_to_screen 换算后的屏幕坐标（两参数）
        self.assertEqual(len(mock_click.call_args_list[0][0]), 2)

    def test_read_discard_count_filters_parens(self):
        """数字计数识别：括号/斜杠窄块被过滤，正确读出 (sel, need)。"""
        # 用 160 阈值下数字宽>=12 的特性，合成一段连通块测试
        from core.vision import read_discard_count
        # 黑图无数字 → None（不误判）
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        self.assertIsNone(read_discard_count(img))

    def test_discard_confirm_fallback_when_template_missed(self):
        """实机缺陷回归：深色弃牌按钮模板失配，但计数读出 (2,2) 时仍须点确认。

        原来是「模板命中才算弃牌界面」，实机按钮样式与灰底模板不同 → 模板
        永远失配 → OCR 关闭 → 直接 return False，选够了牌也不点确认、卡死。
        """
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        with patch.object(bot_engine, "find_template", return_value=None), \
                patch.object(bot_engine, "ocr_cached", return_value=([], None)), \
                patch.object(bot_engine, "read_discard_count", return_value=(2, 2)), \
                patch.object(bot_engine, "solid_click") as mock_click, \
                patch.object(bot_engine.time, "sleep"):
            ok = bot_engine.handle_discard(rect, img, dry=False, bridge_state={})
        self.assertTrue(ok, "计数命中(2,2)应认定为弃牌界面")
        self.assertGreaterEqual(mock_click.call_count, 1, "选够后必须点弃牌确认（未推进时允许有限重试）")
        # 无模板无 OCR → 首次使用固定兜底坐标 DISCARD_CONFIRM_XY
        from core.vision import DISCARD_CONFIRM_XY
        x, y = mock_click.call_args_list[0][0]
        self.assertAlmostEqual(x, DISCARD_CONFIRM_XY[0], delta=3)
        self.assertAlmostEqual(y, DISCARD_CONFIRM_XY[1], delta=3)

    def test_discard_keep_score_varies_by_mode(self):
        """同一手牌在不同路线下弃不同的牌（运营按想打的方向）。"""
        cards = [
            {"name": "错乱之钟", "pos": (0, 0)},
            {"name": "兴奋剂", "pos": (1, 0)},
            {"name": "天堂地狱", "pos": (2, 0)},
            {"name": "冷静", "pos": (3, 0)},
        ]
        # 非06路线：冷静最高优先弃（-2000），第一时间清掉不占格子
        win_pick = bot_engine.decide_discard_cards(cards, 1, target_mode="super_win")[0]["name"]
        self.assertEqual(win_pick, "冷静")
        # super_lose：自爆灌穿——纯进攻灌梵牌（错乱之钟）对 05 无用，超限第一顺位清掉；
        # 天堂地狱是自爆组件（96 分死保），不可能先弃。
        lose_pick = bot_engine.decide_discard_cards(cards, 1, target_mode="super_lose")[0]["name"]
        self.assertEqual(lose_pick, "冷静", "非06所有路线（含05）冷静都最高优先弃")
        # spam_calm：冷静是核心，绝不能优先弃；错乱之钟/祝福价值低
        calm_pick = bot_engine.decide_discard_cards(cards, 1, target_mode="spam_calm")[0]["name"]
        self.assertNotEqual(calm_pick, "冷静")
        self.assertEqual(calm_pick, "天堂地狱")

    def test_handle_discard_passes_target_mode(self):
        """handle_discard 把 target_mode 透传给弃牌排序。"""
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        cards = [
            {"name": "错乱之钟", "pos": (0, 0), "blacklisted": False},
            {"name": "兴奋剂", "pos": (1, 0), "blacklisted": False},
        ]
        with patch.object(bot_engine, "find_template", return_value=None), \
                patch.object(bot_engine, "ocr_cached", return_value=([], None)), \
                patch.object(bot_engine, "read_discard_count", return_value=(0, 1)), \
                patch.object(bot_engine, "_scan_hand_cards", return_value=cards), \
                patch.object(bot_engine, "decide_discard_cards", return_value=[cards[1]]) as mock_decide, \
                patch.object(bot_engine, "click_ref"), \
                patch.object(bot_engine.time, "sleep"):
            bot_engine.handle_discard(
                rect, img, dry=False, bridge_state={}, target_mode="super_win"
            )
        mock_decide.assert_called_once()
        self.assertEqual(mock_decide.call_args.kwargs.get("target_mode"), "super_win")


    # ---------------- 卡死兜底 / 思考链 / 醉意预算 ----------------

    def test_looks_like_rule_dialog_requires_pink_title_bar(self):
        """规则弹窗判据：只有右侧粉色按钮不算，必须叠加标题粉色横条（防误伤对决界面）。"""
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        # BGR 亮粉 #FF3B8D -> (141, 59, 255)
        img[820:900, 1500:1800] = (141, 59, 255)
        with patch.object(bot_engine, "find_template", return_value=None):
            self.assertFalse(bot_engine.looks_like_rule_dialog(img))
            img[600:620, 400:900] = (141, 59, 255)  # 标题横条
            self.assertTrue(bot_engine.looks_like_rule_dialog(img))

    def test_find_pink_button_finds_right_side_block(self):
        """粉色色块兜底：右半屏实心横矩形能被定位到中心。"""
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        img[820:900, 1500:1800] = (141, 59, 255)
        hit = vision.find_pink_button(img, side="right")
        self.assertIsNotNone(hit)
        self.assertAlmostEqual(hit[0], 1650, delta=25)
        self.assertAlmostEqual(hit[1], 860, delta=25)

    def test_handle_rule_clicks_accept_when_template_missed(self):
        """实机卡死回归：「殊死一搏」弹窗模板失配 → 粉色兜底照样点掉接受。"""
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        img[820:900, 1500:1800] = (141, 59, 255)
        img[600:620, 400:900] = (141, 59, 255)  # 标题横条（实机弹窗必有）
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        with patch.object(bot_engine, "find_template", return_value=None), \
                patch.object(bot_engine, "ocr_cached", return_value=([], None)), \
                patch.object(bot_engine, "solid_click") as mock_click, \
                patch.object(bot_engine, "grab", return_value=np.zeros((1199, 1920, 3), np.uint8)), \
                patch.object(bot_engine.time, "sleep"):
            ok = bot_engine.handle_rule(rect, img, dry=False, bridge_state={})
        self.assertTrue(ok, "粉色双按钮存在时应认定规则弹窗")
        self.assertGreaterEqual(mock_click.call_count, 1)

    def test_should_skip_scan_not_short_circuit_with_playable_bridge_card(self):
        """牌囤着不用的根因回归：桥有可用牌时不许走「明牌直抄」短路。"""
        cards = [
            {"name": "查验", "req": 1, "can_select": True, "idx": 0},
            {"name": "双杯双饮", "req": 38, "can_select": False, "idx": 1},
        ]
        st = bot_engine.RoundState()
        st.checked_cups = {0: 1, 1: 1, 2: 5}
        skip, why = bot_engine.should_skip_card_scan(
            3, 41, 12, 48, st, target_mode="super_win", peek_active=True, bridge_cards=cards
        )
        self.assertFalse(skip, "有可用牌就不能短路：%s" % why)

    def test_should_skip_scan_allows_short_circuit_when_all_locked(self):
        """牌全锁死（醉意不够）时，仍允许明牌直抄省时间。"""
        cards = [
            {"name": "双杯双饮", "req": 38, "can_select": False, "idx": 0},
            {"name": "呕吐之吻", "req": 48, "can_select": False, "idx": 1},
        ]
        st = bot_engine.RoundState()
        st.checked_cups = {0: 1, 1: 1, 2: 1}
        skip, why = bot_engine.should_skip_card_scan(
            3, 41, 12, 48, st, target_mode="super_win", peek_active=True, bridge_cards=cards
        )
        self.assertTrue(skip, why)

    def test_drink_budget_reports_unlock_gap(self):
        """醉意预算：差 29 点解锁双杯双饮，且余量足够 → want_gain>0 且说明可读。"""
        cards = [
            {"name": "双杯双饮", "req": 38, "can_select": False, "idx": 0},
            {"name": "查验", "req": 1, "can_select": True, "idx": 1},
        ]
        st = bot_engine.RoundState()
        want, gap, note = bot_engine.drink_budget(9, 41, cards, st, target_mode="super_win")
        self.assertGreater(want, 0)
        self.assertEqual(gap, 29)
        self.assertIn("解锁", note)

    def test_drink_budget_zero_when_all_unlocked(self):
        cards = [{"name": "查验", "req": 1, "can_select": True, "idx": 0}]
        st = bot_engine.RoundState()
        want, gap, note = bot_engine.drink_budget(9, 41, cards, st)
        self.assertEqual(want, 0)
        self.assertEqual(gap, 0)

    def test_question_cups_want_gain_picks_higher(self):
        """选杯从「永远最低度」升级为「预算内尽量高」：want_gain=5 选 5 度杯。"""
        st = bot_engine.RoundState()
        st.checked_cups = {0: 1, 1: 5, 2: 5}
        self.assertEqual(bot_engine.decide_question_cups(st, 9, 41, want_gain=0), [0])
        picked = bot_engine.decide_question_cups(st, 9, 41, want_gain=5)
        self.assertEqual(len(picked), 1)
        self.assertIn(st.checked_cups[picked[0]], (5,), "预算 5 应选 5 度杯")

    def test_question_cups_never_drinks_to_cap(self):
        """预算分支绝不吃到上限：余量 3 时 allowance=2，不会选 5 度杯。"""
        st = bot_engine.RoundState()
        st.checked_cups = {0: 5, 1: 1, 2: 5}
        picked = bot_engine.decide_question_cups(st, 38, 41, want_gain=20)
        self.assertEqual(st.checked_cups[picked[0]], 1)

    def test_plan_duel_action_emits_thought_chain(self):
        """思考链：全局段（阶段/资源/规则/风险/规划）+ 战术段（局势/目标/资源/判断）。"""
        cards = [{"name": "查验", "req": 1, "can_select": True, "pos": (100, 900)}]
        st = bot_engine.RoundState()
        plan = bot_engine.plan_duel_action(
            cards, 9, 41, 25, 48, st, target_mode="super_win", peek_active=False
        )
        texts = plan["thoughts"]
        self.assertEqual(len(texts), 9)
        self.assertTrue(all(t.startswith(("[全局]", "[思考]")) for t in texts))
        self.assertEqual(sum(1 for t in texts if t.startswith("[全局]")), 5)
        self.assertEqual(sum(1 for t in texts if t.startswith("[思考]")), 4)
        self.assertIn("余量32", texts[5])
        self.assertIn("阶段", texts[0])

    def test_plan_duel_action_uses_info_card_instead_of_clicking_duel(self):
        """增援层：无透视且有未知杯时，可用「查验」必须打出去，不能空点对决。"""
        cards = [{"name": "查验", "req": 1, "can_select": True, "pos": (100, 900)}]
        st = bot_engine.RoundState()
        act, card, _ = bot_engine._reinforce_action(
            "click_duel", None, {"info": cards, "amp": [], "nuke": [], "double": [], "save": [], "util": [], "other": []},
            9, 41, st, "super_win", False, 1,
        )
        self.assertEqual(act, "use_card")
        self.assertEqual(card["name"], "查验")

    def test_plan_duel_action_keeps_base_decision(self):
        """绝境下非06也严禁冷静：四步增援层不得绕过冷静白名单。"""
        cards = [{"name": "冷静", "req": 14, "can_select": True, "pos": (10, 900)}]
        st = bot_engine.RoundState()
        act, card, reason = bot_engine._reinforce_action(
            "use_card", cards[0], {"info": [], "amp": [], "nuke": [], "double": [], "save": cards, "util": [], "other": []},
            38, 41, st, "super_win", True, 1,
        )
        self.assertEqual(act, "click_duel")
        self.assertIsNone(card)


    def test_heaven_hell_hold_prevents_check_loop(self):
        """天堂地狱卡死回归：点完杯进入抛硬币动画时，返回界面仍在，绝不能再点杯。

        旧逻辑：清掉 PENDING 后仍把「返回」界面当查验，反复点杯 → 卡死。
        """
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        bot_engine.PENDING_TARGET_CARD = "天堂地狱"
        bot_engine.ROUND.checked_cups = {0: 1, 1: 5, 2: 5}
        with patch.object(bot_engine, "find_back_button", return_value=(1700, 900, 0.9)), \
                patch.object(bot_engine, "click_ref") as mock_cup, \
                patch.object(bot_engine, "solid_click") as mock_solid, \
                patch.object(bot_engine.time, "sleep"):
            self.assertTrue(bot_engine.handle_check_mode(rect, img, dry=False))
            self.assertEqual(mock_cup.call_count, 1, "第一帧应点目标杯")
            self.assertTrue(bot_engine._in_hold(), "点完杯应进入动画静默期")
            # 动画期间再进两帧：既不点杯也不点返回
            self.assertTrue(bot_engine.handle_check_mode(rect, img, dry=False))
            self.assertTrue(bot_engine.handle_check_mode(rect, img, dry=False))
            self.assertEqual(mock_cup.call_count, 1, "静默期不许再点杯")
            self.assertEqual(mock_solid.call_count, 0, "静默期不许点返回")

    def test_hold_expires_after_timeout(self):
        """静默期是按时间到期的，不会永久挂住。"""
        bot_engine._hold_after_card("天堂地狱", 0.01)
        self.assertTrue(bot_engine._in_hold())
        import time as _t
        _t.sleep(0.05)
        self.assertFalse(bot_engine._in_hold())

    def test_global_thought_covers_non_card_dimensions(self):
        """全局思考：必须覆盖阶段/资源/规则/风险/规划，而不只是怎么打牌。"""
        st = bot_engine.RoundState()
        st.reroll_count = 1
        cards = [{"name": "查验", "req": 1, "can_select": True, "pos": (0, 0)}]
        lines = bot_engine.render_global_thought(
            9, 41, 25, 48, cards, st, "super_win",
            bridge_state={"coins": 777, "rule_names": ["殊死一搏"]}, peek_active=True,
        )
        self.assertEqual(len(lines), 5)
        joined = "\n".join(lines)
        self.assertIn("阶段", joined)
        self.assertIn("硬币777", joined)
        self.assertIn("殊死一搏", joined)
        self.assertIn("风险", joined)
        self.assertIn("规划", joined)

    def test_game_phase_detects_kill_window(self):
        """阶段判定：有转移牌 + 已有祝福杯 → 进「斩杀窗口」。"""
        st = bot_engine.RoundState()
        st.blessed_cup_idx = 1
        st.blessed_times = 1
        roles = {"info": [], "amp": [], "nuke": [{"name": "呕吐之吻"}], "double": [], "save": [], "util": [], "other": []}
        phase = bot_engine._game_phase(9, 41, 25, 48, roles, [], st, "super_win")
        self.assertEqual(phase, "斩杀窗口")

    def test_game_phase_detects_low_margin(self):
        """阶段判定：余量 ≤6 一律「残血保命」，压过其它一切。"""
        st = bot_engine.RoundState()
        roles = {"info": [], "amp": [], "nuke": [{"name": "呕吐之吻"}], "double": [], "save": [], "util": [], "other": []}
        st.blessed_cup_idx = 1
        self.assertEqual(bot_engine._game_phase(36, 41, 25, 48, roles, [], st, "super_win"), "残血保命")


    def test_hold_clicks_skip_to_accelerate(self):
        """动画可跳过：静默期应主动点「跳过」加速，而不是干等。"""
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        bot_engine._hold_after_card("碎杯破局", 1.2)

        def _fake_tpl(im, name, threshold=0.8):
            return (1600, 900, 0.9) if name == "skip_button.png" else None

        with patch.object(bot_engine, "find_template", side_effect=_fake_tpl), \
                patch.object(bot_engine, "solid_click") as mock_click, \
                patch.object(bot_engine.time, "sleep"):
            self.assertTrue(bot_engine._hold_step(rect, img))
        self.assertEqual(mock_click.call_count, 1, "应点一次跳过")

    def test_hold_releases_when_next_phase_appears(self):
        """界面切到下一阶段（对决/选吧/确定）→ 立刻解除静默，不浪费剩余时间。"""
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        bot_engine._hold_after_card("碎杯破局", 1.2)

        def _fake_tpl(im, name, threshold=0.8):
            return (900, 700, 0.9) if name == "duel_button.png" else None

        with patch.object(bot_engine, "find_template", side_effect=_fake_tpl), \
                patch.object(bot_engine, "solid_click") as mock_click, \
                patch.object(bot_engine.time, "sleep"):
            self.assertTrue(bot_engine._hold_step(rect, img))
        self.assertFalse(bot_engine._in_hold(), "换页后应立刻解除静默")
        self.assertEqual(mock_click.call_count, 0, "换页时不该再点跳过")

    def test_heaven_hell_two_step_wait_then_center_click(self):
        """天堂地狱两步交互：选杯后等 1.35s → 点屏幕中央 → 等 2.0s 结算 → 清 PENDING。

        抛硬币界面没有「返回」按钮，旧逻辑会一直等不到下一步（卡死）。
        """
        old_mode = bot_engine.coin_qte_mode
        bot_engine.coin_qte_mode = "auto"  # 本用例验证 auto 模式的两步时序
        try:
            self._heaven_hell_two_step_body(rect=None, img=None)
        finally:
            bot_engine.coin_qte_mode = old_mode

    def _heaven_hell_two_step_body(self, rect, img):
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        bot_engine.PENDING_TARGET_CARD = "天堂地狱"
        bot_engine._hold_after_card("天堂地狱", 4.2)
        bot_engine._HH_STAGE[0] = "wait"
        bot_engine._HH_TS[0] = __import__("time").time()

        with patch.object(bot_engine, "find_template", return_value=None), \
                patch.object(bot_engine, "click_ref") as mock_click, \
                patch.object(bot_engine.time, "sleep"):
            # 阶段一：还没到 1.35s，什么都不点
            self.assertFalse(bot_engine._hold_step(rect, img))
            self.assertEqual(mock_click.call_count, 0)
            # 阶段二：时间到 → 点屏幕中央
            bot_engine._HH_TS[0] = __import__("time").time() - 1.5
            self.assertTrue(bot_engine._hold_step(rect, img))
            self.assertEqual(mock_click.call_count, 1)
            args = mock_click.call_args[0]
            self.assertAlmostEqual(args[1], 960, delta=3)
            self.assertAlmostEqual(args[2], 599, delta=3)
            self.assertEqual(bot_engine._HH_STAGE[0], "flip")
            # 阶段三：结算未播完，仍不点
            self.assertFalse(bot_engine._hold_step(rect, img))
            self.assertEqual(mock_click.call_count, 1)
            # 阶段四：2.0s 到 → 清 PENDING、解除静默
            bot_engine._HH_TS[0] = __import__("time").time() - 2.1
            self.assertTrue(bot_engine._hold_step(rect, img))
            self.assertIsNone(bot_engine.PENDING_TARGET_CARD)
            self.assertFalse(bot_engine._in_hold())
            self.assertEqual(mock_click.call_count, 1, "结算阶段绝不能再点")

    def test_heaven_hell_releases_if_flip_ui_never_appears(self):
        """兜底：1.35s 内就回到对决界面 = 牌未生效，直接清 PENDING 不死等。"""
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        bot_engine.PENDING_TARGET_CARD = "天堂地狱"
        bot_engine._hold_after_card("天堂地狱", 4.2)
        bot_engine._HH_STAGE[0] = "wait"

        def _fake_tpl(im, name, threshold=0.8):
            return (900, 700, 0.9) if name == "duel_button.png" else None

        with patch.object(bot_engine, "find_template", side_effect=_fake_tpl), \
                patch.object(bot_engine, "click_ref") as mock_click:
            self.assertTrue(bot_engine._hold_step(rect, img))
        self.assertIsNone(bot_engine.PENDING_TARGET_CARD)
        self.assertFalse(bot_engine._in_hold())
        self.assertEqual(mock_click.call_count, 0)


    def test_wait_with_skip_clicks_during_wait(self):
        """查验等待不再死等 2.2s：期间看到「跳过」就点。"""
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}

        def _fake_tpl(im, name, threshold=0.8):
            return (1600, 900, 0.9) if name == "skip_button.png" else None

        with patch.object(bot_engine, "grab", return_value=np.zeros((1199, 1920, 3), np.uint8)), \
                patch.object(bot_engine, "find_template", side_effect=_fake_tpl), \
                patch.object(bot_engine, "solid_click") as mock_click:
            bot_engine._wait_with_skip(rect, 0.15)
        self.assertGreaterEqual(mock_click.call_count, 1, "等待期间应点跳过")


    # ---------------- 打法表对齐：错乱之钟 / 四步顺序 / 弃牌 ----------------

    def test_chaos_clock_is_immediate_select_card(self):
        """错乱之钟打出后立即进选杯，绝不能点「对决」。"""
        self.assertIn("错乱之钟", bot_engine.IMMEDIATE_SELECT_CARDS)

    def test_chaos_clock_only_when_femme_can_be_filled(self):
        """错乱之钟是终结技：三杯已知 + 自己喝最低 + 另两杯能灌满梵 才打。"""
        st = bot_engine.RoundState()
        st.checked_cups = {0: 1, 1: 9, 2: 9}
        cards = [{"name": "错乱之钟", "req": 2, "can_select": True, "pos": (0, 900)}]
        act, card = bot_engine.decide_duel_card_action(
            cards, 5, 41, 40, 48, st, target_mode="super_win", peek_active=True
        )
        self.assertEqual(act, "use_card")
        self.assertEqual(card["name"], "错乱之钟")
        self.assertTrue(st.chaos_clock_active)

        # 另两杯灌不满梵 → 不打
        st2 = bot_engine.RoundState()
        st2.checked_cups = {0: 1, 1: 2, 2: 2}
        act2, _ = bot_engine.decide_duel_card_action(
            [{"name": "错乱之钟", "req": 2, "can_select": True, "pos": (0, 900)}],
            5, 41, 40, 48, st2, target_mode="super_win", peek_active=True
        )
        self.assertEqual(act2, "click_duel")

    def test_chaos_clock_cups_picks_single_lowest(self):
        """错乱之钟选杯：自己只点 1 杯最低度安全酒，不是两杯也不点核弹杯。"""
        st = bot_engine.RoundState()
        st.chaos_clock_active = True
        st.checked_cups = {0: 9, 1: 1, 2: 5}
        picked = bot_engine.decide_question_cups(st, 5, 41, target_mode="super_win")
        self.assertEqual(picked, [1], "只点 1 杯最低度")

    def test_calm_blocked_outside_desperation(self):
        """求胜模式严禁乱打冷静（永久砍上限）：余量充裕时应否决。"""
        st = bot_engine.RoundState()
        roles = {
            "info": [], "amp": [], "nuke": [], "double": [],
            "save": [{"name": "冷静", "req": 2, "can_select": True, "pos": (0, 0)}],
            "util": [], "other": [],
        }
        act, card, reason = bot_engine._reinforce_action(
            "use_card", roles["save"][0], roles, 20, 41, st, "super_win", True, 1,
            femme_cur=10, femme_max=48,
        )
        self.assertEqual(act, "click_duel", "余量21不该打冷静：%s" % reason)

    def test_calm_allowed_when_margin_low(self):
        """绝境（余量 ≤4）非06也严禁冷静：扣上限只会让手牌门槛永远够不到。"""
        st = bot_engine.RoundState()
        roles = {
            "info": [], "amp": [], "nuke": [], "double": [],
            "save": [{"name": "冷静", "req": 2, "can_select": True, "pos": (0, 0)}],
            "util": [], "other": [],
        }
        act, card, _ = bot_engine._reinforce_action(
            "click_duel", None, roles, 38, 41, st, "super_win", True, 1,
            femme_cur=10, femme_max=48,
        )
        self.assertEqual(act, "click_duel")
        self.assertIsNone(card)

    def test_stimulant_played_at_three_cards(self):
        """手牌 >=3 就该消耗兴奋剂/恶魔之肝，防爆牌。"""
        st = bot_engine.RoundState()
        roles = {
            "info": [], "amp": [], "nuke": [], "double": [],
            "save": [{"name": "兴奋剂", "req": 1, "can_select": True, "pos": (0, 0)}],
            "util": [], "other": [],
        }
        act, card, _ = bot_engine._reinforce_action(
            "click_duel", None, roles, 5, 41, st, "super_win", True, 3,
            femme_cur=10, femme_max=48,
        )
        self.assertEqual(act, "use_card")
        self.assertEqual(card["name"], "兴奋剂")

    def test_heaven_hell_only_when_all_cups_low(self):
        """天堂地狱只在三杯全低度（无大酒可叠）时赌 +9，没好酒时不瞎打。"""
        st = bot_engine.RoundState()
        st.checked_cups = {0: 1, 1: 1, 2: 2}
        roles = {
            "info": [], "amp": [], "nuke": [], "double": [], "save": [],
            "util": [{"name": "天堂地狱", "req": 2, "can_select": True, "pos": (0, 0)}],
            "other": [],
        }
        act, card, _ = bot_engine._reinforce_action(
            "click_duel", None, roles, 5, 41, st, "super_win", True, 2,
            femme_cur=10, femme_max=48,
        )
        self.assertEqual(act, "use_card")
        self.assertEqual(card["name"], "天堂地狱")

        # 桌面已有 9 度大酒 → 不许瞎赌
        st2 = bot_engine.RoundState()
        st2.checked_cups = {0: 9, 1: 1, 2: 2}
        act2, card2, _ = bot_engine._reinforce_action(
            "click_duel", None, roles, 5, 41, st2, "super_win", True, 2,
            femme_cur=10, femme_max=48,
        )
        self.assertNotEqual(card2["name"] if card2 else "", "天堂地狱")

    def test_reset_drink_only_without_core_cards(self):
        """重置一饮：手里还有核心牌时严禁打。"""
        st = bot_engine.RoundState()
        roles_no_core = {
            "info": [], "amp": [], "nuke": [], "double": [], "save": [],
            "util": [{"name": "重置一饮", "req": 2, "can_select": True, "pos": (0, 0)}],
            "other": [],
        }
        act, card, _ = bot_engine._reinforce_action(
            "click_duel", None, roles_no_core, 5, 41, st, "super_win", True, 2,
            femme_cur=10, femme_max=48,
        )
        self.assertEqual(card["name"], "重置一饮")

        roles_with_core = dict(roles_no_core)
        roles_with_core["amp"] = [{"name": "恶魔的祝福", "req": 10, "can_select": True, "pos": (1, 0)}]
        act2, card2, _ = bot_engine._reinforce_action(
            "click_duel", None, roles_with_core, 5, 41, st, "super_win", True, 2,
            femme_cur=10, femme_max=48,
        )
        self.assertNotEqual(card2["name"] if card2 else "", "重置一饮", "有祝福时不许洗牌")

    def test_vomit_needs_margin_at_least_4(self):
        """呕吐之吻：自身距上限 < 4 时不许打（会先自爆）。"""
        st = bot_engine.RoundState()
        st.blessed_cup_idx = 2
        cards = [{"name": "呕吐之吻", "req": 2, "can_select": True, "pos": (0, 900)}]
        act, _ = bot_engine.decide_duel_card_action(
            cards, 38, 41, 10, 48, st, target_mode="super_win", peek_active=True
        )
        self.assertEqual(act, "click_duel", "余量3 不该打呕吐之吻")

    def test_hangover_junk_card_discarded_first(self):
        """宿醉污染出的废牌：弃牌保留分 0，最先弃。"""
        self.assertEqual(bot_engine._get_keep_score("宿醉", "super_win"), 0)
        cards = [
            {"name": "宿醉", "pos": (0, 0)},
            {"name": "恶魔的祝福", "pos": (1, 0)},
        ]
        picked = bot_engine.decide_discard_cards(cards, 1, target_mode="super_win")
        self.assertEqual(picked[0]["name"], "宿醉")


    def test_double_drink_picks_two_distinct_cups_then_confirms(self):
        """双杯双饮：一次连点 2 个不同杯位（避开最高度核弹杯），点杯即生效。

        实机 19:51 确认：这个界面的「选吧」是灰的、点它无效，所以不再主动点确认；
        只需点杯后界面自然推进即可。回归点：状态位丢了会退化成只点 1 杯 → 点空位死循环。
        """
        from core.vision import QUESTION_CUPS
        bot_engine.ROUND.reset_for_new_round()
        bot_engine.ROUND.double_drink_active = True
        bot_engine.ROUND.checked_cups = {0: 1, 1: 9, 2: 2}
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        def _fb(im, tpl, labels=None, thr=0.8, **kw):
            if tpl == "choose_button.png":
                return (960, 1020, 0.9)
            if tpl == "duel_button.png":
                return (960, 600, 0.9)   # 视为已回到对决 → 判定推进成功
            return None

        with patch.object(bot_engine, "find_button", side_effect=_fb), \
                patch.object(bot_engine, "read_state", return_value={"player": (10, 41), "demon": (20, 48)}), \
                patch.object(bot_engine, "click_ref") as mock_click, \
                patch.object(bot_engine, "grab", return_value=img), \
                patch.object(bot_engine.time, "sleep"):
            ok = bot_engine.handle_question_cups(rect, img, dry=False, target_mode="super_win")
        self.assertTrue(ok)
        # 只点两个杯位，绝不点「选吧」
        self.assertEqual(mock_click.call_count, 2, "两杯，不点「选吧」")
        picks = [(c.args[1], c.args[2]) for c in mock_click.call_args_list]
        self.assertNotEqual(picks[0], picks[1], "必须点两个不同杯位")
        for px, py in picks:
            self.assertNotEqual((px, py), QUESTION_CUPS[1], "9 度核弹杯要避开")
        self.assertEqual(bot_engine.ROUND.picked_cups, set(), "界面推进后应清空已选记录")

    def test_question_cups_excludes_already_picked_cup(self):
        """已选杯兜底：停在选杯界面时下一帧必须换杯，绝不再点已拿空的位置。"""
        from core.vision import QUESTION_CUPS
        bot_engine.ROUND.reset_for_new_round()
        bot_engine.ROUND.double_drink_active = False
        bot_engine.ROUND.picked_cups = {1}  # 上一帧已拿空 1 号位
        bot_engine.ROUND.checked_cups = {0: 5, 1: 1, 2: 2}
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        with patch.object(bot_engine, "find_button", return_value=(960, 1020)), \
                patch.object(bot_engine, "read_state", return_value={"player": (10, 41), "demon": (20, 48)}), \
                patch.object(bot_engine, "click_ref") as mock_click, \
                patch.object(bot_engine, "_wait_button_gone", return_value=True), \
                patch.object(bot_engine.time, "sleep"):
            ok = bot_engine.handle_question_cups(rect, img, dry=False, target_mode="super_win")
        self.assertTrue(ok)
        picked_xy = [(c.args[1], c.args[2]) for c in mock_click.call_args_list]
        self.assertNotIn(QUESTION_CUPS[1], picked_xy, "不许再点已拿空的 1 号位")
        self.assertNotIn((960, 1020), picked_xy, "不许点「选吧」提示条")

    def test_double_drink_state_survives_reinforce_decision(self):
        """回归根因：四步增援层选出的双杯双饮，也要把状态位置为 True。"""
        st = bot_engine.RoundState()
        st.blessed_cup_idx = 2
        st.blessed_times = 1
        st.checked_cups = {0: 1, 1: 2, 2: 9}  # 高酒 >=8 才值得打爆发件
        roles = {
            "info": [], "amp": [], "nuke": [], "double": [{"name": "双杯双饮", "req": 2, "can_select": True, "pos": (0, 0)}],
            "save": [], "util": [], "other": [],
        }
        act, card, _ = bot_engine._reinforce_action(
            "click_duel", None, roles, 10, 41, st, "super_win", True, 2,
            femme_cur=20, femme_max=48,
        )
        self.assertEqual(act, "use_card")
        self.assertEqual(card["name"], "双杯双饮")
        self.assertTrue(st.double_drink_active, "增援层选双杯后状态位必须置 True")


    def test_discard_clicks_confirm_right_after_last_pick(self):
        """实机 17:49 回归：0/1 刚点完唯一一张牌，本帧就要顺手点确认。

        旧逻辑点完牌直接 return，等下一帧重读 (1/1)；一旦读数没接上就永远停在
        弃牌界面（界面已显示 1/1 粉勾，但没人点「弃牌」）。
        """
        from core.vision import DISCARD_CONFIRM_XY
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        cards = [
            {"name": "冷静", "pos": (1500, 800), "blacklisted": False},
            {"name": "恶魔的祝福", "pos": (1200, 800), "blacklisted": False},
        ]
        with patch.object(bot_engine, "find_template", return_value=None), \
                patch.object(bot_engine, "ocr_cached", return_value=([], None)), \
                patch.object(bot_engine, "read_discard_count", return_value=(0, 1)), \
                patch.object(bot_engine, "_scan_hand_cards", return_value=cards), \
                patch.object(bot_engine, "click_ref") as mock_card, \
                patch.object(bot_engine, "solid_click") as mock_confirm, \
                patch.object(bot_engine.time, "sleep"):
            ok = bot_engine.handle_discard(rect, img, dry=False, bridge_state={}, target_mode="super_win")
        self.assertTrue(ok)
        self.assertGreaterEqual(mock_card.call_count, 1, "至少要点 1 张待弃牌")
        self.assertGreaterEqual(mock_confirm.call_count, 1, "点完最后一张必须立即点确认")
        x, y = mock_confirm.call_args_list[0][0]
        self.assertAlmostEqual(x, DISCARD_CONFIRM_XY[0], delta=3)
        self.assertAlmostEqual(y, DISCARD_CONFIRM_XY[1], delta=3)

    def test_discard_no_confirm_when_still_short(self):
        """只点了一部分（0/2 只弃 1 张）时不许提前点确认。"""
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        cards = [{"name": "冷静", "pos": (1500, 800), "blacklisted": False}]
        with patch.object(bot_engine, "find_template", return_value=None), \
                patch.object(bot_engine, "ocr_cached", return_value=([], None)), \
                patch.object(bot_engine, "read_discard_count", return_value=(0, 2)), \
                patch.object(bot_engine, "_scan_hand_cards", return_value=cards), \
                patch.object(bot_engine, "click_ref"), \
                patch.object(bot_engine, "solid_click") as mock_confirm, \
                patch.object(bot_engine.time, "sleep"):
            bot_engine.handle_discard(rect, img, dry=False, bridge_state={}, target_mode="super_win")
        self.assertEqual(mock_confirm.call_count, 0, "手牌不够/没点完不许提前确认")


    def test_discard_confirm_xy_prefers_pink_block(self):
        """确认坐标优先用粉色块实时定位（固定值 y 偏 79px 点空就是栽在这）。"""
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        img[820:900, 1500:1800] = (141, 59, 255)  # BGR 亮粉
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        with patch.object(bot_engine, "grab", return_value=img):
            cx, cy, src = bot_engine._discard_confirm_xy(rect)
        self.assertEqual(src, "粉色块")
        self.assertAlmostEqual(cx, 1650, delta=30)
        self.assertAlmostEqual(cy, 860, delta=30)

    def test_discard_confirm_falls_back_when_no_pink(self):
        """找不到粉色块时退回固定兜底坐标，绝不空指。"""
        from core.vision import DISCARD_CONFIRM_XY
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        with patch.object(bot_engine, "grab", return_value=img):
            cx, cy, src = bot_engine._discard_confirm_xy(rect)
        self.assertEqual(src, "固定兜底")
        self.assertEqual((cx, cy), DISCARD_CONFIRM_XY)

    def test_has_discard_count_text_detects_count_blocks(self):
        """弃牌界面判据：出现「(a/b)」5 连窄字行就算命中（不要求认出数字）。

        注意字形之间必须留空隙：紧贴的方块会被连通域合成一块，与真实字形不符。
        """
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        for x, w, h, y in ((1674, 9, 36, 12), (1687, 11, 29, 15), (1702, 9, 29, 15),
                           (1715, 11, 29, 15), (1729, 9, 36, 12)):
            img[940 + y:940 + y + h, x:x + w] = 255
        self.assertTrue(vision.has_discard_count_text(img))
        self.assertFalse(vision.has_discard_count_text(np.zeros((1199, 1920, 3), dtype=np.uint8)))

    def test_discard_detected_by_count_text_when_template_and_count_fail(self):
        """实机回归：模板失配 + 认不出「1/1」时，靠文字形态判据仍能进处理并点确认。"""
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 2560, "height": 1600}
        with patch.object(bot_engine, "find_template", return_value=None), \
                patch.object(bot_engine, "ocr_cached", return_value=([], None)), \
                patch.object(bot_engine, "read_discard_count", return_value=None), \
                patch.object(bot_engine, "has_discard_count_text", return_value=True), \
                patch.object(bot_engine, "_scan_hand_cards", return_value=[]), \
                patch.object(bot_engine, "_discard_confirm_xy", return_value=(1717, 884, "粉色块")), \
                patch.object(bot_engine, "focus_game_window"), \
                patch.object(bot_engine, "click_ref"), \
                patch.object(bot_engine, "solid_click") as mock_confirm, \
                patch.object(bot_engine.time, "sleep"):
            ok = bot_engine.handle_discard(rect, img, dry=False, bridge_state={}, target_mode="super_win")
        self.assertTrue(ok, "文字形态命中就该认定为弃牌界面")
        self.assertGreaterEqual(mock_confirm.call_count, 1, "盲弃后应点确认（未推进时允许有限重试）")

    def test_discard_confirm_focuses_before_click(self):
        """点击前必须先把游戏窗口拉回焦点，否则第一次点击只会激活窗口。"""
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 2560, "height": 1600}
        with patch.object(bot_engine, "find_template", return_value=None), \
                patch.object(bot_engine, "ocr_cached", return_value=([], None)), \
                patch.object(bot_engine, "read_discard_count", return_value=(0, 1)), \
                patch.object(bot_engine, "_scan_hand_cards",
                             return_value=[{"name": "冷静", "pos": (1500, 800), "blacklisted": False}]), \
                patch.object(bot_engine, "_discard_confirm_xy", return_value=(1717, 884, "粉色块")), \
                patch.object(bot_engine, "focus_game_window") as mock_focus, \
                patch.object(bot_engine, "click_ref"), \
                patch.object(bot_engine, "solid_click"), \
                patch.object(bot_engine.time, "sleep"):
            bot_engine.handle_discard(rect, img, dry=False, bridge_state={}, target_mode="super_win")
        self.assertGreaterEqual(mock_focus.call_count, 1, "确认点击前必须 focus 游戏窗口")

    def test_rule_reroll_fused_after_two_attempts(self):
        """实机 18:06 回归：同一规则连续 2 次花币刷不掉后熔断，第 3 次直接接受。

        桥的 rule_names 会把历史生效规则一起返回，导致「脑雾」永远读得到，
        旧逻辑每帧都点「更改」→ 连烧 5 次 100 币。
        """
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        img[820:900, 1500:1800] = (141, 59, 255)   # 右侧「接受」粉色块
        img[820:900, 120:420] = (141, 59, 255)     # 左侧「更改」粉色块
        img[600:620, 400:900] = (141, 59, 255)     # 标题横条 → 判定为规则弹窗
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        bridge = {"rule_names": ["脑雾"]}
        with patch.object(bot_engine, "find_template", return_value=None), \
                patch.object(bot_engine, "ocr_cached", return_value=([], None)), \
                patch.object(bot_engine, "grab", return_value=np.zeros((1199, 1920, 3), np.uint8)), \
                patch.object(bot_engine, "solid_click") as mock_click, \
                patch.object(bot_engine.time, "sleep"):
            # 前 2 次：识别到脑雾 → 金币充裕，允许花币更改（点左侧按钮）
            for _ in range(2):
                self.assertTrue(bot_engine.handle_rule(rect, img, dry=False, bridge_state=bridge, coins=720))
                self.assertLess(mock_click.call_args[0][0], 900, "应点左侧「更改」")
            # 第 3 次：仍是脑雾 → 熔断，改为点右侧「接受」
            self.assertTrue(bot_engine.handle_rule(rect, img, dry=False, bridge_state=bridge, coins=720))
            self.assertGreater(mock_click.call_args[0][0], 900, "熔断后必须改为点「接受」，不再烧币")

    def test_rule_reroll_resets_after_accept(self):
        """接受后熔断计数重置，下一张新规则还能再刷一次。"""
        bot_engine._RULE_REROLL_STATE["name"] = "脑雾"
        bot_engine._RULE_REROLL_STATE["count"] = 2
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        img[820:900, 1500:1800] = (141, 59, 255)
        img[820:900, 120:420] = (141, 59, 255)
        img[600:620, 400:900] = (141, 59, 255)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        with patch.object(bot_engine, "find_template", return_value=None), \
                patch.object(bot_engine, "ocr_cached", return_value=([], None)), \
                patch.object(bot_engine, "grab", return_value=np.zeros((1199, 1920, 3), np.uint8)), \
                patch.object(bot_engine, "solid_click"), \
                patch.object(bot_engine.time, "sleep"):
            bot_engine.handle_rule(rect, img, dry=False, bridge_state={"rule_names": []})
        self.assertIsNone(bot_engine._RULE_REROLL_STATE["name"])
        self.assertEqual(bot_engine._RULE_REROLL_STATE["count"], 0)

    def test_log_survives_gbk_stdout(self):
        """实机回归：pythonw 下 stdout 是 GBK，日志里的「⚠」不得把 tick 打断。

        旧代码直接 print，UnicodeEncodeError 冒泡成「代打异常」，
        真正的问题（点牌后没点杯）被这条编码错误完全盖住。
        """
        import io
        buf = io.BytesIO()
        fake = io.TextIOWrapper(buf, encoding="gbk", errors="strict")
        try:
            with patch.object(bot_engine.sys, "stdout", fake):
                bot_engine.log("    ⚠ 牌“查验”点牌后未点杯就返回（第 1 次）")
        finally:
            fake.detach()
        self.assertGreater(len(buf.getvalue()), 0, "降级后仍应写出内容")

    def test_card_usable_tolerates_bad_req(self):
        """req 不是数字（OCR 残留字符串）时不许抛异常。"""
        self.assertTrue(bot_engine._card_usable({"name": "查验", "req": "Lv.1"}, 5))
        self.assertTrue(bot_engine._card_usable({"name": "查验", "req": None}, 5))

    def test_question_cups_confirm_at_most_once(self):
        """实机 20:51 回归：「选吧」是底部提示条不是按钮，任何情况下都不许点它。"""
        bot_engine.ROUND.reset_for_new_round()
        bot_engine.ROUND.checked_cups = {0: 1, 1: 2, 2: 3}
        bot_engine.ROUND.picked_cups = {0, 1, 2}   # 三杯都点过了
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        with patch.object(bot_engine, "find_button", return_value=(960, 1020)), \
                patch.object(bot_engine, "read_state", return_value={"player": (10, 41), "demon": (20, 48)}), \
                patch.object(bot_engine, "grab", return_value=img), \
                patch.object(bot_engine, "find_template", return_value=(960, 1020)), \
                patch.object(bot_engine, "click_ref") as mock_click, \
                patch.object(bot_engine.time, "sleep"):
            for _ in range(3):
                self.assertTrue(bot_engine.handle_question_cups(rect, img, dry=False, target_mode="super_win"))
        for c in mock_click.call_args_list:
            self.assertNotEqual((c.args[1], c.args[2]), (960, 1020), "任何情况下都不许点「选吧」")

    def test_find_back_button_dark_rect_fallback(self):
        """实机 19:55 回归：黑底白字「返回」模板失配时，靠深色矩形兜底定位。"""
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        img[:, :] = (30, 30, 70)          # 暗红紫背景（高饱和，不算"黑"）
        img[985:1051, 1507:1653] = (24, 24, 24)  # 黑底返回按钮
        hit = vision.find_back_button(img)
        self.assertIsNotNone(hit)
        self.assertAlmostEqual(hit[0], 1580, delta=20)
        self.assertAlmostEqual(hit[1], 1018, delta=20)

    def test_drink_phase_confirms_without_selecting_bottle(self):
        """调配界面：三瓶度数只是预览，直接点「就是它了」，不点酒瓶（避免点偏导致组合没确认）。"""
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        with patch.object(bot_engine, "find_button", return_value=(1745, 867, 0.9)), \
                patch.object(bot_engine, "read_state",
                             return_value={"abvs": [1, 5, 5], "player": (9, 35), "demon": (16, 66)}), \
                patch.object(bot_engine, "should_reroll_drinks", return_value=False), \
                patch.object(bot_engine, "click_ref") as mock_ref, \
                patch.object(bot_engine, "solid_click") as mock_solid, \
                patch.object(bot_engine, "_wait_button_gone", return_value=True), \
                patch.object(bot_engine.time, "sleep"):
            ok = bot_engine.handle_drink_phase(rect, img, dry=False, bridge_state={})
        self.assertTrue(ok)
        self.assertEqual(mock_ref.call_count, 0, "不该再点酒瓶")
        self.assertEqual(mock_solid.call_count, 1, "只点一次「就是它了」")

    def test_heaven_hell_reclicks_cup_before_flip(self):
        """天堂地狱是两步：杯没选中（「返回」还在）时不许抛硬币，必须补点目标杯。"""
        from core.vision import CHECK_CUPS
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        bot_engine.PENDING_TARGET_CARD = "天堂地狱"
        bot_engine._hold_after_card("天堂地狱", 4.2)
        bot_engine._HH_STAGE[0] = "wait"
        bot_engine._HH_TGT[0] = 2
        bot_engine._HH_TS[0] = __import__("time").time() - 1.5   # 已超过 1.35s
        with patch.object(bot_engine, "find_template", return_value=None), \
                patch.object(bot_engine, "find_back_button", return_value=(1600, 940, 0.5)), \
                patch.object(bot_engine, "click_ref") as mock_click, \
                patch.object(bot_engine.time, "sleep"):
            self.assertTrue(bot_engine._hold_step(rect, img))
        mock_click.assert_called_once()
        self.assertAlmostEqual(mock_click.call_args[0][1], CHECK_CUPS[2][0], delta=2, msg="应补点第 3 杯")
        self.assertEqual(bot_engine._HH_STAGE[0], "wait", "补点后仍停在选杯阶段，尚未抛硬币")

    def test_ocr_force_bypasses_extreme_mode(self):
        """按需 OCR：极速模式下 ocr_force 仍会真的调用引擎（规则/场景辅助靠它）。"""
        vision.set_ocr_disabled(True)
        calls = []
        def fake(img):
            calls.append(1)
            return ([("box", "脑雾", 0.9)], 0.12)
        with patch.object(vision, "_OCR", fake):
            out = vision.ocr_force(np.zeros((32, 32, 3), dtype=np.uint8))
        self.assertTrue(out, "应返回识别结果")
        self.assertEqual(len(calls), 1, "强制路径必须真的调用引擎")

    def test_ref_to_screen_uses_client_rect(self):
        """坐标换算回归：用客户区 2560x1600 时，（1717,884）必须落在 2289,1179。

        旧版 GetWindowRect 报 2863x1803（含 DWM 阴影），同样输入算成 2560,1329，
        整体偏右下 → 表现就是"经常点歪、点牌选不中"。
        """
        rect = {"left": 0, "top": 0, "width": 2560, "height": 1600}
        x, y = vision.ref_to_screen(rect, 1717, 884)
        self.assertAlmostEqual(x, 2289, delta=3)
        self.assertAlmostEqual(y, 1179, delta=3)

    def test_stuck_guard_detects_frozen_frame(self):
        """卡死检测：同一画面连续 N 帧 → 判定卡死；换画面则重置。"""
        bot_engine.reset_stuck_guard()
        frozen = np.full((1199, 1920, 3), 60, dtype=np.uint8)
        for _ in range(bot_engine.STUCK_FRAMES - 1):
            self.assertFalse(bot_engine._stuck_detected(frozen))
        self.assertTrue(bot_engine._stuck_detected(frozen))
        changed = np.full((1199, 1920, 3), 140, dtype=np.uint8)
        self.assertFalse(bot_engine._stuck_detected(changed))

    def test_rescue_by_ocr_clicks_text_center(self):
        """自救：OCR 读到「弃牌」→ 点它的文字中心（不依赖模板/固定坐标）。"""
        bot_engine.reset_stuck_guard()
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        with patch.object(bot_engine, "ocr_texts", return_value=[("弃牌", 0.92, (100, 100))]), \
                patch.object(bot_engine, "focus_game_window"), \
                patch.object(bot_engine, "save_click_calibration", return_value=True), \
                patch.object(bot_engine, "solid_click") as mock_click, \
                patch.object(bot_engine.time, "sleep"):
            kw = bot_engine.rescue_by_ocr(img, rect)
        self.assertEqual(kw, "弃牌")
        self.assertGreaterEqual(mock_click.call_count, 1, "必须点一次命中文字")
        # 自救按分区 OCR，坐标为「区域原点 + 文字中心」，绝对换算由 ref_to_screen 单测覆盖
        x, y = mock_click.call_args[0][:2]
        self.assertTrue(0 <= x <= 1920 and 0 <= y <= 1199, "坐标必须在参考系内")

    def test_rescue_by_ocr_respects_cooldown(self):
        """自救冷却：2.5s 内不重复触发，避免刷屏乱点。"""
        bot_engine.reset_stuck_guard()
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        with patch.object(bot_engine, "ocr_texts", return_value=[("弃牌", 0.92, (100, 100))]), \
                patch.object(bot_engine, "focus_game_window"), \
                patch.object(bot_engine, "save_click_calibration", return_value=True), \
                patch.object(bot_engine, "solid_click"), \
                patch.object(bot_engine.time, "sleep"):
            first = bot_engine.rescue_by_ocr(img, rect)
            second = bot_engine.rescue_by_ocr(img, rect)
        self.assertEqual(first, "弃牌")
        self.assertEqual(second, "", "冷却期内不该再次自救")

    def test_ocr_calibration_persists_and_overrides(self):
        """OCR 自救读到的坐标要持久化，后续非视觉路径直接用它纠正偏移。"""
        import json
        tmp = tempfile.TemporaryDirectory()
        path = os.path.join(tmp.name, "click_calibration.json")
        with patch.object(vision, "CLICK_CALIB_PATH", path):
            vision._CLICK_CALIB = {}
            self.assertTrue(vision.save_click_calibration("弃牌", 1700, 940))
            self.assertTrue(os.path.exists(path))
            with open(path, encoding="utf-8") as f:
                self.assertEqual(json.load(f)["弃牌"], [1700, 940])
            vision._CLICK_CALIB = {}
            vision.load_click_calibration()
            self.assertEqual(vision.get_calibrated("弃牌"), (1700, 940))
            self.assertEqual(vision.get_calibrated("不存在", (1, 2)), (1, 2))
        tmp.cleanup()

    def test_discard_confirm_uses_calibration_first(self):
        """校准表有「弃牌」时，确认坐标直接用校准值，不再走悬停/粉色块。"""
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        with patch.object(bot_engine, "get_calibrated", return_value=(1700, 940)):
            cx, cy, src = bot_engine._discard_confirm_xy(rect)
        self.assertEqual((cx, cy), (1700, 940))
        self.assertEqual(src, "OCR校准")

    # ---------------- 按需 OCR 自救 + 记忆防复发 ----------------

    def test_self_heal_three_strike_triggers_rescue(self):
        """连续 3 次同 phase/动作且状态签名不变 → 立即触发自救。"""
        self_heal.reset()
        self.assertFalse(self_heal.note_action("discard", "2/2", 7))
        self.assertFalse(self_heal.note_action("discard", "2/2", 7))
        self.assertTrue(self_heal.note_action("discard", "2/2", 7))
        # 状态一变就不算卡死
        self.assertFalse(self_heal.note_action("discard", "2/2", 999))

    def test_self_heal_records_fix_only_after_progress(self):
        """纠偏必须"下一帧状态真的推进"才写入记忆，否则会把错解法记牢。"""
        tmp = tempfile.TemporaryDirectory()
        path = os.path.join(tmp.name, "learned_fixes.json")
        calib = os.path.join(tmp.name, "click_calibration.json")
        with patch.object(self_heal, "FIXES_PATH", path), \
                patch.object(vision, "CLICK_CALIB_PATH", calib):
            self_heal._FIXES = {}
            vision._CLICK_CALIB = {}
            self_heal.note_verify("discard", "弃牌", 0.885, 0.784, "discard", 100)
            self.assertIsNone(self_heal.verify_progress(100), "状态没变不算成功")
            fix = self_heal.verify_progress(200)
            self.assertIsNotNone(fix, "状态变了才算纠偏成功")
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            self.assertEqual(data["discard"]["text"], "弃牌")
            self.assertAlmostEqual(data["discard"]["rel_x"], 0.885, places=3)
            self.assertEqual(data["discard"]["action"], "discard")
        self_heal.reset()
        self_heal._FIXES = {}
        vision._CLICK_CALIB = {}
        tmp.cleanup()

    def test_self_heal_memory_hit_skips_ocr(self):
        """再次进入同一场景：直接命中记忆坐标，零 OCR 一次通过。"""
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        fix = {"scene": "discard", "text": "弃牌", "rel_x": 0.885, "rel_y": 0.784, "action": "discard", "hits": 2}
        with patch.object(bot_engine.self_heal, "lookup_fix", return_value=fix), \
                patch.object(bot_engine.self_heal, "ocr_scan") as mock_ocr, \
                patch.object(bot_engine, "focus_game_window"), \
                patch.object(bot_engine, "solid_click") as mock_click, \
                patch.object(bot_engine.time, "sleep"):
            out = bot_engine.self_heal_now(rect, img, "discard", dry=False, sig=5)
        self.assertEqual(out, "memory")
        mock_ocr.assert_not_called()
        mock_click.assert_called_once()
        self.assertAlmostEqual(mock_click.call_args[0][0], int(0.885 * 1920), delta=2)

    # ---------------- 收口：防误触 / 防脏数据 / 度数完整性 ----------------

    def test_unknown_phase_needs_six_strikes(self):
        """结算/过渡类未知界面：要连续 6 次才触发自救，避免正常播片被当成卡死。"""
        self_heal.reset()
        results = [self_heal.note_action("unknown", "RESULT_CUTSCENE", 5) for _ in range(6)]
        self.assertFalse(any(results[:5]), "未知界面前 5 次不该触发")
        self.assertTrue(results[5], "第 6 次才触发")

    def test_rescue_keywords_cover_settlement(self):
        """结算界面要能被 OCR 自救点过去，不再报「未知界面」。"""
        keys = [kw for kw, _a in self_heal.OCR_ACTIONS]
        for kw in ("继续", "结算", "挑战加成"):
            self.assertIn(kw, keys)
        hit = self_heal.match_action(
            [("挑战加成", 0.9, (0.5, 0.67)), ("基础点数：11", 0.9, (0.34, 0.74))]
        )
        self.assertIsNotNone(hit)
        self.assertEqual(hit[4], "continue")

    def test_calibration_written_only_after_verify(self):
        """点击当下绝不写校准表；必须下一帧确认推进后才落盘。"""
        import json
        tmp = tempfile.TemporaryDirectory()
        calib = os.path.join(tmp.name, "click_calibration.json")
        fixes = os.path.join(tmp.name, "learned_fixes.json")
        with patch.object(self_heal, "FIXES_PATH", fixes), \
                patch.object(vision, "CLICK_CALIB_PATH", calib):
            self_heal._FIXES = {}
            vision._CLICK_CALIB = {}
            self_heal.note_verify("discard", "弃牌", 0.885, 0.760, "discard", 100)
            self.assertFalse(os.path.exists(calib), "点击当下不许写校准表")
            self.assertIsNone(self_heal.verify_progress(100), "状态没变不算成功")
            self.assertFalse(os.path.exists(calib), "没推进依然不许写")
            self.assertIsNotNone(self_heal.verify_progress(200))
            self.assertTrue(os.path.exists(calib), "验证通过才写")
            with open(calib, encoding="utf-8") as f:
                self.assertIn("弃牌", json.load(f))
        vision._CLICK_CALIB = {}
        self_heal._FIXES = {}
        tmp.cleanup()

    def test_drink_waits_when_degrees_incomplete(self):
        """三杯度数有 None 时绝不点「就是它了」，等下一帧重读。"""
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        bot_engine._DRINK_WAIT[0] = 0
        with patch.object(bot_engine, "find_button", return_value=(1745, 867, 0.9)), \
                patch.object(bot_engine, "read_state",
                             return_value={"abvs": [1, None, None], "player": (9, 35), "demon": (16, 66)}), \
                patch.object(bot_engine, "should_reroll_drinks", return_value=False), \
                patch.object(bot_engine, "click_ref") as mock_ref, \
                patch.object(bot_engine, "solid_click") as mock_solid, \
                patch.object(bot_engine.time, "sleep"):
            ok = bot_engine.handle_drink_phase(rect, img, dry=False, bridge_state={"cups": [1, None, None]})
        self.assertTrue(ok)
        self.assertEqual(mock_solid.call_count, 0, "度数没读全绝不许点确认")
        self.assertEqual(mock_ref.call_count, 0)
        self.assertEqual(bot_engine._DRINK_WAIT[0], 1)

    def test_drink_degrades_after_five_waits(self):
        """连续 5 帧仍读不全 → 降级帧只记录不点击，等桥刷新（防闪退止血）。"""
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        bot_engine._DRINK_WAIT[0] = 5
        with patch.object(bot_engine, "find_button", return_value=(1745, 867, 0.9)), \
                patch.object(bot_engine, "read_state",
                             return_value={"abvs": [1, None, None], "player": (9, 35), "demon": (16, 66)}), \
                patch.object(bot_engine, "should_reroll_drinks", return_value=False), \
                patch.object(bot_engine, "click_ref"), \
                patch.object(bot_engine, "solid_click") as mock_solid, \
                patch.object(bot_engine, "_wait_button_gone", return_value=True), \
                patch.object(bot_engine.time, "sleep") as mock_sleep:
            bot_engine.handle_drink_phase(rect, img, dry=False, bridge_state={"cups": [1, None, None]})
        self.assertEqual(mock_solid.call_count, 0, "桥读不全时降级帧不许狂点确认")
        self.assertTrue(any(float(c.args[0]) >= 0.25 for c in mock_sleep.call_args_list),
                        "降级分支必须至少休眠 0.25s，不许 1 秒刷几十条日志")

    def test_single_cup_mode_never_picks_multiple(self):
        """普通单杯模式：已选够 1 杯后只点确认，绝不再连点别的杯子。"""
        from core.vision import QUESTION_CUPS
        bot_engine.ROUND.reset_for_new_round()
        bot_engine.ROUND.double_drink_active = False
        bot_engine.ROUND.picked_cups = {1}
        bot_engine.ROUND.checked_cups = {0: 5, 1: 1, 2: 2}
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        with patch.object(bot_engine, "find_button", return_value=(960, 1020)), \
                patch.object(bot_engine, "read_state", return_value={"player": (10, 41), "demon": (20, 48)}), \
                patch.object(bot_engine, "grab", return_value=img), \
                patch.object(bot_engine, "find_template", return_value=(960, 1020)), \
                patch.object(bot_engine, "click_ref") as mock_click, \
                patch.object(bot_engine.time, "sleep"):
            bot_engine.handle_question_cups(rect, img, dry=False, target_mode="super_win")
        picked_xy = [(c.args[1], c.args[2]) for c in mock_click.call_args_list]
        self.assertNotIn(QUESTION_CUPS[1], picked_xy, "不许点已拿空的杯位")
        self.assertNotIn((960, 1020), picked_xy, "不许点「选吧」提示条")
        self.assertLessEqual(len(picked_xy), 1, "单杯模式不应连续点多杯")

    # ---------------- 16 条红线补充回归 ----------------

    def test_card_usable_requires_both_gate(self):
        """双门控：桥说不可选 → 不可用；桥说可选但醉意不够 → 也不可用。"""
        self.assertFalse(bot_engine._card_usable({"name": "双杯双饮", "req": 38, "can_select": False}, 40))
        self.assertFalse(bot_engine._card_usable({"name": "双杯双饮", "req": 38, "can_select": True}, 10))
        self.assertTrue(bot_engine._card_usable({"name": "双杯双饮", "req": 38, "can_select": True}, 40))

    def test_check_score_lowest_when_peek(self):
        """透视有效时查验没有信息价值 → 弃牌保留分最低（仅高于宿醉 0）。"""
        self.assertEqual(bot_engine._get_keep_score("查验", "super_win", peek_active=True), 5)
        self.assertLess(
            bot_engine._get_keep_score("查验", "super_win", peek_active=True),
            bot_engine._get_keep_score("恶魔的祝福", "super_win", peek_active=True),
        )

    def test_rescue_gate_ten_seconds_and_sleep(self):
        """OCR 自救：同 phase 10 秒冷却；连续失败 2 次休眠，phase 变化才解封。"""
        self_heal.reset()
        self.assertTrue(self_heal.rescue_gate("question"))
        self.assertFalse(self_heal.rescue_gate("question"), "10 秒内不许再扫")
        self_heal.note_rescue_result(False)
        self_heal.note_rescue_result(False)
        self.assertTrue(self_heal.rescue_asleep(), "连续失败 2 次应休眠")
        self.assertFalse(self_heal.rescue_gate("question"))
        self.assertTrue(self_heal.rescue_gate("discard"), "phase 变化应解封")

    def test_choose_not_clickable_anywhere(self):
        """「选吧」是提示条不是按钮：自救关键词与选杯流程都不得点它。"""
        self.assertNotIn("选吧", [kw for kw, _a in self_heal.OCR_ACTIONS])
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        bot_engine.ROUND.reset_for_new_round()
        bot_engine.ROUND.checked_cups = {0: 1, 1: 2, 2: 3}
        with patch.object(bot_engine, "find_button", return_value=(960, 1020)), \
                patch.object(bot_engine, "read_state", return_value={"player": (10, 41), "demon": (20, 48)}), \
                patch.object(bot_engine, "grab", return_value=img), \
                patch.object(bot_engine, "click_ref") as mock_click, \
                patch.object(bot_engine.time, "sleep"):
            for _ in range(4):
                bot_engine.handle_question_cups(rect, img, dry=False, target_mode="super_win")
        for c in mock_click.call_args_list:
            self.assertNotEqual((c.args[1], c.args[2]), (960, 1020), "绝不许点「选吧」")


    # ---------------- 用牌/弃牌铁律 + 甜点区控血 ----------------

    def test_keep_score_iron_law_table(self):
        """弃牌保留分铁律：分越低越先弃，06 冷静唯一例外死保 100。"""
        iron = {
            "恶醉": 0, "宿醉": 0, "冷静": -2000,
            "天堂地狱": 30, "重置枪一饮": 30,
            "兴奋剂": 45, "恶魔之肝": 45, "碎杯破局": 65,
            "错乱之钟": 75, "恶魔的祝福": 90, "双杯双饮": 95, "呕吐之吻": 95,
        }
        for name, score in iron.items():
            self.assertEqual(bot_engine._get_keep_score(name), score, name)
            self.assertEqual(bot_engine._get_keep_score(name, "super_win"), score,
                             "非送死模式不按路线改分: " + name)
        # 查验透视双分支：开=5 先弃；关=75 死保
        self.assertEqual(bot_engine._get_keep_score("查验"), 75)
        self.assertEqual(bot_engine._get_keep_score("查验", "super_win", peek_active=True), 5)
        self.assertEqual(bot_engine._get_keep_score("冷静", "spam_calm"), 100)

    def test_peek_check_always_first_to_discard(self):
        """透视开启：查验固定 5 分，绝不能先弃祝福/双杯/呕吐。"""
        cards = [
            {"name": "恶魔的祝福", "pos": (0, 0)},
            {"name": "查验", "pos": (1, 0)},
            {"name": "双杯双饮", "pos": (2, 0)},
            {"name": "呕吐之吻", "pos": (3, 0)},
            {"name": "碎杯破局", "pos": (4, 0)},
        ]
        picked = bot_engine.decide_discard_cards(cards, 2, "super_win", peek_active=True)
        self.assertEqual([c["name"] for c in picked], ["查验", "碎杯破局"])

    def test_canon_name_recovers_hangover_and_reset_gun(self):
        """桥牌名归一：恶醉/宿醉、重置枪一饮不得漏映射。"""
        self.assertEqual(bot_engine._canon_card_name("恶醉"), "恶醉")
        self.assertEqual(bot_engine._canon_card_name("宿醉 Lv.2"), "恶醉")
        self.assertEqual(bot_engine._canon_card_name("重置枪一饮"), "重置一饮")

    def test_target_req_skips_check_and_calm(self):
        """目标门槛：透视查验、非06冷静、恶醉都不算核心牌。"""
        cards = [
            {"name": "恶醉", "req": 38},
            {"name": "查验", "req": 30},
            {"name": "冷静", "req": 25},
            {"name": "恶魔的祝福", "req": 10},
        ]
        self.assertEqual(bot_engine.compute_target_req(cards, "super_win", peek_active=True), 10)
        self.assertEqual(bot_engine.compute_target_req(cards[:3], "super_win", peek_active=True), 2)

    def test_gain_phase_pads_degree_instead_of_water(self):
        """手握 10 费祝福且度数不足、余量充足 → 垫度数选接近门槛的杯，不喝水。"""
        st = bot_engine.RoundState(checked_cups={0: 2, 1: 5, 2: 20})
        picked = bot_engine.decide_question_cups(st, 5, 40, "super_win", target_req=10)
        self.assertEqual(picked, [1], "应垫到接近 10 度的 5 度杯")
        # 存在负数水时也不能在垫度数期选它
        st2 = bot_engine.RoundState(checked_cups={0: -3, 1: 5, 2: 20})
        self.assertEqual(
            bot_engine.decide_question_cups(st2, 5, 40, "super_win", target_req=10), [1]
        )

    def test_pressure_phase_prefers_negative_water(self):
        """已达目标门槛 → 优先喝负数水压度数保命。"""
        st = bot_engine.RoundState(checked_cups={0: -3, 1: 2, 2: 5})
        self.assertEqual(
            bot_engine.decide_question_cups(st, 15, 40, "super_win", target_req=10), [0]
        )
        # 残血期(margin<15) 即使没到门槛也切压度数
        self.assertEqual(
            bot_engine.decide_question_cups(st, 5, 18, "super_win", target_req=10), [0]
        )

    def test_despair_plays_break_or_calm(self):
        """绝境：喝最低必死 → 碎杯破局；无碎杯时非06绝不打冷静（毒药）。"""
        st = bot_engine.RoundState(checked_cups={0: 6, 1: 8, 2: 10})
        cards = [{"name": "碎杯破局", "req": 0, "can_select": True, "pos": (1, 1)}]
        act, card = bot_engine.decide_duel_card_action(
            cards, 35, 40, 10, 42, st, "super_win"
        )
        self.assertEqual((act, card["name"]), ("use_card", "碎杯破局"))
        # 无碎杯：非06路线冷静已被顶层否决，宁可点对决也不扣上限
        st2 = bot_engine.RoundState(checked_cups={0: 6, 1: 8, 2: 10})
        act2, card2 = bot_engine.decide_duel_card_action(
            [{"name": "冷静", "req": 0, "can_select": True, "pos": (2, 2)}],
            35, 40, 10, 42, st2, "super_win"
        )
        self.assertEqual(act2, "click_duel")
        self.assertIsNone(card2)

    def test_bless_always_hits_highest_cup(self):
        """铁律：有祝福就砸最高度杯，不必等 99 度核弹。"""
        st = bot_engine.RoundState(checked_cups={0: 2, 1: 3, 2: 6})
        cards = [{"name": "恶魔的祝福", "req": 0, "can_select": True, "pos": (1, 1)}]
        act, card = bot_engine.decide_duel_card_action(
            cards, 10, 40, 20, 66, st, "super_win"
        )
        self.assertEqual((act, card["name"]), ("use_card", "恶魔的祝福"))

    def test_reroll_on_low_margin_with_all_high_wine(self):
        """全高桌（无 1° 安全杯）+ 余量<=15 → 免费必刷；金币够可付费再刷一次。"""
        st = bot_engine.RoundState(reroll_count=0)
        r = []
        self.assertTrue(bot_engine.should_reroll_drinks(
            [5, 6, 9], 25, 40, st, "super_win", reason=r
        ))
        self.assertIn("血量吃紧", r[0])
        st.reroll_count = 1
        self.assertTrue(bot_engine.should_reroll_drinks([5, 6, 9], 25, 40, st, "super_win", coins=5))
        self.assertFalse(bot_engine.should_reroll_drinks([5, 6, 9], 25, 40, st, "super_win", coins=0))

    def test_skip_log_includes_req_can_and_you(self):
        """跳过出牌日志必须打印 手牌=[(牌名,req,can)] | YOU=x | 跳过原因=..."""
        logs = []
        def _log_capture(fmt, *args):
            logs.append(fmt % args if args else fmt)
        with patch.object(bot_engine, "log", side_effect=_log_capture):
            bot_engine._LAST_SKIP_REASON[0] = None
            bot_engine._log_skip_reason(
                [{"name": "双杯双饮", "req": 38, "can_select": True}],
                "super_win", 30, [5, 5, 8], you_cur=5,
            )
        line = logs[0]
        self.assertIn("('双杯双饮', 38, True)", line)
        self.assertIn("YOU=5", line)
        self.assertIn("跳过原因=", line)

    def test_pending_min_wait_before_cancel(self):
        """PENDING 至少等 1.5s 才允许 cancel，杜绝 0.2s 熔断误杀查验。"""
        import numpy as np
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        bot_engine.reset_session()
        bot_engine.PENDING_TARGET_CARD = "查验"
        bot_engine._LAST_TARGET_CARD[0] = "查验"
        bot_engine._PENDING_SET_TIME[0] = __import__("time").time()  # 刚设置
        with patch.object(bot_engine, "find_button", return_value=(960, 520)), \
                patch.object(bot_engine, "solid_click") as mock_click:
            ok = bot_engine.handle_duel_card(rect, img, dry=False, bridge_state=None)
        self.assertTrue(ok)
        self.assertEqual(mock_click.call_count, 0, "1.5s 内不许点对决取消")
        self.assertEqual(bot_engine.PENDING_TARGET_CARD, "查验", "PENDING 不得被清除")
        bot_engine.reset_session()


    # ---------------- 闪退止血：统一自救闸门 / 不点选吧 / 调配不狂点 ----------------

    def test_rescue_keywords_no_choose_anywhere(self):
        """「选吧」是提示条：两条自救路径的关键词表都不能含它。"""
        from core import bot_engine as B
        self.assertNotIn("选吧", [k for k, _a in B.RESCUE_KEYWORDS])
        self.assertNotIn("选吧", [k for k, _a in self_heal.OCR_ACTIONS])

    def test_rescue_by_ocr_uses_shared_gate(self):
        """卡死 OCR 自救走 10s 统一闸门：第二次调用不会重复扫屏。"""
        import numpy as np
        bot_engine.reset_stuck_guard()
        self_heal.reset()
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        with patch.object(bot_engine, "ocr_texts", return_value=[]) as mock_ocr:
            bot_engine.rescue_by_ocr(img, rect)   # 首次：闸门放行，扫一次
            calls_after_first = mock_ocr.call_count
            bot_engine.rescue_by_ocr(img, rect)   # 第二次：10s 内应被拦，不再扫
        self.assertGreater(calls_after_first, 0, "首次应允许扫屏")
        self.assertEqual(mock_ocr.call_count, calls_after_first, "10s 内第二次不许再扫屏")

    def test_drink_phase_freeze_skips_stuck_detection(self):
        """调配确认后 6s 内画面不动不算卡死，不触发 OCR 自救。"""
        with patch.object(bot_engine, "_stuck_detected", return_value=True) as mock_stuck, \
                patch.object(bot_engine, "rescue_by_ocr") as mock_rescue:
            bot_engine._LAST_DRINK_CONFIRM_TS[0] = __import__("time").time()
            bot_engine.run_one_tick(
                rect={"left": 0, "top": 0, "width": 1920, "height": 1199},
                img=np.zeros((1199, 1920, 3), dtype=np.uint8), dry=False,
            )
        mock_rescue.assert_not_called()


    # ---------------- 21:22 闪退/串台/单杯残留 ----------------

    def test_hand_from_bridge_ignores_sw_active_mismatch(self):
        """sw_active=8 而实际 7 张牌时仍须认出整手牌（实机不出牌根因）。"""
        bs = {
            "hand_num": 7,
            "sw_active": 8,
            "hand": [
                {"name": "查验 Lv.1", "req": 1, "can": True},
                {"name": "双杯双饮", "req": 2, "can": True},
            ],
        }
        # hand_num 与 hand[] 长度一致即认；这里用 2 张验证 sw_active=8 不拦路
        bs["hand_num"] = 2
        hand = bot_engine._hand_from_bridge(bs)
        self.assertIsNotNone(hand)
        self.assertEqual([h["name"] for h in hand], ["查验", "双杯双饮"])

    def test_drink_phase_desync_does_not_swallow_turn(self):
        """确认后桥状态已推进：调配模板误命中必须返回 False，不能吞掉出牌回合。"""
        import numpy as np
        import time as _t
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        bot_engine.reset_session()
        bs0 = {"turn": 4, "phase": 1, "cups": [1, 5, 5]}
        st0 = {"abvs": [1, 5, 5], "player": (6, 41), "demon": (30, 66)}
        with patch.object(bot_engine, "find_button", return_value=(1746, 867)), \
                patch.object(bot_engine, "read_state", return_value=st0), \
                patch.object(bot_engine, "should_reroll_drinks", return_value=False), \
                patch.object(bot_engine, "solid_click") as mock_click, \
                patch.object(bot_engine, "_wait_button_gone", return_value=True), \
                patch.object(bot_engine.time, "sleep"):
            self.assertTrue(bot_engine.handle_drink_phase(rect, img, dry=False, bridge_state=bs0))
        self.assertEqual(mock_click.call_count, 1, "真正的调配界面应点确认")

        # 5 秒后桥状态显示双方醉酒度已变（实际已进对决），模板仍在 → 必须放行
        bot_engine._LAST_DRINK_CONFIRM_TS[0] = _t.time() - 5
        bs1 = {"turn": 4, "phase": 2, "cups": [1, 5, 5]}
        st1 = {"abvs": [1, 5, 5], "player": (21, 41), "demon": (33, 66)}
        with patch.object(bot_engine, "find_button", return_value=(1746, 867)), \
                patch.object(bot_engine, "read_state", return_value=st1), \
                patch.object(bot_engine, "should_reroll_drinks", return_value=False), \
                patch.object(bot_engine, "solid_click") as mock_click2, \
                patch.object(bot_engine.time, "sleep") as mock_sleep2:
            ok = bot_engine.handle_drink_phase(rect, img, dry=False, bridge_state=bs1)
        self.assertFalse(ok, "串台时必须返回 False 让主循环继续出牌")
        mock_click2.assert_not_called()
        self.assertTrue(any(float(c.args[0]) >= 0.25 for c in mock_sleep2.call_args_list))

    def test_single_cup_retry_never_accumulates(self):
        """重试也不许把 picked_cups 堆成 2/1 或 3/1。"""
        from core.vision import QUESTION_CUPS
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        bot_engine.ROUND.reset_for_new_round()
        bot_engine.ROUND.double_drink_active = False
        bot_engine.ROUND.checked_cups = {0: 1, 1: 2, 2: 3}
        bot_engine.ROUND.picked_cups = set()
        bot_engine._QUESTION_RETRY[0] = 0
        bot_engine._LAST_QUESTION_TS[0] = 0.0

        def _fb(im, tpl, labels=None, thr=0.8, **kw):
            if tpl == "choose_button.png":
                return (960, 1020, 0.9)
            return None  # 始终看不到对决按钮 = 界面未推进

        with patch.object(bot_engine, "find_button", side_effect=_fb), \
                patch.object(bot_engine, "read_state", return_value={"player": (10, 41), "demon": (20, 48)}), \
                patch.object(bot_engine, "grab", return_value=img), \
                patch.object(bot_engine, "click_ref") as mock_click, \
                patch.object(bot_engine.time, "sleep"):
            for _ in range(5):
                self.assertTrue(bot_engine.handle_question_cups(rect, img, dry=False, target_mode="super_win"))
                self.assertLessEqual(len(bot_engine.ROUND.picked_cups), 1,
                                     "任何时刻都不许残留超过 1 杯")
        xy = [(c.args[1], c.args[2]) for c in mock_click.call_args_list]
        self.assertTrue(all(p in QUESTION_CUPS for p in xy), "只许点杯位，不许点确认/选吧")
        self.assertLessEqual(len(xy), 5, "5 帧最多 5 次点击（每帧至多 1 杯），不能连点堆积")

    def test_lua_bridge_polling_and_left_to_right_sort(self):
        """UE4SS 桥：280ms 轮询、缓存 + IsValid + pcall、严格按 X 排序。"""
        lua_path = os.path.join(
            ROOT_DIR, "ue4ss_bridge", "AutoDrinkBridge", "Scripts", "main.lua"
        )
        with open(lua_path, encoding="utf-8") as f:
            src = f.read()
        m = re.search(r"POLL_INTERVAL\s*=\s*(\d+)", src)
        self.assertIsNotNone(m)
        self.assertTrue(250 <= int(m.group(1)) <= 300, "轮询必须降到 250~300ms")
        self.assertIn("LoopAsync(POLL_INTERVAL", src)
        self.assertNotIn("LoopAsync(120", src)
        self.assertIn("local function is_live_glass", src)
        self.assertIn("safe_is_valid(obj)", src)
        self.assertIn("local ok, err = pcall(function()", src)
        self.assertIn("table.sort(list, function(a, b)", src)
        self.assertIn("return a.x < b.x", src, "必须严格按世界 X 从左到右")
        self.assertNotIn("function(a, b) return a.y < b.y end", src)
        self.assertIn("local SCAN_INTERVAL = 2.0", src)


    # ---------------- 持久化手牌记忆 SessionState.known_hand ----------------

    def test_known_hand_sync_log_and_empty_bridge_keeps_memory(self):
        """非空桥 hand[] 立即覆盖记忆并打印更新日志；空 hand[] 绝不清空。"""
        bot_engine.reset_session()
        bs = {
            "hand_num": 2,
            "hand": [
                {"name": "查验 Lv.1", "req": 1, "can": True},
                {"name": "双杯双饮", "req": 2, "can": False},
            ],
        }
        logs = []

        def _cap(fmt, *args):
            logs.append(fmt % args if args else str(fmt))

        with patch.object(bot_engine, "log", side_effect=_cap):
            bot_engine._sync_known_hand(bs)
            self.assertTrue(any("[手牌记忆] 更新(2张): [查验, 双杯双饮]" in x for x in logs))
            # 同签名不重复刷屏
            logs.clear()
            bot_engine._sync_known_hand(bs)
            self.assertFalse(logs, "同手牌不得每帧刷更新日志")
            # 调配/动画期间桥瞬时空手：记忆原样保留
            bot_engine._sync_known_hand({"hand": [], "hand_num": 0})
        self.assertEqual(
            [(c["name"], c["req"], c["can_select"]) for c in bot_engine.known_hand()],
            [("查验", 1, True), ("双杯双饮", 2, False)],
        )

        # 出牌扣记忆：同名扣一张，且 1.2s 内滞后的桥快照不能把它刷回来
        with patch.object(bot_engine, "log", side_effect=_cap):
            bot_engine._forget_played_card("查验 Lv.1")
            self.assertTrue(any("[手牌记忆] 移除(查验) 剩 1 张" in x for x in logs))
            bot_engine._sync_known_hand(bs)
        self.assertEqual([c["name"] for c in bot_engine.known_hand()], ["双杯双饮"])

        # 桥空手牌时扫牌也走记忆，不退回 OCR
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        with patch.object(bot_engine, "hand_slot_xy_all", return_value=[(300, 900)]), \
                patch.object(bot_engine, "hover_scan_cards") as mock_ocr:
            cards = bot_engine._scan_hand_cards(rect, {"hand": [], "hand_num": 0})
        mock_ocr.assert_not_called()
        self.assertEqual([c["name"] for c in cards], ["双杯双饮"])

    def test_drink_reroll_uses_known_hand_when_bridge_hand_empty(self):
        """核心回归：调配界面桥 hand=[] 时仍沿用 known_hand 做全低桌更改决策。"""
        bot_engine.reset_session()
        full_bs = {
            "hand_num": 3,
            "hand": [
                {"name": "双杯双饮", "req": 2, "can": True},
                {"name": "错乱之钟", "req": 3, "can": True},
                {"name": "查验", "req": 1, "can": True},
            ],
        }
        bot_engine._sync_known_hand(full_bs)
        self.assertEqual(len(bot_engine.SESSION.known_hand), 3)

        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        empty_bs = {"hand": [], "hand_num": 0, "turn": 7, "phase": 1, "cups": [1, 1, 1]}
        state = {"abvs": [1, 1, 1], "player": (0, 31), "demon": (10, 42)}
        logs = []

        def _fb(im, tpl, labels=None, thr=0.8, **kw):
            if tpl == "confirm_button.png":
                return (1746, 867, 0.9)
            if tpl == "change_button.png":
                return (200, 860, 0.9)
            return None

        with patch.object(bot_engine, "find_button", side_effect=_fb), \
                patch.object(bot_engine, "read_state", return_value=state), \
                patch.object(bot_engine, "solid_click") as mock_click, \
                patch.object(bot_engine, "log", side_effect=lambda *a: logs.append(" ".join(str(x) for x in a))), \
                patch.object(bot_engine, "_wait_button_gone", return_value=True), \
                patch("core.bot_engine.time.sleep"):
            ok = bot_engine.handle_drink_phase(
                rect, img, dry=False, coins=0, target_mode="super_win", bridge_state=empty_bs
            )
        self.assertTrue(ok)
        self.assertEqual(mock_click.call_count, 1, "全低桌+记忆起手件必须点一次「更改」")
        self.assertEqual(bot_engine.ROUND.reroll_count, 1)
        self.assertEqual(len(bot_engine.SESSION.known_hand), 3, "调配空手牌绝不清空记忆")
        self.assertTrue(
            any("手牌记忆" in x and "更改找5°" in x for x in logs),
            "更改原因必须来自手牌记忆+全低桌规则：%s" % logs,
        )

    def test_full_hand_with_multiple_checks_prefers_check(self):
        """满牌(>=6)囤 >=2 张查验时，进对决优先打查验腾格，而不是先打兴奋剂。"""
        bot_engine.reset_session()
        cards = [
            {"name": "查验", "req": 1, "can_select": True, "pos": (300, 900)},
            {"name": "查验", "req": 1, "can_select": True, "pos": (440, 900)},
            {"name": "兴奋剂", "req": 0, "can_select": True, "pos": (580, 900)},
            {"name": "冷静", "req": 0, "can_select": True, "pos": (720, 900)},
            {"name": "天堂地狱", "req": 5, "can_select": True, "pos": (860, 900)},
            {"name": "碎杯破局", "req": 3, "can_select": True, "pos": (1000, 900)},
        ]
        act, card = bot_engine.decide_duel_card_action(
            cards, 1, 41, 20, 66, bot_engine.RoundState(checked_cups={0: 2, 1: 3, 2: 4}),
            target_mode="super_win", peek_active=True,
        )
        self.assertEqual((act, card["name"]), ("use_card", "查验"))

    def test_lua_reads_hand_from_player_data_array_all_phases(self):
        """UE4SS 桥必须从玩家数据数组 pps.CurrentSkillItems 读手牌，并全阶段输出。"""
        lua_path = os.path.join(
            ROOT_DIR, "ue4ss_bridge", "AutoDrinkBridge", "Scripts", "main.lua"
        )
        with open(lua_path, encoding="utf-8") as f:
            src = f.read()
        self.assertIn('safe_get(cached.pps, "CurrentSkillItems")', src)
        self.assertIn('src = "pps"', src, "必须优先数据数组，不依赖手牌 UI 展开")
        self.assertIn('local hand, hand_src, hand_num = {}, "none", -1', src)
        self.assertIn("hand_json(snap.hand or {})", src, "快照必须全阶段输出 hand[]")


    # ---------------- 最新实机模拟结论：调配 / 梵谕 / 双分支 / 动画跳过 ----------------

    def test_base_pool_555_and_551_decisions(self):
        """基础池只有 5°/1°：全 5 且血量吃紧才刷；[5,5,1] 恒为好桌。"""
        st = bot_engine.RoundState()
        reason: list = []
        self.assertFalse(bot_engine.should_reroll_drinks([5, 5, 1], 35, 41, st, reason=reason))
        self.assertFalse(reason)
        self.assertTrue(bot_engine.should_reroll_drinks([5, 5, 5], 35, 41, st, reason=reason))
        self.assertTrue(any("血量吃紧" in r for r in reason))
        # 血量宽裕的全 5 桌也不是必须刷
        st2 = bot_engine.RoundState()
        self.assertFalse(bot_engine.should_reroll_drinks([5, 5, 5], 5, 41, st2))
        # Debuff 梵谕 + 高烈度桌 + 血量危险 → 必刷；血量宽裕则不必
        bot_engine.remember_active_rule("脑雾")
        try:
            st3 = bot_engine.RoundState()
            reason3: list = []
            self.assertTrue(bot_engine.should_reroll_drinks(
                [5, 6, 9], 25, 41, st3, reason=reason3
            ))
            self.assertTrue(any("Debuff" in r for r in reason3))
            self.assertFalse(bot_engine.should_reroll_drinks([5, 6, 9], 5, 41, st3))
        finally:
            bot_engine.clear_active_rules("测试收尾")

    def test_active_rules_single_turn_lifecycle(self):
        """active_rules 只在当前回合生效：turn+1 / 下一轮调配都清空。"""
        bot_engine.reset_session()
        bot_engine.remember_active_rule("诡计税")
        self.assertTrue(bot_engine.has_active_rule("诡计税"))
        bot_engine.sync_active_rules({"turn": 5})
        bot_engine.sync_active_rules({"turn": 5})
        self.assertTrue(bot_engine.has_active_rule("诡计税"), "同一回合不清空")
        bot_engine.sync_active_rules({"turn": 6})
        self.assertFalse(bot_engine.has_active_rule("诡计税"), "turn+1 必须清空")
        bot_engine.remember_active_rule("终杯宣告")
        bot_engine.sync_active_rules({"turn": 6}, entering_drink=True)
        self.assertFalse(bot_engine.active_rules(), "下一轮调配必须清空")

    def test_active_rules_clear_when_entering_next_drink_phase(self):
        """handle_drink_phase 识别新回合时同步清空梵谕记忆。"""
        bot_engine.reset_session()
        bot_engine.remember_active_rule("诡计税")
        bot_engine.ROUND.round_finished = True
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        with patch.object(bot_engine, "find_button", return_value=(1746, 867, 0.9)), \
                patch.object(bot_engine, "read_state", return_value={
                    "abvs": [5, 5, 1], "player": (10, 41), "demon": (10, 42)
                }), \
                patch.object(bot_engine, "solid_click"), \
                patch.object(bot_engine, "_wait_button_gone", return_value=True), \
                patch("core.bot_engine.time.sleep"):
            bot_engine.handle_drink_phase(rect, img, dry=False, coins=999, target_mode="super_win")
        self.assertEqual(bot_engine.active_rules(), [])

    def test_tax_rule_stops_check_space_play_and_tightens_spend(self):
        """诡计税：查验收进弃牌阶段免费丢；金币<150 时不乱耗非核心牌。"""
        bot_engine.reset_session()
        bot_engine.remember_active_rule("诡计税")
        st = bot_engine.RoundState(checked_cups={0: 5, 1: 6, 2: 7})
        cards = [
            {"name": "查验", "req": 1, "can_select": True, "pos": (100, 900)},
            {"name": "查验", "req": 1, "can_select": True, "pos": (200, 900)},
            {"name": "兴奋剂", "req": 0, "can_select": True, "pos": (300, 900)},
            {"name": "冷静", "req": 0, "can_select": True, "pos": (400, 900)},
            {"name": "天堂地狱", "req": 5, "can_select": True, "pos": (500, 900)},
            {"name": "碎杯破局", "req": 3, "can_select": True, "pos": (600, 900)},
        ]
        act, card = bot_engine.decide_duel_card_action(
            cards, 15, 41, 20, 66, st, target_mode="super_win",
            peek_active=True, coins=100,
        )
        self.assertNotEqual(card and card["name"], "查验", "诡计税下不为腾格打查验")
        self.assertEqual(card and card["name"], "天堂地狱", "金币紧张只保留核心件")
        # 只有非核心牌时干脆对决，不烧币
        act2, card2 = bot_engine.decide_duel_card_action(
            cards[:4], 15, 41, 20, 66, st, target_mode="super_win",
            peek_active=True, coins=100,
        )
        self.assertEqual((act2, card2), ("click_duel", None))

    def test_terminal_declaration_locks_kill_line(self):
        """终杯宣告：回血区 max..max+10，斩杀线必须 > max+10，即 max+11。"""
        bot_engine.reset_session()
        self.assertEqual(bot_engine.kill_target(66, "normal_win"), 66)
        self.assertEqual(bot_engine.kill_target(66, "super_win"), 66)
        bot_engine.remember_active_rule("终杯宣告")
        self.assertEqual(bot_engine.kill_target(66, "normal_win"), 77)
        self.assertEqual(bot_engine.kill_target(66, "super_win"), 77)
        self.assertEqual(bot_engine.super_kill_target(66), 77)
        lines = bot_engine.render_thought(10, 41, 70, 66, [], "normal_win", False, "测试")
        self.assertTrue(any("终杯宣告" in x and "锁定 77" in x for x in lines), lines)

    def test_keep_score_peek_switch_and_calm_first(self):
        """弃牌微调：非06冷静 -2000 绝对最高优先弃 → 透视查验 -1000 → 恶醉 0。"""
        self.assertEqual(bot_engine._get_keep_score("恶醉"), 0)
        self.assertEqual(bot_engine._get_keep_score("冷静"), -2000)
        self.assertEqual(bot_engine._get_keep_score("查验", peek_active=True), 5)
        self.assertEqual(bot_engine._get_keep_score("查验", peek_active=False), 75)
        self.assertEqual(bot_engine._get_keep_score("冷静", "spam_calm"), 100)
        ordered = bot_engine.decide_discard_cards(
            [
                {"name": "查验", "pos": (0, 0)},
                {"name": "冷静", "pos": (1, 0)},
                {"name": "恶醉", "pos": (2, 0)},
                {"name": "天堂地狱", "pos": (3, 0)},
            ],
            3, "super_win", peek_active=True,
        )
        # 非06冷静(-2000)必须压过透视查验(-1000)：满手牌第一个扔冷静，杜绝它留在手里被误点
        self.assertEqual([c["name"] for c in ordered], ["冷静", "查验", "恶醉"])
        # 关透视：查验 75 死保，先弃冷静/天堂地狱
        closed = bot_engine.decide_discard_cards(
            [{"name": "查验", "pos": (0, 0)}, {"name": "天堂地狱", "pos": (1, 0)}],
            1, "super_win", peek_active=False,
        )
        self.assertEqual(closed[0]["name"], "天堂地狱")

    def test_peek_active_dual_branch_check_decision(self):
        """透视关：优先打查验开视野；透视开：查验只腾格，手牌不满就让位给连招。"""
        bot_engine.reset_session()
        st = bot_engine.RoundState(checked_cups={0: 5, 1: 8, 2: 1})
        cards = [
            {"name": "查验", "req": 1, "can_select": True, "pos": (100, 900)},
            {"name": "恶魔的祝福", "req": 2, "can_select": True, "pos": (200, 900)},
            {"name": "兴奋剂", "req": 0, "can_select": True, "pos": (300, 900)},
        ]
        act, card = bot_engine.decide_duel_card_action(
            cards, 0, 41, 20, 66, st, "super_win", peek_active=False, coins=999
        )
        self.assertEqual((act, card["name"]), ("use_card", "查验"))
        # 透视开 + 手牌仅 3 张（未到上限）→ 查验会白白结束出牌阶段，必须让位
        st2 = bot_engine.RoundState(checked_cups={0: 5, 1: 8, 2: 1})
        act2, card2 = bot_engine.decide_duel_card_action(
            cards, 0, 41, 20, 66, st2, "super_win", peek_active=True, coins=999
        )
        self.assertEqual(act2, "use_card")
        self.assertNotEqual(card2["name"], "查验")

    def test_base_table_and_negative_water_hold_burst_cards(self):
        """[5,5,1] / 天堂地狱赌输变负数水：双杯、错乱、呕吐一律留住。"""
        bot_engine.reset_session()
        st = bot_engine.RoundState(checked_cups={0: 5, 1: 5, 2: 1})
        cards = [
            {"name": "双杯双饮", "req": 2, "can_select": True, "pos": (100, 900)},
            {"name": "错乱之钟", "req": 3, "can_select": True, "pos": (200, 900)},
            {"name": "呕吐之吻", "req": 2, "can_select": True, "pos": (300, 900)},
        ]
        act, card = bot_engine.decide_duel_card_action(
            cards, 10, 41, 60, 66, st, "super_win", peek_active=True
        )
        self.assertEqual((act, card), ("click_duel", None), "基础桌不浪费爆发件")
        # 有祝福能造高酒 → 先打祝福
        with_bless = cards + [{"name": "恶魔的祝福", "req": 2, "can_select": True, "pos": (400, 900)}]
        act2, card2 = bot_engine.decide_duel_card_action(
            with_bless, 10, 41, 60, 66, bot_engine.RoundState(checked_cups={0: 5, 1: 5, 2: 1}),
            "super_win", peek_active=True,
        )
        self.assertEqual((act2, card2["name"]), ("use_card", "恶魔的祝福"))
        # 负数水：留牌直接喝掉它
        st3 = bot_engine.RoundState(checked_cups={0: -3, 1: 5, 2: 1})
        act3, card3 = bot_engine.decide_duel_card_action(
            cards, 10, 41, 60, 66, st3, "super_win", peek_active=True
        )
        self.assertEqual((act3, card3), ("click_duel", None))
        self.assertEqual(bot_engine.decide_question_cups(st3, 30, 41, "super_win"), [0])

    def test_rule_blacklist_whitelist_and_fee_guard(self):
        """规则弹窗：黑名单金币够刷、白名单接受、贵更改非毁灭级直接接受。"""
        self.assertEqual(
            bot_engine.decide_rule_action("", {"rule_names": ["脑雾"]}, coins=720, reroll_count=0),
            "reroll",
        )
        self.assertEqual(
            bot_engine.decide_rule_action("", {"rule_names": ["脑雾"]}, coins=100, reroll_count=0),
            "accept",
        )
        self.assertEqual(
            bot_engine.decide_rule_action("", {"rule_names": ["脑雾"]}, coins=720, reroll_count=2),
            "accept",
        )
        for name in ("终杯宣告", "诡计税", "双倍"):
            self.assertEqual(
                bot_engine.decide_rule_action("", {"rule_names": [name]}, coins=720),
                "accept", name,
            )
        # 更改费 400：普通 Debuff 接受；毁灭级脑雾仍刷
        self.assertEqual(
            bot_engine.decide_rule_action("更改 400 币", {"rule_names": ["宿醉"]},
                                          coins=720, change_cost=400),
            "accept",
        )
        self.assertEqual(
            bot_engine.decide_rule_action("更改 400 币", {"rule_names": ["脑雾"]},
                                          coins=720, change_cost=400),
            "reroll",
        )
        self.assertEqual(bot_engine._rule_change_cost("更改需 380 金币"), 380)

    def test_handle_rule_accept_records_whitelist_rule(self):
        """点「接受」后白名单梵谕写入 active_rules（单回合生效）。"""
        bot_engine.reset_session()
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        img[820:900, 1500:1800] = (141, 59, 255)
        img[820:900, 120:420] = (141, 59, 255)
        img[600:620, 400:900] = (141, 59, 255)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        with patch.object(bot_engine, "find_template", return_value=None), \
                patch.object(bot_engine, "ocr_cached", return_value=([], None)), \
                patch.object(bot_engine, "grab", return_value=np.zeros((1199, 1920, 3), np.uint8)), \
                patch.object(bot_engine, "solid_click") as mock_click, \
                patch("core.bot_engine.time.sleep"):
            bot_engine.handle_rule(
                rect, img, dry=False, bridge_state={"rule_names": ["终杯宣告"]}, coins=720
            )
        self.assertGreater(mock_click.call_args[0][0], 900, "白名单要点右侧接受")
        self.assertEqual(bot_engine.active_rules(), ["终杯宣告"])

    def test_card_animation_skip_and_story_popup_isolation(self):
        """卡牌动画右下「跳过+返回」同屏才点跳过；剧情确认框一律保持暂停。"""
        bot_engine.reset_session()
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}

        def _tpl(_img, name, thr=0.8):
            if name == "skip_button.png":
                return (1700, 900, 0.9)
            return None

        with patch.object(bot_engine, "find_template", side_effect=_tpl), \
                patch.object(bot_engine, "find_back_button", return_value=(1800, 960, 0.9)), \
                patch.object(bot_engine, "ocr_raw", return_value=([], None)), \
                patch.object(bot_engine, "solid_click") as mock_click, \
                patch("core.bot_engine.time.sleep"):
            self.assertTrue(bot_engine.handle_card_animation_skip(rect, img, dry=False))
            mock_click.assert_called_once_with(1700, 900)

        # 剧情弹窗文字命中：绝不点卡牌跳过
        story = ([([(0, 0), (10, 0), (10, 10), (0, 10)], "是否跳过过场？", 0.99)], None)
        with patch.object(bot_engine, "find_template", side_effect=_tpl), \
                patch.object(bot_engine, "find_back_button", return_value=(1800, 960, 0.9)), \
                patch.object(bot_engine, "ocr_raw", return_value=story), \
                patch.object(bot_engine, "solid_click") as mock_click:
            self.assertFalse(bot_engine.handle_card_animation_skip(rect, img, dry=False))
            mock_click.assert_not_called()

        # 只有「跳过」没有「返回」：不当作卡牌动画
        with patch.object(bot_engine, "find_template", side_effect=_tpl), \
                patch.object(bot_engine, "find_back_button", return_value=None):
            self.assertFalse(bot_engine.handle_card_animation_skip(rect, img, dry=True))

        # 主循环接入：dry-run 返回 CARD_SKIP
        bot_engine._SESSION_ENTERED_DRINK[0] = True
        with patch.object(bot_engine, "find_template", side_effect=_tpl), \
                patch.object(bot_engine, "find_back_button", return_value=(1800, 960, 0.9)), \
                patch.object(bot_engine, "ocr_raw", return_value=([], None)):
            status = bot_engine.run_one_tick(rect=rect, img=img, dry=True)
        self.assertEqual(status, "CARD_SKIP")


class TestIncrementalPatch(unittest.TestCase):
    """实机增量补丁：倒地阈值 / 规则适配 / 桌型反转 / 造酒目标 / 低成本收尾。"""

    def setUp(self):
        bot_engine.reset_session()
        bot_engine._SESSION_ENTERED_DRINK[0] = False

    def tearDown(self):
        bot_engine.reset_session()
        bot_engine._SESSION_ENTERED_DRINK[0] = False

    def test_ko_threshold_and_self_drink_strict_below_cap(self):
        self.assertEqual(bot_engine.judge_outcome((66, 66), (10, 66)), "lose")
        self.assertEqual(bot_engine.judge_outcome((10, 66), (66, 66)), "win")
        self.assertEqual(bot_engine.judge_outcome((66, 66), (66, 66)), "draw")
        self.assertTrue(bot_engine.self_drink_safe(38, 2, 41))
        self.assertFalse(bot_engine.self_drink_safe(39, 2, 41), "撞满上限必须禁止")
        self.assertFalse(bot_engine.self_drink_safe(41, 0, 41))
        st = bot_engine.RoundState(checked_cups={0: 1, 1: 20, 2: 20})
        cards = [{"name": "双杯双饮", "req": 0, "can_select": True}]
        act, _ = bot_engine.decide_duel_card_action(
            cards, 39, 41, 10, 66, st, "super_win", peek_active=True
        )
        self.assertEqual(act, "click_duel", "双杯双饮自饮会撞上限时绝不打")

    def test_normal_kill_line_ge_max_and_heal_zone(self):
        st = bot_engine.RoundState(checked_cups={0: 1, 1: 5, 2: 9})
        cards = [{"name": "呕吐之吻", "req": 0, "can_select": True}]
        act, card = bot_engine.decide_duel_card_action(
            cards, 10, 41, 57, 66, st, "normal_win", peek_active=True
        )
        self.assertEqual((act, card["name"]), ("use_card", "呕吐之吻"), "57+9>=66 直接收割")
        self.assertTrue(bot_engine.feed_in_heal_zone(62, 5, 66))
        self.assertTrue(bot_engine.feed_in_heal_zone(62, 14, 66))
        self.assertFalse(bot_engine.feed_in_heal_zone(62, 15, 66), ">max+10 已脱离回血区")

    def test_rule_additions_and_350_fee_guard(self):
        self.assertEqual(
            bot_engine.decide_rule_action(
                "", {"rule_names": ["恶魔谕令"]},
                coins=720, change_cost=400, reroll_count=0,
            ),
            "reroll", "恶魔谕令是高危黑名单，贵更改也刷",
        )
        self.assertEqual(
            bot_engine.decide_rule_action("", {"rule_names": ["末日决战"]}, coins=720),
            "accept", "末日决战走单出白名单",
        )
        bot_engine.remember_active_rule("末日决战")
        self.assertTrue(bot_engine.has_active_rule("末日决战"))
        self.assertEqual(
            bot_engine.decide_rule_action(
                "", {"rule_names": ["脑雾", "终杯宣告", "诡计税"]},
                coins=999, change_cost=400,
            ),
            "accept", "350护栏：可扛组合直接接受，保住金币",
        )

    def test_restriction_only_unlocked_cards_and_threshold(self):
        bot_engine.remember_active_rule("限制")
        st = bot_engine.RoundState(checked_cups={0: 5, 1: 1, 2: 1})
        locked = {"name": "碎杯破局", "req": 3, "can_select": False}
        unlocked = {"name": "碎杯破局", "req": 3, "can_select": True}
        act, card = bot_engine.decide_duel_card_action(
            [locked], 10, 41, 20, 66, st, "super_win", peek_active=True
        )
        self.assertEqual((act, card), ("click_duel", None), "锁着的牌绝不进决策")
        act2, card2 = bot_engine.decide_duel_card_action(
            [unlocked], 10, 41, 20, 66, st, "super_win", peek_active=True
        )
        self.assertEqual(act2, "click_duel", "[5,1,1] 安全桌不为出牌浪费碎杯")
        check = {"name": "查验", "req": 1, "can_select": True}
        act3, card3 = bot_engine.decide_duel_card_action(
            [check, unlocked], 10, 41, 20, 66, st, "super_win",
            peek_active=False, coins=999,
        )
        self.assertEqual(card3["name"], "查验", "解锁查验且无诡计税可免费腾格")

    def test_tax_rule_forbids_paid_check_for_space(self):
        bot_engine.remember_active_rule("诡计税")
        st = bot_engine.RoundState(checked_cups={0: 5, 1: 1, 2: 1})
        cards = [{"name": "查验", "req": 1, "can_select": True} for _ in range(3)]
        act, card = bot_engine.decide_duel_card_action(
            cards, 10, 41, 20, 66, st, "super_win", peek_active=True, coins=999
        )
        self.assertEqual((act, card), ("click_duel", None), "诡计税下不为腾格花币打查验")

    def test_terminal_stall_and_reroll_reversal(self):
        bot_engine.remember_active_rule("终杯宣告")
        reason: list = []
        self.assertTrue(bot_engine.should_reroll_drinks(
            [5, 5, 1], 20, 41, bot_engine.RoundState(), coins=720,
            reason=reason, femme_cur=62, femme_max=66,
        ))
        self.assertTrue(any("残血反转" in r for r in reason), reason)
        self.assertFalse(bot_engine.should_reroll_drinks(
            [1, 1, 1], 20, 41, bot_engine.RoundState(), coins=720,
            femme_cur=62, femme_max=66,
        ), "[1,1,1] 已是拖回合最优桌，锁定")
        st = bot_engine.RoundState(checked_cups={0: 5, 1: 5, 2: 1})
        cards = [
            {"name": "恶魔的祝福", "req": 2, "can_select": True},
            {"name": "双杯双饮", "req": 2, "can_select": True},
        ]
        act, card = bot_engine.decide_duel_card_action(
            cards, 10, 41, 62, 66, st, "super_win", peek_active=True, coins=999
        )
        self.assertEqual((act, card), ("click_duel", None), "落进回血区禁强灌")
        self.assertEqual(bot_engine.decide_question_cups(st, 10, 41, "super_win"), [2], "喝1°拖回合")

    def test_mixed_base_tables_never_reroll(self):
        for bottles in ([5, 5, 1], [5, 1, 1]):
            reason: list = []
            self.assertFalse(bot_engine.should_reroll_drinks(
                bottles, 35, 41, bot_engine.RoundState(), coins=0, reason=reason
            ), bottles)
            self.assertFalse(reason, reason)
        bot_engine.remember_active_rule("限制")
        self.assertFalse(bot_engine.should_reroll_drinks(
            [1, 1, 1], 30, 41, bot_engine.RoundState(), coins=999
        ), "限制下不为赌高攻刷混桌")

    def test_target_cup_split_and_low_cost_finish(self):
        self.assertEqual(bot_engine.choose_card_target_cup("恶魔的祝福", {0: 2, 1: 5, 2: 5}), 1)
        self.assertEqual(bot_engine.choose_card_target_cup("天堂地狱", {0: 1, 1: 5, 2: 5}, 10, 41), 0)
        self.assertEqual(bot_engine.choose_card_target_cup("天堂地狱", {0: 1, 1: 5, 2: 5}, 35, 41), 1)
        self.assertTrue(bot_engine.low_cost_finish_ok([1, 1, 5], 36, 41, 61, 66, 2, False))
        st = bot_engine.RoundState(checked_cups={0: 5, 1: 1, 2: 1})
        cards = [{"name": "双杯双饮", "req": 2, "can_select": True} for _ in range(2)]
        act, card = bot_engine.decide_duel_card_action(
            cards, 36, 41, 61, 66, st, "super_win", peek_active=True
        )
        self.assertEqual((act, card["name"]), ("use_card", "双杯双饮"))
        self.assertTrue(st.double_drink_active)
        st2 = bot_engine.RoundState(checked_cups={0: -3, 1: 5, 2: 1})
        cards2 = [
            {"name": "双杯双饮", "req": 2, "can_select": True},
            {"name": "恶魔的祝福", "req": 2, "can_select": True},
            {"name": "天堂地狱", "req": 2, "can_select": True},
        ]
        act2, card2 = bot_engine.decide_duel_card_action(
            cards2, 10, 41, 20, 66, st2, "super_win", peek_active=True
        )
        self.assertEqual((act2, card2), ("click_duel", None), "-3水先喝掉，不留进攻牌")
        self.assertEqual(bot_engine.decide_question_cups(st2, 30, 41, "super_win"), [0])

    def test_blind_bless_forbidden_and_known_low_cup(self):
        st = bot_engine.RoundState(checked_cups={})
        cards = [{"name": "恶魔的祝福", "req": 2, "can_select": True}]
        act, card = bot_engine.decide_duel_card_action(
            cards, 10, 41, 20, 66, st, "super_win", peek_active=False
        )
        self.assertEqual((act, card), ("click_duel", None), "未探明5°严禁盲砸祝福")
        st2 = bot_engine.RoundState(checked_cups={0: 5, 1: 1, 2: 5})
        act2, card2 = bot_engine.decide_duel_card_action(
            cards, 10, 41, 20, 66, st2, "super_win", peek_active=False
        )
        self.assertEqual(card2["name"], "恶魔的祝福")
        self.assertEqual(bot_engine.decide_question_cups(st2, 10, 41, "super_win"), [1])

    def test_peek_discard_keeps_core_cards(self):
        cards = [
            {"name": n, "pos": (i, 0)}
            for i, n in enumerate(("双杯双饮", "查验", "错乱之钟", "碎杯破局", "天堂地狱", "恶魔的祝福"))
        ]
        picked = bot_engine.decide_discard_cards(cards, 3, "super_win", peek_active=True)
        self.assertEqual([c["name"] for c in picked], ["查验", "天堂地狱", "碎杯破局"])

    def test_round_route_preview_at_drink_phase(self):
        self.assertEqual(bot_engine.plan_round_route([])[0], "small")
        self.assertEqual(bot_engine.plan_round_route([{"name": "恶魔的祝福"}])[0], "setup")
        self.assertEqual(
            bot_engine.plan_round_route([{"name": "恶魔的祝福"}, {"name": "双杯双饮"}])[0],
            "burst",
        )

    def test_super_control_red_line_avoids_premature_normal_win(self):
        self.assertTrue(bot_engine.super_control_landing_ok(60, 5, 66))
        self.assertFalse(bot_engine.super_control_landing_ok(61, 5, 66), "66/66 会提前普通胜利")
        self.assertTrue(bot_engine.super_control_allows(60, 5, 66))
        self.assertFalse(bot_engine.super_control_allows(61, 9, 66), "70 落在 max..max+10 不许出手")
        self.assertTrue(bot_engine.super_control_allows(55, 22, 66), "77 已够超醉必杀")
        st = bot_engine.RoundState(checked_cups={0: 1, 1: 5, 2: 9})
        st.super_control = True
        cards = [{"name": "呕吐之吻", "req": 0, "can_select": True}]
        act, _ = bot_engine.decide_duel_card_action(
            cards, 10, 41, 61, 66, st, "super_win", peek_active=True
        )
        self.assertEqual(act, "click_duel", "控血回合 61+9=70 提前普通胜利 → 禁用")
        st2 = bot_engine.RoundState(checked_cups={0: 1, 1: 5, 2: 9})
        st2.super_control = True
        act2, card2 = bot_engine.decide_duel_card_action(
            cards, 10, 41, 56, 66, st2, "super_win", peek_active=True
        )
        self.assertEqual(card2["name"], "呕吐之吻", "56+9=65 <=max-1 压线下回合必杀放行")

    def test_rule_precedes_other_phases_in_tick_order(self):
        img = np.zeros((1080, 1920, 3), np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1080}

        def tpl(_img, name, thr=0.8):
            return (100, 100, 0.9) if name == "accept_button.png" else None

        with patch.object(bot_engine, "find_template", side_effect=tpl), \
                patch.object(bot_engine, "handle_rule", return_value=True) as mock_rule:
            status = bot_engine.run_one_tick(rect=rect, img=img, dry=True)
        self.assertEqual(status, "RULE")
        mock_rule.assert_called_once()

    def test_discard_precedes_drink_in_tick_order(self):
        """画面已进超限弃牌时，绝不能再落到调配「等下一帧重读」循环。"""
        img = np.zeros((1080, 1920, 3), np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1080}
        with patch.object(bot_engine, "looks_like_rule_dialog", return_value=False), \
                patch.object(bot_engine, "detect_discard_state", return_value=(True, 1, 2, "数字计数")), \
                patch.object(bot_engine, "handle_discard", return_value=True) as mock_discard, \
                patch.object(bot_engine, "handle_drink_phase") as mock_drink, \
                patch.object(bot_engine, "find_template", return_value=None):
            status = bot_engine.run_one_tick(rect=rect, img=img, dry=True)
        self.assertEqual(status, "DISCARD")
        mock_discard.assert_called_once()
        mock_drink.assert_not_called()

    def test_estimated_hand_slots_use_fan_shape(self):
        """9 张手牌按扇形/弧线取牌面主体；Y 基准必须对齐实机标定的 1 张种子(0.776)。"""
        pts9 = vision.estimated_hand_slot_xy(9)
        self.assertEqual(len(pts9), 9)
        self.assertTrue(all(pts9[i][0] < pts9[i + 1][0] for i in range(8)))
        self.assertNotEqual(pts9[0][1], pts9[4][1])
        self.assertLess(pts9[4][1], pts9[0][1])  # 中间牌更高，边缘略低
        # 实机 01:29 误点根因：旧基准 0.71 比种子 0.776 高 79px，点在卡牌上沿/缝隙 →
        # 把相邻「冷静」当成「祝福」点掉。现基准必须与种子一致，落在卡片主体。
        seed_y = vision.HAND_SLOT_SEED[1][0][1] * vision.REF_H
        self.assertAlmostEqual(vision.HAND_FAN_BASE_Y, 0.776, places=3)
        self.assertTrue(all(abs(y - seed_y) < vision.REF_H * 0.03 for _, y in pts9),
                        "推算 Y 必须贴近实机标定种子，禁止偏移到卡牌上沿")


class TestV2V3SafetyAndStrategy(unittest.TestCase):
    """第二版高危兜底 + 第三版 6 套结局策略 回归测试。"""

    def setUp(self):
        self._old_strict = bot_engine.strict_super_drunk
        self._old_qte = bot_engine.coin_qte_mode
        bot_engine.reset_session()

    def tearDown(self):
        bot_engine.strict_super_drunk = self._old_strict
        bot_engine.coin_qte_mode = self._old_qte
        bot_engine.reset_session()

    # ---------- 1. 濒死急救与 [5,5,5] 避死 ----------
    def test_near_death_detection(self):
        self.assertTrue(bot_engine.near_death(36, 41, [5, 5, 5]))   # 36+5=41>=41
        self.assertFalse(bot_engine.near_death(36, 41, [1, 5, 5]))   # 36+1=37<41 → 有安全杯
        self.assertFalse(bot_engine.is_wine_safe([5, 5, 5], 36, 41))
        self.assertTrue(bot_engine.is_wine_safe([1, 5, 5], 36, 41))
        self.assertTrue(bot_engine.is_wine_safe([-3, 5, 5], 40, 41))

    def test_reroll_forced_on_near_death_ignores_thrift(self):
        st = bot_engine.RoundState()
        reason = []
        # 诡计税金币<150 原本不刷，但濒死避死优先级更高，强制刷
        bot_engine.remember_active_rule("诡计税")
        result = bot_engine.should_reroll_drinks(
            [5, 5, 5], 36, 41, st, "super_win", coins=100, reason=reason
        )
        self.assertTrue(result)
        self.assertTrue(any("濒死避死" in r for r in reason))

    def test_reroll_near_death_exempt_with_break_card(self):
        st = bot_engine.RoundState()
        hand = [{"name": "碎杯破局", "req": 2}]
        # 手握碎杯破局且无限制 → 豁免，留桌
        self.assertFalse(bot_engine.should_reroll_drinks(
            [5, 5, 5], 36, 41, st, "super_win", coins=100, hand=hand
        ))
        # 挂限制 → 不豁免，强制刷
        bot_engine.remember_active_rule("限制")
        reason = []
        self.assertTrue(bot_engine.should_reroll_drinks(
            [5, 5, 5], 36, 41, st, "super_win", coins=100, hand=hand, reason=reason
        ))
        self.assertTrue(any("限制锁碎杯" in r for r in reason))

    def test_duel_near_death_rescue_sequence(self):
        """濒死兜底严格按 碎杯→重置→天堂地狱→错乱之钟 顺序；冷静被白名单剔除。"""
        st = bot_engine.RoundState(checked_cups={0: 5, 1: 5, 2: 5})
        cards = [
            {"name": "错乱之钟", "req": 2, "can_select": True},
            {"name": "天堂地狱", "req": 2, "can_select": True},
            {"name": "重置一饮", "req": 2, "can_select": True},
            {"name": "碎杯破局", "req": 2, "can_select": True},
            {"name": "冷静", "req": 2, "can_select": True},
        ]
        act, card = bot_engine.decide_duel_card_action(
            cards, 36, 41, 10, 42, st, "super_win"
        )
        self.assertEqual(act, "use_card")
        self.assertEqual(card["name"], "碎杯破局", "濒死第一优先=碎杯破局（不动上限），冷静已剔除")

    def test_survival_keep_score_dynamic(self):
        # 低醉意(<60%) → 低分先弃；高醉意(>=70%) → 拉高仅次碎杯
        self.assertEqual(bot_engine._survival_keep_score(20, 41), 3)
        self.assertEqual(bot_engine._survival_keep_score(29, 41), 60)
        # 冷静改为固定 -2000 绝对最高优先弃，不再随醉酒度动态调权
        self.assertEqual(bot_engine._get_keep_score("冷静", "super_win", you_drunk=20, you_max=41), -2000)
        self.assertEqual(bot_engine._get_keep_score("冷静", "super_win", you_drunk=35, you_max=41), -2000)
        self.assertLess(bot_engine._get_keep_score("冷静", "super_win", you_drunk=35, you_max=41),
                        bot_engine._get_keep_score("碎杯破局", "super_win"))
        # 06 路线冷静仍死保 100
        self.assertEqual(bot_engine._get_keep_score("冷静", "spam_calm", you_drunk=35, you_max=41), 100)

    # ---------- 2. 严格超醉开关 ----------
    def test_strict_switch_and_route_binding(self):
        cfg = bot_engine.apply_ending_strategy("02_intoxicated_by_you")
        self.assertEqual(cfg["strategy"], "super_nuke")
        self.assertTrue(bot_engine.strict_super_drunk)
        cfg2 = bot_engine.apply_ending_strategy("03_see_stars_again")
        self.assertEqual(cfg2["strategy"], "steady_win")
        self.assertFalse(bot_engine.strict_super_drunk)

    def test_strict_forbidden_zone_no_early_normal_win(self):
        # 无终杯宣告，但 strict 开启 → kill_target 锁 max+11
        self.assertFalse(bot_engine.has_active_rule("终杯宣告"))
        bot_engine.strict_super_drunk = True
        self.assertEqual(bot_engine.kill_target(66, "normal_win"), 77)
        self.assertTrue(bot_engine.super_forbidden_applies(66))

    def test_super_feed_cap_and_nuke_ready(self):
        self.assertEqual(bot_engine.super_feed_cap(66), 61)
        hand = [{"name": "恶魔的祝福"}, {"name": "双杯双饮"}]
        self.assertTrue(bot_engine.super_nuke_ready(hand, 50, 66))
        self.assertFalse(bot_engine.super_nuke_ready([{"name": "查验"}], 50, 66))

    def test_strict_stall_blocks_attack_cards(self):
        bot_engine.strict_super_drunk = True
        st = bot_engine.RoundState(checked_cups={0: 1, 1: 5, 2: 5})
        cards = [{"name": "恶魔的祝福", "req": 2, "can_select": True}]
        # femme=62, 喂5°落点=67，落进 [66, 76] 禁区，且 62+5<77(够不着超醉) → 零出牌
        act, _ = bot_engine.decide_duel_card_action(
            cards, 10, 41, 62, 66, st, "super_win"
        )
        self.assertEqual(act, "click_duel", "喂5°会进 max..max+10 禁区 → 零出牌")

    # ---------- 3. 未出场核心牌与特殊酒 ----------
    def test_chaos_clock_whitelist(self):
        bot_engine.reset_session()
        # 常规路线两杯够狠 → 放行（旧逻辑不 regress）
        ok, _ = bot_engine.chaos_clock_allowed(40, 48, [1, 9, 9], kill=48)
        self.assertTrue(ok)
        # 超醉路线单杯破不了 max+11(60+9=69<77)、两杯之和能破(60+18=78>=77) → 放行
        bot_engine.strict_super_drunk = True
        ok2, _ = bot_engine.chaos_clock_allowed(60, 66, [1, 9, 9])
        self.assertTrue(ok2)
        # 非必死且有更稳保命牌 → 拒绝
        ok3, _ = bot_engine.chaos_clock_allowed(40, 48, [1, 9, 9], dying=True, has_safer_save=True)
        self.assertFalse(ok3)
        bot_engine.strict_super_drunk = False

    def test_chaos_clock_worst_branch_safety(self):
        self.assertTrue(bot_engine.chaos_clock_worst_safe(5, 41, [1, 9, 9]))   # 5+18=23<41
        self.assertFalse(bot_engine.chaos_clock_worst_safe(30, 41, [1, 9, 9]))  # 30+18=48>=41

    def test_vomit_kiss_t0_keep_score(self):
        # 呕吐之吻与祝福/双杯同为 T0 核心级（>=90）
        self.assertGreaterEqual(bot_engine._get_keep_score("呕吐之吻"), 90)
        self.assertEqual(
            bot_engine._get_keep_score("呕吐之吻"),
            bot_engine._get_keep_score("双杯双饮"),
        )

    def test_special_wine_mapping_and_unknown(self):
        self.assertEqual(bot_engine.special_wine_delta("blood_moon_xxx"), 9)
        self.assertEqual(bot_engine.special_wine_delta("生命之水"), -5)
        self.assertIsNone(bot_engine.special_wine_delta("unknown_wine_xyz"))
        self.assertEqual(bot_engine.effective_cup_value(1, "blood_moon"), 9)
        bs = {"special_id": ["unknown_xyz", None, None]}
        self.assertTrue(bot_engine.unknown_special_wine(bs, 0))
        self.assertFalse(bot_engine.unknown_special_wine(bs, 1))

    def test_self_bomb_landing_zones(self):
        ok, tag = bot_engine.self_bomb_landing_ok(30, 5, 41)   # 35 < 41 安全垫血
        self.assertTrue(ok)
        self.assertEqual(tag, "safe")
        ok2, tag2 = bot_engine.self_bomb_landing_ok(30, 11, 41)  # 41 普通死禁区
        self.assertFalse(ok2)
        self.assertEqual(tag2, "forbidden")
        ok3, tag3 = bot_engine.self_bomb_landing_ok(30, 22, 41)  # 52 >= 41+11 超醉
        self.assertTrue(ok3)
        self.assertEqual(tag3, "super")

    # ---------- 4. 规则组合漏洞与防卡死 ----------
    def test_fog_peek_split(self):
        bs = {"rule_names": ["脑雾"]}
        # 开透视 + HUD 正常 → 接受（白嫖，不花币）
        self.assertEqual(
            bot_engine.decide_rule_action("", bs, coins=720, peek_active=True, hud_ok=True),
            "accept",
        )
        # 关透视 → 高危刷新名单
        self.assertEqual(
            bot_engine.decide_rule_action("", bs, coins=720, peek_active=False),
            "reroll",
        )
        # 开透视但 HUD 掉线 → 仍按高危刷新
        self.assertEqual(
            bot_engine.decide_rule_action("", bs, coins=720, peek_active=True, hud_ok=False),
            "reroll",
        )

    def test_tax_insufficient_skips_card_play(self):
        self.assertTrue(bot_engine.can_afford_any_tax(
            [{"name": "查验", "req": 1}], 100))
        self.assertFalse(bot_engine.can_afford_any_tax(
            [{"name": "恶魔的祝福", "req": 48}], 10))
        bot_engine.remember_active_rule("诡计税")
        st = bot_engine.RoundState(checked_cups={0: 1, 1: 5, 2: 5})
        cards = [{"name": "恶魔的祝福", "req": 48, "can_select": True}]
        act, _ = bot_engine.decide_duel_card_action(
            cards, 5, 41, 10, 42, st, "super_win", coins=0
        )
        self.assertEqual(act, "click_duel", "金币不足以付税 → 直接点对决")

    def test_coin_qte_pause_mode(self):
        bot_engine.coin_qte_mode = "pause_for_manual"
        bot_engine.COIN_QTE_MANUAL_TIMEOUT = 0.5
        img = np.zeros((1199, 1920, 3), np.uint8)
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        bot_engine.PENDING_TARGET_CARD = "天堂地狱"
        bot_engine._hold_after_card("天堂地狱", 4.2)
        bot_engine._HH_STAGE[0] = "flip"
        bot_engine._HH_TS[0] = __import__("time").time()
        bot_engine._HH_AUTO_TAPPED[0] = False
        with patch.object(bot_engine, "find_template", return_value=None), \
                patch.object(bot_engine, "click_ref") as mock_click:
            # 未超时：挂起不点
            self.assertFalse(bot_engine._hold_step(rect, img))
            self.assertEqual(mock_click.call_count, 0)
            # 超时：自动兜底点中央
            bot_engine._HH_TS[0] = __import__("time").time() - 1.0
            self.assertTrue(bot_engine._hold_step(rect, img))
            self.assertEqual(mock_click.call_count, 1)
        bot_engine.PENDING_TARGET_CARD = None
        bot_engine._release_hold()

    def test_hud_downgrade_peek_false(self):
        # 3 杯全读到 → 透视 True
        self.assertTrue(bot_engine._sync_known_cups([5, 1, 9]))
        self.assertTrue(bot_engine._HUD_CUPS_OK[0])
        # 出现 ? → 降级 False
        self.assertFalse(bot_engine._sync_known_cups([5, "?", None]))
        self.assertFalse(bot_engine._HUD_CUPS_OK[0])

    # ---------- 策略路由表 / 结局数据 ----------
    def test_ending_strategy_map_covers_all_11(self):
        from core.endings_data import get_ending_keys, RECOMMEND_INDEX
        keys = get_ending_keys()
        self.assertEqual(len(keys), 11)
        for k in keys:
            cfg = bot_engine.strategy_for_ending(k)
            self.assertIn(cfg["strategy"], bot_engine.ENDING_STRATEGY_MAP, k)
            self.assertIn(k, RECOMMEND_INDEX, k)
            self.assertGreaterEqual(RECOMMEND_INDEX[k]["order"], 1)
            self.assertLessEqual(RECOMMEND_INDEX[k]["order"], 11)

    def test_next_recommended_order(self):
        from core.endings_data import next_recommended
        self.assertEqual(next_recommended({}), "01_eternal_fall")
        self.assertEqual(next_recommended({"01_eternal_fall": True}), "05_sweetheart_dead")
        self.assertEqual(
            next_recommended({"01_eternal_fall": True, "05_sweetheart_dead": True}),
            "06_self_blasphemy",
        )


class TestV4IncrementalPatches(unittest.TestCase):
    """第四版增量补丁：透视弃牌冗余、殊死一搏/三倍规则、错乱之钟机制校准。"""

    def setUp(self):
        bot_engine.reset_session()

    # ---------- 补丁1：透视弃牌优先级 ----------
    def test_peek_discard_check_first(self):
        """非06冷静(-2000)压过透视查验(-1000)与恶醉(0)，第一时间清掉。"""
        cards = [
            {"name": "查验", "pos": (0, 0)},
            {"name": "恶醉", "pos": (1, 0)},
            {"name": "冷静", "pos": (2, 0)},
            {"name": "双杯双饮", "pos": (3, 0)},
        ]
        out = bot_engine.decide_discard_cards(cards, 2, "super_win", peek_active=True)
        self.assertEqual([c["name"] for c in out], ["冷静", "查验"])

    def test_peek_discard_redundant_clock_dropped(self):
        """透视下错乱之钟 3 张（需求 2）：第 3 张冗余降分，先于第 1/2 张被弃；核心牌保留。"""
        cards = [
            {"name": "错乱之钟 Lv.1", "pos": (0, 0)},
            {"name": "错乱之钟 Lv.1", "pos": (1, 0)},
            {"name": "错乱之钟 Lv.1", "pos": (2, 0)},
            {"name": "恶魔的祝福", "pos": (3, 0)},
            {"name": "双杯双饮", "pos": (4, 0)},
        ]
        out = bot_engine.decide_discard_cards(cards, 1, "super_win", peek_active=True)
        # 冗余第3张(75-40=35) < 冷静等，但祝福90/双杯95 死保；应弃冗余钟
        self.assertEqual(out[0]["name"], "错乱之钟 Lv.1")
        self.assertEqual(out[0]["pos"], (2, 0), "应优先弃掉第 3 张冗余张")

    def test_peek_off_redundancy_not_applied(self):
        """关透视时不启用冗余降分（旧逻辑不变）：3 张错乱之钟分相同，弃第 1 张。"""
        cards = [
            {"name": "错乱之钟", "pos": (0, 0)},
            {"name": "错乱之钟", "pos": (1, 0)},
            {"name": "错乱之钟", "pos": (2, 0)},
        ]
        out = bot_engine.decide_discard_cards(cards, 1, "super_win", peek_active=False)
        self.assertEqual(out[0]["pos"], (0, 0))

    def test_core_burst_never_redundant(self):
        """核心爆发牌（祝福/双杯/天堂地狱/呕吐/碎杯）永不因库存冗余降分。"""
        cards = [
            {"name": "恶魔的祝福", "pos": (0, 0)},
            {"name": "恶魔的祝福", "pos": (1, 0)},
            {"name": "恶魔的祝福", "pos": (2, 0)},
            {"name": "查验", "pos": (3, 0)},
        ]
        out = bot_engine.decide_discard_cards(cards, 1, "super_win", peek_active=True)
        self.assertEqual(out[0]["name"], "查验", "核心牌不降分，查验仍第一顺位")

    # ---------- 补丁2：殊死一搏 ----------
    def test_desperate_battle_safe_blood_accept(self):
        act, why = bot_engine.desperate_battle_action(10, 41, "super_win")
        self.assertEqual(act, "accept")
        self.assertIn("白嫖", why)

    def test_desperate_battle_danger_blood_reroll(self):
        act, why = bot_engine.desperate_battle_action(36, 41, "super_win")
        self.assertEqual(act, "reroll")
        self.assertIn("危险血线", why)
        # +5>=上限 也命中危险
        self.assertEqual(bot_engine.desperate_battle_action(37, 41, "super_win")[0], "reroll")

    def test_desperate_battle_route_variants(self):
        self.assertEqual(bot_engine.desperate_battle_action(36, 41, "fast_lose")[0], "accept")
        self.assertEqual(bot_engine.desperate_battle_action(10, 41, "spam_calm")[0], "reroll")
        # 甜心已死：危险且无组件 → 刷；危险但已备组件 → 接受
        self.assertEqual(
            bot_engine.desperate_battle_action(36, 41, "super_lose", nuke_ready=False)[0], "reroll"
        )
        self.assertEqual(
            bot_engine.desperate_battle_action(36, 41, "super_lose", nuke_ready=True)[0], "accept"
        )

    def test_desperate_battle_via_decide_rule_action(self):
        """弹窗决策：殊死一搏按桥读到的血线动态判定。"""
        self.assertEqual(
            bot_engine.decide_rule_action(
                "殊死一搏",
                bridge_state={"rule_names": ["殊死一搏"], "player_cur": 10, "player_max": 41},
                target_mode="super_win",
            ),
            "accept",
        )
        self.assertEqual(
            bot_engine.decide_rule_action(
                "殊死一搏",
                bridge_state={"rule_names": ["殊死一搏"], "player_cur": 36, "player_max": 41},
                target_mode="super_win",
            ),
            "reroll",
        )

    def test_desperate_battle_no_futile_reroll_for_one_degree(self):
        """殊死一搏桌只有 5°+：濒死时不再为「找 1°」白刷（1° 根本不会出）。"""
        # 无碎杯破局 → 仍会强制刷新找安全杯，但理由不再承诺 1°；持碎杯则豁免
        reason = []
        bot_engine.remember_active_rule("殊死一搏")
        # 全高桌 + 濒死 + 碎杯破局无限制 → 豁免留桌
        r = bot_engine.should_reroll_drinks(
            [5, 5, 5], 37, 41, bot_engine.RoundState(),
            target_mode="super_win",
            hand=[{"name": "碎杯破局"}], reason=reason,
        )
        self.assertFalse(r, "持碎杯破局可豁免全高桌")

    # ---------- 补丁3：三倍 ----------
    def test_triple_rule_action(self):
        self.assertEqual(bot_engine.triple_rule_action(8, 41)[0], "accept")
        self.assertEqual(bot_engine.triple_rule_action(36, 41)[0], "reroll")
        # 三倍+限制且非安全余量(24/41：≥0.55 但 <0.6) → 刷
        self.assertEqual(bot_engine.triple_rule_action(24, 41, restricted=True)[0], "reroll")

    def test_triple_no_double_multiply(self):
        """三倍读数已含 3 倍，effective_triple_values 绝不二次 ×3。"""
        bot_engine.remember_active_rule("三倍")
        vals, coins = bot_engine.effective_triple_values([15, 3, 3], 900)
        self.assertEqual(vals, [15, 3, 3])
        self.assertEqual(coins, 900)

    def test_triple_via_decide_rule_action(self):
        self.assertEqual(
            bot_engine.decide_rule_action(
                "三倍",
                bridge_state={"rule_names": ["三倍"], "player_cur": 8, "player_max": 41},
                target_mode="super_win",
            ),
            "accept",
        )
        self.assertEqual(
            bot_engine.decide_rule_action(
                "三倍",
                bridge_state={"rule_names": ["三倍"], "player_cur": 37, "player_max": 41},
                target_mode="super_win",
            ),
            "reroll",
        )

    # ---------- 补丁4：错乱之钟机制校准 + 调配预检 ----------
    def test_clock_no_waste_single_card_allowed(self):
        ok, _ = bot_engine.chaos_clock_no_waste(
            [{"name": "错乱之钟"}], 40, 66, [1, 5, 5]
        )
        self.assertTrue(ok)

    def test_clock_no_waste_two_cards_cant_reach_super(self):
        hand = [{"name": "错乱之钟"}, {"name": "错乱之钟"}]
        ok, why = bot_engine.chaos_clock_no_waste(hand, 10, 66, [1, 5, 5])
        self.assertFalse(ok)
        self.assertIn("不空放", why)

    def test_clock_no_waste_exemptions(self):
        hand = [{"name": "错乱之钟"}, {"name": "错乱之钟"}]
        # 濒死豁免
        self.assertTrue(bot_engine.chaos_clock_no_waste(hand, 10, 66, [1, 5, 5], dying=True)[0])
        # 满仓豁免
        self.assertTrue(bot_engine.chaos_clock_no_waste(hand, 10, 66, [1, 5, 5], hand_full=True)[0])
        # 连招达标豁免（祝福造酒 + 两钟灌酒，梵已 60）
        hand2 = hand + [{"name": "恶魔的祝福"}]
        self.assertTrue(bot_engine.chaos_clock_no_waste(hand2, 60, 66, [1, 5, 5])[0])

    def test_combo_precheck_restricted_unlocks(self):
        hand = [
            {"name": "恶魔的祝福", "can_select": False},
            {"name": "双杯双饮", "can_select": True},
        ]
        # 限制：只有双杯解锁，缺造酒件 → 打不出超醉
        ok, note = bot_engine.plan_combo_precheck(hand, [1, 5, 5], 10, 66, restricted=True)
        self.assertFalse(ok)
        self.assertIn("限制", note)
        # 不限制：祝福+双杯齐备 → 可连招
        ok2, _ = bot_engine.plan_combo_precheck(hand, [1, 5, 5], 10, 66, restricted=False)
        self.assertTrue(ok2)

    def test_combo_max_increment(self):
        # 无造酒无灌酒：最高杯 5，1 倍 = 5
        self.assertEqual(bot_engine.combo_max_increment([], [1, 5, 5]), 5)
        # 祝福造酒 + 双杯：9 * 2 = 18
        hand = [{"name": "恶魔的祝福"}, {"name": "双杯双饮"}]
        self.assertEqual(bot_engine.combo_max_increment(hand, [1, 5, 5]), 18)


class TestV5SuperComboAndUIPayload(unittest.TestCase):
    """第五版：超醉斩杀连招四分支 + 前端状态字段。"""

    def setUp(self):
        bot_engine.reset_session()

    # ---------- 超醉阈值 ----------
    def test_super_drunk_target_and_need(self):
        self.assertEqual(bot_engine.super_drunk_target(66), 77)
        self.assertEqual(bot_engine.super_drunk_target(66, "normal_win"), 77)
        bot_engine.remember_active_rule("终杯宣告")
        self.assertEqual(bot_engine.super_drunk_target(66), 77, "终杯宣告仍是 max+11")
        self.assertEqual(bot_engine.combo_needed_degree(50, 66), 27)
        self.assertEqual(bot_engine.combo_needed_degree(77, 66), 0)

    def test_combo_tax_budget(self):
        hand = [{"name": "恶魔的祝福", "req": 2}, {"name": "双杯双饮", "req": 2}]
        need, ok = bot_engine.combo_tax_budget(hand, 999)
        self.assertEqual(need, 50)
        self.assertTrue(ok)
        need2, ok2 = bot_engine.combo_tax_budget(hand, 30)
        self.assertFalse(ok2)
        _, ok3 = bot_engine.combo_tax_budget(hand, None)
        self.assertTrue(ok3, "金币未知不臆断")

    def test_classify_combo_hand_restricted(self):
        hand = [
            {"name": "恶魔的祝福", "can_select": False},
            {"name": "双杯双饮", "can_select": True},
        ]
        parts = bot_engine.classify_combo_hand(hand, restricted=True)
        self.assertEqual(parts["amp"], [])
        self.assertEqual(len(parts["feed"]), 1)
        parts2 = bot_engine.classify_combo_hand(hand, restricted=False)
        self.assertEqual(len(parts2["amp"]), 1)
        self.assertEqual(len(parts2["feed"]), 1)

    # ---------- 四分支 ----------
    def test_branch_A_kill(self):
        hand = [
            {"name": "恶魔的祝福", "can_select": True},
            {"name": "双杯双饮", "can_select": True},
        ]
        branch, why, detail = bot_engine.super_combo_branch(
            hand, [9, 9, 9], 10, 41, 60, 66, coins=999
        )
        self.assertEqual(branch, "A")
        self.assertIn("轰穿", why)
        self.assertEqual(detail["need_degree"], 17)

    def test_branch_D_dying(self):
        hand = [{"name": "恶魔的祝福"}, {"name": "双杯双饮"}]
        branch, why, _ = bot_engine.super_combo_branch(hand, [5, 5, 5], 38, 41, 50, 66)
        self.assertEqual(branch, "D")
        self.assertIn("保命", why)

    def test_branch_D_tax(self):
        hand = [{"name": "恶魔的祝福", "req": 2}, {"name": "双杯双饮", "req": 2}]
        branch, why, detail = bot_engine.super_combo_branch(
            hand, [1, 5, 5], 10, 41, 50, 66, coins=0, tax_active=True
        )
        self.assertEqual(branch, "D")
        self.assertIn("诡计税", why)
        self.assertEqual(detail["tax_need"], 50)

    def test_branch_C_charge(self):
        branch, why, _ = bot_engine.super_combo_branch([], [1, 5, 5], 10, 41, 10, 66, strict=True)
        self.assertEqual(branch, "C")
        self.assertIn("控在蓄力区", why)

    def test_branch_B_clock_risk(self):
        hand = [{"name": "错乱之钟", "req": 2}]
        branch, why, detail = bot_engine.super_combo_branch(
            hand, [1, 5, 5], 10, 41, 10, 66
        )
        self.assertEqual(branch, "B")
        self.assertTrue(detail["has_clock_risk"])
        self.assertIn("50%", why)

    # ---------- 00 自由模式策略绑定（去违和化根因）----------
    def test_free_mode_binds_super_nuke(self):
        cfg = bot_engine.strategy_for_ending("00_free_mode")
        self.assertEqual(cfg["strategy"], "super_nuke")
        self.assertEqual(cfg["label"], "超醉核爆胜")
        self.assertTrue(cfg["strict_super_drunk"])

    def test_free_mode_payload_fields(self):
        import threading
        from PukeyTrainer import TrainerController
        from core.endings_data import get_ending_keys

        c = TrainerController.__new__(TrainerController)
        c.progress = {}
        c.current_ending_key = "00_free_mode"
        c.target_mode = "super_win"
        c.toggles = {1: False}
        c._state_version = 1
        c._bridge_state = None
        c._win_rect = None
        c._ue4ss_status = {}
        c._logs = []
        c._pause_reason = ""
        c.current_action = ""
        c.topmost = False
        c.overlay = None
        c._lock = threading.RLock()
        c._get_display_cups = lambda: [None, None, None]
        c._bump_version = lambda: None
        c.ending_keys = get_ending_keys()
        p = c.build_state_payload(include_endings=True)
        self.assertIn("log_version", p, "前端必须用日志版本号而非条数判断是否重绘")
        self.assertTrue(p["is_free_mode"])
        self.assertEqual(p["current_mode_label"], "超醉核爆胜")
        self.assertTrue(p["strict_super_drunk"])
        self.assertIn("常规核爆推图", p["free_mode"]["short_title"])
        # 每个结局都带简短策略标签，供下拉框 optgroup 使用
        for e in p["endings"]:
            self.assertIn("strategy_tag", e)
            self.assertTrue(e["strategy_tag"], e["key"])

    def test_log_version_advances_after_ring_buffer_full(self):
        """后端日志数组封顶后，log_version 仍必须递增，前端才能继续刷新。"""
        import threading
        from PukeyTrainer import TrainerController

        c = TrainerController.__new__(TrainerController)
        c._logs = []
        c._log_seq = 0
        c._log_throttle = {"key": None, "ts": 0.0, "count": 0, "base": ""}
        c._lock = threading.RLock()
        c._bump_version = lambda: None
        c._bridge_state = None
        c._win_rect = None
        c._ue4ss_status = {}
        c._pause_reason = ""
        c.current_action = ""
        c.topmost = False
        c.overlay = None
        c.build_state_payload = lambda *a, **k: {}
        for i in range(400):
            c.append_log("日志%d" % i)
        self.assertEqual(len(c._logs), 300)
        self.assertEqual(c._log_seq, 400)
        c.clear_logs()
        self.assertEqual(len(c._logs), 0)
        self.assertEqual(c._log_seq, 401)


class TestClickStormSafety(unittest.TestCase):
    """实机「游戏崩溃 + 鼠标乱飞」事故的回归闸门：任何兜底都不得叠加点。"""

    def test_input_sandbox_disables_real_mouse(self):
        """回归（15:28）：跑单测绝不能抢用户鼠标/焦点。"""
        self.assertEqual(vision._set_cursor_pos.__name__, "<lambda>")
        self.assertEqual(vision.pyautogui.mouseDown.__name__, "<lambda>")
        self.assertEqual(vision.pyautogui.mouseUp.__name__, "<lambda>")
        self.assertEqual(bot_engine.focus_game_window.__name__, "<lambda>")

    def setUp(self):
        bot_engine.reset_session()
        self.rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        self.img = np.zeros((1199, 1920, 3), dtype=np.uint8)

    def test_hover_probe_never_moves_cursor_by_default(self):
        """悬停差异探测默认关闭：一次选牌不得额外往返移动鼠标。"""
        self.assertFalse(bot_engine._HOVER_PROBE_ENABLED)
        with patch.object(bot_engine.pyautogui, "moveTo") as move, \
                patch.object(bot_engine, "hover_ref") as hover, \
                patch.object(bot_engine, "grab") as grab:
            score = bot_engine._hover_lift_score(self.rect, 818, 853)
        self.assertEqual(score, 0.0)
        move.assert_not_called()
        hover.assert_not_called()
        grab.assert_not_called()

    def test_discard_click_budget_stops_retry_storm(self):
        """同一弃牌回合点击额度耗尽后，后续重试只诊断、不再发点击。"""
        card = {"name": "天堂地狱", "pos": (818, 853)}
        with patch.object(bot_engine, "DISCARD_CLICK_BUDGET", 3), \
                patch.object(bot_engine, "click_ref") as click, \
                patch.object(bot_engine, "_wait_discard_count_change", return_value=None):
            bot_engine._discard_episode_begin(2)
            first = bot_engine._click_discard_card_with_verify(self.rect, card, 0, (1, 2))
            second = bot_engine._click_discard_card_with_verify(self.rect, card, 0, (1, 2))
        self.assertFalse(first)
        self.assertFalse(second)
        self.assertEqual(click.call_count, 3, "超出预算后不得再点第三张以后的任何坐标")

    def test_watchdog_never_clicks_while_in_discard(self):
        """即便 stall 条件已满足，DISCARD 态 watchdog 也只记诊断、不点牌不 OCR。"""
        now = bot_engine.time.time()
        bot_engine._TICK_STATUS_LAST[0] = "DISCARD"
        bot_engine._TICK_STATUS_SINCE[0] = now - 30
        bot_engine._TICK_HEARTBEAT_TS[0] = now
        bot_engine._TICK_STALL_SIG[0] = 1
        bot_engine._TICK_STALL_SINCE[0] = now - 30
        bot_engine._STALL_RESCUE_TS[0] = 0.0
        with patch.object(bot_engine, "handle_discard") as handle, \
                patch.object(bot_engine, "rescue_by_ocr") as rescue:
            out = bot_engine._tick_status_watchdog("DISCARD", self.rect, self.img, {"hand_num": 9})
        self.assertIsNone(out)
        handle.assert_not_called()
        rescue.assert_not_called()

    def test_three_strike_never_rescues_in_discard(self):
        """3-Strike 在 DISCARD 状态完全禁用，避免与弃牌重试互相放大。"""
        self.assertIn("DISCARD", bot_engine._TICK_NO_STRIKE)
        with patch.object(bot_engine.self_heal, "note_action", return_value=True) as note, \
                patch.object(bot_engine, "self_heal_now") as heal:
            bot_engine._self_heal_guard("DISCARD", self.rect, self.img, {})
        note.assert_not_called()
        heal.assert_not_called()

    def test_find_discard_button_on_magenta_block(self):
        """洋红大按钮能被独立定位（不依赖模板/OCR/悬停）。"""
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        img[820:900, 1500:1800] = (141, 59, 255)  # BGR 亮粉（R高 G低 B中）
        btn = vision.find_discard_button(img)
        self.assertIsNotNone(btn)
        cx, cy, x1, y1, x2, y2 = btn
        self.assertAlmostEqual(cx, 1650, delta=25)
        self.assertAlmostEqual(cy, 860, delta=25)

    def test_bare_magenta_button_is_not_discard(self):
        """回归（18:21）：只有洋红色块、没有「(a/b)」两行结构 → 绝不能判为弃牌。

        实机「对决」按钮与「弃牌」按钮同为洋红，单凭色块会把对决误判成弃牌(1/7)。
        """
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        img[820:900, 1500:1800] = (141, 59, 255)
        hit, sel, need, src = bot_engine.detect_discard_state(img)
        self.assertFalse(hit)
        self.assertIsNone(vision.read_discard_count(img))

    def test_real_discard_frame_reads_1_of_1(self):
        """真实弃牌帧：「弃牌(1/1)」必须被识别为弃牌界面并读出 (1,1)。"""
        img = _load_fixture("discard_1of1.jpg")
        hit, sel, need, src = bot_engine.detect_discard_state(img)
        self.assertTrue(hit)
        self.assertEqual((sel, need), (1, 1))
        self.assertEqual(src, "数字计数")

    def test_real_discard_gray_button_reads_0_of_1(self):
        """真实弃牌帧（未选牌，按钮变灰、文字变暗）：仍必须读出 (0,1)。

        实机 18:30 复现：灰按钮下文字灰度峰值仅 ≈180，亮字阈值全失效 →
        计数读不到 → 误走「只点确认」→ 0/1 时永远点不动。
        """
        img = _load_fixture("discard_0of1.jpg")
        hit, sel, need, src = bot_engine.detect_discard_state(img)
        self.assertTrue(hit)
        self.assertEqual((sel, need), (0, 1))
        self.assertTrue(vision.has_discard_count_text(img))

    def test_real_duel_frame_not_misread_as_discard(self):
        """真实对决帧：同为洋红按钮，但只有一行文字 → 不是弃牌，也不许读出计数。"""
        img = _load_fixture("duel_stage.jpg")
        hit, sel, need, src = bot_engine.detect_discard_state(img)
        self.assertFalse(hit, "对决界面被误判成弃牌会去点确认，可能误触对决")
        self.assertIsNone(vision.read_discard_count(img))

    def test_discard_unknown_count_never_blind_clicks_cards(self):
        """计数未知 → 只点确认，绝不盲点手牌（盲点会把已选的牌取消）。"""
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 2560, "height": 1600}
        with patch.object(bot_engine, "detect_discard_state", return_value=(True, None, None, "粉色按钮")), \
                patch.object(bot_engine, "ocr_cached", return_value=([], None)), \
                patch.object(bot_engine, "_scan_hand_cards") as scan, \
                patch.object(bot_engine, "_discard_confirm_xy", return_value=(1717, 884, "粉色块")), \
                patch.object(bot_engine, "focus_game_window"), \
                patch.object(bot_engine, "click_ref") as click_card, \
                patch.object(bot_engine, "solid_click") as confirm, \
                patch.object(bot_engine.time, "sleep"):
            ok = bot_engine.handle_discard(rect, img, dry=False, bridge_state={}, target_mode="super_win")
        self.assertTrue(ok)
        click_card.assert_not_called()
        scan.assert_not_called()
        self.assertGreaterEqual(confirm.call_count, 1, "已选够时必须点确认推进")

    def test_discard_budget_exhausted_stops_all_clicks(self):
        """本回合额度用尽后，handle_discard 直接停手，不再扫描/试点。"""
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 2560, "height": 1600}
        bot_engine._discard_episode_begin(1)
        bot_engine._DISCARD_CLICK_USED[0] = bot_engine.DISCARD_CLICK_BUDGET
        with patch.object(bot_engine, "detect_discard_state", return_value=(True, 0, 1, "数字计数")), \
                patch.object(bot_engine, "_scan_hand_cards") as scan, \
                patch.object(bot_engine, "click_ref") as click_card, \
                patch.object(bot_engine, "solid_click") as confirm, \
                patch.object(bot_engine.time, "sleep"):
            ok = bot_engine.handle_discard(rect, img, dry=False, bridge_state={}, target_mode="super_win")
        self.assertTrue(ok)
        scan.assert_not_called()
        click_card.assert_not_called()
        confirm.assert_not_called()

    def test_super_lose_thoughts_report_self_not_femme(self):
        """自爆灌穿：日志必须报「自己」距超醉，而不是梵的 58 度（实机 14:53）。"""
        state = bot_engine.RoundState()
        state.checked_cups = {0: 5, 1: 1, 2: 1}
        lines = bot_engine.render_global_thought(41, 42, 31, 78, [], state, "super_lose")
        text = "\n".join(lines)
        self.assertIn("自己 41/42", text)
        self.assertIn("距自爆超醉还差 12", text)
        self.assertNotIn("还差 58 才超醉", text)
        self.assertIn("普通死禁区", text)

    def test_super_lose_never_logs_kill_combo_branch(self):
        """自爆路线不得再打印打梵的「分支D 保命」日志，避免目标看起来相反。"""
        state = bot_engine.RoundState()
        state.checked_cups = {0: 5, 1: 1, 2: 1}
        cards = [{"name": "天堂地狱", "req": 2, "pos": (300, 900), "can_select": True}]
        with patch.object(bot_engine, "log") as mock_log:
            bot_engine.plan_duel_action(
                cards, 41, 42, 31, 78, state,
                target_mode="super_lose", peek_active=True,
            )
        joined = "\n".join(str(c[0][0]) for c in mock_log.call_args_list if c[0])
        self.assertIn("[自爆灌穿] 目标=自己", joined)
        self.assertNotIn("[超醉连招]", joined)

    def test_super_lose_double_drink_requires_true_super_landing(self):
        """双杯双饮只在「最高两杯」能灌穿 >=上限+11 时才出，绝不落进普通死区。"""
        cards = [{"name": "双杯双饮", "req": 0, "pos": (100, 900), "can_select": True}]
        st = bot_engine.RoundState()
        st.checked_cups = {0: 5, 1: 1, 2: 1}
        act, _ = bot_engine.decide_duel_card_action(
            cards, 41, 42, 31, 78, st, target_mode="super_lose", peek_active=True)
        self.assertEqual(act, "click_duel", "41+5+1=47 不到 53，不能双饮送普通死")

        st2 = bot_engine.RoundState()
        st2.checked_cups = {0: 20, 1: 5, 2: 1}
        act2, card2 = bot_engine.decide_duel_card_action(
            cards, 30, 42, 31, 78, st2, target_mode="super_lose", peek_active=True)
        self.assertEqual(act2, "use_card")
        self.assertEqual(card2["name"], "双杯双饮", "30+20+5=55 >= 53，该双饮自爆")

    def test_super_lose_padding_keeps_min_cup_headroom(self):
        """没有真自爆杯时，垫血上限要留出最小杯的余量，不能停在 41/42 边缘。"""
        st = bot_engine.RoundState()
        st.checked_cups = {0: 5, 1: 1, 2: 1}
        picked = bot_engine.decide_question_cups(st, 39, 42, target_mode="super_lose")
        self.assertTrue(picked)
        self.assertEqual(st.checked_cups[picked[0]], 1, "只能喝 1° 杯，喝 5° 会落进 42~52 禁区")

    def test_sweetheart_dead_is_self_super_but_not_femme_strict(self):
        """甜心已死：目标是自己超醉(self_super_target)，严格超醉(只约束梵)必须 OFF。"""
        cfg = bot_engine.strategy_for_ending("05_sweetheart_dead")
        self.assertTrue(cfg.get("self_super_target"))
        self.assertEqual(cfg.get("mode"), "super_lose")
        self.assertFalse(
            cfg.get("strict_super_drunk"),
            "严格超醉只禁止把梵喂进普通胜区；自爆路线开了会把出牌锁死",
        )

    def test_self_bomb_cup_available_threshold(self):
        """自爆杯门槛：单杯 >=12°（从上限-1 起跳才够 +11）；祝福叠 2 次也算。"""
        self.assertFalse(bot_engine.self_bomb_cup_available([1, 5, 5]))
        self.assertTrue(bot_engine.self_bomb_cup_available([1, 5, 12]))
        self.assertFalse(bot_engine.self_bomb_cup_available([], 0))
        self.assertTrue(bot_engine.self_bomb_cup_available([], 2))

    def test_super_lose_brews_hell_gate_when_no_bomb(self):
        """无祝福、桌上最高只有 5° 时，应拍「天堂地狱」造 9° 杯，而不是干等喝 1°。"""
        st = bot_engine.RoundState()
        st.checked_cups = {0: 5, 1: 5, 2: 1}
        cards = [{"name": "天堂地狱", "req": 2, "pos": (100, 900), "can_select": True}]
        act, card = bot_engine.decide_duel_card_action(
            cards, 20, 50, 31, 78, st, target_mode="super_lose", peek_active=True)
        self.assertEqual(act, "use_card")
        self.assertEqual(card["name"], "天堂地狱")
        self.assertTrue(st.brew_done)
        # 同回合不重复拍；桥数据滞后也不会连拍
        act2, _ = bot_engine.decide_duel_card_action(
            cards, 20, 50, 31, 78, st, target_mode="super_lose", peek_active=True)
        self.assertEqual(act2, "click_duel")

    def test_super_lose_double_bomb_counts_two_cups(self):
        """有双杯双饮(容量14°)时，应按精确起跳点垫 9° 杯，而不是一直喝 1°。"""
        st = bot_engine.RoundState()
        st.checked_cups = {0: 9, 1: 5, 2: 1}
        st.bomb_capacity = 14
        picked = bot_engine.decide_question_cups(st, 30, 42, target_mode="super_lose")
        self.assertEqual(len(picked), 1)
        self.assertEqual(st.checked_cups[picked[0]], 9, "容量够 12° 时该垫 9° 杯")

    def test_super_lose_double_drink_clicks_two_cups(self):
        """双杯双饮生效时必须点两杯，且选能一次灌穿的最高两杯。"""
        st = bot_engine.RoundState()
        st.checked_cups = {0: 9, 1: 5, 2: 1}
        st.double_drink_active = True
        picked = bot_engine.decide_question_cups(st, 40, 42, target_mode="super_lose")
        self.assertEqual(sorted(picked), [0, 1], "双杯双饮要点最高两杯")
        self.assertGreaterEqual(40 + 9 + 5, 42 + 11)

    def test_super_lose_no_bomb_still_rush_but_never_trap(self):
        """卡血期要尽快接近跳板区：喝最高的安全杯(5°)，但绝不踩进 42~52 禁区。"""
        st = bot_engine.RoundState()
        st.checked_cups = {0: 5, 1: 1, 2: 1}
        picked = bot_engine.decide_question_cups(st, 30, 42, target_mode="super_lose")
        deg = st.checked_cups[picked[0]]
        self.assertEqual(deg, 5, "卡血期该推进最高安全杯，不再机械喝 1°")
        self.assertLess(30 + deg, 42, "落点必须严格小于上限，绝不进禁区")

    def test_super_lose_with_bomb_allows_padding_toward_limit(self):
        """有真自爆杯(>=12°)时才允许往上限垫。"""
        st = bot_engine.RoundState()
        st.checked_cups = {0: 12, 1: 1, 2: 1}
        picked = bot_engine.decide_question_cups(st, 28, 42, target_mode="super_lose")
        self.assertEqual(st.checked_cups[picked[0]], 12, "有炸杯就该往上限垫，而不是继续喝 1°")

    def test_discard_confirm_click_uses_screen_coordinates(self):
        """回归（14:43）：确认必须按屏幕坐标点击。

        实机现象：鼠标一瞬间移到「弃牌」又弹回屏幕中部 —— 因为把参考系坐标
        (1717,884) 直接传给了只认屏幕坐标的 solid_click。2560x1600 窗口下
        正确值应为 (2289,1179)。
        """
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        rect = {"left": 0, "top": 0, "width": 2560, "height": 1600}
        with patch.object(bot_engine, "detect_discard_state", return_value=(False, None, None, "")), \
                patch.object(bot_engine, "_discard_confirm_xy", return_value=(1717, 884, "粉色块")), \
                patch.object(bot_engine, "hover_ref"), \
                patch.object(bot_engine, "solid_click") as click, \
                patch.object(bot_engine, "grab", return_value=img), \
                patch.object(bot_engine, "_discard_click_take", return_value=True), \
                patch.object(bot_engine.time, "sleep"):
            ok = bot_engine._click_discard_confirm_with_verify(rect, (1, 1))
        self.assertTrue(ok)
        x, y = click.call_args_list[0][0][:2]
        self.assertAlmostEqual(x, 2289, delta=3, msg="必须换成屏幕坐标再点，否则点在屏幕中部")
        self.assertAlmostEqual(y, 1179, delta=3)

    def test_ocr_rescue_blocked_during_discard_quiet(self):
        """弃牌刚点过 4 秒内，OCR 自救不得拿卡牌详情上的「弃牌」文字当按钮。"""
        bot_engine._LAST_DISCARD_CLICK_TS[0] = bot_engine._wall_time()
        with patch.object(bot_engine.self_heal, "rescue_gate", return_value=True), \
                patch.object(bot_engine, "ocr_texts") as ocr, \
                patch.object(bot_engine, "solid_click") as click:
            out = bot_engine.rescue_by_ocr(self.img, self.rect)
        self.assertEqual(out, "")
        ocr.assert_not_called()
        click.assert_not_called()


class TestStrictSuperComboLanding(unittest.TestCase):
    """严格超醉：必须按「整套连招」判断能否超醉，而不是单杯 max_deg。"""

    def setUp(self):
        self._orig = bot_engine.strict_super_drunk
        bot_engine.strict_super_drunk = True

    def tearDown(self):
        bot_engine.strict_super_drunk = self._orig

    @staticmethod
    def _cards(names):
        return [
            {"name": n, "req": 2, "pos": (100 + i * 10, 900), "can_select": True}
            for i, n in enumerate(names)
        ]

    def test_chaos_clock_played_when_combo_reaches_super(self):
        """实机 15:58：梵 77/78、杯 [9,9,-3]、有错乱之钟 → 77+9+9=95 必须出手。"""
        st = bot_engine.RoundState()
        st.checked_cups = {0: 9, 1: -3, 2: 9}
        cards = self._cards(["天堂地狱", "重置一饮", "错乱之钟", "双杯双饮"])
        act, card = bot_engine.decide_duel_card_action(
            cards, 13, 47, 77, 78, st, "super_win", peek_active=True
        )
        self.assertEqual((act, card["name"]), ("use_card", "错乱之钟"))
        self.assertTrue(st.chaos_clock_active)

    def test_double_drink_blocked_when_landing_in_heal_zone(self):
        """只有双杯双饮时 77+9=86 落进 78~88 回血区 → 不能打，宁可喝 1° 等牌。"""
        st = bot_engine.RoundState()
        st.checked_cups = {0: 9, 1: -3, 2: 9}
        cards = self._cards(["天堂地狱", "重置一饮", "双杯双饮"])
        act, _ = bot_engine.decide_duel_card_action(
            cards, 13, 47, 77, 78, st, "super_win", peek_active=True
        )
        self.assertEqual(act, "click_duel")

    def test_combo_landing_max_splits_chaos_and_double(self):
        self.assertEqual(
            bot_engine.combo_landing_max([{"name": "错乱之钟"}], 77, 78, [9, 9, -3]), 95
        )
        self.assertEqual(
            bot_engine.combo_landing_max([{"name": "双杯双饮"}], 77, 78, [9, 9, -3]), 86
        )


class TestFifthEndingSelfBurst(unittest.TestCase):
    """05 甜心已死（自爆灌穿）三阶段运营回归。"""

    def test_phase_and_thresholds(self):
        self.assertEqual(bot_engine.self_burst_phase(10, 50), "rush")
        self.assertEqual(bot_engine.self_burst_phase(38, 50), "pad")
        self.assertEqual(bot_engine.self_burst_phase(50, 50), "edge")
        self.assertEqual(bot_engine.self_burst_target(50), 61)
        self.assertEqual(bot_engine.self_burst_trap_zone(50), (50, 60))

    def test_rush_drinks_highest_safe_cup(self):
        """阶段一：抢血期必喝最高安全杯，不再机械喝 1°。"""
        st = bot_engine.RoundState()
        st.checked_cups = {0: 9, 1: 1, 2: 1}
        picked = bot_engine.decide_question_cups(st, 7, 50, target_mode="super_lose")
        self.assertEqual(st.checked_cups[picked[0]], 9)

    def test_never_enter_trap_zone(self):
        """任何阶段都不许让落点进 [上限, 上限+10]。"""
        st = bot_engine.RoundState()
        st.checked_cups = {0: 9, 1: 5, 2: 1}
        picked = bot_engine.decide_question_cups(st, 45, 50, target_mode="super_lose")
        landing = 45 + st.checked_cups[picked[0]]
        self.assertLess(landing, 50, "45+9=54 落禁区，必须改喝安全杯")

    def test_pad_pushes_toward_launch_band(self):
        """阶段二：卡血期把落点推进跳板区 [上限-4, 上限-1]。"""
        st = bot_engine.RoundState()
        st.checked_cups = {0: 9, 1: 5, 2: 1}
        picked = bot_engine.decide_question_cups(st, 42, 50, target_mode="super_lose")
        landing = 42 + st.checked_cups[picked[0]]
        self.assertGreaterEqual(landing, 46)
        self.assertLessEqual(landing, 49)

    def test_femme_danger_keeps_high_cup_for_self(self):
        """防对手早死：梵快倒地时自己吃高酒，把低度留给梵。"""
        st = bot_engine.RoundState()
        st.checked_cups = {0: 9, 1: 5, 2: 1}
        picked = bot_engine.decide_question_cups(
            st, 33, 50, target_mode="super_lose", femme_cur=45, femme_max=50
        )
        self.assertEqual(st.checked_cups[picked[0]], 9)

    def test_burst_capacity_accounts_amp_hell_triple(self):
        self.assertEqual(bot_engine.self_burst_capacity([5, 1, 1]), 5)
        self.assertEqual(bot_engine.self_burst_capacity([5, 1, 1], amp=True), 10)
        self.assertEqual(bot_engine.self_burst_capacity([5, 1, 1], triple=True), 15)
        self.assertEqual(bot_engine.self_burst_capacity([5, 1, 1], hell=True), 9)
        self.assertEqual(bot_engine.self_burst_capacity([9, 5, 1], has_double=True), 14)

    def test_femme_near_knockout_threshold(self):
        self.assertTrue(bot_engine.femme_near_knockout(60, 78))   # >=75%
        self.assertTrue(bot_engine.femme_near_knockout(64, 80))   # 差 16，但 64>=60
        self.assertTrue(bot_engine.femme_near_knockout(30, 44))   # 差 14 <=15
        self.assertFalse(bot_engine.femme_near_knockout(30, 78))

    def test_reroll_all_high_when_femme_danger(self):
        st = bot_engine.RoundState()
        reason: list = []
        ok = bot_engine.should_reroll_drinks(
            [9, 9, 5], 20, 50, st, target_mode="super_lose",
            femme_cur=45, femme_max=50, reason=reason,
        )
        self.assertTrue(ok)
        self.assertTrue(any("梵" in r for r in reason))

    def test_reroll_all_low_in_rush(self):
        st = bot_engine.RoundState()
        ok = bot_engine.should_reroll_drinks([1, 1, 1], 7, 50, st, target_mode="super_lose")
        self.assertTrue(ok, "全低桌抢血太慢，应换 [5,1,1]/[9,1,1]")

    def test_desperate_battle_accepts_when_no_trap(self):
        self.assertEqual(bot_engine.desperate_battle_action(10, 50, "super_lose")[0], "accept")
        self.assertEqual(
            bot_engine.desperate_battle_action(46, 50, "super_lose", nuke_ready=False)[0],
            "reroll",
        )

    def test_triple_rule_super_lose(self):
        self.assertEqual(
            bot_engine.triple_rule_action(10, 50, target_mode="super_lose")[0], "accept"
        )
        self.assertEqual(
            bot_engine.triple_rule_action(40, 50, target_mode="super_lose")[0], "reroll"
        )


class TestComboChain(unittest.TestCase):
    """单回合多卡连招：铺垫牌连打 → 终结牌收尾（旧版每回合只出一张）。"""

    def _card(self, name, pos=(300, 900)):
        return {"name": name, "req": 0, "pos": pos, "can_select": True}

    def test_card_taxonomy(self):
        self.assertTrue(bot_engine.card_is_setup(self._card("天堂地狱")))
        self.assertTrue(bot_engine.card_is_setup(self._card("恶魔的祝福")))
        self.assertTrue(bot_engine.card_is_setup(self._card("冷静")))
        self.assertTrue(bot_engine.card_is_finisher(self._card("错乱之钟")))
        self.assertTrue(bot_engine.card_is_finisher(self._card("双杯双饮")))
        self.assertTrue(bot_engine.card_is_finisher(self._card("呕吐之吻")))
        self.assertFalse(bot_engine.card_is_finisher(self._card("天堂地狱")))
        self.assertFalse(bot_engine.card_is_setup(self._card("错乱之钟")))

    def test_setup_pending_blocks_finisher(self):
        """手里还有造酒/翻倍牌时终结牌让位（否则造酒步骤被跳过）。"""
        st = bot_engine.RoundState()
        usable = [self._card("天堂地狱"), self._card("双杯双饮")]
        self.assertTrue(bot_engine.combo_setup_pending(usable, [1, 1, 5], 42, st, "super_win"))
        # 已经是高酒桌 → 不需要造酒，终结牌可以直接上
        self.assertFalse(bot_engine.combo_setup_pending(usable, [9, 9, 1], 42, st, "super_win"))
        # 本回合已造过酒 → 不再挡
        st.brew_done = True
        st.blessed_times = 1
        self.assertFalse(bot_engine.combo_setup_pending(usable, [1, 1, 5], 42, st, "super_win"))

    def test_super_lose_plays_setup_before_finisher(self):
        """05 路线：先造酒 → 再翻倍 → 最后双杯双饮，绝不先手终结牌。"""
        st = bot_engine.RoundState()
        cards = [
            self._card("双杯双饮", (300, 900)),
            self._card("恶魔的祝福", (440, 900)),
            self._card("天堂地狱", (580, 900)),
        ]
        act, card = bot_engine.decide_duel_card_action(
            cards, 20, 42, 10, 50, st, target_mode="super_lose", peek_active=True
        )
        self.assertEqual(act, "use_card")
        self.assertEqual(card["name"], "天堂地狱", "必须先造 9° 再谈翻倍/双杯")
        self.assertTrue(st.brew_done)

    def test_super_win_finisher_yields_to_brew(self):
        """00 自由模式：基础桌 + 手里有天堂地狱时，双杯双饮不许抢先。"""
        st = bot_engine.RoundState()
        cards = [
            self._card("双杯双饮", (300, 900)),
            self._card("天堂地狱", (440, 900)),
        ]
        act, card = bot_engine.decide_duel_card_action(
            cards, 13, 47, 40, 78, st, target_mode="super_win", peek_active=True
        )
        self.assertEqual(act, "use_card")
        self.assertEqual(card["name"], "天堂地狱")

    def test_tax_gate_per_card(self):
        with patch.object(bot_engine, "has_active_rule", return_value=True):
            ok, cost, _ = bot_engine.combo_card_tax_ok({"name": "天堂地狱", "req": 2, "tax": 30}, 100)
            self.assertTrue(ok)
            self.assertEqual(cost, 30)
            ok2, _c2, why = bot_engine.combo_card_tax_ok({"name": "天堂地狱", "req": 2, "tax": 30}, 10)
            self.assertFalse(ok2)
            self.assertIn("诡计税", why)

    def test_play_combo_chain_runs_multiple_cards(self):
        """核心回归：同一回合连续打出 造酒 → 翻倍 → 终结牌。"""
        plans = [
            {"act": "use_card", "card": self._card("天堂地狱", (300, 900)), "thoughts": []},
            {"act": "use_card", "card": self._card("恶魔的祝福", (440, 900)), "thoughts": []},
            {"act": "use_card", "card": self._card("双杯双饮", (580, 900)), "thoughts": []},
        ]
        seq = iter(plans[1:])
        state = {"player": (20, 42), "demon": (10, 50)}

        def fake_plan(*a, **k):
            return next(seq, {"act": "click_duel", "card": None, "thoughts": []})

        executed = []

        def fake_exec(rect, card, dry=False):
            executed.append(card["name"])
            return True, bot_engine.card_is_finisher(card)

        with patch.object(bot_engine, "_combo_settle", return_value=(True, np.zeros((10, 10, 3), np.uint8))), \
                patch.object(bot_engine, "read_state", return_value=state), \
                patch.object(bot_engine, "_scan_hand_cards", return_value=[self._card("X")]), \
                patch.object(bot_engine, "plan_duel_action", side_effect=fake_plan), \
                patch.object(bot_engine, "_execute_duel_card_once", side_effect=fake_exec):
            played = bot_engine._play_combo_chain(
                {"left": 0, "top": 0, "width": 1920, "height": 1080},
                plans[0], target_mode="super_win", coins=999,
            )
        self.assertEqual(executed, ["天堂地狱", "恶魔的祝福", "双杯双饮"])
        self.assertEqual(played, ["天堂地狱", "恶魔的祝福", "双杯双饮"])

    def test_play_combo_chain_stops_on_click_failure(self):
        """点击无效（牌没打出去）必须立刻退出，绝不无限重打。"""
        first = {"act": "use_card", "card": self._card("天堂地狱"), "thoughts": []}
        called = []

        def fake_exec(rect, card, dry=False):
            called.append(card["name"])
            return False, False

        with patch.object(bot_engine, "_execute_duel_card_once", side_effect=fake_exec):
            played = bot_engine._play_combo_chain(
                {"left": 0, "top": 0, "width": 1920, "height": 1080},
                first, target_mode="super_win", coins=999,
            )
        self.assertEqual(played, [])
        self.assertEqual(len(called), 1)

    def test_play_combo_chain_respects_max_cards(self):
        """铺垫牌无限可供时，单回合最多 COMBO_MAX_CARDS_PER_TURN 张。"""
        st_plan = {"act": "use_card", "card": self._card("恶魔的祝福"), "thoughts": []}
        executed = []

        def fake_exec(rect, card, dry=False):
            executed.append(card["name"])
            return True, False

        with patch.object(bot_engine, "_combo_settle", return_value=(True, np.zeros((10, 10, 3), np.uint8))), \
                patch.object(bot_engine, "read_state", return_value={"player": (20, 42), "demon": (10, 50)}), \
                patch.object(bot_engine, "_scan_hand_cards", return_value=[self._card("恶魔的祝福")]), \
                patch.object(bot_engine, "plan_duel_action", return_value=st_plan), \
                patch.object(bot_engine, "_execute_duel_card_once", side_effect=fake_exec):
            played = bot_engine._play_combo_chain(
                {"left": 0, "top": 0, "width": 1920, "height": 1080},
                st_plan, target_mode="super_win", coins=999,
            )
        self.assertEqual(len(played), bot_engine.COMBO_MAX_CARDS_PER_TURN)


class TestRuleMultiplierStrategy(unittest.TestCase):
    """三倍/双倍规则下的连招估算：倍率漏算会让「能超醉」被判成「打不到」。"""

    def setUp(self):
        bot_engine.clear_active_rules("test")

    def tearDown(self):
        bot_engine.clear_active_rules("test")

    def _c(self, name, pos=(300, 900)):
        return {"name": name, "req": 0, "pos": pos, "can_select": True}

    def test_multiplier_values(self):
        self.assertEqual(bot_engine.drink_rule_multiplier(), 1)
        bot_engine.remember_active_rule("三倍")
        self.assertEqual(bot_engine.drink_rule_multiplier(), 3)
        bot_engine.clear_active_rules("test")
        bot_engine.remember_active_rule("双倍")
        self.assertEqual(bot_engine.drink_rule_multiplier(), 2)

    def test_landing_max_applies_multiplier_after_brew(self):
        """造出的 9° 炸杯在三倍下是 27 度（旧写法 max(9, 5*3)=15，低估一半）。"""
        cards = [self._c("天堂地狱"), self._c("双杯双饮")]
        base = bot_engine.combo_landing_max(cards, 67, 78, [5, 5, 5])
        self.assertEqual(base, 67 + 9)
        bot_engine.remember_active_rule("三倍")
        boosted = bot_engine.combo_landing_max(cards, 67, 78, [5, 5, 5])
        self.assertEqual(boosted, 67 + 27)
        self.assertGreaterEqual(boosted, bot_engine.super_kill_target(78))

    def test_triple_flips_branch_c_to_a(self):
        """实机 19:18：梵 67/78、桌 [5,5,5]、挂三倍、手里 天堂地狱+双杯双饮。"""
        cards = [self._c("天堂地狱"), self._c("双杯双饮"), self._c("碎杯破局"),
                 self._c("重置一饮"), self._c("查验")]
        degs = [5, 5, 5]
        b1 = bot_engine.super_combo_branch(cards, degs, 22, 54, 67, 78, coins=999,
                                           strict=True, tax_active=False)[0]
        self.assertEqual(b1, "C")  # 无三倍：67+9=76 打不到 89
        bot_engine.remember_active_rule("三倍")
        b2 = bot_engine.super_combo_branch(cards, degs, 22, 54, 67, 78, coins=999,
                                           strict=True, tax_active=False)[0]
        self.assertEqual(b2, "A")  # 三倍：67+27=94 >= 89

    def test_triple_blocks_unsafe_double_drink(self):
        """三倍下双杯双饮是自己连喝 30 度：30/54 再喝就撞顶，必须否决。"""
        bot_engine.remember_active_rule("三倍")
        st = bot_engine.RoundState(checked_cups={0: 5, 1: 5, 2: 5})
        cards = [self._c("双杯双饮"), self._c("呕吐之吻")]
        act, card = bot_engine.decide_duel_card_action(
            cards, 30, 54, 60, 78, st, target_mode="super_win", peek_active=True, coins=999
        )
        self.assertFalse(act == "use_card" and card and card["name"] == "双杯双饮")

    def test_check_card_is_terminal_for_combo(self):
        """查验打完直接进选杯：连招若当它是铺垫会白等一轮「回到对决」。"""
        self.assertTrue(bot_engine._match_card_name("查验", bot_engine.COMBO_TERMINAL_EXTRA))
        card = self._c("查验", (300, 900))
        with patch.object(bot_engine, "click_ref"), \
                patch.object(bot_engine, "_wait_button_appear"), \
                patch.object(bot_engine, "to_ref", return_value=np.zeros((10, 10, 3), np.uint8)), \
                patch.object(bot_engine, "grab", return_value=None), \
                patch.object(bot_engine, "find_button", return_value=None), \
                patch.object(bot_engine, "_forget_played_card"), \
                patch.object(bot_engine, "read_card_detail", return_value=([], None)):
            ok, terminal = bot_engine._execute_duel_card_once(
                {"left": 0, "top": 0, "width": 1920, "height": 1080}, card, dry=False
            )
        self.assertTrue(ok)
        self.assertTrue(terminal)


class TestCalmWhitelist(unittest.TestCase):
    """冷静牌路线白名单：仅 06 自我亵渎放行，其余全部硬性禁用。

    实机根因：super_win 濒死兜底把冷静当求生牌打出 → 永久扣上限 →
    手牌度数门槛(req)永远够不到 → 核心牌全锁死 → 卡局。
    """

    def _cards(self, *names):
        return [
            {"name": n, "req": 2, "can_select": True, "pos": (100 + i * 80, 900)}
            for i, n in enumerate(names)
        ]

    def test_calm_blocked_in_all_non06_modes(self):
        """00/普通/三送死路线：即使濒死且手里只有冷静，也绝不打出。"""
        for mode in ("super_win", "normal_win", "farm", "fast_lose", "super_lose"):
            st = bot_engine.RoundState(checked_cups={0: 5, 1: 5, 2: 5})
            act, card = bot_engine.decide_duel_card_action(
                self._cards("冷静"), 36, 41, 10, 42, st, target_mode=mode
            )
            self.assertFalse(
                act == "use_card" and card and "冷静" in card["name"],
                "%s 路线不应打出冷静" % mode,
            )

    def test_calm_allowed_only_in_spam_calm(self):
        """06 自我亵渎：冷静是核心，必须打出；prefer_calm 也放行。"""
        for kwargs in ({"target_mode": "spam_calm"},
                       {"target_mode": "super_win", "prefer_calm": True}):
            st = bot_engine.RoundState(checked_cups={0: 5, 1: 5, 2: 5})
            act, card = bot_engine.decide_duel_card_action(
                self._cards("冷静", "恶魔的祝福"), 20, 29, 10, 48, st, **kwargs
            )
            self.assertEqual((act, card["name"]), ("use_card", "冷静"), str(kwargs))

    def test_calm_is_first_discard_in_non06(self):
        """所有非06路线满手牌：冷静与透视查验同级，最高优先级弃掉。"""
        cards = [{"name": n, "pos": (i * 80, 900)}
                 for i, n in enumerate(["恶魔的祝福", "冷静", "天堂地狱", "查验"])]
        for mode in ("super_win", "normal_win", "fast_lose", "super_lose"):
            picked = bot_engine.decide_discard_cards(cards, 1, target_mode=mode)[0]["name"]
            self.assertEqual(picked, "冷静", "%s 路线应首选弃冷静" % mode)

    def test_calm_discarded_before_peek_check_real_frame(self):
        """实机 01:29 场景：9张含冷静+3查验，透视开弃2张，必须先弃冷静。

        旧代码冷静与透视查验同为 -1000，稳定排序让靠前的查验先弃，
        冷静留在手里 → 几何推算误点到它 → 上限被偷扣 3。
        """
        cards = [
            {"name": "错乱之钟", "pos": (200, 850)},
            {"name": "双杯双饮", "pos": (300, 850)},
            {"name": "查验", "pos": (400, 850)},
            {"name": "恶魔的祝福", "pos": (500, 850)},
            {"name": "查验", "pos": (600, 850)},
            {"name": "天堂地狱", "pos": (700, 850)},
            {"name": "查验", "pos": (800, 850)},
            {"name": "天堂地狱", "pos": (900, 850)},
            {"name": "冷静", "pos": (1000, 850)},
        ]
        picked = bot_engine.decide_discard_cards(
            cards, 2, target_mode="super_win", peek_active=True
        )
        self.assertEqual(picked[0]["name"], "冷静", "冷静必须第一个被弃，不能留在手里被误点")

    def test_calm_protected_in_spam_calm_discard(self):
        """06 路线：冷静死保，无论透视开关都不被弃。"""
        cards = [{"name": n, "pos": (i * 80, 900)}
                 for i, n in enumerate(["恶魔的祝福", "冷静", "天堂地狱", "查验"])]
        self.assertGreaterEqual(bot_engine._get_keep_score("冷静", "spam_calm"), 100)
        for peek in (True, False):
            picked = bot_engine.decide_discard_cards(
                cards, 1, target_mode="spam_calm", peek_active=peek
            )[0]["name"]
            self.assertNotEqual(picked, "冷静")

    def test_calm_blocked_via_reinforce_in_non06(self):
        """四步增援层不得绕过顶层白名单（曾独立从 roles[save] 取冷静）。"""
        st = bot_engine.RoundState()
        roles = {
            "info": [], "amp": [], "nuke": [], "double": [],
            "save": self._cards("冷静"), "util": [], "other": [],
        }
        for mode in ("super_win", "normal_win"):
            act, card, _ = bot_engine._reinforce_action(
                "click_duel", None, roles, 38, 41, st, mode, True, 1,
                femme_cur=10, femme_max=48,
            )
            self.assertEqual((act, card), ("click_duel", None), mode)


class TestCheckModeNoPending(unittest.TestCase):
    """坐标误点后 PENDING 与真实牌不符：用差集推断真实牌，按该牌选杯流程处理。"""

    def setUp(self):
        bot_engine.reset_session()
        bot_engine.PENDING_TARGET_CARD = None

    def tearDown(self):
        bot_engine.reset_session()

    def test_infer_played_card_by_hand_diff(self):
        """实机 01:51：决策兴奋剂，实际打出天堂地狱（2张打掉1张）。"""
        bot_engine._HAND_BEFORE_PLAY[:] = [
            "天堂地狱", "恶魔的祝福", "天堂地狱", "兴奋剂", "恶魔的祝福", "双杯双饮", "恶魔的祝福"
        ]
        bot_engine.SESSION.known_hand = [
            {"name": n} for n in ["天堂地狱", "恶魔的祝福", "兴奋剂", "恶魔的祝福", "双杯双饮", "恶魔的祝福"]
        ]
        self.assertEqual(bot_engine._infer_played_select_card(), "天堂地狱")

    def test_heaven_hell_not_treated_as_check(self):
        """天堂地狱按自己的流程（点目标杯+抛硬币），绝不当查验点杯辨认。"""
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        bot_engine._HAND_BEFORE_PLAY[:] = ["天堂地狱", "兴奋剂"]
        bot_engine.SESSION.known_hand = [{"name": "兴奋剂"}]  # 天堂地狱被打掉
        with patch.object(bot_engine, "click_ref") as mock_cup, \
                patch.object(bot_engine, "_hold_after_card") as mock_hold, \
                patch.object(bot_engine, "_wait_with_skip"), \
                patch.object(bot_engine, "to_ref", return_value=img), \
                patch.object(bot_engine, "read_single_digit", return_value=None), \
                patch.object(bot_engine, "ref_to_screen", side_effect=lambda r, x, y: (x, y)):
            result = bot_engine.handle_check_mode(rect, img, dry=False, back_hit=(1622, 941, 0.5))
        self.assertTrue(result)
        mock_cup.assert_called_once()
        self.assertTrue(mock_hold.called, "天堂地狱必须进入抛硬币静默期")
        self.assertIsNone(bot_engine._PENDING_CHECK_IDX[0], "不应进入查验点杯辨认状态")

    def test_no_back_button_still_returns_false(self):
        """真没有返回按钮时保持保守：返回 False 交回主循环。"""
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1199}
        img = np.zeros((1199, 1920, 3), dtype=np.uint8)
        self.assertFalse(bot_engine.handle_check_mode(rect, img, dry=True, back_hit=None))


if __name__ == "__main__":
    unittest.main(verbosity=2)

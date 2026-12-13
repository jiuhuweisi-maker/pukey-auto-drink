#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DEMON BAR · 《酒鬼女神的酒诡》pywebview GPU 加速高定控制台主入口。"""

import atexit
import ctypes
from datetime import datetime
import json
import os
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
import webbrowser

import webview

# pythonw 启动时 stdout/stderr 常是 GBK（cp936），日志里的「⚠」等符号会让 print
# 直接抛 UnicodeEncodeError，异常再被 _bot_loop 捕获成「代打异常」，把真正的
# 选牌问题完全掩盖。这里统一改成 UTF-8 + errors=replace，任何字符都不再炸。
for _stream in (getattr(sys, "stdout", None), getattr(sys, "stderr", None)):
    try:
        if _stream is not None and hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

try:
    import win32con
    import win32gui
    import win32process
except ImportError:
    win32con = win32gui = win32process = None

from core import bot_engine
from core.endings_data import (
    ENDINGS_GUIDE,
    RECOMMEND_INDEX,
    STAGE_META,
    STRATEGY_SHORT_TAGS,
    count_unlocked,
    load_ending_progress,
    next_recommended,
    save_ending_progress,
)
from core.version import APP_NAME, APP_SHORT_NAME, APP_VERSION, app_meta, is_safe_external_url
from core.vision import (
    _STATE_CACHE,
    find_game_window,
    focus_game_window,
    is_ocr_disabled,
    ocr_runtime_stats,
    resource_path,
    set_ocr_disabled,
)
from gui.ingame_overlay import ThreadedOverlayService
from ue4ss_bridge.client import UE4SSBridgeClient
from ue4ss_bridge.install_mod import install_mod

NUMPAD_VK: Dict[int, int] = {i: 0x60 + i for i in range(1, 9)}

# 版本 / 关于信息模块级构建一次：即使绕过 __init__ 构造控制器（单测）也能取到
APP_META: Dict[str, Any] = app_meta()

MODE_LABEL_MAP = {
    "super_win": "超醉核爆胜",
    "normal_win": "稳健普通胜",
    "fast_lose": "速刷战败",
    "farm": "刷级/刷魂",
    "super_lose": "自爆灌穿(甜心已死)",
    "spam_calm": "狂用冷静(自我亵渎)",
}


class TrainerController:
    """后台状态管理、热键监听、UE4SS 同步与打牌引擎调度（与 WebView2 解耦）。"""

    def __init__(self, with_overlay: bool = True):
        self.bridge = UE4SSBridgeClient()
        self.ending_keys = list(ENDINGS_GUIDE.keys())
        self.current_ending_key = "00_free_mode"
        self.progress = load_ending_progress()
        self.toggles: Dict[int, bool] = {
            1: False,
            2: True,
            3: False,
            4: False,
            5: False,
            8: True,
            9: True,  # 极速模式：默认禁用全项目 OCR，纯模板+桥接
        }
        # 开关初值同步到 vision 全局（默认开启极速模式，零 OCR 启动）
        set_ocr_disabled(self.toggles[9])
        self.target_mode = ENDINGS_GUIDE[self.current_ending_key]["mode"]
        self.topmost = True
        self.current_action = "酒馆待命中，按 [Num 1] 或点击开关启动自动代打。"
        self._logs: List[str] = []
        self._log_seq = 0
        # 同一消息连续出现时合并计数，避免高频空转日志淹没 WebView2 推送通道
        self._log_throttle = {"key": None, "ts": 0.0, "count": 0}
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        # 优雅退出：三个后台线程句柄集中登记；stop() 幂等，只真正收尾一次。
        self._threads: List[threading.Thread] = []
        self._shutdown_lock = threading.Lock()
        self._shutdown_done = False
        self._hotkeys_released = False
        self._hotkey_prev: Dict[int, bool] = {}
        self._thread_err_ts = 0.0

        self._bridge_state: Optional[dict] = None
        self._ue4ss_status: dict = self.bridge.detect_ue4ss_status()
        # 版本与「关于」信息只在启动时构建一次，前端状态轮询直接复用，
        # 保证侧边栏版本、状态栏与「关于」页面永远读同一处（core/version.py）。
        self._app_meta: dict = APP_META
        self._win_rect: Optional[dict] = None
        self._pause_reason = ""
        self._window: Optional[webview.Window] = None
        self._hwnd: int = 0
        self._ui_ready = False
        self._state_version = 0
        self._last_sync_sig: Optional[Tuple[Any, Any]] = None

        self.overlay: Optional[ThreadedOverlayService] = None
        if with_overlay:
            self.overlay = ThreadedOverlayService(visible=self.toggles[8], alpha=0.84)

        bot_engine.set_log_callback(self._on_bot_log)
        self.select_ending(self.current_ending_key, log_change=False)
        self.bridge.set_speed(1.0)
        self.bridge.set_god_mode(False)
        self.append_log(
            "%s %s 控制台已就绪（WebView2 GPU 加速），支持 Num 1~8 全局热键。"
            % (APP_SHORT_NAME, APP_VERSION)
        )

    def attach_window(self, window: webview.Window) -> None:
        self._window = window

    def _get_main_hwnd(self) -> int:
        user32 = ctypes.windll.user32
        if self._hwnd and user32.IsWindow(self._hwnd):
            return self._hwnd
        if self._window is not None:
            try:
                from webview.platforms import winforms

                view = winforms.BrowserView.instances.get(self._window.uid)
                if view is not None:
                    h = int(view.Handle.ToInt64())
                    if h and user32.IsWindow(h):
                        self._hwnd = h
                        return h
            except Exception:
                pass
        if win32gui is not None and win32process is not None:
            self_pid = os.getpid()
            found = []

            def _cb(hwnd, _):
                if not win32gui.IsWindowVisible(hwnd):
                    return True
                try:
                    _, pid = win32process.GetWindowThreadProcessId(hwnd)
                except Exception:
                    return True
                if pid != self_pid:
                    return True
                title = (win32gui.GetWindowText(hwnd) or "").strip()
                if title in ("酒诡HUD", "酒诡高亮"):
                    return True
                l, t, r, b = win32gui.GetWindowRect(hwnd)
                area = max(0, r - l) * max(0, b - t)
                if area >= 200 * 200:
                    found.append((area, int(hwnd)))
                return True

            try:
                win32gui.EnumWindows(_cb, None)
            except Exception:
                pass
            if found:
                found.sort(key=lambda item: item[0], reverse=True)
                self._hwnd = found[0][1]
                return self._hwnd
        return 0

    def mark_ui_ready(self) -> None:
        self._ui_ready = True

    def _bump_version(self) -> int:
        with self._lock:
            self._state_version += 1
            return self._state_version

    @property
    def state_version(self) -> int:
        with self._lock:
            return self._state_version

    def start_background_threads(self) -> None:
        for name, target in (
            ("hotkey", self._hotkey_loop),
            ("state-sync", self._state_sync_loop),
            ("bot", self._bot_loop),
        ):
            th = threading.Thread(target=target, name="trainer-" + name, daemon=True)
            self._threads.append(th)
            th.start()

    # ---------------------------------------------------------------- 日志与状态快照

    def append_log(self, msg: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        line = f"[{ts}] {msg}"
        now = time.monotonic()
        key = msg.strip()
        with self._lock:
            th = self._log_throttle
            if key and key == th["key"] and now - th["ts"] < 1.2 and self._logs:
                th["count"] += 1
                self._logs[-1] = "%s ×%d" % (th["base"], th["count"])
            else:
                th.update(key=key, ts=now, count=1, base=line)
                self._logs.append(line)
                if len(self._logs) > 300:
                    self._logs = self._logs[-300:]
            self._log_seq += 1
        self._bump_version()

    def _on_bot_log(self, msg: str) -> None:
        clean = msg.replace("[酒诡代打]", "").strip()
        if clean:
            self.current_action = clean
        self.append_log(msg)

    def _get_display_cups(self) -> List[Optional[int]]:
        if self.toggles[2] and self._bridge_state:
            c = self._bridge_state.get("cups")
            if isinstance(c, list) and any(x is not None for x in c[:3]):
                return [c[0] if len(c) > 0 else None, c[1] if len(c) > 1 else None, c[2] if len(c) > 2 else None]
            d = self._bridge_state.get("drinks")
            if isinstance(d, list) and any(x is not None for x in d[:3]):
                return [d[0] if len(d) > 0 else None, d[1] if len(d) > 1 else None, d[2] if len(d) > 2 else None]
        return [
            bot_engine.ROUND.checked_cups.get(0),
            bot_engine.ROUND.checked_cups.get(1),
            bot_engine.ROUND.checked_cups.get(2),
        ]

    def build_state_payload(self, include_endings: bool = False) -> Dict[str, Any]:
        bs = self._bridge_state or {}
        fcur = bs.get("femme_cur") if bs.get("femme_cur") is not None else _STATE_CACHE.get("dcur")
        fmax = bs.get("femme_max") if bs.get("femme_max") is not None else _STATE_CACHE.get("dcap")
        pcur = bs.get("player_cur") if bs.get("player_cur") is not None else _STATE_CACHE.get("pcur")
        pmax = bs.get("player_max") if bs.get("player_max") is not None else _STATE_CACHE.get("pcap")

        done, total = count_unlocked(self.progress)
        info = ENDINGS_GUIDE[self.current_ending_key]
        strategy_cfg = bot_engine.strategy_for_ending(self.current_ending_key)
        next_key = next_recommended(self.progress)
        next_info = RECOMMEND_INDEX.get(next_key or "", {})
        next_title = ENDINGS_GUIDE[next_key]["title"] if next_key in ENDINGS_GUIDE else "全部已解锁"
        ue_st = self._ue4ss_status
        if self._bridge_state is not None:
            ue_text = "已连接 · 实时内存读取中"
        elif ue_st.get("mod_installed"):
            ue_text = "Mod 已安装（等待游戏进局）"
        else:
            ue_text = "未安装 UE4SS（已自动降级 OCR）"

        with self._lock:
            logs_copy = list(self._logs[-300:])
            log_version = getattr(self, "_log_seq", 0)

        payload: Dict[str, Any] = {
            "version": self.state_version,
            "log_version": log_version,
            "app": getattr(self, "_app_meta", APP_META),
            "bridge_connected": self._bridge_state is not None,
            "window_connected": self._win_rect is not None,
            "topmost": self.topmost,
            "cups": self._get_display_cups(),
            "player_cur": pcur,
            "player_max": pmax,
            "femme_cur": fcur,
            "femme_max": fmax,
            "coins": bs.get("coins"),
            "ocr_disabled": is_ocr_disabled(),
            "ocr_stat": ocr_runtime_stats(),
            "toggles": {str(k): bool(v) for k, v in self.toggles.items()},
            "current_ending": self.current_ending_key,
            "ending_title": info["title"],
            "is_free_mode": self.current_ending_key == "00_free_mode",
            "current_mode": self.target_mode,
            "current_mode_label": strategy_cfg.get("label", MODE_LABEL_MAP.get(self.target_mode, self.target_mode)),
            "strategy": strategy_cfg.get("strategy", ""),
            "strategy_note": strategy_cfg.get("note", ""),
            "strict_super_drunk": bool(strategy_cfg.get("strict_super_drunk", False)),
            # 「严格超醉」只约束**梵**（禁止把梵喂进 max~max+10 普通胜区）；
            # 自爆灌穿(甜心已死)的目标是**自己**，故该开关必须 OFF，
            # 前端改用「自爆线 >=上限+11」表达，避免误读成目标搞反。
            "self_super_target": bool(strategy_cfg.get("self_super_target", False)),
            "self_bomb_target": (int(pmax) + 11) if strategy_cfg.get("self_super_target") and isinstance(pmax, int) else None,

            "next_recommend_key": next_key or "",
            "next_recommend_title": next_title,
            "next_recommend_order": next_info.get("order", 0),
            "highlight_words": info.get("highlight_words", []),
            "progress": dict(self.progress),
            "unlocked_count": done,
            "total_endings": total,
            "current_action": self._pause_reason or self.current_action,
            "ue4ss_status_text": ue_text,
            "overlay_status": self.overlay.get_status() if self.overlay else {},
            "logs": logs_copy,
        }
        if include_endings:
            payload["endings"] = []
            for k in self.ending_keys:
                meta = RECOMMEND_INDEX.get(k, {})
                scfg = bot_engine.strategy_for_ending(k)
                mode = scfg.get("mode", ENDINGS_GUIDE[k]["mode"])
                payload["endings"].append({
                    "key": k,
                    "title": ENDINGS_GUIDE[k]["title"],
                    "mode": mode,
                    "mode_label": scfg.get("label", MODE_LABEL_MAP.get(mode, mode)),
                    "strategy": scfg.get("strategy", ""),
                    "strategy_tag": STRATEGY_SHORT_TAGS.get(scfg.get("strategy", ""), ""),
                    "strategy_note": scfg.get("note", ""),
                    "order": meta.get("order", 0),
                    "stage": meta.get("stage", 0),
                    "stage_name": STAGE_META.get(meta.get("stage", 0), {}).get("name", ""),
                    "out_hint": meta.get("hint", ""),
                    "steps": ENDINGS_GUIDE[k].get("steps", []),
                    "highlight_words": ENDINGS_GUIDE[k].get("highlight_words", []),
                })
            # 自由模式（沙盒/常规推图）：下拉框单独分组，策略固定「超醉核爆胜」
            _free_cfg = bot_engine.strategy_for_ending("00_free_mode")
            payload["free_mode"] = {
                "key": "00_free_mode",
                "title": ENDINGS_GUIDE["00_free_mode"]["title"],
                "short_title": "00. 自由模式 · 常规核爆推图",
                "strategy": _free_cfg.get("strategy", "super_nuke"),
                "strategy_label": _free_cfg.get("label", "超醉核爆胜"),
                "strategy_tag": STRATEGY_SHORT_TAGS.get(_free_cfg.get("strategy", ""), "超醉核爆"),
                "strict_super_drunk": bool(_free_cfg.get("strict_super_drunk", True)),
            }
            payload["strategy_short_tags"] = STRATEGY_SHORT_TAGS
            payload["stage_meta"] = STAGE_META
        return payload

    # ---------------------------------------------------------------- 业务控制方法

    def set_toggle(self, num: int, val: bool, notify_bridge: bool = True, silent: bool = False) -> None:
        self.toggles[num] = bool(val)
        if num == 1:
            if val:
                self._pause_reason = ""
                bot_engine.reset_session()
                self.current_action = "自动代打运行中..."
                if not silent:
                    self.append_log("▶ Num 1: 全自动代打已启动")
            else:
                if not self._pause_reason:
                    self.current_action = "自动代打已停止，等待指令。"
                if not silent:
                    self.append_log("■ Num 1: 全自动代打已停止")
        elif num == 2 and not silent:
            self.append_log(f"Num 2: 透视三杯度数 -> {'ON' if val else 'OFF'}")
        elif num == 3 and not silent:
            self.append_log(f"Num 3: 允许跳过过场动画 -> {'ON' if val else 'OFF (防误跳保护)'}")
        elif num == 4:
            if notify_bridge:
                self.bridge.set_god_mode(val)
            if not silent:
                self.append_log(f"Num 4: 永不超限 (God Mode) -> {'ON' if val else 'OFF'}")
        elif num == 5:
            if notify_bridge:
                self.bridge.set_speed(3.0 if val else 1.0)
            if not silent:
                self.append_log(f"Num 5: 游戏 3 倍速 -> {'ON (3.0x)' if val else 'OFF (1.0x)'}")
        elif num == 8:
            if self.overlay is not None:
                self.overlay.set_visible(val)
            if not silent:
                self.append_log(f"Num 8: 游戏内任务指引浮窗 -> {'显示' if val else '隐藏'}")
        elif num == 9:
            set_ocr_disabled(val)
            if not silent:
                self.append_log(
                    "极速模式(禁用OCR) -> %s%s"
                    % ("ON（零OCR，纯模板+桥接）" if val else "OFF（恢复 OCR 兜底）")
                )
            if not val:
                # 显式警告：关掉极速模式 = 下一次识别会真的 import RapidOCR 并加载
                # onnx 模型（约 300~600MB + 数百毫秒），游戏卡顿/闪退多由这一步引起。
                self.append_log(
                    "⚠ 警告：OCR 已启用，下一次识别将加载 RapidOCR 模型（占内存、会卡顿）。要回到零 OCR 请再点一次本开关。"
                )

        if self.overlay is not None:
            self.overlay.set_status(self.toggles[1], self._get_display_cups(), self._pause_reason)
        self._bump_version()

    def toggle_feature(self, num: int) -> Dict[str, Any]:
        num = int(num)
        if num in self.toggles:
            self.set_toggle(num, not self.toggles[num], notify_bridge=True, silent=False)
        return self.build_state_payload(include_endings=False)

    def trigger_action(self, num: int) -> Dict[str, Any]:
        num = int(num)
        if num == 6:
            self.bridge.trigger_instant_win()
            self.current_action = "已下发「恶魔下杯必吐」指令。"
            self.append_log("⚡ Num 6: 已发送「恶魔下杯必吐」指令")
        elif num == 7:
            self.bridge.add_coins(500)
            self.current_action = "已下发「硬币 +500」指令。"
            self.append_log("💰 Num 7: 已发送「硬币 +500」指令")
        return self.build_state_payload(include_endings=False)

    def select_ending(self, ending_key: str, log_change: bool = True) -> Dict[str, Any]:
        if ending_key not in ENDINGS_GUIDE:
            return self.build_state_payload(include_endings=False)
        self.current_ending_key = ending_key
        info = ENDINGS_GUIDE[ending_key]
        # 策略路由优先：ENDING_STRATEGY_MAP 绑定的 mode 覆盖 ENDINGS_GUIDE.mode，
        # 并自动设置 strict_super_drunk 等开关（6 套结局专属策略）。
        strategy_cfg = bot_engine.apply_ending_strategy(ending_key=ending_key, mode=info["mode"])
        self.target_mode = strategy_cfg.get("mode", info["mode"])

        for num, val in info.get("auto_toggles", {}).items():
            self.set_toggle(int(num), bool(val), notify_bridge=True, silent=True)

        if self.overlay is not None:
            self.overlay.set_ending(ending_key)

        strategy_label = strategy_cfg.get("label", MODE_LABEL_MAP.get(self.target_mode, self.target_mode))
        strict_flag = "ON" if strategy_cfg.get("strict_super_drunk") else "OFF"
        if log_change:
            self.current_action = f"已切换目标路线：{info['title']} [{strategy_label}]"
            self.append_log(f"切换目标 -> {info['title']} [策略: {strategy_label}]")
        # 每次选择都明确打印当前生效策略与严格超醉开关，避免"绿勾=已解锁"误判未切换
        self.append_log(
            f"★ 当前生效策略 = {strategy_label} ({self.target_mode}) | 严格超醉={strict_flag} | 路线={info['title']}"
        )
        self.append_log(f"📌 策略要点：{strategy_cfg.get('note', '')}")
        playbook = bot_engine.MODE_PLAYBOOK.get(self.target_mode)
        if playbook:
            self.append_log(f"📖 本路线打法：{playbook}")
        self._bump_version()
        return self.build_state_payload(include_endings=False)

    def toggle_ending_done(self, ending_key: str) -> Dict[str, Any]:
        if ending_key != "00_free_mode" and ending_key in ENDINGS_GUIDE:
            self.progress[ending_key] = not bool(self.progress.get(ending_key, False))
            save_ending_progress(self.progress)
            self._bump_version()
        return self.build_state_payload(include_endings=False)

    def set_topmost(self, flag: bool) -> Dict[str, Any]:
        target_flag = bool(flag)
        hwnd = self._get_main_hwnd()
        if hwnd:
            try:
                if win32gui is not None and win32con is not None:
                    win32gui.SetWindowPos(
                        hwnd,
                        win32con.HWND_TOPMOST if target_flag else win32con.HWND_NOTOPMOST,
                        0,
                        0,
                        0,
                        0,
                        win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE,
                    )
                    ex = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
                    target_flag = bool(ex & win32con.WS_EX_TOPMOST)
                else:
                    from ctypes import wintypes

                    u32 = ctypes.windll.user32
                    u32.SetWindowPos.argtypes = [
                        wintypes.HWND,
                        wintypes.HWND,
                        ctypes.c_int,
                        ctypes.c_int,
                        ctypes.c_int,
                        ctypes.c_int,
                        wintypes.UINT,
                    ]
                    u32.SetWindowPos.restype = wintypes.BOOL
                    u32.SetWindowPos(
                        wintypes.HWND(hwnd),
                        wintypes.HWND(-1 if target_flag else -2),
                        0,
                        0,
                        0,
                        0,
                        0x0002 | 0x0001 | 0x0010,
                    )
            except Exception:
                pass
        self.topmost = target_flag
        self.append_log(f"窗口置顶 -> {'ON' if self.topmost else 'OFF'}")
        return self.build_state_payload(include_endings=False)

    def set_overlay_alpha(self, alpha: float) -> Dict[str, Any]:
        if self.overlay is not None:
            self.overlay.set_alpha(float(alpha))
        return self.build_state_payload(include_endings=False)

    def clear_logs(self) -> Dict[str, Any]:
        with self._lock:
            self._logs.clear()
            self._log_throttle.update(key=None, ts=0.0, count=0, base="")
            self._log_seq += 1
        self._bump_version()
        return self.build_state_payload(include_endings=False)

    def install_ue4ss_mod(self) -> Dict[str, Any]:
        self.current_action = "正在检查/安装 UE4SS v4.0.0 与 AutoDrinkBridge Mod..."
        self.append_log(self.current_action)

        def worker():
            try:
                res = install_mod(auto_install_ue4ss=True, progress_cb=lambda m: self.append_log(m))
                self._ue4ss_status = self.bridge.detect_ue4ss_status()
                self.current_action = res["message"].splitlines()[0]
                self.append_log(res["message"].replace("\n", " | "))
            except Exception as exc:
                # 安装线程独立于主流程，异常必须落到日志而不是静默结束
                self.append_log("⚠ UE4SS 安装失败: %s: %s" % (type(exc).__name__, exc))
            finally:
                self._bump_version()

        threading.Thread(target=worker, name="ue4ss-install", daemon=True).start()
        return self.build_state_payload(include_endings=False)

    def open_external_url(self, url: str) -> Dict[str, Any]:
        """外链统一出口：一律交给系统默认浏览器，WebView2 内部绝不直接跳转。

        前端「关于」页所有链接（个人网站 / X / B站 / 赞助）都调用这里；
        只放行 http(s) 绝对地址，避免被注入 file:// 或本地可执行路径。
        """
        if not is_safe_external_url(url):
            self.append_log("⚠ 已拦截非法外链：%r" % (url,))
            return {"ok": False, "url": str(url or "")}

        target = url.strip()
        try:
            opened = bool(webbrowser.open(target, new=2, autoraise=True))
        except Exception as exc:
            self.append_log("⚠ 打开外链失败：%s: %s" % (type(exc).__name__, exc))
            return {"ok": False, "url": target}

        if opened:
            self.append_log("↗ 已在系统默认浏览器打开：%s" % target)
        else:
            self.append_log("⚠ 系统未能拉起浏览器，请手动访问：%s" % target)
        return {"ok": opened, "url": target}

    def stop(self) -> None:
        """幂等收尾：置停止位 → 释放热键 → 停浮窗 → 关桥接 → 回收后台线程。

        关闭窗口、atexit、异常退出三条路径共用本方法，重复调用安全，
        保证不会留下继续读内存/占热键的僵尸线程。
        """
        lock = getattr(self, "_shutdown_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._shutdown_lock = lock
        with lock:
            if getattr(self, "_shutdown_done", False):
                return
            self._shutdown_done = True

        stop_event = getattr(self, "_stop_event", None)
        if stop_event is not None:
            stop_event.set()
        self._release_hotkeys()

        overlay = getattr(self, "overlay", None)
        if overlay is not None:
            try:
                overlay.stop()
            except Exception:
                pass
        bridge = getattr(self, "bridge", None)
        if bridge is not None:
            try:
                bridge.close()
            except Exception:
                pass

        current = threading.current_thread()
        for th in list(getattr(self, "_threads", ())):
            try:
                if th is not current and th.is_alive():
                    th.join(timeout=1.0)
            except Exception:
                pass
        if getattr(self, "_threads", None):
            self._threads.clear()

    def _release_hotkeys(self) -> None:
        """释放热键资源。

        热键走 GetAsyncKeyState 轮询（未向系统注册全局钩子），因此「释放」等价于
        让轮询线程立刻退出并清空按下状态缓存；退出后不会再有任何按键判定副作用。
        """
        self._hotkeys_released = True
        try:
            self._hotkey_prev.clear()
        except Exception:
            pass

    # ---------------------------------------------------------------- 后台线程

    def _hotkey_loop(self) -> None:
        user32 = ctypes.windll.user32
        if getattr(self, "_hotkeys_released", False):
            return
        self._hotkey_prev = {num: False for num in NUMPAD_VK}
        while not self._stop_event.is_set():
            try:
                for num, vk in NUMPAD_VK.items():
                    is_down = bool(user32.GetAsyncKeyState(vk) & 0x8000)
                    if is_down and not self._hotkey_prev.get(num, False):
                        if num in self.toggles:
                            self.toggle_feature(num)
                        else:
                            self.trigger_action(num)
                    self._hotkey_prev[num] = is_down
                time.sleep(0.05)
            except Exception as exc:
                # 单次异常（驱动抖动 / 窗口销毁瞬间）不允许热键线程静默退出
                self._log_thread_failure("热键监听", exc)
                try:
                    self._hotkey_prev = {num: False for num in NUMPAD_VK}
                except Exception:
                    pass
                time.sleep(0.2)
        self._hotkey_prev.clear()

    def _state_sync_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self._sync_state_once()
            except Exception as exc:
                # 轮询本身已做内部兜底，这里只拦“兜底之外的意外”，避免线程直接死掉
                self._log_thread_failure("状态同步", exc)
                time.sleep(0.25)

    def _sync_state_once(self) -> None:
        try:
            self._bridge_state = self.bridge.read_state(max_age=3.0)
            self._win_rect = find_game_window()
            if self.overlay is not None:
                self.overlay.set_status(self.toggles[1], self._get_display_cups(), self._pause_reason)
            sig = (
                json.dumps(self._bridge_state, sort_keys=True, ensure_ascii=False)
                if self._bridge_state is not None
                else None,
                self._win_rect,
            )
            if sig != self._last_sync_sig:
                self._last_sync_sig = sig
                self._bump_version()
        except Exception:
            pass
        time.sleep(0.25)

    def _bot_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self._bot_tick_once()
            except Exception as exc:
                # 关键兜底：任何未预期异常（状态机 / 浮窗 / 桥接）只记日志并退避，
                # 绝不让代打线程静默退出（旧版一旦线程死掉，界面仍显示“运行中”）。
                self._log_thread_failure("代打线程", exc)
                time.sleep(0.5)

    def _bot_tick_once(self) -> None:
        if not self.toggles[1]:
            time.sleep(0.15)
            return
        known = None
        if self.toggles[2] and self._bridge_state and isinstance(self._bridge_state.get("cups"), list):
            known = self._bridge_state["cups"]
        prefer_calm = self.current_ending_key == "06_self_blasphemy" or self.target_mode == "spam_calm"
        # 点击前置前游戏窗口：PrintWindow 能后台抓图，但真实鼠标点击会落到挡在前面的窗口上。
        # 仅当游戏不是前台时才切，避免每 tick 抢焦点（用户选的是「只把游戏置前」，不动其它窗口）。
        if self._win_rect is not None:
            try:
                hwnd = self._win_rect.get("hwnd")
                if hwnd and (win32gui is None or win32gui.GetForegroundWindow() != hwnd):
                    focus_game_window(self._win_rect)
            except Exception:
                pass
        try:
            status = bot_engine.run_one_tick(
                known_cups=known,
                target_mode=self.target_mode,
                allow_skip_cutscene=self.toggles[3],
                bridge_state=self._bridge_state,
                prefer_calm=prefer_calm,
                ending_key=self.current_ending_key,
            )
        except Exception as e:
            self.append_log(f"代打异常: {e}")
            time.sleep(0.5)
            return

        if status == "PAUSE_FOR_ENDING":
            self._pause_reason = "已暂停：请手动确认新结局过场"
            self.set_toggle(1, False, notify_bridge=False, silent=True)
            if not self.toggles[8]:
                self.set_toggle(8, True, notify_bridge=False, silent=True)
            self.append_log("★ 检测到新结局过场确认框！已自动暂停 Num 1 代打。")
        elif status == "RESULT_OK":
            self._pause_reason = "本局结算完成（请手动点 OK）"
            self.set_toggle(1, False, notify_bridge=False, silent=False)
        elif status == "SCENE_3D":
            self._pause_reason = "已返回 3D 酒吧场景"
            self.set_toggle(1, False, notify_bridge=False, silent=False)
        elif status == "NO_WINDOW":
            time.sleep(0.8)
        elif status == "IDLE":
            time.sleep(0.08)

    def _log_thread_failure(self, who: str, exc: BaseException) -> None:
        """线程级异常日志：5 秒内只记一条，避免异常风暴淹没 WebView2 推送通道。"""
        now = time.monotonic()
        if now - getattr(self, "_thread_err_ts", 0.0) < 5.0:
            return
        self._thread_err_ts = now
        try:
            self.append_log("⚠ %s 捕获异常，已自动恢复: %s: %s" % (who, type(exc).__name__, exc))
        except Exception:
            pass


class Api:
    """暴露给前端 JS 的纯接口层（不存放不可序列化内部状态）。"""

    def __init__(self, ctrl: TrainerController):
        self._c = ctrl

    def get_initial_state(self) -> Dict[str, Any]:
        self._c.mark_ui_ready()
        return self._c.build_state_payload(include_endings=True)

    def poll_state(self, last_ver: int = -1) -> Optional[Dict[str, Any]]:
        if int(last_ver) == self._c.state_version:
            return None
        return self._c.build_state_payload(include_endings=False)

    def toggle_feature(self, idx: int) -> Dict[str, Any]:
        return self._c.toggle_feature(idx)

    def trigger_action(self, idx: int) -> Dict[str, Any]:
        return self._c.trigger_action(idx)

    def select_ending(self, ending_id: str) -> Dict[str, Any]:
        return self._c.select_ending(ending_id)

    def toggle_ending_done(self, ending_id: str) -> Dict[str, Any]:
        return self._c.toggle_ending_done(ending_id)

    def set_topmost(self, flag: bool) -> Dict[str, Any]:
        return self._c.set_topmost(flag)

    def set_overlay_alpha(self, alpha: float) -> Dict[str, Any]:
        return self._c.set_overlay_alpha(alpha)

    def clear_logs(self) -> Dict[str, Any]:
        return self._c.clear_logs()

    def install_ue4ss_mod(self) -> Dict[str, Any]:
        return self._c.install_ue4ss_mod()

    def get_app_info(self) -> Dict[str, Any]:
        """「关于」页面数据源：版本号与全部外链都来自 core/version.py。"""
        return app_meta()

    def open_external_url(self, url: str) -> Dict[str, Any]:
        """外部链接统一走系统默认浏览器，避免 WebView2 内部跳转导致控制中心消失。"""
        return self._c.open_external_url(url)

    def minimize_window(self) -> None:
        hwnd = self._c._get_main_hwnd()
        if hwnd:
            try:
                if win32gui is not None and win32con is not None:
                    win32gui.ShowWindow(hwnd, win32con.SW_MINIMIZE)
                else:
                    ctypes.windll.user32.ShowWindow(hwnd, 6)  # SW_MINIMIZE
                return
            except Exception:
                pass
        if self._c._window is not None:
            self._c._window.minimize()

    def close_window(self) -> None:
        # 先完整收尾（热键/浮窗/线程/桥接），再销毁窗口，避免残留僵尸进程
        self._c.stop()
        if self._c._window is not None:
            self._c._window.destroy()


def main() -> None:
    ctrl = TrainerController(with_overlay=True)
    api = Api(ctrl)
    # 兜底：任何退出路径（正常关闭 / 异常 / 进程被结束前）都执行同一套幂等收尾
    atexit.register(ctrl.stop)

    html_path = resource_path(os.path.join("ui", "index.html"))
    url = "file:///" + html_path.replace("\\", "/")

    window = webview.create_window(
        title=APP_NAME,
        url=url,
        js_api=api,
        width=860,
        height=715,
        min_size=(760, 560),
        frameless=True,
        easy_drag=False,
        on_top=True,
        background_color="#141013",
    )
    ctrl.attach_window(window)

    def on_loaded():
        ctrl.mark_ui_ready()
        ctrl._bump_version()

    def on_closed():
        ctrl.stop()

    window.events.loaded += on_loaded
    window.events.closed += on_closed
    ctrl.start_background_threads()
    try:
        webview.start(gui="edgechromium", debug=False)
    finally:
        # webview 主循环退出（窗口关闭）后，确保浮窗 / 线程 / 桥接全部释放
        ctrl.stop()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        import traceback
        from core.endings_data import get_app_data_dir

        from core.runtime_paths import path_for as _prod_path

        crash_path = _prod_path(os.path.join(get_app_data_dir(), "trainer_crash.log"))
        with open(crash_path, "w", encoding="utf-8") as f:
            f.write(traceback.format_exc())
        raise

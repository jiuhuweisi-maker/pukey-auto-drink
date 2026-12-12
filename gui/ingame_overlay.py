#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DEMON BAR · 游戏内透明置顶任务指引浮窗 + 目标选项发光框选高亮（全鼠标穿透）。

视觉规范（1:1 同步主界面 DEMON BAR 暗黑酒馆风）：
- 主底色 #141013（深炭黑），顶栏 #221117（暗勃艮第酒红），透视条 #26171D，页脚 #120E11
- 外框极细暗香槟金描边 #3D2D27，强调色香槟金 #E5B887，主文字 #EFE7E9，次级 #8C7B81
- 零粗糙 Emoji，逐条编号对齐、动态自适应高度，全鼠标点击穿透。
"""

import ctypes
import queue
import threading
import time
import tkinter as tk
from typing import Dict, List, Optional

from core.endings_data import ENDINGS_GUIDE, RECOMMEND_INDEX, STRATEGY_LABELS
from core.vision import find_game_window, find_keywords_on_screen

GWL_EXSTYLE = -20
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_NOZORDER = 0x0004
SWP_FRAMECHANGED = 0x0020

_user32 = ctypes.windll.user32

# DEMON BAR 1:1 暗黑酒馆高定配色
BG_MAIN = "#141013"
BG_HDR = "#221117"
BG_INTEL = "#26171D"
BG_FOOT = "#120E11"
BORDER_GOLD = "#3D2D27"
DIVIDER = "#2A1C21"
GOLD = "#E5B887"
TEXT_MAIN = "#EFE7E9"
TEXT_STEP = "#D6CACD"
TEXT_MUTED = "#8C7B81"
GREEN_BG = "#143D29"
GREEN_TEXT = "#A7F3D0"
GREEN_DOT = "#34D399"
PILL_OFF = "#2A2125"
PAUSE_BG = "#3E1D29"
PAUSE_TEXT = "#F9A8D4"


def get_toplevel_hwnd(win: tk.Misc) -> int:
    win.update_idletasks()
    wid = win.winfo_id()
    parent = _user32.GetParent(wid)
    return int(parent) if parent else int(wid)


def apply_click_through(win: tk.Misc) -> int:
    hwnd = get_toplevel_hwnd(win)
    ex_style = _user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
    new_style = ex_style | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW
    _user32.SetWindowLongW(hwnd, GWL_EXSTYLE, new_style)
    _user32.SetWindowPos(
        hwnd,
        0,
        0,
        0,
        0,
        0,
        SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_FRAMECHANGED,
    )
    return hwnd


def verify_click_through(hwnd: int) -> bool:
    ex_style = _user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
    return bool((ex_style & WS_EX_LAYERED) and (ex_style & WS_EX_TRANSPARENT))


class InGameOverlayManager:
    """管理游戏内任务指引 HUD 与屏幕选项高亮浮层。"""

    TRANSPARENT_KEY = "#010203"
    HUD_WIDTH = 368

    def __init__(self, master: tk.Misc, visible: bool = True):
        self.master = master
        self.visible = visible
        self._destroyed = False
        self._ending_key = "00_free_mode"
        self._bot_running = False
        self._peek_cups: List[Optional[int]] = [None, None, None]
        self._pause_reason = ""
        self._last_rect: Optional[dict] = None
        self._hud_height = 240
        self._step_rows: List[tk.Frame] = []
        self._match_queue: queue.Queue = queue.Queue()

        # ---------- 1. DEMON BAR 任务指引 HUD ----------
        self.hud_win = tk.Toplevel(master)
        self.hud_win.title("酒诡HUD")
        self.hud_win.overrideredirect(True)
        self.hud_win.attributes("-topmost", True)
        self.hud_win.attributes("-alpha", 0.88)
        self.hud_win.configure(bg=BG_MAIN)
        self.hud_win.geometry(f"{self.HUD_WIDTH}x240+20+40")

        self.outer = tk.Frame(
            self.hud_win,
            bg=BG_MAIN,
            highlightbackground=BORDER_GOLD,
            highlightthickness=1,
        )
        self.outer.pack(fill="both", expand=True)

        # 顶栏：DEMON BAR HUD + 状态胶囊
        hdr = tk.Frame(self.outer, bg=BG_HDR)
        hdr.pack(fill="x")
        hdr_inner = tk.Frame(hdr, bg=BG_HDR)
        hdr_inner.pack(fill="x", padx=12, pady=7)

        tk.Label(
            hdr_inner,
            text="DEMON BAR",
            fg=GOLD,
            bg=BG_HDR,
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(side="left")
        tk.Label(
            hdr_inner,
            text="  ·  HUD",
            fg=TEXT_MUTED,
            bg=BG_HDR,
            font=("Microsoft YaHei UI", 8),
        ).pack(side="left")

        self.lbl_status_pill = tk.Label(
            hdr_inner,
            text="待机中",
            fg=TEXT_MUTED,
            bg=PILL_OFF,
            font=("Microsoft YaHei UI", 8, "bold"),
            padx=8,
            pady=2,
        )
        self.lbl_status_pill.pack(side="right")

        tk.Frame(self.outer, bg=DIVIDER, height=1).pack(fill="x")

        # 当前结局标题
        self.lbl_title = tk.Label(
            self.outer,
            text="00. 自由模式",
            fg=TEXT_MAIN,
            bg=BG_MAIN,
            font=("Microsoft YaHei UI", 10, "bold"),
            anchor="w",
            wraplength=self.HUD_WIDTH - 24,
            justify="left",
            padx=12,
            pady=7,
        )
        self.lbl_title.pack(fill="x")

        # 实时酒杯透视横条
        intel_bar = tk.Frame(self.outer, bg=BG_INTEL)
        intel_bar.pack(fill="x", padx=10, pady=(0, 6))
        tk.Label(
            intel_bar,
            text="实时酒杯",
            fg=TEXT_MUTED,
            bg=BG_INTEL,
            font=("Microsoft YaHei UI", 8),
            padx=8,
            pady=5,
        ).pack(side="left")
        self.lbl_cups = tk.Label(
            intel_bar,
            text="左 ?°  |  中 ?°  |  右 ?°",
            fg=GOLD,
            bg=BG_INTEL,
            font=("Consolas", 9, "bold"),
            padx=8,
            pady=5,
        )
        self.lbl_cups.pack(side="right")

        # 步骤清单容器
        self.steps_frame = tk.Frame(self.outer, bg=BG_MAIN)
        self.steps_frame.pack(fill="x", padx=12, pady=(2, 8))

        tk.Frame(self.outer, bg=DIVIDER, height=1).pack(fill="x")

        # 页脚关键词 / 快捷键提示
        self.lbl_keywords = tk.Label(
            self.outer,
            text="Num 8 隐藏 / 显示",
            fg=TEXT_MUTED,
            bg=BG_FOOT,
            font=("Microsoft YaHei UI", 8),
            anchor="w",
            justify="left",
            wraplength=self.HUD_WIDTH - 24,
            padx=12,
            pady=6,
        )
        self.lbl_keywords.pack(fill="x")

        # ---------- 2. 选项框选高亮透明浮层 ----------
        self.callout_win = tk.Toplevel(master)
        self.callout_win.title("酒诡高亮")
        self.callout_win.overrideredirect(True)
        self.callout_win.attributes("-topmost", True)
        self.callout_win.attributes("-transparentcolor", self.TRANSPARENT_KEY)
        self.callout_win.configure(bg=self.TRANSPARENT_KEY)
        self.callout_win.geometry("640x480+0+0")

        self.canvas = tk.Canvas(
            self.callout_win,
            bg=self.TRANSPARENT_KEY,
            highlightthickness=0,
            bd=0,
        )
        self.canvas.pack(fill="both", expand=True)

        self.hud_hwnd = apply_click_through(self.hud_win)
        self.callout_hwnd = apply_click_through(self.callout_win)

        self.set_ending(self._ending_key)
        if not self.visible:
            self.hide()

        self._stop_event = threading.Event()
        self._scan_thread = threading.Thread(target=self._ocr_scan_loop, daemon=True)
        self._scan_thread.start()
        self._schedule_tick()

    def _fit_hud_height(self) -> int:
        if self._destroyed:
            return self._hud_height
        self.hud_win.update_idletasks()
        req_h = max(140, int(self.outer.winfo_reqheight()) + 2)
        self._hud_height = req_h
        rect = self._last_rect
        if rect:
            hx = rect["left"] + 16
            hy = rect["top"] + 115
        else:
            hx, hy = 20, 40
        self.hud_win.geometry(f"{self.HUD_WIDTH}x{req_h}+{hx}+{hy}")
        return req_h

    def set_ending(self, ending_key: str) -> None:
        if ending_key not in ENDINGS_GUIDE:
            return
        self._ending_key = ending_key
        info = ENDINGS_GUIDE[ending_key]
        self.lbl_title.config(text=info["title"])

        for row in self._step_rows:
            row.destroy()
        self._step_rows.clear()

        # 顶部增补一行「策略 + 局外提示 + 严格超醉开关」，切路线后浮窗一眼可辨
        meta = RECOMMEND_INDEX.get(ending_key, {})
        strategy_key = meta.get("strategy", "")
        # 00 自由模式不在推荐索引里：按其 mode 绑定策略（常规核爆推图 = 超醉核爆胜）
        if not strategy_key:
            try:
                from core import bot_engine as _be
                strategy_key = _be.strategy_for_ending(ending_key).get("strategy", "")
            except Exception:
                strategy_key = ""
        strategy_label = STRATEGY_LABELS.get(strategy_key, "")
        if strategy_label:
            strict_txt = " · 严格超醉 ON" if strategy_key == "super_nuke" else ""
            header_text = f"策略：{strategy_label}{strict_txt}"
            hrow = tk.Frame(self.steps_frame, bg=BG_MAIN)
            hrow.pack(fill="x", pady=2)
            tk.Label(
                hrow,
                text=header_text,
                fg=GOLD,
                bg=BG_MAIN,
                font=("Microsoft YaHei UI", 9, "bold"),
                justify="left",
                anchor="nw",
                wraplength=self.HUD_WIDTH - 20,
            ).pack(side="left", fill="x", expand=True)
            self._step_rows.append(hrow)
        if meta.get("hint"):
            hint_row = tk.Frame(self.steps_frame, bg=BG_MAIN)
            hint_row.pack(fill="x", pady=2)
            tk.Label(
                hint_row,
                text="局外：" + meta["hint"],
                fg=TEXT_STEP,
                bg=BG_MAIN,
                font=("Microsoft YaHei UI", 8),
                justify="left",
                anchor="nw",
                wraplength=self.HUD_WIDTH - 20,
            ).pack(side="left", fill="x", expand=True)
            self._step_rows.append(hint_row)

        for idx, raw_step in enumerate(info.get("steps", []), start=1):
            text_body = raw_step
            if len(raw_step) > 2 and raw_step[0].isdigit() and raw_step[1:3] == ". ":
                text_body = raw_step[3:].strip()
            row = tk.Frame(self.steps_frame, bg=BG_MAIN)
            row.pack(fill="x", pady=2)

            tk.Label(
                row,
                text=f"{idx:02d}",
                fg=GOLD,
                bg=BG_MAIN,
                font=("Consolas", 8, "bold"),
                width=2,
                anchor="nw",
            ).pack(side="left", padx=(0, 6), pady=1)

            tk.Label(
                row,
                text=text_body,
                fg=TEXT_STEP,
                bg=BG_MAIN,
                font=("Microsoft YaHei UI", 8),
                justify="left",
                anchor="nw",
                wraplength=self.HUD_WIDTH - 54,
            ).pack(side="left", fill="x", expand=True)

            self._step_rows.append(row)

        kws = info.get("highlight_words", [])
        if kws:
            self.lbl_keywords.config(text="自动高亮选项：" + " / ".join(kws), fg=GREEN_TEXT)
        else:
            self.lbl_keywords.config(text="Num 8 隐藏 / 显示浮窗", fg=TEXT_MUTED)
            self._clear_canvas()

        self._fit_hud_height()

    def set_status(
        self,
        bot_running: bool,
        peek_cups: Optional[List[Optional[int]]] = None,
        pause_reason: str = "",
    ) -> None:
        self._bot_running = bot_running
        if peek_cups is not None:
            self._peek_cups = list(peek_cups[:3])
            while len(self._peek_cups) < 3:
                self._peek_cups.append(None)
        self._pause_reason = pause_reason

        fmt = lambda v: f"{v}°" if v is not None else "?°"
        cups_txt = f"左 {fmt(self._peek_cups[0])}  |  中 {fmt(self._peek_cups[1])}  |  右 {fmt(self._peek_cups[2])}"
        self.lbl_cups.config(text=cups_txt)

        if pause_reason:
            self.lbl_status_pill.config(text="已暂停", fg=PAUSE_TEXT, bg=PAUSE_BG)
        elif bot_running:
            self.lbl_status_pill.config(text="代打运行中", fg=GREEN_TEXT, bg=GREEN_BG)
        else:
            self.lbl_status_pill.config(text="待机中", fg=TEXT_MUTED, bg=PILL_OFF)

    def show(self) -> None:
        self.visible = True
        if not self._destroyed:
            self.hud_win.deiconify()
            self.callout_win.deiconify()
            self._fit_hud_height()
            self.hud_hwnd = apply_click_through(self.hud_win)
            self.callout_hwnd = apply_click_through(self.callout_win)

    def hide(self) -> None:
        self.visible = False
        if not self._destroyed:
            self.hud_win.withdraw()
            self.callout_win.withdraw()

    def toggle(self) -> bool:
        if self.visible:
            self.hide()
        else:
            self.show()
        return self.visible

    def set_alpha(self, alpha: float) -> float:
        val = max(0.40, min(0.98, float(alpha)))
        if not self._destroyed:
            self.hud_win.attributes("-alpha", val)
        return val

    def _clear_canvas(self) -> None:
        if not self._destroyed:
            self.canvas.delete("all")

    def _draw_matches(self, rect: dict, matches: List[dict]) -> None:
        if self._destroyed or not self.visible:
            return
        self.canvas.delete("all")
        rx, ry = rect["left"], rect["top"]
        for m in matches:
            sx1, sy1, sx2, sy2 = m["box"]
            x1 = max(2, sx1 - rx - 10)
            y1 = max(2, sy1 - ry - 8)
            x2 = min(rect["width"] - 2, sx2 - rx + 10)
            y2 = min(rect["height"] - 2, sy2 - ry + 8)
            self.canvas.create_rectangle(x1 - 2, y1 - 2, x2 + 2, y2 + 2, outline=GOLD, width=2)
            self.canvas.create_rectangle(x1, y1, x2, y2, outline=GREEN_DOT, width=1)
            tag_y = max(14, y1 - 12)
            self.canvas.create_rectangle(
                x1, tag_y - 11, x1 + 72, tag_y + 8, fill=BG_HDR, outline=GOLD, width=1
            )
            self.canvas.create_text(
                x1 + 36,
                tag_y - 1,
                text="选此项",
                fill=GOLD,
                font=("Microsoft YaHei UI", 8, "bold"),
            )

    def _schedule_tick(self) -> None:
        if self._destroyed:
            return
        try:
            if self.visible:
                rect = find_game_window()
                self._last_rect = rect
                if rect:
                    hx = rect["left"] + 16
                    hy = rect["top"] + 115
                    self.hud_win.geometry(f"{self.HUD_WIDTH}x{self._hud_height}+{hx}+{hy}")
                    self.callout_win.geometry(
                        f"{rect['width']}x{rect['height']}+{rect['left']}+{rect['top']}"
                    )
                else:
                    self.hud_win.geometry(f"{self.HUD_WIDTH}x{self._hud_height}+20+40")
            latest_match = None
            while not self._match_queue.empty():
                try:
                    latest_match = self._match_queue.get_nowait()
                except queue.Empty:
                    break
            if latest_match is not None:
                m_rect, matches = latest_match
                if m_rect and matches:
                    self._draw_matches(m_rect, matches)
                else:
                    self._clear_canvas()
        except Exception:
            pass
        if not self._destroyed:
            self.master.after(250, self._schedule_tick)

    def _ocr_scan_loop(self) -> None:
        while not self._stop_event.is_set():
            time.sleep(1.0)
            if self._destroyed or not self.visible:
                continue
            if self._bot_running:
                self._match_queue.put((None, []))
                continue
            info = ENDINGS_GUIDE.get(self._ending_key, {})
            kws = info.get("highlight_words") or []
            rect = self._last_rect
            if not kws or not rect:
                self._match_queue.put((None, []))
                continue
            try:
                matches = find_keywords_on_screen(rect, kws)
                if matches:
                    self._match_queue.put((rect, matches))
                else:
                    self._match_queue.put((None, []))
            except Exception:
                pass

    def destroy(self) -> None:
        self._destroyed = True
        self._stop_event.set()
        try:
            self.hud_win.destroy()
        except Exception:
            pass
        try:
            self.callout_win.destroy()
        except Exception:
            pass


class ThreadedOverlayService:
    """独立守护线程托管的线程安全浮窗服务（供 pywebview 主线程调用）。"""

    def __init__(self, visible: bool = True, alpha: float = 0.88):
        self._visible = bool(visible)
        self._alpha = max(0.40, min(0.98, float(alpha)))
        self._queue: queue.Queue = queue.Queue()
        self._ready = threading.Event()
        self._stop_requested = False
        self._hud_hwnd = 0
        self._callout_hwnd = 0
        self._root: Optional[tk.Tk] = None
        self._manager: Optional[InGameOverlayManager] = None
        self._thread = threading.Thread(target=self._run_tk_loop, daemon=True)
        self._thread.start()
        self._ready.wait(timeout=5.0)

    def _run_tk_loop(self) -> None:
        root = tk.Tk()
        root.withdraw()
        self._root = root
        mgr = InGameOverlayManager(root, visible=self._visible)
        mgr.set_alpha(self._alpha)
        self._manager = mgr
        self._hud_hwnd = mgr.hud_hwnd
        self._callout_hwnd = mgr.callout_hwnd
        self._ready.set()

        def poll_queue():
            if self._stop_requested:
                try:
                    mgr.destroy()
                    root.destroy()
                except Exception:
                    pass
                return
            while True:
                try:
                    cmd, payload = self._queue.get_nowait()
                except queue.Empty:
                    break
                try:
                    if cmd == "ending":
                        mgr.set_ending(payload)
                    elif cmd == "status":
                        mgr.set_status(*payload)
                    elif cmd == "visible":
                        self._visible = bool(payload)
                        if self._visible:
                            mgr.show()
                        else:
                            mgr.hide()
                        self._hud_hwnd = mgr.hud_hwnd
                        self._callout_hwnd = mgr.callout_hwnd
                    elif cmd == "alpha":
                        self._alpha = mgr.set_alpha(payload)
                except Exception:
                    pass
            root.after(60, poll_queue)

        root.after(60, poll_queue)
        root.mainloop()

    def set_ending(self, ending_key: str) -> None:
        self._queue.put(("ending", ending_key))

    def set_status(
        self,
        bot_running: bool,
        peek_cups: Optional[List[Optional[int]]] = None,
        pause_reason: str = "",
    ) -> None:
        self._queue.put(("status", (bot_running, peek_cups, pause_reason)))

    def set_visible(self, visible: bool) -> None:
        self._visible = bool(visible)
        self._queue.put(("visible", self._visible))

    def set_alpha(self, alpha: float) -> float:
        val = max(0.40, min(0.98, float(alpha)))
        self._alpha = val
        self._queue.put(("alpha", val))
        return val

    def get_status(self) -> Dict[str, object]:
        hud_ok = verify_click_through(self._hud_hwnd) if self._hud_hwnd else False
        callout_ok = verify_click_through(self._callout_hwnd) if self._callout_hwnd else False
        return {
            "visible": self._visible,
            "alpha": round(self._alpha, 2),
            "hud_click_through": hud_ok,
            "callout_click_through": callout_ok,
        }

    def stop(self) -> None:
        self._stop_requested = True
        if self._thread.is_alive():
            self._thread.join(timeout=1.5)

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""视觉识别与窗口交互层：
保留并复用已实机验证通过的核心算法：
- _read_score_panel（FEMME 标签宽度锚点 + 分阈值 120/60）
- _STATE_CACHE 缓存兜底与 FEMME 防抽风
- 提速版 hover_scan_cards（8 点窄条拼接单次 OCR + 详情区 y > 0.68H 防误点保护）
- 三套已校准坐标（BOTTLE_CENTERS / QUESTION_CUPS y=808 / CHECK_CUPS y=900）
- 线程安全 RapidOCR + 屏幕关键词坐标定位（供游戏内浮窗框选高亮使用）
"""

import ctypes
import json
import os
import re as _re
import sys
import threading
import time
from typing import Dict, List, Optional, Tuple

import cv2
import numpy as np
import pyautogui
from mss import mss

try:
    import win32con
    import win32console
    import win32gui
    import win32process
except ImportError:
    win32gui = win32con = win32console = win32process = None

# ---------------------------------------------------------------- DPI 感知
# 必须最先执行：让输入/截图/窗口矩形统一为**物理像素**。
# 实机 18:45 根因：进程 DPI-unaware 时输入坐标空间只有 1707x1067（逻辑），
# 而 ref_to_screen 按客户区 2560x1600 计算 → SetCursorPos(877,1078) 被截断成
# (877,1066)，杯子一个都点不中，日志一直刷「点杯未生效」。实测：
#   awareness 前：Set(2000,1400) -> (1706,1066)
#   awareness 后：Set(2000,1400) -> (2000,1400)
# 这里**故意不打开**进程级 DPI 感知：一旦开启，控制中心 WebView2 的窗口会
# 按物理像素创建，150% 缩放下 UI 直接小三分之一。改为在输入层做坐标换算，
# 截图/窗口矩形仍用物理像素（2560x1600），SetCursorPos 用逻辑像素（1707x1067）。
DPI_AWARE_APPLIED = False
_INPUT_SCALE: List[Optional[float]] = [None]


def _input_scale() -> float:
    """物理像素 → 输入坐标（逻辑像素）的换算比例；100% 缩放下恒为 1.0。"""
    if DPI_AWARE_APPLIED:
        return 1.0
    if _INPUT_SCALE[0] is not None:
        return float(_INPUT_SCALE[0])
    scale = 1.0
    try:
        import win32api

        lw = int(ctypes.windll.user32.GetSystemMetrics(0) or 0)
        dm = win32api.EnumDisplaySettings(None, win32con.ENUM_CURRENT_SETTINGS)
        pw = int(getattr(dm, "PelsWidth", 0) or 0)
        if lw > 0 and pw > lw:
            scale = lw / float(pw)
    except Exception:
        scale = 1.0
    _INPUT_SCALE[0] = scale
    return scale

# ---------------------------------------------------------------- 路径与常量

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def resource_path(rel_path: str) -> str:
    """兼容源码运行与 PyInstaller 单文件/目录打包的资源定位。"""
    if hasattr(sys, "_MEIPASS"):
        candidate = os.path.join(sys._MEIPASS, rel_path)
        if os.path.exists(candidate):
            return candidate
    candidate = os.path.join(BASE_DIR, rel_path)
    return candidate


def _resolve_tpl_dir() -> str:
    assets_dir = resource_path("assets")
    if os.path.isdir(assets_dir):
        return assets_dir
    return resource_path("templates")


TPL_DIR = _resolve_tpl_dir()
REF_W, REF_H = 1920, 1199

# ---------------------------------------------------------------- 极速模式开关
# True = 默认停用全项目 OCR：绝不加载 RapidOCR，界面判定只走模板匹配 + UE4SS 桥接状态。
# 可通过 PukeyTrainer 的「极速模式」开关在运行期切换（set_ocr_disabled）。
DISABLE_OCR = True


def set_ocr_disabled(value: bool) -> None:
    """运行期切换极速模式（禁用/启用 OCR）。

    重新禁用时必须连模型单例一起丢掉：RapidOCR/onnxruntime 一旦实例化就会
    常驻数百 MB 显存/内存，只清 TTL 缓存等于假禁用（模型照样在跑）。
    """
    global DISABLE_OCR
    DISABLE_OCR = bool(value)
    if DISABLE_OCR:
        invalidate_ocr()
    # 注意：不再销毁 _OCR 单例。规则文字/过场确认这类低频场景会用 ocr_force()
    # 按需加载模型，若每次切回极速模式就销毁，下一条规则又要等 1~3 秒重新加载。


def is_ocr_disabled() -> bool:
    return DISABLE_OCR


def ocr_force(img):
    """无视极速模式，强制跑一次 OCR —— 只给规则文字、过场确认这类低频场景用。

    首次调用会 import RapidOCR 并加载 onnx 模型（约 1~3s、300MB+），之后单例复用。
    主循环依旧零 OCR，绝不会因为这条把每帧拖慢。
    """
    global _OCR
    if img is None or getattr(img, "size", 0) == 0:
        return []
    try:
        with _OCR_LOCK:
            engine = _OCR
            if engine is None:
                from rapidocr_onnxruntime import RapidOCR
                engine = RapidOCR()
                _OCR = engine
        out = engine(img)
        if isinstance(out, tuple) and len(out) >= 2:
            return out[0] or []
        return out or []
    except Exception:
        return []


def ocr_texts(img):
    """强制 OCR 并返回 [(text, conf, (cx, cy))]，坐标已是输入图（ref）像素。

    卡死自救专用：直接拿文字框中心去点按钮，绕开所有固定坐标/模板的坑。
    """
    out = []
    for item in ocr_force(img):
        try:
            text = str(item[1])
            box = item[0]
            conf = float(item[2]) if len(item) > 2 else 1.0
            if not text:
                continue
            xs = [float(p[0]) for p in box]
            ys = [float(p[1]) for p in box]
            out.append((text, conf, (int(sum(xs) / len(xs)), int(sum(ys) / len(ys)))))
        except Exception:
            continue
    return out


def ocr_runtime_stats() -> dict:
    """OCR 运行态快照：供 GUI 显示"是否真的加载了模型"，杜绝"看起来像在跑"。"""
    return {
        "disabled": bool(DISABLE_OCR),
        "loaded": _OCR is not None,
        "hit": _OCR_STAT["hit"],
        "miss": _OCR_STAT["miss"],
        "ttl": _OCR_TTL,
    }


# ---------------------------------------------------------------- 手牌槽位坐标

# UE4SS 桥接的 hand[] 只有名字/醉酒要求，点击坐标靠「张数 → 槽位表」换算。
# 槽位表由运行期自标定写入（bot_engine._scan_hand_cards）；N=1 为实机实测种子：
#   1920x1199 参考系下卡片矩形 x 688..938 / y 715..1146，卡心 (0.423W, 0.776H)
HAND_SLOTS_PATH = os.path.join(BASE_DIR, "data", "hand_slots.json")
# 8 张扇形实测：卡心 ref x 71~1458（间距 198），中心 x≈765 → 0.398W
HAND_SLOT_SEED: Dict[int, List[Tuple[float, float]]] = {1: [(0.398, 0.776)]}
_HAND_SLOTS_CACHE: Optional[Dict[int, List[Tuple[float, float]]]] = None


def load_hand_slots(force: bool = False) -> Dict[int, List[Tuple[float, float]]]:
    """读取「手牌张数 → 各卡比例坐标」（顺序即屏幕从左到右）。"""
    global _HAND_SLOTS_CACHE
    if _HAND_SLOTS_CACHE is not None and not force:
        return _HAND_SLOTS_CACHE
    data: Dict[int, List[Tuple[float, float]]] = {k: list(v) for k, v in HAND_SLOT_SEED.items()}
    raw = None
    try:
        with open(HAND_SLOTS_PATH, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        raw = None
    if isinstance(raw, dict):
        for key, seq in raw.items():
            try:
                count = int(key)
            except (TypeError, ValueError):
                continue
            pts: List[Tuple[float, float]] = []
            if isinstance(seq, list):
                for item in seq:
                    if isinstance(item, (list, tuple)) and len(item) == 2:
                        try:
                            pts.append((float(item[0]), float(item[1])))
                        except (TypeError, ValueError):
                            pts = []
                            break
            if pts:
                data[count] = pts
    _HAND_SLOTS_CACHE = data
    return data


def save_hand_slots(count: int, points: List[Tuple[float, float]]) -> bool:
    """写入槽位缓存：只有点数严格等于 count 才落盘，防止残缺坐标被固化。"""
    if count <= 0 or len(points) != count:
        return False
    slots = load_hand_slots()
    slots[count] = [(float(x), float(y)) for x, y in points]
    try:
        from core.runtime_paths import path_for as _prod_path

        target = _prod_path(HAND_SLOTS_PATH)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        payload = {
            str(k): [[round(x, 4), round(y, 4)] for x, y in v]
            for k, v in sorted(slots.items())
        }
        tmp = target + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, target)
        return True
    except Exception:
        return False


def reset_hand_slots_cache() -> None:
    """清空内存缓存（单测/重载配置用）。"""
    global _HAND_SLOTS_CACHE
    _HAND_SLOTS_CACHE = None


def hand_slot_xy_all(count: int) -> Optional[List[Tuple[int, int]]]:
    """该张数下每张牌的参考坐标（ref px，左→右）；未标定返回 None。"""
    try:
        count = int(count)
    except (TypeError, ValueError):
        return None
    pts = load_hand_slots().get(count)
    if not pts or len(pts) != count:
        return None
    return [(int(round(x * REF_W)), int(round(y * REF_H))) for x, y in pts]


# 手牌几何推算：扇形排布，N=1 保持实机种子；N>=2 按卡心间距 + 弧线高度展开。
# 2026-12-13 实机根因：旧算法对 N 张全部使用同一个 Y=0.776H，9 张时 X 又按
# 0.72W 展开过宽。诊断截图显示推算点全部落在卡牌下沿/详情弹窗内，只有最右两张
# 偶有反应，正是「弃牌点不上」的直接原因。新参数来自 2560x1600 实机网格标定：
# 9 张卡心约 x=0.056~0.648W、y=0.71H（边缘略低），点击点取牌面下半部主体。
HAND_SLOT_STEP = 0.074
HAND_FAN_CENTER_BASE = 0.398
HAND_FAN_CENTER_SHIFT = 0.00575
# 实机 2026-12-14 误点根因：这里曾用 0.71（y≈852），但唯一实机标定的 1 张种子
# HAND_SLOT_SEED=(0.398,0.776) → y≈930。0.71 比真实卡心高 0.066H≈79px，
# 点击落在卡片上沿/重叠缝，配合扇形错位会把相邻牌（冷静/祝福）点反，
# 实际打出冷静却记成祝福，上限被偷扣 3。
# 现改回与种子一致的 0.776，弧线只在边缘小幅下沉。
HAND_FAN_BASE_Y = 0.776
HAND_FAN_ARC = 0.010


def estimated_hand_slot_xy(count: int) -> Optional[List[Tuple[int, int]]]:
    """按手牌张数与索引推算扇形卡心（ref px，左→右），零截图零 OCR。

    N=1 精确返回种子坐标（兼容既有标定/测试）；N>=2 采用「中心随张数左移 +
    间距 0.074W + 边缘下沉弧线」的实机扇形模型，Y 落在牌面下半部主体，
    避开顶部重叠边与底部说明弹窗遮挡区。
    """
    try:
        count = int(count)
    except (TypeError, ValueError):
        return None
    if count <= 0:
        return None
    if count == 1:
        ax, ay = HAND_SLOT_SEED[1][0]
        return [(int(round(ax * REF_W)), int(round(ay * REF_H)))]

    center_x = max(0.34, HAND_FAN_CENTER_BASE - HAND_FAN_CENTER_SHIFT * (count - 1))
    step = min(HAND_SLOT_STEP, 0.68 / max(1, count - 1))
    half = (count - 1) / 2.0
    out: List[Tuple[int, int]] = []
    for i in range(count):
        t = (i - half) / half if half else 0.0
        x = center_x + (i - half) * step
        y = HAND_FAN_BASE_Y + HAND_FAN_ARC * t * t
        x = max(0.04, min(0.92, x))
        out.append((int(round(x * REF_W)), int(round(y * REF_H))))
    return out

REGIONS = {
    "bottles": (0.410, 0.270, 0.620, 0.380),
    "score": (0.715, 0.205, 0.965, 0.505),
    "coins": (0.055, 0.380, 0.160, 0.460),
}

# 已实机校准的三套参考坐标（1920x1199）
BOTTLE_CENTERS = [(882, 580), (975, 580), (1037, 580)]   # 数字选杯三瓶
QUESTION_CUPS = [(658, 808), (960, 808), (1262, 808)]   # 问号选杯界面（有"选吧"）
CHECK_CUPS = [(764, 900), (969, 900), (1156, 900)]      # 查验/指定选杯界面（有"返回"）
DUEL_START_BTN = (960, 520)

DEFAULT_DEMON_CAP = {1: 18, 2: 42, 3: 72, 4: 138}

CARD_RULES = {
    "呕吐之吻": "nuke",
    "叶之吻": "nuke",
    "恶魔的祝福": "amp",
    "双杯双饮": "multi",
    "查验": "use",
    "碎杯破局": "use",
    "恶魔之肝": "use",
    "天堂地狱": "use",
    "兴奋剂": "use",
    "错乱之钟": "use",
    "冷静": "careful",
    "重置一饮": "use",
}

CARD_ALIASES = {
    "恶醉": ["恶醉", "宿醉"],  # 废牌：污染手牌，弃牌保留分 0
    "呕吐之吻": ["呕吐之吻", "呕吐", "之吻"],
    "叶之吻": ["叶之吻"],
    "恶魔的祝福": ["恶魔的祝福", "祝福"],
    "双杯双饮": ["双杯"],
    "重置一饮": ["重置一饮", "重置枪一饮", "重置"],
    "查验": ["查验"],
    "碎杯破局": ["碎杯"],
    "冷静": ["冷静"],
    "恶魔之肝": ["恶魔之肝", "肝"],
    "天堂地狱": ["天堂地狱"],
    "兴奋剂": ["兴奋剂"],
    "错乱之钟": ["错乱"],
}

# ---------------------------------------------------------------- 窗口与截图

_IGNORED_WINDOW_TITLES = (
    "资源管理器",
    "Explorer",
    "酒诡代打",
    "PukeyTrainer",
    "Bistro",
    "DEMON BAR",
    "Cheat",
    "Trainer",
    "Visual Studio Code",
    "Gemini",
    "酒鬼女神的酒诡 ·",
    "酒诡HUD",
    "酒诡高亮",
)


def _find_game_process_pids() -> set:
    """查找真实游戏进程 PUKEY_GODDESS_SHOT_TRICK-Win64-Shipping.exe 的 PID 集合。"""
    pids = set()
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class PROCESSENTRY32(ctypes.Structure):
            _fields_ = [
                ("dwSize", ctypes.c_uint32),
                ("cntUsage", ctypes.c_uint32),
                ("th32ProcessID", ctypes.c_uint32),
                ("th32DefaultHeapID", ctypes.c_void_p),
                ("th32ModuleID", ctypes.c_uint32),
                ("cntThreads", ctypes.c_uint32),
                ("th32ParentProcessID", ctypes.c_uint32),
                ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", ctypes.c_uint32),
                ("szExeFile", ctypes.c_char * 260),
            ]

        snap = kernel32.CreateToolhelp32Snapshot(0x0002, 0)
        if snap and snap != ctypes.c_void_p(-1).value:
            pe = PROCESSENTRY32()
            pe.dwSize = ctypes.sizeof(PROCESSENTRY32)
            ok = kernel32.Process32First(snap, ctypes.byref(pe))
            while ok:
                exe = pe.szExeFile.decode("utf-8", "ignore").upper()
                if "PUKEY" in exe and "SHIPPING" in exe:
                    pids.add(int(pe.th32ProcessID))
                ok = kernel32.Process32Next(snap, ctypes.byref(pe))
            kernel32.CloseHandle(snap)
    except Exception:
        pass
    return pids


# ============================================================================
# 点击坐标校准表：OCR 自救读到的正确位置会写进 data/click_calibration.json，
# 之后所有「模板/固定坐标」的非视觉路径都优先用这份校准值，自己纠正偏移。
# ============================================================================
CLICK_CALIB_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "click_calibration.json"
)
_CLICK_CALIB: Dict[str, Tuple[int, int]] = {}


def load_click_calibration() -> Dict[str, Tuple[int, int]]:
    global _CLICK_CALIB
    try:
        with open(CLICK_CALIB_PATH, encoding="utf-8") as f:
            raw = json.load(f)
        _CLICK_CALIB = {
            str(k): (int(v[0]), int(v[1]))
            for k, v in (raw or {}).items()
            if isinstance(v, (list, tuple)) and len(v) >= 2
        }
    except Exception:
        _CLICK_CALIB = {}
    return _CLICK_CALIB


def get_calibrated(key: str, default=None):
    """取 OCR 校准过的点击坐标（ref 坐标）；没有校准过就返回 default。"""
    v = _CLICK_CALIB.get(key)
    if v is None:
        return default
    return v if default is None else tuple(v)


def save_click_calibration(key: str, x: int, y: int) -> bool:
    """把 OCR 读到的正确坐标写入校准表（持久化到 data/click_calibration.json）。"""
    key = str(key).strip()
    if not key:
        return False
    _CLICK_CALIB[key] = (int(x), int(y))
    try:
        from core.runtime_paths import path_for as _prod_path

        target = _prod_path(CLICK_CALIB_PATH)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as f:
            json.dump({k: list(v) for k, v in _CLICK_CALIB.items()}, f, ensure_ascii=False, indent=2)
        return True
    except Exception:
        return False


def _visible_client_rect(hwnd) -> Tuple[int, int, int, int]:
    """返回窗口真实可见区（客户区）的 left, top, width, height —— 物理像素。

    必须用客户区：GetWindowRect 把 DWM 不可见边框也算进去（实测屏幕 2560x1600 的
    全屏游戏，GetWindowRect 报 2863x1803）。拿这个尺寸去做 ref→screen 缩放，
    所有点击坐标会被整体放大 ~1.49 倍，表现就是"经常点歪、点牌选不中"。
    """
    try:
        left, top = win32gui.ClientToScreen(hwnd, (0, 0))
        cl, ct, cr, cb = win32gui.GetClientRect(hwnd)
        w, h = int(cr - cl), int(cb - ct)
        if w > 0 and h > 0:
            return int(left), int(top), w, h
    except Exception:
        pass
    l, t, r, b = win32gui.GetWindowRect(hwnd)
    return int(l), int(t), int(r - l), int(b - t)


def find_game_window() -> Optional[dict]:
    if win32gui is None:
        return None
    self_pid = os.getpid()
    game_pids = _find_game_process_pids()
    pid_matches = []
    title_matches = []

    def cb(hwnd, _):
        if not win32gui.IsWindowVisible(hwnd):
            return True
        pid = None
        if win32process is not None:
            try:
                _, pid = win32process.GetWindowThreadProcessId(hwnd)
            except Exception:
                pid = None
        if pid == self_pid:
            return True

        title = win32gui.GetWindowText(hwnd) or ""
        l, t, w, h = _visible_client_rect(hwnd)
        if w < 640 or h < 480:
            return True

        if pid is not None and pid in game_pids:
            pid_matches.append((w * h, hwnd, title, l, t, w, h))
            return True

        if not title or any(x in title for x in _IGNORED_WINDOW_TITLES):
            return True
        clean = title.strip()
        up = title.upper()
        if (
            clean == "酒鬼女神的酒诡"
            or "PUKEY_GODDESS" in up
            or "PUKEY GODDESS" in up
            or "酒鬼女神" in title
        ):
            title_matches.append((w * h, hwnd, title, l, t, w, h))
        return True

    win32gui.EnumWindows(cb, None)
    pool = pid_matches if pid_matches else title_matches
    if not pool:
        return None
    pool.sort(key=lambda item: item[0], reverse=True)
    _, hwnd, title, l, t, w, h = pool[0]
    return {
        "hwnd": hwnd,
        "title": title,
        "left": l,
        "top": t,
        "width": w,
        "height": h,
    }


def focus_game_window(rect: Optional[dict]) -> bool:
    hwnd = rect.get("hwnd") if rect else None
    if win32gui is None or not hwnd:
        return False
    try:
        if win32console is not None:
            chwnd = win32console.GetConsoleWindow()
            if chwnd and chwnd != hwnd:
                win32gui.ShowWindow(chwnd, win32con.SW_MINIMIZE)
    except Exception:
        pass
    ok = False
    try:
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        win32gui.SetWindowPos(
            hwnd,
            win32con.HWND_TOPMOST,
            0,
            0,
            0,
            0,
            win32con.SWP_NOMOVE | win32con.SWP_NOSIZE,
        )
        win32gui.SetWindowPos(
            hwnd,
            win32con.HWND_NOTOPMOST,
            0,
            0,
            0,
            0,
            win32con.SWP_NOMOVE | win32con.SWP_NOSIZE,
        )
        win32gui.SetForegroundWindow(hwnd)
        ok = win32gui.GetForegroundWindow() == hwnd
    except Exception:
        pass
    if not ok:
        try:
            pyautogui.keyDown("alt")
            pyautogui.keyUp("alt")
            win32gui.SetForegroundWindow(hwnd)
            ok = win32gui.GetForegroundWindow() == hwnd
        except Exception:
            pass
    return ok


def grab(rect: dict) -> np.ndarray:
    """PrintWindow 抓游戏窗口本身，被浮窗或其它窗口挡住也能抓到。"""
    hwnd = rect.get("hwnd") if rect else None
    if hwnd and win32gui is not None:
        try:
            l, t, r, b = win32gui.GetWindowRect(hwnd)
            w, h = r - l, b - t
            if w > 0 and h > 0:
                hwndDC = win32gui.GetWindowDC(hwnd)
                mfcDC = ctypes.windll.gdi32.CreateCompatibleDC(hwndDC)
                bmp = ctypes.windll.gdi32.CreateCompatibleBitmap(hwndDC, w, h)
                ctypes.windll.gdi32.SelectObject(mfcDC, bmp)
                ctypes.windll.user32.PrintWindow(hwnd, mfcDC, 2)

                class BIH(ctypes.Structure):
                    _fields_ = [
                        ("biSize", ctypes.c_uint32),
                        ("biWidth", ctypes.c_int32),
                        ("biHeight", ctypes.c_int32),
                        ("biPlanes", ctypes.c_uint16),
                        ("biBitCount", ctypes.c_uint16),
                        ("biCompression", ctypes.c_uint32),
                        ("biSizeImage", ctypes.c_uint32),
                        ("biXPelsPerMeter", ctypes.c_int32),
                        ("biYPelsPerMeter", ctypes.c_int32),
                        ("biClrUsed", ctypes.c_uint32),
                        ("biClrImportant", ctypes.c_uint32),
                    ]

                bi = BIH()
                bi.biSize = ctypes.sizeof(BIH)
                bi.biWidth, bi.biHeight, bi.biPlanes, bi.biBitCount = w, -h, 1, 32
                buf = ctypes.create_string_buffer(w * h * 4)
                ctypes.windll.gdi32.GetDIBits(mfcDC, bmp, 0, h, buf, ctypes.byref(bi), 0)
                arr = np.frombuffer(buf, dtype=np.uint8).reshape(h, w, 4)[:, :, :3].copy()
                ctypes.windll.gdi32.DeleteObject(bmp)
                ctypes.windll.gdi32.DeleteDC(mfcDC)
                win32gui.ReleaseDC(hwnd, hwndDC)
                if arr.max() > 12:
                    # 关键：PrintWindow 位图对应「窗口外框」（含 DWM 阴影，实测 2863x1803），
                    # 而 rect / ref_to_screen 用的是「客户区」（2560x1600）。
                    # 不裁掉这圈边框，画面会被整体压缩 ~0.89 倍，所有坐标随之错位
                    # （表现：点牌选不中、点确认没反应、弃牌计数一直 0/N）。
                    try:
                        cl, ct = win32gui.ClientToScreen(hwnd, (0, 0))
                        rc = win32gui.GetClientRect(hwnd)
                        ox, oy = int(cl - l), int(ct - t)
                        cw, ch = int(rc[2] - rc[0]), int(rc[3] - rc[1])
                        if 0 <= ox < w and 0 <= oy < h and cw > 0 and ch > 0:
                            cropped = arr[oy : oy + ch, ox : ox + cw]
                            if cropped.size:
                                arr = cropped.copy()
                    except Exception:
                        pass
                    return arr
        except Exception:
            pass
    with mss() as sct:
        mon = {
            "left": rect["left"],
            "top": rect["top"],
            "width": rect["width"],
            "height": rect["height"],
        }
        raw = np.array(sct.grab(mon))
    return raw[:, :, :3]


def to_ref(img: np.ndarray) -> np.ndarray:
    h, w = img.shape[:2]
    if (w, h) == (REF_W, REF_H):
        return img
    return cv2.resize(img, (REF_W, REF_H), interpolation=cv2.INTER_AREA)


def ref_to_screen(rect: dict, px: float, py: float) -> Tuple[int, int]:
    return (
        int(rect["left"] + px * rect["width"] / REF_W),
        int(rect["top"] + py * rect["height"] / REF_H),
    )


def abs_point(rect: dict, px: float, py: float) -> Tuple[int, int]:
    return ref_to_screen(rect, px, py)


_INPUT_CLAMP_WARNED = [False]


def _set_cursor_pos(x: int, y: int) -> None:
    """瞬间移动鼠标到指定**物理**屏幕坐标（内部换算成系统输入坐标）。

    实机 18:45 根因：ref_to_screen 产出物理像素(2560x1600)，但进程 DPI-unaware
    时系统输入空间只有 1707x1067，SetCursorPos(877,1078) 会被截断成 (877,1066)，
    杯子一个都点不中 → 日志狂刷「点杯未生效」。这里按比例换算一次即可。
    """
    scale = _input_scale()
    tx = int(round(x * scale))
    ty = int(round(y * scale))
    try:
        if ctypes.windll.user32.SetCursorPos(tx, ty):
            if not _INPUT_CLAMP_WARNED[0]:
                try:
                    import ctypes.wintypes as _wt

                    pt = _wt.POINT()
                    ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
                    if abs(pt.x - tx) > 2 or abs(pt.y - ty) > 2:
                        _INPUT_CLAMP_WARNED[0] = True
                        print(
                            "[vision] 警告：点击坐标被系统截断 (%d,%d)->(%d,%d)"
                            % (tx, ty, pt.x, pt.y)
                        )
                except Exception:
                    pass
            return
    except Exception:
        pass
    try:
        pyautogui.moveTo(tx, ty, duration=0)
    except Exception:
        pass


def solid_click(x: int, y: int, hold: float = 0.05) -> None:
    invalidate_ocr()
    _set_cursor_pos(x, y)
    pyautogui.mouseDown()
    time.sleep(hold)
    pyautogui.mouseUp()


def click_ref(rect: dict, px: float, py: float) -> Tuple[int, int]:
    # 统一走悬停停顿点击：所有 ref 坐标点击（选牌/按钮/酒杯）都获得
    # move → dwell → down → hold → up 的完整序列，避免引擎吞掉瞬时点击。
    return hover_click_ref(rect, px, py)


def hover_click_ref(
    rect: dict,
    px: float,
    py: float,
    dwell: float = 0.06,
    hold: float = 0.045,
) -> Tuple[int, int]:
    """悬停停顿后按下/抬起：规避游戏引擎吞掉瞬时点击与扇形卡牌上移动画。

    实机根因（2026-12-13）：旧 click_ref 直接瞬移+50ms 点击，卡牌悬停会上移，
    鼠标落在旧位置；同时首次点击常被窗口激活/动画 eats 掉。这里统一加：
      move → dwell(40~80ms) → 再确认位置 → down → hold(35~60ms) → up。
    """
    invalidate_ocr()
    x, y = ref_to_screen(rect, px, py)
    _set_cursor_pos(x, y)
    time.sleep(max(0.0, float(dwell)))
    _set_cursor_pos(x, y)  # 悬停动画导致卡牌位移后，重新压回目标中心
    pyautogui.mouseDown()
    time.sleep(max(0.0, float(hold)))
    pyautogui.mouseUp()
    return x, y


def hover_ref(rect: dict, px: float, py: float) -> Tuple[int, int]:
    """只把鼠标移到目标（不点击），用于悬停在卡牌上看详情。"""
    x, y = ref_to_screen(rect, px, py)
    _set_cursor_pos(x, y)
    return x, y


# ---------------------------------------------------------------- 模板匹配

_TPL_MEM: Dict[str, Optional[np.ndarray]] = {}
_PYR_SCALE = 0.5


def load_tpl(name: str) -> Optional[np.ndarray]:
    if name in _TPL_MEM:
        return _TPL_MEM[name]
    path = os.path.join(TPL_DIR, name)
    if not os.path.exists(path):
        fallback = os.path.join(resource_path("templates"), name)
        path = fallback if os.path.exists(fallback) else path
    if not os.path.exists(path):
        return None
    tpl = cv2.imdecode(np.fromfile(path, dtype=np.uint8), cv2.IMREAD_COLOR)
    _TPL_MEM[name] = tpl
    return tpl


def find_template(img: np.ndarray, name: str, threshold: float = 0.8):
    tpl = load_tpl(name)
    if tpl is None:
        return None
    th, tw = tpl.shape[:2]
    scale = _PYR_SCALE
    small = cv2.resize(img, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    stpl = cv2.resize(tpl, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    sres = cv2.matchTemplate(small, stpl, cv2.TM_CCOEFF_NORMED)
    _, smax, _, sloc = cv2.minMaxLoc(sres)
    if smax < threshold - 0.12:
        return None
    cx0 = int(sloc[0] / scale)
    cy0 = int(sloc[1] / scale)
    m = 12
    x1 = max(0, cx0 - m)
    y1 = max(0, cy0 - m)
    x2 = min(img.shape[1], cx0 + tw + m)
    y2 = min(img.shape[0], cy0 + th + m)
    roi = img[y1:y2, x1:x2]
    if roi.shape[0] < th or roi.shape[1] < tw:
        if smax >= threshold:
            return (cx0 + tw // 2, cy0 + th // 2, round(float(smax), 3))
        return None
    res = cv2.matchTemplate(roi, tpl, cv2.TM_CCOEFF_NORMED)
    _, maxv, _, maxloc = cv2.minMaxLoc(res)
    if maxv < threshold:
        return None
    return (x1 + maxloc[0] + tw // 2, y1 + maxloc[1] + th // 2, round(float(maxv), 3))


def find_back_button(img: np.ndarray):
    """「返回」按钮：模板优先，右下角深色实心矩形兜底。

    实机 19:55 卡死：查验/选杯类界面右下角是黑底白字「返回」，样式与
    back_button.png 模板不一致 → 模板失配 → 连 handle_check_mode 都进不去，
    整帧被跳过，打出「恶魔的祝福」后停在选杯界面不动。
    """
    hit = find_button(img, "back_button.png", ["返回"], 0.8)
    if hit is not None:
        return hit
    if img is None or getattr(img, "size", 0) == 0:
        return None
    h, w = img.shape[:2]
    x1, y1, x2, y2 = int(w * 0.72), int(h * 0.74), int(w * 0.94), int(h * 0.94)
    roi = img[y1:y2, x1:x2]
    if roi.size == 0:
        return None
    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    v, sat = hsv[:, :, 2], hsv[:, :, 1]
    mask = ((v < 95) & (sat < 95)).astype(np.uint8)  # 黑底按钮（背景是暗红但饱和度高）
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    n, _lab, stats, cent = cv2.connectedComponentsWithStats(mask)
    best, best_area = None, 0
    for i in range(1, n):
        x, y, bw, bh, area = stats[i]
        if bw < w * 0.05 or bw > w * 0.25:
            continue
        if bh < h * 0.03 or bh > h * 0.10:
            continue
        if area < w * h * 0.0012:
            continue
        if bw / max(1, bh) < 1.4:
            continue
        fill = area / float(max(1, bw * bh))
        if fill < 0.55:
            continue
        if area > best_area:
            best_area = area
            best = (int(x1 + cent[i][0]), int(y1 + cent[i][1]), round(float(min(0.9, fill)), 3))
    if best is not None:
        return best
    # 第三判据：按钮是「半透明黑底 + 白字」，透出背景后颜色判据会漏 → 直接找白字横排。
    # ROI 已限定右下角，中央的「选吧」不会进这个区域。
    white = ((v > 180) & (sat < 70)).astype(np.uint8)
    n2, _l2, st2, _c2 = cv2.connectedComponentsWithStats(white)
    chars = [
        (st2[i][0], st2[i][1], st2[i][2], st2[i][3])
        for i in range(1, n2)
        if 10 <= st2[i][2] <= 70 and 16 <= st2[i][3] <= 70 and st2[i][4] >= 70
    ]
    if len(chars) >= 2:
        chars.sort(key=lambda t: t[0])
        row = [chars[0]]
        for c in chars[1:]:
            cy_row = row[-1][1] + row[-1][3] / 2.0
            cy_new = c[1] + c[3] / 2.0
            gap = c[0] - (row[-1][0] + row[-1][2])
            if abs(cy_new - cy_row) < 16 and gap < 26:
                row.append(c)
            else:
                continue
        if len(row) >= 2:
            left = min(c[0] for c in row)
            right = max(c[0] + c[2] for c in row)
            top = min(c[1] for c in row)
            bot = max(c[1] + c[3] for c in row)
            return (int(x1 + (left + right) / 2), int(y1 + (top + bot) / 2), 0.5)
    return best


def find_pink_button(img: np.ndarray, side: str = "right", min_ratio: float = 0.004):
    """粉色面板色块兜底定位（规则弹窗「接受 / 更改」、部分粉色确认键）。

    模板匹配在弹窗缩放/亮度变化时会整帧失配，导致规则界面永远点不动。
    这里按「下半屏 + 粉色 + 实心横矩形 + 高填充率」挑出最大色块，作为第二判据。
    side: "right" 只看右半屏（接受），"left" 只看左半屏（更改），"any" 全屏。
    返回 (cx, cy, conf) 或 None（坐标已换算回原图）。
    """
    if img is None or getattr(img, "size", 0) == 0:
        return None
    # 半分辨率检测：全图 int16 掩码太贵（~60ms/帧），缩一半后 ~15ms
    scale = 0.5
    work = cv2.resize(img, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    h, w = work.shape[:2]
    b = work[:, :, 0].astype(np.int16)
    g = work[:, :, 1].astype(np.int16)
    r = work[:, :, 2].astype(np.int16)
    # 亮粉：#FF3B8D 一类（R 高、G 低、B 中），同时排除纯白与暗红
    mask = (r > 170) & (g < 145) & (b > 85) & (b < 215) & ((r - g) > 80) & ((b - g) > 18)
    mask = mask.astype(np.uint8)
    mask[: int(h * 0.42), :] = 0  # 按钮都在下半屏
    if side == "right":
        mask[:, : int(w * 0.45)] = 0
    elif side == "left":
        mask[:, int(w * 0.55) :] = 0
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((6, 6), np.uint8))
    n, _lab, stats, cent = cv2.connectedComponentsWithStats(mask)
    best = None
    best_area = 0
    min_area = w * h * min_ratio
    for i in range(1, n):
        x, y, bw, bh, area = stats[i]
        if area < min_area:
            continue
        if bh < h * 0.025 or bh > h * 0.16:
            continue
        if bw < w * 0.035:
            continue
        ratio = bw / max(1, bh)
        if ratio < 1.5 or ratio > 6.0:
            continue
        fill = area / float(max(1, bw * bh))
        if fill < 0.45:  # 实心按钮；头发/裙摆填充率低
            continue
        if area > best_area:
            best_area = area
            best = (
                int(cent[i][0] / scale),
                int(cent[i][1] / scale),
                round(float(min(0.99, fill)), 3),
            )
    return best


# 弃牌按钮热区（参考系相对坐标）：实机在右下角，横向实心洋红色块。
DISCARD_BTN_ZONE = (0.72, 0.52, 1.0, 0.97)


def find_discard_button(img: np.ndarray):
    """定位「弃牌」洋红大按钮，返回 (cx, cy, x1, y1, x2, y2) 参考坐标 或 None。

    实机根因（18:08 复现）：固定计数区 (1650,940,1800,1000) 压不到按钮里的
    「(1/1)」文字，read_discard_count / has_discard_count_text 全部失败，
    tick 直接落到调配分支，日志一直刷「调配酒水」。其实整块按钮的洋红色
    非常好认，用它同时做「是否弃牌界面」与「计数读取区域」的锚点最稳。
    """
    if img is None or getattr(img, "size", 0) == 0:
        return None
    scale = 0.5
    work = cv2.resize(img, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    h, w = work.shape[:2]
    b = work[:, :, 0].astype(np.int16)
    g = work[:, :, 1].astype(np.int16)
    r = work[:, :, 2].astype(np.int16)
    mask = (r > 165) & (g < 150) & (b > 80) & (b < 220) & ((r - g) > 75) & ((b - g) > 15)
    mask = mask.astype(np.uint8)
    zx1, zy1, zx2, zy2 = DISCARD_BTN_ZONE
    mask[: int(h * zy1), :] = 0
    mask[int(h * zy2) :, :] = 0
    mask[:, : int(w * zx1)] = 0
    mask[:, int(w * zx2) :] = 0
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    n, _lab, stats, cent = cv2.connectedComponentsWithStats(mask)
    best = None
    best_area = 0
    for i in range(1, n):
        x, y, bw, bh, area = stats[i]
        if bw < w * 0.07 or bw > w * 0.42:
            continue
        if bh < h * 0.05 or bh > h * 0.24:
            continue
        ratio = bw / float(max(1, bh))
        if ratio < 1.2 or ratio > 5.5:
            continue
        if area / float(max(1, bw * bh)) < 0.5:  # 实心按钮；排除细碎光效
            continue
        if area > best_area:
            best_area = area
            best = (
                int(cent[i][0] / scale),
                int(cent[i][1] / scale),
                int(x / scale),
                int(y / scale),
                int((x + bw) / scale),
                int((y + bh) / scale),
            )
    return best


def discard_count_region(img: np.ndarray):
    """计数「(n/m)」的实际读取区域：优先由洋红按钮包围盒下半部推导。"""
    btn = find_discard_button(img)
    if btn is None:
        return None
    _cx, _cy, x1, y1, x2, y2 = btn
    h = max(1, y2 - y1)
    return (x1, y1 + int(h * 0.42), x2 + 4, y2 + 6)


def find_button(
    img: np.ndarray,
    tpl_name: str,
    keywords: List[str],
    threshold: float = 0.8,
    use_ocr_fallback: bool = True,
):
    """先模板匹配；仅当 use_ocr_fallback 且极速模式关闭时才用 OCR 文字定位。"""
    hit = find_template(img, tpl_name, threshold)
    if hit is not None or not use_ocr_fallback or DISABLE_OCR:
        return hit
    res, _ = ocr_cached(img)
    for item in res or []:
        txt = str(item[1]).strip()
        if any(k in txt for k in keywords):
            box = item[0]
            cx = int(sum(p[0] for p in box) / len(box))
            cy = int(sum(p[1] for p in box) / len(box))
            return (cx, cy, 0.0)
    return None


# ---------------------------------------------------------------- 数字与 OCR

_OCR = None
_OCR_LOCK = threading.Lock()
_OCR_SLOT = {"ts": 0.0, "res": None, "img_shape": None}
_OCR_TTL = 0.6
_OCR_STAT = {"hit": 0, "miss": 0}


def ocr_engine():
    """极速模式默认开启：绝不 import / 实例化 RapidOCR。"""
    global _OCR
    if DISABLE_OCR:
        return None
    if _OCR is None:
        from rapidocr_onnxruntime import RapidOCR

        try:
            _OCR = RapidOCR()
        except Exception:
            if hasattr(sys, "_MEIPASS"):
                cfg_path = os.path.join(sys._MEIPASS, "rapidocr_onnxruntime", "config.yaml")
                if os.path.exists(cfg_path):
                    _OCR = RapidOCR(config_path=cfg_path)
                else:
                    raise
            else:
                raise
    return _OCR


def invalidate_ocr() -> None:
    _OCR_SLOT["ts"] = 0.0
    _OCR_SLOT["res"] = None


def ocr_raw(img: np.ndarray):
    """线程安全地对局部图/拼接图执行一次 OCR（不污染主帧 TTL 缓存）。
    极速模式下直接返回空结果，绝不加载模型。返回形状恒为 (res, elapse)。"""
    if DISABLE_OCR:
        return [], None
    with _OCR_LOCK:
        engine = ocr_engine()
        if engine is None:
            return [], None
        out = engine(img)
        if isinstance(out, tuple) and len(out) >= 2:
            return out[0], out[1]
        return out, None


def ocr_cached(img: np.ndarray):
    """带 TTL 的全图 OCR。TTL 内复用最近一次结果；超时才跑 RapidOCR。
    极速模式下直接返回空结果，绝不加载模型。返回形状恒为 (res, elapse)。"""
    if DISABLE_OCR:
        return [], None
    now = time.time()
    if _OCR_SLOT["res"] is not None and now - _OCR_SLOT["ts"] <= _OCR_TTL:
        _OCR_STAT["hit"] += 1
        return _OCR_SLOT["res"]
    with _OCR_LOCK:
        now2 = time.time()
        if _OCR_SLOT["res"] is not None and now2 - _OCR_SLOT["ts"] <= _OCR_TTL:
            _OCR_STAT["hit"] += 1
            return _OCR_SLOT["res"]
        _OCR_STAT["miss"] += 1
        engine = ocr_engine()
        if engine is None:
            return [], None
        out = engine(img)
        if isinstance(out, tuple) and len(out) >= 2:
            pair = (out[0], out[1])
        else:
            pair = (out, None)
        _OCR_SLOT["ts"] = time.time()
        _OCR_SLOT["res"] = pair
        _OCR_SLOT["img_shape"] = img.shape[:2] if img is not None else None
        return pair


def digit_components(crop, cream=True, min_h=62, min_y=8):
    b, g, r = crop[:, :, 0], crop[:, :, 1], crop[:, :, 2]
    if cream:
        mask = ((r > 195) & (g > 195) & (b > 140)).astype(np.uint8) * 255
    else:
        mask = ((r > 175) & (g > 175) & (b > 175)).astype(np.uint8) * 255
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
    n, lab, stats, _ = cv2.connectedComponentsWithStats(mask)
    out = []
    for i in range(1, n):
        x, y, w, h, area = stats[i]
        if area < 40 or h < min_h or w < 8:
            continue
        if min_y is not None and y < min_y:
            continue
        comp = ((lab[y : y + h, x : x + w] == i).astype(np.uint8) * 255)
        out.append((int(x), int(y), int(w), int(h), comp))
    return sorted(out, key=lambda c: c[0])


def classify_digit(comp):
    best, best_v = None, -1.0
    target = cv2.resize(comp, (48, 72), interpolation=cv2.INTER_AREA)
    names = ["digit_%s.png" % d for d in "015724"]
    names += ["digit_ami_%s.png" % d for d in "0123456789"]
    for name in names:
        tpl = load_tpl(name)
        if tpl is None:
            continue
        if tpl.ndim == 3:
            tpl = cv2.cvtColor(tpl, cv2.COLOR_BGR2GRAY)
        tpl = cv2.resize(tpl, (48, 72), interpolation=cv2.INTER_AREA)
        v = cv2.matchTemplate(target, tpl, cv2.TM_CCOEFF_NORMED)[0, 0]
        if v > best_v:
            best, best_v = name.split("_")[-1][0], v
    return best if best_v > 0.35 else None


def region_pixels(img, key):
    x1, y1, x2, y2 = REGIONS[key]
    h, w = img.shape[:2]
    return img[int(y1 * h) : int(y2 * h), int(x1 * w) : int(x2 * w)]


def read_digits_loose(crop, thr=120, min_h=25, min_area=80):
    if crop is None or crop.size == 0:
        return None
    b, g, r = crop[:, :, 0], crop[:, :, 1], crop[:, :, 2]
    mask = ((r > thr) & (g > thr) & (b > thr)).astype(np.uint8) * 255
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
    n, lab, stats, _ = cv2.connectedComponentsWithStats(mask)
    comps = []
    for i in range(1, n):
        x, y, w, h, ar = stats[i]
        if ar < min_area or h < min_h or w < 6:
            continue
        if w > 70 or h > 110:
            continue
        comp = ((lab[y : y + h, x : x + w] == i).astype(np.uint8) * 255)
        comps.append((x, y, w, h, comp))
    if not comps:
        return None
    comps = comps[:3]
    if len(comps) > 1:
        ys = [c[1] for c in comps]
        med = sorted(ys)[len(ys) // 2]
        comps = [c for c in comps if abs(c[1] - med) <= 40]
    comps.sort(key=lambda c: c[0])
    text = ""
    for _, _, _, _, comp in comps:
        d = classify_digit(comp)
        if d is None:
            return None
        text += d
    return int(text) if text and text.isdigit() else None


def read_number(crop, cream=True, y_range=None):
    comps = digit_components(crop, cream=cream, min_h=18)
    if y_range:
        comps = [c for c in comps if y_range[0] <= c[1] <= y_range[1]]
    text = ""
    for _, _, _, _, comp in comps:
        d = classify_digit(comp)
        text += d if d else "?"
    if not text or "?" in text:
        return None
    return int(text)


def _components_at(crop, thr):
    if crop is None or crop.size == 0:
        return []
    gray = (crop[:, :, 0].astype(int) + crop[:, :, 1].astype(int) + crop[:, :, 2].astype(int)) / 3.0
    mask = (gray > thr).astype(np.uint8) * 255
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
    n, lab, stats, _ = cv2.connectedComponentsWithStats(mask)
    out = []
    for i in range(1, n):
        x, y, w, h, ar = stats[i]
        if ar < 50 or h < 18 or w < 5 or w > 80 or h > 120:
            continue
        comp = ((lab[y : y + h, x : x + w] == i).astype(np.uint8) * 255)
        out.append((int(x), int(y), int(w), int(h), comp))
    return out


def _read_row(crop, thr):
    comps = _components_at(crop, thr)
    if not comps:
        return None
    comps.sort(key=lambda t: t[1])
    rows = []
    for c in comps:
        placed = False
        for r in rows:
            if abs(r["cy"] - c[1]) < 40:
                r["i"].append(c)
                r["cy"] = (r["cy"] + c[1]) / 2
                placed = True
                break
        if not placed:
            rows.append({"cy": c[1], "i": [c]})
    rows.sort(key=lambda r: len(r["i"]), reverse=True)
    items = rows[0]["i"]
    items.sort(key=lambda t: t[0])
    text = "".join(classify_digit(x[4]) or "?" for x in items)
    return int(text) if text.isdigit() and "?" not in text else None


def read_single_digit(crop, thr=160, min_h=30):
    comps = _components_at(crop, thr)
    if not comps:
        comps = _components_at(crop, 120)
    if not comps:
        return None
    best = max(comps, key=lambda c: c[2] * c[3])
    if best[3] < min_h:
        return None
    d = classify_digit(best[4])
    return int(d) if d and d.isdigit() else None


# 弃牌计数区域（参考系 1920x1199）：按钮内「(n/m)」文字。实机实测：
# 「弃牌」二字在 y≈900，「(1/1)」在 y≈949~988，x≈1674~1733。
DISCARD_COUNT_RECT = (1650, 940, 1800, 1000)

# 弃牌确认按钮中心（参考系 1920x1199）。
# 实机 17:56 验证：鼠标悬停时按钮变亮粉色，粉色块中心 (1717, 884)；
# 点这里能正常推进界面（旧值 1708/965 落在按钮下沿的墙面文字上，点不动）。
DISCARD_CONFIRM_XY = (1702, 940)


def _discard_count_crop(img, rect):
    x1, y1, x2, y2 = rect
    h, w = img.shape[:2]
    sx, sy = w / REF_W, h / REF_H
    x1 = max(0, int(x1 * sx)); y1 = max(0, int(y1 * sy))
    x2 = min(w, int(x2 * sx)); y2 = min(h, int(y2 * sy))
    if x2 <= x1 or y2 <= y1:
        return None
    return img[y1:y2, x1:x2]


def _button_text_rows(img, bbox) -> List[list]:
    """把洋红按钮内的白字按行拆分，返回按 y 从上到下的行列表（每行是组件数组）。

    关键鉴别（实机 18:21 复现）：「弃牌」按钮是**两行**文字（上「弃牌」下「(1/1)」），
    而「对决」按钮是**一行**。洋红色块本身完全一样，只能靠文字行数区分。
    不满足两行的按钮（例如对决）返回空列表。
    """
    x1, y1, x2, y2 = bbox[2], bbox[3], bbox[4], bbox[5]
    h_img, w_img = img.shape[:2]
    x1 = max(0, int(x1)); y1 = max(0, int(y1))
    x2 = min(w_img, int(x2)); y2 = min(h_img, int(y2))
    if x2 <= x1 or y2 <= y1:
        return []
    crop = img[y1:y2, x1:x2]
    for thr in (200, 190, 180):
        gray = (crop[:, :, 0].astype(int) + crop[:, :, 1].astype(int) + crop[:, :, 2].astype(int)) / 3.0
        mask = (gray > thr).astype(np.uint8) * 255
        n, lab, stats, _ = cv2.connectedComponentsWithStats(mask)
        comps = []
        for i in range(1, n):
            x, y, w, h, ar = stats[i]
            if ar < 30 or w < 3 or h < 12 or w > 90 or h > 80:
                continue
            comp = (lab[y : y + h, x : x + w] == i).astype(np.uint8) * 255
            comps.append((int(x), int(y), int(w), int(h), comp))
        if len(comps) < 4:
            continue
        comps.sort(key=lambda c: c[1])
        rows: List[list] = []
        cur = [comps[0]]
        for c in comps[1:]:
            if abs((c[1] + c[3] / 2.0) - (cur[-1][1] + cur[-1][3] / 2.0)) <= 14:
                cur.append(c)
            else:
                rows.append(cur)
                cur = [c]
        rows.append(cur)
        rows = [sorted(r, key=lambda c: c[0]) for r in rows if len(r) >= 2]
        if len(rows) >= 2:
            return sorted(rows, key=lambda r: r[0][1])
    return []


def _row_looks_like_count(row) -> bool:
    """「(a/b)」结构校验：恰好 5 个窄字块，且两侧括号比中间数字更高。

    这条校验专门挡住「对决」这类误判：对决只有一行、字符更宽，凑不出该结构。
    """
    if len(row) != 5:
        return False
    if any(c[2] > 20 for c in row):  # 全部必须是窄字形（数字/括号/斜杠）
        return False
    hs = [c[3] for c in row]
    mid_max = max(hs[1:4])
    if hs[0] < mid_max - 2 or hs[4] < mid_max - 2:
        return False
    return True


def _white_comps(crop, thr: int):
    """取白/浅色字形的连通块，**不做闭运算**（闭运算会把「(0」粘成一团）。

    注意两档亮度都要覆盖：
      - 已选牌时按钮是亮洋红、文字接近纯白（gray≈255）；
      - 未选牌时按钮变灰、文字也随之变暗（实测 gray 峰值仅 ≈180）。
    """
    if crop is None or crop.size == 0:
        return []
    gray = (crop[:, :, 0].astype(int) + crop[:, :, 1].astype(int) + crop[:, :, 2].astype(int)) / 3.0
    mask = (gray > thr).astype(np.uint8) * 255
    n, lab, stats, _ = cv2.connectedComponentsWithStats(mask)
    out = []
    for i in range(1, n):
        x, y, w, h, ar = stats[i]
        if ar < 20 or w < 3 or h < 12 or w > 50 or h > 60:
            continue
        comp = (lab[y : y + h, x : x + w] == i).astype(np.uint8) * 255
        out.append((int(x), int(y), int(w), int(h), comp))
    return out


def _group_rows(comps, y_gap: int = 14) -> List[list]:
    if not comps:
        return []
    comps = sorted(comps, key=lambda c: c[1])
    rows: List[list] = []
    cur = [comps[0]]
    for c in comps[1:]:
        if abs((c[1] + c[3] / 2.0) - (cur[-1][1] + cur[-1][3] / 2.0)) <= y_gap:
            cur.append(c)
        else:
            rows.append(cur)
            cur = [c]
    rows.append(cur)
    return [sorted(r, key=lambda c: c[0]) for r in rows if len(r) >= 2]


def _x_runs(row, gap: int = 14) -> List[list]:
    if not row:
        return []
    runs: List[list] = []
    cur = [row[0]]
    for c in row[1:]:
        if c[0] - (cur[-1][0] + cur[-1][2]) <= gap:
            cur.append(c)
        else:
            runs.append(cur)
            cur = [c]
    runs.append(cur)
    return runs


# 计数文字搜索区（相对坐标）：覆盖灰/亮两种按钮状态下的「(n/m)」
DISCARD_COUNT_SEARCH_ZONE = (0.82, 0.68, 0.97, 0.88)


def _find_count_row(crop) -> Optional[list]:
    """在给定裁剪里找「(a/b)」字行，多阈值兼容亮字与暗字。"""
    if crop is None or crop.size == 0:
        return None
    for thr in (210, 200, 190, 180, 170, 160, 150, 140, 130, 120):
        for row in _group_rows(_white_comps(crop, thr)):
            for run in _x_runs(row):
                if _row_looks_like_count(run):
                    return run
    return None


def _parse_count_row(row) -> Optional[Tuple[int, int]]:
    """把「(a/b)」按 x 聚类，去掉两侧括号后取首尾数字。"""
    if not row:
        return None
    for run in sorted(_x_runs(row), key=lambda r: -len(r)):
        if not _row_looks_like_count(run):
            continue
        inner = run[1:-1]  # 去掉两侧括号
        a_d = classify_digit(inner[0][4])
        b_d = classify_digit(inner[-1][4])
        if not (a_d and b_d and a_d.isdigit() and b_d.isdigit()):
            continue
        a, b = int(a_d), int(b_d)
        if 0 <= a <= b <= 8:
            return a, b
    return None


def _discard_button_rows(img) -> List[list]:
    btn = find_discard_button(img)
    if btn is None:
        return []
    rows = _button_text_rows(img, btn)
    if len(rows) < 2 or not _row_looks_like_count(rows[-1]):
        return []  # 单行/结构不符（对决）→ 不是弃牌
    return rows


def _count_search_crop(img, rect=None):
    if rect is not None:
        return _discard_count_crop(img, rect)
    h, w = img.shape[:2]
    x1, y1, x2, y2 = DISCARD_COUNT_SEARCH_ZONE
    return img[int(h * y1):int(h * y2), int(w * x1):int(w * x2)]


def has_discard_count_text(img, rect: Optional[Tuple[int, int, int, int]] = None) -> bool:
    """弃牌界面判据：按钮内存在「(n/m)」形态的白字行（灰/亮按钮都适用）。"""
    if rect is None and _discard_button_rows(img):
        return True
    return _find_count_row(_count_search_crop(img, rect)) is not None


def read_discard_count(img, rect: Optional[Tuple[int, int, int, int]] = None) -> Optional[Tuple[int, int]]:
    """纯模板数字识别弃牌计数 (sel, need)，不依赖 OCR / 不依赖按钮颜色。"""
    if rect is None:
        rows = _discard_button_rows(img)
        if rows:
            got = _parse_count_row(rows[-1])
            if got is not None:
                return got
    return _parse_count_row(_find_count_row(_count_search_crop(img, rect)))


def _read_score_panel(img):
    """动态读右上角 FEMME/YOU 面板，返回 (pcur, pcap, dcur, dcap) 或 None。"""
    H, W = img.shape[:2]
    res, _ = ocr_cached(img)
    femme_box = None
    for it in res or []:
        if not it or len(it) < 2 or not it[1]:
            continue
        up = it[1].strip().upper().replace(" ", "")
        if "FEMME" in up:
            box = np.array(it[0])
            femme_box = (
                int(box[:, 0].min()),
                int(box[:, 1].min()),
                int(box[:, 0].max()),
                int(box[:, 1].max()),
            )
            break
    if femme_box is None:
        return None
    fx1, fy1, fx2, fy2 = femme_box
    wl = max(20, fx2 - fx1)
    fcx = int(fx1 + 0.5 * wl)
    ycx = int(fx1 + 2.0 * wl)

    band = img[max(0, fy1) : min(H, fy1 + int(3.2 * wl)), max(0, fcx - 55) : min(W, fcx + 55)]
    comps = _components_at(band, 120)
    rows = []
    for x, y, w, h, comp in comps:
        ty = max(0, fy1) + y
        placed = False
        for r in rows:
            if abs(r["y"] - ty) < 45:
                r["items"].append((x, comp))
                placed = True
                break
        if not placed:
            rows.append({"y": ty, "items": [(x, comp)]})
    cap_y = None
    dcap = None
    for r in sorted(rows, key=lambda r: r["y"]):
        r["items"].sort(key=lambda t: t[0])
        t = "".join(classify_digit(c[1]) or "?" for c in r["items"])
        if t.isdigit() and int(t) >= 10:
            cap_y, dcap = r["y"], int(t)
    if cap_y is None:
        return None

    cur_y = int(cap_y - 1.08 * wl)

    def grab_val(cx, cy, thr, half=None):
        if half is None:
            half = max(38, int(0.55 * wl))
        c = img[max(0, cy - half) : min(H, cy + half), max(0, cx - half) : min(W, cx + half)]
        return _read_row(c, thr)

    dcur = grab_val(fcx, cur_y, 60)
    pcur = grab_val(ycx, cur_y, 60)

    pcap = None
    band_y = img[max(0, cap_y - 38) : min(H, cap_y + 38), max(0, ycx - 50) : min(W, ycx + 50)]
    cy_comps = _components_at(band_y, 120)
    if cy_comps:
        cy_comps.sort(key=lambda t: t[0])
        t = "".join(classify_digit(c[4]) or "?" for c in cy_comps)
        if t.isdigit():
            pcap = int(t)

    return pcur, pcap, dcur, dcap


_STATE_CACHE: Dict[str, Optional[int]] = {
    "pcur": None,
    "pcap": None,
    "dcur": None,
    "dcap": None,
    "had_pos": False,
}


def reset_state_cache() -> None:
    _STATE_CACHE["pcur"] = None
    _STATE_CACHE["pcap"] = None
    _STATE_CACHE["dcur"] = None
    _STATE_CACHE["dcap"] = None
    _STATE_CACHE["had_pos"] = False


def read_state(img: np.ndarray, bridge_state: Optional[dict] = None) -> dict:
    """读取桌面三杯与双方醉酒度，优先 UE4SS 桥接 / mem_state，最后回退 OCR+缓存。"""
    if bridge_state and isinstance(bridge_state, dict):
        cups = bridge_state.get("cups")
        drinks = bridge_state.get("drinks")
        pcur = bridge_state.get("player_cur")
        pcap = bridge_state.get("player_max")
        dcur = bridge_state.get("femme_cur")
        dcap = bridge_state.get("femme_max")
        if (
            isinstance(cups, list)
            and len(cups) >= 3
            and pcur is not None
            and pcap is not None
            and dcur is not None
            and dcap is not None
        ):
            abvs = [cups[0], cups[1], cups[2]]
            if all(v is None for v in abvs) and isinstance(drinks, list) and len(drinks) >= 3:
                if any(v is not None for v in drinks[:3]):
                    abvs = [drinks[0], drinks[1], drinks[2]]
            _STATE_CACHE["pcur"] = int(pcur)
            _STATE_CACHE["pcap"] = int(pcap)
            _STATE_CACHE["dcur"] = int(dcur)
            _STATE_CACHE["dcap"] = int(dcap)
            if int(pcur) > 0:
                _STATE_CACHE["had_pos"] = True
            return {
                "abvs": abvs,
                "player": (int(pcur), int(pcap)),
                "demon": (int(dcur), int(dcap)),
                "source": "ue4ss",
            }

    try:
        import mem_state

        ms = mem_state.read_state_mem()
        if ms:
            return ms
    except Exception:
        pass

    bottle_crop = region_pixels(img, "bottles")
    abvs = []
    comps = digit_components(bottle_crop, cream=True, min_h=62, min_y=8)
    groups = []
    for c in comps:
        x = c[0]
        if not groups or x - groups[-1][-1][0] > 55:
            groups.append([c])
        else:
            groups[-1].append(c)
    for g in groups[:3]:
        text = ""
        for _, _, _, _, comp in g:
            d = classify_digit(comp)
            text += d if d else "?"
        abvs.append(int(text) if text.isdigit() else None)
    while len(abvs) < 3:
        abvs.append(None)

    panel = _read_score_panel(img)
    if panel is not None:
        pcur, pcap, dcur, dcap = panel
        if dcur is not None and dcap is not None and dcur == dcap and dcap > 80:
            dcur = dcap = None
        if dcur is not None and dcap is not None and dcur > dcap + 10:
            dcur = dcap = None
        prev_dcap = _STATE_CACHE.get("dcap")
        if dcap is not None and prev_dcap and abs(dcap - prev_dcap) > 40:
            dcur = dcap = None
        if dcur is None or dcap is None:
            dcur = _STATE_CACHE.get("dcur")
            dcap = _STATE_CACHE.get("dcap")
            if dcap is None:
                dcap = 42
            if dcur is None:
                dcur = 0
    else:
        pcur = _STATE_CACHE.get("pcur")
        pcap = _STATE_CACHE.get("pcap")
        dcur = _STATE_CACHE.get("dcur")
        dcap = _STATE_CACHE.get("dcap")
        if pcap is None:
            pcap = 31
        if dcap is None:
            dcap = 42

    if dcur is None:
        dcur = 0
    if pcur is None:
        pcur = 0
    if dcap is None:
        dcap = DEFAULT_DEMON_CAP.get(1, 18)
    if pcap is None:
        pcap = 26
    if dcap < dcur or dcap > 999:
        dcap = DEFAULT_DEMON_CAP.get(1, 18) if dcur <= 18 else max(dcur, 42)
    if pcap < pcur or pcap > 999:
        pcap = max(pcur, 26)
    if dcur not in (None, 0):
        _STATE_CACHE["dcur"] = dcur
    elif _STATE_CACHE.get("dcur"):
        dcur = _STATE_CACHE["dcur"]
    if pcur not in (None, 0):
        _STATE_CACHE["pcur"] = pcur
        _STATE_CACHE["had_pos"] = True
    elif _STATE_CACHE.get("pcur"):
        pcur = _STATE_CACHE["pcur"]
    if dcap and dcap > 5:
        _STATE_CACHE["dcap"] = dcap
    if pcap and pcap > 5:
        _STATE_CACHE["pcap"] = pcap
    return {"abvs": abvs, "player": (pcur, pcap), "demon": (dcur, dcap), "source": "ocr"}


# ---------------------------------------------------------------- 手牌识别

def parse_requirement(effects) -> int:
    req = 0
    for t in effects or []:
        m = _re.search(r"醉酒度要求\s*[:：]?\s*(\d+)", str(t))
        if m:
            req = max(req, int(m.group(1)))
    return req


def read_cards(img: np.ndarray):
    """OCR 读出详情区卡名（不污染全图缓存）。"""
    H, W = img.shape[:2]
    y0, y1 = int(H * 0.68), int(H * 0.96)
    x0, x1 = int(W * 0.08), int(W * 0.92)
    sub = img[y0:y1, x0:x1]
    res, _ = ocr_raw(sub)
    found = []
    for item in res or []:
        text = item[1]
        box = item[0]
        cx = int(sum(p[0] for p in box) / len(box)) + x0
        cy = int(sum(p[1] for p in box) / len(box)) + y0
        for canon, keys in CARD_ALIASES.items():
            if any(k in text for k in keys):
                found.append((canon, cx, cy, text))
                break
    return found


def read_card_detail(rect, img: np.ndarray):
    """单次局部 OCR 同时提取详情区卡名与效果文本。"""
    H, W = img.shape[:2]
    y0, y1 = int(H * 0.68), int(H * 0.96)
    x0, x1 = int(W * 0.08), int(W * 0.92)
    sub = img[y0:y1, x0:x1]
    res, _ = ocr_raw(sub)
    cards = []
    effects = []
    effect_keys = (
        "点燃",
        "查看",
        "辨认",
        "饮酒",
        "度数",
        "醉酒度要求",
        "杯",
        "硬币",
        "金币",
        "上限",
        "翻倍",
        "倍",
        "吐",
        "醉意",
    )
    for item in res or []:
        t = item[1]
        box = item[0]
        cx = int(sum(p[0] for p in box) / len(box)) + x0
        cy = int(sum(p[1] for p in box) / len(box)) + y0
        for canon, keys in CARD_ALIASES.items():
            if any(k in t for k in keys):
                cards.append((canon, cx, cy, t))
                break
        if any(k in t for k in effect_keys):
            effects.append(t)
    return cards, effects


def hover_scan_cards(rect: dict, log_fn=None):
    """提速版 8 点悬停扫牌：窄条拼接 + 0.75 缩放 + 单次独立 OCR。
    极速模式下直接返回空（桥接手牌已覆盖此路径，不加载模型也不悬停）。"""
    if DISABLE_OCR:
        return []
    t_start = time.time()
    H, W = REF_H, REF_W
    hy = int(H * 0.71)
    xs = [int(W * (0.13 + i * 0.072)) for i in range(8)]
    x0, x1 = int(W * 0.30), int(W * 0.75)
    n0, n1 = int(H * 0.775), int(H * 0.842)
    r0, r1 = int(H * 0.885), int(H * 0.928)
    segs = []
    for x in xs:
        hover_ref(rect, x, hy)
        time.sleep(0.035)
        im = to_ref(grab(rect))
        seg = np.vstack([im[n0:n1, x0:x1], im[r0:r1, x0:x1]])
        segs.append(seg)
    if not segs:
        return []
    stack = np.vstack(segs)
    stack = cv2.resize(stack, None, fx=0.75, fy=0.75, interpolation=cv2.INTER_AREA)
    seg_h = (stack.shape[0] // len(segs)) or 1
    name_ratio = (n1 - n0) / float((n1 - n0) + (r1 - r0))
    name_h = int(seg_h * name_ratio)
    res, _ = ocr_raw(stack)
    per = {i: {"name": [], "req": []} for i in range(len(segs))}
    for it in res or []:
        box = np.array(it[0])
        cy = int(box[:, 1].mean())
        idx = min(len(segs) - 1, cy // seg_h)
        in_seg_y = cy - idx * seg_h
        bucket = "name" if in_seg_y < name_h else "req"
        per[idx][bucket].append((cy, it[1]))
    found = {}
    order = []
    for idx in range(len(segs)):
        name_texts = [t for _, t in sorted(per[idx]["name"])]
        req_texts = [t for _, t in sorted(per[idx]["req"])]
        blob = " ".join(name_texts)
        name = None
        for canon, keys in CARD_ALIASES.items():
            if any(k in blob for k in keys):
                name = canon
                break
        if not name or name in found:
            continue
        req = parse_requirement(req_texts) or parse_requirement(name_texts)
        found[name] = (xs[idx], hy, name_texts[0] if name_texts else "", req)
        order.append(name)
    hover_ref(rect, int(W * 0.90), int(H * 0.35))
    if log_fn:
        log_fn("    [计时] hover_scan_cards 耗时 %.2fs，读到 %d 张牌" % (time.time() - t_start, len(order)))
    return [(n, found[n][0], found[n][1], found[n][2], found[n][3]) for n in order]


# ---------------------------------------------------------------- 浮窗关键词定位

def find_keywords_on_screen(
    rect: Optional[dict],
    keywords: List[str],
    img: Optional[np.ndarray] = None,
) -> List[dict]:
    """扫描游戏画面，返回匹配到 highlight_words 的屏幕绝对坐标框列表。
    返回格式：[{"keyword": kw, "text": txt, "box": (sx1, sy1, sx2, sy2)}]
    """
    if not rect or not keywords:
        return []
    if DISABLE_OCR:
        # 极速模式：ingame_overlay 的选项关键词 OCR 扫描直接跳过，不抓屏不加载模型
        return []
    if img is None:
        img = to_ref(grab(rect))
    res, _ = ocr_cached(img)
    matches = []
    clean_kws = [k.replace(" ", "").strip() for k in keywords if k and k.strip()]
    for item in res or []:
        if not item or len(item) < 2:
            continue
        txt = str(item[1]).strip()
        txt_clean = txt.replace(" ", "")
        hit_kw = next((kw for kw in clean_kws if kw in txt_clean), None)
        if not hit_kw:
            continue
        box = np.array(item[0])
        rx1 = int(box[:, 0].min())
        ry1 = int(box[:, 1].min())
        rx2 = int(box[:, 0].max())
        ry2 = int(box[:, 1].max())
        sx1, sy1 = ref_to_screen(rect, rx1, ry1)
        sx2, sy2 = ref_to_screen(rect, rx2, ry2)
        matches.append({"keyword": hit_kw, "text": txt, "box": (sx1, sy1, sx2, sy2)})
    return matches

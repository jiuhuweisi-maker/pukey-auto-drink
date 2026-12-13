#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按需 OCR 自救 + 记忆防复发（core/self_heal.py）。

设计原则：
1. **平时零损耗**：极速模式下不加载、不调用 OCR；所有函数都只在异常路径被调用。
2. **3-Strike 触发**：同一 phase/动作连续 3 次、状态签名毫无变化 → 立即自救。
3. **未知状态即触发**：未识别界面 / 模板全不命中 / phase 未知 / 坐标为 None，不再静默 return False。
4. **先查记忆**：`data/learned_fixes.json` 里有当前场景的已验证解法就直接执行，零 OCR。
5. **验证后才记**：纠偏点击后下一帧确认真的推进了，才写入记忆（避免把错解法记牢）。
6. **未知界面留证**：截图 + OCR 全文存 `logs/unknown_cases/`。

scene_key 约定：
- 已知界面用固定名：`discard` / `question` / `duel` / `rule` / `check`
- 未知界面用 `unknown_<OCR 前三个关键词 hash>`，保证同类界面复用同一条记忆。
"""

import hashlib
import json
import os
import time
from typing import Any, Dict, List, Optional, Tuple

from core.runtime_paths import path_for as _prod_path

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(BASE_DIR, "data")
UNKNOWN_DIR = os.path.join(BASE_DIR, "logs", "unknown_cases")
FIXES_PATH = os.path.join(DATA_DIR, "learned_fixes.json")

STRIKE_LIMIT = 3
RESCUE_COOLDOWN = 10.0   # 同一 phase 内 OCR 自救最短间隔（禁止 2~3 秒狂扫）
RESCUE_FAIL_LIMIT = 2    # 同 phase 连续失败达到该次数就休眠，直到 phase 变化才重置
UNKNOWN_DUMP_COOLDOWN = 20.0

# 语义 → 动作。顺序即优先级：先认最具体的按钮，再认通用提示。
OCR_ACTIONS: Tuple[Tuple[str, str], ...] = (
    ("就是它了", "confirm"),
    ("弃牌", "discard"),
    ("接受", "rule_accept"),
    ("更改", "rule_change"),
    ("确定", "confirm"),
    ("确认", "confirm"),
    ("继续", "continue"),
    ("挑战加成", "continue"),
    ("结算", "continue"),
    ("下一局", "continue"),
    ("返回", "back"),
    ("跳过", "skip"),
    ("对决", "duel"),
    ("一切如神所愿", "flip"),
)

# action → 校准表 key（与 vision.get_calibrated 的查询键一致）
_CALIB_KEY = {
    "discard": "弃牌",
    "confirm": "就是它了",
    "choose": "选吧",
    "rule_accept": "接受",
    "rule_change": "更改",
    "continue": "继续",
    "back": "返回",
}

_HIST: List[Tuple[str, str, int]] = []
_FIXES: Dict[str, dict] = {}
_PENDING: Optional[dict] = None
_LAST_RESCUE_TS = [0.0]
_LAST_DUMP_TS = [0.0]
_RESCUES = [0]
# OCR 自救闸门状态：{phase, fails, asleep, last}
_RESCUE_STATE = {"phase": None, "fails": 0, "asleep": False, "last": 0.0}

# scene → 学到的手牌/状态签名，用于"同一坑不踩第二次"的快速判定
_STATS = {"hits": 0, "learned": 0, "rescues": 0}


# ------------------------------------------------------------------ 记忆持久化


def load_fixes() -> Dict[str, dict]:
    """读取已验证解法。文件缺失/损坏都安全降级为空表。"""
    global _FIXES
    try:
        with open(FIXES_PATH, encoding="utf-8") as f:
            raw = json.load(f)
        _FIXES = {
            str(k): dict(v)
            for k, v in (raw or {}).items()
            if isinstance(v, dict) and "rel_x" in v and "rel_y" in v
        }
    except Exception:
        _FIXES = {}
    return _FIXES


def save_fixes() -> bool:
    try:
        target = _prod_path(FIXES_PATH)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as f:
            json.dump(_FIXES, f, ensure_ascii=False, indent=2)
        return True
    except Exception:
        return False


def lookup_fix(scene: str) -> Optional[dict]:
    """查记忆；命中则 hits+1 并落盘（记录使用次数，便于判断可信度）。"""
    if not scene:
        return None
    fix = _FIXES.get(scene)
    if fix is None:
        return None
    fix["hits"] = int(fix.get("hits", 0)) + 1
    _FIXES[scene] = fix
    save_fixes()
    _STATS["hits"] += 1
    return dict(fix)


def record_fix(scene: str, text: str, rel_x: float, rel_y: float, action: str) -> bool:
    """把验证成功的解法写入记忆（按 scene 覆盖，hits 累加）。"""
    if not scene:
        return False
    old = _FIXES.get(scene) or {}
    _FIXES[scene] = {
        "scene": scene,
        "text": str(text),
        "action": str(action),
        "rel_x": round(float(rel_x), 5),
        "rel_y": round(float(rel_y), 5),
        "hits": int(old.get("hits", 0)) + 1,
        "updated": round(time.time(), 1),
    }
    ok = save_fixes()
    if ok:
        _STATS["learned"] += 1
    return ok


def clear_memory() -> None:
    global _FIXES, _HIST, _PENDING
    _FIXES = {}
    _HIST = []
    _PENDING = None
    save_fixes()


# ------------------------------------------------------------------ 3-Strike


def reset() -> None:
    """新会话/新回合重置计数（不动已学到的记忆）。"""
    _HIST.clear()
    _PENDING = None
    _LAST_RESCUE_TS[0] = 0.0
    _RESCUE_STATE.update(phase=None, fails=0, asleep=False, last=0.0)


def stats() -> dict:
    return dict(_STATS, scenes=len(_FIXES), pending=bool(_PENDING))


def note_action(phase: str, action_key: str, sig: int) -> bool:
    """记录一次动作。返回 True = 触发自救（3-Strike 或状态完全没变）。

    phase: 界面阶段（discard/question/duel/rule/...）
    action_key: 本次动作的关键参数（如 "2/2"、"cups[1]"）
    sig: 游戏状态签名（手牌数/度数/画面缩略签名合算）
    """
    _HIST.append((str(phase), str(action_key), int(sig)))
    while len(_HIST) > 8:
        _HIST.pop(0)
    # 未知/过渡界面（结算、挑战加成、过场）宽松判定：要连续 6 次才自救，
    # 避免把"正常播片停顿"当成卡死（实机曾把挑战加成界面误判成未知卡死）。
    limit = STRIKE_LIMIT * 2 if str(phase) == "unknown" else STRIKE_LIMIT
    if len(_HIST) < limit:
        return False
    recent = _HIST[-limit:]
    last = recent[-1]
    return all(h[0] == last[0] and h[1] == last[1] and h[2] == last[2] for h in recent)


def note_verify(scene: str, text: str, rel_x: float, rel_y: float, action: str, sig: int) -> None:
    """登记一次"待验证"的纠偏点击，下一帧用 verify_progress 判断是否真推进。"""
    global _PENDING
    _PENDING = {
        "scene": scene,
        "text": text,
        "rel_x": rel_x,
        "rel_y": rel_y,
        "action": action,
        "sig": int(sig),
        "ts": time.time(),
    }


def verify_progress(new_sig: int) -> Optional[dict]:
    """下一帧校验：状态签名变了 = 纠偏成功 → 写入记忆并返回该解法。

    超过 6 秒仍未推进则丢弃（避免把无效动作记成正确解法）。
    """
    global _PENDING
    if _PENDING is None:
        return None
    if time.time() - _PENDING["ts"] > 6.0:
        _PENDING = None
        return None
    if int(new_sig) == int(_PENDING["sig"]):
        return None
    fix = _PENDING
    _PENDING = None
    record_fix(fix["scene"], fix["text"], fix["rel_x"], fix["rel_y"], fix["action"])
    # 校准表也只在"确认推进"后才写，绝不让没生效的坐标污染非视觉路径
    try:
        from core import vision as V

        key = _CALIB_KEY.get(fix["action"], fix["text"])
        if key:
            cx = int(float(fix["rel_x"]) * V.REF_W)
            cy = int(float(fix["rel_y"]) * V.REF_H)
            if key == "弃牌":
                # OCR 可能把按钮上方说明文字当成「弃牌」，写出 y≈852 的坏校准；
                # 实机按钮热区 y≈880~950，越界一律夹回，避免后续点空。
                cx = max(1650, min(1760, cx))
                cy = max(880, min(950, cy))
            V.save_click_calibration(key, cx, cy)
    except Exception:
        pass
    return fix


# ------------------------------------------------------------------ 场景与 OCR


def rescue_gate(phase: str) -> bool:
    """判断此刻是否允许跑 OCR 自救。

    规则：同 phase 内冷却 10 秒；连续失败 2 次直接休眠，直到 phase 真的变化才解封。
    实机 20:51 就是每 2 秒扫一次 OCR、连续 6 次都在点「选吧」提示条。
    """
    now = time.time()
    phase = str(phase or "unknown")
    if _RESCUE_STATE["phase"] != phase:
        _RESCUE_STATE.update(phase=phase, fails=0, asleep=False, last=0.0)
    if _RESCUE_STATE["asleep"]:
        return False
    if now - _RESCUE_STATE["last"] < RESCUE_COOLDOWN:
        return False
    _RESCUE_STATE["last"] = now
    return True


def note_rescue_result(ok: bool) -> None:
    """登记自救结果：成功清零失败数，连续失败达上限则休眠。"""
    if ok:
        _RESCUE_STATE["fails"] = 0
        return
    _RESCUE_STATE["fails"] = int(_RESCUE_STATE["fails"]) + 1
    if _RESCUE_STATE["fails"] >= RESCUE_FAIL_LIMIT:
        _RESCUE_STATE["asleep"] = True


def rescue_asleep() -> bool:
    return bool(_RESCUE_STATE["asleep"])


def scene_key(phase: str, texts: Optional[List[str]] = None) -> str:
    """已知界面直接用 phase；未知界面用 OCR 关键词指纹。"""
    if phase and phase not in ("unknown", "unknown_idle", ""):
        return str(phase)
    joined = "|".join((texts or [])[:3])
    if not joined:
        return ""
    return "unknown_" + hashlib.md5(joined.encode("utf-8", "ignore")).hexdigest()[:10]


def ocr_scan(img) -> List[Tuple[str, float, Tuple[float, float]]]:
    """懒加载 OCR 扫当前画面，返回 [(text, conf, (rel_x, rel_y))]。

    rel_* 是相对画面的比例坐标（0~1），跨分辨率可直接用。
    """
    from core import vision as V  # 延迟导入，避免循环依赖

    if img is None or getattr(img, "size", 0) == 0:
        return []
    h, w = img.shape[:2]
    if h <= 0 or w <= 0:
        return []
    out: List[Tuple[str, float, Tuple[float, float]]] = []
    for text, conf, (cx, cy) in V.ocr_texts(img):
        out.append((text, conf, (cx / float(w), cy / float(h))))
    return out


def match_action(texts: List[Tuple[str, float, Tuple[float, float]]]):
    """按语义匹配可执行按钮，返回 (text, conf, rel_x, rel_y, action) 或 None。"""
    for kw, action in OCR_ACTIONS:
        for text, conf, (rx, ry) in texts:
            if kw in text and conf >= 0.2:
                return (text.strip(), conf, rx, ry, action)
    return None


def dump_unknown(img, texts, phase: str) -> Optional[str]:
    """未知界面留证：截图 + OCR 全文。20s 内只存一次，避免刷爆磁盘。"""
    now = time.time()
    if now - _LAST_DUMP_TS[0] < UNKNOWN_DUMP_COOLDOWN:
        return None
    _LAST_DUMP_TS[0] = now
    try:
        import cv2

        out_dir = _prod_path(os.path.join(UNKNOWN_DIR, "placeholder")).rsplit(os.sep, 1)[0]
        os.makedirs(out_dir, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        png = os.path.join(out_dir, "unknown_%s.png" % stamp)
        # 仓库路径含中文时 cv2.imwrite 会静默失败（实机 18:45 留证只剩 .txt 没 .png）
        ok, buf = cv2.imencode(".png", img)
        if ok:
            with open(png, "wb") as f:
                f.write(buf.tobytes())
        txt = os.path.join(out_dir, "unknown_%s.txt" % stamp)
        with open(txt, "w", encoding="utf-8") as f:
            f.write("phase: %s\ntime: %s\n\n" % (phase, stamp))
            for text, conf, (rx, ry) in texts:
                f.write("%-24s conf=%.2f rel=(%.4f, %.4f)\n" % (text, conf, rx, ry))
        return png
    except Exception:
        return None

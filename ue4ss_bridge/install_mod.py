#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自动定位《酒鬼女神的酒诡》Steam 安装目录，自动下载/安装 UE4SS v4.0.0 并部署 AutoDrinkBridge Mod。"""

import argparse
import io
import os
import re
import shutil
import sys
import urllib.request
import zipfile
from typing import Callable, List, Optional

GAME_DIR_NAME = "PUKEY_GODDESS_SHOT_TRICK"
MOD_NAME = "AutoDrinkBridge"
UE4SS_V4_URL = "https://github.com/UE4SS-RE/RE-UE4SS/releases/download/v4.0.0/UE4SS_v4.0.0.zip"


def _read_steam_libraries() -> List[str]:
    libs: List[str] = []
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
            steam_path, _ = winreg.QueryValueEx(key, "SteamPath")
            if steam_path:
                libs.append(os.path.normpath(steam_path))
    except Exception:
        pass

    for lib in list(libs):
        vdf = os.path.join(lib, "steamapps", "libraryfolders.vdf")
        if os.path.exists(vdf):
            try:
                with open(vdf, "r", encoding="utf-8", errors="ignore") as f:
                    content = f.read()
                for m in re.finditer(r'"path"\s+"([^"]+)"', content):
                    p = os.path.normpath(m.group(1).replace("\\\\", "\\"))
                    if p not in libs:
                        libs.append(p)
            except Exception:
                pass

    for fallback in (
        r"D:\steam",
        r"C:\Program Files (x86)\Steam",
        r"D:\SteamLibrary",
        r"E:\SteamLibrary",
        r"F:\SteamLibrary",
    ):
        norm = os.path.normpath(fallback)
        if norm not in libs:
            libs.append(norm)
    return libs


def find_game_dir(explicit_dir: Optional[str] = None) -> Optional[str]:
    if explicit_dir:
        norm = os.path.normpath(explicit_dir)
        if os.path.isdir(norm):
            return norm
    for lib in _read_steam_libraries():
        candidate = os.path.join(lib, "steamapps", "common", GAME_DIR_NAME)
        if os.path.isdir(candidate):
            return candidate
    return None


def get_win64_dir(game_dir: str) -> str:
    return os.path.join(game_dir, GAME_DIR_NAME, "Binaries", "Win64")


def get_mod_source_dir() -> str:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        candidate = os.path.join(sys._MEIPASS, "ue4ss_bridge", MOD_NAME)
        if os.path.isdir(candidate):
            return candidate
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), MOD_NAME)


def _configure_ue4ss_ini(win64_dir: str) -> None:
    """关闭 UE4SS 调试黑框并开启 Lua Mod 自动热重载。"""
    for rel in (os.path.join("ue4ss", "UE4SS-settings.ini"), "UE4SS-settings.ini"):
        ini_path = os.path.join(win64_dir, rel)
        if os.path.exists(ini_path):
            try:
                with open(ini_path, "r", encoding="utf-8", errors="ignore") as f:
                    txt = f.read()
                txt = re.sub(r"(?m)^(ConsoleEnabled\s*=\s*)1", r"\g<1>0", txt)
                txt = re.sub(r"(?m)^(GuiConsoleEnabled\s*=\s*)1", r"\g<1>0", txt)
                txt = re.sub(r"(?m)^(EnableHotReloadSystem\s*=\s*)0", r"\g<1>1", txt)
                txt = re.sub(r"(?m)^(EnableAutoReloadingLuaMods\s*=\s*)0", r"\g<1>1", txt)
                with open(ini_path, "w", encoding="utf-8") as f:
                    f.write(txt)
            except Exception:
                pass


def download_and_install_ue4ss(
    win64_dir: str,
    progress_cb: Optional[Callable[[str], None]] = None,
) -> dict:
    """下载并解压官方 RE-UE4SS v4.0.0 到游戏 Win64 目录。"""
    if progress_cb:
        progress_cb(f"正在下载 UE4SS v4.0.0 ({UE4SS_V4_URL}) ...")
    req = urllib.request.Request(UE4SS_V4_URL, headers={"User-Agent": "BistroTrainer/1.0"})
    with urllib.request.urlopen(req, timeout=90) as resp:
        raw = resp.read()
    if progress_cb:
        progress_cb(f"下载完成 ({len(raw) // 1024} KB)，正在解压到 {win64_dir} ...")
    os.makedirs(win64_dir, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        zf.extractall(win64_dir)
    _configure_ue4ss_ini(win64_dir)

    mods_dir = os.path.join(win64_dir, "ue4ss", "Mods")
    if not os.path.isdir(mods_dir):
        # 兼容部分旧包结构（Mods 直接在 Win64 下）
        alt_mods = os.path.join(win64_dir, "Mods")
        if os.path.isdir(alt_mods):
            mods_dir = alt_mods
    return {
        "ok": os.path.isdir(mods_dir),
        "mods_dir": mods_dir,
        "has_dwmapi": os.path.exists(os.path.join(win64_dir, "dwmapi.dll")),
    }


def install_mod(
    game_dir: Optional[str] = None,
    dry_run: bool = False,
    force_create: bool = False,
    auto_install_ue4ss: bool = True,
    progress_cb: Optional[Callable[[str], None]] = None,
) -> dict:
    """安装 UE4SS v4.0.0（若缺失且允许自动安装）并部署 AutoDrinkBridge Mod。"""
    resolved = find_game_dir(game_dir)
    if not resolved:
        return {
            "ok": False,
            "ue4ss_installed": False,
            "game_dir": None,
            "message": "未找到游戏目录 PUKEY_GODDESS_SHOT_TRICK，请通过 --game-dir 手动指定。",
        }

    win64 = get_win64_dir(resolved)
    ue4ss_dir = os.path.join(win64, "ue4ss")
    mods_dir = os.path.join(ue4ss_dir, "Mods")
    src_mod = get_mod_source_dir()
    dst_mod = os.path.join(mods_dir, MOD_NAME)
    mods_txt = os.path.join(mods_dir, "mods.txt")

    if dry_run:
        return {
            "ok": True,
            "ue4ss_installed": os.path.isdir(mods_dir),
            "game_dir": resolved,
            "win64_dir": win64,
            "src_mod": src_mod,
            "dst_mod": dst_mod,
            "message": f"[DRY-RUN] 游戏目录: {resolved} | 目标 Mod 目录: {dst_mod}",
        }

    if not os.path.isdir(mods_dir):
        if auto_install_ue4ss:
            try:
                dl_res = download_and_install_ue4ss(win64, progress_cb=progress_cb)
                if not dl_res.get("ok"):
                    return {
                        "ok": False,
                        "ue4ss_installed": False,
                        "game_dir": resolved,
                        "win64_dir": win64,
                        "message": f"UE4SS 解压完成但未找到 Mods 目录：{mods_dir}",
                    }
                mods_dir = dl_res["mods_dir"]
                dst_mod = os.path.join(mods_dir, MOD_NAME)
                mods_txt = os.path.join(mods_dir, "mods.txt")
            except Exception as e:
                return {
                    "ok": False,
                    "ue4ss_installed": False,
                    "game_dir": resolved,
                    "win64_dir": win64,
                    "message": (
                        f"自动下载 UE4SS v4.0.0 失败：{e}\n"
                        f"请手动将 UE4SS_v4.0.0.zip 解压至：{win64}"
                    ),
                }
        elif not force_create:
            return {
                "ok": False,
                "ue4ss_installed": False,
                "game_dir": resolved,
                "win64_dir": win64,
                "mods_dir": mods_dir,
                "message": f"未检测到 UE4SS（缺少 {mods_dir}）。",
            }

    os.makedirs(mods_dir, exist_ok=True)
    # 原地覆盖避免触发 UE4SS FindNextChangeNotification Code 5 错误
    shutil.copytree(src_mod, dst_mod, dirs_exist_ok=True)

    lines: List[str] = []
    if os.path.exists(mods_txt):
        with open(mods_txt, "r", encoding="utf-8", errors="ignore") as f:
            lines = f.read().splitlines()
    found = False
    new_lines: List[str] = []
    for line in lines:
        if re.match(r"^\s*" + re.escape(MOD_NAME) + r"\s*:", line):
            new_lines.append(f"{MOD_NAME} : 1")
            found = True
        else:
            new_lines.append(line)
    if not found:
        new_lines.append(f"{MOD_NAME} : 1")
    with open(mods_txt, "w", encoding="utf-8") as f:
        f.write("\n".join(new_lines) + "\n")

    return {
        "ok": True,
        "ue4ss_installed": True,
        "game_dir": resolved,
        "win64_dir": win64,
        "dst_mod": dst_mod,
        "message": (
            f"UE4SS v4.0.0 与 {MOD_NAME} 已就绪！\n"
            f"安装位置：{dst_mod}\n"
            f"★ 如游戏当前正在运行，请重启一次游戏让 UE4SS 生效。"
        ),
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="安装 PUKEY GODDESS SHOT TRICK UE4SS v4.0.0 与桥接 Mod")
    ap.add_argument("--game-dir", default=None, help="手动指定游戏根目录")
    ap.add_argument("--dry-run", action="store_true", help="仅检查路径，不实际复制文件")
    ap.add_argument("--no-download", action="store_true", help="缺失 UE4SS 时不自动下载")
    ap.add_argument("--force-create", action="store_true", help="即使未安装 UE4SS 也预创建 ue4ss/Mods 目录")
    args = ap.parse_args()

    res = install_mod(
        args.game_dir,
        dry_run=args.dry_run,
        force_create=args.force_create,
        auto_install_ue4ss=not args.no_download,
        progress_cb=print,
    )
    print(res["message"])
    if not res["ok"]:
        sys.exit(1)


if __name__ == "__main__":
    main()

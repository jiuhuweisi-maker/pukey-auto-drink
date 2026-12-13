#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""UE4SS 双向桥接客户端：
1. 读取 %LOCALAPPDATA%\\PUKEY_GODDESS_SHOT_TRICK\\Saved\\trainer_state.json
2. 通过 UDP 127.0.0.1:29471 + trainer_cmd.json 双通道向 Lua Mod 发送指令
3. 未安装 UE4SS 或游戏未输出状态时返回 None，平滑降级为纯视觉 OCR 模式
"""

import json
import os
import socket
import threading
import time
from typing import Any, List, Optional

from ue4ss_bridge.install_mod import find_game_dir, get_win64_dir


class UE4SSBridgeClient:
    def __init__(self, udp_host: str = "127.0.0.1", udp_port: int = 29471):
        self.udp_host = udp_host
        self.udp_port = udp_port
        self._seq = int(time.time() * 100) % 1000000
        local_app = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        self.saved_dir = os.path.join(local_app, "PUKEY_GODDESS_SHOT_TRICK", "Saved")
        self.state_path = os.path.join(self.saved_dir, "trainer_state.json")
        self.cmd_path = os.path.join(self.saved_dir, "trainer_cmd.json")
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._cmd_lock = threading.Lock()
        self._recent_cmds: List[dict] = []

    def detect_ue4ss_status(self) -> dict:
        """检测游戏目录与 UE4SS Mod 安装状态。"""
        game_dir = find_game_dir()
        if not game_dir:
            return {"game_found": False, "ue4ss_installed": False, "mod_installed": False}
        win64 = get_win64_dir(game_dir)
        ue4ss_dir = os.path.join(win64, "ue4ss")
        mod_dir = os.path.join(ue4ss_dir, "Mods", "AutoDrinkBridge")
        return {
            "game_found": True,
            "game_dir": game_dir,
            "ue4ss_installed": os.path.isdir(ue4ss_dir),
            "mod_installed": os.path.isdir(mod_dir),
        }

    def _read_once(self, max_age: float):
        """返回 (data, transient)。transient=True 表示瞬时异常（文件替换窗口/半写入）。"""
        try:
            mtime = os.path.getmtime(self.state_path)
            if max_age > 0 and (time.time() - mtime) > max_age:
                return None, False
            with open(self.state_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return None, True
            return data, False
        except (OSError, ValueError):
            return None, True
        except Exception:
            return None, True

    def read_state(self, max_age: float = 3.0, retries: int = 2, retry_delay: float = 0.02) -> Optional[dict]:
        """读取实时透视状态；瞬时失败重试，并在 max_age 内回退到最后有效缓存，防止连接闪断。"""
        for i in range(retries + 1):
            data, transient = self._read_once(max_age)
            if data is not None:
                self._last_state = data
                self._last_state_ts = time.time()
                return data
            if not transient:
                break
            if i < retries:
                time.sleep(retry_delay)
        last = getattr(self, "_last_state", None)
        if last is not None and (time.time() - getattr(self, "_last_state_ts", 0.0)) <= max_age:
            return last
        return None

    def send_command(self, action: str, value: Any = None) -> bool:
        """双通道发送指令（UDP + trainer_cmd.json 含 recent 队列），线程安全防丢指令。"""
        with self._cmd_lock:
            self._seq += 1
            cmd_item = {
                "seq": self._seq,
                "action": action,
                "value": value,
                "ts": round(time.time(), 3),
            }
            self._recent_cmds.append(cmd_item)
            if len(self._recent_cmds) > 8:
                self._recent_cmds = self._recent_cmds[-8:]
            payload = dict(cmd_item)
            payload["recent"] = list(self._recent_cmds)

            raw_single = json.dumps(cmd_item, ensure_ascii=False)
            raw_file = json.dumps(payload, ensure_ascii=False)
            ok_udp = False
            try:
                self._sock.sendto(raw_single.encode("utf-8"), (self.udp_host, self.udp_port))
                ok_udp = True
            except Exception:
                pass

            ok_file = False
            try:
                from core.runtime_paths import path_for as _prod_path

                cmd_path = _prod_path(self.cmd_path)
                os.makedirs(os.path.dirname(cmd_path), exist_ok=True)
                tmp = cmd_path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    f.write(raw_file)
                os.replace(tmp, cmd_path)
                ok_file = True
            except Exception:
                pass
            return ok_udp or ok_file

    def set_god_mode(self, enabled: bool) -> bool:
        return self.send_command("god_mode", bool(enabled))

    def set_speed(self, scale: float) -> bool:
        return self.send_command("set_speed", float(scale))

    def trigger_instant_win(self) -> bool:
        return self.send_command("instant_win", True)

    def add_coins(self, amount: int = 500) -> bool:
        return self.send_command("add_coins", int(amount))

    def close(self) -> None:
        try:
            self._sock.close()
        except Exception:
            pass

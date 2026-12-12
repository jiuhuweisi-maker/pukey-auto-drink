#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""给 auto_drink.py 用的内存数据接口：从游戏内存读醉酒值/度数，替代 OCR。

当 addresses.json 里的地址已定位且游戏在跑，read_state_mem() 返回与
auto_drink.read_state() 相同结构的数据 {abvs, player, demon}，脚本优先用内存值。
地址没配好或游戏没开时返回 None，脚本自动回退到 OCR。
"""
import os, json, struct
from game_mem import GameMem, find_game_pid

BASE = os.path.dirname(os.path.abspath(__file__))
CFG = os.path.join(BASE, 'addresses.json')
_mem = None
_cfg_cache = None


def _get_mem():
    global _mem
    if _mem is not None and _mem.attached and find_game_pid() == _mem.pid:
        return _mem
    if _mem is not None and _mem.attached:
        _mem.detach()
    pid = find_game_pid()
    if not pid:
        _mem = None
        return None
    m = GameMem()
    if not m.attach(pid):
        _mem = None
        return None
    _mem = m
    return m


def load_cfg():
    global _cfg_cache
    if _cfg_cache is not None:
        return _cfg_cache
    if not os.path.exists(CFG):
        return {}
    _cfg_cache = json.load(open(CFG, encoding='utf-8'))
    return _cfg_cache


def read_addr(key, typ='int'):
    m = _get_mem()
    if not m:
        return None
    cfg = load_cfg().get(key)
    if not cfg or not cfg.get('addr'):
        return None
    fmt = {'int': '<i', 'uint': '<I', 'float': '<f', 'int64': '<q'}.get(typ, '<i')
    size = struct.calcsize(fmt)
    b = m.read_bytes(cfg['addr'], size)
    return struct.unpack(fmt, b)[0] if b and len(b) == size else None


def read_state_mem():
    """返回 {abvs:[..], player:(cur,cap), demon:(cur,cap)} 或 None（不可用）。
    需要 addresses.json 里配了 player_drunk/demon_drunk 等地址。"""
    cfg = load_cfg()
    if not any(cfg.get(k, {}).get('addr') for k in ('player_drunk', 'demon_drunk')):
        return None
    pcur = read_addr('player_drunk')
    dcur = read_addr('demon_drunk')
    if pcur is None and dcur is None:
        return None
    abvs = []
    for i in range(3):
        v = read_addr('bottle_%d' % i)
        abvs.append(v)
    pcap = read_addr('player_cap') if cfg.get('player_cap', {}).get('addr') else None
    dcap = read_addr('demon_cap') if cfg.get('demon_cap', {}).get('addr') else None
    return {
        'abvs': abvs,
        'player': (pcur if pcur is not None else 0, pcap if pcap is not None else 26),
        'demon': (dcur if dcur is not None else 0, dcap if dcap is not None else 999),
        'source': 'mem',
    }


def available():
    """内存接口是否可用（游戏在跑且有地址配置）。"""
    return read_state_mem() is not None


if __name__ == '__main__':
    st = read_state_mem()
    print('内存状态:', st if st else '不可用（游戏未开或未配地址）')

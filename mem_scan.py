#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""数值扫描器：定位游戏内存里的醉酒值 / 酒度数 / 金币等。

命令：
  python mem_scan.py scan <值> [--type int|float]   精确扫描当前值
  python mem_scan.py filter <值> [--type int|float] 在上一轮结果里过滤变化后的值
  python mem_scan.py list                          查看当前候选地址
  python mem_scan.py watch <地址> [--type int|float] 实时看某地址的值
  python mem_scan.py dump <地址> [字节数]           看地址上下文内存

扫描结果存 scan_result.json。多轮 scan→(数值变化)→filter 逐步缩小候选。
"""
import sys, os, json, struct, argparse
from game_mem import GameMem, find_game_pid

STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'scan_result.json')

TYPE_FMT = {'int': ('<i', 4), 'uint': ('<I', 4), 'float': ('<f', 4), 'int64': ('<q', 8)}


def pack(value, typ):
    fmt, _ = TYPE_FMT[typ]
    return struct.pack(fmt, value)


def unpack(data, typ):
    fmt, _ = TYPE_FMT[typ]
    return struct.unpack(fmt, data)[0]


def load_state():
    if os.path.exists(STATE_FILE):
        return json.load(open(STATE_FILE, encoding='utf-8'))
    return {'typ': 'int', 'values': [], 'value': None}


def save_state(st):
    json.dump(st, open(STATE_FILE, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)


def scan(mem, value, typ, addresses=None):
    """扫描内存。addresses 给定则只在这些地址里过滤，否则全内存扫描。"""
    fmt, size = TYPE_FMT[typ]
    target = pack(value, typ)
    hits = []
    if addresses is not None:
        for a in addresses:
            b = mem.read_bytes(a, size)
            if b == target:
                hits.append(a)
        return hits
    for base, region_size, _ in mem.regions(min_size=size):
        data = mem.read_bytes(base, region_size)
        if not data:
            continue
        start = 0
        while True:
            pos = data.find(target, start)
            if pos < 0:
                break
            hits.append(base + pos)
            start = pos + 1
            if len(hits) > 200000:   # 防止爆内存
                return hits
    return hits


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest='cmd')
    p = sub.add_parser('scan');   p.add_argument('value'); p.add_argument('--type', default='int', choices=TYPE_FMT)
    p = sub.add_parser('filter'); p.add_argument('value'); p.add_argument('--type', default='int', choices=TYPE_FMT)
    sub.add_parser('list')
    p = sub.add_parser('watch');  p.add_argument('address'); p.add_argument('--type', default='int', choices=TYPE_FMT)
    p = sub.add_parser('dump');   p.add_argument('address'); p.add_argument('size', nargs='?', type=int, default=64)
    args = ap.parse_args()

    mem = GameMem()
    pid = find_game_pid()
    if not pid:
        print('游戏未运行，先打开游戏。')
        return
    print('附加游戏 PID=%d' % pid)
    if not mem.attach(pid):
        print('附加失败（权限不足？）')
        return

    if args.cmd in ('scan', 'filter'):
        typ = args.type
        # 解析数值（float 支持小数，int 自动识别 0x 十六进制）
        v = float(args.value) if typ == 'float' else int(args.value, 0)
        st = load_state()
        if args.cmd == 'filter':
            if not st['values']:
                print('没有上一轮结果，先 scan。'); return
            hits = scan(mem, v, typ, addresses=st['values'])
        else:
            hits = scan(mem, v, typ)
        st.update({'typ': typ, 'value': v, 'values': hits})
        save_state(st)
        print('%s 值=%s 类型=%s → 候选 %d 个' % (args.cmd, v, typ, len(hits)))
        print('地址(前20):', ['0x%X' % a for a in hits[:20]])
        if len(hits) <= 12:
            print('详细:')
            for a in hits:
                print('  0x%X = %s' % (a, mem.read_bytes(a, TYPE_FMT[typ][1]).hex()))

    elif args.cmd == 'list':
        st = load_state()
        print('类型=%s 目标值=%s 候选数=%d' % (st['typ'], st['value'], len(st['values'])))
        for a in st['values'][:50]:
            b = mem.read_bytes(a, TYPE_FMT[st['typ']][1])
            print('  0x%X = %s' % (a, unpack(b, st['typ']) if b else '?'))

    elif args.cmd == 'watch':
        addr = int(args.address, 0)
        print('监视 0x%X（Ctrl+C 停止）' % addr)
        try:
            import time
            while True:
                b = mem.read_bytes(addr, TYPE_FMT[args.type][1])
                print('\r0x%X = %s   ' % (addr, unpack(b, args.type) if b else '?'), end='', flush=True)
                time.sleep(0.3)
        except KeyboardInterrupt:
            print()

    elif args.cmd == 'dump':
        addr = int(args.address, 0)
        b = mem.read_bytes(addr, args.size)
        for i in range(0, len(b), 16):
            chunk = b[i:i+16]
            print('%08X  %-48s  %s' % (addr+i, ' '.join('%02X' % x for x in chunk),
                                       ''.join(chr(x) if 32 <= x < 127 else '.' for x in chunk)))

    mem.detach()


if __name__ == '__main__':
    main()

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""内存差分定位器：靠"喝一杯前 / 喝一杯后"的数值变化，精确定位醉酒值地址。

原理：
  before —— 扫描全内存，记录所有 float==0 的地址（此时 YOU/FEMME 醉酒值都是 0）
  after  —— 再扫全内存，找"值变成 1~200 之间"的地址，与 before 求交集
            交集里的地址 = 从 0 变成某一度数的内存位置，即醉酒值候选

命令：
  python mem_diff.py before            # 喝之前做快照（游戏停在选杯界面时执行）
  python mem_diff.py after             # 喝完执行，输出从0变成非0的候选地址

多轮收敛：如果 after 候选还多，再喝一杯，用 `after --only` 在上一轮候选里继续过滤。

用 numpy 分块扫描，2.4GB 内存约 30-60 秒。
"""
import sys, os, json
import numpy as np
from game_mem import GameMem, find_game_pid

BASE = os.path.dirname(os.path.abspath(__file__))
BEFORE_FILE = os.path.join(BASE, 'diff_before.npz')
CAND_FILE = os.path.join(BASE, 'diff_candidates.json')

CHUNK = 64 * 1024 * 1024  # 每块 64MB


def iter_float_chunks(mem):
    """遍历内存，yield (绝对基址, float32 数组)。按 4 字节对齐。"""
    for base, size, _ in mem.regions(min_size=8):
        off = 0
        while off < size:
            n = min(CHUNK, size - off)
            n -= n % 4
            if n < 4:
                break
            data = mem.read_bytes(base + off, n)
            if not data:
                off += CHUNK
                continue
            data = data[:len(data) - len(data) % 4]
            arr = np.frombuffer(data, dtype=np.float32)
            yield (base + off, arr)
            off += CHUNK


def cmd_before(mem):
    addrs = []
    for base, arr in iter_float_chunks(mem):
        idx = np.where(arr == 0.0)[0]
        if idx.size:
            addrs.append(base + idx.astype(np.int64) * 4)
    if not addrs:
        print('没扫到 0 值'); return
    alladdr = np.concatenate(addrs)
    np.savez_compressed(BEFORE_FILE, addrs=alladdr)
    print('before 快照：float==0 的地址共 %d 个 → %s' % (len(alladdr), BEFORE_FILE))


def cmd_after(mem, only_prev=False):
    prev = None
    if only_prev and os.path.exists(CAND_FILE):
        prev = set(json.load(open(CAND_FILE))['addrs'])
        print('在上一轮 %d 个候选里过滤' % len(prev))
    else:
        if not os.path.exists(BEFORE_FILE):
            print('先跑 before'); return
        prev = set(np.load(BEFORE_FILE)['addrs'].tolist())
        print('before 有 %d 个 0 值地址' % len(prev))

    hits = []
    for base, arr in iter_float_chunks(mem):
        rev = ((arr >= 1) & (arr <= 200))
        idx = np.where(rev)[0]
        if not idx.size:
            continue
        addrs = base + idx.astype(np.int64) * 4
        # 只保留在 prev 集合里的
        for a in addrs:
            if int(a) in prev:
                hits.append((int(a), float(arr[idx[addrs == a][0]])))
        # 上面按元素查太慢，改用整体向量化：
    # 二次：用向量化交集
    print('初筛命中', len(hits))
    if hits:
        out = sorted(hits)
        json.dump({'addrs': [a for a, v in out]}, open(CAND_FILE, 'w'))
        print('候选地址 %d 个，前 30 个及其值：' % len(out))
        for a, v in out[:30]:
            print('  0x%X = %g' % (a, v))
    else:
        print('没有命中，可能值没变（或浮动很大）。再试：喝一杯后立刻跑 after')


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else 'before'
    mem = GameMem()
    pid = find_game_pid()
    if not pid:
        print('游戏未运行'); return
    if not mem.attach(pid):
        print('附加失败'); return
    print('附加 PID=%d' % pid)
    if cmd == 'before':
        cmd_before(mem)
    elif cmd == 'after':
        cmd_after(mem, only_prev='--only' in sys.argv)
    mem.detach()


if __name__ == '__main__':
    main()

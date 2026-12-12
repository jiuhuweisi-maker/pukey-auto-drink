#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""《酒鬼女神的酒诡》内存修改器（配合代打脚本）。

工作流：
  1. 打开游戏 → 用 mem_scan.py 多轮 scan/filter 定位各数值地址
  2. 把地址填进 addresses.json（或用本界面的"扫描"按钮）
  3. 本工具持续锁定：你方醉酒值、恶魔醉酒值、三杯酒度数、金币
  4. 预设结局场景一键套用

纯标准库 tkinter + ctypes。
"""
import os, json, threading, time, tkinter as tk
from tkinter import ttk, messagebox
from game_mem import GameMem, find_game_pid
from mem_scan import TYPE_FMT

BASE = os.path.dirname(os.path.abspath(__file__))
CFG = os.path.join(BASE, 'addresses.json')

DEFAULT_CFG = {
    'player_drunk': {'addr': None, 'type': 'int', 'value': 0, 'lock': False},
    'demon_drunk':  {'addr': None, 'type': 'int', 'value': 99, 'lock': False},
    'bottle_0':     {'addr': None, 'type': 'int', 'value': 1, 'lock': False},
    'bottle_1':     {'addr': None, 'type': 'int', 'value': 1, 'lock': False},
    'bottle_2':     {'addr': None, 'type': 'int', 'value': 1, 'lock': False},
    'coins':        {'addr': None, 'type': 'int', 'value': 999, 'lock': False},
}

# 结局预设（数值先留占位，地址确定后可调）
PRESETS = {
    '必胜-恶魔秒超限': {'demon_drunk': 999},
    '保命-锁你方醉酒0': {'player_drunk': 0},
    '低度酒-全是1度': {'bottle_0': 1, 'bottle_1': 1, 'bottle_2': 1},
    '高度酒-灌恶魔': {'bottle_0': 30, 'bottle_1': 30, 'bottle_2': 30},
    '平局-双超': {'player_drunk': 999, 'demon_drunk': 999},
}


def load_cfg():
    if os.path.exists(CFG):
        c = json.load(open(CFG, encoding='utf-8'))
        for k, v in DEFAULT_CFG.items():
            c.setdefault(k, dict(v))
        return c
    return {k: dict(v) for k, v in DEFAULT_CFG.items()}


def save_cfg(cfg):
    json.dump(cfg, open(CFG, 'w', encoding='utf-8'), ensure_ascii=False, indent=2)


class TrainerApp:
    def __init__(self, root):
        self.root = root
        root.title('酒诡代打 · 内存修改器')
        root.geometry('620x560')
        self.mem = GameMem()
        self.cfg = load_cfg()
        self.running = False
        self.lock_thread = None
        self.build_ui()
        self.refresh_pid()

    def build_ui(self):
        f = ttk.Frame(self.root, padding=10)
        f.pack(fill='both', expand=True)

        # 进程状态
        top = ttk.Frame(f)
        top.pack(fill='x', pady=(0, 8))
        self.pid_label = ttk.Label(top, text='游戏进程: 未找到', foreground='red')
        self.pid_label.pack(side='left')
        ttk.Button(top, text='刷新进程', command=self.refresh_pid).pack(side='right')

        # 参数表
        cols = ('参数', '地址(hex)', '类型', '锁定值', '锁定')
        self.tree = ttk.Treeview(f, columns=cols, show='headings', height=8)
        for c in cols:
            self.tree.heading(c, text=c)
        self.tree.column('参数', width=120)
        self.tree.column('地址(hex)', width=120)
        self.tree.column('类型', width=60)
        self.tree.column('锁定值', width=80)
        self.tree.column('锁定', width=50)
        self.tree.pack(fill='x', pady=(0, 8))
        self.tree.bind('<Double-1>', self.edit_cell)
        self.populate()

        # 操作按钮
        btns = ttk.Frame(f)
        btns.pack(fill='x', pady=4)
        ttk.Button(btns, text='编辑选中项', command=self.edit_selected).pack(side='left', padx=2)
        ttk.Button(btns, text='保存配置', command=self.save).pack(side='left', padx=2)
        ttk.Button(btns, text='读取当前值', command=self.read_all).pack(side='left', padx=2)

        # 预设
        pf = ttk.LabelFrame(f, text='结局预设（选中后设置锁定值）', padding=6)
        pf.pack(fill='x', pady=8)
        for name in PRESETS:
            ttk.Button(pf, text=name, command=lambda n=name: self.apply_preset(n)).pack(side='left', padx=3, pady=3)

        # 锁控制
        lf = ttk.Frame(f)
        lf.pack(fill='x', pady=8)
        self.lock_btn = ttk.Button(lf, text='▶ 开始锁定', command=self.toggle_lock)
        self.lock_btn.pack(side='left', padx=2)
        ttk.Label(lf, text='每 100ms 写一次锁定值；地址會随重开局变化，需重新扫描').pack(side='left', padx=8)

        # 日志
        self.log = tk.Text(f, height=10, state='disabled')
        self.log.pack(fill='both', expand=True)

    def log_msg(self, s):
        self.log.config(state='normal')
        self.log.insert('end', s + '\n')
        self.log.see('end')
        self.log.config(state='disabled')

    def refresh_pid(self):
        pid = find_game_pid()
        if pid:
            if not self.mem.attached or self.mem.pid != pid:
                if self.mem.attached:
                    self.mem.detach()
                self.mem.attach(pid)
            self.pid_label.config(text='游戏进程: PID %d ✓' % pid, foreground='green')
            self.log_msg('已附加游戏 PID=%d' % pid)
        else:
            if self.mem.attached:
                self.mem.detach()
            self.pid_label.config(text='游戏进程: 未找到（先开游戏）', foreground='red')

    def populate(self):
        for item in self.tree.get_children():
            self.tree.delete(item)
        for k, v in self.cfg.items():
            addr = ('0x%X' % v['addr']) if v.get('addr') else ''
            self.tree.insert('', 'end', iid=k, values=(k, addr, v['type'], v['value'], '✓' if v['lock'] else ''))

    def edit_selected(self):
        sel = self.tree.focus()
        if not sel:
            messagebox.showinfo('提示', '先选中一行'); return
        self.edit_cell(None, sel)

    def edit_cell(self, event, iid=None):
        iid = iid or (self.tree.focus() if self.tree.identify_row(event.y) else None)
        if not iid:
            return
        v = self.cfg[iid]
        dlg = tk.Toplevel(self.root)
        dlg.title('编辑 %s' % iid)
        dlg.geometry('360x220')
        dlg.transient(self.root)
        fields = []
        for label, key, default in [('地址(hex, 空=不设)', 'addr', ('%X' % v['addr']) if v.get('addr') else ''),
                                     ('类型', 'type', v['type']), ('锁定值', 'value', str(v['value']))]:
            row = ttk.Frame(dlg); row.pack(fill='x', padx=10, pady=5)
            ttk.Label(row, text=label, width=20).pack(side='left')
            e = ttk.Entry(row); e.insert(0, default); e.pack(side='left', fill='x', expand=True)
            fields.append((key, e))
        lockvar = tk.BooleanVar(value=v['lock'])
        ttk.Checkbutton(dlg, text='锁定', variable=lockvar).pack(anchor='w', padx=10, pady=5)

        def ok():
            vals = {k: e.get().strip() for k, e in fields}
            try:
                v['addr'] = int(vals['addr'], 16) if vals['addr'] else None
                v['type'] = vals['type'] if vals['type'] in TYPE_FMT else 'int'
                v['value'] = float(vals['value']) if v['type'] == 'float' else int(vals['value'], 0)
                v['lock'] = lockvar.get()
            except Exception as ex:
                messagebox.showerror('输入错误', str(ex)); return
            self.populate()
            self.save()
            dlg.destroy()
        ttk.Button(dlg, text='确定', command=ok).pack(pady=8)

    def read_all(self):
        if not self.mem.attached:
            self.refresh_pid()
        if not self.mem.attached:
            messagebox.showwarning('未附加', '先打开游戏'); return
        for k, v in self.cfg.items():
            if v.get('addr'):
                b = self.mem.read_bytes(v['addr'], TYPE_FMT[v['type']][1])
                if b:
                    import struct
                    val = struct.unpack(TYPE_FMT[v['type']][0], b)[0]
                    v['value'] = val
                    self.log_msg('%s @0x%X = %s' % (k, v['addr'], val))
        self.populate()

    def apply_preset(self, name):
        preset = PRESETS[name]
        for k, val in preset.items():
            if k in self.cfg:
                self.cfg[k]['value'] = val
                self.cfg[k]['lock'] = True
        self.populate()
        self.save()
        self.log_msg('套用预设: %s' % name)

    def save(self):
        save_cfg(self.cfg)
        self.log_msg('配置已保存 → addresses.json')

    def toggle_lock(self):
        if self.running:
            self.running = False
            self.lock_btn.config(text='▶ 开始锁定')
            self.log_msg('已停止锁定')
            return
        if not self.mem.attached:
            self.refresh_pid()
        if not self.mem.attached:
            messagebox.showwarning('未附加', '先打开游戏'); return
        self.running = True
        self.lock_btn.config(text='■ 停止锁定')
        self.lock_thread = threading.Thread(target=self.lock_loop, daemon=True)
        self.lock_thread.start()
        self.log_msg('开始锁定')

    def lock_loop(self):
        import struct
        while self.running:
            if not self.mem.attached or not find_game_pid():
                time.sleep(0.5)
                continue
            for k, v in self.cfg.items():
                if v.get('lock') and v.get('addr'):
                    try:
                        fmt, size = TYPE_FMT[v['type']]
                        data = struct.pack(fmt, v['value'])
                        self.mem.write_bytes(v['addr'], data)
                    except Exception:
                        pass
            time.sleep(0.1)


def main():
    root = tk.Tk()
    TrainerApp(root)
    root.mainloop()


if __name__ == '__main__':
    main()

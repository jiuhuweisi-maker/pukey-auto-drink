#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""游戏内存读写基础库（纯 ctypes，无需 Cheat Engine / pymem）。

用法：
    m = GameMem()
    m.attach()                      # 找并附加游戏进程
    val = m.read_int32(0x12345678)  # 读
    m.write_int32(0x12345678, 0)    # 写
    for region in m.regions():      # 遍历可读内存区域
        ...
"""
import ctypes
from ctypes import wintypes

# ---------------------------------------------------------------- Windows API
kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)

PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_VM_READ = 0x0010
PROCESS_VM_WRITE = 0x0020
PROCESS_VM_OPERATION = 0x0008
MEM_COMMIT = 0x1000
PAGE_READABLE = {0x02, 0x04, 0x08, 0x20, 0x40, 0x80}  # 各种 READ/WRITE 组合

kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.ReadProcessMemory.argtypes = [wintypes.HANDLE, wintypes.LPCVOID, wintypes.LPVOID,
                                       ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
kernel32.WriteProcessMemory.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.LPCVOID,
                                        ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
class MEMORY_BASIC_INFORMATION(ctypes.Structure):
    _fields_ = [
        ('BaseAddress', ctypes.c_void_p),
        ('AllocationBase', ctypes.c_void_p),
        ('AllocationProtect', wintypes.DWORD),
        ('RegionSize', ctypes.c_size_t),
        ('State', wintypes.DWORD),
        ('Protect', wintypes.DWORD),
        ('Type', wintypes.DWORD),
    ]
kernel32.VirtualQueryEx.argtypes = [wintypes.HANDLE, wintypes.LPCVOID,
                                    ctypes.POINTER(MEMORY_BASIC_INFORMATION), ctypes.c_size_t]
kernel32.VirtualQueryEx.restype = ctypes.c_size_t


def find_game_pid():
    """返回真正跑游戏的进程 PID。

    UE 打包游戏有两个进程：
      - PUKEY_GODDESS_SHOT_TRICK.exe            (~32MB, 启动器/Bootstrap)
      - PUKEY_GODDESS_SHOT_TRICK-Win64-Shipping.exe (~700MB+, 真正游戏)
    醉酒值/度数都在 Shipping 进程里，必须选它。优先精确匹配 *-Win64-Shipping.exe，
    找不到再退回启动器名，并在两者都有时按工作集大小选大的那个。
    """
    import subprocess
    # 用 toolhelp32 快照，避免 psutil 依赖
    th32 = kernel32.CreateToolhelp32Snapshot
    th32.argtypes = [wintypes.DWORD, wintypes.DWORD]
    th32.restype = wintypes.HANDLE
    class PROCESSENTRY32(ctypes.Structure):
        _fields_ = [('dwSize', wintypes.DWORD), ('cntUsage', wintypes.DWORD),
                    ('th32ProcessID', wintypes.DWORD), ('th32DefaultHeapID', ctypes.c_void_p),
                    ('th32ModuleID', wintypes.DWORD), ('cntThreads', wintypes.DWORD),
                    ('th32ParentProcessID', wintypes.DWORD), ('pcPriClassBase', ctypes.c_long),
                    ('dwFlags', wintypes.DWORD), ('szExeFile', ctypes.c_char * 260)]
    snap = th32(0x0002, 0)  # TH32CS_SNAPPROCESS
    if snap == wintypes.HANDLE(-1).value:
        return None
    pe = PROCESSENTRY32()
    pe.dwSize = ctypes.sizeof(PROCESSENTRY32)
    shipping, launcher = [], []
    ok = kernel32.Process32First(snap, ctypes.byref(pe))
    while ok:
        name = pe.szExeFile.decode('utf-8', 'ignore').upper()
        if 'PUKEY' in name and 'SHIPPING' in name:
            shipping.append(pe.th32ProcessID)
        elif name == 'PUKEY_GODDESS_SHOT_TRICK.EXE':
            launcher.append(pe.th32ProcessID)
        ok = kernel32.Process32Next(snap, ctypes.byref(pe))
    kernel32.CloseHandle(snap)
    if shipping:
        return shipping[0]
    return launcher[0] if launcher else None


class GameMem:
    def __init__(self):
        self.pid = None
        self.handle = None

    def attach(self, pid=None):
        if pid is None:
            pid = find_game_pid()
        if not pid:
            return False
        self.pid = pid
        self.handle = kernel32.OpenProcess(
            PROCESS_QUERY_INFORMATION | PROCESS_VM_READ | PROCESS_VM_WRITE | PROCESS_VM_OPERATION,
            False, pid)
        return bool(self.handle)

    def detach(self):
        if self.handle:
            kernel32.CloseHandle(self.handle)
            self.handle = None
            self.pid = None

    @property
    def attached(self):
        return bool(self.handle)

    def regions(self, min_size=1024, readable_only=True):
        """遍历进程内存区域，yield (base:int, size:int, protect:int)。"""
        addr = 0
        mbi = MEMORY_BASIC_INFORMATION()
        max_addr = 0x7FFFFFFFFFFF
        while addr < max_addr:
            ret = kernel32.VirtualQueryEx(self.handle, ctypes.c_void_p(addr),
                                          ctypes.byref(mbi), ctypes.sizeof(mbi))
            if not ret:
                break
            base = mbi.BaseAddress or 0
            size = mbi.RegionSize or 0
            if size == 0:
                break
            if (mbi.State == MEM_COMMIT and
                    (not readable_only or mbi.Protect in PAGE_READABLE) and
                    size >= min_size):
                yield (base, size, mbi.Protect)
            addr = base + size

    def read_bytes(self, address, size):
        buf = ctypes.create_string_buffer(size)
        n = ctypes.c_size_t(0)
        if not kernel32.ReadProcessMemory(self.handle, ctypes.c_void_p(address),
                                          buf, size, ctypes.byref(n)):
            return None
        return buf.raw[:n.value]

    def write_bytes(self, address, data):
        n = ctypes.c_size_t(0)
        ok = kernel32.WriteProcessMemory(self.handle, ctypes.c_void_p(address),
                                         data, len(data), ctypes.byref(n))
        return bool(ok) and n.value == len(data)

    def read_int32(self, address):
        b = self.read_bytes(address, 4)
        return int.from_bytes(b, 'little', signed=True) if b and len(b) == 4 else None

    def write_int32(self, address, value):
        return self.write_bytes(address, int(value).to_bytes(4, 'little', signed=True))

    def read_float(self, address):
        import struct
        b = self.read_bytes(address, 4)
        return struct.unpack('<f', b)[0] if b and len(b) == 4 else None

    def write_float(self, address, value):
        import struct
        return self.write_bytes(address, struct.pack('<f', float(value)))


if __name__ == '__main__':
    m = GameMem()
    pid = find_game_pid()
    print('游戏PID:', pid)
    if pid and m.attach(pid):
        regs = list(m.regions())
        print('可读区域数:', len(regs), '总内存MB: %.1f' % (sum(r[1] for r in regs) / 1024 / 1024))
        for r in regs[:10]:
            print('  base=0x%X size=%d protect=0x%X' % r)
        m.detach()
    else:
        print('游戏未运行，先打开游戏再运行。')

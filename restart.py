"""Перезапуск диктовки: гасит работающий экземпляр и поднимает новый.

Нужен потому, что `taskkill` и `Stop-Process` на этом хосте отбиваются антивирусом,
а `TerminateProcess` работает.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as w
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PYTHONW = ROOT / ".venv" / "Scripts" / "pythonw.exe"
SCRIPT = ROOT / "dictation.pyw"

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
PROCESS_TERMINATE = 0x0001
PROCESS_QUERY_LIMITED = 0x1000
SYNCHRONIZE = 0x00100000
TH32CS_SNAPPROCESS = 0x00000002


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", w.DWORD),
        ("cntUsage", w.DWORD),
        ("th32ProcessID", w.DWORD),
        ("th32DefaultHeapID", ctypes.c_void_p),
        ("th32ModuleID", w.DWORD),
        ("cntThreads", w.DWORD),
        ("th32ParentProcessID", w.DWORD),
        ("pcPriClassBase", w.LONG),
        ("dwFlags", w.DWORD),
        ("szExeFile", w.WCHAR * 260),
    ]


def pythonw_pids() -> list[tuple[int, int]]:
    """(pid, parent_pid) для всех pythonw.exe."""
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap == ctypes.c_void_p(-1).value:
        return []
    entry = PROCESSENTRY32W()
    entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
    out: list[tuple[int, int]] = []
    try:
        ok = kernel32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            if entry.szExeFile.lower() == "pythonw.exe":
                out.append((entry.th32ProcessID, entry.th32ParentProcessID))
            ok = kernel32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snap)
    return out


def terminate(pid: int) -> bool:
    handle = kernel32.OpenProcess(PROCESS_TERMINATE | PROCESS_QUERY_LIMITED | SYNCHRONIZE, False, pid)
    if not handle:
        return False
    try:
        code = w.DWORD()
        kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        if code.value != 259:  # 259 = STILL_ACTIVE
            return True
        return bool(kernel32.TerminateProcess(handle, 1))
    finally:
        kernel32.CloseHandle(handle)


def main() -> int:
    procs = pythonw_pids()
    pids = {pid for pid, _ in procs}
    # venv-обёртка pythonw.exe запускает дочерний интерпретатор: гасим пары pythonw → pythonw
    targets = sorted({pid for pid, parent in procs if parent in pids} | {pid for pid, parent in procs if parent in pids})
    if not targets:
        print("работающих экземпляров не найдено")
    for pid in targets:
        print(f"гашу {pid}: {'ок' if terminate(pid) else 'не удалось'}")
        time.sleep(0.4)

    env = {k: v for k, v in os.environ.items() if k != "PATH"}
    env["PATH"] = r"C:\Windows\system32;C:\Windows"
    proc = subprocess.Popen(
        [str(PYTHONW), str(SCRIPT)],
        cwd=str(ROOT),
        env=env,
        creationflags=0x00000008 | 0x00000200,
        close_fds=True,
    )
    print(f"запущено заново, pid {proc.pid}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

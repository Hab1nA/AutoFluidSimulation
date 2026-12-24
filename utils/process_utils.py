"""进程存活检测与 Windows 进程树终止（供保留领域模块 SCProcessPool 使用）。"""

from __future__ import annotations

import os
import subprocess
import sys

MIN_VALID_PID = 2


def is_process_alive(pid: int) -> bool:
    """检测指定 PID 的进程是否存活（跨平台）。"""
    if pid < MIN_VALID_PID:
        return False
    if sys.platform == "win32":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(0x100000, False, pid)
            if handle:
                kernel32.CloseHandle(handle)
                return True
            return False
        except (OSError, AttributeError):
            return False
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False
    except OSError:
        return False


def run_taskkill(pid: int, timeout: int = 5) -> bool:
    """使用 taskkill 终止 Windows 进程树；非 Windows 或失败返回 False。"""
    if pid < MIN_VALID_PID or sys.platform != "win32":
        return False
    try:
        result = subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=timeout,
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False

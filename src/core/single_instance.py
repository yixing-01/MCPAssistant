"""Windows 用户级单实例保护互斥体
通过 Windows 原生命名互斥锁实现，防止重复启动多个 GUI 进程与多条 WebSocket 桥接。
注：仅在 GUI 模式下检测，严禁影响 --mcp-service 子进程启动。
"""

import sys
import ctypes
from ctypes import wintypes
from typing import Optional

ERROR_ALREADY_EXISTS = 183
DEFAULT_MUTEX_NAME = "Local\\MCPAssistant_SingleInstance_Mutex"
LEGACY_MUTEX_NAME = "Local\\XiaozhiMcpApp_SingleInstance_Mutex"

if sys.platform == "win32":
    # 使用独立 use_last_error=True 实例，确保 CreateMutexW 后通过 ctypes.get_last_error() 原子读取错误码
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    for _k32 in (_kernel32, ctypes.windll.kernel32):
        _k32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        _k32.CreateMutexW.restype = wintypes.HANDLE
        _k32.CloseHandle.argtypes = [wintypes.HANDLE]
        _k32.CloseHandle.restype = wintypes.BOOL
else:
    _kernel32 = None


class SingleInstanceLock:
    """Windows 命名互斥锁单实例控制器"""

    def __init__(self, name: str = DEFAULT_MUTEX_NAME):
        self.name = name
        self.handle: Optional[wintypes.HANDLE] = None
        self._is_owner = False

    def acquire(self) -> bool:
        """尝试获取单实例互斥锁。若已有运行中的实例，返回 False"""
        if sys.platform != "win32" or _kernel32 is None:
            return True

        if self.handle:
            return True

        ctypes.set_last_error(0)
        # CreateMutexW(lpMutexAttributes, bInitialOwner, lpName)
        handle = _kernel32.CreateMutexW(None, False, self.name)
        last_error = ctypes.get_last_error()

        if not handle:
            return False

        if last_error == ERROR_ALREADY_EXISTS:
            # 互斥体已存在，说明有前置实例正在运行
            _kernel32.CloseHandle(handle)
            self.handle = None
            self._is_owner = False
            return False

        self.handle = handle
        self._is_owner = True
        return True

    def release(self):
        """释放并关闭互斥体句柄，支持多次调用不崩溃"""
        if sys.platform == "win32" and _kernel32 is not None and self.handle:
            try:
                _kernel32.CloseHandle(self.handle)
            except Exception:
                pass
            self.handle = None
            self._is_owner = False

    def __enter__(self):
        return self.acquire()

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.release()

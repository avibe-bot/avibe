"""Windows helper exit observation. Never signal a PID or open with terminate rights."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from functools import lru_cache
import os
from pathlib import Path
from typing import Any

_QUERY_LIMITED_INFORMATION = 0x1000
_SYNCHRONIZE = 0x00100000
_WAIT_TIMEOUT = 258


@lru_cache(maxsize=1)
def _kernel() -> Any:
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    api.OpenProcess.restype = wintypes.HANDLE
    api.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                               ctypes.POINTER(wintypes.DWORD)]
    api.QueryFullProcessImageNameW.restype = wintypes.BOOL
    api.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    api.WaitForSingleObject.restype = wintypes.DWORD
    api.CloseHandle.argtypes = [wintypes.HANDLE]
    api.CloseHandle.restype = wintypes.BOOL
    return api


class HelperProcess:
    """An open handle pins the process object even if the number is reused later."""

    def __init__(self, pid: int, image: Path):
        if type(pid) is not int or not 0 < pid <= 0xFFFFFFFF:
            raise ValueError("invalid process id")
        self._api = _kernel()
        self._handle = self._api.OpenProcess(_SYNCHRONIZE | _QUERY_LIMITED_INFORMATION, False, pid)
        if not self._handle:
            raise OSError("could not observe helper")
        try:
            # The launcher has already let the child go. The PID might point to
            # an unrelated process. Query and wait on this handle, never reopen.
            path = ctypes.create_unicode_buffer(32768)
            size = wintypes.DWORD(len(path))
            # Mapped drives can give the same file two different Win32 names.
            if (not self._api.QueryFullProcessImageNameW(self._handle, 0, path, ctypes.byref(size))
                    or not os.path.samefile(path.value, image) or self.exited()):
                raise OSError("helper identity unavailable")
        except BaseException:
            self.close()
            raise

    def exited(self, timeout_ms: int = 0) -> bool:
        status = self._api.WaitForSingleObject(self._handle, timeout_ms)
        if status not in (0, _WAIT_TIMEOUT):
            raise OSError("helper wait failed")
        return status == 0

    def close(self) -> None:
        if self._handle:
            self._api.CloseHandle(self._handle)
            self._handle = None

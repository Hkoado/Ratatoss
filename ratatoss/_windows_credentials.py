"""Apply a protected Windows file DACL for the current process account."""

import ctypes
import os
import re
import subprocess
from ctypes import wintypes
from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=1)
def _user_sid() -> str:
    whoami = Path(os.environ["SystemRoot"]) / "System32" / "whoami.exe"
    result = subprocess.run(
        [str(whoami), "/user", "/fo", "csv", "/nh"],
        capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    sid = re.search(rb'"(S-1(?:-[0-9]+)+)"', result.stdout)
    if result.returncode or sid is None:
        raise OSError("Could not identify the Windows account for pair credentials")
    return sid[1].decode("ascii")


def restrict_to_current_user(path: Path) -> None:
    sid = _user_sid()
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    convert = advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p),
                        ctypes.POINTER(wintypes.DWORD))
    convert.restype = wintypes.BOOL
    set_security = advapi.SetFileSecurityW
    set_security.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p)
    set_security.restype = wintypes.BOOL
    free = kernel.LocalFree
    free.argtypes = (ctypes.c_void_p,)
    free.restype = ctypes.c_void_p

    descriptor = ctypes.c_void_p()
    if not convert(f"O:{sid}D:P(A;;FA;;;{sid})", 1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        owner_and_dacl = 0x00000001 | 0x00000004
        if not set_security(str(path), owner_and_dacl, descriptor):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        free(descriptor)

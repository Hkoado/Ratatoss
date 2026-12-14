"""Remove a cache file only after pinning and checking its identity."""

from contextlib import ExitStack
import os
import stat
from uuid import uuid4

QUARANTINE_PREFIX = ".cache-retire-"


def is_quarantine_name(name: str) -> bool:
    suffix = name[len(QUARANTINE_PREFIX):]
    return (name.startswith(QUARANTINE_PREFIX) and len(suffix) == 32
            and all(char in "0123456789abcdef" for char in suffix))


def _detect_removal_support() -> bool:
    return os.name == "nt" or (
        hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY")
        and {os.open, os.mkdir, os.stat, os.rename, os.unlink, os.link, os.rmdir} <= os.supports_dir_fd
        and {os.stat, os.link} <= os.supports_follow_symlinks
    )


# Platform capability is fixed at import. Re-evaluating it per call compares the *current* os.* objects
# with the support sets, so a wrapped or patched os function (instrumentation, fault injection) would
# silently read as "unsupported" and turn removal into a no-op.
_REMOVAL_SUPPORTED = _detect_removal_support()


def removal_supported() -> bool:
    return _REMOVAL_SUPPORTED


def _same_private_file(current, expected) -> bool:
    return (stat.S_ISREG(current.st_mode) and current.st_nlink == expected.st_nlink
            and current.st_nlink in (1, 2) and current.st_ino != 0
            and os.path.samestat(current, expected)
            # A freed inode number can be reused by a new file: size and mtime tell them apart. Not
            # ctime, which a rename updates on POSIX.
            and current.st_size == expected.st_size and current.st_mtime_ns == expected.st_mtime_ns
            and not getattr(current, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def remove_cache_file(path, expected) -> int:
    """Return logical bytes removed. An identity change leaves data intact."""
    if os.name == "nt":
        return _remove_windows(path, expected)
    if removal_supported():
        return _remove_posix(path, expected)
    return 0


def _remove_windows(path, expected):
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                   wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL
    kernel.SetFileInformationByHandle.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
    kernel.SetFileInformationByHandle.restype = wintypes.BOOL
    read_attributes, delete = 0x80, 0x10000
    share_read_write = 3  # Omitting FILE_SHARE_DELETE pins the name against rename or deletion.
    open_existing = 3
    open_reparse_point, backup_semantics = 0x00200000, 0x02000000
    invalid_handle = ctypes.c_void_p(-1).value

    with ExitStack() as pinned:
        def open_pinned(name, access, flags):
            handle = kernel.CreateFileW(str(name), access, share_read_write, None, open_existing, flags, None)
            if handle == invalid_handle:
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY)
            except OSError:
                kernel.CloseHandle(handle)
                raise
            pinned.callback(os.close, descriptor)
            return handle, os.fstat(descriptor)

        for parent in reversed(path.parents):
            _, info = open_pinned(parent, read_attributes, open_reparse_point | backup_semantics)
            if (not stat.S_ISDIR(info.st_mode)
                    or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                return 0
        handle, info = open_pinned(path, read_attributes | delete, open_reparse_point)
        if not _same_private_file(info, expected):
            return 0
        disposition = ctypes.c_ubyte(1)
        file_disposition_info = 4
        if not kernel.SetFileInformationByHandle(handle, file_disposition_info, ctypes.byref(disposition),
                                                 ctypes.sizeof(disposition)):
            raise ctypes.WinError(ctypes.get_last_error())
        return info.st_size


def _restore(quarantine_fd, parent_fd, name, moved):
    """Put a replaced entry back without ever overwriting a newer one; otherwise leave it quarantined."""
    try:
        if stat.S_ISDIR(moved.st_mode):
            # Directories cannot be hard-linked; a rename is safe only while the name is still vacant.
            try:
                os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                os.rename("payload", name, src_dir_fd=quarantine_fd, dst_dir_fd=parent_fd)
        else:
            os.link("payload", name, src_dir_fd=quarantine_fd, dst_dir_fd=parent_fd, follow_symlinks=False)
            os.unlink("payload", dir_fd=quarantine_fd)
    except OSError:
        # Kept as `payload` for manual recovery. No automatic cleanup removes an entry under this name.
        pass


def _remove_posix(path, expected):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as pinned:
        parent_fd = None
        for component in path.parent.parts:
            parent_fd = os.open(component, flags, dir_fd=parent_fd)
            pinned.callback(os.close, parent_fd)
        current = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        if not _same_private_file(current, expected):
            return 0
        if is_quarantine_name(path.parent.name):
            # Already inside a private 0700 retirement directory: a leftover of an interrupted removal.
            # A process of the same user could delete the file directly anyway, so no further move.
            os.unlink(path.name, dir_fd=parent_fd)
            return current.st_size
        quarantine = f"{QUARANTINE_PREFIX}{uuid4().hex}"
        os.mkdir(quarantine, mode=0o700, dir_fd=parent_fd)
        try:
            quarantine_fd = os.open(quarantine, flags, dir_fd=parent_fd)
            try:
                os.rename(path.name, "payload", src_dir_fd=parent_fd, dst_dir_fd=quarantine_fd)
                moved = os.stat("payload", dir_fd=quarantine_fd, follow_symlinks=False)
                if not _same_private_file(moved, expected):
                    # A concurrent writer replaced the name. Restore without replacing any newer file.
                    _restore(quarantine_fd, parent_fd, path.name, moved)
                    return 0
                # Verified: give it back its own name so a scan after a crash recognises it, and never
                # hard-link it a second time. A failed unlink then simply leaves the one retained name.
                os.rename("payload", path.name, src_dir_fd=quarantine_fd, dst_dir_fd=quarantine_fd)
                os.unlink(path.name, dir_fd=quarantine_fd)
                return moved.st_size
            finally:
                os.close(quarantine_fd)
        finally:
            try:
                os.rmdir(quarantine, dir_fd=parent_fd)
            except OSError:
                # Not empty after an interrupted or unrestorable removal: kept for the next scan.
                pass

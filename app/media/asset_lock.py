"""OS-backed locks, automatically released by process exit."""

from __future__ import annotations

import os
from contextlib import contextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path


class AssetBusyError(PermissionError):
    pass


@contextmanager
def asset_lock(directory: Path, key: str, *, wait: bool = False, shared: bool = False):
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / f"{key}.lock").open("a+b") as stream:
        if os.name == "nt":
            import ctypes  # noqa: PLC0415
            import msvcrt  # noqa: PLC0415
            from ctypes import wintypes  # noqa: PLC0415

            class Overlapped(ctypes.Structure):
                _fields_ = [
                    ("Internal", ctypes.c_size_t),
                    ("InternalHigh", ctypes.c_size_t),
                    ("Offset", wintypes.DWORD),
                    ("OffsetHigh", wintypes.DWORD),
                    ("hEvent", wintypes.HANDLE),
                ]

            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            lock = kernel.LockFileEx
            lock.argtypes = [
                wintypes.HANDLE,
                wintypes.DWORD,
                wintypes.DWORD,
                wintypes.DWORD,
                wintypes.DWORD,
                ctypes.POINTER(Overlapped),
            ]
            lock.restype = wintypes.BOOL
            unlock = kernel.UnlockFileEx
            unlock.argtypes = [
                wintypes.HANDLE,
                wintypes.DWORD,
                wintypes.DWORD,
                wintypes.DWORD,
                ctypes.POINTER(Overlapped),
            ]
            unlock.restype = wintypes.BOOL
            handle = wintypes.HANDLE(msvcrt.get_osfhandle(stream.fileno()))
            overlap = Overlapped()
            flags = (0 if shared else 2) | (0 if wait else 1)
            if not lock(handle, flags, 0, 1, 0, ctypes.byref(overlap)):
                error = ctypes.get_last_error()
                if error == 33:
                    raise AssetBusyError("asset_busy")
                raise OSError(error, "asset_lock_failed")
            try:
                yield
            finally:
                if not unlock(handle, 0, 1, 0, ctypes.byref(overlap)):
                    raise OSError(ctypes.get_last_error(), "asset_unlock_failed")
        else:
            import fcntl  # noqa: PLC0415

            try:
                fcntl.flock(
                    stream.fileno(), (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | (0 if wait else fcntl.LOCK_NB)
                )
            except BlockingIOError as exc:
                raise AssetBusyError("asset_busy") from exc
            try:
                yield
            finally:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)

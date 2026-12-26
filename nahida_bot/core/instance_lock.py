"""OS-enforced exclusive instance lock shared by Python and Rust entrypoints.

Uses ``LockFileEx`` on Windows and ``flock`` on Unix so this lock is mutually
exclusive with Rust's ``std::fs::File::try_lock()`` in ``nahida-runtime`` and
is automatically released by the OS if the process crashes.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any


class InstanceAlreadyRunningError(RuntimeError):
    """Raised when another Nahida instance already holds the DB instance lock."""

    def __init__(self, db_path: Path, lock_path: Path, holder: str = "") -> None:
        self.db_path = db_path
        self.lock_path = lock_path
        self.holder = holder
        detail = f", holder: {holder}" if holder else ""
        super().__init__(
            f"Another Nahida instance is already running for {db_path} "
            f"(lock: {lock_path}{detail})"
        )


def lock_path_for_db(db_path: str | Path) -> Path:
    """Return the canonical lock file path adjacent to ``db_path``."""
    resolved = Path(db_path).resolve()
    return Path(f"{resolved}.instance.lock")


def _try_lock_fd(fd: int) -> bool:
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes
        import msvcrt

        class _Overlapped(ctypes.Structure):
            _fields_ = [
                ("Internal", ctypes.c_void_p),
                ("InternalHigh", ctypes.c_void_p),
                ("Offset", wintypes.DWORD),
                ("OffsetHigh", wintypes.DWORD),
                ("hEvent", wintypes.HANDLE),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.LockFileEx.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.POINTER(_Overlapped),
        ]
        kernel32.LockFileEx.restype = wintypes.BOOL

        handle = wintypes.HANDLE(msvcrt.get_osfhandle(fd))
        ov = _Overlapped()
        # LOCKFILE_FAIL_IMMEDIATELY (0x1) | LOCKFILE_EXCLUSIVE_LOCK (0x2)
        ok = kernel32.LockFileEx(
            handle, 0x00000003, 0, 0xFFFFFFFF, 0xFFFFFFFF, ctypes.byref(ov)
        )
        if ok:
            return True
        err = ctypes.get_last_error()
        # ERROR_LOCK_VIOLATION (33) / ERROR_SHARING_VIOLATION (32)
        if err in (32, 33):
            return False
        raise ctypes.WinError(err)

    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def _unlock_fd(fd: int) -> None:
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes
        import msvcrt

        class _Overlapped(ctypes.Structure):
            _fields_ = [
                ("Internal", ctypes.c_void_p),
                ("InternalHigh", ctypes.c_void_p),
                ("Offset", wintypes.DWORD),
                ("OffsetHigh", wintypes.DWORD),
                ("hEvent", wintypes.HANDLE),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.UnlockFileEx.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.POINTER(_Overlapped),
        ]
        kernel32.UnlockFileEx.restype = wintypes.BOOL

        handle = wintypes.HANDLE(msvcrt.get_osfhandle(fd))
        ov = _Overlapped()
        kernel32.UnlockFileEx(handle, 0, 0xFFFFFFFF, 0xFFFFFFFF, ctypes.byref(ov))
        return

    import fcntl

    fcntl.flock(fd, fcntl.LOCK_UN)


class InstanceLock:
    """Exclusive OS-level lock bound to a single Nahida database path."""

    def __init__(self, db_path: Path, lock_path: Path, fd: int) -> None:
        self.db_path = db_path
        self.lock_path = lock_path
        self._fd: int | None = fd

    def release(self) -> None:
        if self._fd is None:
            return
        fd = self._fd
        self._fd = None
        try:
            _unlock_fd(fd)
        except OSError:
            pass
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    def __enter__(self) -> InstanceLock:
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.release()

    def __del__(self) -> None:
        self.release()


def acquire_instance_lock(
    db_path: str | Path,
    *,
    host_mode: str = "python",
) -> InstanceLock:
    """Acquire an exclusive non-blocking OS lock for ``db_path``."""
    resolved_db = Path(db_path).resolve()
    lock_path = lock_path_for_db(resolved_db)
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    flags = os.O_RDWR | os.O_CREAT
    fd = os.open(str(lock_path), flags, 0o600)
    try:
        acquired = _try_lock_fd(fd)
        if not acquired:
            holder = ""
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                holder = os.read(fd, 4096).decode("utf-8", errors="replace").strip()
            except OSError:
                pass
            raise InstanceAlreadyRunningError(resolved_db, lock_path, holder)

        payload = (
            json.dumps(
                {
                    "pid": os.getpid(),
                    "host": host_mode,
                    "db_path": str(resolved_db),
                },
                ensure_ascii=False,
            )
            + "\n"
        )
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, payload.encode("utf-8"))
        return InstanceLock(resolved_db, lock_path, fd)
    except BaseException:
        # The InstanceLock owns the descriptor only after successful return.
        os.close(fd)
        raise

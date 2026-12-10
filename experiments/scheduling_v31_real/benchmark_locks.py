"""Cross-process locks for result writers and their recovery routines."""
from contextlib import contextmanager
import os

if os.name == "nt":
    import ctypes
    from ctypes import wintypes
    import errno
    import msvcrt
    import subprocess
    import time

    def exclusive(stream, *, blocking=True):
        stream.seek(0)
        while True:
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                return
            except OSError as exc:
                if exc.errno != errno.EACCES:
                    raise
                if not blocking:
                    raise BlockingIOError("Benchmark already running") from exc
                time.sleep(0.1)

    @contextmanager
    def writer_lock(path):
        # Share-deny read/write survives driver termination while the inherited
        # runner handle remains open. CRT byte-range locks do not.
        api = ctypes.WinDLL("kernel32", use_last_error=True)
        create = api.CreateFileW
        create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                           wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        create.restype = wintypes.HANDLE
        handle = create(str(path), 0xC0000000, 0, None, 4, 0x80, None)
        if handle == wintypes.HANDLE(-1).value:
            error = ctypes.get_last_error()
            if error == 32:
                raise BlockingIOError("Runner still active")
            raise ctypes.WinError(error)
        try:
            os.set_handle_inheritable(handle, True)
            info = subprocess.STARTUPINFO(lpAttributeList={"handle_list": [handle]})
            yield {"startupinfo": info, "close_fds": True}
        finally:
            api.CloseHandle(wintypes.HANDLE(handle))
else:
    import fcntl

    def exclusive(stream, *, blocking=True):
        fcntl.flock(stream, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))

    @contextmanager
    def writer_lock(path):
        with path.open("a") as lock:
            exclusive(lock, blocking=False)
            yield {"pass_fds": (lock.fileno(),)}

import os
import time
from contextlib import contextmanager
from pathlib import Path


class ProcessLock:
    """An advisory file lock shared by processes using the same data directory."""

    def __init__(self, path: Path):
        self.path = path
        self.file = None

    @contextmanager
    def held(self, *, timeout: float = 0):
        self.acquire(timeout=timeout)
        try:
            yield
        finally:
            self.release()

    def acquire(self, *, timeout: float = 0) -> None:
        deadline = time.monotonic() + timeout
        while not self.try_acquire():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("数据目录已被另一服务进程使用，请使用单进程启动或选择另一数据目录")
            time.sleep(min(0.05, remaining))

    def try_acquire(self) -> bool:
        handle = self.path.open("a+b")
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        self.file = handle
        return True

    def release(self) -> None:
        if self.file is None:
            return
        self.file.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(self.file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(self.file.fileno(), fcntl.LOCK_UN)
        self.file.close()
        self.file = None

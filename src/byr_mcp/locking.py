import fcntl
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


class SyncAlreadyRunning(RuntimeError):
    """Raised when another full-forum synchronization owns the process lock."""


@contextmanager
def full_sync_lock(database: Path) -> Iterator[None]:
    """Prevent two local full crawls from duplicating requests and SQLite writes."""
    path = database.parent / "full-sync.lock"
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    handle = path.open("a+", encoding="utf-8")
    os.chmod(path, 0o600)
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            handle.seek(0)
            owner = handle.read().strip()
            detail = f"（PID {owner}）" if owner.isdigit() else ""
            raise SyncAlreadyRunning(f"已有全站同步任务正在运行{detail}") from exc
        handle.seek(0)
        handle.truncate()
        handle.write(str(os.getpid()))
        handle.flush()
        yield
    finally:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()

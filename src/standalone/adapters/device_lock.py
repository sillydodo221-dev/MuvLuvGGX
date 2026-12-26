"""Per-OS-user cross-process single-writer lock (H06).

Locks a single file per OS user (NOT per ADB path or device alias) so two processes
using different ADB binaries or `127.0.0.1:16384` vs `emulator-5554` aliases cannot
both obtain write access simultaneously. The OS releases the lock automatically if
the owning process exits or crashes.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import time
from typing import Any


class WriterLockError(RuntimeError):
    """Raised when the single-writer lock cannot be acquired."""


def default_lock_path() -> Path:
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("TEMP") or str(Path.home())
    else:
        base = os.environ.get("XDG_RUNTIME_DIR") or os.environ.get("TMPDIR") or "/tmp"
    return Path(base) / "muv-standalone" / "writer.lock"


@dataclass(frozen=True)
class LockInfo:
    pid: int
    session_id: str
    generation: int
    serial: str
    adb_path: str
    acquired_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "pid": self.pid,
            "session_id": self.session_id,
            "generation": self.generation,
            "serial": self.serial,
            "adb_path": self.adb_path,
            "acquired_at": self.acquired_at,
        }


class UserWriterLock:
    """Non-blocking cross-process exclusive lock scoped to the current OS user."""

    def __init__(self, lock_path: Path | None = None) -> None:
        self.lock_path = default_lock_path() if lock_path is None else Path(lock_path)
        self._handle: Any = None
        self.info: LockInfo | None = None

    @property
    def is_held(self) -> bool:
        return self._handle is not None

    def acquire(
        self,
        *,
        session_id: str,
        generation: int,
        serial: str,
        adb_path: str,
    ) -> LockInfo:
        if self._handle is not None:
            raise WriterLockError("当前实例已持有写锁")
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        # Open r+b or create without truncating an actively locked file
        handle = open(self.lock_path, "a+b")
        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                # Lock 1 byte at offset 0 in non-blocking mode
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            raise WriterLockError(f"另一写者进程正在持有全局写锁: {self.lock_path}") from exc

        info = LockInfo(
            pid=os.getpid(),
            session_id=session_id,
            generation=generation,
            serial=serial,
            adb_path=adb_path,
            acquired_at=time.time(),
        )
        try:
            handle.seek(0)
            handle.truncate(0)
            handle.write(json.dumps(info.to_dict(), ensure_ascii=False).encode("utf-8"))
            handle.flush()
        except OSError:
            pass
        self._handle = handle
        self.info = info
        return info

    def release(self) -> None:
        handle = self._handle
        if handle is None:
            return
        self._handle = None
        self.info = None
        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                handle.close()
            except OSError:
                pass

    def __enter__(self) -> UserWriterLock:
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.release()

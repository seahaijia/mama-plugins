"""Small in-process lock managers.

v4 stage 1 is single-process.  Story data locks are keyed by canonical story
root; session binding writes use one runtime-file lock.  No lock is persisted,
so process exit releases everything naturally.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

from .paths import lock_key
from .status import LockTimeoutError


class RootLockManager:
    def __init__(self, default_timeout: float = 5.0) -> None:
        self.default_timeout = max(0.1, float(default_timeout))
        self._locks: dict[str, asyncio.Lock] = {}

    def key_for(self, root: Path | str) -> str:
        return lock_key(root)

    def _lock(self, root: Path | str) -> asyncio.Lock:
        key = self.key_for(root)
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    @asynccontextmanager
    async def acquire(self, root: Path | str, timeout: float | None = None) -> AsyncIterator[None]:
        lock = self._lock(root)
        wait = self.default_timeout if timeout is None else max(0.1, float(timeout))
        try:
            await asyncio.wait_for(lock.acquire(), timeout=wait)
        except asyncio.TimeoutError as exc:
            raise LockTimeoutError(f"story lock timeout: {root}") from exc
        try:
            yield
        finally:
            if lock.locked():
                lock.release()


class SessionFileLock:
    """One lock for runtime/sessions.json.

    A single file lock is a safe superset of per-session locking: it prevents a
    read-modify-write from two sessions overwriting each other.  It never wraps
    a story write.
    """

    def __init__(self, default_timeout: float = 5.0) -> None:
        self.default_timeout = max(0.1, float(default_timeout))
        self._lock = asyncio.Lock()

    @asynccontextmanager
    async def acquire(self, timeout: float | None = None) -> AsyncIterator[None]:
        wait = self.default_timeout if timeout is None else max(0.1, float(timeout))
        try:
            await asyncio.wait_for(self._lock.acquire(), timeout=wait)
        except asyncio.TimeoutError as exc:
            raise LockTimeoutError("sessions.json lock timeout") from exc
        try:
            yield
        finally:
            if self._lock.locked():
                self._lock.release()

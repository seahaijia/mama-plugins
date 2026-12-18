"""Non-framework service discovery for the Memory plugin.

AstrBot has no official service registry.  The agreed private contract is:

    context.get_registered_star("astrbot_plugin_mama_memory")
        .star_cls.get_service() -> MemoryService | None

``get_service`` reads the caller stack and issues an opaque handle.  This
module never imports Memory internals, never passes a caller-supplied tenant or
role, and never caches a handle across a Memory reload longer than a successful
``ping``.
"""

from __future__ import annotations

import logging
import time
from typing import Any

LOGGER = logging.getLogger(__name__)

MEMORY_PLUGIN_NAME = "astrbot_plugin_mama_memory"
PING_CACHE_SECONDS = 30.0


class MemoryUnavailable(RuntimeError):
    """Raised when the Memory service cannot be discovered or pinged."""


def _unavailable(reason: str = "MEMORY_UNAVAILABLE") -> dict[str, Any]:
    return {
        "code": "UNAVAILABLE",
        "reason_code": reason,
        "reason": "记忆服务暂不可用",
        "data": None,
        "changed": False,
        "idempotent_replay": False,
    }


class MemoryClient:
    def __init__(self, context: Any) -> None:
        self.context = context
        self._service: Any | None = None
        self._handle: str = ""
        self._last_ping = 0.0

    @property
    def handle(self) -> str:
        return self._handle

    def invalidate(self) -> None:
        self._service = None
        self._handle = ""
        self._last_ping = 0.0

    def _discover(self) -> Any:
        try:
            meta = self.context.get_registered_star(MEMORY_PLUGIN_NAME)
        except Exception:
            LOGGER.warning("Memory plugin lookup failed", exc_info=True)
            return None
        if meta is None:
            return None
        star_cls = getattr(meta, "star_cls", None)
        if star_cls is None:
            return None
        get_service = getattr(star_cls, "get_service", None)
        if not callable(get_service):
            return None
        try:
            service = get_service()
        except Exception:
            LOGGER.warning("Memory get_service failed", exc_info=True)
            return None
        if service is None:
            return None
        handle = str(getattr(service, "handle", "") or "")
        if not handle:
            return None
        self._service = service
        self._handle = handle
        self._last_ping = 0.0
        return service

    def _ensure(self) -> Any:
        now = time.monotonic()
        if self._service is not None and now - self._last_ping <= PING_CACHE_SECONDS:
            return self._service
        service = self._discover()
        if service is None:
            raise MemoryUnavailable("MEMORY_NOT_REGISTERED")
        try:
            ping = service.ping(self._handle)
        except Exception as exc:
            self.invalidate()
            raise MemoryUnavailable("MEMORY_PING_FAILED") from exc
        if not isinstance(ping, dict) or ping.get("code") != "OK":
            self.invalidate()
            raise MemoryUnavailable("MEMORY_PING_DENIED")
        self._last_ping = time.monotonic()
        return service

    def call(self, method: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        """Call a MemoryService method through the issued handle.

        Returns a contract envelope.  Any exception is converted to an
        ``UNAVAILABLE`` envelope so command handling never leaks a traceback to
        the QQ user.
        """
        try:
            service = self._ensure()
            fn = getattr(service, method)
            result = fn(self._handle, *args, **kwargs)
        except MemoryUnavailable as exc:
            LOGGER.warning("Memory service unavailable: %s", exc)
            return _unavailable(str(exc))
        except Exception as exc:
            LOGGER.warning("Memory call failed: %s", type(exc).__name__, exc_info=True)
            self.invalidate()
            return _unavailable(f"{type(exc).__name__}")
        if not isinstance(result, dict):
            self.invalidate()
            return _unavailable("MEMORY_INVALID_RESULT")
        code = str(result.get("code") or "")
        reason_code = str(result.get("reason_code") or "")
        if code == "INVALID_HANDLE" or (
            code == "UNAVAILABLE" and reason_code == "SERVICE_CLOSED"
        ):
            self.invalidate()
        return result


    def get_active_script_id(self) -> str | None:
        """Return the currently published (green-light) script_id via MemoryService."""
        res = self.call("get_active_script")
        if isinstance(res, dict) and res.get("code") == "OK":
            data = res.get("data") or {}
            sid = str(data.get("script_id") or "").strip()
            if sid:
                return sid
        return None

    def get_script(self, script_id: str) -> dict[str, Any]:
        """Read one formal Memory script strictly through MemoryService."""
        return self.call("get_script", script_id)

    def ping(self) -> dict[str, Any]:
        try:
            service = self._ensure()
            res = service.ping(self._handle)
            if isinstance(res, dict):
                return res
            return _unavailable("MEMORY_INVALID_RESULT")
        except MemoryUnavailable as exc:
            return _unavailable(str(exc))
        except Exception:
            self.invalidate()
            return _unavailable("MEMORY_PING_FAILED")
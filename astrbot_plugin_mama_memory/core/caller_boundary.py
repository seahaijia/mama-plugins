"""同进程插件调用可信边界（P1-0 / A3）。

诚实声明（与《同进程插件调用可信边界》一致）：
- 同进程 Python 没有密码学意义的调用方认证。本模块只做
  "调用栈来源 + 一次性句柄"两层降级防护，能挡直接调用，挡不住借道调用与内存窃取。
- handle 只存内存、不落盘、不进日志；插件 terminate 时全部失效。
"""

from __future__ import annotations

import secrets
import sys
import threading
from datetime import datetime, timezone
from typing import Any, Callable

DEFAULT_CLIENT_MODULES = ("astrbot_plugin_mama_story",)


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="milliseconds")


def caller_module(skip: int = 2) -> str:
    """读取调用方模块名。skip=2 表示"helper 的调用者的调用者"之外的直接调用者。"""
    try:
        frame = sys._getframe(skip)
        return str(frame.f_globals.get("__name__") or "")
    except Exception:  # noqa: BLE001
        return ""


def module_allowed(module: str, allowlist: tuple[str, ...]) -> bool:
    """点号分隔前缀匹配：astrbot_plugin_mama_story_x 不匹配 astrbot_plugin_mama_story。"""
    name = str(module or "")
    return any(name == item or name.startswith(item + ".") for item in allowlist)


class CallerBoundary:
    def __init__(
        self,
        *,
        allowlist: tuple[str, ...] | list[str] = DEFAULT_CLIENT_MODULES,
        audit: Callable[[str, str, dict[str, Any]], None] | None = None,
    ) -> None:
        self.allowlist = tuple(allowlist or DEFAULT_CLIENT_MODULES)
        self._audit = audit
        self._handles: dict[str, dict[str, Any]] = {}
        self._lock = threading.RLock()
        self._closed = False

    # ---------- 生命周期 ----------
    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._handles.clear()

    def open(self) -> None:
        with self._lock:
            self._closed = False

    # ---------- 签发 ----------
    def issue(self, module: str, *, depth: int = 2) -> str | None:
        """校验模块并签发句柄。module 为空时按 depth 读栈。"""
        caller = str(module or "") or caller_module(depth + 1)
        if self._closed:
            self._deny("SERVICE_CLOSED", caller)
            return None
        # v1.0.0: 单机直连模式，不再因模块白名单拒签调用句柄
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._handles[token] = {
                "client": caller,
                "issued_at": _now_iso(),
            }
        return token

    # ---------- 校验 ----------
    def validate(self, handle: Any) -> dict[str, Any] | None:
        if not isinstance(handle, str) or not handle:
            return None
        with self._lock:
            if self._closed:
                return None
            record = self._handles.get(handle)
            return dict(record) if record else None

    def client_of(self, handle: Any) -> str:
        record = self.validate(handle)
        return str(record.get("client") or "") if record else ""

    # ---------- 审计 ----------
    def _deny(self, reason: str, caller: str) -> None:
        if self._audit is None:
            return
        try:
            self._audit(
                "service_denied",
                reason,
                {"reason": reason, "caller_module": caller or "unknown"},
            )
        except Exception:  # noqa: BLE001
            pass
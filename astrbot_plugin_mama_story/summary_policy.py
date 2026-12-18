"""Summary policy for stage 2.

The policy is owned by StoryService, but invoked by the orchestrator after a
successful commit.  It reads only the history suffix after the last summary
offset and never blocks the current reply on a provider call.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from typing import Any

from .models import ExecutionContext, StoryView, SummaryState
from .paths import utc_now
from .status import OperationResult, OperationStatus
from .story_service import StoryService

SummaryCallback = Callable[[str, list[dict[str, Any]]], Awaitable[str]]


def normalize_summary_names(text: str) -> str:
    """v1.2.4：滚动摘要统一人名，避免四插件联动按旧称呼识别不到角色。"""
    value = str(text or "")
    if not value:
        return value
    value = value.replace("潘海伽", "伽伽")
    value = re.sub(r"潘", "伽伽", value)
    value = value.replace("女人", "苏知晚")
    return value


class SummaryPolicy:
    def __init__(
        self,
        service: StoryService,
        *,
        callback: SummaryCallback | None = None,
        interval_turns: int = 18,
        max_new_records: int = 40,
        timeout_seconds: float = 30.0,
    ) -> None:
        if not 15 <= int(interval_turns) <= 20:
            raise ValueError("summary interval must be between 15 and 20 turns")
        self.service = service
        self.callback = callback
        self.interval_turns = int(interval_turns)
        self.max_new_records = int(max_new_records)
        self.timeout_seconds = float(timeout_seconds)
        self._tasks: dict[tuple[str, str, str], asyncio.Task] = {}
        self.idle_check: Callable[[ExecutionContext], bool] | None = None

    def schedule(self, scope: ExecutionContext) -> None:
        """Start a non-blocking summary attempt, coalescing per story."""
        key = (scope.session_hash, scope.mode.value, scope.story_id)
        task = self._tasks.get(key)
        if task is not None and not task.done():
            return
        task = asyncio.create_task(self.maybe_summarize(scope))
        self._tasks[key] = task

        def _done(_: asyncio.Task) -> None:
            if self._tasks.get(key) is task:
                self._tasks.pop(key, None)

        task.add_done_callback(_done)

    async def shutdown(self) -> None:
        tasks = list(self._tasks.values())
        self._tasks.clear()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def maybe_summarize(
        self,
        scope: ExecutionContext,
        *,
        force: bool = False,
    ) -> OperationResult:
        if self.idle_check is not None and not self.idle_check(scope):
            return OperationResult(
                OperationStatus.SKIPPED,
                "SUMMARY_STORY_BUSY",
                "story has an active turn; summary deferred",
            )
        loaded = await self.service.load_view(scope)
        if not loaded.ok:
            return loaded
        view: StoryView = loaded.data["view"]
        summary = SummaryState.from_dict(view.summary)
        turn_count = int(view.meta.turn_count)
        if not force and turn_count - summary.last_summary_turn_count < self.interval_turns:
            return OperationResult(
                OperationStatus.SKIPPED,
                "SUMMARY_NOT_DUE",
                "summary interval has not been reached",
                data={"view": view, "summary": summary.to_dict()},
            )
        history = await self.service.store.read_history_since(
            scope,
            summary.last_history_offset,
            max_records=self.max_new_records,
        )
        if not history.ok:
            return await self._mark_stale(scope, "SUMMARY_HISTORY_UNAVAILABLE", history.message)
        records = history.data.get("records", [])
        next_offset = int(history.data.get("next_offset", summary.last_history_offset))
        if not records:
            return await self._mark_stale(scope, "SUMMARY_NO_NEW_HISTORY", "no new history records")
        if self.callback is None:
            return await self._mark_stale(scope, "SUMMARY_PROVIDER_UNAVAILABLE", "no summary provider configured")
        try:
            text = await asyncio.wait_for(
                self.callback(summary.text, records),
                timeout=self.timeout_seconds,
            )
        except Exception as exc:
            return await self._mark_stale(scope, "SUMMARY_CALL_FAILED", f"{type(exc).__name__}: {exc}")
        text = str(text or "").strip()
        if not text:
            return await self._mark_stale(scope, "SUMMARY_EMPTY", "summary provider returned empty text")
        # v1.2.4：统一两位主角称谓（苏知晚 / 伽伽），再做长度裁剪。
        text = normalize_summary_names(text)
        # Keep the summary an acceleration layer, not an unbounded transcript.
        text = text[:2000]
        if self.idle_check is not None and not self.idle_check(scope):
            # A new turn started while the provider was working.  Do not write
            # summary state under that turn; retain the old summary and let the
            # next successful commit schedule another attempt.
            return OperationResult(
                OperationStatus.SKIPPED,
                "SUMMARY_STORY_BUSY",
                "story became busy during summary; old summary retained",
            )
        updated = SummaryState(
            text=text,
            last_turn_id=view.state.last_turn_id,
            last_history_offset=next_offset,
            updated_at=utc_now(),
            stale=False,
            last_summary_turn_count=turn_count,
        )
        result = await self.service.set_summary(scope, updated)
        if result.ok:
            result.data["summary"] = updated.to_dict()
            result.data["history_offset"] = next_offset
        return result

    async def _mark_stale(self, scope: ExecutionContext, code: str, message: str) -> OperationResult:
        result = await self.service.mark_summary_stale(scope)
        if not result.ok:
            return result
        return OperationResult(
            OperationStatus.PENDING,
            code,
            message or "summary attempt failed; old summary retained",
            data={"stale": True},
        )

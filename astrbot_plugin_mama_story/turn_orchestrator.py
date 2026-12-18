"""Turn orchestration for Mama Story stage 2.

One canonical story_root has at most one in-flight turn.  The slot is
in-memory only; the durable pending_turn journal remains in StoryStore.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from pathlib import Path
from typing import Any

from .context_assembler import ContextAssembler
from .models import (
    ContextItem,
    ContextRequest,
    ExecutionContext,
    Mode,
    StoryState,
    StoryView,
    TurnHandle,
    TurnRecord,
    TurnStatus,
)
from .paths import canonical_path, utc_now
from .session_router import SessionRouter
from .status import OperationResult, OperationStatus
from .story_service import StoryService

EVENT_EXTRA_KEY = "mama_story_turn_handle"
RECENT_TURN_LIMIT = 12


def _fail(status: OperationStatus, code: str, message: str, *, data: dict[str, Any] | None = None) -> OperationResult:
    return OperationResult(status=status, code=code, message=message, data=data or {})


def _ok(data: dict[str, Any] | None = None, *, status=OperationStatus.OK, message: str = "") -> OperationResult:
    return OperationResult(status=status, code="", message=message, data=data or {})


class TurnOrchestrator:
    def __init__(
        self,
        service: StoryService,
        router: SessionRouter,
        assembler: ContextAssembler,
        *,
        summary_policy=None,
        deadline_seconds: float = 300.0,
        clock=time.monotonic,
    ) -> None:
        self.service = service
        self.router = router
        self.assembler = assembler
        self.summary_policy = summary_policy
        self.deadline_seconds = float(deadline_seconds)
        self.clock = clock
        self._slots: dict[Path, TurnHandle] = {}
        self._event_handles: dict[int, TurnHandle] = {}
        self._views: dict[str, StoryView] = {}
        self._slot_guard = asyncio.Lock()
        self._closed = False
        self._commit_tasks: set[asyncio.Task] = set()
        self._finalizer_tasks: set[asyncio.Task] = set()

    # ------------------------------------------------------------------
    # Event-level identity and slot helpers
    # ------------------------------------------------------------------
    def _event_id(self, event: Any, fallback: str | None = None) -> str:
        if fallback:
            return str(fallback)
        message_obj = getattr(event, "message_obj", None)
        message_id = getattr(message_obj, "message_id", None)
        if message_id is not None:
            return str(message_id)
        return f"event:{id(event)}"

    def _get_event_handle(self, event: Any) -> TurnHandle | None:
        getter = getattr(event, "get_extra", None)
        if callable(getter):
            try:
                handle = getter(EVENT_EXTRA_KEY)
                if isinstance(handle, TurnHandle):
                    return handle
            except Exception:
                pass
        return self._event_handles.get(self._event_id(event))

    def _set_event_handle(self, event: Any, handle: TurnHandle) -> None:
        self._event_handles[self._event_id(event)] = handle
        setter = getattr(event, "set_extra", None)
        if callable(setter):
            try:
                setter(EVENT_EXTRA_KEY, handle)
            except Exception:
                pass

    def _forget_handle(self, handle: TurnHandle) -> None:
        for key, value in list(self._event_handles.items()):
            if value is handle:
                self._event_handles.pop(key, None)

    def handle_for_event(self, event: Any) -> TurnHandle | None:
        return self._get_event_handle(event)

    def invalidate_story_views(self, story_root: Path | str) -> int:
        """Drop cached StoryView objects after a snapshot restore.

        The next request re-reads the new generation.  In-flight handles are
        not aborted here; their terminal handling remains the orchestrator's
        normal responsibility.
        """
        root = canonical_path(story_root)
        removed = 0
        for turn_id, view in list(self._views.items()):
            if canonical_path(view.story_root) == root:
                self._views.pop(turn_id, None)
                removed += 1
        return removed

    def is_story_idle(self, story_root: Path | str) -> bool:
        """True when no unexpired turn owns this canonical root."""
        root = canonical_path(story_root)
        handle = self._slots.get(root)
        if handle is None:
            return True
        # A durable commit is never "idle" merely because the LLM deadline
        # passed; summary/recovery must not race a COMMITTING owner.
        return handle.status != TurnStatus.COMMITTING and self._expired(handle)

    def _expired(self, handle: TurnHandle) -> bool:
        return float(handle.deadline) <= float(self.clock())

    def is_expired(self, handle: TurnHandle) -> bool:
        """Public, side-effect-free deadline check for the plugin adapter."""
        return self._expired(handle)

    def _release_slot_now(self, handle: TurnHandle) -> bool:
        """Identity-checked slot release with no await point.

        The in-memory slot map is only mutated by the event-loop thread.  A
        synchronous identity check is what prevents an old request from
        releasing a newer owner's slot during cancellation cleanup, where an
        async lock acquisition could be interrupted.
        """
        current = self._slots.get(handle.story_root)
        if current is handle and current.turn_id == handle.turn_id:
            self._slots.pop(handle.story_root, None)
            return True
        return False

    def _cleanup_begin_failure(self, handle: TurnHandle) -> None:
        """Remove only this request's in-memory resources after a failed begin."""
        handle.status = TurnStatus.ABORTED
        self._views.pop(handle.turn_id, None)
        self._forget_handle(handle)
        self._release_slot_now(handle)

    def expire_handle(self, handle: TurnHandle) -> bool:
        """Expire an ACTIVE handle without touching a newer slot owner."""
        if not isinstance(handle, TurnHandle) or not self._expired(handle):
            return False
        if handle.status != TurnStatus.ACTIVE:
            return False
        handle.status = TurnStatus.STALE
        self._views.pop(handle.turn_id, None)
        self._forget_handle(handle)
        self._release_slot_now(handle)
        return True

    async def _release_slot(self, handle: TurnHandle) -> None:
        async with self._slot_guard:
            self._release_slot_now(handle)

    async def _claim_slot(self, handle: TurnHandle) -> OperationResult | None:
        async with self._slot_guard:
            current = self._slots.get(handle.story_root)
            if current is not None:
                if current.status == TurnStatus.COMMITTING:
                    # A durable commit may outlive the LLM deadline.  Never
                    # steal its slot merely because the deadline passed.
                    return _fail(
                        OperationStatus.STORY_BUSY,
                        "STORY_BUSY",
                        "another turn is committing for this canonical story_root",
                        data={"owner_turn_id": current.turn_id, "deadline": current.deadline},
                    )
                if not self._expired(current):
                    return _fail(
                        OperationStatus.STORY_BUSY,
                        "STORY_BUSY",
                        "another turn is active for this canonical story_root",
                        data={"owner_turn_id": current.turn_id, "deadline": current.deadline},
                    )
                current.status = TurnStatus.STALE
                self._views.pop(current.turn_id, None)
                self._forget_handle(current)
                self._slots.pop(handle.story_root, None)
            self._slots[handle.story_root] = handle
        return None

    # ------------------------------------------------------------------
    # begin
    # ------------------------------------------------------------------
    async def begin(
        self,
        event: Any,
        scope: ExecutionContext,
        *,
        user_text: str = "",
        host_recent_contexts: list[dict[str, Any]] | None = None,
        host_context_available: bool | None = None,
        event_id: str | None = None,
    ) -> OperationResult:
        if self._closed:
            return _fail(OperationStatus.FAILED, "ORCHESTRATOR_CLOSED", "orchestrator is closed")
        if not isinstance(scope, ExecutionContext):
            return _fail(OperationStatus.INVALID_ARGUMENT, "ACTIVE_STORY_REQUIRED", "an ExecutionContext is required")
        event_id = self._event_id(event, event_id or scope.event_id)
        existing = self._get_event_handle(event)
        if existing is not None:
            if existing.story_root == canonical_path(scope.story_root):
                if existing.status == TurnStatus.ACTIVE and not self._expired(existing):
                    return OperationResult(
                        OperationStatus.OK,
                        "TURN_REUSED",
                        "event already has an active turn",
                        data={"handle": existing, "reused": True, "context": self._views.get(existing.turn_id) and existing.context_text},
                    )
                if existing.status == TurnStatus.COMMITTED:
                    return _fail(OperationStatus.ALREADY_SAVED, "TURN_ALREADY_COMMITTED", "event turn is already committed")
                if existing.status == TurnStatus.COMMITTING:
                    return _fail(OperationStatus.STALE_TURN, "TURN_COMMITTING", "event turn is committing")
                if self._expired(existing) or existing.status == TurnStatus.STALE:
                    if self._expired(existing):
                        self.expire_handle(existing)
                    else:
                        existing.status = TurnStatus.STALE
                    self._views.pop(existing.turn_id, None)
                    self._forget_handle(existing)
                    await self._release_slot(existing)
                else:
                    return _fail(OperationStatus.STALE_TURN, "TURN_NOT_ACTIVE", "event turn is not active")
            else:
                return _fail(OperationStatus.CONFLICT, "EVENT_SCOPE_CONFLICT", "same event resolved to another story root")

        # TEST fencing happens before claiming a slot or reading a story.
        if scope.mode == Mode.TEST:
            if self.router.current_test_workspace_version(scope.session_hash) != int(scope.test_workspace_version):
                return _fail(OperationStatus.STALE_WORKSPACE, "STALE_WORKSPACE", "test workspace version changed")

        placeholder = TurnHandle(
            turn_id="t_" + str(uuid.uuid4()),
            request_id=scope.request_id,
            event_id=event_id,
            session_hash=scope.session_hash,
            mode=scope.mode,
            story_id=scope.story_id,
            story_root=scope.story_root,
            generation="",
            revision=0,
            test_workspace_version=scope.test_workspace_version,
            deadline=self.clock() + self.deadline_seconds,
            status=TurnStatus.ACTIVE,
            user_text=str(user_text or ""),
        )
        delivered = False
        try:
            claimed = await self._claim_slot(placeholder)
            if claimed is not None:
                return claimed
            loaded = await self.service.load_view(scope)
            if not loaded.ok:
                return loaded
            view: StoryView = loaded.data["view"]
            if scope.mode == Mode.TEST and self.router.current_test_workspace_version(scope.session_hash) != int(scope.test_workspace_version):
                return _fail(OperationStatus.STALE_WORKSPACE, "STALE_WORKSPACE", "test workspace version changed during begin")
            prepared_contexts = list(host_recent_contexts or [])
            available = bool(prepared_contexts) if host_context_available is None else bool(host_context_available)
            request = ContextRequest(
                scope=scope,
                user_text=str(user_text or ""),
                story_view=view,
                recent_turns=list(view.recent_turns or []),
                host_recent_contexts=prepared_contexts,
                host_context_available=available,
            )
            assembled = self.assembler.assemble(request)
            placeholder.generation = view.generation
            placeholder.revision = view.revision
            placeholder.context_text = assembled.text
            placeholder.stable_context = str(getattr(assembled, "stable_text", "") or "")
            placeholder.dynamic_context = str(getattr(assembled, "dynamic_text", "") or "")
            self._views[placeholder.turn_id] = view
            self._set_event_handle(event, placeholder)
            delivered = True
            return OperationResult(
                OperationStatus.OK,
                "TURN_BEGUN",
                "turn claimed and context assembled",
                data={"handle": placeholder, "context": assembled, "reused": False},
            )
        except asyncio.CancelledError:
            # Preserve cancellation semantics, but never leave a claimed slot.
            raise
        except Exception as exc:
            return _fail(OperationStatus.FAILED, "BEGIN_FAILED", f"{type(exc).__name__}: {exc}")
        finally:
            if not delivered:
                self._cleanup_begin_failure(placeholder)

    def mark_context_injected(self, handle: TurnHandle) -> None:
        if handle.status == TurnStatus.ACTIVE:
            handle.context_injected = True

    # ------------------------------------------------------------------
    # commit / abort
    # ------------------------------------------------------------------
    async def commit(
        self,
        handle: TurnHandle,
        response_text: str,
        *,
        delivery_status: str = "unknown",
    ) -> OperationResult:
        if not isinstance(handle, TurnHandle):
            return _fail(OperationStatus.INVALID_ARGUMENT, "INVALID_HANDLE", "TurnHandle required")
        if handle.status == TurnStatus.COMMITTED:
            return OperationResult(OperationStatus.ALREADY_SAVED, "TURN_ALREADY_COMMITTED", "turn already committed", data={"turn_id": handle.turn_id})
        if handle.status in {TurnStatus.ABORTED, TurnStatus.STALE}:
            return _fail(OperationStatus.STALE_TURN, "STALE_TURN", "turn is not active")
        if handle.status == TurnStatus.COMMITTING:
            # Exactly one underlying commit_turn() task may exist per handle.
            # A duplicate commit must not create another task, write twice, or
            # release/clean resources still owned by the first commit.
            return OperationResult(
                OperationStatus.PENDING,
                "COMMIT_IN_PROGRESS",
                "turn commit already in progress",
                retryable=True,
                data={"turn_id": handle.turn_id, "status": handle.status.value},
            )
        if not str(response_text or "").strip():
            await self.abort(handle)
            return _fail(OperationStatus.INVALID_ARGUMENT, "EMPTY_RESPONSE", "empty final response is not committed")
        if self._expired(handle):
            handle.status = TurnStatus.STALE
            self._views.pop(handle.turn_id, None)
            self._forget_handle(handle)
            await self._release_slot(handle)
            return _fail(OperationStatus.STALE_TURN, "TURN_EXPIRED", "turn deadline expired")
        current = self._slots.get(handle.story_root)
        if current is not handle or current.turn_id != handle.turn_id:
            handle.status = TurnStatus.STALE
            self._views.pop(handle.turn_id, None)
            self._forget_handle(handle)
            return _fail(OperationStatus.STALE_TURN, "SLOT_NOT_OWNED", "turn no longer owns the canonical story slot")
        view = self._views.get(handle.turn_id)
        if view is None:
            handle.status = TurnStatus.STALE
            self._forget_handle(handle)
            await self._release_slot(handle)
            return _fail(OperationStatus.STALE_TURN, "VIEW_MISSING", "turn story view is missing")
        handle.status = TurnStatus.COMMITTING
        now = utc_now()
        user_record = TurnRecord(
            turn_id=handle.turn_id,
            request_id=handle.request_id,
            role="user",
            text=handle.user_text,
            created_at=now,
            source="normal",
            story_id=handle.story_id,
            delivery_status=delivery_status,
            response_status="received",
        )
        assistant_record = TurnRecord(
            turn_id=handle.turn_id,
            request_id=handle.request_id,
            role="assistant",
            text=str(response_text).strip(),
            created_at=now,
            source="normal",
            story_id=handle.story_id,
            delivery_status=delivery_status,
            response_status="received",
        )
        state_after = StoryState.from_dict(view.state.to_dict())
        recent = list(state_after.recent_turns)
        if handle.user_text.strip():
            recent.append(user_record.as_dict())
        recent.append(assistant_record.as_dict())
        state_after.recent_turns = recent[-RECENT_TURN_LIMIT:]
        state_after.revision = int(view.revision) + 1
        state_after.last_turn_id = handle.turn_id
        state_after.meta = dict(state_after.meta)
        state_after.meta["turn_count"] = int(state_after.meta.get("turn_count") or 0) + 1
        state_after.meta["updated_at"] = now

        def validate_locked(current_view: StoryView) -> OperationResult | None:
            if handle.status not in {TurnStatus.ACTIVE, TurnStatus.COMMITTING}:
                return _fail(OperationStatus.STALE_TURN, "TURN_NOT_ACTIVE", "turn is not active")
            if self._slots.get(handle.story_root) is not handle:
                return _fail(OperationStatus.STALE_TURN, "SLOT_NOT_OWNED", "turn no longer owns the canonical story slot")
            if current_view.generation != handle.generation:
                return _fail(OperationStatus.STALE_GENERATION, "STALE_GENERATION", "active generation changed")
            if current_view.meta.status.value == "ARCHIVED":
                return _fail(OperationStatus.STORY_NOT_WRITABLE, "STORY_ARCHIVED", "story is archived")
            if handle.mode == Mode.TEST and self.router.current_test_workspace_version(handle.session_hash) != int(handle.test_workspace_version):
                return _fail(OperationStatus.STALE_WORKSPACE, "STALE_WORKSPACE", "test workspace version changed")
            return None

        result = await self._commit_with_cancel_guard(handle, assistant_record, state_after, user_record, validate_locked)
        return self._finalize_commit_result(handle, result)

    async def _commit_with_cancel_guard(
        self,
        handle: TurnHandle,
        assistant_record: TurnRecord,
        state_after: StoryState,
        user_record: TurnRecord,
        validate_locked,
    ) -> OperationResult:
        """Run the durable commit separately from the caller's task.

        If the caller is cancelled while waiting for the story lock or while
        the journal is being written, ``asyncio.shield`` keeps the actual
        commit alive.  The finalizer observes its real result and releases the
        slot only after the commit has reached a terminal result.  This avoids
        turning a durable commit into an early ABORTED/STALE handle.
        """
        commit_task = asyncio.create_task(
            self.service.commit_turn(
                handle.scope,
                assistant_record,
                state_after,
                expected_revision=handle.revision,
                extra_turns=[user_record] if handle.user_text.strip() else None,
                precommit=validate_locked,
            )
        )
        self._commit_tasks.add(commit_task)
        commit_task.add_done_callback(self._commit_tasks.discard)
        try:
            return await asyncio.shield(commit_task)
        except asyncio.CancelledError:
            # Do not release COMMITTING's slot here.  The durable task owns
            # the story lock until it reaches a real result; a finalizer will
            # apply that result and release the slot afterwards.
            commit_task.add_done_callback(
                lambda done, h=handle: self._schedule_commit_finalizer(h, done)
            )
            raise

    def _schedule_commit_finalizer(self, handle: TurnHandle, task: asyncio.Task) -> None:
        """Keep the detached commit finalizer referenced until it finishes.

        If the loop is already closing, no finalizer can run; the durable
        pending journal remains the recovery source, and shutdown deliberately
        leaves the COMMITTING slot in place rather than fabricating an outcome.
        """
        try:
            finalizer = asyncio.create_task(self._finalize_commit_task(handle, task))
        except RuntimeError:
            return
        self._finalizer_tasks.add(finalizer)
        finalizer.add_done_callback(self._finalizer_tasks.discard)

    async def _finalize_commit_task(self, handle: TurnHandle, task: asyncio.Task) -> None:
        try:
            result = task.result()
        except asyncio.CancelledError:
            # The durable task itself was cancelled (for example event-loop
            # shutdown).  Leave pending journal/state recovery to StoryStore.
            return
        except Exception as exc:
            result = _fail(OperationStatus.FAILED, "COMMIT_FAILED", f"{type(exc).__name__}: {exc}")
        self._finalize_commit_result(handle, result)

    def _finalize_commit_result(self, handle: TurnHandle, result: OperationResult) -> OperationResult:
        # Terminal status is monotonic.  A late/duplicate/expired commit
        # result must never overwrite an already committed handle or clean up
        # resources now owned by another turn.
        if handle.status == TurnStatus.COMMITTED:
            return OperationResult(
                OperationStatus.ALREADY_SAVED,
                "TURN_ALREADY_COMMITTED",
                "turn already committed",
                data={"turn_id": handle.turn_id},
            )
        if handle.status in {TurnStatus.ABORTED, TurnStatus.STALE}:
            return result
        # Terminal cleanup is deliberately synchronous.  Once a durable result
        # exists, an outer cancellation must not interrupt the identity-checked
        # slot release and leave a completed turn owning the slot until its
        # deadline.  The in-memory maps are mutated only on the event-loop
        # thread, so no lock await is needed here.
        if result.ok:
            handle.status = TurnStatus.COMMITTED
            handle.committed_revision = int(result.data.get("revision", handle.revision + 1))
            self._release_slot_now(handle)
            self._views.pop(handle.turn_id, None)
            self._forget_handle(handle)
            if self.summary_policy is not None:
                self.summary_policy.schedule(handle.scope)
            return result
        if result.status == OperationStatus.PENDING:
            # The journal is durable and the next begin/read will recover it.
            # Release the slot so a later turn is not permanently BUSY, and
            # remove this turn's view just like every other terminal branch.
            self._release_slot_now(handle)
            self._views.pop(handle.turn_id, None)
            self._forget_handle(handle)
            return result
        if result.status in {
            OperationStatus.STALE_WORKSPACE,
            OperationStatus.STALE_GENERATION,
            OperationStatus.STALE_TURN,
        }:
            handle.status = TurnStatus.STALE
        else:
            handle.status = TurnStatus.ABORTED
        self._release_slot_now(handle)
        self._views.pop(handle.turn_id, None)
        self._forget_handle(handle)
        return result

    async def abort(self, handle: TurnHandle) -> OperationResult:
        if not isinstance(handle, TurnHandle):
            return _fail(OperationStatus.INVALID_ARGUMENT, "INVALID_HANDLE", "TurnHandle required")
        if handle.status == TurnStatus.COMMITTED:
            return OperationResult(OperationStatus.ALREADY_SAVED, "TURN_ALREADY_COMMITTED", "turn already committed")
        if handle.status == TurnStatus.COMMITTING:
            # A durable commit owns the slot and may be waiting on the story
            # lock or writing its journal.  Abort must be non-destructive:
            # do not change status, release the slot, clear the view/event
            # references, or cancel the commit task.
            return OperationResult(
                OperationStatus.PENDING,
                "TURN_COMMITTING",
                "turn is committing; abort deferred",
                retryable=True,
                data={"turn_id": handle.turn_id, "status": handle.status.value},
            )
        if handle.status in {TurnStatus.ABORTED, TurnStatus.STALE}:
            await self._release_slot(handle)
            self._forget_handle(handle)
            return _ok({"turn_id": handle.turn_id, "status": handle.status.value})
        handle.status = TurnStatus.ABORTED
        await self._release_slot(handle)
        self._views.pop(handle.turn_id, None)
        self._forget_handle(handle)
        return _ok({"turn_id": handle.turn_id, "status": handle.status.value})

    async def shutdown(self, *, timeout: float = 5.0) -> None:
        """Close the gate, abort LLM-only turns, then wait once for commits.

        ``timeout`` is a single total budget for every COMMITTING handle, not a
        per-handle budget.  ACTIVE handles are aborted first so they cannot
        keep a slot while a durable commit is being drained.  A COMMITTING
        handle that is still running at the deadline is left untouched: its
        slot must not be stolen and its journal must not be rewritten.
        """
        self._closed = True
        handles = list(self._slots.values())
        committing: list[TurnHandle] = []
        for handle in handles:
            if handle.status == TurnStatus.ACTIVE:
                await self.abort(handle)
            elif handle.status == TurnStatus.COMMITTING:
                committing.append(handle)
            elif handle.status in {TurnStatus.ABORTED, TurnStatus.STALE}:
                await self._release_slot(handle)
                self._views.pop(handle.turn_id, None)
                self._forget_handle(handle)

        if committing:
            deadline = self.clock() + max(0.0, float(timeout))
            while self.clock() < deadline and any(
                handle.status == TurnStatus.COMMITTING for handle in committing
            ):
                await asyncio.sleep(0.05)

        # A commit that finished during the drain owns the normal release
        # path.  Only clear bookkeeping here if the slot is still this handle;
        # an unfinished COMMITTING handle remains visible and untouched.
        for handle in committing:
            if handle.status in {TurnStatus.COMMITTED, TurnStatus.ABORTED, TurnStatus.STALE}:
                self._views.pop(handle.turn_id, None)
                self._forget_handle(handle)
                self._release_slot_now(handle)

        if self.summary_policy is not None:
            await self.summary_policy.shutdown()

    async def _wait_for_commit(self, handle: TurnHandle, *, timeout: float) -> None:
        deadline = self.clock() + float(timeout)
        while handle.status == TurnStatus.COMMITTING and self.clock() < deadline:
            await asyncio.sleep(0.05)
        # Timeout intentionally leaves the COMMITTING handle and its slot in
        # place.  StoryStore's pending_turn recovery is the durable fallback;
        # shutdown must not fabricate success or destroy the journal.

"""Story-facing domain service for Mama Story stage 1."""

from __future__ import annotations

from typing import Any
import uuid

from .models import (
    CandidateEvent,
    CandidateStatus,
    ConfirmedFact,
    ExecutionContext,
    LoreEntry,
    Mode,
    PlotState,
    StoryMeta,
    StoryState,
    StoryView,
    SummaryState,
    WorkspaceScope,
)
from .paths import utc_now, validate_script_id
from .session_router import SessionRouter
from .snapshot_manager import SnapshotManager
from .status import OperationResult, OperationStatus, StoreError
from .story_store import StoryStore, _validate_title


def _ok(data: dict[str, Any] | None = None, *, status=OperationStatus.OK, message="") -> OperationResult:
    return OperationResult(status=status, message=message, data=data or {})


def _fail(status: OperationStatus, code: str, message: str) -> OperationResult:
    return OperationResult(status=status, code=code, message=message)


class StoryService:
    def __init__(self, store: StoryStore, router: SessionRouter) -> None:
        self.store = store
        self.router = router
        self.snapshots = SnapshotManager(store)
        self._view_cache_invalidator = None
        self.script_verifier = None

    def set_script_verifier(self, callback) -> None:
        """Inject a read-only script identity verifier without a reverse import."""
        self.script_verifier = callback

    def set_view_cache_invalidator(self, callback) -> None:
        """Let the adapter clear per-story in-memory views after restore."""
        self._view_cache_invalidator = callback

    def _workspace(self, scope: ExecutionContext | WorkspaceScope) -> WorkspaceScope:
        if isinstance(scope, WorkspaceScope):
            return scope
        return WorkspaceScope(
            session_hash=scope.session_hash,
            mode=scope.mode,
            root=(
                self.store.layout.prod_stories_root(scope.session_hash)
                if scope.mode == Mode.PROD
                else self.store.layout.test_stories_root(scope.session_hash)
            ),
        )

    def _require_active(self, scope: ExecutionContext, story_id: str | None = None) -> OperationResult | None:
        if story_id is not None and story_id != scope.story_id:
            return _fail(OperationStatus.CONFLICT, "STORY_SCOPE_MISMATCH", "switch to the target story before modifying it")
        return None

    async def create_story(
        self,
        scope: ExecutionContext | WorkspaceScope,
        title: str,
        *,
        switch: bool = False,
        story_id: str | None = None,
        script_id: str | None = None,
    ) -> OperationResult:
        try:
            title = _validate_title(title)
            script = validate_script_id(script_id) if script_id else ""
            checked = None
            if script:
                checked = self.verify_script(script)
                if not checked.ok:
                    return checked
            workspace = self._workspace(scope)
            created = await self.store.create_story(workspace, title, story_id=story_id, script_id=script or None)
            if not created.ok:
                return created
            if script and checked is not None:
                created.data["script_id"] = script
                created.data["script_revision"] = int(checked.data.get("revision") or 0)
                created.data["script_content_hash"] = str(checked.data.get("content_hash") or "")
            sid = created.data["story"]["story_id"]
            if switch:
                switched = await self.router.switch_story(scope, sid)
                if not switched.ok:
                    created.data["switch_error"] = switched.as_dict()
                    created.message = "story created, but switching failed"
                    return created
                created.data["switched"] = True
            return created
        except ValueError as exc:
            return _fail(OperationStatus.INVALID_ARGUMENT, "INVALID_ARGUMENT", str(exc))
        except Exception as exc:
            return _fail(OperationStatus.FAILED, "CREATE_FAILED", str(exc))

    async def list_stories(self, scope: ExecutionContext | WorkspaceScope) -> OperationResult:
        try:
            workspace = self._workspace(scope)
            return await self.store.list_stories(workspace)
        except Exception as exc:
            return _fail(OperationStatus.FAILED, "LIST_FAILED", str(exc))

    def verify_script(self, script_id: str) -> OperationResult:
        try:
            script = validate_script_id(script_id)
        except ValueError as exc:
            return _fail(OperationStatus.INVALID_ARGUMENT, "INVALID_SCRIPT_ID", str(exc))
        if self.script_verifier is None:
            return _fail(
                OperationStatus.UNAVAILABLE,
                "SCRIPT_VERIFIER_UNAVAILABLE",
                "stage rule verifier is not configured",
            )
        try:
            checked = self.script_verifier(script)
        except Exception as exc:
            return _fail(OperationStatus.FAILED, "SCRIPT_VERIFY_FAILED", str(exc))
        status = str(getattr(checked, "status", "") or "")
        identity_state = str(getattr(checked, "identity_state", "") or "")
        identity_source = str(getattr(checked, "identity_source", "") or "")
        identity_detail = str(getattr(checked, "identity_detail", "") or "")
        metadata = {
            "script_title": str(getattr(checked, "script_title", "") or ""),
            "revision": int(getattr(checked, "revision", 0) or 0),
            "content_hash": str(getattr(checked, "content_hash", "") or ""),
            "status": str(getattr(checked, "script_status", "") or ""),
        }
        if status != "OK":
            return OperationResult(
                status=OperationStatus.INVALID_ARGUMENT,
                code=str(getattr(checked, "reason", "") or "SCRIPT_ID_INVALID"),
                message=f"script identity is not usable: {script}",
                data={
                    "identity_state": identity_state or "UNAVAILABLE",
                    "identity_source": identity_source,
                    "identity_detail": identity_detail,
                    **metadata,
                },
            )
        return _ok(
            {
                "script_id": script,
                "identity_state": identity_state or "OK",
                "identity_source": identity_source,
                "identity_detail": identity_detail,
                **metadata,
            }
        )

    async def bind_script(
        self,
        scope: ExecutionContext | WorkspaceScope,
        script_id: str,
        *,
        story_id: str | None = None,
    ) -> OperationResult:
        try:
            script = validate_script_id(script_id)
            target = (
                self.router.context_for_story(scope, story_id)
                if story_id
                else scope
            )
            if not isinstance(target, ExecutionContext):
                return _fail(OperationStatus.INVALID_ARGUMENT, "ACTIVE_STORY_REQUIRED", "an active story is required")
            checked = self.verify_script(script)
            if not checked.ok:
                return checked
            previous = ""

            def mutate(state: StoryState) -> None:
                nonlocal previous
                previous = str((state.meta or {}).get("script_id") or "")
                state.meta = dict(state.meta)
                state.meta["script_id"] = script

            result = await self._mutate_state(target, mutate)
            if result.ok:
                result.data["script_id"] = script
                result.data["previous_script_id"] = previous
                result.data["story_id"] = target.story_id
                result.data["revision"] = int(checked.data.get("revision") or 0)
                result.data["content_hash"] = str(checked.data.get("content_hash") or "")
            return result
        except ValueError as exc:
            return _fail(OperationStatus.INVALID_ARGUMENT, "INVALID_SCRIPT_ID", str(exc))
        except StoreError as exc:
            return _fail(exc.status or OperationStatus.FAILED, exc.code, exc.message)
        except Exception as exc:
            return _fail(OperationStatus.FAILED, "BIND_SCRIPT_FAILED", str(exc))

    async def script_status(
        self,
        scope: ExecutionContext | WorkspaceScope,
        *,
        story_id: str | None = None,
    ) -> OperationResult:
        try:
            target = (
                self.router.context_for_story(scope, story_id)
                if story_id
                else scope
            )
            if not isinstance(target, ExecutionContext):
                return _fail(OperationStatus.INVALID_ARGUMENT, "ACTIVE_STORY_REQUIRED", "an active story is required")
            loaded = await self.load_view(target)
            if not loaded.ok:
                return loaded
            view: StoryView = loaded.data["view"]
            script = str((view.state.meta or {}).get("script_id") or "")
            checked = self.verify_script(script) if script else None
            checked_data = checked.data if checked is not None else {}
            return _ok(
                {
                    "story_id": target.story_id,
                    "script_id": script,
                    "bound": bool(script),
                    "title": str(checked_data.get("script_title") or ""),
                    "revision": int(checked_data.get("revision") or 0),
                    "content_hash": str(checked_data.get("content_hash") or ""),
                    "status": str(checked_data.get("status") or ""),
                    "rule_status": "OK" if checked and checked.ok else "UNAVAILABLE",
                    "rule_reason": "" if checked and checked.ok else (
                        checked.code if checked is not None else "SCRIPT_ID_MISSING"
                    ),
                    "identity_state": (
                        str(checked_data.get("identity_state") or "")
                        or ("OK" if checked and checked.ok else "UNAVAILABLE")
                    ),
                    "identity_source": str(checked_data.get("identity_source") or "none"),
                    "identity_detail": str(
                        checked_data.get("identity_detail")
                        or (
                            ""
                            if checked and checked.ok
                            else (
                                str(checked.code or "SCRIPT_ID_MISSING")
                                if checked is not None
                                else "SCRIPT_ID_MISSING"
                            )
                        )
                    ),
                }
            )
        except ValueError as exc:
            return _fail(OperationStatus.INVALID_ARGUMENT, "INVALID_SCRIPT_ID", str(exc))
        except Exception as exc:
            return _fail(OperationStatus.FAILED, "SCRIPT_STATUS_FAILED", str(exc))

    async def load_view(self, scope: ExecutionContext) -> OperationResult:
        """The only public story read entry: recovery happens before reading."""
        if not isinstance(scope, ExecutionContext):
            return _fail(OperationStatus.INVALID_ARGUMENT, "ACTIVE_STORY_REQUIRED", "an active story scope is required")
        return await self.store.read_view(scope)

    async def view_story(
        self,
        scope: ExecutionContext | WorkspaceScope,
        story_id: str | None = None,
    ) -> OperationResult:
        try:
            if story_id is None:
                if not isinstance(scope, ExecutionContext):
                    return _fail(OperationStatus.NOT_FOUND, "NO_ACTIVE_STORY", "no active story")
                return await self.load_view(scope)
            target = self.router.context_for_story(scope, story_id)
            return await self.load_view(target)
        except ValueError as exc:
            return _fail(OperationStatus.INVALID_ARGUMENT, "INVALID_STORY_ID", str(exc))
        except StoreError as exc:
            return _fail(exc.status or OperationStatus.FAILED, exc.code, exc.message)
        except Exception as exc:
            return _fail(OperationStatus.FAILED, "VIEW_FAILED", str(exc))

    async def rename_story(
        self,
        scope: ExecutionContext,
        title: str,
        *,
        story_id: str | None = None,
    ) -> OperationResult:
        blocked = self._require_active(scope, story_id)
        if blocked is not None:
            return blocked
        try:
            title = _validate_title(title)
            listed = await self.store.list_stories(self._workspace(scope))
            if listed.ok:
                for item in listed.data.get("stories", []):
                    if item["title"] == title and item["story_id"] != scope.story_id:
                        return _fail(OperationStatus.CONFLICT, "TITLE_CONFLICT", "another story already uses this title")
            return await self.store.rename_story(scope, title)
        except ValueError as exc:
            return _fail(OperationStatus.INVALID_ARGUMENT, "INVALID_TITLE", str(exc))
        except Exception as exc:
            return _fail(OperationStatus.FAILED, "RENAME_FAILED", str(exc))

    async def archive_story(
        self,
        scope: ExecutionContext,
        *,
        story_id: str | None = None,
    ) -> OperationResult:
        blocked = self._require_active(scope, story_id)
        if blocked is not None:
            return blocked
        try:
            return await self.store.archive_story(scope)
        except Exception as exc:
            return _fail(OperationStatus.FAILED, "ARCHIVE_FAILED", str(exc))

    async def restore_archived_story(
        self,
        scope: ExecutionContext,
        *,
        story_id: str | None = None,
    ) -> OperationResult:
        try:
            target = scope if story_id is None else self.router.context_for_story(scope, story_id)
            return await self.store.restore_archived(target)
        except ValueError as exc:
            return _fail(OperationStatus.INVALID_ARGUMENT, "INVALID_STORY_ID", str(exc))
        except Exception as exc:
            return _fail(OperationStatus.FAILED, "ARCHIVE_RESTORE_FAILED", str(exc))

    async def create_snapshot(self, scope: ExecutionContext, label: str = "") -> OperationResult:
        try:
            return await self.snapshots.create(scope, label)
        except Exception as exc:
            return _fail(OperationStatus.FAILED, "SNAPSHOT_FAILED", str(exc))

    async def list_snapshots(self, scope: ExecutionContext) -> OperationResult:
        return await self.snapshots.list(scope)

    async def validate_snapshot(self, scope: ExecutionContext, snapshot_id: str) -> OperationResult:
        return await self.snapshots.validate(scope, snapshot_id)

    async def restore_snapshot(
        self,
        scope: ExecutionContext,
        snapshot_id: str,
        *,
        confirmed: bool = False,
    ) -> OperationResult:
        result = await self.snapshots.restore(scope, snapshot_id, confirmed=confirmed)
        if result.status in {OperationStatus.OK, OperationStatus.PENDING}:
            callback = self._view_cache_invalidator
            if callback is not None:
                try:
                    callback(scope.story_root)
                except Exception:
                    # A cache invalidation failure must not turn a committed
                    # pointer switch into a false restore failure.
                    pass
        return result

    async def current_meta(self, scope: ExecutionContext) -> OperationResult:
        result = await self.load_view(scope)
        if not result.ok:
            return result
        view: StoryView = result.data["view"]
        return _ok({"story": view.meta.as_dict(), "generation": view.generation, "revision": view.revision})

    async def list_titles(self, scope: ExecutionContext | WorkspaceScope) -> list[StoryMeta]:
        result = await self.list_stories(scope)
        if not result.ok:
            return []
        return [StoryMeta(**item) for item in result.data.get("stories", [])]

    async def ensure_session(self, unified_msg_origin: str) -> OperationResult:
        try:
            binding = await self.router.get_binding(unified_msg_origin)
            return _ok({"binding": binding.to_dict()})
        except Exception as exc:
            return _fail(OperationStatus.FAILED, "SESSION_FAILED", str(exc))

    async def commit_turn(self, scope: ExecutionContext, turn, state_after, **kwargs) -> OperationResult:
        """The only public turn-write path; StoryStore owns the journal."""
        return await self.store.commit_turn(scope, turn, state_after, **kwargs)

    # ------------------------------------------------------------------
    # Stage 2 domain state.  All mutators read through load_view() and
    # write back through StoryStore.update_state() under the story lock.
    # ------------------------------------------------------------------
    async def _mutate_state(self, scope: ExecutionContext, mutator) -> OperationResult:
        loaded = await self.load_view(scope)
        if not loaded.ok:
            return loaded
        view: StoryView = loaded.data["view"]
        state = StoryState.from_dict(view.state.to_dict())
        try:
            result = mutator(state)
        except ValueError as exc:
            return _fail(OperationStatus.INVALID_ARGUMENT, "INVALID_DOMAIN_DATA", str(exc))
        if result is not None:
            return result
        state.revision = int(view.revision) + 1
        state.meta = dict(state.meta)
        state.meta["updated_at"] = utc_now()
        return await self.store.update_state(scope, state, expected_revision=view.revision)

    async def update_plot(self, scope: ExecutionContext, patch: dict[str, Any]) -> OperationResult:
        if not isinstance(patch, dict):
            return _fail(OperationStatus.INVALID_ARGUMENT, "INVALID_PLOT_PATCH", "plot patch must be an object")
        allowed = {
            "scene": str,
            "phase": str,
            "location": str,
            "open_threads": list,
            "pending_confirmations": list,
            "ongoing_events": list,
        }
        unknown = set(patch) - set(allowed)
        if unknown:
            return _fail(OperationStatus.INVALID_ARGUMENT, "UNKNOWN_PLOT_FIELD", f"unknown plot fields: {sorted(unknown)}")
        if not patch:
            loaded = await self.load_view(scope)
            if not loaded.ok:
                return loaded
            return _ok(
                {"plot": PlotState.from_dict(loaded.data["view"].plot).to_dict()},
                status=OperationStatus.SKIPPED,
            )

        def mutate(state: StoryState) -> None:
            plot = PlotState.from_dict(state.plot)
            for key, value in patch.items():
                if allowed[key] is str:
                    if not isinstance(value, str):
                        raise ValueError(f"{key} must be a string")
                    setattr(plot, key, value)
                else:
                    if not isinstance(value, list):
                        raise ValueError(f"{key} must be a list")
                    setattr(plot, key, [str(x) for x in value])
            state.plot = plot.to_dict()

        result = await self._mutate_state(scope, mutate)
        if result.ok:
            result.data["plot"] = result.data.get("state", {}).get("plot", {})
        return result

    async def add_fact(self, scope: ExecutionContext, fact: ConfirmedFact | dict[str, Any]) -> OperationResult:
        try:
            entry = fact if isinstance(fact, ConfirmedFact) else ConfirmedFact.from_dict(fact)
            if not entry.fact_id:
                entry.fact_id = f"f_{uuid.uuid4().hex}"
            if not entry.text.strip():
                raise ValueError("fact text must not be empty")
            if not entry.source_turn_id:
                raise ValueError("confirmed fact requires source_turn_id")
            if not entry.confirmed_by:
                raise ValueError("confirmed fact requires confirmed_by")
            entry.confirmed_at = entry.confirmed_at or utc_now()
        except ValueError as exc:
            return _fail(OperationStatus.INVALID_ARGUMENT, "INVALID_FACT", str(exc))

        def mutate(state: StoryState) -> OperationResult | None:
            existing = next((x for x in state.facts if x.get("fact_id") == entry.fact_id), None)
            if existing is not None:
                if existing == entry.to_dict():
                    return _ok({"fact": existing}, status=OperationStatus.ALREADY_SAVED)
                return _fail(OperationStatus.CONFLICT, "FACT_ID_CONFLICT", "fact_id already exists")
            state.facts.append(entry.to_dict())

        result = await self._mutate_state(scope, mutate)
        if result.ok:
            result.data.setdefault("fact", entry.to_dict())
        return result

    async def find_confirmed_fact(self, scope: ExecutionContext, fact_id: str) -> OperationResult:
        loaded = await self.load_view(scope)
        if not loaded.ok:
            return loaded
        target = str(fact_id or "").strip()
        if not target:
            return _fail(OperationStatus.INVALID_ARGUMENT, "FACT_ID_REQUIRED", "fact_id is required")
        for raw in loaded.data["view"].facts:
            if str(raw.get("fact_id") or "") == target:
                return _ok({"fact": raw})
        return _fail(OperationStatus.NOT_FOUND, "FACT_NOT_FOUND", "confirmed fact not found")

    async def add_candidate(self, scope: ExecutionContext, candidate: CandidateEvent | dict[str, Any]) -> OperationResult:
        try:
            entry = candidate if isinstance(candidate, CandidateEvent) else CandidateEvent.from_dict(candidate)
            if not entry.candidate_id:
                entry.candidate_id = f"c_{uuid.uuid4().hex}"
            if not entry.title.strip():
                raise ValueError("candidate title must not be empty")
            if not entry.source_turn_id:
                raise ValueError("candidate requires source_turn_id")
            entry.status = CandidateStatus.PENDING
        except ValueError as exc:
            return _fail(OperationStatus.INVALID_ARGUMENT, "INVALID_CANDIDATE", str(exc))

        def mutate(state: StoryState) -> OperationResult | None:
            if any(x.get("candidate_id") == entry.candidate_id for x in state.candidates):
                return _fail(OperationStatus.CONFLICT, "CANDIDATE_ID_CONFLICT", "candidate_id already exists")
            state.candidates.append(entry.to_dict())

        return await self._mutate_state(scope, mutate)

    async def confirm_candidate(self, scope: ExecutionContext, candidate_id: str, *, confirmed_by: str) -> OperationResult:
        if not str(candidate_id or "").strip():
            return _fail(OperationStatus.INVALID_ARGUMENT, "CANDIDATE_ID_REQUIRED", "candidate_id is required")
        if not str(confirmed_by or "").strip():
            return _fail(OperationStatus.INVALID_ARGUMENT, "CONFIRMATION_SOURCE_REQUIRED", "confirmed_by is required")

        def mutate(state: StoryState) -> OperationResult | None:
            candidate = next((x for x in state.candidates if x.get("candidate_id") == candidate_id), None)
            if candidate is None:
                return _fail(OperationStatus.NOT_FOUND, "CANDIDATE_NOT_FOUND", "candidate not found")
            status = CandidateStatus(candidate.get("status", CandidateStatus.PENDING.value))
            if status == CandidateStatus.DISCARDED:
                return _fail(OperationStatus.CONFLICT, "CANDIDATE_DISCARDED", "discarded candidate cannot be confirmed")
            fact_id = f"f_candidate_{candidate_id}"
            fact = {
                "fact_id": fact_id,
                "type": "candidate_confirmed",
                "text": str(candidate.get("description") or candidate.get("title") or ""),
                "participants": [],
                "source_turn_id": str(candidate.get("source_turn_id") or ""),
                "confirmed_by": str(confirmed_by),
                "confirmed_at": utc_now(),
            }
            existing = next((x for x in state.facts if x.get("fact_id") == fact_id), None)
            if status == CandidateStatus.CONFIRMED:
                if existing is not None:
                    return _ok({"candidate": candidate, "fact": existing}, status=OperationStatus.ALREADY_SAVED)
                return _fail(OperationStatus.REPAIR_REQUIRED, "CANDIDATE_FACT_MISSING", "candidate is confirmed but fact is missing")
            if existing is not None:
                return _fail(OperationStatus.CONFLICT, "CANDIDATE_FACT_CONFLICT", "fact already exists without confirmed candidate")
            candidate["status"] = CandidateStatus.CONFIRMED.value
            state.facts.append(fact)
            # The mutation must be written by _mutate_state; returning a result
            # here would be interpreted as an early no-write outcome.
            return None

        result = await self._mutate_state(scope, mutate)
        if result.ok and result.status == OperationStatus.OK:
            view = await self.load_view(scope)
            if view.ok:
                candidate = next((x for x in view.data["view"].candidates if x.get("candidate_id") == candidate_id), None)
                fact = next((x for x in view.data["view"].facts if x.get("fact_id") == f"f_candidate_{candidate_id}"), None)
                result.data.update({"candidate": candidate, "fact": fact})
        return result

    async def discard_candidate(self, scope: ExecutionContext, candidate_id: str) -> OperationResult:
        def mutate(state: StoryState) -> OperationResult | None:
            candidate = next((x for x in state.candidates if x.get("candidate_id") == candidate_id), None)
            if candidate is None:
                return _fail(OperationStatus.NOT_FOUND, "CANDIDATE_NOT_FOUND", "candidate not found")
            status = CandidateStatus(candidate.get("status", CandidateStatus.PENDING.value))
            if status == CandidateStatus.DISCARDED:
                return _ok({"candidate": candidate}, status=OperationStatus.ALREADY_SAVED)
            if status == CandidateStatus.CONFIRMED:
                return _fail(OperationStatus.CONFLICT, "CANDIDATE_CONFIRMED", "confirmed candidate cannot be discarded")
            candidate["status"] = CandidateStatus.DISCARDED.value
            return None

        result = await self._mutate_state(scope, mutate)
        if result.ok and result.status == OperationStatus.OK:
            view = await self.load_view(scope)
            if view.ok:
                candidate = next((x for x in view.data["view"].candidates if x.get("candidate_id") == candidate_id), None)
                result.data["candidate"] = candidate
        return result

    async def upsert_lore(self, scope: ExecutionContext, entry: LoreEntry | dict[str, Any]) -> OperationResult:
        try:
            lore = entry if isinstance(entry, LoreEntry) else LoreEntry.from_dict(entry)
            if not lore.lore_id:
                lore.lore_id = f"l_{uuid.uuid4().hex}"
            if not lore.entity_name.strip():
                raise ValueError("lore entity_name must not be empty")
        except ValueError as exc:
            return _fail(OperationStatus.INVALID_ARGUMENT, "INVALID_LORE", str(exc))

        def mutate(state: StoryState) -> None:
            for index, existing in enumerate(state.lore):
                if existing.get("lore_id") == lore.lore_id:
                    state.lore[index] = lore.to_dict()
                    return
            state.lore.append(lore.to_dict())

        result = await self._mutate_state(scope, mutate)
        if result.ok:
            result.data["lore"] = lore.to_dict()
        return result

    async def search_lore(self, scope: ExecutionContext, query: str = "") -> OperationResult:
        loaded = await self.load_view(scope)
        if not loaded.ok:
            return loaded
        needle = str(query or "").strip().lower()
        entries = []
        for raw in loaded.data["view"].lore:
            entry = LoreEntry.from_dict(raw)
            haystack = "\n".join([entry.lore_id, entry.category, entry.entity_name, *entry.aliases, *entry.tags, entry.content]).lower()
            if not needle or needle in haystack:
                entries.append(entry.to_dict())
        return _ok({"lore": entries})

    async def set_summary(self, scope: ExecutionContext, summary: SummaryState | dict[str, Any]) -> OperationResult:
        try:
            value = summary if isinstance(summary, SummaryState) else SummaryState.from_dict(summary)
        except (TypeError, ValueError) as exc:
            return _fail(OperationStatus.INVALID_ARGUMENT, "INVALID_SUMMARY", str(exc))
        if value.last_history_offset < 0:
            return _fail(OperationStatus.INVALID_ARGUMENT, "INVALID_SUMMARY_OFFSET", "history offset cannot be negative")

        def mutate(state: StoryState) -> None:
            state.summary = value.to_dict()

        result = await self._mutate_state(scope, mutate)
        if result.ok:
            result.data["summary"] = value.to_dict()
        return result

    async def mark_summary_stale(self, scope: ExecutionContext) -> OperationResult:
        loaded = await self.load_view(scope)
        if not loaded.ok:
            return loaded
        summary = SummaryState.from_dict(loaded.data["view"].summary)
        summary.stale = True
        # The attempt count throttles the next automatic attempt; it does not
        # claim that the old summary covers the newer turns.
        summary.last_summary_turn_count = int(loaded.data["view"].meta.turn_count)
        return await self.set_summary(scope, summary)


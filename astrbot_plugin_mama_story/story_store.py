"""File-based story store for Mama Story M2-T005 stage 1.

This module owns story paths, atomic state/pointer files, generation
selection, pending-turn recovery and per-canonical-root locks.  It deliberately
does not implement TurnOrchestrator, context assembly, LLM calls or snapshots
restore; those belong to later stages.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import uuid
from pathlib import Path
from typing import Any, Callable

from .atomic import (
    atomic_write_json,
    atomic_write_text,
    backup_corrupt_file,
    fsync_file,
    read_json,
    read_json_or_none,
)
from .locks import RootLockManager
from .models import (
    ActivePointer,
    ExecutionContext,
    Mode,
    SnapshotManifest,
    StoryMeta,
    StoryState,
    StoryStatus,
    StoryView,
    TurnCommitJournal,
    TurnPhase,
    TurnRecord,
    WorkspaceScope,
)
from .paths import (
    StorageLayout,
    canonical_path,
    is_within,
    utc_now,
    validate_generation,
    validate_script_id,
    validate_story_id,
)
from .status import (
    CorruptDataError,
    InvalidPathError,
    OperationResult,
    OperationStatus,
    StoreError,
)

MAX_TITLE_LENGTH = 80
RECENT_TURN_LIMIT = 12


def _ok(data: dict[str, Any] | None = None, *, status=OperationStatus.OK, message="") -> OperationResult:
    return OperationResult(status=status, message=message, data=data or {})


def _fail(status: OperationStatus, code: str, message: str, *, data: dict[str, Any] | None = None) -> OperationResult:
    return OperationResult(status=status, code=code, message=message, data=data or {})


def _validate_title(title: str) -> str:
    value = str(title or "").strip()
    if not value:
        raise ValueError("title must not be empty")
    if len(value) > MAX_TITLE_LENGTH:
        raise ValueError(f"title must be at most {MAX_TITLE_LENGTH} characters")
    if any(ord(ch) < 0x20 for ch in value):
        raise ValueError("title must not contain control characters")
    return value


def _history_record(turn: TurnRecord) -> dict[str, Any]:
    record = turn.as_dict()
    record.setdefault("story_id", turn.story_id)
    return record


def _is_reparse_link(path: Path) -> bool:
    """Return True for symlinks and Windows junctions/reparse points."""
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    if callable(is_junction):
        try:
            return bool(is_junction())
        except OSError:
            return True
    return False


def secure_snapshot_root(story_root: Path | str) -> Path:
    """Return the canonical snapshot directory only when it is safely inside.

    The raw path is inspected before canonicalisation so a symlinked
    ``story_root/snapshots`` is not mistaken for its external target.  The
    caller must hold the story lock for this check to be effective against
    cooperating writers; a local attacker can still race the final filesystem
    operation (check-then-act), which is documented as a residual limitation.
    """
    raw_root = Path(os.path.abspath(os.fspath(story_root)))
    raw_snapshots = raw_root / "snapshots"
    if _is_reparse_link(raw_root):
        raise CorruptDataError(
            "SNAPSHOT_ROOT_UNSAFE",
            f"story root must not be a symlink or junction: {raw_root}",
        )
    if _is_reparse_link(raw_snapshots):
        raise CorruptDataError(
            "SNAPSHOT_ROOT_UNSAFE",
            f"snapshot root must not be a symlink or junction: {raw_snapshots}",
        )
    resolved_root = canonical_path(raw_root)
    resolved_snapshots = canonical_path(raw_snapshots)
    if not is_within(resolved_snapshots, resolved_root):
        raise CorruptDataError(
            "SNAPSHOT_ROOT_UNSAFE",
            f"snapshot root escapes story root: {raw_snapshots}",
        )
    if resolved_root == resolved_snapshots:
        raise CorruptDataError(
            "SNAPSHOT_ROOT_UNSAFE",
            f"snapshot root must be a child of story root: {raw_snapshots}",
        )
    return resolved_snapshots


class StoryStore:
    def __init__(self, layout: StorageLayout, *, lock_manager: RootLockManager | None = None) -> None:
        self.layout = layout
        self.locks = lock_manager or RootLockManager()

    async def initialize(self) -> OperationResult:
        try:
            self.layout.ensure_base_dirs()
            return _ok({"data_root": str(self.layout.data_root)})
        except Exception as exc:
            return _fail(OperationStatus.FAILED, "INIT_FAILED", str(exc))

    # ------------------------------------------------------------------
    # Identity / workspace helpers
    # ------------------------------------------------------------------
    def _workspace_root(self, scope: WorkspaceScope | ExecutionContext) -> Path:
        if isinstance(scope, WorkspaceScope):
            root = canonical_path(scope.root)
            expected = (
                self.layout.prod_stories_root(scope.session_hash)
                if scope.mode == Mode.PROD
                else self.layout.test_stories_root(scope.session_hash)
            )
            if root != canonical_path(expected):
                raise InvalidPathError("workspace root does not match scope")
            return root
        if isinstance(scope, ExecutionContext):
            return self.layout.validate_story_root(
                scope.mode.value, scope.session_hash, scope.story_id, scope.story_root
            )
        raise TypeError("scope must be WorkspaceScope or ExecutionContext")

    def _story_root(self, scope: ExecutionContext) -> Path:
        return self.layout.validate_story_root(
            scope.mode.value, scope.session_hash, scope.story_id, scope.story_root
        )

    def _story_dir(self, root: Path | str, story_id: str) -> Path:
        story_id = validate_story_id(story_id)
        candidate = canonical_path(Path(root) / story_id)
        if not is_within(candidate, root):
            raise InvalidPathError("story path escapes workspace root")
        return candidate

    def _generation_dir(self, story_root: Path, generation: str) -> Path:
        generation = validate_generation(generation)
        candidate = canonical_path(story_root / "generations" / generation)
        if not is_within(candidate, story_root / "generations"):
            raise InvalidPathError("generation escapes story root")
        return candidate

    # ------------------------------------------------------------------
    # Creation
    # ------------------------------------------------------------------
    async def create_story(
        self,
        scope: WorkspaceScope,
        title: str,
        *,
        story_id: str | None = None,
        script_id: str | None = None,
    ) -> OperationResult:
        try:
            title = _validate_title(title)
            script = validate_script_id(script_id) if script_id else ""
            parent = self._workspace_root(scope)
            # The workspace root belongs to exactly one identity.  There is no
            # shared PROD root any more, so both modes create only their own
            # partition, lazily, on the first story of that identity.
            parent.mkdir(parents=True, exist_ok=True)
            if not parent.exists():
                raise StoreError("WORKSPACE_MISSING", f"workspace root is missing: {parent}")
            sid = validate_story_id(story_id) if story_id else "story_" + utc_now()[:10].replace("-", "") + "_" + uuid.uuid4().hex[:8]
            target = self._story_dir(parent, sid)
            if target.exists():
                return _fail(OperationStatus.CONFLICT, "STORY_EXISTS", f"story already exists: {sid}")
            tmp = parent / f".tmp_{uuid.uuid4().hex[:8]}"
            if tmp.exists():
                shutil.rmtree(tmp, ignore_errors=True)
            tmp.mkdir(parents=True, exist_ok=False)
            try:
                generation = "g-000001"
                gen_dir = tmp / "generations" / generation
                gen_dir.mkdir(parents=True, exist_ok=False)
                (tmp / "snapshots").mkdir(parents=True, exist_ok=False)
                state = StoryState.new(sid, title)
                if script:
                    state.meta = dict(state.meta)
                    state.meta["script_id"] = script
                atomic_write_json(gen_dir / "state.json", state.to_dict(), create_parent=False)
                (gen_dir / "history.jsonl").write_bytes(b"")
                pointer = ActivePointer(
                    schema_version=1,
                    story_id=sid,
                    generation=generation,
                    previous_generation=None,
                    commit_id="c_" + uuid.uuid4().hex,
                    committed_at=utc_now(),
                )
                atomic_write_json(tmp / "active.json", pointer.to_dict(), create_parent=False)
                os.replace(tmp, target)
            except Exception:
                shutil.rmtree(tmp, ignore_errors=True)
                # Never remove a target that may have appeared from another
                # creator after our pre-check.  Failure must be isolated.
                raise
            return _ok({"story": StoryMeta.from_state(state).as_dict()}, message="story created")
        except ValueError as exc:
            return _fail(OperationStatus.INVALID_ARGUMENT, "INVALID_ARGUMENT", str(exc))
        except StoreError as exc:
            return _fail(exc.status or OperationStatus.FAILED, exc.code, exc.message)
        except Exception as exc:
            return _fail(OperationStatus.FAILED, "CREATE_FAILED", str(exc))

    # ------------------------------------------------------------------
    # Read / active generation selection
    # ------------------------------------------------------------------
    def _read_state(self, path: Path) -> StoryState:
        raw = read_json(path)
        try:
            state = StoryState.from_dict(raw)
        except Exception as exc:
            raise CorruptDataError("STATE_INVALID", f"invalid state {path}: {exc}") from exc
        if state.story_id != raw.get("story_id"):
            raise CorruptDataError("STORY_ID_MISMATCH", f"state story_id mismatch: {path}")
        return state

    def _validate_generation_locked(
        self, story_root: Path, story_id: str, generation: str, *, recover: bool
    ) -> StoryState:
        gen_dir = self._generation_dir(story_root, generation)
        state_path = gen_dir / "state.json"
        history_path = gen_dir / "history.jsonl"
        if not gen_dir.exists() or not state_path.exists() or not history_path.exists():
            raise CorruptDataError("GENERATION_INCOMPLETE", f"generation is incomplete: {gen_dir}")
        state = self._read_state(state_path)
        if state.story_id != story_id:
            raise CorruptDataError("STORY_ID_MISMATCH", "generation belongs to another story")
        if recover:
            pending = self._recover_pending_locked(story_root, story_id, generation)
            if pending is not None and not pending.ok and pending.status != OperationStatus.OK:
                raise CorruptDataError("PENDING_REPAIR_REQUIRED", pending.message or "pending recovery failed")
            state = self._read_state(state_path)
            if pending is None and state.last_turn_id:
                # The last committed turn is the tail of the append-only
                # history.  Do not rescan history.jsonl from byte zero merely
                # to validate state.last_turn_id.
                if self._history_last_turn_id(history_path) != state.last_turn_id:
                    raise CorruptDataError("STATE_HISTORY_MISMATCH", "state has a turn that history does not contain")
        return state

    def _select_active_locked(
        self, story_root: Path, story_id: str, *, recover: bool = True
    ) -> tuple[ActivePointer, StoryState, str]:
        active_path = story_root / "active.json"
        if not active_path.exists():
            raise CorruptDataError("ACTIVE_MISSING", f"active.json is missing: {story_root}")
        try:
            pointer = ActivePointer.from_dict(read_json(active_path))
        except Exception as exc:
            backup_corrupt_file(active_path)
            raise CorruptDataError("ACTIVE_CORRUPT", f"active.json is invalid: {exc}") from exc
        if pointer.story_id != story_id:
            raise CorruptDataError("ACTIVE_STORY_MISMATCH", "active pointer belongs to another story")
        try:
            state = self._validate_generation_locked(story_root, story_id, pointer.generation, recover=recover)
            return pointer, state, "OK"
        except StoreError as current_error:
            # A damaged pending journal is not a reason to silently roll back
            # to previous_generation.  Only a missing/invalid current
            # generation may fall back to the already-committed previous one.
            if current_error.code in {"PENDING_REPAIR_REQUIRED", "STORY_ID_MISMATCH"}:
                raise
            previous = pointer.previous_generation
            if not previous:
                raise current_error
            try:
                state = self._validate_generation_locked(story_root, story_id, previous, recover=recover)
            except StoreError:
                raise current_error
            recovered = ActivePointer(
                schema_version=pointer.schema_version,
                story_id=story_id,
                generation=previous,
                previous_generation=pointer.generation,
                commit_id="POINTER_RECOVERED",
                committed_at=utc_now(),
            )
            atomic_write_json(active_path, recovered.to_dict(), create_parent=False)
            return recovered, state, "POINTER_RECOVERED"

    def _load_view_locked(self, root: Path, story_id: str, *, recover: bool = True) -> StoryView:
        if not root.exists():
            raise CorruptDataError("STORY_MISSING", f"story directory is missing: {root}")
        pointer, state, health = self._select_active_locked(root, story_id, recover=recover)
        return StoryView(story_root=root, generation=pointer.generation, pointer=pointer, state=state, health=health)

    async def read_view(self, scope: ExecutionContext) -> OperationResult:
        try:
            root = self._story_root(scope)
            async with self.locks.acquire(root):
                view = self._load_view_locked(root, scope.story_id, recover=True)
            return _ok({"view": view})
        except StoreError as exc:
            return _fail(exc.status or OperationStatus.REPAIR_REQUIRED, exc.code, exc.message)
        except ValueError as exc:
            return _fail(OperationStatus.INVALID_ARGUMENT, "INVALID_PATH", str(exc))
        except Exception as exc:
            return _fail(OperationStatus.FAILED, "READ_FAILED", str(exc))

    async def load_view(self, scope: ExecutionContext) -> OperationResult:
        return await self.read_view(scope)

    async def read_history_since(
        self,
        scope: ExecutionContext,
        offset: int,
        *,
        max_records: int = 40,
        max_bytes: int = 256 * 1024,
    ) -> OperationResult:
        """Read only the history suffix after an already-validated offset."""
        try:
            offset = int(offset)
            if offset < 0:
                return _fail(OperationStatus.INVALID_ARGUMENT, "INVALID_HISTORY_OFFSET", "history offset cannot be negative")
            root = self._story_root(scope)
            async with self.locks.acquire(root):
                view = self._load_view_locked(root, scope.story_id, recover=True)
                history_path = self._history_path(root, view.generation)
                size = history_path.stat().st_size
                if offset > size:
                    return _fail(OperationStatus.REPAIR_REQUIRED, "HISTORY_TRUNCATED", "history is shorter than summary offset")
                with history_path.open("rb") as handle:
                    if offset > 0:
                        handle.seek(offset - 1)
                        if handle.read(1) != b"\n":
                            return _fail(OperationStatus.REPAIR_REQUIRED, "HISTORY_OFFSET_MISALIGNED", "summary offset is not at a line boundary")
                    handle.seek(offset)
                    data = handle.read(max(0, int(max_bytes)))
                # A read capped at max_bytes may end in the middle of a line.
                # Never parse or advance past a partial record.
                complete = data
                if complete and not complete.endswith(b"\n"):
                    last_newline = complete.rfind(b"\n")
                    complete = complete[: last_newline + 1] if last_newline >= 0 else b""
                records: list[dict[str, Any]] = []
                for raw in complete.splitlines():
                    if not raw.strip():
                        continue
                    try:
                        row = json.loads(raw.decode("utf-8"))
                    except Exception:
                        return _fail(OperationStatus.REPAIR_REQUIRED, "HISTORY_CORRUPT", "history suffix is not valid JSON")
                    if isinstance(row, dict):
                        records.append(row)
                if len(records) > max_records:
                    records = records[-max_records:]
                return _ok(
                    {
                        "records": records,
                        "next_offset": offset + len(complete),
                        "history_size": size,
                        "has_more": offset + len(complete) < size,
                        "generation": view.generation,
                    }
                )
        except StoreError as exc:
            return _fail(exc.status or OperationStatus.FAILED, exc.code, exc.message)
        except Exception as exc:
            return _fail(OperationStatus.FAILED, "HISTORY_READ_FAILED", str(exc))

    async def list_stories(self, scope: WorkspaceScope) -> OperationResult:
        try:
            parent = self._workspace_root(scope)
            if not parent.exists():
                return _ok({"stories": [], "errors": []})
            stories: list[dict[str, Any]] = []
            errors: list[dict[str, str]] = []
            for child in sorted(parent.iterdir(), key=lambda p: p.name):
                if not child.is_dir() or child.name.startswith("."):
                    continue
                try:
                    sid = validate_story_id(child.name)
                    root = canonical_path(child)
                    if not is_within(root, parent):
                        raise InvalidPathError("story escapes workspace")
                    async with self.locks.acquire(root):
                        view = self._load_view_locked(root, sid, recover=True)
                    stories.append(view.meta.as_dict())
                except Exception as exc:
                    errors.append({"story_id": child.name, "error": str(exc)})
            return _ok({"stories": stories, "errors": errors})
        except StoreError as exc:
            return _fail(exc.status or OperationStatus.FAILED, exc.code, exc.message)
        except ValueError as exc:
            return _fail(OperationStatus.INVALID_ARGUMENT, "INVALID_PATH", str(exc))
        except Exception as exc:
            return _fail(OperationStatus.FAILED, "LIST_FAILED", str(exc))

    # ------------------------------------------------------------------
    # Basic state updates
    # ------------------------------------------------------------------
    async def update_state(
        self,
        scope: ExecutionContext,
        state_after: StoryState | dict[str, Any],
        *,
        expected_revision: int | None = None,
    ) -> OperationResult:
        try:
            root = self._story_root(scope)
            state_obj = state_after if isinstance(state_after, StoryState) else StoryState.from_dict(state_after)
            async with self.locks.acquire(root):
                view = self._load_view_locked(root, scope.story_id, recover=True)
                if StoryMeta.from_state(view.state).status == StoryStatus.ARCHIVED:
                    return _fail(OperationStatus.STORY_NOT_WRITABLE, "STORY_ARCHIVED", "story is archived")
                if expected_revision is not None and int(view.state.revision) != int(expected_revision):
                    return _fail(OperationStatus.CONFLICT, "REVISION_CONFLICT", "state revision changed")
                if state_obj.story_id != scope.story_id:
                    return _fail(OperationStatus.CONFLICT, "STORY_ID_MISMATCH", "state belongs to another story")
                if state_obj.revision < view.state.revision:
                    return _fail(OperationStatus.CONFLICT, "REVISION_REGRESSION", "state revision cannot go backwards")
                atomic_write_json(
                    self._generation_dir(root, view.generation) / "state.json",
                    state_obj.to_dict(),
                    create_parent=False,
                )
            return _ok({"state": state_obj.to_dict()})
        except StoreError as exc:
            return _fail(exc.status or OperationStatus.FAILED, exc.code, exc.message)
        except Exception as exc:
            return _fail(OperationStatus.FAILED, "STATE_WRITE_FAILED", str(exc))

    async def rename_story(self, scope: ExecutionContext, title: str) -> OperationResult:
        try:
            title = _validate_title(title)
            root = self._story_root(scope)
            async with self.locks.acquire(root):
                view = self._load_view_locked(root, scope.story_id, recover=True)
                meta = StoryMeta.from_state(view.state)
                if meta.status == StoryStatus.ARCHIVED:
                    return _fail(OperationStatus.STORY_NOT_WRITABLE, "STORY_ARCHIVED", "archived story cannot be renamed")
                state = view.state
                state.meta = dict(state.meta)
                state.meta["title"] = title
                state.meta["updated_at"] = utc_now()
                state.revision += 1
                atomic_write_json(
                    self._generation_dir(root, view.generation) / "state.json",
                    state.to_dict(),
                    create_parent=False,
                )
            return _ok({"story": StoryMeta.from_state(state).as_dict()})
        except ValueError as exc:
            return _fail(OperationStatus.INVALID_ARGUMENT, "INVALID_TITLE", str(exc))
        except StoreError as exc:
            return _fail(exc.status or OperationStatus.FAILED, exc.code, exc.message)
        except Exception as exc:
            return _fail(OperationStatus.FAILED, "RENAME_FAILED", str(exc))

    async def archive_story(self, scope: ExecutionContext) -> OperationResult:
        try:
            root = self._story_root(scope)
            async with self.locks.acquire(root):
                view = self._load_view_locked(root, scope.story_id, recover=True)
                state = view.state
                if StoryMeta.from_state(state).status == StoryStatus.ARCHIVED:
                    return _ok({"story": StoryMeta.from_state(state).as_dict()}, status=OperationStatus.ALREADY_SAVED)
                state.meta = dict(state.meta)
                state.meta["status"] = StoryStatus.ARCHIVED.value
                state.meta["updated_at"] = utc_now()
                state.revision += 1
                atomic_write_json(
                    self._generation_dir(root, view.generation) / "state.json",
                    state.to_dict(),
                    create_parent=False,
                )
            return _ok({"story": StoryMeta.from_state(state).as_dict()})
        except StoreError as exc:
            return _fail(exc.status or OperationStatus.FAILED, exc.code, exc.message)
        except Exception as exc:
            return _fail(OperationStatus.FAILED, "ARCHIVE_FAILED", str(exc))

    async def restore_archived(self, scope: ExecutionContext) -> OperationResult:
        """Explicitly return an archived story to ACTIVE without moving data."""
        try:
            root = self._story_root(scope)
            async with self.locks.acquire(root):
                view = self._load_view_locked(root, scope.story_id, recover=True)
                state = view.state
                meta = StoryMeta.from_state(state)
                if meta.status != StoryStatus.ARCHIVED:
                    return _ok(
                        {"story": meta.as_dict()},
                        status=OperationStatus.SKIPPED,
                        message="story is not archived",
                    )
                state.meta = dict(state.meta)
                state.meta["status"] = StoryStatus.ACTIVE.value
                state.meta["updated_at"] = utc_now()
                state.revision += 1
                atomic_write_json(
                    self._generation_dir(root, view.generation) / "state.json",
                    state.to_dict(),
                    create_parent=False,
                )
            return _ok(
                {"story": StoryMeta.from_state(state).as_dict(), "generation": view.generation},
                message="archived story restored to ACTIVE",
            )
        except StoreError as exc:
            return _fail(exc.status or OperationStatus.FAILED, exc.code, exc.message)
        except Exception as exc:
            return _fail(OperationStatus.FAILED, "ARCHIVE_RESTORE_FAILED", str(exc))

    # ------------------------------------------------------------------
    # Turn commit and pending recovery
    # ------------------------------------------------------------------
    def _pending_path(self, story_root: Path, generation: str) -> Path:
        return self._generation_dir(story_root, generation) / "pending_turn.json"

    def _history_path(self, story_root: Path, generation: str) -> Path:
        return self._generation_dir(story_root, generation) / "history.jsonl"

    def _read_pending(self, path: Path) -> TurnCommitJournal | None:
        if not path.exists():
            return None
        return TurnCommitJournal.from_dict(read_json(path))

    def _history_last_turn_id(self, history_path: Path) -> str | None:
        """Read only the final complete JSONL record.

        This is deliberately not a history scan: state.last_turn_id must
        describe the append-only tail.  Reading backwards also handles a very
        large final record without reading the whole file.
        """
        try:
            with history_path.open("rb") as handle:
                size = history_path.stat().st_size
                pos = size
                buffer = b""
                while pos > 0:
                    step = min(8192, pos)
                    pos -= step
                    handle.seek(pos)
                    buffer = handle.read(step) + buffer
                    stripped = buffer.rstrip(b"\r\n")
                    if b"\n" in stripped:
                        candidate = stripped.rsplit(b"\n", 1)[-1]
                        break
                else:
                    candidate = buffer.rstrip(b"\r\n")
        except OSError:
            return None
        if not candidate:
            return None
        try:
            row = json.loads(candidate.decode("utf-8"))
        except Exception:
            return None
        return row.get("turn_id") if isinstance(row, dict) else None

    def _history_has_turn(self, history_path: Path, turn_id: str, offset: int = 0) -> bool:
        try:
            with history_path.open("rb") as handle:
                if offset > 0:
                    handle.seek(offset)
                for raw in handle:
                    try:
                        row = json.loads(raw.decode("utf-8"))
                    except Exception:
                        continue
                    if row.get("turn_id") == turn_id:
                        return True
        except OSError:
            return False
        return False

    def _history_has_record(self, history_path: Path, record: dict[str, Any], offset: int = 0) -> bool:
        try:
            with history_path.open("rb") as handle:
                if offset > 0:
                    handle.seek(offset)
                for raw in handle:
                    try:
                        row = json.loads(raw.decode("utf-8"))
                    except Exception:
                        continue
                    if row == record:
                        return True
        except OSError:
            return False
        return False

    def _append_history(self, history_path: Path, record: dict[str, Any]) -> None:
        line = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        with history_path.open("ab") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())

    def _ensure_history_locked(
        self, history_path: Path, journal: TurnCommitJournal
    ) -> OperationResult:
        turn_id = journal.turn_id
        offset = int(journal.history_offset)
        records = list(journal.history_records or [journal.history_record])
        if not records:
            return _fail(OperationStatus.REPAIR_REQUIRED, "HISTORY_RECORD_MISSING", "journal has no history record")
        try:
            size = history_path.stat().st_size
        except OSError as exc:
            return _fail(OperationStatus.REPAIR_REQUIRED, "HISTORY_MISSING", str(exc))
        if size < offset:
            return _fail(OperationStatus.REPAIR_REQUIRED, "HISTORY_TRUNCATED", "history is shorter than journal offset")
        if size == offset:
            try:
                for record in records:
                    self._append_history(history_path, record)
            except OSError as exc:
                return _fail(OperationStatus.PENDING, "HISTORY_APPEND_FAILED", str(exc))
            return _ok()
        if size > offset:
            present = [self._history_has_record(history_path, record, offset) for record in records]
            if all(present):
                return _ok()
            # The journal owns the entire suffix after history_offset.  A
            # partial exchange (for example user line written, assistant line
            # missing) is repaired by truncating to the journal boundary and
            # rewriting the complete set of records.  This is also safe for a
            # torn final line.
            try:
                with history_path.open("r+b") as handle:
                    handle.truncate(offset)
                    handle.flush()
                    os.fsync(handle.fileno())
                for record in records:
                    self._append_history(history_path, record)
            except OSError as exc:
                return _fail(OperationStatus.REPAIR_REQUIRED, "HISTORY_REPAIR_FAILED", str(exc))
            return _ok()
        return _fail(OperationStatus.REPAIR_REQUIRED, "HISTORY_STATE_UNKNOWN", "cannot explain history size")

    def _recover_pending_locked(
        self, story_root: Path, story_id: str, generation: str
    ) -> OperationResult | None:
        pending_path = self._pending_path(story_root, generation)
        journal = self._read_pending(pending_path)
        if journal is None:
            return None
        state_path = self._generation_dir(story_root, generation) / "state.json"
        history_path = self._history_path(story_root, generation)
        if not journal.turn_id or not journal.state_after:
            return _fail(OperationStatus.REPAIR_REQUIRED, "JOURNAL_INVALID", "pending journal is incomplete")
        try:
            journal_state = StoryState.from_dict(journal.state_after)
        except Exception as exc:
            return _fail(OperationStatus.REPAIR_REQUIRED, "JOURNAL_STATE_INVALID", str(exc))
        if (
            journal_state.story_id != story_id
            or int(journal_state.revision) != int(journal.target_revision)
            or journal_state.last_turn_id != journal.turn_id
        ):
            return _fail(OperationStatus.REPAIR_REQUIRED, "JOURNAL_STATE_MISMATCH", "journal state does not match target turn")
        if int(journal.history_offset) < 0:
            return _fail(OperationStatus.REPAIR_REQUIRED, "JOURNAL_OFFSET_INVALID", "negative history offset")
        try:
            state = self._read_state(state_path)
        except StoreError as exc:
            return _fail(OperationStatus.REPAIR_REQUIRED, exc.code, exc.message)
        if state.story_id != story_id:
            return _fail(OperationStatus.REPAIR_REQUIRED, "STORY_ID_MISMATCH", "state belongs to another story")

        phase = journal.phase
        if phase == TurnPhase.PREPARED:
            if state.revision == journal.base_revision:
                try:
                    atomic_write_json(state_path, journal.state_after, create_parent=False)
                    state = StoryState.from_dict(journal.state_after)
                except Exception as exc:
                    return _fail(OperationStatus.PENDING, "STATE_REPLAY_FAILED", str(exc))
            elif state.revision == journal.target_revision and state.last_turn_id == journal.turn_id:
                pass
            else:
                return _fail(OperationStatus.REPAIR_REQUIRED, "JOURNAL_STATE_CONFLICT", "prepared journal does not match state")
        elif phase == TurnPhase.STATE_WRITTEN:
            if state.revision == journal.base_revision:
                try:
                    atomic_write_json(state_path, journal.state_after, create_parent=False)
                    state = StoryState.from_dict(journal.state_after)
                except Exception as exc:
                    return _fail(OperationStatus.PENDING, "STATE_REPLAY_FAILED", str(exc))
            elif state.revision == journal.target_revision and state.last_turn_id == journal.turn_id:
                pass
            else:
                return _fail(OperationStatus.REPAIR_REQUIRED, "JOURNAL_STATE_CONFLICT", "state_written journal does not match state")
        elif phase == TurnPhase.COMMITTED:
            if state.last_turn_id != journal.turn_id:
                return _fail(OperationStatus.REPAIR_REQUIRED, "COMMITTED_STATE_MISMATCH", "committed journal does not match state")
        else:
            return _fail(OperationStatus.REPAIR_REQUIRED, "JOURNAL_PHASE_INVALID", "unknown journal phase")

        history_result = self._ensure_history_locked(history_path, journal)
        if not history_result.ok:
            return history_result
        if phase != TurnPhase.COMMITTED:
            journal.phase = TurnPhase.COMMITTED
            try:
                atomic_write_json(pending_path, journal.to_dict(), create_parent=False)
            except Exception as exc:
                return _fail(OperationStatus.PENDING, "JOURNAL_FINALIZE_FAILED", str(exc))
        return _ok({"recovered": journal.turn_id, "phase": journal.phase.value})

    async def commit_turn(
        self,
        scope: ExecutionContext,
        turn: TurnRecord,
        state_after: StoryState | dict[str, Any],
        *,
        expected_revision: int | None = None,
        extra_turns: list[TurnRecord] | None = None,
        precommit: Callable[[StoryView], OperationResult | None] | None = None,
    ) -> OperationResult:
        state_obj = state_after if isinstance(state_after, StoryState) else None
        journal_written = False
        records_in = [*(extra_turns or []), turn]
        try:
            root = self._story_root(scope)
            for record in records_in:
                record.story_id = scope.story_id
            async with self.locks.acquire(root):
                view = self._load_view_locked(root, scope.story_id, recover=True)
                if StoryMeta.from_state(view.state).status == StoryStatus.ARCHIVED:
                    return _fail(OperationStatus.STORY_NOT_WRITABLE, "STORY_ARCHIVED", "story is archived")
                if expected_revision is not None and int(view.state.revision) != int(expected_revision):
                    return _fail(OperationStatus.CONFLICT, "REVISION_CONFLICT", "state revision changed")
                if precommit is not None:
                    try:
                        blocked = precommit(view)
                    except Exception as exc:
                        return _fail(OperationStatus.FAILED, "PRECOMMIT_FAILED", str(exc))
                    if blocked is not None and not blocked.ok:
                        return blocked
                history_path = self._history_path(root, view.generation)
                last_history_turn = self._history_last_turn_id(history_path)
                if view.state.last_turn_id == turn.turn_id:
                    if last_history_turn == turn.turn_id:
                        return _ok({"turn_id": turn.turn_id}, status=OperationStatus.ALREADY_SAVED)
                    return _fail(
                        OperationStatus.REPAIR_REQUIRED,
                        "STATE_HISTORY_MISMATCH",
                        "turn exists in state but not at the history tail",
                    )
                if last_history_turn is not None and last_history_turn != view.state.last_turn_id:
                    if last_history_turn == turn.turn_id:
                        return _fail(
                            OperationStatus.REPAIR_REQUIRED,
                            "STATE_HISTORY_MISMATCH",
                            "turn exists in history but not in state",
                        )
                    return _fail(
                        OperationStatus.REPAIR_REQUIRED,
                        "STATE_HISTORY_MISMATCH",
                        "state and history tails disagree",
                    )
                if state_obj is None:
                    state_obj = StoryState.from_dict(state_after)
                if state_obj.story_id != scope.story_id:
                    return _fail(OperationStatus.CONFLICT, "STORY_ID_MISMATCH", "state belongs to another story")
                target_revision = view.state.revision + 1
                if int(state_obj.revision) != target_revision or state_obj.last_turn_id != turn.turn_id:
                    return _fail(OperationStatus.CONFLICT, "STATE_AFTER_INVALID", "state_after revision/turn mismatch")
                journal = TurnCommitJournal(
                    turn_id=turn.turn_id,
                    request_id=turn.request_id,
                    base_revision=view.state.revision,
                    target_revision=target_revision,
                    state_after=state_obj.to_dict(),
                    history_record=_history_record(turn),
                    history_offset=history_path.stat().st_size,
                    phase=TurnPhase.PREPARED,
                    history_records=[_history_record(record) for record in records_in],
                )
                pending_path = self._pending_path(root, view.generation)
                atomic_write_json(pending_path, journal.to_dict(), create_parent=False)
                journal_written = True
                try:
                    atomic_write_json(
                        self._generation_dir(root, view.generation) / "state.json",
                        state_obj.to_dict(),
                        create_parent=False,
                    )
                except Exception as exc:
                    return _fail(OperationStatus.PENDING, "STATE_WRITE_FAILED", str(exc), data={"turn_id": turn.turn_id})
                journal.phase = TurnPhase.STATE_WRITTEN
                try:
                    atomic_write_json(pending_path, journal.to_dict(), create_parent=False)
                    for record in journal.history_records or [journal.history_record]:
                        self._append_history(history_path, record)
                except Exception as exc:
                    return _fail(OperationStatus.PENDING, "HISTORY_APPEND_FAILED", str(exc), data={"turn_id": turn.turn_id})
                journal.phase = TurnPhase.COMMITTED
                try:
                    atomic_write_json(pending_path, journal.to_dict(), create_parent=False)
                except Exception as exc:
                    return _fail(OperationStatus.PENDING, "JOURNAL_FINALIZE_FAILED", str(exc), data={"turn_id": turn.turn_id})
            return _ok({"turn_id": turn.turn_id, "revision": target_revision}, status=OperationStatus.SAVED)
        except StoreError as exc:
            if exc.code in {"STORY_MISSING", "ACTIVE_MISSING"}:
                return _fail(OperationStatus.STALE_WORKSPACE, "STALE_WORKSPACE", exc.message)
            if journal_written:
                return _fail(OperationStatus.PENDING, "COMMIT_INTERRUPTED", exc.message)
            return _fail(exc.status or OperationStatus.FAILED, exc.code, exc.message)
        except Exception as exc:
            if journal_written:
                return _fail(OperationStatus.PENDING, "COMMIT_INTERRUPTED", str(exc))
            return _fail(OperationStatus.FAILED, "COMMIT_FAILED", str(exc))

    # ------------------------------------------------------------------
    # Basic snapshot storage (creation only; restore is stage 4)
    # ------------------------------------------------------------------
    async def create_snapshot(self, scope: ExecutionContext, label: str = "") -> OperationResult:
        try:
            root = self._story_root(scope)
            # Check before pending recovery or any snapshot-directory write.
            secure_snapshot_root(root)
            async with self.locks.acquire(root):
                view = self._load_view_locked(root, scope.story_id, recover=True)
                pending_path = self._pending_path(root, view.generation)
                if pending_path.exists():
                    journal = self._read_pending(pending_path)
                    if journal is not None and journal.phase != TurnPhase.COMMITTED:
                        return _fail(OperationStatus.PENDING, "PENDING_TURN", "cannot snapshot with unfinished pending turn")
                gen_dir = self._generation_dir(root, view.generation)
                snapshot_id = "s_" + utc_now().replace("-", "").replace(":", "").replace("+", "_")[:15] + "_" + uuid.uuid4().hex[:8]
                # Recheck immediately before creating anything; the story lock
                # protects cooperating writers, not an external path attacker.
                snapshots_root = secure_snapshot_root(root)
                tmp = snapshots_root / (snapshot_id + ".tmp")
                final = snapshots_root / snapshot_id
                if tmp.exists():
                    shutil.rmtree(tmp, ignore_errors=True)
                if final.exists():
                    return _fail(OperationStatus.CONFLICT, "SNAPSHOT_EXISTS", "snapshot id already exists")
                tmp.mkdir(parents=True, exist_ok=False)
                files: dict[str, dict[str, Any]] = {}
                try:
                    for name in ("state.json", "history.jsonl"):
                        source = gen_dir / name
                        if not source.exists():
                            raise StoreError("SNAPSHOT_SOURCE_MISSING", f"missing {name}")
                        target = tmp / name
                        shutil.copy2(source, target)
                        fsync_file(target)
                        data = target.read_bytes()
                        files[name] = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
                    manifest = SnapshotManifest(
                        snapshot_id=snapshot_id,
                        story_id=scope.story_id,
                        source_generation=view.generation,
                        schema_version=view.state.schema_version,
                        created_at=utc_now(),
                        label=str(label or "")[:120],
                        files=files,
                    )
                    atomic_write_json(tmp / "manifest.json", manifest.as_dict(), create_parent=False)
                    os.replace(tmp, final)
                except Exception:
                    shutil.rmtree(tmp, ignore_errors=True)
                    raise
            manifest_dict = manifest.as_dict()
            return _ok(
                {
                    "manifest": manifest_dict,
                    "snapshot_id": manifest_dict["snapshot_id"],
                    "created_at": manifest_dict["created_at"],
                    "label": manifest_dict["label"],
                    "source_generation": manifest_dict["source_generation"],
                    "files": manifest_dict["files"],
                }
            )
        except StoreError as exc:
            return _fail(exc.status or OperationStatus.FAILED, exc.code, exc.message)
        except Exception as exc:
            return _fail(OperationStatus.FAILED, "SNAPSHOT_FAILED", str(exc))

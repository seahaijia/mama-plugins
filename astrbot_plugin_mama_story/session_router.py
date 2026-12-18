"""Session binding and PROD/TEST workspace routing for stage 1."""

from __future__ import annotations

import os
import shutil
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

from .atomic import atomic_write_json, backup_corrupt_file, read_json
from .locks import SessionFileLock
from .models import (
    ExecutionContext,
    Mode,
    SessionBinding,
    WorkspaceScope,
    WorkspaceState,
)
from .paths import (
    IdentityError,
    StorageLayout,
    canonical_path,
    require_prod_identity,
    session_hash_for,
    utc_now,
    validate_story_id,
)
from .status import OperationResult, OperationStatus, StoreError
from .story_store import StoryStore

TEST_DAMAGED_PREFIX = "TEST_STORY_DAMAGED:"
TEST_DELETE_FAILED_PREFIX = "TEST_CLEAN_DELETE_FAILED:"
LEGACY_PENDING_MESSAGE = "旧数据待确认归属，已拒绝访问；不会迁移、认领或删除"
IDENTITY_REJECTED_STATUS = OperationStatus.INVALID_ARGUMENT


def _ok(data: dict[str, Any] | None = None, *, status=OperationStatus.OK, message="") -> OperationResult:
    return OperationResult(status=status, message=message, data=data or {})


def _fail(status: OperationStatus, code: str, message: str) -> OperationResult:
    return OperationResult(status=status, code=code, message=message)


def _is_damaged_marker(value: str | None) -> bool:
    return bool(value and value.startswith(TEST_DAMAGED_PREFIX))


class SessionRouter:
    def __init__(
        self,
        layout: StorageLayout,
        store: StoryStore,
        *,
        lock: SessionFileLock | None = None,
    ) -> None:
        self.layout = layout
        self.store = store
        self.lock = lock or SessionFileLock()
        self._version_cache: dict[str, int] = {}

    async def initialize(self) -> OperationResult:
        self.layout.ensure_base_dirs()
        try:
            async with self.lock.acquire():
                sessions = self._read_all_locked()
                for session_hash, binding in sessions.items():
                    self._version_cache[session_hash] = binding.test_workspace_version
                self._write_all_locked(sessions)
                pending = [
                    (key, binding.test_workspace_version)
                    for key, binding in sessions.items()
                    if binding.test_workspace_state == WorkspaceState.CLEANING
                ]
            recovery = []
            for session_hash, version in pending:
                try:
                    result = await self._recover_workspace(session_hash, version)
                except Exception as exc:
                    # CLEANING recovery is per-session too: a failure in one
                    # binding must not prevent the remaining sessions from
                    # being recovered or from having their TEST bindings
                    # restored below.
                    await self._record_cleaning_recovery_failure(
                        session_hash,
                        version,
                        exc,
                    )
                    result = _fail(
                        OperationStatus.FAILED,
                        "CLEANING_RECOVERY_FAILED",
                        str(exc),
                    )
                recovery.append(
                    {
                        "session_hash": session_hash,
                        "version": version,
                        "status": result.status.value,
                        "code": result.code,
                        "message": result.message,
                    }
                )
            restored = await self._restore_bindings()
            async with self.lock.acquire():
                sessions = self._read_all_locked()
                for session_hash, binding in sessions.items():
                    self._version_cache[session_hash] = binding.test_workspace_version
            return _ok({"sessions": len(sessions), "recovery": recovery, "restored": restored})
        except Exception as exc:
            return _fail(OperationStatus.FAILED, "SESSION_INIT_FAILED", str(exc))

    # ------------------------------------------------------------------
    # sessions.json atomic read/write
    # ------------------------------------------------------------------
    def _read_all_locked(self) -> dict[str, SessionBinding]:
        path = self.layout.sessions_path
        if not path.exists():
            return {}
        try:
            raw = read_json(path)
            if not isinstance(raw, dict) or not isinstance(raw.get("sessions", {}), dict):
                raise ValueError("sessions.json must contain a sessions object")
        except Exception:
            backup_corrupt_file(path)
            return {}
        result: dict[str, SessionBinding] = {}
        for session_hash, item in raw.get("sessions", {}).items():
            try:
                if not isinstance(item, dict):
                    raise ValueError("binding must be an object")
                result[str(session_hash)] = SessionBinding.from_dict(str(session_hash), item)
            except Exception:
                # A corrupt binding is isolated to that binding; do not guess.
                continue
        return result

    def _write_all_locked(self, sessions: dict[str, SessionBinding]) -> None:
        payload = {
            "schema_version": 1,
            "sessions": {key: value.to_dict() for key, value in sessions.items()},
        }
        atomic_write_json(self.layout.sessions_path, payload, create_parent=True)

    def session_hash(self, unified_msg_origin: str) -> str:
        return session_hash_for(unified_msg_origin)

    def _friend_identity(self, unified_msg_origin: str | None) -> str:
        """The one entry rule for every mode: legal three-segment FriendMessage.

        PROD and TEST share it.  No binding, cache or historical ``sessions.json``
        record can let a group/other/malformed identity through, and the check
        happens before any binding read or directory write.
        """
        return require_prod_identity(unified_msg_origin)

    def _reject_identity(self, exc: IdentityError) -> OperationResult:
        return _fail(IDENTITY_REJECTED_STATUS, exc.code, exc.message)

    def _identity_gate(self, unified_msg_origin: str | None) -> OperationResult | None:
        try:
            self._friend_identity(unified_msg_origin)
        except IdentityError as exc:
            return self._reject_identity(exc)
        return None

    def _default_binding(self, session_hash: str) -> SessionBinding:
        return SessionBinding(session_hash=session_hash)

    async def _peek_binding(self, session_hash: str) -> SessionBinding | None:
        """Read a binding without creating one or writing sessions.json."""
        async with self.lock.acquire():
            sessions = self._read_all_locked()
            binding = sessions.get(session_hash)
        return binding.copy() if binding is not None else None

    async def get_binding(self, unified_msg_origin: str) -> SessionBinding:
        # Gated: reading/creating a binding is already a side effect, so a
        # non-FriendMessage identity must be refused before it happens.
        identity = self._friend_identity(unified_msg_origin)
        session_hash = self.session_hash(identity)
        async with self.lock.acquire():
            sessions = self._read_all_locked()
            binding = sessions.get(session_hash)
            if binding is None:
                binding = self._default_binding(session_hash)
                sessions[session_hash] = binding
                self._write_all_locked(sessions)
            self._version_cache[session_hash] = binding.test_workspace_version
            return binding.copy()

    async def _get_or_create_binding_locked(self, session_hash: str) -> SessionBinding:
        sessions = self._read_all_locked()
        binding = sessions.get(session_hash)
        if binding is None:
            binding = self._default_binding(session_hash)
            sessions[session_hash] = binding
            self._write_all_locked(sessions)
        self._version_cache[session_hash] = binding.test_workspace_version
        return binding

    # ------------------------------------------------------------------
    # Workspace / execution scope
    # ------------------------------------------------------------------
    def _workspace_root_for(self, session_hash: str, mode: Mode) -> Path:
        if mode == Mode.PROD:
            # PROD is partitioned per identity hash; there is no shared root.
            return self.layout.prod_stories_root(session_hash)
        return self.layout.test_stories_root(session_hash)

    def prod_binding_state(self, session_hash: str, story_id: str) -> str:
        """Classify a PROD binding without reading any story content.

        ``OK``       the identity's own partition holds the story.
        ``LEGACY_PENDING`` only the pre-isolation global directory exists; its
                     ownership is unconfirmed, so it is protected and refused.
        ``STORY_MISSING`` neither exists.
        """
        if os.path.lexists(self.layout.prod_story_root(session_hash, story_id)):
            return "OK"
        return "STORY_MISSING"

    async def workspace_for(self, unified_msg_origin: str, mode: Mode | None = None) -> WorkspaceScope:
        # The gate runs before any binding read/write and before any directory
        # is created, and it applies to PROD and TEST alike: only a legal
        # three-segment FriendMessage may own a workspace in either mode.
        identity = self._friend_identity(unified_msg_origin)
        if mode is not None:
            target_mode = Mode(mode)
            binding = await self.get_binding(identity)
        else:
            peeked = await self._peek_binding(session_hash_for(identity))
            target_mode = Mode.PROD
            binding = await self.get_binding(identity)
        if target_mode == Mode.TEST and binding.test_workspace_state == WorkspaceState.CLEANING:
            raise StoreError(
                "TEST_CLEANING",
                "test workspace is cleaning; wait for recovery",
                status=OperationStatus.TEST_CLEANING,
            )
        return WorkspaceScope(
            session_hash=binding.session_hash,
            mode=target_mode,
            root=self._workspace_root_for(binding.session_hash, target_mode),
        )

    async def resolve(
        self,
        unified_msg_origin: str,
        *,
        request_id: str | None = None,
        event_id: str | None = None,
    ) -> ExecutionContext | OperationResult:
        try:
            # FIX-01: one gate for every mode.  A group/other/malformed identity
            # is refused here, before any binding read and before any history,
            # cache or sessions.json record could be consulted as an authority.
            identity = self._friend_identity(unified_msg_origin)
        except IdentityError as exc:
            return self._reject_identity(exc)
        binding = await self.get_binding(identity)
        if False and binding.mode == Mode.TEST:
            if binding.test_workspace_state == WorkspaceState.CLEANING:
                return _fail(OperationStatus.TEST_CLEANING, "TEST_CLEANING", "test workspace is cleaning")
            if not binding.test_story_id:
                return _fail(OperationStatus.NOT_FOUND, "NO_ACTIVE_STORY", "no active test story")
            story_id = binding.test_story_id
            root = self.layout.test_story_root(binding.session_hash, story_id)
            return ExecutionContext(
                session_hash=binding.session_hash,
                mode=Mode.TEST,
                story_id=story_id,
                story_root=root,
                request_id=request_id or "req_" + utc_now(),
                test_workspace_version=binding.test_workspace_version,
                event_id=event_id,
            )
        if not binding.prod_story_id:
            return _fail(OperationStatus.NOT_FOUND, "NO_ACTIVE_STORY", "no active story")
        story_id = binding.prod_story_id

        return ExecutionContext(
            session_hash=binding.session_hash,
            mode=Mode.PROD,
            story_id=story_id,
            story_root=self.layout.prod_story_root(binding.session_hash, story_id),
            request_id=request_id or "req_" + utc_now(),
            test_workspace_version=0,
            event_id=event_id,
        )

    def _candidate_context(self, scope: ExecutionContext | WorkspaceScope, story_id: str) -> ExecutionContext:
        sid = validate_story_id(story_id)
        if isinstance(scope, ExecutionContext):
            session_hash = scope.session_hash
            mode = scope.mode
            request_id = scope.request_id
            version = scope.test_workspace_version
            event_id = scope.event_id
        else:
            session_hash = scope.session_hash
            mode = scope.mode
            request_id = "req_" + utc_now()
            version = self.current_test_workspace_version(session_hash) if mode == Mode.TEST else 0
            event_id = None
        root = (
            self.layout.prod_story_root(session_hash, sid)
            if mode == Mode.PROD
            else self.layout.test_story_root(session_hash, sid)
        )
        return ExecutionContext(
            session_hash=session_hash,
            mode=mode,
            story_id=sid,
            story_root=root,
            request_id=request_id,
            test_workspace_version=version,
            event_id=event_id,
        )

    def context_for_story(self, scope: ExecutionContext | WorkspaceScope, story_id: str) -> ExecutionContext:
        """Build a read-only execution context for a story in this workspace."""
        return self._candidate_context(scope, story_id)

    async def switch_story(self, scope: ExecutionContext | WorkspaceScope, story_id: str) -> OperationResult:
        try:
            candidate = self._candidate_context(scope, story_id)
            view_result = await self.store.read_view(candidate)
            if not view_result.ok:
                return view_result
            view = view_result.data.get("view")
            if view is not None and view.meta.status.value == "ARCHIVED":
                return _fail(OperationStatus.STORY_NOT_WRITABLE, "STORY_ARCHIVED", "archived story cannot be selected")
            session_hash = candidate.session_hash
            async with self.lock.acquire():
                sessions = self._read_all_locked()
                binding = sessions.get(session_hash) or self._default_binding(session_hash)
                if candidate.mode == Mode.PROD:
                    binding.prod_story_id = candidate.story_id
                else:
                    if binding.test_workspace_state == WorkspaceState.CLEANING:
                        return _fail(OperationStatus.TEST_CLEANING, "TEST_CLEANING", "test workspace is cleaning")
                    if (
                        binding.test_workspace_version != candidate.test_workspace_version
                        or not candidate.story_root.exists()
                    ):
                        return _fail(OperationStatus.STALE_WORKSPACE, "STALE_WORKSPACE", "test workspace changed; retry")
                    binding.test_story_id = candidate.story_id
                    binding.mode = Mode.TEST
                binding.updated_at = utc_now()
                binding.last_error = None
                sessions[session_hash] = binding
                self._write_all_locked(sessions)
            return _ok({"story_id": candidate.story_id, "mode": candidate.mode.value})
        except ValueError as exc:
            return _fail(OperationStatus.INVALID_ARGUMENT, "INVALID_ARGUMENT", str(exc))
        except StoreError as exc:
            return _fail(exc.status or OperationStatus.FAILED, exc.code, exc.message)
        except Exception as exc:
            return _fail(OperationStatus.FAILED, "SWITCH_FAILED", str(exc))

    async def clear_active_binding(
        self,
        unified_msg_origin: str,
        scope: ExecutionContext,
    ) -> OperationResult:
        """Unbind a story that must no longer be used as the active story.

        Archive is a story-lock operation; this method is the separate
        session-lock phase that follows it.  It never deletes story data and
        never bumps the TEST workspace version.
        """
        rejected = self._identity_gate(unified_msg_origin)
        if rejected is not None:
            return rejected
        session_hash = self.session_hash(unified_msg_origin)
        async with self.lock.acquire():
            sessions = self._read_all_locked()
            binding = sessions.get(session_hash) or self._default_binding(session_hash)
            if scope.mode == Mode.PROD:
                if binding.prod_story_id == scope.story_id:
                    binding.prod_story_id = None
            else:
                if binding.test_story_id == scope.story_id:
                    binding.test_story_id = None
            binding.updated_at = utc_now()
            sessions[session_hash] = binding
            self._write_all_locked(sessions)
            self._version_cache[session_hash] = binding.test_workspace_version
        return _ok(
            {
                "mode": binding.mode.value,
                "prod_story_id": binding.prod_story_id,
                "test_story_id": binding.test_story_id,
            }
        )

    async def set_mode(self, unified_msg_origin: str, mode: Mode) -> OperationResult:
        rejected = self._identity_gate(unified_msg_origin)
        if rejected is not None:
            return rejected
        session_hash = self.session_hash(unified_msg_origin)
        async with self.lock.acquire():
            sessions = self._read_all_locked()
            binding = sessions.get(session_hash) or self._default_binding(session_hash)
            target = Mode(mode)
            if target == Mode.TEST and binding.test_workspace_state == WorkspaceState.CLEANING:
                return _fail(OperationStatus.TEST_CLEANING, "TEST_CLEANING", "test workspace is cleaning")
            binding.mode = target
            binding.updated_at = utc_now()
            sessions[session_hash] = binding
            self._write_all_locked(sessions)
        return _ok({"mode": target.value})

    # ------------------------------------------------------------------
    # TEST workspace version/state
    # ------------------------------------------------------------------
    def current_test_workspace_version(self, session_hash: str) -> int:
        return int(self._version_cache.get(session_hash, 0))

    async def validate_turn_scope(self, handle) -> OperationResult:
        """Validate only session ownership and TEST workspace fencing.

        It intentionally does not compare the current selected story: an
        in-flight turn keeps the story captured at begin().
        """
        async with self.lock.acquire():
            sessions = self._read_all_locked()
            binding = sessions.get(handle.session_hash)
            if binding is None:
                return _fail(OperationStatus.STALE_TURN, "STALE_TURN", "session binding no longer exists")
            if handle.mode == Mode.TEST:
                if binding.test_workspace_state == WorkspaceState.CLEANING:
                    return _fail(OperationStatus.STALE_WORKSPACE, "TEST_CLEANING", "test workspace is cleaning")
                if int(binding.test_workspace_version) != int(handle.test_workspace_version):
                    return _fail(OperationStatus.STALE_WORKSPACE, "STALE_WORKSPACE", "test workspace version changed")
        return _ok({"session_hash": handle.session_hash})

    async def close_test(self, unified_msg_origin: str) -> OperationResult:
        rejected = self._identity_gate(unified_msg_origin)
        if rejected is not None:
            return rejected
        session_hash = self.session_hash(unified_msg_origin)
        async with self.lock.acquire():
            sessions = self._read_all_locked()
            binding = sessions.get(session_hash) or self._default_binding(session_hash)
            binding.mode = Mode.PROD
            binding.updated_at = utc_now()
            # A damaged-story marker must survive test off: otherwise a later
            # test on would silently create a new story instead of asking the
            # user to use test new/test clean.
            if not _is_damaged_marker(binding.last_error):
                binding.last_error = None
            sessions[session_hash] = binding
            self._write_all_locked(sessions)
            self._version_cache[session_hash] = binding.test_workspace_version
        return _ok({"mode": Mode.PROD.value, "test_story_id": binding.test_story_id})

    async def open_test(self, unified_msg_origin: str) -> OperationResult:
        rejected = self._identity_gate(unified_msg_origin)
        if rejected is not None:
            return rejected
        session_hash = self.session_hash(unified_msg_origin)
        binding = await self.get_binding(unified_msg_origin)
        if binding.test_workspace_state != WorkspaceState.READY:
            return _fail(OperationStatus.TEST_CLEANING, "TEST_CLEANING", "test workspace is not ready")
        if not binding.test_story_id:
            if _is_damaged_marker(binding.last_error):
                return _fail(
                    OperationStatus.REPAIR_REQUIRED,
                    "TEST_STORY_UNAVAILABLE",
                    "test story is damaged; use test new or test clean",
                )
            return await self._new_test_locked_outside(
                session_hash,
                expected_version=binding.test_workspace_version,
            )

        story_id = binding.test_story_id
        candidate_root = self.layout.test_story_root(session_hash, story_id)
        if not candidate_root.exists():
            # A missing directory is not a damaged story.  Create a fresh
            # empty story, without touching any old directory or PROD data.
            return await self._new_test_locked_outside(
                session_hash,
                expected_version=binding.test_workspace_version,
            )
        candidate = self._candidate_context(
            ExecutionContext(
                session_hash=session_hash,
                mode=Mode.TEST,
                story_id=story_id,
                story_root=candidate_root,
                request_id="req_" + utc_now(),
                test_workspace_version=binding.test_workspace_version,
            ),
            story_id,
        )
        result = await self.store.read_view(candidate)
        if result.ok:
            async with self.lock.acquire():
                sessions = self._read_all_locked()
                current = sessions.get(session_hash) or self._default_binding(session_hash)
                if current.test_workspace_state != WorkspaceState.READY:
                    return _fail(OperationStatus.TEST_CLEANING, "TEST_CLEANING", "test workspace is not ready")
                if current.test_story_id != story_id or current.test_workspace_version != binding.test_workspace_version:
                    return _fail(OperationStatus.STALE_WORKSPACE, "STALE_WORKSPACE", "test binding changed; retry")
                current.mode = Mode.TEST
                current.updated_at = utc_now()
                current.last_error = None
                sessions[session_hash] = current
                self._write_all_locked(sessions)
            return _ok({"story_id": story_id, "mode": Mode.TEST.value})
        if result.code == "STORY_MISSING" and not candidate_root.exists():
            return await self._new_test_locked_outside(
                session_hash,
                expected_version=binding.test_workspace_version,
            )
        if result.status != OperationStatus.REPAIR_REQUIRED:
            # Busy/IO failures are not evidence that the on-disk story is
            # damaged.  Keep the existing binding and report the real status.
            return _fail(
                result.status or OperationStatus.FAILED,
                result.code or "TEST_STORY_READ_FAILED",
                result.message or "test story could not be read",
            )
        # Existing binding is damaged.  Do not silently overwrite it.
        return _fail(OperationStatus.REPAIR_REQUIRED, "TEST_STORY_UNAVAILABLE", "test story is unavailable; use test new or test clean")

    async def new_test(self, unified_msg_origin: str, title: str | None = None) -> OperationResult:
        rejected = self._identity_gate(unified_msg_origin)
        if rejected is not None:
            return rejected
        session_hash = self.session_hash(unified_msg_origin)
        binding = await self.get_binding(unified_msg_origin)
        if binding.test_workspace_state != WorkspaceState.READY:
            return _fail(OperationStatus.TEST_CLEANING, "TEST_CLEANING", "test workspace is not ready")
        return await self._new_test_locked_outside(
            session_hash,
            title=title,
            expected_version=binding.test_workspace_version,
        )

    async def _new_test_locked_outside(
        self,
        session_hash: str,
        *,
        title: str | None = None,
        expected_version: int | None = None,
    ) -> OperationResult:
        if expected_version is None:
            async with self.lock.acquire():
                sessions = self._read_all_locked()
                binding = sessions.get(session_hash) or self._default_binding(session_hash)
                expected_version = binding.test_workspace_version
        workspace = WorkspaceScope(
            session_hash=session_hash,
            mode=Mode.TEST,
            root=self.layout.test_stories_root(session_hash),
        )
        created = await self.store.create_story(workspace, title or "测试故事")
        if not created.ok:
            return created
        story_id = created.data["story"]["story_id"]
        candidate_root = self.layout.test_story_root(session_hash, story_id)
        async with self.lock.acquire():
            sessions = self._read_all_locked()
            binding = sessions.get(session_hash) or self._default_binding(session_hash)
            if binding.test_workspace_state != WorkspaceState.READY:
                # A clean started during creation: remove only the candidate we
                # just made, never the old bound story.
                shutil.rmtree(candidate_root, ignore_errors=True)
                return _fail(OperationStatus.TEST_CLEANING, "TEST_CLEANING", "test workspace is not ready")
            if int(binding.test_workspace_version) != int(expected_version):
                # A clean completed while the candidate was being created.
                # The candidate is unbound and was written by this call only.
                shutil.rmtree(candidate_root, ignore_errors=True)
                return _fail(OperationStatus.STALE_WORKSPACE, "STALE_WORKSPACE", "test workspace changed; retry")
            if not candidate_root.exists():
                return _fail(OperationStatus.STALE_WORKSPACE, "STALE_WORKSPACE", "test story disappeared during bind")
            binding.test_story_id = story_id
            binding.mode = Mode.TEST
            binding.updated_at = utc_now()
            binding.last_error = None
            sessions[session_hash] = binding
            self._write_all_locked(sessions)
            self._version_cache[session_hash] = binding.test_workspace_version
        return _ok({"story_id": story_id, "mode": Mode.TEST.value}, status=OperationStatus.OK)

    async def clean_test(self, unified_msg_origin: str, *, confirmed: bool = False) -> OperationResult:
        rejected = self._identity_gate(unified_msg_origin)
        if rejected is not None:
            return rejected
        if not confirmed:
            return _fail(OperationStatus.INVALID_ARGUMENT, "CONFIRMATION_REQUIRED", "test clean requires confirmation")
        session_hash = self.session_hash(unified_msg_origin)
        async with self.lock.acquire():
            sessions = self._read_all_locked()
            binding = sessions.get(session_hash) or self._default_binding(session_hash)
            if binding.test_workspace_state == WorkspaceState.CLEANING:
                return _fail(OperationStatus.TEST_CLEANING, "TEST_CLEANING", "test workspace is already cleaning")
            new_version = binding.test_workspace_version + 1
            workspace = self.layout.test_workspace_root(session_hash)
            stories = workspace / "stories"
            deleting = self.layout.deleting_root(session_hash, new_version)
            # A never-used workspace has neither the current stories root nor
            # this clean's isolation directory.  It is not CLEANING: there is
            # no old workspace to isolate, so record the version bump and stay
            # READY without creating directories.  Use lexists so a dangling
            # symlink is never mistaken for a truly absent path.
            workspace_is_absent_or_dir = (
                not os.path.lexists(workspace)
            ) or workspace.is_dir()
            if (
                workspace_is_absent_or_dir
                and not os.path.lexists(stories)
                and not os.path.lexists(deleting)
            ):
                binding.test_workspace_version = new_version
                binding.test_workspace_state = WorkspaceState.READY
                binding.test_story_id = None
                binding.mode = Mode.PROD
                binding.updated_at = utc_now()
                binding.last_error = None
                sessions[session_hash] = binding
                self._write_all_locked(sessions)
                self._version_cache[session_hash] = new_version
                return _ok(
                    {"version": new_version, "state": WorkspaceState.READY.value, "empty": True}
                )
            binding.test_workspace_version = new_version
            binding.test_workspace_state = WorkspaceState.CLEANING
            binding.test_story_id = None
            binding.mode = Mode.PROD
            binding.updated_at = utc_now()
            binding.last_error = None
            sessions[session_hash] = binding
            self._write_all_locked(sessions)
            self._version_cache[session_hash] = new_version
        return await self._recover_workspace(session_hash, new_version)

    async def _recover_workspace(self, session_hash: str, version: int) -> OperationResult:
        workspace = self.layout.test_workspace_root(session_hash)
        stories = workspace / "stories"
        deleting = self.layout.deleting_root(session_hash, version)
        try:
            if stories.exists() and not stories.is_dir():
                return _fail(OperationStatus.REPAIR_REQUIRED, "CLEANING_AMBIGUOUS", "stories is not a directory")
            if deleting.exists() and not deleting.is_dir():
                return _fail(OperationStatus.REPAIR_REQUIRED, "CLEANING_AMBIGUOUS", "deleting path is not a directory")
            old_roots = []
            if stories.exists():
                for child in sorted(stories.iterdir(), key=lambda p: p.name):
                    if child.is_dir() and not child.name.startswith("."):
                        old_roots.append(canonical_path(child))
            # v4 §9.5: hold every old story lock while the old root is
            # renamed.  No session lock is held here, so no lock nesting.
            async with AsyncExitStack() as stack:
                for old_root in old_roots:
                    await stack.enter_async_context(self.store.locks.acquire(old_root))
                if deleting.exists():
                    if stories.exists():
                        if any(stories.iterdir()):
                            return _fail(OperationStatus.REPAIR_REQUIRED, "CLEANING_AMBIGUOUS", "new stories directory is not empty")
                        # already isolated and a clean empty current root exists
                    else:
                        stories.mkdir(parents=True, exist_ok=False)
                else:
                    if not stories.exists():
                        return _fail(OperationStatus.REPAIR_REQUIRED, "CLEANING_AMBIGUOUS", "old stories directory is missing")
                    os.replace(stories, deleting)
                    stories.mkdir(parents=True, exist_ok=False)
        except StoreError as exc:
            async with self.lock.acquire():
                sessions = self._read_all_locked()
                binding = sessions.get(session_hash)
                if binding:
                    binding.last_error = exc.message
                    binding.updated_at = utc_now()
                    sessions[session_hash] = binding
                    self._write_all_locked(sessions)
            return _fail(OperationStatus.PENDING, exc.code, exc.message)
        except OSError as exc:
            async with self.lock.acquire():
                sessions = self._read_all_locked()
                binding = sessions.get(session_hash)
                if binding:
                    binding.last_error = str(exc)
                    binding.updated_at = utc_now()
                    sessions[session_hash] = binding
                    self._write_all_locked(sessions)
            return _fail(OperationStatus.FAILED, "CLEANING_IO_FAILED", str(exc))

        async with self.lock.acquire():
            sessions = self._read_all_locked()
            binding = sessions.get(session_hash)
            if binding and binding.test_workspace_state == WorkspaceState.CLEANING and binding.test_workspace_version == version:
                binding.test_workspace_state = WorkspaceState.READY
                binding.test_story_id = None
                binding.mode = Mode.PROD
                binding.updated_at = utc_now()
                binding.last_error = None
                sessions[session_hash] = binding
                self._write_all_locked(sessions)
        return _ok({"version": version, "state": WorkspaceState.READY.value, "deleting": str(deleting)})

    async def _restore_bindings(self) -> list[dict[str, Any]]:
        """Restore each session independently after a plugin reload.

        A failure for one session is recorded on that session only.  This
        method never changes PROD to TEST or TEST to PROD merely because a
        story directory is missing or damaged.
        """
        async with self.lock.acquire():
            sessions = self._read_all_locked()
            snapshot = [
                (session_hash, binding.copy())
                for session_hash, binding in sessions.items()
            ]
        results: list[dict[str, Any]] = []
        for session_hash, binding in snapshot:
            try:
                result = await self._restore_binding(session_hash, binding)
            except Exception as exc:
                result = _fail(OperationStatus.FAILED, "BINDING_RESTORE_FAILED", str(exc))
                await self._record_binding_error(
                    session_hash,
                    binding.test_workspace_version,
                    f"BINDING_RESTORE_FAILED:{exc}",
                )
            results.append(
                {
                    "session_hash": session_hash,
                    "mode": binding.mode.value,
                    "status": result.status.value,
                    "code": result.code,
                    "message": result.message,
                }
            )
        return results

    async def _restore_binding(self, session_hash: str, binding: SessionBinding) -> OperationResult:
        if binding.test_workspace_state == WorkspaceState.CLEANING:
            # CLEANING recovery is handled by initialize()/_recover_workspace()
            # before this method.  Do not create a new test story here.
            return _ok({"state": "CLEANING"})

        if binding.mode == Mode.TEST:
            if not binding.test_story_id:
                if _is_damaged_marker(binding.last_error):
                    # A damaged story was deliberately unbound.  Keep TEST and
                    # the empty active binding until the user chooses new/clean.
                    return _ok({"state": "DAMAGED"})
                created = await self._new_test_locked_outside(
                    session_hash,
                    expected_version=binding.test_workspace_version,
                )
                if not created.ok:
                    await self._record_binding_error(
                        session_hash,
                        binding.test_workspace_version,
                        f"TEST_RESTORE_CREATE_FAILED:{created.code or created.status.value}",
                    )
                return created

            story_id = binding.test_story_id
            root = self.layout.test_story_root(session_hash, story_id)
            if not root.exists():
                created = await self._new_test_locked_outside(
                    session_hash,
                    expected_version=binding.test_workspace_version,
                )
                if not created.ok:
                    await self._record_binding_error(
                        session_hash,
                        binding.test_workspace_version,
                        f"TEST_RESTORE_CREATE_FAILED:{created.code or created.status.value}",
                    )
                return created
            candidate = self._candidate_context(
                ExecutionContext(
                    session_hash=session_hash,
                    mode=Mode.TEST,
                    story_id=story_id,
                    story_root=root,
                    request_id="req_restore_" + utc_now(),
                    test_workspace_version=binding.test_workspace_version,
                ),
                story_id,
            )
            viewed = await self.store.read_view(candidate)
            if viewed.ok:
                return _ok({"state": "TEST", "story_id": story_id})
            if viewed.code == "STORY_MISSING" and not root.exists():
                created = await self._new_test_locked_outside(
                    session_hash,
                    expected_version=binding.test_workspace_version,
                )
                if not created.ok:
                    await self._record_binding_error(
                        session_hash,
                        binding.test_workspace_version,
                        f"TEST_RESTORE_CREATE_FAILED:{created.code or created.status.value}",
                    )
                return created
            if viewed.status != OperationStatus.REPAIR_REQUIRED:
                # A busy or transient read failure is not a damaged story.
                # Keep the valid binding and surface the original status.
                await self._record_binding_error(
                    session_hash,
                    binding.test_workspace_version,
                    f"TEST_RESTORE_READ_FAILED:{viewed.code or viewed.status.value}",
                )
                return _fail(
                    viewed.status or OperationStatus.FAILED,
                    viewed.code or "TEST_RESTORE_READ_FAILED",
                    viewed.message or "test story could not be read during restore",
                )
            return await self._mark_test_story_damaged(
                session_hash,
                story_id,
                binding.test_workspace_version,
                viewed,
            )

        # PROD: keep the mode, but clear a missing/damaged active binding.  Do
        # not auto-select another story.
        if not binding.prod_story_id:
            return _ok({"state": "PROD"})
        prod_story_id = binding.prod_story_id
        root = self.layout.prod_story_root(session_hash, prod_story_id)
        if not os.path.lexists(root):
            if self.prod_binding_state(session_hash, prod_story_id) == "LEGACY_PENDING":
                # Ownership of the old global directory cannot be proven, so
                # the binding is kept untouched and no directory is read,
                # migrated, claimed or deleted.
                return _ok(
                    {"state": "LEGACY_PENDING", "story_id": prod_story_id},
                    message=LEGACY_PENDING_MESSAGE,
                )
            return await self._clear_prod_binding(
                session_hash,
                prod_story_id,
                "PROD_STORY_MISSING",
            )
        viewed = await self.store.read_view(
            ExecutionContext(
                session_hash=session_hash,
                mode=Mode.PROD,
                story_id=prod_story_id,
                story_root=root,
                request_id="req_restore_" + utc_now(),
            )
        )
        if viewed.ok:
            return _ok({"state": "PROD", "story_id": prod_story_id})
        if viewed.code == "STORY_MISSING" and not os.path.lexists(root):
            # The directory disappeared between the exists check and the
            # read.  This is an explicit missing binding, not a transient
            # failure.
            return await self._clear_prod_binding(
                session_hash,
                prod_story_id,
                "PROD_STORY_MISSING",
            )
        if viewed.status != OperationStatus.REPAIR_REQUIRED:
            # Busy, lock, ordinary I/O and other transient failures must not
            # clear a valid PROD binding or select another story.  Return the
            # real failure without writing any destructive state.
            return _fail(
                viewed.status or OperationStatus.FAILED,
                viewed.code or "PROD_STORY_READ_FAILED",
                viewed.message or "prod story could not be read during restore",
            )
        return await self._clear_prod_binding(
            session_hash,
            prod_story_id,
            viewed.code or viewed.status.value,
        )

    async def _mark_test_story_damaged(
        self,
        session_hash: str,
        story_id: str,
        version: int,
        result: OperationResult,
    ) -> OperationResult:
        marker = f"{TEST_DAMAGED_PREFIX}{story_id}:{result.code or result.status.value}"
        async with self.lock.acquire():
            sessions = self._read_all_locked()
            binding = sessions.get(session_hash)
            if binding is None:
                return _fail(OperationStatus.STALE_TURN, "STALE_TURN", "session binding disappeared")
            if binding.test_workspace_version != version or binding.test_story_id != story_id:
                return _fail(OperationStatus.STALE_WORKSPACE, "STALE_WORKSPACE", "test binding changed; retry")
            binding.test_story_id = None
            binding.mode = Mode.TEST
            binding.last_error = marker
            binding.updated_at = utc_now()
            sessions[session_hash] = binding
            self._write_all_locked(sessions)
            self._version_cache[session_hash] = binding.test_workspace_version
        return _ok(
            {"state": "DAMAGED", "story_id": story_id, "error": marker},
            message="test story is damaged; use test new or test clean",
        )

    async def _clear_prod_binding(self, session_hash: str, story_id: str, code: str) -> OperationResult:
        async with self.lock.acquire():
            sessions = self._read_all_locked()
            binding = sessions.get(session_hash)
            if binding is None:
                return _fail(OperationStatus.STALE_TURN, "STALE_TURN", "session binding disappeared")
            if binding.prod_story_id != story_id:
                return _fail(OperationStatus.STALE_WORKSPACE, "STALE_WORKSPACE", "prod binding changed; retry")
            binding.prod_story_id = None
            binding.mode = Mode.PROD
            if not _is_damaged_marker(binding.last_error):
                binding.last_error = f"PROD_STORY_UNAVAILABLE:{story_id}:{code}"
            binding.updated_at = utc_now()
            sessions[session_hash] = binding
            self._write_all_locked(sessions)
        return _ok({"state": "PROD_EMPTY", "story_id": story_id})

    async def _record_binding_error(self, session_hash: str, version: int, marker: str) -> None:
        async with self.lock.acquire():
            sessions = self._read_all_locked()
            binding = sessions.get(session_hash)
            if binding is None:
                return
            if binding.test_workspace_version != version or binding.mode != Mode.TEST:
                return
            if _is_damaged_marker(binding.last_error):
                return
            binding.last_error = marker
            binding.updated_at = utc_now()
            sessions[session_hash] = binding
            self._write_all_locked(sessions)

    async def _record_cleaning_recovery_failure(
        self,
        session_hash: str,
        version: int,
        exc: Exception,
    ) -> None:
        """Keep an unexpected CLEANING failure on its own session only.

        The binding stays in CLEANING so a later pass can safely retry; it is
        never guessed into READY and never allowed to affect another session.
        """
        async with self.lock.acquire():
            sessions = self._read_all_locked()
            binding = sessions.get(session_hash)
            if binding is None:
                return
            if (
                binding.test_workspace_state != WorkspaceState.CLEANING
                or binding.test_workspace_version != version
            ):
                return
            binding.last_error = f"CLEANING_RECOVERY_FAILED:{exc}"
            binding.updated_at = utc_now()
            sessions[session_hash] = binding
            self._write_all_locked(sessions)

    async def purge_deleting(self, unified_msg_origin: str, *, version: int | None = None) -> OperationResult:
        """Delete an isolated TEST workspace after an explicit successful clean.

        The reload path deliberately does not call this method; pending
        ``stories.deleting-<version>`` directories are never re-bound.
        """
        rejected = self._identity_gate(unified_msg_origin)
        if rejected is not None:
            return rejected
        session_hash = self.session_hash(unified_msg_origin)
        async with self.lock.acquire():
            sessions = self._read_all_locked()
            binding = sessions.get(session_hash)
            if binding is None:
                return _fail(OperationStatus.NOT_FOUND, "NO_SESSION_BINDING", "session binding not found")
            if binding.test_workspace_state == WorkspaceState.CLEANING:
                return _fail(OperationStatus.TEST_CLEANING, "TEST_CLEANING", "test workspace is cleaning")
            target_version = int(binding.test_workspace_version if version is None else version)
            if target_version != binding.test_workspace_version:
                return _fail(OperationStatus.STALE_WORKSPACE, "STALE_WORKSPACE", "test workspace changed; retry")
            deleting = self.layout.deleting_root(session_hash, target_version)
        if not os.path.lexists(deleting):
            return _ok({"version": target_version, "deleted": False})
        if not deleting.is_dir():
            return _fail(OperationStatus.PENDING, "CLEAN_DELETE_FAILED", "deleting path is not a directory")
        old_roots: list[Path] = []
        try:
            for child in sorted(deleting.iterdir(), key=lambda p: p.name):
                if child.is_dir() and not child.is_symlink() and not child.name.startswith("."):
                    try:
                        sid = validate_story_id(child.name)
                    except ValueError:
                        continue
                    old_roots.append(self.layout.test_story_root(session_hash, sid))
        except OSError as exc:
            return await self._record_delete_failure(session_hash, target_version, exc)

        # Re-use the old canonical story_root lock keys while deleting the
        # isolated directory.  This is the same ordering as the isolation step
        # and prevents a late old request from racing the deletion.
        delete_error: OSError | None = None
        async with AsyncExitStack() as stack:
            for old_root in old_roots:
                await stack.enter_async_context(self.store.locks.acquire(old_root))
            if int(self.current_test_workspace_version(session_hash)) != target_version:
                return _fail(OperationStatus.PENDING, "STALE_WORKSPACE", "test workspace changed; retry")
            if any(old_root.exists() for old_root in old_roots):
                return _fail(OperationStatus.PENDING, "CLEAN_DELETE_FAILED", "old story root still exists")
            try:
                shutil.rmtree(deleting)
            except OSError as exc:
                # Record the failure only after releasing the old story locks;
                # session_lock and story_lock must not nest.
                delete_error = exc
        if delete_error is not None:
            return await self._record_delete_failure(session_hash, target_version, delete_error)
        async with self.lock.acquire():
            sessions = self._read_all_locked()
            binding = sessions.get(session_hash)
            if binding is not None and binding.test_workspace_version == target_version:
                if binding.last_error and binding.last_error.startswith(TEST_DELETE_FAILED_PREFIX):
                    binding.last_error = None
                    binding.updated_at = utc_now()
                    sessions[session_hash] = binding
                    self._write_all_locked(sessions)
        return _ok({"version": target_version, "deleted": True, "path": str(deleting)})

    async def _record_delete_failure(self, session_hash: str, version: int, exc: Exception) -> OperationResult:
        marker = f"{TEST_DELETE_FAILED_PREFIX}{version}:{exc}"
        async with self.lock.acquire():
            sessions = self._read_all_locked()
            binding = sessions.get(session_hash)
            if binding is not None and binding.test_workspace_version == version:
                binding.last_error = marker
                binding.updated_at = utc_now()
                sessions[session_hash] = binding
                self._write_all_locked(sessions)
        return OperationResult(
            OperationStatus.PENDING,
            "CLEAN_DELETE_FAILED",
            str(exc),
            retryable=True,
        )

    async def recover_all_cleaning(self) -> OperationResult:
        async with self.lock.acquire():
            sessions = self._read_all_locked()
            pending = [
                (key, binding.test_workspace_version)
                for key, binding in sessions.items()
                if binding.test_workspace_state == WorkspaceState.CLEANING
            ]
        results = []
        for session_hash, version in pending:
            try:
                result = await self._recover_workspace(session_hash, version)
            except Exception as exc:
                await self._record_cleaning_recovery_failure(session_hash, version, exc)
                result = _fail(
                    OperationStatus.FAILED,
                    "CLEANING_RECOVERY_FAILED",
                    str(exc),
                )
            results.append(result)
        return _ok({"recovered": results})

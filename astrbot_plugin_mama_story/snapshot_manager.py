"""Snapshot list, validation and generation-based restore for Mama Story.

The manager never overwrites the active generation.  Restore builds a complete
new generation, verifies it against the snapshot manifest, and only then
atomically replaces ``active.json``.  Startup selection remains exclusively
owned by :class:`StoryStore` and always trusts ``active.json``.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
import uuid
from pathlib import Path
from typing import Any

from .atomic import atomic_write_json, read_json
from .models import ActivePointer, ExecutionContext, SnapshotManifest
from .paths import canonical_path, is_within, utc_now, validate_generation
from .status import CorruptDataError, OperationResult, OperationStatus, StoreError
from .story_store import StoryStore, secure_snapshot_root

SUPPORTED_SNAPSHOT_SCHEMA_VERSIONS = {1}
REQUIRED_SNAPSHOT_FILES = ("state.json", "history.jsonl")


def _ok(data: dict[str, Any] | None = None, *, status=OperationStatus.OK, message="") -> OperationResult:
    return OperationResult(status=status, code="", message=message, data=data or {})


def _fail(
    status: OperationStatus,
    code: str,
    message: str,
    *,
    data: dict[str, Any] | None = None,
) -> OperationResult:
    return OperationResult(status=status, code=code, message=message, data=data or {})


def _validate_snapshot_id(snapshot_id: str) -> str:
    value = str(snapshot_id or "").strip()
    if not value or value in {".", ".."}:
        raise ValueError("snapshot_id must not be empty")
    if len(value) > 128:
        raise ValueError("snapshot_id is too long")
    if any(ch not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-" for ch in value):
        raise ValueError("snapshot_id contains unsafe characters")
    if not value[0].isalnum():
        raise ValueError("snapshot_id must start with an alphanumeric character")
    return value


def _file_digest(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


class SnapshotManager:
    def __init__(self, store: StoryStore) -> None:
        self.store = store

    # ------------------------------------------------------------------
    # Creation (delegates to the already verified StoryStore implementation)
    # ------------------------------------------------------------------
    async def create(self, scope: ExecutionContext, label: str = "") -> OperationResult:
        try:
            # The manager layer checks too; StoryStore repeats the check
            # immediately before its own directory writes so other callers
            # cannot bypass it.
            secure_snapshot_root(self.store._story_root(scope))
        except StoreError as exc:
            return _fail(exc.status or OperationStatus.FAILED, exc.code, exc.message)
        result = await self.store.create_snapshot(scope, label)
        if result.ok:
            manifest = result.data.get("manifest") or {}
            result.data.setdefault("snapshot_id", manifest.get("snapshot_id"))
            result.data.setdefault("created_at", manifest.get("created_at"))
            result.data.setdefault("label", manifest.get("label"))
            result.data.setdefault("source_generation", manifest.get("source_generation"))
            result.data.setdefault("files", manifest.get("files") or {})
        return result

    # ------------------------------------------------------------------
    # Listing / validation
    # ------------------------------------------------------------------
    def _snapshot_root(self, story_root: Path, snapshot_id: str) -> Path:
        snapshots_root = secure_snapshot_root(story_root)
        candidate = canonical_path(snapshots_root / _validate_snapshot_id(snapshot_id))
        if not is_within(candidate, snapshots_root):
            raise ValueError("snapshot path escapes story root")
        return candidate

    def _read_manifest(self, snapshot_dir: Path) -> SnapshotManifest:
        manifest_path = snapshot_dir / "manifest.json"
        if not manifest_path.exists():
            raise CorruptDataError("SNAPSHOT_MANIFEST_MISSING", f"manifest is missing: {snapshot_dir.name}")
        try:
            raw = read_json(manifest_path)
            manifest = SnapshotManifest.from_dict(raw)
        except StoreError:
            raise
        except Exception as exc:
            raise CorruptDataError(
                "SNAPSHOT_MANIFEST_INVALID",
                f"invalid manifest for {snapshot_dir.name}: {exc}",
            ) from exc
        if manifest.snapshot_id != snapshot_dir.name:
            raise CorruptDataError(
                "SNAPSHOT_ID_MISMATCH",
                "manifest snapshot_id does not match its directory name",
            )
        return manifest

    def _validate_snapshot_locked(
        self,
        story_root: Path,
        story_id: str,
        snapshot_id: str,
    ) -> SnapshotManifest:
        snapshot_dir = self._snapshot_root(story_root, snapshot_id)
        if not snapshot_dir.exists() or not snapshot_dir.is_dir():
            raise CorruptDataError("SNAPSHOT_MISSING", f"snapshot is missing: {snapshot_id}")
        manifest = self._read_manifest(snapshot_dir)
        if manifest.story_id != story_id:
            raise CorruptDataError("SNAPSHOT_STORY_MISMATCH", "snapshot belongs to another story")
        if manifest.schema_version not in SUPPORTED_SNAPSHOT_SCHEMA_VERSIONS:
            raise CorruptDataError(
                "SNAPSHOT_SCHEMA_UNSUPPORTED",
                f"unsupported snapshot schema: {manifest.schema_version}",
            )
        try:
            validate_generation(manifest.source_generation)
        except ValueError as exc:
            raise CorruptDataError("SNAPSHOT_GENERATION_INVALID", str(exc)) from exc

        for name in REQUIRED_SNAPSHOT_FILES:
            if name not in manifest.files:
                raise CorruptDataError("SNAPSHOT_FILE_MISSING", f"manifest does not list {name}")
            path = canonical_path(snapshot_dir / name)
            if not is_within(path, snapshot_dir):
                raise CorruptDataError("SNAPSHOT_PATH_INVALID", f"unsafe file entry: {name}")
            if not path.is_file():
                raise CorruptDataError("SNAPSHOT_FILE_MISSING", f"snapshot file is missing: {name}")
            info = manifest.files.get(name)
            if not isinstance(info, dict):
                raise CorruptDataError("SNAPSHOT_FILE_INVALID", f"invalid manifest entry: {name}")
            try:
                expected_size = int(info.get("size"))
                expected_sha = str(info.get("sha256") or "").lower()
            except (TypeError, ValueError) as exc:
                raise CorruptDataError("SNAPSHOT_FILE_INVALID", f"invalid size/hash for {name}") from exc
            if expected_size < 0 or len(expected_sha) != 64:
                raise CorruptDataError("SNAPSHOT_FILE_INVALID", f"invalid size/hash for {name}")
            actual_sha, actual_size = _file_digest(path)
            if actual_size != expected_size:
                raise CorruptDataError("SNAPSHOT_SIZE_MISMATCH", f"size mismatch for {name}")
            if actual_sha != expected_sha:
                raise CorruptDataError("SNAPSHOT_HASH_MISMATCH", f"sha256 mismatch for {name}")

        state_path = snapshot_dir / "state.json"
        try:
            state = self.store._read_state(state_path)
        except StoreError as exc:
            raise CorruptDataError(exc.code, exc.message) from exc
        if state.story_id != story_id:
            raise CorruptDataError("SNAPSHOT_STATE_STORY_MISMATCH", "snapshot state belongs to another story")
        if state.schema_version not in SUPPORTED_SNAPSHOT_SCHEMA_VERSIONS:
            raise CorruptDataError(
                "SNAPSHOT_STATE_SCHEMA_UNSUPPORTED",
                f"unsupported state schema: {state.schema_version}",
            )
        return manifest

    async def list(self, scope: ExecutionContext) -> OperationResult:
        try:
            root = self.store._story_root(scope)
            async with self.store.locks.acquire(root):
                if not root.exists():
                    return _fail(OperationStatus.NOT_FOUND, "STORY_MISSING", "story directory is missing")
                snapshots_root = secure_snapshot_root(root)
                if not snapshots_root.exists():
                    return _ok({"snapshots": [], "errors": []})
                entries: list[dict[str, Any]] = []
                errors: list[dict[str, str]] = []
                for child in sorted(snapshots_root.iterdir(), key=lambda item: item.name):
                    if not child.is_dir() or child.name.endswith(".tmp"):
                        continue
                    entry: dict[str, Any] = {
                        "snapshot_id": child.name,
                        "created_at": "",
                        "label": "",
                        "source_generation": "",
                        "schema_version": None,
                        "available": False,
                    }
                    try:
                        manifest = self._validate_snapshot_locked(root, scope.story_id, child.name)
                        entry.update(
                            {
                                "created_at": manifest.created_at,
                                "label": manifest.label,
                                "source_generation": manifest.source_generation,
                                "schema_version": manifest.schema_version,
                                "available": True,
                            }
                        )
                    except Exception as exc:
                        entry["error"] = str(exc)
                        errors.append({"snapshot_id": child.name, "error": str(exc)})
                    entries.append(entry)
                return _ok({"snapshots": entries, "errors": errors})
        except StoreError as exc:
            return _fail(exc.status or OperationStatus.FAILED, exc.code, exc.message)
        except ValueError as exc:
            return _fail(OperationStatus.INVALID_ARGUMENT, "INVALID_SNAPSHOT_ID", str(exc))
        except Exception as exc:
            return _fail(OperationStatus.FAILED, "SNAPSHOT_LIST_FAILED", str(exc))

    async def validate(self, scope: ExecutionContext, snapshot_id: str) -> OperationResult:
        try:
            root = self.store._story_root(scope)
            async with self.store.locks.acquire(root):
                if not root.exists():
                    return _fail(OperationStatus.NOT_FOUND, "STORY_MISSING", "story directory is missing")
                manifest = self._validate_snapshot_locked(root, scope.story_id, snapshot_id)
            return _ok({"valid": True, "manifest": manifest.as_dict()})
        except StoreError as exc:
            return _fail(exc.status or OperationStatus.REPAIR_REQUIRED, exc.code, exc.message)
        except ValueError as exc:
            return _fail(OperationStatus.INVALID_ARGUMENT, "INVALID_SNAPSHOT_ID", str(exc))
        except Exception as exc:
            return _fail(OperationStatus.FAILED, "SNAPSHOT_VALIDATE_FAILED", str(exc))

    # ------------------------------------------------------------------
    # Restore
    # ------------------------------------------------------------------
    def _new_generation(self, story_root: Path) -> str:
        generations = story_root / "generations"
        generations.mkdir(parents=True, exist_ok=True)
        for _ in range(100):
            candidate = f"g-{uuid.uuid4().int % 1_000_000:06d}"
            if not (generations / candidate).exists():
                return candidate
        raise StoreError("GENERATION_ALLOC_FAILED", "cannot allocate a new generation directory")

    def _copy_file(self, source: Path, target: Path) -> None:
        with source.open("rb") as src, target.open("wb") as dst:
            shutil.copyfileobj(src, dst, 1024 * 1024)
            dst.flush()
            os.fsync(dst.fileno())

    def _write_active_pointer(self, active_path: Path, pointer: ActivePointer) -> None:
        atomic_write_json(active_path, pointer.to_dict(), create_parent=False)

    def _post_pointer_replaced(self, generation: str) -> None:
        """Test seam for the crash-after-active.json-replacement case."""

    def _verify_new_generation(
        self,
        generation_dir: Path,
        manifest: SnapshotManifest,
    ) -> None:
        for name in REQUIRED_SNAPSHOT_FILES:
            path = generation_dir / name
            if not path.is_file():
                raise CorruptDataError("RESTORE_FILE_MISSING", f"new generation is missing {name}")
            actual_sha, actual_size = _file_digest(path)
            info = manifest.files[name]
            if actual_size != int(info["size"]):
                raise CorruptDataError("RESTORE_SIZE_MISMATCH", f"new generation size mismatch for {name}")
            if actual_sha != str(info["sha256"]).lower():
                raise CorruptDataError("RESTORE_HASH_MISMATCH", f"new generation hash mismatch for {name}")

    async def restore(
        self,
        scope: ExecutionContext,
        snapshot_id: str,
        *,
        confirmed: bool = False,
    ) -> OperationResult:
        if not confirmed:
            return _fail(
                OperationStatus.INVALID_ARGUMENT,
                "CONFIRMATION_REQUIRED",
                "snapshot restore requires explicit confirmation",
            )
        new_generation = ""
        new_generation_dir: Path | None = None
        switched = False
        try:
            root = self.store._story_root(scope)
            # Reject an unsafe snapshot root before touching active.json or
            # performing pending recovery.
            secure_snapshot_root(root)
            async with self.store.locks.acquire(root):
                secure_snapshot_root(root)
                view = self.store._load_view_locked(root, scope.story_id, recover=True)
                manifest = self._validate_snapshot_locked(root, scope.story_id, snapshot_id)
                snapshot_dir = self._snapshot_root(root, snapshot_id)

                new_generation = self._new_generation(root)
                new_generation_dir = self.store._generation_dir(root, new_generation)
                new_generation_dir.mkdir(parents=True, exist_ok=False)
                try:
                    for name in REQUIRED_SNAPSHOT_FILES:
                        self._copy_file(snapshot_dir / name, new_generation_dir / name)
                    self._verify_new_generation(new_generation_dir, manifest)
                    # Verify the complete generation with the store's own
                    # invariant checker before publishing the pointer.  The
                    # new generation never receives pending_turn.json, so
                    # recover=True only adds the state/history tail check.
                    self.store._validate_generation_locked(
                        root,
                        scope.story_id,
                        new_generation,
                        recover=True,
                    )
                    _fsync_dir(new_generation_dir)
                    _fsync_dir(new_generation_dir.parent)
                except Exception:
                    shutil.rmtree(new_generation_dir, ignore_errors=True)
                    new_generation_dir = None
                    raise

                pointer = ActivePointer(
                    schema_version=view.pointer.schema_version,
                    story_id=scope.story_id,
                    generation=new_generation,
                    previous_generation=view.generation,
                    commit_id="c_restore_" + uuid.uuid4().hex,
                    committed_at=utc_now(),
                )
                self._write_active_pointer(root / "active.json", pointer)
                switched = True
                self._post_pointer_replaced(new_generation)
            return _ok(
                {
                    "snapshot_id": snapshot_id,
                    "restored_generation": new_generation,
                    "previous_generation": view.generation,
                    "manifest": manifest.as_dict(),
                },
                message="snapshot restored into a new generation",
            )
        except StoreError as exc:
            if switched:
                return _fail(
                    OperationStatus.PENDING,
                    "RESTORE_POINTER_COMMITTED",
                    exc.message,
                    data={
                        "snapshot_id": snapshot_id,
                        "restored_generation": new_generation,
                    },
                )
            return _fail(exc.status or OperationStatus.FAILED, exc.code, exc.message)
        except asyncio.CancelledError:
            # A cancelled restore is treated like a process stop: if the
            # pointer was not replaced, the old pointer is still authoritative.
            if not switched and new_generation_dir is not None:
                shutil.rmtree(new_generation_dir, ignore_errors=True)
            raise
        except Exception as exc:
            if switched:
                return _fail(
                    OperationStatus.PENDING,
                    "RESTORE_POINTER_COMMITTED",
                    f"{type(exc).__name__}: {exc}",
                    data={
                        "snapshot_id": snapshot_id,
                        "restored_generation": new_generation,
                    },
                )
            if new_generation_dir is not None:
                shutil.rmtree(new_generation_dir, ignore_errors=True)
            return _fail(OperationStatus.FAILED, "SNAPSHOT_RESTORE_FAILED", f"{type(exc).__name__}: {exc}")

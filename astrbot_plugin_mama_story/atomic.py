"""Atomic file helpers used by the stage-1 store."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

from .status import CorruptDataError, StoreError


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


def atomic_write_bytes(path: Path, payload: bytes, *, create_parent: bool = False) -> None:
    path = Path(path)
    parent = path.parent
    if not parent.exists():
        if not create_parent:
            raise StoreError("PARENT_MISSING", f"parent directory is missing: {parent}")
        parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        _fsync_dir(parent)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def atomic_write_text(path: Path, text: str, *, create_parent: bool = False) -> None:
    atomic_write_bytes(path, text.encode("utf-8"), create_parent=create_parent)


def atomic_write_json(path: Path, data: Any, *, create_parent: bool = False) -> None:
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    atomic_write_text(path, payload, create_parent=create_parent)


def read_json(path: Path) -> Any:
    path = Path(path)
    if not path.exists():
        raise StoreError("MISSING_FILE", f"file is missing: {path}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise CorruptDataError("CORRUPT_JSON", f"cannot parse JSON {path}: {exc}") from exc


def read_json_or_none(path: Path) -> Any | None:
    if not Path(path).exists():
        return None
    return read_json(path)


def backup_corrupt_file(path: Path) -> Path | None:
    """Back up a corrupt runtime file without deleting it.

    The caller decides whether to start from an empty state.  The returned path
    is the backup, or None when the source file does not exist.
    """
    path = Path(path)
    if not path.exists():
        return None
    suffix = ".corrupt"
    index = 0
    while True:
        candidate = path.with_name(path.name + suffix + ("" if index == 0 else f"-{index}"))
        if not candidate.exists():
            break
        index += 1
    try:
        os.replace(path, candidate)
        return candidate
    except OSError:
        shutil.copy2(path, candidate)
        try:
            path.unlink()
        except OSError:
            pass
        return candidate


def fsync_file(path: Path) -> None:
    # Windows FlushFileBuffers requires a writable handle; opening read-only
    # and calling fsync raises EBADF there.
    with open(path, "rb+") as handle:
        os.fsync(handle.fileno())

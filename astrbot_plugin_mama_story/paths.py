"""Canonical path rules for Mama Story stage 1.

The store never accepts a raw path from a caller.  Every story root is derived
from a validated mode, session hash and story id, then canonicalised before it
is used as a lock/slot key.
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

STORY_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
SCRIPT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
SESSION_HASH_RE = re.compile(r"^[0-9a-f]{32}$")
GENERATION_RE = re.compile(r"^g-\d{6}$")
SAFE_LEAF_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")

# Unified message origin (UMO) contract.  AstrBot builds the string as
# ``platform_id:message_type:session_id`` (message_session.py:18-19); this
# plugin accepts only that exact three-segment shape and only private chat for
# the PROD story space.
FRIEND_MESSAGE = "FriendMessage"
GROUP_MESSAGE = "GroupMessage"
OTHER_MESSAGE = "OtherMessage"
MESSAGE_TYPES = frozenset({FRIEND_MESSAGE, GROUP_MESSAGE, OTHER_MESSAGE})
MAX_UMO_LENGTH = 512


class IdentityError(ValueError):
    """A rejected session identity.

    ``code`` is one of ``IDENTITY_MISSING``, ``IDENTITY_MALFORMED``,
    ``IDENTITY_CONTROL_CHAR``, ``IDENTITY_TOO_LONG`` or ``ENTRY_NOT_SUPPORTED``
    (the last one means the identity is well formed but its message type is not
    allowed to reach the PROD story space).
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def parse_identity(unified_msg_origin: str | None) -> str:
    """Return the stripped UMO when it has exactly three legal segments.

    Only whitespace stripping is applied; case, Unicode form and every other
    character are preserved so that an already-valid identity keeps the exact
    hash it had before this validation existed.
    """
    value = "" if unified_msg_origin is None else str(unified_msg_origin)
    value = value.strip()
    if not value:
        raise IdentityError("IDENTITY_MISSING", "会话身份缺失")
    if len(value) > MAX_UMO_LENGTH:
        raise IdentityError("IDENTITY_TOO_LONG", "会话身份过长")
    if any(ord(ch) < 32 for ch in value):
        raise IdentityError("IDENTITY_CONTROL_CHAR", "会话身份包含控制字符")
    if value.count(":") != 2:
        raise IdentityError("IDENTITY_MALFORMED", "会话身份格式不正确")
    platform_id, message_type, session_id = value.split(":")
    if not platform_id or not session_id:
        raise IdentityError("IDENTITY_MALFORMED", "会话身份格式不正确")
    if platform_id != platform_id.strip() or session_id != session_id.strip():
        raise IdentityError("IDENTITY_MALFORMED", "会话身份格式不正确")
    if message_type not in MESSAGE_TYPES:
        raise IdentityError("IDENTITY_MALFORMED", "会话身份格式不正确")
    return value


def identity_message_type(identity: str) -> str:
    return identity.split(":")[1]


def require_prod_identity(unified_msg_origin: str | None) -> str:
    """Structural validation plus the message-type policy for every mode.

    FIX-01: the same rule covers PROD and TEST.  Only a legal three-segment
    ``FriendMessage`` UMO may reach any story workspace.
    """
    identity = parse_identity(unified_msg_origin)
    if identity_message_type(identity) != FRIEND_MESSAGE:
        raise IdentityError("ENTRY_NOT_SUPPORTED", "仅私聊会话可以使用故事功能")
    return identity


def session_hash_for(unified_msg_origin: str) -> str:
    value = str(unified_msg_origin or "").strip()
    if not value:
        raise ValueError("unified_msg_origin must not be empty")
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:32]


def validate_story_id(story_id: str) -> str:
    value = str(story_id or "").strip()
    if not STORY_ID_RE.fullmatch(value):
        raise ValueError("story_id must match [a-z0-9][a-z0-9_-]{0,63}")
    return value


def validate_script_id(script_id: str) -> str:
    value = str(script_id or "").strip()
    if not SCRIPT_ID_RE.fullmatch(value):
        raise ValueError("script_id must match [a-z0-9][a-z0-9_-]{0,63}")
    return value


def validate_session_hash(session_hash: str) -> str:
    value = str(session_hash or "").strip().lower()
    if not SESSION_HASH_RE.fullmatch(value):
        raise ValueError("session_hash must be 32 lowercase hex characters")
    return value


def validate_generation(generation: str) -> str:
    value = str(generation or "").strip()
    if not GENERATION_RE.fullmatch(value):
        raise ValueError("generation must match g-NNNNNN")
    return value


def canonical_path(path: Path | str) -> Path:
    """Return an absolute canonical path without requiring existence."""
    return Path(os.path.realpath(os.path.abspath(os.fspath(path))))


def lock_key(path: Path | str) -> str:
    """Canonical key for a lock/slot.  Windows paths are case-insensitive."""
    return os.path.normcase(str(canonical_path(path)))


def is_within(path: Path | str, parent: Path | str) -> bool:
    candidate = canonical_path(path)
    root = canonical_path(parent)
    try:
        return os.path.commonpath([str(candidate), str(root)]) == str(root)
    except ValueError:
        return False


@dataclass(frozen=True, slots=True)
class StorageLayout:
    data_root: Path

    def __post_init__(self) -> None:
        object.__setattr__(self, "data_root", canonical_path(self.data_root))

    @property
    def runtime_dir(self) -> Path:
        return self.data_root / "runtime"

    @property
    def sessions_path(self) -> Path:
        return self.runtime_dir / "sessions.json"

    @property
    def prod_root(self) -> Path:
        return self.data_root / "prod"

    @property
    def prod_sessions_root(self) -> Path:
        """Parent of every identity partition: ``prod/sessions``."""
        return self.prod_root / "sessions"

    @property
    def legacy_prod_stories_root(self) -> Path:
        """The pre-isolation global story root: ``prod/stories``.

        This path is never a workspace.  It exists only so recovery can tell a
        legacy story (ownership unconfirmed) from a truly missing one.
        """
        return self.prod_root / "stories"

    @property
    def test_root(self) -> Path:
        return self.data_root / "test"

    @property
    def test_sessions_root(self) -> Path:
        return self.test_root / "sessions"

    def ensure_base_dirs(self) -> None:
        """Create only identity-neutral containers, never a story partition.

        ``prod/sessions/<hash>/stories`` is created lazily by the first
        ``create_story`` of that identity, so starting the plugin never
        reserves a story space for anybody.
        """
        for path in (
            self.runtime_dir,
            self.test_sessions_root,
        ):
            path.mkdir(parents=True, exist_ok=True)

    def prod_workspace_root(self, session_hash: str) -> Path:
        session_hash = validate_session_hash(session_hash)
        return canonical_path(self.prod_sessions_root / session_hash)

    def prod_stories_root(self, session_hash: str) -> Path:
        return canonical_path(self.prod_workspace_root(session_hash) / "stories")

    def prod_story_root(self, session_hash: str, story_id: str) -> Path:
        story_id = validate_story_id(story_id)
        return canonical_path(self.prod_stories_root(session_hash) / story_id)

    def legacy_prod_story_root(self, story_id: str) -> Path:
        """Read-only locator for the legacy global layout (ownership unknown)."""
        story_id = validate_story_id(story_id)
        return canonical_path(self.legacy_prod_stories_root / story_id)

    def test_workspace_root(self, session_hash: str) -> Path:
        session_hash = validate_session_hash(session_hash)
        return canonical_path(self.test_sessions_root / session_hash)

    def test_stories_root(self, session_hash: str) -> Path:
        return canonical_path(self.test_workspace_root(session_hash) / "stories")

    def test_story_root(self, session_hash: str, story_id: str) -> Path:
        story_id = validate_story_id(story_id)
        return canonical_path(self.test_stories_root(session_hash) / story_id)

    def deleting_root(self, session_hash: str, version: int) -> Path:
        if version < 0:
            raise ValueError("test workspace version must be non-negative")
        return canonical_path(
            self.test_workspace_root(session_hash) / f"stories.deleting-{int(version)}"
        )

    def validate_story_root(self, mode: str, session_hash: str, story_id: str, root: Path | str) -> Path:
        story_id = validate_story_id(story_id)
        if mode == "PROD":
            expected_parent = self.prod_stories_root(session_hash)
            expected = self.prod_story_root(session_hash, story_id)
        elif mode == "TEST":
            expected_parent = self.test_stories_root(session_hash)
            expected = self.test_story_root(session_hash, story_id)
        else:
            raise ValueError("mode must be PROD or TEST")
        candidate = canonical_path(root)
        if candidate != expected:
            raise ValueError("story_root does not match mode/session/story identity")
        if not is_within(candidate, expected_parent):
            raise ValueError("story_root escapes its workspace root")
        return candidate

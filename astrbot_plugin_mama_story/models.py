"""Data contracts for Mama Story stage 1."""

from __future__ import annotations

import copy
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from .paths import canonical_path, utc_now, validate_story_id


class Mode(str, Enum):
    PROD = "PROD"
    TEST = "TEST"


class WorkspaceState(str, Enum):
    READY = "READY"
    CLEANING = "CLEANING"


class StoryStatus(str, Enum):
    ACTIVE = "ACTIVE"
    PAUSED = "PAUSED"
    ARCHIVED = "ARCHIVED"


class TurnPhase(str, Enum):
    PREPARED = "prepared"
    STATE_WRITTEN = "state_written"
    COMMITTED = "committed"


def _now() -> str:
    return utc_now()


def new_story_id() -> str:
    return "story_" + datetime.now(timezone.utc).strftime("%Y%m%d") + "_" + uuid.uuid4().hex[:8]


@dataclass(frozen=True, slots=True)
class WorkspaceScope:
    session_hash: str
    mode: Mode
    root: Path

    def __post_init__(self) -> None:
        object.__setattr__(self, "mode", Mode(self.mode))
        object.__setattr__(self, "root", canonical_path(self.root))


@dataclass(frozen=True, slots=True)
class ExecutionContext:
    session_hash: str
    mode: Mode
    story_id: str
    story_root: Path
    request_id: str
    test_workspace_version: int = 0
    event_id: str | None = None
    created_at: str = field(default_factory=_now)

    def __post_init__(self) -> None:
        object.__setattr__(self, "mode", Mode(self.mode))
        object.__setattr__(self, "story_id", validate_story_id(self.story_id))
        object.__setattr__(self, "story_root", canonical_path(self.story_root))

    def as_dict(self) -> dict[str, Any]:
        return {
            "session_hash": self.session_hash,
            "mode": self.mode.value,
            "story_id": self.story_id,
            "story_root": str(self.story_root),
            "request_id": self.request_id,
            "test_workspace_version": self.test_workspace_version,
            "event_id": self.event_id,
            "created_at": self.created_at,
        }


@dataclass(slots=True)
class SessionBinding:
    session_hash: str
    mode: Mode = Mode.PROD
    prod_story_id: str | None = None
    test_story_id: str | None = None
    test_workspace_version: int = 0
    test_workspace_state: WorkspaceState = WorkspaceState.READY
    updated_at: str = field(default_factory=_now)
    last_error: str | None = None

    def __post_init__(self) -> None:
        self.mode = Mode(self.mode)
        self.test_workspace_version = max(0, int(self.test_workspace_version or 0))
        self.test_workspace_state = WorkspaceState(self.test_workspace_state)
        if self.prod_story_id:
            self.prod_story_id = validate_story_id(self.prod_story_id)
        if self.test_story_id:
            self.test_story_id = validate_story_id(self.test_story_id)

    @classmethod
    def from_dict(cls, session_hash: str, raw: dict[str, Any] | None) -> "SessionBinding":
        raw = raw or {}
        return cls(
            session_hash=session_hash,
            mode=raw.get("mode", Mode.PROD.value),
            prod_story_id=raw.get("prod_story_id"),
            test_story_id=raw.get("test_story_id"),
            test_workspace_version=raw.get("test_workspace_version", 0),
            test_workspace_state=raw.get("test_workspace_state", WorkspaceState.READY.value),
            updated_at=raw.get("updated_at") or _now(),
            last_error=raw.get("last_error"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode.value,
            "prod_story_id": self.prod_story_id,
            "test_story_id": self.test_story_id,
            "test_workspace_version": self.test_workspace_version,
            "test_workspace_state": self.test_workspace_state.value,
            "updated_at": self.updated_at,
            "last_error": self.last_error,
        }

    def copy(self) -> "SessionBinding":
        return copy.deepcopy(self)


@dataclass(slots=True)
class StoryMeta:
    story_id: str
    title: str
    status: StoryStatus = StoryStatus.ACTIVE
    schema_version: int = 1
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)
    turn_count: int = 0
    script_id: str = ""

    @classmethod
    def from_state(cls, state: "StoryState") -> "StoryMeta":
        meta = state.meta or {}
        return cls(
            story_id=state.story_id,
            title=str(meta.get("title") or ""),
            status=StoryStatus(meta.get("status", StoryStatus.ACTIVE.value)),
            schema_version=int(state.schema_version),
            created_at=str(meta.get("created_at") or ""),
            updated_at=str(meta.get("updated_at") or ""),
            turn_count=int(meta.get("turn_count") or 0),
            script_id=str(meta.get("script_id") or ""),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "story_id": self.story_id,
            "title": self.title,
            "status": self.status.value,
            "schema_version": self.schema_version,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "turn_count": self.turn_count,
            "script_id": self.script_id,
        }


@dataclass(slots=True)
class StoryState:
    story_id: str
    meta: dict[str, Any] = field(default_factory=dict)
    plot: dict[str, Any] = field(default_factory=dict)
    facts: list[dict[str, Any]] = field(default_factory=list)
    candidates: list[dict[str, Any]] = field(default_factory=list)
    lore: list[dict[str, Any]] = field(default_factory=list)
    summary: dict[str, Any] = field(default_factory=dict)
    recent_turns: list[dict[str, Any]] = field(default_factory=list)
    last_turn_id: str | None = None
    revision: int = 1
    schema_version: int = 1

    def __post_init__(self) -> None:
        self.story_id = validate_story_id(self.story_id)
        self.revision = max(1, int(self.revision or 1))
        self.schema_version = max(1, int(self.schema_version or 1))

    @classmethod
    def new(cls, story_id: str, title: str) -> "StoryState":
        now = _now()
        return cls(
            story_id=story_id,
            meta={
                "title": title,
                "status": StoryStatus.ACTIVE.value,
                "created_at": now,
                "updated_at": now,
                "turn_count": 0,
            },
            plot={
                "scene": "",
                "phase": "",
                "location": "",
                "open_threads": [],
                "pending_confirmations": [],
                "ongoing_events": [],
            },
            summary={
                "text": "",
                "last_turn_id": None,
                "last_history_offset": 0,
                "last_summary_turn_count": 0,
                "updated_at": None,
                "stale": False,
            },
            last_turn_id=None,
            revision=1,
        )

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "StoryState":
        if not isinstance(raw, dict):
            raise ValueError("state must be an object")
        return cls(
            story_id=raw.get("story_id", ""),
            meta=copy.deepcopy(raw.get("meta") or {}),
            plot=copy.deepcopy(raw.get("plot") or {}),
            facts=copy.deepcopy(raw.get("facts") or []),
            candidates=copy.deepcopy(raw.get("candidates") or []),
            lore=copy.deepcopy(raw.get("lore") or []),
            summary=copy.deepcopy(raw.get("summary") or {}),
            recent_turns=copy.deepcopy(raw.get("recent_turns") or []),
            last_turn_id=raw.get("last_turn_id"),
            revision=raw.get("revision", 1),
            schema_version=raw.get("schema_version", 1),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "story_id": self.story_id,
            "meta": copy.deepcopy(self.meta),
            "plot": copy.deepcopy(self.plot),
            "facts": copy.deepcopy(self.facts),
            "candidates": copy.deepcopy(self.candidates),
            "lore": copy.deepcopy(self.lore),
            "summary": copy.deepcopy(self.summary),
            "recent_turns": copy.deepcopy(self.recent_turns),
            "last_turn_id": self.last_turn_id,
            "revision": self.revision,
        }


@dataclass(frozen=True, slots=True)
class ActivePointer:
    schema_version: int
    story_id: str
    generation: str
    previous_generation: str | None
    commit_id: str
    committed_at: str

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ActivePointer":
        if not isinstance(raw, dict):
            raise ValueError("active pointer must be an object")
        return cls(
            schema_version=int(raw.get("schema_version", 1)),
            story_id=validate_story_id(raw.get("story_id", "")),
            generation=str(raw.get("generation", "")),
            previous_generation=raw.get("previous_generation"),
            commit_id=str(raw.get("commit_id", "")),
            committed_at=str(raw.get("committed_at", "")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "story_id": self.story_id,
            "generation": self.generation,
            "previous_generation": self.previous_generation,
            "commit_id": self.commit_id,
            "committed_at": self.committed_at,
        }


@dataclass(slots=True)
class StoryView:
    story_root: Path
    generation: str
    pointer: ActivePointer
    state: StoryState
    health: str = "OK"

    @property
    def meta(self) -> StoryMeta:
        return StoryMeta.from_state(self.state)

    @property
    def revision(self) -> int:
        return int(self.state.revision)

    @property
    def plot(self) -> dict[str, Any]:
        return self.state.plot

    @property
    def facts(self) -> list[dict[str, Any]]:
        return self.state.facts

    @property
    def candidates(self) -> list[dict[str, Any]]:
        return self.state.candidates

    @property
    def lore(self) -> list[dict[str, Any]]:
        return self.state.lore

    @property
    def summary(self) -> dict[str, Any]:
        return self.state.summary

    @property
    def recent_turns(self) -> list[dict[str, Any]]:
        return self.state.recent_turns


class TurnStatus(str, Enum):
    ACTIVE = "ACTIVE"
    COMMITTING = "COMMITTING"
    COMMITTED = "COMMITTED"
    ABORTED = "ABORTED"
    STALE = "STALE"


@dataclass(slots=True)
class TurnHandle:
    turn_id: str
    request_id: str
    event_id: str
    session_hash: str
    mode: Mode
    story_id: str
    story_root: Path
    generation: str
    revision: int
    test_workspace_version: int
    deadline: float
    status: TurnStatus = TurnStatus.ACTIVE
    context_injected: bool = False
    user_text: str = ""
    context_text: str = ""
    stable_context: str = ""
    dynamic_context: str = ""
    delivery_status: str = "unknown"
    committed_revision: int | None = None

    def __post_init__(self) -> None:
        self.mode = Mode(self.mode)
        self.story_root = canonical_path(self.story_root)
        self.status = TurnStatus(self.status)
        self.story_id = validate_story_id(self.story_id)

    @property
    def scope(self) -> ExecutionContext:
        return ExecutionContext(
            session_hash=self.session_hash,
            mode=self.mode,
            story_id=self.story_id,
            story_root=self.story_root,
            request_id=self.request_id,
            test_workspace_version=self.test_workspace_version,
            event_id=self.event_id,
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "turn_id": self.turn_id,
            "request_id": self.request_id,
            "event_id": self.event_id,
            "session_hash": self.session_hash,
            "mode": self.mode.value,
            "story_id": self.story_id,
            "story_root": str(self.story_root),
            "generation": self.generation,
            "revision": self.revision,
            "test_workspace_version": self.test_workspace_version,
            "deadline": self.deadline,
            "status": self.status.value,
            "context_injected": self.context_injected,
            "user_text": self.user_text,
            "delivery_status": self.delivery_status,
            "committed_revision": self.committed_revision,
        }


@dataclass(slots=True)
class PlotState:
    scene: str = ""
    phase: str = ""
    location: str = ""
    open_threads: list[str] = field(default_factory=list)
    pending_confirmations: list[str] = field(default_factory=list)
    ongoing_events: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "PlotState":
        raw = raw or {}
        return cls(
            scene=str(raw.get("scene") or ""),
            phase=str(raw.get("phase") or ""),
            location=str(raw.get("location") or ""),
            open_threads=[str(x) for x in (raw.get("open_threads") or [])],
            pending_confirmations=[str(x) for x in (raw.get("pending_confirmations") or [])],
            ongoing_events=[str(x) for x in (raw.get("ongoing_events") or [])],
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "scene": self.scene,
            "phase": self.phase,
            "location": self.location,
            "open_threads": list(self.open_threads),
            "pending_confirmations": list(self.pending_confirmations),
            "ongoing_events": list(self.ongoing_events),
        }


@dataclass(slots=True)
class ConfirmedFact:
    fact_id: str
    type: str
    text: str
    participants: list[str]
    source_turn_id: str
    confirmed_by: str
    confirmed_at: str

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ConfirmedFact":
        return cls(
            fact_id=str(raw.get("fact_id") or ""),
            type=str(raw.get("type") or ""),
            text=str(raw.get("text") or ""),
            participants=[str(x) for x in (raw.get("participants") or [])],
            source_turn_id=str(raw.get("source_turn_id") or ""),
            confirmed_by=str(raw.get("confirmed_by") or ""),
            confirmed_at=str(raw.get("confirmed_at") or ""),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "fact_id": self.fact_id,
            "type": self.type,
            "text": self.text,
            "participants": list(self.participants),
            "source_turn_id": self.source_turn_id,
            "confirmed_by": self.confirmed_by,
            "confirmed_at": self.confirmed_at,
        }


class CandidateStatus(str, Enum):
    PENDING = "PENDING"
    CONFIRMED = "CONFIRMED"
    DISCARDED = "DISCARDED"


@dataclass(slots=True)
class CandidateEvent:
    candidate_id: str
    title: str
    description: str
    trigger: str
    status: CandidateStatus
    source_turn_id: str

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "CandidateEvent":
        return cls(
            candidate_id=str(raw.get("candidate_id") or ""),
            title=str(raw.get("title") or ""),
            description=str(raw.get("description") or ""),
            trigger=str(raw.get("trigger") or ""),
            status=CandidateStatus(raw.get("status", CandidateStatus.PENDING.value)),
            source_turn_id=str(raw.get("source_turn_id") or ""),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "title": self.title,
            "description": self.description,
            "trigger": self.trigger,
            "status": self.status.value,
            "source_turn_id": self.source_turn_id,
        }


@dataclass(slots=True)
class LoreEntry:
    lore_id: str
    category: str
    entity_name: str
    aliases: list[str]
    tags: list[str]
    content: str
    fixed: bool = False
    stable: bool = False

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "LoreEntry":
        return cls(
            lore_id=str(raw.get("lore_id") or ""),
            category=str(raw.get("category") or ""),
            entity_name=str(raw.get("entity_name") or ""),
            aliases=[str(x) for x in (raw.get("aliases") or [])],
            tags=[str(x) for x in (raw.get("tags") or [])],
            content=str(raw.get("content") or ""),
            fixed=bool(raw.get("fixed", False)),
            stable=bool(raw.get("stable", False)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "lore_id": self.lore_id,
            "category": self.category,
            "entity_name": self.entity_name,
            "aliases": list(self.aliases),
            "tags": list(self.tags),
            "content": self.content,
            "fixed": self.fixed,
            "stable": self.stable,
        }


@dataclass(slots=True)
class SummaryState:
    text: str = ""
    last_turn_id: str | None = None
    last_history_offset: int = 0
    updated_at: str | None = None
    stale: bool = False
    last_summary_turn_count: int = 0

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "SummaryState":
        raw = raw or {}
        return cls(
            text=str(raw.get("text") or ""),
            last_turn_id=raw.get("last_turn_id"),
            last_history_offset=int(raw.get("last_history_offset") or 0),
            updated_at=raw.get("updated_at"),
            stale=bool(raw.get("stale", False)),
            last_summary_turn_count=int(raw.get("last_summary_turn_count") or 0),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "last_turn_id": self.last_turn_id,
            "last_history_offset": self.last_history_offset,
            "updated_at": self.updated_at,
            "stale": self.stale,
            "last_summary_turn_count": self.last_summary_turn_count,
        }


@dataclass(frozen=True, slots=True)
class ContextItem:
    section: str
    content: str
    priority: int
    dedupe_key: str
    estimated_tokens: int
    source_ref: str = ""
    relevance: float = 0.0
    time_order: int = 0


@dataclass(frozen=True, slots=True)
class ContextBudget:
    total_tokens: int = 6000
    output_reserve: int = 1200
    host_system_reserve: int = 800

    @property
    def available_tokens(self) -> int:
        return max(0, int(self.total_tokens) - int(self.output_reserve) - int(self.host_system_reserve))


@dataclass(slots=True)
class ContextRequest:
    scope: ExecutionContext
    user_text: str
    story_view: StoryView
    recent_turns: list[dict[str, Any]] = field(default_factory=list)
    host_recent_contexts: list[dict[str, Any]] = field(default_factory=list)
    host_context_available: bool = False
    query_terms: list[str] = field(default_factory=list)
    budget: ContextBudget = field(default_factory=ContextBudget)
    allowed_memory_namespaces: list[str] = field(default_factory=list)


@dataclass(slots=True)
class AssembledContext:
    text: str
    sections: list[dict[str, Any]]
    used_tokens: int
    dropped: list[dict[str, Any]]
    story_id: str
    request_id: str
    estimated: bool = True
    stable_text: str = ""
    dynamic_text: str = ""


@dataclass(slots=True)
class TurnRecord:
    turn_id: str
    request_id: str
    role: str
    text: str
    created_at: str
    source: str = "normal"
    story_id: str = ""
    delivery_status: str = "unknown"
    response_status: str = "received"

    def as_dict(self) -> dict[str, Any]:
        return {
            "turn_id": self.turn_id,
            "request_id": self.request_id,
            "role": self.role,
            "text": self.text,
            "created_at": self.created_at,
            "source": self.source,
            "story_id": self.story_id,
            "delivery_status": self.delivery_status,
            "response_status": self.response_status,
        }


@dataclass(slots=True)
class TurnCommitJournal:
    turn_id: str
    request_id: str
    base_revision: int
    target_revision: int
    state_after: dict[str, Any]
    history_record: dict[str, Any]
    history_offset: int
    phase: TurnPhase = TurnPhase.PREPARED
    created_at: str = field(default_factory=_now)
    history_records: list[dict[str, Any]] | None = None

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "TurnCommitJournal":
        if not isinstance(raw, dict):
            raise ValueError("journal must be an object")
        records = raw.get("history_records")
        return cls(
            turn_id=str(raw.get("turn_id", "")),
            request_id=str(raw.get("request_id", "")),
            base_revision=int(raw.get("base_revision", 0)),
            target_revision=int(raw.get("target_revision", 0)),
            state_after=copy.deepcopy(raw.get("state_after") or {}),
            history_record=copy.deepcopy(raw.get("history_record") or {}),
            history_offset=int(raw.get("history_offset", 0)),
            phase=TurnPhase(raw.get("phase", TurnPhase.PREPARED.value)),
            created_at=str(raw.get("created_at") or _now()),
            history_records=copy.deepcopy(records) if isinstance(records, list) else None,
        )

    def to_dict(self) -> dict[str, Any]:
        value = {
            "turn_id": self.turn_id,
            "request_id": self.request_id,
            "base_revision": self.base_revision,
            "target_revision": self.target_revision,
            "state_after": copy.deepcopy(self.state_after),
            "history_record": copy.deepcopy(self.history_record),
            "history_offset": self.history_offset,
            "phase": self.phase.value,
            "created_at": self.created_at,
        }
        if self.history_records is not None:
            value["history_records"] = copy.deepcopy(self.history_records)
        return value


@dataclass(slots=True)
class SnapshotManifest:
    snapshot_id: str
    story_id: str
    source_generation: str
    schema_version: int
    created_at: str
    label: str
    files: dict[str, dict[str, Any]]

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "SnapshotManifest":
        if not isinstance(raw, dict):
            raise ValueError("snapshot manifest must be an object")
        files = raw.get("files")
        if not isinstance(files, dict):
            raise ValueError("snapshot manifest files must be an object")
        return cls(
            snapshot_id=str(raw.get("snapshot_id") or ""),
            story_id=str(raw.get("story_id") or ""),
            source_generation=str(raw.get("source_generation") or ""),
            schema_version=int(raw.get("schema_version") or 0),
            created_at=str(raw.get("created_at") or ""),
            label=str(raw.get("label") or ""),
            files=copy.deepcopy(files),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "snapshot_id": self.snapshot_id,
            "story_id": self.story_id,
            "source_generation": self.source_generation,
            "schema_version": self.schema_version,
            "created_at": self.created_at,
            "label": self.label,
            "files": copy.deepcopy(self.files),
        }

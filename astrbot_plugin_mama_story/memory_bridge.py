"""Safe memory collaboration boundary for Mama Story stage 4.

Mama Story owns per-story canon.  Cross-story memory is an explicit, narrowly
scoped promotion; this module never reads a private database, imports another
plugin's internals, or injects external memory into the link.  Until the memory
plugin publishes a real service contract, ``DisabledMemoryPort`` is the only
production port and all writes are skipped.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Protocol

from .models import Mode
from .paths import utc_now
from .status import OperationResult, OperationStatus

LOGGER = logging.getLogger(__name__)
DEFAULT_TIMEOUT_SECONDS = 1.5
TEST_ALLOWED_NAMESPACES = frozenset({"global_persona"})


def _coerce_mode(value: str | Mode) -> Mode:
    if isinstance(value, Mode):
        return value
    return Mode(str(value).strip().upper())


BLOCKED_SOURCE_TYPES = frozenset(
    {
        "candidate",
        "candidate_event",
        "model_inference",
        "speculation",
        "temporary",
        "test",
    }
)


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


@dataclass(frozen=True, slots=True)
class MemorySnippet:
    memory_id: str
    text: str
    namespace: str = "global_persona"
    source: str = ""
    score: float = 0.0

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "MemorySnippet":
        return cls(
            memory_id=str(raw.get("memory_id") or ""),
            text=str(raw.get("text") or ""),
            namespace=str(raw.get("namespace") or "global_persona"),
            source=str(raw.get("source") or ""),
            score=float(raw.get("score") or 0.0),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "memory_id": self.memory_id,
            "text": self.text,
            "namespace": self.namespace,
            "source": self.source,
            "score": self.score,
        }


@dataclass(frozen=True, slots=True)
class MemoryPromotion:
    promotion_id: str
    source_story_id: str
    source_fact_id: str
    text: str
    category: str
    explicit_confirmation: bool
    confirmed_by: str
    dedupe_key: str
    created_at: str = field(default_factory=utc_now)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "MemoryPromotion":
        if not isinstance(raw, dict):
            raise ValueError("memory promotion must be an object")
        return cls(
            promotion_id=str(raw.get("promotion_id") or ""),
            source_story_id=str(raw.get("source_story_id") or ""),
            source_fact_id=str(raw.get("source_fact_id") or ""),
            text=str(raw.get("text") or ""),
            category=str(raw.get("category") or ""),
            explicit_confirmation=raw.get("explicit_confirmation") is True,
            confirmed_by=str(raw.get("confirmed_by") or ""),
            dedupe_key=str(raw.get("dedupe_key") or ""),
            created_at=str(raw.get("created_at") or utc_now()),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "promotion_id": self.promotion_id,
            "source_story_id": self.source_story_id,
            "source_fact_id": self.source_fact_id,
            "text": self.text,
            "category": self.category,
            "explicit_confirmation": self.explicit_confirmation,
            "confirmed_by": self.confirmed_by,
            "dedupe_key": self.dedupe_key,
            "created_at": self.created_at,
        }


class MemoryPort(Protocol):
    async def query(
        self,
        *,
        session_key: str,
        mode: str,
        namespaces: list[str],
        query_text: str,
        limit: int,
    ) -> list[MemorySnippet]: ...

    async def promote(
        self,
        *,
        session_key: str,
        mode: str | Mode,
        promotion: MemoryPromotion,
    ) -> OperationResult: ...

    async def health(self) -> bool: ...


class DisabledMemoryPort:
    """Production-safe port while no public memory service exists."""

    async def query(
        self,
        *,
        session_key: str,
        mode: str,
        namespaces: list[str],
        query_text: str,
        limit: int,
    ) -> list[MemorySnippet]:
        return []

    async def promote(
        self,
        *,
        session_key: str,
        mode: str | Mode,
        promotion: MemoryPromotion,
    ) -> OperationResult:
        return _fail(
            OperationStatus.SKIPPED,
            "MEMORY_DISABLED",
            "external memory service is not available",
        )

    async def health(self) -> bool:
        return False


FactResolver = Callable[[str, str, str], Awaitable[dict[str, Any] | None] | dict[str, Any] | None]


class MemoryBridge:
    def __init__(
        self,
        port: MemoryPort,
        *,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        fact_resolver: FactResolver | None = None,
    ) -> None:
        self.port = port
        self.timeout_seconds = max(0.05, float(timeout_seconds))
        self.fact_resolver = fact_resolver
        self._guard = asyncio.Lock()
        self._promoted_ids: dict[str, str] = {}
        self._promoted_dedupe: dict[str, str] = {}

    @property
    def port_name(self) -> str:
        return type(self.port).__name__

    async def health(self) -> bool:
        try:
            return bool(await asyncio.wait_for(self.port.health(), timeout=self.timeout_seconds))
        except Exception:
            return False

    async def query(
        self,
        *,
        session_key: str,
        mode: str | Mode,
        namespaces: list[str],
        query_text: str,
        limit: int = 5,
    ) -> list[MemorySnippet]:
        try:
            effective_mode = _coerce_mode(mode)
        except (TypeError, ValueError):
            return []
        requested = [str(item) for item in (namespaces or []) if str(item)]
        if effective_mode == Mode.TEST:
            allowed = [item for item in requested if item in TEST_ALLOWED_NAMESPACES]
        else:
            allowed = requested
        if not allowed:
            return []
        safe_limit = max(1, min(50, int(limit)))
        try:
            result = await asyncio.wait_for(
                self.port.query(
                    session_key=str(session_key),
                    mode=effective_mode.value,
                    namespaces=allowed,
                    query_text=str(query_text or ""),
                    limit=safe_limit,
                ),
                timeout=self.timeout_seconds,
            )
        except asyncio.TimeoutError:
            LOGGER.warning("memory query timed out; continuing without external memory")
            return []
        except Exception:
            LOGGER.exception("memory query failed; continuing without external memory")
            return []
        if not isinstance(result, (list, tuple)):
            return []
        snippets: list[MemorySnippet] = []
        allowed_set = set(allowed)
        for item in result:
            if isinstance(item, MemorySnippet):
                snippet = item
            elif isinstance(item, dict):
                try:
                    snippet = MemorySnippet.from_dict(item)
                except Exception:
                    continue
            else:
                continue
            if not snippet.memory_id or not snippet.text:
                continue
            if snippet.namespace not in allowed_set:
                continue
            snippets.append(snippet)
            if len(snippets) >= safe_limit:
                break
        return snippets

    async def promote(
        self,
        *,
        session_key: str,
        mode: str | Mode,
        promotion: MemoryPromotion,
    ) -> OperationResult:
        try:
            effective_mode = _coerce_mode(mode)
        except (TypeError, ValueError):
            return _fail(OperationStatus.SKIPPED, "INVALID_MODE", "mode must be PROD or TEST")
        if effective_mode != Mode.PROD:
            return _fail(
                OperationStatus.SKIPPED,
                "TEST_MODE_BLOCKED",
                "TEST data cannot be promoted to external memory",
            )
        if not isinstance(promotion, MemoryPromotion):
            return _fail(OperationStatus.INVALID_ARGUMENT, "INVALID_PROMOTION", "MemoryPromotion required")
        if promotion.explicit_confirmation is not True:
            return _fail(
                OperationStatus.SKIPPED,
                "NOT_EXPLICITLY_CONFIRMED",
                "promotion requires explicit_confirmation=true",
            )
        if not promotion.promotion_id or not promotion.dedupe_key:
            return _fail(
                OperationStatus.SKIPPED,
                "PROMOTION_ID_REQUIRED",
                "promotion_id and dedupe_key are required",
            )
        if not promotion.source_story_id or not promotion.source_fact_id or not promotion.text.strip():
            return _fail(
                OperationStatus.SKIPPED,
                "PROMOTION_FIELDS_REQUIRED",
                "source story, source fact and text are required",
            )
        if not promotion.confirmed_by.strip():
            return _fail(
                OperationStatus.SKIPPED,
                "CONFIRMATION_SOURCE_REQUIRED",
                "confirmed_by is required",
            )
        if self.fact_resolver is None:
            return _fail(
                OperationStatus.SKIPPED,
                "SOURCE_FACT_UNVERIFIABLE",
                "no confirmed-fact resolver is configured",
            )
        try:
            fact = self.fact_resolver(session_key, promotion.source_story_id, promotion.source_fact_id)
            if inspect.isawaitable(fact):
                fact = await asyncio.wait_for(fact, timeout=self.timeout_seconds)
        except asyncio.TimeoutError:
            return _fail(OperationStatus.SKIPPED, "SOURCE_VERIFY_TIMEOUT", "confirmed fact lookup timed out")
        except Exception:
            LOGGER.exception("confirmed fact lookup failed")
            return _fail(OperationStatus.SKIPPED, "SOURCE_FACT_UNVERIFIABLE", "confirmed fact lookup failed")
        if not isinstance(fact, dict):
            return _fail(
                OperationStatus.SKIPPED,
                "SOURCE_FACT_NOT_CONFIRMED",
                "source is not a confirmed fact in the current PROD story",
            )
        if str(fact.get("fact_id") or "") != promotion.source_fact_id:
            return _fail(OperationStatus.SKIPPED, "SOURCE_FACT_NOT_CONFIRMED", "source fact id mismatch")
        if str(fact.get("text") or "") != promotion.text:
            return _fail(
                OperationStatus.SKIPPED,
                "SOURCE_FACT_TEXT_MISMATCH",
                "promotion text does not match the confirmed fact",
            )
        if not str(fact.get("confirmed_by") or "").strip() or not str(fact.get("confirmed_at") or "").strip():
            return _fail(
                OperationStatus.SKIPPED,
                "SOURCE_FACT_NOT_CONFIRMED",
                "source lacks confirmation metadata",
            )
        if str(fact.get("type") or "").lower() in BLOCKED_SOURCE_TYPES:
            return _fail(
                OperationStatus.SKIPPED,
                "SOURCE_NOT_ELIGIBLE",
                "candidate, inferred or temporary data cannot be promoted",
            )

        async with self._guard:
            if promotion.promotion_id in self._promoted_ids:
                return _fail(
                    OperationStatus.ALREADY_SAVED,
                    "ALREADY_PROMOTED",
                    "promotion_id has already been promoted",
                    data={"promotion_id": promotion.promotion_id},
                )
            if promotion.dedupe_key in self._promoted_dedupe:
                return _fail(
                    OperationStatus.ALREADY_SAVED,
                    "ALREADY_PROMOTED",
                    "dedupe_key has already been promoted",
                    data={"dedupe_key": promotion.dedupe_key},
                )
            try:
                result = await asyncio.wait_for(
                    self.port.promote(
                        session_key=str(session_key),
                        mode=effective_mode.value,
                        promotion=promotion,
                    ),
                    timeout=self.timeout_seconds,
                )
            except asyncio.TimeoutError:
                return _fail(
                    OperationStatus.UNKNOWN,
                    "PROMOTE_TIMEOUT",
                    "external memory promotion timed out; outcome unknown",
                )
            except Exception as exc:
                return _fail(
                    OperationStatus.FAILED,
                    "PROMOTE_FAILED",
                    f"{type(exc).__name__}: {exc}",
                )
            if not isinstance(result, OperationResult):
                return _fail(
                    OperationStatus.UNKNOWN,
                    "MEMORY_PORT_INVALID_RESULT",
                    "memory port returned an unsupported result",
                )
            if result.ok and result.status in {
                OperationStatus.OK,
                OperationStatus.SAVED,
                OperationStatus.ALREADY_SAVED,
            }:
                self._promoted_ids[promotion.promotion_id] = result.status.value
                self._promoted_dedupe[promotion.dedupe_key] = promotion.promotion_id
            return result

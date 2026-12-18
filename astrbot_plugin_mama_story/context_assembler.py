"""Read-only context providers for Mama Story stage 2.

The assembler never writes story files and never calls StoryService mutators.
It consumes a StoryView produced by StoryService.load_view() and host-provided
recent history, then returns a deterministic, budgeted context block.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any, Iterable, Protocol, runtime_checkable
from unicodedata import category

from .models import (
    AssembledContext,
    ContextBudget,
    ContextItem,
    ContextRequest,
    StoryView,
)

DEFAULT_SECTION_ORDER = (
    "Rules",
    "StableLore",
    "Summary",
    "PlotState",
    "Facts",
    "Lore",
    "RecentTurns",
    "Memory",
    "Candidates",
)

SECTION_TITLES = {
    "Rules": "故事规则",
    "StableLore": "固定设定",
    "Summary": "滚动摘要",
    "PlotState": "当前剧情",
    "Facts": "已确认事实",
    "Lore": "相关设定",
    "RecentTurns": "近期对话",
    "Memory": "外部记忆",
    "Candidates": "候选事件（未发生）",
}

# 低频变化、适合放入 system_prompt 前缀缓存的分区
STABLE_PREFIX_SECTIONS = ("Rules", "StableLore", "Summary")
# 每轮可能变化、适合放入临时尾部 (extra_user_content_parts) 的分区
DYNAMIC_TAIL_SECTIONS = ("PlotState", "Facts", "Lore", "RecentTurns", "Memory", "Candidates")


def split_story_context(sections: Iterable[dict[str, Any]] | None) -> tuple[str, str]:
    """Split assembled sections into (stable_prefix_text, dynamic_tail_text)."""
    stable_chunks: list[str] = []
    dynamic_chunks: list[str] = []
    for item in sections or []:
        if not isinstance(item, dict):
            continue
        section = str(item.get("section") or "")
        title = str(item.get("title") or SECTION_TITLES.get(section, section))
        content = str(item.get("content") or "").strip()
        if not content:
            continue
        block = f"## {title}\n{content}"
        if section in STABLE_PREFIX_SECTIONS:
            stable_chunks.append(block)
        else:
            dynamic_chunks.append(block)
    stable_text = ""
    if stable_chunks:
        stable_text = "<story_stable_context>\n" + "\n".join(stable_chunks) + "\n</story_stable_context>"
    dynamic_text = ""
    if dynamic_chunks:
        dynamic_text = "<story_dynamic_context>\n" + "\n".join(dynamic_chunks) + "\n</story_dynamic_context>"
    return stable_text, dynamic_text

_PUNCT_RE = re.compile(r"[\s\W_]+", re.UNICODE)
_WORD_RE = re.compile(r"[A-Za-z0-9_]{2,}|[\u4e00-\u9fff]{2,}")


def normalize_text(text: Any) -> str:
    value = str(text or "").strip().lower()
    value = "".join(ch for ch in value if not category(ch).startswith(("P", "S", "Z")))
    return re.sub(r"\s+", "", value)


def text_hash(text: Any) -> str:
    return hashlib.sha256(normalize_text(text).encode("utf-8")).hexdigest()[:16]


def estimate_tokens(text: Any) -> int:
    value = str(text or "")
    if not value:
        return 0
    # Conservative character heuristic.  No tokenizer is assumed in stage 2.
    return max(1, (len(value) + 1) // 2)


def content_text(content: Any) -> str:
    """Extract text from the verified AstrBot contexts shape without changing it."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                if part.get("type") in (None, "text") and part.get("text") is not None:
                    parts.append(str(part.get("text")))
        return "".join(parts)
    if isinstance(content, dict):
        return str(content.get("text") or "")
    return str(content)


def host_recent_items(contexts: Iterable[dict[str, Any]] | None) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    for index, raw in enumerate(contexts or []):
        if not isinstance(raw, dict):
            continue
        role = str(raw.get("role") or "")
        if role == "_checkpoint":
            continue
        if role not in {"user", "assistant"}:
            continue
        text = content_text(raw.get("content")).strip()
        if not text:
            continue
        items.append(
            {
                "role": role,
                "text": text,
                "key": f"{role}:{text_hash(text)}",
                "source": f"host:{index}",
            }
        )
    return items


def local_recent_items(turns: Iterable[dict[str, Any]] | None) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    for index, raw in enumerate(turns or []):
        if not isinstance(raw, dict):
            continue
        role = str(raw.get("role") or "")
        text = str(raw.get("text") or "").strip()
        if role not in {"user", "assistant"} or not text:
            continue
        turn_id = str(raw.get("turn_id") or f"recent-{index}")
        items.append(
            {
                "role": role,
                "text": text,
                "key": f"{role}:{text_hash(text)}",
                "source": f"local:{turn_id}",
            }
        )
    return items


def _known_terms(view: StoryView) -> list[str]:
    terms: list[str] = []
    for entry in view.lore or []:
        for value in [entry.get("entity_name", ""), *(entry.get("aliases") or [])]:
            value = str(value or "").strip()
            if value:
                terms.append(value)
    for fact in view.facts or []:
        for value in fact.get("participants") or []:
            value = str(value or "").strip()
            if value:
                terms.append(value)
    plot = view.plot or {}
    for key in ("scene", "location", "phase"):
        value = str(plot.get(key) or "").strip()
        if value:
            terms.append(value)
    return list(dict.fromkeys(terms))


def query_terms_for(text: str, view: StoryView) -> list[str]:
    value = str(text or "")
    found: list[str] = []
    for term in _known_terms(view):
        if term and term in value:
            found.append(term)
    for match in _WORD_RE.findall(value):
        found.append(match)
    # Do not treat one-character acknowledgements as entity queries.
    return [t for t in dict.fromkeys(found) if len(t) >= 2]


@dataclass(slots=True)
class BaseProvider:
    name: str
    base_priority: int

    def collect(self, request: ContextRequest) -> list[ContextItem]:
        raise NotImplementedError


@runtime_checkable
class ContextProvider(Protocol):
    name: str
    base_priority: int

    def collect(self, request: ContextRequest) -> list[ContextItem]:
        ...


class RulesProvider(BaseProvider):
    def __init__(self) -> None:
        super().__init__("rules", 100)

    def collect(self, request: ContextRequest) -> list[ContextItem]:
        content = (
            "只把已确认事实当作事实；候选事件默认未发生，不得写成既成剧情。"
            "不要自动把模型推测升级为事实，也不要修改故事状态。"
            "严格区分当前剧情状态、历史事实和摘要加速层。"
        )
        return [ContextItem("Rules", content, self.base_priority, "rules", estimate_tokens(content), "rules:v4")]


class PlotStateProvider(BaseProvider):
    def __init__(self) -> None:
        super().__init__("plot_state", 90)

    def collect(self, request: ContextRequest) -> list[ContextItem]:
        plot = request.story_view.plot or {}
        lines = []
        for key, label in (
            ("scene", "场景"),
            ("phase", "阶段"),
            ("location", "地点"),
            ("open_threads", "未解线索"),
            ("pending_confirmations", "待确认"),
            ("ongoing_events", "进行中事件"),
        ):
            value = plot.get(key)
            if isinstance(value, list):
                value = "；".join(str(x) for x in value if str(x).strip())
            if value:
                lines.append(f"{label}：{value}")
        if not lines:
            return []
        content = "\n".join(lines)
        return [ContextItem("PlotState", content, self.base_priority, "plot:current", estimate_tokens(content), "state:plot")]


class SummaryProvider(BaseProvider):
    def __init__(self) -> None:
        super().__init__("summary", 50)

    def collect(self, request: ContextRequest) -> list[ContextItem]:
        summary = request.story_view.summary or {}
        text = str(summary.get("text") or "").strip()
        if not text:
            return []
        if summary.get("stale"):
            text = "（摘要可能滞后，仅作加速参考）\n" + text
        return [ContextItem("Summary", text, self.base_priority, "summary:current", estimate_tokens(text), "state:summary")]


class FactProvider(BaseProvider):
    def __init__(self) -> None:
        super().__init__("facts", 70)

    def collect(self, request: ContextRequest) -> list[ContextItem]:
        terms = request.query_terms or []
        if not terms:
            return []
        items: list[ContextItem] = []
        for index, raw in enumerate(request.story_view.facts or []):
            if not isinstance(raw, dict):
                continue
            text = str(raw.get("text") or "").strip()
            participants = [str(x) for x in (raw.get("participants") or [])]
            haystack = text + "\n" + "\n".join(participants)
            if not any(term and term in haystack for term in terms):
                continue
            fact_id = str(raw.get("fact_id") or f"fact-{index}")
            content = f"{text}" + (f"（参与者：{'、'.join(participants)}）" if participants else "")
            items.append(
                ContextItem(
                    "Facts",
                    content,
                    self.base_priority,
                    f"fact:{fact_id}",
                    estimate_tokens(content),
                    f"fact:{fact_id}",
                    relevance=1.0,
                    time_order=index,
                )
            )
        return items


class LoreProvider(BaseProvider):
    def __init__(self) -> None:
        super().__init__("lore", 60)

    def collect(self, request: ContextRequest) -> list[ContextItem]:
        terms = request.query_terms or []
        items: list[ContextItem] = []
        for index, raw in enumerate(request.story_view.lore or []):
            if not isinstance(raw, dict):
                continue
            entity = str(raw.get("entity_name") or "")
            aliases = [str(x) for x in (raw.get("aliases") or [])]
            tags = [str(x) for x in (raw.get("tags") or [])]
            content = str(raw.get("content") or "").strip()
            stable = bool(raw.get("stable", False))
            fixed = bool(raw.get("fixed", False))
            haystack = "\n".join([entity, *aliases, *tags, content])
            relevant = any(term and term in haystack for term in terms)
            if not (stable or fixed or relevant):
                continue
            lore_id = str(raw.get("lore_id") or f"lore-{index}")
            label = entity or lore_id
            text = f"{label}：{content}" if content else label
            section = "StableLore" if (stable or fixed) else "Lore"
            priority = 85 if section == "StableLore" else self.base_priority
            items.append(
                ContextItem(
                    section,
                    text,
                    priority,
                    f"lore:{lore_id}",
                    estimate_tokens(text),
                    f"lore:{lore_id}",
                    relevance=1.0 if relevant else 0.0,
                    time_order=index,
                )
            )
        return items


class RecentTurnsProvider(BaseProvider):
    def __init__(self) -> None:
        super().__init__("recent_turns", 80)

    def collect(self, request: ContextRequest) -> list[ContextItem]:
        host = host_recent_items(request.host_recent_contexts)
        # AstrBot 已通过 req.contexts 传递近期对话；只要宿主确实有可用的
        # user/assistant 历史，就跳过重复注入以保护前缀缓存与节省 Token。
        # 宿主 contexts 为空或只有系统项时，仍用本地 recent_turns 兜底。
        # 本地 StoryState.recent_turns 始终保留，供 /戏外 与滚动摘要使用。
        if host:
            return []
        local = local_recent_items(request.recent_turns)
        if not local:
            return []
        merged: list[dict[str, str]] = []
        seen: set[str] = set()
        for item in local:
            if item["key"] in seen:
                continue
            seen.add(item["key"])
            merged.append(item)
        # Keep the newest N turns; assemble oldest -> newest.  The budget
        # pass can drop the oldest first by selecting high time_order first.
        merged = merged[-16:]
        items: list[ContextItem] = []
        for index, item in enumerate(merged):
            content = f"{item['role']}：{item['text']}"
            items.append(
                ContextItem(
                    "RecentTurns",
                    content,
                    self.base_priority,
                    f"recent:{item['key']}",
                    estimate_tokens(content),
                    item["source"],
                    relevance=0.5,
                    time_order=index,
                )
            )
        return items


class MemoryProvider(BaseProvider):
    """Safe stage-2 placeholder. It never connects to an external memory plugin."""

    def __init__(self, items: list[dict[str, Any]] | None = None) -> None:
        super().__init__("memory", 40)
        self._items = list(items or [])

    def collect(self, request: ContextRequest) -> list[ContextItem]:
        if not self._items or not request.allowed_memory_namespaces:
            return []
        allowed = set(request.allowed_memory_namespaces)
        result: list[ContextItem] = []
        for index, raw in enumerate(self._items):
            namespace = str(raw.get("namespace") or "")
            if namespace not in allowed:
                continue
            text = str(raw.get("text") or "").strip()
            if not text:
                continue
            key = str(raw.get("memory_id") or raw.get("dedupe_key") or f"memory:{index}")
            result.append(
                ContextItem(
                    "Memory",
                    text,
                    self.base_priority,
                    key,
                    estimate_tokens(text),
                    key,
                    relevance=0.0,
                    time_order=index,
                )
            )
        return result


class CandidateProvider(BaseProvider):
    def __init__(self, enabled: bool = False) -> None:
        super().__init__("candidates", 10)
        self.enabled = enabled

    def collect(self, request: ContextRequest) -> list[ContextItem]:
        if not self.enabled:
            return []
        items: list[ContextItem] = []
        for index, raw in enumerate(request.story_view.candidates or []):
            if not isinstance(raw, dict) or raw.get("status") != "PENDING":
                continue
            candidate_id = str(raw.get("candidate_id") or f"candidate-{index}")
            text = f"候选（尚未发生）：{raw.get('title') or candidate_id}｜{raw.get('description') or ''}"
            items.append(
                ContextItem(
                    "Candidates",
                    text,
                    self.base_priority,
                    f"candidate:{candidate_id}",
                    estimate_tokens(text),
                    f"candidate:{candidate_id}",
                    relevance=0.0,
                    time_order=index,
                )
            )
        return items


class ContextAssembler:
    def __init__(
        self,
        providers: Iterable[ContextProvider] | None = None,
        *,
        memory_provider: MemoryProvider | None = None,
    ) -> None:
        self._providers: list[ContextProvider] = list(providers or [])
        if not self._providers:
            self._providers = [
                RulesProvider(),
                PlotStateProvider(),
                RecentTurnsProvider(),
                FactProvider(),
                LoreProvider(),
                SummaryProvider(),
                memory_provider or MemoryProvider(),
                CandidateProvider(),
            ]

    @property
    def providers(self) -> list[ContextProvider]:
        return list(self._providers)

    def register(self, provider: ContextProvider, *, replace: bool = False) -> None:
        existing = next((p for p in self._providers if p.name == provider.name), None)
        if existing is not None:
            if not replace:
                raise ValueError(f"provider already registered: {provider.name}")
            self._providers = [provider if p.name == provider.name else p for p in self._providers]
            return
        if replace:
            raise KeyError(provider.name)
        self._providers.append(provider)

    def unregister(self, name: str) -> None:
        self._providers = [p for p in self._providers if p.name != name]

    def assemble(self, request: ContextRequest) -> AssembledContext:
        terms = list(request.query_terms or query_terms_for(request.user_text, request.story_view))
        request.query_terms = terms
        raw_items: list[ContextItem] = []
        dropped: list[dict[str, Any]] = []
        for provider in self._providers:
            try:
                collected = provider.collect(request)
            except Exception as exc:  # provider isolation must not break the turn
                dropped.append(
                    {
                        "provider": provider.name,
                        "reason": "provider_error",
                        "error": type(exc).__name__,
                    }
                )
                continue
            if not collected:
                continue
            raw_items.extend(collected)

        # Deduplicate by business key, highest priority first.  This is also
        # where local facts win over a duplicate external memory item.
        ordered = sorted(
            raw_items,
            key=lambda item: (
                -int(item.priority),
                -float(item.relevance),
                -int(item.time_order),
                item.section,
                item.dedupe_key,
                item.source_ref,
            ),
        )
        unique: list[ContextItem] = []
        seen: set[str] = set()
        seen_content: set[str] = set()
        for item in ordered:
            key = item.dedupe_key or f"{item.section}:{text_hash(item.content)}"
            if key in seen:
                dropped.append(
                    {
                        "section": item.section,
                        "dedupe_key": key,
                        "reason": "duplicate",
                    }
                )
                continue
            if item.section in {"Facts", "Lore", "Memory"}:
                content_key = text_hash(item.content)
                if content_key in seen_content:
                    dropped.append(
                        {
                            "section": item.section,
                            "dedupe_key": key,
                            "reason": "duplicate_content",
                        }
                    )
                    continue
                seen_content.add(content_key)
            seen.add(key)
            unique.append(item)

        # v4 only makes Rules unconditional.  PlotState and StableLore are
        # high-priority elastic sections: they stay ahead of ordinary dynamic
        # content but can be omitted when the budget is exhausted.
        mandatory_sections = {"Rules"}
        selected: list[ContextItem] = []
        used = 0
        available = request.budget.available_tokens
        # Selection order is deterministic priority, but RecentTurns is
        # newest-first so the oldest turns are the first budget casualties.
        selection = sorted(
            unique,
            key=lambda item: (
                -int(item.priority),
                -int(item.time_order) if item.section == "RecentTurns" else 0,
                item.section,
                item.source_ref,
                item.dedupe_key,
            ),
        )
        for item in selection:
            mandatory = item.section in mandatory_sections
            if not mandatory and used + item.estimated_tokens > available:
                dropped.append(
                    {
                        "section": item.section,
                        "dedupe_key": item.dedupe_key,
                        "reason": "budget",
                    }
                )
                continue
            selected.append(item)
            used += item.estimated_tokens

        # Fixed composition order inside <story_context>.
        selected.sort(key=lambda item: (DEFAULT_SECTION_ORDER.index(item.section) if item.section in DEFAULT_SECTION_ORDER else 99, item.time_order, item.source_ref))
        grouped: dict[str, list[ContextItem]] = {}
        for item in selected:
            grouped.setdefault(item.section, []).append(item)

        section_payloads: list[dict[str, Any]] = []
        chunks: list[str] = ["<story_context>"]
        for section in DEFAULT_SECTION_ORDER:
            entries = grouped.get(section)
            if not entries:
                continue
            body = "\n".join(item.content for item in entries)
            token_count = sum(item.estimated_tokens for item in entries)
            section_payloads.append(
                {
                    "section": section,
                    "title": SECTION_TITLES.get(section, section),
                    "content": body,
                    "estimated_tokens": token_count,
                    "items": len(entries),
                }
            )
            chunks.append(f"## {SECTION_TITLES.get(section, section)}\n{body}")
        chunks.append("</story_context>")
        stable_text, dynamic_text = split_story_context(section_payloads)
        return AssembledContext(
            text="\n".join(chunks),
            sections=section_payloads,
            used_tokens=used,
            dropped=dropped,
            story_id=request.scope.story_id,
            request_id=request.scope.request_id,
            estimated=True,
            stable_text=stable_text,
            dynamic_text=dynamic_text,
        )

"""混合检索：BGE-M3 向量 + 关键词辅助 + 去重排序。"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from .db import Database
from .embedding import EmbeddingError, OllamaEmbedder
from .settings import Settings
from .textutil import keyword_score, normalize_text


def _tenant_visible(memory: dict[str, Any], tenant: str, legacy_owner: str) -> bool:
    row_tenant = str(memory.get("tenant_key") or "")
    if row_tenant == tenant:
        return True
    owner = str(legacy_owner or "")
    return bool(owner) and row_tenant == "" and tenant == owner


@dataclass
class RetrievedItem:
    memory: dict[str, Any]
    score: float
    cos: float
    keyword: float
    matched_chunk: str = ""

    def to_log(self) -> dict[str, Any]:
        return {
            "id": self.memory.get("id"),
            "content": self.memory.get("content"),
            "category": self.memory.get("category"),
            "knowledge_status": self.memory.get("knowledge_status"),
            "score": round(self.score, 4),
            "cos": round(self.cos, 4),
            "keyword": round(self.keyword, 4),
        }


@dataclass
class RetrievalResult:
    status: str
    reason: str
    query: str
    items: list[RetrievedItem] = field(default_factory=list)
    latency_ms: float = 0.0
    candidates: list[RetrievedItem] = field(default_factory=list)
    embedding_dim: int | None = None

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    def to_log(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "reason": self.reason,
            "query": self.query,
            "latency_ms": self.latency_ms,
            "embedding_dim": self.embedding_dim,
            "candidates": [item.to_log() for item in self.candidates],
            "selected": [item.to_log() for item in self.items],
        }


class Retriever:
    def __init__(
        self,
        db: Database,
        settings: Settings,
        embedder: OllamaEmbedder,
    ) -> None:
        self.db = db
        self.settings = settings
        self.embedder = embedder
        self._cache_version = -1
        self._entries: list[dict[str, Any]] = []
        self._version_getter = lambda: 0

    def bind_version(self, getter) -> None:
        self._version_getter = getter

    def invalidate(self) -> None:
        self._cache_version = -1

    def _ensure_cache(self) -> None:
        try:
            version = int(self._version_getter() or 0)
        except Exception:
            version = 0
        if self._cache_version == version:
            return
        memories = {m["id"]: m for m in self.db.all_indexable_memories()}
        chunks_by_memory: dict[str, list[dict[str, Any]]] = {}
        for row in self.db.all_chunks_with_memory():
            chunks_by_memory.setdefault(row["memory_id"], []).append(row)

        entries: list[dict[str, Any]] = []
        for memory_id, memory in memories.items():
            chunks = chunks_by_memory.get(memory_id, [])
            vectors: list[np.ndarray] = []
            chunk_texts: list[str] = []
            for chunk in chunks:
                blob = chunk.get("vector")
                if not blob:
                    continue
                try:
                    vector = np.frombuffer(blob, dtype=np.float32)
                except Exception:
                    continue
                if vector.size != int(chunk.get("dim") or vector.size):
                    continue
                vectors.append(vector)
                chunk_texts.append(chunk.get("chunk_text") or "")
            matrix = np.vstack(vectors) if vectors else None
            entries.append(
                {
                    "memory": memory,
                    "matrix": matrix,
                    "chunk_texts": chunk_texts,
                }
            )
        self._entries = entries
        self._cache_version = version

    async def search(
        self,
        query: str,
        *,
        top_k: int | None = None,
        min_score: float | None = None,
        tenant_key: str | None = None,
        legacy_owner: str = "",
    ) -> RetrievalResult:
        query = str(query or "").strip()
        started = time.perf_counter()
        top_k = int(top_k or self.settings.get("max_memories") or 6)
        top_k = max(1, min(top_k, 20))
        min_score = float(
            self.settings.get("min_score") if min_score is None else min_score
        )

        if not query:
            return RetrievalResult(
                status="ok",
                reason="empty_query",
                query=query,
                latency_ms=0.0,
            )

        self._ensure_cache()
        if not self._entries:
            return RetrievalResult(
                status="ok",
                reason="empty_index",
                query=query,
                latency_ms=round((time.perf_counter() - started) * 1000, 1),
            )

        query_vector: np.ndarray | None = None
        embedding_reason = ""
        try:
            vectors = await self.embedder.embed([query], use_cache=True)
            query_vector = np.asarray(vectors[0], dtype=np.float32)
            norm = float(np.linalg.norm(query_vector))
            if norm > 1e-9:
                query_vector = query_vector / norm
        except EmbeddingError as exc:
            embedding_reason = f"{exc.code}: {exc}"
        except Exception as exc:  # noqa: BLE001
            embedding_reason = f"unexpected: {type(exc).__name__}: {exc}"

        if query_vector is None and not self.settings.get("keyword_fallback", True):
            return RetrievalResult(
                status="unavailable",
                reason=embedding_reason or "embedding_unavailable",
                query=query,
                latency_ms=round((time.perf_counter() - started) * 1000, 1),
            )

        scored: list[RetrievedItem] = []
        for entry in self._entries:
            memory = entry["memory"]
            if tenant_key is not None and not _tenant_visible(
                memory, str(tenant_key), legacy_owner
            ):
                continue
            kw = keyword_score(
                query,
                " ".join(
                    [
                        str(memory.get("content") or ""),
                        str(memory.get("observable_cues") or ""),
                        str(memory.get("tags") or ""),
                    ]
                ),
            )
            cos = 0.0
            matched = ""
            if query_vector is not None and entry["matrix"] is not None:
                sims = entry["matrix"] @ query_vector
                best_idx = int(np.argmax(sims))
                cos = float(sims[best_idx])
                if entry["chunk_texts"]:
                    matched = entry["chunk_texts"][best_idx]
            elif query_vector is not None:
                # 没来得及生成向量的记忆，只保留很弱的关键词分。
                cos = 0.0

            if query_vector is not None:
                score = 0.75 * max(0.0, cos) + 0.25 * kw
                threshold = min_score
            else:
                score = kw
                # 关键词分整体比余弦低很多；降级阈值单独校准，避免有记忆却完全召回不到。
                threshold = max(0.06, min_score * 0.15)

            if score >= threshold:
                scored.append(
                    RetrievedItem(
                        memory=memory,
                        score=score,
                        cos=cos,
                        keyword=kw,
                        matched_chunk=matched,
                    )
                )

        scored.sort(key=lambda item: item.score, reverse=True)
        candidates = scored[: max(top_k * 4, 12)]
        selected: list[RetrievedItem] = []
        seen_hashes: set[str] = set()
        seen_norm: list[str] = []
        for item in candidates:
            memory = item.memory
            digest = memory.get("content_hash") or ""
            if digest and digest in seen_hashes:
                continue
            norm = normalize_text(memory.get("content") or "")
            if norm and any(norm == old for old in seen_norm):
                continue
            seen_hashes.add(digest)
            seen_norm.append(norm)
            selected.append(item)
            if len(selected) >= top_k:
                break

        status = "ok" if query_vector is not None else "degraded"
        reason = "semantic+keyword" if query_vector is not None else f"keyword_fallback ({embedding_reason})"
        return RetrievalResult(
            status=status,
            reason=reason,
            query=query,
            items=selected,
            candidates=candidates,
            latency_ms=round((time.perf_counter() - started) * 1000, 1),
            embedding_dim=int(query_vector.shape[0]) if query_vector is not None else None,
        )

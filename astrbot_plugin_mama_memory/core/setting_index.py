"""v0.3.0 详细设定索引：独立切片、独立向量、独立检索。

与动态记忆完全隔离：
- 只读 documents / setting_chunks / setting_index_meta；
- 不写 memories / memory_chunks；
- 不参与记忆提取、合并、知情提权。
"""

from __future__ import annotations

import json
import random
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from .constants import (
    ANCHOR_DOC_IDS,
    AUTO_POLICY_BY_KIND,
    DIARY_RECALL_MAX_CHUNKS,
    EVENT_INJECTABLE_STATUSES,
    EVENT_STATUS_CODES,
    EVENT_TRANSITIONS,
    FIXED_INJECT_DOC_IDS,
    IMPORTED_DEFAULT_POLICY,
    RETIRED_ANCHOR_DOC_IDS,
)
from .db import Database
from .embedding import EmbeddingError, OllamaEmbedder
from .settings import Settings
from .textutil import (
    chunk_uid,
    content_hash,
    keyword_score,
    normalize_text,
    now_iso,
    strip_event_meta_lines,
)

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_EVENT_LINE_HEADING_RE = re.compile(
    r"^(?:(?:#{1,6})\s*)?("
    r"(?:(?:R|C|日常)?\d{2}|隐藏主线[一二三四五六七八九十]+)[｜|].+?"
    r"|隐藏主线[一二三四五六七八九十]+"
    r"|[一二三四五六七八九十]+、.+"
    r")\s*$"
)
_RANDOM_EVENT_RE = re.compile(r"^(?:(?:#{1,6})\s*)?(?:R|日常)\d{2}[｜|]")
_CONDITIONAL_EVENT_RE = re.compile(r"^(?:(?:#{1,6})\s*)?C\d{2}[｜|]")
_SEQ_NUM_RE = re.compile(r"^(?:(?:#{1,6})\s*)?(\d{2})[｜|]")
_TRIGGER_RE = re.compile(
    r"^(?:触发条件|触发|前置条件|前置事件|条件|触发时机)[：:]\s*(.+)$", re.MULTILINE
)
_BLOCK_TRIGGER_RE = re.compile(
    r"^(?:触发条件|触发|前置条件|前置事件|条件|触发时机)[：:]\s*\n+(.+)$", re.MULTILINE
)


@dataclass
class SettingItem:
    doc_id: str
    doc_title: str
    doc_kind: str
    chunk_index: int
    heading: str
    text: str
    score: float
    cos: float
    keyword: float
    knowledge: str
    observable_cues: str = ""
    event_status: str | None = None

    def to_log(self) -> dict[str, Any]:
        return {
            "doc_id": self.doc_id,
            "doc_title": self.doc_title,
            "doc_kind": self.doc_kind,
            "chunk_index": self.chunk_index,
            "heading": self.heading,
            "text": self.text,
            "score": round(self.score, 4),
            "cos": round(self.cos, 4),
            "keyword": round(self.keyword, 4),
            "knowledge": self.knowledge,
            "observable_cues": self.observable_cues,
            "event_status": self.event_status,
        }


@dataclass
class SettingSearchResult:
    status: str = "ok"
    reason: str = ""
    query: str = ""
    items: list[SettingItem] = field(default_factory=list)
    candidates: list[SettingItem] = field(default_factory=list)
    latency_ms: float = 0.0
    embedding_dim: int | None = None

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


def _paragraphs(lines: list[str]) -> list[str]:
    """按空行切段；单段不跨段落合并，避免秘密段落与普通段落混进同一片段。"""
    blocks: list[str] = []
    buf: list[str] = []
    for line in lines:
        if line.strip():
            buf.append(line.rstrip())
        elif buf:
            blocks.append("\n".join(buf).strip())
            buf = []
    if buf:
        blocks.append("\n".join(buf).strip())
    return [block for block in blocks if block]


def split_setting_chunks(text: str, max_chars: int = 480) -> list[tuple[str, str]]:
    """切成 (heading, body) 列表；标题跟随段落，超长段落再硬切。"""
    max_chars = max(120, int(max_chars or 480))
    lines = str(text or "").splitlines()
    sections: list[tuple[str, list[str]]] = []
    heading = ""
    buf: list[str] = []
    for line in lines:
        stripped = line.strip()
        match = _HEADING_RE.match(stripped)
        ev_match = None if match else _EVENT_LINE_HEADING_RE.match(stripped)
        if match:
            if buf:
                sections.append((heading, buf))
            heading = match.group(2).strip()
            buf = []
        elif ev_match:
            if buf:
                sections.append((heading, buf))
            heading = ev_match.group(1).strip()
            buf = []
        else:
            buf.append(line)
    if buf:
        sections.append((heading, buf))
    if not sections:
        sections = [("", lines)]

    chunks: list[tuple[str, str]] = []
    for heading, body_lines in sections:
        wrote = False
        for para in _paragraphs(body_lines):
            wrote = True
            if len(para) <= max_chars:
                chunks.append((heading, para))
                continue
            for start in range(0, len(para), max_chars):
                piece = para[start : start + max_chars].strip()
                if piece:
                    chunks.append((heading, piece))
        # v0.4.7：事件标题下面直接跟子标题（如 ### 触发时机）时，原实现会整段丢弃标题，
        # 导致「07｜...」编号消失、事件被当成随机池。这里补一个标题片段，正文由后续片段合并。
        if not wrote and heading and _EVENT_LINE_HEADING_RE.match(heading):
            chunks.append((heading, heading))
    return chunks


def classify_event(text: str, heading: str = "") -> tuple[str, str | None]:
    """事件片段：有明确触发条件或标准事件标题才算 untriggered，否则标记待确认。"""
    raw = str(text or "")
    match = _TRIGGER_RE.search(raw)
    if match and match.group(1).strip():
        return "untriggered", match.group(1).strip()
    bmatch = _BLOCK_TRIGGER_RE.search(raw)
    if bmatch and bmatch.group(1).strip():
        return "untriggered", bmatch.group(1).strip()
    target_heading = str(heading or "").strip()
    if target_heading and _EVENT_LINE_HEADING_RE.match(target_heading):
        return "untriggered", target_heading
    first_line = raw.splitlines()[0].strip() if raw.strip() else ""
    if first_line and _EVENT_LINE_HEADING_RE.match(first_line):
        return "untriggered", first_line
    return "needs_review", None


def detect_event_pool_content(text: str) -> bool:
    """纯函数：内容是否含有「触发条件」类行（开放事件池的典型特征）。

    用于导入时的误类型提示与索引面板的黄色警告；只做检测，不改数据。
    """
    return bool(_TRIGGER_RE.search(str(text or "")))


# 片段知情状态的最保守优先级：数值越小越保守。
# 同文重复片段授权不一致或对应关系存疑时，取最小可见性，不确定即降级。
_CONSERVATIVENESS = {"gated": 0, "cues": 1, "known": 2}


class DocumentContentChangedError(RuntimeError):
    """v0.3.3：索引处理期间文档内容发生变化。

    _index_document 的切片与向量基于处理开始时的内容；若 embedding 挂起期间
    文档被修改（save_document 产生新 content_hash），本轮结果全部过期，
    必须在最终写入事务内检测并整体回滚，绝不提交过期内容。
    sync() 捕获本异常后以最新内容限次重试（MAX_CONTENT_RACE_RETRIES）。
    """

    def __init__(
        self,
        doc_id: str,
        expected: str | None = None,
        actual: str | None = None,
    ) -> None:
        self.doc_id = doc_id
        self.expected = expected
        self.actual = actual
        super().__init__(
            f"文档内容在索引期间发生变化（doc={doc_id}，"
            f"期望 {expected}，实际 {actual}）；已安全中止，未提交过期索引"
        )


def resolve_policy(doc: dict[str, Any]) -> str:
    """文档策略解析（v0.3.1 语义）。

    - 显式 known/gated 永远优先（管理员的最终决定，不受升级影响）；
    - auto：仅内置锚点（id 恰好是 worldview/relations/format_rules 的文档）
      按 AUTO_POLICY_BY_KIND 映射（锚点 id 与 kind 同名，直接按 id 判定）；
    - 一切用户导入档案（id 不在 ANCHOR_DOC_IDS）的 auto 一律解析为
      IMPORTED_DEFAULT_POLICY（gated），无论 kind 是什么 —— 这是 P0-1 的修复：
      relations/worldview 类型导入的档案不再被当成框架已知。
    """
    policy = str(doc.get("knowledge_policy") or "auto")
    if policy in ("known", "gated"):
        return policy
    # v1.2.1：日记是苏知晚自身经历的第一人称记录，默认整篇已知；
    # 仍保留管理员显式 gated 的决定。
    if str(doc.get("kind") or "") == "diary":
        return "known"
    doc_id = str(doc.get("id") or "")
    if doc_id in ANCHOR_DOC_IDS:
        return AUTO_POLICY_BY_KIND.get(doc_id, "gated")
    return IMPORTED_DEFAULT_POLICY


def resolve_chunk_knowledge(doc: dict[str, Any], chunk: dict[str, Any]) -> str:
    status = str(chunk.get("knowledge_status") or "inherit")
    if status in ("known", "gated", "cues"):
        return status
    return "known" if resolve_policy(doc) == "known" else "gated"


class SettingIndex:
    """设定文档的增量索引与语义检索。"""

    # v0.3.3：内容变更竞态的重试上限。超过上限后安全中止（meta 标记 failed、
    # 保留旧计数），绝不提交过期内容；重试本身绝不提升任何片段权限。
    MAX_CONTENT_RACE_RETRIES = 3

    # v0.3.5：缓存构建的版本一致性重试上限。构建期间发生并发授权变更时，
    # 丢弃本次构建结果并重读；超过上限则 fail-closed（不发布任何缓存）。
    MAX_CACHE_BUILD_RETRIES = 5

    def __init__(
        self,
        db: Database,
        settings: Settings,
        embedder: OllamaEmbedder,
    ) -> None:
        self.db = db
        self.settings = settings
        self.embedder = embedder
        self.version = 0
        self._cache_version = -1
        # v0.3.5：保护 version/_cache_version 的检查-提交原子性。
        # 该锁只在极短的同步临界区内持有（绝不跨 await、不嵌套 db._lock），
        # invalidate() 与缓存提交互斥，避免「构建期间版本已变但仍被标记为新版本」。
        self._cache_lock = threading.Lock()
        self._entries: list[dict[str, Any]] = []
        self._docs: dict[str, dict[str, Any]] = {}
        # v0.3.6（DEF-2）：本进程缓存对应的**持久化代际**（schema_meta）。
        # None = 尚未成功构建过任何缓存。
        self._cache_generation: int | None = None

    # ---------- 缓存 ----------
    def invalidate(self) -> None:
        # 与缓存提交互斥：提交要么看到递增后的版本（丢弃构建），
        # 要么在提交完成后才递增（下次检索重建）。
        with self._cache_lock:
            self.version += 1
            self._cache_version = -1

    def _db_generation(self) -> int | None:
        """读取持久化缓存代际；失败返回 None（调用方必须 fail-closed）。

        v0.3.6（DEF-2）：代际存放在 schema_meta，是所有进程共享的、
        随写事务原子提交的单调计数器 —— SQLite 文件锁只保证写入串行化，
        进程内变量看不见别的进程，代际才能。
        """
        try:
            return int(self.db.get_setting_cache_generation())
        except Exception:
            return None

    def _cache_is_current_locked(self) -> bool:
        """调用方必须持有 _cache_lock。"""
        return self._cache_version >= 0 and self._cache_version == self.version

    def _apply_generation(self, generation: int | None) -> bool:
        """把读到的持久化代际与本进程缓存对齐。

        - 代际读取失败（None）→ False，调用方 fail-closed；
        - 代际变化 → 递增 version 并作废旧缓存（无论变化来自本进程还是
          其他进程），这样任何正在进行的检索都会在返回前看到版本变化；
        - 代际未变 → True。

        注意：这里**绝不**在持有 _cache_lock 时访问数据库，避免与
        「db._lock → invalidate() → _cache_lock」形成锁序反转。
        """
        if generation is None:
            return False
        with self._cache_lock:
            if self._cache_generation != generation:
                # 代际变化：旧缓存立即作废。version 递增使在途检索
                # 在返回前校验时必然发现变化并安全中止。
                self.version += 1
                self._cache_version = -1
                self._cache_generation = generation
            return True

    def _acquire_cache(
        self,
    ) -> tuple[int, int, list[dict[str, Any]], dict[str, dict[str, Any]]] | None:
        """原子取得 (version, generation, entries, docs) 快照。

        v0.3.6（DEF-3）：缓存条目与它对应的版本号在**同一把锁内**一次性取出，
        调用方拿到的 entries 与 version 必然配对 —— 不存在「_ensure_cache()
        返回后、再读 version」的窗口，因为根本没有第二次读取。

        v0.3.6（DEF-2）：每次取用前都读一次持久化代际，其他进程提交的
        权限/索引变更会被立即发现并作废本进程缓存。

        返回 None = fail-closed（代际无法确认 / 持续并发变更导致无法构建一致缓存）。
        """
        # 1) 先读跨进程代际（不持 _cache_lock，避免锁序反转）。
        if not self._apply_generation(self._db_generation()):
            return None

        with self._cache_lock:
            if self._cache_is_current_locked():
                # 快照与版本在同一临界区内取得：严格配对。
                generation = self._cache_generation
                if generation is None:
                    return None
                return (
                    self._cache_version,
                    generation,
                    self._entries,
                    self._docs,
                )

        for _attempt in range(self.MAX_CACHE_BUILD_RETRIES):
            generation_at_start = self._db_generation()
            if generation_at_start is None:
                return None
            with self._cache_lock:
                version_at_start = self.version
                # 若其他进程刚刚提交了代际变化，本次构建以最新代际为基线。
                self._cache_generation = generation_at_start

            # ---- 事务外读取（每步各自加 db._lock；这里不持有 db 锁）----
            docs = {
                doc["id"]: doc
                for doc in self.db.list_retrievable_documents()
                if doc["id"] not in ANCHOR_DOC_IDS
                and doc["id"] not in RETIRED_ANCHOR_DOC_IDS
            }
            # v0.3.4 P0-1：检索缓存必须校验索引状态。
            # - indexed：正常检索；partial：允许关键词降级检索（保留原有有效片段，
            #   不因缺少部分向量而丢失）；
            # - failed / pending：旧片段可能对应已被中止的重建，绝不入缓存；
            # - 无 meta 的遗留片段：不能当作有效索引，不入缓存。
            # 片段仍在数据库中保留（便于恢复与排查），但不再参与检索。
            meta_by_doc = {row["doc_id"]: row for row in self.db.list_setting_meta()}
            entries: list[dict[str, Any]] = []
            for chunk in self.db.all_setting_chunks():
                doc = docs.get(chunk["doc_id"])
                if not doc:
                    continue
                meta = meta_by_doc.get(chunk["doc_id"])
                if meta is None or str(meta.get("status") or "") not in (
                    "indexed",
                    "partial",
                ):
                    continue
                vector = None
                blob = chunk.get("vector")
                if blob:
                    try:
                        vector = np.frombuffer(blob, dtype=np.float32).copy()
                    except Exception:
                        vector = None
                if vector is not None and vector.size != int(
                    chunk.get("dim") or vector.size
                ):
                    vector = None
                entries.append({"chunk": chunk, "doc": doc, "vector": vector})

            # v0.3.6（DEF-2）：提交前复查持久化代际 —— 构建期间其他进程
            # 提交的权限变更必须让本次构建作废。
            generation_after = self._db_generation()
            if generation_after is None:
                return None

            # ---- 原子复查 + 提交（与 invalidate 互斥）----
            with self._cache_lock:
                if (
                    version_at_start != self.version
                    or generation_after != generation_at_start
                ):
                    # 构建期间发生授权/索引变更（本进程或跨进程）：丢弃后重读。
                    continue
                self._entries = entries
                self._docs = docs
                # 关键：写入构建开始时的版本（而非 self.version）。
                self._cache_version = version_at_start
                self._cache_generation = generation_at_start
                return (
                    version_at_start,
                    generation_at_start,
                    self._entries,
                    self._docs,
                )

        # fail-closed：多次重试仍无法获得一致快照。
        # 绝不发布包含已撤销权限的旧片段；调用方（search）必须返回检索中止状态。
        # 若并发线程/进程已经发布了「与当前 version 一致」的有效缓存，则保留并
        # 直接返回它（它仍然要接受调用方的代际复核），不做无意义的清空。
        with self._cache_lock:
            if self._cache_is_current_locked() and self._cache_generation is not None:
                return (
                    self._cache_version,
                    self._cache_generation,
                    self._entries,
                    self._docs,
                )
            self._entries = []
            self._docs = {}
            self._cache_version = -1
            return None

    def _ensure_cache(self) -> bool:
        """v0.3.5 兼容入口：是否已存在与当前 version/代际一致的缓存。

        v0.3.6：内部改为 `_acquire_cache()`（原子快照）。检索路径**不再**
        通过本方法拿缓存，而是直接使用 `_acquire_cache()` 返回的快照，
        以避免「先 _ensure_cache 再读 version」的窗口（DEF-3）。

        返回 True = 存在一致缓存；False = fail-closed，调用方必须安全中止检索。
        """
        return self._acquire_cache() is not None

    # ---------- 统计 ----------
    def stats(self) -> dict[str, Any]:
        data = self.db.setting_stats()
        data["vector_dim"] = int(self.settings.get("embedding_dim") or 1024)
        data["retrieval_enabled"] = bool(
            self.settings.get("setting_retrieval_enabled", True)
        )
        data["index_enabled"] = bool(self.settings.get("setting_index_enabled", True))
        return data

    def document_status(self) -> list[dict[str, Any]]:
        """给管理页面用：每份文档的索引状态。

        v0.4.1（E2）：四份内置文档不再从结果里消失，而是显式返回
        `mode="fixed_inject"` / `status="fixed_inject"`，页面据此渲染
        「固定注入」说明，不再通过“缺少条目”推断状态。
        """
        docs = self.db.list_documents(include_inactive=True)
        meta = {row["doc_id"]: row for row in self.db.list_setting_meta()}
        breakdown = self.db.setting_chunk_breakdown()
        auto_unlocked = self.db.unlock_breakdown()
        items: list[dict[str, Any]] = []
        for doc in docs:
            if doc["id"] in FIXED_INJECT_DOC_IDS:
                items.append(
                    {
                        "id": doc["id"],
                        "title": doc["title"],
                        "kind": doc["kind"],
                        "is_active": bool(doc.get("is_active")),
                        "mode": "fixed_inject",
                        "index_enabled": False,
                        "retrieval_enabled": False,
                        "knowledge_policy": str(
                            doc.get("knowledge_policy") or "auto"
                        ),
                        "policy_source": "fixed_inject",
                        "resolved_policy": "fixed_inject",
                        "chunk_breakdown": {},
                        "event_pool_misconfigured": False,
                        "char_count": len(doc.get("content") or ""),
                        "chunk_count": 0,
                        "vector_count": 0,
                        "status": "fixed_inject",
                        "error": None,
                        "indexed_at": None,
                        "auto_unlocked": 0,
                    }
                )
                continue
            row = meta.get(doc["id"]) or {}
            policy = str(doc.get("knowledge_policy") or "auto")
            resolved_policy = resolve_policy(doc)
            if policy in ("known", "gated"):
                policy_source = "explicit"
            elif doc["id"] in ANCHOR_DOC_IDS:
                policy_source = "auto_anchor"
            else:
                policy_source = "auto_imported"
            chunk_breakdown = dict(breakdown.get(doc["id"]) or {})
            # v1.2.2：inherit 片段实际按文档解析策略生效；文档为框架已知时
            # 页面显示也应计入已知，否则会出现「策略=框架已知但片段需授权」。
            if resolved_policy == "known" and chunk_breakdown.get("inherit"):
                inherit_n = int(chunk_breakdown.pop("inherit") or 0)
                chunk_breakdown["known"] = int(chunk_breakdown.get("known") or 0) + inherit_n
            items.append(
                {
                    "id": doc["id"],
                    "title": doc["title"],
                    "kind": doc["kind"],
                    "is_active": bool(doc.get("is_active")),
                    "mode": "indexed",
                    "index_enabled": bool(doc.get("index_enabled", 1)),
                    "retrieval_enabled": bool(doc.get("retrieval_enabled", 1)),
                    "knowledge_policy": policy,
                    "policy_source": policy_source,
                    "resolved_policy": resolved_policy,
                    "chunk_breakdown": chunk_breakdown,
                    "event_pool_misconfigured": (
                        doc["kind"] != "event_pool"
                        and detect_event_pool_content(doc.get("content") or "")
                    ),
                    "char_count": len(doc.get("content") or ""),
                    "chunk_count": int(row.get("chunk_count") or 0),
                    "vector_count": int(row.get("vector_count") or 0),
                    "status": str(row.get("status") or "pending"),
                    "error": row.get("error"),
                    "indexed_at": row.get("indexed_at"),
                    # v0.4.0：自动解锁只抬片段权限，不新增状态值；
                    # 这里给界面一个「有几段是剧情解锁的」计数。
                    "auto_unlocked": int(auto_unlocked.get(doc["id"], 0)),
                }
            )
        return items

    def policy_changes_after_upgrade(self) -> list[dict[str, Any]]:
        """升级期策略收紧提示（P0-1 产品化收尾）。

        约束：
        1. 只检查实际策略为 auto 的导入档案（显式 known/gated 不进列表，
           显式授权就是管理员的最终决定，不误报）；
        2. 新旧解析值都基于当前库中该文档的 policy/kind 实算：
           old 按 v0.3.0 语义（AUTO_POLICY_BY_KIND 按 kind 映射），
           new 按 v0.3.1 语义（导入档案 auto → gated）；
        3. 每次调用实时计算、不持久化任何「待处理」状态：管理员显式
           授权后该档案在下一次响应中自然退出列表。
        """
        changes: list[dict[str, Any]] = []
        for doc in self.db.list_documents(include_inactive=True):
            doc_id = str(doc.get("id") or "")
            if doc_id == "core_persona" or doc_id in ANCHOR_DOC_IDS or doc_id in RETIRED_ANCHOR_DOC_IDS:
                continue
            if str(doc.get("knowledge_policy") or "auto") != "auto":
                continue
            kind = str(doc.get("kind") or "setting")
            old_resolved = AUTO_POLICY_BY_KIND.get(kind, "gated")
            new_resolved = resolve_policy(doc)
            if old_resolved == new_resolved:
                continue
            changes.append(
                {
                    "id": doc_id,
                    "title": doc.get("title") or doc_id,
                    "kind": kind,
                    "old_resolved": old_resolved,
                    "new_resolved": new_resolved,
                }
            )
        return changes

    # ---------- 索引 ----------
    async def sync(
        self,
        *,
        force: bool = False,
        doc_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """增量同步：内容未变跳过；只重建受影响文档；清理已删除文档的索引。"""
        report = {
            "indexed": 0,
            "skipped": 0,
            "failed": 0,
            "removed": 0,
            "chunks": 0,
            "vectors": 0,
            "errors": [],
        }
        indexable = {
            doc["id"]: doc
            for doc in self.db.list_indexable_documents()
            if doc["id"] not in ANCHOR_DOC_IDS
            and doc["id"] not in RETIRED_ANCHOR_DOC_IDS
        }
        wanted = set(doc_ids or [])
        for meta in self.db.list_setting_meta():
            if meta["doc_id"] in indexable:
                continue
            self.db.delete_setting_chunks(meta["doc_id"])
            self.db.delete_setting_meta(meta["doc_id"])
            report["removed"] += 1

        if not self.settings.get("setting_index_enabled", True):
            self.invalidate()
            return report

        for doc_id, doc in indexable.items():
            if wanted and doc_id not in wanted:
                continue
            meta = self.db.get_setting_meta(doc_id)
            if (
                not force
                and meta
                and meta.get("content_hash") == doc["content_hash"]
                and int(meta.get("chunk_count") or 0) > 0
            ):
                report["skipped"] += 1
                continue
            # v0.3.3：内容变更竞态 → 限次重试；其他失败安全中止。
            attempts = 0
            while True:
                attempts += 1
                try:
                    chunk_count, vector_count, status = await self._index_document(doc)
                    report["indexed"] += 1
                    report["chunks"] += chunk_count
                    report["vectors"] += vector_count
                    if status != "indexed":
                        report["failed"] += 0
                    break
                except DocumentContentChangedError as exc:
                    # embedding 挂起期间文档内容被修改：本轮结果已在事务内整体
                    # 回滚，绝不提交过期内容；以最新内容重新索引（限次重试，
                    # 重试本身绝不提升任何片段权限）。
                    fresh = next(
                        (
                            d
                            for d in self.db.list_indexable_documents()
                            if d["id"] == doc_id
                        ),
                        None,
                    )
                    if fresh is None:
                        report["failed"] += 1
                        report["errors"].append(
                            f"{doc.get('title')}: {exc}（文档已不可索引，安全中止）"
                        )
                        self._mark_index_failed(doc_id, doc, str(exc))
                        break
                    if attempts >= self.MAX_CONTENT_RACE_RETRIES:
                        report["failed"] += 1
                        report["errors"].append(
                            f"{doc.get('title')}: {exc}；重试 {attempts} 次后安全中止"
                        )
                        self._mark_index_failed(doc_id, fresh, str(exc))
                        break
                    doc = fresh
                    continue
                except Exception as exc:  # noqa: BLE001
                    report["failed"] += 1
                    report["errors"].append(f"{doc.get('title')}: {exc}")
                    self._mark_index_failed(doc_id, doc, str(exc))
                    break
        self.invalidate()
        return report

    def _mark_index_failed(self, doc_id: str, doc: dict[str, Any], error: str) -> bool:
        """失败标记（v0.3.4 P1）：读取、判断、写入在同一事务（BEGIN IMMEDIATE）。

        - 若另一任务已为更新版本提交成功索引（meta.content_hash == 文档当前
          content_hash 且 != 本次失败尝试的版本）→ 不覆盖，保留新成功索引
          （返回 False）；
        - 若 meta 对应更旧版本（文档已变更但尚无新成功索引）→ 标记 failed：
          旧索引不能服务新文档；计数保留旧值且 content_hash 保持旧值
          （不与新内容错误关联）；
        - 若 meta 与本次失败尝试同版本（含之前是 indexed/partial）→ 本次
          失败是当前版本的最新事实，标记 failed（P0-1：撤出检索，fail-closed）。
        标记成功后 invalidate()（P0-1：failed 文档必须退出检索缓存）。
        返回 True=已标记；False=检测到更新成功索引，跳过。
        """
        marked = False
        with self.db.transaction():
            previous = self.db.get_setting_meta(doc_id)
            current_doc = self.db.get_document(doc_id)
            attempt_hash = str(doc.get("content_hash") or "")
            doc_current_hash = (
                str(current_doc.get("content_hash") or "") if current_doc else ""
            )
            prev_hash = str(previous.get("content_hash") or "") if previous else ""
            if (
                previous is not None
                and prev_hash == doc_current_hash
                and doc_current_hash != attempt_hash
            ):
                # 并发任务已为文档当前版本提交成功索引；本失败任务属于旧版本。
                marked = False
            else:
                previous = previous or {}
                self.db.upsert_setting_meta(
                    doc_id,
                    content_hash=(prev_hash or attempt_hash) or None,
                    chunk_count=int(previous.get("chunk_count") or 0),
                    vector_count=int(previous.get("vector_count") or 0),
                    dim=previous.get("dim"),
                    status="failed",
                    error=error,
                )
                marked = True
        if marked:
            # P0-1：failed 状态必须立即退出检索缓存。
            self.invalidate()
        return marked

    async def _index_document(self, doc: dict[str, Any]) -> tuple[int, int, str]:
        """v0.3.3：并发安全的索引重建（三阶段，修复异步索引 vs 授权竞态）。

        阶段 1（事务外）：切片 + 向量复用规划。向量是纯内容派生数据，
            与权限无关；本阶段不读取任何权限语义。
        阶段 2（事务外）：await embedding。长时间网络操作绝不占用数据库
            事务、不持有任何锁；挂起期间 grant_chunk / grant_document /
            权限收回 / 内容修改可以自由提交。
        阶段 3（最终写入事务，BEGIN IMMEDIATE）：
            3a. 重读文档行：content_hash 与切片时不一致 → 抛
                DocumentContentChangedError 整体回滚（不提交过期内容），
                由 sync() 以最新内容限次重试；
            3b. 重读该文档最新片段与权限状态 —— embedding 挂起期间发生的
                授权/收回已包含在快照中，旧快照就此作废；
            3c. 仅以「最新状态 + 稳定身份规则」重新计算权限继承与降级审计，
                事务外计算的任何权限结果一律弃用；
            3d. 片段写入 + 降级审计 + meta 同事务提交。

        并发正确性依据：所有权限写路径（grant_chunk / grant_document /
        set_event_status）同样通过 Database.transaction()(BEGIN IMMEDIATE)
        提交并与本事务串行化 —— 事务内重读要么看到授权提交后的最新状态
        （继承规则保留授权），要么授权在本事务提交之后才发生。正确性依赖
        SQLite 写事务串行化 + 事务内重读，而不是任何 Python 层内存锁。

        授权继承规则（v0.3.1 起，本轮不变）：主匹配键 = content_hash；FIFO
        弹出保证同文重复片段按相对顺序一一对应；移位保留授权；拆分/合并/
        重写安全降级 inherit + 审计；UID 仅作引用标识，绝不参与授权判定；
        同文歧义取最保守值（gated > cues > known）；inherit 绝不在索引流程
        中被提升为显式授权。
        """
        doc_id = doc["id"]
        content_hash_at_start = str(doc.get("content_hash") or "")
        max_chars = int(self.settings.get("setting_chunk_chars") or 480)
        pieces = split_setting_chunks(doc.get("content") or "", max_chars)

        # ---- 阶段 1（事务外）：切片完成；reuse 只服务向量复用（同 hash 免重
        # 嵌入），与权限无关。
        reuse = {
            row["content_hash"]: row
            for row in self.db.setting_chunks_for(doc_id)
            if row.get("vector")
        }
        pending = [
            index
            for index, (_heading, body) in enumerate(pieces)
            if content_hash(body) not in reuse
        ]

        # ---- 阶段 2（事务外）：await embedding（挂起点 = 竞态窗口）。挂起期间
        # 不持有数据库锁，授权/收回/内容修改可自由提交。
        embedded: dict[int, tuple[bytes | None, int | None]] = {}
        if pending:
            texts = [
                (f"{pieces[i][0]}\n{pieces[i][1]}".strip() if pieces[i][0] else pieces[i][1])
                for i in pending
            ]
            try:
                vectors = await self.embedder.embed(texts)
            except EmbeddingError:
                vectors = None
            except Exception:  # noqa: BLE001
                vectors = None
            if vectors:
                for slot, vector in zip(pending, vectors):
                    arr = np.asarray(vector, dtype=np.float32)
                    norm = float(np.linalg.norm(arr))
                    if norm > 1e-9:
                        arr = arr / norm
                    embedded[slot] = (arr.tobytes(), int(arr.shape[0]))

        # ---- 阶段 3：最终写入事务（内部重读最新内容与权限）----
        with self.db.transaction():
            # 3a：内容变更检测 —— 切片基于旧内容；处理期间内容被修改时本轮
            # 结果全部过期，绝不提交（由 sync() 限次重试）。
            latest_doc = self.db.get_document(doc_id)
            if (
                latest_doc is None
                or str(latest_doc.get("content_hash") or "") != content_hash_at_start
            ):
                raise DocumentContentChangedError(
                    doc_id,
                    content_hash_at_start,
                    latest_doc.get("content_hash") if latest_doc else None,
                )
            doc = latest_doc  # 后续一律使用最新 kind/title（uid 规则不受影响）

            # 3b：事务内重读最新片段与权限状态 —— 竞态修复核心。挂起期间
            # 发生的授权/收回已包含在此快照中；事务外旧快照就此作废。
            old_rows = self.db.setting_chunks_for(doc_id)  # 已按 chunk_index 升序
            rows, matched_pairs, fresh_rows, popped_ids, group_snapshot, ordinal_counter = (
                self._plan_rows(doc_id, pieces, old_rows, doc, reuse)
            )

            # 阶段 2 的向量按片段位置回填（向量不含权限语义，可安全使用）。
            for slot in pending:
                row = rows[slot]
                if row.get("vector") is None and slot in embedded:
                    row["vector"], row["dim"] = embedded[slot]

            # 3c/3d：片段写入 + 降级审计 + meta 同事务提交。
            # v0.3.2 P1(F-06) 语义保留：任何一处写失败都整体回滚，绝不允许
            # 「权限已降级、审计记录丢失」；本事务内的权限一律来自 3b 最新快照。
            self.db.replace_setting_chunks(doc_id, rows)
            self._audit_reindex_downgrades(
                doc_id,
                matched_pairs=matched_pairs,
                fresh_rows=fresh_rows,
                popped_ids=popped_ids,
                group_snapshot=group_snapshot,
                n_new_by_hash=ordinal_counter,
            )
            vector_count = sum(1 for row in rows if row.get("vector"))
            status = "indexed" if vector_count == len(rows) else "partial"
            self.db.upsert_setting_meta(
                doc_id,
                content_hash=doc["content_hash"],
                chunk_count=len(rows),
                vector_count=vector_count,
                dim=int(self.settings.get("embedding_dim") or 1024) if vector_count else None,
                status=status,
                error=None if status == "indexed" else "部分片段缺少向量（Embedding 不可用），已降级为关键词检索",
            )
        return len(rows), vector_count, status

    def _plan_rows(
        self,
        doc_id: str,
        pieces: list[tuple[str, str]],
        old_rows: list[dict[str, Any]],
        doc: dict[str, Any],
        reuse: dict[str, dict[str, Any]],
    ) -> tuple[
        list[dict[str, Any]],
        list[tuple[dict[str, Any], dict[str, Any]]],
        list[dict[str, Any]],
        set[int],
        dict[str, list[dict[str, Any]]],
        dict[str, int],
    ]:
        """基于「事务内重读的最新片段快照」计算新片段与权限继承。

        必须在 Database.transaction() 内部调用：old_rows 必须是提交后的最新
        状态，否则并发授权会被旧快照覆盖（v0.3.3 修复的竞态）。

        规则（v0.3.1 起，本轮不变）：主匹配键 = content_hash（同文档内 FIFO
        弹出）；同文歧义取最保守值（gated > cues > known）；拆分/合并/重写
        降级 inherit + 审计；UID 仅作引用标识，绝不参与授权判定；inherit
        绝不在索引流程中被提升为显式授权。
        """
        old_by_hash: dict[str, list[dict[str, Any]]] = {}
        for row in old_rows:
            old_by_hash.setdefault(row["content_hash"], []).append(row)
        # 旧同 hash 组的整体快照：用于同文歧义保护（多条状态不一致取最保守）。
        group_snapshot = {digest: list(group) for digest, group in old_by_hash.items()}

        def _group_decision(digest: str) -> tuple[str | None, bool]:
            """返回 (组级继承状态, 是否歧义)。无显式授权返回 (None, False)。"""
            explicit = [
                str(row.get("knowledge_status") or "inherit")
                for row in group_snapshot.get(digest, [])
                if str(row.get("knowledge_status") or "inherit")
                in ("known", "gated", "cues")
            ]
            if not explicit:
                return None, False
            distinct = set(explicit)
            if len(distinct) == 1:
                return distinct.pop(), False
            # 同文片段授权不一致：取最小可见性（gated > cues > known），不确定即降级。
            return min(distinct, key=lambda s: _CONSERVATIVENESS[s]), True

        decisions = {digest: _group_decision(digest) for digest in group_snapshot}
        n_old_by_hash = {digest: len(group) for digest, group in group_snapshot.items()}

        rows: list[dict[str, Any]] = []
        matched_pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
        fresh_rows: list[dict[str, Any]] = []
        popped_ids: set[int] = set()
        ordinal_counter: dict[str, int] = {}
        for index, (heading, body) in enumerate(pieces):
            digest = content_hash(body)
            ordinal = ordinal_counter.get(digest, 0)
            ordinal_counter[digest] = ordinal + 1
            uid = chunk_uid(doc_id, digest, ordinal)
            group = old_by_hash.get(digest)
            prev = group.pop(0) if group else None
            if prev is not None:
                popped_ids.add(int(prev["id"]))
                own = str(prev.get("knowledge_status") or "inherit")
                status, _ambiguous = decisions.get(digest, (None, False))
                cues = prev.get("observable_cues")
                vector, dim = prev.get("vector"), prev.get("dim")
                if status is None:
                    # 同 hash 组无显式授权：跟随文档（新）策略，绝不提升。
                    knowledge = "inherit"
                elif own in ("known", "gated", "cues"):
                    # 显式片段：只能继承等价或更保守的显式状态。
                    if _CONSERVATIVENESS[status] <= _CONSERVATIVENESS[own]:
                        knowledge = status
                    else:
                        knowledge = own
                else:
                    # inherit 片段不能被索引流程提升为显式授权；提升只来自 grant。
                    knowledge = "inherit"
                if vector is None:
                    twin = reuse.get(digest)
                    if twin:
                        vector, dim = twin.get("vector"), twin.get("dim")
                # 事件状态机：kind 有效时才继承旧状态；类型刚被修正或状态为空时
                # 按内容重新分类（一键修正依赖这一步重建状态机）。
                if doc["kind"] == "event_pool":
                    if prev.get("event_status"):
                        event_status, trigger = prev.get("event_status"), prev.get("trigger_text")
                    else:
                        event_status, trigger = classify_event(body, heading)
                else:
                    event_status, trigger = None, None
            else:
                # 新内容、拆分、合并产生的新串：安全降级 inherit。
                twin = reuse.get(digest)
                vector, dim = (twin.get("vector"), twin.get("dim")) if twin else (None, None)
                knowledge, cues = "inherit", None
                if doc["kind"] == "event_pool":
                    event_status, trigger = classify_event(body, heading)
                else:
                    event_status, trigger = None, None
            row = {
                "doc_kind": doc["kind"],
                "doc_title": doc["title"],
                "chunk_index": index,
                "heading": heading,
                "text": body,
                "content_hash": digest,
                "chunk_uid": uid,
                "vector": vector,
                "dim": dim,
                "char_count": len(body),
                "knowledge_status": knowledge,
                "observable_cues": cues,
                "event_status": event_status,
                "trigger_text": trigger,
            }
            rows.append(row)
            if prev is not None:
                matched_pairs.append((prev, row))
            else:
                fresh_rows.append(row)

        return (
            rows,
            matched_pairs,
            fresh_rows,
            popped_ids,
            group_snapshot,
            ordinal_counter,
        )

    def _audit_reindex_downgrades(
        self,
        doc_id: str,
        *,
        matched_pairs: list[tuple[dict[str, Any], dict[str, Any]]],
        fresh_rows: list[dict[str, Any]],
        popped_ids: set[int],
        group_snapshot: dict[str, list[dict[str, Any]]],
        n_new_by_hash: dict[str, int],
    ) -> None:
        """重新索引的降级审计：授权的每次变化都必须留痕，禁止静默丢失。

        语义约定（写入 old_chunk_uid/new_chunk_uid）：
        - 授权/撤销操作：old = new = 当前 UID（在 grant_chunk 中写）；
        - 索引降级（身份未变）：old = new = 该片段 UID；
        - 降级（UID 漂移/失效）：old = 旧 UID，new = 新 UID；对应关系不确定时
          new = NULL 并注明「旧 UID 已失效（同文片段增删导致 ordinal 漂移）」；
        - 拆分（一变多）：每个新片段各写一条，引用同一 old_chunk_uid；
        - 合并（多变一）：old_chunk_uid 以 JSON 数组字符串记录多个来源。
        """
        drifted_note = "旧 UID 已失效（同文片段增删导致 ordinal 漂移）"

        def _paired_uid(old_row: dict[str, Any], new_row: dict[str, Any], digest: str) -> str | None:
            # 同文重复片段数量变化时，无法可靠区分是哪一条旧片段对应新片段 → new = NULL。
            if n_old_by_hash_like(digest) != n_new_by_hash.get(digest, 0):
                return None
            return new_row.get("chunk_uid")

        def n_old_by_hash_like(digest: str) -> int:
            return len(group_snapshot.get(digest) or [])

        # 1) 匹配片段：旧显式授权被保守化（同文歧义）时逐条审计。
        for old_row, new_row in matched_pairs:
            old_status = str(old_row.get("knowledge_status") or "inherit")
            new_status = str(new_row["knowledge_status"])
            if old_status not in ("known", "gated", "cues"):
                continue
            if old_status == new_status:
                continue
            digest = str(new_row["content_hash"])
            ambiguous = n_old_by_hash_like(digest) > 1
            new_uid = _paired_uid(old_row, new_row, digest)
            reason = "重新索引：同文片段授权不一致，已取保守值"
            if new_uid is None:
                reason = f"{reason}；{drifted_note}"
            self.db.add_setting_knowledge_event(
                doc_id,
                chunk_index=int(new_row["chunk_index"]),
                from_status=old_status,
                to_status=new_status,
                evidence=reason,
                actor="system",
                old_chunk_uid=old_row.get("chunk_uid"),
                new_chunk_uid=new_uid,
            )

        # 2) 旧片段消失（拆分/合并/重写/删除）：显式授权不得静默丢失。
        leftovers = [
            row
            for group in group_snapshot.values()
            for row in group
            if int(row["id"]) not in popped_ids
        ]
        explicit_leftovers = [
            row
            for row in leftovers
            if str(row.get("knowledge_status") or "inherit") in ("known", "gated", "cues")
        ]
        if not explicit_leftovers:
            return

        def _write_lost(
            sources: list[dict[str, Any]],
            new_row: dict[str, Any] | None,
        ) -> None:
            statuses = sorted(
                {
                    str(row.get("knowledge_status") or "inherit")
                    for row in sources
                    if str(row.get("knowledge_status") or "inherit")
                    in ("known", "gated", "cues")
                }
            )
            if len(sources) == 1:
                old_uid: str | None = sources[0].get("chunk_uid")
            else:
                # 多来源（合并）：JSON 数组字符串，列保持 TEXT，不做关联表。
                old_uid = json.dumps(
                    [row.get("chunk_uid") for row in sources], ensure_ascii=False
                )
            digest = str(new_row["content_hash"]) if new_row else str(sources[0]["content_hash"])
            reason = "重新索引：片段身份变化，授权安全降级"
            if new_row is None:
                reason = f"{reason}（原片段已删除或重写，授权未转移）"
                if n_old_by_hash_like(digest) != n_new_by_hash.get(digest, 0):
                    reason = f"{reason}；{drifted_note}"
            self.db.add_setting_knowledge_event(
                doc_id,
                chunk_index=int(new_row["chunk_index"]) if new_row else None,
                from_status=statuses[0] if len(statuses) == 1 else "mixed",
                to_status="inherit",
                evidence=f"{reason}（原片段状态：{'/'.join(statuses)}）",
                actor="system",
                old_chunk_uid=old_uid,
                new_chunk_uid=new_row.get("chunk_uid") if new_row else None,
            )

        if fresh_rows:
            if len(explicit_leftovers) == 1:
                # 拆分（一变多）：每个新片段各写一条，引用同一 old_chunk_uid。
                for new_row in fresh_rows:
                    _write_lost(explicit_leftovers, new_row)
            elif len(fresh_rows) == 1:
                # 合并（多变一）：所有来源合并写入同一条新片段。
                _write_lost(explicit_leftovers, fresh_rows[0])
            else:
                # 重写：按位置就近 1:1 配对，配不上的旧片段写 new=NULL。
                unused = list(fresh_rows)
                for old_row in sorted(
                    explicit_leftovers, key=lambda r: int(r["chunk_index"])
                ):
                    target = min(
                        unused,
                        key=lambda r: (
                            abs(int(r["chunk_index"]) - int(old_row["chunk_index"])),
                            int(r["chunk_index"]),
                        ),
                    ) if unused else None
                    if target is not None:
                        unused.remove(target)
                        _write_lost([old_row], target)
                    else:
                        _write_lost([old_row], None)
        else:
            for old_row in explicit_leftovers:
                _write_lost([old_row], None)

    async def reindex_document(self, doc_id: str) -> dict[str, Any]:
        return await self.sync(force=True, doc_ids=[doc_id])

    # ---------- v0.3.8：更新导入（原位置替换正文）的两阶段索引 ----------
    async def prepare_content_update(
        self, doc: dict[str, Any], content: str
    ) -> dict[str, Any]:
        """阶段 1（事务外）：切片 + 生成缺失向量。

        只做纯内容派生计算：不写数据库、不读取/不改变任何权限状态。
        任何失败都在写入之前抛出，调用方据此保持原文档与原索引完整不变
        —— 这是「更新导入原子替换」的前提。

        向量按片段 content_hash 缓存复用（与 `_index_document` 同一语义），
        同一份正文重复出现时只嵌入一次；旧文档中同 hash 的片段向量可直接复用。
        """
        doc_id = str(doc["id"])
        max_chars = int(self.settings.get("setting_chunk_chars") or 480)
        pieces = split_setting_chunks(content, max_chars)
        if not pieces:
            raise ValueError("新内容分块结果为空")

        vectors: dict[str, tuple[bytes, int]] = {}
        for row in self.db.setting_chunks_for(doc_id):
            if row.get("vector") and row.get("content_hash"):
                vectors[str(row["content_hash"])] = (
                    row["vector"],
                    int(row.get("dim") or 0),
                )

        reused = 0
        pending_keys: list[str] = []
        pending_texts: list[str] = []
        for heading, body in pieces:
            digest = content_hash(body)
            if digest in vectors:
                reused += 1
                continue
            if digest in pending_keys:
                continue
            pending_keys.append(digest)
            pending_texts.append(
                f"{heading}\n{body}".strip() if heading else body
            )

        embedded = 0
        if pending_texts:
            try:
                embedded_vectors = await self.embedder.embed(pending_texts)
            except EmbeddingError as exc:
                raise EmbeddingError(f"向量索引失败：{exc}", code=exc.code) from exc
            except Exception as exc:  # noqa: BLE001
                raise EmbeddingError(
                    f"向量索引失败：{type(exc).__name__}: {exc}"
                ) from exc
            if len(embedded_vectors) != len(pending_texts):
                raise EmbeddingError(
                    "向量索引失败：Ollama 返回的向量数量与片段数不一致"
                )
            for digest, vector in zip(pending_keys, embedded_vectors):
                arr = np.asarray(vector, dtype=np.float32)
                norm = float(np.linalg.norm(arr))
                if norm > 1e-9:
                    arr = arr / norm
                vectors[digest] = (arr.tobytes(), int(arr.shape[0]))
                embedded += 1

        return {
            "pieces": pieces,
            "vectors": vectors,
            "reused": reused,
            "embedded": embedded,
        }

    def apply_content_update(
        self,
        doc: dict[str, Any],
        content: str,
        prepared: dict[str, Any],
    ) -> dict[str, Any]:
        """阶段 2（事务内）：片段 + 授权审计 + 索引元数据。

        必须在 `Database.transaction()` 内部调用；任何异常都由外层事务整体
        回滚，原文档正文、原片段、原 `setting_index_meta` 与授权审计保持原样。
        文档行（正文/哈希/版本）由调用方在**同一事务**内写入。

        权限规则：
        - 与旧片段正文完全相同的片段沿用原授权（FIFO 匹配）；
        - 新增/改写片段按既有规则降级为 inherit + 审计，绝不提升；
        - 例外（本版新增的更新导入语义）：若更新前**整篇**片段是统一的显式
          `known` 或 `gated`（管理员的「整篇设为已知 / 整篇收回」意图），
          则把该统一状态带到新片段。逐片段混合授权不做转移，仍按既有规则
          降级并留审计，避免把局部授权扩散到未授权的新内容。
        """
        doc_id = str(doc["id"])
        pieces = prepared["pieces"]
        vectors = prepared["vectors"]
        old_rows = self.db.setting_chunks_for(doc_id)
        reuse = {
            str(row["content_hash"]): row
            for row in old_rows
            if row.get("vector")
        }
        (
            rows,
            matched_pairs,
            fresh_rows,
            popped_ids,
            group_snapshot,
            ordinal_counter,
        ) = self._plan_rows(doc_id, pieces, old_rows, doc, reuse)

        for row in rows:
            if row.get("vector") is None:
                pair = vectors.get(str(row["content_hash"]))
                if pair is not None:
                    row["vector"], row["dim"] = pair

        missing = [row for row in rows if row.get("vector") is None]
        if missing:
            raise EmbeddingError(
                f"向量索引未完成：{len(missing)}/{len(rows)} 个片段缺少向量，已取消更新"
            )

        carried = self._carry_uniform_grant(rows, old_rows)

        self.db.replace_setting_chunks(doc_id, rows)
        if carried:
            # 整篇统一授权随正文更新保留：旧片段不是「授权丢失」，而是整篇
            # 意图延续到新内容。写一条文档级审计，避免逐片段误报降级。
            self.db.add_setting_knowledge_event(
                doc_id,
                chunk_index=None,
                from_status=carried,
                to_status=carried,
                evidence="更新导入：整篇统一授权随正文更新保留",
                actor="system",
            )
        else:
            self._audit_reindex_downgrades(
                doc_id,
                matched_pairs=matched_pairs,
                fresh_rows=fresh_rows,
                popped_ids=popped_ids,
                group_snapshot=group_snapshot,
                n_new_by_hash=ordinal_counter,
            )
        dim = int(self.settings.get("embedding_dim") or 1024)
        self.db.upsert_setting_meta(
            doc_id,
            content_hash=content_hash(content),
            chunk_count=len(rows),
            vector_count=len(rows),
            dim=dim,
            status="indexed",
            error=None,
        )

        downgraded = 0
        if not carried:
            for old_row, new_row in matched_pairs:
                old_status = str(old_row.get("knowledge_status") or "inherit")
                if old_status in ("known", "gated", "cues") and str(
                    new_row.get("knowledge_status")
                ) != old_status:
                    downgraded += 1
            downgraded += len(
                [
                    row
                    for group in group_snapshot.values()
                    for row in group
                    if int(row["id"]) not in popped_ids
                    and str(row.get("knowledge_status") or "inherit")
                    in ("known", "gated", "cues")
                ]
            )

        return {
            "chunk_count": len(rows),
            "vector_count": len(rows),
            "status": "indexed",
            "carried_grant": carried,
            "downgraded": downgraded,
            "reused_vectors": int(prepared.get("reused") or 0),
            "embedded_vectors": int(prepared.get("embedded") or 0),
        }

    @staticmethod
    def _carry_uniform_grant(
        rows: list[dict[str, Any]], old_rows: list[dict[str, Any]]
    ) -> str | None:
        """整篇统一授权（全部 known / 全部 gated）随正文更新保留。

        只在更新导入路径调用：这是管理员对整个文档的显式授权意图，而不是
        逐片段内容绑定。混合状态或 `cues`（依赖具体迹象文本）一律不转移。
        """
        if not old_rows:
            return None
        statuses = {
            str(row.get("knowledge_status") or "inherit") for row in old_rows
        }
        if len(statuses) != 1:
            return None
        status = statuses.pop()
        if status not in ("known", "gated"):
            return None
        for row in rows:
            if str(row.get("knowledge_status") or "inherit") == "inherit":
                row["knowledge_status"] = status
        return status

    def set_document_policy(
        self,
        doc_id: str,
        *,
        policy: str | None = None,
        index_enabled: int | None = None,
        retrieval_enabled: int | None = None,
        actor: str = "user",
    ) -> dict[str, Any] | None:
        before = self.db.get_document(doc_id)
        if not before:
            raise KeyError("文档不存在")
        doc = self.db.set_document_flags(
            doc_id,
            knowledge_policy=policy,
            index_enabled=index_enabled,
            retrieval_enabled=retrieval_enabled,
        )
        changed = False
        if policy is not None and policy != before.get("knowledge_policy"):
            self.db.add_setting_knowledge_event(
                doc_id,
                chunk_index=None,
                from_status=str(before.get("knowledge_policy") or "auto"),
                to_status=str(policy),
                evidence="管理页面调整文档知情策略",
                actor=actor,
            )
            changed = True
        # v0.3.4 P0-2：文档级检索开关变化也必须失效缓存——否则挂起中的检索
        # 和后续检索会继续使用已关闭文档的旧条目。
        if index_enabled is not None and int(index_enabled) != int(
            before.get("index_enabled", 1)
        ):
            changed = True
        if retrieval_enabled is not None and int(retrieval_enabled) != int(
            before.get("retrieval_enabled", 1)
        ):
            changed = True
        if changed:
            self.invalidate()
        return doc

    def grant_chunk(
        self,
        doc_id: str,
        chunk_index: int | None = None,
        *,
        knowledge: str,
        observable_cues: str | None = None,
        evidence: str | None = None,
        actor: str = "user",
        chunk_uid: str | None = None,
    ) -> bool:
        """片段授权/撤销。提供 chunk_uid 时按 (doc_id, chunk_uid) 定位片段；
        兼容旧的 chunk_index 入参（页面暂不强制迁移）。

        审计语义：授权/撤销操作中片段未变，old_chunk_uid = new_chunk_uid = 当前 UID。
        """
        if knowledge not in ("known", "gated", "cues", "inherit"):
            raise ValueError("非法的片段知情状态")
        # v0.3.3：片段定位与当前状态读取移入事务内 —— 与并发索引重建或其他
        # 授权操作经 BEGIN IMMEDIATE 串行化，审计 from_status 一律取提交后
        # 的最新状态，消除「读取-挂起-写入」窗口。
        with self.db.transaction():
            if chunk_uid:
                current = next(
                    (
                        row
                        for row in self.db.setting_chunks_for(doc_id)
                        if row.get("chunk_uid") == chunk_uid
                    ),
                    None,
                )
                if current is None:
                    raise KeyError("片段不存在（chunk_uid 无效或已失效）")
                target_index = int(current["chunk_index"])
            else:
                if chunk_index is None:
                    raise ValueError("需要 chunk_index 或 chunk_uid 之一")
                chunks = {
                    row["chunk_index"]: row
                    for row in self.db.setting_chunks_for(doc_id)
                }
                current = chunks.get(int(chunk_index))
                if not current:
                    raise KeyError("片段不存在")
                target_index = int(chunk_index)
            # v0.3.2 P1(F-06)：片段状态与授权审计同事务，二者同时成功或同时回滚。
            ok = self.db.update_setting_chunk_knowledge(
                doc_id,
                target_index,
                knowledge_status=knowledge,
                observable_cues=observable_cues,
            )
            if ok:
                self.db.add_setting_knowledge_event(
                    doc_id,
                    chunk_index=target_index,
                    from_status=str(current.get("knowledge_status") or "inherit"),
                    to_status=knowledge,
                    evidence=evidence,
                    actor=actor,
                    old_chunk_uid=current.get("chunk_uid"),
                    new_chunk_uid=current.get("chunk_uid"),
                )
        if ok:
            self.invalidate()
        return ok

    def grant_document(
        self,
        doc_id: str,
        *,
        knowledge: str,
        evidence: str | None = None,
        actor: str = "user",
    ) -> dict[str, Any]:
        """文档级授权：把该文档所有跟随策略的片段改成指定状态，并留审计。"""
        if knowledge not in ("known", "gated", "cues"):
            raise ValueError("非法的知情状态")
        changed = 0
        # v0.3.2 P1(F-06)：整篇授权/收回的所有片段状态与全部审计记录同事务。
        # v0.3.3：片段清单读取移入事务内，逐片段 from_status 取提交后最新值；
        # 并发的重复整篇授权会因状态已相同而自然跳过，不产生重复审计。
        with self.db.transaction():
            chunks = self.db.setting_chunks_for(doc_id)
            if not chunks:
                raise KeyError("该文档还没有索引片段")
            for chunk in chunks:
                if str(chunk.get("knowledge_status") or "inherit") == knowledge:
                    continue
                if self.db.update_setting_chunk_knowledge(
                    doc_id, int(chunk["chunk_index"]), knowledge_status=knowledge
                ):
                    changed += 1
                    # 整篇授权同样逐片段留身份痕迹（同一状态时不再重复写）。
                    self.db.add_setting_knowledge_event(
                        doc_id,
                        chunk_index=int(chunk["chunk_index"]),
                        from_status=str(chunk.get("knowledge_status") or "inherit"),
                        to_status=knowledge,
                        evidence=evidence or "管理页面整篇授权",
                        actor=actor,
                        old_chunk_uid=chunk.get("chunk_uid"),
                        new_chunk_uid=chunk.get("chunk_uid"),
                    )
            self.db.add_setting_knowledge_event(
                doc_id,
                chunk_index=None,
                from_status="mixed",
                to_status=knowledge,
                evidence=evidence or "管理页面整篇授权",
                actor=actor,
            )
        self.invalidate()
        return {"doc_id": doc_id, "knowledge": knowledge, "changed": changed}

    def set_event_status(
        self,
        doc_id: str,
        chunk_index: int,
        status: str,
        *,
        evidence: str | None = None,
        actor: str = "user",
    ) -> bool:
        if status not in EVENT_STATUS_CODES:
            raise ValueError("非法的事件状态")
        # v0.3.3：状态迁移的读取、校验、写入、审计全部在同一事务内 ——
        # v0.3.2 中此处为两条独立写事务（状态先提交、审计后提交），存在
        # 「状态已变、审计丢失」窗口；本轮按 P0-3 补齐原子性。
        with self.db.transaction():
            chunks = {
                row["chunk_index"]: row
                for row in self.db.setting_chunks_for(doc_id)
            }
            current = chunks.get(int(chunk_index))
            if not current:
                raise KeyError("片段不存在")
            from_status = str(current.get("event_status") or "needs_review")
            allowed = EVENT_TRANSITIONS.get(from_status, ())
            if status not in allowed:
                raise ValueError(f"不允许的状态迁移：{from_status} → {status}")
            ok = self.db.set_event_status(doc_id, int(chunk_index), status)
            if ok:
                self.db.add_setting_knowledge_event(
                    doc_id,
                    chunk_index=int(chunk_index),
                    from_status=f"event:{from_status}",
                    to_status=f"event:{status}",
                    evidence=evidence,
                    actor=actor,
                    old_chunk_uid=current.get("chunk_uid"),
                    new_chunk_uid=current.get("chunk_uid"),
                )
        if ok:
            self.invalidate()
        return ok

    # ---------- v0.4.16：注入后的主线自动推进 ----------
    def mark_event_injected(
        self,
        doc_id: str,
        heading: str,
        *,
        actor: str = "auto_progress",
        evidence: str | None = None,
    ) -> list[int]:
        """v1.2.4：事件经模型复核确认在本轮回复中实际发生后，把同标题下仍可注入的片段推进为 triggered。

        - 仅由 main.py 的回复后确认流程调用；单纯注入不再自动推进；
        - 只处理同一文档、同一事件标题（heading 完全相同）且状态为
          untriggered / conditions_met 的片段；
        - 整组片段在同一事务内更新并逐条写审计，最后统一失效缓存一次；
        - 不会改动 needs_review / happened / finished / abandoned 等其它状态。
        返回本次被推进的 chunk_index 列表。
        """
        target_doc = str(doc_id or "").strip()
        target_heading = str(heading or "").strip()
        if not target_doc or not target_heading:
            return []
        changed: list[int] = []
        with self.db.transaction():
            chunks = self.db.setting_chunks_for(target_doc)
            for row in chunks:
                if str(row.get("heading") or "").strip() != target_heading:
                    continue
                current = str(row.get("event_status") or "")
                if current not in EVENT_INJECTABLE_STATUSES:
                    continue
                idx = int(row["chunk_index"])
                ok = self.db.set_event_status(target_doc, idx, "triggered")
                if not ok:
                    continue
                self.db.add_setting_knowledge_event(
                    target_doc,
                    chunk_index=idx,
                    from_status=f"event:{current}",
                    to_status="event:triggered",
                    evidence=evidence,
                    actor=actor,
                    old_chunk_uid=row.get("chunk_uid"),
                    new_chunk_uid=row.get("chunk_uid"),
                )
                changed.append(idx)
        if changed:
            self.invalidate()
        return changed

    def reset_event_progress(self) -> dict[str, Any]:
        """把事件池全部事件片段复位为初始状态，并回退所有未撤销的剧情解锁。

        用于「新建故事 = 彻底重开」：让主线从 01 重新开始，已触发事件不再被跳过。
        """
        event_docs = {
            str(doc.get("id") or "")
            for doc in self.db.list_documents(include_inactive=True)
            if str(doc.get("kind") or "") == "event_pool"
        }
        revoked_runs = 0
        revoked_chunks = 0
        seen_runs: set[str] = set()
        offset = 0
        while True:
            rows = self.db.list_setting_unlocks(limit=500, offset=offset)
            if not rows:
                break
            offset += len(rows)
            for row in rows:
                if row.get("revoked_at"):
                    continue
                run_key = str(row.get("run_key") or "")
                if not run_key or run_key in seen_runs:
                    continue
                seen_runs.add(run_key)
                res = self.revoke_unlock_run(run_key=run_key, actor="story_reset")
                revoked_runs += 1
                revoked_chunks += int(res.get("chunks") or 0)
        reset_chunks = 0
        with self.db.transaction():
            for chunk in self.db.all_setting_chunks():
                doc_id = str(chunk.get("doc_id") or "")
                if doc_id not in event_docs:
                    continue
                current = str(chunk.get("event_status") or "").strip()
                # 只回退「剧情进度」类状态；needs_review 属于文档本身的待确认标记，保持不变。
                if current not in {
                    "conditions_met",
                    "triggered",
                    "happened",
                    "finished",
                    "abandoned",
                }:
                    continue
                initial, _trigger = classify_event(
                    str(chunk.get("text") or ""), str(chunk.get("heading") or "")
                )
                if initial == "needs_review":
                    initial = "untriggered"
                if current == initial:
                    continue
                idx = int(chunk["chunk_index"])
                if not self.db.set_event_status(doc_id, idx, initial):
                    continue
                self.db.add_setting_knowledge_event(
                    doc_id,
                    chunk_index=idx,
                    from_status=f"event:{current}",
                    to_status=f"event:{initial}",
                    evidence="新建故事：彻底重开，事件池进度复位",
                    actor="story_reset",
                    old_chunk_uid=chunk.get("chunk_uid"),
                    new_chunk_uid=chunk.get("chunk_uid"),
                )
                reset_chunks += 1
        self.invalidate()
        return {
            "reset_chunks": reset_chunks,
            "revoked_unlock_runs": revoked_runs,
            "revoked_unlock_chunks": revoked_chunks,
        }

    # ---------- 检索 ----------
    @staticmethod
    def _is_plot_or_event_doc(doc_kind: str, doc_title: str) -> bool:
        if str(doc_kind or "") == "event_pool":
            return True
        title = str(doc_title or "")
        return any(k in title for k in ("主线", "剧情", "阶段", "事件池"))

    async def search(
        self,
        query: str,
        *,
        top_k: int | None = None,
        min_score: float | None = None,
    ) -> SettingSearchResult:
        query = str(query or "").strip()
        started = time.perf_counter()
        if not self.settings.get("setting_retrieval_enabled", True):
            return SettingSearchResult(status="ok", reason="disabled", query=query)
        if not query:
            return SettingSearchResult(status="ok", reason="empty_query", query=query)

        # v0.3.6（DEF-3）：缓存快照与版本号在同一把锁内一次性取得，
        # 二者严格配对；不再出现「先 _ensure_cache() 再读 version」的窗口。
        # v0.3.6（DEF-2）：快照同时携带持久化代际，用于返回前跨进程复核。
        cache = self._acquire_cache()
        if cache is None:
            return SettingSearchResult(
                status="unavailable",
                reason="stale_cache_build: 缓存构建期间权限/索引状态持续变化，已安全中止本轮设定检索",
                query=query,
                latency_ms=round((time.perf_counter() - started) * 1000, 1),
            )
        version_at_start, generation_at_start, entries, _docs = cache
        if not entries:
            return SettingSearchResult(
                status="ok",
                reason="empty_index",
                query=query,
                latency_ms=round((time.perf_counter() - started) * 1000, 1),
            )

        top_k = int(top_k or self.settings.get("setting_top_k") or 3)
        top_k = max(1, min(top_k, 10))
        min_score = float(
            self.settings.get("setting_min_score")
            if min_score is None
            else min_score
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

        # v0.3.5：挂起期间权限/索引发生变化（invalidate）→ 旧缓存作废，
        # 重读最新缓存后再评分；重读失败则安全中止。
        # 评分与返回之间无 await，不会被并发收回插入。
        if self.version != version_at_start:
            cache = self._acquire_cache()
            if cache is None:
                return SettingSearchResult(
                    status="unavailable",
                    reason="stale_cache_build: 缓存构建期间权限/索引状态持续变化，已安全中止本轮设定检索",
                    query=query,
                    latency_ms=round((time.perf_counter() - started) * 1000, 1),
                )
            # 重读后以新快照作为评分与返回前校验的基线（评分使用的是新条目）。
            version_at_start, generation_at_start, entries, _docs = cache
            if not entries:
                return SettingSearchResult(
                    status="ok",
                    reason="empty_index_after_revoke",
                    query=query,
                    latency_ms=round((time.perf_counter() - started) * 1000, 1),
                )

        scored: list[SettingItem] = []
        for entry in entries:
            chunk = entry["chunk"]
            doc = entry["doc"]
            haystack = " ".join(
                [
                    str(chunk.get("heading") or ""),
                    str(chunk.get("text") or ""),
                    str(chunk.get("observable_cues") or ""),
                ]
            )
            kw = keyword_score(query, haystack)
            cos = 0.0
            vector = entry["vector"]
            if query_vector is not None and vector is not None:
                cos = float(vector @ query_vector)
            if query_vector is not None and vector is not None:
                score = 0.75 * max(0.0, cos) + 0.25 * kw
                threshold = min_score
            else:
                score = kw
                threshold = max(0.05, min_score * 0.12)
            doc_kind_value = chunk.get("doc_kind") or doc.get("kind") or ""
            doc_title_value = chunk.get("doc_title") or doc.get("title") or ""
            is_plot_kw_hit = (
                len(query) >= 2
                and kw >= 0.6
                and self._is_plot_or_event_doc(doc_kind_value, doc_title_value)
            )
            if score < threshold:
                if not is_plot_kw_hit:
                    continue
                score = threshold
            # v1.1.3：日记是苏知晚第一人称私人视角，命中阈值后加权，让它在同等相关时
            # 优先于普通设定文档进入上下文（不改变门槛，避免无关日记被硬塞）。
            if doc_kind_value == "diary":
                score += 0.15
            scored.append(
                SettingItem(
                    doc_id=chunk["doc_id"],
                    doc_title=chunk.get("doc_title") or doc.get("title") or "",
                    doc_kind=doc_kind_value,
                    chunk_index=int(chunk["chunk_index"]),
                    heading=str(chunk.get("heading") or ""),
                    text=str(chunk.get("text") or ""),
                    score=score,
                    cos=max(0.0, cos),
                    keyword=kw,
                    knowledge=resolve_chunk_knowledge(doc, chunk),
                    observable_cues=str(chunk.get("observable_cues") or ""),
                    event_status=chunk.get("event_status"),
                )
            )

        scored.sort(key=lambda item: item.score, reverse=True)
        candidates = scored[: max(top_k * 4, 12)]
        selected: list[SettingItem] = []
        seen_hash: set[str] = set()
        seen_norm: list[str] = []
        diary_selected = 0
        for item in candidates:
            # v1.2.4：日记单轮最多选 2 条，避免当天日记整篇占满设定检索预算。
            if item.doc_kind == "diary":
                if diary_selected >= DIARY_RECALL_MAX_CHUNKS:
                    continue
            digest = content_hash(item.text)
            if digest in seen_hash:
                continue
            norm = normalize_text(item.text)
            if norm and any(norm == old for old in seen_norm):
                continue
            seen_hash.add(digest)
            seen_norm.append(norm)
            selected.append(item)
            if item.doc_kind == "diary":
                diary_selected += 1
            if len(selected) >= top_k:
                break

        # v1.1.3：事件池保底。固定主线片段在语义分上常输给世界观/家庭规则等
        # 解释性设定，导致用户明确提到「训诫室」等事件关键词时，固定主线被
        # top_k 截掉、模型看不到事件正文。若本轮关键词命中事件池片段但结果里
        # 没有事件池片段，则用最高分的命中片段替换掉最低分的非事件片段。
        if (
            len(query) >= 2
            and selected
            and not any(self._is_plot_or_event_doc(it.doc_kind, it.doc_title) for it in selected)
        ):
            event_hits = [
                it
                for it in sorted(scored, key=lambda x: x.score, reverse=True)
                if self._is_plot_or_event_doc(it.doc_kind, it.doc_title) and it.keyword >= 0.6
            ]
            for item in event_hits:
                digest = content_hash(item.text)
                if digest in seen_hash:
                    continue
                norm = normalize_text(item.text)
                if norm and any(norm == old for old in seen_norm):
                    continue
                replaceable = [it for it in selected if not self._is_plot_or_event_doc(it.doc_kind, it.doc_title)]
                if not replaceable:
                    break
                victim = min(replaceable, key=lambda it: it.score)
                selected.remove(victim)
                selected.append(item)
                selected.sort(key=lambda it: it.score, reverse=True)
                break

        # v1.1.3：日记保底。日记一旦通过相关性门槛，至少保留一个片段进入本轮
        # 设定块，避免她自己的第一人称记录被普通设定文档挤掉。
        if selected and not any(it.doc_kind == "diary" for it in selected):
            diary_hits = [
                it
                for it in sorted(scored, key=lambda x: x.score, reverse=True)
                if it.doc_kind == "diary"
            ]
            for item in diary_hits:
                digest = content_hash(item.text)
                if digest in seen_hash:
                    continue
                norm = normalize_text(item.text)
                if norm and any(norm == old for old in seen_norm):
                    continue
                replaceable = [it for it in selected if not self._is_plot_or_event_doc(it.doc_kind, it.doc_title)]
                if not replaceable:
                    replaceable = list(selected)
                if not replaceable:
                    break
                victim = min(replaceable, key=lambda it: it.score)
                selected.remove(victim)
                selected.append(item)
                selected.sort(key=lambda it: it.score, reverse=True)
                break

        status = "ok" if query_vector is not None else "degraded"
        reason = (
            "semantic+keyword"
            if query_vector is not None
            else f"keyword_fallback ({embedding_reason})"
        )
        # v0.3.4 P0-2 / v0.3.5 / v0.3.6：返回前最终校验（防跨线程 invalidate
        # 插入在评分与返回之间）——若版本再次变化，本轮直接安全中止，
        # 绝不返回旧权限快照的内容。
        # v0.3.6（DEF-2）：额外复核持久化代际；代际读取失败同样中止
        # （fail-closed：无法确认缓存有效性就绝不返回内容）。
        if self.version != version_at_start:
            return SettingSearchResult(
                status="unavailable",
                reason="stale_cache: 检索期间权限/索引状态发生变化，已安全中止本轮设定检索",
                query=query,
                latency_ms=round((time.perf_counter() - started) * 1000, 1),
                embedding_dim=int(query_vector.shape[0]) if query_vector is not None else None,
            )
        if self._db_generation() != generation_at_start:
            # 其他进程在本轮检索期间提交了权限/索引变更：本进程缓存已过期。
            # 显式作废（version 递增），下一轮检索必然重建。
            self.invalidate()
            return SettingSearchResult(
                status="unavailable",
                reason="stale_cache: 检索期间其他进程提交了权限/索引变更，已安全中止本轮设定检索",
                query=query,
                latency_ms=round((time.perf_counter() - started) * 1000, 1),
                embedding_dim=int(query_vector.shape[0]) if query_vector is not None else None,
            )
        return SettingSearchResult(
            status=status,
            reason=reason,
            query=query,
            items=selected,
            candidates=candidates,
            latency_ms=round((time.perf_counter() - started) * 1000, 1),
            embedding_dim=int(query_vector.shape[0]) if query_vector is not None else None,
        )



    @staticmethod
    def event_seq_num(heading: str = "", text: str = "") -> int | None:
        h = (heading or "").strip()
        t = (text or "").strip()
        m = _SEQ_NUM_RE.match(h) or _SEQ_NUM_RE.match(t)
        if m:
            return int(m.group(1))
        hidden_map = {
            "隐藏主线一": 101,
            "隐藏主线二": 102,
            "隐藏主线三": 103,
            "隐藏主线四": 104,
            "隐藏主线五": 105,
        }
        for k, v in hidden_map.items():
            if h.startswith(k) or t.startswith(k):
                return v
        return None

    def event_sequence_state(self) -> tuple[int | None, bool]:
        """返回 (当前最靠前未触发顺序事件编号, 是否处于连续高压主线锁定区)。"""
        cache = self._acquire_cache()
        if cache is None:
            return None, False
        _ver, _gen, entries, _docs = cache
        untriggered_seqs: list[int] = []
        seq18_triggered = False
        seq101_untriggered = False
        seq104_triggered = False
        seq105_untriggered = False
        for entry in entries:
            chunk = entry["chunk"]
            doc = entry["doc"]
            if str(doc.get("kind") or chunk.get("doc_kind") or "") != "event_pool":
                continue
            status = chunk.get("event_status")
            seq = self.event_seq_num(str(chunk.get("heading") or ""), str(chunk.get("text") or ""))
            if seq is None:
                continue
            if seq == 18 and status == "triggered":
                seq18_triggered = True
            if seq == 104 and status == "triggered":
                seq104_triggered = True
            if status in EVENT_INJECTABLE_STATUSES:
                untriggered_seqs.append(seq)
                if seq == 101:
                    seq101_untriggered = True
                if seq == 105:
                    seq105_untriggered = True
        min_seq = min(untriggered_seqs) if untriggered_seqs else None
        locked = False
        if min_seq is not None and ((17 <= min_seq <= 23) or min_seq in (101, 104, 105)):
            locked = True
        elif seq18_triggered and seq101_untriggered:
            locked = True
        elif seq104_triggered and seq105_untriggered:
            locked = True
        return min_seq, locked

    def event_seq_statuses(self) -> dict[int, set[str]]:
        """返回各主线编号当前的所有 event_status 集合（用于前置条件校验）。"""
        cache = self._acquire_cache()
        if cache is None:
            return {}
        _ver, _gen, entries, _docs = cache
        statuses: dict[int, set[str]] = {}
        for entry in entries:
            chunk = entry["chunk"]
            doc = entry["doc"]
            if str(doc.get("kind") or chunk.get("doc_kind") or "") != "event_pool":
                continue
            status = str(chunk.get("event_status") or "")
            if not status:
                continue
            seq = self.event_seq_num(str(chunk.get("heading") or ""), str(chunk.get("text") or ""))
            if seq is not None:
                statuses.setdefault(seq, set()).add(status)
        return statuses

    @staticmethod
    def is_random_event(heading: str = "", text: str = "") -> bool:
        h = (heading or "").strip()
        t = (text or "").strip()
        return bool(_RANDOM_EVENT_RE.match(h) or _RANDOM_EVENT_RE.match(t))

    @staticmethod
    def is_conditional_event(heading: str = "", text: str = "") -> bool:
        h = (heading or "").strip()
        t = (text or "").strip()
        return bool(_CONDITIONAL_EVENT_RE.match(h) or _CONDITIONAL_EVENT_RE.match(t))

    @staticmethod
    def prerequisite_met(
        heading: str,
        text: str,
        seq_statuses: dict[int, set[str]],
    ) -> bool:
        """校验 Cxx 或带显式前置条件事件是否满足前置阶段要求。"""
        if not seq_statuses:
            return True
        done = {"happened", "finished"}
        h = (heading or "").strip()
        probe = h or (text or "").strip()[:40]
        # R15｜私人理发屋：要求在固定主线 08 之后
        if probe.startswith("R15"):
            if 8 in seq_statuses and not (seq_statuses[8] & done):
                return False
        # R18｜海边与手机树洞的双面日常：要求在 17/18 暴露之前
        elif probe.startswith("R18"):
            if (seq_statuses.get(17, set()) & done) or (seq_statuses.get(18, set()) & done):
                return False
        # R29｜普通生病：记忆封闭阶段（隐藏主线一已完成、隐藏主线四未完成）不触发
        elif probe.startswith("R29"):
            if (seq_statuses.get(101, set()) & done) and not (seq_statuses.get(104, set()) & done):
                return False
        # C02｜学校心理健康或老师电话回访、C07｜家长会后的清算：要求 10（家长会）已发生
        elif probe.startswith("C02") or probe.startswith("C07"):
            if 10 in seq_statuses and not (seq_statuses[10] & done):
                return False
        return True

    def proactive_events(
        self,
        *,
        exclude: set[tuple[str, int]] | None = None,
        budget: int = 800,
        max_items: int = 1,
        prefer_random: bool = False,
    ) -> list[SettingItem]:
        """v0.4.3：主动剧情推进候选（不依赖用户本轮关键词）。

        从已授权（known）且处于可注入状态（untriggered / conditions_met）的
        event_pool 片段中：
        1. 优先选出编号最靠前的一条顺序事件（如 01｜...），保证主线稳步推进；
        2. 再随机抽取一条非顺序编号事件（如 R01｜... 或其他随机日常），供苏知晚主动带入。

        v0.4.7：
        - 「触发时机：」「剧情方向：」这类纯标题行不再算候选；
        - 选中事件后会并入同一文档里紧跟其后的正文片段（遇到下一条事件标题即停止），
          避免只注入标题丢掉正文；
        - prefer_random=True 时本轮优先给随机事件，防止随机池被顺序事件长期挤掉。
        """
        if not self.settings.get("setting_retrieval_enabled", True):
            return []
        if not self.settings.get("proactive_event_enabled", True):
            return []
        cache = self._acquire_cache()
        if cache is None:
            return []
        _ver, _gen, entries, _docs = cache
        if not entries:
            return []

        excluded = exclude or set()
        sequential: list[tuple[int, str, int, SettingItem]] = []
        random_pool: list[SettingItem] = []
        by_doc: dict[str, list[tuple[int, dict]]] = {}

        for entry in entries:
            chunk = entry["chunk"]
            doc = entry["doc"]
            if str(doc.get("kind") or chunk.get("doc_kind") or "") != "event_pool":
                continue
            status = chunk.get("event_status")
            if status not in EVENT_INJECTABLE_STATUSES:
                continue
            if resolve_chunk_knowledge(doc, chunk) != "known":
                continue
            doc_id = str(chunk["doc_id"])
            cidx = int(chunk["chunk_index"])
            if (doc_id, cidx) in excluded:
                continue
            heading = str(chunk.get("heading") or "").strip()
            raw_text = str(chunk.get("text") or "")
            # v0.4.7：先剥掉纯标题式元信息行，剩下的才是真正可注入的正文。
            text = strip_event_meta_lines(raw_text)
            if heading and text.splitlines() and text.splitlines()[0].strip() == heading:
                text = "\n".join(text.splitlines()[1:]).strip()
            seq_match = _SEQ_NUM_RE.match(heading) or _SEQ_NUM_RE.match(raw_text.strip())
            hidden_map = {"隐藏主线一": 101, "隐藏主线二": 102, "隐藏主线三": 103, "隐藏主线四": 104, "隐藏主线五": 105}
            hidden_num = next(
                (v for k, v in hidden_map.items() if heading.startswith(k) or raw_text.strip().startswith(k)),
                None,
            )
            # 纯元信息行且不属于任何编号事件：不是可注入事件。
            if not text and not seq_match and hidden_num is None and not heading:
                continue
            by_doc.setdefault(doc_id, []).append((cidx, chunk))
            item = SettingItem(
                doc_id=doc_id,
                doc_title=chunk.get("doc_title") or doc.get("title") or "",
                doc_kind=chunk.get("doc_kind") or doc.get("kind") or "event_pool",
                chunk_index=cidx,
                heading=heading,
                text=text,
                score=1.0,
                cos=0.0,
                keyword=0.0,
                knowledge="known",
                observable_cues=str(chunk.get("observable_cues") or ""),
                event_status=status,
            )
            if seq_match:
                sequential.append((int(seq_match.group(1)), doc_id, cidx, item))
            elif hidden_num is not None:
                sequential.append((hidden_num, doc_id, cidx, item))
            elif self.is_random_event(heading, raw_text):
                random_pool.append(item)
        for rows in by_doc.values():
            rows.sort(key=lambda row: row[0])

        def extend_body(doc_id: str, after_index: int, parts: list[str], used: int, limit: int) -> tuple[list[str], int]:
            """并入同一文档里紧跟其后的正文片段，遇到下一条事件标题即停止。"""
            appended = 0
            for idx, chunk in by_doc.get(doc_id, []):
                if idx <= after_index:
                    continue
                if appended >= 6:
                    break
                raw = str(chunk.get("text") or "")
                first = raw.strip().splitlines()[0].strip() if raw.strip() else ""
                head = str(chunk.get("heading") or "").strip()
                if any(
                    part and (_EVENT_LINE_HEADING_RE.match(part) or _SEQ_NUM_RE.match(part))
                    for part in (head, first)
                ):
                    break
                if str(chunk.get("event_status") or "") not in EVENT_INJECTABLE_STATUSES:
                    continue
                body = strip_event_meta_lines(raw)
                if not body:
                    continue
                if parts and used + len(body) > limit:
                    break
                parts.append(body)
                used += len(body) + 1
                appended += 1
            return parts, used

        seq_statuses = self.event_seq_statuses()

        def random_item(limit: int) -> SettingItem | None:
            eligible_random = [
                it for it in random_pool
                if self.prerequisite_met(it.heading, it.text, seq_statuses)
            ]
            if not eligible_random:
                return None
            by_group: dict[tuple[str, str], list[SettingItem]] = {}
            for item in eligible_random:
                grp = (item.doc_id, item.heading or str(item.chunk_index))
                by_group.setdefault(grp, []).append(item)
            chosen_group = random.choice(list(by_group.values()))
            chosen_group.sort(key=lambda it: it.chunk_index)
            base = chosen_group[0]
            parts: list[str] = []
            used = 0
            last_idx = base.chunk_index
            for item in chosen_group:
                if parts and used + len(item.text) > limit:
                    break
                parts.append(item.text)
                used += len(item.text) + 1
                last_idx = item.chunk_index
            parts, used = extend_body(base.doc_id, last_idx, parts, used, limit)
            base.text = "\n".join(part for part in parts if part).strip()
            if not base.text:
                return None
            return base

        mainline_locked = False
        if sequential:
            sequential.sort(key=lambda row: (row[0], row[1], row[2]))
            first_seq_num, _first_doc_id, _cidx, first_item = sequential[0]
            # 17(被打/树洞暴露)..23(美术刀)、101(隐藏主线一) 及 104~105(隐藏主线四~五) 为连续高压主线，严禁穿插任何随机事件
            if (17 <= first_seq_num <= 23) or first_seq_num in (101, 104, 105) or (
                "锁定连续主线" in first_item.text or "禁止插入任何随机事件" in first_item.text
            ):
                mainline_locked = True

        if prefer_random and not mainline_locked:
            chosen = random_item(budget)
            if chosen is not None:
                return [chosen]

        picked: list[SettingItem] = []
        used_chars = 0

        if sequential:
            first_seq_num, first_doc_id, first_idx, first_item = sequential[0]
            seq_budget = max(budget, 1200)
            merged_parts: list[str] = [first_item.text]
            used_chars = len(first_item.text) + 1
            last_idx = first_idx
            for seq_num, doc_id, idx, item in sequential[1:]:
                if seq_num != first_seq_num or doc_id != first_doc_id:
                    break
                if used_chars + len(item.text) > seq_budget:
                    break
                merged_parts.append(item.text)
                used_chars += len(item.text) + 1
                last_idx = idx
            merged_parts, used_chars = extend_body(first_doc_id, last_idx, merged_parts, used_chars, seq_budget)
            first_item.text = "\n".join(part for part in merged_parts if part).strip()
            if first_item.text:
                picked.append(first_item)

        if (not mainline_locked) and len(picked) < max_items:
            chosen_item = random_item(max(budget - used_chars, 200))
            if chosen_item is not None:
                picked.append(chosen_item)

        return picked[:max_items]

    # ---------- v0.4.0 剧情自动解锁 ----------
    async def recall_for_unlock(
        self,
        segments: list[str],
        *,
        min_score: float,
        per_doc: int = 4,
        max_candidates: int = 30,
        include_event_pool: bool = False,
    ) -> dict[str, Any]:
        """为「剧情结束」召回候选片段（只读，不修改任何状态）。

        与 search() 共用同一份缓存快照与代际复核，因此不会绕过索引状态、
        停用文档、检索开关等既有过滤；额外只保留当前解析为 gated 的片段。
        已 known 的片段不参与（无需解锁），cues / 锚点 / 事件池默认排除。
        """
        segments = [str(seg or "").strip() for seg in segments if str(seg or "").strip()]
        if not segments:
            return {
                "status": "ok",
                "reason": "empty_text",
                "candidates": [],
                "degraded": False,
            }
        if not self.settings.get("setting_index_enabled", True):
            # 关闭总索引后片段可能已过期，宁可不解锁。
            return {
                "status": "skipped",
                "reason": "index_disabled",
                "candidates": [],
                "degraded": False,
            }

        cache = self._acquire_cache()
        if cache is None:
            return {
                "status": "unavailable",
                "reason": "stale_cache_build",
                "candidates": [],
                "degraded": False,
            }
        version_at_start, generation_at_start, entries, _docs = cache
        if not entries:
            return {
                "status": "ok",
                "reason": "empty_index",
                "candidates": [],
                "degraded": False,
            }

        vectors: list[np.ndarray] = []
        degraded = False
        reason = "semantic+keyword"
        try:
            raw_vectors = await self.embedder.embed(segments, use_cache=True)
            for raw in raw_vectors:
                arr = np.asarray(raw, dtype=np.float32)
                norm = float(np.linalg.norm(arr))
                vectors.append(arr / norm if norm > 1e-9 else arr)
        except EmbeddingError as exc:
            degraded = True
            reason = f"keyword_fallback ({exc.code})"
        except Exception as exc:  # noqa: BLE001
            degraded = True
            reason = f"keyword_fallback ({type(exc).__name__})"

        # 挂起期间权限/索引变化 → 旧快照作废，重取一次；再失败即中止。
        if self.version != version_at_start:
            cache = self._acquire_cache()
            if cache is None:
                return {
                    "status": "unavailable",
                    "reason": "stale_cache",
                    "candidates": [],
                    "degraded": degraded,
                }
            version_at_start, generation_at_start, entries, _docs = cache

        joined = "\n".join(segments)[:3000]
        pool: dict[tuple[str, str], dict[str, Any]] = {}
        for entry in entries:
            chunk = entry["chunk"]
            doc = entry["doc"]
            if resolve_chunk_knowledge(doc, chunk) != "gated":
                continue
            if not include_event_pool:
                if str(doc.get("kind") or "") == "event_pool":
                    continue
                if chunk.get("event_status"):
                    continue
            text = str(chunk.get("text") or "")
            if len(text.strip()) < 20:
                continue

            haystack = " ".join(
                [
                    str(chunk.get("heading") or ""),
                    text,
                    str(chunk.get("observable_cues") or ""),
                ]
            )
            kw = keyword_score(joined, haystack)
            cos = 0.0
            if vectors and entry["vector"] is not None:
                cos = max(float(entry["vector"] @ vector) for vector in vectors)
            if vectors:
                score = 0.75 * max(0.0, cos) + 0.25 * kw
                threshold = min_score
            else:
                score = kw
                threshold = max(0.05, min_score * 0.12)
            if score < threshold:
                continue

            key = (str(chunk["doc_id"]), str(chunk.get("content_hash") or ""))
            item = {
                "doc_id": key[0],
                "doc_title": str(chunk.get("doc_title") or doc.get("title") or ""),
                "doc_kind": str(chunk.get("doc_kind") or doc.get("kind") or ""),
                "chunk_index": int(chunk["chunk_index"]),
                "chunk_uid": str(chunk.get("chunk_uid") or ""),
                "content_hash": key[1],
                "heading": str(chunk.get("heading") or ""),
                "text": text,
                "score": round(score, 4),
                "cos": round(max(0.0, cos), 4),
                "knowledge": str(chunk.get("knowledge_status") or "inherit"),
            }
            current = pool.get(key)
            if current is None or item["score"] > current["score"]:
                pool[key] = item

        ranked = sorted(pool.values(), key=lambda item: item["score"], reverse=True)
        per_doc_count: dict[str, int] = {}
        selected: list[dict[str, Any]] = []
        for item in ranked:
            doc_id = item["doc_id"]
            if per_doc_count.get(doc_id, 0) >= max(1, int(per_doc)):
                continue
            per_doc_count[doc_id] = per_doc_count.get(doc_id, 0) + 1
            selected.append(item)
            if len(selected) >= max(1, int(max_candidates)):
                break

        # 与 search() 相同的返回前复核：绝不用旧权限快照做解锁判断。
        if self.version != version_at_start or self._db_generation() != generation_at_start:
            self.invalidate()
            return {
                "status": "unavailable",
                "reason": "stale_cache",
                "candidates": [],
                "degraded": degraded,
            }
        return {
            "status": "ok",
            "reason": reason,
            "candidates": selected,
            "degraded": degraded,
        }

    def apply_unlocks(
        self,
        *,
        run_key: str,
        plot_id: str,
        session: str | None,
        hits: list[dict[str, Any]],
        actor: str = "plot_auto",
    ) -> dict[str, Any]:
        """把命中文本组整组写成显式 known（单事务，失败整体回滚）。

        解锁单位是 (doc_id, content_hash)：同文片段必须一起抬权，
        否则重建索引时 _group_decision 会取最保守值把解锁撤销。
        """
        applied_groups = 0
        applied_chunks = 0
        skipped: list[str] = []
        with self.db.transaction():
            for hit in hits:
                doc_id = str(hit.get("doc_id") or "")
                digest = str(hit.get("content_hash") or "")
                rows = self.db.setting_chunks_by_hash(doc_id, digest)
                if not rows:
                    skipped.append(f"{doc_id}:{digest[:8]}:no_rows")
                    continue
                if any(str(row.get("knowledge_status") or "") == "cues" for row in rows):
                    # cues 是历史只读态，自动解锁不改写它。
                    skipped.append(f"{doc_id}:{digest[:8]}:cues")
                    continue
                changed = 0
                first_from: str | None = None
                first_uid: str | None = None
                for row in rows:
                    if first_from is None:
                        first_from = str(row.get("knowledge_status") or "inherit")
                    if first_uid is None:
                        first_uid = str(row.get("chunk_uid") or "") or None
                    if str(row.get("knowledge_status") or "") == "known":
                        continue
                    ok_flag = self.db.update_setting_chunk_knowledge(
                        doc_id,
                        int(row["chunk_index"]),
                        knowledge_status="known",
                    )
                    if not ok_flag:
                        continue
                    changed += 1
                    self.db.add_setting_knowledge_event(
                        doc_id,
                        chunk_index=int(row["chunk_index"]),
                        from_status=str(row.get("knowledge_status") or "inherit"),
                        to_status="known",
                        evidence=json.dumps(
                            {
                                "run_key": run_key,
                                "plot_id": plot_id,
                                "quote": str(hit.get("quote") or "")[:500],
                                "fact": str(hit.get("fact") or "")[:200],
                                "score": hit.get("score"),
                                "judge": hit.get("judge") or "llm",
                            },
                            ensure_ascii=False,
                        ),
                        actor=actor,
                        old_chunk_uid=str(row.get("chunk_uid") or "") or None,
                        new_chunk_uid=str(row.get("chunk_uid") or "") or None,
                    )
                inserted = self.db.insert_setting_unlock(
                    doc_id=doc_id,
                    content_hash=digest,
                    chunk_uid=first_uid,
                    chunk_index=int(rows[0]["chunk_index"]),
                    plot_id=plot_id,
                    run_key=run_key,
                    session=session,
                    quote=str(hit.get("quote") or "")[:1000],
                    score=float(hit["score"]) if hit.get("score") is not None else None,
                    judge=str(hit.get("judge") or "llm"),
                    from_status=first_from,
                )
                if changed == 0 and not inserted:
                    skipped.append(f"{doc_id}:{digest[:8]}:already_known")
                    continue
                applied_groups += 1
                applied_chunks += changed
        if applied_groups:
            self.invalidate()
        return {
            "groups": applied_groups,
            "chunks": applied_chunks,
            "skipped": skipped,
        }

    def revoke_unlock_run(self, *, run_key: str, actor: str = "plot_manual") -> dict[str, Any]:
        """按 run 回退一次解锁（补偿用，不是「整篇收回」）。"""
        rows = self.db.list_setting_unlocks(run_key=run_key, limit=500)
        if not rows:
            return {"groups": 0, "chunks": 0}
        active_elsewhere: dict[tuple[str, str], bool] = {}
        groups = 0
        chunks = 0
        with self.db.transaction():
            for row in rows:
                doc_id = str(row["doc_id"])
                digest = str(row["content_hash"])
                key = (doc_id, digest)
                if key not in active_elsewhere:
                    others = [
                        item
                        for item in self.db.list_setting_unlocks(doc_id=doc_id, limit=500)
                        if str(item["content_hash"]) == digest
                        and str(item["run_key"]) != run_key
                        and not item.get("revoked_at")
                    ]
                    active_elsewhere[key] = bool(others)
                if active_elsewhere[key]:
                    continue
                for chunk in self.db.setting_chunks_by_hash(doc_id, digest):
                    if str(chunk.get("knowledge_status") or "") != "known":
                        continue
                    ok_flag = self.db.update_setting_chunk_knowledge(
                        doc_id,
                        int(chunk["chunk_index"]),
                        knowledge_status="gated",
                    )
                    if not ok_flag:
                        continue
                    chunks += 1
                    self.db.add_setting_knowledge_event(
                        doc_id,
                        chunk_index=int(chunk["chunk_index"]),
                        from_status="known",
                        to_status="gated",
                        evidence=json.dumps(
                            {"run_key": run_key, "revoked_unlock": True},
                            ensure_ascii=False,
                        ),
                        actor=actor,
                        old_chunk_uid=str(chunk.get("chunk_uid") or "") or None,
                        new_chunk_uid=str(chunk.get("chunk_uid") or "") or None,
                    )
                self.db.mark_unlocks_revoked(run_key, digest, doc_id)
                groups += 1
        if groups:
            self.invalidate()
        return {"groups": groups, "chunks": chunks}


def injectable_event(item: SettingItem) -> bool:
    return str(item.event_status or "") in EVENT_INJECTABLE_STATUSES


__all__ = [
    "SettingIndex",
    "SettingItem",
    "SettingSearchResult",
    "DocumentContentChangedError",
    "split_setting_chunks",
    "classify_event",
    "detect_event_pool_content",
    "resolve_policy",
    "resolve_chunk_knowledge",
    "injectable_event",
    "now_iso",
]

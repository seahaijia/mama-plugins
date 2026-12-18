"""记忆的写入、更新、去重、冲突、知情授权与索引。"""

from __future__ import annotations

import difflib
import json
import re
from datetime import datetime, timedelta
from typing import Any

from .constants import (
    CATEGORY_CODES,
    CATEGORY_LABELS,
    CATEGORY_LONG_TERM_DEFAULT,
    KNOWLEDGE_CODES,
    KNOWN_STATUSES,
    LONG_TERM_CATEGORIES,
    MAX_MEMORY_CONTENT_CHARS,
    MIN_MEMORY_CONTENT_CHARS,
    REVIEW_CODES,
    STATUS_CODES,
    SUBJECT_LABELS,
)
from .db import Database
from .embedding import EmbeddingError, OllamaEmbedder
from .settings import Settings
from .textutil import (
    content_hash,
    normalize_text,
    now_iso,
    parse_datetime,
    polarity,
    same_object,
    split_chunks,
)

_UNCERTAIN_WORDS = ("可能", "也许", "好像", "似乎", "大概", "不确定", "说不定", "应该")

# 真实性保护：这些词只作为「需要进一步判断」的信号，不能单独定案。
# 判断时同时看用户原话与提取结果，避免把“我做过这个梦”误判成“梦里发生的事”。
_DREAM_RE = re.compile(r"梦见|梦到|梦里|梦中|梦境|做梦")
# “真实发生过的做梦经历”与“梦境内容”必须分开：
# - 前者是反复/多次做梦这件事，可以作为 experience；
# - 后者是梦里发生的事，不能当成现实经历。
_DREAM_FACT_RE = re.compile(
    r"(?:(?:以前|小时候|过去|最近|那段时间|那些年)?"
    r"(?:经常|常常|反复|总是|老是|时常|多次|屡次|频频|每晚|天天|不断|一直)"
    r"[^。！？\n]{0,10}(?:梦见|梦到|做梦|做[^。！？\n]{0,4}梦))"
    r"|(?:(?:梦见|梦到|做梦)[^。！？\n]{0,6}(?:很多次|好几次|多次|无数次|反复|经常|常常))"
    r"|(?:(?:做过|做了|做过好几次|做过很多次|做过无数次)[^。！？\n]{0,12}(?:同样的)?梦)"
    r"|(?:(?:同一个梦|这个梦)[^。！？\n]{0,8}(?:做过|做了)[^。！？\n]{0,6}"
    r"(?:很多次|好几次|多次|无数次|反复|经常|常常))"
    r"|(?:梦[^。！？\n]{0,4}(?:的经历|本身))"
)
_HYPOTHETICAL_RE = re.compile(r"如果|假如|要是|假设|万一|设想|想象|幻想|脑补|倘若|若是|假想")
# 现实条件计划：“如果明天下雨，我就不出门”。它不是已发生事件，但也不是虚构。
_CONDITIONAL_PLAN_RE = re.compile(
    r"(?:如果|假如|要是|假设|倘若|若是)[^。！？\n]{0,40}"
    r"(?:就|那|便|会|要|打算|准备|计划)[^。！？\n]{0,60}"
)
# 反事实/后悔/假设性追问：“如果我小时候没有失去母亲会怎样”。
_COUNTERFACTUAL_RE = re.compile(
    r"(?:如果|假如|要是|假设|倘若|若是)[^。！？\n]{0,40}"
    r"(?:没有|没|当初|当时|以前|小时候|曾经|就好了|该多好|会怎样|会怎么样|"
    r"会不会|是不是|后悔|遗憾)"
)
_REAL_PREFERENCE_RE = re.compile(r"喜欢|偏好|更爱|宁愿|讨厌|不喜欢|爱吃|爱喝|爱看|爱听")
_EXPLICIT_HYPOTHETICAL_RE = re.compile(r"如果|假如|要是|假设|万一|设想|倘若|若是|假想")
_IMAGINATION_PREFERENCE_RE = re.compile(
    r"(?:喜欢|爱|偏好|享受)[^。！？\n]{0,6}(?:幻想|想象|脑补)"
)
_JOKE_RE = re.compile(r"开玩笑|逗你|玩笑|反话|说着玩|不是真的|骗你的|试探|测试一下|假装")
_FICTION_RE = re.compile(
    r"角色扮演|演戏|演一下|虚构|剧本|设定里|平行世界|同人|AU|if线|脑补|想象|假扮|假装"
)
_PLOT_RE = re.compile(
    r"剧情记录|剧情里已经|剧情中已经|已经(?:实际)?发生(?:过)?的剧情|"
    r"角色扮演中已经(?:实际)?发生|角色扮演中真实发生|正剧|前情|上一幕|"
    r"已发生的剧情|时间线|事件记录|剧情发生过|实际发生过的剧情"
)
_PAST_RE = re.compile(
    r"昨天|前天|昨晚|上次|之前|以前|小时候|曾经|当时|那天|已经|做过|去过|发生过|经历了|见过|那时"
)
_FUTURE_RE = re.compile(
    r"明天|后天|下次|以后|将来|未来|计划|打算|准备|将要|即将|将会|会在|就要|快要|"
    r"下一幕|下一场|下一集|下集|下一章|后续|接下来|下周|下个月|明年|等会|待会|稍后"
)
_LONG_INTENT_RE = re.compile(r"以后|将来|未来|每天|一直|长期|这辈子|从今以后")
_EVENT_CATEGORIES = {"experience", "shared_event"}


class MemoryValidationError(ValueError):
    pass


class MemoryStore:
    def __init__(self, db: Database, settings: Settings, embedder: OllamaEmbedder) -> None:
        self.db = db
        self.settings = settings
        self.embedder = embedder
        self.version = 0
        self.script_id_getter = None

    def invalidate(self) -> None:
        """使所有依赖记忆快照的下游缓存失效（v0.3.6 / DEF-1）。

        用于「整库被替换」这类不经过本类写方法的场景（例如备份恢复）：
        递增内存版本后，Retriever 的 `_cache_version` 与之不一致，
        下次检索必然重建，不会继续使用恢复前的记忆快照。
        """
        self.version += 1

    # ---------- P1-0：租户边界 ----------
    def _legacy_owner(self) -> str:
        try:
            return str(self.settings.legacy_memory_owner or "")
        except Exception:  # noqa: BLE001
            return ""

    def _assert_writable_tenant(self, tenant_key: str) -> None:
        """正式记忆写入的租户兜底：必须非空、非 TEST、且已登记为正式平台。

        正式服务路径已经由活跃事件推导租户；这里拦截旧接口、后台接口或
        未来新增路径把 None/空串/未登记租户写进私人记忆。

        FIX-02：白名单本身必须可读取、可解析且非空。任何读取/解析异常、
        空白名单或未登记租户都失败关闭，不得退化为“允许任意非空租户”。
        """
        tenant = str(tenant_key or "").strip()
        if not tenant:
            raise MemoryValidationError("私人记忆写入缺少 tenant_key")
        try:
            from .identity import parse_platform_ids

            prod = parse_platform_ids(self.settings.prod_platform_ids)
            test = parse_platform_ids(self.settings.test_platform_ids)
        except Exception as exc:  # noqa: BLE001
            raise MemoryValidationError(
                "正式平台白名单读取或解析失败，拒绝写入"
            ) from exc
        if not prod:
            raise MemoryValidationError("正式平台白名单为空，拒绝写入")
        if tenant not in prod:
            raise MemoryValidationError("租户不在已登记的正式平台范围内")
        if tenant in test:
            raise MemoryValidationError("TEST 租户不得写入正式私人记忆")

    def _row_in_tenant(self, row: dict[str, Any], tenant_key: str) -> bool:
        row_tenant = str(row.get("tenant_key") or "")
        if row_tenant == str(tenant_key):
            return True
        # tenant_key='' 是历史未标注行，只允许单一 legacy owner 读写。
        owner = self._legacy_owner()
        return bool(owner) and row_tenant == "" and str(tenant_key) == owner

    # ---------- 真实性保护 ----------
    def _reality_flags(self, content: str, source_message: str, raw: dict[str, Any]) -> dict[str, bool]:
        """判断一条候选是否可能不是真实发生的事。

        这里是启发式护栏，不代替模型理解；宁可降级为待确认，也不把梦、假设、
        玩笑或虚构剧情写成已确认真实经历。
        """
        content = content or ""
        source = source_message or ""
        combined = f"{source}\n{content}"
        hint = str(raw.get("reality") or raw.get("reality_status") or "").strip().lower()

        story_hint = hint in {"plot", "plot_record", "story_event", "已发生剧情"}
        plot = bool(_PLOT_RE.search(combined)) or story_hint
        future = (
            bool(_FUTURE_RE.search(combined)) and not bool(_PAST_RE.search(combined))
        ) or hint == "plan"
        # 尚未发生的未来剧情不能被当成已经发生的剧情事件。
        if plot and future:
            plot = False

        content_dream = bool(_DREAM_RE.search(content))
        dream_fact = bool(_DREAM_FACT_RE.search(content) or _DREAM_FACT_RE.search(source))
        # 剧情里明确“角色做了梦”，梦本身可以作为剧情事件保存；但梦的内容不能当成现实。
        plot_dream_event = bool(plot and content_dream and hint != "dream")
        dream = (
            bool(_DREAM_RE.search(combined))
            and not (dream_fact and content_dream)
            and not plot_dream_event
        ) or hint == "dream"

        counterfactual = bool(_COUNTERFACTUAL_RE.search(combined))
        conditional_plan = bool(_CONDITIONAL_PLAN_RE.search(combined)) and not counterfactual
        hypothetical = bool(_HYPOTHETICAL_RE.search(combined)) or hint == "hypothetical"
        imagination_preference = bool(_IMAGINATION_PREFERENCE_RE.search(content))
        if (
            imagination_preference
            and not counterfactual
            and not _EXPLICIT_HYPOTHETICAL_RE.search(combined)
        ):
            # “喜欢幻想/喜欢想象”是真实偏好，不因弱假设词被整条降级。
            hypothetical = False
        joke = bool(_JOKE_RE.search(combined)) or hint == "joke"
        fiction = bool(_FICTION_RE.search(combined)) or hint == "fiction"
        uncertain = any(word in combined for word in _UNCERTAIN_WORDS) or hint == "uncertain"

        # 明确记录的剧情事件可以带“角色扮演”标签保存；但梦、玩笑、假设仍优先保护。
        if plot and not (dream or joke or hypothetical):
            fiction = False

        return {
            "dream": dream,
            "dream_fact": dream_fact,
            "plot_dream_event": plot_dream_event,
            "hypothetical": hypothetical,
            "conditional_plan": conditional_plan,
            "counterfactual": counterfactual,
            "real_preference": bool(_REAL_PREFERENCE_RE.search(content)),
            "joke": joke,
            "fiction": fiction,
            "plot": plot,
            "uncertain": uncertain,
            "future": future,
            "long_intent": bool(_LONG_INTENT_RE.search(combined)),
        }

    def _downgrade_unconfirmed(
        self,
        record: dict[str, Any],
        *,
        ttl_days: int | None = None,
    ) -> None:
        # v0.4.7：不再按现实时间给记忆设置到期时间，也不写入现实日期。
        record["category"] = "unconfirmed"
        record["is_long_term"] = 0
        record["review_status"] = "observation"
        record["knowledge_status"] = "unknown"
        record["known_at"] = None
        record["confidence"] = min(float(record.get("confidence") or 0), 0.4)
        record["expires_at"] = None
        # 梦境/虚构内容不能作为“可观察迹象”泄漏进角色提示词。
        record["observable_cues"] = None

    def _apply_reality_guard(
        self,
        record: dict[str, Any],
        raw: dict[str, Any],
        source_message: str,
    ) -> None:
        flags = self._reality_flags(record.get("content") or "", source_message, raw)
        category = record.get("category")
        event_like = category in _EVENT_CATEGORIES

        # 1. 明确的梦境内容、虚构、玩笑永远优先降级，剧情标记不能覆盖。
        if flags["dream"] or flags["fiction"] or flags["joke"]:
            self._downgrade_unconfirmed(record)
            return

        # 2. 假设/反事实独立于模型给出的 category：偏好、经历都不能直接确认。
        if flags["hypothetical"]:
            if flags["conditional_plan"]:
                # 现实条件计划不是“已发生事实”，但也不是虚构；不得机械降为 unconfirmed。
                if flags["real_preference"] and category in ("preference", "habit"):
                    # “我喜欢安静，如果可以选择会住郊区”：保留真实偏好部分。
                    return
                if category == "long_term_intent" or flags["long_intent"]:
                    record["category"] = "long_term_intent"
                    record["is_long_term"] = 1
                    record["expires_at"] = None
                else:
                    record["category"] = "temporary_state"
                    record["is_long_term"] = 0
                    record["review_status"] = "observation"
                    record["expires_at"] = None
                return
            self._downgrade_unconfirmed(record)
            return

        # 3. 未来计划/未来剧情不是历史事件。
        if flags["future"] and event_like:
            if flags["long_intent"]:
                record["category"] = "long_term_intent"
                record["is_long_term"] = 1
                record["expires_at"] = None
            else:
                record["category"] = "temporary_state"
                record["is_long_term"] = 0
                record["review_status"] = "observation"
                record["expires_at"] = None
            return

        # 4. 明确记录“角色在剧情中做了梦”：梦本身是剧情事件，但梦的内容不是现实。
        if flags["plot_dream_event"]:
            if category in LONG_TERM_CATEGORIES:
                record["knowledge_status"] = "unknown"
                record["known_at"] = None
            return

        # 5. 已发生的剧情事件可以保存，但默认不能让苏知晚自动知道。
        if flags["plot"]:
            if category in LONG_TERM_CATEGORIES:
                record["knowledge_status"] = "unknown"
                record["known_at"] = None
            return

        # 6. 语义不确定的事件按观察处理。
        if flags["uncertain"] and event_like:
            self._downgrade_unconfirmed(record)

    # ---------- 规范化 ----------
    def normalize_candidate(
        self,
        raw: dict[str, Any],
        *,
        source: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        source = source or {}
        content = str(raw.get("content") or "").strip()
        if len(content) < MIN_MEMORY_CONTENT_CHARS:
            raise MemoryValidationError("记忆内容过短")
        if len(content) > MAX_MEMORY_CONTENT_CHARS:
            content = content[:MAX_MEMORY_CONTENT_CHARS].rstrip("，。；、 ") + "……"

        category = str(raw.get("category") or "unconfirmed").strip()
        if category not in CATEGORY_CODES:
            category = "unconfirmed"

        subject = str(raw.get("subject") or "gaga").strip()
        if subject not in SUBJECT_LABELS:
            subject = "unknown"

        knowledge = str(raw.get("knowledge_status") or raw.get("knowledge") or "unknown")
        if knowledge not in KNOWLEDGE_CODES:
            knowledge = "unknown"

        review = str(raw.get("review_status") or "").strip()
        if review not in ("confirmed", "observation", "pending"):
            review = "confirmed" if category not in ("unconfirmed", "temporary_state") else "observation"
        if category == "unconfirmed":
            review = "observation"
        if any(word in content for word in _UNCERTAIN_WORDS) and category in LONG_TERM_CATEGORIES:
            review = "pending" if knowledge in KNOWN_STATUSES else "observation"

        try:
            confidence = float(raw.get("confidence", 0.6))
        except (TypeError, ValueError):
            confidence = 0.6
        confidence = max(0.0, min(1.0, confidence))
        if review != "confirmed":
            confidence = min(confidence, 0.6)
        if knowledge == "unknown":
            confidence = min(confidence, 0.5)
        if knowledge == "inferred":
            confidence = min(confidence, 0.55)

        is_long_term = bool(raw.get("is_long_term", CATEGORY_LONG_TERM_DEFAULT.get(category, True)))
        if category not in LONG_TERM_CATEGORIES:
            is_long_term = False

        event_time = str(raw.get("event_time") or "").strip() or None
        precision = str(raw.get("event_time_precision") or raw.get("time_precision") or "unknown")
        if precision not in ("exact", "date", "month", "year", "period", "unknown"):
            precision = "unknown"
        if event_time:
            parsed = parse_datetime(event_time)
            if parsed:
                event_time = parsed.isoformat(timespec="seconds")
                if precision == "unknown":
                    precision = "date" if len(str(raw.get("event_time"))) <= 10 else "exact"
            else:
                precision = "period" if precision == "unknown" else precision

        # v0.4.7：记忆不再记录现实创建时间/更新时间，也不再按 TTL 生成到期时间。
        # 历史数据里的时间字段原样保留，不做清理。
        expires_at = None

        try:
            importance = int(raw.get("importance", 3))
        except (TypeError, ValueError):
            importance = 3
        importance = max(1, min(5, importance))

        cues = str(raw.get("observable_cues") or "").strip()
        if len(cues) > 300:
            cues = cues[:300].rstrip() + "……"

        tags = raw.get("tags") or []
        if not isinstance(tags, list):
            tags = [str(tags)]
        tags = [str(tag)[:30] for tag in tags if str(tag).strip()][:8]

        record = {
            "category": category,
            "subject": subject,
            "content": content,
            "normalized": normalize_text(content),
            "content_hash": content_hash(content),
            "event_time": event_time,
            "event_time_precision": precision,
            "recorded_at": None,
            "updated_at": None,
            "source_message": str(source.get("source_message") or "")[:2000] or None,
            "source_message_id": source.get("source_message_id"),
            "source_session": source.get("source_session"),
            "knowledge_status": knowledge,
            "knowledge_source": str(raw.get("knowledge_source") or source.get("knowledge_source") or "")[:300] or None,
            "known_at": None,
            "confidence": round(confidence, 3),
            "importance": importance,
            "is_long_term": 1 if is_long_term else 0,
            "expires_at": expires_at,
            "review_status": review,
            "status": "active",
            "observable_cues": cues or None,
            "tags": json.dumps(tags, ensure_ascii=False) if tags else None,
            "extraction_id": source.get("extraction_id"),
            "evidence_count": 1,
            "created_at": None,
        }
        self._apply_reality_guard(record, raw, str(source.get("source_message") or ""))
        return record

    # ---------- 写入 ----------
    async def create(
        self,
        raw: dict[str, Any],
        *,
        source: dict[str, Any] | None = None,
        actor: str = "system",
        index: bool = True,
        tenant_key: str | None = None,
    ) -> tuple[dict[str, Any], str]:
        record = self.normalize_candidate(raw, source=source)
        tenant = str(tenant_key or "").strip()
        # P1-0-FIX-01：正式记忆创建必须带已登记租户；None/空串一律拒绝，
        # 不再从 record 或 owner 配置推断/认领租户。
        self._assert_writable_tenant(tenant)
        record["tenant_key"] = tenant
        if not str(record.get("script_id") or "").strip() and callable(self.script_id_getter):
            record["script_id"] = str(self.script_id_getter() or "")
        existing = self.db.find_by_hash(
            record["content_hash"],
            tenant_key=tenant,
            legacy_owner=self._legacy_owner(),
        )
        if existing:
            merged = self.merge_duplicate(existing, record, actor=actor, tenant_key=tenant)
            return merged, "duplicate"

        # 近似重复：同分类、同主体、字面高度相似且不冲突时合并，避免同一习惯换句话就存两条。
        similar = self.find_similar(record, tenant_key=tenant)
        if similar:
            merged = self.merge_duplicate(similar, record, actor=actor, tenant_key=tenant)
            return merged, "duplicate"

        memory_id = self.db.insert_memory(record)
        memory = self.db.get_memory(memory_id) or record
        if index:
            await self.index_memory(memory_id)
            memory = self.db.get_memory(memory_id) or memory
        self.version += 1
        return memory, "created"

    async def index_memory(self, memory_id: str) -> bool:
        memory = self.db.get_memory(memory_id)
        if not memory:
            return False
        embed_text = self._embedding_text(memory)
        chunks = split_chunks(embed_text, max_chars=320, overlap=60)
        if not chunks:
            return False
        try:
            vectors = await self.embedder.embed(chunks)
        except EmbeddingError:
            self.db.replace_chunks(memory_id, [(chunk, None, None) for chunk in chunks])
            return False
        payload: list[tuple[str, bytes | None, int | None]] = []
        import numpy as np

        for chunk, vector in zip(chunks, vectors):
            arr = np.asarray(vector, dtype=np.float32)
            norm = float(np.linalg.norm(arr))
            if norm > 1e-9:
                arr = arr / norm
            payload.append((chunk, arr.tobytes(), int(arr.shape[0])))
        self.db.replace_chunks(memory_id, payload)
        self.db.update_memory(
            memory_id,
            {
                "embedding_model": self.embedder.model,
                "embedding_dim": self.embedder.expected_dim,
            },
            actor="system",
            action="index",
            record_history=False,
        )
        return True

    def _embedding_text(self, memory: dict[str, Any]) -> str:
        # 只嵌入事实本身，不把分类前缀混进向量，避免拉低语义相似度。
        parts = [str(memory.get("content") or "")]
        if memory.get("observable_cues"):
            parts.append(f"可观察到的迹象：{memory['observable_cues']}")
        if memory.get("event_time"):
            parts.append(f"时间：{memory['event_time']}")
        return "\n".join(part for part in parts if part)

    async def update(
        self,
        memory_id: str,
        fields: dict[str, Any],
        *,
        actor: str = "user",
        action: str = "update",
        reindex: bool = True,
        tenant_key: str | None = None,
    ) -> dict[str, Any] | None:
        tenant = str(tenant_key or "").strip()
        self._assert_writable_tenant(tenant)
        before = self.db.get_memory(memory_id)
        if not before:
            return None
        if not self._row_in_tenant(before, tenant):
            # 跨租户按“不存在”处理，不泄露目标行是否存在。
            return None
        updates = dict(fields)
        # 知情状态只能通过 grant_knowledge 变更，普通更新必须明确拒绝。
        if "knowledge_status" in updates:
            raise MemoryValidationError("普通更新不能修改知情状态，请使用 grant_knowledge")
        if "status" in updates:
            status = str(updates["status"] or "").strip()
            if status not in STATUS_CODES:
                raise MemoryValidationError(f"非法的记忆状态：{status}")
            updates["status"] = status
        if "review_status" in updates:
            review = str(updates["review_status"] or "").strip()
            if review not in REVIEW_CODES:
                raise MemoryValidationError(f"非法的审核状态：{review}")
            updates["review_status"] = review
        if "content" in updates:
            content = str(updates["content"] or "").strip()
            if len(content) < MIN_MEMORY_CONTENT_CHARS:
                raise MemoryValidationError("记忆内容过短")
            updates["content"] = content[:MAX_MEMORY_CONTENT_CHARS]
            updates["normalized"] = normalize_text(updates["content"])
            updates["content_hash"] = content_hash(updates["content"])
        if "category" in updates and updates["category"] not in CATEGORY_CODES:
            updates["category"] = before["category"]
        if "subject" in updates and updates["subject"] not in SUBJECT_LABELS:
            updates["subject"] = before["subject"]
        if "confidence" in updates:
            try:
                updates["confidence"] = max(0.0, min(1.0, float(updates["confidence"])))
            except (TypeError, ValueError):
                updates.pop("confidence")
        if "importance" in updates:
            try:
                updates["importance"] = max(1, min(5, int(updates["importance"])))
            except (TypeError, ValueError):
                updates.pop("importance")
        if "is_long_term" in updates:
            updates["is_long_term"] = 1 if updates["is_long_term"] else 0
        if "tags" in updates and not isinstance(updates["tags"], str):
            updates["tags"] = json.dumps(updates["tags"], ensure_ascii=False)
        if "observable_cues" in updates:
            updates["observable_cues"] = str(updates["observable_cues"] or "").strip() or None

        # 管理页面/内部编辑修改 content 时，必须重新跑真实性护栏。
        # 护栏结果最后覆盖用户同时提交的 category/review/confidence，防止被后续字段洗白。
        guard_knowledge: str | None = None
        if "content" in updates:
            proposed = {**before, **updates}
            self._apply_reality_guard(
                proposed,
                {},
                str(before.get("source_message") or ""),
            )
            for key in (
                "category",
                "is_long_term",
                "review_status",
                "known_at",
                "confidence",
                "expires_at",
                "observable_cues",
            ):
                if proposed.get(key) != before.get(key):
                    updates[key] = proposed.get(key)
            guarded = proposed.get("knowledge_status")
            if guarded != before.get("knowledge_status"):
                guard_knowledge = guarded

        # 内容更新、真实性降级、历史写入与知情审计必须在同一事务中完成。
        with self.db.transaction():
            after = self.db.update_memory(
                memory_id,
                updates,
                actor=actor,
                action=action,
                require_tenant=tenant,
                legacy_owner=self._legacy_owner(),
            )
            if guard_knowledge is not None:
                after = self.grant_knowledge(
                    memory_id,
                    guard_knowledge,
                    evidence="真实性保护自动降级",
                    actor=actor,
                    tenant_key=tenant,
                )
        if reindex and after and any(
            key in updates
            for key in ("content", "observable_cues", "category", "subject", "event_time")
        ):
            await self.index_memory(memory_id)
            after = self.db.get_memory(memory_id) or after
        self.version += 1
        return after

    def delete(
        self, memory_id: str, *, actor: str = "user", tenant_key: str | None = None
    ) -> bool:
        tenant = str(tenant_key or "").strip()
        self._assert_writable_tenant(tenant)
        row = self.db.get_memory(memory_id)
        if not row or not self._row_in_tenant(row, tenant):
            return False
        ok = self.db.delete_memory(memory_id, actor=actor)
        if ok:
            self.version += 1
        return ok

    def restore(
        self, memory_id: str, *, actor: str = "user", tenant_key: str | None = None
    ) -> bool:
        tenant = str(tenant_key or "").strip()
        self._assert_writable_tenant(tenant)
        row = self.db.get_memory(memory_id)
        if not row or not self._row_in_tenant(row, tenant):
            return False
        ok = self.db.restore_memory(memory_id, actor=actor)
        if ok:
            self.version += 1
        return ok

    # ---------- 合并 / 冲突 / 知情 ----------
    def merge_duplicate(
        self,
        existing: dict[str, Any],
        incoming: dict[str, Any],
        *,
        actor: str = "system",
        tenant_key: str | None = None,
    ) -> dict[str, Any]:
        tenant = str(tenant_key or "").strip()
        self._assert_writable_tenant(tenant)
        if not self._row_in_tenant(existing, tenant):
            raise MemoryValidationError("跨租户记忆不得合并")
        # 自动合并只增加证据，不改变角色知情权限，也不把观察态自动升级为已确认。
        # 知情状态升级必须走 grant_knowledge()，由人工/明确授权触发并记录审计。
        knowledge = existing.get("knowledge_status") or "unknown"
        review = existing.get("review_status") or incoming.get("review_status") or "confirmed"
        fields = {
            "confidence": max(
                float(existing.get("confidence") or 0),
                float(incoming.get("confidence") or 0),
            ),
            "evidence_count": int(existing.get("evidence_count") or 1) + 1,
            "knowledge_status": knowledge,
            "review_status": review,
            "source_message": incoming.get("source_message") or existing.get("source_message"),
            "source_message_id": incoming.get("source_message_id") or existing.get("source_message_id"),
        }
        if incoming.get("observable_cues") and not existing.get("observable_cues"):
            fields["observable_cues"] = incoming["observable_cues"]
        if incoming.get("event_time") and not existing.get("event_time"):
            fields["event_time"] = incoming["event_time"]
            fields["event_time_precision"] = incoming.get("event_time_precision")
        with self.db.transaction():
            after = self.db.update_memory(
                existing["id"], fields, actor=actor, action="merge", require_tenant=tenant
            )
        self.version += 1
        return after or existing

    def supersede(
        self,
        old_id: str,
        new_id: str,
        *,
        actor: str = "system",
        reason: str = "newer information",
        tenant_key: str | None = None,
    ) -> None:
        tenant = str(tenant_key or "").strip()
        self._assert_writable_tenant(tenant)
        old = self.db.get_memory(old_id)
        new = self.db.get_memory(new_id)
        if not old or not new:
            return
        if not self._row_in_tenant(old, tenant) or not self._row_in_tenant(new, tenant):
            raise MemoryValidationError("跨租户记忆不得替代")
        with self.db.transaction():
            self.db.update_memory(
                old_id,
                {"status": "superseded", "superseded_by": new_id},
                actor=actor,
                action=f"superseded:{reason}",
                require_tenant=tenant,
            )
            self.db.update_memory(
                new_id,
                {"supersedes_id": old_id},
                actor=actor,
                action=f"supersedes:{reason}",
                require_tenant=tenant,
            )
        self.version += 1

    def grant_knowledge(
        self,
        memory_id: str,
        status: str,
        *,
        evidence: str = "",
        source_message_id: str | None = None,
        actor: str = "user",
        tenant_key: str | None = None,
    ) -> dict[str, Any] | None:
        if status not in KNOWLEDGE_CODES:
            raise MemoryValidationError("未知的知情状态")
        tenant = str(tenant_key or "").strip()
        self._assert_writable_tenant(tenant)
        before = self.db.get_memory(memory_id)
        if not before:
            return None
        if not self._row_in_tenant(before, tenant):
            return None
        fields = {
            "knowledge_status": status,
            "knowledge_source": evidence or before.get("knowledge_source"),
            "known_at": None,
            "confidence": max(float(before.get("confidence") or 0), 0.8)
            if status in KNOWN_STATUSES
            else before.get("confidence"),
        }
        # 手动授权为“已知”时必须同时结束观察态，否则注入层仍会按待确认处理。
        if status in KNOWN_STATUSES:
            fields["review_status"] = "confirmed"
        status_changed = status != before.get("knowledge_status")
        # 知情状态更新与审计事件必须原子提交：审计写失败时不能留下“已提权但无记录”。
        with self.db.transaction():
            after = self.db.update_memory(
                memory_id,
                fields,
                actor=actor,
                action="knowledge_change",
                require_tenant=tenant,
            )
            if status_changed:
                self.db.add_knowledge_event(
                    memory_id,
                    before.get("knowledge_status"),
                    status,
                    evidence,
                    source_message_id,
                    actor,
                )
        self.version += 1
        return after

    # ---------- 冲突判断 ----------
    def looks_conflicting(self, a: dict[str, Any], b: dict[str, Any]) -> bool:
        if a.get("category") != b.get("category"):
            return False
        if a.get("subject") != b.get("subject") and "unknown" not in (
            a.get("subject"),
            b.get("subject"),
        ):
            return False
        pol_a = polarity(a.get("content") or "")
        pol_b = polarity(b.get("content") or "")
        if pol_a and pol_b and pol_a != pol_b and same_object(
            a.get("content") or "", b.get("content") or ""
        ):
            return True
        return False

    def find_conflicting(
        self, record: dict[str, Any], *, tenant_key: str | None = None
    ) -> dict[str, Any] | None:
        """在同类同主体的有效记忆中找语义冲突，避免只依赖检索候选。"""
        rows = self.db.list_memories(
            category=record.get("category"),
            status="active",
            limit=200,
            tenant_key=tenant_key,
            legacy_owner=self._legacy_owner(),
        )["items"]
        for row in rows:
            if row.get("id") == record.get("id"):
                continue
            if self.looks_conflicting(row, record):
                return row
        return None

    def find_similar(
        self,
        record: dict[str, Any],
        threshold: float = 0.9,
        *,
        tenant_key: str | None = None,
    ) -> dict[str, Any] | None:
        """保守的近似重复检测：只合并字面高度相似且不冲突的记忆。"""
        target = record.get("normalized") or normalize_text(record.get("content") or "")
        if not target:
            return None
        rows = self.db.list_memories(
            category=record.get("category"),
            subject=record.get("subject"),
            status="active",
            limit=200,
            tenant_key=tenant_key,
            legacy_owner=self._legacy_owner(),
        )["items"]
        best = None
        best_ratio = 0.0
        for row in rows:
            if row.get("id") == record.get("id"):
                continue
            if self.looks_conflicting(row, record):
                continue
            candidate = row.get("normalized") or normalize_text(row.get("content") or "")
            if not candidate:
                continue
            ratio = difflib.SequenceMatcher(None, target, candidate).ratio()
            if ratio > best_ratio:
                best_ratio = ratio
                best = row
        return best if best_ratio >= threshold else None

    async def mark_observation(
        self,
        memory_id: str,
        cues: str,
        *,
        actor: str = "system",
        tenant_key: str | None = None,
    ) -> dict[str, Any] | None:
        tenant = str(tenant_key or "").strip()
        self._assert_writable_tenant(tenant)
        # 观察态变更也是一次知情状态变化，必须走 grant_knowledge 留审计。
        with self.db.transaction():
            updated = await self.update(
                memory_id,
                {
                    "observable_cues": cues,
                    "review_status": "observation",
                    "confidence": 0.45,
                },
                actor=actor,
                action="mark_observation",
                tenant_key=tenant,
            )
            if not updated:
                return None
            return self.grant_knowledge(
                memory_id,
                "inferred",
                evidence="观察态更新",
                actor=actor,
                tenant_key=tenant,
            )

    def expire(self) -> int:
        # v0.4.7：不再按现实时间淘汰记忆；历史到期字段保留但不再触发归档。
        return 0

    def stats(self) -> dict[str, Any]:
        return self.db.stats()

"""后台记忆提取：DeepSeek 负责理解，插件负责校验、去重、冲突和保存。"""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Awaitable, Callable

from .constants import (
    CATEGORY_LABELS,
    CATEGORY_CODES,
    KNOWN_STATUSES,
    MAX_EXTRACTED_PER_TURN,
)
from .db import Database
from .memory import MemoryStore
from .retrieval import Retriever
from .settings import Settings
from .textutil import (
    human_time,
    now_iso,
    parse_json_loose,
    sha1_short,
    truncate_text,
)

ProviderGetter = Callable[[str], Awaitable[Any]]

# v0.4.7：pending 里攒够 batch_size 才组批调用模型；不足时最多等这么久，
# 且必须至少有 2 条候选，绝不因为用户不聊天就定时调用。
_PENDING_MAX_WAIT_SECONDS = 600
_PENDING_MIN_WHEN_WAITING = 2


@dataclass
class ExtractionContext:
    umo: str
    persona_id: str | None
    user_message: str
    assistant_message: str
    message_id: str
    sender_id: str
    sender_name: str
    is_group: bool
    timestamp: str


@dataclass
class ExtractionJob:
    key: str
    context: ExtractionContext


class Extractor:
    def __init__(
        self,
        db: Database,
        settings: Settings,
        memory_store: MemoryStore,
        retriever: Retriever,
        provider_getter: ProviderGetter,
    ) -> None:
        self.db = db
        self.settings = settings
        self.memory_store = memory_store
        self.retriever = retriever
        self.provider_getter = provider_getter
        # 队列里放的是「批次」，一个批次只调用一次模型。
        self.queue: asyncio.Queue[list[ExtractionJob]] = asyncio.Queue(maxsize=50)
        self._worker: asyncio.Task | None = None
        self._closed = False
        self._last_run: dict[str, float] = {}
        # v0.4.7：本地待处理缓冲，只在下一条活跃消息到来或达到阈值时结算。
        self._pending: dict[str, list[ExtractionJob]] = {}
        self._pending_since: dict[str, float] = {}

    async def start(self) -> None:
        if self._worker is None or self._worker.done():
            self._closed = False
            self._worker = asyncio.create_task(self._worker_loop())

    async def stop(self) -> None:
        self._closed = True
        if self._worker is not None:
            self._worker.cancel()
            try:
                await self._worker
            except (asyncio.CancelledError, Exception):
                pass
            self._worker = None

    def schedule(self, context: ExtractionContext) -> bool:
        # 开关是最高优先级：关闭时既不排队也不发起任何后台模型调用。
        if not self.settings.get("extraction_enabled", False):
            return False
        if not self._worth_extracting(context.user_message):
            return False
        key = sha1_short(
            context.umo,
            context.message_id,
            context.user_message,
        )
        if not self.db.claim_job(key, context.umo, context.message_id):
            return False
        umo = context.umo
        self._pending.setdefault(umo, []).append(ExtractionJob(key=key, context=context))
        self._pending_since.setdefault(umo, time.monotonic())
        if self._should_flush(umo):
            self._enqueue_batch(umo)
        return True

    def _batch_size(self) -> int:
        try:
            value = int(self.settings.get("extraction_batch_size") or 5)
        except (TypeError, ValueError):
            value = 5
        return max(1, min(value, 20))

    def _should_flush(self, umo: str) -> bool:
        items = self._pending.get(umo) or []
        if not items:
            return False
        if len(items) >= self._batch_size():
            return True
        started = self._pending_since.get(umo, 0.0)
        return (
            len(items) >= _PENDING_MIN_WHEN_WAITING
            and (time.monotonic() - started) >= _PENDING_MAX_WAIT_SECONDS
        )

    def _enqueue_batch(self, umo: str) -> None:
        items = self._pending.pop(umo, [])
        self._pending_since.pop(umo, None)
        if not items:
            return
        try:
            self.queue.put_nowait(items)
        except asyncio.QueueFull:
            for job in items:
                self.db.update_job(job.key, "dropped", "queue full")

    def pending_count(self, umo: str) -> int:
        return len(self._pending.get(umo) or [])

    def drop_pending_for(self, umo: str) -> int:
        """丢弃某个会话尚未入队的待提取片段（新建故事彻底重开用）。"""
        items = self._pending.pop(umo, None) or []
        self._pending_since.pop(umo, None)
        for job in items:
            try:
                self.db.update_job(job.key, "dropped", "story reset")
            except Exception:
                pass
        return len(items)

    @staticmethod
    def _worth_extracting(text: str) -> bool:
        value = str(text or "").strip()
        if len(value) < 4:
            return False
        stripped = value.strip("。，！？!?.,~～… \t\r\n")
        if not stripped:
            return False
        lowered = stripped.lower()
        if lowered in {
            "在吗", "在不在", "你好", "您好", "晚上好", "早安", "晚安", "早上好",
            "哈哈", "哈哈哈", "哈哈哈哈哈", "嗯", "嗯嗯", "哦", "哦哦", "额", "呃",
            "好的", "好", "好吧", "行", "可以", "收到", "谢谢", "谢谢你", "辛苦了",
            "拜拜", "再见", "没事", "没问题", "ok", "okk",
        }:
            return False
        # 纯寒暄、纯语气词、纯应答：本地直接挡掉，不消耗 Token。
        if re.fullmatch(
            r"(?:哈+|嘿+|嗯+|哦+|额+|呃+|啊+|呀+|哇+|好+|行+|对+|是+|收到|好的|"
            r"谢谢|辛苦了|没事|没问题|晚安|早安|拜拜|再见|ok|okay|emmm*)"
            r"[。！？!?~～…，,、 ]*",
            lowered,
        ):
            return False
        if not re.search(r"[\u4e00-\u9fffA-Za-z]", stripped):
            return False
        # 中文短句常包含完整状态（如“今天很累”），不能只用长度过滤。
        if len(stripped) < 6 and not re.search(
            r"(累|困|饿|渴|开心|难过|生气|害怕|喜欢|讨厌|想|要|不|睡|吃|喝|听|看|去|买|上班|上学|疼|病)",
            stripped,
        ):
            return False
        return True

    async def _worker_loop(self) -> None:
        while not self._closed:
            try:
                batch = await self.queue.get()
            except asyncio.CancelledError:
                break
            try:
                await self._process_batch(batch)
            except asyncio.CancelledError:
                break
            except Exception as exc:  # noqa: BLE001
                for job in batch:
                    self.db.update_job(job.key, "failed", f"{type(exc).__name__}: {exc}")
                try:
                    self.db.add_extraction_log(
                        {
                            "job_key": batch[0].key,
                            "session": batch[0].context.umo,
                            "message_id": f"batch:{batch[0].key}:{len(batch)}",
                            "user_message": batch[0].context.user_message,
                            "assistant_message": batch[0].context.assistant_message,
                            "status": "failed",
                            "error": f"{type(exc).__name__}: {exc}",
                            "parsed": {
                                "_batch": {
                                    "candidates": len(batch),
                                    "calls": 0,
                                    "status": "failed",
                                    "error": f"{type(exc).__name__}: {exc}",
                                }
                            },
                        }
                    )
                except Exception:
                    pass
            finally:
                self.queue.task_done()

    def _interval_blocked(self, umo: str) -> bool:
        min_interval = float(self.settings.get("extraction_min_interval") or 0)
        last_run = self._last_run.get(umo, 0.0)
        return bool(min_interval > 0 and last_run and time.monotonic() - last_run < min_interval)

    def _hourly_blocked(self, umo: str) -> bool:
        try:
            max_per_hour = int(self.settings.get("extraction_max_per_hour") or 0)
        except (TypeError, ValueError):
            max_per_hour = 0
        if max_per_hour <= 0:
            return False
        return self.db.bump_rate(f"extract:{umo}", 3600) > max_per_hour

    def _restore_pending(self, umo: str, batch: list[ExtractionJob]) -> None:
        for job in batch:
            self.db.update_job(job.key, "queued")
        existing = self._pending.get(umo) or []
        self._pending[umo] = batch + existing
        self._pending_since.setdefault(umo, time.monotonic())

    async def _process_batch(self, batch: list[ExtractionJob]) -> None:
        if not batch:
            return
        contexts = [job.context for job in batch]
        umo = contexts[0].umo
        started = time.perf_counter()
        for job in batch:
            self.db.update_job(job.key, "running")

        # 频率限制：被限流时既不调用模型，也不丢候选，整批退回本地待处理。
        if self._interval_blocked(umo):
            self._restore_pending(umo, batch)
            return
        if self._hourly_blocked(umo):
            self._restore_pending(umo, batch)
            return
        self._last_run[umo] = time.monotonic()

        provider = await self.provider_getter(umo)
        if provider is None:
            for job in batch:
                self.db.update_job(job.key, "failed", "no chat provider")
            return

        combined = "\n".join(
            f"{index}. 伽伽：{ctx.user_message}\n   苏知晚：{ctx.assistant_message}"
            for index, ctx in enumerate(contexts, 1)
        )
        retrieval = await self.retriever.search(combined, top_k=6)
        candidates = [item.memory for item in retrieval.items][:6]
        prompt = self._build_prompt(contexts, candidates)

        try:
            max_retries = int(self.settings.get("extraction_max_retries") or 1)
        except (TypeError, ValueError):
            max_retries = 1
        max_retries = max(0, min(max_retries, 2))

        raw = ""
        parsed: Any = None
        error = ""
        calls = 0
        attempt = 0
        while attempt <= max_retries:
            attempt += 1
            calls += 1
            try:
                response = await asyncio.wait_for(
                    provider.text_chat(
                        prompt=prompt,
                        system_prompt=(
                            "你是苏知晚专属记忆系统后台的记忆整理器，不是角色，不参与对话。"
                            "你只负责从一批对话中提取值得长期保存的信息，并判断苏知晚是否知情。"
                            "只输出 JSON，不输出解释、Markdown 或代码块。"
                        ),
                    ),
                    timeout=float(self.settings.get("extraction_timeout") or 60),
                )
                raw = str(getattr(response, "completion_text", "") or "")
                parsed = parse_json_loose(raw)
                if isinstance(parsed, (dict, list)):
                    error = ""
                    break
                error = "empty response" if not raw.strip() else "unparsable json"
            except Exception as exc:  # noqa: BLE001
                error = f"{type(exc).__name__}: {exc}"
            if attempt <= max_retries:
                # 只重试一次，且明确要求纯 JSON，避免反复烧 Token。
                prompt = (
                    "上一次输出无法解析。请重新阅读下面的任务，只输出一个合法 JSON 对象，"
                    "不要任何解释。\n\n" + prompt
                )

        saved: list[dict[str, Any]] = []
        if parsed is not None and not error:
            saved = await self._apply(contexts, batch[0].key, parsed, candidates)

        latency = round((time.perf_counter() - started) * 1000, 1)
        status = "ok" if not error else "failed"
        for job in batch:
            self.db.update_job(job.key, status, error or None)

        batch_meta = {
            "candidates": len(batch),
            "calls": calls,
            "latency_ms": latency,
            "status": status,
            "error": error or None,
            "batch_size_setting": self._batch_size(),
        }
        if isinstance(parsed, dict):
            parsed_out: Any = dict(parsed)
            parsed_out["_batch"] = batch_meta
        elif isinstance(parsed, list):
            parsed_out = {"memories": parsed, "_batch": batch_meta}
        else:
            parsed_out = {"_batch": batch_meta} if not error else None
        self.db.add_extraction_log(
            {
                "job_key": batch[0].key,
                "session": umo,
                "message_id": f"batch:{batch[0].key}:{len(batch)}",
                "user_message": truncate_text(combined, 2000),
                "assistant_message": contexts[-1].assistant_message,
                "raw_response": truncate_text(raw, 20000),
                "parsed": parsed_out,
                "saved": saved,
                "status": status,
                "error": error or None,
                "latency_ms": latency,
            }
        )

    async def _apply(
        self,
        contexts: ExtractionContext | list[ExtractionContext],
        job_key: str,
        parsed: Any,
        candidates: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        if isinstance(contexts, ExtractionContext):
            contexts = [contexts]
        if not contexts:
            return []
        if isinstance(parsed, dict):
            items = parsed.get("memories")
        elif isinstance(parsed, list):
            items = parsed
        else:
            items = None
        if not isinstance(items, list):
            return []

        candidate_map = {c["id"]: c for c in candidates}
        saved: list[dict[str, Any]] = []
        for raw_item in items[:MAX_EXTRACTED_PER_TURN]:
            if not isinstance(raw_item, dict):
                continue
            ctx = contexts[0]
            try:
                source_index = int(raw_item.get("source_index") or 0)
            except (TypeError, ValueError):
                source_index = 0
            if 1 <= source_index <= len(contexts):
                ctx = contexts[source_index - 1]
            try:
                record = self.memory_store.normalize_candidate(
                    raw_item,
                    source={
                        "source_message": ctx.user_message,
                        "source_message_id": ctx.message_id,
                        "source_session": ctx.umo,
                        "extraction_id": job_key,
                        "knowledge_source": raw_item.get("knowledge_source"),
                    },
                )
            except Exception as exc:  # noqa: BLE001
                saved.append({"error": str(exc), "raw": raw_item})
                continue

            relation = raw_item.get("relation") if isinstance(raw_item.get("relation"), dict) else {}
            relation_type = str(relation.get("type") or "new").lower()
            target_id = str(relation.get("target_id") or "").strip()
            target = candidate_map.get(target_id)
            tenant = str(ctx.umo or "").split(":")[0]
            if target and (
                target.get("category") != record.get("category")
                or target.get("subject") != record.get("subject")
            ):
                target = None
                relation_type = "new"

            # 没给 relation 时，用规则兜底判断是否与最相近的候选冲突。
            if target is None and candidates:
                probe = {
                    **record,
                    "category": record["category"],
                    "subject": record["subject"],
                    "content": record["content"],
                }
                for candidate in candidates[:3]:
                    if self.memory_store.looks_conflicting(candidate, probe):
                        target = candidate
                        relation_type = "conflict"
                        break
                if target is None:
                    fallback_target = self.memory_store.find_conflicting(record, tenant_key=tenant)
                    if fallback_target is not None:
                        target = fallback_target
                        relation_type = "conflict"

            if relation_type == "duplicate" and target:
                existing = self.db.get_memory(target["id"])
                if existing and existing.get("status") == "active":
                    merged = self.memory_store.merge_duplicate(
                        existing, record, actor="extractor", tenant_key=tenant
                    )
                    if (
                        (record.get("observable_cues") and not existing.get("observable_cues"))
                        or (record.get("event_time") and not existing.get("event_time"))
                    ):
                        await self.memory_store.index_memory(existing["id"])
                    saved.append(
                        {
                            "id": merged.get("id"),
                            "action": "duplicate",
                            "content": merged.get("content"),
                        }
                    )
                    continue

            memory, action = await self.memory_store.create(
                record,
                source={
                    "source_message": ctx.user_message,
                    "source_message_id": ctx.message_id,
                    "source_session": ctx.umo,
                    "extraction_id": job_key,
                    "knowledge_source": raw_item.get("knowledge_source"),
                },
                actor="extractor",
                tenant_key=tenant,
            )

            if relation_type in ("update", "conflict") and target:
                existing = self.db.get_memory(target["id"])
                if existing and existing.get("status") == "active" and memory.get("id") != existing.get("id"):
                    self.memory_store.supersede(
                        existing["id"],
                        memory["id"],
                        actor="extractor",
                        reason=relation_type,
                        tenant_key=tenant,
                    )
                    action = relation_type

            saved.append(
                {
                    "id": memory.get("id"),
                    "action": action,
                    "category": memory.get("category"),
                    "content": memory.get("content"),
                    "knowledge_status": memory.get("knowledge_status"),
                    "review_status": memory.get("review_status"),
                }
            )
        return saved

    def _build_prompt(
        self,
        contexts: ExtractionContext | list[ExtractionContext],
        candidates: list[dict[str, Any]],
    ) -> str:
        if isinstance(contexts, ExtractionContext):
            contexts = [contexts]
        candidate_lines = []
        for candidate in candidates:
            candidate_lines.append(
                {
                    "id": candidate.get("id"),
                    "category": candidate.get("category"),
                    "content": candidate.get("content"),
                    "knowledge_status": candidate.get("knowledge_status"),
                    "event_time": candidate.get("event_time"),
                }
            )
        dialogue_lines = []
        for index, ctx in enumerate(contexts, 1):
            dialogue_lines.append(
                f"{index}. 伽伽（用户，潘海伽）：{ctx.user_message}\n"
                f"   苏知晚（角色）：{ctx.assistant_message}"
            )
        dialogue = "\n\n".join(dialogue_lines) or "（本批无可读对话）"
        categories = "\n".join(
            f"- {code}：{label}" for code, label in CATEGORY_LABELS.items()
        )
        return f"""本批共 {len(contexts)} 轮对话（同一会话的连续消息，编号即 source_index）：

{dialogue}

已有相近记忆（只用于判断重复/更新/冲突，不要重复保存）：
{json.dumps(candidate_lines, ensure_ascii=False, indent=2)}

任务：从这一批对话中提取最多 {MAX_EXTRACTED_PER_TURN} 条值得保存的信息。没有可保存内容就输出 {{"memories": []}}。
每条记忆必须填写 source_index（对应上面这段对话的编号），用于标记它来自哪一轮。
寒暄、短回复、没有事实信息的应答不要提取；虚构剧情里的对白不要直接写成现实长期记忆。

分类（category 必须用英文码）：
{categories}

时间处理（不要依赖现实时间）：
- 不要输出、推断或补全任何现实日期、星期、时分秒，也不要用“今天/昨天”去换算现实日期。
- 只有对话本身明确给出剧情内时间线索（如“去年冬天”“上个月”“小时候”）时，才按原话填写 event_time 的模糊值；否则留空。
- “今天很累”“刚才没睡好”：temporary_state，临时状态，不是长期人设。
- “小时候一直怕表演”“以前总是一个人”：experience，属于过去经历。
- “我一直喜欢可乐”“我每天早上都要喝咖啡”：habit 或 preference，明确且稳定。
- “以后我想每天听音乐”：long_term_intent，明确长期意愿。
- “最近开始听古典乐”“最近好像睡得早”：unconfirmed 或 temporary_state，暂存观察，不要当成稳定事实。
- 模糊、无法确定、可能被误读的信息：category=unconfirmed，review_status=observation，不要补全。
- 单次身体不适、当天情绪、当天行程：temporary_state，除非明确说“每天/总是/一直”。

知情判断（非常重要）：
- told：伽伽直接对苏知晚说出这件事（用户第一人称告诉角色）。
- witnessed：苏知晚在当前场景中亲眼看到/亲耳听到，且对话里明确发生。
- inferred：苏知晚只从迹象推测，尚未确认。
- unknown：客观背景事实，但伽伽没有告诉苏知晚，苏知晚也不在场。
- confirmed：对话中已经明确确认。

真实性判断（最高优先级，先于分类和知情判断）：
- 梦境、梦中经历、梦里的剧情：不得保存为已确认真实经历；如果值得留存，只能存为 unconfirmed + observation，并在 content 中明确写“梦见/梦里”，不能把梦的内容改写成现实经历。
- 假设、假如、如果、设想、幻想、脑补：不得保存为真实经历；无法确定是否真实时用 unconfirmed + observation。
- 玩笑、反话、试探、假装：不得当成真实事实；明确是玩笑时不要保存为长期事实。
- 尚未发生的计划、约定、未来剧情：不能存成 experience/shared_event 历史事件；长期意愿用 long_term_intent，短期计划用 temporary_state。
- 角色扮演、剧本、平行世界、AU、设定内的虚构事件：不要保存为现实经历；只有明确在记录“已经发生的剧情事件”时才可作为事件保存，并且不得自动视为苏知晚已知。
- 虚构剧情里的对白和冲突，只作为剧情记录保存，不要写成现实世界事实；不确定就标 unconfirmed + observation。
- “我以前做过这个梦”是在陈述真实发生过的做梦经历，可以保存为 experience；但“我梦见小时候发生过某事”的梦内容不是现实经历，不能保存为已确认真实事件。两者必须区分。
- 无法判断真实性的内容：reality 填 uncertain，category=unconfirmed，review_status=observation，不能直接确认。
- reality 可选值：real / dream / hypothetical / joke / fiction / plan / uncertain / plot_record；如果不确定就填 uncertain。
- 如果内容是伽伽未告知的秘密（例如童年创伤、过去经历），必须用 unknown，不能因为“检索到”就当成苏知晚知道。
- unknown/inferred 时，observable_cues 只写苏知晚能直接观察到的迹象（如“人多时会紧张”），绝不能把秘密本身写进去。没有可观察迹象就留空。

关系判断 relation.type：
- new：全新信息。
- duplicate：与某条已有记忆是同一件事，target_id 填已有 id。
- update：同一对象的状态发生变化（如以前喜欢、现在不喜欢），target_id 填旧记忆 id。
- conflict：新旧信息互相矛盾，target_id 填冲突的旧记忆 id。

写作要求：
- content 用第三人称，主语写“伽伽”或“苏知晚”，不要写“我”。
- 不编造、不补全、不把猜测写成事实；不确定就降低 confidence 或标为 observation。
- 每条 content 不超过 120 字。
- confidence 0~1；importance 1~5。
- event_time 只写剧情内时间原话或留空，precision 填 unknown/period；绝不写现实日期。
- tags 是可选的短标签数组。

只输出以下结构的 JSON：
{{
  "memories": [
    {{
      "source_index": 1,
      "category": "habit",
      "subject": "gaga",
      "content": "伽伽晚上需要播放音乐才能入睡。",
      "event_time": "",
      "event_time_precision": "unknown",
      "knowledge_status": "told",
      "review_status": "confirmed",
      "reality": "real",
      "confidence": 0.9,
      "importance": 4,
      "is_long_term": true,
      "observable_cues": "",
      "tags": ["睡眠", "音乐"],
      "relation": {{"type": "new", "target_id": "", "reason": ""}}
    }}
  ]
}}"""

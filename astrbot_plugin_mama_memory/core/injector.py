"""每轮提示词注入：核心人格优先、记忆按知情权限过滤、严格预算。"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .constants import (
    CATEGORY_LABELS,
    CORE_BEGIN,
    CORE_END,
    DIARY_RECALL_MAX_CHUNKS,
    EVENT_INJECTABLE_STATUSES,
    KNOWN_STATUSES,
    MEM_BEGIN,
    MEM_END,
    SUBJECT_LABELS,
)
from .db import Database
from .memory import MemoryStore
from .persona import PersonaStore
from .retrieval import RetrievalResult, Retriever
from .setting_index import SettingIndex, SettingItem, SettingSearchResult
from .settings import Settings
from .textutil import (
    estimate_tokens,
    human_time,
    normalize_text,
    now_iso,
    strip_event_meta_lines,
    truncate_text,
)

# v0.4.13：事件进度三格（上一件 / 现在 / 下一件）里，没有确定事件时的占位文案。
UNKNOWN_EVENT_LABEL = "未知事件"
# v0.4.16：冷却期内「下一件」不再显示未知事件，明确提示冷却中。
COOLDOWN_EVENT_LABEL = "冷却中"


@dataclass
class InjectionResult:
    text: str
    core_text: str
    memory_text: str
    retrieval: RetrievalResult | None
    known_ids: list[str] = field(default_factory=list)
    uncertain_ids: list[str] = field(default_factory=list)
    hidden_ids: list[str] = field(default_factory=list)
    deduped_persona: bool = False
    latency_ms: float = 0.0
    setting_retrieval: SettingSearchResult | None = None
    setting_items: list[dict[str, Any]] = field(default_factory=list)
    event_items: list[dict[str, Any]] = field(default_factory=list)
    setting_text: str = ""
    core_block: str = ""
    memory_block: str = ""

    def audit(self) -> dict[str, Any]:
        setting = None
        if self.setting_retrieval is not None:
            setting = {
                "status": self.setting_retrieval.status,
                "reason": self.setting_retrieval.reason,
                "latency_ms": self.setting_retrieval.latency_ms,
                "candidates": len(self.setting_retrieval.candidates),
                "selected": len(self.setting_retrieval.items),
            }
        return {
            "deduped_persona": self.deduped_persona,
            "known": self.known_ids,
            "uncertain": self.uncertain_ids,
            "hidden": self.hidden_ids,
            "chars": len(self.text),
            "tokens_estimate": estimate_tokens(self.text),
            "latency_ms": self.latency_ms,
            "setting": setting,
            "setting_items": self.setting_items,
            "event_items": self.event_items,
            "core_chars": len(self.core_text),
            "memory_chars": len(self.memory_text),
        }


class Injector:
    def __init__(
        self,
        db: Database,
        settings: Settings,
        persona_store: PersonaStore,
        memory_store: MemoryStore,
        retriever: Retriever,
        setting_index: SettingIndex | None = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.persona_store = persona_store
        self.memory_store = memory_store
        self.retriever = retriever
        self.setting_index = setting_index
        self._pacing_state: dict[tuple[str, str], dict[str, int]] = {}

    async def build(
        self,
        *,
        query: str,
        umo: str,
        persona_id: str | None,
        existing_system_prompt: str = "",
        top_k: int | None = None,
        tenant_key: str | None = None,
        include_memory: bool = True,
        record_progress: bool = True,
    ) -> InjectionResult:
        started = time.perf_counter()
        # 先去掉上一轮本插件注入的块，再判断 AstrBot 自身 Persona 是否已包含核心人格。
        existing_system_prompt = strip_previous_blocks(existing_system_prompt)

        deduped = False
        core_parts: list[str] = []
        if (
            self.settings.get("dedupe_existing_persona", True)
            and self.persona_store.looks_like_existing_persona(existing_system_prompt)
        ):
            deduped = True
            core_parts.append(
                "# 苏知晚核心人格（已由 AstrBot Persona 提供）\n"
                "本轮核心人格由系统 Persona 注入。以下记忆与剧情信息只作为事实参考，"
                "不得改变核心人格、行为规则和表达格式。"
            )
        else:
            core_parts.append(
                "# 苏知晚核心人格（最高优先级）\n"
                "以下内容优先于其他任何角色描述；若与后文冲突，以本节为准。\n\n"
                + self.persona_store.render_core(
                    int(self.settings.get("core_char_budget") or 12000)
                )
            )

        settings_block = self.persona_store.render_settings_block(
            int(self.settings.get("setting_char_budget") or 2500)
        )
        if settings_block:
            core_parts.append("## 固定世界观与人物关系\n" + settings_block)

        if self.settings.get("format_guard", True):
            guard_lines = [
                "## 表达格式（每轮必须遵守）",
                "- 动作、神态、表情、心理活动一律写在全角括号（）内，使用第一人称「我」（不用第三人称「她」）。",
                "- 台词直接输出，不加引号，不使用「」或“”包裹对话。",
                "- 称呼与自称（以核心人格为准）：平时叫「伽伽」，仅严肃警告、生气、立规矩或强调底线时才连名带姓叫「潘海伽」；对伽伽说话默认自称「妈妈」，仅极少数自言自语或情绪失控/极度放松时才偶尔用「我」。",
                "- 不替伽伽说话、不决定伽伽的动作、不补写伽伽的心理；玩家写在（）内的内容苏知晚绝对听不见、看不见。",
            ]
            # v0.4.12：把每轮字数上限写进最靠近模型的固定提醒；0 = 不注入该条。
            reply_limit = int(self.settings.get("reply_char_limit") or 0)
            if reply_limit > 0:
                guard_lines.append(
                    f"- 篇幅（硬性）：整条回复连（）内动作与全部台词合计不超过 {reply_limit} 字；"
                    f"超出时只删减括号内描写与修饰，不删必要台词。"
                )
            core_parts.append("\n".join(guard_lines))

        plot_block = self._plot_block(umo, persona_id)

        # ---- v0.3.0 详细设定检索层（独立预算，不挤占固定注入层） ----
        setting_result: SettingSearchResult | None = None
        setting_logs: list[dict[str, Any]] = []
        event_logs: list[dict[str, Any]] = []
        setting_text = ""
        mainline_locked_now = False
        proactive_enabled = bool(self.settings.get("proactive_event_enabled", True))
        event_budget = int(self.settings.get("setting_event_char_budget") or 800)
        pace_key = (umo or "", persona_id or "")
        pace = self._pacing_state.setdefault(
            pace_key, {"turn": 0, "last_event_turn": 0, "event_count": 0}
        )
        if (
            self.setting_index is not None
            and query.strip()
            and self.settings.get("setting_retrieval_enabled", True)
        ):
            try:
                setting_result = await self.setting_index.search(
                    query,
                    top_k=int(self.settings.get("setting_top_k") or 3) + 3,
                )
            except Exception as exc:  # noqa: BLE001
                # 设定检索失败绝不阻断对话，固定人格与动态记忆照常注入。
                setting_result = SettingSearchResult(
                    status="unavailable",
                    reason=f"error: {type(exc).__name__}: {exc}",
                    query=query,
                )
            if setting_result is not None:
                setting_text, setting_logs = self._render_setting_block(
                    setting_result,
                    anchor_text=settings_block,
                    budget=int(self.settings.get("setting_retrieval_char_budget") or 900),
                )
                pace["turn"] += 1
                if proactive_enabled:
                    min_seq, mainline_locked_now = self.setting_index.event_sequence_state()
                    # v0.4.7：0 是合法配置（每轮都可推），不能再被 `or 2` 改成 2。
                    raw_cooldown = self.settings.get("proactive_cooldown_turns")
                    cooldown = 2 if raw_cooldown is None else max(0, int(raw_cooldown))
                    turns_since = (
                        pace["turn"] - pace["last_event_turn"]
                        if pace["last_event_turn"] > 0
                        else 999
                    )
                    in_cooldown = (
                        (not mainline_locked_now)
                        and (cooldown > 0)
                        and (turns_since < cooldown)
                    )
                    proactive_items: list[SettingItem] = []
                    if not in_cooldown:
                        # v0.4.7：不再把「本轮语义检索到的事件片段」排除在主动候选之外，
                        # 否则随机池会长期被检索结果挤掉；重复注入由 _collect_event_block 的 seen 去重。
                        # v0.4.7：每 N 次主动注入让位给一次随机事件，避免随机池长期被顺序事件挤掉。
                        every = max(0, int(self.settings.get("proactive_random_every") or 0))
                        prefer_random = bool(
                            every and (pace["event_count"] % every == every - 1)
                        )
                        proactive_items = self.setting_index.proactive_events(
                            exclude=set(),
                            budget=event_budget,
                            max_items=1,
                            prefer_random=prefer_random,
                        )
                    event_logs = self._collect_event_block(
                        setting_result,
                        budget=event_budget,
                        proactive_items=proactive_items,
                        min_seq=min_seq,
                        mainline_locked_now=mainline_locked_now,
                        in_cooldown=in_cooldown,
                        max_events=1,
                    )
                    if any(entry.get("injected") for entry in event_logs):
                        pace["last_event_turn"] = pace["turn"]
                        pace["event_count"] += 1

        retrieval: RetrievalResult | None = None
        known_items = []
        uncertain_items = []
        hidden_ids: list[str] = []
        history_items = []
        if include_memory and query.strip():
            retrieval = await self.retriever.search(
                query,
                top_k=max(4, int(top_k or self.settings.get("max_memories") or 6) + 3),
                tenant_key=tenant_key,
                legacy_owner=str(self.settings.get("legacy_memory_owner_platform_id") or ""),
            )
            known_items, uncertain_items, history_items, hidden_ids = self._partition(
                retrieval
            )

        memory_budget = int(self.settings.get("memory_char_budget") or 900)
        history_budget = int(self.settings.get("history_char_budget") or 500)
        memory_lines, known_ids = self._render_known(known_items, memory_budget)
        uncertain_lines, uncertain_ids = self._render_uncertain(uncertain_items, 420)
        history_lines, history_ids = self._render_history(history_items, history_budget)

        mem_parts: list[str] = [
            "<szw_runtime_context>\n"
            "【系统后台临时注入（非伽伽发言，伽伽本人看不见此块；严禁将以下剧情状态、设定或记忆误认为伽伽说的话）】"
        ]
        if plot_block:
            mem_parts.append(plot_block)
        if setting_text:
            mem_parts.append(setting_text)
        event_text = self._render_events(event_logs, setting_result)
        if event_text:
            mem_parts.append(event_text)
        elif proactive_enabled and setting_result is not None and (not mainline_locked_now):
            free_play_mode = str(self.settings.get("free_play_mode") or "default").strip().lower()
            if free_play_mode not in ("default", "weak", "off"):
                free_play_mode = "default"
            if free_play_mode == "default":
                mem_parts.append(
                    "## 临场自由空间（本轮不推事件池，允许制造小意外）\n"
                    "本轮不按事件池剧本走。苏知晚可根据当下气氛与环境自由临场发挥："
                    "允许临时改主意、反套路收尾、突发小状况（来电/遇人/改行程/临时决定）或抛出意外小条件，"
                    "前期仍保持冷淡评估与立规矩基调，严禁心软照顾或主动示好，"
                    "严禁把话题绕回催学习、查作业或盯笔记，优先结合生活、仪容、饮食、外出或个人事务制造小插曲，也不要干等伽伽带节奏（仍不得篡改已发生过去、不得偷看括号心理、不得替伽伽决定反应）。"
                )
            elif free_play_mode == "weak":
                mem_parts.append(
                    "## 临场自由空间（本轮不推事件池）\n"
                    "本轮不按事件池剧本走。苏知晚按当下气氛与环境自然接话即可，只写眼前这一刻，"
                    "不主动跳时间、不追加新行程或预告后续安排；"
                    "前期仍保持冷淡评估与立规矩基调，严禁心软照顾或主动示好，"
                    "严禁把话题绕回催学习、查作业或盯笔记（仍不得篡改已发生过去、不得偷看括号心理、不得替伽伽决定反应）。"
                )
        if memory_lines:
            mem_parts.append("## 你已知的长期记忆（只作事实参考）\n" + "\n".join(memory_lines))
        if uncertain_lines:
            mem_parts.append("## 你注意到但尚未确认\n" + "\n".join(uncertain_lines))
        if history_lines:
            mem_parts.append("## 必要的历史事件\n" + "\n".join(history_lines))
        if include_memory and not (memory_lines or uncertain_lines or history_lines) and query.strip():
            mem_parts.append(
                "## 本轮记忆\n"
                "本轮没有检索到需要主动提起的长期记忆。不要为了显得记得而编造经历。"
            )
        mem_parts.append(
            "## 知情边界（硬性）\n"
            "你只知道伽伽亲口告诉过你、你亲眼所见/亲耳所闻或已经确认的事。"
            "以上没有列出的背景、秘密和过去，你并不知情；不要凭空说出来，"
            "也不要把检索到的客观资料当成自己的记忆。"
            "设定摘录只是事实参考：涉及伽伽的内心、童年、动机时，只能依据你真正被告知或观察到的部分。"
        )

        mem_parts.append("</szw_runtime_context>")

        core_text = truncate_text(
            "\n\n".join(part for part in core_parts if part.strip()),
            max(1000, int(self.settings.get("core_char_budget") or 12000) + 2500),
        )
        setting_ret_budget = int(self.settings.get("setting_retrieval_char_budget") or 900)
        setting_evt_budget = int(self.settings.get("setting_event_char_budget") or 800)
        memory_text = truncate_text(
            "\n\n".join(mem_parts),
            memory_budget + history_budget + setting_ret_budget + setting_evt_budget + 600,
        )

        core_block = f"{CORE_BEGIN}\n{core_text}\n{CORE_END}"
        memory_block = f"{MEM_BEGIN}\n{memory_text}\n{MEM_END}"
        text = f"{core_block}\n\n{memory_block}"
        # v0.4.13：每轮记录三格事件进度（上一件 / 现在 / 下一件），供管理页卡片与 szw_events 展示。
        if record_progress and umo:
            self._record_event_progress(
                umo=umo,
                event_logs=event_logs,
                proactive_enabled=proactive_enabled,
                retrieval_active=setting_result is not None,
                mainline_locked_now=mainline_locked_now,
                pace=pace,
                event_budget=event_budget,
            )
        elapsed = round((time.perf_counter() - started) * 1000, 1)
        return InjectionResult(
            text=text,
            core_text=core_text,
            memory_text=memory_text,
            retrieval=retrieval,
            known_ids=known_ids + history_ids,
            uncertain_ids=uncertain_ids,
            hidden_ids=hidden_ids,
            deduped_persona=deduped,
            latency_ms=elapsed,
            setting_retrieval=setting_result,
            setting_items=setting_logs,
            event_items=event_logs,
            setting_text=setting_text,
            core_block=core_block,
            memory_block=memory_block,
        )

    # ---------- v0.3.0 设定检索层渲染 ----------
    def _render_setting_block(
        self,
        result: SettingSearchResult,
        *,
        anchor_text: str,
        budget: int,
    ) -> tuple[str, list[dict[str, Any]]]:
        """权限过滤 → 去重 → 预算裁剪，全部在代码层完成。"""
        logs: list[dict[str, Any]] = []
        lines: list[str] = []
        used = 0
        diary_count = 0
        anchor_norm = normalize_text(anchor_text or "")
        for item in result.items:
            log = self._setting_log(item)
            if item.event_status is not None:
                log["reason"] = "event_handled_separately"
                logs.append(log)
                continue
            text = ""
            if item.knowledge == "known":
                raw_text = item.text.strip()
                if item.doc_kind == "diary":
                    if diary_count >= DIARY_RECALL_MAX_CHUNKS:
                        log["reason"] = "diary_per_turn_cap"
                        logs.append(log)
                        continue
                    diary_count += 1
                    stamp = (item.heading or "").strip() or "时间未知"
                    # v1.2.4：日记是无时间显示的旧事回顾，必须带时间并明确禁止重演。
                    text = (
                        f"- [前情回顾·日记｜时间：{stamp}｜已发生，禁止重演｜"
                        f"{item.doc_title}] {raw_text}"
                    )
                else:
                    text = f"- [档案：{item.doc_title}] {raw_text}"
            elif item.knowledge == "cues" and item.observable_cues.strip():
                text = (
                    f"- [档案：{item.doc_title}] 你注意到：{item.observable_cues.strip()}"
                    "（原因尚不清楚，不要替伽伽解释）"
                )
            else:
                # gated / 无可用迹象：不注入任何内容，也不做上下文扩展。
                log["reason"] = "permission_denied"
                logs.append(log)
                continue
            probe = normalize_text(item.text)[:48]
            if anchor_norm and probe and probe in anchor_norm:
                log["reason"] = "duplicate_anchor"
                logs.append(log)
                continue
            if lines and used + len(text) > budget:
                log["reason"] = "budget_exceeded"
                logs.append(log)
                continue
            lines.append(text)
            used += len(text) + 1
            log["injected"] = True
            log["reason"] = "injected"
            log["injected_chars"] = len(text)
            logs.append(log)
        if not lines:
            return "", logs
        header = "## 相关设定摘录（按当前话题检索，仅作事实参考）"
        if diary_count:
            header += (
                "\n（日记条目是前情回顾，均已发生，只能作为过去事实参考；"
                "禁止重演、禁止当作当前场景叙述，也不代表现在的地点或行动。）"
            )
        return header + "\n" + "\n".join(lines), logs

    def _collect_event_block(
        self,
        result: SettingSearchResult,
        *,
        budget: int,
        proactive_items: list[SettingItem] | None = None,
        min_seq: int | None = None,
        mainline_locked_now: bool = False,
        in_cooldown: bool = False,
        max_events: int = 1,
    ) -> list[dict[str, Any]]:
        logs: list[dict[str, Any]] = []
        used = 0
        injected_count = 0
        seen: set[tuple[str, int]] = set()
        proactive_list = list(proactive_items or [])
        proactive_set = {(it.doc_id, it.chunk_index) for it in proactive_list}
        import re as _re
        mainline_locked = mainline_locked_now or any(
            (
                bool(_re.match(r"^(?:1[789]|2[0-3])[｜|]", (it.heading or it.text or "").strip()))
                or (it.heading or "").startswith(("隐藏主线一", "隐藏主线四", "隐藏主线五"))
                or "锁定连续主线" in (it.text or "")
                or "禁止插入任何随机事件" in (it.text or "")
            )
            for it in proactive_list
        )
        seq_statuses = self.setting_index.event_seq_statuses() if self.setting_index is not None else {}
        # 优先放主动顺序事件，再补充高相关检索事件，确保每轮最多 1 个且不抢跑
        combined = proactive_list + list(result.items)
        for item in combined:
            if item.event_status is None:
                continue
            raw_t = strip_event_meta_lines(item.text)
            if not raw_t:
                # v0.4.7：「触发时机：」「剧情方向：」这类纯标题行不参与注入。
                log = self._setting_log(item)
                log["reason"] = "meta_line_only"
                logs.append(log)
                continue
            key = (item.doc_id, item.chunk_index)
            if key in seen:
                continue
            seen.add(key)
            log = self._setting_log(item)
            if mainline_locked and _re.match(r"^(?:R|C|日常)\d{2}[｜|]", (item.heading or item.text or "").strip()):
                log["reason"] = "blocked_by_locked_mainline"
                logs.append(log)
                continue
            if not SettingIndex.prerequisite_met(item.heading or "", raw_t, seq_statuses):
                log["reason"] = "blocked_prerequisite_unmet"
                logs.append(log)
                continue
            if item.knowledge != "known":
                log["reason"] = "permission_denied"
                logs.append(log)
                continue
            if item.event_status not in EVENT_INJECTABLE_STATUSES:
                log["reason"] = f"event_status:{item.event_status}"
                logs.append(log)
                continue
            seq_num = SettingIndex.event_seq_num(item.heading or "", item.text or "")
            # v0.4.7：顺序事件只能推进「最早未完成」那一条，禁止跳号抢跑。
            if (min_seq is not None) and (seq_num is not None) and (seq_num != min_seq):
                log["reason"] = "blocked_out_of_order"
                logs.append(log)
                continue
            if in_cooldown and key not in proactive_set and float(item.score or 0.0) < 0.72:
                log["reason"] = "cooldown_suppressed"
                logs.append(log)
                continue
            if injected_count >= max_events:
                log["reason"] = "per_turn_cap"
                logs.append(log)
                continue
            head_tag = f"｜{item.heading}" if item.heading else ""
            text = f"- [{item.doc_title}{head_tag}] {raw_t}"
            if used + len(text) > budget and injected_count > 0:
                log["reason"] = "budget_exceeded"
                logs.append(log)
                continue
            used += len(text) + 1
            injected_count += 1
            log["injected"] = True
            log["reason"] = (
                "injected_as_proactive_candidate"
                if key in proactive_set
                else "injected_as_candidate"
            )
            log["line"] = text
            logs.append(log)
        return logs

    @staticmethod
    def _render_events(
        logs: list[dict[str, Any]], result: SettingSearchResult | None
    ) -> str:
        injected = [entry for entry in logs if entry.get("injected")]
        if not injected:
            return ""
        import re as _re
        lines = [entry["line"] for entry in injected]
        is_random = all(
            bool(_re.match(r"^(?:R|C|日常)\d{2}[｜|]", (entry.get("heading") or entry.get("text") or "").strip()))
            for entry in injected
        )
        if is_random:
            return (
                "## 随机临场引子（尚未发生，鼓励自由加戏与意外转折）\n"
                "以下只是尚未发生的临场切入引子，不得当作已经发生；"
                "苏知晚可借这个场景主动带入，并结合当前气氛自由临场发挥、临时改主意或反套路制造小意外（例如试衣合身直接剪吊牌带走、临时改道去别处、突发小插曲），"
                "不必按平淡常规流程走完，同时不得替伽伽决定反应：\n"
                + "\n".join(lines)
            )
        return (
            "## 可能的发展（尚未发生，由苏知晚主动带入，仅供剧情参考）\n"
            "以下只是可能发生的事，不得当作已经发生，也不得主动宣布它发生了；"
            "本轮最多只围绕这 1 条自然展开当前场景，不得一次串联或抢跑多个事件；已经明确发生或敲定的事不得擅自改口取消，本轮尚未发生的主线节点（包括其后继事件）一律不得提前提及、暗示或当成已定事实；"
            "当对话适合自然过渡或出现日常空白时，苏知晚可顺势发起行动或开启话题，也可在细节上适当临场发挥（同时不得替伽伽决定反应）：\n"
            + "\n".join(lines)
        )

    @staticmethod
    def _setting_log(item: SettingItem) -> dict[str, Any]:
        return {
            "doc_id": item.doc_id,
            "doc_title": item.doc_title,
            "doc_kind": item.doc_kind,
            "chunk_index": item.chunk_index,
            "heading": item.heading,
            "score": round(float(item.score), 4),
            "knowledge": item.knowledge,
            "event_status": item.event_status,
            "injected": False,
            "reason": "",
            "text": (item.text or "")[:200],
        }

    def _plot_block(self, umo: str, persona_id: str | None) -> str:
        state = self.db.get_session_state(umo)
        lines = ["## 当前剧情与知情状态"]
        if state:
            if state.get("timeline_text"):
                lines.append(f"- 当前时间线：{state['timeline_text']}")
            if state.get("current_scene"):
                lines.append(f"- 当前场景：{state['current_scene']}")
            if state.get("plot_summary"):
                lines.append(f"- 剧情摘要：{state['plot_summary']}")
            if state.get("updated_at"):
                lines.append(f"- 最近更新：{human_time(state['updated_at'])}")
        if not any(
            state and state.get(k)
            for k in ("timeline_text", "current_scene", "plot_summary")
        ):
            lines.append("- 当前没有手动登记的剧情状态，以对话现场为准。")
        lines.append(
            "- 你只能依据亲眼所见、亲耳所闻、伽伽主动告知或合理剧情渠道获得信息；"
            "不确定的事可以观察、询问或怀疑，但不能说成已经知道。"
        )
        if persona_id:
            lines.append(f"- 当前角色：{persona_id}")
        return "\n".join(lines)

    # ---------- v0.4.13 事件进度（上一件 / 现在 / 下一件） ----------
    @staticmethod
    def _event_label(heading: str = "", text: str = "", doc_title: str = "") -> str:
        """把事件标题压成适合三格卡片显示的短名字（如「07｜原学校家长会」）。"""
        raw = ""
        if (heading or "").strip():
            raw = heading.strip().splitlines()[0].strip()
        elif (text or "").strip():
            raw = text.strip().splitlines()[0].strip()
        else:
            raw = (doc_title or "").strip()
        if not raw:
            return UNKNOWN_EVENT_LABEL
        if "｜" in raw:
            code, rest = raw.split("｜", 1)
        else:
            code, rest = "", raw
        if "：" in rest:
            title, body = rest.split("：", 1)
            rest = title + "：" + body[:7]
        elif len(rest) > 12:
            rest = rest[:12] + "…"
        rest = rest.strip().rstrip("，。；：,. ")
        if not rest:
            return code.strip() or UNKNOWN_EVENT_LABEL
        return f"{code.strip()}｜{rest}" if code.strip() else rest

    def _peek_next_event_label(
        self,
        *,
        proactive_enabled: bool,
        retrieval_active: bool,
        mainline_locked_now: bool,
        pace: dict[str, Any],
        event_budget: int,
    ) -> str:
        """下一轮事件候选预告（只调用纯读取的 proactive_events，不产生副作用）。"""
        if not proactive_enabled or not retrieval_active or self.setting_index is None:
            return UNKNOWN_EVENT_LABEL
        try:
            raw_cd = self.settings.get("proactive_cooldown_turns")
            cooldown = 2 if raw_cd is None else max(0, int(raw_cd))
            next_turn = int(pace.get("turn", 0)) + 1
            last_turn = int(pace.get("last_event_turn", 0) or 0)
            turns_since = next_turn - last_turn if last_turn > 0 else 999
            _min_seq, locked_now = self.setting_index.event_sequence_state()
            in_cd_next = (not locked_now) and cooldown > 0 and turns_since < cooldown
            if in_cd_next:
                return COOLDOWN_EVENT_LABEL
            every = max(0, int(self.settings.get("proactive_random_every") or 0))
            prefer_random = bool(
                every and (int(pace.get("event_count", 0)) % every == every - 1)
            )
            picked = self.setting_index.proactive_events(
                exclude=set(),
                budget=event_budget,
                max_items=1,
                prefer_random=prefer_random,
            )
            if not picked:
                return UNKNOWN_EVENT_LABEL
            item = picked[0]
            if mainline_locked_now and SettingIndex.is_random_event(
                item.heading or "", item.text or ""
            ):
                return UNKNOWN_EVENT_LABEL
            return self._event_label(item.heading or "", item.text or "", item.doc_title or "")
        except Exception:  # noqa: BLE001
            return UNKNOWN_EVENT_LABEL

    def _advance_injected_events(self, injected: list[dict[str, Any]]) -> None:
        """v1.2.4 起停用「注入即触发」：保留空实现兼容旧调用，状态推进改由回复后确认。"""

    def _record_event_progress(
        self,
        *,
        umo: str,
        event_logs: list[dict[str, Any]],
        proactive_enabled: bool,
        retrieval_active: bool,
        mainline_locked_now: bool,
        pace: dict[str, Any],
        event_budget: int,
    ) -> None:
        if self.db is None or not umo:
            return
        try:
            injected = [entry for entry in event_logs if entry.get("injected")]
            if injected:
                first = injected[0]
                now_label = self._event_label(
                    first.get("heading") or "",
                    first.get("text") or "",
                    first.get("doc_title") or "",
                )
            else:
                now_label = UNKNOWN_EVENT_LABEL
            # v1.2.4：注入只是候选，不在这里推进状态；由回复后的模型复核确认实际发生才标记 triggered。
            # v0.4.16：上一件 = 最近一次真实注入的事件（持久保存 last_event），
            # 连续自由发挥的轮次不会把它覆盖成未知事件。
            prev_named = ""
            try:
                existing = self.db.get_session_state(umo) or {}
                raw_progress = existing.get("progress_json")
                if raw_progress:
                    prev_doc = json.loads(raw_progress)
                    if isinstance(prev_doc, dict):
                        prev_named = str(prev_doc.get("last_event") or "").strip()
                        if not prev_named:
                            # 兼容 v0.4.13—v0.4.15 的旧记录：只有 last/now，没有 last_event。
                            prev_now = str(prev_doc.get("now") or "").strip()
                            prev_last = str(prev_doc.get("last") or "").strip()
                            if prev_now and prev_now != UNKNOWN_EVENT_LABEL:
                                prev_named = prev_now
                            elif prev_last and prev_last not in ("—", UNKNOWN_EVENT_LABEL):
                                prev_named = prev_last
            except Exception:  # noqa: BLE001
                prev_named = ""
            last_label = prev_named or "—"
            last_event = now_label if now_label != UNKNOWN_EVENT_LABEL else prev_named
            next_label = self._peek_next_event_label(
                proactive_enabled=proactive_enabled,
                retrieval_active=retrieval_active,
                mainline_locked_now=mainline_locked_now,
                pace=pace,
                event_budget=event_budget,
            )
            payload = {
                "last": last_label,
                "now": now_label,
                "next": next_label,
                "last_event": last_event,
                "updated_at": now_iso(),
            }
            self.db.upsert_session_state(
                umo, progress_json=json.dumps(payload, ensure_ascii=False)
            )
        except Exception:  # noqa: BLE001
            # 进度记录只服务于展示，失败绝不能影响注入。
            pass

    def _partition(self, retrieval: RetrievalResult):
        known = []
        uncertain = []
        history = []
        hidden: list[str] = []
        for item in retrieval.items:
            memory = item.memory
            if memory.get("status") != "active":
                hidden.append(memory.get("id", ""))
                continue
            # v0.4.7：不再用现实时间到期字段隐藏记忆；历史字段仅保留在库里。

            knowledge = memory.get("knowledge_status")
            review = memory.get("review_status")
            cues = (memory.get("observable_cues") or "").strip()
            # 临时状态和未确认信息永远不能进入“长期已知记忆”。
            if memory.get("category") == "temporary_state":
                hidden.append(memory.get("id", ""))
                continue
            if memory.get("category") == "unconfirmed":
                if cues:
                    uncertain.append(item)
                else:
                    hidden.append(memory.get("id", ""))
                continue
            if knowledge in KNOWN_STATUSES and review == "confirmed":
                known.append(item)
                if memory.get("category") in ("experience", "shared_event"):
                    history.append(item)
            elif knowledge == "inferred" or review in ("observation", "pending"):
                if cues:
                    uncertain.append(item)
                else:
                    hidden.append(memory.get("id", ""))
            else:
                if cues:
                    uncertain.append(item)
                else:
                    hidden.append(memory.get("id", ""))
        return known, uncertain, history, hidden

    def _render_known(self, items, budget: int) -> tuple[list[str], list[str]]:
        lines: list[str] = []
        ids: list[str] = []
        used = 0
        history_ids = {
            item.memory.get("id")
            for item in items
            if item.memory.get("category") in ("experience", "shared_event")
        }
        # 历史事件由单独区块渲染，这里不重复。
        ordered = [
            item
            for item in sorted(items, key=lambda x: x.score, reverse=True)
            if item.memory.get("id") not in history_ids
        ][: int(self.settings.get("max_memories") or 6)]
        for item in ordered:
            memory = item.memory
            category = CATEGORY_LABELS.get(memory.get("category", ""), "记忆")
            subject = SUBJECT_LABELS.get(memory.get("subject", ""), "")
            evidence = {
                "told": "伽伽亲口说过",
                "witnessed": "你亲眼所见/亲耳所闻",
                "confirmed": "已确认",
            }.get(memory.get("knowledge_status"), "已知")
            time_text = ""
            if memory.get("event_time"):
                time_text = f"，时间：{human_time(memory['event_time'])}"
            line = (
                f"- [{category}][{subject}][{evidence}] {memory.get('content')}"
                f"{time_text}"
            )
            if used + len(line) > budget and lines:
                break
            lines.append(line)
            ids.append(memory.get("id", ""))
            used += len(line) + 1
        return lines, ids

    def _render_history(self, items, budget: int) -> tuple[list[str], list[str]]:
        lines: list[str] = []
        ids: list[str] = []
        used = 0
        ordered = sorted(items, key=lambda x: x.score, reverse=True)[:2]
        for item in ordered:
            memory = item.memory
            content = memory.get("content") or ""
            time_text = human_time(memory.get("event_time")) if memory.get("event_time") else ""
            line = f"- {content}" + (f"（{time_text}）" if time_text else "")
            if used + len(line) > budget and lines:
                break
            lines.append(line)
            ids.append(memory.get("id", ""))
            used += len(line) + 1
        return lines, ids

    def _render_uncertain(self, items, budget: int) -> tuple[list[str], list[str]]:
        lines: list[str] = []
        ids: list[str] = []
        used = 0
        for item in sorted(items, key=lambda x: x.score, reverse=True)[:3]:
            memory = item.memory
            cues = (memory.get("observable_cues") or "").strip()
            if not cues:
                continue
            if memory.get("knowledge_status") == "inferred":
                prefix = "你有所怀疑（只是推测，不要当成事实）"
            else:
                prefix = "你注意到（原因尚不清楚，不要替伽伽解释）"
            line = f"- {prefix}：{cues}"
            if used + len(line) > budget and lines:
                break
            lines.append(line)
            ids.append(memory.get("id", ""))
            used += len(line) + 1
        return lines, ids


def strip_previous_blocks(system_prompt: str) -> str:
    """移除上一次注入的块，避免同一请求被重复注入。"""
    text = str(system_prompt or "")
    for begin, end in ((CORE_BEGIN, CORE_END), (MEM_BEGIN, MEM_END)):
        while True:
            start = text.find(begin)
            if start == -1:
                break
            finish = text.find(end, start)
            if finish == -1:
                break
            text = text[:start] + text[finish + len(end) :]
    return text.strip()

"""Mama Story M2-T005 stage 4 AstrBot entry point.

Stage 4 adds snapshot management, archived-story restore and the safe memory
collaboration boundary on top of the verified stage 3 runtime.
"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from pathlib import Path
from typing import Any

from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools

try:
    from astrbot.core.agent.message import TextPart as _AstrTextPart
except Exception:
    try:
        from astrbot.api.agents import TextPart as _AstrTextPart
    except Exception:
        _AstrTextPart = None

from .context_assembler import ContextAssembler, split_story_context
from .growth.memory_client import MemoryClient
from .growth.notify import ContextNotificationSender
from .growth.outbox import NotifyOutbox
from .growth.service import GrowthService
from .growth.store import GrowthStore
from .memory_bridge import DisabledMemoryPort, MemoryBridge
from .models import ExecutionContext, Mode, TurnStatus, WorkspaceScope
from .page_api import StoryPageAPI
from .paths import IdentityError, StorageLayout, require_prod_identity
from .session_router import SessionRouter
from .status import OperationResult, OperationStatus, StoreError
from .story_service import StoryService
from .story_store import StoryStore
from .summary_policy import SummaryPolicy, normalize_summary_names
from .turn_orchestrator import TurnOrchestrator
from .writing_guide import (
    format_writing_materials_block,
    load_writing_materials,
    retrieve_writing_materials,
)

PLUGIN_NAME = "astrbot_plugin_mama_story"
PLUGIN_VERSION = "1.3.0"


class MamaStoryPlugin(Star):
    def __init__(self, context: Context, config: dict[str, Any] | None = None) -> None:
        super().__init__(context)
        self.config = config or {}
        self._state = "constructed"
        self._layout: StorageLayout | None = None
        self._store: StoryStore | None = None
        self._router: SessionRouter | None = None
        self._service: StoryService | None = None
        self._assembler: ContextAssembler | None = None
        self._summary_policy: SummaryPolicy | None = None
        self._orchestrator: TurnOrchestrator | None = None
        self._memory: MemoryBridge | None = None
        self._growth: GrowthService | None = None
        self._command_enabled = bool(self.config.get("enable_story_command", True))
        self._length_mode_overrides: dict[str, str] = {}
        self._improv_outlines: dict[str, dict[str, Any]] = {}
        self._improv_inflight: set[str] = set()
        self._improv_tasks: set[asyncio.Task] = set()
        self._plot_phase_inflight: set[str] = set()
        self._writing_materials: list[dict[str, Any]] = load_writing_materials()
        self._writing_last_hits: dict[str, dict[str, Any]] = {}

    async def initialize(self) -> None:
        if self._state == "initialized":
            return
        data_dir = StarTools.get_data_dir(getattr(self, "name", PLUGIN_NAME) or PLUGIN_NAME)
        # v4 §5.1 uses <plugin_data>/mama_story/ as the storage root.
        self._layout = StorageLayout(Path(data_dir) / "mama_story")
        self._store = StoryStore(self._layout)
        init_store = await self._store.initialize()
        if not init_store.ok:
            raise RuntimeError(init_store.message or "story store initialization failed")
        self._router = SessionRouter(self._layout, self._store)
        init_router = await self._router.initialize()
        if not init_router.ok:
            raise RuntimeError(init_router.message or "session router initialization failed")
        self._service = StoryService(self._store, self._router)
        self._memory = MemoryBridge(
            DisabledMemoryPort(),
            fact_resolver=self._resolve_confirmed_fact,
        )
        self._assembler = ContextAssembler()
        summary_interval = int(self.config.get("summary_interval_turns", 18))
        if not 15 <= summary_interval <= 20:
            summary_interval = 18
        self._summary_policy = SummaryPolicy(
            self._service,
            callback=self._summary_callback,
            interval_turns=summary_interval,
        )
        self._orchestrator = TurnOrchestrator(
            self._service,
            self._router,
            self._assembler,
            summary_policy=self._summary_policy,
            deadline_seconds=float(self.config.get("turn_deadline_seconds", 300)),
        )
        self._service.set_view_cache_invalidator(self._orchestrator.invalidate_story_views)
        self._summary_policy.idle_check = lambda scope: self._orchestrator.is_story_idle(scope.story_root)

        growth_store = GrowthStore(self._layout.data_root / "growth" / "growth.db")
        growth_outbox = NotifyOutbox(
            growth_store,
            ContextNotificationSender(self.context),
            tick_seconds=int(self.config.get("growth_auto_tick_seconds", 120) or 120),
        )
        self._growth = GrowthService(
            context=self.context,
            store=growth_store,
            outbox=growth_outbox,
            memory=MemoryClient(self.context),
            story_service=self._service,
            router=self._router,
            config=self.config,
            provider_getter=self._get_growth_provider,
            logger=self.logger,
        )
        await self._growth.initialize()
        await growth_outbox.initialize(start_loop=True)
        self._service.set_script_verifier(self._growth.stage_rules.verify_script)
        self._page_api = StoryPageAPI(self)
        if hasattr(self.context, "register_web_api"):
            self._page_api.register_routes(self.context)

        self._state = "initialized"
        self.logger.info(
            "Mama Story stage5 initialized: version=%s data_dir=%s",
            PLUGIN_VERSION,
            self._layout.data_root,
        )

    async def terminate(self) -> None:
        # Reject new host turns before waiting for COMMITTING work.  The
        # orchestrator also closes its own begin() gate; this state transition
        # makes the plugin-level closure visible to on_llm_request immediately.
        self._state = "closing"
        if self._orchestrator is not None:
            await self._orchestrator.shutdown()
        if getattr(self, "_summary_policy", None) is not None:
            # A scheduled summary is a background provider call.  It must not
            # outlive the plugin and write after unload; cancellation is local
            # to this plugin instance and does not touch story data.
            await self._summary_policy.shutdown()
        for task in list(getattr(self, "_improv_tasks", set())):
            if not task.done():
                task.cancel()
        if getattr(self, "_improv_tasks", None):
            await asyncio.gather(*list(self._improv_tasks), return_exceptions=True)
            self._improv_tasks.clear()
            self._improv_inflight.clear()
        if getattr(self, "_growth", None) is not None:
            await self._growth.terminate()
            self._growth = None
        self._state = "closed"
        self.logger.info("Mama Story stage5 terminated")

    def get_status(self) -> dict[str, Any]:
        growth: dict[str, Any] = {"enabled": False, "outbox": {}}
        if self._growth is not None:
            try:
                growth = {
                    "enabled": bool(self._growth.enabled),
                    "prod_platforms": sorted(self._growth.prod_platform_ids),
                    "owner_count": len(self._growth.owner_ids),
                    "outbox": self._growth.store.stats(),
                }
            except Exception:
                growth = {"enabled": bool(getattr(self._growth, "enabled", False)), "outbox": {}}
        return {
            "state": self._state,
            "version": PLUGIN_VERSION,
            "data_root": str(self._layout.data_root) if self._layout else None,
            "command_enabled": self._command_enabled,
            "improv_outline_enabled": self._improv_outline_enabled(),
            "improv_outline_interval_turns": self._improv_outline_interval(),
            "writing_materials_enabled": self._writing_materials_enabled(),
            "writing_materials_count": len(self._writing_materials),
            "memory_port": self._memory.port_name if self._memory else None,
            "memory_enabled": False,
            "growth": growth,
        }

    def _require_ready(self) -> OperationResult | None:
        if self._state != "initialized" or not self._service or not self._router:
            return OperationResult(OperationStatus.FAILED, "NOT_INITIALIZED", "插件尚未初始化")
        return None

    async def _resolve_confirmed_fact(
        self,
        session_key: str,
        story_id: str,
        fact_id: str,
    ) -> dict[str, Any] | None:
        """Resolve a fact only from the current active PROD story."""
        if self._router is None or self._service is None:
            return None
        try:
            scope = await self._router.resolve(session_key)
            if isinstance(scope, OperationResult):
                return None
            if scope.mode != Mode.PROD or scope.story_id != str(story_id or ""):
                # Promotion is anchored to the session's current PROD story;
                # an arbitrary other story in the same workspace is not a
                # valid promotion source.
                return None
            found = await self._service.find_confirmed_fact(scope, fact_id)
            if not found.ok:
                return None
            return found.data.get("fact")
        except Exception:
            self.logger.exception("Mama Story confirmed fact lookup failed")
            return None

    async def _get_growth_provider(self) -> Any:
        """One provider lookup for a growth reflection call; no per-turn call."""
        return await self.context.get_using_provider_async()

    def reset_memory_story_state(
        self, umo: str, script_id: str, story_id: str
    ) -> dict[str, Any]:
        """新建故事并切换时，请求记忆插件彻底重开本会话的故事状态。"""
        if self._growth is None or getattr(self._growth, "memory", None) is None:
            return {"code": "UNAVAILABLE", "reason": "记忆客户端未初始化"}
        key = f"story_reset_{story_id}"[:64]
        try:
            return self._growth.memory.call(
                "reset_story_state", umo, script_id or "", key
            )
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("reset_story_state call failed: %s", exc)
            return {"code": "UNAVAILABLE", "reason": str(exc)}

    async def clear_host_conversation(self, umo: str) -> dict[str, Any]:
        """清空宿主 AstrBot 当前会话历史，避免新建故事后仍注入旧上下文。"""
        try:
            manager = getattr(self.context, "conversation_manager", None)
            if manager is None:
                return {"cleared": False, "reason": "conversation_manager unavailable"}
            cid = await manager.get_curr_conversation_id(umo)
            if not cid:
                return {"cleared": False, "reason": "no active conversation"}
            await manager.update_conversation(umo, cid, history=[])
            return {"cleared": True, "conversation_id": cid}
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("清空宿主会话历史失败：%s", exc)
            return {"cleared": False, "reason": str(exc)}

    def delete_memory_story_diary(
        self, umo: str, script_id: str, story_id: str
    ) -> dict[str, Any]:
        """故事被删除后，请求记忆插件删除对应剧本日记。"""
        if self._growth is None or getattr(self._growth, "memory", None) is None:
            return {"code": "UNAVAILABLE", "reason": "记忆客户端未初始化"}
        key = f"story_diary_{story_id}"[:64]
        try:
            return self._growth.memory.call(
                "delete_story_diary", umo, script_id or "", key
            )
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("delete_story_diary call failed: %s", exc)
            return {"code": "UNAVAILABLE", "reason": str(exc)}

    async def _summary_callback(self, old_summary: str, records: list[dict[str, Any]]) -> str:
        """Provider-level summary call; no per-request thinking/max_tokens."""
        provider = await self.context.get_using_provider_async()
        if provider is None:
            raise RuntimeError("no text provider")
        transcript = []
        for row in records:
            role = str(row.get("role") or "")
            text = str(row.get("text") or "").strip()
            if role in {"user", "assistant"} and text:
                transcript.append(f"{role}: {text}")
        prompt = (
            "请把下面的旧摘要和新增故事对话压缩成一段简洁的中文滚动摘要。"
            "只保留已确认事实、当前剧情变化和重要未解线索；不要新增事实，不要输出分析过程。\n"
            "人物称谓必须统一：苏知晚统一写「苏知晚」（不要写成「女人」）；"
            "伽伽统一写「伽伽」（不要写成「潘」「潘海伽」）。\n\n"
            f"旧摘要：\n{normalize_summary_names(old_summary)}\n\n新增对话：\n" + "\n".join(transcript)
        )
        response = await provider.text_chat(
            prompt=prompt,
            system_prompt=(
                "你是故事摘要器，只压缩已给出的内容，不推测未发生事件。"
                "摘要中两位主角固定使用「苏知晚」和「伽伽」的称呼。"
            ),
            contexts=[],
        )
        text = str(getattr(response, "completion_text", "") or "").strip()
        if not text:
            raise RuntimeError("provider returned empty summary")
        return normalize_summary_names(text)

    @filter.on_llm_request()
    async def on_llm_request(self, event: AstrMessageEvent, req: Any) -> None:
        """Append the assembled story context to the host system prompt once."""
        if self._require_ready() is not None or self._orchestrator is None or self._router is None:
            return
        try:
            # Tool continuation uses the same host event.  Reuse the captured
            # handle before resolving the current binding so a mid-turn story
            # switch cannot change the ExecutionContext of this turn.
            existing = self._orchestrator.handle_for_event(event)
            if existing is not None and existing.status == TurnStatus.ACTIVE:
                if not self._orchestrator.is_expired(existing):
                    self._inject_context(req, existing)
                    return
                # The old event handle must not inject stale context or act as
                # a valid commit handle.  Expire only if it still owns its
                # slot; a newer owner is protected by identity check.
                self._orchestrator.expire_handle(existing)
            umo = str(getattr(event, "unified_msg_origin", "") or "")
            self._remember_umo(umo)
            if not umo or self._is_blocked_umo(umo):
                return
            message_obj = getattr(event, "message_obj", None)
            event_id = str(getattr(message_obj, "message_id", "") or "") or f"event:{id(event)}"
            scope = await self._router.resolve(
                umo,
                request_id="req_" + uuid.uuid4().hex,
                event_id=event_id,
            )
            if isinstance(scope, OperationResult):
                # No active story is not an error: leave the host request intact.
                return
            started = await self._orchestrator.begin(
                event,
                scope,
                user_text=str(getattr(req, "prompt", "") or ""),
                host_recent_contexts=list(getattr(req, "contexts", []) or []),
                host_context_available=bool(getattr(req, "contexts", None)),
                event_id=event_id,
            )
            if not started.ok:
                self.logger.warning("Mama Story begin skipped: %s %s", started.status.value, started.message)
                return
            handle = started.data.get("handle")
            if handle is None:
                return
            self._inject_context(req, handle, umo=umo, user_text=str(getattr(req, 'prompt', '') or ''), assembled=started.data.get('context'))
        except Exception:
            # Injection failure must be visible in logs, never fabricated as
            # user/assistant history.
            self.logger.exception("Mama Story on_llm_request failed")

    _STORY_PREFIX_BEGIN = "<!-- MAMA_STORY_PREFIX_BEGIN -->"
    _STORY_PREFIX_END = "<!-- MAMA_STORY_PREFIX_END -->"

    def _strip_story_prefix(self, system_prompt: str) -> str:
        pattern = re.compile(
            re.escape(self._STORY_PREFIX_BEGIN) + r".*?" + re.escape(self._STORY_PREFIX_END),
            re.DOTALL,
        )
        return pattern.sub("", system_prompt or "").strip()

    def _inject_stable_story_prefix(self, req: Any, stable_text: str) -> bool:
        original = str(getattr(req, "system_prompt", "") or "")
        cleaned = self._strip_story_prefix(original)
        if not stable_text.strip():
            req.system_prompt = cleaned
            return False
        block = f"{self._STORY_PREFIX_BEGIN}\n{stable_text.strip()}\n{self._STORY_PREFIX_END}"
        req.system_prompt = f"{cleaned}\n\n{block}" if cleaned else block
        return True

    def _writing_materials_enabled(self) -> bool:
        return bool(self.config.get("writing_materials_enabled", True))

    def get_writing_materials_count(self) -> int:
        return len(self._writing_materials)

    def get_last_writing_hits(self, story_id: str) -> dict[str, Any]:
        item = dict(self._writing_last_hits.get(str(story_id or "")) or {})
        if not item:
            return {"names": [], "items": [], "turn_id": "", "at": ""}
        return item

    def _writing_block_for(
        self,
        *,
        story_id: str,
        turn_id: str,
        user_text: str,
        dynamic_text: str,
    ) -> str:
        if not self._writing_materials_enabled():
            return ""
        query = f"{user_text[:1200]}\n{dynamic_text[:2500]}"
        selected = retrieve_writing_materials(query, self._writing_materials)
        self._writing_last_hits[str(story_id or "")] = {
            "turn_id": str(turn_id or ""),
            "at": self._now_iso(),
            "names": [str(entry.get("name") or "") for entry in selected],
            "items": [
                {
                    "name": str(entry.get("name") or ""),
                    "category": str(entry.get("category") or ""),
                    "content": str(entry.get("content") or ""),
                }
                for entry in selected
            ],
            "enabled": True,
            "total": len(self._writing_materials),
        }
        return format_writing_materials_block(selected)

    def _improv_outline_enabled(self) -> bool:
        return bool(self.config.get("improv_outline_enabled", True))

    def _improv_outline_interval(self) -> int:
        try:
            value = int(self.config.get("improv_outline_interval_turns", 4) or 4)
        except (TypeError, ValueError):
            value = 4
        return max(2, min(10, value))

    def get_improv_outline(self, story_id: str) -> dict[str, Any]:
        return dict(self._improv_outlines.get(str(story_id or "")) or {})

    def _improv_block_for(self, story_id: str, mode: Any) -> str:
        if not self._improv_outline_enabled():
            return ""
        if getattr(mode, "value", mode) != Mode.PROD.value:
            return ""
        item = self._improv_outlines.get(str(story_id or "")) or {}
        text = str(item.get("outline") or "").strip()
        if not text:
            return ""
        return (
            "## 即兴剧情大纲（可选灵感，不是固定剧情）\n"
            f"- {text}\n"
            "- 这是供本轮临场发挥参考的简短即兴灵感，可以自然采用、改写或因当前对话更自然而忽略；"
            "不要生硬照搬，不要因此跳过当前对话、替伽伽决定反应或篡改已发生剧情。"
        )

    @staticmethod
    def _improv_scene_key(view: Any) -> str:
        plot = getattr(view, "plot", {}) or {}
        return "|".join(
            str(plot.get(key) or "").strip() for key in ("scene", "phase", "location")
        )

    @staticmethod
    def _clean_plot_value(value: Any, limit: int = 40) -> str:
        """v1.2.5：清理模型返回的场景/地点短文本。"""
        if not isinstance(value, str):
            return ""
        text = re.sub(r"\s+", " ", value).strip().strip("“”\"'「」")
        return text[:limit].strip()

    def _schedule_plot_phase_sync(self, scope: Any) -> None:
        """v1.2.5：后台把剧本当前阶段同步进 plot.phase（本地读取，不调模型）。"""
        if self._service is None or self._growth is None:
            return
        if scope is None or getattr(scope, "mode", None) != Mode.PROD:
            return
        story_id = str(getattr(scope, "story_id", "") or "")
        if not story_id or story_id in self._plot_phase_inflight:
            return
        try:
            task = asyncio.create_task(self._sync_plot_phase(scope))
        except RuntimeError:
            return
        self._plot_phase_inflight.add(story_id)
        self._improv_tasks.add(task)

        def _done(done: asyncio.Task) -> None:
            self._improv_tasks.discard(done)
            self._plot_phase_inflight.discard(story_id)
            try:
                exc = done.exception()
            except asyncio.CancelledError:
                exc = None
            if exc is not None:
                self.logger.warning("plot phase sync task failed: %s", exc)

        task.add_done_callback(_done)

    async def _sync_plot_phase(self, scope: Any) -> None:
        if self._service is None or self._growth is None:
            return
        try:
            loaded = await self._service.load_view(scope)
            if not loaded.ok:
                return
            view = loaded.data["view"]
            script_id = str(getattr(getattr(view, "meta", None), "script_id", "") or "").strip()
            if not script_id:
                return
            rules = self._growth.stage_rules.verify_script(script_id)
            phase = str(getattr(rules, "phase", "") or "").strip()
            if not phase:
                return
            current = str((getattr(view, "plot", None) or {}).get("phase") or "").strip()
            if current == phase:
                return
            result = await self._service.update_plot(scope, {"phase": phase})
            if result.ok:
                self.logger.info(
                    "Mama Story plot phase synced: story=%s phase=%s",
                    scope.story_id,
                    phase,
                )
            else:
                self.logger.warning(
                    "Mama Story plot phase sync skipped: story=%s status=%s message=%s",
                    scope.story_id,
                    result.status.value,
                    result.message,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            self.logger.warning("Mama Story plot phase sync failed", exc_info=True)

    def _schedule_improv_refresh(self, scope: Any) -> None:
        """后台低频生成下一段“即兴剧情大纲”，不阻塞当前回复。"""
        if not self._improv_outline_enabled():
            return
        if scope is None or getattr(scope, "mode", None) != Mode.PROD:
            return
        story_id = str(getattr(scope, "story_id", "") or "")
        if not story_id or story_id in self._improv_inflight:
            return
        try:
            task = asyncio.create_task(self._refresh_improv_outline(scope))
        except RuntimeError:
            return
        self._improv_inflight.add(story_id)
        self._improv_tasks.add(task)

        def _done(done: asyncio.Task) -> None:
            self._improv_tasks.discard(done)
            self._improv_inflight.discard(story_id)
            try:
                exc = done.exception()
            except asyncio.CancelledError:
                exc = None
            if exc is not None:
                self.logger.warning("improv outline task failed: %s", exc)

        task.add_done_callback(_done)

    async def _refresh_improv_outline(self, scope: Any) -> None:
        if self._service is None:
            return
        try:
            loaded = await self._service.load_view(scope)
            if not loaded.ok:
                return
            view = loaded.data["view"]
            turn_count = int(view.meta.turn_count)
            scene_key = self._improv_scene_key(view)
            interval = self._improv_outline_interval()
            prev = self._improv_outlines.get(str(scope.story_id)) or {}
            prev_outline = str(prev.get("outline") or "").strip()
            if not prev:
                due = True
            else:
                due = (
                    turn_count >= int(prev.get("next_turn") or 0)
                    or scene_key != str(prev.get("scene_key") or "")
                )
            if not due:
                return

            def _record_improv_error(exc_type: str) -> None:
                # 失败也记录 next_turn，避免模型不可用或超时时每轮重复调用。
                self._improv_outlines[str(scope.story_id)] = {
                    **prev,
                    "outline": prev_outline,
                    "turn_count": turn_count,
                    "next_turn": turn_count + interval,
                    "scene_key": scene_key,
                    "error": exc_type,
                    "error_at": self._now_iso(),
                }

            provider = await self.context.get_using_provider_async()
            if provider is None:
                _record_improv_error("NO_PROVIDER")
                return
            summary = str((view.summary or {}).get("text") or "").strip()[:500]
            plot = view.plot or {}
            rows = list(view.recent_turns or [])[-10:]
            recent = "\n".join(
                f"{row.get('role')}: {str(row.get('text') or '')[:240]}"
                for row in rows
                if str(row.get("text") or "").strip()
            )[:1800]
            plot_lines = []
            for key, label in (("scene", "场景"), ("phase", "阶段"), ("location", "地点")):
                val = str(plot.get(key) or "").strip()
                if val:
                    plot_lines.append(f"{label}：{val}")
            prompt = (
                "请根据下面的当前剧情，生成一条给角色扮演模型参考的『即兴剧情大纲』，"
                "并概括此刻的场景与地点。\n"
                "要求：\n"
                "1. outline 只写 1～3 句、40～90 字左右，是一个可能自然发生的小场景或小意外灵感，"
                "例如突然下雨、临时遇人、电话/消息响起、物件或行程小状况、临时改道等。\n"
                "2. 只是可选灵感，不是固定剧本；不要写成命令，不要让角色一定执行，"
                "也不要预设伽伽的反应。\n"
                "3. 必须贴合当前阶段、地点与人物关系，不得跳时间、不得提前推进固定主线节点，"
                "不得篡改已发生事实或新增未确认设定。\n"
                "4. 不要露骨或违法违规内容。\n"
                "5. location 写此刻人物所在的具体地点（如「学校办公室」「家里客厅」「车里」）；"
                "scene 写一句当前这一刻的短场景描述（谁在哪、在做什么，20 字以内）；"
                "必须根据最近对话判断，刚换了地方就更新，判断不出就留空字符串，不要编造。\n"
                "6. 只输出 JSON："
                '{\"outline\":\"...\",\"location\":\"学校办公室\",\"scene\":\"办公室走廊里等人\"}。\n\n'
                f"已知剧情阶段/地点（旧的，可能为空）：\n{chr(10).join(plot_lines) or '（未填写）'}\n\n"
                f"滚动摘要：\n{summary or '（暂无摘要）'}\n\n"
                f"最近对话：\n{recent or '（暂无对话）'}\n"
            )
            try:
                response = await asyncio.wait_for(
                    provider.text_chat(
                        prompt=prompt,
                        system_prompt=(
                            "你是妈妈的故事的即兴剧情大纲与场景概括器。只输出 JSON，"
                            "只依据给出的事实，不编造地点；不替用户或角色做决定。"
                        ),
                        contexts=[],
                    ),
                    timeout=15.0,
                )
                raw = str(getattr(response, "completion_text", "") or "").strip()
            except Exception as exc:  # noqa: BLE001
                self.logger.warning("improv outline generation failed: %s", type(exc).__name__)
                _record_improv_error(type(exc).__name__)
                return
            outline = ""
            scene_value = ""
            location_value = ""
            json_text = raw.strip()
            if json_text.startswith("```"):
                json_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", json_text, flags=re.S).strip()
            if json_text.startswith("{"):
                try:
                    parsed = json.loads(json_text)
                    if isinstance(parsed, dict):
                        outline = str(parsed.get("outline") or parsed.get("text") or "").strip()
                        scene_value = self._clean_plot_value(parsed.get("scene"))
                        location_value = self._clean_plot_value(parsed.get("location"))
                except Exception:
                    outline = ""
            if not outline:
                outline = raw.strip().strip('"').strip("“”").strip()
            outline = re.sub(r"^\s*(?:[-*#]+|\d+[.、)])\s*", "", outline).strip()
            if not outline:
                _record_improv_error("EMPTY")
                return
            outline = outline[:240]
            # v1.2.5：把模型概括出的场景 / 地点写回 state.plot，供注入与四插件联动使用。
            old_scene = str(plot.get("scene") or "").strip()
            old_location = str(plot.get("location") or "").strip()
            patch: dict[str, Any] = {}
            if scene_value and scene_value != old_scene:
                patch["scene"] = scene_value
            if location_value and location_value != old_location:
                patch["location"] = location_value
            new_scene_key = scene_key
            plot_write_failed = False
            if patch:
                try:
                    updated = await self._service.update_plot(scope, patch)
                    if updated.ok:
                        next_plot = dict(plot)
                        next_plot.update(patch)
                        new_scene_key = "|".join(
                            str(next_plot.get(key) or "").strip()
                            for key in ("scene", "phase", "location")
                        )
                        self.logger.info(
                            "Mama Story plot scene updated: story=%s scene=%s location=%s",
                            scope.story_id,
                            patch.get("scene", old_scene),
                            patch.get("location", old_location),
                        )
                    else:
                        plot_write_failed = True
                        self.logger.warning(
                            "Mama Story plot scene update skipped: story=%s status=%s message=%s",
                            scope.story_id,
                            updated.status.value,
                            updated.message,
                        )
                except Exception:
                    plot_write_failed = True
                    self.logger.warning("Mama Story plot scene update failed", exc_info=True)
            next_due = turn_count + (1 if plot_write_failed else interval)
            self._improv_outlines[str(scope.story_id)] = {
                "outline": outline,
                "turn_count": turn_count,
                "next_turn": next_due,
                # 同步为写回后的新 key，避免因本轮自己改了 plot 导致下一轮立刻再次触发。
                "scene_key": new_scene_key,
                "generated_at": self._now_iso(),
            }
            self.logger.info(
                "Mama Story improv outline refreshed: story=%s turn=%s next_turn=%s",
                scope.story_id,
                turn_count,
                next_due,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            self.logger.exception("Mama Story improv outline refresh failed")

    @staticmethod
    def _now_iso() -> str:
        from .paths import utc_now

        return utc_now()

    def _inject_temp_story_part(self, req: Any, context_text: str) -> bool:
        if _AstrTextPart is None:
            return False
        parts = getattr(req, "extra_user_content_parts", None)
        if not isinstance(parts, list):
            return False
        try:
            marker = "[MAMA_STORY_CONTEXT]"
            tagged = f"{marker}\n{context_text}"
            part = _AstrTextPart(text=tagged)
            if hasattr(part, "mark_as_temp"):
                part = part.mark_as_temp()
            elif hasattr(part, "_no_save"):
                part._no_save = True
            else:
                return False
            parts[:] = [
                p for p in parts
                if not (isinstance(getattr(p, "text", None), str) and marker in p.text)
            ]
            parts.append(part)
            return True
        except Exception:
            return False

    _LONG_NODE_KEYWORDS = (
        "必达主线",
        "必达场景",
        "隐藏主线",
        "训诫室",
        "第一次进训诫室",
        "强制剪发",
        "掏空波波头",
        "美术刀",
        "浴室危机",
        "医院醒来",
        "记忆恢复",
        "那一巴掌",
        "完整坦白",
        "正式谈心",
        "海洋馆",
        "家长会",
        "离家出走",
        "树洞暴露",
        "手机里的树洞",
        "07｜",
        "08｜",
        "09｜",
        "13｜",
        "17｜",
        "18｜",
        "20｜",
        "21｜",
        "22｜",
        "23｜",
        "5.5",
    )

    def _detect_length_limit(self, umo: str, user_text: str, context_text: str) -> tuple[str, int]:
        override = self._length_mode_overrides.get(str(umo or "").strip(), "auto")
        if override == "long":
            return ("long", 300)
        if override == "short":
            return ("short", 150)
        # 仅检测本轮用户输入（避免历史摘要/记忆里出现过关键词导致每轮都误判成 300 字长篇）
        current = str(user_text or "").strip()
        if current and any(kw in current for kw in self._LONG_NODE_KEYWORDS):
            return ("long", 300)
        return ("short", 150)

    def _inject_context(
        self,
        req: Any,
        handle: Any,
        *,
        umo: str = "",
        user_text: str = "",
        assembled: Any = None,
    ) -> None:
        if handle is None or handle.context_injected:
            return
        context_text = str(handle.context_text or "").strip()
        if not context_text:
            return
        mode, char_limit = self._detect_length_limit(umo, user_text, context_text)
        if mode == "long":
            length_note = (
                "## 篇幅控制（本轮：节点戏长篇）\n"
                f"- 当前处于关键剧情节点，整条回复（含（）内动作与全部台词）可放开至 {char_limit} 字以内，"
                "把动作细节、情绪张力与台词交代完整。"
            )
        else:
            length_note = (
                "## 篇幅控制（本轮：日常短篇）\n"
                f"- 整条回复连（）内动作与全部台词合计控制在 {char_limit} 字以内；"
                "超出时只删减括号内描写与修饰，不删必要台词。"
            )

        sections = getattr(assembled, "sections", None) if assembled is not None else None
        stable_text = str(getattr(handle, "stable_context", "") or "")
        dynamic_text = str(getattr(handle, "dynamic_context", "") or "")
        if not stable_text and not dynamic_text and sections:
            stable_text, dynamic_text = split_story_context(sections)
        if not stable_text and not dynamic_text:
            # 兼容旧 handle：保证任何路径都不会把整段旧上下文误塞进尾巴。
            dynamic_text = context_text

        self._inject_stable_story_prefix(req, stable_text)
        improv_text = self._improv_block_for(handle.story_id, handle.mode)
        writing_text = self._writing_block_for(
            story_id=handle.story_id,
            turn_id=handle.turn_id,
            user_text=str(getattr(handle, "user_text", "") or ""),
            dynamic_text=dynamic_text,
        )
        tail_parts = [
            p
            for p in (
                dynamic_text.strip(),
                improv_text.strip(),
                writing_text.strip(),
                length_note.strip(),
            )
            if p
        ]
        tail_text = "\n\n".join(tail_parts)
        if not self._inject_temp_story_part(req, tail_text):
            original = str(getattr(req, "system_prompt", "") or "")
            req.system_prompt = original + ("\n\n" if original else "") + tail_text

        assert self._orchestrator is not None
        self._orchestrator.mark_context_injected(handle)
        self.logger.info(
            "Mama Story injected: story=%s turn=%s stable_chars=%s dynamic_chars=%s length_mode=%s(%s)",
            handle.story_id,
            handle.turn_id,
            len(stable_text),
            len(tail_text),
            mode,
            char_limit,
        )

    @filter.on_llm_response()
    async def on_llm_response(self, event: AstrMessageEvent, response: Any) -> None:
        """Commit only a final assistant response, never a tool/chunk placeholder."""
        if self._require_ready() is not None or self._orchestrator is None:
            return
        handle = self._orchestrator.handle_for_event(event)
        if handle is None:
            return
        try:
            if bool(getattr(response, "is_chunk", False)):
                return
            text = str(getattr(response, "completion_text", "") or "").strip()
            tools = list(getattr(response, "tools_call_name", []) or [])
            if tools and not text:
                # A pure tool intermediate is not a final assistant response.
                return
            if not text:
                await self._orchestrator.abort(handle)
                return
            if text == "Output stopped.":
                # Verified conservative cancellation shape in stage 0.
                await self._orchestrator.abort(handle)
                return
            result = await self._orchestrator.commit(handle, text, delivery_status="unknown")
            if result.ok:
                self.logger.info(
                    "Mama Story committed: story=%s turn=%s status=%s",
                    handle.story_id,
                    handle.turn_id,
                    result.status.value,
                )
                # 低频刷新即兴剧情大纲（默认每 4 轮或场景/阶段变化时），
                # 只写入内存缓存供后续回合的动态尾巴使用，不阻塞当前回复。
                self._schedule_improv_refresh(handle.scope)
                # v1.2.5：把剧本当前阶段同步进 plot.phase（本地读取，不调模型）。
                self._schedule_plot_phase_sync(handle.scope)
                if self._growth is not None:
                    try:
                        # Low-frequency reflection (10-15 turns).  It runs while
                        # the host event is still active so Memory's L0 identity
                        # check can see the real sender; a failure never changes
                        # the committed story turn.
                        await self._growth.maybe_reflect_after_turn(event, handle)
                    except Exception:
                        self.logger.exception("Mama Story growth reflection skipped")
            else:
                self.logger.warning("Mama Story commit skipped: %s %s", result.status.value, result.message)
        except Exception:
            self.logger.exception("Mama Story on_llm_response failed")


    async def _workspace_for(self, unified_msg_origin: str) -> WorkspaceScope:
        assert self._router is not None
        return await self._router.workspace_for(unified_msg_origin)

    async def _active_for(self, unified_msg_origin: str) -> ExecutionContext | OperationResult:
        assert self._router is not None
        return await self._router.resolve(unified_msg_origin)

    @staticmethod
    def _create_args(args: list[str]) -> tuple[str, str]:
        values = list(args)
        script_id = ""
        if "--script" in values:
            index = values.index("--script")
            if index + 1 >= len(values):
                raise ValueError("--script requires a value")
            script_id = values[index + 1]
            del values[index:index + 2]
        return " ".join(values).strip(), script_id

    async def handle_command(self, unified_msg_origin: str, text: str) -> str:
        """Pure command dispatcher, kept separate for tests and exception bounds."""
        try:
            result = await self._dispatch(unified_msg_origin, text)
            return result
        except Exception as exc:
            self.logger.exception("Mama Story command failed")
            return f"妈妈的故事：操作失败，已记录错误：{exc}"


    def _is_blocked_umo(self, unified_msg_origin: str) -> bool:
        raw = str(self.config.get("blocked_platforms", "dafeiyu2") or "dafeiyu2")
        blocked = {p.strip().lower() for p in raw.split(",") if p.strip()}
        tenant = str(unified_msg_origin or "").split(":")[0].strip().lower()
        return bool(tenant and tenant in blocked)

    def _remember_umo(self, unified_msg_origin: str) -> None:
        try:
            umo = str(unified_msg_origin or "").strip()
            if not umo or self._layout is None or self._is_blocked_umo(umo):
                return
            from .paths import session_hash_for
            from .atomic import atomic_write_json, read_json
            sh = session_hash_for(umo)
            path = self._layout.data_root / "known_umos.json"
            data = read_json(path) if path.exists() else {}
            if not isinstance(data, dict):
                data = {}
            if data.get(sh) != umo:
                data[sh] = umo
                atomic_write_json(path, data)
        except Exception:
            pass

    def _identity_rejection(self, unified_msg_origin: str) -> str | None:
        if self._is_blocked_umo(unified_msg_origin):
            return "妈妈的故事：该平台已屏蔽，未执行。"
        """Entry gate shared by every command; pure, no filesystem effect."""
        try:
            require_prod_identity(unified_msg_origin)
        except IdentityError as exc:
            if exc.code == "ENTRY_NOT_SUPPORTED":
                return "妈妈的故事：该会话类型不支持故事功能，未执行。"
            if exc.code == "IDENTITY_MISSING":
                return "妈妈的故事：无法获取当前会话，未执行。"
            return "妈妈的故事：无法获取当前会话（身份格式不正确），未执行。"
        return None

    async def _dispatch(self, unified_msg_origin: str, text: str) -> str:
        if not unified_msg_origin or not str(unified_msg_origin).strip():
            return "妈妈的故事：无法获取当前会话，未执行。"
        rejected = self._identity_rejection(unified_msg_origin)
        if rejected is not None:
            return rejected
        self._remember_umo(unified_msg_origin)
        parts = str(text or "").strip().split()
        if parts and parts[0].lstrip("/") in {"妈妈故事", "mama_story"}:
            parts = parts[1:]
        if not parts:
            return await self._help()
        action = parts[0].lower()
        args = parts[1:]

        ready = self._require_ready()
        if ready is not None:
            return f"妈妈的故事：{ready.message}"

        if action in {"帮助", "help", "?", "status", "状态"}:
            return await self._help() if action in {"帮助", "help", "?"} else self._status_text(await self._status_data(unified_msg_origin))
        if action in {"测试", "test"}:
            return "妈妈的故事：测试沙盒已移除，请直接使用「妈妈故事 创建并切换 <标题>」或「妈妈故事 切换 <story_id>」。"
        if action in {"列表", "list"}:
            workspace = await self._workspace_for(unified_msg_origin)
            result = await self._service.list_stories(workspace)  # type: ignore[union-attr]
            if not result.ok:
                return self._error(result)
            stories = result.data.get("stories", [])
            if not stories:
                return "妈妈的故事：当前工作区没有故事。"
            lines = ["妈妈的故事 · 故事列表"]
            for item in stories:
                lines.append(f"- {item['story_id']}｜{item['title']}｜{item['status']}｜{item['turn_count']} 回合")
            errors = result.data.get("errors") or []
            if errors:
                lines.append(f"（另有 {len(errors)} 个故事不可读，已隔离）")
            return "\n".join(lines)

        if action in {"创建", "create", "新建"}:
            try:
                title, script_id = self._create_args(list(args))
            except ValueError as exc:
                return f"妈妈的故事：{exc}"
            if not title:
                return "用法：妈妈故事 创建 <标题> [--script <script_id>]"
            if not script_id and self._growth is not None:
                script_id = self._growth.memory.get_active_script_id() or ""
            workspace = await self._workspace_for(unified_msg_origin)
            result = await self._service.create_story(workspace, title, switch=False, script_id=script_id or None)  # type: ignore[union-attr]
            if not result.ok:
                return self._error(result)
            suffix = f"，剧本 {script_id}" if script_id else "，未绑定剧本"
            return f"妈妈的故事：已创建 {result.data['story']['story_id']}{suffix}（未自动切换）。"

        if action in {"创建并切换", "create_switch", "新建并切换"}:
            try:
                title, script_id = self._create_args(list(args))
            except ValueError as exc:
                return f"妈妈的故事：{exc}"
            if not title:
                return "用法：妈妈故事 创建并切换 <标题> [--script <script_id>]"
            if not script_id and self._growth is not None:
                script_id = self._growth.memory.get_active_script_id() or ""
            workspace = await self._workspace_for(unified_msg_origin)
            result = await self._service.create_story(workspace, title, switch=True, script_id=script_id or None)  # type: ignore[union-attr]
            if not result.ok:
                return self._error(result)
            if result.data.get("switch_error"):
                error = result.data["switch_error"]
                return f"妈妈的故事：故事已创建，但切换失败。{error.get('message', '')}"
            story_id = str((result.data.get("story") or {}).get("story_id") or "")
            suffix = f"，剧本 {script_id}" if script_id else "，未绑定剧本"
            return f"妈妈的故事：已创建并切换到 {story_id}{suffix}。"

        if action in {"查看", "view", "info"}:
            target = args[0] if args else None
            if target:
                workspace = await self._workspace_for(unified_msg_origin)
                result = await self._service.view_story(workspace, target)  # type: ignore[union-attr]
            else:
                active = await self._active_for(unified_msg_origin)
                if isinstance(active, OperationResult):
                    return self._error(active)
                result = await self._service.load_view(active)  # type: ignore[union-attr]
            if not result.ok:
                return self._error(result)
            view = result.data["view"]
            meta = view.meta
            return (
                f"妈妈的故事 · {meta.story_id}\n"
                f"标题：{meta.title}\n"
                f"状态：{meta.status.value}\n"
                f"回合数：{meta.turn_count}\n"
                f"剧本：{meta.script_id or '未绑定'}\n"
                f"generation：{view.generation}\n"
                f"revision：{view.revision}"
            )

        if action in {"剧本", "script"}:
            if not args:
                return "用法：妈妈故事 剧本 状态 [story_id]｜妈妈故事 剧本 绑定 <script_id> [story_id]"
            sub = args[0].lower()
            target = args[2] if len(args) >= 3 else None
            if sub in {"状态", "status"}:
                if target:
                    scope = await self._workspace_for(unified_msg_origin)
                else:
                    scope = await self._active_for(unified_msg_origin)
                    if isinstance(scope, OperationResult):
                        return self._error(scope)
                result = await self._service.script_status(scope, story_id=target)  # type: ignore[union-attr]
                if not result.ok:
                    return self._error(result)
                data = result.data
                return (
                    f"妈妈的故事 · {data['story_id']} 剧本状态\n"
                    f"绑定：{data['script_id'] or '未绑定'}\n"
                    f"规则：{data['rule_status']}"
                    + (f"（{data['rule_reason']}）" if data.get("rule_reason") else "")
                )
            if sub in {"绑定", "bind"}:
                sid_arg = args[1] if len(args) >= 2 else (self._growth.memory.get_active_script_id() if self._growth is not None else None)
                if not sid_arg:
                    return "用法：妈妈故事 剧本 绑定 [script_id] [story_id]（当前 Memory 未启用绿灯剧本，请先亮灯或指定 script_id）"
                if target:
                    scope = await self._workspace_for(unified_msg_origin)
                else:
                    scope = await self._active_for(unified_msg_origin)
                    if isinstance(scope, OperationResult):
                        return self._error(scope)
                result = await self._service.bind_script(scope, sid_arg, story_id=target)  # type: ignore[union-attr]
                if not result.ok:
                    return self._error(result)
                return (
                    f"妈妈的故事：{result.data['story_id']} 已绑定剧本 "
                    f"{result.data['script_id']}。"
                )
            return "用法：妈妈故事 剧本 状态 [story_id]｜妈妈故事 剧本 绑定 <script_id> [story_id]"

        if action in {"切换", "switch", "use", "选择"}:
            if not args:
                return "用法：妈妈故事 切换 <story_id>"
            workspace = await self._workspace_for(unified_msg_origin)
            result = await self._router.switch_story(workspace, args[0])  # type: ignore[union-attr]
            return self._error(result) if not result.ok else f"妈妈的故事：已切换到 {args[0]}。"

        if action in {"当前", "current"}:
            active = await self._active_for(unified_msg_origin)
            if isinstance(active, OperationResult):
                return self._error(active)
            result = await self._service.current_meta(active)  # type: ignore[union-attr]
            if not result.ok:
                return self._error(result)
            story = result.data["story"]
            return f"妈妈的故事：当前 {story['story_id']}｜{story['title']}｜{story['status']}"

        if action in {"重命名", "rename"}:
            title = " ".join(args).strip()
            if not title:
                return "用法：妈妈故事 重命名 <新标题>"
            active = await self._active_for(unified_msg_origin)
            if isinstance(active, OperationResult):
                return self._error(active)
            result = await self._service.rename_story(active, title)  # type: ignore[union-attr]
            return self._error(result) if not result.ok else "妈妈的故事：已重命名当前故事。"

        if action in {"归档", "archive"}:
            active = await self._active_for(unified_msg_origin)
            if isinstance(active, OperationResult):
                return self._error(active)
            result = await self._service.archive_story(active)  # type: ignore[union-attr]
            if not result.ok:
                return self._error(result)
            # Archive is a story-lock operation; unbinding is the separate
            # session-lock phase so an archived story cannot stay active.
            assert self._router is not None
            unbound = await self._router.clear_active_binding(unified_msg_origin, active)
            if not unbound.ok:
                return self._error(unbound)
            return "妈妈的故事：已归档当前故事并解除活动绑定，数据未删除。"

        if action in {"恢复归档", "restore_archive", "恢复已归档"}:
            return await self._restore_archive_text(unified_msg_origin, list(args))

        if action in {"快照", "snapshot"}:
            return await self._handle_snapshot_command(unified_msg_origin, list(args))

        return "妈妈的故事：未知操作。\n" + await self._help()

    async def _scope_for_story(
        self,
        unified_msg_origin: str,
        story_id: str | None = None,
    ) -> ExecutionContext | OperationResult:
        assert self._router is not None
        workspace = await self._workspace_for(unified_msg_origin)
        if story_id:
            try:
                return self._router.context_for_story(workspace, story_id)
            except ValueError as exc:
                return OperationResult(
                    OperationStatus.INVALID_ARGUMENT,
                    "INVALID_STORY_ID",
                    str(exc),
                )
        return await self._active_for(unified_msg_origin)

    async def _handle_snapshot_command(self, unified_msg_origin: str, args: list[str]) -> str:
        assert self._service is not None
        sub = args[0].lower() if args else "列表"
        rest = args[1:]
        try:
            if sub in {"创建", "create", "新建"}:
                active = await self._active_for(unified_msg_origin)
                if isinstance(active, OperationResult):
                    return self._error(active)
                label = " ".join(rest).strip()
                result = await self._service.create_snapshot(active, label)
                if not result.ok:
                    return self._error(result)
                return (
                    f"妈妈的故事：已创建快照 {result.data.get('snapshot_id')}"
                    f"｜来源 generation {result.data.get('source_generation')}"
                    f"｜文件 {len(result.data.get('files') or {})} 个。"
                )

            if sub in {"列表", "list"}:
                scope = await self._scope_for_story(
                    unified_msg_origin,
                    rest[0] if rest else None,
                )
                if isinstance(scope, OperationResult):
                    return self._error(scope)
                result = await self._service.list_snapshots(scope)
                if not result.ok:
                    return self._error(result)
                snapshots = result.data.get("snapshots", [])
                if not snapshots:
                    return f"妈妈的故事：故事 {scope.story_id} 没有快照。"
                lines = [f"妈妈的故事 · 快照列表 {scope.story_id}"]
                for item in snapshots:
                    state = "可用" if item.get("available") else f"不可用：{item.get('error', '')}"
                    lines.append(
                        f"- {item['snapshot_id']}｜{item.get('label') or '无标签'}"
                        f"｜{item.get('created_at') or '未知时间'}｜{state}"
                    )
                return "\n".join(lines)

            if sub in {"校验", "validate", "检查"}:
                if not rest:
                    return "用法：妈妈故事 快照 校验 <snapshot_id> [story_id]"
                snapshot_id = rest[0]
                scope = await self._scope_for_story(
                    unified_msg_origin,
                    rest[1] if len(rest) > 1 else None,
                )
                if isinstance(scope, OperationResult):
                    return self._error(scope)
                result = await self._service.validate_snapshot(scope, snapshot_id)
                if not result.ok:
                    return self._error(result)
                manifest = result.data["manifest"]
                return (
                    f"妈妈的故事：快照 {snapshot_id} 校验通过"
                    f"｜story {manifest['story_id']}"
                    f"｜来源 generation {manifest['source_generation']}"
                    f"｜schema {manifest['schema_version']}。"
                )

            if sub in {"恢复", "restore", "回滚"}:
                if not rest:
                    return "用法：妈妈故事 快照 恢复 <snapshot_id> [确认]"
                snapshot_id = rest[0]
                confirmed = len(rest) > 1 and rest[1].lower() in {"确认", "confirm", "yes", "是"}
                active = await self._active_for(unified_msg_origin)
                if isinstance(active, OperationResult):
                    return self._error(active)
                checked = await self._service.validate_snapshot(active, snapshot_id)
                if not checked.ok:
                    return self._error(checked)
                if not confirmed:
                    manifest = checked.data["manifest"]
                    return (
                        "妈妈的故事 · 危险操作确认\n"
                        f"将从快照 {snapshot_id}（{manifest.get('label') or '无标签'}）"
                        f"恢复故事 {active.story_id}。\n"
                        "恢复会创建新的 generation 并原子切换 active.json；旧 generation 和快照保留。\n"
                        f"如确认，请发送：妈妈故事 快照 恢复 {snapshot_id} 确认"
                    )
                result = await self._service.restore_snapshot(
                    active,
                    snapshot_id,
                    confirmed=True,
                )
                if not result.ok:
                    return self._error(result)
                return (
                    f"妈妈的故事：已从快照 {snapshot_id} 恢复"
                    f"，新 generation {result.data.get('restored_generation')}"
                    f"，旧 generation {result.data.get('previous_generation')} 已保留。"
                )

            return "妈妈的故事：未知快照操作。\n" + await self._help()
        except StoreError as exc:
            return self._error(
                OperationResult(
                    exc.status or OperationStatus.FAILED,
                    exc.code,
                    exc.message,
                )
            )

    async def _restore_archive_text(self, unified_msg_origin: str, args: list[str]) -> str:
        assert self._service is not None and self._router is not None
        if not args:
            return "用法：妈妈故事 恢复归档 <story_id> [确认]"
        story_id = args[0]
        confirmed = len(args) > 1 and args[1].lower() in {"确认", "confirm", "yes", "是"}
        workspace = await self._workspace_for(unified_msg_origin)
        viewed = await self._service.view_story(workspace, story_id)
        if not viewed.ok:
            return self._error(viewed)
        meta = viewed.data["view"].meta
        if meta.status.value != "ARCHIVED":
            return f"妈妈的故事：故事 {story_id} 不是归档状态，无需恢复。"
        if not confirmed:
            return (
                "妈妈的故事 · 危险操作确认\n"
                f"将把归档故事 {story_id}（{meta.title}）恢复为 ACTIVE。\n"
                "只修改状态，不改变 story_id，不复制历史。\n"
                f"如确认，请发送：妈妈故事 恢复归档 {story_id} 确认"
            )
        result = await self._service.restore_archived_story(
            workspace,
            story_id=story_id,
        )
        if not result.ok:
            return self._error(result)
        return f"妈妈的故事：归档故事 {story_id} 已恢复为 ACTIVE，未自动切换。"

    async def _handle_test_command(self, unified_msg_origin: str, args: list[str]) -> str:
        """Stage 3 TEST-mode command surface; always uses TEST workspace."""
        sub = args[0].lower() if args else "状态"
        rest = args[1:]
        try:
            if sub in {"开启", "on", "open"}:
                assert self._router is not None
                result = await self._router.open_test(unified_msg_origin)
                if not result.ok:
                    return self._error(result)
                return f"妈妈的故事：已开启测试模式，当前测试故事 {result.data.get('story_id')}。"

            if sub in {"关闭", "off", "close"}:
                assert self._router is not None
                result = await self._router.close_test(unified_msg_origin)
                if not result.ok:
                    return self._error(result)
                story_id = result.data.get("test_story_id") or "无"
                return f"妈妈的故事：已关闭测试模式，测试故事 {story_id} 与其历史已保留。"

            if sub in {"新建", "new"}:
                title = " ".join(rest).strip()
                if not title:
                    return "用法：妈妈故事 测试 新建 <标题>"
                assert self._router is not None
                result = await self._router.new_test(unified_msg_origin, title)
                if not result.ok:
                    return self._error(result)
                return (
                    f"妈妈的故事：已创建并切换到测试故事 {result.data.get('story_id')}"
                    f"（标题：{title}）。原测试故事保留。"
                )

            if sub in {"列表", "list"}:
                return await self._test_list_text(unified_msg_origin)

            if sub in {"查看", "view", "info"}:
                return await self._test_view_text(unified_msg_origin, rest[0] if rest else None)

            if sub in {"切换", "switch", "use", "选择"}:
                if not rest:
                    return "用法：妈妈故事 测试 切换 <story_id>"
                assert self._router is not None
                workspace = await self._router.workspace_for(unified_msg_origin, mode=Mode.TEST)
                result = await self._router.switch_story(workspace, rest[0])
                if not result.ok:
                    return self._error(result)
                return f"妈妈的故事：已切换到测试故事 {rest[0]}。"

            if sub in {"当前", "current"}:
                return await self._test_current_text(unified_msg_origin)

            if sub in {"状态", "status"}:
                return await self._test_status_text(unified_msg_origin)

            if sub in {"清理", "clean"}:
                return await self._test_clean_text(unified_msg_origin, rest)

            return "妈妈的故事：未知测试操作。\n" + await self._help()
        except StoreError as exc:
            return self._error(
                OperationResult(
                    exc.status or OperationStatus.FAILED,
                    exc.code,
                    exc.message,
                )
            )

    async def _test_list_text(self, unified_msg_origin: str) -> str:
        assert self._router is not None and self._service is not None
        workspace = await self._router.workspace_for(unified_msg_origin, mode=Mode.TEST)
        result = await self._service.list_stories(workspace)
        if not result.ok:
            return self._error(result)
        stories = result.data.get("stories", [])
        binding = await self._router.get_binding(unified_msg_origin)
        active_id = binding.test_story_id if binding.mode == Mode.TEST else None
        if not stories:
            return "妈妈的故事：当前测试工作区没有测试故事。"
        lines = ["妈妈的故事 · 测试故事列表"]
        for item in stories:
            marker = "*" if item["story_id"] == active_id else "-"
            lines.append(
                f"{marker} {item['story_id']}｜{item['title']}｜{item['status']}｜{item['turn_count']} 回合"
            )
        errors = result.data.get("errors") or []
        if errors:
            lines.append(f"（另有 {len(errors)} 个测试故事不可读，已隔离）")
        return "\n".join(lines)

    async def _test_view_text(self, unified_msg_origin: str, story_id: str | None) -> str:
        assert self._router is not None and self._service is not None
        binding = await self._router.get_binding(unified_msg_origin)
        target = story_id
        if not target:
            if binding.mode != Mode.TEST or not binding.test_story_id:
                return "妈妈的故事：当前没有活动的测试故事。"
            target = binding.test_story_id
        workspace = await self._router.workspace_for(unified_msg_origin, mode=Mode.TEST)
        result = await self._service.view_story(workspace, target)
        if not result.ok:
            return self._error(result)
        view = result.data["view"]
        meta = view.meta
        return (
            f"妈妈的故事 · 测试故事 {meta.story_id}\n"
            f"标题：{meta.title}\n"
            f"状态：{meta.status.value}\n"
            f"回合数：{meta.turn_count}\n"
            f"generation：{view.generation}\n"
            f"revision：{view.revision}"
        )

    async def _test_current_text(self, unified_msg_origin: str) -> str:
        assert self._router is not None
        binding = await self._router.get_binding(unified_msg_origin)
        if binding.mode != Mode.TEST or not binding.test_story_id:
            return (
                "妈妈的故事：当前不在测试模式。"
                f"上次测试故事：{binding.test_story_id or '无'}；"
                f"测试工作区状态：{binding.test_workspace_state.value}"
            )
        return (
            f"妈妈的故事：当前测试故事 {binding.test_story_id}｜"
            f"测试工作区版本 {binding.test_workspace_version}｜"
            f"测试工作区状态 {binding.test_workspace_state.value}"
        )

    async def _test_status_text(self, unified_msg_origin: str) -> str:
        assert self._router is not None
        binding = await self._router.get_binding(unified_msg_origin)
        return (
            "妈妈的故事 · 测试工作区状态\n"
            f"模式：{binding.mode.value}\n"
            f"正式故事：{binding.prod_story_id or '未选择'}\n"
            f"测试故事：{binding.test_story_id or '未选择'}\n"
            f"测试工作区版本：{binding.test_workspace_version}\n"
            f"测试工作区状态：{binding.test_workspace_state.value}\n"
            f"最后错误：{binding.last_error or '无'}"
        )

    async def _test_clean_text(self, unified_msg_origin: str, args: list[str]) -> str:
        assert self._router is not None
        binding = await self._router.get_binding(unified_msg_origin)
        if binding.test_workspace_state.value == "CLEANING":
            return self._error(
                OperationResult(
                    OperationStatus.TEST_CLEANING,
                    "TEST_CLEANING",
                    "测试工作区正在清理，请稍后重试",
                )
            )
        confirmed = bool(args and args[0].lower() in {"确认", "confirm", "yes", "是"})
        if not confirmed:
            # This call is only a read-only contract check.  It must not
            # delete, unbind or increment test_workspace_version.
            await self._router.clean_test(unified_msg_origin, confirmed=False)
            return (
                "妈妈的故事 · 危险操作确认\n"
                "将清理当前会话的整个 TEST 工作区，包括全部测试故事；"
                "不影响正式故事和其他会话。\n"
                "如确认，请发送：妈妈故事 测试 清理 确认"
            )
        result = await self._router.clean_test(unified_msg_origin, confirmed=True)
        if not result.ok:
            return self._error(result)
        version = result.data.get("version")
        purged = await self._router.purge_deleting(unified_msg_origin, version=version)
        if not purged.ok:
            return self._error(purged)
        return f"妈妈的故事：测试工作区已清理，版本 {version}，当前为 PROD。"

    async def _status_data(self, unified_msg_origin: str) -> dict[str, Any]:
        assert self._router is not None
        binding = await self._router.get_binding(unified_msg_origin)
        prod_state = "NO_ACTIVE_STORY"
        if binding.prod_story_id:
            prod_state = self._router.prod_binding_state(binding.session_hash, binding.prod_story_id)
        return {
            "mode": binding.mode.value,
            "prod_story_id": binding.prod_story_id,
            "prod_state": prod_state,
            "test_story_id": binding.test_story_id,
            "test_workspace_version": binding.test_workspace_version,
            "test_workspace_state": binding.test_workspace_state.value,
            "last_error": binding.last_error,
            "data_root": str(self._layout.data_root) if self._layout else None,
            "growth": self.get_status().get("growth") or {},
        }

    def _status_text(self, data: dict[str, Any]) -> str:
        return (
            "妈妈的故事 · 阶段 4（阶段 1 基线）状态\n"
            f"模式：{data['mode']}\n"
            f"正式故事：{data['prod_story_id'] or '未选择'}\n"
            f"正式数据状态：{data.get('prod_state') or 'NO_ACTIVE_STORY'}\n"
            f"测试故事：{data['test_story_id'] or '未选择'}\n"
            f"测试工作区版本：{data['test_workspace_version']}\n"
            f"测试工作区状态：{data['test_workspace_state']}\n"
            f"最后错误：{data.get('last_error') or '无'}\n"
            f"外部记忆：disabled（未启用写入）\n"
            f"成长功能：{'开启' if (data.get('growth') or {}).get('enabled') else '关闭'}\n"
            f"数据根：{data['data_root']}"
        )

    async def _help(self) -> str:
        return (
            "妈妈的故事 · 基础命令\n"
            "妈妈故事 列表\n"
            "妈妈故事 创建 <标题> [--script <script_id>]\n"
            "妈妈故事 创建并切换 <标题> [--script <script_id>]\n"
            "妈妈故事 查看 [story_id]\n"
            "妈妈故事 剧本 状态 [story_id]\n"
            "妈妈故事 剧本 绑定 <script_id> [story_id]\n"
            "妈妈故事 切换 <story_id>\n"
            "妈妈故事 当前\n"
            "妈妈故事 重命名 <新标题>\n"
            "妈妈故事 归档\n"
            "妈妈故事 恢复归档 <story_id> [确认]\n"
            "\n"
            "妈妈的故事 · 快照命令\n"
            "妈妈故事 快照 创建 [标签]\n"
            "妈妈故事 快照 列表 [story_id]\n"
            "妈妈故事 快照 校验 <snapshot_id> [story_id]\n"
            "妈妈故事 快照 恢复 <snapshot_id>        （只显示警告）\n"
            "妈妈故事 快照 恢复 <snapshot_id> 确认   （二次确认后执行）\n"
            "\n"
            "苏知晚 · 成长命令\n"
            "/成长 审批 开｜关｜状态\n"
            "/成长 同意 [G03]｜拒绝 [G03]｜撤回 G03\n"
            "/成长 待批｜列表｜详情 G03｜反思\n"
            "/成长 通知 重发 <编号> [确认]"
        )

    def _error(self, result: OperationResult) -> str:
        if result.code == "LEGACY_PENDING":
            return "妈妈的故事：旧数据待确认归属，已拒绝访问。不会迁移、认领或删除旧数据。"
        mapping = {
            OperationStatus.NOT_FOUND: "未找到",
            OperationStatus.INVALID_ARGUMENT: "参数不正确",
            OperationStatus.CONFLICT: "冲突",
            OperationStatus.PENDING: "待完成",
            OperationStatus.STALE_TURN: "回合已失效",
            OperationStatus.STORY_NOT_WRITABLE: "故事不可写",
            OperationStatus.STALE_WORKSPACE: "工作区已失效",
            OperationStatus.REPAIR_REQUIRED: "数据需要修复",
            OperationStatus.TEST_CLEANING: "测试工作区正在清理",
        }
        prefix = mapping.get(result.status, "操作失败")
        message = result.message or result.code or result.status.value
        return f"妈妈的故事：{prefix}。{message}"

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("妈妈故事", alias={"mama_story"})
    async def mama_story(self, event: AstrMessageEvent, action: str = "", target: str = ""):
        """阶段 1 基础故事管理命令。"""
        if not self._command_enabled:
            yield event.plain_result("妈妈的故事：故事命令已在配置中关闭。")
            return
        reply = await self.handle_command(
            str(getattr(event, "unified_msg_origin", "") or ""),
            str(getattr(event, "message_str", "") or ""),
        )
        yield event.plain_result(reply)

    @filter.command("成长", alias={"growth"})
    async def growth_command(self, event: AstrMessageEvent):
        """P1-A growth commands; authorization is enforced inside GrowthService."""
        if self._growth is None:
            yield event.plain_result("成长功能未初始化。")
            return
        try:
            reply = await self._growth.handle_command(
                event, str(getattr(event, "message_str", "") or "")
            )
        except Exception:
            self.logger.exception("Mama Story growth command failed")
            reply = "成长功能：操作失败，已记录错误。"
        yield event.plain_result(reply)

    @filter.command("篇幅", alias={"length"})
    async def length_mode_command(self, event: AstrMessageEvent):
        """切换当前会话的回复篇幅模式：短（150字）/ 长（300字）/ 自动。"""
        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
        if not umo or self._is_blocked_umo(umo):
            yield event.plain_result("当前会话不支持切换篇幅模式。")
            return
        raw = str(getattr(event, "message_str", "") or "").strip()
        parts = raw.split()
        arg = parts[1].strip().lower() if len(parts) > 1 else ""
        if arg in {"短", "short", "150"}:
            self._length_mode_overrides[umo] = "short"
            yield event.plain_result("已切换为【日常短篇】：固定 150 字以内。")
        elif arg in {"长", "long", "300"}:
            self._length_mode_overrides[umo] = "long"
            yield event.plain_result("已切换为【节点戏长篇】：放开至 300 字以内。")
        elif arg in {"自动", "auto", "默认", "reset"}:
            self._length_mode_overrides.pop(umo, None)
            yield event.plain_result("已恢复【自动切换】：平时 150 字，遇到关键节点戏自动放开到 300 字。")
        else:
            cur = self._length_mode_overrides.get(umo, "auto")
            label = {"short": "日常短篇（150 字）", "long": "节点戏长篇（300 字）", "auto": "自动（平时 150 / 节点 300）"}[cur]
            yield event.plain_result(f"当前篇幅模式：{label}。\n用法：/篇幅 短 | 长 | 自动")

    @filter.command("戏外", alias={"ooc"})
    async def ooc_chat_command(self, event: AstrMessageEvent):
        """轻量戏外吐槽通道：单次无状态调用，不写记忆、不进故事历史、不影响前缀缓存。"""
        if self._require_ready() is not None:
            yield event.plain_result("妈妈的故事尚未就绪，暂时无法戏外聊天。")
            return
        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
        if not umo or self._is_blocked_umo(umo):
            yield event.plain_result("当前会话不支持戏外通道。")
            return
        raw = str(getattr(event, "message_str", "") or "").strip()
        parts = raw.split(None, 1)
        user_msg = parts[1].strip() if len(parts) > 1 else ""
        if not user_msg:
            yield event.plain_result("用法：/戏外 你想说的话（例如：/戏外 妈妈你刚才那段也太凶了吧，我怕得要死！）")
            return
        provider = await self.context.get_using_provider_async()
        if provider is None:
            yield event.plain_result("戏外通道：当前没有可用的大模型 Provider。")
            return
        # Read-only context snapshot: persona + active story summary/recent turns
        persona_excerpt = ""
        if self._growth is not None and getattr(self._growth, "memory", None) is not None:
            try:
                active = self._growth.memory.get_active_script_id()
                if active:
                    res = self._growth.memory.get_script(active)
                    if isinstance(res, dict) and res.get("code") == "OK":
                        data = res.get("data") or {}
                        persona_excerpt = str(data.get("persona_source") or "")[:1200]
            except Exception as exc:
                self.logger.warning("OOC load persona failed: %s", exc)
                persona_excerpt = ""
        story_excerpt = ""
        if self._router is not None and self._service is not None:
            try:
                scope = await self._router.resolve(umo, request_id="ooc_" + uuid.uuid4().hex[:8], event_id="ooc")
                if not isinstance(scope, OperationResult):
                    viewed = await self._service.view_story(scope)
                    if viewed.ok:
                        view = viewed.data["view"]
                        state_obj = getattr(view, "state", None)
                        summary_obj = getattr(state_obj, "summary", None) or {}
                        summary = (
                            str(summary_obj.get("text") or "").strip()[:600]
                            if isinstance(summary_obj, dict)
                            else str(summary_obj or "").strip()[:600]
                        )
                        raw_turns = getattr(state_obj, "recent_turns", None) or []
                        recent_lines = []
                        # 只取最近 3 轮（最多 6 条消息）；recent_turns 的标准结构是
                        # {"role": "user"|"assistant", "text": "..."}，同时兼容旧字段。
                        for rec in raw_turns[-6:]:
                            if isinstance(rec, dict):
                                role = str(rec.get("role") or "").strip().lower()
                                text = str(rec.get("text") or "").strip()
                                if role in {"user", "assistant"} and text:
                                    if role == "user":
                                        recent_lines.append(f"伽伽：{text[:120]}")
                                    else:
                                        recent_lines.append(f"苏知晚：{text[:160]}")
                                    continue
                                u_txt = str(rec.get("user_text") or rec.get("user") or "").strip()
                                a_txt = str(rec.get("assistant_text") or rec.get("assistant") or "").strip()
                            else:
                                u_txt = str(getattr(rec, "user_text", "") or "").strip()
                                a_txt = str(getattr(rec, "assistant_text", "") or "").strip()
                            if u_txt:
                                recent_lines.append(f"伽伽：{u_txt[:120]}")
                            if a_txt:
                                recent_lines.append(f"苏知晚：{a_txt[:160]}")
                        bits = []
                        if summary:
                            bits.append(f"【剧情摘要】{summary}")
                        if recent_lines:
                            bits.append("【刚才的戏】\n" + "\n".join(recent_lines))
                        story_excerpt = "\n".join(bits)
            except Exception as exc:
                self.logger.warning("OOC load story failed: %s", exc)
                story_excerpt = ""
        sys_prompt = (
            "你现在处于【戏外 / 对戏休息区】模式，不是在剧情里的别墅现场。\n"
            "你清楚自己正在和玩家一起演绎《苏知晚与潘海伽》的故事。\n"
            "- 戏外的你保留苏知晚说话利落、嘴硬克制但其实很护着对方的小脾气，但态度明显轻松自然，可以陪玩家复盘刚才那段戏、接住吐槽、开点小玩笑。\n"
            "- 戏外聊天不会影响戏内剧情，不要把这轮当成角色在家里违纪或继续罚人。\n"
            "- 直接自然回话，不需要强行套用长篇动作括号；简短 2～4 句就够了。"
        )
        if persona_excerpt:
            sys_prompt += f"\n\n【苏知晚人设参考】\n{persona_excerpt}"
        if story_excerpt:
            sys_prompt += f"\n\n【戏内刚才发生了什么（仅供吐槽讨论）】\n{story_excerpt}"
        try:
            resp = await provider.text_chat(prompt=user_msg, system_prompt=sys_prompt)
            reply = str(getattr(resp, "completion_text", "") or "").strip()
            if not reply:
                reply = "（戏外）……行吧，没接上话，你再说一遍。"
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("OOC chat failed: %s", exc)
            reply = f"戏外通道调用失败：{exc}"
        yield event.plain_result(f"【戏外】{reply}")


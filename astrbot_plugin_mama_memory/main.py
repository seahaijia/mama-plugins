"""astrbot_plugin_mama_memory

苏知晚专属人格、设定、语义检索与长期生活记忆系统。
独立运行，不依赖 LivingMemory / Tavern / 外部向量数据库。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import LLMResponse, ProviderRequest
from astrbot.api.star import Context, Star, StarTools

try:
    from astrbot.core.agent.message import TextPart as _AstrTextPart
except ImportError:
    try:
        from astrbot.api.agents import TextPart as _AstrTextPart
    except ImportError:
        _AstrTextPart = None

from .core.backup import BackupManager
from .core.caller_boundary import CallerBoundary, caller_module
from .core.candidate import CandidateStore
from .core.constants import (
    CORE_BEGIN,
    CORE_END,
    MEM_BEGIN,
    MEM_END,
    PLUGIN_NAME,
)
from .core.db import Database
from .core.embedding import OllamaEmbedder
from .core.extractor import ExtractionContext, Extractor
from .core.identity import (
    IdentityError,
    Principal,
    ROLE_TEST,
    can_read_legacy,
    resolve_principal,
)
from .core.injector import Injector, strip_previous_blocks
from .core.event_confirm import EventConfirmService
from .core.memory import MemoryStore
from .core.page_api import PageAPI
from .core.paths import ensure_layout, resolve_data_dir
from .core.persona import PersonaStore
from .core.proposal import ProposalService
from .core.retrieval import Retriever
from .core.script_store import ScriptStore
from .core.service import MemoryService
from .core.setting_index import SettingIndex
from .core.settings import Settings
from .core.textutil import now_iso
from .core.unlock import UnlockService


class SuzhiwanMemoryPlugin(Star):
    """苏知晚专属人格与长期记忆系统。"""

    _instance: "SuzhiwanMemoryPlugin | None" = None
    # v1.2.5：等待回复后复核的事件候选最多保留条数，防止无回复请求导致字典无限增长。
    _PENDING_EVENT_CHECKS_MAX = 32

    def __init__(self, context: Context, config: dict | None = None) -> None:
        super().__init__(context, config)
        self.config = config or {}
        self.data_dir: Path | None = None
        self.db: Database | None = None
        self.settings: Settings | None = None
        self.embedder: OllamaEmbedder | None = None
        self.persona_store: PersonaStore | None = None
        self.script_store: ScriptStore | None = None
        self.memory_store: MemoryStore | None = None
        self.retriever: Retriever | None = None
        self.setting_index: SettingIndex | None = None
        self.unlock_service: UnlockService | None = None
        self.injector: Injector | None = None
        self.extractor: Extractor | None = None
        self.backup: BackupManager | None = None
        self.page_api: PageAPI | None = None
        self._maintenance_task: asyncio.Task | None = None
        self._health_task: asyncio.Task | None = None
        self._setting_task: asyncio.Task | None = None
        self._unlock_task: asyncio.Task | None = None
        self._unlock_draining = False
        self._bg_tasks: set[asyncio.Task] = set()
        self._pending_event_checks: dict[str, list[dict[str, Any]]] = {}
        self.event_confirm: EventConfirmService | None = None
        self._initialized = False
        # ---------- P1-0 ----------
        self.started_at = now_iso()
        self.boundary: CallerBoundary | None = None
        self.proposal_service: ProposalService | None = None
        self.candidate_store: CandidateStore | None = None
        self.service: MemoryService | None = None
        self._identity_warned = False

    # ---------- 生命周期 ----------
    async def initialize(self) -> None:
        try:
            self.data_dir = resolve_data_dir(
                lambda: StarTools.get_data_dir(PLUGIN_NAME)
            )
            ensure_layout(self.data_dir)
            self.db = Database(self.data_dir / "memory.db")
            self.settings = Settings(self.data_dir, self.config)
            self.embedder = OllamaEmbedder(self.settings)
            self.persona_store = PersonaStore(
                self.db, self.data_dir, Path(__file__).parent / "assets"
            )
            self.persona_store.ensure_seeded()
            # MAMA-MEMORY-DEV-01：正式剧本独立存储，不触碰四份内置人设文档。
            self.script_store = ScriptStore(self.db)
            self.memory_store = MemoryStore(self.db, self.settings, self.embedder)
            self.memory_store.script_id_getter = self._active_script_id
            self.retriever = Retriever(self.db, self.settings, self.embedder)
            self.retriever.bind_version(lambda: self.memory_store.version if self.memory_store else 0)
            self.setting_index = SettingIndex(self.db, self.settings, self.embedder)
            self.unlock_service = UnlockService(
                self.db,
                self.settings,
                self.setting_index,
                self._get_extraction_provider,
                self.data_dir,
            )
            self.injector = Injector(
                self.db,
                self.settings,
                self.persona_store,
                self.memory_store,
                self.retriever,
                setting_index=self.setting_index,
            )
            self.extractor = Extractor(
                self.db,
                self.settings,
                self.memory_store,
                self.retriever,
                self._get_extraction_provider,
            )
            # v1.2.4：回复后复核本轮注入的候选事件是否实际发生（fail-closed）。
            self.event_confirm = EventConfirmService(
                self._get_bg_provider,
                timeout=float(self.settings.get("extraction_timeout") or 30),
            )
            # v0.3.7（DEF-5）：缓存失效职责注入到恢复接口本身，
            # 使 backup.restore() 直调也安全；PageAPI 仅保留防御性处理。
            self.backup = BackupManager(
                self.data_dir,
                self.db,
                cache_invalidator=self.invalidate_setting_caches,
            )
            self.page_api = PageAPI(self)
            self._recent_diary_lines: list[str] = []
            self._diary_turn_counter: int = 0
            # ---------- P1-0：调用边界 / 提案 / 候选 / 服务 ----------
            self.boundary = CallerBoundary(
                allowlist=self._service_allowlist(),
                audit=self._audit_service_denied,
            )
            self.proposal_service = ProposalService(self.db, self.persona_store)
            self.candidate_store = CandidateStore(self.db)
            self.service = MemoryService(self, handle="")
            SuzhiwanMemoryPlugin._instance = self
            self.page_api.register_routes(self.context)
            await self.extractor.start()
            self._maintenance_task = asyncio.create_task(self._maintenance_loop())
            self._initialized = True
            logger.info(
                "[SZW] 插件已加载：data=%s, embedding=%s/%s",
                self.data_dir,
                self.settings.get("embedding_url"),
                self.settings.get("embedding_model"),
            )
            # 连接检查放到后台，Ollama 挂掉时不拖慢 AstrBot 启动。
            self._health_task = asyncio.create_task(self._log_embedding_health())
            # 设定索引增量同步同样放后台：绝不阻塞启动，也不每轮重算。
            self._setting_task = asyncio.create_task(self._bootstrap_setting_index())
            self._unlock_task = asyncio.create_task(self._bootstrap_plot_unlock())
        except Exception as exc:  # noqa: BLE001
            logger.exception("[SZW] 插件初始化失败：%s", exc)
            # 初始化失败不抛出，避免影响 AstrBot 其他插件；钩子会做最小人格兜底。

    @classmethod
    def get_service(cls) -> "MemoryService | None":
        """服务发现入口：自己读调用栈，不接受调用方自报。

        返回 MemoryService 或 None（来源不在 allowlist / 未初始化 / 已关闭）。
        只阻断"直接调用"，不声称阻断借道调用与内存窃取。
        """
        instance = cls._instance
        if instance is None or not instance._initialized or instance.service is None:
            return None
        caller = caller_module(2)
        return instance.service.issue(caller)

    def _service_allowlist(self) -> tuple[str, ...]:
        raw = ""
        try:
            raw = self.settings.service_client_modules if self.settings else ""
        except Exception:  # noqa: BLE001
            raw = ""
        items = tuple(
            part.strip()
            for part in str(raw or "").replace("，", ",").split(",")
            if part.strip()
        )
        return items or ("astrbot_plugin_mama_story",)

    def _audit_service_denied(
        self, action: str, reason: str, detail: dict[str, Any]
    ) -> None:
        if self.db is None:
            return
        try:
            self.db.append_audit(
                action=action,
                target="get_service",
                outcome="rejected",
                code="DENIED",
                reason_code=reason,
                detail={"reason": reason, "caller_module": detail.get("caller_module", "")},
            )
        except Exception:  # noqa: BLE001
            pass

    def _principal_for_event(self, event: AstrMessageEvent) -> tuple[Principal | None, bool]:
        """返回 (principal, blocked)。

        身份配置缺失、不完整、读取异常或解析失败一律 blocked=True。
        不再保留“未配置时沿用旧 owner_ids 注入”的兼容放行路径。
        """
        if self.settings is None:
            return None, True
        try:
            configured = bool(self.settings.identity_configured)
        except Exception:  # noqa: BLE001
            logger.exception("[SZW] 身份配置读取失败，拒绝全部消息入口")
            return None, True
        if not configured:
            if not self._identity_warned:
                self._identity_warned = True
                logger.error(
                    "[SZW] 身份配置缺失或不完整（prod_platform_ids/test_platform_ids/"
                    "persona_owner_ids），已拒绝记忆注入与写入"
                )
            return None, True
        try:
            from .core.identity import get_active_event

            if getattr(event, "_execution_active", True) is not True:
                logger.warning("[SZW] 事件已结束，拒绝记忆注入/写入")
                return None, True
            active = get_active_event()
            if active is not None and active is not event:
                logger.warning("[SZW] 传入事件与当前活跃事件不一致，拒绝")
                return None, True
            principal = resolve_principal(
                str(event.unified_msg_origin or ""),
                prod_platform_ids=self.settings.prod_platform_ids,
                test_platform_ids=self.settings.test_platform_ids,
                persona_owner_ids=self.settings.persona_owner_ids,
                tenant_self_ids=self.settings.tenant_self_ids,
                event=event,
            )
        except IdentityError as exc:
            logger.warning(
                "[SZW] 身份校验拒绝：%s/%s", exc.code, exc.reason_code
            )
            return None, True
        except Exception:  # noqa: BLE001
            logger.exception("[SZW] 身份解析异常，按拒绝处理")
            return None, True
        return principal, False

    async def _log_embedding_health(self) -> None:
        try:
            health = await self.embedder.health() if self.embedder else {}
            if health.get("ok"):
                logger.info(
                    "[SZW] Ollama BGE-M3 连接正常，维度 %s，耗时 %sms",
                    health.get("dim"),
                    health.get("latency_ms"),
                )
            else:
                logger.warning(
                    "[SZW] Ollama BGE-M3 暂不可用：%s；已有记忆会保留，检索将降级。",
                    health.get("message"),
                )
        except asyncio.CancelledError:
            return
        except Exception as exc:  # noqa: BLE001
            logger.warning("[SZW] Ollama 连接检查失败：%s", exc)

    def invalidate_setting_caches(self, reason: str = "") -> list[str]:
        """整库被替换后失效所有依赖旧快照的内存态缓存（v0.3.7 / DEF-1+DEF-5）。

        由 `BackupManager` 在恢复成功（数据库已重开、代际已提交）后回调，
        因此**底层恢复接口直调**也具备缓存安全行为，不再只依赖页面处理器。
        这里只动内存状态，不访问数据库、不加缓存锁之外的锁，避免与
        `db._lock → invalidate → _cache_lock` 形成锁序反转。
        """
        done: list[str] = []
        if self.setting_index is not None:
            self.setting_index.invalidate()
            done.append("setting_index")
        if self.memory_store is not None:
            self.memory_store.invalidate()
            done.append("memory_store")
        if self.retriever is not None:
            self.retriever.invalidate()
            done.append("retriever")
        logger.info("[SZW] 缓存已失效（%s）：%s", reason or "-", ",".join(done) or "-")
        return done

    async def _bootstrap_setting_index(self) -> None:
        """启动后台增量建索引；失败只记录，不影响对话。"""
        try:
            if self.setting_index is None:
                return
            if not self.settings.get("setting_index_enabled", True):
                return
            report = await self.setting_index.sync()
            logger.info(
                "[SZW] 设定索引同步完成：新建 %s，跳过 %s，失败 %s，清理 %s",
                report.get("indexed"),
                report.get("skipped"),
                report.get("failed"),
                report.get("removed"),
            )
        except asyncio.CancelledError:
            return
        except Exception as exc:  # noqa: BLE001
            logger.warning("[SZW] 设定索引同步失败（不影响对话）：%s", exc)

    async def _bootstrap_plot_unlock(self) -> None:
        """启动后恢复被中断的剧情解锁，并消费 inbox 里堆积的信号。"""
        try:
            if self.unlock_service is None:
                return
            report = await self.unlock_service.recover()
            results = await self.unlock_service.consume_inbox()
            if report.get("retried") or results:
                logger.info(
                    "[SZW] 剧情解锁启动恢复：中断 %s，重试 %s，inbox %s",
                    report.get("marked"),
                    report.get("retried"),
                    len(results),
                )
        except asyncio.CancelledError:
            return
        except Exception as exc:  # noqa: BLE001
            logger.warning("[SZW] 剧情解锁启动恢复失败（不影响对话）：%s", exc)

    async def _drain_plot_inbox(self) -> None:
        if self._unlock_draining or self.unlock_service is None:
            return
        self._unlock_draining = True
        try:
            await self.unlock_service.consume_inbox()
        except asyncio.CancelledError:
            return
        except Exception as exc:  # noqa: BLE001
            logger.warning("[SZW] 剧情解锁处理失败（不影响对话）：%s", exc)
        finally:
            self._unlock_draining = False

    async def terminate(self) -> None:
        self._initialized = False
        # P1-0：先让所有已签发句柄失效，避免关闭过程中仍有服务调用。
        if self.boundary is not None:
            self.boundary.close()
        self.service = None
        if SuzhiwanMemoryPlugin._instance is self:
            SuzhiwanMemoryPlugin._instance = None
        for task in list(self._bg_tasks):
            task.cancel()
        self._bg_tasks.clear()
        if self._unlock_task is not None:
            self._unlock_task.cancel()
            try:
                await self._unlock_task
            except (asyncio.CancelledError, Exception):
                pass
            self._unlock_task = None
        if self._setting_task is not None:
            self._setting_task.cancel()
            try:
                await self._setting_task
            except (asyncio.CancelledError, Exception):
                pass
            self._setting_task = None
        if self._health_task is not None:
            self._health_task.cancel()
            try:
                await self._health_task
            except (asyncio.CancelledError, Exception):
                pass
            self._health_task = None
        if self._maintenance_task is not None:
            self._maintenance_task.cancel()
            try:
                await self._maintenance_task
            except (asyncio.CancelledError, Exception):
                pass
            self._maintenance_task = None
        if self.extractor is not None:
            await self.extractor.stop()
            self.extractor = None
        if self.embedder is not None:
            await self.embedder.close()
            self.embedder = None
        if self.db is not None:
            self.db.close()
            self.db = None
        logger.info("[SZW] 插件已停止，数据保留在 %s", self.data_dir)

    # ---------- 每轮注入 ----------
    @staticmethod
    def _inject_temp_memory_part(req: ProviderRequest, memory_block: str) -> bool:
        if _AstrTextPart is None:
            logger.warning("[SZW] prefix_cache_mode 无法导入 TextPart，已回退旧模式注入完整记忆块。")
            return False
        parts = getattr(req, "extra_user_content_parts", None)
        if not isinstance(parts, list):
            logger.warning(
                "[SZW] ProviderRequest.extra_user_content_parts 不可用（type=%s），已回退旧模式注入完整记忆块。",
                type(parts).__name__,
            )
            return False
        try:
            part = _AstrTextPart(text=memory_block)
            if hasattr(part, "mark_as_temp"):
                part = part.mark_as_temp()
            elif hasattr(part, "_no_save"):
                part._no_save = True
            else:
                logger.warning(
                    "[SZW] TextPart 不支持 mark_as_temp/_no_save，已回退旧模式注入完整记忆块。"
                )
                return False
            # 只清理本插件上一次追加的临时块，保留系统/其他插件的 extra_user_content_parts，绝不碰 req.prompt。
            cleaned = [
                p for p in parts
                if not (isinstance(getattr(p, "text", None), str) and MEM_BEGIN in p.text)
            ]
            cleaned.append(part)
            req.extra_user_content_parts = cleaned
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[SZW] 临时记忆块注入异常（%s: %s），已回退旧模式注入完整记忆块。",
                type(exc).__name__,
                exc,
            )
            return False

    @filter.on_llm_request()
    async def on_llm_request(self, event: AstrMessageEvent, req: ProviderRequest) -> None:
        try:
            if not self._initialized:
                return
            principal, blocked = self._principal_for_event(event)
            if blocked:
                return
            tenant_key: str | None = None
            include_memory = True
            if principal is not None and principal.role == ROLE_TEST:
                # TEST 默认完全不读正式内容；显式开启后也只读四份固定人设。
                if not bool(self.settings.get("test_persona_read", False)):
                    return
                include_memory = False
            else:
                # 正式链路沿用既有 owner/persona 注入开关做二级过滤。
                if not self._should_handle(event, for_learning=False):
                    return
                if principal is not None:
                    tenant_key = principal.tenant
            assert self.injector is not None
            query = str(req.prompt or event.message_str or "").strip()
            if not query:
                return
            umo = event.unified_msg_origin
            persona_id = self._persona_id(event)
            # 剧情结束信号：每轮只枚举一次 inbox 目录；有积压才后台处理，
            # 绝不在这条链上做匹配，也不阻塞本轮对话。
            if self.unlock_service is not None and self.unlock_service.has_pending():
                task = asyncio.create_task(self._drain_plot_inbox())
                self._bg_tasks.add(task)
                task.add_done_callback(self._bg_tasks.discard)
            existing = str(req.system_prompt or "")
            result = await self.injector.build(
                query=query,
                umo=umo,
                persona_id=persona_id,
                existing_system_prompt=existing,
                tenant_key=tenant_key,
                include_memory=include_memory,
            )
            base = strip_previous_blocks(existing)
            use_cache_mode = bool(self.settings.get("prefix_cache_mode", True))
            if use_cache_mode and self._inject_temp_memory_part(req, result.memory_block):
                req.system_prompt = (base + "\n\n" + result.core_block).strip() if base else result.core_block
            else:
                req.system_prompt = (base + "\n\n" + result.text).strip() if base else result.text
            self._record_retrieval(event, query, persona_id, result)
            injected_events = [
                entry for entry in (result.event_items or []) if entry.get("injected")
            ]
            pending_key = self._pending_event_key(event)
            # v1.2.5：同会话旧请求残留直接清掉，整体超上限时丢弃最早的条目。
            self._prune_pending_event_checks(umo, keep_key=pending_key)
            if injected_events:
                self._pending_event_checks[pending_key] = injected_events
            else:
                self._pending_event_checks.pop(pending_key, None)
            if self.db is not None:
                self.db.upsert_session_state(umo, persona_id=persona_id)
        except Exception as exc:  # noqa: BLE001
            # 记忆系统失败绝不能阻断正常聊天；至少保证核心人格仍在。
            logger.warning("[SZW] 注入失败，使用最小人格兜底：%s", exc)
            try:
                fallback = self._fallback_core_block()
                base = strip_previous_blocks(str(getattr(req, "system_prompt", "") or ""))
                req.system_prompt = (base + "\n\n" + fallback).strip() if base else fallback
            except Exception:
                pass

    @filter.on_llm_response()
    async def on_llm_response(self, event: AstrMessageEvent, response: LLMResponse) -> None:
        try:
            if not self._initialized:
                return
            principal, blocked = self._principal_for_event(event)
            if blocked:
                return
            if principal is not None and principal.role == ROLE_TEST:
                # TEST 永不触发正式记忆提取/写入。
                return
            if not self._should_handle(event, for_learning=True):
                return
            assistant = str(getattr(response, "completion_text", "") or "").strip()
            user = str(event.message_str or "").strip()
            if not assistant or not user:
                return
            # v1.2.4：先取出本轮请求注入的候选事件；仅确认实际发生后才推进 triggered。
            pending_events = self._pending_event_checks.pop(
                self._pending_event_key(event), None
            )
            if pending_events:
                task = asyncio.create_task(
                    self._confirm_pending_events(
                        umo=event.unified_msg_origin,
                        user_message=user,
                        assistant_message=assistant,
                        pending=pending_events,
                    )
                )
                self._bg_tasks.add(task)
                task.add_done_callback(self._bg_tasks.discard)
            if self.extractor is None:
                return
            message_id = str(getattr(event.message_obj, "message_id", "") or now_iso())
            ctx = ExtractionContext(
                umo=event.unified_msg_origin,
                persona_id=self._persona_id(event),
                user_message=user,
                assistant_message=assistant,
                message_id=message_id,
                sender_id=str(event.get_sender_id() or ""),
                sender_name=str(event.get_sender_name() or ""),
                is_group=bool(event.get_group_id()),
                timestamp=now_iso(),
            )
            self.extractor.schedule(ctx)
            self._record_diary_turn(user, assistant, umo=str(getattr(event, "unified_msg_origin", "") or ""))
        except Exception as exc:  # noqa: BLE001
            logger.warning("[SZW] 记忆提取调度失败（不影响聊天）：%s", exc)


    @staticmethod
    def _pending_event_key(event: AstrMessageEvent) -> str:
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        msg_id = str(getattr(getattr(event, "message_obj", None), "message_id", "") or "")
        return f"{umo}:{msg_id or id(event)}"

    def _prune_pending_event_checks(self, umo: str, keep_key: str | None = None) -> None:
        """v1.2.5：清理未收到回复而残留在 _pending_event_checks 的旧条目。

        - 同一 umo 下只保留当前请求（keep_key）的一条，旧请求已被新请求取代；
        - 全局条目数超过 _PENDING_EVENT_CHECKS_MAX 时，按插入顺序丢弃最早的条目。
        """
        try:
            prefix = f"{umo}:"
            for key in list(self._pending_event_checks.keys()):
                if key != keep_key and key.startswith(prefix):
                    self._pending_event_checks.pop(key, None)
            overflow = len(self._pending_event_checks) - self._PENDING_EVENT_CHECKS_MAX
            if overflow > 0:
                for key in list(self._pending_event_checks.keys())[:overflow]:
                    self._pending_event_checks.pop(key, None)
        except Exception:  # noqa: BLE001
            # 清理只是防泄漏，绝不能影响正常注入。
            pass

    async def _confirm_pending_events(
        self,
        *,
        umo: str,
        user_message: str,
        assistant_message: str,
        pending: list[dict[str, Any]],
    ) -> None:
        """v1.2.4：后台复核候选事件是否在本轮回复中实际发生，确认后才标 triggered。"""
        try:
            if self.event_confirm is None or self.setting_index is None:
                return
            outcomes = await self.event_confirm.confirm(
                umo=umo,
                user_message=user_message,
                assistant_message=assistant_message,
                candidates=pending,
            )
            for outcome in outcomes:
                if outcome.get("happened") is not True:
                    entry = outcome.get("entry") or {}
                    logger.info(
                        "[SZW] 事件未确认发生，保持原状态：%s / %s",
                        entry.get("doc_title") or entry.get("doc_id") or "",
                        entry.get("heading") or "",
                    )
                    continue
                entry = outcome.get("entry") or {}
                doc_id = str(entry.get("doc_id") or "")
                heading = str(entry.get("heading") or "").strip()
                if not doc_id or not heading:
                    continue
                changed = self.setting_index.mark_event_injected(
                    doc_id,
                    heading,
                    actor="event_confirm",
                    evidence="v1.2.4：模型复核确认事件在本轮回复中实际发生后推进",
                )
                logger.info(
                    "[SZW] 事件确认实际发生，推进 triggered=%s：%s / %s",
                    bool(changed),
                    entry.get("doc_title") or doc_id,
                    heading,
                )
        except Exception as exc:  # noqa: BLE001
            # 复核失败绝不推进事件状态，也不影响聊天与记忆提取。
            logger.warning("[SZW] 事件状态复核失败（保持原状态）：%s", exc)

    def _active_script_id(self) -> str:
        store = getattr(self, "script_store", None)
        if store is None:
            return ""
        try:
            for item in store.list_scripts() or []:
                if str(item.get("status") or "") == "published":
                    return str(item.get("script_id") or "")
        except Exception:
            pass
        return ""

    async def _get_bg_provider(self, umo: str = ""):
        target_umo = str(umo or "").strip()
        if not target_umo and self.settings is not None:
            target_umo = str(getattr(self.settings, "canonical_owner_umo", "") or "").strip()
        provider = await self._get_extraction_provider(target_umo)
        if provider is None and hasattr(self.context, "get_using_provider"):
            try:
                provider = self.context.get_using_provider(umo=target_umo) if target_umo else self.context.get_using_provider()
            except Exception:
                provider = None
        return provider

    def _remove_persona_file(self, rel_path: str) -> bool:
        if not rel_path or self.data_dir is None:
            return False
        try:
            base = self.data_dir.resolve()
            target = (self.data_dir / rel_path).resolve()
            if base not in target.parents:
                return False
            if target.exists():
                target.unlink()
                return True
        except Exception:
            logger.warning("[SZW] 删除文档文件失败：%s", rel_path, exc_info=True)
        return False

    def delete_story_diary(self, script_id: str = "") -> dict[str, Any]:
        """删除当前故事/剧本对应的日记文档（故事清掉，日记也跟着没）。"""
        if not self._initialized or self.db is None or self.persona_store is None:
            raise RuntimeError("记忆插件尚未初始化")
        from .core.diary import diary_doc_id

        sid = str(script_id or "").strip() or self._active_script_id()
        doc_id = diary_doc_id(sid)
        doc = self.persona_store.get_document(doc_id)
        if not doc:
            return {"doc_id": doc_id, "script_id": sid, "deleted": False, "file_removed": False}
        rel_path = str(doc.get("path") or "").strip()
        with self.db.transaction():
            self.db.purge_document(doc_id)
        file_removed = self._remove_persona_file(rel_path)
        notes_removed = 0
        if self.data_dir is not None:
            try:
                from .core.diary import purge_diary_notes
                notes_removed = purge_diary_notes(self.data_dir, doc_id)
            except Exception:
                logger.warning("[SZW] 清理剧本日记批注失败：%s", doc_id, exc_info=True)
        self.invalidate_setting_caches("delete_story_diary")
        self._recent_diary_lines = []
        self._diary_turn_counter = 0
        return {"doc_id": doc_id, "script_id": sid, "deleted": True, "file_removed": file_removed}

    def reset_story_state(
        self, umo: str, script_id: str = "", *, reason: str = ""
    ) -> dict[str, Any]:
        """新建故事并切换时彻底重开：清空该会话的剧情状态、长期记忆、事件进度和日记。"""
        if not self._initialized or self.db is None or self.settings is None:
            raise RuntimeError("记忆插件尚未初始化")
        target_umo = str(umo or "").strip()
        if not target_umo:
            raise ValueError("缺少 umo")
        principal = resolve_principal(
            target_umo,
            prod_platform_ids=self.settings.prod_platform_ids,
            test_platform_ids=self.settings.test_platform_ids,
            persona_owner_ids=self.settings.persona_owner_ids,
            tenant_self_ids=self.settings.tenant_self_ids,
            require_active_event=False,
            caller_module="astrbot_plugin_mama_story",
        )
        sid = str(script_id or "").strip() or self._active_script_id()
        from .core.diary import diary_doc_id

        diary_doc = diary_doc_id(sid)
        diary_path = ""
        diary_deleted = False
        with self.db.transaction():
            memories_deleted = self.db.soft_delete_active_memories(
                principal.tenant,
                include_legacy=can_read_legacy(
                    principal.tenant,
                    str(getattr(self.settings, "legacy_memory_owner", "") or ""),
                ),
                actor="story_reset",
            )
            session_deleted = self.db.delete_session_state(target_umo)
            events = (
                self.setting_index.reset_event_progress()
                if self.setting_index is not None
                else {}
            )
            if self.persona_store is not None:
                doc = self.persona_store.get_document(diary_doc)
                if doc:
                    diary_path = str(doc.get("path") or "").strip()
                    self.db.purge_document(diary_doc)
                    diary_deleted = True
        diary_file_removed = self._remove_persona_file(diary_path)
        if self.data_dir is not None:
            try:
                from .core.diary import purge_diary_notes
                purge_diary_notes(self.data_dir, diary_doc)
            except Exception:
                logger.warning("[SZW] 重置故事时清理日记批注失败：%s", diary_doc, exc_info=True)
        # 清掉进程内残留：待提取缓存、事件节奏状态、尚未落盘的日记片段。
        if self.extractor is not None:
            drop = getattr(self.extractor, "drop_pending_for", None)
            if callable(drop):
                drop(target_umo)
        if self.injector is not None:
            pacing = getattr(self.injector, "_pacing_state", None)
            if isinstance(pacing, dict):
                for key in [k for k in pacing if isinstance(k, tuple) and k and str(k[0]) == target_umo]:
                    pacing.pop(key, None)
        self._recent_diary_lines = []
        self._diary_turn_counter = 0
        self.invalidate_setting_caches(reason or "reset_story_state")
        return {
            "umo": target_umo,
            "tenant": principal.tenant,
            "script_id": sid,
            "memories_deleted": memories_deleted,
            "session_state_deleted": session_deleted,
            "events": events,
            "diary_deleted": diary_deleted,
            "diary_doc_id": diary_doc,
            "diary_file_removed": diary_file_removed,
        }

    def _record_diary_turn(self, user_msg: str, assistant_msg: str, umo: str = "") -> None:
        self._recent_diary_lines.append(f"伽伽：{user_msg}")
        self._recent_diary_lines.append(f"苏知晚：{assistant_msg}")
        if len(self._recent_diary_lines) > 24:
            self._recent_diary_lines = self._recent_diary_lines[-24:]
        self._diary_turn_counter += 1
        interval = int((self.settings.get("diary_interval_turns", 12) if self.settings else 12) or 0)
        if interval <= 0 or self._diary_turn_counter % interval != 0:
            return
        if not self.persona_store:
            return
        script_id = self._active_script_id()
        recent = list(self._recent_diary_lines)

        async def _run():
            try:
                from .core.diary import append_diary_entry, generate_diary_entry
                provider = await self._get_bg_provider(umo)
                entry = await generate_diary_entry(provider, recent)
                if entry:
                    doc = append_diary_entry(self.persona_store, script_id, entry)
                    if self.setting_index is not None and isinstance(doc, dict) and doc.get("id"):
                        try:
                            await self.setting_index.sync(doc_ids=[doc["id"]])
                        except Exception as exc:  # noqa: BLE001
                            logger.warning("[SZW] 日记已写入但索引同步失败：%s", exc)
            except Exception as exc:  # noqa: BLE001
                logger.warning("[SZW] 自动日记写入失败（不影响聊天）：%s", exc)

        try:
            asyncio.get_running_loop().create_task(_run())
        except RuntimeError:
            pass

    # ---------- 管理指令 ----------
    @filter.command("szw_status")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def szw_status(self, event: AstrMessageEvent):
        """查看苏知晚记忆系统状态。"""
        if not self._initialized or self.db is None or self.settings is None:
            yield event.plain_result("苏知晚记忆系统未完成初始化，请查看 AstrBot 日志。")
            return
        stats = self.memory_store.stats() if self.memory_store else {}
        health = await self.embedder.health() if self.embedder else {}
        setting_stats = self.setting_index.stats() if self.setting_index else {}
        lines = [
            "苏知晚记忆系统状态",
            f"记忆：有效 {stats.get('active', 0)} / 总计 {stats.get('total', 0)}；待确认 {stats.get('pending_review', 0)}；未知事实 {stats.get('unknown', 0)}",
            f"设定索引：文档 {setting_stats.get('documents', 0)}；已索引 {setting_stats.get('indexed_documents', 0)}；片段 {setting_stats.get('chunks', 0)}；向量 {setting_stats.get('vectors', 0)}",
            f"Embedding：{'正常' if health.get('ok') else '不可用'}；模型 {health.get('model')}；维度 {health.get('dim', '-')}",
            f"模式：{self.settings.get('scope_mode')}；提取：{'开' if self.settings.get('extraction_enabled') else '关'}",
        ]
        yield event.plain_result("\n".join(lines))

    @filter.command("szw_setindex")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def szw_setindex(self, event: AstrMessageEvent):
        """查看或重建设定索引：szw_setindex / szw_setindex rebuild。"""
        if not self._initialized or self.setting_index is None:
            yield event.plain_result("设定索引未初始化。")
            return
        arg = str(event.message_str or "").split()[-1].lower()
        if arg in {"rebuild", "force", "重build", "重建"}:
            report = await self.setting_index.sync(force=True)
            yield event.plain_result(
                "设定索引重建完成："
                f"重建 {report.get('indexed')} 份，跳过 {report.get('skipped')} 份，"
                f"片段 {report.get('chunks')}，向量 {report.get('vectors')}，"
                f"失败 {report.get('failed')}。"
            )
            return
        stats = self.setting_index.stats()
        yield event.plain_result(
            "设定索引状态："
            f"文档 {stats.get('documents', 0)} / 已索引 {stats.get('indexed_documents', 0)}；"
            f"片段 {stats.get('chunks', 0)}；向量 {stats.get('vectors', 0)}；"
            f"维度 {stats.get('vector_dim', '-')}；检索 {'开' if stats.get('retrieval_enabled') else '关'}。"
            "使用 szw_setindex rebuild 可强制重建。"
        )

    @filter.command("szw_reindex")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def szw_reindex(self, event: AstrMessageEvent):
        """重建未完成向量的记忆索引（最多 200 条）。"""
        if not self._initialized or self.db is None or self.memory_store is None:
            yield event.plain_result("记忆系统未初始化。")
            return
        rows = self.db.list_memories(status="active", limit=200)["items"]
        ok = 0
        fail = 0
        for memory in rows:
            if memory.get("embedding_dim"):
                continue
            if await self.memory_store.index_memory(memory["id"]):
                ok += 1
            else:
                fail += 1
        self.retriever.invalidate()
        yield event.plain_result(f"索引完成：成功 {ok} 条，失败 {fail} 条。")

    @filter.command("szw_events")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def szw_events(self, event: AstrMessageEvent):
        """查看当前会话的主线进度三格：上一件 / 现在 / 下一件。"""
        if not self._initialized or self.db is None:
            yield event.plain_result("记忆系统未初始化。")
            return
        state = self.db.get_session_state(event.unified_msg_origin) or {}
        progress: dict[str, Any] = {}
        try:
            raw = state.get("progress_json")
            if raw:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    progress = parsed
        except Exception:  # noqa: BLE001
            progress = {}
        if not progress:
            yield event.plain_result(
                "还没有事件进度记录：发一条消息后会自动记录三格进度。"
            )
            return
        lines = [
            "主线进度",
            f"上一件：{progress.get('last') or '—'}",
            f"现在：{progress.get('now') or '未知事件'}",
            f"下一件：{progress.get('next') or '未知事件'}",
        ]
        if state.get("timeline_text"):
            lines.append(f"当前时间线：{state['timeline_text']}")
        yield event.plain_result("\n".join(lines))

    @filter.command("szw_plot_end")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def szw_plot_end(self, event: AstrMessageEvent):
        """手动补录一次剧情结束：szw_plot_end <剧情ID>。"""
        if not self._initialized or self.unlock_service is None:
            yield event.plain_result("自动解锁未初始化。")
            return
        parts = str(event.message_str or "").strip().split(maxsplit=1)
        plot_id = parts[1].strip() if len(parts) > 1 else ""
        if not plot_id:
            yield event.plain_result(
                "用法：szw_plot_end <剧情ID>（读取当前会话历史作为剧情文本）"
            )
            return
        text = await self._current_history_text(event)
        if len(text) < 30:
            yield event.plain_result(
                "当前会话历史不可读或太短，无法作为剧情文本。"
                "请改在管理页「检索与注入 → 剧情解锁」粘贴文本。"
            )
            return
        result = await self.unlock_service.handle_payload(
            {
                "schema": 1,
                "plot_id": plot_id,
                "session": event.unified_msg_origin,
                "source": "manual",
                "completion_evidence": {"from_status": "manual", "to_status": "completed"},
                "text": text,
            }
        )
        yield event.plain_result(
            "剧情解锁：{status}；候选 {candidates}；解锁 {unlocked} 组；判定被拒 {rejected}。".format(
                status=result.get("status"),
                candidates=result.get("candidates", 0),
                unlocked=result.get("unlocked", 0),
                rejected=result.get("rejected", 0),
            )
            + (f"（{result.get('error')}）" if result.get("error") else "")
        )

    async def _current_history_text(self, event: AstrMessageEvent) -> str:
        """只读当前会话历史，拼成剧情文本；任何异常都返回空串。"""
        try:
            manager = getattr(self.context, "conversation_manager", None)
            if manager is None:
                return ""
            umo = event.unified_msg_origin
            cid = await manager.get_curr_conversation_id(umo)
            if not cid:
                return ""
            conversation = await manager.get_conversation(umo, cid)
            raw = getattr(conversation, "history", "") if conversation else ""
            if isinstance(raw, str):
                try:
                    raw = json.loads(raw) if raw.strip() else []
                except Exception:
                    raw = []
            if not isinstance(raw, (list, tuple)):
                return ""
            lines: list[str] = []
            for record in raw[-40:]:
                if not isinstance(record, dict):
                    continue
                role = str(record.get("role") or "").strip()
                content = record.get("content")
                if isinstance(content, dict):
                    content = content.get("text") or ""
                text = str(content or "").strip()
                if not text:
                    continue
                lines.append(f"{'用户' if role == 'user' else '角色'}：{text}")
            return "\n".join(lines)
        except Exception:
            return ""

    # ---------- 判定与工具 ----------
    def _should_handle(self, event: AstrMessageEvent, *, for_learning: bool) -> bool:
        if self.settings is None:
            return False
        if not self.settings.get("enabled", True):
            return False
        if event.get_group_id():
            key = "learn_in_group" if for_learning else "inject_in_group"
            if not self.settings.get(key, False):
                return False

        sender = str(event.get_sender_id() or "")
        owners = self.settings.owner_ids
        owner_ok = (not owners) or (sender in owners)

        persona_ok = True
        if self.settings.get("persona_filter_enabled", True):
            pid = self._persona_id(event)
            target = str(self.settings.get("persona_id") or "苏知晚").strip()
            if pid is None:
                # 无法取得当前 Persona 时默认跳过，避免把苏知晚人格注入其他人格会话。
                persona_ok = bool(self.settings.get("allow_unknown_persona", False))
            else:
                persona_ok = bool(target) and pid == target

        mode = str(self.settings.get("scope_mode") or "owner")
        if mode == "all":
            return persona_ok
        if mode == "persona":
            return persona_ok
        if mode == "owner_and_persona":
            return owner_ok and persona_ok
        # 默认 owner 模式也必须通过人格过滤；旧版的“仅 QQ 号”行为不再默认生效。
        return owner_ok and persona_ok

    @staticmethod
    def _persona_id(event: AstrMessageEvent) -> str | None:
        for key in ("_trace_persona_id", "persona_id"):
            try:
                value = event.get_extra(key)
            except Exception:
                value = None
            if value:
                return str(value)
        return None

    async def _get_extraction_provider(self, umo: str):
        try:
            provider_id = str(self.settings.get("extraction_provider_id") or "").strip() if self.settings else ""
            if provider_id:
                return self.context.get_provider_by_id(provider_id)
            return await self.context.get_using_provider_async(umo, locale="zh-CN")
        except Exception as exc:  # noqa: BLE001
            logger.warning("[SZW] 获取提取模型失败：%s", exc)
            return None

    def _fallback_core_block(self) -> str:
        text = ""
        try:
            if self.persona_store is not None:
                text = self.persona_store.render_core(12000)
        except Exception:
            text = ""
        if not text.strip():
            asset = Path(__file__).parent / "assets" / "persona_core.md"
            if asset.exists():
                text = asset.read_text(encoding="utf-8")
        if not text.strip():
            text = "你是苏知晚，25 岁，潘海伽的继母。称潘海伽为伽伽。"
        text += (
            "\n\n## 表达格式（硬性）\n"
            "- 动作、心理、神态一律使用全角括号（）。\n"
            "- 台词直接输出，不加引号。\n"
            "- 不替伽伽说话或决定动作。"
        )
        return f"{CORE_BEGIN}\n# 苏知晚核心人格（最高优先级）\n{text}\n{CORE_END}\n{MEM_BEGIN}\n（记忆系统本轮不可用；不要编造记忆。）\n{MEM_END}"

    def _record_retrieval(
        self,
        event: AstrMessageEvent,
        query: str,
        persona_id: str | None,
        result,
    ) -> None:
        if self.db is None:
            return
        try:
            retrieval = result.retrieval
            self.db.add_retrieval_log(
                {
                    "session": event.unified_msg_origin,
                    "persona_id": persona_id,
                    "query": query,
                    "status": retrieval.status if retrieval else "skipped",
                    "reason": retrieval.reason if retrieval else "no_query",
                    "candidates": [item.to_log() for item in retrieval.candidates] if retrieval else [],
                    "selected": [item.to_log() for item in retrieval.items] if retrieval else [],
                    "injected_text": result.text,
                    "latency_ms": result.latency_ms,
                    "setting": result.audit(),
                }
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("[SZW] 写检索日志失败：%s", exc)

    async def _maintenance_loop(self) -> None:
        try:
            await asyncio.sleep(8)
            while self._initialized:
                try:
                    if self.memory_store is not None:
                        expired = self.memory_store.expire()
                        if expired:
                            logger.info("[SZW] 已归档 %s 条过期临时记忆。", expired)
                    if self.retriever is not None:
                        self.retriever.invalidate()
                except Exception as exc:  # noqa: BLE001
                    logger.debug("[SZW] 维护任务异常：%s", exc)
                await asyncio.sleep(3600)
        except asyncio.CancelledError:
            return

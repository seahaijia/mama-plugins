"""插件独立管理页面的后端 API。"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

from quart import request

from .constants import (
    CATEGORY_LABELS,
    CHUNK_KNOWLEDGE_LABELS,
    DOC_KIND_LABELS,
    DOC_KINDS,
    DOC_POLICY_LABELS,
    EVENT_STATUS_LABELS,
    FIXED_INJECT_DOC_IDS,
    KNOWLEDGE_CODES,
    KNOWLEDGE_LABELS,
    PLUGIN_NAME,
    PLUGIN_VERSION,
    REVIEW_LABELS,
    STATUS_LABELS,
    SUBJECT_LABELS,
    TIME_PRECISION_LABELS,
)
from .identity import parse_platform_ids
from .script_store import ScriptError
from .setting_index import detect_event_pool_content
from .textutil import now_iso

PREFIX = f"/{PLUGIN_NAME}/page"
_LOG = logging.getLogger(__name__)


def ok(data: Any = None) -> dict[str, Any]:
    return {"status": "ok", "data": data if data is not None else {}}


def err(message: str) -> dict[str, Any]:
    return {"status": "error", "message": str(message), "data": {}}


async def body() -> dict[str, Any]:
    try:
        data = await request.get_json(silent=True)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def qint(name: str, default: int, minimum: int = 0, maximum: int = 500) -> int:
    try:
        value = int(request.args.get(name, default))
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(maximum, value))


class PageAPI:
    def __init__(self, plugin) -> None:
        self.plugin = plugin

    @property
    def db(self):
        return self.plugin.db

    @property
    def settings(self):
        return self.plugin.settings

    @property
    def persona(self):
        return self.plugin.persona_store

    @property
    def script_store(self):
        return getattr(self.plugin, "script_store", None)

    @property
    def memories(self):
        return self.plugin.memory_store

    @property
    def retriever(self):
        return self.plugin.retriever

    @property
    def setting_index(self):
        return getattr(self.plugin, "setting_index", None)

    @property
    def embedder(self):
        return self.plugin.embedder

    def _write_tenant(self, data: dict[str, Any]) -> str:
        """v1.0.0: 单机简化版后台写入租户，未显式传参时自动回退到已配正式平台或 local。"""
        from .identity import parse_platform_ids

        prod = sorted(parse_platform_ids(self.settings.prod_platform_ids))
        test = parse_platform_ids(self.settings.test_platform_ids)
        tenant = str(data.get("tenant_key") or "").strip()
        if not tenant:
            tenant = prod[0] if prod else "local"
        if tenant in test:
            raise ValueError("TEST 租户不得写入正式记忆")
        return tenant

    def _schedule_setting_sync(self, doc_id: str | None = None) -> None:
        """文档变更后只重建受影响文档的索引，后台执行、不阻塞页面请求。"""
        manager = self.setting_index
        if manager is None:
            return

        async def runner() -> None:
            try:
                await manager.sync(doc_ids=[doc_id] if doc_id else None)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                _LOG.warning("[SZW] 后台设定索引同步失败：%s", exc)

        try:
            asyncio.get_running_loop().create_task(runner())
        except RuntimeError:
            _LOG.debug("[SZW] 无事件循环，跳过设定索引同步")

    def register_routes(self, context) -> None:
        def reg(route: str, handler, methods: list[str], desc: str) -> None:
            context.register_web_api(f"{PREFIX}{route}", handler, methods, desc)

        reg("/overview", self.overview, ["GET"], "SZW overview")
        reg("/persona/list", self.persona_list, ["GET"], "SZW persona list")
        reg("/persona/get", self.persona_get, ["GET"], "SZW persona get")
        reg("/persona/save", self.persona_save, ["POST"], "SZW persona save")
        reg("/persona/import", self.persona_import, ["POST"], "SZW persona import")
        reg("/persona/update_import", self.persona_update_import, ["POST"], "SZW persona update import")
        reg("/persona/versions", self.persona_versions, ["GET"], "SZW persona versions")
        reg("/persona/restore_version", self.persona_restore_version, ["POST"], "SZW persona restore version")
        reg("/persona/reset", self.persona_reset, ["POST"], "SZW persona reset default")
        reg("/persona/toggle", self.persona_toggle, ["POST"], "SZW persona toggle")
        reg("/persona/delete", self.persona_delete, ["POST"], "SZW persona delete")
        reg("/scripts/list", self.scripts_list, ["GET"], "SZW scripts list")
        reg("/scripts/get", self.scripts_get, ["GET"], "SZW script detail")
        reg("/scripts/create", self.scripts_create, ["POST"], "SZW script create")
        reg("/scripts/update", self.scripts_update, ["POST"], "SZW script update")
        reg("/scripts/publish", self.scripts_publish, ["POST"], "SZW script publish")
        reg("/scripts/disable", self.scripts_disable, ["POST"], "SZW script disable")
        reg("/scripts/delete", self.scripts_delete, ["POST"], "SZW script delete")
        reg("/scripts/sync_from_docs", self.scripts_sync_from_docs, ["POST"], "SZW script sync from docs")
        reg("/diary/write", self.diary_write, ["POST"], "SZW diary write")
        reg("/diary/notes", self.diary_notes_list, ["GET"], "SZW diary notes list")
        reg("/diary/notes/add", self.diary_notes_add, ["POST"], "SZW diary notes add")
        reg("/diary/notes/delete", self.diary_notes_delete, ["POST"], "SZW diary notes delete")
        reg("/scripts/versions", self.scripts_versions, ["GET"], "SZW script versions")
        reg("/scripts/version", self.scripts_version, ["GET"], "SZW script version detail")
        reg("/memories/list", self.memories_list, ["GET"], "SZW memories list")
        reg("/memories/get", self.memories_get, ["GET"], "SZW memory detail")
        reg("/memories/create", self.memories_create, ["POST"], "SZW memory create")
        reg("/memories/update", self.memories_update, ["POST"], "SZW memory update")
        reg("/memories/delete", self.memories_delete, ["POST"], "SZW memory delete")
        reg("/memories/batch_delete", self.memories_batch_delete, ["POST"], "SZW memory batch delete")
        reg("/memories/restore", self.memories_restore, ["POST"], "SZW memory restore")
        reg("/memories/knowledge", self.memories_knowledge, ["POST"], "SZW memory knowledge")
        reg("/memories/history", self.memories_history, ["GET"], "SZW memory history")
        reg("/sessions/list", self.sessions_list, ["GET"], "SZW sessions list")
        reg("/sessions/save", self.sessions_save, ["POST"], "SZW session save")
        reg("/logs/retrieval", self.logs_retrieval, ["GET"], "SZW retrieval logs")
        reg("/logs/extraction", self.logs_extraction, ["GET"], "SZW extraction logs")
        reg("/retrieval/preview", self.retrieval_preview, ["POST"], "SZW retrieval preview")
        reg("/retrieval/latest", self.retrieval_latest, ["GET"], "SZW latest injection")
        reg("/test/embedding", self.test_embedding, ["POST"], "SZW test embedding")
        reg("/test/search", self.test_search, ["POST"], "SZW test search")
        reg("/settings/get", self.settings_get, ["GET"], "SZW settings get")
        reg("/settings/save", self.settings_save, ["POST"], "SZW settings save")
        reg("/settings/reset", self.settings_reset, ["POST"], "SZW settings reset")
        reg("/settings/index", self.settings_index, ["GET"], "SZW setting index status")
        reg("/settings/index_rebuild", self.settings_index_rebuild, ["POST"], "SZW setting index rebuild")
        reg("/settings/doc", self.settings_doc, ["POST"], "SZW setting document policy")
        reg("/settings/grant", self.settings_grant, ["POST"], "SZW setting knowledge grant")
        reg("/settings/event", self.settings_event, ["POST"], "SZW setting event status")
        reg("/unlocks/list", self.unlocks_list, ["GET"], "SZW plot unlock list")
        reg("/unlocks/run", self.unlocks_run, ["POST"], "SZW plot unlock run")
        reg("/unlocks/revoke", self.unlocks_revoke, ["POST"], "SZW plot unlock revoke")
        reg("/backup/list", self.backup_list, ["GET"], "SZW backup list")
        reg("/backup/create", self.backup_create, ["POST"], "SZW backup create")
        reg("/backup/restore", self.backup_restore, ["POST"], "SZW backup restore")
        reg("/export/memories", self.export_memories, ["GET"], "SZW export memories")

    # ---------- 概览 ----------
    async def overview(self):
        try:
            stats = self.memories.stats() if self.memories else {}
            health = await self.embedder.health() if self.embedder else {"ok": False, "message": "未初始化"}
            docs = self.persona.list_documents() if self.persona else []
            latest = self.db.get_latest_retrieval_log() if self.db else None
            queue_size = self.plugin.extractor.queue.qsize() if self.plugin.extractor else 0
            return ok(
                {
                    "stats": stats,
                    "embedding": health,
                    "documents": {
                        "total": len(docs),
                        "active": sum(1 for d in docs if d.get("is_active")),
                        "core_chars": len(next((d.get("content") or "" for d in docs if d.get("id") == "core_persona"), "")),
                    },
                    "settings": self.settings.as_dict() if self.settings else {},
                    "setting_index": {
                        "stats": (self.setting_index.stats() if self.setting_index else {}),
                        "documents": (
                            self.setting_index.document_status() if self.setting_index else []
                        ),
                    },
                    "queue": queue_size,
                    "latest_retrieval": latest,
                    "data_dir": str(self.plugin.data_dir or ""),
                    "version": PLUGIN_VERSION,
                    # v0.4.14：后台写入必须显式携带 tenant_key，前端从正式平台列表里选。
                    "write_tenants": (
                        sorted(parse_platform_ids(self.settings.prod_platform_ids))
                        if self.settings
                        else []
                    ),
                    "labels": {
                        "category": CATEGORY_LABELS,
                        "knowledge": KNOWLEDGE_LABELS,
                        "review": REVIEW_LABELS,
                        "status": STATUS_LABELS,
                        "subject": SUBJECT_LABELS,
                        "doc_kind": DOC_KIND_LABELS,
                        "doc_policy": DOC_POLICY_LABELS,
                        "chunk_knowledge": CHUNK_KNOWLEDGE_LABELS,
                        "event_status": EVENT_STATUS_LABELS,
                        "time_precision": TIME_PRECISION_LABELS,
                    },
                }
            )
        except Exception as exc:  # noqa: BLE001
            return err(f"概览读取失败：{exc}")

    # ---------- 人格与设定 ----------
    async def persona_list(self):
        try:
            docs = self.persona.list_documents() if self.persona else []
            return ok({"items": docs})
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def persona_get(self):
        try:
            doc_id = request.args.get("id", "core_persona")
            doc = self.persona.get_document(doc_id) if self.persona else None
            if not doc:
                return err("文档不存在")
            return ok(doc)
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def persona_save(self):
        try:
            data = await body()
            doc_id = str(data.get("id") or "core_persona")
            content = str(data.get("content") or "")
            if len(content) > 2_000_000:
                return err("内容超过 2MB 限制")
            doc = self.persona.save_document(
                doc_id,
                content,
                title=data.get("title"),
                kind=data.get("kind"),
                note="管理页面编辑",
            )
            self._schedule_setting_sync(doc_id)
            self._auto_sync_scripts_from_docs("自动同步：保存文档")
            return ok(doc)
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def persona_import(self):
        try:
            data = await body()
            kind = str(data.get("kind") or "setting")
            content = str(data.get("content") or "")
            doc = self.persona.create_import(
                str(data.get("title") or "未命名设定"),
                content,
                kind=kind,
                active=bool(data.get("active", True)),
                priority=int(data.get("priority") or 100),
            )
            # v0.3.1 P1-2：事件池误类型提示。不阻断导入，但必须显式可见。
            warning = ""
            if kind == "setting" and detect_event_pool_content(content):
                warning = (
                    "检测到「触发条件」行：该内容更像开放事件池。"
                    "以设定类型导入时事件状态机不会生效。"
                )
            if isinstance(doc, dict) and warning:
                doc = {**doc, "warning": warning}
            self._schedule_setting_sync(doc.get("id") if isinstance(doc, dict) else None)
            self._auto_sync_scripts_from_docs("自动同步：导入设定")
            return ok(doc)
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def persona_update_import(self):
        """v0.3.8：在原文档位置用新 TXT 正文替换内容（不新建文档）。"""
        doc_id = ""
        try:
            data = await body()
            doc_id = str(data.get("id") or "").strip()
            if not doc_id:
                return err("缺少文档 ID")
            result = await self.persona.update_import(
                doc_id,
                str(data.get("content") or ""),
                setting_index=self.setting_index,
                note="管理页面「更新导入」",
            )
            doc = result.pop("document", {})
            self._auto_sync_scripts_from_docs("自动同步：更新导入")
            return ok({"document": doc, "update": result})
        except Exception as exc:  # noqa: BLE001
            _LOG.warning("[SZW] 更新导入失败（doc=%s）：%s", doc_id or "-", exc)
            return err(f"更新失败：{exc}")

    async def persona_versions(self):
        try:
            doc_id = request.args.get("id", "core_persona")
            return ok({"items": self.db.list_document_versions(doc_id)})
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def persona_restore_version(self):
        try:
            data = await body()
            doc = self.persona.restore_version(
                str(data.get("id") or "core_persona"),
                int(data.get("version_id") or 0),
            )
            self._schedule_setting_sync(str(data.get("id") or "core_persona"))
            self._auto_sync_scripts_from_docs("自动同步：恢复文档版本或默认文档")
            return ok(doc)
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def persona_reset(self):
        try:
            data = await body()
            doc = self.persona.reset_default(str(data.get("id") or "core_persona"))
            self._schedule_setting_sync(str(data.get("id") or "core_persona"))
            self._auto_sync_scripts_from_docs("自动同步：恢复文档版本或默认文档")
            return ok(doc)
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def persona_toggle(self):
        try:
            data = await body()
            doc = self.persona.set_active(
                str(data.get("id") or ""),
                bool(data.get("active", True)),
            )
            self._schedule_setting_sync(str(data.get("id") or "") or None)
            self._auto_sync_scripts_from_docs("自动同步：文档启用状态变更")
            return ok(doc)
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def persona_delete(self):
        try:
            data = await body()
            doc_id = str(data.get("id") or "").strip()
            deleted = self.persona.delete_document(doc_id)
            if deleted and doc_id:
                try:
                    from .diary import purge_diary_notes
                    purge_diary_notes(self.plugin.data_dir, doc_id)
                except Exception:
                    _LOG.warning("[SZW] 清理日记批注失败：%s", doc_id, exc_info=True)
            self._schedule_setting_sync(None)
            self._auto_sync_scripts_from_docs("自动同步：删除文档")
            return ok({"deleted": deleted})
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    # ---------- 正式剧本（MAMA-MEMORY-DEV-01） ----------
    def _script_store_or_error(self):
        store = self.script_store
        if store is None:
            return None, err("正式剧本服务未初始化")
        return store, None

    @staticmethod
    def _script_err(exc: Exception):
        if isinstance(exc, ScriptError):
            return err(f"{exc.code}：{exc.message}")
        return err(str(exc))

    async def scripts_list(self):
        store, error = self._script_store_or_error()
        if error:
            return error
        try:
            # v1.2.3：列表必须展示每个剧本自己保存的底稿/剧情字数，
            # 不能用当前文档区内容覆盖，否则新建的空白草稿会显示成旧剧本。
            return ok({"items": store.list_scripts()})
        except Exception as exc:  # noqa: BLE001
            return self._script_err(exc)

    async def scripts_get(self):
        store, error = self._script_store_or_error()
        if error:
            return error
        try:
            script_id = request.args.get("script_id") or request.args.get("id") or ""
            # v1.2.3：详情返回该剧本自身内容，不再用全局文档区覆盖。
            return ok(store.get_script_detail(str(script_id)))
        except Exception as exc:  # noqa: BLE001
            return self._script_err(exc)

    def _auto_sync_scripts_from_docs(self, note: str = "自动同步：文档变更") -> None:
        """v1.1.2 / v1.2.3：文档变更后自动把当前已启用剧本底稿同步为文档内容。

        - 只跟随 published 剧本；草稿/停用剧本不被覆盖，新建空白草稿保持空白。
        - 内容未变化时 store.update_script 直接返回，不增加 revision。
        - 失败只记日志，绝不阻断文档保存本身。
        """
        store = getattr(self, "script_store", None)
        if store is None:
            return
        try:
            doc_p, doc_s = self._collect_sources_from_persona_docs()
        except Exception:  # noqa: BLE001
            _LOG.warning("[SZW] 自动同步剧本：汇总文档失败", exc_info=True)
            return
        try:
            items = store.list_scripts() or []
        except Exception:  # noqa: BLE001
            _LOG.warning("[SZW] 自动同步剧本：读取剧本列表失败", exc_info=True)
            return
        for item in items:
            sid = str(item.get("script_id") or "").strip()
            if not sid:
                continue
            # v1.2.3：自动同步只跟随当前已启用剧本；草稿/已关闭剧本保持
            # 自己的内容，避免新建空白剧本或旧停用剧本被文档区悄悄覆盖。
            if str(item.get("status") or "") != "published":
                continue
            try:
                # 空字符串表示“当前文档里确实没有该类来源”，必须清空旧底稿；
                # None 会被 update_script 当成“不修改”，导致删除文档后残留旧剧情源。
                store.update_script(
                    sid,
                    persona_source=doc_p,
                    story_source=doc_s,
                    note=note,
                )
            except Exception:  # noqa: BLE001
                _LOG.warning("[SZW] 自动同步剧本失败：%s", sid, exc_info=True)

    def _collect_sources_from_persona_docs(self) -> tuple[str, str]:
        if not self.persona:
            return "", ""
        docs = self.persona.list_documents() or []
        persona_src = ""
        core = self.persona.get_document("core_persona")
        if core and str(core.get("content") or "").strip():
            persona_src = str(core.get("content") or "")

        story_parts: list[str] = []
        ranked: list[tuple[int, dict[str, Any]]] = []
        for item in docs:
            if not item.get("enabled", True):
                continue
            doc_id = str(item.get("id") or "")
            kind = str(item.get("kind") or "")
            title = str(item.get("title") or "")
            if doc_id == "core_persona" or kind in ("core_persona", "diary") or doc_id.startswith("diary_"):
                continue
            if any(k in title for k in ("主线", "剧情", "阶段")):
                ranked.append((0, item))
            elif kind == "event_pool" or "事件池" in title:
                ranked.append((1, item))
        ranked.sort(key=lambda x: x[0])
        for _, item in ranked:
            full = self.persona.get_document(str(item.get("id") or ""))
            content = str((full or {}).get("content") or "").strip()
            if content:
                story_parts.append(content)
        story_src = "\n\n".join(story_parts)
        return persona_src, story_src

    async def scripts_create(self):
        store, error = self._script_store_or_error()
        if error:
            return error
        try:
            data = await body()
            script_id = str(data.get("script_id") or "").strip()
            if not script_id:
                return err("缺少 script_id（必须明确填写稳定剧本身份）")
            title = str(data.get("title") or "").strip()
            if not title:
                return err("缺少剧本名称 title")
            p_src = str(data.get("persona_source") or "")
            s_src = str(data.get("story_source") or "")
            # v1.2.2：新建剧本必须是干净的新剧本，不再自动复制当前活动剧本
            # / 文档区内容；留空就是空白草稿，由用户进入后填写或上传。
            store.create_script(
                script_id,
                title,
                persona_source=p_src,
                story_source=s_src,
                note=str(data.get("note") or "管理页面创建"),
            )
            return ok(store.get_script_detail(script_id))
        except Exception as exc:  # noqa: BLE001
            return self._script_err(exc)

    async def scripts_update(self):
        store, error = self._script_store_or_error()
        if error:
            return error
        try:
            data = await body()
            script_id = str(data.get("script_id") or "").strip()
            if not script_id:
                return err("缺少 script_id")
            kwargs: dict[str, Any] = {}
            if "title" in data:
                kwargs["title"] = str(data.get("title") or "")
            if "persona_source" in data:
                kwargs["persona_source"] = str(data.get("persona_source") or "")
            if "story_source" in data:
                kwargs["story_source"] = str(data.get("story_source") or "")
            if "expected_revision" in data and data.get("expected_revision") not in (None, ""):
                kwargs["expected_revision"] = data.get("expected_revision")
            if "note" in data:
                kwargs["note"] = str(data.get("note") or "管理页面编辑")
            store.update_script(script_id, **kwargs)
            return ok(store.get_script_detail(script_id))
        except Exception as exc:  # noqa: BLE001
            return self._script_err(exc)

    async def scripts_publish(self):
        store, error = self._script_store_or_error()
        if error:
            return error
        try:
            data = await body()
            script_id = str(data.get("script_id") or "").strip()
            if not script_id:
                return err("缺少 script_id")
            expected = data.get("expected_revision")
            exp_val = expected if expected not in ("",) else None
            # v1.2.2：发布不再用下方文档内容自动补齐；空白草稿必须由用户
            # 主动填写或使用「从文档同步」显式操作，避免静默复制旧剧本。
            store.publish_script(script_id, exp_val)
            return ok(store.get_script_detail(script_id))
        except Exception as exc:  # noqa: BLE001
            return self._script_err(exc)



    async def diary_notes_list(self):
        try:
            doc_id = str(request.args.get("doc_id") or "").strip()
            if not doc_id:
                return err("缺少 doc_id")
            from .diary import list_diary_notes
            notes = list_diary_notes(self.plugin.data_dir, doc_id)
            return ok({"doc_id": doc_id, "notes": notes})
        except Exception as exc:  # noqa: BLE001
            return err(f"读取批注失败：{exc}")

    async def diary_notes_add(self):
        try:
            data = await body()
            doc_id = str(data.get("doc_id") or "").strip()
            text = str(data.get("text") or "").strip()
            entry_stamp = str(data.get("entry_stamp") or "").strip()
            if not doc_id or not text:
                return err("缺少 doc_id 或批注内容")
            from .diary import add_diary_note, list_diary_notes
            note = add_diary_note(
                self.plugin.data_dir,
                doc_id,
                text,
                entry_stamp=entry_stamp,
                author="伽伽",
            )
            return ok({"note": note, "notes": list_diary_notes(self.plugin.data_dir, doc_id)})
        except Exception as exc:  # noqa: BLE001
            return err(f"保存批注失败：{exc}")

    async def diary_notes_delete(self):
        try:
            data = await body()
            doc_id = str(data.get("doc_id") or "").strip()
            note_id = str(data.get("note_id") or "").strip()
            if not doc_id or not note_id:
                return err("缺少 doc_id 或 note_id")
            from .diary import delete_diary_note, list_diary_notes
            deleted = delete_diary_note(self.plugin.data_dir, doc_id, note_id)
            return ok({"deleted": deleted, "notes": list_diary_notes(self.plugin.data_dir, doc_id)})
        except Exception as exc:  # noqa: BLE001
            return err(f"删除批注失败：{exc}")

    async def diary_write(self):
        try:
            if not self.persona:
                return err("人格文档库未初始化")
            data = await body()
            script_id = str(data.get("script_id") or "").strip()
            if not script_id and callable(getattr(self.plugin, "_active_script_id", None)):
                script_id = self.plugin._active_script_id() or ""
            content = str(data.get("content") or "").strip()
            from .diary import append_diary_entry, generate_diary_entry
            if not content:
                provider = await self.plugin._get_bg_provider() if callable(getattr(self.plugin, "_get_bg_provider", None)) else None
                recent = list(getattr(self.plugin, "_recent_diary_lines", []) or [])
                content = await generate_diary_entry(provider, recent)
            doc = append_diary_entry(self.persona, script_id, content)
            self._schedule_setting_sync(doc.get("id") if isinstance(doc, dict) else None)
            return ok({"doc": doc, "script_id": script_id, "entry": content})
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def scripts_sync_from_docs(self):
        store, error = self._script_store_or_error()
        if error:
            return error
        try:
            data = await body()
            script_id = str(data.get("script_id") or "").strip()
            if not script_id:
                return err("缺少 script_id")
            doc_p, doc_s = self._collect_sources_from_persona_docs()
            if not doc_p.strip() and not doc_s.strip():
                return err("下方文档中没有可同步的核心人格或主线/事件池内容")
            store.update_script(
                script_id,
                persona_source=doc_p,
                story_source=doc_s,
                note="从下方设定文档同步",
            )
            return ok(store.get_script_detail(script_id))
        except Exception as exc:  # noqa: BLE001
            return self._script_err(exc)

    async def scripts_disable(self):
        store, error = self._script_store_or_error()
        if error:
            return error
        try:
            data = await body()
            script_id = str(data.get("script_id") or "").strip()
            if not script_id:
                return err("缺少 script_id")
            store.disable_script(script_id)
            return ok(store.get_script_detail(script_id))
        except Exception as exc:  # noqa: BLE001
            return self._script_err(exc)

    async def scripts_delete(self):
        store, error = self._script_store_or_error()
        if error:
            return error
        try:
            data = await body()
            script_id = str(data.get("script_id") or "").strip()
            if not script_id:
                return err("缺少 script_id")
            return ok(store.delete_script(script_id))
        except Exception as exc:  # noqa: BLE001
            return self._script_err(exc)

    async def scripts_versions(self):
        store, error = self._script_store_or_error()
        if error:
            return error
        try:
            script_id = str(request.args.get("script_id") or request.args.get("id") or "")
            return ok({"items": store.list_versions(script_id)})
        except Exception as exc:  # noqa: BLE001
            return self._script_err(exc)

    async def scripts_version(self):
        store, error = self._script_store_or_error()
        if error:
            return error
        try:
            script_id = str(request.args.get("script_id") or request.args.get("id") or "")
            version_id = request.args.get("version_id", "")
            return ok(store.get_version(script_id, version_id))
        except Exception as exc:  # noqa: BLE001
            return self._script_err(exc)

    # ---------- 记忆 ----------
    async def memories_list(self):
        try:
            status = request.args.get("status", "active")
            if status == "all":
                status = None
            result = self.db.list_memories(
                category=request.args.get("category") or None,
                status=status,
                knowledge=request.args.get("knowledge") or None,
                review=request.args.get("review") or None,
                subject=request.args.get("subject") or None,
                script_id=request.args.get("script_id") or None,
                query=request.args.get("q") or None,
                limit=qint("size", 30, 1, 200),
                offset=qint("page", 0, 0, 100000) * qint("size", 30, 1, 200),
                order=request.args.get("order", "importance DESC"),
            )
            for item in result["items"]:
                item["category_label"] = CATEGORY_LABELS.get(item["category"], item["category"])
                item["knowledge_label"] = KNOWLEDGE_LABELS.get(item["knowledge_status"], item["knowledge_status"])
                item["review_label"] = REVIEW_LABELS.get(item["review_status"], item["review_status"])
                item["subject_label"] = SUBJECT_LABELS.get(item["subject"], item["subject"])
                item["status_label"] = STATUS_LABELS.get(item["status"], item["status"])
            return ok(result)
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def memories_get(self):
        try:
            memory_id = request.args.get("id", "")
            memory = self.db.get_memory(memory_id)
            if not memory:
                return err("记忆不存在")
            chunks = self.db.get_chunks(memory_id)
            memory["chunks"] = [
                {"index": c.get("chunk_index"), "text": c.get("text"), "dim": c.get("dim")}
                for c in chunks
            ]
            return ok(
                {
                    "memory": memory,
                    "history": self.db.list_history(memory_id),
                    "knowledge_events": self.db.list_knowledge_events(memory_id),
                    "superseded": self.db.get_memory(memory.get("supersedes_id") or ""),
                    "superseded_by": self.db.get_memory(memory.get("superseded_by") or ""),
                }
            )
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def memories_create(self):
        try:
            data = await body()
            tenant = self._write_tenant(data)
            raw = {
                **data,
                "content": str(data.get("content") or ""),
                "knowledge_status": data.get("knowledge_status") or "unknown",
                "knowledge_source": data.get("knowledge_source") or "后台手动录入（默认按客观事实处理）",
            }
            memory, action = await self.memories.create(
                raw,
                source={
                    "source_message": "后台手动新增",
                    "source_message_id": None,
                    "source_session": data.get("source_session") or "manual",
                    "knowledge_source": raw["knowledge_source"],
                },
                actor="user",
                tenant_key=tenant,
            )
            return ok({"memory": memory, "action": action})
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def memories_update(self):
        try:
            data = await body()
            tenant = self._write_tenant(data)
            memory_id = str(data.get("id") or "")
            before = self.db.get_memory(memory_id)
            if not before:
                return err("记忆不存在")
            if str(before.get("tenant_key") or "") != tenant:
                return err("记忆不存在")
            requested_knowledge = data.get("knowledge_status")
            if requested_knowledge is not None and str(requested_knowledge) not in KNOWLEDGE_CODES:
                return err(f"非法的知情状态：{requested_knowledge}")
            if (
                requested_knowledge is not None
                and "content" in data
                and str(requested_knowledge) != str(before.get("knowledge_status"))
            ):
                # 内容编辑与知情授权必须拆开：先保存并跑真实性护栏，再单独授权，
                # 避免“先改内容、再把 review/knowledge 提回去”绕过 F4/F6。
                return err("修改记忆内容时不能同时变更知情状态，请先保存内容，再单独授权")
            allowed = {
                key: data[key]
                for key in (
                    "content",
                    "category",
                    "subject",
                    "event_time",
                    "event_time_precision",
                    "knowledge_source",
                    "confidence",
                    "importance",
                    "is_long_term",
                    "review_status",
                    "observable_cues",
                    "tags",
                    "status",
                    "expires_at",
                )
                if key in data
            }
            after = await self.memories.update(
                memory_id, allowed, actor="user", tenant_key=tenant
            )
            if requested_knowledge is not None and str(requested_knowledge) != str(before.get("knowledge_status")):
                # 页面上的知情变更属于明确人工授权，统一走 grant_knowledge 以保留审计。
                after = self.memories.grant_knowledge(
                    memory_id,
                    str(requested_knowledge),
                    evidence=str(data.get("knowledge_source") or "管理页面手动修改"),
                    actor="user",
                    tenant_key=tenant,
                )
            return ok(after)
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def memories_delete(self):
        try:
            data = await body()
            tenant = self._write_tenant(data)
            return ok(
                {
                    "deleted": self.memories.delete(
                        str(data.get("id") or ""), actor="user", tenant_key=tenant
                    )
                }
            )
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def memories_batch_delete(self):
        """v0.4.2：按 id 列表批量删除（软删除，可在「已删除」里撤销恢复）。

        逐条走 `MemoryStore.delete()`，与单条删除共用审计与版本递增逻辑；
        单条失败不影响其余条目，结果里分别返回成功、未找到与失败清单。
        """
        try:
            if self.memories is None:
                return err("记忆库未初始化")
            data = await body()
            tenant = self._write_tenant(data)
            raw = data.get("ids")
            if not isinstance(raw, list):
                return err("缺少 ids（需要记忆 id 数组）")
            ids: list[str] = []
            for item in raw:
                value = str(item or "").strip()
                if value and value not in ids:
                    ids.append(value)
            if not ids:
                return err("请先选择要删除的记忆")
            if len(ids) > 200:
                return err("一次最多删除 200 条，请分批操作")
            deleted: list[str] = []
            missing: list[str] = []
            failed: list[dict[str, str]] = []
            for memory_id in ids:
                try:
                    if self.memories.delete(memory_id, actor="user", tenant_key=tenant):
                        deleted.append(memory_id)
                    else:
                        missing.append(memory_id)
                except Exception as exc:  # noqa: BLE001
                    failed.append({"id": memory_id, "error": str(exc)})
            return ok(
                {
                    "deleted": len(deleted),
                    "deleted_ids": deleted,
                    "missing": missing,
                    "failed": failed,
                }
            )
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def memories_restore(self):
        try:
            data = await body()
            tenant = self._write_tenant(data)
            return ok(
                {
                    "restored": self.memories.restore(
                        str(data.get("id") or ""), actor="user", tenant_key=tenant
                    )
                }
            )
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def memories_knowledge(self):
        try:
            data = await body()
            tenant = self._write_tenant(data)
            memory = self.memories.grant_knowledge(
                str(data.get("id") or ""),
                str(data.get("knowledge_status") or ""),
                evidence=str(data.get("evidence") or "管理页面授权"),
                actor="user",
                tenant_key=tenant,
            )
            if not memory:
                return err("记忆不存在")
            return ok(memory)
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def memories_history(self):
        try:
            memory_id = request.args.get("id", "")
            return ok({"memory": self.db.get_memory(memory_id), "items": self.db.list_history(memory_id)})
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    # ---------- 会话剧情状态 ----------
    async def sessions_list(self):
        try:
            return ok({"items": self.db.list_sessions()})
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def sessions_save(self):
        try:
            data = await body()
            umo = str(data.get("umo") or "").strip()
            if not umo:
                return err("缺少会话 UMO")
            self.db.upsert_session_state(
                umo,
                persona_id=data.get("persona_id"),
                plot_summary=data.get("plot_summary"),
                current_scene=data.get("current_scene"),
                timeline_text=data.get("timeline_text"),
            )
            return ok(self.db.get_session_state(umo))
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    # ---------- 日志与预览 ----------
    async def logs_retrieval(self):
        try:
            return ok({"items": self.db.list_retrieval_logs(qint("limit", 30, 1, 200))})
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def logs_extraction(self):
        try:
            return ok({"items": self.db.list_extraction_logs(qint("limit", 30, 1, 200))})
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def retrieval_preview(self):
        try:
            data = await body()
            query = str(data.get("query") or "")
            if not query.strip():
                return err("请输入测试对话")
            umo = str(data.get("umo") or "preview")
            existing = str(data.get("system_prompt") or "")
            result = await self.plugin.injector.build(
                query=query,
                umo=umo,
                persona_id=str(data.get("persona_id") or "苏知晚"),
                existing_system_prompt=existing,
                record_progress=False,
            )
            return ok(
                {
                    "text": result.text,
                    "core_text": result.core_text,
                    "memory_text": result.memory_text,
                    "setting_text": result.setting_text,
                    "audit": result.audit(),
                    "known": result.known_ids,
                    "uncertain": result.uncertain_ids,
                    "hidden": result.hidden_ids,
                    "deduped_persona": result.deduped_persona,
                    "retrieval": result.retrieval.to_log() if result.retrieval else None,
                    "setting": {
                        "status": (
                            result.setting_retrieval.status
                            if result.setting_retrieval
                            else "off"
                        ),
                        "reason": (
                            result.setting_retrieval.reason
                            if result.setting_retrieval
                            else "setting_retrieval_disabled"
                        ),
                        "latency_ms": (
                            result.setting_retrieval.latency_ms
                            if result.setting_retrieval
                            else 0
                        ),
                        "items": result.setting_items,
                        "events": result.event_items,
                    },
                }
            )
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def retrieval_latest(self):
        try:
            umo = request.args.get("umo") or None
            return ok({"log": self.db.get_latest_retrieval_log(umo)})
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def test_embedding(self):
        try:
            health = await self.embedder.health(force=True) if self.embedder else {"ok": False}
            return ok(health)
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def test_search(self):
        try:
            data = await body()
            query = str(data.get("query") or "")
            if not query.strip():
                return err("请输入检索文本")
            scope = str(data.get("scope") or "memory")
            payload: dict[str, Any] = {"scope": scope, "query": query}
            if scope in ("memory", "both"):
                result = await self.retriever.search(
                    query,
                    top_k=int(data.get("top_k") or 6),
                    min_score=float(data["min_score"]) if data.get("min_score") is not None else None,
                )
                memory_payload = result.to_log()
                memory_payload["items"] = []
                for item in result.items:
                    memory_payload["items"].append(
                        {
                            **item.to_log(),
                            "subject": item.memory.get("subject"),
                            "review_status": item.memory.get("review_status"),
                            "observable_cues": item.memory.get("observable_cues"),
                            "event_time": item.memory.get("event_time"),
                            "source_message": item.memory.get("source_message"),
                        }
                    )
                if scope == "memory":
                    return ok(memory_payload)
                payload["memory"] = memory_payload
            if scope in ("setting", "both"):
                if self.setting_index is None:
                    return err("设定索引未初始化")
                setting = await self.setting_index.search(
                    query,
                    top_k=int(data.get("top_k") or 6),
                )
                payload["setting"] = {
                    "status": setting.status,
                    "reason": setting.reason,
                    "latency_ms": setting.latency_ms,
                    "items": [
                        {
                            "doc_id": item.doc_id,
                            "doc_title": item.doc_title,
                            "doc_kind": item.doc_kind,
                            "chunk_index": item.chunk_index,
                            "heading": item.heading,
                            "score": round(item.score, 4),
                            "knowledge": item.knowledge,
                            "event_status": item.event_status,
                            "text": item.text,
                        }
                        for item in setting.items
                    ],
                    "filtered": [
                        {
                            "doc_title": item.doc_title,
                            "chunk_index": item.chunk_index,
                            "score": round(item.score, 4),
                            "knowledge": item.knowledge,
                            "reason": "knowledge_gated",
                        }
                        for item in setting.items
                        if item.knowledge != "known"
                    ],
                }
            return ok(payload)
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    # ---------- 设定索引 ----------
    async def settings_index(self):
        try:
            if self.setting_index is None:
                return err("设定索引未初始化")
            health = await self.embedder.health() if self.embedder else {"ok": False}
            latest = self.db.get_latest_retrieval_log() if self.db else None
            return ok(
                {
                    "stats": self.setting_index.stats(),
                    "documents": self.setting_index.document_status(),
                    "policy_changed_docs": self.setting_index.policy_changes_after_upgrade(),
                    "embedding": health,
                    "latest": (latest or {}).get("setting") if latest else None,
                }
            )
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def settings_index_rebuild(self):
        try:
            if self.setting_index is None:
                return err("设定索引未初始化")
            data = await body()
            doc_id = str(data.get("doc_id") or "").strip()
            if doc_id and doc_id in FIXED_INJECT_DOC_IDS:
                # v0.4.1（E2）：内置文档由固定注入层提供，不参与向量索引。
                return err(
                    "该文档是内置人格设定，由固定注入层每轮直接提供，"
                    "不参与向量索引，无法重建索引。"
                )
            report = await self.setting_index.sync(
                force=True, doc_ids=[doc_id] if doc_id else None
            )
            return ok({"report": report, "documents": self.setting_index.document_status()})
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def settings_doc(self):
        try:
            if self.setting_index is None:
                return err("设定索引未初始化")
            data = await body()
            doc_id = str(data.get("doc_id") or "").strip()
            if not doc_id:
                return err("缺少 doc_id")
            if doc_id in FIXED_INJECT_DOC_IDS and any(
                key in data
                for key in ("knowledge_policy", "index_enabled", "retrieval_enabled")
            ):
                # v0.4.1（E2）：内置文档走固定注入层，这些开关对它不生效，
                # 不允许“返回成功但什么都没变”。
                return err(
                    "该文档是内置人格设定，由固定注入层每轮直接提供："
                    "索引开关、检索开关与知情策略对它都不生效，已拒绝本次修改。"
                )
            kind = data.get("kind")
            if kind is not None:
                kind = str(kind)
                if kind not in DOC_KINDS:
                    return err("非法的文档类型")
            policy = data.get("knowledge_policy")
            if policy is not None:
                policy = str(policy)
                if policy not in ("auto", "known", "gated"):
                    return err("knowledge_policy 只能是 auto/known/gated")
            if kind is not None:
                # v0.3.1 P1-2：事件池类型一键修正（含失败回滚，绝不半完成）。
                fixed = await self._fix_event_pool_kind(doc_id, kind)
                if fixed is not None:
                    self._auto_sync_scripts_from_docs("自动同步：文档类型修正")
                    return fixed
                kind = None  # 已在修正流程中处理，不再传给 save_document
            doc = self.setting_index.set_document_policy(
                doc_id,
                policy=policy,
                index_enabled=(
                    int(bool(data["index_enabled"]))
                    if data.get("index_enabled") is not None
                    else None
                ),
                retrieval_enabled=(
                    int(bool(data["retrieval_enabled"]))
                    if data.get("retrieval_enabled") is not None
                    else None
                ),
            )
            self._auto_sync_scripts_from_docs("自动同步：文档设置变更")
            return ok({"document": doc, "documents": self.setting_index.document_status()})
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def _fix_event_pool_kind(self, doc_id: str, kind: str):
        """一键修正文档类型：改 kind → 重建该文档索引 → 失败则回滚 kind。

        顺序与失败处理（任务书 1.4）：
        1. 读取并暂存 old_kind；
        2. persona.save_document 改类型（写文档版本 + 审计，note 注明）；
        3. reindex_document 重建（状态机按 classify_event 重建）；
        4. 第 2 步成功但第 3 步拋异常时，回滚 kind（note 注明「一键修正失败
           回滚」）并重新 sync 恢复原片段状态；向前端返回明确错误，
           绝不静默认为修复成功。
        replace_setting_chunks 单事务特性保证同步失败时片段数据保持旧状态，
        不会出现「类型已改、片段状态陈旧」的不可见错配。
        全程每次 kind 变更都留文档版本记录，可追溯「修正→失败→回滚」全过程。
        """
        doc = self.db.get_document(doc_id)
        if not doc:
            return err("文档不存在")
        old_kind = str(doc.get("kind") or "setting")
        if kind == old_kind:
            return None  # 类型未变化，走原有分支（策略等参数）
        content = str(doc.get("content") or "")
        note = (
            "事件池类型一键修正"
            if kind == "event_pool"
            else f"管理页面调整文档类型：{old_kind} → {kind}"
        )
        saved = self.persona.save_document(
            doc_id,
            content,
            title=doc.get("title"),
            kind=kind,
            note=note,
        )
        try:
            await self.setting_index.reindex_document(doc_id)
        except Exception as exc:  # noqa: BLE001
            rollback_error = ""
            try:
                self.persona.save_document(
                    doc_id,
                    content,
                    title=doc.get("title"),
                    kind=old_kind,
                    note="一键修正失败回滚",
                )
                await self.setting_index.reindex_document(doc_id)
            except Exception as rb_exc:  # noqa: BLE001
                rollback_error = f"；回滚时再次失败：{rb_exc}"
            return err(
                f"文档类型修正失败，已回滚到原类型 {old_kind}：{exc}{rollback_error}"
            )
        return ok(
            {
                "document": saved,
                "documents": self.setting_index.document_status(),
                "kind_fixed": {"from": old_kind, "to": kind},
            }
        )

    async def settings_grant(self):
        try:
            if self.setting_index is None:
                return err("设定索引未初始化")
            data = await body()
            doc_id = str(data.get("doc_id") or "").strip()
            knowledge = str(data.get("knowledge") or "known")
            if not doc_id:
                return err("缺少 doc_id")
            if knowledge not in ("known", "gated", "cues", "inherit"):
                return err("knowledge 只能是 known/gated/cues/inherit")
            if data.get("chunk_index") is None and not data.get("chunk_uid"):
                # v0.4.0：「整篇收回」已废弃——收回等于让 AI 忘掉已有设定，
                # 与删除档案没有区别；需要停用请停用/删除档案。
                if knowledge == "gated":
                    return err(
                        "整篇收回已废弃：请改用「整篇设为已知」、剧情自动解锁，"
                        "或直接停用/删除档案。"
                    )
                result = self.setting_index.grant_document(
                    doc_id,
                    knowledge=knowledge if knowledge != "inherit" else "gated",
                    evidence=str(data.get("evidence") or "") or None,
                )
                return ok({"result": result})
            if data.get("chunk_uid"):
                grant_ok = self.setting_index.grant_chunk(
                    doc_id,
                    knowledge=knowledge,
                    observable_cues=(
                        str(data.get("observable_cues") or "").strip() or None
                    ),
                    evidence=str(data.get("evidence") or "") or None,
                    chunk_uid=str(data["chunk_uid"]),
                )
                return ok(
                    {
                        "result": {
                            "doc_id": doc_id,
                            "chunk_uid": str(data["chunk_uid"]),
                            "ok": grant_ok,
                        }
                    }
                )
            result = {
                "doc_id": doc_id,
                "chunk_index": int(data["chunk_index"]),
                "ok": self.setting_index.grant_chunk(
                    doc_id,
                    int(data["chunk_index"]),
                    knowledge=knowledge,
                    observable_cues=(
                        str(data.get("observable_cues") or "").strip() or None
                    ),
                    evidence=str(data.get("evidence") or "") or None,
                ),
            }
            return ok({"result": result})
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    # ---------- v0.4.0 剧情自动解锁 ----------
    @property
    def unlock_service(self):
        return getattr(self.plugin, "unlock_service", None)

    async def unlocks_list(self):
        try:
            limit = qint("limit", 30, 1, 200)
            offset = qint("offset", 0, 0, 100000)
            doc_id = str(request.args.get("doc_id") or "").strip() or None
            runs = self.db.list_unlock_runs(limit=limit, offset=offset)
            rows = self.db.list_setting_unlocks(
                doc_id=doc_id, limit=min(limit, 100), offset=offset
            )
            items: list[dict[str, Any]] = []
            for row in rows:
                chunks = self.db.setting_chunks_by_hash(
                    str(row["doc_id"]), str(row["content_hash"])
                )
                head = chunks[0] if chunks else {}
                items.append(
                    {
                        "id": row["id"],
                        "doc_id": row["doc_id"],
                        "doc_title": str(head.get("doc_title") or ""),
                        "heading": str(head.get("heading") or ""),
                        "excerpt": str(head.get("text") or "")[:160],
                        "plot_id": row["plot_id"],
                        "run_key": row["run_key"],
                        "session": row.get("session"),
                        "quote": row.get("quote"),
                        "score": row.get("score"),
                        "judge": row.get("judge"),
                        "from_status": row.get("from_status"),
                        "created_at": row.get("created_at"),
                        "revoked_at": row.get("revoked_at"),
                    }
                )
            return ok(
                {
                    "enabled": bool(self.settings.get("auto_unlock_enabled", True)),
                    "runs": runs,
                    "unlocks": items,
                    "total_runs": self.db.count_unlock_runs(),
                    "total_unlocks": self.db.count_setting_unlocks(),
                }
            )
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def unlocks_run(self):
        try:
            service = self.unlock_service
            if service is None:
                return err("自动解锁未初始化")
            data = await body()
            text = str(data.get("text") or "").strip()
            if len(text) < 30:
                return err("剧情文本太短（至少 30 字）")
            plot_id = str(data.get("plot_id") or "").strip() or f"api:{now_iso()}"
            result = await service.handle_payload(
                {
                    "schema": 1,
                    "plot_id": plot_id,
                    "session": str(data.get("session") or "").strip() or None,
                    "source": "api",
                    "completion_evidence": {
                        "from_status": "manual",
                        "to_status": "completed",
                    },
                    "text": text,
                }
            )
            if str(result.get("status")) in ("rejected", "failed"):
                return err(f"{result.get('status')}: {result.get('error')}")
            return ok(result)
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def unlocks_revoke(self):
        try:
            if self.setting_index is None:
                return err("设定索引未初始化")
            data = await body()
            run_key = str(data.get("run_key") or "").strip()
            if not run_key:
                return err("缺少 run_key")
            return ok(self.setting_index.revoke_unlock_run(run_key=run_key))
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def settings_event(self):
        try:
            if self.setting_index is None:
                return err("设定索引未初始化")
            data = await body()
            doc_id = str(data.get("doc_id") or "").strip()
            status = str(data.get("event_status") or "").strip()
            if not doc_id or data.get("chunk_index") is None or not status:
                return err("需要 doc_id、chunk_index 和 event_status")
            ok_flag = self.setting_index.set_event_status(
                doc_id,
                int(data["chunk_index"]),
                status,
                evidence=str(data.get("evidence") or "") or None,
            )
            return ok(
                {"ok": ok_flag, "documents": self.setting_index.document_status()}
            )
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    # ---------- 设置 ----------
    async def settings_get(self):
        try:
            # 每次打开页面都从 AstrBot 插件配置重新读取，确保面板与页面一致。
            self.settings.reload()
            return ok(
                {
                    "values": self.settings.as_dict(),
                    "defaults": self.settings.defaults,
                    "fields": self.settings.editable_fields(),
                }
            )
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def settings_save(self):
        try:
            data = await body()
            if "embedding_model" in data and str(data["embedding_model"]) not in ("bge-m3", "bge-m3:latest"):
                return err("Embedding 模型必须是 bge-m3")
            if "embedding_dim" in data and int(data["embedding_dim"]) != 1024:
                return err("bge-m3 的向量维度必须是 1024")
            values = self.settings.update(data)
            self.retriever.invalidate()
            return ok(values)
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def settings_reset(self):
        try:
            values = self.settings.reset_override()
            self.retriever.invalidate()
            return ok(values)
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    # ---------- 备份 ----------
    async def backup_list(self):
        try:
            return ok({"items": self.plugin.backup.list()})
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def backup_create(self):
        try:
            data = await body()
            item = self.plugin.backup.create(
                str(data.get("label") or "manual"),
                keep=int(self.settings.get("backup_keep") or 10),
            )
            return ok(item)
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def backup_restore(self):
        try:
            data = await body()
            name = str(data.get("name") or "")
            if self.plugin.extractor is not None:
                await self.plugin.extractor.stop()
            # v0.3.6（DEF-1）：restore() 内部在数据库副本替换完成后才返回；
            # 抛异常即代表恢复失败，不会走到下面的缓存失效与 ok()。
            result = self.plugin.backup.restore(
                name, keep=int(self.settings.get("backup_keep") or 10)
            )
            self.settings.reload()
            if self.plugin.persona_store is not None:
                self.plugin.persona_store.ensure_seeded()
            # v0.3.7（DEF-5）：数据库快照被整体替换后，所有依赖旧快照的内存态
            # 缓存都必须失效。**主责已下沉**到 BackupManager.restore()（直调底层
            # 接口也安全）；这里仅在底层没有报告「已失效」时补做一次防御性处理，
            # 避免重复失效带来的重复副作用。
            if not result.get("cache_invalidated"):
                self.plugin.invalidate_setting_caches("backup_restore_defensive")
            if self.plugin.extractor is not None:
                await self.plugin.extractor.start()
            return ok(result)
        except Exception as exc:  # noqa: BLE001
            try:
                if self.plugin.extractor is not None:
                    await self.plugin.extractor.start()
            except Exception:
                pass
            return err(str(exc))

    # ---------- 导出 ----------
    async def export_memories(self):
        try:
            memories = self.db.all_memories_for_export()
            return ok(
                {
                    "exported_at": now_iso(),
                    "count": len(memories),
                    "items": memories,
                }
            )
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

"""独立管理页面的后端 API（Story 1.3.0）。"""

from __future__ import annotations

import logging
import shutil
import uuid
from typing import Any

from quart import request

from .paths import IdentityError, require_prod_identity
from .scene_brief import build_scene_brief

PLUGIN_NAME = "astrbot_plugin_mama_story"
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


class StoryPageAPI:
    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin

    @property
    def router(self):
        return self.plugin._router

    @property
    def service(self):
        return self.plugin._service

    @property
    def growth(self):
        return self.plugin._growth

    def register_routes(self, context: Any) -> None:
        def reg(route: str, handler: Any, methods: list[str], desc: str) -> None:
            context.register_web_api(f"{PREFIX}{route}", handler, methods, desc)

        reg("/overview", self.overview, ["GET"], "Story overview")
        reg("/stories/list", self.stories_list, ["GET"], "Story list")
        reg("/stories/create", self.stories_create, ["POST"], "Story create")
        reg("/stories/switch", self.stories_switch, ["POST"], "Story switch")
        reg("/stories/rename", self.stories_rename, ["POST"], "Story rename")
        reg("/stories/archive", self.stories_archive, ["POST"], "Story archive")
        reg("/stories/restore", self.stories_restore, ["POST"], "Story restore archive")
        reg("/stories/delete", self.stories_delete, ["POST"], "Story delete")
        reg("/stories/bind_script", self.stories_bind_script, ["POST"], "Story bind script")
        reg("/stories/detail", self.stories_detail, ["GET"], "Story detail & summary")
        reg("/snapshots/create", self.snapshots_create, ["POST"], "Story snapshot create")
        reg("/snapshots/restore", self.snapshots_restore, ["POST"], "Story snapshot restore")
        reg("/growth/status", self.growth_status, ["GET"], "Story growth status & proposals")
        reg("/growth/approval", self.growth_approval, ["POST"], "Story growth approval switch")
        reg("/growth/decide", self.growth_decide, ["POST"], "Story growth decide proposal")
        reg("/growth/revoke", self.growth_revoke, ["POST"], "Story growth revoke proposal")
        reg("/growth/reflect", self.growth_reflect, ["POST"], "Story growth manual reflect")

    def _known_umo_map(self) -> dict[str, str]:
        mapping: dict[str, str] = {}
        try:
            from .atomic import read_json
            from .paths import session_hash_for
            if self.plugin._layout is not None:
                path = self.plugin._layout.data_root / "known_umos.json"
                if path.exists():
                    raw = read_json(path)
                    if isinstance(raw, dict):
                        for k, v in raw.items():
                            if isinstance(v, str) and v.strip() and not self.plugin._is_blocked_umo(v):
                                mapping[str(k)] = v.strip()
            if self.growth is not None:
                meta = self.growth.memory.context.get_registered_star("astrbot_plugin_mama_memory")
                star_cls = getattr(meta, "star_cls", None) if meta is not None else None
                inst = getattr(star_cls, "_instance", None) if star_cls is not None else None
                db = getattr(inst, "db", None) if inst is not None else None
                if db is not None and callable(getattr(db, "list_sessions", None)):
                    for row in db.list_sessions() or []:
                        u = str(row.get("umo") or "").strip()
                        if u and ":" in u and not self.plugin._is_blocked_umo(u):
                            mapping.setdefault(session_hash_for(u), u)
        except Exception:
            _LOG.warning("Failed to load known UMO map", exc_info=True)
        return mapping

    async def _list_sessions(self) -> list[dict[str, Any]]:
        if self.router is None:
            return []
        umo_map = self._known_umo_map()
        async with self.router.lock.acquire():
            sessions = self.router._read_all_locked()
        items: list[dict[str, Any]] = []
        seen_umos: set[str] = set()
        for binding in sessions.values():
            umo = umo_map.get(binding.session_hash, "")
            if not umo:
                continue
            seen_umos.add(umo)
            items.append(
                {
                    "umo": umo,
                    "session_hash": binding.session_hash,
                    "active_story_id": binding.prod_story_id,
                    "updated_at": binding.updated_at,
                }
            )
        for sh, umo in umo_map.items():
            if umo not in seen_umos:
                items.append(
                    {
                        "umo": umo,
                        "session_hash": sh,
                        "active_story_id": None,
                        "updated_at": "",
                    }
                )
        items.sort(key=lambda x: str(x.get("updated_at") or ""), reverse=True)
        return items

    async def _resolve_umo(self, explicit_umo: str | None = None) -> str:
        raw = str(explicit_umo or "").strip()
        if raw:
            if self.plugin._is_blocked_umo(raw):
                raise IdentityError("ENTRY_NOT_SUPPORTED", "该平台已屏蔽")
            return require_prod_identity(raw)
        sessions = await self._list_sessions()
        if not sessions:
            raise IdentityError("IDENTITY_MISSING", "暂无私聊会话记录，请先在 QQ 私聊发送一条消息或「妈妈故事 状态」。")
        return require_prod_identity(sessions[0]["umo"])

    async def overview(self):
        try:
            sessions = await self._list_sessions()
            umo = str(request.args.get("umo") or "").strip()
            if not umo and sessions:
                umo = sessions[0]["umo"]
            active_script_id = None
            memory_ok = False
            if self.growth is not None:
                ping = self.growth.memory.ping()
                memory_ok = ping.get("code") == "OK"
                if not memory_ok:
                    meta = self.growth.memory.context.get_registered_star("astrbot_plugin_mama_memory")
                    star_cls = getattr(meta, "star_cls", None) if meta is not None else None
                    inst = getattr(star_cls, "_instance", None) if star_cls is not None else None
                    memory_ok = bool(inst and getattr(inst, "_initialized", False))
                active_script_id = self.growth.memory.get_active_script_id()
            return ok(
                {
                    "version": "1.3.0",
                    "sessions": sessions,
                    "current_umo": umo,
                    "memory_ok": memory_ok,
                    "active_script_id": active_script_id,
                    "growth_enabled": bool(self.growth and self.growth.enabled),
                    "improv_outline_enabled": bool(
                        getattr(self.plugin, "_improv_outline_enabled", lambda: False)()
                    ),
                    "writing_materials_enabled": bool(
                        getattr(self.plugin, "_writing_materials_enabled", lambda: False)()
                    ),
                    "writing_materials_count": int(
                        getattr(self.plugin, "get_writing_materials_count", lambda: 0)()
                    ),
                }
            )
        except Exception as exc:  # noqa: BLE001
            _LOG.exception("Story page overview failed")
            return err(str(exc))

    async def stories_list(self):
        try:
            if self.router is None or self.service is None:
                return err("Story 服务未就绪")
            umo = await self._resolve_umo(request.args.get("umo"))
            workspace = await self.router.workspace_for(umo)
            binding = await self.router.get_binding(umo)
            result = await self.service.list_stories(workspace)
            if not result.ok:
                return err(result.message or result.code)
            return ok(
                {
                    "umo": umo,
                    "active_story_id": binding.prod_story_id,
                    "stories": result.data.get("stories") or [],
                }
            )
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def stories_create(self):
        try:
            if self.router is None or self.service is None:
                return err("Story 服务未就绪")
            data = await body()
            umo = await self._resolve_umo(data.get("umo"))
            title = str(data.get("title") or "").strip()
            if not title:
                return err("请填写故事标题")
            script_id = str(data.get("script_id") or "").strip()
            if not script_id and self.growth is not None:
                script_id = self.growth.memory.get_active_script_id() or ""
            switch = bool(data.get("switch", True))
            workspace = await self.router.workspace_for(umo)
            result = await self.service.create_story(
                workspace, title, switch=switch, script_id=script_id or None
            )
            if not result.ok:
                return err(result.message or result.code)
            return ok(result.data)
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def stories_switch(self):
        try:
            if self.router is None:
                return err("Story 服务未就绪")
            data = await body()
            umo = await self._resolve_umo(data.get("umo"))
            story_id = str(data.get("story_id") or "").strip()
            if not story_id:
                return err("缺少 story_id")
            workspace = await self.router.workspace_for(umo)
            result = await self.router.switch_story(workspace, story_id)
            if not result.ok:
                return err(result.message or result.code)
            return ok({"story_id": story_id})
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def stories_rename(self):
        try:
            if self.router is None or self.service is None:
                return err("Story 服务未就绪")
            data = await body()
            umo = await self._resolve_umo(data.get("umo"))
            title = str(data.get("title") or "").strip()
            if not title:
                return err("请填写新标题")
            story_id = str(data.get("story_id") or "").strip() or None
            workspace = await self.router.workspace_for(umo)
            scope = (
                self.router.context_for_story(workspace, story_id)
                if story_id
                else await self.router.resolve(umo)
            )
            if hasattr(scope, "ok") and not scope.ok:
                return err(scope.message or scope.code)
            result = await self.service.rename_story(scope, title)
            if not result.ok:
                return err(result.message or result.code)
            return ok(result.data)
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def stories_archive(self):
        try:
            if self.router is None or self.service is None:
                return err("Story 服务未就绪")
            data = await body()
            umo = await self._resolve_umo(data.get("umo"))
            story_id = str(data.get("story_id") or "").strip() or None
            workspace = await self.router.workspace_for(umo)
            scope = (
                self.router.context_for_story(workspace, story_id)
                if story_id
                else await self.router.resolve(umo)
            )
            if hasattr(scope, "ok") and not scope.ok:
                return err(scope.message or scope.code)
            result = await self.service.archive_story(scope)
            if not result.ok:
                return err(result.message or result.code)
            await self.router.clear_active_binding(umo, scope)
            return ok({"story_id": scope.story_id, "archived": True})
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def stories_restore(self):
        try:
            if self.router is None or self.service is None:
                return err("Story 服务未就绪")
            data = await body()
            umo = await self._resolve_umo(data.get("umo"))
            story_id = str(data.get("story_id") or "").strip()
            if not story_id:
                return err("缺少 story_id")
            workspace = await self.router.workspace_for(umo)
            result = await self.service.restore_archived_story(workspace, story_id=story_id)
            if not result.ok:
                return err(result.message or result.code)
            return ok({"story_id": story_id, "restored": True})
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))


    async def stories_delete(self):
        try:
            if self.router is None or self.service is None:
                return err("Story 服务未就绪")
            data = await body()
            umo = await self._resolve_umo(data.get("umo"))
            story_id = str(data.get("story_id") or "").strip()
            if not story_id:
                return err("缺少 story_id")
            workspace = await self.router.workspace_for(umo)
            scope = self.router.context_for_story(workspace, story_id)
            binding = await self.router.get_binding(umo)
            was_active = binding.prod_story_id == story_id
            if was_active:
                await self.router.clear_active_binding(umo, scope)
            if callable(getattr(self.service, "_invalidate_view_cache", None)):
                self.service._invalidate_view_cache(scope.story_root)
            # 故事清掉，挂在同一剧本上的日记也一并清掉（仅当没有其他故事共用该剧本）。
            script_id = ""
            delete_diary = False
            try:
                viewed = await self.service.view_story(workspace, story_id)
                if viewed.ok:
                    script_id = str(viewed.data["view"].meta.script_id or "")
                listed = await self.service.list_stories(workspace)
                if script_id and listed.ok:
                    other_same = any(
                        str(item.get("story_id") or "") != story_id
                        and str(item.get("script_id") or "") == script_id
                        for item in (listed.data.get("stories") or [])
                    )
                    delete_diary = not other_same
                elif script_id:
                    delete_diary = True
            except Exception:
                _LOG.warning("Failed to resolve story script before delete", exc_info=True)
            if scope.story_root.exists():
                shutil.rmtree(scope.story_root)
            memory_reset = None
            diary_deleted = False
            if delete_diary and script_id:
                reset_res = self.plugin.reset_memory_story_state(umo, script_id, story_id)
                memory_reset = reset_res
                diary_deleted = reset_res.get("code") in {"SAVED", "ALREADY_SAVED"}
                if not diary_deleted:
                    _LOG.warning(
                        "Story %s deleted but memory/diary cleanup failed: %s",
                        story_id,
                        reset_res.get("reason") or reset_res.get("code"),
                    )
            host_context_cleared = None
            if was_active:
                host_context_cleared = await self.plugin.clear_host_conversation(umo)
            return ok(
                {
                    "story_id": story_id,
                    "deleted": True,
                    "script_id": script_id,
                    "diary_deleted": diary_deleted,
                    "memory_reset": memory_reset,
                    "host_context_cleared": host_context_cleared,
                }
            )
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def stories_bind_script(self):
        try:
            if self.router is None or self.service is None:
                return err("Story 服务未就绪")
            data = await body()
            umo = await self._resolve_umo(data.get("umo"))
            story_id = str(data.get("story_id") or "").strip() or None
            script_id = str(data.get("script_id") or "").strip()
            if not script_id and self.growth is not None:
                script_id = self.growth.memory.get_active_script_id() or ""
            if not script_id:
                return err("当前 Memory 没有亮绿灯启用的剧本，请先在 Memory 启用剧本或填写 script_id")
            workspace = await self.router.workspace_for(umo)
            scope = workspace if story_id else await self.router.resolve(umo)
            if hasattr(scope, "ok") and not scope.ok:
                return err(scope.message or scope.code)
            result = await self.service.bind_script(scope, script_id, story_id=story_id)
            if not result.ok:
                return err(result.message or result.code)
            return ok(result.data)
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def stories_detail(self):
        try:
            if self.router is None or self.service is None:
                return err("Story 服务未就绪")
            umo = await self._resolve_umo(request.args.get("umo"))
            story_id = str(request.args.get("story_id") or "").strip() or None
            workspace = await self.router.workspace_for(umo)
            scope = (
                self.router.context_for_story(workspace, story_id)
                if story_id
                else await self.router.resolve(umo)
            )
            if hasattr(scope, "ok") and not scope.ok:
                return err(scope.message or scope.code)
            view_res = await self.service.load_view(scope)
            if not view_res.ok:
                return err(view_res.message or view_res.code)
            view = view_res.data["view"]
            snap_res = await self.service.list_snapshots(scope)
            snapshots = snap_res.data.get("snapshots", []) if snap_res.ok else []
            meta = view.meta
            improv = {}
            getter = getattr(self.plugin, "get_improv_outline", None)
            if callable(getter):
                try:
                    improv = getter(str(meta.story_id)) or {}
                except Exception:
                    improv = {}
            memory_script_id = ""
            if self.growth is not None:
                try:
                    memory_script_id = self.growth.memory.get_active_script_id() or ""
                except Exception:
                    memory_script_id = ""
            scene_brief = build_scene_brief(
                view,
                improv_outline=str(improv.get("outline") or ""),
                memory_script_id=memory_script_id,
            )
            scene_brief["improv"] = improv
            writing_guide: dict[str, Any] = {
                "enabled": False,
                "total": 0,
                "last_hits": {"names": [], "items": [], "turn_id": "", "at": ""},
            }
            try:
                enabled_fn = getattr(self.plugin, "_writing_materials_enabled", None)
                count_fn = getattr(self.plugin, "get_writing_materials_count", None)
                hits_fn = getattr(self.plugin, "get_last_writing_hits", None)
                writing_guide = {
                    "enabled": bool(enabled_fn()) if callable(enabled_fn) else False,
                    "total": int(count_fn()) if callable(count_fn) else 0,
                    "last_hits": (
                        hits_fn(str(meta.story_id))
                        if callable(hits_fn)
                        else {"names": [], "items": [], "turn_id": "", "at": ""}
                    ),
                }
            except Exception:
                _LOG.warning("Story writing materials status lookup failed", exc_info=True)
            return ok(
                {
                    "story_id": meta.story_id,
                    "title": meta.title,
                    "status": meta.status.value,
                    "turn_count": meta.turn_count,
                    "script_id": meta.script_id,
                    "generation": view.generation,
                    "revision": view.revision,
                    "summary": view.summary or {},
                    "scene_brief": scene_brief,
                    "writing_guide": writing_guide,
                    # 兼容旧客户端字段；页面已改为「摘要与联动」，不再展示快照入口。
                    "snapshots": snapshots,
                }
            )
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def snapshots_create(self):
        try:
            if self.router is None or self.service is None:
                return err("Story 服务未就绪")
            data = await body()
            umo = await self._resolve_umo(data.get("umo"))
            label = str(data.get("label") or "").strip()
            scope = await self.router.resolve(umo)
            if hasattr(scope, "ok") and not scope.ok:
                return err(scope.message or scope.code)
            result = await self.service.create_snapshot(scope, label)
            if not result.ok:
                return err(result.message or result.code)
            return ok(result.data)
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def snapshots_restore(self):
        try:
            if self.router is None or self.service is None:
                return err("Story 服务未就绪")
            data = await body()
            umo = await self._resolve_umo(data.get("umo"))
            snapshot_id = str(data.get("snapshot_id") or "").strip()
            if not snapshot_id:
                return err("缺少 snapshot_id")
            scope = await self.router.resolve(umo)
            if hasattr(scope, "ok") and not scope.ok:
                return err(scope.message or scope.code)
            result = await self.service.restore_snapshot(scope, snapshot_id, confirmed=True)
            if not result.ok:
                return err(result.message or result.code)
            return ok(result.data)
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def growth_status(self):
        try:
            if self.growth is None:
                return err("成长服务未初始化")
            umo = await self._resolve_umo(request.args.get("umo"))
            status_filter = str(request.args.get("status") or "").strip() or None
            approval_res = self.growth.memory.call("get_persona_approval", umo)
            approval_enabled = True
            if approval_res.get("code") == "OK":
                approval_enabled = bool((approval_res.get("data") or {}).get("enabled", True))
            list_res = self.growth.memory.call(
                "list_persona_proposals", umo, status=status_filter, limit=50
            )
            items = list((list_res.get("data") or {}).get("items") or []) if list_res.get("code") == "OK" else []
            last_reflection: dict[str, Any] = {}
            try:
                last_reflection = await self.growth.get_reflection_state(umo)
            except Exception:
                _LOG.warning("Story growth reflection state lookup failed", exc_info=True)
            return ok(
                {
                    "umo": umo,
                    "growth_enabled": bool(self.growth.enabled),
                    "approval_required": approval_enabled,
                    "proposals": items,
                    "last_reflection": last_reflection,
                    "memory_error": None if list_res.get("code") == "OK" else list_res.get("reason") or list_res.get("code"),
                }
            )
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def growth_approval(self):
        try:
            if self.growth is None:
                return err("成长服务未初始化")
            data = await body()
            umo = await self._resolve_umo(data.get("umo"))
            enabled = bool(data.get("enabled", True))
            key = f"web_approval:{'on' if enabled else 'off'}:{uuid.uuid4().hex[:10]}"
            result = self.growth.memory.call("set_persona_approval", umo, enabled, key)
            if result.get("code") not in {"SAVED", "ALREADY_SAVED"}:
                return err(result.get("reason") or result.get("code") or "切换审批模式失败")
            return ok({"approval_required": enabled})
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def growth_decide(self):
        try:
            if self.growth is None:
                return err("成长服务未初始化")
            data = await body()
            umo = await self._resolve_umo(data.get("umo"))
            proposal_id = str(data.get("proposal_id") or "").strip()
            decision = str(data.get("decision") or "").strip()
            if not proposal_id or decision not in {"approve", "reject"}:
                return err("参数错误：需要 proposal_id 和 decision(approve/reject)")
            key = f"web_decide:{proposal_id}:{uuid.uuid4().hex[:10]}"
            result = self.growth.memory.call("decide_persona_proposal", umo, proposal_id, decision, key)
            if result.get("code") not in {"SAVED", "ALREADY_SAVED"}:
                return err(result.get("reason") or result.get("code") or "审批失败")
            return ok(result.get("data") or {})
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def growth_revoke(self):
        try:
            if self.growth is None:
                return err("成长服务未初始化")
            data = await body()
            umo = await self._resolve_umo(data.get("umo"))
            proposal_id = str(data.get("proposal_id") or "").strip()
            if not proposal_id:
                return err("缺少 proposal_id")
            key = f"web_revoke:{proposal_id}:{uuid.uuid4().hex[:10]}"
            result = self.growth.memory.call("revoke_persona_change", umo, proposal_id, key)
            if result.get("code") not in {"SAVED", "ALREADY_SAVED"}:
                return err(result.get("reason") or result.get("code") or "撤回失败")
            return ok(result.get("data") or {})
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

    async def growth_reflect(self):
        try:
            if self.growth is None:
                return err("成长服务未初始化")
            if not self.growth.enabled:
                return err("成长功能未开启，请先在 Story 插件配置中开启 growth_enabled")
            data = await body()
            umo = await self._resolve_umo(data.get("umo"))
            tenant = umo.split(":")[0]
            sender = umo.split(":")[2]
            msg = await self.growth._manual_reflect(umo, tenant, sender, f"web:{uuid.uuid4().hex[:8]}")
            return ok({"message": msg})
        except Exception as exc:  # noqa: BLE001
            return err(str(exc))

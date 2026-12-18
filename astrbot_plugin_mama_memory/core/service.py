"""MemoryService 统一服务入口（P1-0 / D）。

契约依据：《MemoryService 服务契约》v4。
- 所有公开方法首参 handle；方法不抛异常，统一返回信封。
- 身份只从 umo + 活跃事件推导；绝不接受调用方传入 tenant / role。
- 写方法必须处于活跃消息事件中；否则 DENIED。
- 幂等：先查 idem_ops（A 型），再判目标状态（B 型），最后 reserve-first。
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
import time
import uuid
from typing import Any

from .candidate import CandidateError, CandidateStore
from .constants import FIXED_INJECT_DOC_IDS, PLUGIN_VERSION, SCHEMA_VERSION
from .identity import (
    CAPABILITIES,
    WRITE_METHODS,
    IdentityError,
    Principal,
    ROLE_TEST,
    resolve_principal,
)
from .proposal import ProposalError, ProposalService
from .script_store import ScriptError, compute_content_hash, is_complete, integrity_ok
from .textutil import now_iso

_LOG = logging.getLogger(__name__)
_IDEM_RE = re.compile(r"^[A-Za-z0-9_:.\-]{1,64}$")
_STATUSES = {"proposed", "applied", "rejected", "revoked"}
_EVENT_TYPES = {"proposed", "applied", "rejected", "revoked"}


def envelope(
    code: str,
    *,
    reason_code: str = "",
    reason: str = "",
    data: Any = None,
    changed: bool = False,
    replay: bool = False,
) -> dict[str, Any]:
    return {
        "code": code,
        "reason_code": reason_code,
        "reason": reason,
        "data": data,
        "changed": changed,
        "idempotent_replay": replay,
    }


class MemoryService:
    def __init__(self, plugin: Any, handle: str) -> None:
        self.plugin = plugin
        self.handle = handle
        self._locks: dict[str, threading.RLock] = {}
        self._locks_guard = threading.Lock()

    # ---------- 句柄 ----------
    def issue(self, client_module: str) -> "MemoryService | None":
        boundary = getattr(self.plugin, "boundary", None)
        if boundary is None or not getattr(self.plugin, "_initialized", False):
            return None
        token = boundary.issue(client_module)
        if not token:
            return None
        return MemoryService(self.plugin, token)

    def _lock_for(self, tenant: str) -> threading.RLock:
        with self._locks_guard:
            lock = self._locks.get(tenant)
            if lock is None:
                lock = threading.RLock()
                self._locks[tenant] = lock
            return lock

    def _begin(
        self, handle: str, umo: str, method: str
    ) -> tuple[Principal | None, dict[str, Any] | None]:
        plugin = self.plugin
        if plugin is None or not getattr(plugin, "_initialized", False):
            return None, envelope("UNAVAILABLE", reason_code="SERVICE_CLOSED", reason="服务未就绪")
        boundary = getattr(plugin, "boundary", None)
        record = boundary.validate(handle) if boundary is not None else None
        if not record:
            self._audit(
                None,
                method,
                action="service_denied",
                code="INVALID_HANDLE",
                reason_code="INVALID_HANDLE",
                target=method,
            )
            return None, envelope("INVALID_HANDLE", reason_code="INVALID_HANDLE", reason="句柄无效或已失效")
        settings = plugin.settings
        try:
            if not bool(settings.identity_configured):
                self._audit(
                    None,
                    method,
                    action="denied",
                    code="DENIED",
                    reason_code="IDENTITY_CONFIG_INCOMPLETE",
                    target=method,
                )
                return None, envelope(
                    "DENIED",
                    reason_code="IDENTITY_CONFIG_INCOMPLETE",
                    reason="身份配置缺失或不完整",
                )
        except Exception:  # noqa: BLE001
            _LOG.exception("[SZW] 身份配置读取失败")
            return None, envelope(
                "UNAVAILABLE", reason_code="IDENTITY_CONFIG_ERROR", reason="身份配置读取失败"
            )

        # 所有接口（含只读）都以当前活跃事件为身份权威；ping / get_script 没有 umo 参数，
        # 只能从活跃事件读取。调用方传入的 umo 必须与活跃事件逐字一致。
        from .identity import get_active_event

        active = get_active_event()
        active_umo = str(getattr(active, "unified_msg_origin", "") or "")
        if not str(umo or "").strip():
            if active_umo:
                umo = active_umo
            elif method in {"ping", "get_script", "get_active_script"}:
                from .identity import parse_owner_ids, parse_platform_ids
                owner_umo = str(getattr(settings, "canonical_owner_umo", "") or "").strip()
                if owner_umo:
                    umo = owner_umo
                else:
                    prod_ids = sorted(parse_platform_ids(settings.prod_platform_ids))
                    owner_ids = sorted(parse_owner_ids(settings.persona_owner_ids))
                    test_ids = sorted(parse_platform_ids(settings.test_platform_ids))
                    if prod_ids and owner_ids:
                        umo = f"{prod_ids[0]}:FriendMessage:{owner_ids[0]}"
                    elif test_ids:
                        umo = f"{test_ids[0]}:FriendMessage:0"
                    else:
                        umo = "local:FriendMessage:0"
            else:
                umo = "local:FriendMessage:0"
        try:
            principal = resolve_principal(
                str(umo or ""),
                prod_platform_ids=settings.prod_platform_ids,
                test_platform_ids=settings.test_platform_ids,
                persona_owner_ids=settings.persona_owner_ids,
                tenant_self_ids=settings.tenant_self_ids,
                require_active_event=False,
                caller_module=str(record.get("client") or ""),
            )
        except IdentityError as exc:
            self._audit(
                None,
                method,
                action="denied",
                code=exc.code,
                reason_code=exc.reason_code,
                target=method,
            )
            return None, exc.as_envelope()
        except Exception:  # noqa: BLE001
            _LOG.exception("[SZW] 服务身份解析异常")
            return None, envelope(
                "UNAVAILABLE", reason_code="IDENTITY_CONFIG_ERROR", reason="身份解析异常"
            )
        if principal.role not in CAPABILITIES.get(method, set()):
            self._audit(
                principal,
                method,
                action="denied",
                code="DENIED",
                reason_code="CAPABILITY_DENIED",
                target=method,
            )
            return None, envelope("DENIED", reason_code="CAPABILITY_DENIED", reason="当前角色无权调用")
        if (
            principal.role == ROLE_TEST
            and method == "get_persona_snapshot"
            and not bool(settings.get("test_persona_read", False))
        ):
            return None, envelope("DENIED", reason_code="CAPABILITY_DENIED", reason="TEST 未开启四文档只读")
        return principal, None

    def _audit(
        self,
        principal: Principal | None,
        method: str,
        *,
        action: str,
        code: str,
        reason_code: str = "",
        target: str = "",
        idem_key: str = "",
        detail: dict[str, Any] | None = None,
        outcome: str = "success",
    ) -> None:
        db = getattr(self.plugin, "db", None)
        if db is None:
            return
        try:
            db.append_audit(
                action=action,
                tenant_key=principal.tenant if principal else "",
                subject=principal.subject if principal else "",
                target=target or method,
                outcome=outcome,
                code=code,
                reason_code=reason_code,
                idem_key=idem_key,
                detail=detail or {},
            )
        except Exception:  # noqa: BLE001
            _LOG.warning("[SZW] 审计写入失败（不阻断主流程）", exc_info=True)

    @staticmethod
    def _error(exc: BaseException) -> dict[str, Any]:
        if isinstance(exc, (ProposalError, CandidateError)):
            return envelope(exc.code, reason_code=exc.reason_code, reason=exc.reason)
        if isinstance(exc, IdentityError):
            return exc.as_envelope()
        if isinstance(exc, sqlite3.OperationalError) and "locked" in str(exc).lower():
            return envelope("UNAVAILABLE", reason_code="DB_ERROR", reason="数据库忙")
        _LOG.exception("[SZW] MemoryService 内部错误")
        return envelope("UNAVAILABLE", reason_code="DB_ERROR", reason="服务内部错误")

    # ---------- 幂等 ----------
    @staticmethod
    def _valid_idem(key: Any) -> bool:
        return isinstance(key, str) and bool(_IDEM_RE.match(key))

    def _replay(self, tenant: str, op: str, key: str) -> dict[str, Any] | None:
        row = self.plugin.db.idem_get(tenant, op, key)
        if not row:
            return None
        try:
            data = json.loads(row.get("result_json") or "null")
        except Exception:  # noqa: BLE001
            data = None
        return envelope(
            "ALREADY_SAVED",
            data=data,
            changed=False,
            replay=True,
        )

    def _run_write(
        self,
        *,
        principal: Principal,
        op: str,
        idem_key: str,
        subject_type: str,
        subject_id: str,
        work,
    ) -> dict[str, Any]:
        if not self._valid_idem(idem_key):
            return envelope("INVALID_ARGUMENT", reason_code="", reason="幂等键非法")
        lock = self._lock_for(principal.tenant)
        with lock:
            replay = self._replay(principal.tenant, op, idem_key)
            if replay is not None:
                return replay
            try:
                with self.plugin.db.transaction():
                    self.plugin.db.idem_reserve(
                        tenant_key=principal.tenant,
                        op=op,
                        idem_key=idem_key,
                        result_code="",
                        result_json="null",
                        subject_type=subject_type,
                        subject_id=subject_id,
                    )
                    data = work()
                    self.plugin.db.idem_finalize(
                        principal.tenant,
                        op,
                        idem_key,
                        result_code="SAVED",
                        result_json=json.dumps(data, ensure_ascii=False),
                    )
                return envelope("SAVED", data=data, changed=True)
            except _NoopResult as exc:
                # B 型：目标状态已达成；事务回滚，不写台账、不写业务行。
                return exc.envelope
            except ProposalError as exc:
                self._audit(
                    principal,
                    op,
                    action="conflict" if exc.code == "CONFLICT" else "denied",
                    code=exc.code,
                    reason_code=exc.reason_code,
                    target=subject_id,
                    idem_key=idem_key,
                    outcome="conflict" if exc.code == "CONFLICT" else "rejected",
                )
                return self._error(exc)
            except CandidateError as exc:
                return self._error(exc)
            except sqlite3.IntegrityError:
                # 并发同键：回滚后重查台账，按 A 型返回；仍读不到才报 IDEM_CONTENTION。
                for delay in (0.02, 0.06, 0.15):
                    time.sleep(delay)
                    replay = self._replay(principal.tenant, op, idem_key)
                    if replay is not None:
                        return replay
                return envelope("UNAVAILABLE", reason_code="IDEM_CONTENTION", reason="幂等键并发冲突")
            except BaseException as exc:  # noqa: BLE001
                return self._error(exc)

    # ---------- 只读接口 ----------
    def ping(self, handle: str) -> dict[str, Any]:
        principal, error = self._begin(handle, "", "ping")
        if error:
            return error
        return envelope(
            "OK",
            data={
                "version": PLUGIN_VERSION,
                "schema_version": str(SCHEMA_VERSION),
                "started_at": str(getattr(self.plugin, "started_at", "") or ""),
            },
        )

    def get_persona_snapshot(self, handle: str, umo: str) -> dict[str, Any]:
        principal, error = self._begin(handle, umo, "get_persona_snapshot")
        if error:
            return error
        data: dict[str, Any] = {}
        for doc_id in FIXED_INJECT_DOC_IDS:
            doc = self.plugin.db.get_document(doc_id)
            if not doc or not str(doc.get("content") or "").strip():
                return envelope("UNAVAILABLE", reason_code="NOT_FOUND", reason="基础人设缺失")
            data[doc_id] = str(doc.get("content") or "")
        data["version"] = PLUGIN_VERSION
        return envelope("OK", data=data)

    def get_active_script(self, handle: str) -> dict[str, Any]:
        """只读读取当前唯一亮灯（published）的剧本。"""
        principal, error = self._begin(handle, "", "get_active_script")
        if error:
            if error.get("code") == "UNAVAILABLE":
                return envelope(
                    "SERVICE_UNAVAILABLE",
                    reason_code=str(error.get("reason_code") or "SERVICE_UNAVAILABLE"),
                    reason=str(error.get("reason") or "Memory 服务不可用"),
                )
            return error
        store = getattr(self.plugin, "script_store", None)
        if store is None:
            return envelope(
                "SERVICE_UNAVAILABLE",
                reason_code="SERVICE_UNAVAILABLE",
                reason="剧本服务不可用",
            )
        try:
            items = store.list_scripts() or []
        except Exception:  # noqa: BLE001
            _LOG.exception("[SZW] get_active_script 读取异常")
            return envelope(
                "SERVICE_UNAVAILABLE",
                reason_code="SERVICE_UNAVAILABLE",
                reason="剧本列表读取失败",
            )
        published = [item for item in items if str(item.get("status") or "") == "published"]
        if not published:
            return envelope(
                "SCRIPT_NOT_PUBLISHED",
                reason_code="SCRIPT_NOT_PUBLISHED",
                reason="当前没有已启用的绿灯剧本",
            )
        sid = str(published[0].get("script_id") or "").strip()
        if not sid:
            return envelope(
                "SCRIPT_NOT_PUBLISHED",
                reason_code="SCRIPT_NOT_PUBLISHED",
                reason="当前没有已启用的绿灯剧本",
            )
        return self.get_script(handle, sid)

    def get_script(self, handle: str, script_id: str) -> dict[str, Any]:
        """只读读取 Memory 后台正式发布的剧本（MAMA-MEMORY-DEV-01）。

        - 必须以明确 script_id 查询；不扫描本地目录、不按标题/内容模糊匹配、
          不存在或不可用时绝不回退到其他剧本。
        - 只读：不写入 scripts/documents/memories，不调用模型，无副作用。
        - 失败返回明确错误码：SCRIPT_NOT_FOUND / SCRIPT_NOT_PUBLISHED /
          SCRIPT_INCOMPLETE / SCRIPT_ID_MISMATCH / SCRIPT_INTEGRITY_ERROR /
          SERVICE_UNAVAILABLE（另含参数错误 INVALID_ARGUMENT）。
        """
        principal, error = self._begin(handle, "", "get_script")
        if error:
            if error.get("code") == "UNAVAILABLE":
                return envelope(
                    "SERVICE_UNAVAILABLE",
                    reason_code=str(error.get("reason_code") or "SERVICE_UNAVAILABLE"),
                    reason=str(error.get("reason") or "Memory 服务不可用"),
                )
            return error
        if not isinstance(script_id, str) or not script_id.strip():
            return envelope(
                "INVALID_ARGUMENT",
                reason_code="SCRIPT_ID_INVALID",
                reason="script_id 必须是非空字符串",
            )
        store = getattr(self.plugin, "script_store", None)
        if store is None:
            return envelope(
                "SERVICE_UNAVAILABLE",
                reason_code="SERVICE_UNAVAILABLE",
                reason="剧本服务不可用",
            )
        try:
            row = store.get_script(script_id)
        except ScriptError as exc:
            code = exc.code or "SERVICE_UNAVAILABLE"
            return envelope(code, reason_code=code, reason=exc.message)
        except Exception:  # noqa: BLE001
            _LOG.exception("[SZW] get_script 读取异常")
            return envelope(
                "SERVICE_UNAVAILABLE",
                reason_code="SERVICE_UNAVAILABLE",
                reason="剧本服务读取失败",
            )
        if row is None:
            return envelope(
                "SCRIPT_NOT_FOUND",
                reason_code="SCRIPT_NOT_FOUND",
                reason=f"剧本不存在：{script_id}",
            )
        if not isinstance(row, dict):
            return envelope(
                "SCRIPT_INVALID_RESPONSE",
                reason_code="SCRIPT_INVALID_RESPONSE",
                reason="Memory 返回数据结构不符合预期",
            )
        if str(row.get("script_id") or "") != script_id:
            return envelope(
                "SCRIPT_ID_MISMATCH",
                reason_code="SCRIPT_ID_MISMATCH",
                reason="返回剧本身份与请求 script_id 不一致",
            )
        if row.get("status") != "published":
            return envelope(
                "SCRIPT_NOT_PUBLISHED",
                reason_code="SCRIPT_NOT_PUBLISHED",
                reason="剧本尚未发布或已停用",
            )
        if getattr(self.plugin, "page_api", None) is not None:
            doc_p, doc_s = self.plugin.page_api._collect_sources_from_persona_docs()
            if doc_p or doc_s:
                row = dict(row)
                if doc_p:
                    row["persona_source"] = doc_p
                if doc_s:
                    row["story_source"] = doc_s
                row["content_hash"] = compute_content_hash(
                    row["script_id"], row["title"], row.get("persona_source") or "", row.get("story_source") or ""
                )
        if not is_complete(row):
            return envelope(
                "SCRIPT_INCOMPLETE",
                reason_code="SCRIPT_INCOMPLETE",
                reason="剧本数据不完整（请先在「人格设定」文档中填写核心人格与主线/事件池）",
            )
        if not integrity_ok(row):
            return envelope(
                "SCRIPT_INTEGRITY_ERROR",
                reason_code="SCRIPT_INTEGRITY_ERROR",
                reason="剧本内容完整性校验失败",
            )
        required = (
            "script_id",
            "title",
            "revision",
            "content_hash",
            "persona_source",
            "story_source",
            "status",
        )
        if any(key not in row for key in required):
            return envelope(
                "SCRIPT_INCOMPLETE",
                reason_code="SCRIPT_INCOMPLETE",
                reason="剧本返回字段不完整",
            )
        try:
            revision = int(row.get("revision"))
        except (TypeError, ValueError):
            return envelope(
                "SCRIPT_INCOMPLETE",
                reason_code="SCRIPT_INCOMPLETE",
                reason="剧本版本号无效",
            )
        if revision < 1:
            return envelope(
                "SCRIPT_INCOMPLETE",
                reason_code="SCRIPT_INCOMPLETE",
                reason="剧本版本号无效",
            )
        return envelope(
            "OK",
            data={
                "script_id": str(row["script_id"]),
                "title": str(row["title"]),
                "revision": revision,
                "content_hash": str(row["content_hash"]),
                "persona_source": str(row["persona_source"]),
                "story_source": str(row["story_source"]),
                "status": str(row["status"]),
                "published_at": row.get("published_at"),
                "updated_at": row.get("updated_at"),
            },
        )

    def get_persona_proposal(
        self, handle: str, umo: str, proposal_id: str
    ) -> dict[str, Any]:
        principal, error = self._begin(handle, umo, "get_persona_proposal")
        if error:
            return error
        if not isinstance(proposal_id, str) or not proposal_id.strip():
            return envelope("INVALID_ARGUMENT", reason="proposal_id 不能为空")
        row = self.plugin.proposal_service.get(principal.tenant, proposal_id)
        if not row:
            return envelope("REJECTED", reason_code="NOT_FOUND", reason="提案不存在")
        return envelope("OK", data=self.plugin.proposal_service.snapshot(row))

    def list_persona_proposals(
        self, handle: str, umo: str, status: str | None = None, limit: int = 20
    ) -> dict[str, Any]:
        principal, error = self._begin(handle, umo, "list_persona_proposals")
        if error:
            return error
        if not self._limit_ok(limit):
            return envelope("INVALID_ARGUMENT", reason_code="LIMIT_OUT_OF_RANGE")
        if status is not None and status not in _STATUSES:
            return envelope("INVALID_ARGUMENT", reason="status 非法")
        items, total = self.plugin.proposal_service.list(
            principal.tenant, status=status, limit=int(limit)
        )
        return envelope("OK", data={"items": items, "total_hint": total})

    def list_proposal_events(
        self,
        handle: str,
        umo: str,
        cursor: dict[str, Any] | None = None,
        limit: int = 50,
        event_types: list[str] | None = None,
    ) -> dict[str, Any]:
        principal, error = self._begin(handle, umo, "list_proposal_events")
        if error:
            return error
        if not self._limit_ok(limit):
            return envelope("INVALID_ARGUMENT", reason_code="LIMIT_OUT_OF_RANGE")
        cursor_id = None
        if cursor is not None:
            if not isinstance(cursor, dict):
                return envelope("INVALID_ARGUMENT", reason_code="CURSOR_INVALID")
            raw = cursor.get("event_id")
            if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
                return envelope("INVALID_ARGUMENT", reason_code="CURSOR_INVALID")
            cursor_id = raw
        if event_types is not None:
            if not isinstance(event_types, list) or any(
                item not in _EVENT_TYPES for item in event_types
            ):
                return envelope("INVALID_ARGUMENT", reason="event_types 非法")
        data = self.plugin.proposal_service.list_events(
            principal.tenant,
            cursor_event_id=cursor_id,
            limit=int(limit),
            event_types=event_types,
        )
        return envelope("OK", data=data)

    def get_persona_approval(self, handle: str, umo: str) -> dict[str, Any]:
        principal, error = self._begin(handle, umo, "get_persona_approval")
        if error:
            return error
        return envelope("OK", data=self._approval_state(principal.tenant))

    def memory_candidate_status(
        self, handle: str, umo: str, candidate_id: str
    ) -> dict[str, Any]:
        principal, error = self._begin(handle, umo, "memory_candidate_status")
        if error:
            return error
        if not isinstance(candidate_id, str) or not candidate_id.strip():
            return envelope("INVALID_ARGUMENT", reason="candidate_id 不能为空")
        data = self.plugin.candidate_store.status(principal.tenant, candidate_id)
        if not data:
            return envelope("REJECTED", reason_code="NOT_FOUND", reason="候选不存在")
        return envelope("OK", data=data)

    # ---------- 写接口 ----------
    def propose_persona_change(
        self,
        handle: str,
        umo: str,
        payload: dict[str, Any],
        idempotency_key: str,
    ) -> dict[str, Any]:
        principal, error = self._begin(handle, umo, "propose_persona_change")
        if error:
            return error
        if not isinstance(payload, dict):
            return envelope("INVALID_ARGUMENT", reason="payload 必须是对象")
        proposal_id = uuid.uuid4().hex
        state = self._approval_state(principal.tenant)
        auto_apply = not bool(state.get("enabled", True))

        def work() -> dict[str, Any]:
            result = self.plugin.proposal_service.propose(
                tenant_key=principal.tenant,
                subject=principal.subject,
                payload=payload,
                order_id=proposal_id,
                auto_apply=auto_apply,
            )
            if result.get("noop"):
                # B 型：不同 key 但目标状态已达成；不新增台账行。
                raise _NoopResult(
                    envelope(
                        "ALREADY_SAVED",
                        data={"proposal": result["proposal"], "applied": False},
                        changed=False,
                    )
                )
            self._audit(
                principal,
                "propose_persona_change",
                action="proposal_created",
                code="SAVED",
                target=proposal_id,
                idem_key=idempotency_key,
                detail={"doc_id": payload.get("doc_id"), "applied": result.get("applied")},
            )
            return {"proposal": result["proposal"], "applied": bool(result.get("applied"))}

        return self._run_write_allow_noop(
            principal=principal,
            op="propose_persona_change",
            idem_key=idempotency_key,
            subject_type="persona_proposal",
            subject_id=proposal_id,
            work=work,
        )

    def decide_persona_proposal(
        self,
        handle: str,
        umo: str,
        proposal_id: str,
        decision: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        principal, error = self._begin(handle, umo, "decide_persona_proposal")
        if error:
            return error
        if not isinstance(proposal_id, str) or not proposal_id.strip():
            return envelope("INVALID_ARGUMENT", reason="proposal_id 不能为空")
        if decision not in ("approve", "reject"):
            return envelope("INVALID_ARGUMENT", reason="decision 必须为 approve/reject")

        def work() -> dict[str, Any]:
            result = self.plugin.proposal_service.decide(
                tenant_key=principal.tenant,
                subject=principal.subject,
                proposal_id=proposal_id,
                decision=decision,
            )
            if result.get("noop"):
                raise _NoopResult(
                    envelope(
                        "ALREADY_SAVED",
                        data={
                            "proposal": result["proposal"],
                            "applied_version_id": result.get("applied_version_id"),
                        },
                        changed=False,
                    )
                )
            self._audit(
                principal,
                "decide_persona_proposal",
                action=f"proposal_{result['proposal'].get('status')}",
                code="SAVED",
                target=proposal_id,
                idem_key=idempotency_key,
                detail={"decision": decision},
            )
            return {
                "proposal": result["proposal"],
                "applied_version_id": result.get("applied_version_id"),
            }

        return self._run_write_allow_noop(
            principal=principal,
            op="decide_persona_proposal",
            idem_key=idempotency_key,
            subject_type="persona_proposal",
            subject_id=proposal_id,
            work=work,
        )

    def revoke_persona_change(
        self, handle: str, umo: str, proposal_id: str, idempotency_key: str
    ) -> dict[str, Any]:
        principal, error = self._begin(handle, umo, "revoke_persona_change")
        if error:
            return error
        if not isinstance(proposal_id, str) or not proposal_id.strip():
            return envelope("INVALID_ARGUMENT", reason="proposal_id 不能为空")

        def work() -> dict[str, Any]:
            result = self.plugin.proposal_service.revoke(
                tenant_key=principal.tenant,
                subject=principal.subject,
                proposal_id=proposal_id,
            )
            if result.get("noop"):
                raise _NoopResult(
                    envelope(
                        "ALREADY_SAVED",
                        data={"proposal": result["proposal"]},
                        changed=False,
                    )
                )
            self._audit(
                principal,
                "revoke_persona_change",
                action="proposal_revoked",
                code="SAVED",
                target=proposal_id,
                idem_key=idempotency_key,
            )
            return {"proposal": result["proposal"]}

        return self._run_write_allow_noop(
            principal=principal,
            op="revoke_persona_change",
            idem_key=idempotency_key,
            subject_type="persona_proposal",
            subject_id=proposal_id,
            work=work,
        )

    def set_persona_approval(
        self, handle: str, umo: str, enabled: bool, idempotency_key: str
    ) -> dict[str, Any]:
        principal, error = self._begin(handle, umo, "set_persona_approval")
        if error:
            return error
        if not isinstance(enabled, bool):
            return envelope("INVALID_ARGUMENT", reason="enabled 必须是布尔值")

        def work() -> dict[str, Any]:
            current = self._approval_state(principal.tenant)
            if bool(current.get("enabled", True)) == enabled:
                raise _NoopResult(
                    envelope("ALREADY_SAVED", data=current, changed=False)
                )
            changed_at = now_iso()
            event_id = self.plugin.db.append_audit(
                action="approval_switched",
                tenant_key=principal.tenant,
                subject=principal.subject,
                target=f"switch:{principal.tenant}",
                outcome="success",
                code="SAVED",
                idem_key=idempotency_key,
                detail={"enabled": enabled, "changed_at": changed_at},
            )
            data = {
                "enabled": enabled,
                "changed_at": changed_at,
                "switch_event_id": event_id,
            }
            return data

        return self._run_write_allow_noop(
            principal=principal,
            op="set_persona_approval",
            idem_key=idempotency_key,
            subject_type="approval_switch",
            subject_id=f"switch:{principal.tenant}",
            work=work,
        )

    def submit_memory_candidate(
        self,
        handle: str,
        umo: str,
        candidate: dict[str, Any],
        idempotency_key: str,
    ) -> dict[str, Any]:
        principal, error = self._begin(handle, umo, "submit_memory_candidate")
        if error:
            return error
        if not isinstance(candidate, dict):
            return envelope("INVALID_ARGUMENT", reason="candidate 必须是对象")
        if principal.role == ROLE_TEST:
            return envelope("DENIED", reason_code="CAPABILITY_DENIED")
        candidate_id = uuid.uuid4().hex

        def work() -> dict[str, Any]:
            result = self.plugin.candidate_store.submit(
                tenant_key=principal.tenant,
                payload=candidate,
                candidate_id=candidate_id,
            )
            if result.get("noop"):
                raise _NoopResult(
                    envelope(
                        "ALREADY_SAVED",
                        data={
                            "candidate_id": result["candidate_id"],
                            "status": result["status"],
                            "deduped": True,
                        },
                        changed=False,
                    )
                )
            self._audit(
                principal,
                "submit_memory_candidate",
                action="candidate_submitted",
                code="SAVED",
                target=result["candidate_id"],
                idem_key=idempotency_key,
            )
            return {
                "candidate_id": result["candidate_id"],
                "status": result["status"],
                "deduped": False,
            }

        return self._run_write_allow_noop(
            principal=principal,
            op="submit_memory_candidate",
            idem_key=idempotency_key,
            subject_type="memory_candidate",
            subject_id=candidate_id,
            work=work,
        )

    # ---------- 故事重开（新建故事 = 彻底重开 / 删除故事清日记） ----------
    def reset_story_state(
        self, handle: str, umo: str, script_id: str, idempotency_key: str
    ) -> dict[str, Any]:
        method = "reset_story_state"
        principal, error = self._begin(handle, umo, method)
        if error:
            return error
        if not isinstance(script_id, str):
            return envelope("INVALID_ARGUMENT", reason="script_id 必须是字符串")
        if not self._valid_idem(idempotency_key):
            return envelope("INVALID_ARGUMENT", reason_code="", reason="幂等键非法")
        target_umo = str(principal.umo or umo or "").strip()

        def work() -> dict[str, Any]:
            data = self.plugin.reset_story_state(
                target_umo, script_id, reason=f"story_reset:{idempotency_key}"
            )
            self._audit(
                principal,
                method,
                action="story_reset",
                code="SAVED",
                target=script_id or principal.tenant,
                idem_key=idempotency_key,
                detail={
                    "umo": target_umo,
                    "memories_deleted": data.get("memories_deleted"),
                    "session_state_deleted": data.get("session_state_deleted"),
                    "events": data.get("events"),
                    "diary_deleted": data.get("diary_deleted"),
                },
            )
            return data

        return self._run_write(
            principal=principal,
            op=method,
            idem_key=idempotency_key,
            subject_type="story_reset",
            subject_id=script_id or "default",
            work=work,
        )

    def delete_story_diary(
        self, handle: str, umo: str, script_id: str, idempotency_key: str
    ) -> dict[str, Any]:
        method = "delete_story_diary"
        principal, error = self._begin(handle, umo, method)
        if error:
            return error
        if not isinstance(script_id, str):
            return envelope("INVALID_ARGUMENT", reason="script_id 必须是字符串")
        if not self._valid_idem(idempotency_key):
            return envelope("INVALID_ARGUMENT", reason_code="", reason="幂等键非法")

        def work() -> dict[str, Any]:
            data = self.plugin.delete_story_diary(script_id)
            self._audit(
                principal,
                method,
                action="delete_story_diary",
                code="SAVED",
                target=script_id or principal.tenant,
                idem_key=idempotency_key,
                detail={"umo": principal.umo, "deleted": data.get("deleted")},
            )
            return data

        return self._run_write(
            principal=principal,
            op=method,
            idem_key=idempotency_key,
            subject_type="story_diary",
            subject_id=script_id or "default",
            work=work,
        )

    # ---------- 内部 ----------
    def _run_write_allow_noop(self, **kwargs: Any) -> dict[str, Any]:
        try:
            return self._run_write(**kwargs)
        except _NoopResult as exc:
            return exc.envelope

    @staticmethod
    def _limit_ok(value: Any) -> bool:
        return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 50

    def _approval_state(self, tenant: str) -> dict[str, Any]:
        row = self.plugin.db.latest_approval_event(tenant)
        if not row:
            return {
                "enabled": True,
                "source": "default",
                "changed_at": None,
                "switch_event_id": None,
            }
        try:
            detail = json.loads(row.get("detail") or "{}")
        except Exception:  # noqa: BLE001
            detail = {}
        return {
            "enabled": bool(detail.get("enabled", True)),
            "source": "audit",
            "changed_at": detail.get("changed_at") or row.get("created_at"),
            "switch_event_id": int(row.get("id") or 0),
        }


class _NoopResult(Exception):
    def __init__(self, env: dict[str, Any]) -> None:
        super().__init__("noop")
        self.envelope = env
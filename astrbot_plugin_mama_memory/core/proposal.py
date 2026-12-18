"""人设提案状态机与只追加事件流（P1-0 / E1-E2）。

状态：proposed -> applied -> revoked；proposed -> rejected。
所有状态变更都必须：
- 用 CAS（UPDATE ... WHERE status=预期）保证只成功一次；
- 与 persona_proposal_events 的追加写入处于同一事务；
- 生效/撤回必须校验正文哈希，禁止绕过状态机直接覆盖。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from .constants import FIXED_INJECT_DOC_IDS
from .db import Database
from .persona import DocumentUpdateConflict, PersonaStore
from .textutil import content_hash, now_iso

DOC_TITLES = {
    "core_persona": "核心人设",
    "worldview": "世界观",
    "relations": "人物关系",
    "format_rules": "表达格式",
}


class ProposalError(Exception):
    def __init__(self, code: str, reason_code: str, reason: str = "") -> None:
        super().__init__(reason or reason_code)
        self.code = code
        self.reason_code = reason_code
        self.reason = reason or reason_code


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class ProposalService:
    def __init__(self, db: Database, persona: PersonaStore) -> None:
        self.db = db
        self.persona = persona

    # ---------- 读取 ----------
    def snapshot(self, proposal: dict[str, Any]) -> dict[str, Any]:
        doc_id = str(proposal.get("doc_id") or "")
        return {
            "proposal_id": proposal.get("id"),
            "seq": int(proposal.get("seq") or 0),
            "doc_id": doc_id,
            "doc_title": DOC_TITLES.get(doc_id, doc_id),
            "before_text": proposal.get("before_text") or "",
            "after_text": proposal.get("after_text") or "",
            "before_hash": proposal.get("before_hash") or "",
            "after_hash": proposal.get("after_hash") or "",
            "reason": proposal.get("reason") or "",
            "impact": proposal.get("impact") or "",
            "status": proposal.get("status"),
            "origin": proposal.get("origin") or "manual",
            "proposed_by": proposal.get("proposed_by") or "",
            "decided_by": proposal.get("decided_by"),
            "decided_at": proposal.get("decided_at"),
            "applied_version_id": _int_or_none(proposal.get("applied_version_id")),
            "created_at": proposal.get("created_at") or "",
        }

    def summary(self, proposal: dict[str, Any]) -> dict[str, Any]:
        doc_id = str(proposal.get("doc_id") or "")
        return {
            "proposal_id": proposal.get("id"),
            "seq": int(proposal.get("seq") or 0),
            "doc_id": doc_id,
            "doc_title": DOC_TITLES.get(doc_id, doc_id),
            "status": proposal.get("status"),
            "origin": proposal.get("origin") or "manual",
            "created_at": proposal.get("created_at") or "",
            "decided_at": proposal.get("decided_at"),
            "decided_by": proposal.get("decided_by"),
        }

    def get(self, tenant_key: str, proposal_id: str) -> dict[str, Any] | None:
        return self.db.get_proposal(proposal_id, tenant_key)

    def list(
        self, tenant_key: str, *, status: str | None, limit: int
    ) -> tuple[list[dict[str, Any]], int]:
        rows, total = self.db.list_proposals(
            tenant_key, status=status, limit=limit
        )
        return [self.summary(row) for row in rows], total

    def list_events(
        self,
        tenant_key: str,
        *,
        cursor_event_id: int | None,
        limit: int,
        event_types: list[str] | None,
    ) -> dict[str, Any]:
        rows = self.db.list_proposal_events(
            tenant_key,
            cursor_event_id=cursor_event_id,
            limit=limit,
            event_types=event_types,
        )
        items = []
        for row in rows:
            items.append(
                {
                    "event_id": int(row.get("event_id") or 0),
                    "proposal_id": row.get("proposal_id"),
                    "seq": int(row.get("proposal_seq") or row.get("seq") or 0),
                    "doc_id": row.get("doc_id") or "",
                    "event_type": row.get("event_type"),
                    "from_status": row.get("from_status") or "",
                    "to_status": row.get("to_status") or "",
                    "actor": row.get("actor") or "",
                    "origin": row.get("origin") or "manual",
                    "applied_version_id": _int_or_none(row.get("applied_version_id")),
                    "occurred_at": row.get("occurred_at") or "",
                }
            )
        has_more = len(items) >= limit
        next_cursor = None
        if items:
            last = items[-1]
            next_cursor = {
                "event_id": last["event_id"],
                "occurred_at": last["occurred_at"],
            }
        return {"items": items, "next_cursor": next_cursor, "has_more": has_more}

    # ---------- 写入 ----------
    def propose(
        self,
        *,
        tenant_key: str,
        subject: str,
        payload: dict[str, Any],
        order_id: str,
        auto_apply: bool = False,
    ) -> dict[str, Any]:
        doc_id = str(payload.get("doc_id") or "").strip()
        new_content = str(payload.get("new_content") or "")
        before_hash = str(payload.get("before_hash") or "").strip()
        reason = str(payload.get("reason") or "")
        impact = str(payload.get("impact") or "")
        if doc_id not in FIXED_INJECT_DOC_IDS:
            raise ProposalError("INVALID_ARGUMENT", "", "doc_id 不在四份固定人设内")
        if not new_content.strip():
            raise ProposalError("INVALID_ARGUMENT", "", "new_content 不能为空")
        if len(new_content) > 200_000:
            raise ProposalError("INVALID_ARGUMENT", "", "new_content 超过 200000 字符")
        if not before_hash:
            raise ProposalError("INVALID_ARGUMENT", "", "缺少 before_hash")

        document = self.db.get_document(doc_id)
        if not document:
            raise ProposalError("UNAVAILABLE", "NOT_FOUND", "目标人设不存在")
        current_hash = str(document.get("content_hash") or "")
        if current_hash != before_hash:
            raise ProposalError("CONFLICT", "BEFORE_MISMATCH", "before_hash 与当前正文不一致")
        after_hash = content_hash(new_content)
        # B 型幂等：同租户已有同 after_hash 且待批的提案 → 目标状态已达成。
        existing = self.db.find_proposal_by_after_hash(tenant_key, after_hash, "proposed")
        if existing:
            return {"proposal": self.snapshot(existing), "applied": False, "noop": True}
        if self.db.get_open_proposal_for_doc(tenant_key, doc_id):
            raise ProposalError("CONFLICT", "OPEN_PROPOSAL_EXISTS", "同租户已有待批提案")

        now = now_iso()
        seq = self.db.next_proposal_seq(tenant_key)
        row = {
            "id": order_id,
            "tenant_key": tenant_key,
            "seq": seq,
            "doc_id": doc_id,
            "before_text": str(document.get("content") or ""),
            "before_hash": current_hash,
            "after_text": new_content,
            "after_hash": after_hash,
            "reason": reason,
            "impact": impact,
            "confidence": float(payload.get("confidence") or 0),
            "status": "proposed",
            "origin": "auto" if auto_apply else "manual",
            "proposed_by": subject,
            "decided_by": None,
            "decided_at": None,
            "applied_version_id": None,
            "created_at": now,
        }
        with self.db.transaction():
            self.db.insert_proposal(row)
            self._event(
                tenant_key=tenant_key,
                proposal_id=order_id,
                event_type="proposed",
                from_status="",
                to_status="proposed",
                actor=subject,
                origin=row["origin"],
                seq=seq,
                detail={"doc_id": doc_id},
            )
            applied = False
            version_id: int | None = None
            if auto_apply:
                version_id = self._apply_text(row, subject)
                changed = self.db.cas_proposal(
                    order_id,
                    tenant_key,
                    "proposed",
                    {
                        "status": "applied",
                        "decided_by": subject,
                        "decided_at": now_iso(),
                        "applied_version_id": version_id,
                    },
                )
                if changed != 1:
                    raise ProposalError("CONFLICT", "TERMINAL_STATE", "提案状态已变化")
                self._event(
                    tenant_key=tenant_key,
                    proposal_id=order_id,
                    event_type="applied",
                    from_status="proposed",
                    to_status="applied",
                    actor=subject,
                    origin=row["origin"],
                    seq=seq,
                    applied_version_id=version_id,
                    detail={"doc_id": doc_id},
                )
                applied = True
                row.update(
                    {
                        "status": "applied",
                        "decided_by": subject,
                        "decided_at": now_iso(),
                        "applied_version_id": version_id,
                    }
                )
        return {"proposal": self.snapshot(row), "applied": applied, "noop": False}

    def decide(
        self,
        *,
        tenant_key: str,
        subject: str,
        proposal_id: str,
        decision: str,
    ) -> dict[str, Any]:
        proposal = self.db.get_proposal(proposal_id, tenant_key)
        if not proposal:
            raise ProposalError("REJECTED", "NOT_FOUND", "提案不存在")
        target_status = "applied" if decision == "approve" else "rejected"
        if proposal.get("status") == target_status:
            return {"proposal": self.snapshot(proposal), "applied_version_id": _int_or_none(proposal.get("applied_version_id")), "noop": True}
        if proposal.get("status") != "proposed":
            raise ProposalError("CONFLICT", "TERMINAL_STATE", "提案已处于终态")
        version_id: int | None = None
        with self.db.transaction():
            if decision == "approve":
                document = self.db.get_document(str(proposal["doc_id"]))
                if not document or str(document.get("content_hash") or "") != str(
                    proposal.get("before_hash") or ""
                ):
                    raise ProposalError(
                        "CONFLICT", "AFTER_HASH_DRIFT", "审批时正文已变化"
                    )
                version_id = self._apply_text(proposal, subject)
            changed = self.db.cas_proposal(
                proposal_id,
                tenant_key,
                "proposed",
                {
                    "status": target_status,
                    "decided_by": subject,
                    "decided_at": now_iso(),
                    "applied_version_id": version_id,
                },
            )
            if changed != 1:
                raise ProposalError("CONFLICT", "TERMINAL_STATE", "提案状态已变化")
            self._event(
                tenant_key=tenant_key,
                proposal_id=proposal_id,
                event_type=target_status,
                from_status="proposed",
                to_status=target_status,
                actor=subject,
                origin=str(proposal.get("origin") or "manual"),
                seq=int(proposal.get("seq") or 0),
                applied_version_id=version_id,
                detail={"decision": decision},
            )
            updated = self.db.get_proposal(proposal_id, tenant_key) or proposal
        return {
            "proposal": self.snapshot(updated),
            "applied_version_id": _int_or_none(updated.get("applied_version_id")),
            "noop": False,
        }

    def revoke(
        self, *, tenant_key: str, subject: str, proposal_id: str
    ) -> dict[str, Any]:
        proposal = self.db.get_proposal(proposal_id, tenant_key)
        if not proposal:
            raise ProposalError("REJECTED", "NOT_FOUND", "提案不存在")
        if proposal.get("status") == "revoked":
            return {"proposal": self.snapshot(proposal), "noop": True}
        if proposal.get("status") != "applied":
            raise ProposalError("CONFLICT", "TERMINAL_STATE", "只有已生效提案可撤回")
        document = self.db.get_document(str(proposal["doc_id"]))
        if not document or str(document.get("content_hash") or "") != str(
            proposal.get("after_hash") or ""
        ):
            raise ProposalError(
                "CONFLICT", "DOC_CHANGED_SINCE_APPLY", "正文在生效后已被后续修改"
            )
        with self.db.transaction():
            try:
                self.persona.save_document(
                    str(proposal["doc_id"]),
                    str(proposal.get("before_text") or ""),
                    actor=subject,
                    note=f"提案 {proposal_id} 撤回",
                    expected_hash=str(proposal.get("after_hash") or ""),
                    allow_builtin_write=True,
                )
            except DocumentUpdateConflict as exc:
                raise ProposalError("CONFLICT", "DOC_CHANGED_SINCE_APPLY", str(exc)) from exc
            changed = self.db.cas_proposal(
                proposal_id,
                tenant_key,
                "applied",
                {"status": "revoked", "decided_by": subject, "decided_at": now_iso()},
            )
            if changed != 1:
                raise ProposalError("CONFLICT", "TERMINAL_STATE", "提案状态已变化")
            self._event(
                tenant_key=tenant_key,
                proposal_id=proposal_id,
                event_type="revoked",
                from_status="applied",
                to_status="revoked",
                actor=subject,
                origin=str(proposal.get("origin") or "manual"),
                seq=int(proposal.get("seq") or 0),
                detail={"doc_id": proposal.get("doc_id")},
            )
            updated = self.db.get_proposal(proposal_id, tenant_key) or proposal
        return {"proposal": self.snapshot(updated), "noop": False}

    # ---------- 内部 ----------
    def _apply_text(self, proposal: dict[str, Any], actor: str) -> int:
        doc_id = str(proposal["doc_id"])
        try:
            self.persona.save_document(
                doc_id,
                str(proposal.get("after_text") or ""),
                actor=actor,
                note=f"提案 {proposal.get('id')} 生效",
                expected_hash=str(proposal.get("before_hash") or ""),
                allow_builtin_write=True,
            )
        except DocumentUpdateConflict as exc:
            raise ProposalError("CONFLICT", "AFTER_HASH_DRIFT", str(exc)) from exc
        version_id = self.db.add_document_version(
            doc_id,
            str(proposal.get("after_text") or ""),
            str(proposal.get("after_hash") or ""),
            note=f"提案 {proposal.get('id')} 生效快照",
            actor=actor,
        )
        return int(version_id)

    def _event(
        self,
        *,
        tenant_key: str,
        proposal_id: str,
        event_type: str,
        from_status: str,
        to_status: str,
        actor: str,
        origin: str,
        seq: int,
        applied_version_id: int | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        try:
            self.db.append_proposal_event(
                {
                    "tenant_key": tenant_key,
                    "proposal_id": proposal_id,
                    "event_type": event_type,
                    "from_status": from_status,
                    "to_status": to_status,
                    "actor": actor,
                    "origin": origin,
                    "applied_version_id": applied_version_id,
                    "seq": seq,
                    "detail": json.dumps(detail or {}, ensure_ascii=False),
                    "occurred_at": now_iso(),
                    "created_at": now_iso(),
                }
            )
        except sqlite3.IntegrityError as exc:
            raise ProposalError("CONFLICT", "EVENT_EXISTS", "同类型事件已存在") from exc
"""记忆候选存储基础（P1-0 / E）。

P1-0 只实现"受理与查询"：候选落 memory_candidates（pending），
不做模型生成、不做自动转正式记忆（属 P1-B）。
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from .constants import CATEGORY_CODES, KNOWLEDGE_CODES
from .db import Database
from .textutil import content_hash, now_iso


class CandidateError(Exception):
    def __init__(self, code: str, reason_code: str, reason: str = "") -> None:
        super().__init__(reason or reason_code)
        self.code = code
        self.reason_code = reason_code
        self.reason = reason or reason_code


class CandidateStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    def submit(
        self, *, tenant_key: str, payload: dict[str, Any], candidate_id: str | None = None
    ) -> dict[str, Any]:
        content = str(payload.get("content") or "").strip()
        category = str(payload.get("category") or "").strip()
        subject = str(payload.get("subject") or "").strip()
        if not content or len(content) > 2000:
            raise CandidateError("INVALID_ARGUMENT", "", "content 必须为 1..2000 字符")
        if category not in CATEGORY_CODES:
            raise CandidateError("INVALID_ARGUMENT", "", "category 非法")
        if not subject:
            raise CandidateError("INVALID_ARGUMENT", "", "subject 不能为空")
        knowledge = str(payload.get("knowledge_status") or "unknown").strip()
        if knowledge not in KNOWLEDGE_CODES:
            knowledge = "unknown"
        digest = content_hash(content)
        existing = self.db.find_candidate_by_hash(tenant_key, digest)
        if existing:
            return {
                "candidate_id": existing["id"],
                "status": existing["status"],
                "deduped": True,
                "noop": True,
                "existing": existing,
            }

        source_refs = payload.get("source_refs") or []
        if not isinstance(source_refs, list):
            source_refs = []
        row = {
            "id": candidate_id or uuid.uuid4().hex,
            "tenant_key": tenant_key,
            "content": content,
            "content_hash": digest,
            "category": category,
            "subject": subject,
            "knowledge_status": knowledge,
            "reason": str(payload.get("reason") or ""),
            "confidence": float(payload.get("confidence") or 0),
            "source_refs": json.dumps(source_refs, ensure_ascii=False),
            "status": "pending",
            "memory_id": None,
            "message": "",
            "created_at": now_iso(),
            "processed_at": None,
        }
        with self.db.transaction():
            self.db.insert_candidate(row)
        return {
            "candidate_id": row["id"],
            "status": "pending",
            "deduped": False,
            "noop": False,
            "existing": row,
        }

    def status(self, tenant_key: str, candidate_id: str) -> dict[str, Any] | None:
        row = self.db.get_candidate(candidate_id, tenant_key)
        if not row:
            return None
        return {
            "candidate_id": row["id"],
            "status": row["status"],
            "memory_id": row.get("memory_id"),
        }
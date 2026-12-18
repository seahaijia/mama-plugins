"""正式剧本存储与管理（MAMA-MEMORY-DEV-01）。

权威边界：
- 本模块只管理 Memory 后台正式登记的「原始剧本」：人设底稿 persona_source +
  剧情/主线/阶段规则 story_source，以及稳定 script_id、版本与完整性哈希。
- 不读写 documents/document_versions/persona_proposals，不复制四份内置人设文档，
  也不管理苏知晚当前生效人设（仍由 PersonaStore 与现有提案/审批/生效流程负责）。
- 不参与普通对话注入、记忆检索、前缀缓存拼装；不调用任何模型。
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from typing import Any

from .db import Database
from .textutil import now_iso

# 与 Mama Story 侧 paths.py 的 SCRIPT_ID_RE 完全一致：
# 只允许小写字母/数字开头，后续小写字母/数字/下划线/连字符，最长 64 字符。
SCRIPT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
MAX_TITLE_CHARS = 120
MAX_SOURCE_CHARS = 2_000_000

SCRIPT_STATUSES = ("draft", "published", "disabled")
STATUS_LABELS = {
    "draft": "草稿",
    "published": "已发布",
    "disabled": "已停用",
}


class ScriptError(RuntimeError):
    """剧本管理/读取错误，带稳定错误码。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)


def validate_script_id(script_id: str) -> str:
    if not isinstance(script_id, str) or not SCRIPT_ID_RE.fullmatch(script_id):
        raise ScriptError(
            "SCRIPT_ID_INVALID",
            "script_id 必须匹配 ^[a-z0-9][a-z0-9_-]{0,63}$（小写字母/数字开头，仅小写字母、数字、_、-，最长 64 位）",
        )
    return script_id


def compute_content_hash(
    script_id: str, title: str, persona_source: str, story_source: str
) -> str:
    payload = {
        "script_id": script_id,
        "title": title,
        "persona_source": persona_source,
        "story_source": story_source,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def is_complete(row: dict[str, Any] | None) -> bool:
    if not isinstance(row, dict):
        return False
    persona = row.get("persona_source")
    story = row.get("story_source")
    return (
        isinstance(persona, str)
        and bool(persona.strip())
        and isinstance(story, str)
        and bool(story.strip())
    )


def integrity_ok(row: dict[str, Any] | None) -> bool:
    if not isinstance(row, dict):
        return False
    try:
        expected = compute_content_hash(
            str(row.get("script_id") or ""),
            str(row.get("title") or ""),
            str(row.get("persona_source") or ""),
            str(row.get("story_source") or ""),
        )
    except Exception:
        return False
    return str(row.get("content_hash") or "") == expected


class ScriptStore:
    """正式剧本唯一读写入口；所有状态变更通过事务完成。"""

    def __init__(self, db: Database):
        self.db = db

    @staticmethod
    def _normalize_title(title: Any) -> str:
        if not isinstance(title, str):
            raise ScriptError("SCRIPT_INVALID_CONTENT", "title 必须是非空字符串")
        text = title.strip()
        if not text:
            raise ScriptError("SCRIPT_INVALID_CONTENT", "title 不能为空")
        if len(text) > MAX_TITLE_CHARS:
            raise ScriptError(
                "SCRIPT_INVALID_CONTENT", f"title 不得超过 {MAX_TITLE_CHARS} 个字符"
            )
        return text

    @staticmethod
    def _normalize_source(value: Any, field: str) -> str:
        if value is None:
            return ""
        if not isinstance(value, str):
            raise ScriptError("SCRIPT_INVALID_CONTENT", f"{field} 必须是字符串")
        if len(value) > MAX_SOURCE_CHARS:
            raise ScriptError(
                "SCRIPT_INVALID_CONTENT",
                f"{field} 超过 {MAX_SOURCE_CHARS} 字符限制（当前 {len(value)}）",
            )
        return value

    @staticmethod
    def _check_expected_revision(row: dict[str, Any], expected_revision: Any) -> None:
        if expected_revision is None:
            return
        if isinstance(expected_revision, bool):
            raise ScriptError("INVALID_ARGUMENT", "expected_revision 必须是整数")
        try:
            expected = int(expected_revision)
        except (TypeError, ValueError):
            raise ScriptError("INVALID_ARGUMENT", "expected_revision 必须是整数")
        if expected != int(row.get("revision") or 0):
            raise ScriptError(
                "SCRIPT_REVISION_CONFLICT",
                f"剧本版本已变化：期望 revision={expected}，当前 revision={row.get('revision')}",
            )

    @staticmethod
    def _summary(row: dict[str, Any]) -> dict[str, Any]:
        persona = row.get("persona_source")
        story = row.get("story_source")
        return {
            "script_id": row.get("script_id"),
            "title": row.get("title"),
            "revision": int(row.get("revision") or 0),
            "content_hash": row.get("content_hash") or "",
            "status": row.get("status") or "draft",
            "status_label": STATUS_LABELS.get(str(row.get("status") or "draft"), str(row.get("status") or "")),
            "persona_chars": len(persona) if isinstance(persona, str) else 0,
            "story_chars": len(story) if isinstance(story, str) else 0,
            "complete": is_complete(row),
            "integrity_ok": integrity_ok(row),
            "created_at": row.get("created_at"),
            "updated_at": row.get("updated_at"),
            "published_at": row.get("published_at"),
            "disabled_at": row.get("disabled_at"),
        }

    # ---------- 管理写操作 ----------
    def create_script(
        self,
        script_id: str,
        title: str,
        persona_source: str = "",
        story_source: str = "",
        note: str = "创建剧本",
    ) -> dict[str, Any]:
        sid = validate_script_id(script_id)
        clean_title = self._normalize_title(title)
        persona = self._normalize_source(persona_source, "persona_source")
        story = self._normalize_source(story_source, "story_source")
        now = now_iso()
        digest = compute_content_hash(sid, clean_title, persona, story)
        row = {
            "script_id": sid,
            "title": clean_title,
            "persona_source": persona,
            "story_source": story,
            "revision": 1,
            "content_hash": digest,
            "status": "draft",
            "created_at": now,
            "updated_at": now,
            "published_at": None,
            "disabled_at": None,
        }
        try:
            with self.db.transaction():
                if self.db.get_script(sid) is not None:
                    raise ScriptError(
                        "SCRIPT_ID_EXISTS",
                        f"剧本 {sid} 已存在，不能覆盖已有剧本",
                    )
                self.db.insert_script(row)
                self.db.insert_script_version(
                    {
                        "script_id": sid,
                        "revision": 1,
                        "title": clean_title,
                        "persona_source": persona,
                        "story_source": story,
                        "content_hash": digest,
                        "note": str(note or "")[:200],
                        "created_at": now,
                    }
                )
        except sqlite3.IntegrityError as exc:
            raise ScriptError(
                "SCRIPT_ID_EXISTS", f"剧本 {sid} 已存在，不能覆盖已有剧本"
            ) from exc
        saved = self.db.get_script(sid)
        assert saved is not None
        return saved

    def update_script(
        self,
        script_id: str,
        *,
        title: Any = None,
        persona_source: Any = None,
        story_source: Any = None,
        expected_revision: Any = None,
        note: str = "管理页面编辑",
    ) -> dict[str, Any]:
        sid = validate_script_id(script_id)
        with self.db.transaction():
            row = self.db.get_script(sid)
            if row is None:
                raise ScriptError("SCRIPT_NOT_FOUND", f"剧本不存在：{sid}")
            self._check_expected_revision(row, expected_revision)
            new_title = row["title"] if title is None else self._normalize_title(title)
            new_persona = (
                row["persona_source"]
                if persona_source is None
                else self._normalize_source(persona_source, "persona_source")
            )
            new_story = (
                row["story_source"]
                if story_source is None
                else self._normalize_source(story_source, "story_source")
            )
            unchanged = (
                new_title == row["title"]
                and new_persona == row["persona_source"]
                and new_story == row["story_source"]
            )
            if unchanged:
                return dict(row)
            old_revision = int(row["revision"])
            new_revision = old_revision + 1
            digest = compute_content_hash(sid, new_title, new_persona, new_story)
            now = now_iso()
            # 修改已发布剧本产生新版本，但保持 published 状态并刷新哈希/时间；
            # 修改草稿或停用剧本仅增版本，不自动发布/启用。
            new_status = row["status"]
            updated = self.db.update_script(
                sid,
                title=new_title,
                persona_source=new_persona,
                story_source=new_story,
                revision=new_revision,
                content_hash=digest,
                status=new_status,
                updated_at=now,
                published_at=row.get("published_at"),
                disabled_at=row.get("disabled_at"),
                expected_revision=old_revision,
            )
            if not updated:
                raise ScriptError(
                    "SCRIPT_REVISION_CONFLICT", "剧本版本并发冲突，请刷新后重试"
                )
            self.db.insert_script_version(
                {
                    "script_id": sid,
                    "revision": new_revision,
                    "title": new_title,
                    "persona_source": new_persona,
                    "story_source": new_story,
                    "content_hash": digest,
                    "note": str(note or "")[:200],
                    "created_at": now,
                }
            )
            saved = self.db.get_script(sid)
            assert saved is not None
            return saved

    def publish_script(
        self, script_id: str, expected_revision: Any = None
    ) -> dict[str, Any]:
        sid = validate_script_id(script_id)
        with self.db.transaction():
            row = self.db.get_script(sid)
            if row is None:
                raise ScriptError("SCRIPT_NOT_FOUND", f"剧本不存在：{sid}")
            self._check_expected_revision(row, expected_revision)
            # v1.1.0: 允许从文档实时读取，不再阻断无冗余底稿的剧本发布
            if not integrity_ok(row):
                raise ScriptError("SCRIPT_INTEGRITY_ERROR", "剧本内容完整性校验失败，拒绝发布")
            now = now_iso()
            # v1.0.0: 单启用开关——启用当前剧本时自动停用其他已发布剧本
            for other in self.db.list_scripts():
                oid = str(other.get("script_id") or "")
                if oid and oid != sid and other.get("status") == "published":
                    self.db.update_script(
                        oid,
                        title=other["title"],
                        persona_source=other["persona_source"],
                        story_source=other["story_source"],
                        revision=int(other["revision"]),
                        content_hash=other["content_hash"],
                        status="disabled",
                        updated_at=now,
                        published_at=other.get("published_at"),
                        disabled_at=now,
                        expected_revision=int(other["revision"]),
                    )
            if row.get("status") == "published":
                return dict(row)
            updated = self.db.update_script(
                sid,
                title=row["title"],
                persona_source=row["persona_source"],
                story_source=row["story_source"],
                revision=int(row["revision"]),
                content_hash=row["content_hash"],
                status="published",
                updated_at=now,
                published_at=now,
                disabled_at=None,
                expected_revision=int(row["revision"]),
            )
            if not updated:
                raise ScriptError(
                    "SCRIPT_REVISION_CONFLICT", "剧本版本并发冲突，请刷新后重试"
                )
            saved = self.db.get_script(sid)
            assert saved is not None
            return saved

    def disable_script(self, script_id: str) -> dict[str, Any]:
        sid = validate_script_id(script_id)
        with self.db.transaction():
            row = self.db.get_script(sid)
            if row is None:
                raise ScriptError("SCRIPT_NOT_FOUND", f"剧本不存在：{sid}")
            if row.get("status") == "disabled":
                return dict(row)
            now = now_iso()
            updated = self.db.update_script(
                sid,
                title=row["title"],
                persona_source=row["persona_source"],
                story_source=row["story_source"],
                revision=int(row["revision"]),
                content_hash=row["content_hash"],
                status="disabled",
                updated_at=now,
                published_at=row.get("published_at"),
                disabled_at=now,
                expected_revision=int(row["revision"]),
            )
            if not updated:
                raise ScriptError(
                    "SCRIPT_REVISION_CONFLICT", "剧本版本并发冲突，请刷新后重试"
                )
            saved = self.db.get_script(sid)
            assert saved is not None
            return saved

    def delete_script(self, script_id: str) -> dict[str, Any]:
        sid = validate_script_id(script_id)
        with self.db.transaction():
            row = self.db.get_script(sid)
            if row is None:
                raise ScriptError("SCRIPT_NOT_FOUND", f"剧本不存在：{sid}")
            self.db.delete_script(sid)
            return {"script_id": sid, "deleted": True}

    # ---------- 读取（后台管理与 Story 服务共用；只读无副作用） ----------
    def get_script(self, script_id: str) -> dict[str, Any] | None:
        if not isinstance(script_id, str) or not script_id:
            return None
        return self.db.get_script(script_id)

    def list_scripts(self) -> list[dict[str, Any]]:
        return [self._summary(row) for row in self.db.list_scripts()]

    def get_script_detail(self, script_id: str) -> dict[str, Any]:
        row = self.get_script(script_id)
        if row is None:
            raise ScriptError("SCRIPT_NOT_FOUND", f"剧本不存在：{script_id}")
        detail = dict(row)
        detail.update(
            {
                "status_label": STATUS_LABELS.get(
                    str(row.get("status") or "draft"), str(row.get("status") or "")
                ),
                "persona_chars": len(row.get("persona_source") or ""),
                "story_chars": len(row.get("story_source") or ""),
                "complete": is_complete(row),
                "integrity_ok": integrity_ok(row),
            }
        )
        return detail

    def list_versions(self, script_id: str) -> list[dict[str, Any]]:
        sid = validate_script_id(script_id)
        if self.db.get_script(sid) is None:
            raise ScriptError("SCRIPT_NOT_FOUND", f"剧本不存在：{sid}")
        return self.db.list_script_versions(sid)

    def get_version(self, script_id: str, version_id: Any) -> dict[str, Any]:
        sid = validate_script_id(script_id)
        try:
            vid = int(version_id)
        except (TypeError, ValueError):
            raise ScriptError("INVALID_ARGUMENT", "version_id 必须是整数")
        row = self.db.get_script_version(sid, vid)
        if row is None:
            raise ScriptError(
                "SCRIPT_VERSION_NOT_FOUND", f"剧本 {sid} 不存在版本 {vid}"
            )
        return row
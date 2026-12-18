"""苏知晚日记模块（v1.1.0）：每个剧本自动维护唯一一份可追加、不锁定的日记文档。"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

_LOG = logging.getLogger(__name__)


def diary_doc_id(script_id: str | None) -> str:
    sid = str(script_id or "").strip()
    return f"diary_{sid}" if sid else "diary_default"


def diary_doc_title(script_id: str | None) -> str:
    sid = str(script_id or "").strip()
    return f"苏知晚｜日记（{sid}）" if sid else "苏知晚｜日记"


def ensure_diary_doc(persona_store: Any, script_id: str | None) -> dict[str, Any]:
    doc_id = diary_doc_id(script_id)
    existing = persona_store.get_document(doc_id)
    if existing:
        if str(existing.get("knowledge_policy") or "auto") == "auto":
            existing = persona_store.db.set_document_flags(
                doc_id, knowledge_policy="known"
            ) or existing
        return existing
    from .paths import atomic_write_text, safe_filename
    from .textutil import content_hash
    title = diary_doc_title(script_id)
    header = f"# {title}\n\n（由苏知晚随对话进度自动或手动追加记录，可随时查看或编辑。）"
    filename = f"{safe_filename(doc_id, 'diary')}.md"
    path = persona_store.persona_dir / "imported" / filename
    chash = content_hash(header)
    atomic_write_text(path, header)
    with persona_store.db.transaction():
        persona_store.db.upsert_document(
            {
                "id": doc_id,
                "kind": "diary",
                "title": title,
                "path": str(path.relative_to(persona_store.data_dir)).replace("\\", "/"),
                "content": header,
                "content_hash": chash,
                "is_active": 1,
                "priority": 90,
            }
        )
        persona_store.db.set_document_flags(doc_id, knowledge_policy="known")
        persona_store.db.add_document_version(
            doc_id, header, chash, note="自动创建剧本唯一日记文档", actor="suzhiwan"
        )
    return persona_store.get_document(doc_id) or {"id": doc_id, "title": title, "kind": "diary", "content": header}


def append_diary_entry(
    persona_store: Any,
    script_id: str | None,
    entry_text: str,
    *,
    date_label: str | None = None,
) -> dict[str, Any]:
    doc = ensure_diary_doc(persona_store, script_id)
    stamp = date_label or datetime.now().strftime("%Y-%m-%d %H:%M")
    clean = str(entry_text or "").strip()
    if not clean:
        return doc
    prev = str(doc.get("content") or "").rstrip()
    new_content = f"{prev}\n\n### {stamp}\n{clean}\n"
    return persona_store.save_document(
        doc["id"],
        new_content,
        title=doc.get("title"),
        kind="diary",
        actor="suzhiwan",
        note=f"追加日记 {stamp}",
    )


async def generate_diary_entry(
    provider: Any,
    recent_lines: list[str],
    *,
    scene_hint: str = "",
) -> str:
    context_text = "\n".join(recent_lines[-12:]).strip()
    if provider is not None and context_text:
        prompt = (
            "你是苏知晚。请根据下面刚结束的一段日常对话，用第一人称「我」写一篇简短的私人日记（80～180字）。"
            "要求：贴合苏知晚克制、细腻、不矫情的口吻，记录今天与伽伽相处的小细节或心境变化，不要写标题或日期。\n\n"
            + (f"当前场景：{scene_hint}\n\n" if scene_hint else "")
            + f"近期对话片段：\n{context_text}"
        )
        try:
            resp = await provider.text_chat(prompt=prompt, contexts=[])
            text = str(getattr(resp, "completion_text", "") or "").strip()
            if text:
                return text
        except Exception:  # noqa: BLE001
            _LOG.warning("[SZW] 日记生成调用模型失败，使用兜底摘要", exc_info=True)
    if context_text:
        return f"今天和伽伽聊了几句（{scene_hint or '日常'}）：{context_text[:100]}……"
    return "今天家里很安静，把手头的事情理顺了一遍。"


def _diary_notes_path(data_dir: Any):
    from pathlib import Path
    return Path(data_dir) / "diary_notes.json"


def _read_all_diary_notes(data_dir: Any) -> dict[str, list[dict[str, Any]]]:
    import json
    path = _diary_notes_path(data_dir)
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _write_all_diary_notes(data_dir: Any, data: dict[str, list[dict[str, Any]]]) -> None:
    import json
    from .paths import atomic_write_text
    atomic_write_text(
        _diary_notes_path(data_dir),
        json.dumps(data, ensure_ascii=False, indent=2),
    )


def list_diary_notes(data_dir: Any, doc_id: str) -> list[dict[str, Any]]:
    all_notes = _read_all_diary_notes(data_dir)
    items = all_notes.get(str(doc_id or "").strip()) or []
    return list(items) if isinstance(items, list) else []


def add_diary_note(
    data_dir: Any,
    doc_id: str,
    text: str,
    *,
    entry_stamp: str = "",
    author: str = "伽伽",
) -> dict[str, Any]:
    import uuid
    did = str(doc_id or "").strip()
    clean = str(text or "").strip()
    if not did or not clean:
        raise ValueError("文档 ID 和批注内容不能为空")
    all_notes = _read_all_diary_notes(data_dir)
    bucket = list(all_notes.get(did) or [])
    note = {
        "id": "dn_" + uuid.uuid4().hex[:10],
        "entry_stamp": str(entry_stamp or "").strip(),
        "author": str(author or "伽伽").strip() or "伽伽",
        "text": clean,
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
    }
    bucket.append(note)
    all_notes[did] = bucket
    _write_all_diary_notes(data_dir, all_notes)
    return note


def delete_diary_note(data_dir: Any, doc_id: str, note_id: str) -> bool:
    did = str(doc_id or "").strip()
    nid = str(note_id or "").strip()
    if not did or not nid:
        return False
    all_notes = _read_all_diary_notes(data_dir)
    bucket = list(all_notes.get(did) or [])
    kept = [item for item in bucket if str(item.get("id") or "") != nid]
    if len(kept) == len(bucket):
        return False
    all_notes[did] = kept
    _write_all_diary_notes(data_dir, all_notes)
    return True


def purge_diary_notes(data_dir: Any, doc_id: str) -> int:
    did = str(doc_id or "").strip()
    if not did:
        return 0
    all_notes = _read_all_diary_notes(data_dir)
    if did not in all_notes:
        return 0
    removed = len(all_notes.pop(did) or [])
    _write_all_diary_notes(data_dir, all_notes)
    return removed

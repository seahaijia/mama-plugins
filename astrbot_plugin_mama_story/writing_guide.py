"""Story 内置只读写作素材库（13 条，按当前剧情关键词轻量命中）。

设计边界：
- 不依赖 Memory 检索、不调用模型、不引入额外依赖；
- 只放进 Story 动态尾巴，绝不进入 system_prompt 稳定前缀；
- 只读展示在管理页「摘要与联动」，配置里只提供启用/关闭开关。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

LOGGER = logging.getLogger(__name__)
ASSET_PATH = Path(__file__).resolve().parent / "assets" / "writing_materials.json"
DEFAULT_MAX_ENTRIES = 2
DEFAULT_MAX_CHARS = 240


def load_writing_materials(path: Path | None = None) -> list[dict[str, Any]]:
    target = path or ASSET_PATH
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("writing materials load failed: %s", type(exc).__name__)
        return []
    if not isinstance(raw, list):
        return []
    entries: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        content = str(item.get("content") or "").strip()
        if not name or not content:
            continue
        keywords = [
            str(k).strip()
            for k in (item.get("keywords") or [])
            if str(k).strip()
        ]
        if not keywords:
            continue
        entries.append(
            {
                "id": str(item.get("id") or name),
                "name": name,
                "category": str(item.get("category") or "写作"),
                "priority": int(item.get("priority") or 0),
                "keywords": keywords,
                "content": content,
                "enabled": bool(item.get("enabled", True)),
            }
        )
    return entries


def retrieve_writing_materials(
    query: str,
    entries: list[dict[str, Any]],
    *,
    max_entries: int = DEFAULT_MAX_ENTRIES,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> list[dict[str, Any]]:
    text = str(query or "").lower()
    if not text:
        return []
    scored: list[tuple[int, int, dict[str, Any]]] = []
    for index, entry in enumerate(entries):
        if not entry.get("enabled", True):
            continue
        hits = [kw for kw in entry.get("keywords", []) if kw and kw.lower() in text]
        if not hits:
            continue
        # 命中关键词数量优先，其次长词命中与优先级；稳定按库顺序兜底。
        score = len(hits) * 100 + sum(len(kw) for kw in hits) * 5 + int(entry.get("priority") or 0)
        scored.append((score, index, entry))
    scored.sort(key=lambda item: (-item[0], item[1]))
    selected: list[dict[str, Any]] = []
    used = 0
    for _, _, entry in scored:
        if len(selected) >= max(1, int(max_entries)):
            break
        length = len(str(entry.get("content") or ""))
        if selected and used + length > max_chars:
            continue
        selected.append(entry)
        used += length
    return selected


def format_writing_materials_block(entries: list[dict[str, Any]]) -> str:
    if not entries:
        return ""
    lines = ["## 写作素材（只读内置，按需命中）"]
    for entry in entries:
        lines.append(f"- {entry.get('name')}：{entry.get('content')}")
    lines.append("- 以上只是写作参考；与人物设定、剧情阶段、篇幅控制冲突时，以人物设定和篇幅控制为准。")
    return "\n".join(lines)
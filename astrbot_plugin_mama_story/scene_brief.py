"""紧凑的 Story 剧情摘要包，供摘要与联动页展示及后续多媒体联动使用。

只汇总 Story 自身已确认的摘要、场景/阶段/地点、人物与可选即兴大纲；
不复制 Memory 的长期记忆或大设定档案，避免把长文本再次塞进上下文。
"""

from __future__ import annotations

from typing import Any


def build_scene_brief(
    view: Any,
    *,
    improv_outline: str = "",
    memory_script_id: str = "",
) -> dict[str, Any]:
    meta = getattr(view, "meta", None)
    plot = getattr(view, "plot", {}) or {}
    summary = getattr(view, "summary", {}) or {}
    summary_text = str(summary.get("text") or summary.get("content") or "").strip()

    characters: list[str] = ["苏知晚", "伽伽"]
    for fact in getattr(view, "facts", None) or []:
        if not isinstance(fact, dict):
            continue
        for name in fact.get("participants") or []:
            value = str(name or "").strip()
            if value and value not in characters:
                characters.append(value)

    def _list_value(value: Any) -> list[str]:
        if isinstance(value, (list, tuple)):
            return [str(x).strip() for x in value if str(x).strip()]
        text = str(value or "").strip()
        return [text] if text else []

    open_threads = _list_value(plot.get("open_threads"))
    ongoing = _list_value(plot.get("ongoing_events"))
    pending = _list_value(plot.get("pending_confirmations"))
    scene = str(plot.get("scene") or "").strip()
    phase = str(plot.get("phase") or "").strip()
    location = str(plot.get("location") or "").strip()
    outline = str(improv_outline or "").strip()

    lines: list[str] = []
    if scene:
        lines.append(f"场景：{scene}")
    if phase:
        lines.append(f"阶段：{phase}")
    if location:
        lines.append(f"地点：{location}")
    if characters:
        lines.append(f"人物：{'、'.join(characters)}")
    if summary_text:
        lines.append(f"当前摘要：{summary_text}")
    if open_threads:
        lines.append(f"未解线索：{'；'.join(open_threads)}")
    if ongoing:
        lines.append(f"进行中事件：{'；'.join(ongoing)}")
    if pending:
        lines.append(f"待确认：{'；'.join(pending)}")
    if outline:
        lines.append(f"即兴灵感（可选）：{outline}")

    return {
        "story_id": str(getattr(meta, "story_id", "") or ""),
        "title": str(getattr(meta, "title", "") or ""),
        "script_id": str(getattr(meta, "script_id", "") or ""),
        "memory_script_id": str(memory_script_id or ""),
        "turn_count": int(getattr(meta, "turn_count", 0) or 0),
        "scene": scene,
        "phase": phase,
        "location": location,
        "characters": characters,
        "summary": summary_text,
        "open_threads": open_threads,
        "ongoing_events": ongoing,
        "pending_confirmations": pending,
        "improv_outline": outline,
        "prompt_preview": "\n".join(lines),
    }
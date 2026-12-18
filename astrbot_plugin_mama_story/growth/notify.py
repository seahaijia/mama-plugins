"""Notification rendering and the real AstrBot sender adapter.

Notifications are plain system messages.  They never pass through the LLM,
never enter story context, and never claim "delivered" or "accepted": the host
API only tells us whether a platform instance was found and the send call did
not raise.
"""

from __future__ import annotations

import logging
from typing import Any, Protocol

from .text import truncate

LOGGER = logging.getLogger(__name__)


class NotificationSender(Protocol):
    async def send(self, target_umo: str, text: str) -> bool: ...


class ContextNotificationSender:
    """Adapter around ``Context.send_message``."""

    def __init__(self, context: Any) -> None:
        self.context = context

    async def send(self, target_umo: str, text: str) -> bool:
        # Imported lazily so unit tests can inject a fake sender without
        # importing the whole AstrBot message stack.
        from astrbot.api.message_components import Plain
        from astrbot.core.message.message_event_result import MessageChain

        chain = MessageChain([Plain(str(text))])
        result = await self.context.send_message(str(target_umo), chain)
        return bool(result)


def _number(payload: dict[str, Any]) -> str:
    try:
        return f"G{int(payload.get('seq') or 0):02d}"
    except (TypeError, ValueError):
        return "G??"


def _clip(value: Any, limit: int = 300) -> str:
    text, cut = truncate(str(value or ""), limit)
    return text if not cut else text + "（发 /成长 详情 查看全文）"


def _status_label(payload: dict[str, Any]) -> str:
    status = str(payload.get("status") or "")
    return {
        "proposed": "待审批",
        "applied": "已生效",
        "rejected": "已拒绝",
        "revoked": "已撤回",
    }.get(status, status or "未知")


def render_notification(payload: dict[str, Any]) -> str:
    event = str(payload.get("event") or payload.get("status") or "")
    if event == "approval_switched":
        enabled = bool(payload.get("enabled"))
        if enabled:
            return (
                "【苏知晚 · 成长审批设置】\n"
                "状态：已开启（新提案需你同意才生效）\n"
                "操作：/成长 审批 状态 可随时查看"
            )
        return (
            "【苏知晚 · 成长审批设置】\n"
            "状态：已关闭（苏知晚可自主生效，但每次都会通知你）\n"
            "操作：/成长 审批 状态 可随时查看"
        )

    number = _number(payload)
    status = str(payload.get("status") or "")
    if event == "proposed" or status == "proposed":
        return (
            f"【苏知晚 · 成长提案 #{number}】（状态：待审批）\n"
            f"影响范围：{payload.get('impact') or '未说明'}\n"
            f"改前：{_clip(payload.get('before_text'))}\n"
            f"改后：{_clip(payload.get('after_text'))}\n"
            f"原因：{payload.get('reason') or '未说明'}\n"
            f"操作：/成长 同意 {number} 或 /成长 拒绝 {number}"
        )
    if event == "applied" or status == "applied":
        origin = str(payload.get("origin") or "manual")
        approval = "已关闭，自主生效" if origin == "auto" else "已通过"
        return (
            f"【苏知晚 · 成长已生效 #{number}】（审批：{approval}）\n"
            f"影响范围：{payload.get('impact') or '未说明'}\n"
            f"改前：{_clip(payload.get('before_text'))}\n"
            f"改后：{_clip(payload.get('after_text'))}\n"
            f"原因：{payload.get('reason') or '未说明'}\n"
            f"操作：/成长 撤回 {number} 可恢复"
        )
    if event == "rejected" or status == "rejected":
        return (
            f"【苏知晚 · 成长提案 #{number}】（状态：已拒绝）\n"
            f"影响范围：{payload.get('impact') or '未说明'}\n"
            f"改前：{_clip(payload.get('before_text'))}\n"
            f"改后：{_clip(payload.get('after_text'))}\n"
            f"原因：{payload.get('reason') or '未说明'}\n"
            "操作：无需操作；如仍希望调整，可发 /成长 反思"
        )
    if event == "revoked" or status == "revoked":
        return (
            f"【苏知晚 · 成长提案 #{number}】（状态：已撤回）\n"
            f"影响范围：{payload.get('impact') or '未说明'}\n"
            f"改前：{_clip(payload.get('before_text'))}\n"
            f"改后：{_clip(payload.get('after_text'))}\n"
            f"原因：{payload.get('reason') or '未说明'}\n"
            "正文已恢复到改前内容。\n"
            "操作：无"
        )
    return f"【苏知晚 · 成长通知 #{number}】\n状态：{_status_label(payload)}\n操作：/成长 列表"


def proposal_payload(
    *,
    event: str,
    detail: dict[str, Any],
    seq: int | None = None,
) -> dict[str, Any]:
    payload = {
        "event": str(event),
        "proposal_id": str(detail.get("proposal_id") or ""),
        "seq": int(seq if seq is not None else (detail.get("seq") or 0)),
        "doc_id": str(detail.get("doc_id") or ""),
        "doc_title": str(detail.get("doc_title") or ""),
        "status": str(detail.get("status") or ""),
        "origin": str(detail.get("origin") or "manual"),
        "before_text": str(detail.get("before_text") or ""),
        "after_text": str(detail.get("after_text") or ""),
        "reason": str(detail.get("reason") or ""),
        "impact": str(detail.get("impact") or ""),
        "created_at": str(detail.get("created_at") or ""),
        "decided_at": str(detail.get("decided_at") or ""),
    }
    payload["text"] = render_notification(payload)
    return payload


def approval_payload(*, enabled: bool, switch_event_id: int | None) -> dict[str, Any]:
    payload = {
        "event": "approval_switched",
        "enabled": bool(enabled),
        "switch_event_id": int(switch_event_id or 0),
    }
    payload["text"] = render_notification(payload)
    return payload
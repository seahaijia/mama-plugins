"""v1.2.4：事件是否实际发生的回复后复核。

注入只说明该事件作为候选进入了本轮上下文，并不代表它在剧情中已经发生。
这里在助手回复生成后，用后台 provider 做一次轻量 JSON 判定：只有明确确认
“已实际发生”的候选事件才允许推进为 triggered；未确认、解析失败、超时等
一律 fail-closed，保持原状态等待后续回合再次注入与复核。
"""

from __future__ import annotations

import asyncio
import inspect
from typing import Any, Awaitable, Callable

from .textutil import parse_json_loose


def _parse_happened(raw: str) -> bool | None:
    try:
        parsed = parse_json_loose(raw or "")
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(parsed, dict):
        return None
    value = parsed.get("happened")
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "yes", "happened", "occurred", "1"):
            return True
        if lowered in ("false", "no", "not_happened", "not happened", "0"):
            return False
    status = str(parsed.get("status") or "").strip().lower()
    if status in ("happened", "occurred", "yes", "true"):
        return True
    if status in ("not_happened", "not happened", "no", "false"):
        return False
    return None


class EventConfirmService:
    """对已注入的事件候选做“是否实际发生”复核。"""

    def __init__(
        self,
        provider_getter: Callable[[str], Awaitable[Any] | Any],
        timeout: float = 30.0,
    ) -> None:
        self._provider_getter = provider_getter
        self._timeout = float(timeout or 30.0)

    async def _get_provider(self, umo: str) -> Any:
        result = self._provider_getter(umo)
        if inspect.isawaitable(result):
            result = await result
        return result

    async def confirm(
        self,
        *,
        umo: str,
        user_message: str,
        assistant_message: str,
        candidates: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        if not candidates:
            return []
        try:
            provider = await self._get_provider(umo)
        except Exception:  # noqa: BLE001
            provider = None
        if provider is None:
            return []

        outcomes: list[dict[str, Any]] = []
        for entry in candidates:
            heading = str(entry.get("heading") or "").strip()
            text = str(entry.get("text") or "").strip()
            if not heading or not text:
                outcomes.append({"entry": entry, "happened": None, "raw": "missing"})
                continue
            prompt = (
                "你是剧情事件状态复核器，不是角色，不参与对话。\n"
                "判断下面的“候选事件”是否已经在【本轮助手回复】中实际发生，"
                "而不是仅仅被提到、预约、计划、暗示或仍停留在将来。\n"
                "判定标准：事件的核心动作/场景已在助手回复中完成并成为既成事实，"
                "才输出 happened=true；只是提及、提议、约定、准备、预告、"
                "或用户单方面提到但尚未发生，一律 happened=false。\n\n"
                f"【候选事件】\n{heading}\n{text[:1200]}\n\n"
                f"【本轮用户消息】\n{str(user_message or '')[:1200]}\n\n"
                f"【本轮助手回复】\n{str(assistant_message or '')[:2000]}\n\n"
                '只输出一个 JSON 对象：{"happened": true} 或 {"happened": false}，'
                "不要解释、Markdown 或代码块。"
            )
            raw = ""
            happened: bool | None = None
            try:
                response = await asyncio.wait_for(
                    provider.text_chat(
                        prompt=prompt,
                        system_prompt=(
                            "你是剧情事件状态复核器，只输出 JSON，不参与角色扮演。"
                            "无法确定时输出 {\"happened\": false}。"
                        ),
                    ),
                    timeout=self._timeout,
                )
                raw = str(getattr(response, "completion_text", "") or "")
                happened = _parse_happened(raw)
            except Exception:  # noqa: BLE001
                happened = None
            outcomes.append({"entry": entry, "happened": happened, "raw": raw})
        return outcomes
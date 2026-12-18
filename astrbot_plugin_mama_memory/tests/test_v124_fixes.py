"""v1.2.4 专项回归：日记前情回顾渲染 + 事件确认后才推进。"""

from __future__ import annotations

import asyncio
import unittest

from astrbot_plugin_mama_memory.core.event_confirm import (
    EventConfirmService,
    _parse_happened,
)
from astrbot_plugin_mama_memory.core.injector import Injector
from astrbot_plugin_mama_memory.core.setting_index import (
    SettingItem,
    SettingSearchResult,
)
from astrbot_plugin_mama_memory.main import SuzhiwanMemoryPlugin


def _diary(index: int, heading: str) -> SettingItem:
    return SettingItem(
        doc_id="diary_doc",
        doc_title="苏知晚｜日记（suzhiwan-story）",
        doc_kind="diary",
        chunk_index=index,
        heading=heading,
        text=f"当天日记正文{index}。",
        score=0.9,
        cos=0.9,
        keyword=0.9,
        knowledge="known",
    )


class DiaryRecallRenderTest(unittest.TestCase):
    def test_diary_entries_have_timestamp_and_no_replay_warning(self):
        injector = object.__new__(Injector)
        result = SettingSearchResult(
            query="擦鞋柜",
            items=[_diary(1, "2026-12-18 10:50"), _diary(2, "2026-12-18 10:32")],
        )
        text, logs = injector._render_setting_block(
            result, anchor_text="", budget=2000
        )
        self.assertIn("前情回顾·日记｜时间：2026-12-18 10:50", text)
        self.assertIn("已发生，禁止重演", text)
        self.assertIn("禁止重演、禁止当作当前场景叙述", text)
        self.assertTrue(all(log.get("injected") for log in logs))

    def test_diary_entries_are_capped_per_turn_even_if_search_returns_more(self):
        injector = object.__new__(Injector)
        result = SettingSearchResult(
            query="擦鞋柜",
            items=[
                _diary(1, "2026-12-18 04:04"),
                _diary(2, "2026-12-18 06:47"),
                _diary(3, "2026-12-18 10:50"),
            ],
        )
        text, logs = injector._render_setting_block(
            result, anchor_text="", budget=5000
        )
        self.assertIn("当天日记正文1", text)
        self.assertIn("当天日记正文2", text)
        self.assertNotIn("当天日记正文3", text)
        self.assertIn("diary_per_turn_cap", [log.get("reason") for log in logs])


class EventConfirmParseTest(unittest.TestCase):
    def test_parse_happened_strict_bool_and_fail_closed(self):
        self.assertTrue(_parse_happened('{"happened": true}'))
        self.assertFalse(_parse_happened('{"happened": false}'))
        self.assertTrue(_parse_happened('```json\n{"happened": true}\n```'))
        self.assertIsNone(_parse_happened("不是 JSON"))
        self.assertIsNone(_parse_happened('{"happened": "maybe"}'))
        self.assertIsNone(_parse_happened('{"foo": 1}'))

    def test_provider_failure_returns_no_outcome(self):
        async def run():
            service = EventConfirmService(lambda umo: None, timeout=1)
            return await service.confirm(
                umo="u",
                user_message="u",
                assistant_message="a",
                candidates=[{"heading": "01｜x", "text": "x"}],
            )

        self.assertEqual(asyncio.run(run()), [])


class EventConfirmAdvanceTest(unittest.IsolatedAsyncioTestCase):
    async def test_only_confirmed_event_is_marked_triggered(self):
        class FakeIndex:
            def __init__(self):
                self.calls = []

            def mark_event_injected(self, doc_id, heading, **kwargs):
                self.calls.append((doc_id, heading, kwargs))
                return [0]

        class FakeConfirm:
            def __init__(self, happened):
                self.happened = happened

            async def confirm(self, **kwargs):
                entry = kwargs["candidates"][0]
                return [{"entry": entry, "happened": self.happened, "raw": "{}"}]

        plugin = object.__new__(SuzhiwanMemoryPlugin)
        plugin.setting_index = FakeIndex()
        plugin.event_confirm = FakeConfirm(False)
        pending = [{"doc_id": "doc", "doc_title": "事件池", "heading": "07｜家长会", "text": "家长会"}]
        await plugin._confirm_pending_events(
            umo="u", user_message="提一嘴家长会", assistant_message="只是提到", pending=pending
        )
        self.assertEqual(plugin.setting_index.calls, [])

        plugin.event_confirm = FakeConfirm(True)
        await plugin._confirm_pending_events(
            umo="u", user_message="家长会", assistant_message="家长会已经开完了", pending=pending
        )
        self.assertEqual(len(plugin.setting_index.calls), 1)
        doc_id, heading, kwargs = plugin.setting_index.calls[0]
        self.assertEqual((doc_id, heading), ("doc", "07｜家长会"))
        self.assertEqual(kwargs.get("actor"), "event_confirm")


if __name__ == "__main__":
    unittest.main()
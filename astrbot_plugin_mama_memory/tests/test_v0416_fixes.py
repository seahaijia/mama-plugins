"""v0.4.16 专项回归：主线自动推进 + 「上一件」持久记录 + 冷却中提示。

覆盖：
- 事件真实注入后，同标题片段自动从 untriggered 推进为 triggered（不再重复推同一条）；
- 下一轮候选顺着推进到下一条主线；
- 预览（record_progress=False）不会推进事件状态；
- 「上一件」持久保存最近一次真实注入事件，连续自由发挥不会清空；
- 冷却期内「下一件」显示「冷却中」。
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any

from astrbot_plugin_mama_memory.core.injector import COOLDOWN_EVENT_LABEL, UNKNOWN_EVENT_LABEL
from astrbot_plugin_mama_memory.main import SuzhiwanMemoryPlugin

EVENT_POOL_MD = (
    "# 事件池\n\n"
    "## 01｜校门口接人\n\n第一次在校门口接人（专用记号甲）。\n\n"
    "## 02｜搬入别墅与初步安顿\n\n搬进别墅安顿下来（专用记号乙）。\n\n"
    "## 03｜第一次家庭晚饭\n\n第一顿家庭晚饭（专用记号丙）。\n"
)


class FakeContext:
    def __init__(self) -> None:
        self.routes = []

    def register_web_api(self, route, handler, methods, desc):
        self.routes.append((route, methods, desc))

    async def get_using_provider_async(self, umo, locale="zh-CN"):
        return None


class V0416FixesTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="szw_v0416_")
        os.environ["SUZHIWAN_DATA_DIR"] = self.tmp.name
        self.plugin = SuzhiwanMemoryPlugin(
            FakeContext(),
            {
                "owner_ids": "1035014622",
                "prod_platform_ids": "dafeiyu",
                "test_platform_ids": "dafeiyu2",
                "persona_owner_ids": "1035014622",
            },
        )
        await self.plugin.initialize()
        if self.plugin._setting_task is not None:
            await self.plugin._setting_task
        self.db = self.plugin.db
        self.index = self.plugin.setting_index
        self.doc = self.plugin.persona_store.create_import(
            "苏知晚与伽伽｜事件池", EVENT_POOL_MD, kind="event_pool", active=True, priority=100
        )
        await self.index.sync(doc_ids=[self.doc["id"]])
        self.index.grant_document(self.doc["id"], knowledge="known")
        for chunk in self.db.setting_chunks_for(self.doc["id"]):
            if chunk.get("event_status") not in ("untriggered", "conditions_met"):
                self.index.set_event_status(self.doc["id"], chunk["chunk_index"], "untriggered")

    async def asyncTearDown(self) -> None:
        await self.plugin.terminate()
        self.tmp.cleanup()

    def status_of(self, needle: str) -> str:
        for chunk in self.db.setting_chunks_for(self.doc["id"]):
            if needle in (chunk.get("text") or "") or needle in (chunk.get("heading") or ""):
                return str(chunk.get("event_status") or "")
        raise AssertionError(f"未找到包含 {needle!r} 的片段")

    async def build(self, *, query: str = "晚上吃什么", umo: str = "u", record_progress: bool = True):
        return await self.plugin.injector.build(
            query=query,
            umo=umo,
            persona_id="苏知晚",
            record_progress=record_progress,
        )

    def progress(self, umo: str = "u") -> dict[str, Any]:
        raw = self.db.get_session_state(umo)["progress_json"]
        return json.loads(raw)

    async def test_injected_event_waits_for_confirmation_then_next_points_to_next_mainline(self):
        self.plugin.settings.update({"proactive_cooldown_turns": 0})
        self.assertEqual(self.status_of("校门口"), "untriggered")
        await self.build()
        p1 = self.progress()
        self.assertTrue(p1["now"].startswith("01｜"), p1)
        self.assertEqual(p1["last"], "—")
        # v1.2.4：单纯注入不推进状态，下一件仍是当前候选。
        self.assertTrue(p1["next"].startswith("01｜"), p1)
        self.assertEqual(self.status_of("校门口"), "untriggered")

        # 确认实际发生后才会推进到 triggered，并允许下一轮进入 02。
        self.index.mark_event_injected(
            self.doc["id"], "01｜校门口接人", actor="event_confirm", evidence="test"
        )
        await self.build()
        p2 = self.progress()
        self.assertTrue(p2["now"].startswith("02｜"), p2)
        self.assertTrue(p2["last"].startswith("01｜"), p2)
        self.assertTrue(p2["next"].startswith("02｜"), p2)
        self.assertEqual(self.status_of("校门口"), "triggered")
        self.assertEqual(self.status_of("搬入别墅"), "untriggered")

    async def test_last_event_survives_multiple_free_turns(self):
        self.plugin.settings.update({"proactive_cooldown_turns": 4})
        await self.build()  # 第 1 轮注入 01
        p1 = self.progress()
        self.assertTrue(p1["now"].startswith("01｜"), p1)
        # 冷却期内：下一件显示冷却中，上一件/现在按规则记录
        self.assertEqual(p1["next"], COOLDOWN_EVENT_LABEL)

        await self.build()  # 第 2 轮自由发挥
        p2 = self.progress()
        self.assertTrue(p2["last"].startswith("01｜"), p2)
        self.assertEqual(p2["now"], UNKNOWN_EVENT_LABEL)

        await self.build()  # 第 3 轮仍然自由发挥，上一件不能被清空
        p3 = self.progress()
        self.assertTrue(p3["last"].startswith("01｜"), p3)
        self.assertEqual(p3["now"], UNKNOWN_EVENT_LABEL)

    async def test_preview_does_not_advance_event_status(self):
        await self.build(record_progress=False)
        self.assertEqual(self.status_of("校门口"), "untriggered")

    async def test_mark_event_injected_marks_only_same_heading(self):
        changed = self.index.mark_event_injected(self.doc["id"], "01｜校门口接人")
        self.assertTrue(changed)
        self.assertEqual(self.status_of("校门口"), "triggered")
        self.assertEqual(self.status_of("搬入别墅"), "untriggered")
        self.assertEqual(self.status_of("第一次家庭晚饭"), "untriggered")
        # 不会重复推进已经 triggered 的片段
        self.assertEqual(self.index.mark_event_injected(self.doc["id"], "01｜校门口接人"), [])


if __name__ == "__main__":
    unittest.main()
"""v0.4.13 专项回归：当前时间线注入、三格事件进度（上一件 / 现在 / 下一件）、szw_events。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any

from astrbot_plugin_mama_memory.core.injector import (
    COOLDOWN_EVENT_LABEL,
    Injector,
    UNKNOWN_EVENT_LABEL,
)
from astrbot_plugin_mama_memory.main import SuzhiwanMemoryPlugin

PLUGIN_DIR = Path(__file__).resolve().parents[1]


class FakeContext:
    def __init__(self) -> None:
        self.routes = []

    def register_web_api(self, route, handler, methods, desc):
        self.routes.append((route, methods, desc))

    async def get_using_provider_async(self, umo, locale="zh-CN"):
        return None


class _StubItem:
    heading = "07｜原学校家长会与第一次训诫室（转学决定）"
    text = ""
    doc_title = "固定主线"


class _StubSettingIndex:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def event_sequence_state(self):
        return (7, False)

    def proactive_events(self, **kwargs):
        self.calls.append(kwargs)
        return [_StubItem()]


class V0413FixesTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="szw_v0413_")
        os.environ["SUZHIWAN_DATA_DIR"] = self.tmp.name
        self.plugin = SuzhiwanMemoryPlugin(
            FakeContext(),
            {"owner_ids": "1035014622"},
        )
        await self.plugin.initialize()
        if self.plugin._setting_task is not None:
            await self.plugin._setting_task

    async def asyncTearDown(self) -> None:
        await self.plugin.terminate()
        self.tmp.cleanup()

    async def test_timeline_text_injected_each_turn(self) -> None:
        self.plugin.db.upsert_session_state("u-tl", timeline_text="转学首周，周四傍晚，别墅客厅")
        res = await self.plugin.injector.build(query="今天过得怎么样", umo="u-tl", persona_id="苏知晚")
        self.assertIn("- 当前时间线：转学首周，周四傍晚，别墅客厅", res.memory_block)

        # 清空后不再出现该行，回到「没有手动登记的剧情状态」提示
        self.plugin.db.upsert_session_state("u-tl", timeline_text="")
        res2 = await self.plugin.injector.build(query="今天过得怎么样", umo="u-tl", persona_id="苏知晚")
        self.assertNotIn("当前时间线：", res2.memory_block)
        self.assertIn("当前没有手动登记的剧情状态", res2.memory_block)

    def test_event_label_shortening(self) -> None:
        self.assertEqual(Injector._event_label("01｜校门口接人"), "01｜校门口接人")
        self.assertEqual(
            Injector._event_label("R07｜校服：每天都要穿裙子围绕私立学校的日常统一校服展开生活化冲突。"),
            "R07｜校服：每天都要穿裙子",
        )
        self.assertTrue(Injector._event_label("").endswith(UNKNOWN_EVENT_LABEL))

    async def test_progress_recorded_and_rotates(self) -> None:
        inj = self.plugin.injector
        pace = {"turn": 1, "last_event_turn": 1, "event_count": 1}
        inj._record_event_progress(
            umo="u-prog",
            event_logs=[
                {
                    "injected": True,
                    "heading": "01｜校门口接人",
                    "text": "校门口正文",
                    "doc_title": "固定主线",
                }
            ],
            proactive_enabled=False,
            retrieval_active=True,
            mainline_locked_now=False,
            pace=pace,
            event_budget=800,
        )
        p1 = json.loads(self.plugin.db.get_session_state("u-prog")["progress_json"])
        self.assertEqual(p1["last"], "—")
        self.assertEqual(p1["now"], "01｜校门口接人")
        self.assertEqual(p1["next"], UNKNOWN_EVENT_LABEL)

        # 下一轮没有事件注入（自由发挥）→ 上一件变成上一轮的事件，现在为「未知事件」
        inj._record_event_progress(
            umo="u-prog",
            event_logs=[],
            proactive_enabled=False,
            retrieval_active=True,
            mainline_locked_now=False,
            pace={"turn": 2, "last_event_turn": 1, "event_count": 1},
            event_budget=800,
        )
        p2 = json.loads(self.plugin.db.get_session_state("u-prog")["progress_json"])
        self.assertEqual(p2["last"], "01｜校门口接人")
        self.assertEqual(p2["now"], UNKNOWN_EVENT_LABEL)

    async def test_build_writes_progress_json(self) -> None:
        res = await self.plugin.injector.build(query="你好", umo="u-build", persona_id="苏知晚")
        self.assertIsNotNone(res)
        state = self.plugin.db.get_session_state("u-build")
        self.assertIsNotNone(state)
        p = json.loads(state["progress_json"])
        self.assertEqual(p["last"], "—")
        self.assertEqual(p["now"], UNKNOWN_EVENT_LABEL)
        self.assertIn("updated_at", p)

    def test_peek_next_event_uses_proactive_candidate(self) -> None:
        inj = self.plugin.injector
        stub = _StubSettingIndex()
        old_index = inj.setting_index
        inj.setting_index = stub
        try:
            pace = {"turn": 10, "last_event_turn": 1, "event_count": 1}
            label = inj._peek_next_event_label(
                proactive_enabled=True,
                retrieval_active=True,
                mainline_locked_now=False,
                pace=pace,
                event_budget=800,
            )
            self.assertTrue(label.startswith("07｜"), label)
            self.assertIn("原学校家长会", label)
            self.assertEqual(len(stub.calls), 1)

            # 冷却中 → 明确显示「冷却中」（v0.4.16 起不再显示未知事件）
            self.plugin.settings.update({"proactive_cooldown_turns": 50})
            label_cd = inj._peek_next_event_label(
                proactive_enabled=True,
                retrieval_active=True,
                mainline_locked_now=False,
                pace={"turn": 2, "last_event_turn": 1, "event_count": 1},
                event_budget=800,
            )
            self.assertEqual(label_cd, COOLDOWN_EVENT_LABEL)

            # 关闭主动事件 → 没有确定候选
            label_off = inj._peek_next_event_label(
                proactive_enabled=False,
                retrieval_active=True,
                mainline_locked_now=False,
                pace=pace,
                event_budget=800,
            )
            self.assertEqual(label_off, UNKNOWN_EVENT_LABEL)
        finally:
            inj.setting_index = old_index

    def test_frontend_and_command_wired(self) -> None:
        html = (PLUGIN_DIR / "pages" / "memory" / "index.html").read_text(encoding="utf-8")
        js = (PLUGIN_DIR / "pages" / "memory" / "app.js").read_text(encoding="utf-8")
        main_py = (PLUGIN_DIR / "main.py").read_text(encoding="utf-8")
        for marker in ("scene-timeline", "ev-last", "ev-now", "ev-next", "btn-progress-refresh"):
            self.assertIn(marker, html)
        # 主线进度三格必须在「总览」面板内，而不是「知情权限」
        ov = html.find('id="panel-overview"')
        kn = html.find('id="panel-knowledge"')
        pg = html.find('id="event-progress"')
        self.assertTrue(0 <= ov < pg < kn, (ov, pg, kn))
        self.assertIn("timeline_text", js)
        self.assertIn("renderProgress", js)
        self.assertIn('@filter.command("szw_events")', main_py)


if __name__ == "__main__":
    unittest.main()
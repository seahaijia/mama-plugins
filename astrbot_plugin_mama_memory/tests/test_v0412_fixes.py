"""v0.4.12 专项回归：每轮字数上限注入、事件候选模板防剧透、临场自由空间强度。"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from typing import Any

from astrbot_plugin_mama_memory.core.injector import Injector
from astrbot_plugin_mama_memory.core.settings import Settings
from astrbot_plugin_mama_memory.main import SuzhiwanMemoryPlugin


class FakeContext:
    def __init__(self) -> None:
        self.routes = []

    def register_web_api(self, route, handler, methods, desc):
        self.routes.append((route, methods, desc))

    async def get_using_provider_async(self, umo, locale="zh-CN"):
        return None


class V0412FixesTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="szw_v0412_")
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

    async def build(self, query: str = "今天吃什么"):
        return await self.plugin.injector.build(query=query, umo="u", persona_id="苏知晚")

    async def test_reply_char_limit_injected_every_turn(self) -> None:
        res = await self.build()
        self.assertIn("篇幅（硬性）", res.core_block)
        self.assertIn("不超过 120 字", res.core_block)

        self.plugin.settings.update({"reply_char_limit": 90})
        res2 = await self.build()
        self.assertIn("不超过 90 字", res2.core_block)
        self.assertNotIn("不超过 120 字", res2.core_block)

        # 0 表示关闭该条约束
        self.plugin.settings.update({"reply_char_limit": 0})
        res3 = await self.build()
        self.assertNotIn("篇幅（硬性）", res3.core_block)

    def test_event_template_no_future_spoiler(self) -> None:
        logs: list[dict[str, Any]] = [
            {
                "injected": True,
                "line": "- [苏知晚与伽伽｜固定主线与阶段事件池｜01｜校门口接人] 校门口正文",
                "heading": "01｜校门口接人",
                "text": "01｜校门口接人",
            }
        ]
        text = Injector._render_events(logs, None)
        self.assertIn("本轮最多只围绕这 1 条", text)
        self.assertIn("尚未发生的主线节点", text)
        self.assertNotIn("转学", text)
        self.assertNotIn("剪发", text)
        self.assertNotIn("已敲定安排", text)

    async def test_free_play_mode(self) -> None:
        # 默认：保持原有「允许制造小意外」文案
        res = await self.build()
        self.assertIn("临场自由空间", res.memory_block)
        self.assertIn("允许制造小意外", res.memory_block)

        # weak：只自然接话，不跳时间、不加新行程
        self.plugin.settings.update({"free_play_mode": "weak"})
        res_weak = await self.build()
        self.assertIn("临场自由空间", res_weak.memory_block)
        self.assertIn("不主动跳时间", res_weak.memory_block)
        self.assertNotIn("允许临时改主意", res_weak.memory_block)
        self.assertNotIn("允许制造小意外", res_weak.memory_block)

        # off：整块不注入
        self.plugin.settings.update({"free_play_mode": "off"})
        res_off = await self.build()
        self.assertNotIn("临场自由空间", res_off.memory_block)

        # 非法值回退 default
        self.plugin.settings.update({"free_play_mode": "oops"})
        res_bad = await self.build()
        self.assertIn("允许制造小意外", res_bad.memory_block)

    def test_settings_coerce_new_keys(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            s = Settings(Path(td), {"reply_char_limit": "150", "free_play_mode": "weak"})
            self.assertEqual(s.get("reply_char_limit"), 150)
            self.assertEqual(s.get("free_play_mode"), "weak")
            self.assertEqual(Settings(Path(td), {}).get("reply_char_limit"), 120)
            self.assertEqual(Settings(Path(td), {}).get("free_play_mode"), "default")


if __name__ == "__main__":
    unittest.main()
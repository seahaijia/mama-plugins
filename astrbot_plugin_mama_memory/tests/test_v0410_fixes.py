"""v0.4.10 专项回归：Cxx 条件池隔离、隐藏主线五正则、format_guard 对齐与配置修复。"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from astrbot_plugin_mama_memory.core.setting_index import (
    SettingIndex,
    split_setting_chunks,
)
from astrbot_plugin_mama_memory.core.settings import Settings
from astrbot_plugin_mama_memory.main import SuzhiwanMemoryPlugin


class FakeContext:
    def __init__(self) -> None:
        self.routes = []

    def register_web_api(self, route, handler, methods, desc):
        self.routes.append((route, methods, desc))

    async def get_using_provider_async(self, umo, locale="zh-CN"):
        return None


class V0410FixesTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="szw_v0410_")
        os.environ["SUZHIWAN_DATA_DIR"] = self.tmp.name
        self.plugin = SuzhiwanMemoryPlugin(
            FakeContext(),
            {"owner_ids": "1035014622"},
        )
        await self.plugin.initialize()
        if self.plugin._setting_task is not None:
            await self.plugin._setting_task
        self.db = self.plugin.db
        self.index = self.plugin.setting_index

    async def asyncTearDown(self) -> None:
        await self.plugin.terminate()
        self.tmp.cleanup()

    async def make_event_doc(self, content: str) -> dict[str, Any]:
        doc = self.plugin.persona_store.create_import(
            "苏知晚与伽伽｜事件池", content, kind="event_pool", active=True, priority=100
        )
        await self.index.sync(doc_ids=[doc["id"]])
        self.index.grant_document(doc["id"], knowledge="known")
        for chunk in self.db.setting_chunks_for(doc["id"]):
            if chunk.get("event_status") not in ("untriggered", "conditions_met"):
                self.index.set_event_status(doc["id"], chunk["chunk_index"], "untriggered")
        return doc

    def mark_happened(self, doc_id: str, needle: str) -> None:
        for chunk in self.db.setting_chunks_for(doc_id):
            if needle in (chunk.get("text") or ""):
                idx = int(chunk["chunk_index"])
                current = str(chunk.get("event_status") or "")
                if current == "needs_review":
                    self.index.set_event_status(doc_id, idx, "untriggered")
                    current = "untriggered"
                if current == "untriggered":
                    self.index.set_event_status(doc_id, idx, "conditions_met")
                    current = "conditions_met"
                if current == "conditions_met":
                    self.index.set_event_status(doc_id, idx, "triggered")
                self.index.set_event_status(doc_id, idx, "happened")
                return
        raise AssertionError(f"未找到 {needle!r}")

    def test_hidden_mainline_5_and_chapters_not_swallowed(self) -> None:
        text = (
            "隐藏主线四｜理发屋事件、坦白与完整记忆恢复\n\n理发屋坦白正文。\n\n"
            "隐藏主线五\n\n剪刀划伤与医院谈心正文。\n\n"
            "五、缓和期日常、双向磨合与海洋馆过渡（约 1～2 个月）\n\n海洋馆正文。\n\n"
            "六、GPT独立表达与第一阶段收尾\n\n海边告别正文。\n"
        )
        chunks = split_setting_chunks(text, 480)
        by_body = {b: h for h, b in chunks}
        self.assertEqual(by_body["剪刀划伤与医院谈心正文。"], "隐藏主线五")
        self.assertEqual(
            by_body["海洋馆正文。"],
            "五、缓和期日常、双向磨合与海洋馆过渡（约 1～2 个月）",
        )
        self.assertEqual(by_body["海边告别正文。"], "六、GPT独立表达与第一阶段收尾")
        self.assertEqual(SettingIndex.event_seq_num("隐藏主线五", ""), 105)
        self.assertIsNone(SettingIndex.event_seq_num("六、GPT独立表达与第一阶段收尾", ""))

    async def test_cxx_never_enters_random_pool_and_checks_prereq(self) -> None:
        doc = await self.make_event_doc(
            "# 事件池\n\n"
            "10｜第一次家长会\n\n家长会正文。\n\n"
            "C07｜家长会后的清算\n\n触发条件：家长会结束后回到家。\n清算总账正文。\n\n"
            "R01｜食物与条件交换\n\n顺手买奶茶正文。\n"
        )
        self.plugin.settings.update({"proactive_random_every": 1, "proactive_cooldown_turns": 0})
        for _ in range(6):
            picked = self.index.proactive_events(prefer_random=True, max_items=1)
            self.assertEqual(len(picked), 1)
            self.assertTrue(picked[0].heading.startswith("R01"))
            self.assertNotIn("清算总账正文", picked[0].text)

        # 即使语义搜到 C07，10 未发生前也必须拦截
        res1 = await self.plugin.injector.build(
            query="家长会后回家清算总账", umo="u", persona_id="苏知晚"
        )
        self.assertNotIn("清算总账正文", res1.text)
        self.mark_happened(doc["id"], "家长会正文")
        # 把 R01 也标为 happened，排除随机池占坑，验证 C07 在 10 完成后可通过语义检索进入
        self.mark_happened(doc["id"], "顺手买奶茶正文")
        res2 = await self.plugin.injector.build(
            query="家长会结束后回到家清算总账正文", umo="u", persona_id="苏知晚"
        )
        self.assertIn("清算总账正文", res2.text)

    async def test_format_guard_and_empty_memory_fallback(self) -> None:
        res = await self.plugin.injector.build(
            query="今天吃什么", umo="u", persona_id="苏知晚"
        )
        self.assertIn("玩家写在（）内的内容苏知晚绝对听不见", res.core_block)
        self.assertIn("妈妈", res.core_block)
        self.assertIn("本轮没有检索到需要主动提起的长期记忆", res.memory_block)

    def test_prefix_cache_mode_bool_coercion(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            s = Settings(Path(td), {"prefix_cache_mode": "false"})
            self.assertFalse(s.get("prefix_cache_mode"))
            s.update({"prefix_cache_mode": "0"})
            self.assertFalse(s.get("prefix_cache_mode"))
            s.update({"prefix_cache_mode": "true"})
            self.assertTrue(s.get("prefix_cache_mode"))


if __name__ == "__main__":
    unittest.main()

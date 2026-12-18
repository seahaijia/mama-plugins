"""v0.4.7 专项回归：主动事件、批量提取、现实时间解耦。

覆盖任务书里的验收点：
- 主动事件冷却 0 / 冷却期自由空间 / 关闭开关 / 标题行 / 同事件正文合并 / 不跳号 / 随机穿插
- 提取默认关闭、批量阈值、限流不调用、预筛、提示词不含现实时间
- 记忆不再写入现实时间、排序不依赖时间、旧时间数据不被破坏
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from typing import Any

from astrbot_plugin_mama_memory.core.extractor import ExtractionContext
from astrbot_plugin_mama_memory.main import SuzhiwanMemoryPlugin


class FakeContext:
    def __init__(self) -> None:
        self.routes: list[tuple[str, list[str], str]] = []

    def register_web_api(self, route, handler, methods, desc):
        self.routes.append((route, methods, desc))

    async def get_using_provider_async(self, umo, locale="zh-CN"):
        return None


class RecordingProvider:
    def __init__(self, payload: Any = None) -> None:
        self.payload = payload if payload is not None else {"memories": []}
        self.calls = 0
        self.prompts: list[str] = []

    async def text_chat(self, prompt, system_prompt=None):
        self.calls += 1
        self.prompts.append(prompt)
        text = (
            self.payload
            if isinstance(self.payload, str)
            else json.dumps(self.payload, ensure_ascii=False)
        )
        return SimpleNamespace(completion_text=text)


class PluginBase(unittest.IsolatedAsyncioTestCase):
    config: dict[str, Any] = {}

    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="szw_v047_")
        os.environ["SUZHIWAN_DATA_DIR"] = self.tmp.name
        self.plugin = SuzhiwanMemoryPlugin(
            FakeContext(),
            {"owner_ids": "1035014622",
             "prod_platform_ids": "dafeiyu",
             "test_platform_ids": "dafeiyu2",
             **self.config},
        )
        await self.plugin.initialize()
        self.assertTrue(self.plugin._initialized)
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
            status = chunk.get("event_status")
            if status not in ("untriggered", "conditions_met"):
                self.index.set_event_status(doc["id"], chunk["chunk_index"], "untriggered")
        return doc

    def event_status(self, doc_id: str, needle: str) -> int:
        for chunk in self.db.setting_chunks_for(doc_id):
            if needle in (chunk.get("text") or ""):
                return int(chunk["chunk_index"])
        raise AssertionError(f"未找到包含 {needle!r} 的片段")

    def mark_happened(self, doc_id: str, needle: str) -> None:
        idx = self.event_status(doc_id, needle)
        current = ""
        for chunk in self.db.setting_chunks_for(doc_id):
            if int(chunk["chunk_index"]) == idx:
                current = str(chunk.get("event_status") or "")
                break
        if current == "needs_review":
            self.index.set_event_status(doc_id, idx, "untriggered")
            current = "untriggered"
        if current == "untriggered":
            self.index.set_event_status(doc_id, idx, "conditions_met")
            current = "conditions_met"
        if current == "conditions_met":
            self.index.set_event_status(doc_id, idx, "triggered")
        self.index.set_event_status(doc_id, idx, "happened")

    async def build(self, query: str = "今天晚上做什么"):
        return await self.plugin.injector.build(
            query=query, umo="u", persona_id="苏知晚"
        )


# ---------------- A. 主动事件 ----------------


class ProactiveEventTest(PluginBase):
    async def test_cooldown_zero_is_respected(self):
        doc = await self.make_event_doc(
            "# 事件池\n\n## 01｜转学前的头发整理\n\n开学前夜，理发店专用记号甲。\n\n"
            "## 02｜搬入别墅\n\n搬进别墅专用记号乙。\n"
        )
        self.plugin.settings.update({"proactive_cooldown_turns": 0})
        first = await self.build()
        second = await self.build()
        self.assertIn("专用记号甲", first.text)
        # 冷却 0 = 每轮都可以推，不能被 `or 2` 改回 2 轮；
        # v1.2.4 起注入不自动推进，未确认前下一轮仍推同一条主线。
        self.assertIn("专用记号甲", second.text)
        self.assertNotIn("专用记号乙", second.text)

    async def test_cooldown_suppresses_and_offers_free_space(self):
        doc = await self.make_event_doc(
            "# 事件池\n\n## 01｜转学前的头发整理\n\n开学前夜，理发店专用记号甲。\n"
        )
        self.plugin.settings.update({"proactive_cooldown_turns": 2})
        first = await self.build()
        self.assertIn("专用记号甲", first.text)
        second = await self.build()
        self.assertNotIn("专用记号甲", second.text)
        self.assertIn("临场自由空间", second.text)

    async def test_disabled_event_switch_blocks_event_and_free_space(self):
        doc = await self.make_event_doc(
            "# 事件池\n\n## 01｜转学前的头发整理\n\n开学前夜，理发店专用记号甲。\n"
        )
        self.plugin.settings.update({"proactive_event_enabled": False})
        result = await self.build(query="理发 转学 头发")
        self.assertNotIn("专用记号甲", result.text)
        # 事件块标题（可能的发展 / 随机临场引子）与临场自由空间都不应出现。
        self.assertNotIn("## 可能的发展", result.text)
        self.assertNotIn("随机临场引子", result.text)
        self.assertNotIn("临场自由空间", result.text)
        self.assertEqual(result.event_items, [])

    async def test_meta_title_lines_are_not_injected(self):
        doc = await self.make_event_doc(
            "# 事件池\n\n## 01｜转学前的头发整理\n\n"
            "触发时机：\n剧情方向：\n老师傅替伽伽剪出专用记号乙。\n"
        )
        result = await self.build()
        self.assertIn("专用记号乙", result.text)
        self.assertNotIn("触发时机：", result.text)
        self.assertNotIn("剧情方向：", result.text)

    async def test_event_body_after_section_headings_is_merged(self):
        doc = await self.make_event_doc(
            "# 事件池\n\n## 07｜转学前的头发整理\n\n"
            "### 触发时机\n\n开学前一天晚上。\n\n"
            "### 剧情方向\n\n去街角那家专用记号丙。\n\n"
            "伽伽坐在理发椅上，母亲反复叮嘱只剪专用记号乙。\n"
        )
        result = await self.build()
        # 不能只注入「07｜...」标题，必须带上正文里的理发屋与专用记号乙。
        self.assertIn("07｜转学前的头发整理", result.text)
        self.assertIn("专用记号丙", result.text)
        self.assertIn("专用记号乙", result.text)

    async def test_sequence_never_skips_ahead(self):
        doc = await self.make_event_doc(
            "# 事件池\n\n## 01｜第一件事\n\n第一件事的正文。\n\n"
            "## 02｜第二件事\n\n第二件事的正文。\n\n"
            "## 03｜第三件事\n\n第三件事的正文。\n"
        )
        self.plugin.settings.update({"proactive_cooldown_turns": 0})
        first = await self.build()
        self.assertIn("第一件事的正文", first.text)
        self.assertNotIn("第三件事的正文", first.text)
        self.mark_happened(doc["id"], "第一件事的正文")
        second = await self.build()
        self.assertIn("第二件事的正文", second.text)
        self.assertNotIn("第三件事的正文", second.text)

    async def test_out_of_order_event_is_blocked(self):
        doc = await self.make_event_doc(
            "# 事件池\n\n## 01｜第一件事\n\n第一件事的正文。\n\n"
            "## 03｜第三件事\n\n第三件事的正文。\n"
        )
        # 01 仍在，03 属于未来编号，不得抢跑。
        result = await self.build()
        self.assertIn("第一件事的正文", result.text)
        self.assertNotIn("第三件事的正文", result.text)

    async def test_random_event_can_take_a_turn(self):
        doc = await self.make_event_doc(
            "# 事件池\n\n## 01｜第一件事\n\n第一件事的正文。\n\n"
            "## R01｜雨天的便利店\n\n苏知晚拐进便利店买热饮。\n"
        )
        self.plugin.settings.update({"proactive_random_every": 1})
        result = await self.build()
        self.assertIn("R01", result.text)
        self.assertIn("便利店", result.text)

    async def test_locked_mainline_never_mixes_random(self):
        doc = await self.make_event_doc(
            "# 事件池\n\n## 18｜树洞暴露\n\n锁定连续主线，禁止插入任何随机事件。\n\n"
            "## R01｜雨天的便利店\n\n苏知晚拐进便利店买热饮。\n"
        )
        self.plugin.settings.update({"proactive_random_every": 1})
        result = await self.build()
        self.assertIn("树洞暴露", result.text)
        self.assertNotIn("便利店", result.text)


# ---------------- B. 批量提取 ----------------


class BatchExtractionTest(PluginBase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.provider = RecordingProvider(
            {
                "memories": [
                    {
                        "source_index": 1,
                        "category": "habit",
                        "subject": "gaga",
                        "content": "伽伽睡前要听音乐。",
                        "knowledge_status": "told",
                        "review_status": "confirmed",
                        "confidence": 0.9,
                        "is_long_term": True,
                    }
                ]
            }
        )
        self.plugin.extractor.provider_getter = lambda umo: asyncio.sleep(0, result=self.provider)

    def ctx(self, index: int, text: str | None = None) -> ExtractionContext:
        return ExtractionContext(
            "dafeiyu:FriendMessage:1035014622",
            "苏知晚",
            text or f"我今天买了第{index}本书，很喜欢",
            "（嗯）",
            f"m{index}",
            "1",
            "伽伽",
            False,
            "",
        )

    def fast_settings(self, **patch: Any) -> None:
        self.plugin.settings.update(
            {
                "extraction_enabled": True,
                "extraction_min_interval": 0,
                "extraction_max_per_hour": 0,
                "extraction_batch_size": 3,
                **patch,
            }
        )

    async def test_default_off_means_no_model_call(self):
        self.assertFalse(bool(self.plugin.settings.get("extraction_enabled")))
        self.assertEqual(int(self.plugin.settings.get("extraction_max_per_hour")), 6)
        self.assertEqual(int(self.plugin.settings.get("extraction_min_interval")), 600)
        self.assertFalse(self.plugin.extractor.schedule(self.ctx(1)))
        await self.plugin.extractor.queue.join()
        self.assertEqual(self.provider.calls, 0)
        self.assertEqual(self.plugin.db.list_extraction_logs(5), [])

    async def test_batch_threshold_calls_model_once(self):
        self.fast_settings()
        for index in range(3):
            self.assertTrue(self.plugin.extractor.schedule(self.ctx(index)))
        await self.plugin.extractor.queue.join()
        self.assertEqual(self.provider.calls, 1)
        log = self.plugin.db.list_extraction_logs(1)[0]
        self.assertEqual(log["status"], "ok")
        batch = (log.get("parsed") or {}).get("_batch") or {}
        self.assertEqual(batch.get("candidates"), 3)
        self.assertEqual(batch.get("calls"), 1)

    async def test_below_threshold_keeps_pending_without_call(self):
        self.fast_settings(extraction_batch_size=5)
        self.plugin.extractor.schedule(self.ctx(1))
        self.plugin.extractor.schedule(self.ctx(2))
        await self.plugin.extractor.queue.join()
        self.assertEqual(self.provider.calls, 0)
        self.assertEqual(self.plugin.extractor.pending_count("dafeiyu:FriendMessage:1035014622"), 2)

    async def test_hourly_cap_blocks_second_call_and_keeps_pending(self):
        self.fast_settings(extraction_batch_size=1, extraction_max_per_hour=1)
        self.plugin.extractor.schedule(self.ctx(1))
        await self.plugin.extractor.queue.join()
        self.assertEqual(self.provider.calls, 1)
        self.plugin.extractor.schedule(self.ctx(2))
        await self.plugin.extractor.queue.join()
        self.assertEqual(self.provider.calls, 1)
        self.assertEqual(self.plugin.extractor.pending_count("dafeiyu:FriendMessage:1035014622"), 1)

    async def test_min_interval_blocks_without_calling(self):
        self.fast_settings(extraction_batch_size=1, extraction_min_interval=3600)
        self.plugin.extractor.schedule(self.ctx(1))
        await self.plugin.extractor.queue.join()
        self.assertEqual(self.provider.calls, 1)
        self.plugin.extractor.schedule(self.ctx(2))
        await self.plugin.extractor.queue.join()
        self.assertEqual(self.provider.calls, 1)

    async def test_local_filter_skips_greetings(self):
        self.fast_settings(extraction_batch_size=1)
        for text in ("在吗", "哈哈哈哈", "嗯嗯", "好的", "？"):
            self.assertFalse(self.plugin.extractor.schedule(self.ctx(1, text)))
        self.assertTrue(self.plugin.extractor.schedule(self.ctx(2, "我今天买了一本旧书")))
        await self.plugin.extractor.queue.join()
        self.assertEqual(self.provider.calls, 1)

    async def test_retry_is_capped(self):
        self.fast_settings(extraction_batch_size=1, extraction_max_retries=1)
        self.provider.payload = "这不是 JSON"
        self.plugin.extractor.schedule(self.ctx(1))
        await self.plugin.extractor.queue.join()
        # 1 次正常 + 最多 1 次重试，不能无限重试。
        self.assertEqual(self.provider.calls, 2)
        log = self.plugin.db.list_extraction_logs(1)[0]
        self.assertEqual(log["status"], "failed")

    async def test_prompt_has_no_real_world_time(self):
        prompt = self.plugin.extractor._build_prompt([self.ctx(1), self.ctx(2)], [])
        self.assertNotIn("当前时间", prompt)
        self.assertNotIn("2026-", prompt)
        self.assertIn("现实日期", prompt)
        self.assertIn("source_index", prompt)
        self.assertIn("2. 伽伽", prompt)


# ---------------- C. 现实时间解耦 ----------------


class NoRealTimeTest(PluginBase):
    async def make_memory(self, content: str, **kwargs: Any) -> dict[str, Any]:
        payload = {
            "content": content,
            "category": "habit",
            "subject": "gaga",
            "knowledge_status": "told",
            "review_status": "confirmed",
            "confidence": 0.9,
            "is_long_term": True,
        }
        payload.update(kwargs)
        memory, _action = await self.plugin.memory_store.create(payload, tenant_key="dafeiyu")
        return memory

    async def test_new_memory_writes_no_real_time(self):
        memory = await self.make_memory("伽伽喜欢在雨天听爵士。")
        self.assertFalse(memory.get("recorded_at"))
        self.assertFalse(memory.get("updated_at"))
        self.assertFalse(memory.get("created_at"))
        self.assertFalse(memory.get("known_at"))

    async def test_temporary_state_has_no_expiry(self):
        memory = await self.make_memory(
            "伽伽今天很累。", category="temporary_state", review_status="observation"
        )
        self.assertFalse(memory.get("expires_at"))

    async def test_update_does_not_refresh_time(self):
        memory = await self.make_memory("伽伽喜欢可乐。", category="preference")
        before = self.db.get_memory(memory["id"])
        self.db.update_memory(memory["id"], {"content": "伽伽喜欢无糖可乐。"})
        after = self.db.get_memory(memory["id"])
        self.assertEqual(before.get("updated_at") or "", after.get("updated_at") or "")

    async def test_grant_knowledge_writes_no_time(self):
        memory = await self.make_memory("伽伽怕打雷。", knowledge_status="unknown")
        updated = self.plugin.memory_store.grant_knowledge(memory["id"], "told", evidence="告知", tenant_key="dafeiyu")
        self.assertEqual(updated["knowledge_status"], "told")
        self.assertFalse(updated.get("known_at"))

    async def test_sorting_does_not_use_time(self):
        low = await self.make_memory("伽伽喜欢橘子。", category="preference", importance=1)
        high = await self.make_memory("伽伽对花生过敏。", category="fact", importance=5)
        mid = await self.make_memory("伽伽常熬夜。", category="habit", importance=3)
        items = self.db.list_memories(limit=10)["items"]
        self.assertEqual([item["id"] for item in items][:1], [high["id"]])
        self.assertLess(
            [item["id"] for item in items].index(high["id"]),
            [item["id"] for item in items].index(mid["id"]),
        )

    async def test_legacy_time_values_are_preserved_and_still_visible(self):
        memory = await self.make_memory("伽伽小时候住在沈阳。")
        self.db.update_memory(
            memory["id"],
            {
                "recorded_at": "2020-01-01T01:02:03+08:00",
                "updated_at": "2020-01-02T01:02:03+08:00",
                "expires_at": "2000-01-01T00:00:00+08:00",
            },
        )
        stored = self.db.get_memory(memory["id"])
        self.assertEqual(stored["recorded_at"], "2020-01-01T01:02:03+08:00")
        self.assertEqual(stored["expires_at"], "2000-01-01T00:00:00+08:00")
        # 过期时间不再隐藏记忆：仍能进入索引候选与注入候选。
        self.assertIn(memory["id"], [item["id"] for item in self.db.all_indexable_memories()])
        result = await self.build("伽伽小时候住哪里")
        self.assertIn("沈阳", result.text)

    async def test_expire_no_longer_archives(self):
        memory = await self.make_memory("伽伽今天没睡好。", category="temporary_state")
        self.db.update_memory(memory["id"], {"expires_at": "2000-01-01T00:00:00+08:00"})
        self.assertEqual(self.plugin.memory_store.expire(), 0)
        self.assertEqual(self.db.get_memory(memory["id"])["status"], "active")


if __name__ == "__main__":
    unittest.main()

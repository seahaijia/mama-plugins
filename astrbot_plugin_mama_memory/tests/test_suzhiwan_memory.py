"""苏知晚专属记忆：核心行为自动化测试。

运行：
    E:\\dafeiyu\\runtime\\python\\python.exe -m pytest tests -q
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from astrbot_plugin_mama_memory.core import page_api as page_api_module
from astrbot_plugin_mama_memory.core.extractor import ExtractionContext
from astrbot_plugin_mama_memory.main import SuzhiwanMemoryPlugin
from astrbot_plugin_mama_memory.core.memory import MemoryValidationError


class FakeContext:
    def __init__(self):
        self.routes = []

    def register_web_api(self, route, handler, methods, desc):
        self.routes.append((route, methods, desc))

    async def get_using_provider_async(self, umo, locale="zh-CN"):
        return None


class FakeProvider:
    def __init__(self, payload=None):
        self.payload = payload or {"memories": []}
        self.calls = 0

    async def text_chat(self, prompt, system_prompt=None):
        self.calls += 1
        text = self.payload if isinstance(self.payload, str) else json.dumps(self.payload, ensure_ascii=False)
        return SimpleNamespace(completion_text=text)


class FakeEvent:
    def __init__(
        self,
        text="昨晚没放歌，我翻来覆去睡不着",
        message_id="m1",
        *,
        persona="苏知晚",
        sender="1035014622",
        group="",
    ):
        self.unified_msg_origin = f"dafeiyu:FriendMessage:{sender}"
        self.message_str = text
        self.message_obj = SimpleNamespace(message_id=message_id)
        self.persona = persona
        self.sender = sender
        self.group = group

    def get_sender_id(self):
        return self.sender

    def get_sender_name(self):
        return "伽伽"

    def get_group_id(self):
        return self.group

    def get_extra(self, key, default=None):
        return self.persona if key == "_trace_persona_id" else default

    def plain_result(self, text):
        return text


class FakeRequest:
    def __init__(self, args=None, json_data=None):
        self.args = args or {}
        self._json = json_data

    async def get_json(self, silent=True):
        return self._json


class PluginTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="szw_test_")
        os.environ["SUZHIWAN_DATA_DIR"] = self.tmp.name
        self.plugin = SuzhiwanMemoryPlugin(
            FakeContext(),
            {
                "owner_ids": "1035014622",
                "prod_platform_ids": "dafeiyu",
                "test_platform_ids": "dafeiyu2",
                "persona_owner_ids": "1035014622",
                "extraction_enabled": True,
                # v0.4.7：默认改批量提取，测试需要即时结算，这里显式设为 1 条一批。
                "extraction_batch_size": 1,
                "extraction_max_per_hour": 0,
                "extraction_min_interval": 0,
            },
        )
        await self.plugin.initialize()
        self.assertTrue(self.plugin._initialized)

    async def asyncTearDown(self):
        await self.plugin.terminate()
        self.tmp.cleanup()

    async def make_memory(self, content, **kwargs):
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
        return await self.plugin.memory_store.create(payload, tenant_key="dafeiyu")

    async def run_extraction(self, context, payload):
        fake = FakeProvider(payload)
        self.plugin.extractor.provider_getter = lambda umo: asyncio.sleep(0, result=fake)
        self.assertTrue(self.plugin.extractor.schedule(context))
        await self.plugin.extractor.queue.join()
        return fake

    # ---------- 人格与格式 ----------
    async def test_core_persona_injected_every_turn_and_not_duplicated(self):
        req = SimpleNamespace(prompt="今天好累", system_prompt="BASE")
        event = FakeEvent("今天好累")
        await self.plugin.on_llm_request(event, req)
        self.assertIn("SZW_CORE_BEGIN", req.system_prompt)
        self.assertIn("苏知晚", req.system_prompt)
        self.assertIn("伽伽", req.system_prompt)
        self.assertIn("全角括号", req.system_prompt)
        await self.plugin.on_llm_request(event, req)
        self.assertEqual(req.system_prompt.count("SZW_CORE_BEGIN"), 1)
        self.assertEqual(req.system_prompt.count("SZW_MEM_BEGIN"), 1)

    async def test_persona_documents_are_seeded_and_original_preserved(self):
        docs = {d["id"]: d for d in self.plugin.persona_store.list_documents()}
        self.assertEqual(set(docs), {"core_persona", "worldview", "relations", "format_rules"})
        core = self.plugin.persona_store.get_document("core_persona")
        self.assertGreater(len(core["content"]), 5000)
        self.assertIn("苏知晚", core["content"])

    # ---------- 语义检索 ----------
    async def test_semantic_retrieval_of_different_wording(self):
        await self.make_memory("伽伽晚上需要播放音乐才能入睡。")
        result = await self.plugin.retriever.search("昨晚没放歌，我翻来覆去睡不着")
        self.assertEqual(result.status, "ok")
        self.assertTrue(result.items)
        self.assertIn("播放音乐", result.items[0].memory["content"])
        self.assertGreater(result.items[0].score, 0.45)

    async def test_retrieval_log_written(self):
        await self.make_memory("伽伽晚上需要播放音乐才能入睡。")
        req = SimpleNamespace(prompt="昨晚没放歌，我翻来覆去睡不着", system_prompt="BASE")
        await self.plugin.on_llm_request(FakeEvent(), req)
        logs = self.plugin.db.list_retrieval_logs(10)
        self.assertTrue(logs)
        self.assertIn("SZW_MEM_BEGIN", logs[0]["injected_text"])

    # ---------- 知情权限 ----------
    async def test_secret_hidden_but_observable_cue_visible(self):
        await self.make_memory(
            "伽伽童年曾因为公开表演产生严重恐惧。",
            category="experience",
            knowledge_status="unknown",
            review_status="confirmed",
            confidence=0.8,
            observable_cues="伽伽在人多的时候会紧张，回避上台。",
        )
        result = await self.plugin.injector.build(
            query="她在人多的时候好紧张，是不是不喜欢上台",
            umo="dafeiyu:FriendMessage:1035014622",
            persona_id="苏知晚",
        )
        self.assertNotIn("童年曾因为公开表演", result.text)
        self.assertIn("人多的时候会紧张", result.text)
        self.assertIn("不要替伽伽解释", result.text)

    async def test_grant_observation_turns_into_known_history(self):
        memory, _ = await self.make_memory(
            "伽伽童年曾因为公开表演产生严重恐惧。",
            category="experience",
            knowledge_status="inferred",
            review_status="observation",
            confidence=0.4,
            observable_cues="伽伽在人多的时候会紧张，回避上台。",
        )
        self.plugin.memory_store.grant_knowledge(memory["id"], "told", evidence="伽伽亲口告诉我", tenant_key="dafeiyu")
        after = self.plugin.db.get_memory(memory["id"])
        self.assertEqual(after["knowledge_status"], "told")
        self.assertEqual(after["review_status"], "confirmed")
        result = await self.plugin.injector.build(
            query="她在人多的时候好紧张，是不是不喜欢上台",
            umo="dafeiyu:FriendMessage:1035014622",
            persona_id="苏知晚",
        )
        self.assertIn("童年曾因为公开表演", result.text)
        events = self.plugin.db.list_knowledge_events(memory["id"])
        self.assertTrue(events)
        self.assertEqual(events[0]["to_status"], "told")

    async def test_temporary_state_never_injected_as_long_term(self):
        await self.make_memory(
            "伽伽今天很累。",
            category="temporary_state",
            review_status="confirmed",
        )
        result = await self.plugin.injector.build(query="今天很累", umo="dafeiyu:FriendMessage:1035014622", persona_id="苏知晚")
        self.assertNotIn("伽伽今天很累", result.text)

    # ---------- G1 记忆真实性 ----------
    async def test_dream_content_never_confirmed_as_real_experience(self):
        memory, _ = await self.plugin.memory_store.create(
            {
                "content": "伽伽小时候上台表演吓哭了。",
                "category": "experience", "subject": "gaga",
                "knowledge_status": "told", "review_status": "confirmed",
                "confidence": 0.95, "is_long_term": True,
            },
            source={"source_message": "我梦见小时候上台表演吓哭了。"},
            tenant_key="dafeiyu",
        )
        self.assertEqual(memory["category"], "unconfirmed")
        self.assertEqual(memory["knowledge_status"], "unknown")
        self.assertEqual(memory["review_status"], "observation")
        self.assertFalse(memory["is_long_term"])
        self.assertLessEqual(memory["confidence"], 0.4)

    async def test_dream_fact_can_still_be_saved_as_real_experience(self):
        memory, _ = await self.plugin.memory_store.create(
            {
                "content": "伽伽以前做过这个梦。",
                "category": "experience", "subject": "gaga",
                "knowledge_status": "told", "review_status": "confirmed",
                "confidence": 0.9, "is_long_term": True,
            },
            source={"source_message": "我以前做过这个梦。"},
            tenant_key="dafeiyu",
        )
        self.assertEqual(memory["category"], "experience")
        self.assertEqual(memory["review_status"], "confirmed")
        self.assertEqual(memory["knowledge_status"], "told")

    async def test_hypothetical_event_is_downgraded(self):
        memory, _ = await self.plugin.memory_store.create(
            {
                "content": "伽伽小时候上台表演吓哭了。",
                "category": "experience", "subject": "gaga",
                "knowledge_status": "told", "review_status": "confirmed",
                "confidence": 0.9, "is_long_term": True,
            },
            source={"source_message": "如果我小时候上台表演，一定会吓哭。"},
            tenant_key="dafeiyu",
        )
        self.assertEqual(memory["category"], "unconfirmed")
        self.assertEqual(memory["review_status"], "observation")
        self.assertEqual(memory["knowledge_status"], "unknown")

    async def test_future_plan_is_not_saved_as_history(self):
        memory, _ = await self.plugin.memory_store.create(
            {
                "content": "伽伽明天去商场。",
                "category": "shared_event", "subject": "gaga",
                "knowledge_status": "told", "review_status": "confirmed",
                "confidence": 0.9, "is_long_term": True,
            },
            source={"source_message": "我明天去商场。"},
            tenant_key="dafeiyu",
        )
        self.assertEqual(memory["category"], "temporary_state")
        self.assertFalse(memory["is_long_term"])
        self.assertNotEqual(memory["category"], "shared_event")

    async def test_explicit_real_experience_is_still_saved(self):
        memory, _ = await self.plugin.memory_store.create(
            {
                "content": "伽伽昨天去了商场。",
                "category": "experience", "subject": "gaga",
                "knowledge_status": "told", "review_status": "confirmed",
                "confidence": 0.9, "is_long_term": True,
            },
            source={"source_message": "昨天我去了商场。"},
            tenant_key="dafeiyu",
        )
        self.assertEqual(memory["category"], "experience")
        self.assertEqual(memory["review_status"], "confirmed")

    async def test_plot_record_is_saved_but_not_auto_known(self):
        memory, _ = await self.plugin.memory_store.create(
            {
                "content": "伽伽在剧情里已经去了学校。",
                "category": "experience", "subject": "gaga",
                "knowledge_status": "told", "review_status": "confirmed",
                "confidence": 0.9, "is_long_term": True,
            },
            source={"source_message": "昨天剧情里已经记录，伽伽去了学校。"},
            tenant_key="dafeiyu",
        )
        self.assertEqual(memory["category"], "experience")
        self.assertEqual(memory["knowledge_status"], "unknown")

    async def test_joke_is_not_saved_as_preference(self):
        memory, _ = await self.plugin.memory_store.create(
            {
                "content": "伽伽喜欢喝可乐。",
                "category": "preference", "subject": "gaga",
                "knowledge_status": "told", "review_status": "confirmed",
                "confidence": 0.9, "is_long_term": True,
            },
            source={"source_message": "我开玩笑说我喜欢喝可乐。"},
            tenant_key="dafeiyu",
        )
        self.assertEqual(memory["category"], "unconfirmed")
        self.assertEqual(memory["review_status"], "observation")

    # ---------- G2 Persona 隔离 ----------
    async def test_target_persona_is_injected(self):
        req = SimpleNamespace(prompt="你好", system_prompt="BASE")
        await self.plugin.on_llm_request(FakeEvent("你好", persona="苏知晚"), req)
        self.assertIn("SZW_CORE_BEGIN", req.system_prompt)

    async def test_other_persona_is_not_injected(self):
        req = SimpleNamespace(prompt="你好", system_prompt="BASE")
        await self.plugin.on_llm_request(FakeEvent("你好", persona="default"), req)
        self.assertNotIn("SZW_CORE_BEGIN", req.system_prompt)

    async def test_missing_persona_is_not_injected(self):
        req = SimpleNamespace(prompt="你好", system_prompt="BASE")
        await self.plugin.on_llm_request(FakeEvent("你好", persona=None), req)
        self.assertNotIn("SZW_CORE_BEGIN", req.system_prompt)

    async def test_owner_and_private_scope_still_enforced(self):
        stranger = SimpleNamespace(prompt="你好", system_prompt="BASE")
        await self.plugin.on_llm_request(FakeEvent("你好", sender="999", persona="苏知晚"), stranger)
        self.assertNotIn("SZW_CORE_BEGIN", stranger.system_prompt)

        group = SimpleNamespace(prompt="你好", system_prompt="BASE")
        await self.plugin.on_llm_request(FakeEvent("你好", group="g1", persona="苏知晚"), group)
        self.assertNotIn("SZW_CORE_BEGIN", group.system_prompt)

    # ---------- G3 状态枚举 ----------
    async def test_valid_status_and_review_status_can_be_updated(self):
        memory, _ = await self.make_memory("伽伽晚上需要播放音乐才能入睡。")
        after = await self.plugin.memory_store.update(
            memory["id"], {"status": "archived", "review_status": "pending"},
            tenant_key="dafeiyu",
        )
        self.assertEqual(after["status"], "archived")
        self.assertEqual(after["review_status"], "pending")

    async def test_invalid_status_is_rejected(self):
        memory, _ = await self.make_memory("伽伽晚上需要播放音乐才能入睡。")
        with self.assertRaises(MemoryValidationError):
            await self.plugin.memory_store.update(memory["id"], {"status": "banana"}, tenant_key="dafeiyu")

    async def test_invalid_review_status_is_rejected(self):
        memory, _ = await self.make_memory("伽伽晚上需要播放音乐才能入睡。")
        with self.assertRaises(MemoryValidationError):
            await self.plugin.memory_store.update(memory["id"], {"review_status": "banana"}, tenant_key="dafeiyu")

    async def test_page_api_invalid_status_returns_error(self):
        memory, _ = await self.make_memory("伽伽晚上需要播放音乐才能入睡。")
        old_request = page_api_module.request
        try:
            page_api_module.request = FakeRequest(json_data={"id": memory["id"], "status": "banana", "tenant_key": "dafeiyu"})
            result = await self.plugin.page_api.memories_update()
            self.assertEqual(result["status"], "error")
            page_api_module.request = FakeRequest(json_data={"id": memory["id"], "review_status": "banana", "tenant_key": "dafeiyu"})
            result = await self.plugin.page_api.memories_update()
            self.assertEqual(result["status"], "error")
        finally:
            page_api_module.request = old_request

    # ---------- G4 合并不升级知情 ----------
    async def test_merge_unknown_with_told_stays_unknown(self):
        existing, _ = await self.make_memory(
            "伽伽童年曾因为公开表演产生严重恐惧。",
            category="experience", knowledge_status="unknown",
            review_status="confirmed",
        )
        incoming = self.plugin.memory_store.normalize_candidate(
            {
                "content": "伽伽童年曾因为公开表演产生严重恐惧。",
                "category": "experience", "subject": "gaga",
                "knowledge_status": "told", "review_status": "confirmed",
                "confidence": 0.99,
            }
        )
        merged = self.plugin.memory_store.merge_duplicate(existing, incoming, actor="test", tenant_key="dafeiyu")
        self.assertEqual(merged["knowledge_status"], "unknown")
        self.assertEqual(self.plugin.db.list_knowledge_events(existing["id"]), [])

    async def test_merge_unknown_with_witnessed_stays_unknown(self):
        existing, _ = await self.make_memory(
            "伽伽童年曾因为公开表演产生严重恐惧。",
            category="experience", knowledge_status="unknown",
            review_status="observation",
        )
        incoming = self.plugin.memory_store.normalize_candidate(
            {
                "content": "伽伽童年曾因为公开表演产生严重恐惧。",
                "category": "experience", "subject": "gaga",
                "knowledge_status": "witnessed", "review_status": "confirmed",
                "confidence": 0.99,
            }
        )
        merged = self.plugin.memory_store.merge_duplicate(existing, incoming, actor="test", tenant_key="dafeiyu")
        self.assertEqual(merged["knowledge_status"], "unknown")
        self.assertEqual(merged["review_status"], "observation")

    async def test_grant_knowledge_still_upgrades_and_audits(self):
        memory, _ = await self.make_memory(
            "伽伽童年曾因为公开表演产生严重恐惧。",
            category="experience", knowledge_status="unknown",
            review_status="observation",
        )
        after = self.plugin.memory_store.grant_knowledge(
            memory["id"], "told", evidence="伽伽亲口告诉我", tenant_key="dafeiyu"
        )
        self.assertEqual(after["knowledge_status"], "told")
        self.assertEqual(after["review_status"], "confirmed")
        events = self.plugin.db.list_knowledge_events(memory["id"])
        self.assertEqual(events[0]["to_status"], "told")

    # ---------- G5 事务 ----------
    async def test_transaction_supports_nested_calls(self):
        with self.plugin.db.transaction():
            self.plugin.db.set_meta("nested_test", "1")
            with self.plugin.db.transaction():
                self.plugin.db.set_meta("nested_test", "2")
        self.assertEqual(self.plugin.db.get_meta("nested_test"), "2")

    async def test_nested_transaction_rolls_back_all_levels(self):
        self.plugin.db.set_meta("nested_rollback", "before")
        with self.assertRaises(RuntimeError):
            with self.plugin.db.transaction():
                self.plugin.db.set_meta("nested_rollback", "outer")
                with self.plugin.db.transaction():
                    self.plugin.db.set_meta("nested_rollback", "inner")
                    raise RuntimeError("rollback")
        self.assertEqual(self.plugin.db.get_meta("nested_rollback"), "before")

    async def test_auto_merge_unknown_with_told_stays_unknown(self):
        first, _ = await self.make_memory(
            "伽伽童年曾因为公开表演产生严重恐惧。",
            category="experience", knowledge_status="unknown",
            review_status="observation",
        )
        second, action = await self.make_memory(
            "伽伽童年曾因为公开表演产生严重恐惧。",
            category="experience", knowledge_status="told",
            review_status="confirmed",
        )
        self.assertEqual(action, "duplicate")
        self.assertEqual(second["id"], first["id"])
        self.assertEqual(second["knowledge_status"], "unknown")
        self.assertEqual(second["review_status"], "observation")
        self.assertEqual(self.plugin.db.list_knowledge_events(first["id"]), [])

    async def test_supersede_rolls_back_on_midway_failure(self):
        old, _ = await self.make_memory("伽伽喜欢喝可乐。", category="preference")
        new, _ = await self.make_memory("伽伽不喜欢喝可乐。", category="preference")
        original = self.plugin.db.update_memory
        calls = {"n": 0}

        def flaky(*args, **kwargs):
            calls["n"] += 1
            result = original(*args, **kwargs)
            if calls["n"] == 2:
                raise RuntimeError("simulated write failure")
            return result

        with patch.object(self.plugin.db, "update_memory", flaky):
            with self.assertRaises(RuntimeError):
                self.plugin.memory_store.supersede(old["id"], new["id"], reason="test", tenant_key="dafeiyu")

        old_after = self.plugin.db.get_memory(old["id"])
        new_after = self.plugin.db.get_memory(new["id"])
        self.assertEqual(old_after["status"], "active")
        self.assertIsNone(old_after["superseded_by"])
        self.assertIsNone(new_after["supersedes_id"])

    async def test_merge_rolls_back_on_failure(self):
        existing, _ = await self.make_memory("伽伽晚上需要播放音乐才能入睡。")
        before_count = existing["evidence_count"]
        incoming = self.plugin.memory_store.normalize_candidate(
            {
                "content": "伽伽晚上需要播放音乐才能睡着。",
                "category": "habit", "subject": "gaga",
                "knowledge_status": "unknown", "review_status": "observation",
                "confidence": 0.8,
            }
        )
        with patch.object(self.plugin.db, "update_memory", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.plugin.memory_store.merge_duplicate(existing, incoming, actor="test", tenant_key="dafeiyu")
        after = self.plugin.db.get_memory(existing["id"])
        self.assertEqual(after["evidence_count"], before_count)

    # ---------- 动态记忆 ----------
    async def test_near_duplicate_is_merged(self):
        first, _ = await self.make_memory("伽伽晚上需要播放音乐才能入睡。")
        second, action = await self.make_memory("伽伽晚上需要播放音乐才能睡着。")
        self.assertEqual(action, "duplicate")
        self.assertEqual(first["id"], second["id"])
        rows = self.plugin.db.list_memories(query="播放音乐", status="all", limit=10)["items"]
        self.assertEqual(len(rows), 1)
        self.assertGreaterEqual(rows[0]["evidence_count"], 2)

    async def test_extraction_conflict_supersedes_and_keeps_history(self):
        old, _ = await self.make_memory("伽伽一直喜欢喝可乐。", category="preference")
        payload = {"memories": [{
            "category": "preference",
            "subject": "gaga",
            "content": "伽伽现在不喜欢喝可乐了。",
            "knowledge_status": "told",
            "review_status": "confirmed",
            "confidence": 0.95,
            "is_long_term": True,
            "relation": {"type": "conflict", "target_id": old["id"]},
        }]}
        ctx = ExtractionContext(
            umo="dafeiyu:FriendMessage:1035014622", persona_id="苏知晚", user_message="我现在不喜欢可乐了",
            assistant_message="（看他）嗯。", message_id="m-conflict",
            sender_id="1035014622", sender_name="伽伽", is_group=False, timestamp="",
        )
        await self.run_extraction(ctx, payload)
        old_after = self.plugin.db.get_memory(old["id"])
        rows = self.plugin.db.list_memories(query="可乐", status="all", limit=10)["items"]
        new = next(x for x in rows if "不喜欢" in x["content"])
        self.assertEqual(old_after["status"], "superseded")
        self.assertEqual(new["status"], "active")
        self.assertEqual(new["supersedes_id"], old["id"])
        history = self.plugin.db.list_history(old["id"])
        self.assertTrue(any(h["action"].startswith("superseded") for h in history))

    async def test_extraction_dedupe_and_temporary_expiry(self):
        payload = {"memories": [
            {
                "category": "habit", "subject": "gaga",
                "content": "伽伽晚上需要播放音乐才能入睡。",
                "knowledge_status": "told", "review_status": "confirmed",
                "confidence": 0.9, "is_long_term": True,
            },
            {
                "category": "temporary_state", "subject": "gaga",
                "content": "伽伽今天很累。",
                "knowledge_status": "told", "review_status": "observation",
                "confidence": 0.7,
            },
        ]}
        ctx1 = ExtractionContext("dafeiyu:FriendMessage:1035014622", "苏知晚", "我晚上要听歌才睡得着", "（嗯）", "m1", "1", "伽伽", False, "")
        ctx2 = ExtractionContext("dafeiyu:FriendMessage:1035014622", "苏知晚", "我晚上要听歌才睡得着", "（嗯）", "m2", "1", "伽伽", False, "")
        await self.run_extraction(ctx1, payload)
        await self.run_extraction(ctx2, payload)
        habits = self.plugin.db.list_memories(query="播放音乐", status="all", limit=10)["items"]
        self.assertEqual(len(habits), 1)
        self.assertGreaterEqual(habits[0]["evidence_count"], 2)
        temp = self.plugin.db.list_memories(query="今天很累", status="all", limit=10)["items"][0]
        self.assertEqual(temp["category"], "temporary_state")
        self.assertFalse(temp["is_long_term"])
        # v0.4.7：不再按现实时间生成到期时间，临时状态也不再自动设置 expires_at。
        self.assertFalse(temp["expires_at"])

    async def test_reaffirmation_after_supersede_creates_active_memory(self):
        old, _ = await self.make_memory("伽伽一直喜欢喝可乐。", category="preference")
        dislike, _ = await self.make_memory("伽伽现在不喜欢喝可乐了。", category="preference")
        self.plugin.memory_store.supersede(old["id"], dislike["id"], reason="test", tenant_key="dafeiyu")
        again, action = await self.make_memory("伽伽一直喜欢喝可乐。", category="preference")
        self.assertEqual(action, "created")
        self.assertEqual(again["status"], "active")
        self.assertEqual(self.plugin.db.get_memory(old["id"])["status"], "superseded")

    async def test_extraction_without_relation_still_detects_conflict(self):
        old, _ = await self.make_memory("伽伽喜欢听音乐。", category="preference")
        payload = {"memories": [{
            "category": "preference", "subject": "gaga",
            "content": "伽伽讨厌听音乐。",
            "knowledge_status": "told", "review_status": "confirmed",
            "confidence": 0.9, "is_long_term": True,
        }]}
        ctx = ExtractionContext("dafeiyu:FriendMessage:1035014622", "苏知晚", "我现在讨厌听音乐了", "（嗯）", "m-norel", "1", "伽伽", False, "")
        await self.run_extraction(ctx, payload)
        self.assertEqual(self.plugin.db.get_memory(old["id"])["status"], "superseded")

    async def test_extraction_bad_json_does_not_break_chat(self):
        ctx = ExtractionContext("dafeiyu:FriendMessage:1035014622", "苏知晚", "我今天去了商场", "（嗯）", "m-bad", "1", "伽伽", False, "")
        await self.run_extraction(ctx, "这不是 JSON")
        logs = self.plugin.db.list_extraction_logs(5)
        self.assertEqual(logs[0]["status"], "failed")
        self.assertTrue(logs[0]["error"])

    async def test_response_hook_schedules_without_blocking(self):
        fake = FakeProvider({"memories": [{
            "category": "habit", "subject": "gaga",
            "content": "伽伽睡前必须听音乐。",
            "knowledge_status": "told", "review_status": "confirmed",
            "confidence": 0.9, "is_long_term": True,
        }]})
        self.plugin.extractor.provider_getter = lambda umo: asyncio.sleep(0, result=fake)
        event = FakeEvent("我晚上要听歌才睡得着", "hook-1")
        await self.plugin.on_llm_response(event, SimpleNamespace(completion_text="（看着他）那就放着。"))
        await self.plugin.extractor.queue.join()
        logs = self.plugin.db.list_extraction_logs(5)
        self.assertEqual(logs[0]["status"], "ok")
        self.assertEqual(len(logs[0]["saved"]), 1)

    # ---------- 持久化与设置 ----------
    async def test_restart_keeps_memory(self):
        memory, _ = await self.make_memory("伽伽晚上需要播放音乐才能入睡。")
        await self.plugin.terminate()
        self.plugin = SuzhiwanMemoryPlugin(FakeContext(), {"owner_ids": "1035014622"})
        await self.plugin.initialize()
        self.assertTrue(self.plugin.db.get_memory(memory["id"]))

    async def test_settings_page_can_override_plugin_config_back_to_default(self):
        # 当前插件实例 config 里没有 max_memories=10，另起一个实例验证页面覆盖。
        await self.plugin.terminate()
        self.plugin = SuzhiwanMemoryPlugin(FakeContext(), {"max_memories": 10})
        await self.plugin.initialize()
        self.assertEqual(self.plugin.settings.get("max_memories"), 10)

        class Req(FakeRequest):
            pass

        old_request = page_api_module.request
        page_api_module.request = Req(json_data={"max_memories": 6})
        try:
            result = await self.plugin.page_api.settings_save()
        finally:
            page_api_module.request = old_request
        self.assertEqual(result["status"], "ok")
        self.plugin.settings.reload()
        self.assertEqual(self.plugin.settings.get("max_memories"), 6)

    # ---------- 管理页面 API ----------
    async def test_page_api_core_endpoints(self):
        old_request = page_api_module.request
        try:
            page_api_module.request = FakeRequest({"status": "active", "size": "10", "page": "0"})
            listing = await self.plugin.page_api.memories_list()
            self.assertEqual(listing["status"], "ok")

            page_api_module.request = FakeRequest(json_data={
                "content": "伽伽晚上需要播放音乐才能入睡。",
                "category": "habit", "subject": "gaga",
                "knowledge_status": "told", "review_status": "confirmed",
                "tenant_key": "dafeiyu",
            })
            created = await self.plugin.page_api.memories_create()
            self.assertEqual(created["status"], "ok")
            memory_id = created["data"]["memory"]["id"]

            page_api_module.request = FakeRequest({"id": memory_id})
            detail = await self.plugin.page_api.memories_get()
            self.assertEqual(detail["status"], "ok")
            self.assertEqual(detail["data"]["memory"]["id"], memory_id)

            page_api_module.request = FakeRequest(json_data={"query": "昨晚没放歌，我翻来覆去睡不着", "top_k": 3})
            search = await self.plugin.page_api.test_search()
            self.assertEqual(search["status"], "ok")
            self.assertTrue(search["data"]["items"])

            page_api_module.request = FakeRequest(json_data={"query": "昨晚没放歌，我翻来覆去睡不着"})
            preview = await self.plugin.page_api.retrieval_preview()
            self.assertEqual(preview["status"], "ok")
            self.assertIn("SZW_CORE_BEGIN", preview["data"]["text"])
        finally:
            page_api_module.request = old_request

    async def test_page_update_knowledge_also_confirms_review(self):
        memory, _ = await self.make_memory(
            "伽伽童年曾因为公开表演产生严重恐惧。",
            category="experience",
            knowledge_status="inferred",
            review_status="observation",
            observable_cues="伽伽在人多的时候会紧张。",
        )
        old_request = page_api_module.request
        page_api_module.request = FakeRequest(json_data={"id": memory["id"], "knowledge_status": "told", "tenant_key": "dafeiyu"})
        try:
            result = await self.plugin.page_api.memories_update()
        finally:
            page_api_module.request = old_request
        self.assertEqual(result["status"], "ok")
        after = self.plugin.db.get_memory(memory["id"])
        self.assertEqual(after["review_status"], "confirmed")
        self.assertEqual(after["knowledge_status"], "told")

    async def test_backup_and_restore(self):
        await self.make_memory("伽伽晚上需要播放音乐才能入睡。")
        old_request = page_api_module.request
        try:
            page_api_module.request = FakeRequest(json_data={"label": "test"})
            created = await self.plugin.page_api.backup_create()
            self.assertEqual(created["status"], "ok")
            name = created["data"]["name"]
            page_api_module.request = FakeRequest(json_data={"name": name})
            restored = await self.plugin.page_api.backup_restore()
            self.assertEqual(restored["status"], "ok")
            self.assertTrue(restored["data"]["pre_restore_backup"])
        finally:
            page_api_module.request = old_request

    def normalize(self, content, source, **overrides):
        payload = {
            "content": content,
            "category": "experience",
            "subject": "gaga",
            "knowledge_status": "told",
            "review_status": "confirmed",
            "confidence": 0.9,
            "is_long_term": True,
            "reality": "real",
        }
        payload.update(overrides)
        return self.plugin.memory_store.normalize_candidate(
            payload,
            source={"source_message": source, "source_session": "test"},
        )

    # ---------- F1 真实做梦经历识别 ----------
    async def test_f1_repeated_dream_is_dream_experience(self):
        record = self.normalize(
            "伽伽以前经常梦见小时候上台。",
            "我以前经常梦见小时候上台",
        )
        self.assertEqual(record["category"], "experience")
        self.assertEqual(record["review_status"], "confirmed")
        self.assertIn("梦见", record["content"])

    async def test_f1_changchang_dream_variant(self):
        record = self.normalize(
            "伽伽以前常常梦到小时候上台。",
            "我以前常常梦到小时候上台",
        )
        self.assertEqual(record["category"], "experience")

    async def test_f1_dream_content_never_real_experience(self):
        record = self.normalize(
            "伽伽小时候上台表演。",
            "我梦见小时候上台表演",
        )
        self.assertEqual(record["category"], "unconfirmed")
        self.assertEqual(record["review_status"], "observation")
        self.assertEqual(record["knowledge_status"], "unknown")
        self.assertLessEqual(record["confidence"], 0.4)

    async def test_f1_repeated_dream_does_not_confirm_dream_content(self):
        record = self.normalize(
            "伽伽小时候上台表演。",
            "我以前经常梦见小时候上台表演",
        )
        self.assertEqual(record["category"], "unconfirmed")
        self.assertEqual(record["knowledge_status"], "unknown")

    async def test_f1_real_childhood_event_kept(self):
        record = self.normalize(
            "伽伽小时候真的上台表演过。",
            "我小时候真的上台表演过",
        )
        self.assertEqual(record["category"], "experience")
        self.assertEqual(record["review_status"], "confirmed")

    # ---------- F2 假设独立于分类 ----------
    async def test_f2_hypothesis_as_preference_is_protected(self):
        record = self.normalize(
            "伽伽假设自己喜欢吃辣。",
            "假设我喜欢吃辣",
            category="preference",
        )
        self.assertEqual(record["category"], "unconfirmed")
        self.assertEqual(record["knowledge_status"], "unknown")

    async def test_f2_hypothesis_as_experience_is_protected(self):
        record = self.normalize(
            "伽伽假设自己上台表演。",
            "假设我上台表演",
            category="experience",
        )
        self.assertEqual(record["category"], "unconfirmed")
        self.assertEqual(record["review_status"], "observation")

    async def test_f2_real_preference_not_downgraded(self):
        record = self.normalize(
            "伽伽喜欢安静的地方。",
            "我喜欢安静的地方",
            category="preference",
        )
        self.assertEqual(record["category"], "preference")
        self.assertEqual(record["review_status"], "confirmed")

    async def test_f2_conditional_plan_not_fiction(self):
        record = self.normalize(
            "伽伽如果明天下雨就不出门。",
            "如果明天下雨，我就不出门",
            category="experience",
        )
        self.assertEqual(record["category"], "temporary_state")
        self.assertEqual(record["review_status"], "observation")
        self.assertNotEqual(record["category"], "unconfirmed")

    async def test_f2_mixed_real_preference_and_conditional_choice(self):
        record = self.normalize(
            "伽伽喜欢安静的地方，如果可以选择会住在郊区。",
            "我喜欢安静的地方，如果可以选择，我会住在郊区",
            category="preference",
        )
        self.assertEqual(record["category"], "preference")
        self.assertEqual(record["review_status"], "confirmed")

    async def test_f2_imagination_preference_not_downgraded(self):
        record = self.normalize(
            "伽伽喜欢幻想。",
            "我喜欢幻想",
            category="preference",
        )
        self.assertEqual(record["category"], "preference")
        self.assertEqual(record["review_status"], "confirmed")

    async def test_f2_unsplittable_mixed_is_conservative(self):
        record = self.normalize(
            "伽伽梦见自己上台，如果可以选择就不紧张了。",
            "我梦见自己上台，如果可以选择就不紧张了",
        )
        self.assertEqual(record["category"], "unconfirmed")

    # ---------- F3 剧情标记与真实性顺序 ----------
    async def test_f3_plot_dream_content_not_real_event(self):
        record = self.normalize(
            "伽伽小时候上台。",
            "接着上一幕，我梦见小时候上台了",
            reality="plot_record",
        )
        self.assertEqual(record["category"], "unconfirmed")
        self.assertEqual(record["knowledge_status"], "unknown")

    async def test_f3_explicit_plot_event_saved_but_unknown(self):
        record = self.normalize(
            "伽伽已经完成舞台表演。",
            "上一幕剧情记录：伽伽已经完成舞台表演",
            reality="plot_record",
        )
        self.assertEqual(record["category"], "experience")
        self.assertEqual(record["knowledge_status"], "unknown")
        self.assertIsNone(record["known_at"])

    async def test_f3_plot_dream_event_is_kept_as_dream(self):
        record = self.normalize(
            "伽伽梦见自己上台表演。",
            "上一幕剧情记录：伽伽梦见自己上台表演",
            reality="plot_record",
        )
        self.assertEqual(record["category"], "experience")
        self.assertEqual(record["knowledge_status"], "unknown")
        self.assertIn("梦见", record["content"])

    async def test_f3_future_plot_is_not_history(self):
        record = self.normalize(
            "伽伽明天会在下一幕上台。",
            "下一幕剧情：伽伽明天会上台",
            reality="plot_record",
        )
        self.assertEqual(record["category"], "temporary_state")
        self.assertNotEqual(record["category"], "experience")

    async def test_f3_plot_joke_is_not_saved_as_fact(self):
        record = self.normalize(
            "伽伽小时候上台。",
            "上一幕剧情，开玩笑的",
            reality="plot_record",
        )
        self.assertEqual(record["category"], "unconfirmed")

    async def test_f3_roleplay_explicit_plot_event_saved_unknown(self):
        record = self.normalize(
            "伽伽在舞台上完成了表演。",
            "在角色扮演中已经实际发生的剧情事件：伽伽完成了舞台表演",
            reality="plot_record",
        )
        self.assertEqual(record["category"], "experience")
        self.assertEqual(record["knowledge_status"], "unknown")

    async def test_f3_next_act_is_not_history(self):
        record = self.normalize(
            "伽伽下一幕会上台。",
            "下一幕剧情：伽伽下一幕会上台",
            reality="plot_record",
        )
        self.assertEqual(record["category"], "temporary_state")

    # ---------- F4 页面编辑真实性保护 ----------
    async def test_f4_page_edit_real_content_saves(self):
        memory, _ = await self.make_memory("伽伽小时候真的上台表演过。")
        old_request = page_api_module.request
        try:
            page_api_module.request = FakeRequest(json_data={
                "id": memory["id"],
                "tenant_key": "dafeiyu",
                "content": "伽伽小时候真的上台表演过，而且很镇定。",
                "review_status": "confirmed",
            })
            result = await self.plugin.page_api.memories_update()
        finally:
            page_api_module.request = old_request
        self.assertEqual(result["status"], "ok")
        after = self.plugin.db.get_memory(memory["id"])
        self.assertEqual(after["review_status"], "confirmed")
        self.assertIn("很镇定", after["content"])

    async def test_f4_page_edit_to_dream_is_downgraded(self):
        memory, _ = await self.make_memory(
            "伽伽小时候真的上台表演过。",
            category="experience", knowledge_status="told", review_status="confirmed",
        )
        old_request = page_api_module.request
        try:
            page_api_module.request = FakeRequest(json_data={
                "id": memory["id"],
                "tenant_key": "dafeiyu",
                "content": "伽伽梦见自己上台表演。",
                "review_status": "confirmed",
                "confidence": 0.95,
            })
            result = await self.plugin.page_api.memories_update()
        finally:
            page_api_module.request = old_request
        self.assertEqual(result["status"], "ok")
        after = self.plugin.db.get_memory(memory["id"])
        self.assertEqual(after["category"], "unconfirmed")
        self.assertEqual(after["review_status"], "observation")
        self.assertEqual(after["knowledge_status"], "unknown")
        self.assertLessEqual(after["confidence"], 0.4)
        events = self.plugin.db.list_knowledge_events(memory["id"])
        self.assertTrue(events)
        self.assertEqual(events[0]["to_status"], "unknown")

    async def test_f4_content_and_review_cannot_bypass(self):
        memory, _ = await self.make_memory("伽伽小时候真的上台表演过。")
        after = await self.plugin.memory_store.update(
            memory["id"],
            {"content": "伽伽梦见自己上台表演。", "review_status": "confirmed", "confidence": 0.95},
            reindex=False,
            tenant_key="dafeiyu",
        )
        self.assertEqual(after["category"], "unconfirmed")
        self.assertEqual(after["review_status"], "observation")

    async def test_f4_update_failure_keeps_original(self):
        memory, _ = await self.make_memory("伽伽小时候真的上台表演过。", category="experience")
        with patch.object(self.plugin.db, "update_memory", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                await self.plugin.memory_store.update(
                    memory["id"], {"content": "伽伽梦见自己上台表演。"}, reindex=False,
                    tenant_key="dafeiyu",
                )
        after = self.plugin.db.get_memory(memory["id"])
        self.assertEqual(after["content"], "伽伽小时候真的上台表演过。")
        self.assertEqual(after["category"], "experience")
        self.assertEqual(self.plugin.db._tx_depth, 0)

    async def test_f4_page_content_and_knowledge_change_rejected(self):
        memory, _ = await self.make_memory("伽伽小时候真的上台表演过。")
        old_request = page_api_module.request
        try:
            page_api_module.request = FakeRequest(json_data={
                "id": memory["id"],
                "content": "伽伽小时候真的上台表演过，而且很镇定。",
                "knowledge_status": "witnessed",
                "tenant_key": "dafeiyu",
            })
            result = await self.plugin.page_api.memories_update()
        finally:
            page_api_module.request = old_request
        self.assertEqual(result["status"], "error")
        after = self.plugin.db.get_memory(memory["id"])
        self.assertEqual(after["content"], "伽伽小时候真的上台表演过。")

    # ---------- F5 知情与审计原子化 ----------
    async def test_f5_grant_success_writes_one_audit(self):
        memory, _ = await self.make_memory(
            "伽伽童年曾因为公开表演产生严重恐惧。",
            knowledge_status="unknown", review_status="observation",
        )
        after = self.plugin.memory_store.grant_knowledge(memory["id"], "told", evidence="test", tenant_key="dafeiyu")
        self.assertEqual(after["knowledge_status"], "told")
        events = self.plugin.db.list_knowledge_events(memory["id"])
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["to_status"], "told")

    async def test_f5_same_status_does_not_duplicate_audit(self):
        memory, _ = await self.make_memory(
            "伽伽童年曾因为公开表演产生严重恐惧。",
            knowledge_status="unknown", review_status="observation",
        )
        self.plugin.memory_store.grant_knowledge(memory["id"], "told", evidence="first", tenant_key="dafeiyu")
        self.plugin.memory_store.grant_knowledge(memory["id"], "told", evidence="second", tenant_key="dafeiyu")
        events = self.plugin.db.list_knowledge_events(memory["id"])
        self.assertEqual(len(events), 1)

    async def test_f5_audit_failure_rolls_back_knowledge(self):
        memory, _ = await self.make_memory(
            "伽伽童年曾因为公开表演产生严重恐惧。",
            knowledge_status="unknown", review_status="observation",
        )
        with patch.object(self.plugin.db, "add_knowledge_event", side_effect=RuntimeError("audit down")):
            with self.assertRaises(RuntimeError):
                self.plugin.memory_store.grant_knowledge(memory["id"], "told", evidence="test", tenant_key="dafeiyu")
        after = self.plugin.db.get_memory(memory["id"])
        self.assertEqual(after["knowledge_status"], "unknown")
        self.assertEqual(self.plugin.db.list_knowledge_events(memory["id"]), [])

    async def test_f5_status_failure_leaves_no_audit(self):
        memory, _ = await self.make_memory(
            "伽伽童年曾因为公开表演产生严重恐惧。",
            knowledge_status="unknown", review_status="observation",
        )
        with patch.object(self.plugin.db, "update_memory", side_effect=RuntimeError("write down")):
            with self.assertRaises(RuntimeError):
                self.plugin.memory_store.grant_knowledge(memory["id"], "told", evidence="test", tenant_key="dafeiyu")
        self.assertEqual(self.plugin.db.list_knowledge_events(memory["id"]), [])

    async def test_f5_connection_recovers_after_failure(self):
        memory, _ = await self.make_memory(
            "伽伽童年曾因为公开表演产生严重恐惧。",
            knowledge_status="unknown", review_status="observation",
        )
        with patch.object(self.plugin.db, "add_knowledge_event", side_effect=RuntimeError("audit down")):
            with self.assertRaises(RuntimeError):
                self.plugin.memory_store.grant_knowledge(memory["id"], "told", evidence="test", tenant_key="dafeiyu")
        self.assertEqual(self.plugin.db._tx_depth, 0)
        self.assertFalse(self.plugin.db.conn.in_transaction)
        after = self.plugin.memory_store.grant_knowledge(memory["id"], "witnessed", evidence="retry", tenant_key="dafeiyu")
        self.assertEqual(after["knowledge_status"], "witnessed")
        self.assertEqual(len(self.plugin.db.list_knowledge_events(memory["id"])), 1)

    # ---------- F6 知情授权唯一入口 ----------
    async def test_f6_update_knowledge_status_is_rejected(self):
        memory, _ = await self.make_memory("伽伽喜欢安静的地方。", category="preference")
        with self.assertRaises(MemoryValidationError):
            await self.plugin.memory_store.update(
                memory["id"], {"knowledge_status": "witnessed"}, reindex=False,
                tenant_key="dafeiyu",
            )
        after = self.plugin.db.get_memory(memory["id"])
        self.assertEqual(after["knowledge_status"], "told")

    async def test_f6_grant_is_recorded_for_legal_change(self):
        memory, _ = await self.make_memory(
            "伽伽喜欢安静的地方。", category="preference",
            knowledge_status="unknown", review_status="observation",
        )
        after = self.plugin.memory_store.grant_knowledge(memory["id"], "confirmed", evidence="explicit", tenant_key="dafeiyu")
        self.assertEqual(after["knowledge_status"], "confirmed")
        self.assertEqual(len(self.plugin.db.list_knowledge_events(memory["id"])), 1)

    async def test_f6_mark_observation_goes_through_audit(self):
        memory, _ = await self.make_memory(
            "伽伽喜欢安静的地方。", category="preference",
            knowledge_status="unknown", review_status="confirmed",
        )
        after = await self.plugin.memory_store.mark_observation(
            memory["id"], "伽伽会避开吵闹的地方。", tenant_key="dafeiyu"
        )
        self.assertEqual(after["knowledge_status"], "inferred")
        self.assertEqual(after["review_status"], "observation")
        events = self.plugin.db.list_knowledge_events(memory["id"])
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["to_status"], "inferred")

    async def test_f6_merge_still_does_not_upgrade(self):
        existing, _ = await self.make_memory(
            "伽伽童年曾因为公开表演产生严重恐惧。",
            knowledge_status="unknown", review_status="observation",
        )
        incoming = self.plugin.memory_store.normalize_candidate({
            "content": "伽伽童年曾因为公开表演产生严重恐惧。",
            "category": "experience", "subject": "gaga",
            "knowledge_status": "confirmed", "review_status": "confirmed",
            "confidence": 0.99,
        })
        merged = self.plugin.memory_store.merge_duplicate(existing, incoming, actor="test", tenant_key="dafeiyu")
        self.assertEqual(merged["knowledge_status"], "unknown")
        self.assertEqual(self.plugin.db.list_knowledge_events(existing["id"]), [])


class DegradeTest(unittest.IsolatedAsyncioTestCase):
    async def test_ollama_down_keeps_data_and_degrades(self):
        from astrbot_plugin_mama_memory.main import SuzhiwanMemoryPlugin

        with tempfile.TemporaryDirectory(prefix="szw_down_") as tmp:
            os.environ["SUZHIWAN_DATA_DIR"] = tmp
            plugin = SuzhiwanMemoryPlugin(
                FakeContext(),
                {
                    "owner_ids": "1035014622",
                    "prod_platform_ids": "dafeiyu",
                    "test_platform_ids": "dafeiyu2",
                    "persona_owner_ids": "1035014622",
                    "embedding_url": "http://127.0.0.1:9",
                    "embedding_timeout": 1,
                    "min_score": 0.1,
                },
            )
            await plugin.initialize()
            health = await plugin.embedder.health(force=True)
            self.assertFalse(health["ok"])
            memory, _ = await plugin.memory_store.create({
                "content": "伽伽晚上需要播放音乐才能入睡。",
                "category": "habit", "subject": "gaga",
                "knowledge_status": "told", "review_status": "confirmed",
                "confidence": 0.9, "is_long_term": True,
            }, tenant_key="dafeiyu")
            self.assertTrue(plugin.db.get_memory(memory["id"]))
            result = await plugin.retriever.search("昨晚没放歌，我翻来覆去睡不着", min_score=0.1)
            self.assertEqual(result.status, "degraded")
            self.assertTrue(result.items)
            await plugin.terminate()


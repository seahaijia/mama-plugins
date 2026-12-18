"""v0.3.0 详细设定索引 / 检索 / 知情权限 / 事件池 / 迁移测试。

原则：
- 不修改正式数据目录，只使用临时目录。
- 断言只检查真实代码行为，不为了让测试通过而放宽。
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from astrbot_plugin_mama_memory.core import page_api as page_api_module
from astrbot_plugin_mama_memory.core.constants import (
    AUTO_POLICY_BY_KIND,
    EVENT_TRANSITIONS,
)
from astrbot_plugin_mama_memory.core.db import Database
from astrbot_plugin_mama_memory.core.embedding import EmbeddingError
from astrbot_plugin_mama_memory.core.persona import PersonaStore
from astrbot_plugin_mama_memory.core.setting_index import (
    SettingIndex,
    classify_event,
    resolve_chunk_knowledge,
    split_setting_chunks,
)
from astrbot_plugin_mama_memory.main import SuzhiwanMemoryPlugin

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "assets"

RELATIONS = """# 人物关系档案

苏知晚是潘海伽的继母，两人住在城郊的别墅里。

伽伽叫苏知晚「妈妈」的时候声音很小。

## 共同经历

第一次一起吃饭是在搬进别墅的第三天，苏知晚做了番茄牛腩。
"""

FAMILY_RULES = """# 家庭规则与生活场景

## 作息

家里的规定是晚上十点半必须回房间，十一点熄灯。

## 奖惩

违反作息会减少第二天的游戏时间。
"""

EVENT_POOL = """# 开放事件池

## 雨天停电

触发条件：当外面下暴雨且家里停电时。
苏知晚点起蜡烛，伽伽缩在沙发角落。

## 养猫的念头

某天伽伽可能会突然想养一只猫。
"""

PERSONA_PSYCH = """# 潘海伽人物人格与心理档案

## 性格底色

伽伽是 ISFP-T，敏感，习惯回避冲突。

## 童年秘密

伽伽七岁时在幼儿园汇演上被老师当众批评，从此害怕人多的场合；这件事她从未告诉苏知晚。

## 可观察迹象

伽伽在人多时会攥紧衣角。
"""


class FakeContext:
    def __init__(self) -> None:
        self.routes: list[tuple[str, list[str], str]] = []

    def register_web_api(self, route, handler, methods, desc):
        self.routes.append((route, methods, desc))

    async def get_using_provider_async(self, umo, locale="zh-CN"):
        return None


class FakeRequest:
    def __init__(self, args=None, json_data=None) -> None:
        self.args = args or {}
        self._json = json_data

    async def get_json(self, silent=True):
        return self._json


class SettingBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="szw_setindex_")
        os.environ["SUZHIWAN_DATA_DIR"] = self.tmp.name
        self.plugin = SuzhiwanMemoryPlugin(
            FakeContext(),
            {"owner_ids": "1035014622", "extraction_max_per_hour": 0,
             "prod_platform_ids": "dafeiyu", "test_platform_ids": "dafeiyu2",
             "persona_owner_ids": "1035014622"},
        )
        await self.plugin.initialize()
        self.assertTrue(self.plugin._initialized)
        # 等启动时的后台增量同步结束，避免与断言竞态。
        if self.plugin._setting_task is not None:
            await self.plugin._setting_task
        self.index = self.plugin.setting_index
        self.db = self.plugin.db
        self.assertIsNotNone(self.index)

    async def asyncTearDown(self) -> None:
        await self.plugin.terminate()
        self.tmp.cleanup()

    async def import_doc(self, title: str, content: str, kind: str = "setting") -> dict[str, Any]:
        doc = self.plugin.persona_store.create_import(
            title, content, kind=kind, active=True, priority=100
        )
        await self.index.sync(doc_ids=[doc["id"]])
        return doc

    async def import_all(self) -> dict[str, dict[str, Any]]:
        return {
            "relations": await self.import_doc("苏知晚｜人物关系档案", RELATIONS, "relations"),
            "rules": await self.import_doc("苏知晚｜家庭规则", FAMILY_RULES, "setting"),
            "events": await self.import_doc("苏知晚与伽伽｜开放式事件池", EVENT_POOL, "event_pool"),
            "psych": await self.import_doc("潘海伽｜人格与心理档案", PERSONA_PSYCH, "setting"),
        }

    def chunk_of(self, doc_id: str, needle: str) -> dict[str, Any]:
        for chunk in self.db.setting_chunks_for(doc_id):
            if needle in (chunk.get("text") or ""):
                return chunk
        raise AssertionError(f"没有找到包含 {needle!r} 的片段")


# ---------------- A. 设定索引 ----------------
class SettingIndexBuildTest(SettingBase):
    async def test_four_documents_indexed_with_original_links(self):
        docs = await self.import_all()
        stats = self.index.stats()
        self.assertEqual(stats["documents"], 4)
        self.assertEqual(stats["indexed_documents"], 4)
        self.assertGreater(stats["chunks"], 4)
        self.assertEqual(stats["vectors"], stats["chunks"])
        self.assertEqual(stats["vector_dim"], 1024)
        for doc in docs.values():
            chunks = self.db.setting_chunks_for(doc["id"])
            self.assertTrue(chunks)
            self.assertEqual({c["doc_id"] for c in chunks}, {doc["id"]})
            self.assertEqual({c["doc_title"] for c in chunks}, {doc["title"]})
            self.assertTrue(all(c["dim"] == 1024 for c in chunks))

    async def test_rebuild_produces_no_duplicate_chunks(self):
        docs = await self.import_all()
        doc_id = docs["rules"]["id"]
        before = [(c["chunk_index"], c["content_hash"]) for c in self.db.setting_chunks_for(doc_id)]
        await self.index.sync(force=True, doc_ids=[doc_id])
        after = [(c["chunk_index"], c["content_hash"]) for c in self.db.setting_chunks_for(doc_id)]
        self.assertEqual(before, after)
        self.assertEqual(len({i for i, _ in after}), len(after))

    async def test_modifying_one_document_keeps_other_indexes(self):
        docs = await self.import_all()
        other_meta_before = self.db.get_setting_meta(docs["relations"]["id"])
        old_rules_chunks = len(self.db.setting_chunks_for(docs["rules"]["id"]))

        self.plugin.persona_store.save_document(
            docs["rules"]["id"],
            FAMILY_RULES + "\n## 门禁\n\n别墅大门晚上十点落锁，钥匙放在玄关抽屉。\n",
            note="测试修改",
        )
        await self.index.sync(doc_ids=[docs["rules"]["id"]])

        other_meta_after = self.db.get_setting_meta(docs["relations"]["id"])
        self.assertEqual(other_meta_before["indexed_at"], other_meta_after["indexed_at"])
        self.assertEqual(other_meta_before["content_hash"], other_meta_after["content_hash"])
        self.assertGreater(len(self.db.setting_chunks_for(docs["rules"]["id"])), old_rules_chunks)

    async def test_disabled_document_leaves_index_but_keeps_original(self):
        docs = await self.import_all()
        doc_id = docs["rules"]["id"]
        self.index.set_document_policy(doc_id, index_enabled=0)
        await self.index.sync()
        self.assertEqual(self.db.setting_chunks_for(doc_id), [])
        self.assertIsNone(self.db.get_setting_meta(doc_id))
        original = self.plugin.persona_store.get_document(doc_id)
        self.assertIsNotNone(original)
        self.assertIn("十点半必须回房间", original["content"])

    async def test_deleting_index_does_not_delete_documents(self):
        docs = await self.import_all()
        self.db.delete_setting_chunks(docs["psych"]["id"])
        self.db.delete_setting_meta(docs["psych"]["id"])
        self.assertTrue(self.plugin.persona_store.get_document(docs["psych"]["id"]))
        self.assertEqual(self.db.setting_chunks_for(docs["psych"]["id"]), [])

    async def test_unchanged_document_skips_embedding_work(self):
        docs = await self.import_all()
        report = await self.index.sync()
        self.assertEqual(report["indexed"], 0)
        self.assertEqual(report["skipped"], 4)
        self.assertTrue(all(
            self.db.get_setting_meta(doc["id"])["status"] == "indexed"
            for doc in docs.values()
        ))

    def test_chunk_splitter_never_merges_paragraphs(self):
        pieces = split_setting_chunks(PERSONA_PSYCH, 480)
        bodies = [body for _, body in pieces]
        secret = next(b for b in bodies if "幼儿园汇演" in b)
        cues = next(b for b in bodies if "攥紧衣角" in b)
        self.assertNotIn("攥紧衣角", secret)
        self.assertNotIn("幼儿园汇演", cues)
        self.assertNotIn("ISFP-T", secret)

    def test_default_policy_mapping(self):
        self.assertEqual(AUTO_POLICY_BY_KIND["relations"], "known")
        self.assertEqual(AUTO_POLICY_BY_KIND["worldview"], "known")
        self.assertEqual(AUTO_POLICY_BY_KIND["setting"], "gated")
        self.assertEqual(AUTO_POLICY_BY_KIND["event_pool"], "gated")
        self.assertEqual(
            resolve_chunk_knowledge({"knowledge_policy": "known"}, {"knowledge_status": "inherit"}),
            "known",
        )
        self.assertEqual(
            resolve_chunk_knowledge({"knowledge_policy": "auto", "kind": "setting"}, {"knowledge_status": "inherit"}),
            "gated",
        )
        self.assertEqual(
            resolve_chunk_knowledge({"knowledge_policy": "auto", "kind": "setting"}, {"knowledge_status": "cues"}),
            "cues",
        )


class SettingIndexDegradeTest(SettingBase):
    async def test_embedding_down_falls_back_to_keyword(self):
        class BrokenEmbedder:
            async def embed(self, texts, use_cache=True):
                raise EmbeddingError("connect refused", code="connect")

        broken = SettingIndex(self.db, self.plugin.settings, BrokenEmbedder())
        self.plugin.persona_store.create_import(
            "苏知晚｜家庭规则", FAMILY_RULES, kind="setting", active=True, priority=100
        )
        report = await broken.sync()
        self.assertEqual(report["indexed"], 1)
        stats = broken.stats()
        self.assertGreater(stats["chunks"], 0)
        self.assertEqual(stats["vectors"], 0)
        self.assertEqual(stats["partial_documents"], 1)

        result = await broken.search("家里规定晚上几点睡觉", top_k=3)
        self.assertEqual(result.status, "degraded")
        self.assertIn("keyword_fallback", result.reason)
        self.assertTrue(result.items)
        self.assertIn("十点半", result.items[0].text)


# ---------------- B/C. 检索与知情权限 ----------------
class SettingRetrievalTest(SettingBase):
    async def test_family_rules_query_hits_rules_document(self):
        docs = await self.import_all()
        self.index.set_document_policy(docs["rules"]["id"], policy="known")
        result = await self.index.search("妈妈，家里是不是有规定晚上几点睡觉？", top_k=3)
        self.assertEqual(result.status, "ok")
        self.assertTrue(result.items)
        self.assertEqual(result.items[0].doc_id, docs["rules"]["id"])
        self.assertIn("十点半", result.items[0].text)

    async def test_relations_query_hits_relations_document(self):
        docs = await self.import_all()
        result = await self.index.search("你还记得我们第一次一起吃饭吗", top_k=3)
        self.assertTrue(result.items)
        self.assertEqual(result.items[0].doc_id, docs["relations"]["id"])

    async def test_unknown_psych_secret_is_never_injected(self):
        docs = await self.import_all()
        result = await self.plugin.injector.build(
            query="你小时候在幼儿园汇演上发生过什么",
            umo="u",
            persona_id="苏知晚",
        )
        self.assertNotIn("幼儿园汇演", result.text)
        self.assertNotIn("当众批评", result.text)
        # 检索确实命中了该档案，只是被代码层权限拦下。
        titles = {log["doc_title"] for log in result.setting_items}
        self.assertIn(docs["psych"]["title"], titles)
        denied = [
            log for log in result.setting_items
            if log["doc_title"] == docs["psych"]["title"] and log["reason"] == "permission_denied"
        ]
        self.assertTrue(denied)

    async def test_granted_secret_is_injected_after_confirmation(self):
        docs = await self.import_all()
        chunk = self.chunk_of(docs["psych"]["id"], "幼儿园汇演")
        self.index.grant_chunk(
            docs["psych"]["id"], chunk["chunk_index"],
            knowledge="known", evidence="伽伽亲口讲述",
        )
        result = await self.plugin.injector.build(
            query="你小时候在幼儿园汇演上发生过什么",
            umo="u",
            persona_id="苏知晚",
        )
        self.assertIn("幼儿园汇演", result.text)
        events = self.db.list_setting_knowledge_events(docs["psych"]["id"])
        self.assertTrue(any(e["to_status"] == "known" for e in events))

    async def test_observable_cue_injected_without_cause(self):
        docs = await self.import_all()
        chunk = self.chunk_of(docs["psych"]["id"], "攥紧衣角")
        self.index.grant_chunk(
            docs["psych"]["id"], chunk["chunk_index"],
            knowledge="cues", observable_cues="伽伽在人多时会攥紧衣角。",
        )
        result = await self.plugin.injector.build(
            query="妈妈，为什么我在人多的时候总是攥紧衣角",
            umo="u",
            persona_id="苏知晚",
        )
        self.assertIn("攥紧衣角", result.text)
        self.assertIn("不要替伽伽解释", result.text)
        self.assertNotIn("幼儿园汇演", result.text)

    async def test_neighbor_chunk_cannot_leak_secret(self):
        docs = await self.import_all()
        self.index.grant_document(docs["psych"]["id"], knowledge="known")
        chunks = self.db.setting_chunks_for(docs["psych"]["id"])
        secret = [c for c in chunks if "幼儿园汇演" in c["text"]]
        self.assertTrue(secret)
        for chunk in chunks:
            if chunk is secret[0]:
                continue
            self.assertNotIn("幼儿园汇演", chunk["text"])
            self.assertNotIn("当众批评", chunk["text"])

    async def test_unrelated_message_injects_almost_nothing(self):
        await self.import_all()
        result = await self.plugin.injector.build(
            query="今天好累", umo="u", persona_id="苏知晚"
        )
        injected = [log for log in result.setting_items if log.get("injected")]
        self.assertLessEqual(len(injected), 1)

    async def test_same_chunk_not_injected_twice(self):
        docs = await self.import_all()
        self.index.set_document_policy(docs["rules"]["id"], policy="known")
        result = await self.plugin.injector.build(
            query="家里几点必须回房间睡觉", umo="u", persona_id="苏知晚"
        )
        keys = [(log["doc_id"], log["chunk_index"]) for log in result.setting_items if log.get("injected")]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertLessEqual(result.text.count("十点半"), 1)

    async def test_anchor_layer_no_longer_replays_imported_docs(self):
        await self.import_all()
        block = self.plugin.persona_store.render_settings_block(6000)
        self.assertNotIn("十点半必须回房间", block)
        self.assertNotIn("幼儿园汇演", block)

    async def test_setting_and_memory_layers_are_independent(self):
        docs = await self.import_all()
        self.index.set_document_policy(docs["relations"]["id"], policy="known")
        await self.plugin.memory_store.create(
            {
                "content": "伽伽第一次和苏知晚一起吃饭时点了番茄牛腩。",
                "category": "relationship",
                "subject": "gaga",
                "knowledge_status": "told",
                "review_status": "confirmed",
                "confidence": 0.9,
                "is_long_term": True,
            },
            tenant_key="dafeiyu",
        )
        result = await self.plugin.injector.build(
            query="还记得我们第一次一起吃饭吗", umo="dafeiyu:FriendMessage:1035014622", persona_id="苏知晚"
        )
        self.assertIsNotNone(result.retrieval)
        self.assertTrue(result.retrieval.items)
        self.assertTrue(result.setting_text)
        self.assertIn("相关设定摘录", result.text)
        self.assertIn("你已知的长期记忆", result.text)
        self.assertNotIn("幼儿园汇演", result.text)


# ---------------- D. 事件池 ----------------
class EventPoolTest(SettingBase):
    async def test_event_classification(self):
        status, trigger = classify_event("触发条件：当外面下暴雨且家里停电时。\n点蜡烛。")
        self.assertEqual(status, "untriggered")
        self.assertIn("暴雨", trigger)
        status, trigger = classify_event("某天伽伽可能会突然想养一只猫。")
        self.assertEqual(status, "needs_review")
        self.assertIsNone(trigger)

    async def test_untriggered_event_available_as_candidate_only(self):
        docs = await self.import_all()
        self.index.grant_document(docs["events"]["id"], knowledge="known")
        result = await self.plugin.injector.build(
            query="今天晚上家里会发生什么", umo="u", persona_id="苏知晚"
        )
        self.assertIn("尚未发生", result.text)
        self.assertIn("点起蜡烛", result.text)
        # 事件块必须明确限定为「不得当作已经发生」，且不得写成既成事实。
        self.assertIn("不得当作已经发生", result.text)
        self.assertNotIn("伽伽已经缩在沙发角落", result.text)

    async def test_needs_review_event_is_not_a_candidate(self):
        docs = await self.import_all()
        self.index.grant_document(docs["events"]["id"], knowledge="known")
        result = await self.plugin.injector.build(
            query="今天晚上家里会发生什么", umo="u", persona_id="苏知晚"
        )
        self.assertNotIn("养一只猫", result.text)
        reasons = [
            log["reason"] for log in result.event_items
            if "养猫" in (log.get("text") or "")
        ]
        self.assertTrue(all(r.startswith("event_status:") for r in reasons))

    async def test_event_state_machine_rejects_invalid_transition(self):
        docs = await self.import_all()
        chunk = self.chunk_of(docs["events"]["id"], "点起蜡烛")
        idx = chunk["chunk_index"]
        self.index.set_event_status(docs["events"]["id"], idx, "conditions_met")
        self.index.set_event_status(docs["events"]["id"], idx, "triggered")
        self.index.set_event_status(docs["events"]["id"], idx, "happened")
        with self.assertRaises(ValueError):
            self.index.set_event_status(docs["events"]["id"], idx, "untriggered")
        self.assertIn("happened", EVENT_TRANSITIONS)

    async def test_happened_event_no_longer_candidate(self):
        docs = await self.import_all()
        self.index.grant_document(docs["events"]["id"], knowledge="known")
        chunk = self.chunk_of(docs["events"]["id"], "点起蜡烛")
        idx = chunk["chunk_index"]
        self.index.set_event_status(docs["events"]["id"], idx, "conditions_met")
        self.index.set_event_status(docs["events"]["id"], idx, "triggered")
        self.index.set_event_status(docs["events"]["id"], idx, "happened")
        result = await self.plugin.injector.build(
            query="今天晚上家里会发生什么", umo="u", persona_id="苏知晚"
        )
        self.assertNotIn("点起蜡烛", result.text)


# ---------------- E. 迁移 / 兼容 / 页面 API ----------------
class MigrationTest(unittest.IsolatedAsyncioTestCase):
    def test_v023_database_upgrades_in_place_without_data_loss(self):
        tmp = tempfile.TemporaryDirectory(prefix="szw_migrate_")
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "memory.db")

        db = Database(path)
        self.addCleanup(db.close)
        PersonaStore(db, Path(tmp.name), ASSETS).ensure_seeded()
        doc = db.get_document("worldview")
        original_content = doc["content"]
        original_hash = doc["content_hash"]
        db.close()

        # 模拟 v0.2.3：没有三张新表、documents 没有三列、schema_version=1
        conn = sqlite3.connect(path)
        try:
            conn.execute("DROP TABLE IF EXISTS setting_chunks")
            conn.execute("DROP TABLE IF EXISTS setting_index_meta")
            conn.execute("DROP TABLE IF EXISTS setting_knowledge_events")
            for column in ("knowledge_policy", "index_enabled", "retrieval_enabled"):
                conn.execute(f"ALTER TABLE documents DROP COLUMN {column}")
            conn.execute("UPDATE schema_meta SET value='1' WHERE key='schema_version'")
            conn.commit()
        finally:
            conn.close()

        upgraded = Database(path)
        self.addCleanup(upgraded.close)
        after = upgraded.get_document("worldview")
        self.assertEqual(after["content"], original_content)
        self.assertEqual(after["content_hash"], original_hash)
        self.assertEqual(after["knowledge_policy"], "auto")
        self.assertEqual(after["index_enabled"], 1)
        self.assertEqual(after["retrieval_enabled"], 1)
        version = upgraded.conn.execute(
            "SELECT value FROM schema_meta WHERE key='schema_version'"
        ).fetchone()["value"]
        # v0.3.1：Schema 2 → 3；P1-0：Schema 3 → 4（租户列 + 五张新表），断言强度不变。
        self.assertEqual(version, "4")
        tables = {
            row["name"]
            for row in upgraded.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        self.assertTrue({"setting_chunks", "setting_index_meta", "setting_knowledge_events"} <= tables)

        # 可重复执行：再次打开不应报错、数据仍在
        upgraded.close()
        again = Database(path)
        self.addCleanup(again.close)
        self.assertEqual(again.get_document("worldview")["content"], original_content)


class PageApiTest(SettingBase):
    async def call(self, handler, args=None, json_data=None):
        old = page_api_module.request
        page_api_module.request = FakeRequest(args, json_data)
        try:
            return await handler()
        finally:
            page_api_module.request = old

    async def test_new_routes_registered_and_old_ones_intact(self):
        routes = {route for route, _, _ in self.plugin.context.routes}
        for path in (
            "/overview",
            "/persona/list",
            "/memories/list",
            "/retrieval/preview",
            "/settings/get",
            "/settings/index",
            "/settings/index_rebuild",
            "/settings/doc",
            "/settings/grant",
            "/settings/event",
        ):
            self.assertIn(f"/{page_api_module.PLUGIN_NAME}/page{path}", routes)
        self.assertGreaterEqual(len(routes), 36)

    async def test_overview_and_index_status_endpoints(self):
        docs = await self.import_all()
        overview = await self.call(self.plugin.page_api.overview)
        self.assertEqual(overview["status"], "ok")
        stats = overview["data"]["setting_index"]["stats"]
        self.assertEqual(stats["documents"], 4)

        status = await self.call(self.plugin.page_api.settings_index)
        self.assertEqual(status["status"], "ok")
        titles = {d["title"] for d in status["data"]["documents"]}
        self.assertIn(docs["psych"]["title"], titles)

    async def test_doc_policy_grant_and_event_endpoints(self):
        docs = await self.import_all()
        doc_id = docs["psych"]["id"]
        saved = await self.call(
            self.plugin.page_api.settings_doc,
            json_data={"doc_id": doc_id, "knowledge_policy": "gated"},
        )
        self.assertEqual(saved["status"], "ok")
        self.assertEqual(saved["data"]["document"]["knowledge_policy"], "gated")

        granted = await self.call(
            self.plugin.page_api.settings_grant,
            json_data={"doc_id": doc_id, "knowledge": "known"},
        )
        self.assertEqual(granted["status"], "ok")
        self.assertGreaterEqual(granted["data"]["result"]["changed"], 1)

        event_doc = docs["events"]["id"]
        chunk = self.chunk_of(event_doc, "点起蜡烛")
        moved = await self.call(
            self.plugin.page_api.settings_event,
            json_data={
                "doc_id": event_doc,
                "chunk_index": chunk["chunk_index"],
                "event_status": "conditions_met",
            },
        )
        self.assertEqual(moved["status"], "ok")
        self.assertTrue(moved["data"]["ok"])

        invalid = await self.call(
            self.plugin.page_api.settings_event,
            json_data={
                "doc_id": event_doc,
                "chunk_index": chunk["chunk_index"],
                "event_status": "finished",
            },
        )
        self.assertEqual(invalid["status"], "error")

    async def test_preview_and_scoped_search_reflect_real_payload(self):
        docs = await self.import_all()
        self.index.set_document_policy(docs["rules"]["id"], policy="known")
        preview = await self.call(
            self.plugin.page_api.retrieval_preview,
            json_data={"query": "家里是不是有规定晚上几点睡觉？"},
        )
        self.assertEqual(preview["status"], "ok")
        data = preview["data"]
        self.assertEqual(data["setting"]["status"], "ok")
        self.assertIn("相关设定摘录", data["text"])
        self.assertTrue(any(i.get("injected") for i in data["setting"]["items"]))

        search = await self.call(
            self.plugin.page_api.test_search,
            json_data={"query": "家里几点熄灯", "scope": "setting"},
        )
        self.assertEqual(search["status"], "ok")
        self.assertIn("setting", search["data"])
        self.assertNotIn("memory", search["data"])
        self.assertTrue(search["data"]["setting"]["items"])

    async def test_rebuild_endpoint_reports_counts(self):
        await self.import_all()
        data = await self.call(self.plugin.page_api.settings_index_rebuild, json_data={})
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["data"]["report"]["indexed"], 4)
        self.assertGreater(data["data"]["report"]["chunks"], 0)

    async def test_retrieval_log_keeps_setting_audit(self):
        docs = await self.import_all()
        self.index.set_document_policy(docs["relations"]["id"], policy="known")
        req = SimpleNamespace(prompt="还记得我们第一次一起吃饭吗", system_prompt="BASE")
        event = SimpleNamespace(
            unified_msg_origin="dafeiyu:FriendMessage:1035014622",
            message_str="还记得我们第一次一起吃饭吗",
            message_obj=SimpleNamespace(message_id="m1"),
            get_sender_id=lambda: "1035014622",
            get_sender_name=lambda: "伽伽",
            get_group_id=lambda: "",
            get_extra=lambda key, default=None: "苏知晚" if key == "_trace_persona_id" else default,
        )
        await self.plugin.on_llm_request(event, req)
        log = self.plugin.db.get_latest_retrieval_log()
        self.assertTrue(log)
        self.assertIn("setting", log)
        self.assertIn("setting_items", log["setting"])


if __name__ == "__main__":
    unittest.main()

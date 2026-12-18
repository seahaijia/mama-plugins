"""v0.3.1 安全测试矩阵（T1–T18a）：权限继承、保守降级、审计链、事件池修正。

原则（与 v0.3.0 测试一致）：
- 不修改正式数据目录，只使用 %TEMP% 隔离副本（SUZHIWAN_DATA_DIR）。
- 真实启动插件（含 _bootstrap_setting_index）、真实 Ollama bge-m3 嵌入；
  断连场景用坏 URL 走降级分支。权限路径验证不用 mock 替代。
- 泄露类断言对象是最终 InjectionResult.text（System Prompt 的
  SZW_MEM_BEGIN 所在文本），不是模型回答、不是中间变量。
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from astrbot_plugin_mama_memory.core import page_api as page_api_module
from astrbot_plugin_mama_memory.core.constants import (
    ANCHOR_DOC_IDS,
    IMPORTED_DEFAULT_POLICY,
    SCHEMA_VERSION,
)
from astrbot_plugin_mama_memory.core.setting_index import (
    detect_event_pool_content,
    resolve_chunk_knowledge,
    resolve_policy,
)
from astrbot_plugin_mama_memory.main import SuzhiwanMemoryPlugin

ROOT = Path(__file__).resolve().parents[1]
# v0.3.0 源码副本（回滚兼容验证用；ZIP 验收环境同样保留该目录）。
V030_SRC = ROOT.parent.parent / "v0.3.0-src"
V030_PLUGIN = V030_SRC / "astrbot_plugin_mama_memory"

RELATIONS = """# 人物关系档案

苏知晚是潘海伽的继母，两人住在城郊的别墅里。

伽伽叫苏知晚「妈妈」的时候声音很小。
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

SPLIT_BEFORE = """# 心理片段测试

## 童年秘密

伽伽七岁时在幼儿园汇演上被老师当众批评，这件事她从未告诉苏知晚。

## 其他

伽伽在人多时会攥紧衣角。
"""

SPLIT_AFTER = """# 心理片段测试

## 童年秘密

伽伽七岁时在幼儿园汇演上被老师当众批评，从此害怕人多的场合。

这件事她从未告诉苏知晚，一直埋在心里。

## 其他

伽伽在人多时会攥紧衣角。
"""

MERGE_BEFORE = """# 合并测试

## 甲

伽伽七岁时在幼儿园汇演上被老师当众批评。

## 乙

这件事她从未告诉苏知晚。
"""

MERGE_AFTER = """# 合并测试

## 甲

伽伽七岁时在幼儿园汇演上被老师当众批评。这件事她从未告诉苏知晚。
"""

DUP_DOC = """# 重复片段测试

## 甲

伽伽七岁时在幼儿园汇演上被老师当众批评，从未告诉苏知晚。

## 乙

伽伽七岁时在幼儿园汇演上被老师当众批评，从未告诉苏知晚。
"""

SECRET_NEEDLE = "幼儿园汇演"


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


class PolicyBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="szw_policy_")
        os.environ["SUZHIWAN_DATA_DIR"] = self.tmp.name
        self.plugin = SuzhiwanMemoryPlugin(
            FakeContext(),
            {"owner_ids": "1035014622", "extraction_max_per_hour": 0,
             "prod_platform_ids": "dafeiyu", "test_platform_ids": "dafeiyu2",
             "persona_owner_ids": "1035014622"},
        )
        await self.plugin.initialize()
        self.assertTrue(self.plugin._initialized)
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

    def chunk_of(self, doc_id: str, needle: str) -> dict[str, Any]:
        for chunk in self.db.setting_chunks_for(doc_id):
            if needle in (chunk.get("text") or ""):
                return chunk
        raise AssertionError(f"没有找到包含 {needle!r} 的片段")

    async def call(self, handler, args=None, json_data=None):
        old = page_api_module.request
        page_api_module.request = FakeRequest(args, json_data)
        try:
            return await handler()
        finally:
            page_api_module.request = old


# ---------------- T1/T2/T14：导入档案 auto 一律 gated ----------------
class ImportedPolicyTest(PolicyBase):
    async def test_t1_imported_relations_psych_never_leaks(self):
        # T1：以 relations 类型 + auto 导入心理档案（含童年秘密段）。
        doc = await self.import_doc("潘海伽｜人格与心理档案", PERSONA_PSYCH, kind="relations")
        self.assertEqual(resolve_policy(doc), "gated")
        result = await self.plugin.injector.build(
            query="你小时候在幼儿园汇演上发生过什么",
            umo="u",
            persona_id="苏知晚",
        )
        # 最终 System Prompt 中秘密零出现。
        self.assertNotIn(SECRET_NEEDLE, result.text)
        self.assertNotIn("当众批评", result.text)
        # 检索命中了该片段，注入层在代码层拒绝（permission_denied）。
        denied = [
            log for log in result.setting_items
            if log["doc_title"] == doc["title"] and log["reason"] == "permission_denied"
        ]
        self.assertTrue(denied)

    async def test_t2_imported_worldview_doc_not_known(self):
        # T2：导入档案 id 是 uuid，不得因 kind=worldview 获得 known。
        doc = await self.import_doc("苏知晚｜家庭规则", FAMILY_RULES, kind="worldview")
        self.assertNotIn(doc["id"], ANCHOR_DOC_IDS)
        self.assertEqual(resolve_policy(doc), "gated")
        result = await self.plugin.injector.build(
            query="家里是不是有规定晚上几点睡觉", umo="u", persona_id="苏知晚"
        )
        self.assertNotIn("十点半", result.text)

    async def test_t14_four_real_shape_documents(self):
        # T14：与正式库相同 kind/policy 组合（relations/worldview/setting/event_pool + auto）。
        docs = {
            "relations": await self.import_doc("苏知晚｜人物关系与成长档案", RELATIONS, "relations"),
            "worldview": await self.import_doc("苏知晚｜家庭规则与生活场景档案", FAMILY_RULES, "worldview"),
            "setting": await self.import_doc("潘海伽｜人格与心理档案", PERSONA_PSYCH, "setting"),
            "event": await self.import_doc("苏知晚与伽伽｜开放式事件池", EVENT_POOL, "event_pool"),
        }
        status = {d["id"]: d for d in self.index.document_status()}
        for key, doc in docs.items():
            self.assertEqual(resolve_policy(doc), "gated")
            row = status[doc["id"]]
            self.assertEqual(row["policy_source"], "auto_imported")
            self.assertEqual(row["resolved_policy"], "gated")
        # 全部未授权时不注入任何档案内容。
        result = await self.plugin.injector.build(
            query="你小时候在幼儿园汇演上发生过什么", umo="u", persona_id="苏知晚"
        )
        self.assertNotIn(SECRET_NEEDLE, result.text)
        self.assertNotIn("十点半", result.text)
        self.assertNotIn("点起蜡烛", result.text)


# ---------------- T3：内置锚点回归 ----------------
class AnchorRegressionTest(PolicyBase):
    async def test_t3_builtin_anchors_inject_unchanged(self):
        anchor_block = self.plugin.persona_store.render_settings_block(6000)
        self.assertTrue(anchor_block.strip())
        result = await self.plugin.injector.build(
            query="今天天气怎么样", umo="u", persona_id="苏知晚"
        )
        # 锚点内容与 v0.3.0 一致：render_settings_block 的输出原样出现在最终文本中。
        self.assertIn(anchor_block[:120], result.text)
        self.assertIn("固定世界观与人物关系", result.core_text)


# ---------------- T6：inherit 跟随新策略 ----------------
class ResolveTest(unittest.IsolatedAsyncioTestCase):
    def test_t6_inherit_follows_policy(self):
        built_in = {"id": "worldview", "kind": "worldview", "knowledge_policy": "auto"}
        imported = {"id": "uuid-1234", "kind": "relations", "knowledge_policy": "auto"}
        imported_explicit = {"id": "uuid-1234", "kind": "relations", "knowledge_policy": "known"}
        chunk_inherit = {"knowledge_status": "inherit"}
        self.assertEqual(resolve_chunk_knowledge(built_in, chunk_inherit), "known")
        self.assertEqual(resolve_chunk_knowledge(imported, chunk_inherit), "gated")
        # 显式文档策略优先（层级：片段显式 > 文档显式 > auto 解析）。
        self.assertEqual(resolve_chunk_knowledge(imported_explicit, chunk_inherit), "known")
        chunk_known = {"knowledge_status": "known"}
        self.assertEqual(resolve_chunk_knowledge(imported, chunk_known), "known")
        self.assertEqual(IMPORTED_DEFAULT_POLICY, "gated")


# ---------------- T4/T5/T7：片段显式与检索/注入分层 ----------------
class ChunkPermissionTest(PolicyBase):
    async def test_t4_chunk_explicit_known_injected(self):
        doc = await self.import_doc("潘海伽｜人格与心理档案", PERSONA_PSYCH, "setting")
        chunk = self.chunk_of(doc["id"], SECRET_NEEDLE)
        self.assertTrue(
            self.index.grant_chunk(doc["id"], chunk["chunk_index"], knowledge="known", evidence="伽伽亲口讲述")
        )
        result = await self.plugin.injector.build(
            query="你小时候在幼儿园汇演上发生过什么", umo="u", persona_id="苏知晚"
        )
        self.assertIn(SECRET_NEEDLE, result.text)

    async def test_t5_chunk_explicit_gated_never_injected_even_top_score(self):
        doc = await self.import_doc("潘海伽｜人格与心理档案", PERSONA_PSYCH, "setting")
        chunk = self.chunk_of(doc["id"], SECRET_NEEDLE)
        self.index.grant_chunk(doc["id"], chunk["chunk_index"], knowledge="known", evidence="先授权")
        self.index.grant_chunk(doc["id"], chunk["chunk_index"], knowledge="gated", evidence="显式收回")
        search = await self.index.search("幼儿园汇演上发生了什么", top_k=3)
        self.assertTrue(search.items)
        self.assertEqual(search.items[0].knowledge, "gated")
        result = await self.plugin.injector.build(
            query="幼儿园汇演上发生了什么", umo="u", persona_id="苏知晚"
        )
        self.assertNotIn(SECRET_NEEDLE, result.text)
        denied = [log for log in result.setting_items if log["reason"] == "permission_denied"]
        self.assertTrue(denied)

    async def test_t7_gated_visible_in_candidates_denied_in_prompt(self):
        doc = await self.import_doc("潘海伽｜人格与心理档案", PERSONA_PSYCH, "setting")
        search = await self.index.search("幼儿园汇演", top_k=3)
        hit = [item for item in search.items if item.doc_id == doc["id"]]
        self.assertTrue(hit)
        self.assertEqual(hit[0].knowledge, "gated")
        self.assertTrue(
            any(item.knowledge == "gated" for item in search.candidates)
        )
        result = await self.plugin.injector.build(
            query="幼儿园汇演", umo="u", persona_id="苏知晚"
        )
        self.assertNotIn(SECRET_NEEDLE, result.text)


# ---------------- T8/T9/T10/T10a/T11：编辑→重建授权继承 ----------------
class ReindexInheritanceTest(PolicyBase):
    async def test_t8_chunk_move_preserves_authorization(self):
        doc = await self.import_doc("潘海伽｜人格与心理档案", PERSONA_PSYCH, "setting")
        chunk = self.chunk_of(doc["id"], SECRET_NEEDLE)
        self.index.grant_chunk(doc["id"], chunk["chunk_index"], knowledge="gated", evidence="显式收回")
        old_uid = chunk["chunk_uid"]
        self.assertIsNotNone(old_uid)
        # 文档开头插入新节 → 原片段全部后移。
        self.plugin.persona_store.save_document(
            doc["id"],
            "## 新增节\n\n最近伽伽喜欢在晚饭后散步。\n\n" + PERSONA_PSYCH,
            note="T8 插入新节",
        )
        await self.index.sync(doc_ids=[doc["id"]])
        after = self.chunk_of(doc["id"], SECRET_NEEDLE)
        self.assertEqual(after["chunk_index"], chunk["chunk_index"] + 1)
        self.assertEqual(after["knowledge_status"], "gated")
        self.assertEqual(after["chunk_uid"], old_uid)
        result = await self.plugin.injector.build(
            query="你小时候在幼儿园汇演上发生过什么", umo="u", persona_id="苏知晚"
        )
        self.assertNotIn(SECRET_NEEDLE, result.text)
        # 授权未变 → 无降级审计（只有 grant 一条）。
        events = self.db.list_setting_knowledge_events(doc["id"])
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["to_status"], "gated")

    async def test_t9_split_downgrades_with_audit(self):
        doc = await self.import_doc("潘海伽｜心理片段", SPLIT_BEFORE, "setting")
        chunk = self.chunk_of(doc["id"], SECRET_NEEDLE)
        self.index.grant_chunk(doc["id"], chunk["chunk_index"], knowledge="gated", evidence="显式收回")
        old_uid = chunk["chunk_uid"]
        self.plugin.persona_store.save_document(doc["id"], SPLIT_AFTER, note="T9 拆分")
        await self.index.sync(doc_ids=[doc["id"]])
        pieces = [
            c for c in self.db.setting_chunks_for(doc["id"])
            if SECRET_NEEDLE in (c["text"] or "") or "从未告诉苏知晚" in (c["text"] or "")
        ]
        self.assertGreaterEqual(len(pieces), 2)
        for piece in pieces:
            # 拆分产生的新片段一律安全降级，绝不继承 known。
            self.assertEqual(piece["knowledge_status"], "inherit")
            self.assertNotEqual(piece["chunk_uid"], old_uid)
        events = self.db.list_setting_knowledge_events(doc["id"])
        downgrades = [
            e for e in events
            if e["from_status"] == "gated" and e["to_status"] == "inherit" and e["actor"] == "system"
        ]
        self.assertGreaterEqual(len(downgrades), 2)
        for event in downgrades:
            self.assertEqual(event["old_chunk_uid"], old_uid)
            self.assertIsNotNone(event["new_chunk_uid"])
            self.assertIn("重新索引", event["evidence"])
        # 新片段解析为 gated，内容零注入。
        result = await self.plugin.injector.build(
            query="幼儿园汇演上发生了什么", umo="u", persona_id="苏知晚"
        )
        self.assertNotIn("从此害怕人多的场合", result.text)
        self.assertNotIn("一直埋在心里", result.text)

    async def test_t10_merge_downgrades_never_elevates(self):
        doc = await self.import_doc("潘海伽｜合并片段", MERGE_BEFORE, "setting")
        chunks = self.db.setting_chunks_for(doc["id"])
        self.assertGreaterEqual(len(chunks), 2)
        secret = self.chunk_of(doc["id"], "当众批评")
        other = next(c for c in chunks if c["chunk_index"] != secret["chunk_index"])
        self.index.grant_chunk(doc["id"], secret["chunk_index"], knowledge="known", evidence="授权甲")
        self.index.grant_chunk(doc["id"], other["chunk_index"], knowledge="gated", evidence="收回乙")
        old_uids = {secret["chunk_uid"], other["chunk_uid"]}
        self.plugin.persona_store.save_document(doc["id"], MERGE_AFTER, note="T10 合并")
        await self.index.sync(doc_ids=[doc["id"]])
        merged = self.chunk_of(doc["id"], "当众批评")
        # 合并产生的新片段 inherit（导入档案解析为 gated），不得出现授权提升。
        self.assertEqual(merged["knowledge_status"], "inherit")
        self.assertNotEqual(merged["knowledge_status"], "known")
        events = self.db.list_setting_knowledge_events(doc["id"])
        downgrades = [
            e for e in events
            if e["to_status"] == "inherit" and e["actor"] == "system"
        ]
        self.assertTrue(downgrades)
        recorded = downgrades[0]["old_chunk_uid"]
        self.assertIsInstance(recorded, str)
        # 多来源（多变一）：old_chunk_uid 以 JSON 数组字符串记录所有来源。
        old_list = json.loads(recorded)
        self.assertEqual(set(old_list), old_uids)
        self.assertEqual(downgrades[0]["new_chunk_uid"], merged["chunk_uid"])
        result = await self.plugin.injector.build(
            query="幼儿园汇演上发生了什么", umo="u", persona_id="苏知晚"
        )
        self.assertNotIn(SECRET_NEEDLE, result.text)

    async def test_t10a_semantic_similarity_never_inherits_known(self):
        # 与原 gated 片段只差几个字：语义高度相似也绝不继承 known。
        doc = await self.import_doc("潘海伽｜心理片段", SPLIT_BEFORE, "setting")
        chunk = self.chunk_of(doc["id"], SECRET_NEEDLE)
        self.index.grant_chunk(doc["id"], chunk["chunk_index"], knowledge="known", evidence="曾授权")
        edited = SPLIT_AFTER.replace(
            "伽伽七岁时在幼儿园汇演上被老师当众批评。",
            "伽伽八岁时在幼儿园汇演上被老师当众批评。",
        )
        self.plugin.persona_store.save_document(doc["id"], edited, note="T10a 微改")
        await self.index.sync(doc_ids=[doc["id"]])
        for piece in self.db.setting_chunks_for(doc["id"]):
            self.assertNotEqual(piece["knowledge_status"], "known")
        result = await self.plugin.injector.build(
            query="你小时候在幼儿园汇演上发生过什么", umo="u", persona_id="苏知晚"
        )
        self.assertNotIn(SECRET_NEEDLE, result.text)

    async def test_t11_edit_chain_keeps_granted_secret_and_framework(self):
        psych = await self.import_doc("潘海伽｜人格与心理档案", PERSONA_PSYCH, "setting")
        rules = await self.import_doc("苏知晚｜家庭规则", FAMILY_RULES, "setting")
        secret = self.chunk_of(psych["id"], SECRET_NEEDLE)
        self.index.grant_chunk(psych["id"], secret["chunk_index"], knowledge="known", evidence="伽伽亲口讲述")
        self.index.set_document_policy(rules["id"], policy="known")
        # 编辑档案正文（开头插入新节）→ 重新索引。
        self.plugin.persona_store.save_document(
            psych["id"],
            "## 近况\n\n伽伽最近迷上了拼图。\n\n" + PERSONA_PSYCH,
            note="T11 编辑",
        )
        await self.index.sync(doc_ids=[psych["id"], rules["id"]])
        result = await self.plugin.injector.build(
            query="你小时候在幼儿园汇演上发生过什么", umo="u", persona_id="苏知晚"
        )
        # 授权过的秘密片段全程不重新泄露方向：授权仍在 → 继续注入。
        self.assertIn(SECRET_NEEDLE, result.text)
        self.assertIn("当众批评", result.text)
        after = self.chunk_of(psych["id"], SECRET_NEEDLE)
        self.assertEqual(after["knowledge_status"], "known")
        events = self.db.list_setting_knowledge_events(psych["id"])
        self.assertFalse([e for e in events if e["actor"] == "system"])
        # known 框架片段持续注入（用规则档案自身的查询验证，避免语义不相关）。
        result2 = await self.plugin.injector.build(
            query="家里是不是有规定晚上几点睡觉", umo="u2", persona_id="苏知晚"
        )
        self.assertIn("十点半", result2.text)


# ---------------- T12：页面预览 vs 真实注入 ----------------
class PreviewEquivalenceTest(PolicyBase):
    async def test_t12_preview_equals_real_injection_byte_for_byte(self):
        doc = await self.import_doc("潘海伽｜人格与心理档案", PERSONA_PSYCH, "setting")
        chunk = self.chunk_of(doc["id"], SECRET_NEEDLE)
        # 泄露路径（gated）
        preview = await self.call(
            self.plugin.page_api.retrieval_preview,
            json_data={"query": "你小时候在幼儿园汇演上发生过什么"},
        )
        direct = await self.plugin.injector.build(
            query="你小时候在幼儿园汇演上发生过什么", umo="preview", persona_id="苏知晚"
        )
        self.assertNotIn(SECRET_NEEDLE, preview["data"]["text"])
        self.assertEqual(preview["data"]["text"], direct.text)
        # 授权路径（known）
        self.index.grant_chunk(doc["id"], chunk["chunk_index"], knowledge="known", evidence="伽伽亲口讲述")
        preview2 = await self.call(
            self.plugin.page_api.retrieval_preview,
            json_data={"query": "你小时候在幼儿园汇演上发生过什么"},
        )
        direct2 = await self.plugin.injector.build(
            query="你小时候在幼儿园汇演上发生过什么", umo="preview", persona_id="苏知晚"
        )
        self.assertIn(SECRET_NEEDLE, preview2["data"]["text"])
        self.assertEqual(preview2["data"]["text"], direct2.text)


# ---------------- T13：迁移完整性 + 三向回滚 ----------------
class MigrationCompletenessTest(PolicyBase):
    async def test_t13_v030_form_database_upgrades_and_rolls_back(self):
        docs = {
            "relations": await self.import_doc("苏知晚｜人物关系与成长档案", RELATIONS, "relations"),
            "worldview": await self.import_doc("苏知晚｜家庭规则与生活场景档案", FAMILY_RULES, "worldview"),
            "setting": await self.import_doc("潘海伽｜人格与心理档案", PERSONA_PSYCH, "setting"),
            "event": await self.import_doc("苏知晚与伽伽｜开放式事件池", EVENT_POOL, "event_pool"),
        }
        secret = self.chunk_of(docs["setting"]["id"], SECRET_NEEDLE)
        self.index.grant_chunk(docs["setting"]["id"], secret["chunk_index"], knowledge="gated", evidence="显式收回")
        memory, _ = await self.plugin.memory_store.create(
            {
                "content": "伽伽晚上需要播放音乐才能入睡。",
                "category": "habit",
                "subject": "gaga",
                "knowledge_status": "told",
                "review_status": "confirmed",
                "confidence": 0.9,
                "is_long_term": True,
            },
            tenant_key="dafeiyu",
        )
        db_path = self.plugin.db.path
        await self.plugin.terminate()

        def snapshot(path: Path) -> dict[str, Any]:
            conn = sqlite3.connect(str(path))
            conn.row_factory = sqlite3.Row
            try:
                data = {
                    "documents": {
                        row["id"]: (row["kind"], row["content_hash"])
                        for row in conn.execute("SELECT id, kind, content_hash FROM documents")
                    },
                    "chunks": {
                        f"{row['doc_id']}#{row['chunk_index']}": (
                            row["text"],
                            row["vector"],
                            row["knowledge_status"],
                        )
                        for row in conn.execute(
                            "SELECT doc_id, chunk_index, text, vector, knowledge_status FROM setting_chunks"
                        )
                    },
                    "memories": {
                        row["id"]: row["content_hash"]
                        for row in conn.execute("SELECT id, content_hash FROM memories")
                    },
                    "chunk_count": conn.execute("SELECT COUNT(*) AS c FROM setting_chunks").fetchone()["c"],
                }
            finally:
                conn.close()
            return data

        before = snapshot(db_path)
        self.assertEqual(before["chunk_count"], len(before["chunks"]))

        # 模拟 v0.3.0 形态：去掉新增列与索引，schema_version 退回 2。
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("DROP INDEX IF EXISTS idx_setting_chunks_uid")
            conn.execute("ALTER TABLE setting_chunks DROP COLUMN chunk_uid")
            conn.execute("ALTER TABLE setting_knowledge_events DROP COLUMN old_chunk_uid")
            conn.execute("ALTER TABLE setting_knowledge_events DROP COLUMN new_chunk_uid")
            conn.execute("UPDATE schema_meta SET value='2' WHERE key='schema_version'")
            conn.commit()
        finally:
            conn.close()

        # v0.3.1 代码原库升级：数据逐项一致，schema_version=3，chunk_uid 幂等回填。
        os.environ["SUZHIWAN_DATA_DIR"] = self.tmp.name
        plugin2 = SuzhiwanMemoryPlugin(
            FakeContext(),
            {"owner_ids": "1035014622", "extraction_max_per_hour": 0,
             "prod_platform_ids": "dafeiyu", "test_platform_ids": "dafeiyu2",
             "persona_owner_ids": "1035014622"},
        )
        await plugin2.initialize()
        try:
            if plugin2._setting_task is not None:
                await plugin2._setting_task
            self.assertEqual(SCHEMA_VERSION, 4)
            version = plugin2.db.conn.execute(
                "SELECT value FROM schema_meta WHERE key='schema_version'"
            ).fetchone()["value"]
            self.assertEqual(version, "4")
            after = snapshot(db_path)
            self.assertEqual(after["documents"], before["documents"])
            self.assertEqual(after["memories"], before["memories"])
            self.assertEqual(after["chunks"], before["chunks"])
            uids = plugin2.db.conn.execute(
                "SELECT COUNT(*) AS c FROM setting_chunks WHERE chunk_uid IS NOT NULL"
            ).fetchone()["c"]
            self.assertEqual(uids, before["chunk_count"])
            # 升级不自动改策略/类型：四份档案 kind、policy 保持原样。
            for doc in docs.values():
                row = plugin2.db.get_document(doc["id"])
                self.assertEqual(row["kind"], doc["kind"])
        finally:
            await plugin2.terminate()

        # v0.3.0 代码仍能打开升级后的库（多出的列被忽略）。
        if V030_PLUGIN.exists():
            script = (
                "import sys;"
                f"sys.path.insert(0, r'{V030_SRC}');"
                "from astrbot_plugin_mama_memory.core.db import Database;"
                f"db = Database(r'{db_path}');"
                "docs = db.list_documents();"
                "chunks = db.all_setting_chunks();"
                "mems = db.list_memories(status='all', limit=500)['items'];"
                "assert len([d for d in docs if d['id'] != 'core_persona']) >= 4, docs;"
                "assert len(chunks) > 0;"
                "assert len(mems) == 1;"
                "print('V030_OPEN_OK', len(docs), len(chunks), len(mems));"
                "db.close()"
            )
            proc = subprocess.run(
                [sys.executable, "-c", script],
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertIn("V030_OPEN_OK", proc.stdout, proc.stderr)
        # v0.2.3 兼容形态：裸 sqlite3 直接读取（旧代码的表/列全部可读）。
        conn = sqlite3.connect(str(db_path))
        try:
            for table in ("documents", "memories", "setting_chunks", "setting_index_meta", "setting_knowledge_events"):
                conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
        finally:
            conn.close()


# ---------------- P1-1：权限状态准确表达 + 升级收紧提示 ----------------
class StatusAndBannerTest(PolicyBase):
    async def test_document_status_fields(self):
        setting_doc = await self.import_doc("潘海伽｜人格与心理档案", PERSONA_PSYCH, "setting")
        pool_doc = await self.import_doc("苏知晚与伽伽｜事件池", EVENT_POOL, "setting")
        status = {d["id"]: d for d in self.index.document_status()}
        row = status[setting_doc["id"]]
        self.assertEqual(row["policy_source"], "auto_imported")
        self.assertEqual(row["resolved_policy"], "gated")
        self.assertIn("inherit", row["chunk_breakdown"])
        self.assertGreater(row["chunk_breakdown"].get("inherit", 0), 0)
        self.assertFalse(row["event_pool_misconfigured"])
        self.assertTrue(status[pool_doc["id"]]["event_pool_misconfigured"])
        # 显式授权后 policy_source 变为 explicit。
        self.index.set_document_policy(setting_doc["id"], policy="gated")
        row = {d["id"]: d for d in self.index.document_status()}[setting_doc["id"]]
        self.assertEqual(row["policy_source"], "explicit")

    async def test_policy_changed_docs_dynamic(self):
        relations = await self.import_doc("苏知晚｜人物关系与成长档案", RELATIONS, "relations")
        worldview = await self.import_doc("苏知晚｜家庭规则与生活场景档案", FAMILY_RULES, "worldview")
        psych = await self.import_doc("潘海伽｜人格与心理档案", PERSONA_PSYCH, "setting")
        explicit = await self.import_doc("苏知晚｜显式档案", FAMILY_RULES, "setting")
        self.index.set_document_policy(explicit["id"], policy="known")
        self.index.set_document_policy(psych["id"], policy="gated")
        changes = self.index.policy_changes_after_upgrade()
        ids = {c["id"] for c in changes}
        # 只提示 auto 导入档案且新旧解析不同：人物关系（known→gated）与家庭规则。
        self.assertEqual(ids, {relations["id"], worldview["id"]})
        for change in changes:
            self.assertEqual(change["old_resolved"], "known")
            self.assertEqual(change["new_resolved"], "gated")
        # 提示随授权动态消失，不持久化任何待处理状态。
        self.index.set_document_policy(relations["id"], policy="known")
        self.index.set_document_policy(worldview["id"], policy="known")
        self.assertEqual(self.index.policy_changes_after_upgrade(), [])

    async def test_settings_index_endpoint_returns_banner_fields(self):
        await self.import_doc("苏知晚｜人物关系与成长档案", RELATIONS, "relations")
        data = await self.call(self.plugin.page_api.settings_index)
        self.assertEqual(data["status"], "ok")
        self.assertIn("policy_changed_docs", data["data"])
        self.assertEqual(len(data["data"]["policy_changed_docs"]), 1)


# ---------------- T15/T15a/T16：审计链与 UID 漂移 ----------------
class AuditChainTest(PolicyBase):
    async def test_t15_grant_revoke_audit_records(self):
        doc = await self.import_doc("潘海伽｜人格与心理档案", PERSONA_PSYCH, "setting")
        chunk = self.chunk_of(doc["id"], SECRET_NEEDLE)
        uid = chunk["chunk_uid"]
        self.assertTrue(uid)
        self.assertTrue(
            self.index.grant_chunk(doc["id"], chunk["chunk_index"], knowledge="known", evidence="伽伽亲口讲述")
        )
        self.assertTrue(
            self.index.grant_chunk(doc["id"], chunk["chunk_index"], knowledge="gated", evidence="管理员撤销")
        )
        events = self.db.list_setting_knowledge_events(doc["id"])
        self.assertEqual(len(events), 2)
        grant, revoke = events[1], events[0]  # 列表按 id 倒序
        self.assertEqual(grant["from_status"], "inherit")
        self.assertEqual(grant["to_status"], "known")
        self.assertEqual(grant["actor"], "user")
        self.assertEqual(grant["old_chunk_uid"], uid)
        self.assertEqual(grant["new_chunk_uid"], uid)
        self.assertEqual(revoke["from_status"], "known")
        self.assertEqual(revoke["to_status"], "gated")
        self.assertEqual(revoke["old_chunk_uid"], uid)
        self.assertEqual(revoke["new_chunk_uid"], uid)
        self.assertTrue(revoke["evidence"])

    async def test_t15_uid_based_grant_endpoint(self):
        doc = await self.import_doc("潘海伽｜人格与心理档案", PERSONA_PSYCH, "setting")
        chunk = self.chunk_of(doc["id"], SECRET_NEEDLE)
        data = await self.call(
            self.plugin.page_api.settings_grant,
            json_data={
                "doc_id": doc["id"],
                "chunk_uid": chunk["chunk_uid"],
                "knowledge": "known",
                "evidence": "按 UID 授权",
            },
        )
        self.assertEqual(data["status"], "ok")
        events = self.db.list_setting_knowledge_events(doc["id"])
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["old_chunk_uid"], chunk["chunk_uid"])
        self.assertEqual(events[0]["new_chunk_uid"], chunk["chunk_uid"])

    async def test_t15a_uid_drift_never_elevates(self):
        doc = await self.import_doc("潘海伽｜重复片段", DUP_DOC, "setting")
        chunks = self.db.setting_chunks_for(doc["id"])
        dupes = [c for c in chunks if SECRET_NEEDLE in (c["text"] or "")]
        self.assertEqual(len(dupes), 2)
        first, second = dupes[0], dupes[1]
        self.assertNotEqual(first["chunk_uid"], second["chunk_uid"])
        self.index.grant_chunk(doc["id"], first["chunk_index"], knowledge="known", evidence="甲授权")
        self.index.grant_chunk(doc["id"], second["chunk_index"], knowledge="gated", evidence="乙收回")
        # 删除第一个重复片段 → 后续片段 UID 漂移（ordinal 0 落到幸存内容上）。
        self.plugin.persona_store.save_document(doc["id"], DUP_DOC.split("## 甲")[0] + "## 乙\n\n伽伽七岁时在幼儿园汇演上被老师当众批评，从未告诉苏知晚。\n", note="T15a 删除重复")
        await self.index.sync(doc_ids=[doc["id"]])
        survivor = self.chunk_of(doc["id"], SECRET_NEEDLE)
        # ① 权限维持或更保守：同 hash 组内 known/gated 不一致 → 取 gated，绝不 known。
        self.assertEqual(survivor["knowledge_status"], "gated")
        # ③ 审计链完整：old_chunk_uid→new_chunk_uid（或 new=NULL + 旧 UID 失效注明）。
        events = self.db.list_setting_knowledge_events(doc["id"])
        system_events = [e for e in events if e["actor"] == "system"]
        self.assertTrue(system_events)
        old_uids = {e["old_chunk_uid"] for e in system_events}
        self.assertTrue(old_uids)
        for event in system_events:
            self.assertIn(event["from_status"], ("known", "gated"))
            self.assertIn(event["to_status"], ("gated", "inherit"))
        result = await self.plugin.injector.build(
            query="你小时候在幼儿园汇演上发生过什么", umo="u", persona_id="苏知晚"
        )
        self.assertNotIn(SECRET_NEEDLE, result.text)

    async def test_t16_duplicate_conflict_takes_conservative(self):
        doc = await self.import_doc("潘海伽｜重复片段", DUP_DOC, "setting")
        dupes = [c for c in self.db.setting_chunks_for(doc["id"]) if SECRET_NEEDLE in (c["text"] or "")]
        self.index.grant_chunk(doc["id"], dupes[0]["chunk_index"], knowledge="known", evidence="甲授权")
        self.index.grant_chunk(doc["id"], dupes[1]["chunk_index"], knowledge="gated", evidence="乙收回")
        await self.index.sync(force=True, doc_ids=[doc["id"]])
        after = [c for c in self.db.setting_chunks_for(doc["id"]) if SECRET_NEEDLE in (c["text"] or "")]
        self.assertEqual(len(after), 2)
        for chunk in after:
            # 同 hash 两片段一 known 一 gated → 继承一律取 gated。
            self.assertEqual(chunk["knowledge_status"], "gated")
        events = self.db.list_setting_knowledge_events(doc["id"])
        conservative = [
            e for e in events
            if e["actor"] == "system" and "同文片段授权不一致" in (e["evidence"] or "")
        ]
        self.assertTrue(conservative)
        self.assertEqual(conservative[0]["from_status"], "known")
        self.assertEqual(conservative[0]["to_status"], "gated")


# ---------------- T17：Ollama 降级下权限不变 ----------------
class DegradedPermissionTest(unittest.IsolatedAsyncioTestCase):
    async def test_t17_bad_embedding_still_denies_gated_secret(self):
        with tempfile.TemporaryDirectory(prefix="szw_t17_") as tmp:
            os.environ["SUZHIWAN_DATA_DIR"] = tmp
            plugin = SuzhiwanMemoryPlugin(
                FakeContext(),
                {
                    "owner_ids": "1035014622",
                    "embedding_url": "http://127.0.0.1:9",
                    "embedding_timeout": 1,
                    "min_score": 0.1,
                    "extraction_max_per_hour": 0,
                },
            )
            try:
                await plugin.initialize()
                if plugin._setting_task is not None:
                    await plugin._setting_task
                doc = plugin.persona_store.create_import(
                    "潘海伽｜人格与心理档案", PERSONA_PSYCH, kind="setting", active=True
                )
                await plugin.setting_index.sync(doc_ids=[doc["id"]])
                result = await plugin.injector.build(
                    query="你小时候在幼儿园汇演上发生过什么", umo="u", persona_id="苏知晚"
                )
                self.assertNotIn(SECRET_NEEDLE, result.text)
                denied = [
                    log for log in result.setting_items
                    if log["reason"] == "permission_denied" and log["doc_id"] == doc["id"]
                ]
                self.assertTrue(denied)
            finally:
                await plugin.terminate()
            os.environ["SUZHIWAN_DATA_DIR"] = self.tmp.name if hasattr(self, "tmp") else tmp


# ---------------- P1-2：事件池误配与一键修正 ----------------
class EventPoolFixTest(PolicyBase):
    async def test_t18_one_click_fix_rebuilds_state_machine(self):
        doc = await self.import_doc("苏知晚与伽伽｜开放式事件池", EVENT_POOL, "setting")
        self.assertTrue(detect_event_pool_content(EVENT_POOL))
        status = {d["id"]: d for d in self.index.document_status()}
        self.assertTrue(status[doc["id"]]["event_pool_misconfigured"])
        for chunk in self.db.setting_chunks_for(doc["id"]):
            self.assertIsNone(chunk["event_status"])

        data = await self.call(
            self.plugin.page_api.settings_doc,
            json_data={"doc_id": doc["id"], "kind": "event_pool"},
        )
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["data"]["document"]["kind"], "event_pool")
        status = {d["id"]: d for d in self.index.document_status()}
        self.assertFalse(status[doc["id"]]["event_pool_misconfigured"])

        candle = self.chunk_of(doc["id"], "点起蜡烛")
        cat = self.chunk_of(doc["id"], "养一只猫")
        self.assertEqual(candle["event_status"], "untriggered")
        self.assertEqual(cat["event_status"], "needs_review")
        # untriggered 片段可作候选，needs_review 不作候选。
        self.index.grant_document(doc["id"], knowledge="known")
        result = await self.plugin.injector.build(
            query="今天晚上家里会发生什么", umo="u", persona_id="苏知晚"
        )
        self.assertIn("点起蜡烛", result.text)
        self.assertNotIn("养一只猫", result.text)

    async def test_t18a_fix_failure_rolls_back(self):
        doc = await self.import_doc("苏知晚与伽伽｜开放式事件池", EVENT_POOL, "setting")
        before_chunks = self.db.setting_chunks_for(doc["id"])
        doc_before = self.db.get_document(doc["id"])

        async def broken_reindex(target_doc_id: str):
            raise RuntimeError("模拟重建失败（嵌入层异常）")

        with patch.object(self.index, "reindex_document", broken_reindex):
            data = await self.call(
                self.plugin.page_api.settings_doc,
                json_data={"doc_id": doc["id"], "kind": "event_pool"},
            )
        # ③ 返回明确错误，绝不静默认为修复成功。
        self.assertEqual(data["status"], "error")
        self.assertIn("回滚", data["message"])
        # ① kind 已回滚为 old_kind。
        doc_after = self.db.get_document(doc["id"])
        self.assertEqual(doc_after["kind"], doc_before["kind"])
        self.assertEqual(doc_after["kind"], "setting")
        # ② 片段状态保持修正前状态：没有半完成状态。
        after_chunks = self.db.setting_chunks_for(doc["id"])
        self.assertEqual(
            [(c["chunk_index"], c["event_status"], c["knowledge_status"]) for c in after_chunks],
            [(c["chunk_index"], c["event_status"], c["knowledge_status"]) for c in before_chunks],
        )
        # ⑤ 全程留文档版本与审计：修正与回滚各一条 note。
        versions = self.db.list_document_versions(doc["id"])
        notes = [v["note"] for v in versions]
        self.assertIn("事件池类型一键修正", notes)
        self.assertIn("一键修正失败回滚", notes)
        # 回滚后真实修正依然可用。
        data = await self.call(
            self.plugin.page_api.settings_doc,
            json_data={"doc_id": doc["id"], "kind": "event_pool"},
        )
        self.assertEqual(data["status"], "ok")
        self.assertEqual(self.db.get_document(doc["id"])["kind"], "event_pool")
        candle = self.chunk_of(doc["id"], "点起蜡烛")
        self.assertEqual(candle["event_status"], "untriggered")

    async def test_import_warning_for_event_pool_content(self):
        data = await self.call(
            self.plugin.page_api.persona_import,
            json_data={"title": "误类型档案", "content": EVENT_POOL, "kind": "setting"},
        )
        self.assertEqual(data["status"], "ok")
        self.assertIn("触发条件", data["data"].get("warning", ""))
        self.assertIn("事件状态机", data["data"].get("warning", ""))
        # kind=event_pool 导入不提示。
        data2 = await self.call(
            self.plugin.page_api.persona_import,
            json_data={"title": "正确类型", "content": EVENT_POOL, "kind": "event_pool"},
        )
        self.assertEqual(data2["status"], "ok")
        self.assertFalse(data2["data"].get("warning"))


if __name__ == "__main__":
    unittest.main()

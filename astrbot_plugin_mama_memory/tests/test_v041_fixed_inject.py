"""v0.4.1 维护测试：内置文档固定注入状态、接口契约、标记一致性与预算保护。

范围（与任务书 E1–E5 对应）：
- 四份内置文档在 `document_status()` 中返回 `mode/status = fixed_inject`；
- 内置文档不进入向量索引，重建请求得到明确拒绝；
- 内置文档的索引/检索/知情设置不再“返回成功但无效”；
- `ensure_seeded()` 幂等修正标记，且不覆盖正文、启用状态、优先级；
- 锚点预算不足时表达格式完整保留，且截断有 warning 日志；
- 正常预算下注入内容与顺序与 v0.4.0 一致；
- 导入档案的索引、检索、授权与核心人格强制注入保持原样。

隔离方式与既有测试一致：只用 %TEMP% 目录（SUZHIWAN_DATA_DIR），
真实启动插件并走真实 bge-m3 嵌入。
"""

from __future__ import annotations

import os
import tempfile
import unittest
from typing import Any

from astrbot_plugin_mama_memory.core import page_api as page_api_module
from astrbot_plugin_mama_memory.core.constants import (
    ANCHOR_DOC_IDS,
    FIXED_INJECT_DOC_IDS,
)
from astrbot_plugin_mama_memory.main import SuzhiwanMemoryPlugin

FIXED_IDS = list(FIXED_INJECT_DOC_IDS)
TRUNCATED_MARK = "……（已截断）"

KNOWN_DOC = """# 家庭规则

## 作息

家里的规定是晚上十点半必须回房间，十一点熄灯。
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


class FixedInjectBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="szw_v041_")
        os.environ["SUZHIWAN_DATA_DIR"] = self.tmp.name
        self.plugin = SuzhiwanMemoryPlugin(
            FakeContext(),
            {"owner_ids": "1035014622", "extraction_max_per_hour": 0},
        )
        await self.plugin.initialize()
        self.assertTrue(self.plugin._initialized)
        if self.plugin._setting_task is not None:
            await self.plugin._setting_task
        self.index = self.plugin.setting_index
        self.db = self.plugin.db
        self.assertTrue(self.index is not None)

    async def asyncTearDown(self) -> None:
        await self.plugin.terminate()
        self.tmp.cleanup()

    async def call(self, handler, args=None, json_data=None):
        old = page_api_module.request
        page_api_module.request = FakeRequest(args, json_data)
        try:
            return await handler()
        finally:
            page_api_module.request = old

    async def import_doc(
        self, title: str, content: str, kind: str = "setting"
    ) -> dict[str, Any]:
        doc = self.plugin.persona_store.create_import(
            title, content, kind=kind, active=True, priority=100
        )
        await self.index.sync(doc_ids=[doc["id"]])
        return doc

    def status_map(self) -> dict[str, dict[str, Any]]:
        return {row["id"]: row for row in self.index.document_status()}


# ---------------- E2：状态契约 ----------------
class FixedInjectStatusTest(FixedInjectBase):
    async def test_builtins_report_fixed_inject(self):
        status = self.status_map()
        for doc_id in FIXED_IDS:
            self.assertIn(doc_id, status, f"{doc_id} 未出现在索引状态里")
            row = status[doc_id]
            self.assertEqual(row["mode"], "fixed_inject")
            self.assertEqual(row["status"], "fixed_inject")
            self.assertEqual(row["policy_source"], "fixed_inject")
            self.assertFalse(row["index_enabled"])
            self.assertFalse(row["retrieval_enabled"])
            self.assertEqual(row["chunk_count"], 0)
            self.assertEqual(row["vector_count"], 0)

    async def test_imported_doc_keeps_indexed_mode(self):
        doc = await self.import_doc("苏知晚｜家庭规则", KNOWN_DOC)
        row = self.status_map()[doc["id"]]
        self.assertEqual(row["mode"], "indexed")
        self.assertEqual(row["status"], "indexed")

    async def test_page_api_status_contains_builtins(self):
        data = await self.call(self.plugin.page_api.settings_index)
        self.assertEqual(data["status"], "ok")
        rows = {d["id"]: d for d in data["data"]["documents"]}
        for doc_id in FIXED_IDS:
            self.assertEqual(rows[doc_id]["mode"], "fixed_inject")
        # 统计口径不变：仍只统计参与索引的文档。
        self.assertEqual(data["data"]["stats"]["documents"], 0)

    async def test_rebuild_builtin_rejected(self):
        for doc_id in FIXED_IDS:
            data = await self.call(
                self.plugin.page_api.settings_index_rebuild,
                json_data={"doc_id": doc_id},
            )
            self.assertEqual(data["status"], "error", doc_id)
            self.assertIn("不参与向量索引", data["message"])
            self.assertFalse(self.db.get_setting_meta(doc_id))
            self.assertFalse(self.db.setting_chunks_for(doc_id))

    async def test_rebuild_imported_doc_still_works(self):
        doc = await self.import_doc("苏知晚｜家庭规则", KNOWN_DOC)
        data = await self.call(
            self.plugin.page_api.settings_index_rebuild,
            json_data={"doc_id": doc["id"]},
        )
        self.assertEqual(data["status"], "ok")
        self.assertGreaterEqual(data["data"]["report"]["indexed"], 1)

    async def test_builtin_index_settings_rejected_without_side_effect(self):
        before = self.db.get_document("worldview")
        for payload in (
            {"doc_id": "worldview", "index_enabled": 1},
            {"doc_id": "worldview", "retrieval_enabled": 1},
            {"doc_id": "worldview", "knowledge_policy": "gated"},
        ):
            data = await self.call(
                self.plugin.page_api.settings_doc, json_data=payload
            )
            self.assertEqual(data["status"], "error", payload)
            self.assertIn("固定注入", data["message"])
        after = self.db.get_document("worldview")
        self.assertEqual(before["index_enabled"], after["index_enabled"])
        self.assertEqual(before["retrieval_enabled"], after["retrieval_enabled"])
        self.assertEqual(before["knowledge_policy"], after["knowledge_policy"])

    async def test_imported_doc_settings_api_unchanged(self):
        doc = await self.import_doc("苏知晚｜家庭规则", KNOWN_DOC)
        data = await self.call(
            self.plugin.page_api.settings_doc,
            json_data={"doc_id": doc["id"], "knowledge_policy": "gated"},
        )
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["data"]["document"]["knowledge_policy"], "gated")


# ---------------- E2/E3：不进索引 + 初始化标记 ----------------
class FixedInjectIndexScopeTest(FixedInjectBase):
    async def test_builtins_never_indexed(self):
        for doc_id in FIXED_IDS:
            self.assertFalse(self.db.get_setting_meta(doc_id), doc_id)
            self.assertFalse(self.db.setting_chunks_for(doc_id), doc_id)
        target = {"core_persona", "worldview", "relations", "format_rules"}
        indexed = {row["doc_id"] for row in self.db.list_setting_meta()}
        self.assertFalse(indexed & target)

    async def test_sync_skips_builtins_but_indexes_imports(self):
        doc = await self.import_doc("苏知晚｜家庭规则", KNOWN_DOC)
        report = await self.index.sync(force=True)
        self.assertEqual(report["indexed"], 1)
        self.assertFalse(self.db.get_setting_meta("worldview"))
        self.assertTrue(self.db.get_setting_meta(doc["id"]))

    async def test_sync_with_builtin_doc_id_indexes_nothing(self):
        report = await self.index.sync(force=True, doc_ids=["worldview"])
        self.assertEqual(report["indexed"], 0)
        self.assertFalse(self.db.get_setting_meta("worldview"))

    async def test_seed_enforces_flags_without_touching_documents(self):
        for doc_id in ("worldview", "relations"):
            self.db.set_document_flags(
                doc_id, index_enabled=1, retrieval_enabled=1
            )
        imported = await self.import_doc("苏知晚｜家庭规则", KNOWN_DOC)
        before = {doc_id: self.db.get_document(doc_id) for doc_id in FIXED_IDS}
        imported_before = self.db.get_document(imported["id"])

        changed = self.plugin.persona_store.enforce_builtin_index_flags()
        self.assertEqual(set(changed), {"worldview", "relations"})
        # 再跑一次必须幂等（无写操作）。
        self.assertEqual(
            self.plugin.persona_store.enforce_builtin_index_flags(), []
        )

        for doc_id in FIXED_IDS:
            after = self.db.get_document(doc_id)
            self.assertEqual(after["index_enabled"], 0, doc_id)
            self.assertEqual(after["retrieval_enabled"], 0, doc_id)
            self.assertEqual(after["content"], before[doc_id]["content"])
            self.assertEqual(
                after["content_hash"], before[doc_id]["content_hash"]
            )
            self.assertEqual(after["title"], before[doc_id]["title"])
            self.assertEqual(after["kind"], before[doc_id]["kind"])
            self.assertEqual(after["priority"], before[doc_id]["priority"])
            self.assertEqual(after["is_active"], before[doc_id]["is_active"])
        imported_after = self.db.get_document(imported["id"])
        self.assertEqual(
            imported_after["index_enabled"], imported_before["index_enabled"]
        )
        self.assertEqual(
            imported_after["retrieval_enabled"],
            imported_before["retrieval_enabled"],
        )

    async def test_ensure_seeded_applies_flags_on_existing_docs(self):
        self.db.set_document_flags("format_rules", index_enabled=1, retrieval_enabled=1)
        self.plugin.persona_store.ensure_seeded()
        doc = self.db.get_document("format_rules")
        self.assertEqual(doc["index_enabled"], 0)
        self.assertEqual(doc["retrieval_enabled"], 0)

    async def test_flag_fix_failure_never_breaks_startup(self):
        # 标记修正只是让库与现实一致：写库失败只能告警，不能抛给 initialize()。
        from unittest.mock import patch

        self.db.set_document_flags("worldview", index_enabled=1, retrieval_enabled=1)
        with patch.object(
            self.db, "set_document_flags", side_effect=RuntimeError("db busy")
        ):
            with self.assertLogs(
                "astrbot_plugin_mama_memory.core.persona", level="WARNING"
            ) as logs:
                changed = self.plugin.persona_store.enforce_builtin_index_flags()
        self.assertEqual(changed, [])
        self.assertTrue(any("不影响启动" in line for line in logs.output))


# ---------------- E4：预算保护 ----------------
class AnchorBudgetTest(FixedInjectBase):
    def render(self, max_chars: int):
        return self.plugin.persona_store.compose_settings_block(max_chars)

    def anchors(self) -> dict[str, dict[str, Any]]:
        return {
            doc["id"]: doc
            for doc in self.plugin.persona_store.get_active_documents()
            if doc["id"] in ANCHOR_DOC_IDS
        }

    async def test_normal_budget_keeps_content_and_order(self):
        docs = self.anchors()
        expected = "\n\n".join(
            f"### {docs[doc_id]['title']}\n{docs[doc_id]['content'].strip()}"
            for doc_id in ("worldview", "relations", "format_rules")
        )
        self.assertEqual(self.plugin.persona_store.render_settings_block(6000), expected)
        production = self.plugin.settings.get("setting_char_budget")
        self.assertEqual(
            self.plugin.persona_store.render_settings_block(int(production)),
            expected,
        )
        self.assertLess(len(expected), int(production))
        self.assertNotIn(TRUNCATED_MARK, expected)

    async def test_budget_shortage_keeps_hard_rules(self):
        long_world = "# 固定世界观\n\n" + ("城市东边的旧宅常年空着。" * 400)
        self.plugin.persona_store.save_document("worldview", long_world)
        docs = self.anchors()

        with self.assertLogs(
            "astrbot_plugin_mama_memory.core.persona", level="WARNING"
        ) as logs:
            text, report = self.render(2500)

        # 表达格式整篇保留（含最后一条规则）。
        hard = docs["format_rules"]["content"].strip()
        self.assertIn(hard, text)
        self.assertIn("每轮聚焦当前话题", text)
        # 其余锚点没有被整篇丢掉。
        self.assertIn(f"### {docs['relations']['title']}", text)
        self.assertIn(f"### {docs['worldview']['title']}", text)
        # 截断处有明确标记，且写入 warning 日志。
        self.assertIn(TRUNCATED_MARK, text)
        self.assertTrue(any("固定注入预算不足" in line for line in logs.output))
        self.assertLessEqual(len(text), 2500)

        report_map = {item["doc_id"]: item for item in report}
        self.assertFalse(report_map["format_rules"]["truncated"])
        self.assertTrue(report_map["worldview"]["truncated"])
        self.assertGreater(report_map["relations"]["kept"], 0)

    async def test_budget_shortage_logs_even_without_hard_rule(self):
        # 删掉表达格式后，其余两篇仍需按预算截断并告警，不得静默丢弃。
        self.plugin.persona_store.set_active("format_rules", False)
        self.plugin.persona_store.save_document(
            "worldview", "# 固定世界观\n\n" + ("旧宅常年空着。" * 600)
        )
        with self.assertLogs(
            "astrbot_plugin_mama_memory.core.persona", level="WARNING"
        ):
            text, _report = self.render(800)
        docs = self.anchors()
        self.assertIn(f"### {docs['relations']['title']}", text)
        self.assertLessEqual(len(text), 800)


# ---------------- 固定注入回归 ----------------
class FixedInjectRuntimeTest(FixedInjectBase):
    async def test_core_persona_and_anchors_injected_every_turn(self):
        core = self.plugin.persona_store.render_core(20000)
        anchors = self.plugin.persona_store.render_settings_block(6000)
        result = await self.plugin.injector.build(
            query="今天天气怎么样", umo="u", persona_id="苏知晚"
        )
        self.assertIn(core.strip()[:60], result.core_text)
        self.assertIn(anchors[:120], result.core_text)
        self.assertFalse(
            [item for item in result.setting_items if item["doc_id"] in ANCHOR_DOC_IDS]
        )

    async def test_anchors_survive_disabled_setting_index(self):
        self.plugin.settings.update(
            {"setting_index_enabled": False, "setting_retrieval_enabled": False}
        )
        anchors = self.plugin.persona_store.render_settings_block(6000)
        result = await self.plugin.injector.build(
            query="今天天气怎么样", umo="u", persona_id="苏知晚"
        )
        self.assertIn(anchors[:120], result.core_text)
        self.assertEqual(result.setting_items, [])

    async def test_imported_doc_index_and_injection_regression(self):
        doc = await self.import_doc("苏知晚｜家庭规则", KNOWN_DOC, kind="setting")
        self.plugin.setting_index.set_document_policy(doc["id"], policy="known")
        result = await self.plugin.injector.build(
            query="家里晚上几点熄灯", umo="u", persona_id="苏知晚"
        )
        self.assertIn("十点半", result.setting_text)
        self.assertIn("十点半", result.text)


if __name__ == "__main__":
    unittest.main()

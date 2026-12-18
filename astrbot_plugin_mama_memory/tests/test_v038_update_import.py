"""v0.3.8 更新导入专项测试。

覆盖任务书验收清单：
1. 正常更新：新内容替换成功，文档 ID / 名称 / 位置 / 分类不变；
2. 权限保留：文档策略不变；整篇统一授权随正文保留；
3. 索引更新：新内容可检索，旧内容不再作为当前版本检索；
4. 导入失败：文件处理 / 分块 / 向量索引失败时原文档与原索引完整保留；
5. 事务失败：提交阶段任一步失败整体回滚（含正文与片段）；
6. 重复更新：同一文档连续多次更新，不产生重复文档；
7. 历史版本：可用现有版本功能查看并恢复旧内容；
8. 重启验证：更新后重启插件，正文与索引状态正常；
9. 页面 API：成功/失败信封、缺少 ID、核心人格、关闭索引等边界。
"""

from __future__ import annotations

import hashlib
import unittest
from unittest import mock

from _v036_common import FakeContext  # noqa: E402
from _v037_common import V037Base  # noqa: E402
from test_v036_upgrade import snapshot  # noqa: E402

from astrbot_plugin_mama_memory.core.embedding import EmbeddingError  # noqa: E402
from astrbot_plugin_mama_memory.core.persona import (  # noqa: E402
    DocumentUpdateConflict,
)
from astrbot_plugin_mama_memory.main import SuzhiwanMemoryPlugin  # noqa: E402

OLD_CONTENT = (
    "# 旧版家庭档案\n\n## 早餐\n\n苏知晚每天早上六点给伽伽煮小米粥。\n\n"
    "## 秘密\n\n伽伽七岁时在幼儿园汇演上被老师当众批评。\n"
)
NEW_CONTENT = (
    "# 新版家庭档案\n\n## 早餐\n\n苏知晚现在每天早上七点给伽伽煎鸡蛋。\n\n"
    "## 新秘密\n\n伽伽害怕打雷，雷雨天会躲进衣柜。\n"
)
NEW_QUERY = "现在早上七点给伽伽煎鸡蛋"
OLD_NEEDLE = "幼儿园汇演"

SECOND_CONTENT = "# 第二次更新\n\n## 周末\n\n周末苏知晚会带伽伽去河边放风筝。\n"
THIRD_CONTENT = "# 第三次更新\n\n## 夜晚\n\n苏知晚睡前会给伽伽读半小时故事。\n"


class UpdateImportBase(V037Base):
    PREFIX = "szw_v038_"

    def file_bytes(self, doc: dict) -> bytes:
        return (self.data_dir / doc["path"]).read_bytes()

    def search_text(self, result) -> str:
        return "\n".join(item.text for item in result.items)


class NormalUpdateTest(UpdateImportBase):
    async def test_update_keeps_identity_policy_and_reindexes(self):
        doc = await self.import_indexed("v0.3.8 更新档案", OLD_CONTENT)
        self.assertEqual(self.index.set_document_policy(doc["id"], policy="known")["knowledge_policy"], "known")
        before = self.db.get_document(doc["id"])
        documents_before = len(self.db.list_documents(include_inactive=True))
        old_chunk_uids = {c["chunk_uid"] for c in self.db.setting_chunks_for(doc["id"])}
        self.assertTrue(old_chunk_uids)

        result = await self.plugin.persona_store.update_import(
            doc["id"], NEW_CONTENT, setting_index=self.index
        )
        update = {k: v for k, v in result.items() if k != "document"}

        self.assertFalse(update["unchanged"])
        self.assertTrue(update["indexed"])
        self.assertEqual(update["status"], "indexed")
        self.assertGreater(update["chunk_count"], 0)
        self.assertEqual(update["vector_count"], update["chunk_count"])
        self.assertEqual(update["carried_grant"], None)
        self.assertEqual(update["file_warning"], "")
        self.assertIsNotNone(update["kept_version_id"])

        after = self.db.get_document(doc["id"])
        for key in ("id", "title", "path", "kind", "priority", "is_active",
                    "knowledge_policy", "index_enabled", "retrieval_enabled"):
            self.assertEqual(before[key], after[key], f"更新后 {key} 发生变化")
        self.assertEqual(after["content"], NEW_CONTENT)
        self.assertNotEqual(before["content_hash"], after["content_hash"])
        self.assertEqual(
            len(self.db.list_documents(include_inactive=True)),
            documents_before,
            "更新导入不得产生重复文档",
        )

        # 独立连接验证已提交状态（不是本连接未提交视图）。
        rows = self.disk(
            "select content, content_hash from documents where id = ?", (doc["id"],)
        )
        self.assertEqual(rows[0]["content"], NEW_CONTENT)
        disk_chunks = self.disk(
            "select text, knowledge_status, vector is not null as has_vec "
            "from setting_chunks where doc_id = ? order by chunk_index",
            (doc["id"],),
        )
        self.assertEqual(len(disk_chunks), update["chunk_count"])
        self.assertTrue(all(int(c["has_vec"]) == 1 for c in disk_chunks))
        self.assertFalse(any(OLD_NEEDLE in c["text"] for c in disk_chunks))

        meta = self.db.get_setting_meta(doc["id"])
        self.assertEqual(meta["content_hash"], after["content_hash"])
        self.assertEqual(meta["status"], "indexed")
        self.assertEqual(int(meta["vector_count"]), update["chunk_count"])

        new_search = await self.index.search(NEW_QUERY)
        self.assertIn(new_search.status, ("ok", "degraded"))
        hit = [i for i in new_search.items if i.doc_id == doc["id"]]
        self.assertTrue(hit, f"新内容必须可检索：{new_search.to_log()}")
        self.assertTrue(all(i.knowledge == "known" for i in hit))

        old_search = await self.index.search(OLD_NEEDLE)
        self.assertNotIn(OLD_NEEDLE, self.search_text(old_search))
        self.assertEqual(self.file_bytes(after), NEW_CONTENT.encode("utf-8"))

    async def test_uniform_whole_document_grant_is_carried(self):
        doc = await self.import_indexed("v0.3.8 整篇授权档案", OLD_CONTENT)
        chunk_count = len(self.db.setting_chunks_for(doc["id"]))
        self.index.grant_document(doc["id"], knowledge="known", evidence="整篇授权")
        self.assertEqual(self.effective_known_count(doc["id"]), chunk_count)
        self.assertEqual(self.db.get_document(doc["id"])["knowledge_policy"], "auto")

        result = await self.plugin.persona_store.update_import(
            doc["id"], NEW_CONTENT, setting_index=self.index
        )

        self.assertEqual(result["carried_grant"], "known")
        self.assertEqual(result["downgraded"], 0)
        after = self.db.get_document(doc["id"])
        self.assertEqual(after["knowledge_policy"], "auto", "文档策略不得被更新改写")
        chunks = self.db.setting_chunks_for(doc["id"])
        self.assertTrue(chunks)
        self.assertTrue(all(c["knowledge_status"] == "known" for c in chunks))
        self.assertEqual(self.effective_known_count(doc["id"]), len(chunks))

        search = await self.index.search(NEW_QUERY)
        self.assertTrue([i for i in search.items if i.doc_id == doc["id"]])

        # 更新路径不得产生「降级为 inherit」的审计。
        downgrades = [
            e for e in self.disk_audit(doc["id"]) if e["to_status"] == "inherit"
        ]
        self.assertFalse(downgrades, f"整篇授权不应降级：{downgrades}")

    async def test_mixed_chunk_grant_downgrades_with_audit(self):
        doc = await self.import_indexed("v0.3.8 混合授权档案", OLD_CONTENT)
        chunks = self.db.setting_chunks_for(doc["id"])
        self.assertGreaterEqual(len(chunks), 2)
        self.grant(doc["id"], chunks[0]["chunk_index"], "known", "逐片段授权")

        result = await self.plugin.persona_store.update_import(
            doc["id"], NEW_CONTENT, setting_index=self.index
        )

        self.assertIsNone(result["carried_grant"])
        self.assertGreaterEqual(result["downgraded"], 1)
        after_chunks = self.db.setting_chunks_for(doc["id"])
        self.assertTrue(all(c["knowledge_status"] == "inherit" for c in after_chunks))
        # 文档策略是 auto（导入档案 → gated），新片段不会被提权。
        self.assertEqual(self.effective_known_count(doc["id"]), 0)
        self.assertTrue(
            any(
                e["from_status"] == "known" and e["to_status"] == "inherit"
                for e in self.disk_audit(doc["id"])
            ),
            "逐片段授权降级必须留审计",
        )
        search = await self.index.search(NEW_QUERY)
        hits = [i for i in search.items if i.doc_id == doc["id"]]
        self.assertTrue(all(i.knowledge == "gated" for i in hits), "降级后不得以已知状态返回")


class FailureAtomicityTest(UpdateImportBase):
    async def test_embedding_failure_keeps_original_document_and_index(self):
        doc = await self.import_indexed("v0.3.8 向量失败档案", OLD_CONTENT)
        self.index.set_document_policy(doc["id"], policy="known")
        before = snapshot(self.data_dir / "memory.db")
        before_file = self.file_bytes(doc)
        before_chunks = self.db.setting_chunks_for(doc["id"])

        with mock.patch.object(
            self.plugin.embedder,
            "embed",
            new=mock.AsyncMock(side_effect=EmbeddingError("mock ollama offline")),
        ):
            with self.assertRaises(EmbeddingError) as ctx:
                await self.plugin.persona_store.update_import(
                    doc["id"], NEW_CONTENT, setting_index=self.index
                )
        self.assertIn("向量索引失败", str(ctx.exception))

        after = snapshot(self.data_dir / "memory.db")
        for key in ("documents", "chunks", "texts", "events", "meta", "schema"):
            self.assertEqual(before[key], after[key], f"失败后 {key} 被改动")
        self.assertEqual(self.db.get_document(doc["id"])["content"], OLD_CONTENT)
        self.assertEqual(
            [c["chunk_uid"] for c in self.db.setting_chunks_for(doc["id"])],
            [c["chunk_uid"] for c in before_chunks],
        )
        self.assertEqual(self.file_bytes(doc), before_file)
        self.assertEqual(len(self.db.list_document_versions(doc["id"])), 1, "失败不得新增版本")
        old_search = await self.index.search(OLD_NEEDLE)
        self.assertTrue([i for i in old_search.items if i.doc_id == doc["id"]])

    async def test_commit_failure_rolls_back_document_chunks_and_meta(self):
        doc = await self.import_indexed("v0.3.8 回滚档案", OLD_CONTENT)
        self.index.set_document_policy(doc["id"], policy="known")
        before = snapshot(self.data_dir / "memory.db")
        before_file = self.file_bytes(doc)

        original_add_version = self.db.add_document_version

        def boom(*args, **kwargs):
            raise RuntimeError("mock version write failure")

        # 版本写入发生在片段/元数据已写入之后：必须把同一事务整体回滚。
        with mock.patch.object(self.db, "add_document_version", side_effect=boom):
            with self.assertRaises(RuntimeError):
                await self.plugin.persona_store.update_import(
                    doc["id"], NEW_CONTENT, setting_index=self.index
                )
        self.assertFalse(self.db.conn.in_transaction, "失败后不得残留未提交事务")
        self.assertEqual(self.db.add_document_version, original_add_version)

        after = snapshot(self.data_dir / "memory.db")
        for key in ("documents", "chunks", "texts", "events", "meta", "schema"):
            self.assertEqual(before[key], after[key], f"回滚后 {key} 被改动")
        self.assertEqual(self.db.get_document(doc["id"])["content"], OLD_CONTENT)
        self.assertEqual(
            len(self.db.list_document_versions(doc["id"])), 1, "失败不得新增版本"
        )
        self.assertEqual(self.file_bytes(doc), before_file)

    async def test_concurrent_edit_is_not_overwritten(self):
        doc = await self.import_indexed("v0.3.8 并发档案", OLD_CONTENT)
        concurrent = "# 并发写入\n\n别人刚刚保存的新内容。\n"
        original_prepare = self.index.prepare_content_update

        async def racing_prepare(document, content):
            prepared = await original_prepare(document, content)
            # 模拟另一路在「切片/向量完成」与「提交」之间保存了文档。
            self.plugin.persona_store.save_document(
                document["id"], concurrent, note="并发编辑"
            )
            return prepared

        with mock.patch.object(
            self.index, "prepare_content_update", new=racing_prepare
        ):
            with self.assertRaises(DocumentUpdateConflict):
                await self.plugin.persona_store.update_import(
                    doc["id"], NEW_CONTENT, setting_index=self.index
                )

        self.assertEqual(self.db.get_document(doc["id"])["content"], concurrent)
        self.assertNotEqual(self.db.get_document(doc["id"])["content"], NEW_CONTENT)

    async def test_empty_and_oversize_rejected_without_changes(self):
        doc = await self.import_indexed("v0.3.8 校验档案", OLD_CONTENT)
        before = snapshot(self.data_dir / "memory.db")
        with self.assertRaises(ValueError):
            await self.plugin.persona_store.update_import(
                doc["id"], "   \n\t ", setting_index=self.index
            )
        with self.assertRaises(ValueError):
            await self.plugin.persona_store.update_import(
                doc["id"], "字" * 2_000_001, setting_index=self.index
            )
        after = snapshot(self.data_dir / "memory.db")
        self.assertEqual(before["documents"], after["documents"])
        self.assertEqual(before["chunks"], after["chunks"])


class RepeatAndHistoryTest(UpdateImportBase):
    async def test_repeated_updates_do_not_duplicate_documents(self):
        doc = await self.import_indexed("v0.3.8 连续更新档案", OLD_CONTENT)
        total = len(self.db.list_documents(include_inactive=True))

        for index, content in enumerate(
            (NEW_CONTENT, SECOND_CONTENT, THIRD_CONTENT), start=1
        ):
            result = await self.plugin.persona_store.update_import(
                doc["id"], content, setting_index=self.index
            )
            self.assertFalse(result["unchanged"])
            self.assertEqual(result["document"]["id"], doc["id"])
            self.assertEqual(len(self.db.list_documents(include_inactive=True)), total)
            self.assertEqual(self.db.get_document(doc["id"])["content"], content)
            chunks = self.db.setting_chunks_for(doc["id"])
            self.assertTrue(chunks)
            self.assertEqual(
                len(chunks), result["chunk_count"], f"第 {index} 次更新片段数不一致"
            )
            # 只保留当前版本内容，不残留任何一次旧正文片段。
            all_text = "\n".join(c["text"] for c in chunks)
            for stale in (OLD_CONTENT, NEW_CONTENT, SECOND_CONTENT):
                if stale == content:
                    continue
                for line in stale.splitlines():
                    line = line.strip()
                    if len(line) >= 8 and not line.startswith("#"):
                        self.assertNotIn(line, all_text)

        versions = self.db.list_document_versions(doc["id"])
        self.assertEqual(len(versions), 4)  # 导入原文 + 3 次更新前内容
        self.assertIn("更新前内容自动保留", versions[0]["note"])

        search = await self.index.search("睡前读半小时故事")
        self.assertTrue([i for i in search.items if i.doc_id == doc["id"]])
        old = await self.index.search(NEW_QUERY)
        self.assertNotIn("煎鸡蛋", self.search_text(old))

    async def test_history_can_view_and_restore_old_content(self):
        doc = await self.import_indexed("v0.3.8 历史档案", OLD_CONTENT)
        self.index.set_document_policy(doc["id"], policy="known")
        await self.plugin.persona_store.update_import(
            doc["id"], NEW_CONTENT, setting_index=self.index
        )

        versions = self.db.list_document_versions(doc["id"])
        old_version = next(v for v in versions if "更新前内容" in (v["note"] or ""))
        full = self.db.get_document_version(old_version["id"])
        self.assertEqual(full["content"], OLD_CONTENT)

        # 使用现有版本恢复接口（与管理页面同一路径）。
        restored = self.plugin.persona_store.restore_version(
            doc["id"], old_version["id"]
        )
        self.assertEqual(restored["content"], OLD_CONTENT)
        await self.index.sync(doc_ids=[doc["id"]])
        old_search = await self.index.search(OLD_NEEDLE)
        self.assertTrue([i for i in old_search.items if i.doc_id == doc["id"]])
        new_search = await self.index.search(NEW_QUERY)
        self.assertNotIn("煎鸡蛋", self.search_text(new_search))
        # 恢复动作本身也进入历史（当前内容先存版本）。
        notes = [v["note"] for v in self.db.list_document_versions(doc["id"])]
        self.assertTrue(any("恢复版本" in (n or "") for n in notes))


class RestartAndBoundaryTest(UpdateImportBase):
    async def test_update_survives_plugin_restart(self):
        doc = await self.import_indexed("v0.3.8 重启档案", OLD_CONTENT)
        self.index.set_document_policy(doc["id"], policy="known")
        result = await self.plugin.persona_store.update_import(
            doc["id"], NEW_CONTENT, setting_index=self.index
        )
        chunk_count = result["chunk_count"]
        doc_hash = self.db.get_document(doc["id"])["content_hash"]

        await self.plugin.terminate()
        plugin = SuzhiwanMemoryPlugin(
            FakeContext(), {"owner_ids": "0", "extraction_max_per_hour": 0}
        )
        await plugin.initialize()
        self.assertTrue(plugin._initialized)
        if plugin._setting_task is not None:
            await plugin._setting_task
        self.plugin = plugin
        self.index = plugin.setting_index
        self.db = plugin.db

        after = self.db.get_document(doc["id"])
        self.assertEqual(after["content"], NEW_CONTENT)
        self.assertEqual(after["content_hash"], doc_hash)
        self.assertEqual(after["title"], doc["title"])
        self.assertEqual(after["path"], doc["path"])
        self.assertEqual(len(self.db.setting_chunks_for(doc["id"])), chunk_count)
        meta = self.db.get_setting_meta(doc["id"])
        self.assertEqual(meta["content_hash"], doc_hash)
        self.assertEqual(meta["status"], "indexed")

        search = await self.index.search(NEW_QUERY)
        self.assertTrue([i for i in search.items if i.doc_id == doc["id"]])
        old = await self.index.search(OLD_NEEDLE)
        self.assertNotIn(OLD_NEEDLE, self.search_text(old))
        self.assertEqual(self.file_bytes(after), NEW_CONTENT.encode("utf-8"))

    async def test_api_route_success_and_failure(self):
        doc = await self.import_indexed("v0.3.8 API 档案", OLD_CONTENT)
        api = self.plugin.page_api

        ok = await self.call_api(
            api.persona_update_import,
            json_data={"id": doc["id"], "content": NEW_CONTENT},
        )
        self.assertEqual(ok["status"], "ok")
        self.assertEqual(ok["data"]["document"]["id"], doc["id"])
        self.assertEqual(ok["data"]["document"]["content"], NEW_CONTENT)
        self.assertTrue(ok["data"]["update"]["indexed"])
        self.assertEqual(ok["data"]["update"]["chunk_count"], ok["data"]["update"]["vector_count"])

        bad = await self.call_api(
            api.persona_update_import,
            json_data={"id": doc["id"], "content": "  \n "},
        )
        self.assertEqual(bad["status"], "error")
        self.assertIn("更新失败", bad["message"])
        self.assertIn("为空", bad["message"])
        self.assertEqual(self.db.get_document(doc["id"])["content"], NEW_CONTENT)

        missing = await self.call_api(api.persona_update_import, json_data={})
        self.assertEqual(missing["status"], "error")
        self.assertIn("缺少文档 ID", missing["message"])

        unknown = await self.call_api(
            api.persona_update_import,
            json_data={"id": "not-exists", "content": "任意内容"},
        )
        self.assertEqual(unknown["status"], "error")
        self.assertIn("文档不存在", unknown["message"])

    async def test_core_persona_update_keeps_versions_without_index(self):
        core = self.db.get_document("core_persona")
        self.assertIsNotNone(core)
        new_core = "# 测试核心人格\n\n（仅用于自动化测试的替换内容。）\n"
        before_versions = len(self.db.list_document_versions("core_persona"))

        result = await self.plugin.persona_store.update_import(
            "core_persona", new_core, setting_index=self.index
        )
        self.assertFalse(result["indexed"])
        self.assertEqual(result["status"], "not_indexed")
        self.assertEqual(result["chunk_count"], 0)
        self.assertEqual(self.db.get_document("core_persona")["content"], new_core)
        self.assertEqual(
            len(self.db.list_document_versions("core_persona")), before_versions + 1
        )
        self.assertFalse(self.db.setting_chunks_for("core_persona"))
        self.assertIsNone(self.db.get_setting_meta("core_persona"))
        self.assertIn("测试核心人格", self.plugin.persona_store.render_core(20000))

    async def test_index_disabled_document_clears_stale_chunks(self):
        doc = await self.import_indexed("v0.3.8 关闭索引档案", OLD_CONTENT)
        self.index.set_document_policy(doc["id"], index_enabled=0)
        self.assertTrue(self.db.setting_chunks_for(doc["id"]), "前置条件：应存在旧片段")

        result = await self.plugin.persona_store.update_import(
            doc["id"], NEW_CONTENT, setting_index=self.index
        )
        self.assertFalse(result["indexed"])
        self.assertEqual(result["status"], "not_indexed")
        self.assertEqual(self.db.get_document(doc["id"])["content"], NEW_CONTENT)
        self.assertEqual(self.db.setting_chunks_for(doc["id"]), [])
        self.assertIsNone(self.db.get_setting_meta(doc["id"]))
        search = await self.index.search(NEW_QUERY)
        hits = [i for i in search.items if i.doc_id == doc["id"]]
        self.assertEqual(hits, [], "关闭索引的文档不得再被检索")

    async def test_unchanged_content_is_noop(self):
        doc = await self.import_indexed("v0.3.8 同文档案", OLD_CONTENT)
        before = snapshot(self.data_dir / "memory.db")
        result = await self.plugin.persona_store.update_import(
            doc["id"], OLD_CONTENT, setting_index=self.index
        )
        self.assertTrue(result["unchanged"])
        after = snapshot(self.data_dir / "memory.db")
        for key in ("documents", "chunks", "events", "meta", "schema"):
            self.assertEqual(before[key], after[key])
        self.assertEqual(len(self.db.list_document_versions(doc["id"])), 1, "失败不得新增版本")


if __name__ == "__main__":
    unittest.main()

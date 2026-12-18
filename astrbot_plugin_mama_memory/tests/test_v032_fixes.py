"""v0.3.2 回归测试：P1 权限/审计事务原子性 + P2 TXT 导入数据安全。

覆盖任务书要求：
- 整篇设为已知 / 整篇收回：片段状态正确、审计留存；
- 片段替换、拆分、合并、重写导致权限降级时的保守行为；
- 权限状态与审计记录同事务：审计写失败 → 片段与审计整体回滚；
- 数据库事务失败时完整回滚（片段、chunk_uid、审计、meta 计数均不变）；
- 未授权 gated 内容不进入最终 System Prompt；
- TXT 导入原文逐字保存、失败回滚（无半成品文档/版本/文件）、空内容与超限拒绝。

所有测试在 %TEMP% 隔离目录，真实启动插件，不触碰正式库。
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from astrbot_plugin_mama_memory.main import SuzhiwanMemoryPlugin

SECRET = "幼儿园汇演"
SECRET_TEXT = "伽伽七岁时在幼儿园汇演上被老师当众批评，这件事她从未告诉苏知晚。"

BEFORE = (
    "# 心理片段\n\n## 秘密\n\n"
    f"{SECRET_TEXT}\n\n"
    "## 其他\n\n伽伽在人多时会攥紧衣角。\n"
)
SPLIT_AFTER = (
    "# 心理片段\n\n## 秘密\n\n"
    "伽伽七岁时在幼儿园汇演上被老师当众批评，从此害怕人多的场合。\n\n"
    "这件事她从未告诉苏知晚，一直埋在心里。\n\n"
    "## 其他\n\n伽伽在人多时会攥紧衣角。\n"
)
MERGE_BEFORE = (
    "# 合并测试\n\n## 甲\n\n伽伽七岁时在幼儿园汇演上被老师当众批评。\n\n"
    "## 乙\n\n这件事她从未告诉苏知晚。\n"
)
MERGE_AFTER = (
    "# 合并测试\n\n## 甲\n\n伽伽七岁时在幼儿园汇演上被老师当众批评。这件事她从未告诉苏知晚。\n"
)
REWRITE_AFTER = (
    "# 心理片段\n\n## 秘密\n\n"
    "伽伽小时候在幼儿园的演出上被老师批评，从此不喜欢人多的场合。\n\n"
    "## 其他\n\n伽伽在人多时会攥紧衣角。\n"
)
PLAIN_DOC = "# 家庭规则\n\n## 作息\n\n晚上十点半必须回房间，十一点熄灯。\n\n## 奖惩\n\n违反作息会减少第二天的游戏时间。\n"


class FakeContext:
    def __init__(self) -> None:
        self.routes: list[tuple[str, list[str], str]] = []

    def register_web_api(self, route, handler, methods, desc):
        self.routes.append((route, methods, desc))

    async def get_using_provider_async(self, *args, **kwargs):
        return None


class V032Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="szw_v032_")
        os.environ["SUZHIWAN_DATA_DIR"] = self.tmp.name
        self.plugin = SuzhiwanMemoryPlugin(
            FakeContext(),
            {"owner_ids": "1035014622", "extraction_max_per_hour": 0},
        )
        await self.plugin.initialize()
        if self.plugin._setting_task is not None:
            await self.plugin._setting_task
        self.index = self.plugin.setting_index
        self.db = self.plugin.db
        self.assertIsNotNone(self.index)

    async def asyncTearDown(self) -> None:
        await self.plugin.terminate()
        self.tmp.cleanup()
        os.environ.pop("SUZHIWAN_DATA_DIR", None)

    async def import_doc(self, title: str, text: str, kind: str = "setting") -> dict:
        doc = self.plugin.persona_store.create_import(title, text, kind=kind)
        await self.index.sync(doc_ids=[doc["id"]])
        return doc

    def chunk_of(self, doc_id: str, needle: str) -> dict:
        rows = [c for c in self.db.setting_chunks_for(doc_id) if needle in c["text"]]
        self.assertTrue(rows, f"没有包含 {needle!r} 的片段")
        return rows[0]

    def snapshot(self, doc_id: str) -> list[tuple]:
        """完整的片段快照：权限、UID、内容、事件状态都必须可逐项比对。"""
        return [
            (
                int(c["chunk_index"]),
                c["text"],
                c["content_hash"],
                c["chunk_uid"],
                c["knowledge_status"],
                c.get("observable_cues"),
                c.get("event_status"),
            )
            for c in self.db.setting_chunks_for(doc_id)
        ]

    def events(self, doc_id: str) -> list[dict]:
        return self.db.list_setting_knowledge_events(doc_id)


class GrantDocumentTest(V032Base):
    async def test_grant_document_known_sets_all_chunks_and_audits(self):
        doc = await self.import_doc("家庭规则", PLAIN_DOC)
        before = self.db.setting_chunks_for(doc["id"])
        self.assertTrue(all(c["knowledge_status"] == "inherit" for c in before))
        result = self.index.grant_document(doc["id"], knowledge="known", evidence="整篇设为已知")
        self.assertEqual(result["changed"], len(before))
        after = self.db.setting_chunks_for(doc["id"])
        self.assertTrue(after)
        self.assertTrue(all(c["knowledge_status"] == "known" for c in after))
        events = self.events(doc["id"])
        # 每个片段一条身份审计 + 一条汇总。
        self.assertEqual(len(events), len(after) + 1)
        self.assertTrue(all(e["to_status"] == "known" for e in events))
        # chunk_uid 不因授权而改变，也不暴露在提示词逻辑里。
        self.assertEqual(
            {c["chunk_uid"] for c in before}, {c["chunk_uid"] for c in after}
        )

    async def test_grant_document_revoke_sets_all_chunks_gated(self):
        doc = await self.import_doc("家庭规则", PLAIN_DOC)
        self.index.grant_document(doc["id"], knowledge="known", evidence="先授权")
        result = self.index.grant_document(doc["id"], knowledge="gated", evidence="整篇收回")
        self.assertGreaterEqual(result["changed"], 1)
        after = self.db.setting_chunks_for(doc["id"])
        self.assertTrue(all(c["knowledge_status"] == "gated" for c in after))
        last = self.events(doc["id"])[0]
        self.assertEqual(last["to_status"], "gated")
        self.assertEqual(last["actor"], "user")

    async def test_grant_document_audit_failure_rolls_back_everything(self):
        doc = await self.import_doc("家庭规则", PLAIN_DOC)
        before = self.snapshot(doc["id"])
        before_events = len(self.events(doc["id"]))
        original = self.db.add_setting_knowledge_event
        calls = {"n": 0}

        def flaky(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] >= 2:  # 第一条已写入，后续失败 → 必须整体回滚
                raise RuntimeError("audit storage down")
            return original(*args, **kwargs)

        with patch.object(self.db, "add_setting_knowledge_event", side_effect=flaky):
            with self.assertRaises(RuntimeError):
                self.index.grant_document(doc["id"], knowledge="known", evidence="授权")
        self.assertEqual(self.snapshot(doc["id"]), before, "片段状态必须完整回滚")
        self.assertEqual(len(self.events(doc["id"])), before_events, "审计不得残留半条")

    async def test_grant_chunk_audit_failure_rolls_back_chunk(self):
        doc = await self.import_doc("心理片段", BEFORE)
        chunk = self.chunk_of(doc["id"], SECRET)
        with patch.object(
            self.db, "add_setting_knowledge_event", side_effect=RuntimeError("audit down")
        ):
            with self.assertRaises(RuntimeError):
                self.index.grant_chunk(
                    doc["id"], chunk["chunk_index"], knowledge="known", evidence="授权"
                )
        current = self.chunk_of(doc["id"], SECRET)
        self.assertEqual(current["knowledge_status"], "inherit", "审计失败必须回滚状态")


class ReindexDowngradeTest(V032Base):
    async def test_split_commits_downgrade_and_audit_together(self):
        doc = await self.import_doc("心理片段", BEFORE)
        chunk = self.chunk_of(doc["id"], SECRET)
        self.index.grant_chunk(doc["id"], chunk["chunk_index"], knowledge="gated", evidence="收回")
        self.plugin.persona_store.save_document(doc["id"], SPLIT_AFTER, note="拆分")
        report = await self.index.sync(doc_ids=[doc["id"]])
        self.assertEqual(report["failed"], 0)
        chunks = self.db.setting_chunks_for(doc["id"])
        self.assertNotIn("known", {c["knowledge_status"] for c in chunks})
        system_events = [e for e in self.events(doc["id"]) if e["actor"] == "system"]
        self.assertTrue(system_events, "拆分降级必须逐条留痕")
        for event in system_events:
            self.assertEqual(event["to_status"], "inherit")
            self.assertEqual(event["from_status"], "gated")
            self.assertIsNotNone(event["old_chunk_uid"])

    async def test_merge_never_elevates_and_audits_sources(self):
        doc = await self.import_doc("合并测试", MERGE_BEFORE)
        for row in self.db.setting_chunks_for(doc["id"]):
            self.index.grant_chunk(doc["id"], row["chunk_index"], knowledge="gated", evidence="收回")
        self.plugin.persona_store.save_document(doc["id"], MERGE_AFTER, note="合并")
        await self.index.sync(doc_ids=[doc["id"]])
        chunks = self.db.setting_chunks_for(doc["id"])
        self.assertNotIn("known", {c["knowledge_status"] for c in chunks})
        system_events = [e for e in self.events(doc["id"]) if e["actor"] == "system"]
        self.assertTrue(system_events)

    async def test_rewrite_never_elevates(self):
        doc = await self.import_doc("心理片段", BEFORE)
        chunk = self.chunk_of(doc["id"], SECRET)
        self.index.grant_chunk(doc["id"], chunk["chunk_index"], knowledge="gated", evidence="收回")
        self.plugin.persona_store.save_document(doc["id"], REWRITE_AFTER, note="重写")
        await self.index.sync(doc_ids=[doc["id"]])
        chunks = self.db.setting_chunks_for(doc["id"])
        self.assertNotIn("known", {c["knowledge_status"] for c in chunks})
        result = await self.plugin.injector.build(
            query="你小时候在幼儿园汇演上发生过什么", umo="u", persona_id="苏知晚"
        )
        self.assertNotIn(SECRET, result.text)

    async def test_audit_failure_rolls_back_chunks_uids_and_meta(self):
        doc = await self.import_doc("心理片段", BEFORE)
        chunk = self.chunk_of(doc["id"], SECRET)
        self.index.grant_chunk(doc["id"], chunk["chunk_index"], knowledge="gated", evidence="收回")
        before = self.snapshot(doc["id"])
        before_events = self.events(doc["id"])
        meta_before = dict(self.db.get_setting_meta(doc["id"]) or {})
        self.plugin.persona_store.save_document(doc["id"], SPLIT_AFTER, note="拆分")

        with patch.object(
            self.db, "add_setting_knowledge_event", side_effect=RuntimeError("audit down")
        ):
            report = await self.index.sync(doc_ids=[doc["id"]])

        self.assertEqual(report["failed"], 1)
        # 1) 片段与 chunk_uid 完全回到重建前（权限未被单独降级）。
        self.assertEqual(self.snapshot(doc["id"]), before)
        # 2) 审计没有新增，也没有丢失旧记录。
        self.assertEqual(self.events(doc["id"]), before_events)
        # 3) meta 计数保持旧值，页面不会误报 0 片段。
        meta_after = self.db.get_setting_meta(doc["id"]) or {}
        self.assertEqual(meta_after.get("chunk_count"), meta_before.get("chunk_count"))
        self.assertEqual(meta_after.get("vector_count"), meta_before.get("vector_count"))
        self.assertEqual(meta_after.get("status"), "failed")
        self.assertIn("audit down", str(meta_after.get("error")))


class InjectionBoundaryTest(V032Base):
    async def test_gated_never_enters_system_prompt_until_granted_and_after_revoke(self):
        doc = await self.import_doc("心理片段", BEFORE)
        blocked = await self.plugin.injector.build(
            query="你小时候在幼儿园汇演上发生过什么", umo="u", persona_id="苏知晚"
        )
        self.assertNotIn(SECRET, blocked.text)
        self.index.grant_document(doc["id"], knowledge="known", evidence="整篇授权")
        allowed = await self.plugin.injector.build(
            query="你小时候在幼儿园汇演上发生过什么", umo="u2", persona_id="苏知晚"
        )
        self.assertIn(SECRET, allowed.text)
        self.index.grant_document(doc["id"], knowledge="gated", evidence="整篇收回")
        revoked = await self.plugin.injector.build(
            query="你小时候在幼儿园汇演上发生过什么", umo="u3", persona_id="苏知晚"
        )
        self.assertNotIn(SECRET, revoked.text)


class TxtImportBackendTest(V032Base):
    def _file_path(self, doc: dict) -> Path:
        return Path(self.plugin.data_dir) / doc["path"]

    async def test_import_preserves_text_byte_for_byte(self):
        text = "第一行\r\n第二行：中文标点，「引号」！\n\n结尾没有换行"
        doc = self.plugin.persona_store.create_import("原文一致性", text, kind="setting")
        stored = self.db.get_document(doc["id"])
        self.assertEqual(stored["content"], text)
        self.assertEqual(self._file_path(stored).read_bytes().decode("utf-8"), text)
        versions = self.db.list_document_versions(doc["id"])
        self.assertEqual(len(versions), 1)
        self.assertEqual(
            self.db.get_document_version(versions[0]["id"])["content"], text
        )

    async def test_import_empty_rejected(self):
        with self.assertRaises(ValueError):
            self.plugin.persona_store.create_import("空文件", "   \n\t\n", kind="setting")
        self.assertFalse(
            [d for d in self.db.list_documents(include_inactive=True) if d["title"] == "空文件"]
        )

    async def test_import_oversize_rejected(self):
        with self.assertRaises(ValueError):
            self.plugin.persona_store.create_import("超大", "字" * 2_000_001, kind="setting")

    async def test_import_failure_rolls_back_document_version_and_file(self):
        before_docs = {d["id"] for d in self.db.list_documents(include_inactive=True)}
        with patch.object(self.db, "upsert_document", side_effect=RuntimeError("db down")):
            with self.assertRaises(RuntimeError):
                self.plugin.persona_store.create_import("失败导入", "# 半成品\n\n内容", kind="setting")
        after_docs = {d["id"] for d in self.db.list_documents(include_inactive=True)}
        self.assertEqual(after_docs, before_docs, "失败不得留下文档")
        imported = Path(self.plugin.data_dir) / "persona" / "imported"
        leftovers = list(imported.glob("*失败导入*")) if imported.exists() else []
        self.assertEqual(leftovers, [], "失败不得留下导入文件")

    async def test_repeated_import_keeps_history_isolated(self):
        first = self.plugin.persona_store.create_import("重复导入", "第一版内容", kind="setting")
        second = self.plugin.persona_store.create_import("重复导入", "第二版内容", kind="setting")
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(self.db.get_document(first["id"])["content"], "第一版内容")
        self.assertEqual(self.db.get_document(second["id"])["content"], "第二版内容")
        self.assertEqual(len(self.db.list_document_versions(first["id"])), 1)
        self.assertEqual(len(self.db.list_document_versions(second["id"])), 1)
        self.assertNotEqual(first["path"], second["path"])

    async def test_failed_import_keeps_existing_doc_untouched(self):
        doc = self.plugin.persona_store.create_import("原文档", "原始内容", kind="setting")
        before = self.db.get_document(doc["id"])
        with patch.object(self.db, "upsert_document", side_effect=RuntimeError("db down")):
            with self.assertRaises(RuntimeError):
                self.plugin.persona_store.create_import("原文档", "覆盖尝试", kind="setting")
        after = self.db.get_document(doc["id"])
        self.assertEqual(after["content"], before["content"])
        self.assertEqual(after["content_hash"], before["content_hash"])


if __name__ == "__main__":
    unittest.main()

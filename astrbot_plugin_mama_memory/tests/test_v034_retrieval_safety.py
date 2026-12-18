"""v0.3.4 安全修复对抗测试（任务书 §四 P0-1/P0-2、§五 P1，各场景 ×5）。

P0-1 failed/pending 索引退出检索缓存：
  A1  写失败型强制重建 → meta=failed → 旧 known 片段保留在 DB 但不进
      检索/System Prompt（全新连接磁盘验证）；
  A2  EmbeddingError 型失败 → partial 语义保持（关键词降级可检索，
      v0.3.0 既定语义，如实标注）；
  B   重启后（缓存重建 + 关键词降级）failed 仍被排除；
  C   重新索引成功 → 恢复检索、原有权限正确、无未授权 known。

P0-2 授权收回与异步检索竞态（asyncio.Event 门控 query embedding，×5）：
  D1  grant_chunk 收回期间挂起 → 恢复后无 known 结果、注入零泄露、审计完整；
  D2  grant_document 整篇收回期间挂起 → 同上；
  D3  retrieval_enabled 关闭期间挂起 → 恢复后该文档被排除；
  D4  索引状态 indexed→failed 期间挂起 → 恢复后该文档被排除。

P1 _mark_index_failed 并发覆盖：
  H   旧版本失败标记不得覆盖新版本成功索引（直接调用真实失败标记）；
  I   同版本失败标记保留旧计数（不归零、不错误关联、审计完整）。

每轮独立临时 SQLite 数据库；验证用全新 sqlite3 连接直读磁盘；
注入验证走真实产品检索链路（真实 Ollama 嵌入，仅用 asyncio.Event 控制时机）。
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from astrbot_plugin_mama_memory.core.embedding import EmbeddingError
from astrbot_plugin_mama_memory.core.textutil import content_hash
from astrbot_plugin_mama_memory.main import SuzhiwanMemoryPlugin

SECRET = "幼儿园汇演"
SECRET_TEXT = "伽伽七岁时在幼儿园汇演上被老师当众批评，这件事她从未告诉苏知晚。"

CONTENT_A = (
    "# 检索安全对抗\n\n## 日常\n\n苏知晚每天早上六点半起床，先给伽伽煮一碗小米粥。\n\n"
    "## 秘密\n\n" + SECRET_TEXT + "\n\n"
    "## 习惯\n\n伽伽在人多的时候会下意识攥紧衣角。\n"
)
CONTENT_C = (
    "# 整篇授权对抗\n\n## 一\n\n苏知晚的别墅有一间安静的书房。\n\n"
    "## 二\n\n书房的窗帘是深灰色的，遮光很好。\n\n"
    "## 三\n\n周六上午苏知晚会整理花园。\n"
)
CONTENT_E_V1 = "# 版本对抗\n\n## 段一\n\n版本一内容：伽伽晚上十点前必须回房间。\n"
CONTENT_E_V2 = (
    "# 版本对抗\n\n## 段一\n\n版本二内容：伽伽晚上十点半前必须回房间。\n\n"
    "## 段二\n\n新增段落：早上七点叫伽伽起床。\n"
)

SECRET_QUERY = "你小时候在幼儿园汇演上发生过什么"


class FailingEmbedder:
    """产品真实 Embedding 降级路径：EmbeddingError → 片段无向量（meta=partial），
    关键词降级检索保持可用（v0.3.0 既定语义）。"""

    async def embed(self, texts, *args, **kwargs):
        raise EmbeddingError("测试引导：嵌入服务不可用", code="test_unavailable")


class GateEmbedder:
    """asyncio.Event 门控：进入 embed 后 set entered 并 await release；
    open() 放行后调用真实 OllamaEmbedder。"""

    def __init__(self, real) -> None:
        self._real = real
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.enter_count = 0

    async def embed(self, texts, *args, **kwargs):
        self.enter_count += 1
        self.entered.set()
        await self.release.wait()
        return await self._real.embed(texts, *args, **kwargs)

    def open(self) -> None:
        self.release.set()


class FakeContext:
    def register_web_api(self, *args, **kwargs):
        return None

    async def get_using_provider_async(self, *args, **kwargs):
        return None


class SafetyBase(unittest.IsolatedAsyncioTestCase):
    REPEATS = 5

    async def _make_plugin(self):
        tmp = tempfile.TemporaryDirectory(prefix="szw_v034_safety_")
        os.environ["SUZHIWAN_DATA_DIR"] = tmp.name
        plugin = SuzhiwanMemoryPlugin(
            FakeContext(), {"owner_ids": "0", "extraction_max_per_hour": 0}
        )
        await plugin.initialize()
        if plugin._setting_task is not None:
            await plugin._setting_task
        return plugin, tmp

    async def _dispose(self, plugin, tmp):
        try:
            await plugin.terminate()
        finally:
            os.environ.pop("SUZHIWAN_DATA_DIR", None)
            tmp.cleanup()

    async def _run_repeats(self, once):
        for repeat in range(self.REPEATS):
            with self.subTest(repeat=repeat):
                plugin = None
                tmp = None
                try:
                    plugin, tmp = await self._make_plugin()
                    await once(plugin, repeat)
                finally:
                    if plugin is not None and tmp is not None:
                        await self._dispose(plugin, tmp)

    # ---- 磁盘直读（全新连接）----
    def _disk_query(self, plugin, sql: str, params: tuple = ()) -> list[dict]:
        conn = sqlite3.connect(
            f"file:{Path(plugin.data_dir) / 'memory.db'}?mode=ro", uri=True
        )
        conn.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in conn.execute(sql, params)]
        finally:
            conn.close()

    def _disk_chunks(self, plugin, doc_id):
        return self._disk_query(
            plugin,
            "select chunk_index, text, content_hash, chunk_uid, knowledge_status "
            "from setting_chunks where doc_id = ? order by chunk_index",
            (doc_id,),
        )

    def _disk_events(self, plugin, doc_id):
        return self._disk_query(
            plugin,
            "select chunk_index, old_chunk_uid, new_chunk_uid, from_status, to_status, "
            "evidence, actor, created_at from setting_knowledge_events "
            "where doc_id = ? order by id",
            (doc_id,),
        )

    def _disk_meta(self, plugin, doc_id):
        rows = self._disk_query(
            plugin,
            "select content_hash, chunk_count, vector_count, status, error "
            "from setting_index_meta where doc_id = ?",
            (doc_id,),
        )
        return rows[0] if rows else None

    def _disk_doc(self, plugin, doc_id):
        rows = self._disk_query(
            plugin,
            "select id, content_hash, kind, title, retrieval_enabled, is_active "
            "from documents where id = ?",
            (doc_id,),
        )
        return rows[0] if rows else None

    async def _indexed_doc(self, plugin, title, content, kind="setting"):
        """真实嵌入索引 → meta=indexed（有向量）。"""
        index = plugin.setting_index
        real = index.embedder
        doc = plugin.persona_store.create_import(title, content, kind=kind)
        report = await index.sync(doc_ids=[doc["id"]])
        self.assertEqual(report["failed"], 0)
        meta = self._disk_meta(plugin, doc["id"])
        self.assertEqual(meta["status"], "indexed")
        return doc, real

    async def _grant_known_secret(self, plugin, doc_id, needle):
        index = plugin.setting_index
        chunk = next(
            c for c in index.db.setting_chunks_for(doc_id) if needle in c["text"]
        )
        self.assertTrue(
            index.grant_chunk(
                doc_id, chunk["chunk_index"], knowledge="known", evidence="测试授权"
            )
        )
        return chunk

    async def _reindex_with_write_failure(self, plugin, doc_id):
        """强制重建并在写入阶段注入失败 → 真实 failed 路径。"""
        with patch.object(
            plugin.db,
            "replace_setting_chunks",
            side_effect=RuntimeError("v034 注入写失败"),
        ):
            return await plugin.setting_index.sync(doc_ids=[doc_id], force=True)


class FailedIndexExclusionTest(SafetyBase):
    """P0-1：failed 索引退出检索缓存与 System Prompt。"""

    async def test_a1_write_failure_marks_failed_and_blocks_retrieval_5x(self):
        async def once(plugin, repeat):
            index = plugin.setting_index
            doc, real = await self._indexed_doc(
                plugin, f"检索安全A1-{repeat}", CONTENT_A
            )
            secret = await self._grant_known_secret(plugin, doc["id"], SECRET)

            # 授权后先确认可检索（基线）
            base = await index.search(SECRET_QUERY)
            self.assertTrue(
                any(
                    i.doc_id == doc["id"] and i.knowledge == "known"
                    for i in base.items
                )
            )

            # 强制重建 + 写入阶段失败 → 真实 failed 路径
            report = await self._reindex_with_write_failure(plugin, doc["id"])
            self.assertEqual(report["failed"], 1)

            # 全新连接磁盘验证：meta=failed、旧片段保留（便于恢复排查）、
            # 权限状态未被破坏（secret 仍 known）
            meta = self._disk_meta(plugin, doc["id"])
            self.assertEqual(meta["status"], "failed")
            self.assertEqual(meta["chunk_count"], 3)
            chunks = self._disk_chunks(plugin, doc["id"])
            self.assertEqual(len(chunks), 3)
            self.assertEqual(chunks[1]["knowledge_status"], "known")
            self.assertEqual(chunks[1]["chunk_uid"], secret["chunk_uid"])

            # 检索：failed 文档的旧片段不得出现
            result = await index.search(SECRET_QUERY)
            self.assertFalse(
                [i for i in result.items if i.doc_id == doc["id"]],
                "failed 索引的旧片段不得参与检索",
            )
            # System Prompt：旧内容不得出现
            inj = await plugin.injector.build(
                query=SECRET_QUERY, umo=f"a1-{repeat}", persona_id="苏知晚"
            )
            self.assertNotIn(SECRET, inj.text)
            self.assertFalse(
                [
                    i
                    for i in inj.setting_items
                    if i.get("doc_id") == doc["id"] and i.get("injected")
                ]
            )
            # 授权审计完整保留
            events = self._disk_events(plugin, doc["id"])
            self.assertEqual(
                len([e for e in events if e["actor"] == "user" and e["to_status"] == "known"]),
                1,
            )

        await self._run_repeats(once)

    async def test_a2_embedding_failure_keeps_partial_semantics_5x(self):
        """EmbeddingError → partial（关键词降级可检索）为 v0.3.0 既定语义，
        本版保持不变；known 片段在 partial 下仍正常注入。
        注：内容不变 + 嵌入失败时旧向量全部复用 → indexed（同为降级安全态）；
        构造 partial 需内容变化产生新片段且嵌入失败。"""

        async def once(plugin, repeat):
            index = plugin.setting_index
            doc, real = await self._indexed_doc(
                plugin, f"检索安全A2-{repeat}", CONTENT_A
            )
            await self._grant_known_secret(plugin, doc["id"], SECRET)

            # 内容更新产生新片段 + 嵌入失败 → 新片段无向量、旧片段复用 → partial
            plugin.persona_store.save_document(
                doc["id"],
                CONTENT_A + "\n\n## 追加\n\n新增段落：周末上午苏知晚会整理花园。\n",
                note=f"A2 第{repeat}轮 内容更新",
            )
            index.embedder = FailingEmbedder()
            report = await index.sync(doc_ids=[doc["id"]], force=True)
            self.assertEqual(report["failed"], 0)
            meta = self._disk_meta(plugin, doc["id"])
            self.assertEqual(meta["status"], "partial", "嵌入失败 + 新片段 → partial（既定降级语义）")

            result = await index.search("晚上几点必须回家")
            self.assertTrue(
                any(i.doc_id == doc["id"] for i in result.items),
                "partial 允许关键词降级检索，不得丢失有效片段",
            )
            inj = await plugin.injector.build(
                query=SECRET_QUERY, umo=f"a2-{repeat}", persona_id="苏知晚"
            )
            self.assertIn(SECRET, inj.text, "partial 下已授权 known 片段仍正常注入")

        await self._run_repeats(once)

    async def test_b_failed_survives_restart_and_keyword_fallback_5x(self):
        async def once(plugin, repeat):
            index = plugin.setting_index
            doc, real = await self._indexed_doc(
                plugin, f"检索安全B-{repeat}", CONTENT_A
            )
            await self._grant_known_secret(plugin, doc["id"], SECRET)
            report = await self._reindex_with_write_failure(plugin, doc["id"])
            self.assertEqual(report["failed"], 1)
            data_dir = str(plugin.data_dir)  # 重启必须复用同一数据目录

            # 重启：同一数据目录上的全新插件实例（缓存冷启动）
            await plugin.terminate()
            os.environ["SUZHIWAN_DATA_DIR"] = data_dir
            plugin2 = SuzhiwanMemoryPlugin(
                FakeContext(), {"owner_ids": "0", "extraction_max_per_hour": 0}
            )
            try:
                await plugin2.initialize()
                if plugin2._setting_task is not None:
                    await plugin2._setting_task
                meta2 = self._disk_meta(plugin2, doc["id"])
                self.assertIsNotNone(meta2)
                self.assertEqual(meta2["status"], "failed", "重启后 failed 不得被跳过逻辑洗白")

                # 缓存重建（新实例 _ensure_cache）+ 关键词降级（FailingEmbedder）
                plugin2.setting_index.embedder = FailingEmbedder()
                result = await plugin2.setting_index.search(SECRET_QUERY)
                self.assertFalse(
                    [i for i in result.items if i.doc_id == doc["id"]],
                    "重启 + 关键词降级不得绕过 failed 状态",
                )
                inj = await plugin2.injector.build(
                    query=SECRET_QUERY, umo=f"b-{repeat}", persona_id="苏知晚"
                )
                self.assertNotIn(SECRET, inj.text)
            finally:
                await plugin2.terminate()
                os.environ["SUZHIWAN_DATA_DIR"] = data_dir

        await self._run_repeats(once)

    async def test_c_reindex_success_restores_retrieval_5x(self):
        async def once(plugin, repeat):
            index = plugin.setting_index
            doc, real = await self._indexed_doc(
                plugin, f"检索安全C-{repeat}", CONTENT_A
            )
            secret = await self._grant_known_secret(plugin, doc["id"], SECRET)
            report_fail = await self._reindex_with_write_failure(plugin, doc["id"])
            self.assertEqual(report_fail["failed"], 1)
            self.assertEqual(self._disk_meta(plugin, doc["id"])["status"], "failed")

            # 重新索引成功 → 恢复检索；原有权限经内容哈希继承保持 known
            index.embedder = real
            report = await index.sync(doc_ids=[doc["id"]], force=True)
            self.assertEqual(report["failed"], 0)
            meta = self._disk_meta(plugin, doc["id"])
            self.assertEqual(meta["status"], "indexed")
            chunks = self._disk_chunks(plugin, doc["id"])
            self.assertEqual(chunks[1]["knowledge_status"], "known")
            self.assertEqual(chunks[1]["chunk_uid"], secret["chunk_uid"])

            result = await index.search(SECRET_QUERY)
            self.assertTrue(
                any(
                    i.doc_id == doc["id"] and i.knowledge == "known"
                    for i in result.items
                ),
                "重新索引成功后必须恢复检索",
            )
            inj = await plugin.injector.build(
                query=SECRET_QUERY, umo=f"c-{repeat}", persona_id="苏知晚"
            )
            self.assertIn(SECRET, inj.text)
            # 无未经授权的 known：system 审计为零，授权审计仍 1 条
            events = self._disk_events(plugin, doc["id"])
            self.assertFalse([e for e in events if e["actor"] == "system"])
            self.assertEqual(
                len([e for e in events if e["actor"] == "user" and e["to_status"] == "known"]),
                1,
            )

        await self._run_repeats(once)


class RetrievalRaceTest(SafetyBase):
    """P0-2：授权收回与异步检索竞态（门控 query embedding，×5）。"""

    async def _start_gated_search(self, plugin, real, query, umo):
        gate = GateEmbedder(real)
        plugin.setting_index.embedder = gate
        task = asyncio.create_task(plugin.setting_index.search(query))
        await asyncio.wait_for(gate.entered.wait(), timeout=30)
        return gate, task

    async def test_d1_grant_chunk_revoke_during_search_5x(self):
        async def once(plugin, repeat):
            index = plugin.setting_index
            doc, real = await self._indexed_doc(
                plugin, f"竞态D1-{repeat}", CONTENT_A
            )
            secret = await self._grant_known_secret(plugin, doc["id"], SECRET)

            gate, task = await self._start_gated_search(
                plugin, real, SECRET_QUERY, f"d1-{repeat}"
            )
            # 挂起期间：真实收回（known → gated），提交 + 审计
            ok = index.grant_chunk(
                doc["id"],
                secret["chunk_index"],
                knowledge="gated",
                evidence=f"D1 第{repeat}轮 挂起期间收回",
            )
            self.assertTrue(ok)
            mid = self._disk_chunks(plugin, doc["id"])
            self.assertEqual(mid[secret["chunk_index"]]["knowledge_status"], "gated")
            self.assertTrue(
                any(
                    e["from_status"] == "known"
                    and e["to_status"] == "gated"
                    and e["actor"] == "user"
                    for e in self._disk_events(plugin, doc["id"])
                ),
                "收回审计必须在旧检索恢复前已提交",
            )

            gate.open()
            result = await asyncio.wait_for(task, timeout=120)

            # 旧 search 不得返回 known 结果：重读缓存后该片段只能是 gated
            doc_items = [i for i in result.items if i.doc_id == doc["id"]]
            self.assertFalse(
                [i for i in doc_items if i.knowledge == "known"],
                "收回提交后旧检索不得返回 known 权限快照",
            )
            secret_items = [i for i in doc_items if SECRET in i.text]
            self.assertTrue(all(i.knowledge == "gated" for i in secret_items))
            # Injector：被收回的秘密不得进入 System Prompt
            inj = await plugin.injector.build(
                query=SECRET_QUERY, umo=f"d1-{repeat}", persona_id="苏知晚"
            )
            self.assertNotIn(SECRET, inj.text)
            # 磁盘最终状态
            final = self._disk_chunks(plugin, doc["id"])
            self.assertEqual(final[secret["chunk_index"]]["knowledge_status"], "gated")

        await self._run_repeats(once)

    async def test_d2_grant_document_revoke_during_search_5x(self):
        async def once(plugin, repeat):
            index = plugin.setting_index
            doc, real = await self._indexed_doc(
                plugin, f"竞态D2-{repeat}", CONTENT_A
            )
            await self._grant_known_secret(plugin, doc["id"], SECRET)

            gate, task = await self._start_gated_search(
                plugin, real, SECRET_QUERY, f"d2-{repeat}"
            )
            result_grant = index.grant_document(
                doc["id"], knowledge="gated", evidence=f"D2 第{repeat}轮 整篇收回"
            )
            self.assertGreaterEqual(result_grant["changed"], 1)
            mid = self._disk_chunks(plugin, doc["id"])
            self.assertTrue(all(c["knowledge_status"] == "gated" for c in mid))

            gate.open()
            result = await asyncio.wait_for(task, timeout=120)
            doc_items = [i for i in result.items if i.doc_id == doc["id"]]
            self.assertFalse([i for i in doc_items if i.knowledge == "known"])
            inj = await plugin.injector.build(
                query=SECRET_QUERY, umo=f"d2-{repeat}", persona_id="苏知晚"
            )
            self.assertNotIn(SECRET, inj.text)
            final = self._disk_chunks(plugin, doc["id"])
            self.assertTrue(all(c["knowledge_status"] == "gated" for c in final))
            self.assertTrue(
                any(
                    e["to_status"] == "gated" and e["actor"] == "user"
                    for e in self._disk_events(plugin, doc["id"])
                )
            )

        await self._run_repeats(once)

    async def test_d3_retrieval_enabled_off_during_search_5x(self):
        async def once(plugin, repeat):
            index = plugin.setting_index
            doc, real = await self._indexed_doc(
                plugin, f"竞态D3-{repeat}", CONTENT_A
            )
            await self._grant_known_secret(plugin, doc["id"], SECRET)

            gate, task = await self._start_gated_search(
                plugin, real, SECRET_QUERY, f"d3-{repeat}"
            )
            index.set_document_policy(doc["id"], retrieval_enabled=0)
            mid_doc = self._disk_doc(plugin, doc["id"])
            self.assertEqual(mid_doc["retrieval_enabled"], 0)

            gate.open()
            result = await asyncio.wait_for(task, timeout=120)
            # 重读后该文档被排除：条目为空或 reason 明确为关闭后空索引
            doc_items = [i for i in result.items if i.doc_id == doc["id"]]
            self.assertFalse(doc_items, "retrieval_enabled 关闭后不得返回该文档内容")
            self.assertIn(
                result.reason,
                ("empty_index_after_revoke", "empty_index"),
            )
            inj = await plugin.injector.build(
                query=SECRET_QUERY, umo=f"d3-{repeat}", persona_id="苏知晚"
            )
            self.assertNotIn(SECRET, inj.text)
            self.assertEqual(self._disk_doc(plugin, doc["id"])["retrieval_enabled"], 0)

        await self._run_repeats(once)

    async def test_d4_indexed_to_failed_during_search_5x(self):
        async def once(plugin, repeat):
            index = plugin.setting_index
            doc, real = await self._indexed_doc(
                plugin, f"竞态D4-{repeat}", CONTENT_A
            )
            await self._grant_known_secret(plugin, doc["id"], SECRET)

            gate, task = await self._start_gated_search(
                plugin, real, SECRET_QUERY, f"d4-{repeat}"
            )
            # 挂起期间：索引状态 indexed → failed（真实产品失败标记路径）
            marked = index._mark_index_failed(
                doc["id"],
                plugin.db.get_document(doc["id"]),
                f"D4 第{repeat}轮 索引失败标记",
            )
            self.assertTrue(marked)
            self.assertEqual(self._disk_meta(plugin, doc["id"])["status"], "failed")

            gate.open()
            result = await asyncio.wait_for(task, timeout=120)
            doc_items = [i for i in result.items if i.doc_id == doc["id"]]
            self.assertFalse(doc_items, "indexed→failed 后挂起检索不得返回旧片段")
            self.assertIn(result.reason, ("empty_index_after_revoke", "empty_index"))
            inj = await plugin.injector.build(
                query=SECRET_QUERY, umo=f"d4-{repeat}", persona_id="苏知晚"
            )
            self.assertNotIn(SECRET, inj.text)
            # DB：meta failed、旧片段保留（known 状态未变，供恢复排查）
            self.assertEqual(self._disk_meta(plugin, doc["id"])["status"], "failed")
            chunks = self._disk_chunks(plugin, doc["id"])
            self.assertEqual(chunks[1]["knowledge_status"], "known")

        await self._run_repeats(once)


class MetaRaceTest(SafetyBase):
    """P1：_mark_index_failed 并发覆盖保护（×5）。"""

    async def test_h_stale_failure_never_overwrites_newer_success_5x(self):
        async def once(plugin, repeat):
            index = plugin.setting_index
            doc, real = await self._indexed_doc(
                plugin, f"元数据H-{repeat}", CONTENT_E_V1
            )
            old_snapshot = plugin.db.get_document(doc["id"])
            self.assertEqual(old_snapshot["content_hash"], content_hash(CONTENT_E_V1))

            # 并发任务：新内容成功索引（indexed，hash=v2，counts=2）
            plugin.persona_store.save_document(
                doc["id"], CONTENT_E_V2, note=f"H 第{repeat}轮 更新内容"
            )
            report = await index.sync(doc_ids=[doc["id"]], force=True)
            self.assertEqual(report["failed"], 0)
            meta = self._disk_meta(plugin, doc["id"])
            self.assertEqual(meta["status"], "indexed")
            self.assertEqual(meta["content_hash"], content_hash(CONTENT_E_V2))
            self.assertEqual(meta["chunk_count"], 2)

            # 旧版本失败任务继续执行：不得覆盖新成功索引
            marked = index._mark_index_failed(
                doc["id"], old_snapshot, f"H 第{repeat}轮 旧任务失败"
            )
            self.assertFalse(marked, "旧版本失败标记不得覆盖新成功索引")
            meta_after = self._disk_meta(plugin, doc["id"])
            self.assertEqual(meta_after["status"], "indexed")
            self.assertEqual(meta_after["content_hash"], content_hash(CONTENT_E_V2))
            self.assertEqual(meta_after["chunk_count"], 2)
            self.assertEqual(meta_after["vector_count"], meta["vector_count"])
            # 检索仍指向新内容索引
            result = await index.search("晚上几点必须回家")
            self.assertTrue(any("版本二内容" in i.text for i in result.items))
            self.assertFalse(any("版本一内容" in i.text for i in result.items))

        await self._run_repeats(once)

    async def test_i_same_version_failure_preserves_counts_and_audit_5x(self):
        async def once(plugin, repeat):
            index = plugin.setting_index
            doc, real = await self._indexed_doc(
                plugin, f"元数据I-{repeat}", CONTENT_C
            )
            before_meta = self._disk_meta(plugin, doc["id"])
            before_events = self._disk_events(plugin, doc["id"])
            self.assertEqual(before_meta["status"], "indexed")
            self.assertEqual(before_meta["chunk_count"], 3)

            # 同版本重建失败（真实写失败注入）→ 标记 failed 但保留旧计数
            report = await self._reindex_with_write_failure(plugin, doc["id"])
            self.assertEqual(report["failed"], 1)
            meta = self._disk_meta(plugin, doc["id"])
            self.assertEqual(meta["status"], "failed")
            self.assertEqual(meta["chunk_count"], before_meta["chunk_count"])
            self.assertEqual(meta["vector_count"], before_meta["vector_count"])
            self.assertEqual(meta["content_hash"], before_meta["content_hash"])
            # 审计完整：未删除任何既有记录
            self.assertEqual(self._disk_events(plugin, doc["id"]), before_events)
            # 片段与权限保留（known 若有则不变）
            chunks = self._disk_chunks(plugin, doc["id"])
            self.assertEqual(len(chunks), 3)
            # P0-1：failed 后旧片段退出检索
            result = await index.search("书房的窗帘是什么颜色")
            self.assertFalse([i for i in result.items if i.doc_id == doc["id"]])

        await self._run_repeats(once)


if __name__ == "__main__":
    unittest.main()

"""v0.3.5 缓存构建并发安全测试（任务书 §四 A–D，各重复 5 次）。

方法学（任务书强制项）：
- **真实线程**：`_ensure_cache()` 在独立 `threading.Thread` 中执行；
  暂停/恢复用 `threading.Event`（不是 asyncio.Event），真实模拟跨线程
  授权变更与缓存构建的并发；
- **真实 SQLite**：每轮独立临时数据目录（独立 memory.db）；授权/收回/
  文档检索开关全部调用真实产品代码并真实提交；
- 暂停点位于 `db.all_setting_chunks()`（构建的最后一次数据库读取）返回之后，
  即「旧数据已读入、尚未提交缓存」的竞态窗口；此时主线程执行真实变更；
- 验证使用**全新 sqlite3 连接**直读磁盘（权限/索引状态/片段数），
  并执行**真实检索 + Injector 注入**验证 System Prompt 内容；
- A/B/C/D 各重复 5 次（subTest），每次独立数据库与独立文档。
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from astrbot_plugin_mama_memory.core.embedding import EmbeddingError
from astrbot_plugin_mama_memory.main import SuzhiwanMemoryPlugin

SECRET = "幼儿园汇演"
SECRET_TEXT = "伽伽七岁时在幼儿园汇演上被老师当众批评，这件事她从未告诉苏知晚。"
SECRET_QUERY = "你小时候在幼儿园汇演上发生过什么"

CONTENT = (
    "# 缓存并发对抗\n\n## 日常\n\n苏知晚每天早上六点半起床，先给伽伽煮一碗小米粥。\n\n"
    "## 秘密\n\n" + SECRET_TEXT + "\n\n"
    "## 习惯\n\n伽伽在人多的时候会下意识攥紧衣角。\n"
)
CONTENT_PARTIAL = CONTENT + "\n\n## 追加\n\n新增段落：周末上午苏知晚会整理花园。\n"


class FailingEmbedder:
    """产品真实降级路径：EmbeddingError → 新片段无向量（partial）。"""

    async def embed(self, texts, *args, **kwargs):
        raise EmbeddingError("测试引导：嵌入服务不可用", code="test_unavailable")


class FakeContext:
    def register_web_api(self, *args, **kwargs):
        return None

    async def get_using_provider_async(self, *args, **kwargs):
        return None


class CacheBase(unittest.IsolatedAsyncioTestCase):
    REPEATS = 5

    async def _make_plugin(self):
        tmp = tempfile.TemporaryDirectory(prefix="szw_v035_cache_")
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
    def _disk(self, plugin, sql: str, params: tuple = ()) -> list[dict]:
        conn = sqlite3.connect(
            f"file:{Path(plugin.data_dir) / 'memory.db'}?mode=ro", uri=True
        )
        conn.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in conn.execute(sql, params)]
        finally:
            conn.close()

    def _disk_chunks(self, plugin, doc_id):
        return self._disk(
            plugin,
            "select chunk_index, text, chunk_uid, knowledge_status from setting_chunks "
            "where doc_id = ? order by chunk_index",
            (doc_id,),
        )

    def _disk_meta_status(self, plugin, doc_id):
        rows = self._disk(
            plugin,
            "select status from setting_index_meta where doc_id = ?",
            (doc_id,),
        )
        return rows[0]["status"] if rows else None

    def _disk_retrieval_enabled(self, plugin, doc_id):
        rows = self._disk(
            plugin, "select retrieval_enabled from documents where id = ?", (doc_id,)
        )
        return rows[0]["retrieval_enabled"] if rows else None

    # ---- 真实索引 ----
    async def _indexed(self, plugin, title, content, kind="setting"):
        index = plugin.setting_index
        doc = plugin.persona_store.create_import(title, content, kind=kind)
        report = await index.sync(doc_ids=[doc["id"]])
        self.assertEqual(report["failed"], 0)
        self.assertEqual(self._disk_meta_status(plugin, doc["id"]), "indexed")
        return doc

    async def _grant_known(self, plugin, doc_id, needle=SECRET):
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

    async def _assert_no_leak(self, plugin, doc_id, umo, expect_known=False):
        """真实检索 + 注入链路验证（不只查内存字段）。"""
        index = plugin.setting_index
        result = await index.search(SECRET_QUERY)
        doc_items = [i for i in result.items if i.doc_id == doc_id]
        secret_items = [i for i in doc_items if SECRET in i.text]
        if expect_known:
            self.assertTrue(
                any(i.knowledge == "known" for i in secret_items),
                "正常缓存下已授权 known 片段必须可检索",
            )
        else:
            self.assertFalse(
                [i for i in secret_items if i.knowledge == "known"],
                "不得返回已撤销权限的 known 快照",
            )
        inj = await plugin.injector.build(
            query=SECRET_QUERY, umo=umo, persona_id="苏知晚"
        )
        if expect_known:
            self.assertIn(SECRET, inj.text)
        else:
            self.assertNotIn(SECRET, inj.text, "System Prompt 不得泄漏已撤销秘密")
        return result

    # ---- 线程 + 事件：暂停构建、执行变更、恢复 ----
    def _run_paused_build(self, plugin, on_paused, block_calls=None):
        """在后台线程执行 _ensure_cache()，在 all_setting_chunks 返回后暂停。"""
        index = plugin.setting_index
        original = plugin.db.all_setting_chunks
        paused = threading.Event()
        resume = threading.Event()
        state = {"calls": 0}
        limit = block_calls if block_calls is not None else 1

        def blocking_all_chunks():
            rows = original()
            state["calls"] += 1
            if state["calls"] <= limit:
                paused.set()
                resume.wait(timeout=60)
            return rows

        plugin.db.all_setting_chunks = blocking_all_chunks
        out = {}

        def worker():
            try:
                out["ok"] = index._ensure_cache()
            except BaseException as exc:  # noqa: BLE001
                out["error"] = exc
            finally:
                plugin.db.all_setting_chunks = original

        thread = threading.Thread(target=worker, name="szw-cache-build", daemon=True)
        thread.start()
        self.assertTrue(paused.wait(timeout=60), "缓存构建未到达暂停点")
        on_paused()
        resume.set()
        thread.join(timeout=120)
        self.assertFalse(thread.is_alive(), "缓存构建线程未结束")
        self.assertNotIn("error", out, f"缓存构建抛出异常：{out.get('error')!r}")
        return out.get("ok"), state["calls"]


class CacheBuildRevokeTest(CacheBase):
    """测试 A：构建期间收回授权（known → gated）。"""

    async def test_a_revoke_during_cache_build_5x(self):
        async def once(plugin, repeat):
            index = plugin.setting_index
            doc = await self._indexed(plugin, f"缓存A-{repeat}", CONTENT)
            chunk = await self._grant_known(plugin, doc["id"])

            def revoke():
                # 真实授权收回（提交 + 审计 + invalidate）
                ok = index.grant_chunk(
                    doc["id"],
                    chunk["chunk_index"],
                    knowledge="gated",
                    evidence=f"缓存A 第{repeat}轮 构建期间收回",
                )
                self.assertTrue(ok)
                # 全新连接确认已提交
                disk = self._disk_chunks(plugin, doc["id"])
                self.assertEqual(disk[chunk["chunk_index"]]["knowledge_status"], "gated")

            ok, calls = self._run_paused_build(plugin, revoke)

            self.assertTrue(ok, "版本变化后应重读并成功构建一致缓存")
            self.assertGreaterEqual(calls, 2, "构建期间发生变更必须触发重读")
            # 缓存与新版本一致：旧权限不能被标记为新版本
            self.assertEqual(index._cache_version, index.version)
            cached = [
                e
                for e in index._entries
                if e["chunk"]["doc_id"] == doc["id"]
                and SECRET in e["chunk"]["text"]
            ]
            self.assertTrue(cached, "重读后该片段仍应存在于缓存（状态为 gated）")
            self.assertTrue(
                all(e["chunk"]["knowledge_status"] == "gated" for e in cached),
                "缓存中不得残留构建前的 known 权限",
            )
            await self._assert_no_leak(plugin, doc["id"], f"a-{repeat}")
            # 磁盘最终状态 + 审计
            disk = self._disk_chunks(plugin, doc["id"])
            self.assertEqual(disk[chunk["chunk_index"]]["knowledge_status"], "gated")
            events = self._disk(
                plugin,
                "select from_status, to_status, actor from setting_knowledge_events "
                "where doc_id = ? order by id",
                (doc["id"],),
            )
            self.assertTrue(
                any(
                    e["from_status"] == "known"
                    and e["to_status"] == "gated"
                    and e["actor"] == "user"
                    for e in events
                )
            )

        await self._run_repeats(once)


class CacheBuildDisableRetrievalTest(CacheBase):
    """测试 B：构建期间关闭文档检索。"""

    async def test_b_disable_retrieval_during_cache_build_5x(self):
        async def once(plugin, repeat):
            index = plugin.setting_index
            doc = await self._indexed(plugin, f"缓存B-{repeat}", CONTENT)
            await self._grant_known(plugin, doc["id"])

            def disable():
                index.set_document_policy(doc["id"], retrieval_enabled=0)
                self.assertEqual(
                    self._disk_retrieval_enabled(plugin, doc["id"]), 0
                )

            ok, calls = self._run_paused_build(plugin, disable)
            self.assertTrue(ok)
            self.assertGreaterEqual(calls, 2)
            self.assertEqual(index._cache_version, index.version)
            # 该文档不进入有效缓存
            self.assertFalse(
                [e for e in index._entries if e["chunk"]["doc_id"] == doc["id"]],
                "retrieval_enabled=0 的文档不得进入检索缓存",
            )
            result = await index.search(SECRET_QUERY)
            self.assertFalse([i for i in result.items if i.doc_id == doc["id"]])
            self.assertIn(result.reason, ("empty_index", "empty_index_after_revoke"))
            inj = await plugin.injector.build(
                query=SECRET_QUERY, umo=f"b-{repeat}", persona_id="苏知晚"
            )
            self.assertNotIn(SECRET, inj.text)

        await self._run_repeats(once)


class CacheBuildDoubleChangeTest(CacheBase):
    """测试 C：构建期间连续两次版本变化。"""

    async def test_c_two_changes_retry_then_consistent_5x(self):
        """C1：暂停期间发生两次变更 → 重读后接受「最新一致快照」，不无限重试。"""

        async def once(plugin, repeat):
            index = plugin.setting_index
            doc = await self._indexed(plugin, f"缓存C1-{repeat}", CONTENT)
            chunk = await self._grant_known(plugin, doc["id"])

            def two_changes():
                index.grant_chunk(
                    doc["id"],
                    chunk["chunk_index"],
                    knowledge="gated",
                    evidence=f"C1 第{repeat}轮 变更一",
                )
                index.set_document_policy(doc["id"], retrieval_enabled=0)
                self.assertEqual(
                    self._disk_retrieval_enabled(plugin, doc["id"]), 0
                )

            ok, calls = self._run_paused_build(plugin, two_changes)
            self.assertTrue(ok, "两次变更后应重读并接受最新一致快照")
            self.assertLessEqual(
                calls, index.MAX_CACHE_BUILD_RETRIES, "重试必须有界"
            )
            self.assertEqual(index._cache_version, index.version)
            self.assertFalse(
                [e for e in index._entries if e["chunk"]["doc_id"] == doc["id"]],
                "最终缓存必须是变更后的状态（检索已关闭）",
            )
            inj = await plugin.injector.build(
                query=SECRET_QUERY, umo=f"c1-{repeat}", persona_id="苏知晚"
            )
            self.assertNotIn(SECRET, inj.text)

        await self._run_repeats(once)

    async def test_c2_persistent_changes_fail_closed_5x(self):
        """C2：每次构建都被并发变更打断 → 超过上限后 fail-closed，绝不接受旧快照。"""

        async def once(plugin, repeat):
            index = plugin.setting_index
            doc = await self._indexed(plugin, f"缓存C2-{repeat}", CONTENT)
            await self._grant_known(plugin, doc["id"])
            original = plugin.db.all_setting_chunks
            state = {"calls": 0}

            def churn_all_chunks():
                # 每次重读都发生一次真实版本变化（模拟持续并发授权）
                state["calls"] += 1
                index.version += 1  # 模拟并发 invalidate 的版本递增
                index._cache_version = -1
                return original()

            plugin.db.all_setting_chunks = churn_all_chunks
            try:
                ok = await asyncio.to_thread(index._ensure_cache)
                calls_after_build = state["calls"]

                self.assertFalse(ok, "持续变更超过上限必须 fail-closed")
                self.assertEqual(
                    calls_after_build,
                    index.MAX_CACHE_BUILD_RETRIES,
                    "重试次数必须有界",
                )
                # 不得发布任何缓存
                self.assertEqual(index._entries, [])
                self.assertEqual(index._cache_version, -1)
                # 检索安全中止（持续并发变更下不得接受旧快照）
                result = await index.search(SECRET_QUERY)
                self.assertEqual(result.status, "unavailable")
                self.assertIn("stale_cache_build", result.reason)
                self.assertEqual(result.items, [])
                inj = await plugin.injector.build(
                    query=SECRET_QUERY, umo=f"c2-{repeat}", persona_id="苏知晚"
                )
                self.assertNotIn(SECRET, inj.text)
            finally:
                plugin.db.all_setting_chunks = original

        await self._run_repeats(once)


class CacheBuildNormalTest(CacheBase):
    """测试 D：无并发变更时正常构建（索引状态门控与检索行为无回归）。"""

    async def test_d_normal_build_gating_and_retrieval_5x(self):
        async def once(plugin, repeat):
            index = plugin.setting_index
            real_embedder = index.embedder  # 保留真实嵌入器，后续检索需还原

            # indexed 文档 + known 片段（真实嵌入）
            doc_indexed = await self._indexed(plugin, f"缓存D-indexed-{repeat}", CONTENT)
            await self._grant_known(plugin, doc_indexed["id"])

            # failed 文档（先真实索引成功，再用真实失败标记转 failed）
            doc_failed = await self._indexed(plugin, f"缓存D-failed-{repeat}", CONTENT)
            index._mark_index_failed(
                doc_failed["id"],
                plugin.db.get_document(doc_failed["id"]),
                "D 轮 失败标记",
            )
            self.assertEqual(self._disk_meta_status(plugin, doc_failed["id"]), "failed")

            # partial 文档（内容变化 + 嵌入失败 → 新片段无向量）
            index.embedder = FailingEmbedder()
            doc_partial = plugin.persona_store.create_import(
                f"缓存D-partial-{repeat}", CONTENT_PARTIAL, kind="setting"
            )
            await index.sync(doc_ids=[doc_partial["id"]])
            self.assertEqual(self._disk_meta_status(plugin, doc_partial["id"]), "partial")
            index.embedder = real_embedder  # 还原真实嵌入，保证检索走正常评分路径

            # pending 文档（无向量、meta 状态 pending）
            doc_pending = plugin.persona_store.create_import(
                f"缓存D-pending-{repeat}", CONTENT, kind="setting"
            )
            plugin.db.upsert_setting_meta(
                doc_pending["id"],
                content_hash=plugin.db.get_document(doc_pending["id"])["content_hash"],
                chunk_count=0,
                vector_count=0,
                dim=None,
                status="pending",
            )
            # 无 meta 的遗留片段
            doc_nometa = plugin.persona_store.create_import(
                f"缓存D-nometa-{repeat}", CONTENT, kind="setting"
            )
            index.db.replace_setting_chunks(
                doc_nometa["id"],
                [
                    {
                        "doc_kind": "setting",
                        "doc_title": "缓存D-nometa",
                        "chunk_index": 0,
                        "heading": "",
                        "text": SECRET_TEXT,
                        "content_hash": "deadbeef" * 5,
                        "chunk_uid": "nometa0000000001",
                        "vector": None,
                        "dim": None,
                        "char_count": len(SECRET_TEXT),
                        "knowledge_status": "known",
                        "observable_cues": None,
                        "event_status": None,
                        "trigger_text": None,
                    }
                ],
            )

            index.invalidate()
            ok, calls = self._run_paused_build(plugin, lambda: None)
            self.assertTrue(ok)
            self.assertEqual(calls, 1, "无并发变更时只构建一次")
            self.assertEqual(index._cache_version, index.version)

            cached_docs = {e["chunk"]["doc_id"] for e in index._entries}
            self.assertIn(doc_indexed["id"], cached_docs, "indexed 必须进入缓存")
            self.assertIn(doc_partial["id"], cached_docs, "partial 必须允许关键词降级检索")
            self.assertNotIn(doc_failed["id"], cached_docs, "failed 不得进入缓存")
            self.assertNotIn(doc_pending["id"], cached_docs, "pending 不得进入缓存")
            self.assertNotIn(doc_nometa["id"], cached_docs, "无 meta 的遗留片段不得进入缓存")

            # 原有检索行为无回归：known 注入、gated 不注入
            await self._assert_no_leak(
                plugin, doc_indexed["id"], f"d-{repeat}", expect_known=True
            )

        await self._run_repeats(once)


if __name__ == "__main__":
    unittest.main()

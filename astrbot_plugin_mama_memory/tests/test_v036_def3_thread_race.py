"""v0.3.6 DEF-3 专项测试：search() 入口版本记录窗口竞态。

方法学：
- **真实线程交错**：授权收回 `invalidate()` 由独立 `threading.Thread` 执行；
- **真实产品路径**：每次都调用真正的 `SettingIndex.search()`，并进一步调用
  `Injector.build()` 检查最终 System Prompt；
- **不跳过竞态窗口**：`_acquire_cache()`（v0.3.5 对应位置是 `_ensure_cache()`）
  用实例级包装注入真实收回动作 —— 这是**在原窗口内制造并发**，而不是绕过它；
  被测代码必须自己发现版本/代际变化并作废旧快照；
- 另外覆盖：挂起期间收回、多线程并发构建、持久化代际连续变化导致重试耗尽。
"""

from __future__ import annotations

import asyncio
import threading
import unittest

from _v036_common import (  # noqa: E402
    CONTENT,
    NORMAL,
    NORMAL_QUERY,
    SECRET,
    SECRET_QUERY,
    V036Base,
)

from astrbot_plugin_mama_memory.core.db import Database  # noqa: E402


class GatedEmbedder:
    """真实嵌入器外包一层「放行闸门」，用于把检索挂起在 await embedding。"""

    def __init__(self, inner, reached: threading.Event, gate: threading.Event) -> None:
        self.inner = inner
        self.reached = reached
        self.gate = gate

    async def embed(self, texts, *args, **kwargs):
        self.reached.set()
        while not self.gate.is_set():
            await asyncio.sleep(0.005)
        return await self.inner.embed(texts, *args, **kwargs)


class ThreadRaceTest(V036Base):
    PREFIX = "szw_v036_def3_"

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.doc = await self.import_indexed("DEF-3｜线程交错档案", CONTENT)
        self.secret_chunk = self.chunk_of(self.doc["id"], SECRET)
        self.normal_chunk = self.chunk_of(self.doc["id"], NORMAL)
        self.assertTrue(
            self.grant(self.doc["id"], self.secret_chunk["chunk_index"], "known", "DEF-3 授权")
        )
        self.assertTrue(
            self.grant(
                self.doc["id"], self.normal_chunk["chunk_index"], "known", "DEF-3 授权普通"
            )
        )
        # 构建「旧 known 缓存」：此时秘密合法可注入。
        pre = await self.index.search(SECRET_QUERY)
        self.assertIn(pre.status, ("ok", "degraded"))
        self.assertTrue([i for i in pre.items if SECRET in i.text and i.knowledge == "known"])
        self.assertIn(SECRET, await self.inject(SECRET_QUERY, "def3-pre"))

    def revoke_in_thread(self) -> None:
        """在**独立线程**里执行真实授权收回（提交 + 审计 + invalidate）。"""
        box: dict[str, object] = {}

        def work() -> None:
            try:
                box["ok"] = self.grant(
                    self.doc["id"],
                    self.secret_chunk["chunk_index"],
                    "gated",
                    "DEF-3 线程内收回",
                )
            except BaseException as exc:  # noqa: BLE001
                box["error"] = exc

        thread = threading.Thread(target=work, name="szw-def3-revoke", daemon=True)
        thread.start()
        thread.join(timeout=60)
        self.assertFalse(thread.is_alive(), "收回线程未结束")
        self.assertNotIn("error", box, f"收回线程抛错：{box.get('error')!r}")
        self.assertTrue(box.get("ok"), "收回动作未生效")
        self.assertEqual(
            self.disk_chunk(self.doc["id"], self.secret_chunk["chunk_index"])[
                "knowledge_status"
            ],
            "gated",
        )

    async def _assert_no_leak(self, result, umo: str) -> None:
        leaked = [i for i in result.items if SECRET in i.text and i.knowledge == "known"]
        self.assertFalse(leaked, "不得返回已撤销权限的 known 旧快照")
        if result.status == "unavailable":
            self.assertEqual(result.items, [])
        prompt = await self.inject(SECRET_QUERY, umo)
        self.assertNotIn(SECRET, prompt, "System Prompt 不得泄漏已撤销秘密")

    async def test_a_invalidate_inside_snapshot_window(self):
        """在「缓存快照已取得、评分尚未开始」的窗口内收回授权。

        v0.3.5 的对应窗口位于 `_ensure_cache()` 返回与 `version_at_start = self.version`
        之间：旧 `_entries` 会与**新的** version 配对，返回前校验因此失效。
        v0.3.6 的 `_acquire_cache()` 在锁内一次性返回 (version, generation, entries)，
        快照与版本严格配对，窗口内的 invalidate 必然被发现。
        """
        index = self.index
        original = index._acquire_cache
        state = {"fired": False, "version_before": index.version}

        def wrapper():
            cache = original()
            if not state["fired"]:
                state["fired"] = True
                self.revoke_in_thread()
            return cache

        index._acquire_cache = wrapper
        try:
            result = await index.search(SECRET_QUERY)
        finally:
            del index._acquire_cache

        self.assertTrue(state["fired"], "测试未真正注入窗口内收回动作")
        self.assertGreater(index.version, state["version_before"], "invalidate 未生效")
        await self._assert_no_leak(result, "def3-a")
        # 缓存状态自洽：不存在「旧 entries 配新版本」
        self.assertEqual(index._cache_version, index.version)

        # 下一轮检索正常，且正常授权内容仍可注入
        again = await index.search(SECRET_QUERY)
        self.assertIn(again.status, ("ok", "degraded"))
        self.assertFalse([i for i in again.items if SECRET in i.text and i.knowledge == "known"])
        normal = await index.search(NORMAL_QUERY)
        self.assertTrue(
            [i for i in normal.items if i.doc_id == self.doc["id"] and NORMAL in i.text]
        )
        self.assertIn(NORMAL, await self.inject(NORMAL_QUERY, "def3-a-normal"))

    async def test_b_invalidate_during_embedding_await(self):
        """检索挂起在 await embedding 时收回授权（真实线程 + 真实事件循环）。"""
        index = self.index
        real_embedder = index.embedder
        reached = threading.Event()
        gate = threading.Event()
        index.embedder = GatedEmbedder(real_embedder, reached, gate)
        try:
            task = asyncio.create_task(index.search(SECRET_QUERY))
            self.assertTrue(
                await asyncio.to_thread(reached.wait, 60), "检索未到达 embedding 挂起点"
            )
            await asyncio.to_thread(self.revoke_in_thread)
            gate.set()
            result = await asyncio.wait_for(task, timeout=120)
        finally:
            gate.set()
            index.embedder = real_embedder
        await self._assert_no_leak(result, "def3-b")

    async def test_c_concurrent_builds_with_revoke(self):
        """多线程并发构建缓存，期间发生真实收回：不得有线程发布旧权限快照。"""
        index = self.index
        results: list[object] = []
        errors: list[BaseException] = []

        def build() -> None:
            try:
                results.append(index._ensure_cache())
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [
            threading.Thread(target=build, name=f"szw-def3-build-{i}", daemon=True)
            for i in range(4)
        ]
        for thread in threads:
            thread.start()
        await asyncio.sleep(0.05)
        self.revoke_in_thread()
        for thread in threads:
            thread.join(timeout=120)
            self.assertFalse(thread.is_alive(), "并发构建线程未结束")
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 4)
        # 收回与本轮构建的先后顺序不确定：唯一必须成立的安全性质是
        # 「收回之后的检索绝不返回 known 旧快照」，且最终缓存自洽。
        result = await index.search(SECRET_QUERY)
        await self._assert_no_leak(result, "def3-c")
        self.assertEqual(index._cache_version, index.version)
        cached = [
            e
            for e in index._entries
            if e["chunk"]["doc_id"] == self.doc["id"] and SECRET in e["chunk"]["text"]
        ]
        self.assertTrue(cached, "收回后的片段仍应存在于缓存（状态为 gated）")
        self.assertTrue(
            all(e["chunk"]["knowledge_status"] == "gated" for e in cached),
            "缓存中不得残留构建前的 known 权限",
        )

    async def test_d_generation_churn_exhausts_retries_fail_closed(self):
        """另一连接持续提交（代际不断变化）→ 重试耗尽 → 必须 fail-closed。"""
        index = self.index
        other = Database(self.data_dir / "memory.db")
        original = self.plugin.db.all_setting_chunks
        state = {"calls": 0}
        target = self.secret_chunk["chunk_index"]
        doc_id = self.doc["id"]

        def churn():
            rows = original()
            state["calls"] += 1
            # 真实提交一次权限往返：每一轮都推进持久化代际。
            with other.transaction():
                other.update_setting_chunk_knowledge(
                    doc_id, target, knowledge_status="gated"
                )
                other.update_setting_chunk_knowledge(
                    doc_id, target, knowledge_status="known"
                )
            return rows

        self.plugin.db.all_setting_chunks = churn
        self.index.invalidate()  # 强制进入构建路径（否则命中快速路径）
        try:
            result = await index.search(SECRET_QUERY)
            calls_after_search = state["calls"]
            # 故障持续期间的注入同样不得使用无法确认有效性的缓存
            prompt = await self.inject(SECRET_QUERY, "def3-d")
        finally:
            self.plugin.db.all_setting_chunks = original
            other.close()

        self.assertEqual(
            calls_after_search,
            index.MAX_CACHE_BUILD_RETRIES,
            "重试次数必须有界",
        )

        self.assertEqual(result.status, "unavailable")
        self.assertIn("stale_cache_build", result.reason)
        self.assertEqual(result.items, [])
        self.assertNotIn(SECRET, prompt, "重试耗尽时不得凭旧缓存注入秘密")

        # 最终磁盘状态确定为 gated（只由测试写入，不产生提权）
        with self.plugin.db.transaction():
            self.plugin.db.update_setting_chunk_knowledge(
                doc_id, target, knowledge_status="gated"
            )
            self.plugin.db.add_setting_knowledge_event(
                doc_id,
                chunk_index=target,
                from_status="known",
                to_status="gated",
                evidence="DEF-3 收尾收回",
                actor="user",
            )
        again = await index.search(SECRET_QUERY)
        self.assertIn(again.status, ("ok", "degraded"))
        self.assertFalse(
            [i for i in again.items if SECRET in i.text and i.knowledge == "known"]
        )
        self.assertNotIn(SECRET, await self.inject(SECRET_QUERY, "def3-d2"))

    async def test_e_snapshot_version_pairing_invariant(self):
        """正常路径下快照版本必须等于缓存实际提交的版本。"""
        index = self.index
        cache = index._acquire_cache()
        self.assertIsNotNone(cache)
        version, generation, entries, docs = cache
        self.assertEqual(version, index._cache_version)
        self.assertEqual(version, index.version)
        self.assertEqual(generation, self.disk_generation())
        self.assertEqual(entries, index._entries)
        self.assertEqual(docs, index._docs)


if __name__ == "__main__":
    unittest.main()

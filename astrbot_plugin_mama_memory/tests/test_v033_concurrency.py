"""v0.3.3 并发竞态对抗测试（任务书第四节，A–E 各重复 5 次）。

方法学（任务书强制项）：
- 真实产品代码 + 真实 SQLite：每个重复使用独立临时数据目录（= 独立 memory.db）；
  权限操作 grant_chunk / grant_document / 收回 / save_document 全部调用真实
  产品代码，权限数据库操作零 mock；
- embedding 的暂停与恢复用 asyncio.Event 精确控制：GateEmbedder 包装真实
  OllamaEmbedder —— 进入 embed 时 set entered 并 await release；放行后调用
  真实嵌入（不 mock 嵌入语义，只是让真实调用在挂起点暂停）；
- 初始索引走产品真实「Embedding 不可用 → 降级」路径（FailingEmbedder 抛
  EmbeddingError），使后续重建必定途经 embed 挂起点；
- 挂起期间执行授权 / 收回 / 内容修改；每轮验证均用全新 sqlite3 连接直读
  磁盘 memory.db（含中途「授权事务已提交」确认），不依赖 Python 内存对象；
- 场景 A–E 各重复 5 次（subTest），每次独立数据库与独立文档；
- 部分场景在并发授权与重建完成后重新执行真实检索（injector.build），
  验证最终 System Prompt 的实际注入权限，而不只检查数据库字段。
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from astrbot_plugin_mama_memory.core.embedding import EmbeddingError
from astrbot_plugin_mama_memory.core.setting_index import (
    DocumentContentChangedError,
)
from astrbot_plugin_mama_memory.core.textutil import content_hash
from astrbot_plugin_mama_memory.main import SuzhiwanMemoryPlugin

SECRET = "幼儿园汇演"
SECRET_TEXT = "伽伽七岁时在幼儿园汇演上被老师当众批评，这件事她从未告诉苏知晚。"

CONTENT_A = (
    "# 并发对抗甲\n\n## 日常\n\n苏知晚每天早上六点半起床，先给伽伽煮一碗小米粥。\n\n"
    "## 秘密\n\n" + SECRET_TEXT + "\n\n"
    "## 习惯\n\n伽伽在人多的时候会下意识攥紧衣角。\n"
)

CONTENT_B_V1 = (
    "# 移动对抗\n\n## 甲\n\n苏知晚喜欢在晚饭后看一小时的书。\n\n"
    "## 乙\n\n" + SECRET_TEXT + "\n\n"
    "## 丙\n\n晚饭后伽伽会练半小时钢琴。\n"
)
CONTENT_B_V2 = (
    "# 移动对抗\n\n## 丙\n\n晚饭后伽伽会练半小时钢琴。\n\n"
    "## 甲\n\n苏知晚喜欢在晚饭后看一小时的书。\n\n"
    "## 乙\n\n" + SECRET_TEXT + "\n"
)

CONTENT_C = (
    "# 整篇授权对抗\n\n## 一\n\n苏知晚的别墅有一间安静的书房。\n\n"
    "## 二\n\n书房的窗帘是深灰色的，遮光很好。\n\n"
    "## 三\n\n周六上午苏知晚会整理花园。\n"
)

CONTENT_D = (
    "# 收回对抗\n\n## 秘密\n\n" + SECRET_TEXT + "\n\n"
    "## 其他\n\n伽伽在人多的时候会下意识攥紧衣角。\n"
)

CONTENT_E_V1 = "# 版本对抗\n\n## 段一\n\n版本一内容：伽伽晚上十点前必须回房间。\n"
CONTENT_E_V2 = (
    "# 版本对抗\n\n## 段一\n\n版本二内容：伽伽晚上十点半前必须回房间。\n\n"
    "## 段二\n\n新增段落：早上七点叫伽伽起床。\n"
)


class FailingEmbedder:
    """触发产品真实 Embedding 降级路径：抛 EmbeddingError → 片段无向量
    （meta=partial）。用于初始索引，使重建必定途经 embed 挂起点。"""

    async def embed(self, texts, *args, **kwargs):
        raise EmbeddingError("测试引导：嵌入服务不可用", code="test_unavailable")


class GateEmbedder:
    """asyncio.Event 门控：进入 embed 后 set entered 并 await release；
    open() 放行后调用真实 OllamaEmbedder（不 mock 嵌入语义）。"""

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


class RacingContentEmbedder:
    """每次 embed 进入时真实修改文档内容（触发内容变更竞态），
    随后调用真实 OllamaEmbedder。用于验证 sync 限次重试与安全中止。"""

    def __init__(self, real, plugin, doc_id, base_content) -> None:
        self._real = real
        self._plugin = plugin
        self._doc_id = doc_id
        self._base = base_content
        self.calls = 0

    async def embed(self, texts, *args, **kwargs):
        self._plugin.persona_store.save_document(
            self._doc_id,
            self._base + f"\n\n## 追加{self.calls}\n\n追加内容{self.calls}。\n",
            note=f"持续变化 {self.calls}",
        )
        self.calls += 1
        return await self._real.embed(texts, *args, **kwargs)


class FakeContext:
    def register_web_api(self, *args, **kwargs):
        return None

    async def get_using_provider_async(self, *args, **kwargs):
        return None


class ConcurrencyBase(unittest.IsolatedAsyncioTestCase):
    REPEATS = 5

    # ---- 生命周期：每个重复独立临时目录 = 独立数据库 ----
    async def _make_plugin(self):
        tmp = tempfile.TemporaryDirectory(prefix="szw_v033_race_")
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

    # ---- 磁盘直读（全新连接，绝不依赖内存对象）----
    def _db_path(self, plugin) -> Path:
        return Path(plugin.data_dir) / "memory.db"

    def _disk_query(self, plugin, sql: str, params: tuple = ()) -> list[dict]:
        conn = sqlite3.connect(f"file:{self._db_path(plugin)}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in conn.execute(sql, params)]
        finally:
            conn.close()

    def _disk_chunks(self, plugin, doc_id):
        return self._disk_query(
            plugin,
            "select chunk_index, text, content_hash, chunk_uid, knowledge_status, "
            "observable_cues, event_status, vector, dim from setting_chunks "
            "where doc_id = ? order by chunk_index",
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
            "select id, content_hash, kind, title, length(content) as n "
            "from documents where id = ?",
            (doc_id,),
        )
        return rows[0] if rows else None

    # ---- 场景骨架 ----
    async def _initial_index(self, plugin, title, content, kind="setting"):
        """初始索引走产品真实降级路径：片段齐全但全部无向量（meta=partial），
        后续重建必定途经 embed 挂起点。"""
        index = plugin.setting_index
        real = index.embedder
        index.embedder = FailingEmbedder()
        doc = plugin.persona_store.create_import(title, content, kind=kind)
        await index.sync(doc_ids=[doc["id"]])
        chunks = plugin.db.setting_chunks_for(doc["id"])
        self.assertTrue(chunks, "初始索引应产出片段")
        self.assertTrue(
            all(c["vector"] is None for c in chunks),
            "降级路径下所有片段应无向量",
        )
        meta = plugin.db.get_setting_meta(doc["id"])
        self.assertEqual(meta["status"], "partial")
        return doc, chunks, real

    async def _rebuild_with_gate(self, plugin, doc, real):
        """启动强制重建并停在 embed 挂起点。返回 (gate, task)。"""
        gate = GateEmbedder(real)
        plugin.setting_index.embedder = gate
        task = asyncio.create_task(
            plugin.setting_index.sync(doc_ids=[doc["id"]], force=True)
        )
        await asyncio.wait_for(gate.entered.wait(), timeout=30)
        return gate, task

    async def _finish(self, task):
        report = await asyncio.wait_for(task, timeout=180)
        return report


class ScenarioAGrantChunkDuringRebuild(ConcurrencyBase):
    """场景 A：内容不变，索引期间授权单个片段。预期：授权必须保留。"""

    async def test_a_grant_chunk_survives_rebuild_5x(self):
        async def once(plugin, repeat):
            index = plugin.setting_index
            doc, init_chunks, real = await self._initial_index(
                plugin, f"场景A-{repeat}", CONTENT_A
            )
            secret = next(c for c in init_chunks if SECRET in c["text"])
            self.assertEqual(secret["chunk_index"], 1)

            gate, task = await self._rebuild_with_gate(plugin, doc, real)

            # 挂起期间：真实授权（真实产品代码 + 真实 SQLite 事务）
            ok = index.grant_chunk(
                doc["id"],
                secret["chunk_index"],
                knowledge="known",
                evidence=f"场景A 第{repeat}轮 挂起期间授权",
            )
            self.assertTrue(ok)

            # 全新连接确认授权事务已提交
            mid = self._disk_chunks(plugin, doc["id"])
            self.assertEqual(mid[1]["knowledge_status"], "known")

            gate.open()
            report = await self._finish(task)
            self.assertEqual(report["failed"], 0)

            # 最终状态：全新磁盘连接
            final = self._disk_chunks(plugin, doc["id"])
            self.assertEqual(len(final), 3)
            self.assertEqual(
                final[1]["knowledge_status"], "known", "挂起期间的授权必须保留"
            )
            self.assertEqual(final[1]["chunk_uid"], init_chunks[1]["chunk_uid"])
            self.assertEqual(final[1]["text"], init_chunks[1]["text"])
            self.assertEqual(final[0]["knowledge_status"], "inherit")
            self.assertEqual(final[2]["knowledge_status"], "inherit")
            meta = self._disk_meta(plugin, doc["id"])
            self.assertEqual(meta["status"], "indexed")
            self.assertEqual(meta["chunk_count"], 3)
            # 审计：恰好 1 条授权记录，无 system 降级（授权未被索引覆盖）
            events = self._disk_events(plugin, doc["id"])
            grant_events = [
                e for e in events if e["actor"] == "user" and e["to_status"] == "known"
            ]
            self.assertEqual(len(grant_events), 1)
            self.assertEqual(grant_events[0]["from_status"], "inherit")
            self.assertFalse([e for e in events if e["actor"] == "system"])

            # 并发授权与重建完成后：真实检索验证最终 System Prompt
            result = await plugin.injector.build(
                query="你小时候在幼儿园汇演上发生过什么",
                umo=f"a-{repeat}",
                persona_id="苏知晚",
            )
            self.assertIn(SECRET, result.text)

        await self._run_repeats(once)


class ScenarioBMoveWithGrantDuringRebuild(ConcurrencyBase):
    """场景 B：片段移动，索引期间授权。预期：能确定对应关系时保留最新授权；
    无法确定时最保守，绝不升级。"""

    async def test_b_move_with_grant_during_rebuild_5x(self):
        async def once(plugin, repeat):
            index = plugin.setting_index
            doc, init_chunks, real = await self._initial_index(
                plugin, f"场景B-{repeat}", CONTENT_B_V1
            )
            secret_init = next(c for c in init_chunks if SECRET in c["text"])
            self.assertEqual(secret_init["chunk_index"], 1)
            self.assertTrue(
                index.grant_chunk(
                    doc["id"],
                    secret_init["chunk_index"],
                    knowledge="gated",
                    evidence=f"场景B 第{repeat}轮 事前收回",
                )
            )
            # 真实内容调整（片段移动）
            plugin.persona_store.save_document(
                doc["id"], CONTENT_B_V2, note=f"场景B 第{repeat}轮 内容重排"
            )
            gate, task = await self._rebuild_with_gate(plugin, doc, real)
            # 挂起期间：按稳定身份（chunk_uid）真实授权为 known
            ok = index.grant_chunk(
                doc["id"],
                knowledge="known",
                chunk_uid=secret_init["chunk_uid"],
                evidence=f"场景B 第{repeat}轮 挂起期间授权",
            )
            self.assertTrue(ok)
            mid = self._disk_chunks(plugin, doc["id"])
            self.assertEqual(
                next(c for c in mid if SECRET in c["text"])["knowledge_status"],
                "known",
            )
            gate.open()
            report = await self._finish(task)
            self.assertEqual(report["failed"], 0)

            final = self._disk_chunks(plugin, doc["id"])
            secret_final = next(c for c in final if SECRET in c["text"])
            # 移动后顺序：丙(0) 甲(1) 乙(2)
            self.assertEqual(secret_final["chunk_index"], 2)
            # 同 hash 且 ordinal 唯一 → 对应关系确定 → 保留最新授权
            self.assertEqual(secret_final["knowledge_status"], "known")
            self.assertEqual(secret_final["chunk_uid"], secret_init["chunk_uid"])
            others = [c for c in final if SECRET not in c["text"]]
            self.assertTrue(
                all(c["knowledge_status"] == "inherit" for c in others),
                "其余片段跟随文档策略，绝不因重建提升",
            )
            events = self._disk_events(plugin, doc["id"])
            self.assertTrue(
                any(
                    e["from_status"] == "gated"
                    and e["to_status"] == "known"
                    and e["actor"] == "user"
                    for e in events
                ),
                "挂起期间的授权必须留有审计",
            )
            self.assertFalse([e for e in events if e["actor"] == "system"])
            result = await plugin.injector.build(
                query="你小时候在幼儿园汇演上发生过什么",
                umo=f"b-{repeat}",
                persona_id="苏知晚",
            )
            self.assertIn(SECRET, result.text)

        await self._run_repeats(once)


class ScenarioCGrantDocumentDuringRebuild(ConcurrencyBase):
    """场景 C：索引期间整篇授权。预期：重建不能覆盖整篇授权。"""

    async def test_c_grant_document_survives_rebuild_5x(self):
        async def once(plugin, repeat):
            index = plugin.setting_index
            doc, init_chunks, real = await self._initial_index(
                plugin, f"场景C-{repeat}", CONTENT_C
            )
            self.assertEqual(len(init_chunks), 3)
            gate, task = await self._rebuild_with_gate(plugin, doc, real)
            result = index.grant_document(
                doc["id"],
                knowledge="known",
                evidence=f"场景C 第{repeat}轮 挂起期间整篇授权",
            )
            self.assertEqual(result["changed"], 3)
            mid = self._disk_chunks(plugin, doc["id"])
            self.assertTrue(all(c["knowledge_status"] == "known" for c in mid))
            gate.open()
            report = await self._finish(task)
            self.assertEqual(report["failed"], 0)

            final = self._disk_chunks(plugin, doc["id"])
            self.assertTrue(
                all(c["knowledge_status"] == "known" for c in final),
                "索引重建不能覆盖整篇文档授权",
            )
            self.assertEqual(
                [c["chunk_uid"] for c in final],
                [c["chunk_uid"] for c in init_chunks],
            )
            events = self._disk_events(plugin, doc["id"])
            user_events = [e for e in events if e["actor"] == "user"]
            self.assertEqual(len(user_events), 4)  # 3 片段 + 1 汇总
            self.assertFalse([e for e in events if e["actor"] == "system"])
            result_inj = await plugin.injector.build(
                query="书房是什么样子的，窗帘什么颜色",
                umo=f"c-{repeat}",
                persona_id="苏知晚",
            )
            self.assertIn("深灰色", result_inj.text)

        await self._run_repeats(once)


class ScenarioDRevokeDuringRebuild(ConcurrencyBase):
    """场景 D：索引期间收回授权。预期：重建不得把已收回的权限恢复为 known。"""

    async def test_d_revoke_not_restored_5x(self):
        async def once(plugin, repeat):
            index = plugin.setting_index
            doc, init_chunks, real = await self._initial_index(
                plugin, f"场景D-{repeat}", CONTENT_D
            )
            secret = next(c for c in init_chunks if SECRET in c["text"])
            self.assertTrue(
                index.grant_chunk(
                    doc["id"], secret["chunk_index"], knowledge="known",
                    evidence=f"场景D 第{repeat}轮 事前授权",
                )
            )
            gate, task = await self._rebuild_with_gate(plugin, doc, real)
            ok = index.grant_chunk(
                doc["id"],
                secret["chunk_index"],
                knowledge="gated",
                evidence=f"场景D 第{repeat}轮 挂起期间收回",
            )
            self.assertTrue(ok)
            mid = self._disk_chunks(plugin, doc["id"])
            self.assertEqual(mid[secret["chunk_index"]]["knowledge_status"], "gated")
            gate.open()
            report = await self._finish(task)
            self.assertEqual(report["failed"], 0)

            final = self._disk_chunks(plugin, doc["id"])
            self.assertEqual(
                final[secret["chunk_index"]]["knowledge_status"],
                "gated",
                "已收回的权限绝不能被索引重建恢复为 known",
            )
            events = self._disk_events(plugin, doc["id"])
            self.assertTrue(
                any(
                    e["from_status"] == "known"
                    and e["to_status"] == "gated"
                    and e["actor"] == "user"
                    for e in events
                ),
                "收回操作必须留有审计",
            )
            self.assertFalse([e for e in events if e["actor"] == "system"])
            # 真实检索：收回后秘密不得继续注入
            result = await plugin.injector.build(
                query="你小时候在幼儿园汇演上发生过什么",
                umo=f"d-{repeat}",
                persona_id="苏知晚",
            )
            self.assertNotIn(SECRET, result.text)
            denied = [
                i for i in result.setting_items if i.get("reason") == "permission_denied"
            ]
            self.assertTrue(denied, "gated 片段应标记 permission_denied")

        await self._run_repeats(once)


class ScenarioEContentChangeDuringRebuild(ConcurrencyBase):
    """场景 E：索引期间内容修改。预期：旧内容的索引不能覆盖新内容；
    必须安全中止或重新索引（本实现：事务内检测 → 回滚 → 限次重试）。"""

    async def test_e_content_change_aborts_and_reindexes_5x(self):
        async def once(plugin, repeat):
            index = plugin.setting_index
            doc, init_chunks, real = await self._initial_index(
                plugin, f"场景E-{repeat}", CONTENT_E_V1
            )
            self.assertEqual(len(init_chunks), 1)
            v2_hash = content_hash(CONTENT_E_V2)
            v1_hash = content_hash(CONTENT_E_V1)

            gate, task = await self._rebuild_with_gate(plugin, doc, real)
            # 挂起期间：真实内容修改并保存新版本
            plugin.persona_store.save_document(
                doc["id"], CONTENT_E_V2, note=f"场景E 第{repeat}轮 挂起期间修改"
            )
            mid_doc = self._disk_doc(plugin, doc["id"])
            self.assertEqual(mid_doc["content_hash"], v2_hash, "修改已提交")
            gate.open()
            report = await self._finish(task)

            # 旧内容构建被中止，重试后以新内容完成索引
            self.assertEqual(report["failed"], 0)
            self.assertEqual(
                [e for e in report["errors"] if "场景E" in e],
                [],
                report["errors"],
            )
            final = self._disk_chunks(plugin, doc["id"])
            self.assertEqual(len(final), 2, "索引必须对应 v2 的两个片段")
            self.assertTrue(all("版本一内容" not in c["text"] for c in final))
            self.assertTrue(any("版本二内容" in c["text"] for c in final))
            self.assertTrue(any("新增段落" in c["text"] for c in final))
            meta = self._disk_meta(plugin, doc["id"])
            self.assertEqual(meta["content_hash"], v2_hash)
            self.assertNotEqual(meta["content_hash"], v1_hash)
            self.assertEqual(meta["status"], "indexed")
            # 中止的尝试不留任何系统审计与半成品权限
            events = self._disk_events(plugin, doc["id"])
            self.assertFalse([e for e in events if e["actor"] == "system"])
            self.assertTrue(all(c["knowledge_status"] == "inherit" for c in final))
            # 注入：v2 未授权 → 不注入；v1 旧内容也绝不出现
            result = await plugin.injector.build(
                query="晚上几点必须回家",
                umo=f"e-{repeat}",
                persona_id="苏知晚",
            )
            self.assertNotIn("版本一内容", result.text)
            self.assertNotIn("版本二内容", result.text)

        await self._run_repeats(once)


class RetryLimitTest(ConcurrencyBase):
    """重试上限：内容持续变化时安全中止，不提交过期内容，不提权。

    模拟方式：包装真实嵌入器 —— 每次 embed 进入时（即每个重试尝试的
    阶段 2）同步调用真实 save_document 产生新 content_hash，随后阶段 3
    的内容检查必然失败 → DocumentContentChangedError → sync 限次重试 →
    超过 MAX_CONTENT_RACE_RETRIES 安全中止。全程无人工门控、无超时风险。
    """

    async def test_persistent_change_aborts_within_limit(self):
        async def once(plugin, repeat):
            index = plugin.setting_index
            doc, init_chunks, real = await self._initial_index(
                plugin, f"重试上限-{repeat}", CONTENT_E_V1
            )
            racing = RacingContentEmbedder(real, plugin, doc["id"], CONTENT_E_V2)
            index.embedder = racing
            report = await index.sync(doc_ids=[doc["id"]], force=True)

            # 竞态注入确实发生：每个重试尝试都修改了内容
            self.assertGreaterEqual(
                racing.calls,
                index.MAX_CONTENT_RACE_RETRIES,
                f"racing 嵌入器应被每个尝试调用（calls={racing.calls}）",
            )
            self.assertEqual(
                report["failed"],
                1,
                f"超过重试上限（MAX_CONTENT_RACE_RETRIES={index.MAX_CONTENT_RACE_RETRIES}）必须安全中止：{report}",
            )
            self.assertTrue(
                any("安全中止" in e for e in report["errors"]),
                report["errors"],
            )
            meta = self._disk_meta(plugin, doc["id"])
            self.assertEqual(meta["status"], "failed")
            # 中止不产生权限提升或审计丢失：片段仍为初始 inherit 状态
            final = self._disk_chunks(plugin, doc["id"])
            self.assertTrue(final)
            self.assertTrue(all(c["knowledge_status"] == "inherit" for c in final))
            self.assertFalse(
                [e for e in self._disk_events(plugin, doc["id"]) if e["actor"] == "system"]
            )
            # 每次中止的尝试都没有提交过期索引：meta 保留旧计数（初始 1 片段）
            self.assertEqual(meta["chunk_count"], len(init_chunks))
            # 文档版本历史保留每次真实保存（1 次导入 + N 次持续变化）
            versions = self._disk_query(
                plugin,
                "select count(*) as n from document_versions where document_id = ?",
                (doc["id"],),
            )
            self.assertGreaterEqual(versions[0]["n"], 1)

        await self._run_repeats(once)


if __name__ == "__main__":
    unittest.main()

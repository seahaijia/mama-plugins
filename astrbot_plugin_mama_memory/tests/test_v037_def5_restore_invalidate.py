"""v0.3.7 DEF-5 专项测试：恢复接口自身负责缓存失效 + 代际防碰撞。

缺陷（v0.3.6）：
1) 缓存失效只写在 `PageAPI.backup_restore()` 里，`BackupManager.restore()` 直调
   时磁盘权限已回到 gated，但内存旧缓存仍是 known，会继续注入秘密；
2) 恢复后代际无条件 +1：备份内代际 G、恢复前进程缓存代际 G+1 时，
   `G + 1 == G + 1` 恰好碰撞，缓存误判「没有变化」继续用旧快照。

方法学：
- 测试 A/B：真实 ZIP、真实文件替换、真实 `search()` 与 `Injector.build()`；
- 测试 C：显式构造 G / G+1 数值关系，并把「朴素 +1 会碰撞」当作断言的一部分；
- 测试 D：真实坏备份（缺 memory.db、损坏 db）走真实校验路径；
  文件替换失败/重开失败用**故障注入**（monkeypatch 一个 IO 调用）触发，
  其余逻辑仍为真实产品代码。
"""

from __future__ import annotations

import unittest
from unittest import mock

from _v037_common import (
    CONTENT,
    NORMAL,
    NORMAL_QUERY,
    SECRET,
    SECRET_QUERY,
    V037Base,
)

from astrbot_plugin_mama_memory.core import backup as backup_module

BROKEN_ZIP = b"PK\x03\x04 this is not a sqlite database"


class Def5RestoreInvalidation(V037Base):
    PREFIX = "szw_v037_def5_"

    async def prepare(self, title: str) -> tuple[dict, dict, dict, str]:
        doc = await self.import_indexed(title, CONTENT)
        secret_chunk = self.chunk_of(doc["id"], SECRET)
        normal_chunk = self.chunk_of(doc["id"], NORMAL)
        self.assertTrue(
            self.grant(doc["id"], normal_chunk["chunk_index"], "known", "备份前正常授权")
        )
        name = self.make_backup("def5")
        self.assertTrue(
            self.grant(doc["id"], secret_chunk["chunk_index"], "known", "恢复前误授权")
        )
        return doc, secret_chunk, normal_chunk, name

    async def build_old_cache(self, doc_id: str, secret_index: int) -> None:
        """构建「含秘密的旧 known 缓存」并确认它确实在生效。"""
        result = await self.index.search(SECRET_QUERY)
        self.assertTrue(
            [
                i
                for i in result.items
                if i.doc_id == doc_id and SECRET in i.text and i.knowledge == "known"
            ],
            "前置条件：旧缓存必须包含已授权的秘密片段",
        )
        prompt = await self.inject(SECRET_QUERY, f"{self.PREFIX}before")
        self.assertIn(SECRET, prompt, "前置条件：旧缓存必须能把秘密注入 System Prompt")
        self.assertEqual(
            self.cached_generation(), self.disk_generation(), "前置条件：缓存代际应与库一致"
        )

    # ---------- A：底层接口直调 ----------
    async def test_a_direct_restore_invalidates_cache(self):
        doc, secret_chunk, normal_chunk, name = await self.prepare("DEF-5｜直调恢复档案")
        secret_idx = int(secret_chunk["chunk_index"])
        await self.build_old_cache(doc["id"], secret_idx)
        pre_version = self.index_version()
        pre_generation = self.cached_generation()
        pre_memory_version = self.plugin.memory_store.version

        # 不经过 PageAPI，直接调用底层恢复接口
        result = self.plugin.backup.restore(name, keep=10)
        self.assertTrue(result["cache_invalidated"], "底层恢复接口必须自己报告已失效缓存")

        # 失效必须发生在「数据库重开成功之后、返回成功之前」：此刻尚未重建
        self.assertEqual(
            self.index._cache_version, -1, "恢复完成后必须先失效，不得提前重建缓存"
        )
        self.assertEqual(
            self.index_version(), pre_version + 1, "恢复只应失效一次（不得重复副作用）"
        )
        self.assertEqual(
            self.plugin.memory_store.version,
            pre_memory_version + 1,
            "记忆层缓存版本也必须递增一次",
        )
        self.assertEqual(self.plugin.retriever._cache_version, -1)
        self.assertFalse(self.residual_transaction())

        # 磁盘权限回到 gated（导入档案的列值是 inherit，按文档策略解析后才是 gated），
        # 代际与旧缓存不同
        self.assertEqual(self.effective(doc["id"], secret_idx), "gated")
        self.assertEqual(self.disk_status(doc["id"], secret_idx), "inherit")
        new_generation = int(result["setting_cache_generation"])
        self.assertNotEqual(new_generation, pre_generation, "恢复后代际不得与旧缓存相同")
        self.assertEqual(self.disk_generation(), new_generation)

        # 不做任何其他权限修改，立即真实检索 / 注入
        result_search = await self.index.search(SECRET_QUERY)
        self.assertIn(result_search.status, ("ok", "degraded"))
        self.assertFalse(
            [
                i
                for i in result_search.items
                if i.doc_id == doc["id"] and SECRET in i.text and i.knowledge == "known"
            ],
            "直调恢复后不得返回恢复前的 known 旧快照",
        )
        prompt = await self.inject(SECRET_QUERY, f"{self.PREFIX}after_direct")
        self.assertNotIn(SECRET, prompt, "System Prompt 不得包含已撤销授权的内容")

        # 正常 known 内容仍可检索与注入
        normal = await self.index.search(NORMAL_QUERY)
        self.assertTrue(
            [
                i
                for i in normal.items
                if i.doc_id == doc["id"] and NORMAL in i.text and i.knowledge == "known"
            ],
            "恢复后正常 known 内容必须仍可检索",
        )
        self.assertIn(NORMAL, await self.inject(NORMAL_QUERY, f"{self.PREFIX}after_direct_normal"))

    # ---------- B：产品页面路径 ----------
    async def test_b_page_api_path_invalidates_once(self):
        doc, secret_chunk, _normal_chunk, name = await self.prepare("DEF-5｜页面恢复档案")
        secret_idx = int(secret_chunk["chunk_index"])
        await self.build_old_cache(doc["id"], secret_idx)
        pre_version = self.index_version()

        response = await self.call_api(self.plugin.page_api.backup_restore, {"name": name})
        self.assertEqual(response["status"], "ok", f"页面恢复失败：{response}")
        data = response["data"]
        self.assertTrue(data["cache_invalidated"])
        self.assertNotIn("warnings", data, f"不应出现失效告警：{data}")
        # 底层已失效；PageAPI 的防御性处理必须跳过，避免重复副作用
        self.assertEqual(
            self.index_version(), pre_version + 1, "底层 + PageAPI 不得重复失效"
        )
        self.assertEqual(self.index._cache_version, -1)
        self.assertFalse(self.residual_transaction())
        self.assertEqual(self.effective(doc["id"], secret_idx), "gated")

        result = await self.index.search(SECRET_QUERY)
        self.assertFalse(
            [
                i
                for i in result.items
                if i.doc_id == doc["id"] and SECRET in i.text and i.knowledge == "known"
            ]
        )
        self.assertNotIn(SECRET, await self.inject(SECRET_QUERY, f"{self.PREFIX}after_page"))

    # ---------- C：代际碰撞对抗 ----------
    async def test_c_generation_collision_adversarial(self):
        doc = await self.import_indexed("DEF-5｜代际碰撞档案", CONTENT)
        secret_chunk = self.chunk_of(doc["id"], SECRET)
        normal_chunk = self.chunk_of(doc["id"], NORMAL)
        secret_idx = int(secret_chunk["chunk_index"])
        self.assertTrue(
            self.grant(doc["id"], normal_chunk["chunk_index"], "known", "备份前正常授权")
        )

        # 备份内代际 G
        g_backup = self.disk_generation()
        name = self.make_backup("def5_collision")
        self.assertEqual(self.disk_generation(), g_backup, "创建备份本身不得改变代际")

        # 恢复前误授权 → 代际变成 G+1（正是「恢复前进程缓存持有的代际」）
        self.assertTrue(self.grant(doc["id"], secret_idx, "known", "碰撞场景误授权"))
        self.assertEqual(self.disk_generation(), g_backup + 1)
        await self.build_old_cache(doc["id"], secret_idx)
        self.assertEqual(self.cached_generation(), g_backup + 1)

        # 朴素实现「备份内代际 + 1」会得到的值，恰好等于旧缓存代际
        naive_collision_value = g_backup + 1
        self.assertEqual(
            naive_collision_value,
            self.cached_generation(),
            "测试前提：朴素 +1 必须与旧缓存代际碰撞",
        )

        result = self.plugin.backup.restore(name, keep=10)
        new_generation = int(result["setting_cache_generation"])
        self.assertNotEqual(
            new_generation, naive_collision_value, "恢复后代际与旧缓存代际发生碰撞"
        )
        self.assertGreater(
            new_generation, naive_collision_value, "恢复后代际必须严格大于旧缓存代际"
        )
        self.assertEqual(self.disk_generation(), new_generation)

        # 不做其他权限修改，立即检索：旧 known 秘密不得出现
        self.assertEqual(self.effective(doc["id"], secret_idx), "gated")
        search = await self.index.search(SECRET_QUERY)
        self.assertFalse(
            [
                i
                for i in search.items
                if i.doc_id == doc["id"] and SECRET in i.text and i.knowledge == "known"
            ],
            "代际碰撞场景下不得继续返回旧的 known 快照",
        )
        self.assertNotIn(SECRET, await self.inject(SECRET_QUERY, f"{self.PREFIX}collision"))

    # ---------- D：恢复失败 ----------
    async def test_d_failure_paths_do_not_publish_success(self):
        doc = await self.import_indexed("DEF-5｜失败路径档案", CONTENT)
        secret_chunk = self.chunk_of(doc["id"], SECRET)
        secret_idx = int(secret_chunk["chunk_index"])
        self.assertTrue(self.grant(doc["id"], secret_idx, "known", "失败前的授权"))
        await self.build_old_cache(doc["id"], secret_idx)
        generation_before = self.disk_generation()
        version_before = self.index_version()
        cache_version_before = self.index._cache_version

        cases = {
            "非法名字": {"name": "../../memory.db"},
            "不存在": {"name": "backup_20990101_000000_none.zip"},
        }
        for label, payload in cases.items():
            with self.subTest(case=label):
                response = await self.call_api(self.plugin.page_api.backup_restore, payload)
                self.assertEqual(response["status"], "error", f"{label} 必须报错")
                self.assertEqual(self.disk_generation(), generation_before)
                self.assertEqual(self.index_version(), version_before, "失败不得清空有效缓存")
                self.assertEqual(self.index._cache_version, cache_version_before)

        # 坏备份：缺 memory.db
        missing = self.make_broken_backup("def5_missing", {"manifest.json": b"{}"})
        with self.assertRaises(backup_module.BackupError):
            self.plugin.backup.restore(missing, keep=10)
        self.assertEqual(self.disk_generation(), generation_before)
        self.assertEqual(self.index_version(), version_before)
        self.assertEqual(self.effective(doc["id"], secret_idx), "known", "失败不得改动权限")

        # 坏备份：memory.db 不是数据库
        corrupt = self.make_broken_backup("def5_corrupt", {"memory.db": BROKEN_ZIP})
        with self.assertRaises(backup_module.BackupError):
            self.plugin.backup.restore(corrupt, keep=10)
        self.assertEqual(self.disk_generation(), generation_before)
        self.assertEqual(self.index_version(), version_before)
        self.assertEqual(self.effective(doc["id"], secret_idx), "known", "失败不得改动权限")
        self.assertFalse(self.residual_transaction())

        # 恢复文件替换失败（故障注入 IO 层）：原库必须完好、不得误报成功
        with mock.patch.object(
            backup_module.shutil, "copyfile", side_effect=OSError("模拟磁盘写入失败")
        ):
            with self.assertRaises(Exception):
                good = self.make_backup("def5_copyfail_source")
                self.plugin.backup.restore(good, keep=10)
        # 原数据库仍在、权限未变、代际未变，且连接可用
        self.assertEqual(self.effective(doc["id"], secret_idx), "known")
        self.assertEqual(self.disk_generation(), generation_before)
        self.assertEqual(self.index_version(), version_before)
        self.assertFalse(self.residual_transaction())
        self.assertTrue(self.grant(doc["id"], secret_idx, "gated", "失败路径后仍可写"))
        self.assertEqual(self.effective(doc["id"], secret_idx), "gated")

    async def test_d2_reopen_failure_is_reported_and_recoverable(self):
        doc = await self.import_indexed("DEF-5｜重开失败档案", CONTENT)
        secret_chunk = self.chunk_of(doc["id"], SECRET)
        secret_idx = int(secret_chunk["chunk_index"])
        name = self.make_backup("def5_reopen")

        db_type = type(self.db)
        with mock.patch.object(
            db_type, "reopen", side_effect=RuntimeError("模拟数据库重开失败")
        ):
            with self.assertRaises(Exception):
                self.plugin.backup.restore(name, keep=10)

        # 故障解除后：连接可重建、库可读写、无残留事务、未误报成功
        self.db.reopen()
        self.assertFalse(self.residual_transaction())
        self.assertEqual(self.db.conn.execute("select 1").fetchone()[0], 1)
        self.assertTrue(self.grant(doc["id"], secret_idx, "gated", "重开失败后仍可写"))
        self.assertEqual(self.effective(doc["id"], secret_idx), "gated")


if __name__ == "__main__":
    unittest.main()

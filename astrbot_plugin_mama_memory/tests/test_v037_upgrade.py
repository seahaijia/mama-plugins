"""v0.3.7 数据库兼容性专项测试。

v0.3.7 的主题是备份恢复事务与缓存一致性，**不新增任何 schema 键、不改表结构**，
因此这里要证明的是「不回退」：

1. v0.3.6 库（Schema 3，已有 setting_cache_generation 且值非 0）用 v0.3.7 打开后：
   schema_meta 键集合不变、schema_version 仍为 3、代际值原样保留，
   documents / chunks / chunk_uid / 权限 / 事件 / 记忆 / 审计 / setting_index_meta
   逐行不变，known 数量不增（零提权）；
2. 插件级打开：检索链路正常、既有 known 授权仍有效、代际不被初始化重置；
3. 备份恢复后：表结构与代际键仍然只有一处来源（没有第二套标记）。
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from _v036_common import CONTENT, SECRET, SECRET_QUERY, FakeContext  # noqa: E402
from _v037_common import V037Base  # noqa: E402
from test_v036_upgrade import snapshot  # noqa: E402

from astrbot_plugin_mama_memory.core.constants import (  # noqa: E402
    SCHEMA_VERSION,
    SETTING_CACHE_GENERATION_KEY,
)
from astrbot_plugin_mama_memory.core.db import Database  # noqa: E402
from astrbot_plugin_mama_memory.main import SuzhiwanMemoryPlugin  # noqa: E402


class DatabaseCompatibilityTest(unittest.IsolatedAsyncioTestCase):
    PREFIX = "szw_v037_upgrade_"

    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix=self.PREFIX)
        os.environ["SUZHIWAN_DATA_DIR"] = self.tmp.name
        self.plugin = SuzhiwanMemoryPlugin(
            FakeContext(), {"owner_ids": "0", "extraction_max_per_hour": 0}
        )
        await self.plugin.initialize()
        if self.plugin._setting_task is not None:
            await self.plugin._setting_task
        self.data_dir = Path(self.tmp.name)
        self.db_path = self.data_dir / "memory.db"
        doc = self.plugin.persona_store.create_import("v0.3.7 升级档案", CONTENT, kind="setting")
        await self.plugin.setting_index.sync(doc_ids=[doc["id"]])
        chunks = self.plugin.db.setting_chunks_for(doc["id"])
        self.secret = next(c for c in chunks if SECRET in c["text"])
        self.plugin.setting_index.grant_chunk(
            doc["id"], self.secret["chunk_index"], knowledge="known", evidence="升级前授权"
        )
        self.doc_id = doc["id"]
        await self.plugin.terminate()
        self.plugin = None

    async def asyncTearDown(self) -> None:
        if self.plugin is not None:
            await self.plugin.terminate()
        os.environ.pop("SUZHIWAN_DATA_DIR", None)
        self.tmp.cleanup()

    def set_generation(self, value: int) -> None:
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute(
                "INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?, ?)",
                (SETTING_CACHE_GENERATION_KEY, str(int(value))),
            )
            conn.commit()
        finally:
            conn.close()

    async def test_v036_database_opens_unchanged(self):
        self.set_generation(5)
        before = snapshot(self.db_path)
        self.assertEqual(before["schema"][SETTING_CACHE_GENERATION_KEY], "5")
        known_before = sum(1 for c in before["chunks"] if c["knowledge_status"] == "known")
        self.assertGreater(known_before, 0, "前置条件：库内应有 known 片段")

        for _ in range(2):  # 反复打开也不得改变数据
            db = Database(self.db_path)
            try:
                self.assertEqual(db.get_setting_cache_generation(), 5, "代际不得被重置")
                self.assertEqual(db.get_meta("schema_version"), str(SCHEMA_VERSION))
            finally:
                db.close()

        after = snapshot(self.db_path)
        self.assertEqual(set(after["schema"]), set(before["schema"]), "schema_meta 键集合不得变化")
        self.assertEqual(after["schema"]["schema_version"], str(SCHEMA_VERSION))
        self.assertEqual(after["schema"][SETTING_CACHE_GENERATION_KEY], "5")
        for key in ("documents", "chunks", "texts", "events", "memories", "meta"):
            self.assertEqual(before[key], after[key], f"{key} 在 v0.3.7 打开后发生变化")
        self.assertEqual(
            sum(1 for c in after["chunks"] if c["knowledge_status"] == "known"),
            known_before,
            "打开旧库不得改变任何片段权限（零提权）",
        )
        self.assertTrue(all(c["chunk_uid"] for c in after["chunks"]), "chunk_uid 必须保留")

    async def test_plugin_upgrade_keeps_permission_boundary(self):
        self.set_generation(3)
        before = snapshot(self.db_path)

        os.environ["SUZHIWAN_DATA_DIR"] = str(self.data_dir)
        plugin = SuzhiwanMemoryPlugin(
            FakeContext(), {"owner_ids": "0", "extraction_max_per_hour": 0}
        )
        try:
            await plugin.initialize()
            self.assertTrue(plugin._initialized)
            if plugin._setting_task is not None:
                await plugin._setting_task
            after = snapshot(self.db_path)
            for key in ("documents", "chunks", "texts", "events", "memories", "meta"):
                self.assertEqual(before[key], after[key], f"{key} 在插件升级后发生变化")
            self.assertEqual(plugin.db.get_setting_cache_generation(), 3)
            result = await plugin.setting_index.search(SECRET_QUERY)
            self.assertIn(result.status, ("ok", "degraded"))
            self.assertTrue(
                [i for i in result.items if i.doc_id == self.doc_id and i.knowledge == "known"],
                "升级后既有 known 授权必须仍然有效",
            )
        finally:
            await plugin.terminate()


class RestoreKeepsSingleGenerationSource(V037Base):
    """恢复流程不得引入第二套缓存标记，也不得留下旧的代际键。"""

    PREFIX = "szw_v037_upgrade_restore_"

    async def test_restore_uses_only_persisted_generation(self):
        doc = await self.import_indexed("v0.3.7 恢复兼容档案", CONTENT)
        before = snapshot(self.data_dir / "memory.db")
        name = self.make_backup("upgrade_compat")
        result = self.plugin.backup.restore(name, keep=10)
        after = snapshot(self.data_dir / "memory.db")

        self.assertEqual(set(after["schema"]), set(before["schema"]))
        self.assertEqual(after["schema"]["schema_version"], str(SCHEMA_VERSION))
        self.assertEqual(after["schema"][SETTING_CACHE_GENERATION_KEY], str(result["setting_cache_generation"]))
        self.assertEqual(
            [k for k in after["schema"] if "generation" in k],
            [SETTING_CACHE_GENERATION_KEY],
            "不允许出现第二套代际标记",
        )
        self.assertEqual(before["documents"], after["documents"], "恢复同版本备份不得改动文档")
        self.assertEqual(before["chunks"], after["chunks"], "恢复同版本备份不得改动片段权限")
        self.assertEqual(before["events"], after["events"], "恢复同版本备份不得改动审计")
        self.assertTrue(doc["id"])


if __name__ == "__main__":
    unittest.main()

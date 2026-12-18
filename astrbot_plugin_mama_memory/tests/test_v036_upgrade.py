"""v0.3.6 数据库兼容性专项测试（DEF-2 新增持久化代际的增量迁移）。

覆盖：
1. 「v0.3.1–v0.3.5 数据库」（Schema 3，无 setting_cache_generation 行）
   用 v0.3.6 打开后：只**新增**一行代际，documents / chunks / chunk_uid /
   权限 / 事件 / 记忆 / 审计 / setting_index_meta 全部逐行不变，
   known 数量不增（零提权）；
2. 已有代际的数据库重新打开时**不得被重置**（否则会让其他进程误判缓存有效）；
3. 插件级升级：用 v0.3.6 插件打开旧库后可正常检索，权限边界不变。

真实历史数据库副本可通过环境变量 `SZW_V036_LEGACY_DATA_DIR` 提供；
未提供时本文件仍会用「结构等价的旧库」执行同强度断言。
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

from _v036_common import CONTENT, SECRET, SECRET_QUERY, FakeContext  # noqa: E402

from astrbot_plugin_mama_memory.core.constants import (  # noqa: E402
    SCHEMA_VERSION,
    SETTING_CACHE_GENERATION_KEY,
)
from astrbot_plugin_mama_memory.core.db import Database  # noqa: E402
from astrbot_plugin_mama_memory.main import SuzhiwanMemoryPlugin  # noqa: E402

LEGACY_SRC = os.environ.get("SZW_V036_LEGACY_DATA_DIR") or ""


def snapshot(db_path: Path) -> dict:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    def rows(sql: str):
        return [dict(r) for r in conn.execute(sql)]

    data = {
        "documents": rows(
            "select id, kind, title, knowledge_policy, index_enabled, retrieval_enabled, "
            "content_hash, length(content) as content_length, is_active, priority "
            "from documents order by id"
        ),
        "chunks": rows(
            "select doc_id, chunk_index, chunk_uid, knowledge_status, content_hash, "
            "event_status, observable_cues, length(text) as text_length "
            "from setting_chunks order by doc_id, chunk_index"
        ),
        "texts": rows(
            "select doc_id, chunk_index, text from setting_chunks order by doc_id, chunk_index"
        ),
        "events": rows(
            "select doc_id, chunk_index, old_chunk_uid, new_chunk_uid, from_status, to_status, "
            "evidence, actor, created_at from setting_knowledge_events order by id"
        ),
        "memories": rows(
            "select id, content_hash, knowledge_status, review_status, status from memories order by id"
        ),
        "meta": rows("select * from setting_index_meta order by doc_id"),
        "schema": {r["key"]: r["value"] for r in rows("select key, value from schema_meta")},
    }
    for row in data["texts"]:
        row["sha1"] = hashlib.sha1(row.pop("text").encode("utf-8")).hexdigest()
    conn.close()
    return data


def drop_generation(db_path: Path) -> None:
    """把 v0.3.6 库还原成「v0.3.1–v0.3.5 结构」：无代际行、schema_version=3。"""
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("DELETE FROM schema_meta WHERE key = ?", (SETTING_CACHE_GENERATION_KEY,))
        conn.execute(
            "INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        conn.commit()
    finally:
        conn.close()


class LegacyDatabaseMigrationTest(unittest.IsolatedAsyncioTestCase):
    PREFIX = "szw_v036_upgrade_"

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
        # 造一份有真实权限/审计/记忆的库
        doc = self.plugin.persona_store.create_import("升级档案", CONTENT, kind="setting")
        await self.plugin.setting_index.sync(doc_ids=[doc["id"]])
        chunks = self.plugin.setting_index.db.setting_chunks_for(doc["id"])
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

    async def test_structurally_legacy_db_upgrades_additively(self):
        drop_generation(self.db_path)
        before = snapshot(self.db_path)
        self.assertNotIn(SETTING_CACHE_GENERATION_KEY, before["schema"])
        gen_before = before["schema"].get("schema_version")
        known_before = sum(1 for c in before["chunks"] if c["knowledge_status"] == "known")
        self.assertGreater(known_before, 0, "前置条件：旧库应有 known 片段")

        upgraded = Database(self.db_path)
        try:
            self.assertEqual(upgraded.get_setting_cache_generation(), 0)
        finally:
            upgraded.close()

        after = snapshot(self.db_path)
        # 只新增一行代际；schema_version 不变；其余全部逐行一致
        self.assertEqual(
            set(after["schema"]) - set(before["schema"]),
            {SETTING_CACHE_GENERATION_KEY},
            f"schema_meta 只允许新增代际行：{after['schema']}",
        )
        self.assertEqual(after["schema"]["schema_version"], gen_before)
        self.assertEqual(after["schema"]["schema_version"], str(SCHEMA_VERSION))
        self.assertEqual(after["schema"][SETTING_CACHE_GENERATION_KEY], "0")
        for key in ("documents", "chunks", "texts", "events", "memories", "meta"):
            self.assertEqual(before[key], after[key], f"{key} 在升级后发生变化")
        known_after = sum(1 for c in after["chunks"] if c["knowledge_status"] == "known")
        self.assertEqual(known_after, known_before, "升级不得改变任何片段权限（零提权）")
        self.assertTrue(all(c["chunk_uid"] for c in after["chunks"]), "chunk_uid 必须保留")

    async def test_existing_generation_is_not_reset_on_reopen(self):
        # 模拟「其他进程已经推进过代际」的库
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute(
                "INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?, '7')",
                (SETTING_CACHE_GENERATION_KEY,),
            )
            conn.commit()
        finally:
            conn.close()

        for _ in range(3):
            db = Database(self.db_path)
            try:
                self.assertEqual(db.get_setting_cache_generation(), 7, "重开不得重置代际")
            finally:
                db.close()

    async def test_plugin_upgrade_keeps_permission_boundary(self):
        drop_generation(self.db_path)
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
            # 代际存在且为 0，权限零变化，检索链路正常
            self.assertEqual(plugin.db.get_setting_cache_generation(), 0)
            result = await plugin.setting_index.search(SECRET_QUERY)
            self.assertIn(result.status, ("ok", "degraded"))
            self.assertTrue(
                [i for i in result.items if i.doc_id == self.doc_id and i.knowledge == "known"],
                "升级后既有 known 授权必须仍然有效",
            )
        finally:
            await plugin.terminate()

    @unittest.skipUnless(LEGACY_SRC and Path(LEGACY_SRC).exists(), "未提供 SZW_V036_LEGACY_DATA_DIR")
    async def test_real_legacy_data_dir_copy_upgrades(self):
        src = Path(LEGACY_SRC)
        work = self.data_dir / "legacy_copy"
        work.mkdir()
        for name in ("memory.db", "memory.db-wal", "memory.db-shm"):
            if (src / name).exists():
                shutil.copy2(src / name, work / name)
        before = snapshot(work / "memory.db")

        db = Database(work / "memory.db")
        try:
            generation = db.get_setting_cache_generation()
        finally:
            db.close()
        after = snapshot(work / "memory.db")
        self.assertIsInstance(generation, int)
        for key in ("documents", "chunks", "texts", "events", "memories", "meta"):
            self.assertEqual(before[key], after[key], f"{key} 在真实旧库升级后发生变化")
        self.assertEqual(
            sum(1 for c in after["chunks"] if c["knowledge_status"] == "known"),
            sum(1 for c in before["chunks"] if c["knowledge_status"] == "known"),
            "真实旧库升级不得提权",
        )


if __name__ == "__main__":
    unittest.main()

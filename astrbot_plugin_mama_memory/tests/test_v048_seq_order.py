"""v0.4.8 专项测试：记忆内部顺序号（新增序号 / 更新序号）与五种排序。

覆盖任务书第八节验收点：
1. 新增三条记忆，新增顺序正确
2. 修改第一条记忆，新增顺序不变
3. 最近更新排序能找到第一条
4. 确认 / 归档 / 撤销后新增顺序不变
5. 重启后序号仍正确
6. 连续新增序号唯一
7. 历史无序号记录显示为历史记录（create_seq 为空）
8. 新旧记录混合筛选、排序正确
9. 不产生新的现实时间字段或时间正文
10. 默认排序与既有记忆管理行为不变
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from astrbot_plugin_mama_memory.core.db import Database
from astrbot_plugin_mama_memory.main import SuzhiwanMemoryPlugin


def make_record(content: str, **kwargs: Any) -> dict[str, Any]:
    record = {
        "content": content,
        "category": "habit",
        "subject": "gaga",
        "knowledge_status": "told",
        "review_status": "confirmed",
        "confidence": 0.9,
        "importance": 3,
        "is_long_term": 1,
        "status": "active",
        "evidence_count": 1,
        "event_time_precision": "",
    }
    record.update(kwargs)
    return record


class SeqOrderDbTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="szw_v048_seq_")
        self.path = Path(self.tmp.name) / "memory.db"
        self.db = Database(self.path)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def add(self, content: str, **kwargs: Any) -> dict[str, Any]:
        memory_id = self.db.insert_memory(make_record(content, **kwargs))
        return self.db.get_memory(memory_id)

    # 1 + 6
    def test_new_memories_get_unique_increasing_create_seq(self) -> None:
        first = self.add("第一条：伽伽喜欢在傍晚散步。")
        second = self.add("第二条：伽伽怕黑，晚上要留小灯。")
        third = self.add("第三条：伽伽写作业前会先整理桌面。")
        seqs = [first["create_seq"], second["create_seq"], third["create_seq"]]
        self.assertTrue(all(isinstance(v, int) for v in seqs))
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(len(set(seqs)), 3)
        # 首次创建同时是第一个版本：update_seq 与 create_seq 相同
        for row in (first, second, third):
            self.assertEqual(row["update_seq"], row["create_seq"])

    def test_many_inserts_have_no_duplicate_seq(self) -> None:
        seqs = [self.add(f"批量第 {i} 条：记录一件小事。")["create_seq"] for i in range(30)]
        self.assertEqual(len(set(seqs)), 30)
        self.assertEqual(seqs, sorted(seqs))
        # 旧 rowid 排序（created_at）不受影响，仍可正常使用
        legacy = self.db.list_memories(limit=5, order="created_at DESC")
        self.assertEqual(len(legacy["items"]), 5)

    # 2
    def test_update_keeps_create_seq_and_bumps_update_seq(self) -> None:
        first = self.add("第一条：伽伽喜欢傍晚散步。")
        self.add("第二条：伽伽怕黑。")
        before = dict(first)
        updated = self.db.update_memory(
            first["id"], {"content": "第一条：伽伽喜欢傍晚沿着河边散步。"}
        )
        self.assertEqual(updated["create_seq"], before["create_seq"])
        self.assertGreater(updated["update_seq"], before["update_seq"])
        # 新增顺序完全不变
        order = self.db.list_memories(limit=10, order="create_seq ASC")["items"]
        self.assertEqual(order[0]["id"], first["id"])

    # 3
    def test_recent_update_order_finds_modified_memory(self) -> None:
        first = self.add("第一条：伽伽喜欢傍晚散步。")
        self.add("第二条：伽伽怕黑。")
        self.add("第三条：伽伽写作业前整理桌面。")
        self.db.update_memory(first["id"], {"content": "第一条：伽伽喜欢傍晚在河边散步。"})
        desc = self.db.list_memories(limit=10, order="update_seq DESC")["items"]
        self.assertEqual(desc[0]["id"], first["id"])
        asc = self.db.list_memories(limit=10, order="update_seq ASC")["items"]
        self.assertEqual(asc[-1]["id"], first["id"])
        # 新增顺序仍是第一条最早
        create_asc = self.db.list_memories(limit=10, order="create_seq ASC")["items"]
        self.assertEqual(create_asc[0]["id"], first["id"])

    # 4
    def test_status_operations_do_not_touch_sequences(self) -> None:
        first = self.add("第一条：伽伽喜欢傍晚散步。")
        created_seq = first["create_seq"]
        updated_seq = first["update_seq"]
        # 归档
        archived = self.db.update_memory(first["id"], {"status": "archived"})
        self.assertEqual(archived["create_seq"], created_seq)
        self.assertEqual(archived["update_seq"], updated_seq)
        # 撤销归档（恢复有效）
        restored = self.db.update_memory(first["id"], {"status": "active"})
        self.assertEqual(restored["create_seq"], created_seq)
        self.assertEqual(restored["update_seq"], updated_seq)
        # 确认（审核状态）
        confirmed = self.db.update_memory(first["id"], {"review_status": "confirmed"})
        self.assertEqual(confirmed["create_seq"], created_seq)
        self.assertEqual(confirmed["update_seq"], updated_seq)
        # 软删除与恢复
        self.assertTrue(self.db.delete_memory(first["id"]))
        self.assertTrue(self.db.restore_memory(first["id"]))
        after = self.db.get_memory(first["id"])
        self.assertEqual(after["create_seq"], created_seq)
        self.assertEqual(after["update_seq"], updated_seq)

    def test_external_caller_cannot_override_sequences(self) -> None:
        first = self.add("第一条：伽伽喜欢傍晚散步。")
        hijacked = self.db.update_memory(
            first["id"], {"create_seq": 999, "update_seq": 999, "review_status": "confirmed"}
        )
        self.assertEqual(hijacked["create_seq"], first["create_seq"])
        self.assertEqual(hijacked["update_seq"], first["update_seq"])

    # 5
    def test_sequences_survive_restart(self) -> None:
        first = self.add("第一条：伽伽喜欢傍晚散步。")
        second = self.add("第二条：伽伽怕黑。")
        self.db.close()
        reopened = Database(self.path)
        try:
            again_first = reopened.get_memory(first["id"])
            again_second = reopened.get_memory(second["id"])
            self.assertEqual(again_first["create_seq"], first["create_seq"])
            self.assertEqual(again_second["create_seq"], second["create_seq"])
            third = reopened.insert_memory(make_record("第三条：伽伽写作业前整理桌面。"))
            third_row = reopened.get_memory(third)
            self.assertGreater(third_row["create_seq"], second["create_seq"])
            self.assertEqual(len({again_first["create_seq"], again_second["create_seq"], third_row["create_seq"]}), 3)
        finally:
            reopened.close()
        # 让 tearDown 的 close 不重复报错
        self.db = Database(self.path)

    def test_reopen_does_not_duplicate_columns_or_backfill(self) -> None:
        self.add("第一条：伽伽喜欢傍晚散步。")
        self.db.close()
        for _ in range(2):
            reopened = Database(self.path)
            columns = [
                row["name"]
                for row in reopened.conn.execute("PRAGMA table_info(memories)").fetchall()
            ]
            self.assertEqual(columns.count("create_seq"), 1)
            self.assertEqual(columns.count("update_seq"), 1)
            reopened.close()
        self.db = Database(self.path)

    # 7
    def test_legacy_rows_stay_unordered_and_sort_last(self) -> None:
        legacy_id = self.db.insert_memory(make_record("旧版本遗留：伽伽小时候住在外婆家。"))
        self.db.conn.execute(
            "UPDATE memories SET create_seq = NULL, update_seq = NULL WHERE id = ?",
            (legacy_id,),
        )
        self.db.conn.commit()
        new_first = self.add("新记录一：伽伽最近开始练琴。")
        new_second = self.add("新记录二：伽伽最近喜欢喝热牛奶。")
        self.assertIsNone(self.db.get_memory(legacy_id)["create_seq"])

        for order in ("create_seq DESC", "create_seq ASC", "update_seq DESC", "update_seq ASC"):
            items = self.db.list_memories(limit=10, order=order)["items"]
            self.assertEqual(items[-1]["id"], legacy_id, f"{order} 应把历史记录排到末尾")
            self.assertEqual(len(items), 3)
        newest = self.db.list_memories(limit=10, order="create_seq DESC")["items"]
        self.assertEqual(newest[0]["id"], new_second["id"])
        self.assertEqual(newest[1]["id"], new_first["id"])

    # 8
    def test_mixed_records_with_filters_and_order(self) -> None:
        legacy_id = self.db.insert_memory(make_record("旧记录：伽伽小时候住在外婆家。"))
        self.db.conn.execute(
            "UPDATE memories SET create_seq = NULL, update_seq = NULL WHERE id = ?",
            (legacy_id,),
        )
        self.db.conn.commit()
        habit = self.add("习惯：伽伽每天睡前要听一会儿雨声。")
        study = self.add("学习：伽伽这周在补数学错题。", category="study")
        self.db.update_memory(habit["id"], {"content": "习惯：伽伽每天睡前都要听一会儿雨声。"})

        study_items = self.db.list_memories(category="study", limit=10, order="create_seq DESC")["items"]
        self.assertEqual([item["id"] for item in study_items], [study["id"]])

        active_items = self.db.list_memories(
            status="active", limit=10, order="update_seq DESC"
        )["items"]
        self.assertEqual(active_items[0]["id"], habit["id"])
        self.assertEqual(active_items[-1]["id"], legacy_id)
        self.assertEqual(len(active_items), 3)

        # 历史记录被归档后不应混进「有效」筛选
        self.db.update_memory(legacy_id, {"status": "archived"})
        active_after = self.db.list_memories(status="active", limit=10, order="update_seq DESC")["items"]
        self.assertEqual([item["id"] for item in active_after], [habit["id"], study["id"]])

    # 10
    def test_default_order_is_still_importance(self) -> None:
        low = self.add("低重要度但最新：伽伽今天买了新发夹。", importance=1)
        high = self.add("高重要度：伽伽对花生过敏。", importance=5)
        items = self.db.list_memories(limit=10)["items"]
        self.assertEqual(items[0]["id"], high["id"])
        self.assertEqual(items[1]["id"], low["id"])

    # 9
    def test_sequences_do_not_write_real_world_time(self) -> None:
        created = self.add("新增：伽伽把围巾借给了同学。")
        self.db.update_memory(created["id"], {"content": "新增：伽伽把红色围巾借给了同学。"})
        row = self.db.get_memory(created["id"])
        for field in ("recorded_at", "updated_at", "created_at"):
            self.assertEqual(row[field] or "", "")
        self.assertNotIn("20", row["content"])
        # 序号字段是整数，不是时间戳
        self.assertLess(row["create_seq"], 10_000)
        self.assertLess(row["update_seq"], 10_000)


class SeqOrderStoreTest(unittest.IsolatedAsyncioTestCase):
    """走真实 MemoryStore / 插件路径，确认确认 / 归档 / 撤销不改新增序号。"""

    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="szw_v048_store_")
        os.environ["SUZHIWAN_DATA_DIR"] = self.tmp.name
        self.plugin = SuzhiwanMemoryPlugin(_FakeContext(), {"owner_ids": "0", "prod_platform_ids": "dafeiyu", "test_platform_ids": "dafeiyu2", "extraction_max_per_hour": 0})
        await self.plugin.initialize()
        self.assertTrue(self.plugin._initialized)
        if self.plugin._setting_task is not None:
            await self.plugin._setting_task
        self.store = self.plugin.memory_store

    async def asyncTearDown(self) -> None:
        await self.plugin.terminate()
        self.tmp.cleanup()

    async def test_store_confirm_archive_restore_keep_create_seq(self) -> None:
        first, first_status = await self.store.create(
            {"content": "伽伽喜欢傍晚在小区里散步。", "category": "habit", "subject": "gaga"},
            tenant_key="dafeiyu",
        )
        self.assertEqual(first_status, "created")
        second, _ = await self.store.create(
            {"content": "伽伽怕黑，睡觉要留一盏小灯。", "category": "habit", "subject": "gaga"},
            tenant_key="dafeiyu",
        )
        created_seq = first["create_seq"]
        self.assertGreater(second["create_seq"], created_seq)

        confirmed = await self.store.update(first["id"], {"review_status": "confirmed"}, reindex=False, tenant_key="dafeiyu")
        self.assertEqual(confirmed["create_seq"], created_seq)

        archived = await self.store.update(first["id"], {"status": "archived"}, reindex=False, tenant_key="dafeiyu")
        self.assertEqual(archived["create_seq"], created_seq)

        restored = await self.store.update(first["id"], {"status": "active"}, reindex=False, tenant_key="dafeiyu")
        self.assertEqual(restored["create_seq"], created_seq)

        content_updated = await self.store.update(
            first["id"], {"content": "伽伽喜欢傍晚沿着河边散步。"}, reindex=False, tenant_key="dafeiyu"
        )
        self.assertEqual(content_updated["create_seq"], created_seq)
        self.assertGreater(content_updated["update_seq"], created_seq)

    async def test_duplicate_merge_does_not_bump_update_seq(self) -> None:
        first, _ = await self.store.create(
            {"content": "伽伽睡前要喝一杯温牛奶。", "category": "habit", "subject": "gaga"},
            tenant_key="dafeiyu",
        )
        created_seq = first["create_seq"]
        merged, status = await self.store.create(
            {"content": "伽伽睡前要喝一杯温牛奶。", "category": "habit", "subject": "gaga"},
            tenant_key="dafeiyu",
        )
        self.assertEqual(status, "duplicate")
        self.assertEqual(merged["id"], first["id"])
        self.assertEqual(merged["create_seq"], created_seq)
        self.assertEqual(merged["update_seq"], created_seq)
        self.assertGreater(merged["evidence_count"], first["evidence_count"])


class _FakeContext:
    def register_web_api(self, route, handler, methods, desc):  # noqa: D401
        return None

    async def get_using_provider_async(self, umo, locale="zh-CN"):
        return None


class LegacyDatabaseMigrationTest(unittest.TestCase):
    """模拟 v0.4.7 旧库（没有两列）升级：加列成功、旧行保持 NULL、可重复打开。"""

    def test_open_old_db_without_seq_columns(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="szw_v048_migrate_")
        path = Path(tmp.name) / "memory.db"
        try:
            conn = sqlite3.connect(str(path))
            conn.executescript(
                """
                CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                INSERT INTO schema_meta(key, value) VALUES ('schema_version', '3');
                CREATE TABLE memories (
                    id TEXT PRIMARY KEY,
                    category TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    content TEXT NOT NULL,
                    normalized TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    event_time TEXT,
                    event_time_precision TEXT,
                    recorded_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    source_message TEXT,
                    source_message_id TEXT,
                    source_session TEXT,
                    knowledge_status TEXT NOT NULL,
                    knowledge_source TEXT,
                    known_at TEXT,
                    confidence REAL NOT NULL,
                    importance INTEGER NOT NULL DEFAULT 3,
                    is_long_term INTEGER NOT NULL DEFAULT 0,
                    expires_at TEXT,
                    review_status TEXT NOT NULL,
                    status TEXT NOT NULL,
                    supersedes_id TEXT,
                    superseded_by TEXT,
                    observable_cues TEXT,
                    tags TEXT,
                    extraction_id TEXT,
                    evidence_count INTEGER NOT NULL DEFAULT 1,
                    embedding_model TEXT,
                    embedding_dim INTEGER,
                    created_at TEXT NOT NULL
                );
                INSERT INTO memories(
                    id, category, subject, content, normalized, content_hash,
                    recorded_at, updated_at, knowledge_status, confidence, importance,
                    is_long_term, review_status, status, evidence_count, created_at
                ) VALUES (
                    'legacy1', 'habit', 'gaga', '旧库记忆：伽伽小时候住在外婆家。', '旧库记忆',
                    'hash1', '', '', 'told', 0.9, 3, 1, 'confirmed', 'active', 1, ''
                );
                """
            )
            conn.commit()
            conn.close()

            db = Database(path)
            try:
                columns = [row["name"] for row in db.conn.execute("PRAGMA table_info(memories)").fetchall()]
                self.assertIn("create_seq", columns)
                self.assertIn("update_seq", columns)
                legacy = db.get_memory("legacy1")
                self.assertIsNone(legacy["create_seq"])
                self.assertIsNone(legacy["update_seq"])
                self.assertEqual(legacy["content"], "旧库记忆：伽伽小时候住在外婆家。")

                new_id = db.insert_memory(make_record("升级后新增：伽伽开始养多肉。"))
                new_row = db.get_memory(new_id)
                self.assertIsInstance(new_row["create_seq"], int)
                items = db.list_memories(limit=10, order="create_seq DESC")["items"]
                self.assertEqual(items[0]["id"], new_id)
                self.assertEqual(items[-1]["id"], "legacy1")
            finally:
                db.close()

            # 重复打开：列不重复、旧数据不变
            again = Database(path)
            try:
                self.assertIsNone(again.get_memory("legacy1")["create_seq"])
                self.assertEqual(again.get_memory("legacy1")["content"], "旧库记忆：伽伽小时候住在外婆家。")
            finally:
                again.close()
        finally:
            tmp.cleanup()


class PageApiOrderParamTest(unittest.IsolatedAsyncioTestCase):
    """真实 HTTP 参数链路：memories/list?order=... 能被后端正确应用并返回序号字段。"""

    async def asyncSetUp(self) -> None:
        from quart import Quart

        from astrbot_plugin_mama_memory.core.page_api import PageAPI

        self.tmp = tempfile.TemporaryDirectory(
            prefix="szw_v048_api_", ignore_cleanup_errors=True
        )
        self.db = Database(Path(self.tmp.name) / "memory.db")
        self.add("一：伽伽喜欢傍晚散步。", importance=2)
        self.add("二：伽伽怕黑。", importance=5)
        third = self.add("三：伽伽写作业前整理桌面。", importance=3)
        self.db.update_memory(third, {"content": "三：伽伽写作业前会先整理桌面。"})
        self.app = Quart("szw_test")
        api = PageAPI(SimpleNamespace(db=self.db))
        self.app.add_url_rule("/list", "list", api.memories_list, methods=["GET"])
        self.client = self.app.test_client()

    async def asyncTearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def add(self, content: str, **kwargs: Any) -> str:
        return self.db.insert_memory(make_record(content, **kwargs))

    async def fetch(self, order: str) -> list[dict[str, Any]]:
        resp = await self.client.get(f"/list?order={order}")
        payload = await resp.get_json()
        self.assertEqual(payload["status"], "ok")
        return payload["data"]["items"]

    async def test_order_param_desc_and_asc(self) -> None:
        desc = await self.fetch("create_seq DESC")
        self.assertEqual(desc[0]["content"], "三：伽伽写作业前会先整理桌面。")
        asc = await self.fetch("create_seq ASC")
        self.assertEqual(asc[0]["content"], "一：伽伽喜欢傍晚散步。")
        by_update = await self.fetch("update_seq DESC")
        self.assertEqual(by_update[0]["content"], "三：伽伽写作业前会先整理桌面。")
        for item in desc:
            self.assertIn("create_seq", item)
            self.assertIn("update_seq", item)

    async def test_default_and_unknown_order_fall_back_to_importance(self) -> None:
        default = await self.fetch("importance DESC")
        self.assertEqual(default[0]["content"], "二：伽伽怕黑。")
        unknown = await self.fetch("bogus DESC")
        self.assertEqual(unknown[0]["content"], "二：伽伽怕黑。")


if __name__ == "__main__":
    unittest.main()

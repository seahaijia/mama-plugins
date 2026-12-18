"""v0.4.8-fix 定点回归：①重复写入相同内容不再推进 update_seq；②历史记忆的新增/更新顺序分离。

对应任务书两处问题：
- 问题一：update_memory 必须逐字段比较库里的旧值，值没变就不分配新 update_seq。
- 问题二：create_seq 为空但 update_seq 有值的历史记忆，新增顺序未知、更新顺序已知，
  既要能被「最近更新」正确排序，也不能被伪造「已修改」或回填 create_seq。
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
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


class RewriteDoesNotBumpSeqTest(unittest.TestCase):
    """问题一：只有内容真的变了才推进 update_seq。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(
            prefix="szw_v048fix_seq_", ignore_cleanup_errors=True
        )
        self.path = Path(self.tmp.name) / "memory.db"
        self.db = Database(self.path)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def add(self, content: str, **kwargs: Any) -> dict[str, Any]:
        memory_id = self.db.insert_memory(make_record(content, **kwargs))
        return self.db.get_memory(memory_id)

    def test_rewriting_identical_content_keeps_update_seq(self) -> None:
        row = self.add("伽伽喜欢傍晚在小区里散步。")
        base_create, base_update = row["create_seq"], row["update_seq"]
        # 调用方把整份内容原样再写一遍（模拟页面「保存」未改任何字段）
        after = self.db.update_memory(
            row["id"],
            {
                "content": "伽伽喜欢傍晚在小区里散步。",
                "category": row["category"],
                "subject": row["subject"],
                "importance": row["importance"],
                "is_long_term": row["is_long_term"],
                "observable_cues": row["observable_cues"],
                "tags": row["tags"],
                "event_time": row["event_time"],
                "event_time_precision": row["event_time_precision"],
            },
        )
        self.assertEqual(after["create_seq"], base_create)
        self.assertEqual(after["update_seq"], base_update)

    def test_rewriting_identical_content_twice_still_no_bump(self) -> None:
        row = self.add("伽伽怕黑，睡觉要留小灯。")
        base = row["update_seq"]
        for _ in range(3):
            again = self.db.update_memory(row["id"], {"content": row["content"]})
            self.assertEqual(again["update_seq"], base)

    def test_empty_string_equals_null_for_optional_text(self) -> None:
        row = self.add("伽伽写作业前会先整理桌面。")
        base = row["update_seq"]
        after = self.db.update_memory(
            row["id"],
            {"observable_cues": "", "event_time": None, "event_time_precision": ""},
        )
        self.assertEqual(after["update_seq"], base)

    def test_bool_and_int_forms_are_not_a_change(self) -> None:
        row = self.add("伽伽每天睡前听一会儿雨声。")
        base = row["update_seq"]
        after = self.db.update_memory(row["id"], {"is_long_term": True, "importance": "3"})
        self.assertEqual(after["update_seq"], base)

    def test_content_change_bumps_once(self) -> None:
        row = self.add("伽伽喜欢傍晚散步。")
        base_create, base_update = row["create_seq"], row["update_seq"]
        after = self.db.update_memory(row["id"], {"content": "伽伽喜欢傍晚沿着河边散步。"})
        self.assertEqual(after["create_seq"], base_create)
        self.assertEqual(after["update_seq"], base_update + 1)

    def test_other_content_field_change_bumps(self) -> None:
        row = self.add("伽伽这周在补数学错题。", category="study")
        base = row["update_seq"]
        for field, value in (
            ("importance", 5),
            ("tags", '["学习"]'),
            ("observable_cues", "作业本上有改错痕迹"),
            ("event_time", "上周"),
        ):
            before = self.db.get_memory(row["id"])
            after = self.db.update_memory(row["id"], {field: value})
            self.assertGreater(
                after["update_seq"], before["update_seq"], f"{field} 变化应推进 update_seq"
            )
        self.assertGreater(self.db.get_memory(row["id"])["update_seq"], base)

    def test_multiple_content_fields_bump_only_once(self) -> None:
        row = self.add("伽伽最近开始练琴。")
        base_create, base_update = row["create_seq"], row["update_seq"]
        after = self.db.update_memory(
            row["id"],
            {
                "content": "伽伽最近开始练琴，每天 20 分钟。",
                "importance": 4,
                "tags": '["习惯","练琴"]',
                "observable_cues": "琴谱摊在桌上",
            },
        )
        self.assertEqual(after["create_seq"], base_create)
        self.assertEqual(after["update_seq"], base_update + 1, "一次操作只能推进一次")

    def test_status_operations_never_bump(self) -> None:
        row = self.add("伽伽喜欢把围巾借给同学。")
        base_create, base_update = row["create_seq"], row["update_seq"]
        for fields in (
            {"status": "archived"},
            {"status": "active"},
            {"review_status": "confirmed"},
            {"review_status": "rejected"},
        ):
            after = self.db.update_memory(row["id"], fields)
            self.assertEqual(after["create_seq"], base_create)
            self.assertEqual(after["update_seq"], base_update)
        self.db.delete_memory(row["id"])
        self.db.restore_memory(row["id"])
        final = self.db.get_memory(row["id"])
        self.assertEqual(final["create_seq"], base_create)
        self.assertEqual(final["update_seq"], base_update)

    def test_create_seq_constant_across_many_updates(self) -> None:
        row = self.add("伽伽喜欢吃草莓。")
        create_seq = row["create_seq"]
        for index in range(5):
            self.db.update_memory(row["id"], {"content": f"伽伽喜欢吃草莓（第 {index} 次改写）。"})
            self.db.update_memory(row["id"], {"status": "archived"})
            self.db.update_memory(row["id"], {"status": "active"})
            self.assertEqual(self.db.get_memory(row["id"])["create_seq"], create_seq)


class LegacyNormalizedNoBumpTest(unittest.TestCase):
    """旧库 memory.normalized 为空串：补派生字段不算内容修改。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(
            prefix="szw_v048fix_legacy_", ignore_cleanup_errors=True
        )
        self.db = Database(Path(self.tmp.name) / "memory.db")

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_legacy_empty_normalized_same_content_does_not_bump(self) -> None:
        memory_id = self.db.insert_memory(make_record("旧库记忆：伽伽小时候住在外婆家。"))
        # 模拟 v0.4.7 及更早的存量行：没有序号、派生字段为空
        self.db.conn.execute(
            "UPDATE memories SET create_seq = NULL, update_seq = NULL, normalized = '', content_hash = '' WHERE id = ?",
            (memory_id,),
        )
        self.db.conn.commit()
        after = self.db.update_memory(memory_id, {"content": "旧库记忆：伽伽小时候住在外婆家。"})
        self.assertIsNone(after["create_seq"])
        self.assertIsNone(after["update_seq"], "正文没变时不得给历史记录凭空补 update_seq")


class LegacyOrderingTest(unittest.TestCase):
    """问题二的后端契约：新增顺序未知、更新顺序已知。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(
            prefix="szw_v048fix_order_", ignore_cleanup_errors=True
        )
        self.path = Path(self.tmp.name) / "memory.db"
        self.db = Database(self.path)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _add(self, content: str, **kwargs: Any) -> dict[str, Any]:
        return self.db.get_memory(self.db.insert_memory(make_record(content, **kwargs)))

    def test_legacy_with_update_seq_participates_in_recent_update_order(self) -> None:
        legacy = self._add("旧库：伽伽小时候住在外婆家。")
        self.db.conn.execute(
            "UPDATE memories SET create_seq = NULL WHERE id = ?", (legacy["id"],)
        )
        self.db.conn.commit()
        newer = self._add("新记录：伽伽最近开始练琴。")
        untouched = self._add("新记录：伽伽喜欢热牛奶。")
        # 升级后这条历史记忆内容才被改过 → 只有 update_seq，且是最新一次更新
        self.db.update_memory(legacy["id"], {"content": "旧库：伽伽小时候住在外婆家，院里有一棵枣树。"})
        legacy_after = self.db.get_memory(legacy["id"])
        self.assertIsNone(legacy_after["create_seq"], "不得回填 create_seq")
        self.assertIsNotNone(legacy_after["update_seq"])
        self.assertGreater(legacy_after["update_seq"], untouched["update_seq"])

        desc = [item["id"] for item in self.db.list_memories(limit=10, order="update_seq DESC")["items"]]
        self.assertEqual(desc[0], legacy["id"], "最近更新应把刚被改过的历史记忆排在最前")
        self.assertEqual(set(desc), {legacy["id"], newer["id"], untouched["id"]})

        asc = [item["id"] for item in self.db.list_memories(limit=10, order="update_seq ASC")["items"]]
        self.assertEqual(asc[-1], legacy["id"])
        self.assertNotIn(
            None,
            [item["update_seq"] for item in self.db.list_memories(limit=10, order="update_seq DESC")["items"]],
            "本用例三条都应有 update_seq",
        )

        # 新增顺序仍然未知：按 create_seq 排序时它必须垫底
        create_desc = [
            item["id"] for item in self.db.list_memories(limit=10, order="create_seq DESC")["items"]
        ]
        self.assertEqual(create_desc[-1], legacy["id"])
        self.assertEqual(create_desc[0], untouched["id"])

    def test_legacy_without_any_seq_stays_last_and_null(self) -> None:
        legacy = self._add("旧库：伽伽小时候很怕打雷。")
        self.db.conn.execute(
            "UPDATE memories SET create_seq = NULL, update_seq = NULL WHERE id = ?", (legacy["id"],)
        )
        self.db.conn.commit()
        self._add("新记录：伽伽现在敢一个人睡。")
        for order in ("create_seq DESC", "create_seq ASC", "update_seq DESC", "update_seq ASC"):
            items = self.db.list_memories(limit=10, order=order)["items"]
            self.assertEqual(items[-1]["id"], legacy["id"], f"{order} 应把顺序未知的记录垫底")
        row = self.db.get_memory(legacy["id"])
        self.assertIsNone(row["create_seq"])
        self.assertIsNone(row["update_seq"], "没有更新过的历史记录不得伪造 update_seq")

    def test_reopen_keeps_legacy_null_seq(self) -> None:
        legacy = self._add("旧库：伽伽小时候在外婆家长大。")
        self.db.conn.execute(
            "UPDATE memories SET create_seq = NULL WHERE id = ?", (legacy["id"],)
        )
        self.db.conn.commit()
        self.db.update_memory(legacy["id"], {"content": "旧库：伽伽小时候在外婆家长大，院子里有枣树。"})
        expected = self.db.get_memory(legacy["id"])["update_seq"]
        self.db.close()
        reopened = Database(self.path)
        try:
            row = reopened.get_memory(legacy["id"])
            self.assertIsNone(row["create_seq"])
            self.assertEqual(row["update_seq"], expected)
        finally:
            reopened.close()
        self.db = Database(self.path)


class _FakeContext:
    def register_web_api(self, route, handler, methods, desc):
        return None

    async def get_using_provider_async(self, umo, locale="zh-CN"):
        return None


class StoreRewriteTest(unittest.IsolatedAsyncioTestCase):
    """走真实 MemoryStore.update：页面保存同一份正文不得推进 update_seq。"""

    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(
            prefix="szw_v048fix_store_", ignore_cleanup_errors=True
        )
        os.environ["SUZHIWAN_DATA_DIR"] = self.tmp.name
        self.plugin = SuzhiwanMemoryPlugin(_FakeContext(), {"owner_ids": "0", "prod_platform_ids": "dafeiyu", "test_platform_ids": "dafeiyu2", "extraction_max_per_hour": 0})
        await self.plugin.initialize()
        if self.plugin._setting_task is not None:
            await self.plugin._setting_task
        self.store = self.plugin.memory_store

    async def asyncTearDown(self) -> None:
        await self.plugin.terminate()
        self.tmp.cleanup()

    async def test_store_saving_identical_fields_does_not_bump(self) -> None:
        memory, _ = await self.store.create(
            {"content": "伽伽睡前要喝一杯温牛奶。", "category": "habit", "subject": "gaga"},
            tenant_key="dafeiyu",
        )
        base_create, base_update = memory["create_seq"], memory["update_seq"]
        after = await self.store.update(
            memory["id"],
            {
                "content": memory["content"],
                "category": memory["category"],
                "subject": memory["subject"],
                "importance": memory["importance"],
                "review_status": memory["review_status"],
            },
            reindex=False,
            tenant_key="dafeiyu",
        )
        self.assertEqual(after["create_seq"], base_create)
        self.assertEqual(after["update_seq"], base_update)

    async def test_store_real_edit_bumps_once(self) -> None:
        memory, _ = await self.store.create(
            {"content": "伽伽喜欢在阳台上晒太阳。", "category": "habit", "subject": "gaga"},
            tenant_key="dafeiyu",
        )
        base = memory["update_seq"]
        after = await self.store.update(
            memory["id"], {"content": "伽伽喜欢在阳台的躺椅上晒太阳。"}, reindex=False, tenant_key="dafeiyu"
        )
        self.assertEqual(after["create_seq"], memory["create_seq"])
        self.assertEqual(after["update_seq"], base + 1)


if __name__ == "__main__":
    unittest.main()

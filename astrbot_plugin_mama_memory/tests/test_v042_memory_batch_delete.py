"""v0.4.2：记忆库批量删除（只读副作用的软删除 + 审计）。

覆盖：
- 一次删除多条，只删选中的；
- id 去重、无效 id 单独报告；
- 空选择 / 非法参数 / 超量请求被拒；
- 单条失败不拖累其他条目；
- 批量删除后仍可逐条撤销恢复；
- 单条删除接口行为不变；
- 前端入口（按钮、全选、count）存在且调用新接口。
"""

from __future__ import annotations

import os
import tempfile
import unittest
from typing import Any
from unittest.mock import patch

from astrbot_plugin_mama_memory.core import page_api as page_api_module
from astrbot_plugin_mama_memory.main import SuzhiwanMemoryPlugin
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class FakeContext:
    def __init__(self) -> None:
        self.routes: list[tuple[str, list[str], str]] = []

    def register_web_api(self, route, handler, methods, desc):
        self.routes.append((route, methods, desc))

    async def get_using_provider_async(self, umo, locale="zh-CN"):
        return None


class FakeRequest:
    def __init__(self, args=None, json_data=None) -> None:
        self.args = args or {}
        self._json = json_data

    async def get_json(self, silent=True):
        return self._json


class BatchDeleteBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="szw_v042_")
        os.environ["SUZHIWAN_DATA_DIR"] = self.tmp.name
        self.plugin = SuzhiwanMemoryPlugin(
            FakeContext(), {"owner_ids": "1035014622", "extraction_max_per_hour": 0,
                            "prod_platform_ids": "dafeiyu", "test_platform_ids": "dafeiyu2",
                            "persona_owner_ids": "1035014622"}
        )
        await self.plugin.initialize()
        self.assertTrue(self.plugin._initialized)
        if self.plugin._setting_task is not None:
            await self.plugin._setting_task
        self.db = self.plugin.db
        self.store = self.plugin.memory_store

    async def asyncTearDown(self) -> None:
        await self.plugin.terminate()
        self.tmp.cleanup()

    async def call(self, handler, args=None, json_data=None):
        old = page_api_module.request
        page_api_module.request = FakeRequest(args, json_data)
        try:
            return await handler()
        finally:
            page_api_module.request = old

    async def seed(self, content: str, category: str = "habit") -> str:
        memory, _action = await self.store.create(
            {
                "content": content,
                "category": category,
                "subject": "gaga",
                "knowledge_status": "told",
                "review_status": "confirmed",
                "confidence": 0.9,
                "is_long_term": True,
            },
            index=False,
            tenant_key="dafeiyu",
        )
        return memory["id"]

    async def batch_delete(self, ids: Any):
        return await self.call(
            self.plugin.page_api.memories_batch_delete, json_data={"ids": ids, "tenant_key": "dafeiyu"}
        )


class MemoryBatchDeleteTest(BatchDeleteBase):
    async def test_deletes_only_selected(self):
        keep = await self.seed("周末喜欢睡到自然醒")
        first = await self.seed("晚上十一点前一定要关灯")
        second = await self.seed("早上起床先喝一杯温水")
        version_before = self.store.version

        data = await self.batch_delete([first, second])

        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["data"]["deleted"], 2)
        self.assertEqual(sorted(data["data"]["deleted_ids"]), sorted([first, second]))
        self.assertEqual(data["data"]["missing"], [])
        self.assertEqual(data["data"]["failed"], [])
        self.assertEqual(self.db.get_memory(keep)["status"], "active")
        self.assertEqual(self.db.get_memory(first)["status"], "deleted")
        self.assertEqual(self.db.get_memory(second)["status"], "deleted")
        self.assertEqual(self.store.version, version_before + 2)

        listing = self.db.list_memories(status="active")
        self.assertEqual(listing["total"], 1)
        self.assertEqual([row["id"] for row in listing["items"]], [keep])

    async def test_delete_is_audited_and_restorable(self):
        memory_id = await self.seed("洗完澡会把浴室地拖干")
        await self.batch_delete([memory_id])

        actions = [row["action"] for row in self.db.list_history(memory_id)]
        self.assertIn("delete", actions)

        restored = await self.call(
            self.plugin.page_api.memories_restore, json_data={"id": memory_id, "tenant_key": "dafeiyu"}
        )
        self.assertEqual(restored["status"], "ok")
        self.assertTrue(restored["data"]["restored"])
        self.assertEqual(self.db.get_memory(memory_id)["status"], "active")

    async def test_ids_are_deduped_and_missing_reported(self):
        first = await self.seed("周三晚上会看老电影")
        data = await self.batch_delete([first, first, "  ", "no-such-id"])
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["data"]["deleted"], 1)
        self.assertEqual(data["data"]["deleted_ids"], [first])
        self.assertEqual(data["data"]["missing"], ["no-such-id"])
        self.assertEqual(self.db.get_memory(first)["status"], "deleted")

    async def test_empty_or_invalid_payload_rejected(self):
        for payload in ({"ids": []}, {"ids": "abc"}, {}):
            data = await self.call(
                self.plugin.page_api.memories_batch_delete, json_data=payload
            )
            self.assertEqual(data["status"], "error", payload)

    async def test_batch_limit(self):
        ids = [f"id-{index}" for index in range(201)]
        data = await self.batch_delete(ids)
        self.assertEqual(data["status"], "error")
        self.assertIn("200", data["message"])

    async def test_one_failure_does_not_block_others(self):
        first = await self.seed("看电影时不吃东西")
        bad = await self.seed("洗完手会擦干台面")
        third = await self.seed("雨天出门会带伞")

        original_delete = self.store.delete

        def flaky(memory_id, *, actor="user", tenant_key="dafeiyu"):
            if memory_id == bad:
                raise RuntimeError("模拟写库失败")
            return original_delete(memory_id, actor=actor, tenant_key=tenant_key)

        with patch.object(self.store, "delete", side_effect=flaky):
            data = await self.batch_delete([first, bad, third])

        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["data"]["deleted"], 2)
        self.assertEqual([item["id"] for item in data["data"]["failed"]], [bad])
        self.assertIn("模拟写库失败", data["data"]["failed"][0]["error"])
        self.assertEqual(self.db.get_memory(first)["status"], "deleted")
        self.assertEqual(self.db.get_memory(bad)["status"], "active")
        self.assertEqual(self.db.get_memory(third)["status"], "deleted")

    async def test_single_delete_endpoint_unchanged(self):
        memory_id = await self.seed("从不把手机带进卧室")
        first = await self.call(
            self.plugin.page_api.memories_delete, json_data={"id": memory_id, "tenant_key": "dafeiyu"}
        )
        self.assertEqual(first["status"], "ok")
        self.assertTrue(first["data"]["deleted"])
        second = await self.call(
            self.plugin.page_api.memories_delete, json_data={"id": "no-such-id", "tenant_key": "dafeiyu"}
        )
        self.assertFalse(second["data"]["deleted"])


class MemoryBatchDeleteFrontendTest(unittest.TestCase):
    def test_page_has_selection_entry_points(self):
        html = (ROOT / "pages" / "memory" / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="btn-mem-batch-delete"', html)
        self.assertIn('id="mem-check-all"', html)
        self.assertIn('id="mem-selected"', html)
        self.assertIn("<th class=\"check-cell\">", html)

    def test_script_wires_batch_delete(self):
        js = (ROOT / "pages" / "memory" / "app.js").read_text(encoding="utf-8")
        self.assertIn('api("memories/batch_delete"', js)
        self.assertIn("memSelected: new Set()", js)
        self.assertIn("renderMemorySelection()", js)
        self.assertIn("toggleMemoryPageSelection(", js)
        self.assertIn("batchDeleteMemories(", js)
        # 勾选跨页保留，但筛选/搜索时必须清空，避免误删看不到的条目。
        self.assertIn("state.memSelected.clear();", js)


if __name__ == "__main__":
    unittest.main()

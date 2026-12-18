"""FIX-02：正式租户白名单失败关闭专项测试。

所有用例都走 `MemoryStore` 的正式写入路径（create/update/delete/restore/
grant_knowledge/merge_duplicate/supersede/mark_observation），不直接测试
辅助函数，也不 mock 校验结果。
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import PropertyMock, patch

from astrbot_plugin_mama_memory.core import identity as identity_module
from astrbot_plugin_mama_memory.core.memory import MemoryValidationError
from astrbot_plugin_mama_memory.core.settings import Settings
from astrbot_plugin_mama_memory.core.textutil import content_hash
from astrbot_plugin_mama_memory.main import SuzhiwanMemoryPlugin

PROD = "dafeiyu"
TEST = "dafeiyu2"
OWNER = "1035014622"


class FakeContext:
    def __init__(self) -> None:
        self.routes = []

    def register_web_api(self, route, handler, methods, desc):
        self.routes.append((route, methods, desc))

    async def get_using_provider_async(self, umo, locale="zh-CN"):
        return None


def record(content: str, tenant: str) -> dict:
    return {
        "id": None,
        "content": content,
        "normalized": content,
        "content_hash": content_hash(content),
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
        "tenant_key": tenant,
    }


class TenantWhitelistFailClosedTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmpdirs: list[tempfile.TemporaryDirectory] = []
        self.plugins: list[SuzhiwanMemoryPlugin] = []

    async def asyncTearDown(self) -> None:
        for plugin in self.plugins:
            try:
                await plugin.terminate()
            except Exception:
                pass
        for tmp in self.tmpdirs:
            tmp.cleanup()

    async def new_plugin(self, config: dict) -> SuzhiwanMemoryPlugin:
        tmp = tempfile.TemporaryDirectory(prefix="szw_fix02_")
        self.tmpdirs.append(tmp)
        os.environ["SUZHIWAN_DATA_DIR"] = tmp.name
        plugin = SuzhiwanMemoryPlugin(FakeContext(), config)
        await plugin.initialize()
        self.plugins.append(plugin)
        return plugin

    async def assert_create_rejected(self, plugin: SuzhiwanMemoryPlugin, tenant: str) -> None:
        before = plugin.db.conn.execute("SELECT COUNT(*) AS c FROM memories").fetchone()["c"]
        with self.assertRaises(MemoryValidationError):
            await plugin.memory_store.create(
                {"content": "白名单失败关闭测试记忆。", "category": "habit", "subject": "gaga"},
                tenant_key=tenant,
            )
        after = plugin.db.conn.execute("SELECT COUNT(*) AS c FROM memories").fetchone()["c"]
        self.assertEqual(after, before)

    async def test_f01_empty_whitelist_rejects_create(self):
        plugin = await self.new_plugin({})
        await self.assert_create_rejected(plugin, PROD)

    async def test_f02_malformed_whitelist_rejects_create(self):
        plugin = await self.new_plugin({"prod_platform_ids": "*,   "})
        await self.assert_create_rejected(plugin, PROD)

    async def test_f03_config_read_exception_rejects_create(self):
        plugin = await self.new_plugin(
            {
                "prod_platform_ids": PROD,
                "test_platform_ids": TEST,
                "persona_owner_ids": OWNER,
            }
        )
        with patch.object(
            Settings,
            "prod_platform_ids",
            new_callable=PropertyMock,
            side_effect=RuntimeError("whitelist read boom"),
        ):
            await self.assert_create_rejected(plugin, PROD)

    async def test_f04_config_parse_exception_rejects_create(self):
        plugin = await self.new_plugin(
            {
                "prod_platform_ids": PROD,
                "test_platform_ids": TEST,
                "persona_owner_ids": OWNER,
            }
        )
        with patch.object(
            identity_module,
            "parse_platform_ids",
            side_effect=RuntimeError("whitelist parse boom"),
        ):
            await self.assert_create_rejected(plugin, PROD)

    async def test_f05_valid_whitelist_allows_create_and_update(self):
        plugin = await self.new_plugin(
            {
                "prod_platform_ids": PROD,
                "test_platform_ids": TEST,
                "persona_owner_ids": OWNER,
            }
        )
        memory, action = await plugin.memory_store.create(
            {"content": "合法正式租户记忆。", "category": "habit", "subject": "gaga"},
            tenant_key=PROD,
        )
        self.assertEqual(action, "created")
        self.assertEqual(memory["tenant_key"], PROD)
        updated = await plugin.memory_store.update(
            memory["id"], {"content": "合法正式租户更新。"}, tenant_key=PROD
        )
        self.assertIsNotNone(updated)
        self.assertEqual(updated["content"], "合法正式租户更新。")

    async def test_f06_test_tenant_rejected(self):
        plugin = await self.new_plugin(
            {
                "prod_platform_ids": PROD,
                "test_platform_ids": TEST,
                "persona_owner_ids": OWNER,
            }
        )
        await self.assert_create_rejected(plugin, TEST)

    async def test_f07_unknown_tenant_rejected(self):
        plugin = await self.new_plugin(
            {
                "prod_platform_ids": PROD,
                "test_platform_ids": TEST,
                "persona_owner_ids": OWNER,
            }
        )
        await self.assert_create_rejected(plugin, "unknown-tenant")

    async def test_f08_arbitrary_nonempty_tenant_cannot_bypass_empty_whitelist(self):
        plugin = await self.new_plugin({})
        await self.assert_create_rejected(plugin, "any-non-empty-tenant")

    async def test_f09_empty_whitelist_blocks_all_other_write_methods(self):
        plugin = await self.new_plugin({})
        first_id = plugin.db.insert_memory(record("第一条正式记忆。", PROD))
        second_id = plugin.db.insert_memory(record("第二条正式记忆。", PROD))
        first = plugin.db.get_memory(first_id)
        second = plugin.db.get_memory(second_id)

        calls = [
            lambda: plugin.memory_store.update(
                first_id, {"content": "篡改"}, tenant_key=PROD
            ),
            lambda: plugin.memory_store.delete(first_id, tenant_key=PROD),
            lambda: plugin.memory_store.restore(first_id, tenant_key=PROD),
            lambda: plugin.memory_store.grant_knowledge(
                first_id, "told", tenant_key=PROD
            ),
            lambda: plugin.memory_store.merge_duplicate(
                first, second, tenant_key=PROD
            ),
            lambda: plugin.memory_store.supersede(
                first_id, second_id, tenant_key=PROD
            ),
            lambda: plugin.memory_store.mark_observation(
                first_id, "观察到伽伽在窗边", tenant_key=PROD
            ),
        ]
        for call in calls:
            with self.assertRaises(MemoryValidationError):
                result = call()
                if hasattr(result, "__await__"):
                    await result

        self.assertEqual(plugin.db.get_memory(first_id)["content"], "第一条正式记忆。")
        self.assertEqual(plugin.db.get_memory(first_id)["status"], "active")
        self.assertEqual(plugin.db.get_memory(second_id)["status"], "active")


if __name__ == "__main__":
    unittest.main()
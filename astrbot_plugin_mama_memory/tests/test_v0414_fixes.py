"""v0.4.14 专项回归：管理页记忆写入必须携带 tenant_key（修复「删除记忆」报错）。

P1-0 身份隔离后，后台记忆写接口要求请求体显式携带 tenant_key；
旧前端从未传过，导致删除/批量删除/新增/编辑/恢复/知情授权全部失败。
本文件验证：
- `/overview` 暴露 write_tenants（正式平台 ID 列表）；
- 带 tenant_key 的删除/批量删除/恢复可以正常工作；
- 不带 tenant_key 仍按原样拒绝（隔离语义不回退）；
- 前端 6 个记忆写接口都经由 withTenant 包装。
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from astrbot_plugin_mama_memory.core import page_api as page_api_module
from astrbot_plugin_mama_memory.main import SuzhiwanMemoryPlugin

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


class PageWriteTenantBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="szw_v0414_")
        os.environ["SUZHIWAN_DATA_DIR"] = self.tmp.name
        self.plugin = SuzhiwanMemoryPlugin(
            FakeContext(),
            {
                "owner_ids": "1035014622",
                "extraction_max_per_hour": 0,
                "prod_platform_ids": "dafeiyu",
                "test_platform_ids": "dafeiyu2",
                "persona_owner_ids": "1035014622",
            },
        )
        await self.plugin.initialize()
        self.assertTrue(self.plugin._initialized)
        if self.plugin._setting_task is not None:
            await self.plugin._setting_task
        self.store = self.plugin.memory_store

    async def asyncTearDown(self) -> None:
        await self.plugin.terminate()
        self.tmp.cleanup()

    async def call(self, handler, args=None, json_data=None):
        old = getattr(page_api_module, "request", None)
        page_api_module.request = FakeRequest(args, json_data)
        try:
            return await handler()
        finally:
            page_api_module.request = old

    async def seed(self, content: str, tenant: str = "dafeiyu") -> str:
        memory, _action = await self.store.create(
            {
                "content": content,
                "category": "habit",
                "subject": "gaga",
                "knowledge_status": "told",
                "review_status": "confirmed",
                "confidence": 0.9,
                "is_long_term": True,
            },
            index=False,
            tenant_key=tenant,
        )
        return memory["id"]


class PageWriteTenantTest(PageWriteTenantBase):
    async def test_overview_exposes_write_tenants(self):
        resp = await self.call(self.plugin.page_api.overview)
        self.assertEqual(resp["status"], "ok")
        self.assertEqual(resp["data"]["write_tenants"], ["dafeiyu"])

    async def test_delete_and_restore_with_tenant_key(self):
        mid = await self.seed("晚饭后习惯散步十分钟")
        deleted = await self.call(
            self.plugin.page_api.memories_delete,
            json_data={"id": mid, "tenant_key": "dafeiyu"},
        )
        self.assertEqual(deleted["status"], "ok", deleted)
        self.assertFalse(deleted["data"]["deleted"] is None)

        restored = await self.call(
            self.plugin.page_api.memories_restore,
            json_data={"id": mid, "tenant_key": "dafeiyu"},
        )
        self.assertEqual(restored["status"], "ok", restored)

        again = await self.call(
            self.plugin.page_api.memories_delete,
            json_data={"id": mid, "tenant_key": "dafeiyu"},
        )
        self.assertEqual(again["status"], "ok", again)

    async def test_batch_delete_with_tenant_key(self):
        first = await self.seed("睡前要把书桌收拾干净")
        second = await self.seed("早上不喝冰的")
        resp = await self.call(
            self.plugin.page_api.memories_batch_delete,
            json_data={"ids": [first, second], "tenant_key": "dafeiyu"},
        )
        self.assertEqual(resp["status"], "ok", resp)
        self.assertEqual(resp["data"]["deleted"], 2)

    async def test_missing_tenant_still_rejected(self):
        mid = await self.seed("周末喜欢去旧书店")
        resp = await self.call(self.plugin.page_api.memories_delete, json_data={"id": mid})
        self.assertNotEqual(resp["status"], "ok")
        self.assertIn("tenant_key", str(resp.get("message") or resp))

    async def test_frontend_all_memory_writes_carry_tenant(self):
        js = (ROOT / "pages" / "memory" / "app.js").read_text(encoding="utf-8")
        self.assertIn("function withTenant(", js)
        self.assertIn("write_tenants", js)
        for endpoint in (
            "memories/create",
            "memories/update",
            "memories/delete",
            "memories/restore",
            "memories/batch_delete",
            "memories/knowledge",
        ):
            self.assertIn(f'api("{endpoint}"', js)
        self.assertEqual(js.count("withTenant("), 7, "withTenant 定义 1 处 + 6 个写接口各 1 处")
        self.assertNotIn('body: { id }', js)


if __name__ == "__main__":
    unittest.main()
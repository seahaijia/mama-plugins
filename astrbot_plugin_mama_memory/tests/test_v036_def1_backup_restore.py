"""v0.3.6 DEF-1 专项测试：备份恢复后设定检索缓存必须立即失效。

方法学：
- 走**真实产品路径** `PageAPI.backup_restore()` → `BackupManager.restore()`：
  真实创建 ZIP 备份、真实关闭/替换/重新打开 SQLite 文件，不 mock 数据库；
- 场景严格按任务书：备份时目标片段为 gated → 恢复前授权为 known →
  构建旧缓存（秘密可注入）→ 执行备份恢复 → 库内回到 gated →
  **不做任何其他权限修改**，立即检索；
- 断言对象：真实 `search()` 结果、真实 `Injector.build()` 的 System Prompt、
  全新 sqlite3 连接的磁盘状态与审计记录。
"""

from __future__ import annotations

import unittest

from _v036_common import (  # noqa: E402
    CONTENT,
    NORMAL,
    NORMAL_QUERY,
    SECRET,
    SECRET_QUERY,
    V036Base,
)

from astrbot_plugin_mama_memory.core import page_api as page_api_module  # noqa: E402
from astrbot_plugin_mama_memory.core.setting_index import (  # noqa: E402
    resolve_chunk_knowledge,
)
from _v036_common import FakeRequest  # noqa: E402


class BackupRestoreCacheTest(V036Base):
    PREFIX = "szw_v036_def1_"

    def effective(self, doc_id: str, chunk_index: int) -> str:
        """片段**生效**的知情状态（inherit 按文档策略解析后的结果）。"""
        doc = self.db.get_document(doc_id)
        self.assertIsNotNone(doc)
        chunk = next(
            c for c in self.db.setting_chunks_for(doc_id) if int(c["chunk_index"]) == int(chunk_index)
        )
        return resolve_chunk_knowledge(doc, chunk)

    def effective_known_count(self, doc_id: str) -> int:
        doc = self.db.get_document(doc_id)
        return sum(
            1
            for chunk in self.db.setting_chunks_for(doc_id)
            if resolve_chunk_knowledge(doc, chunk) == "known"
        )

    async def call(self, handler, json_data=None):
        old = page_api_module.request
        page_api_module.request = FakeRequest(json_data=json_data)
        try:
            return await handler()
        finally:
            page_api_module.request = old

    async def test_restore_invalidates_setting_cache(self):
        # ---------- 1) 备份前：秘密 gated、普通内容 known ----------
        doc = await self.import_indexed("DEF-1｜备份恢复档案", CONTENT)
        secret_chunk = self.chunk_of(doc["id"], SECRET)
        normal_chunk = self.chunk_of(doc["id"], NORMAL)
        self.assertEqual(
            self.effective(doc["id"], secret_chunk["chunk_index"]),
            "gated",
            "导入档案的秘密片段默认必须解析为 gated",
        )
        self.assertTrue(
            self.grant(doc["id"], normal_chunk["chunk_index"], "known", "备份前的正常授权")
        )
        created = await self.call(self.plugin.page_api.backup_create, {"label": "def1"})
        self.assertEqual(created["status"], "ok")
        backup_name = created["data"]["name"]

        # ---------- 2) 恢复前：把秘密授权为 known 并构建旧缓存 ----------
        granted = await self.call(
            self.plugin.page_api.settings_grant,
            {"doc_id": doc["id"], "chunk_index": secret_chunk["chunk_index"], "knowledge": "known"},
        )
        self.assertEqual(granted["status"], "ok")
        self.assertTrue(granted["data"]["result"]["ok"])
        self.assertEqual(
            self.effective(doc["id"], secret_chunk["chunk_index"]),
            "known",
        )
        before_search = await self.index.search(SECRET_QUERY)
        self.assertTrue(
            [
                i
                for i in before_search.items
                if SECRET in i.text and i.knowledge == "known"
            ],
            "前置条件：授权后秘密必须已进入旧缓存",
        )
        self.assertIn(SECRET, await self.inject(SECRET_QUERY, "def1-before"))
        self.assertGreater(self.index._cache_version, -1, "前置条件：旧缓存已构建")

        # ---------- 3) 真实恢复 ----------
        restored = await self.call(self.plugin.page_api.backup_restore, {"name": backup_name})
        self.assertEqual(restored["status"], "ok", f"恢复失败：{restored}")
        self.assertEqual(restored["data"]["restored"], backup_name)

        # ---------- 4) 库内回到 gated；缓存立即失效且未提前重建 ----------
        self.assertEqual(
            self.effective(doc["id"], secret_chunk["chunk_index"]),
            "gated",
            "恢复后片段权限必须回到备份时的 gated",
        )
        self.assertEqual(
            self.effective(doc["id"], normal_chunk["chunk_index"]),
            "known",
            "备份前已 known 的普通片段必须保持 known",
        )
        self.assertEqual(
            self.effective_known_count(doc["id"]), 1, "恢复不得产生额外 known 提权"
        )
        self.assertEqual(
            self.index._cache_version,
            -1,
            "恢复完成后必须先失效（不得在数据库就绪前/后提前重建）",
        )
        # 注意：恢复后代际值可能与本进程内存中记录的值**恰好相同**（备份就是
        # 刚刚创建的），所以 DEF-1 不能只靠代际比较，必须在恢复流程里显式
        # invalidate()。此处不断言数值差异，只断言缓存已被显式作废。

        # ---------- 5) 不做其他修改，立即检索 ----------
        result = await self.index.search(SECRET_QUERY)
        self.assertIn(result.status, ("ok", "degraded"))
        leaked = [
            i for i in result.items if i.doc_id == doc["id"] and SECRET in i.text and i.knowledge == "known"
        ]
        self.assertFalse(leaked, "恢复后不得返回恢复前的 known 旧快照")
        prompt = await self.inject(SECRET_QUERY, "def1-after")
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
        self.assertIn(NORMAL, await self.inject(NORMAL_QUERY, "def1-after-normal"))

        # 审计记录完整：备份中的授权审计保留，恢复前的临时授权审计被回滚到备份快照
        audit = self.disk_audit(doc["id"])
        self.assertTrue(
            any(a["evidence"] == "备份前的正常授权" for a in audit),
            f"备份内的审计记录丢失：{audit}",
        )
        self.assertFalse(
            any(
                a["chunk_index"] == secret_chunk["chunk_index"]
                and a["to_status"] == "known"
                for a in audit
            ),
            "恢复后不应残留恢复前的临时 known 授权审计",
        )

    async def test_failed_restore_is_not_reported_as_success(self):
        doc = await self.import_indexed("DEF-1｜恢复失败档案", CONTENT)
        secret_chunk = self.chunk_of(doc["id"], SECRET)
        status_before = self.disk_chunk(doc["id"], secret_chunk["chunk_index"])[
            "knowledge_status"
        ]

        for bad in ("backup_不存在.zip", "../../memory.db", "memory.db", ""):
            with self.subTest(name=bad):
                response = await self.call(self.plugin.page_api.backup_restore, {"name": bad})
                self.assertEqual(response["status"], "error", f"非法备份名必须报错：{bad}")
                # 失败不得改变权限状态
                self.assertEqual(
                    self.disk_chunk(doc["id"], secret_chunk["chunk_index"])[
                        "knowledge_status"
                    ],
                    status_before,
                )
        # 失败后检索链路仍然正常
        result = await self.index.search(SECRET_QUERY)
        self.assertIn(result.status, ("ok", "degraded"))


if __name__ == "__main__":
    unittest.main()

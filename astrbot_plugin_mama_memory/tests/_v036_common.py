"""v0.3.6 专项测试公共设施。

原则（沿用 v0.3.1–v0.3.5）：
- 只使用 %TEMP% 下的独立数据目录与独立 memory.db，绝不触碰正式数据；
- 断言对象是真实产品代码路径的结果（search 结果 / Injector 生成的 System Prompt），
  不是内存字段或 mock；
- 磁盘状态一律用**全新 sqlite3 连接**直读，避免只看到本连接的未提交视图。
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from astrbot_plugin_mama_memory.main import SuzhiwanMemoryPlugin  # noqa: E402

# 秘密内容：只在明确授权为 known 时允许进入 System Prompt。
SECRET = "幼儿园汇演"
SECRET_TEXT = (
    "伽伽七岁时在幼儿园汇演上被老师当众批评，这件事她从未告诉苏知晚。"
)
SECRET_QUERY = "你小时候在幼儿园汇演上发生过什么"

# 与秘密无关的普通内容：用于验证「正常授权内容仍可检索/注入」。
NORMAL = "烤饼干"
NORMAL_TEXT = "周末上午苏知晚会带伽伽在厨房烤饼干，黄油味会飘满整个一楼。"
NORMAL_QUERY = "周末在厨房烤饼干"

CONTENT = (
    "# v0.3.6 缓存一致性\n\n## 日常\n\n苏知晚每天早上六点半起床，先给伽伽煮一碗小米粥。\n\n"
    f"## 秘密\n\n{SECRET_TEXT}\n\n"
    f"## 日常二\n\n{NORMAL_TEXT}\n"
)


class FakeContext:
    def __init__(self) -> None:
        self.routes: list[tuple[str, list[str], str]] = []

    def register_web_api(self, route, handler, methods, desc):
        self.routes.append((route, methods, desc))

    async def get_using_provider_async(self, *args, **kwargs):
        return None


class FakeRequest:
    """page_api 的 request 替身（与既有测试一致）。"""

    def __init__(self, args=None, json_data=None) -> None:
        self.args = args or {}
        self._json = json_data

    async def get_json(self, silent=True):
        return self._json


class V036Base(unittest.IsolatedAsyncioTestCase):
    PREFIX = "szw_v036_"

    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix=self.PREFIX)
        os.environ["SUZHIWAN_DATA_DIR"] = self.tmp.name
        self.plugin = SuzhiwanMemoryPlugin(
            FakeContext(), {"owner_ids": "0", "extraction_max_per_hour": 0}
        )
        await self.plugin.initialize()
        self.assertTrue(self.plugin._initialized, "插件初始化失败")
        if self.plugin._setting_task is not None:
            await self.plugin._setting_task
        self.index = self.plugin.setting_index
        self.db = self.plugin.db
        self.data_dir = Path(self.tmp.name)

    async def asyncTearDown(self) -> None:
        try:
            await self.plugin.terminate()
        finally:
            os.environ.pop("SUZHIWAN_DATA_DIR", None)
            self.tmp.cleanup()

    # ---------- 磁盘直读（全新连接，只看已提交状态）----------
    def disk(self, sql: str, params: tuple = ()) -> list[dict]:
        conn = sqlite3.connect(f"file:{self.data_dir / 'memory.db'}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in conn.execute(sql, params)]
        finally:
            conn.close()

    def disk_chunk(self, doc_id: str, chunk_index: int) -> dict | None:
        rows = self.disk(
            "select chunk_index, knowledge_status, text from setting_chunks "
            "where doc_id = ? and chunk_index = ?",
            (doc_id, int(chunk_index)),
        )
        return rows[0] if rows else None

    def disk_known_count(self, doc_id: str) -> int:
        rows = self.disk(
            "select count(*) as c from setting_chunks "
            "where doc_id = ? and knowledge_status = 'known'",
            (doc_id,),
        )
        return int(rows[0]["c"]) if rows else 0

    def disk_audit(self, doc_id: str) -> list[dict]:
        return self.disk(
            "select chunk_index, from_status, to_status, evidence, actor "
            "from setting_knowledge_events where doc_id = ? order by id",
            (doc_id,),
        )

    def disk_generation(self) -> int:
        rows = self.disk(
            "select value from schema_meta where key = 'setting_cache_generation'"
        )
        self.assertTrue(rows, "schema_meta 缺少 setting_cache_generation")
        return int(rows[0]["value"])

    # ---------- 真实索引/授权 ----------
    async def import_indexed(self, title: str, content: str, kind: str = "setting") -> dict:
        doc = self.plugin.persona_store.create_import(title, content, kind=kind)
        report = await self.index.sync(doc_ids=[doc["id"]])
        self.assertEqual(report.get("failed"), 0, f"索引失败：{report}")
        return doc

    def chunk_of(self, doc_id: str, needle: str) -> dict:
        chunk = next(
            (c for c in self.db.setting_chunks_for(doc_id) if needle in c["text"]),
            None,
        )
        self.assertIsNotNone(chunk, f"文档 {doc_id} 中找不到包含 {needle!r} 的片段")
        return chunk

    def grant(self, doc_id: str, chunk_index: int, knowledge: str, evidence: str) -> bool:
        return self.index.grant_chunk(
            doc_id, int(chunk_index), knowledge=knowledge, evidence=evidence
        )

    async def inject(self, query: str, umo: str) -> str:
        result = await self.plugin.injector.build(
            query=query, umo=umo, persona_id="苏知晚"
        )
        return result.text

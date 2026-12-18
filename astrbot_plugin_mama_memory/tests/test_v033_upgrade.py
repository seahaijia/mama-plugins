"""v0.3.3 升级兼容性：真实 v0.3.2 数据库副本的增量升级验证。

v0.3.3 为纯代码修复（Schema 保持 3，无任何表/列/索引变更）；「升级」即用
v0.3.3 代码打开 v0.3.2 数据库。通过环境变量 SZW_V032_DATA_DIR 指向真实
v0.3.2 数据目录的只读副本后，逐项比对：

- documents（id/kind/title/policy/hash/长度）
- setting_chunks（chunk_uid、knowledge_status、content_hash、正文 SHA-1）
- document_versions、setting_knowledge_events（授权与审计全字段）
- memories、setting_index_meta、schema_version

任何字段变化都视为失败；权限只允许不变或更保守（known 数量不得增加）。
未提供副本时跳过（不会伪造数据）。
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

from astrbot_plugin_mama_memory import __version__
from astrbot_plugin_mama_memory.main import SuzhiwanMemoryPlugin

SRC = (
    Path(os.environ.get("SZW_V032_DATA_DIR", "")).expanduser()
    if os.environ.get("SZW_V032_DATA_DIR")
    else None
)


class FakeContext:
    def register_web_api(self, *args, **kwargs):
        return None

    async def get_using_provider_async(self, *args, **kwargs):
        return None


def snapshot(db_path: Path) -> dict:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    def rows(sql: str):
        return [dict(row) for row in conn.execute(sql)]

    data = {
        "schema": rows("select key, value from schema_meta order by key"),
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
        "versions": rows(
            "select id, document_id, content_hash, note, length(content) as content_length, created_at "
            "from document_versions order by id"
        ),
        "events": rows(
            "select doc_id, chunk_index, old_chunk_uid, new_chunk_uid, from_status, to_status, "
            "evidence, actor, created_at from setting_knowledge_events order by id"
        ),
        "memories": rows(
            "select id, content_hash, knowledge_status, review_status, status from memories order by id"
        ),
        "meta": rows("select * from setting_index_meta order by doc_id"),
    }
    for row in data["texts"]:
        row["sha1"] = hashlib.sha1(row.pop("text").encode("utf-8")).hexdigest()
    return data


@unittest.skipUnless(SRC and SRC.exists(), "未提供 SZW_V032_DATA_DIR（v0.3.2 数据目录只读副本）")
class UpgradeTest(unittest.IsolatedAsyncioTestCase):
    async def test_upgrade_preserves_every_row(self):
        tmp = tempfile.mkdtemp(prefix="szw_v033_upgrade_")
        dst = Path(tmp)
        try:
            for name in ("memory.db", "memory.db-wal", "memory.db-shm"):
                if (SRC / name).exists():
                    shutil.copy2(SRC / name, dst / name)
            for sub in ("persona", "backups", "exports", "logs"):
                if (SRC / sub).exists():
                    shutil.copytree(SRC / sub, dst / sub)

            before = snapshot(dst / "memory.db")
            self.assertGreater(len(before["chunks"]), 0, "v0.3.2 副本应包含真实片段")

            os.environ["SUZHIWAN_DATA_DIR"] = tmp
            plugin = SuzhiwanMemoryPlugin(
                FakeContext(), {"owner_ids": "0", "extraction_max_per_hour": 0}
            )
            await plugin.initialize()
            if plugin._setting_task is not None:
                await plugin._setting_task
            await plugin.terminate()

            after = snapshot(dst / "memory.db")
            self.assertEqual(__version__, "0.4.0")
            self.assertEqual(
                {row["key"]: row["value"] for row in after["schema"]}["schema_version"], "3"
            )
            for key in ("documents", "chunks", "texts", "versions", "events", "memories", "meta"):
                self.assertEqual(before[key], after[key], f"{key} 在升级后发生变化")

            self.assertTrue(all(c["chunk_uid"] for c in after["chunks"]))
            known_before = sum(1 for c in before["chunks"] if c["knowledge_status"] == "known")
            known_after = sum(1 for c in after["chunks"] if c["knowledge_status"] == "known")
            self.assertLessEqual(known_after, known_before, "升级不得提高片段知情权限")
        finally:
            os.environ.pop("SUZHIWAN_DATA_DIR", None)
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()

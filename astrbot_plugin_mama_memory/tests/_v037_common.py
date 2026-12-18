"""v0.3.7 专项测试公共设施（DEF-4 事务健康 / DEF-5 恢复接口缓存失效与代际防碰撞）。

原则与 v0.3.6 一致：
- 只使用 %TEMP% 下的独立数据目录与独立 memory.db，绝不触碰正式数据；
- 断言对象是真实产品路径的结果（真实 ZIP 备份、真实文件替换、真实 search、
  真实 Injector System Prompt），不是内存字段或 mock；
- 「磁盘状态 / 事务状态 / 锁状态」一律用**独立 sqlite3 连接**验证，
  避免只看到本连接的未提交视图（DEF-4 的隐式事务正是这类盲区）。
"""

from __future__ import annotations

import shutil
import sqlite3
import sys
import zipfile
from pathlib import Path
from typing import Any

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from _v036_common import (  # noqa: E402,F401
    CONTENT,
    NORMAL,
    NORMAL_QUERY,
    SECRET,
    SECRET_QUERY,
    SECRET_TEXT,
    V036Base,
    FakeRequest,
)

from astrbot_plugin_mama_memory.core.setting_index import (  # noqa: E402
    resolve_chunk_knowledge,
)


class V037Base(V036Base):
    PREFIX = "szw_v037_"

    async def call_api(self, handler, json_data=None):
        """调用真实 PageAPI 端点（只替换 request 载体，不替换处理器）。"""
        from astrbot_plugin_mama_memory.core import page_api as page_api_module

        old = page_api_module.request
        page_api_module.request = FakeRequest(json_data=json_data)
        try:
            return await handler()
        finally:
            page_api_module.request = old

    # ---------- 权限语义（必须走 resolve，不直接看列值）----------
    def effective(self, doc_id: str, chunk_index: int) -> str:
        doc = self.db.get_document(doc_id)
        self.assertIsNotNone(doc)
        chunk = next(
            c
            for c in self.db.setting_chunks_for(doc_id)
            if int(c["chunk_index"]) == int(chunk_index)
        )
        return resolve_chunk_knowledge(doc, chunk)

    def effective_known_count(self, doc_id: str) -> int:
        doc = self.db.get_document(doc_id)
        return sum(
            1
            for chunk in self.db.setting_chunks_for(doc_id)
            if resolve_chunk_knowledge(doc, chunk) == "known"
        )

    def disk_status(self, doc_id: str, chunk_index: int) -> str:
        row = self.disk_chunk(doc_id, chunk_index)
        self.assertIsNotNone(row, "磁盘上找不到目标片段")
        return str(row["knowledge_status"])

    def disk_event_status(self, doc_id: str, chunk_index: int) -> str:
        rows = self.disk(
            "select event_status from setting_chunks where doc_id = ? and chunk_index = ?",
            (doc_id, int(chunk_index)),
        )
        self.assertTrue(rows, "磁盘上找不到目标片段")
        return str(rows[0]["event_status"])

    # ---------- 事务健康 ----------
    def residual_transaction(self) -> bool:
        """当前连接是否停在未提交事务里（sqlite3 的 in_transaction）。"""
        return bool(self.db.conn.in_transaction)

    def tx_depth(self) -> int:
        return int(getattr(self.db, "_tx_depth", -1))

    def probe_other_connection(self, timeout: float = 2.0) -> dict[str, Any]:
        """独立连接探针：只读可见性 + 能否拿到 RESERVED 写锁 + 事务是否干净。

        - `read_ok`：另一连接能读到代际（WAL 已提交、无长锁）
        - `write_lock_ok`：能立刻 `BEGIN IMMEDIATE` 再回滚。
          若本进程遗留未提交事务并持有 RESERVED 锁，这里会报 database is locked。
        """
        path = self.data_dir / "memory.db"
        out: dict[str, Any] = {
            "read_ok": False,
            "write_lock_ok": False,
            "generation": None,
        }
        conn = sqlite3.connect(str(path), timeout=timeout, isolation_level=None)
        try:
            row = conn.execute(
                "select value from schema_meta where key = 'setting_cache_generation'"
            ).fetchone()
            out["read_ok"] = row is not None
            out["generation"] = int(row[0]) if row is not None and row[0] is not None else None
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("ROLLBACK")
                out["write_lock_ok"] = True
            except sqlite3.Error as exc:  # pragma: no cover - 只在缺陷复现时出现
                out["write_lock_error"] = str(exc)
        finally:
            conn.close()
        return out

    # ---------- 备份制造（真实 ZIP 文件，不 mock）----------
    def make_backup(self, label: str = "v037") -> str:
        item = self.plugin.backup.create(label=label)
        return str(item["name"])

    def make_broken_backup(self, label: str, members: dict[str, bytes]) -> str:
        """在真实备份目录里造一个「坏备份」ZIP（用于恢复失败路径）。"""
        name = f"backup_20260101_000000_{label}.zip"
        target = self.plugin.backup.backup_dir / name
        with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for arc, data in members.items():
                zf.writestr(arc, data)
        return name

    def cached_generation(self) -> int:
        """本进程 SettingIndex 当前缓存所对应的代际（-1 表示无缓存）。"""
        return int(self.index._cache_generation)

    def index_version(self) -> int:
        return int(self.index.version)

    # ---------- 独立子进程（真实跨进程）----------
    def run_child(self, mode: str, doc_id: str, chunk_index: int) -> dict[str, Any]:
        import json
        import os
        import subprocess

        env = dict(os.environ)
        env.setdefault("ASTRBOT_ROOT", str(Path(__file__).resolve().parents[2] / "astrbot"))
        script = Path(__file__).resolve().parent / "_v037_child_worker.py"
        proc = subprocess.run(
            [
                sys.executable,
                str(script),
                str(self.data_dir),
                doc_id,
                str(int(chunk_index)),
                mode,
            ],
            capture_output=True,
            text=True,
            env=env,
            timeout=300,
        )
        line = next(
            (ln for ln in proc.stdout.splitlines() if ln.startswith("CHILD_RESULT ")),
            None,
        )
        self.assertIsNotNone(
            line,
            f"子进程未返回结果：rc={proc.returncode} stdout={proc.stdout} stderr={proc.stderr}",
        )
        return json.loads(str(line)[len("CHILD_RESULT ") :])


def copy_tree(src: Path, dst: Path) -> None:
    """测试内辅助：整体复制数据目录（供跨进程用例共享同一份库文件）。"""
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(src, dst)

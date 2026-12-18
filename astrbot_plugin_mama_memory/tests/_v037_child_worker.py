"""v0.3.7 专项测试用**独立子进程**探针。

用途：
- `probe`：以真正独立的进程/连接读取恢复后的持久化代际，并尝试拿一次写锁，
  验证「恢复后代际已提交、且没有遗留 RESERVED 锁」对其他进程成立；
- `write`：在恢复后由另一进程真实提交一次权限收回（含审计），
  验证恢复没有把数据库锁占住，其他进程仍能正常写入。

约束：不导入插件对象、不复用父进程连接，只通过 `core.db.Database` 打开
父进程传入的临时目录里的 memory.db；结果以单行 `CHILD_RESULT {json}` 输出。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))
ASTRBOT_ROOT = Path(os.environ.get("ASTRBOT_ROOT") or (Path(__file__).resolve().parents[2] / "astrbot"))
sys.path.insert(0, str(ASTRBOT_ROOT))

from astrbot_plugin_mama_memory.core.db import Database  # noqa: E402


def main() -> int:
    data_dir = Path(sys.argv[1])
    doc_id = sys.argv[2]
    chunk_index = int(sys.argv[3])
    mode = sys.argv[4]

    db = Database(data_dir / "memory.db")
    out: dict[str, object] = {"mode": mode, "pid": os.getpid()}
    try:
        out["generation_before"] = db.get_setting_cache_generation()
        out["in_transaction_on_open"] = bool(db.conn.in_transaction)
        if mode == "probe":
            try:
                db.conn.execute("BEGIN IMMEDIATE")
                db.conn.execute("ROLLBACK")
                out["write_lock_ok"] = True
            except Exception as exc:  # noqa: BLE001
                out["write_lock_ok"] = False
                out["write_lock_error"] = str(exc)
        elif mode == "write":
            with db.transaction():
                changed = db.update_setting_chunk_knowledge(
                    doc_id, chunk_index, knowledge_status="gated"
                )
                db.add_setting_knowledge_event(
                    doc_id,
                    chunk_index=chunk_index,
                    from_status="known",
                    to_status="gated",
                    evidence="DEF-4 子进程恢复后写入",
                    actor="user",
                )
            out["changed"] = changed
        else:
            raise SystemExit(f"未知 mode：{mode}")

        out["generation_after"] = db.get_setting_cache_generation()
        chunk = next(
            (
                row
                for row in db.setting_chunks_for(doc_id)
                if int(row["chunk_index"]) == chunk_index
            ),
            None,
        )
        out["chunk_status"] = chunk["knowledge_status"] if chunk else None
        out["audit_count"] = len(db.list_setting_knowledge_events(doc_id, limit=500))
    finally:
        db.close()

    print("CHILD_RESULT " + json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

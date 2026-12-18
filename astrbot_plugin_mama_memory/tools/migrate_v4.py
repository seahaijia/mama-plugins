"""Schema 3 -> 4 迁移 CLI（只对数据库副本运行）。

用法（在插件根目录）：
    python -B tools/migrate_v4.py --db "D:\\copies\\memory.db" --confirm-copy

安全约束：
- 必须显式 --confirm-copy，防止误对正式库执行；
- 迁移前由 Database._migrate_v4() 自动生成 .bak-v4-<时间> 快照；
- 先 integrity_check，再检测活跃重复 content_hash，决定唯一/普通索引；
- 全部 DDL 单事务，异常整体回滚；
- 不 UPDATE 任何历史 memories 行。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))

from astrbot_plugin_mama_memory.core.db import Database  # noqa: E402


def baseline(path: Path) -> dict:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        result = {}
        version = conn.execute(
            "SELECT value FROM schema_meta WHERE key='schema_version'"
        ).fetchone()
        result["schema_version"] = version[0] if version else None
        for table in ("memories", "documents", "document_versions"):
            try:
                result[table] = conn.execute(
                    f"SELECT COUNT(*) FROM {table}"
                ).fetchone()[0]
            except sqlite3.Error:
                result[table] = None
        try:
            result["duplicate_active_hashes"] = conn.execute(
                """
                SELECT COUNT(*) FROM (
                    SELECT content_hash FROM memories
                    WHERE content_hash != '' AND status='active'
                    GROUP BY content_hash HAVING COUNT(*) > 1
                )
                """
            ).fetchone()[0]
        except sqlite3.Error:
            result["duplicate_active_hashes"] = None
        return result
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", required=True, help="数据库副本路径")
    parser.add_argument(
        "--confirm-copy",
        action="store_true",
        help="确认这是副本，不是正式 memory.db",
    )
    args = parser.parse_args()
    path = Path(args.db).expanduser().resolve()
    if not args.confirm_copy:
        print("拒绝执行：必须加 --confirm-copy，且只对数据库副本运行。", file=sys.stderr)
        return 2
    if not path.exists():
        print(f"数据库不存在：{path}", file=sys.stderr)
        return 2

    before = baseline(path)
    db = Database(path)
    report = dict(getattr(db, "migration_report", {}) or {})
    db.close()
    after = baseline(path)
    payload = {
        "db": str(path),
        "before": before,
        "after": after,
        "migration_report": report,
        "rows_preserved": {
            table: before.get(table) == after.get(table)
            for table in ("memories", "documents", "document_versions")
        },
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    ok = (
        after.get("schema_version") == "4"
        and all(payload["rows_preserved"].values())
    )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
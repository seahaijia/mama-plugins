"""独立副本迁移演练：合成 v3 数据库 → Schema 4，校验行数/哈希/索引分支。

不读取、不复制、不接触正式 memory.db；所有数据在系统临时目录生成。
用法：python -B tools/rehearse_v4.py
"""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))

from astrbot_plugin_mama_memory.core.db import Database  # noqa: E402
from astrbot_plugin_mama_memory.core.textutil import content_hash  # noqa: E402


def make_v3(path: Path, duplicate: bool = False) -> dict:
    db = Database(path)
    conn = db.conn
    conn.execute("DROP INDEX IF EXISTS ux_mem_tenant_hash")
    conn.execute("DROP INDEX IF EXISTS idx_mem_tenant_hash")
    conn.execute("DROP TABLE IF EXISTS idem_ops")
    conn.execute("DROP TABLE IF EXISTS persona_proposal_events")
    conn.execute("DROP TABLE IF EXISTS audit_events")
    conn.execute("DROP TABLE IF EXISTS memory_candidates")
    conn.execute("DROP TABLE IF EXISTS persona_proposals")
    conn.execute("ALTER TABLE memories DROP COLUMN tenant_key")
    conn.execute("ALTER TABLE documents DROP COLUMN tenant_key")
    conn.execute("ALTER TABLE document_versions DROP COLUMN actor")
    conn.execute("UPDATE schema_meta SET value='3' WHERE key='schema_version'")

    hashes = []
    for i in range(9):
        content = f"历史记忆 {i}：只做演练。"
        digest = "duplicate-hash" if duplicate and i < 2 else content_hash(content)
        hashes.append(digest)
        conn.execute(
            """
            INSERT INTO memories(
                id, category, subject, content, normalized, content_hash,
                status, event_time_precision, recorded_at, updated_at, created_at
            ) VALUES (?, 'habit', 'gaga', ?, ?, ?, 'active', '', '', '', '')
            """,
            (f"legacy-{i}", content, content, digest),
        )
    for doc_id, title in (
        ("core_persona", "核心人设"),
        ("worldview", "世界观"),
        ("relations", "人物关系"),
        ("format_rules", "表达格式"),
    ):
        content = f"# {title}\n\n演练正文，不含真实人设。"
        conn.execute(
            """
            INSERT INTO documents(
                id, kind, title, path, content, content_hash, is_active,
                priority, created_at, updated_at
            ) VALUES (?, 'setting', ?, ?, ?, ?, 1, 1, '', '')
            """,
            (doc_id, title, f"persona/{doc_id}.md", content, content_hash(content)),
        )
    conn.commit()
    snapshot = {
        "memories": conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0],
        "documents": conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0],
        "memory_hashes": hashes,
        "document_hashes": {
            row[0]: row[1]
            for row in conn.execute("SELECT id, content_hash FROM documents").fetchall()
        },
        "schema_version": "3",
    }
    db.close()
    return snapshot


def inspect(path: Path) -> dict:
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    try:
        tables = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        indexes = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        return {
            "schema_version": conn.execute(
                "SELECT value FROM schema_meta WHERE key='schema_version'"
            ).fetchone()[0],
            "memories": conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0],
            "documents": conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0],
            "memory_hashes": [
                row[0]
                for row in conn.execute(
                    "SELECT content_hash FROM memories ORDER BY id"
                ).fetchall()
            ],
            "document_hashes": {
                row["id"]: row["content_hash"]
                for row in conn.execute(
                    "SELECT id, content_hash FROM documents"
                ).fetchall()
            },
            "new_tables": sorted(
                tables
                & {
                    "persona_proposals",
                    "memory_candidates",
                    "audit_events",
                    "persona_proposal_events",
                    "idem_ops",
                }
            ),
            "memory_indexes": sorted(
                name for name in indexes if "mem_tenant_hash" in name
            ),
        }
    finally:
        conn.close()


def run_case(root: Path, name: str, duplicate: bool) -> dict:
    path = root / f"{name}.db"
    before = make_v3(path, duplicate=duplicate)
    db = Database(path)
    report = dict(getattr(db, "migration_report", {}) or {})
    db.close()
    after = inspect(path)
    return {
        "case": name,
        "before": before,
        "after": after,
        "migration_report": report,
        "rows_preserved": before["memories"] == after["memories"]
        and before["documents"] == after["documents"],
        "hashes_preserved": before["memory_hashes"] == after["memory_hashes"]
        and before["document_hashes"] == after["document_hashes"],
    }


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="szw_v4_rehearsal_") as tmp:
        root = Path(tmp)
        normal = run_case(root, "normal", duplicate=False)
        dup = run_case(root, "duplicate", duplicate=True)
        payload = {"normal": normal, "duplicate": dup}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        ok = (
            normal["rows_preserved"]
            and normal["hashes_preserved"]
            and normal["after"]["schema_version"] == "4"
            and normal["after"]["memory_indexes"] == ["ux_mem_tenant_hash"]
            and dup["rows_preserved"]
            and dup["hashes_preserved"]
            and dup["after"]["schema_version"] == "4"
            and dup["after"]["memory_indexes"] == ["idx_mem_tenant_hash"]
        )
        return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
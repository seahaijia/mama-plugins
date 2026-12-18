"""SQLite 持久层：记忆、切片向量、人格文档、日志、会话剧情状态。"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Iterator

from .constants import SCHEMA_VERSION, SETTING_CACHE_GENERATION_KEY
from .textutil import chunk_uid, now_iso

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS documents (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    path TEXT NOT NULL,
    content TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 1,
    priority INTEGER NOT NULL DEFAULT 100,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_documents_kind ON documents(kind, is_active, priority);

CREATE TABLE IF NOT EXISTS document_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id TEXT NOT NULL,
    content TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    note TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_docver_doc ON document_versions(document_id, id DESC);

CREATE TABLE IF NOT EXISTS memories (
    id TEXT PRIMARY KEY,
    category TEXT NOT NULL,
    subject TEXT NOT NULL DEFAULT 'gaga',
    content TEXT NOT NULL,
    normalized TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    event_time TEXT,
    event_time_precision TEXT NOT NULL DEFAULT 'unknown',
    recorded_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    source_message TEXT,
    source_message_id TEXT,
    source_session TEXT,
    knowledge_status TEXT NOT NULL DEFAULT 'unknown',
    knowledge_source TEXT,
    known_at TEXT,
    confidence REAL NOT NULL DEFAULT 0.5,
    importance INTEGER NOT NULL DEFAULT 3,
    is_long_term INTEGER NOT NULL DEFAULT 1,
    expires_at TEXT,
    review_status TEXT NOT NULL DEFAULT 'confirmed',
    status TEXT NOT NULL DEFAULT 'active',
    supersedes_id TEXT,
    superseded_by TEXT,
    observable_cues TEXT,
    tags TEXT,
    extraction_id TEXT,
    evidence_count INTEGER NOT NULL DEFAULT 1,
    embedding_model TEXT,
    embedding_dim INTEGER,
    create_seq INTEGER,
    update_seq INTEGER,
    created_at TEXT NOT NULL,
    script_id TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_mem_status ON memories(status, category);
CREATE INDEX IF NOT EXISTS idx_mem_hash ON memories(content_hash);
CREATE INDEX IF NOT EXISTS idx_mem_subject ON memories(subject, category);
CREATE INDEX IF NOT EXISTS idx_mem_extraction ON memories(extraction_id);
CREATE INDEX IF NOT EXISTS idx_mem_expires ON memories(expires_at);

CREATE TABLE IF NOT EXISTS memory_chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    memory_id TEXT NOT NULL,
    chunk_index INTEGER NOT NULL,
    text TEXT NOT NULL,
    vector BLOB,
    dim INTEGER,
    UNIQUE(memory_id, chunk_index)
);
CREATE INDEX IF NOT EXISTS idx_chunk_memory ON memory_chunks(memory_id);

CREATE TABLE IF NOT EXISTS memory_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    memory_id TEXT NOT NULL,
    action TEXT NOT NULL,
    before_json TEXT,
    after_json TEXT,
    actor TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_history_memory ON memory_history(memory_id, id DESC);

CREATE TABLE IF NOT EXISTS knowledge_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    memory_id TEXT NOT NULL,
    from_status TEXT,
    to_status TEXT NOT NULL,
    evidence TEXT,
    source_message_id TEXT,
    actor TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_kevent_memory ON knowledge_events(memory_id, id DESC);

CREATE TABLE IF NOT EXISTS retrieval_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session TEXT,
    persona_id TEXT,
    query TEXT,
    status TEXT NOT NULL,
    reason TEXT,
    candidates_json TEXT,
    selected_json TEXT,
    injected_text TEXT,
    latency_ms REAL,
    setting_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_retrieval_created ON retrieval_logs(id DESC);

CREATE TABLE IF NOT EXISTS extraction_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_key TEXT,
    session TEXT,
    message_id TEXT,
    user_message TEXT,
    assistant_message TEXT,
    raw_response TEXT,
    parsed_json TEXT,
    saved_json TEXT,
    status TEXT NOT NULL,
    error TEXT,
    latency_ms REAL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_extraction_created ON extraction_logs(id DESC);

CREATE TABLE IF NOT EXISTS extraction_jobs (
    job_key TEXT PRIMARY KEY,
    session TEXT,
    message_id TEXT,
    status TEXT NOT NULL,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS session_state (
    umo TEXT PRIMARY KEY,
    persona_id TEXT,
    plot_summary TEXT,
    current_scene TEXT,
    updated_at TEXT NOT NULL,
    timeline_text TEXT,
    progress_json TEXT
);

CREATE TABLE IF NOT EXISTS rate_limits (
    key TEXT PRIMARY KEY,
    window_start TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 0
);

-- ---------- v0.3.0 设定索引（与动态记忆索引完全独立） ----------
CREATE TABLE IF NOT EXISTS setting_chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id TEXT NOT NULL,
    doc_kind TEXT NOT NULL,
    doc_title TEXT NOT NULL,
    chunk_index INTEGER NOT NULL,
    heading TEXT,
    text TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    chunk_uid TEXT,
    vector BLOB,
    dim INTEGER,
    char_count INTEGER NOT NULL DEFAULT 0,
    knowledge_status TEXT NOT NULL DEFAULT 'inherit',
    observable_cues TEXT,
    event_status TEXT,
    trigger_text TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(doc_id, chunk_index)
);
CREATE INDEX IF NOT EXISTS idx_schunk_doc ON setting_chunks(doc_id, chunk_index);
CREATE INDEX IF NOT EXISTS idx_schunk_hash ON setting_chunks(content_hash);

CREATE TABLE IF NOT EXISTS setting_index_meta (
    doc_id TEXT PRIMARY KEY,
    content_hash TEXT,
    chunk_count INTEGER NOT NULL DEFAULT 0,
    vector_count INTEGER NOT NULL DEFAULT 0,
    dim INTEGER,
    status TEXT NOT NULL DEFAULT 'pending',
    error TEXT,
    indexed_at TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS setting_knowledge_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id TEXT NOT NULL,
    chunk_index INTEGER,
    old_chunk_uid TEXT,
    new_chunk_uid TEXT,
    from_status TEXT,
    to_status TEXT NOT NULL,
    evidence TEXT,
    actor TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_skevent_doc ON setting_knowledge_events(doc_id, id DESC);

-- ---------- v0.4.0 剧情自动解锁（纯增量，不改任何既有表/列/行） ----------
-- 一次「剧情结束」= 一行 run；正文落盘到 plot_runs/{run_key}.txt，库内只存路径。
CREATE TABLE IF NOT EXISTS setting_unlock_runs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    run_key       TEXT NOT NULL UNIQUE,
    plot_id       TEXT NOT NULL,
    session       TEXT,
    source        TEXT NOT NULL,
    text_hash     TEXT NOT NULL,
    text_path     TEXT,
    text_chars    INTEGER NOT NULL DEFAULT 0,
    truncated     INTEGER NOT NULL DEFAULT 0,
    degraded      INTEGER NOT NULL DEFAULT 0,
    status        TEXT NOT NULL,
    attempts      INTEGER NOT NULL DEFAULT 0,
    candidates    INTEGER NOT NULL DEFAULT 0,
    unlocked      INTEGER NOT NULL DEFAULT 0,
    error         TEXT,
    started_at    TEXT,
    finished_at   TEXT,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_surun_status
    ON setting_unlock_runs(status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_surun_plot ON setting_unlock_runs(plot_id);

-- 解锁记录以「文本组」为单位：同文片段必须整组解锁，
-- 否则下次重建索引会被 _group_decision 的保守规则降回 gated。
CREATE TABLE IF NOT EXISTS setting_unlocks (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id        TEXT NOT NULL,
    content_hash  TEXT NOT NULL,
    chunk_uid     TEXT,
    chunk_index   INTEGER,
    plot_id       TEXT NOT NULL,
    run_key       TEXT NOT NULL,
    session       TEXT,
    quote         TEXT NOT NULL,
    score         REAL,
    judge         TEXT NOT NULL DEFAULT 'llm',
    from_status   TEXT,
    to_status     TEXT NOT NULL DEFAULT 'known',
    created_at    TEXT NOT NULL,
    revoked_at    TEXT,
    UNIQUE(doc_id, content_hash, plot_id)
);
CREATE INDEX IF NOT EXISTS idx_sunlock_doc ON setting_unlocks(doc_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_sunlock_run ON setting_unlocks(run_key);

-- ---------- MAMA-MEMORY-DEV-01 正式剧本（纯增量，与 documents 人设系统完全独立） ----------
CREATE TABLE IF NOT EXISTS scripts (
    script_id       TEXT PRIMARY KEY,
    title           TEXT NOT NULL,
    persona_source  TEXT NOT NULL DEFAULT '',
    story_source    TEXT NOT NULL DEFAULT '',
    revision        INTEGER NOT NULL DEFAULT 1,
    content_hash    TEXT NOT NULL DEFAULT '',
    status          TEXT NOT NULL DEFAULT 'draft',
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    published_at    TEXT,
    disabled_at     TEXT
);
CREATE INDEX IF NOT EXISTS idx_scripts_status ON scripts(status);

CREATE TABLE IF NOT EXISTS script_versions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    script_id       TEXT NOT NULL,
    revision        INTEGER NOT NULL,
    title           TEXT NOT NULL,
    persona_source  TEXT NOT NULL,
    story_source    TEXT NOT NULL,
    content_hash    TEXT NOT NULL,
    note            TEXT,
    created_at      TEXT NOT NULL,
    UNIQUE(script_id, revision)
);
CREATE INDEX IF NOT EXISTS idx_script_versions_script
    ON script_versions(script_id, revision DESC);
"""

# P1-0 / Schema v4：五张新表与索引。只在 _migrate_v4() 的显式事务中执行；
# 全部 IF NOT EXISTS，可重复运行。memories 唯一索引按重复 hash 分支单独处理。
_SCHEMA_V4_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS persona_proposals (
      id                 TEXT PRIMARY KEY,
      tenant_key         TEXT NOT NULL,
      seq                INTEGER NOT NULL,
      doc_id             TEXT NOT NULL,
      before_text        TEXT NOT NULL,
      before_hash        TEXT NOT NULL,
      after_text         TEXT NOT NULL,
      after_hash         TEXT NOT NULL,
      reason             TEXT NOT NULL DEFAULT '',
      impact             TEXT NOT NULL DEFAULT '',
      confidence         REAL NOT NULL DEFAULT 0,
      status             TEXT NOT NULL,
      origin             TEXT NOT NULL DEFAULT 'manual',
      proposed_by        TEXT NOT NULL,
      decided_by         TEXT,
      decided_at         TEXT,
      applied_version_id INTEGER,
      created_at         TEXT NOT NULL,
      UNIQUE(tenant_key, seq)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_prop_tenant_status "
    "ON persona_proposals(tenant_key, status, id)",
    """
    CREATE TABLE IF NOT EXISTS memory_candidates (
      id               TEXT PRIMARY KEY,
      tenant_key       TEXT NOT NULL,
      content          TEXT NOT NULL,
      content_hash     TEXT NOT NULL,
      category         TEXT NOT NULL,
      subject          TEXT NOT NULL,
      knowledge_status TEXT NOT NULL,
      reason           TEXT NOT NULL DEFAULT '',
      confidence       REAL NOT NULL DEFAULT 0,
      source_refs      TEXT NOT NULL DEFAULT '[]',
      status           TEXT NOT NULL,
      memory_id        TEXT,
      message          TEXT NOT NULL DEFAULT '',
      created_at       TEXT NOT NULL,
      processed_at     TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_cand_tenant_status "
    "ON memory_candidates(tenant_key, status, created_at)",
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_cand_tenant_hash "
    "ON memory_candidates(tenant_key, content_hash)",
    """
    CREATE TABLE IF NOT EXISTS audit_events (
      id          INTEGER PRIMARY KEY AUTOINCREMENT,
      tenant_key  TEXT NOT NULL DEFAULT '',
      subject     TEXT NOT NULL DEFAULT '',
      action      TEXT NOT NULL,
      target      TEXT NOT NULL DEFAULT '',
      outcome     TEXT NOT NULL,
      code        TEXT NOT NULL DEFAULT '',
      reason_code TEXT NOT NULL DEFAULT '',
      idem_key    TEXT NOT NULL DEFAULT '',
      detail      TEXT NOT NULL DEFAULT '',
      created_at  TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_audit_tenant_time "
    "ON audit_events(tenant_key, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_audit_switch "
    "ON audit_events(action, target, id DESC)",
    """
    CREATE TABLE IF NOT EXISTS persona_proposal_events (
      event_id     INTEGER PRIMARY KEY AUTOINCREMENT,
      tenant_key   TEXT NOT NULL,
      proposal_id  TEXT NOT NULL,
      event_type   TEXT NOT NULL,
      from_status  TEXT NOT NULL DEFAULT '',
      to_status    TEXT NOT NULL,
      actor        TEXT NOT NULL DEFAULT '',
      origin       TEXT NOT NULL DEFAULT 'manual',
      applied_version_id INTEGER,
      seq          INTEGER NOT NULL DEFAULT 0,
      detail       TEXT NOT NULL DEFAULT '',
      occurred_at  TEXT NOT NULL,
      created_at   TEXT NOT NULL
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_pev_proposal_type "
    "ON persona_proposal_events(proposal_id, event_type)",
    "CREATE INDEX IF NOT EXISTS idx_pev_tenant_event "
    "ON persona_proposal_events(tenant_key, event_id)",
    """
    CREATE TABLE IF NOT EXISTS idem_ops (
      id           INTEGER PRIMARY KEY AUTOINCREMENT,
      tenant_key   TEXT NOT NULL,
      op           TEXT NOT NULL,
      idem_key     TEXT NOT NULL,
      result_code  TEXT NOT NULL,
      result_json  TEXT NOT NULL,
      subject_type TEXT NOT NULL,
      subject_id   TEXT NOT NULL,
      created_at   TEXT NOT NULL,
      UNIQUE(tenant_key, op, idem_key)
    )
    """,
]

# 注意：idx_setting_chunks_uid 依赖 chunk_uid 列，不能放在 SCHEMA_SQL 里
# （旧库首次打开时该列还不存在，executescript 会直接报错）。
# 它在 _migrate_columns() 加列之后再创建（CREATE INDEX IF NOT EXISTS，可重复执行）。

MEMORY_FIELDS = (
    "category",
    "subject",
    "content",
    "normalized",
    "content_hash",
    "event_time",
    "event_time_precision",
    "recorded_at",
    "updated_at",
    "source_message",
    "source_message_id",
    "source_session",
    "knowledge_status",
    "knowledge_source",
    "known_at",
    "confidence",
    "importance",
    "is_long_term",
    "expires_at",
    "review_status",
    "status",
    "supersedes_id",
    "superseded_by",
    "observable_cues",
    "tags",
    "extraction_id",
    "evidence_count",
    "embedding_model",
    "embedding_dim",
    "create_seq",
    "update_seq",
    "created_at",
    "script_id",
)

# v0.4.8：只有这些字段**真的变了**才算「实际内容修改」，才推进 update_seq。
# 确认/归档/撤销/软删除等状态操作不在此列，因此不会改变任何顺序号。
# 可信度单独变化也不在此列：重复提及只会抬高 confidence，不算“内容被改过”，
# 否则「最近更新」会被日常重复对话刷屏。
# normalized / content_hash 是由 content 派生的字段（旧库可能为空串），
# 不作为变更判断依据，避免“正文没变、只是补齐派生字段”被误判成修改。
_MEMORY_CONTENT_FIELDS = {
    "content",
    "category",
    "subject",
    "importance",
    "is_long_term",
    "event_time",
    "event_time_precision",
    "observable_cues",
    "tags",
}

_MEMORY_SEQ_KEY = "memory_seq"


def _memory_compare_key(value: Any) -> Any:
    """把数据库旧值与本次新值归一化成可直接比较的形式。

    - None 与空串等价（event_time / observable_cues 这类可空文本反复写空不算修改）
    - bool 按 0/1 处理（is_long_term 旧库里是 0/1，调用方可能传 True/False）
    - 数字按数值比较（"3" 与 3 不算修改）
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float)):
        return format(float(value), ".10g")
    text = str(value)
    return None if text == "" else text


def _memory_content_value_changed(old: Any, new: Any) -> bool:
    return _memory_compare_key(old) != _memory_compare_key(new)


class Database:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._tx_depth = 0
        self.conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self._init_schema()

    def _init_schema(self) -> None:
        # 第一步只建基础表（IF NOT EXISTS，不改旧表结构）。
        with self._lock, self._write():
            self.conn.executescript(SCHEMA_SQL)
        # Schema v4：租户归属 + 五张新表。版本 <4 时一次性迁移（含备份、
        # integrity_check、重复 hash 分支、单事务与回滚）。
        if self._read_schema_version() < 4:
            self._migrate_v4()
        with self._lock, self._write():
            self._migrate_columns()
            self.conn.execute(
                "INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?, ?)",
                ("schema_version", str(SCHEMA_VERSION)),
            )
            # v0.3.6（DEF-2）：持久化缓存代际标记。
            # 增量迁移：只在缺失时补一行 '0'，绝不覆盖已存在的代际
            # （覆盖会让其他进程误判缓存仍有效），也不改变任何表结构，
            # 因此 SCHEMA_VERSION 保持 3。
            self.conn.execute(
                "INSERT OR IGNORE INTO schema_meta(key, value) VALUES (?, ?)",
                (SETTING_CACHE_GENERATION_KEY, "0"),
            )
            # chunk_uid 确定性回填：只填 NULL 行，幂等，不改变任何已有值。
            self.backfill_chunk_uids()

    def _read_schema_version(self) -> int:
        try:
            row = self.conn.execute(
                "SELECT value FROM schema_meta WHERE key = 'schema_version'"
            ).fetchone()
        except sqlite3.Error:
            return 0
        if row is None:
            return 0
        try:
            return int(row["value"])
        except (TypeError, ValueError):
            return 0

    def _table_columns(self, table: str) -> set[str]:
        return {
            str(row["name"])
            for row in self.conn.execute(f"PRAGMA table_info({table})").fetchall()
        }

    def _migrate_v4(self) -> None:
        """Schema 3 -> 4：加租户归属列、建五张新表、决定记忆唯一索引分支。

        硬要求（《数据库Schema与历史数据迁移设计》§5）：
        - 迁移前用 Connection.backup() 生成快照，并对快照做 integrity_check；
        - 检测历史 content_hash 重复，决定唯一索引 / 普通索引分支；
        - 全部 DDL 在单个 BEGIN IMMEDIATE 事务内，异常整体回滚；
        - 不 UPDATE 任何历史记忆，不回填 tenant_key。
        """
        report: dict[str, Any] = {
            "from_version": self._read_schema_version(),
            "to_version": 4,
            "backup": "",
            "integrity": "",
            "duplicate_hashes": 0,
            "memory_index": "",
            "memories_before": 0,
            "documents_before": 0,
            "skipped": False,
        }
        try:
            self.conn.commit()
        except sqlite3.Error:
            pass
        integrity = self.conn.execute("PRAGMA integrity_check").fetchone()
        report["integrity"] = str(integrity[0]) if integrity else "unknown"
        if report["integrity"] != "ok":
            self.migration_report = report
            raise sqlite3.DatabaseError(
                f"数据库完整性检查失败：{report['integrity']}"
            )

        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        backup_path = self.path.with_name(f"{self.path.name}.bak-v4-{stamp}")
        try:
            dest = sqlite3.connect(str(backup_path))
            try:
                self.conn.backup(dest)
                check = dest.execute("PRAGMA integrity_check").fetchone()
                if not check or str(check[0]) != "ok":
                    raise sqlite3.DatabaseError("备份快照 integrity_check 失败")
            finally:
                dest.close()
            report["backup"] = str(backup_path)
        except Exception:
            try:
                backup_path.unlink(missing_ok=True)
            except OSError:
                pass
            self.migration_report = report
            raise

        dup_row = self.conn.execute(
            """
            SELECT COUNT(*) AS c FROM (
                SELECT content_hash FROM memories
                WHERE content_hash IS NOT NULL AND content_hash != ''
                  AND status = 'active'
                GROUP BY content_hash HAVING COUNT(*) > 1
            )
            """
        ).fetchone()
        duplicates = int(dup_row["c"] or 0) if dup_row else 0
        report["duplicate_hashes"] = duplicates

        try:
            report["memories_before"] = int(
                self.conn.execute("SELECT COUNT(*) AS c FROM memories").fetchone()["c"]
            )
            report["documents_before"] = int(
                self.conn.execute("SELECT COUNT(*) AS c FROM documents").fetchone()["c"]
            )
        except sqlite3.Error:
            pass

        columns = self._table_columns("memories")
        documents_columns = self._table_columns("documents")
        versions_columns = self._table_columns("document_versions")
        statements: list[str] = []
        if "tenant_key" not in columns:
            statements.append(
                "ALTER TABLE memories ADD COLUMN tenant_key TEXT NOT NULL DEFAULT ''"
            )
        if "script_id" not in columns:
            statements.append(
                "ALTER TABLE memories ADD COLUMN script_id TEXT NOT NULL DEFAULT ''"
            )
            statements.append(
                "CREATE INDEX IF NOT EXISTS idx_memories_script ON memories(script_id)"
            )
        if "tenant_key" not in documents_columns:
            statements.append("ALTER TABLE documents ADD COLUMN tenant_key TEXT")
        if "actor" not in versions_columns:
            statements.append(
                "ALTER TABLE document_versions ADD COLUMN actor TEXT DEFAULT ''"
            )
        statements.extend(_SCHEMA_V4_STATEMENTS)

        existing_indexes = {
            str(row["name"])
            for row in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        if duplicates:
            index_name = "idx_mem_tenant_hash"
            index_sql = (
                "CREATE INDEX IF NOT EXISTS idx_mem_tenant_hash "
                "ON memories(tenant_key, content_hash)"
            )
        else:
            index_name = "ux_mem_tenant_hash"
            index_sql = (
                "CREATE UNIQUE INDEX IF NOT EXISTS ux_mem_tenant_hash "
                "ON memories(tenant_key, content_hash) "
                "WHERE content_hash != '' AND status = 'active'"
            )
        report["memory_index"] = index_name
        if index_name not in existing_indexes:
            statements.append(index_sql)

        try:
            self.conn.execute("BEGIN IMMEDIATE")
            for statement in statements:
                self.conn.execute(statement)
            self.conn.execute(
                "INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('schema_version', '4')"
            )
            after_memories = int(
                self.conn.execute("SELECT COUNT(*) AS c FROM memories").fetchone()["c"]
            )
            after_documents = int(
                self.conn.execute("SELECT COUNT(*) AS c FROM documents").fetchone()["c"]
            )
            if after_memories != report["memories_before"] or after_documents != report["documents_before"]:
                raise sqlite3.DatabaseError("迁移前后行数不一致")
            self.conn.commit()
        except BaseException:
            self.conn.rollback()
            self.migration_report = report
            raise
        self.migration_report = report

    def _migrate_columns(self) -> None:
        """可重复执行的列迁移：只新增列，绝不删除或重建已有表。"""
        wanted = (
            ("documents", "knowledge_policy", "TEXT NOT NULL DEFAULT 'auto'"),
            ("documents", "index_enabled", "INTEGER NOT NULL DEFAULT 1"),
            ("documents", "retrieval_enabled", "INTEGER NOT NULL DEFAULT 1"),
            ("retrieval_logs", "setting_json", "TEXT NOT NULL DEFAULT '{}'"),
            # v0.3.1：片段稳定标识与审计链字段（可空列，旧行保持 NULL，由回填逻辑补齐）。
            ("setting_chunks", "chunk_uid", "TEXT"),
            ("setting_knowledge_events", "old_chunk_uid", "TEXT"),
            ("setting_knowledge_events", "new_chunk_uid", "TEXT"),
            # v0.4.8：记忆内部顺序号（新增序号 / 更新序号）。旧行保持 NULL，视为「历史记录」。
            ("memories", "create_seq", "INTEGER"),
            ("memories", "update_seq", "INTEGER"),
            # v0.4.13：可编辑的「当前时间线」与三格主线进度（上一件 / 现在 / 下一件）。
            ("session_state", "timeline_text", "TEXT"),
            ("session_state", "progress_json", "TEXT"),
            # v1.1.0：剧本维度记忆隔离与来源标记。
            ("memories", "script_id", "TEXT NOT NULL DEFAULT ''"),
        )
        for table, column, decl in wanted:
            existing = {
                row["name"]
                for row in self.conn.execute(f"PRAGMA table_info({table})").fetchall()
            }
            if column in existing:
                continue
            self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_script ON memories(script_id)")
        # chunk_uid 列就绪后才能建索引；IF NOT EXISTS 保证可重复执行。
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_setting_chunks_uid "
            "ON setting_chunks(doc_id, chunk_uid)"
        )
        # v0.4.8：顺序号列就绪后再建索引（旧库 ALTER 之后才存在）。
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_mem_create_seq ON memories(create_seq)"
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_mem_update_seq ON memories(update_seq)"
        )

    def close(self) -> None:
        with self._lock:
            try:
                self.conn.commit()
            except Exception:
                pass
            try:
                self.conn.close()
            except Exception:
                pass

    def checkpoint_wal(self) -> None:
        """把 WAL 中已提交的内容尽量写回主库文件（v0.3.7 / DEF-4 附属加固）。

        备份恢复会整体替换 `memory.db` 文件；若已提交的数据仍停留在 `-wal`
        里，替换后这些数据会随旧 WAL 一起消失。替换前显式 checkpoint，
        保证主库文件自身包含全部已提交内容。失败不阻断（close() 仍会提交并关闭）。
        """
        with self._lock:
            try:
                self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass

    def reopen(self) -> None:
        with self._lock:
            self.conn = sqlite3.connect(str(self.path), check_same_thread=False)
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
            self.conn.execute("PRAGMA busy_timeout=5000")
            # v0.3.7（DEF-4）：连接被整体替换，旧连接上的事务深度不再有意义。
            # 必须归零，否则后续 transaction() 会把自己当成「嵌套层」而永不提交，
            # 使写入停在隐式事务里（正是本次要根除的残留事务）。
            self._tx_depth = 0

    @contextmanager
    def _write(self) -> Iterator[None]:
        """写操作的提交边界。

        单独调用时立即提交；在 transaction() 内部时不做任何提交/回滚，
        由外层事务统一决定。这样多步更新不会被内部的 with conn 提前提交。
        """
        if self._tx_depth > 0:
            yield
            return
        with self.conn:
            yield

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """支持嵌套的事务。

        最外层使用 BEGIN IMMEDIATE；内层只增加深度。任意一层异常都会让
        最外层回滚，避免旧记录已改、新记录关联未写的半完成状态。
        """
        with self._lock:
            if self._tx_depth > 0:
                self._tx_depth += 1
                try:
                    yield self.conn
                finally:
                    self._tx_depth -= 1
                return

            self.conn.execute("BEGIN IMMEDIATE")
            self._tx_depth = 1
            try:
                yield self.conn
                self.conn.commit()
            except BaseException:
                self.conn.rollback()
                raise
            finally:
                self._tx_depth = 0

    # ---------- meta ----------
    def get_meta(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT value FROM schema_meta WHERE key = ?", (key,)
            ).fetchone()
        return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self._lock, self._write():
            self.conn.execute(
                "INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?, ?)",
                (key, value),
            )

    # ---------- v0.3.6（DEF-2）：设定检索缓存代际 ----------
    def get_setting_cache_generation(self) -> int:
        """读取持久化的设定缓存代际。

        读取失败（数据库不可用、值损坏）时**抛出异常**，由调用方 fail-closed，
        绝不当成「代际未变」而继续使用无法确认有效性的旧缓存。

        WAL 读取一致性：该 SELECT 在自动提交模式下单独成一次读事务，
        开始于最近的已提交快照，因此能看到**其他进程刚刚提交**的代际值；
        读事务立即结束，不持有任何长锁，也不阻塞其他进程写入。
        """
        with self._lock:
            row = self.conn.execute(
                "SELECT value FROM schema_meta WHERE key = ?",
                (SETTING_CACHE_GENERATION_KEY,),
            ).fetchone()
        if row is None or row["value"] is None:
            return 0
        return int(row["value"])

    def bump_setting_cache_generation(self) -> int:
        """把持久化缓存代际 +1，返回新值。

        必须在调用方的写事务内部调用（`_write()` 或 `transaction()` 块内），
        使「权限/索引写入」与「代际递增」处于同一个 SQLite 事务：
        要么一起提交，要么一起回滚，不会出现「数据已提交、代际未更新」
        或「代际已递增、数据回滚」的错配。
        """
        self.conn.execute(
            """
            INSERT INTO schema_meta(key, value) VALUES (?, '1')
            ON CONFLICT(key) DO UPDATE SET
                value = CAST(CAST(value AS INTEGER) + 1 AS TEXT)
            """,
            (SETTING_CACHE_GENERATION_KEY,),
        )
        row = self.conn.execute(
            "SELECT value FROM schema_meta WHERE key = ?",
            (SETTING_CACHE_GENERATION_KEY,),
        ).fetchone()
        return int(row["value"]) if row is not None and row["value"] is not None else 0

    def set_setting_cache_generation(self, value: int) -> int:
        """把持久化缓存代际**写成指定值**，返回落库值（v0.3.7 / DEF-5）。

        备份恢复会把整库替换成备份快照，代际也跟着回到备份里的旧值；
        此时无条件 +1 可能与恢复前进程缓存持有的代际数值相等（备份之后
        又发生过一次授权，代际已经 +1），缓存会误判「没有变化」而继续
        返回恢复前的 known 快照。因此恢复路径必须使用绝对值写入：
        `new = max(恢复前代际, 备份内代际) + 1`。

        与 `bump_setting_cache_generation()` 相同的契约：必须在写事务
        （`transaction()` / `_write()`）内部调用，与恢复动作同事务提交或回滚。
        """
        new_value = max(0, int(value))
        with self._lock:
            self.conn.execute(
                """
                INSERT INTO schema_meta(key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (SETTING_CACHE_GENERATION_KEY, str(new_value)),
            )
        return new_value

    # ---------- documents ----------
    def upsert_document(self, doc: dict[str, Any]) -> None:
        now = now_iso()
        with self._lock, self._write():
            self.conn.execute(
                """
                INSERT INTO documents
                    (id, kind, title, path, content, content_hash, is_active,
                     priority, created_at, updated_at, tenant_key)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    kind=excluded.kind,
                    title=excluded.title,
                    path=excluded.path,
                    content=excluded.content,
                    content_hash=excluded.content_hash,
                    is_active=excluded.is_active,
                    priority=excluded.priority,
                    updated_at=excluded.updated_at,
                    -- 未显式给出 tenant_key 时保持原值（四份内置人设恒为 NULL）。
                    tenant_key=COALESCE(excluded.tenant_key, documents.tenant_key)
                """,
                (
                    doc["id"],
                    doc["kind"],
                    doc["title"],
                    doc["path"],
                    doc["content"],
                    doc["content_hash"],
                    int(doc.get("is_active", 1)),
                    int(doc.get("priority", 100)),
                    doc.get("created_at") or now,
                    now,
                    doc.get("tenant_key"),
                ),
            )
            # v0.3.6（DEF-2）：文档内容/标题变化会改变检索结果，代际同事务递增。
            self.bump_setting_cache_generation()

    def get_document(self, doc_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM documents WHERE id = ?", (doc_id,)
            ).fetchone()
        return dict(row) if row else None

    def list_documents(self, *, include_inactive: bool = True) -> list[dict[str, Any]]:
        sql = "SELECT * FROM documents"
        if not include_inactive:
            sql += " WHERE is_active = 1"
        sql += " ORDER BY priority ASC, updated_at DESC"
        with self._lock:
            rows = self.conn.execute(sql).fetchall()
        return [dict(row) for row in rows]

    def delete_document(self, doc_id: str) -> None:
        with self._lock, self._write():
            self.conn.execute("DELETE FROM documents WHERE id = ?", (doc_id,))
            # v0.3.6（DEF-2）：文档删除会改变检索结果。
            self.bump_setting_cache_generation()

    def purge_document(self, doc_id: str) -> None:
        """彻底删除一份文档及其版本、切片和索引元数据（故事重开/清空日记用）。"""
        with self._lock, self._write():
            self.conn.execute("DELETE FROM document_versions WHERE document_id = ?", (doc_id,))
            self.conn.execute("DELETE FROM setting_chunks WHERE doc_id = ?", (doc_id,))
            self.conn.execute("DELETE FROM setting_index_meta WHERE doc_id = ?", (doc_id,))
            self.conn.execute("DELETE FROM setting_unlocks WHERE doc_id = ?", (doc_id,))
            self.conn.execute("DELETE FROM documents WHERE id = ?", (doc_id,))
            self.bump_setting_cache_generation()

    # ---------- 设定索引（v0.3.0） ----------
    def list_indexable_documents(self) -> list[dict[str, Any]]:
        """参与设定索引的文档：启用、开启索引、内容非空、非核心人格。"""
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT * FROM documents
                WHERE is_active = 1
                  AND COALESCE(index_enabled, 1) = 1
                  AND kind != 'core_persona'
                  AND length(trim(content)) > 0
                ORDER BY priority ASC, updated_at DESC
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def list_retrievable_documents(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT * FROM documents
                WHERE is_active = 1
                  AND COALESCE(retrieval_enabled, 1) = 1
                  AND kind != 'core_persona'
                ORDER BY priority ASC, updated_at DESC
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def set_document_flags(
        self,
        doc_id: str,
        *,
        knowledge_policy: str | None = None,
        index_enabled: int | None = None,
        retrieval_enabled: int | None = None,
    ) -> dict[str, Any] | None:
        sets: list[str] = []
        params: list[Any] = []
        if knowledge_policy is not None:
            sets.append("knowledge_policy = ?")
            params.append(str(knowledge_policy))
        if index_enabled is not None:
            sets.append("index_enabled = ?")
            params.append(int(index_enabled))
        if retrieval_enabled is not None:
            sets.append("retrieval_enabled = ?")
            params.append(int(retrieval_enabled))
        if not sets:
            return self.get_document(doc_id)
        params.append(doc_id)
        with self._lock, self._write():
            self.conn.execute(
                f"UPDATE documents SET {', '.join(sets)} WHERE id = ?",
                tuple(params),
            )
            # v0.3.6（DEF-2）：文档策略/索引开关/检索开关都是权限与可见性变更。
            self.bump_setting_cache_generation()
        return self.get_document(doc_id)

    def setting_chunks_for(self, doc_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM setting_chunks WHERE doc_id = ? ORDER BY chunk_index ASC",
                (doc_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def all_setting_chunks(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM setting_chunks ORDER BY doc_id, chunk_index"
            ).fetchall()
        return [dict(row) for row in rows]

    def backfill_chunk_uids(self) -> int:
        """为缺失 chunk_uid 的旧片段补齐确定性 UID（v0.3.0 升级路径）。

        规则：对每个 doc 按 chunk_index 顺序遍历，ordinal = 该 content_hash
        在本文档中第几次出现（从 0），uid = sha1(f"{doc_id}|{hash}|{ordinal}")[:16]。
        只回填 NULL/空值，不覆盖已有 UID，可重复执行。
        """
        with self._lock:
            rows = self.conn.execute(
                "SELECT id, doc_id, content_hash FROM setting_chunks "
                "WHERE chunk_uid IS NULL OR chunk_uid = '' "
                "ORDER BY doc_id ASC, chunk_index ASC"
            ).fetchall()
        if not rows:
            return 0
        counters: dict[tuple[str, str], int] = {}
        updates: list[tuple[str, int]] = []
        for row in rows:
            key = (str(row["doc_id"]), str(row["content_hash"]))
            ordinal = counters.get(key, 0)
            counters[key] = ordinal + 1
            updates.append((chunk_uid(key[0], key[1], ordinal), int(row["id"])))
        with self._lock, self._write():
            self.conn.executemany(
                "UPDATE setting_chunks SET chunk_uid = ? WHERE id = ?", updates
            )
        return len(updates)

    def replace_setting_chunks(self, doc_id: str, rows: Iterable[dict[str, Any]]) -> None:
        now = now_iso()
        # 新写入的行都带 chunk_uid；行内缺失时按同一确定性规则生成。
        ordinal_counters: dict[str, int] = {}
        prepared: list[tuple[Any, ...]] = []
        for row in rows:
            digest = str(row["content_hash"])
            ordinal = ordinal_counters.get(digest, 0)
            ordinal_counters[digest] = ordinal + 1
            row_uid = row.get("chunk_uid") or chunk_uid(doc_id, digest, ordinal)
            prepared.append(
                (
                    doc_id,
                    row["doc_kind"],
                    row["doc_title"],
                    int(row["chunk_index"]),
                    row.get("heading"),
                    row["text"],
                    digest,
                    row_uid,
                    row.get("vector"),
                    row.get("dim"),
                    int(row.get("char_count") or len(row["text"])),
                    row.get("knowledge_status") or "inherit",
                    row.get("observable_cues"),
                    row.get("event_status"),
                    row.get("trigger_text"),
                    row.get("created_at") or now,
                    now,
                )
            )
        with self._lock, self._write():
            self.conn.execute("DELETE FROM setting_chunks WHERE doc_id = ?", (doc_id,))
            for item in prepared:
                self.conn.execute(
                    """
                    INSERT INTO setting_chunks
                        (doc_id, doc_kind, doc_title, chunk_index, heading, text,
                         content_hash, chunk_uid, vector, dim, char_count, knowledge_status,
                         observable_cues, event_status, trigger_text, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    item,
                )
            # v0.3.6（DEF-2）：片段整篇重建（含拆分/合并后的权限继承结果）。
            self.bump_setting_cache_generation()

    def delete_setting_chunks(self, doc_id: str) -> int:
        with self._lock, self._write():
            cur = self.conn.execute("DELETE FROM setting_chunks WHERE doc_id = ?", (doc_id,))
            removed = int(cur.rowcount or 0)
            if removed:
                # v0.3.6（DEF-2）：片段清空会改变检索结果。
                self.bump_setting_cache_generation()
            return removed

    def get_setting_meta(self, doc_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM setting_index_meta WHERE doc_id = ?", (doc_id,)
            ).fetchone()
        return dict(row) if row else None

    def list_setting_meta(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM setting_index_meta ORDER BY doc_id"
            ).fetchall()
        return [dict(row) for row in rows]

    def upsert_setting_meta(
        self,
        doc_id: str,
        *,
        content_hash: str | None,
        chunk_count: int,
        vector_count: int,
        dim: int | None,
        status: str,
        error: str | None = None,
        indexed_at: str | None = None,
    ) -> None:
        now = now_iso()
        with self._lock, self._write():
            self.conn.execute(
                """
                INSERT INTO setting_index_meta
                    (doc_id, content_hash, chunk_count, vector_count, dim, status,
                     error, indexed_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(doc_id) DO UPDATE SET
                    content_hash=excluded.content_hash,
                    chunk_count=excluded.chunk_count,
                    vector_count=excluded.vector_count,
                    dim=excluded.dim,
                    status=excluded.status,
                    error=excluded.error,
                    indexed_at=excluded.indexed_at,
                    updated_at=excluded.updated_at
                """,
                (
                    doc_id,
                    content_hash,
                    int(chunk_count),
                    int(vector_count),
                    int(dim) if dim is not None else None,
                    status,
                    error,
                    indexed_at or now,
                    now,
                ),
            )
            # v0.3.6（DEF-2）：索引状态（indexed/partial/failed/pending）直接决定
            # 片段能否进入检索缓存。
            self.bump_setting_cache_generation()

    def delete_setting_meta(self, doc_id: str) -> None:
        with self._lock, self._write():
            self.conn.execute("DELETE FROM setting_index_meta WHERE doc_id = ?", (doc_id,))
            self.bump_setting_cache_generation()

    def setting_chunk_breakdown(self) -> dict[str, dict[str, int]]:
        """每份文档的片段知情状态分布：known/gated/cues/inherit 计数。"""
        with self._lock:
            rows = self.conn.execute(
                "SELECT doc_id, knowledge_status, COUNT(*) AS c FROM setting_chunks "
                "GROUP BY doc_id, knowledge_status"
            ).fetchall()
        result: dict[str, dict[str, int]] = {}
        for row in rows:
            bucket = result.setdefault(str(row["doc_id"]), {})
            bucket[str(row["knowledge_status"])] = int(row["c"])
        return result

    def setting_stats(self) -> dict[str, Any]:
        with self._lock:
            docs = self.conn.execute(
                """
                SELECT COUNT(*) AS c FROM documents
                WHERE is_active = 1
                  AND kind != 'core_persona'
                  AND id NOT IN ('worldview', 'relations', 'format_rules')
                """
            ).fetchone()["c"]
            indexed = self.conn.execute(
                "SELECT COUNT(*) AS c FROM setting_index_meta WHERE status = 'indexed'"
            ).fetchone()["c"]
            partial = self.conn.execute(
                "SELECT COUNT(*) AS c FROM setting_index_meta WHERE status = 'partial'"
            ).fetchone()["c"]
            chunks = self.conn.execute(
                "SELECT COUNT(*) AS c FROM setting_chunks"
            ).fetchone()["c"]
            vectors = self.conn.execute(
                "SELECT COUNT(*) AS c FROM setting_chunks WHERE vector IS NOT NULL"
            ).fetchone()["c"]
            events = self.conn.execute(
                "SELECT event_status, COUNT(*) AS c FROM setting_chunks "
                "WHERE event_status IS NOT NULL GROUP BY event_status"
            ).fetchall()
            last = self.conn.execute(
                "SELECT MAX(indexed_at) AS t FROM setting_index_meta"
            ).fetchone()["t"]
        return {
            "documents": int(docs),
            "indexed_documents": int(indexed),
            "partial_documents": int(partial),
            "chunks": int(chunks),
            "vectors": int(vectors),
            "events": {row["event_status"]: int(row["c"]) for row in events},
            "last_indexed_at": last,
        }

    def update_setting_chunk_knowledge(
        self,
        doc_id: str,
        chunk_index: int,
        *,
        knowledge_status: str,
        observable_cues: str | None = None,
    ) -> bool:
        with self._lock, self._write():
            cur = self.conn.execute(
                """
                UPDATE setting_chunks
                SET knowledge_status = ?, observable_cues = COALESCE(?, observable_cues),
                    updated_at = ?
                WHERE doc_id = ? AND chunk_index = ?
                """,
                (knowledge_status, observable_cues, now_iso(), doc_id, int(chunk_index)),
            )
            changed = bool(cur.rowcount)
            if changed:
                # v0.3.6（DEF-2）：片段授权授予/收回 = 知情权限变更。
                self.bump_setting_cache_generation()
            return changed

    def set_event_status(
        self, doc_id: str, chunk_index: int, status: str
    ) -> bool:
        with self._lock, self._write():
            cur = self.conn.execute(
                """
                UPDATE setting_chunks SET event_status = ?, updated_at = ?
                WHERE doc_id = ? AND chunk_index = ?
                """,
                (status, now_iso(), doc_id, int(chunk_index)),
            )
            changed = bool(cur.rowcount)
            if changed:
                # v0.3.6（DEF-2）：事件状态决定是否可注入（EVENT_INJECTABLE_STATUSES）。
                self.bump_setting_cache_generation()
            return changed

    def add_setting_knowledge_event(
        self,
        doc_id: str,
        *,
        chunk_index: int | None,
        from_status: str | None,
        to_status: str,
        evidence: str | None = None,
        actor: str = "user",
        old_chunk_uid: str | None = None,
        new_chunk_uid: str | None = None,
    ) -> None:
        with self._lock, self._write():
            self.conn.execute(
                """
                INSERT INTO setting_knowledge_events
                    (doc_id, chunk_index, old_chunk_uid, new_chunk_uid,
                     from_status, to_status, evidence, actor, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    doc_id,
                    int(chunk_index) if chunk_index is not None else None,
                    old_chunk_uid,
                    new_chunk_uid,
                    from_status,
                    to_status,
                    evidence,
                    actor,
                    now_iso(),
                ),
            )

    def list_setting_knowledge_events(
        self, doc_id: str, limit: int = 50
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM setting_knowledge_events WHERE doc_id = ? "
                "ORDER BY id DESC LIMIT ?",
                (doc_id, int(limit)),
            ).fetchall()
        return [dict(row) for row in rows]

    def add_document_version(
        self,
        doc_id: str,
        content: str,
        content_hash: str,
        note: str = "",
        actor: str = "",
    ) -> int:
        with self._lock, self._write():
            cursor = self.conn.execute(
                """
                INSERT INTO document_versions(document_id, content, content_hash, note, actor, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (doc_id, content, content_hash, note, str(actor or ""), now_iso()),
            )
            version_id = int(cursor.lastrowid or 0)
            self.conn.execute(
                """
                DELETE FROM document_versions
                WHERE document_id = ?
                  AND id NOT IN (
                      SELECT id FROM document_versions
                      WHERE document_id = ? ORDER BY id DESC LIMIT 20
                  )
                """,
                (doc_id, doc_id),
            )
        return version_id

    def list_document_versions(self, doc_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT id, document_id, content_hash, note, created_at,
                       length(content) AS content_length
                FROM document_versions WHERE document_id = ?
                ORDER BY id DESC
                """,
                (doc_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def latest_document_version_id(self, doc_id: str) -> int | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT MAX(id) AS m FROM document_versions WHERE document_id = ?",
                (doc_id,),
            ).fetchone()
        return int(row["m"]) if row and row["m"] is not None else None

    def get_document_version(self, version_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM document_versions WHERE id = ?", (version_id,)
            ).fetchone()
        return dict(row) if row else None

    # ---------- memories ----------
    def _next_memory_seq(self) -> int:
        """在写事务内分配持久递增序号。

        计数器存在 schema_meta，插件重启后从上次值继续；序号本身写入 memories 行，
        数据库迁移/备份恢复都不会丢失对应关系。
        """
        row = self.conn.execute(
            "SELECT value FROM schema_meta WHERE key = ?", (_MEMORY_SEQ_KEY,)
        ).fetchone()
        current = 0
        if row and str(row["value"] or "").isdigit():
            current = int(row["value"])
        nxt = current + 1
        self.conn.execute(
            "INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?, ?)",
            (_MEMORY_SEQ_KEY, str(nxt)),
        )
        return nxt

    def insert_memory(self, record: dict[str, Any]) -> str:
        memory_id = record.get("id") or uuid.uuid4().hex
        payload = {field: record.get(field) for field in MEMORY_FIELDS}
        payload["tenant_key"] = str(record.get("tenant_key") or "")
        payload["script_id"] = str(record.get("script_id") or "")
        # v0.4.7：不再自动写入现实时间，时间列仅保留历史值（列仍 NOT NULL，缺省写空串）。
        payload.update(
            {
                "id": memory_id,
                "recorded_at": record.get("recorded_at") or "",
                "updated_at": record.get("updated_at") or "",
                "created_at": record.get("created_at") or "",
            }
        )
        if payload.get("normalized") is None:
            payload["normalized"] = ""
        if payload.get("content_hash") is None:
            payload["content_hash"] = ""
        columns = ["id", *MEMORY_FIELDS, "tenant_key"]
        placeholders = ", ".join("?" for _ in columns)
        with self.transaction():
            with self._lock, self._write():
                seq = self._next_memory_seq()
                payload["create_seq"] = seq
                # 首次创建也算一次版本写入：update_seq 与 create_seq 相同；
                # 之后只有实际内容修改才会把 update_seq 推到更大的序号。
                payload["update_seq"] = seq
                self.conn.execute(
                    f"INSERT INTO memories({', '.join(columns)}) VALUES ({placeholders})",
                    tuple(payload.get(column) for column in columns),
                )
            self._add_history(memory_id, "create", None, payload, record.get("actor") or "system")
        return memory_id

    def get_memory(self, memory_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM memories WHERE id = ?", (memory_id,)
            ).fetchone()
        return dict(row) if row else None

    def find_by_hash(
        self,
        content_hash: str,
        *,
        include_deleted: bool = False,
        tenant_key: str | None = None,
        legacy_owner: str = "",
    ) -> dict[str, Any] | None:
        # 只和“当前有效”的记忆合并；不能把新事实合并到 superseded/deleted 旧记录上。
        sql = "SELECT * FROM memories WHERE content_hash = ? AND status = 'active'"
        params: list[Any] = [content_hash]
        if tenant_key is not None:
            # 显式租户作用域：本租户 + （仅当配置了单一 legacy owner 时）历史空租户行。
            if legacy_owner and str(tenant_key) == str(legacy_owner):
                sql += " AND (tenant_key = ? OR tenant_key = '')"
            else:
                sql += " AND tenant_key = ?"
            params.append(tenant_key)
        sql += " ORDER BY rowid DESC LIMIT 1"
        with self._lock:
            row = self.conn.execute(sql, tuple(params)).fetchone()
        return dict(row) if row else None

    def update_memory(
        self,
        memory_id: str,
        fields: dict[str, Any],
        *,
        actor: str = "system",
        action: str = "update",
        record_history: bool = True,
        require_tenant: str | None = None,
        legacy_owner: str = "",
    ) -> dict[str, Any] | None:
        before = self.get_memory(memory_id)
        if not before:
            return None
        if require_tenant is not None:
            row_tenant = str(before.get("tenant_key") or "")
            allowed_tenants = {str(require_tenant)}
            if legacy_owner and str(require_tenant) == str(legacy_owner):
                allowed_tenants.add("")
            if row_tenant not in allowed_tenants:
                # 跨租户更新一律按“不存在”处理，不泄露目标行是否存在。
                return None
        allowed = {key: value for key, value in fields.items() if key in MEMORY_FIELDS}
        # 租户归属与顺序号只能由内部创建路径决定，外部传入一律丢弃。
        allowed.pop("tenant_key", None)
        # 顺序号只能由本方法内部推进，外部传入一律丢弃，避免被随意改写。
        allowed.pop("create_seq", None)
        allowed.pop("update_seq", None)
        if not allowed:
            return before
        # 只有“内容真的变了”才推进 update_seq：逐个字段与库里的旧值比较，
        # 传了字段但值相同（重复保存同一份正文）不算修改。
        # 确认/归档/撤销/软删除只改 status 等非内容字段，同样不会推进。
        content_changed = any(
            key in _MEMORY_CONTENT_FIELDS
            and _memory_content_value_changed(before.get(key), value)
            for key, value in allowed.items()
        )
        with self.transaction():
            with self._lock, self._write():
                if content_changed:
                    allowed["update_seq"] = self._next_memory_seq()
                assignments = ", ".join(f"{key} = ?" for key in allowed)
                self.conn.execute(
                    f"UPDATE memories SET {assignments} WHERE id = ?",
                    (*allowed.values(), memory_id),
                )
            after = self.get_memory(memory_id)
            if record_history:
                self._add_history(memory_id, action, before, after, actor)
        return after

    def delete_memory(self, memory_id: str, *, actor: str = "user") -> bool:
        before = self.get_memory(memory_id)
        if not before:
            return False
        self.update_memory(
            memory_id,
            {"status": "deleted"},
            actor=actor,
            action="delete",
        )
        return True

    def soft_delete_active_memories(
        self,
        tenant_key: str,
        *,
        include_legacy: bool = False,
        actor: str = "story_reset",
    ) -> int:
        """把某个租户当前所有 active 记忆标记为 deleted（新建故事彻底重开用）。"""
        tenant = str(tenant_key or "").strip()
        if not tenant:
            return 0
        if include_legacy:
            where = "status = 'active' AND (tenant_key = ? OR tenant_key = '')"
        else:
            where = "status = 'active' AND tenant_key = ?"
        now = now_iso()
        with self._lock, self._write():
            rows = self.conn.execute(
                f"SELECT id FROM memories WHERE {where}", (tenant,)
            ).fetchall()
            ids = [str(row["id"]) for row in rows]
            if not ids:
                return 0
            self.conn.execute(
                f"UPDATE memories SET status = 'deleted', updated_at = ? WHERE {where}",
                (now, tenant),
            )
            for memory_id in ids:
                self.conn.execute(
                    """
                    INSERT INTO memory_history(memory_id, action, before_json, after_json, actor, created_at)
                    VALUES (?, 'story_reset_delete', NULL, NULL, ?, ?)
                    """,
                    (memory_id, actor, now),
                )
        return len(ids)

    def restore_memory(self, memory_id: str, *, actor: str = "user") -> bool:
        before = self.get_memory(memory_id)
        if not before:
            return False
        self.update_memory(
            memory_id,
            {"status": "active"},
            actor=actor,
            action="restore",
        )
        return True

    def list_memories(
        self,
        *,
        category: str | None = None,
        status: str | None = "active",
        knowledge: str | None = None,
        review: str | None = None,
        subject: str | None = None,
        script_id: str | None = None,
        query: str | None = None,
        include_deleted: bool = False,
        limit: int = 50,
        offset: int = 0,
        order: str = "importance DESC",
        tenant_key: str | None = None,
        legacy_owner: str = "",
    ) -> dict[str, Any]:
        where: list[str] = []
        params: list[Any] = []
        if tenant_key is not None:
            if legacy_owner and str(tenant_key) == str(legacy_owner):
                where.append("(tenant_key = ? OR tenant_key = '')")
            else:
                where.append("tenant_key = ?")
            params.append(tenant_key)
        if status == "all":
            status = None
        if category:
            where.append("category = ?")
            params.append(category)
        if status:
            where.append("status = ?")
            params.append(status)
        elif not include_deleted:
            where.append("status != 'deleted'")
        if knowledge:
            where.append("knowledge_status = ?")
            params.append(knowledge)
        if review:
            where.append("review_status = ?")
            params.append(review)
        if subject:
            where.append("subject = ?")
            params.append(subject)
        if script_id == "__none__":
            where.append("(script_id = '' OR script_id IS NULL)")
        elif script_id and script_id != "all":
            where.append("script_id = ?")
            params.append(script_id)
        if query:
            where.append("(content LIKE ? OR source_message LIKE ? OR observable_cues LIKE ?)")
            like = f"%{query}%"
            params.extend([like, like, like])

        where_sql = f"WHERE {' AND '.join(where)}" if where else ""
        # v0.4.7：排序不再依赖现实时间；旧参数名保留兼容，统一映射到内容维度。
        order_map = {
            "importance DESC": "importance DESC, confidence DESC, rowid DESC",
            "importance ASC": "importance ASC, confidence ASC, rowid ASC",
            "confidence DESC": "confidence DESC, importance DESC, rowid DESC",
            "confidence ASC": "confidence ASC, importance ASC, rowid ASC",
            "updated_at DESC": "importance DESC, confidence DESC, rowid DESC",
            "updated_at ASC": "importance ASC, confidence ASC, rowid ASC",
            "created_at DESC": "rowid DESC",
            "created_at ASC": "rowid ASC",
            # v0.4.8：内部顺序排序。没有序号的旧记录（历史记录）显式排到末尾，
            # 不做任何用时间推演的伪造排序；同序号时用 rowid 兜底保证稳定。
            "create_seq DESC": "create_seq IS NULL, create_seq DESC, rowid DESC",
            "create_seq ASC": "create_seq IS NULL, create_seq ASC, rowid ASC",
            "update_seq DESC": "update_seq IS NULL, update_seq DESC, rowid DESC",
            "update_seq ASC": "update_seq IS NULL, update_seq ASC, rowid ASC",
        }
        safe_order = order_map.get(str(order or "").strip(), "importance DESC, confidence DESC, rowid DESC")
        with self._lock:
            total = self.conn.execute(
                f"SELECT COUNT(*) AS c FROM memories {where_sql}", tuple(params)
            ).fetchone()["c"]
            rows = self.conn.execute(
                f"""
                SELECT * FROM memories {where_sql}
                ORDER BY {safe_order}
                LIMIT ? OFFSET ?
                """,
                (*params, max(1, min(int(limit), 500)), max(0, int(offset))),
            ).fetchall()
        return {"total": int(total), "items": [dict(row) for row in rows]}

    def all_indexable_memories(
        self, *, tenant_key: str | None = None, legacy_owner: str = ""
    ) -> list[dict[str, Any]]:
        """返回所有可能参与检索的记忆（含未知/未确认，权限过滤在注入层做）。

        tenant_key 为 None 时保持旧行为（全表）；显式传入时按租户过滤，
        且只有单一 legacy owner 能额外读到 tenant_key='' 的历史行。
        """
        sql = "SELECT * FROM memories WHERE status = 'active'"
        params: list[Any] = []
        if tenant_key is not None:
            if legacy_owner and str(tenant_key) == str(legacy_owner):
                sql += " AND (tenant_key = ? OR tenant_key = '')"
            else:
                sql += " AND tenant_key = ?"
            params.append(tenant_key)
        sql += " ORDER BY rowid DESC"
        with self._lock:
            rows = self.conn.execute(sql, tuple(params)).fetchall()
        return [dict(row) for row in rows]

    def all_memories_for_export(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM memories ORDER BY rowid ASC"
            ).fetchall()
        return [dict(row) for row in rows]

    def replace_chunks(
        self,
        memory_id: str,
        chunks: Iterable[tuple[str, bytes | None, int | None]],
    ) -> None:
        with self._lock, self._write():
            self.conn.execute("DELETE FROM memory_chunks WHERE memory_id = ?", (memory_id,))
            self.conn.executemany(
                """
                INSERT INTO memory_chunks(memory_id, chunk_index, text, vector, dim)
                VALUES (?, ?, ?, ?, ?)
                """,
                [
                    (memory_id, index, text, vector, dim)
                    for index, (text, vector, dim) in enumerate(chunks)
                ],
            )

    def get_chunks(self, memory_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM memory_chunks WHERE memory_id = ? ORDER BY chunk_index",
                (memory_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def all_chunks_with_memory(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT c.id AS chunk_id, c.memory_id, c.chunk_index, c.text AS chunk_text,
                       c.vector, c.dim, m.*
                FROM memory_chunks c
                JOIN memories m ON m.id = c.memory_id
                WHERE m.status = 'active'
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def add_history(
        self,
        memory_id: str,
        action: str,
        before: dict | None,
        after: dict | None,
        actor: str,
    ) -> None:
        self._add_history(memory_id, action, before, after, actor)

    def _add_history(
        self,
        memory_id: str,
        action: str,
        before: dict | None,
        after: dict | None,
        actor: str,
    ) -> None:
        with self._lock, self._write():
            self.conn.execute(
                """
                INSERT INTO memory_history(memory_id, action, before_json, after_json, actor, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    memory_id,
                    action,
                    json.dumps(before, ensure_ascii=False) if before else None,
                    json.dumps(after, ensure_ascii=False) if after else None,
                    actor,
                    now_iso(),
                ),
            )

    def list_history(self, memory_id: str, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT * FROM memory_history WHERE memory_id = ?
                ORDER BY id DESC LIMIT ?
                """,
                (memory_id, max(1, min(limit, 200))),
            ).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            for key in ("before_json", "after_json"):
                if item.get(key):
                    try:
                        item[key.replace("_json", "")] = json.loads(item[key])
                    except Exception:
                        item[key.replace("_json", "")] = None
            items.append(item)
        return items

    def add_knowledge_event(
        self,
        memory_id: str,
        from_status: str | None,
        to_status: str,
        evidence: str,
        source_message_id: str | None,
        actor: str,
    ) -> None:
        with self._lock, self._write():
            self.conn.execute(
                """
                INSERT INTO knowledge_events
                    (memory_id, from_status, to_status, evidence, source_message_id, actor, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    memory_id,
                    from_status,
                    to_status,
                    evidence,
                    source_message_id,
                    actor,
                    now_iso(),
                ),
            )

    def list_knowledge_events(self, memory_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM knowledge_events WHERE memory_id = ? ORDER BY id DESC",
                (memory_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def expire_memories(self) -> int:
        now = now_iso()
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT id FROM memories
                WHERE status = 'active' AND expires_at IS NOT NULL AND expires_at <= ?
                """,
                (now,),
            ).fetchall()
        count = 0
        for row in rows:
            before = self.get_memory(row["id"])
            self.update_memory(
                row["id"],
                {"status": "archived"},
                actor="system",
                action="expire",
            )
            if before:
                count += 1
        return count

    def stats(self) -> dict[str, Any]:
        with self._lock:
            total = self.conn.execute("SELECT COUNT(*) AS c FROM memories").fetchone()["c"]
            active = self.conn.execute(
                "SELECT COUNT(*) AS c FROM memories WHERE status = 'active'"
            ).fetchone()["c"]
            pending = self.conn.execute(
                """
                SELECT COUNT(*) AS c FROM memories
                WHERE status = 'active' AND review_status != 'confirmed'
                """
            ).fetchone()["c"]
            unknown = self.conn.execute(
                """
                SELECT COUNT(*) AS c FROM memories
                WHERE status = 'active' AND knowledge_status = 'unknown'
                """
            ).fetchone()["c"]
            chunks = self.conn.execute("SELECT COUNT(*) AS c FROM memories WHERE status='active' AND embedding_dim IS NOT NULL").fetchone()["c"]
            by_category = {
                row["category"]: row["c"]
                for row in self.conn.execute(
                    "SELECT category, COUNT(*) AS c FROM memories WHERE status='active' GROUP BY category"
                ).fetchall()
            }
            by_knowledge = {
                row["knowledge_status"]: row["c"]
                for row in self.conn.execute(
                    "SELECT knowledge_status, COUNT(*) AS c FROM memories WHERE status='active' GROUP BY knowledge_status"
                ).fetchall()
            }
        return {
            "total": int(total),
            "active": int(active),
            "pending_review": int(pending),
            "unknown": int(unknown),
            "embedded": int(chunks),
            "by_category": by_category,
            "by_knowledge": by_knowledge,
        }

    # ---------- logs ----------
    def add_retrieval_log(self, record: dict[str, Any]) -> None:
        with self._lock, self._write():
            self.conn.execute(
                """
                INSERT INTO retrieval_logs
                    (session, persona_id, query, status, reason, candidates_json,
                     selected_json, injected_text, latency_ms, setting_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.get("session"),
                    record.get("persona_id"),
                    record.get("query"),
                    record.get("status"),
                    record.get("reason"),
                    json.dumps(record.get("candidates") or [], ensure_ascii=False),
                    json.dumps(record.get("selected") or [], ensure_ascii=False),
                    record.get("injected_text"),
                    record.get("latency_ms"),
                    json.dumps(record.get("setting") or {}, ensure_ascii=False),
                    now_iso(),
                ),
            )

    def list_retrieval_logs(self, limit: int = 30, offset: int = 0) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM retrieval_logs ORDER BY id DESC LIMIT ? OFFSET ?",
                (max(1, min(limit, 200)), max(0, offset)),
            ).fetchall()
        return [self._decode_log(row) for row in rows]

    def get_latest_retrieval_log(self, session: str | None = None) -> dict[str, Any] | None:
        with self._lock:
            if session:
                row = self.conn.execute(
                    "SELECT * FROM retrieval_logs WHERE session = ? ORDER BY id DESC LIMIT 1",
                    (session,),
                ).fetchone()
            else:
                row = self.conn.execute(
                    "SELECT * FROM retrieval_logs ORDER BY id DESC LIMIT 1"
                ).fetchone()
        return self._decode_log(row) if row else None

    def add_extraction_log(self, record: dict[str, Any]) -> None:
        with self._lock, self._write():
            self.conn.execute(
                """
                INSERT INTO extraction_logs
                    (job_key, session, message_id, user_message, assistant_message,
                     raw_response, parsed_json, saved_json, status, error, latency_ms, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.get("job_key"),
                    record.get("session"),
                    record.get("message_id"),
                    record.get("user_message"),
                    record.get("assistant_message"),
                    record.get("raw_response"),
                    json.dumps(record.get("parsed") or {}, ensure_ascii=False),
                    json.dumps(record.get("saved") or [], ensure_ascii=False),
                    record.get("status"),
                    record.get("error"),
                    record.get("latency_ms"),
                    now_iso(),
                ),
            )

    def list_extraction_logs(self, limit: int = 30, offset: int = 0) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM extraction_logs ORDER BY id DESC LIMIT ? OFFSET ?",
                (max(1, min(limit, 200)), max(0, offset)),
            ).fetchall()
        return [self._decode_log(row) for row in rows]

    @staticmethod
    def _decode_log(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        for key in ("candidates_json", "selected_json", "setting_json", "parsed_json", "saved_json"):
            if item.get(key):
                try:
                    item[key.replace("_json", "")] = json.loads(item[key])
                except Exception:
                    item[key.replace("_json", "")] = None
        return item

    # ---------- extraction jobs ----------
    def claim_job(self, job_key: str, session: str, message_id: str) -> bool:
        now = now_iso()
        try:
            with self._lock, self._write():
                self.conn.execute(
                    """
                    INSERT INTO extraction_jobs(job_key, session, message_id, status, created_at, updated_at)
                    VALUES (?, ?, ?, 'queued', ?, ?)
                    """,
                    (job_key, session, message_id, now, now),
                )
            return True
        except sqlite3.IntegrityError:
            return False

    def update_job(self, job_key: str, status: str, error: str | None = None) -> None:
        with self._lock, self._write():
            self.conn.execute(
                "UPDATE extraction_jobs SET status = ?, error = ?, updated_at = ? WHERE job_key = ?",
                (status, error, now_iso(), job_key),
            )

    # ---------- session state ----------
    def get_session_state(self, umo: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM session_state WHERE umo = ?", (umo,)
            ).fetchone()
        return dict(row) if row else None

    def upsert_session_state(
        self,
        umo: str,
        *,
        persona_id: str | None = None,
        plot_summary: str | None = None,
        current_scene: str | None = None,
        timeline_text: str | None = None,
        progress_json: str | None = None,
    ) -> None:
        existing = self.get_session_state(umo)
        if existing:
            fields = {
                "persona_id": persona_id if persona_id is not None else existing.get("persona_id"),
                "plot_summary": plot_summary if plot_summary is not None else existing.get("plot_summary"),
                "current_scene": current_scene if current_scene is not None else existing.get("current_scene"),
                "timeline_text": timeline_text if timeline_text is not None else existing.get("timeline_text"),
                "progress_json": progress_json if progress_json is not None else existing.get("progress_json"),
                "updated_at": now_iso(),
            }
            with self._lock, self._write():
                self.conn.execute(
                    """
                    UPDATE session_state SET persona_id=?, plot_summary=?, current_scene=?,
                        timeline_text=?, progress_json=?, updated_at=?
                    WHERE umo=?
                    """,
                    (
                        fields["persona_id"],
                        fields["plot_summary"],
                        fields["current_scene"],
                        fields["timeline_text"],
                        fields["progress_json"],
                        fields["updated_at"],
                        umo,
                    ),
                )
        else:
            with self._lock, self._write():
                self.conn.execute(
                    """
                    INSERT INTO session_state(umo, persona_id, plot_summary, current_scene,
                        timeline_text, progress_json, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (umo, persona_id, plot_summary, current_scene, timeline_text, progress_json, now_iso()),
                )

    def delete_session_state(self, umo: str) -> bool:
        """删除单个会话的剧情状态（时间线/场景/摘要/事件进度）。"""
        with self._lock, self._write():
            cur = self.conn.execute("DELETE FROM session_state WHERE umo = ?", (umo,))
            return bool(cur.rowcount)

    def list_sessions(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM session_state ORDER BY updated_at DESC LIMIT ?",
                (max(1, min(limit, 100)),),
            ).fetchall()
        return [dict(row) for row in rows]

    # ---------- rate limiting ----------
    def bump_rate(self, key: str, window_seconds: int = 3600) -> int:
        now = datetime.now().astimezone()
        window_start = now - timedelta(seconds=window_seconds)
        with self._lock, self._write():
            row = self.conn.execute(
                "SELECT window_start, count FROM rate_limits WHERE key = ?", (key,)
            ).fetchone()
            if not row:
                self.conn.execute(
                    "INSERT INTO rate_limits(key, window_start, count) VALUES (?, ?, 1)",
                    (key, now.isoformat()),
                )
                return 1
            try:
                start = datetime.fromisoformat(row["window_start"])
            except Exception:
                start = window_start
            if start < window_start:
                self.conn.execute(
                    "UPDATE rate_limits SET window_start=?, count=1 WHERE key=?",
                    (now.isoformat(), key),
                )
                return 1
            count = int(row["count"]) + 1
            self.conn.execute(
                "UPDATE rate_limits SET count=? WHERE key=?", (count, key)
            )
            return count

    # ---------- v0.4.0 剧情自动解锁 ----------
    def claim_unlock_run(
        self,
        run_key: str,
        plot_id: str,
        *,
        session: str | None,
        source: str,
        text_hash: str,
        text_path: str | None,
        text_chars: int,
        truncated: bool = False,
    ) -> bool:
        """占位一条 run；run_key 已存在则返回 False（幂等）。"""
        now = now_iso()
        try:
            with self._lock, self._write():
                self.conn.execute(
                    """
                    INSERT INTO setting_unlock_runs(
                        run_key, plot_id, session, source, text_hash, text_path,
                        text_chars, truncated, degraded, status, attempts,
                        candidates, unlocked, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 'queued', 0, 0, 0, ?, ?)
                    """,
                    (
                        run_key,
                        plot_id,
                        session,
                        source,
                        text_hash,
                        text_path,
                        int(text_chars),
                        1 if truncated else 0,
                        now,
                        now,
                    ),
                )
            return True
        except sqlite3.IntegrityError:
            return False

    def get_unlock_run(self, run_key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM setting_unlock_runs WHERE run_key = ?", (run_key,)
            ).fetchone()
        return dict(row) if row else None

    def update_unlock_run(self, run_key: str, **fields: Any) -> None:
        allowed = {
            "status",
            "attempts",
            "candidates",
            "unlocked",
            "error",
            "started_at",
            "finished_at",
            "degraded",
            "text_path",
        }
        patch = {key: value for key, value in fields.items() if key in allowed}
        if not patch:
            return
        patch["updated_at"] = now_iso()
        columns = ", ".join(f"{key} = ?" for key in patch)
        with self._lock, self._write():
            self.conn.execute(
                f"UPDATE setting_unlock_runs SET {columns} WHERE run_key = ?",
                (*patch.values(), run_key),
            )

    def list_unlock_runs(
        self,
        *,
        status: str | None = None,
        plot_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM setting_unlock_runs"
        where: list[str] = []
        params: list[Any] = []
        if status:
            where.append("status = ?")
            params.append(status)
        if plot_id:
            where.append("plot_id = ?")
            params.append(plot_id)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id DESC LIMIT ? OFFSET ?"
        params.extend([max(1, min(int(limit), 200)), max(0, int(offset))])
        with self._lock:
            rows = self.conn.execute(sql, tuple(params)).fetchall()
        return [dict(row) for row in rows]

    def count_unlock_runs(self, status: str | None = None) -> int:
        with self._lock:
            if status:
                row = self.conn.execute(
                    "SELECT COUNT(*) AS c FROM setting_unlock_runs WHERE status = ?",
                    (status,),
                ).fetchone()
            else:
                row = self.conn.execute(
                    "SELECT COUNT(*) AS c FROM setting_unlock_runs"
                ).fetchone()
        return int(row["c"]) if row else 0

    def setting_chunks_by_hash(
        self, doc_id: str, content_hash: str
    ) -> list[dict[str, Any]]:
        """同文片段组：解锁必须整组进行，否则重建索引会保守化降级。"""
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT * FROM setting_chunks
                WHERE doc_id = ? AND content_hash = ?
                ORDER BY chunk_index
                """,
                (doc_id, content_hash),
            ).fetchall()
        return [dict(row) for row in rows]

    def insert_setting_unlock(
        self,
        *,
        doc_id: str,
        content_hash: str,
        chunk_uid: str | None,
        chunk_index: int | None,
        plot_id: str,
        run_key: str,
        session: str | None,
        quote: str,
        score: float | None,
        judge: str,
        from_status: str | None,
    ) -> bool:
        try:
            with self._lock, self._write():
                self.conn.execute(
                    """
                    INSERT INTO setting_unlocks(
                        doc_id, content_hash, chunk_uid, chunk_index, plot_id,
                        run_key, session, quote, score, judge, from_status,
                        to_status, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'known', ?)
                    ON CONFLICT(doc_id, content_hash, plot_id) DO UPDATE SET
                        revoked_at = NULL,
                        run_key = excluded.run_key,
                        quote = excluded.quote,
                        score = excluded.score,
                        judge = excluded.judge
                    """,
                    (
                        doc_id,
                        content_hash,
                        chunk_uid,
                        chunk_index,
                        plot_id,
                        run_key,
                        session,
                        quote,
                        score,
                        judge,
                        from_status,
                        now_iso(),
                    ),
                )
            return True
        except sqlite3.IntegrityError:
            return False

    def list_setting_unlocks(
        self,
        *,
        doc_id: str | None = None,
        run_key: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM setting_unlocks"
        where: list[str] = []
        params: list[Any] = []
        if doc_id:
            where.append("doc_id = ?")
            params.append(doc_id)
        if run_key:
            where.append("run_key = ?")
            params.append(run_key)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id DESC LIMIT ? OFFSET ?"
        params.extend([max(1, min(int(limit), 500)), max(0, int(offset))])
        with self._lock:
            rows = self.conn.execute(sql, tuple(params)).fetchall()
        return [dict(row) for row in rows]

    def count_setting_unlocks(self, doc_id: str | None = None) -> int:
        with self._lock:
            if doc_id:
                row = self.conn.execute(
                    "SELECT COUNT(*) AS c FROM setting_unlocks "
                    "WHERE doc_id = ? AND revoked_at IS NULL",
                    (doc_id,),
                ).fetchone()
            else:
                row = self.conn.execute(
                    "SELECT COUNT(*) AS c FROM setting_unlocks WHERE revoked_at IS NULL"
                ).fetchone()
        return int(row["c"]) if row else 0

    def unlocked_hashes(self, doc_id: str) -> set[str]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT DISTINCT content_hash FROM setting_unlocks "
                "WHERE doc_id = ? AND revoked_at IS NULL",
                (doc_id,),
            ).fetchall()
        return {str(row["content_hash"]) for row in rows}

    def latest_unlock_at(self, doc_id: str) -> str | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT MAX(created_at) AS t FROM setting_unlocks "
                "WHERE doc_id = ? AND revoked_at IS NULL",
                (doc_id,),
            ).fetchone()
        return str(row["t"]) if row and row["t"] else None

    def unlock_breakdown(self) -> dict[str, int]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT doc_id, COUNT(*) AS c FROM setting_unlocks "
                "WHERE revoked_at IS NULL GROUP BY doc_id"
            ).fetchall()
        return {str(row["doc_id"]): int(row["c"]) for row in rows}

    def mark_unlocks_revoked(self, run_key: str, content_hash: str, doc_id: str) -> None:
        with self._lock, self._write():
            self.conn.execute(
                "UPDATE setting_unlocks SET revoked_at = ? "
                "WHERE run_key = ? AND doc_id = ? AND content_hash = ?",
                (now_iso(), run_key, doc_id, content_hash),
            )

    # ---------- P1-0：提案 / 事件流 / 幂等 / 审计 / 候选 ----------
    def next_proposal_seq(self, tenant_key: str) -> int:
        with self._lock:
            row = self.conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS m FROM persona_proposals WHERE tenant_key = ?",
                (tenant_key,),
            ).fetchone()
        return int(row["m"] or 0) + 1

    def insert_proposal(self, row: dict[str, Any]) -> None:
        columns = [
            "id",
            "tenant_key",
            "seq",
            "doc_id",
            "before_text",
            "before_hash",
            "after_text",
            "after_hash",
            "reason",
            "impact",
            "confidence",
            "status",
            "origin",
            "proposed_by",
            "decided_by",
            "decided_at",
            "applied_version_id",
            "created_at",
        ]
        placeholders = ", ".join("?" for _ in columns)
        with self._lock, self._write():
            self.conn.execute(
                f"INSERT INTO persona_proposals({', '.join(columns)}) VALUES ({placeholders})",
                tuple(row.get(column) for column in columns),
            )

    def get_proposal(self, proposal_id: str, tenant_key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM persona_proposals WHERE id = ? AND tenant_key = ?",
                (proposal_id, tenant_key),
            ).fetchone()
        return dict(row) if row else None

    def get_open_proposal_for_doc(
        self, tenant_key: str, doc_id: str
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM persona_proposals "
                "WHERE tenant_key = ? AND doc_id = ? AND status = 'proposed' "
                "ORDER BY id DESC LIMIT 1",
                (tenant_key, doc_id),
            ).fetchone()
        return dict(row) if row else None

    def find_proposal_by_after_hash(
        self, tenant_key: str, after_hash: str, status: str = "proposed"
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM persona_proposals "
                "WHERE tenant_key = ? AND after_hash = ? AND status = ? "
                "ORDER BY id DESC LIMIT 1",
                (tenant_key, after_hash, status),
            ).fetchone()
        return dict(row) if row else None

    def list_proposals(
        self,
        tenant_key: str,
        *,
        status: str | None = None,
        limit: int = 20,
    ) -> tuple[list[dict[str, Any]], int]:
        where = ["tenant_key = ?"]
        params: list[Any] = [tenant_key]
        if status:
            where.append("status = ?")
            params.append(status)
        where_sql = " AND ".join(where)
        with self._lock:
            total = int(
                self.conn.execute(
                    f"SELECT COUNT(*) AS c FROM persona_proposals WHERE {where_sql}",
                    tuple(params),
                ).fetchone()["c"]
            )
            rows = self.conn.execute(
                f"""
                SELECT * FROM persona_proposals WHERE {where_sql}
                ORDER BY COALESCE(decided_at, created_at) DESC, id DESC
                LIMIT ?
                """,
                (*params, max(1, min(int(limit), 50))),
            ).fetchall()
        return [dict(row) for row in rows], total

    def cas_proposal(
        self,
        proposal_id: str,
        tenant_key: str,
        expected_status: str,
        fields: dict[str, Any],
    ) -> int:
        allowed_keys = {
            "status",
            "decided_by",
            "decided_at",
            "applied_version_id",
            "origin",
            "after_text",
            "after_hash",
        }
        payload = {key: value for key, value in fields.items() if key in allowed_keys}
        if not payload:
            return 0
        assignments = ", ".join(f"{key} = ?" for key in payload)
        with self._lock, self._write():
            cursor = self.conn.execute(
                f"UPDATE persona_proposals SET {assignments} "
                "WHERE id = ? AND tenant_key = ? AND status = ?",
                (*payload.values(), proposal_id, tenant_key, expected_status),
            )
            return int(cursor.rowcount or 0)

    def append_proposal_event(self, event: dict[str, Any]) -> int:
        """只追加。唯一索引冲突（同提案同 event_type）直接抛 IntegrityError。"""
        columns = [
            "tenant_key",
            "proposal_id",
            "event_type",
            "from_status",
            "to_status",
            "actor",
            "origin",
            "applied_version_id",
            "seq",
            "detail",
            "occurred_at",
            "created_at",
        ]
        placeholders = ", ".join("?" for _ in columns)
        with self._lock, self._write():
            cursor = self.conn.execute(
                f"INSERT INTO persona_proposal_events({', '.join(columns)}) "
                f"VALUES ({placeholders})",
                tuple(event.get(column) for column in columns),
            )
            return int(cursor.lastrowid or 0)

    def get_proposal_event(
        self, proposal_id: str, event_type: str
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM persona_proposal_events "
                "WHERE proposal_id = ? AND event_type = ?",
                (proposal_id, event_type),
            ).fetchone()
        return dict(row) if row else None

    def list_proposal_events(
        self,
        tenant_key: str,
        *,
        cursor_event_id: int | None = None,
        limit: int = 50,
        event_types: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        where = ["e.tenant_key = ?"]
        params: list[Any] = [tenant_key]
        if cursor_event_id is not None:
            where.append("e.event_id > ?")
            params.append(int(cursor_event_id))
        if event_types:
            placeholders = ", ".join("?" for _ in event_types)
            where.append(f"e.event_type IN ({placeholders})")
            params.extend(event_types)
        sql = f"""
            SELECT e.*, p.seq AS proposal_seq, p.doc_id AS doc_id
            FROM persona_proposal_events e
            LEFT JOIN persona_proposals p ON p.id = e.proposal_id
            WHERE {' AND '.join(where)}
            ORDER BY e.event_id ASC
            LIMIT ?
        """
        params.append(max(1, min(int(limit), 50)))
        with self._lock:
            rows = self.conn.execute(sql, tuple(params)).fetchall()
        return [dict(row) for row in rows]

    def insert_candidate(self, row: dict[str, Any]) -> None:
        columns = [
            "id",
            "tenant_key",
            "content",
            "content_hash",
            "category",
            "subject",
            "knowledge_status",
            "reason",
            "confidence",
            "source_refs",
            "status",
            "memory_id",
            "message",
            "created_at",
            "processed_at",
        ]
        placeholders = ", ".join("?" for _ in columns)
        with self._lock, self._write():
            self.conn.execute(
                f"INSERT INTO memory_candidates({', '.join(columns)}) "
                f"VALUES ({placeholders})",
                tuple(row.get(column) for column in columns),
            )

    def get_candidate(self, candidate_id: str, tenant_key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM memory_candidates WHERE id = ? AND tenant_key = ?",
                (candidate_id, tenant_key),
            ).fetchone()
        return dict(row) if row else None

    def find_candidate_by_hash(
        self, tenant_key: str, content_hash: str
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM memory_candidates "
                "WHERE tenant_key = ? AND content_hash = ? "
                "ORDER BY rowid DESC LIMIT 1",
                (tenant_key, content_hash),
            ).fetchone()
        return dict(row) if row else None

    def append_audit(
        self,
        *,
        action: str,
        tenant_key: str = "",
        subject: str = "",
        target: str = "",
        outcome: str = "success",
        code: str = "OK",
        reason_code: str = "",
        idem_key: str = "",
        detail: dict[str, Any] | None = None,
    ) -> int:
        payload = json.dumps(detail or {}, ensure_ascii=False)
        with self._lock, self._write():
            cursor = self.conn.execute(
                """
                INSERT INTO audit_events(
                    tenant_key, subject, action, target, outcome, code,
                    reason_code, idem_key, detail, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tenant_key,
                    subject,
                    action,
                    target,
                    outcome,
                    code,
                    reason_code,
                    idem_key,
                    payload,
                    now_iso(),
                ),
            )
            return int(cursor.lastrowid or 0)

    def latest_approval_event(self, tenant_key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM audit_events "
                "WHERE action = 'approval_switched' AND target = ? "
                "ORDER BY id DESC LIMIT 1",
                (f"switch:{tenant_key}",),
            ).fetchone()
        return dict(row) if row else None

    def idem_get(
        self, tenant_key: str, op: str, idem_key: str
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM idem_ops WHERE tenant_key = ? AND op = ? AND idem_key = ?",
                (tenant_key, op, idem_key),
            ).fetchone()
        return dict(row) if row else None

    def idem_reserve(
        self,
        *,
        tenant_key: str,
        op: str,
        idem_key: str,
        result_code: str,
        result_json: str,
        subject_type: str,
        subject_id: str,
    ) -> None:
        """占键。冲突抛 sqlite3.IntegrityError，由调用方回滚后按 A 型重查。"""
        with self._lock, self._write():
            self.conn.execute(
                """
                INSERT INTO idem_ops(
                    tenant_key, op, idem_key, result_code, result_json,
                    subject_type, subject_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tenant_key,
                    op,
                    idem_key,
                    result_code,
                    result_json,
                    subject_type,
                    subject_id,
                    now_iso(),
                ),
            )

    def idem_finalize(
        self,
        tenant_key: str,
        op: str,
        idem_key: str,
        *,
        result_code: str,
        result_json: str,
    ) -> None:
        with self._lock, self._write():
            self.conn.execute(
                "UPDATE idem_ops SET result_code = ?, result_json = ? "
                "WHERE tenant_key = ? AND op = ? AND idem_key = ?",
                (result_code, result_json, tenant_key, op, idem_key),
            )

    def get_memory_for_tenant(
        self, memory_id: str, tenant_key: str, legacy_owner: str = ""
    ) -> dict[str, Any] | None:
        row = self.get_memory(memory_id)
        if not row:
            return None
        row_tenant = str(row.get("tenant_key") or "")
        allowed = {str(tenant_key)}
        if legacy_owner and str(tenant_key) == str(legacy_owner):
            allowed.add("")
        return row if row_tenant in allowed else None

    # ---------- 正式剧本（MAMA-MEMORY-DEV-01，独立于 documents 人设/记忆表） ----------
    def insert_script(self, row: dict[str, Any]) -> None:
        with self._lock, self._write():
            self.conn.execute(
                "INSERT INTO scripts (script_id, title, persona_source, story_source, "
                "revision, content_hash, status, created_at, updated_at, published_at, disabled_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    row["script_id"],
                    row["title"],
                    row["persona_source"],
                    row["story_source"],
                    int(row["revision"]),
                    row["content_hash"],
                    row["status"],
                    row["created_at"],
                    row["updated_at"],
                    row.get("published_at"),
                    row.get("disabled_at"),
                ),
            )

    def get_script(self, script_id: str) -> dict[str, Any] | None:
        with self._lock:
            cur = self.conn.execute(
                "SELECT * FROM scripts WHERE script_id = ?", (str(script_id),)
            )
            row = cur.fetchone()
        return dict(row) if row else None

    def list_scripts(self) -> list[dict[str, Any]]:
        with self._lock:
            cur = self.conn.execute(
                "SELECT * FROM scripts ORDER BY created_at DESC, script_id ASC"
            )
            rows = cur.fetchall()
        return [dict(r) for r in rows]

    def update_script(
        self,
        script_id: str,
        *,
        title: str,
        persona_source: str,
        story_source: str,
        revision: int,
        content_hash: str,
        status: str,
        updated_at: str,
        published_at: str | None,
        disabled_at: str | None,
        expected_revision: int,
    ) -> bool:
        with self._lock, self._write():
            cur = self.conn.execute(
                "UPDATE scripts SET title = ?, persona_source = ?, story_source = ?, "
                "revision = ?, content_hash = ?, status = ?, updated_at = ?, "
                "published_at = ?, disabled_at = ? "
                "WHERE script_id = ? AND revision = ?",
                (
                    title,
                    persona_source,
                    story_source,
                    int(revision),
                    content_hash,
                    status,
                    updated_at,
                    published_at,
                    disabled_at,
                    str(script_id),
                    int(expected_revision),
                ),
            )
            return cur.rowcount == 1

    def delete_script(self, script_id: str) -> bool:
        with self.transaction():
            self.conn.execute("DELETE FROM script_versions WHERE script_id = ?", (script_id,))
            cur = self.conn.execute("DELETE FROM scripts WHERE script_id = ?", (script_id,))
            return cur.rowcount > 0

    def insert_script_version(self, row: dict[str, Any]) -> None:
        with self._lock, self._write():
            self.conn.execute(
                "INSERT INTO script_versions (script_id, revision, title, persona_source, "
                "story_source, content_hash, note, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    row["script_id"],
                    int(row["revision"]),
                    row["title"],
                    row["persona_source"],
                    row["story_source"],
                    row["content_hash"],
                    row.get("note"),
                    row["created_at"],
                ),
            )

    def list_script_versions(self, script_id: str) -> list[dict[str, Any]]:
        with self._lock:
            cur = self.conn.execute(
                "SELECT id, script_id, revision, title, content_hash, note, created_at, "
                "LENGTH(persona_source) AS persona_chars, "
                "LENGTH(story_source) AS story_chars "
                "FROM script_versions WHERE script_id = ? ORDER BY revision DESC, id DESC",
                (str(script_id),),
            )
            rows = cur.fetchall()
        return [dict(r) for r in rows]

    def get_script_version(
        self, script_id: str, version_id: int
    ) -> dict[str, Any] | None:
        with self._lock:
            cur = self.conn.execute(
                "SELECT * FROM script_versions WHERE script_id = ? AND id = ?",
                (str(script_id), int(version_id)),
            )
            row = cur.fetchone()
        return dict(row) if row else None

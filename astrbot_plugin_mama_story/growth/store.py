"""Story-side SQLite store for P1-A operational state.

Tables:
- ``growth_state``: per-tenant/story counters, reflection cooldowns and the
  proposal-event cursor.  No persona text is stored here.
- ``notify_outbox``: FIX-04-R1 notification outbox (7 statuses, lease, CAS).

The database is separate from the existing story store; this keeps the P1-A
migration additive and avoids touching story data files.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import sqlite3
import threading
from pathlib import Path
from typing import Any

from .text import now_iso, payload_hash

LOGGER = logging.getLogger(__name__)

OUTBOX_STATUSES = frozenset(
    {
        "pending",
        "sending",
        "platform_found",
        "platform_not_found",
        "send_error",
        "send_unknown",
        "dead",
    }
)


class GrowthStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._conn: sqlite3.Connection | None = None
        self._lock = threading.RLock()

    async def initialize(self) -> None:
        if self._conn is not None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            str(self.path), check_same_thread=False, isolation_level=None
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute("PRAGMA foreign_keys=ON")
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS growth_state (
                  scope_key               TEXT PRIMARY KEY,
                  tenant_key              TEXT NOT NULL,
                  story_id                TEXT NOT NULL DEFAULT '',
                  turn_counter            INTEGER NOT NULL DEFAULT 0,
                  next_reflection_at      INTEGER NOT NULL DEFAULT 10,
                  last_reflection_at      TEXT,
                  last_reflection_status  TEXT NOT NULL DEFAULT '',
                  last_reflection_message TEXT NOT NULL DEFAULT '',
                  last_reflection_code    TEXT NOT NULL DEFAULT '',
                  last_reflection_detail  TEXT NOT NULL DEFAULT '',
                  last_proposal_turn      INTEGER,
                  last_manual_reflection_at TEXT,
                  event_cursor            INTEGER NOT NULL DEFAULT 0,
                  cursor_bootstrapped     INTEGER NOT NULL DEFAULT 0,
                  updated_at              TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS notify_outbox (
                  id                INTEGER PRIMARY KEY AUTOINCREMENT,
                  event             TEXT NOT NULL,
                  ref_type          TEXT NOT NULL,
                  ref_id            TEXT NOT NULL,
                  target_umo        TEXT NOT NULL,
                  payload_json      TEXT NOT NULL,
                  payload_hash      TEXT NOT NULL,
                  status            TEXT NOT NULL,
                  call_made         INTEGER NOT NULL DEFAULT 0,
                  platform_found    INTEGER,
                  platform_accepted INTEGER,
                  delivered         INTEGER,
                  attempts          INTEGER NOT NULL DEFAULT 0,
                  next_retry_at     TEXT,
                  last_error        TEXT NOT NULL DEFAULT '',
                  last_attempt_at   TEXT,
                  claimer           TEXT NOT NULL DEFAULT '',
                  lease_until       TEXT,
                  claim_count       INTEGER NOT NULL DEFAULT 0,
                  call_started_at   TEXT,
                  result_unknown_at TEXT,
                  resend_count      INTEGER NOT NULL DEFAULT 0,
                  created_at        TEXT NOT NULL,
                  updated_at        TEXT NOT NULL,
                  UNIQUE(ref_type, ref_id, event),
                  CHECK (platform_accepted IS NULL),
                  CHECK (delivered IS NULL),
                  CHECK (status IN ('pending','sending','platform_found',
                                    'platform_not_found','send_error',
                                    'send_unknown','dead')),
                  CHECK (status <> 'sending' OR
                         (claimer <> '' AND lease_until IS NOT NULL)),
                  CHECK (status <> 'send_unknown' OR call_made = 1)
                );

                CREATE INDEX IF NOT EXISTS idx_outbox_due
                  ON notify_outbox(status, next_retry_at);
                CREATE INDEX IF NOT EXISTS idx_outbox_lease
                  ON notify_outbox(status, lease_until);

                CREATE TABLE IF NOT EXISTS manual_resend_requests (
                  request_key       TEXT PRIMARY KEY,
                  message_hash      TEXT NOT NULL,
                  outbox_id         INTEGER NOT NULL,
                  actor_umo         TEXT NOT NULL,
                  tenant_key        TEXT NOT NULL,
                  ref_type          TEXT NOT NULL,
                  ref_id            TEXT NOT NULL,
                  status            TEXT NOT NULL,
                  result_code       TEXT NOT NULL DEFAULT '',
                  old_status        TEXT NOT NULL,
                  new_status        TEXT NOT NULL DEFAULT '',
                  resend_count      INTEGER NOT NULL DEFAULT 0,
                  attempts          INTEGER NOT NULL DEFAULT 0,
                  created_at        TEXT NOT NULL,
                  updated_at        TEXT NOT NULL,
                  FOREIGN KEY (outbox_id) REFERENCES notify_outbox(id),
                  UNIQUE (outbox_id, message_hash),
                  CHECK (status IN ('receiving','sending','succeeded',
                                    'platform_not_found','send_unknown',
                                    'rejected','interrupted_before_send',
                                    'interrupted_after_call'))
                );
                CREATE INDEX IF NOT EXISTS idx_manual_request_outbox
                  ON manual_resend_requests(outbox_id, created_at);
                """
            )
            # 兼容旧 growth.db：为早期库补上“最近一次反思结果”列（只增列，不改旧数据）。
            existing_cols = {
                str(row[1])
                for row in self._conn.execute("PRAGMA table_info(growth_state)").fetchall()
            }
            for name, ddl in (
                ("last_reflection_status", "TEXT NOT NULL DEFAULT ''"),
                ("last_reflection_message", "TEXT NOT NULL DEFAULT ''"),
                ("last_reflection_code", "TEXT NOT NULL DEFAULT ''"),
                ("last_reflection_detail", "TEXT NOT NULL DEFAULT ''"),
            ):
                if name not in existing_cols:
                    self._conn.execute(
                        f"ALTER TABLE growth_state ADD COLUMN {name} {ddl}"
                    )

    async def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    # ---------- connection helpers ----------
    def _db(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("growth store is not initialized")
        return self._conn

    def _execute(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._db().execute(sql, params)

    def _one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        with self._lock:
            row = self._db().execute(sql, params).fetchone()
            return dict(row) if row is not None else None

    def _all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(row) for row in self._db().execute(sql, params).fetchall()]

    # ---------- growth state ----------
    def _default_state(
        self, scope_key: str, tenant_key: str, story_id: str
    ) -> dict[str, Any]:
        return {
            "scope_key": scope_key,
            "tenant_key": tenant_key,
            "story_id": story_id,
            "turn_counter": 0,
            "next_reflection_at": random.randint(10, 15),
            "last_reflection_at": None,
            "last_reflection_status": "",
            "last_reflection_message": "",
            "last_reflection_code": "",
            "last_reflection_detail": "",
            "last_proposal_turn": None,
            "last_manual_reflection_at": None,
            "event_cursor": 0,
            "cursor_bootstrapped": 0,
            "updated_at": now_iso(),
        }

    def ensure_state(
        self, scope_key: str, tenant_key: str, story_id: str = ""
    ) -> dict[str, Any]:
        current = self._one(
            "SELECT * FROM growth_state WHERE scope_key = ?", (scope_key,)
        )
        if current is not None:
            return current
        state = self._default_state(scope_key, tenant_key, story_id)
        with self._lock:
            self._db().execute(
                """
                INSERT OR IGNORE INTO growth_state
                  (scope_key, tenant_key, story_id, turn_counter,
                   next_reflection_at, last_reflection_at, last_proposal_turn,
                   last_manual_reflection_at, event_cursor, cursor_bootstrapped,
                   updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    state["scope_key"],
                    state["tenant_key"],
                    state["story_id"],
                    state["turn_counter"],
                    state["next_reflection_at"],
                    state["last_reflection_at"],
                    state["last_proposal_turn"],
                    state["last_manual_reflection_at"],
                    state["event_cursor"],
                    state["cursor_bootstrapped"],
                    state["updated_at"],
                ),
            )
        return (
            self._one("SELECT * FROM growth_state WHERE scope_key = ?", (scope_key,))
            or state
        )

    def save_state(self, state: dict[str, Any]) -> None:
        with self._lock:
            self._db().execute(
                """
                UPDATE growth_state
                   SET turn_counter = ?, next_reflection_at = ?,
                       last_reflection_at = ?,
                       last_reflection_status = ?,
                       last_reflection_message = ?,
                       last_reflection_code = ?,
                       last_reflection_detail = ?,
                       last_proposal_turn = ?,
                       last_manual_reflection_at = ?, event_cursor = ?,
                       cursor_bootstrapped = ?, updated_at = ?
                 WHERE scope_key = ?
                """,
                (
                    int(state.get("turn_counter") or 0),
                    int(state.get("next_reflection_at") or 10),
                    state.get("last_reflection_at"),
                    str(state.get("last_reflection_status") or ""),
                    str(state.get("last_reflection_message") or ""),
                    str(state.get("last_reflection_code") or ""),
                    str(state.get("last_reflection_detail") or ""),
                    state.get("last_proposal_turn"),
                    state.get("last_manual_reflection_at"),
                    int(state.get("event_cursor") or 0),
                    int(state.get("cursor_bootstrapped") or 0),
                    now_iso(),
                    state["scope_key"],
                ),
            )

    def get_counter(
        self, tenant_key: str, story_id: str
    ) -> dict[str, Any]:
        scope_key = f"story:{tenant_key}:{story_id}"
        return self.ensure_state(scope_key, tenant_key, story_id)

    def bump_turn(
        self, tenant_key: str, story_id: str, next_interval: int | None = None
    ) -> tuple[dict[str, Any], bool]:
        state = self.get_counter(tenant_key, story_id)
        state["turn_counter"] = int(state.get("turn_counter") or 0) + 1
        trigger = state["turn_counter"] >= int(state.get("next_reflection_at") or 10)
        if trigger:
            state["turn_counter"] = 0
            state["next_reflection_at"] = int(
                next_interval or random.randint(10, 15)
            )
        self.save_state(state)
        return state, trigger

    def set_last_reflection(self, state: dict[str, Any]) -> None:
        state["last_reflection_at"] = now_iso()
        self.save_state(state)

    def set_last_proposal_turn(self, state: dict[str, Any], turn_count: int) -> None:
        state["last_proposal_turn"] = int(turn_count)
        self.save_state(state)

    def set_last_manual_reflection(self, state: dict[str, Any]) -> None:
        state["last_manual_reflection_at"] = now_iso()
        self.save_state(state)

    def set_reflection_result(
        self,
        state: dict[str, Any],
        *,
        status: str,
        message: str,
        code: str = "",
        detail: dict[str, Any] | None = None,
    ) -> None:
        """记录最近一次反思的结果/失败原因，供管理页与 /成长 状态显示。"""
        import json

        state["last_reflection_at"] = now_iso()
        state["last_reflection_status"] = str(status or "")[:32]
        state["last_reflection_message"] = str(message or "")[:1000]
        state["last_reflection_code"] = str(code or "")[:64]
        try:
            state["last_reflection_detail"] = json.dumps(
                detail or {}, ensure_ascii=False
            )[:2000]
        except Exception:
            state["last_reflection_detail"] = "{}"
        self.save_state(state)

    def get_event_cursor(self, tenant_key: str) -> tuple[int, bool]:
        state = self.ensure_state(f"tenant:{tenant_key}", tenant_key, "")
        return int(state.get("event_cursor") or 0), bool(
            state.get("cursor_bootstrapped")
        )

    def set_event_cursor(
        self, tenant_key: str, event_id: int, *, bootstrapped: bool = True
    ) -> None:
        state = self.ensure_state(f"tenant:{tenant_key}", tenant_key, "")
        state["event_cursor"] = int(event_id)
        state["cursor_bootstrapped"] = 1 if bootstrapped else 0
        self.save_state(state)

    # ---------- outbox ----------
    def enqueue(
        self,
        *,
        event: str,
        ref_type: str,
        ref_id: str,
        target_umo: str,
        payload: dict[str, Any],
    ) -> bool:
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        created = now_iso()
        with self._lock:
            cursor = self._db().execute(
                """
                INSERT OR IGNORE INTO notify_outbox
                  (event, ref_type, ref_id, target_umo, payload_json,
                   payload_hash, status, call_made, platform_found,
                   platform_accepted, delivered, attempts, next_retry_at,
                   last_error, last_attempt_at, claimer, lease_until,
                   claim_count, call_started_at, result_unknown_at,
                   resend_count, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, NULL, NULL, NULL,
                        0, NULL, '', NULL, '', NULL, 0, NULL, NULL, 0, ?, ?)
                """,
                (
                    str(event),
                    str(ref_type),
                    str(ref_id),
                    str(target_umo),
                    encoded,
                    payload_hash(payload),
                    created,
                    created,
                ),
            )
            return cursor.rowcount == 1

    def exists(self, ref_type: str, ref_id: str, event: str) -> bool:
        row = self._one(
            """
            SELECT 1 AS hit FROM notify_outbox
             WHERE ref_type = ? AND ref_id = ? AND event = ?
             LIMIT 1
            """,
            (str(ref_type), str(ref_id), str(event)),
        )
        return row is not None

    def next_pending(self, now: str) -> dict[str, Any] | None:
        return self._one(
            """
            SELECT * FROM notify_outbox
             WHERE status = 'pending'
               AND (next_retry_at IS NULL OR next_retry_at <= ?)
             ORDER BY id ASC
             LIMIT 1
            """,
            (now,),
        )

    def claim(
        self, row_id: int, claimer: str, now: str, lease_until: str
    ) -> bool:
        with self._lock:
            cursor = self._db().execute(
                """
                UPDATE notify_outbox
                   SET status = 'sending',
                       claimer = ?,
                       lease_until = ?,
                       claim_count = claim_count + 1,
                       call_made = 0,
                       updated_at = ?
                 WHERE id = ?
                   AND status = 'pending'
                   AND (next_retry_at IS NULL OR next_retry_at <= ?)
                """,
                (claimer, lease_until, now, int(row_id), now),
            )
            return cursor.rowcount == 1

    def mark_call_started(
        self, row_id: int, claimer: str, now: str
    ) -> bool:
        with self._lock:
            cursor = self._db().execute(
                """
                UPDATE notify_outbox
                   SET call_made = 1,
                       call_started_at = ?,
                       updated_at = ?
                 WHERE id = ? AND claimer = ? AND status = 'sending'
                """,
                (now, now, int(row_id), claimer),
            )
            return cursor.rowcount == 1

    def finish_result(
        self,
        *,
        row_id: int,
        claimer: str,
        status: str,
        platform_found: int | None,
        last_error: str,
        next_retry_at: str | None,
        now: str,
        count_attempt: bool = True,
    ) -> bool:
        with self._lock:
            cursor = self._db().execute(
                """
                UPDATE notify_outbox
                   SET status = ?,
                       platform_found = ?,
                       last_error = ?,
                       attempts = attempts + ?,
                       last_attempt_at = ?,
                       next_retry_at = ?,
                       claimer = '',
                       lease_until = NULL,
                       updated_at = ?
                 WHERE id = ? AND claimer = ? AND status = 'sending'
                """,
                (
                    status,
                    platform_found,
                    str(last_error or "")[:500],
                    1 if count_attempt else 0,
                    now,
                    next_retry_at,
                    now,
                    int(row_id),
                    claimer,
                ),
            )
            return cursor.rowcount == 1

    def finish_unknown(
        self,
        *,
        row_id: int,
        claimer: str,
        last_error: str,
        now: str,
        count_attempt: bool = True,
    ) -> bool:
        with self._lock:
            cursor = self._db().execute(
                """
                UPDATE notify_outbox
                   SET status = 'send_unknown',
                       platform_found = NULL,
                       last_error = ?,
                       attempts = attempts + ?,
                       last_attempt_at = ?,
                       next_retry_at = NULL,
                       claimer = '',
                       lease_until = NULL,
                       result_unknown_at = ?,
                       updated_at = ?
                 WHERE id = ? AND claimer = ? AND status = 'sending'
                """,
                (
                    str(last_error or "")[:500],
                    1 if count_attempt else 0,
                    now,
                    now,
                    now,
                    int(row_id),
                    claimer,
                ),
            )
            return cursor.rowcount == 1

    def lease_recover(self, now: str) -> tuple[int, int]:
        requeued = 0
        unknown = 0
        with self._lock:
            cursor = self._db().execute(
                """
                UPDATE notify_outbox
                   SET status = 'pending', claimer = '', lease_until = NULL,
                       updated_at = ?
                 WHERE status = 'sending'
                   AND lease_until IS NOT NULL
                   AND lease_until < ?
                   AND call_made = 0
                   AND claimer NOT LIKE 'manual:%'
                """,
                (now, now),
            )
            requeued = cursor.rowcount
            cursor = self._db().execute(
                """
                UPDATE notify_outbox
                   SET status = 'send_unknown', claimer = '',
                       lease_until = NULL, result_unknown_at = ?,
                       attempts = attempts + 1, updated_at = ?
                 WHERE status = 'sending'
                   AND lease_until IS NOT NULL
                   AND lease_until < ?
                   AND call_made = 1
                   AND claimer NOT LIKE 'manual:%'
                """,
                (now, now, now),
            )
            unknown = cursor.rowcount
            # Manual resend interrupted before the external call: it must not
            # be re-queued as an automatic attempt.  Park it in dead so the
            # user can explicitly retry again.
            self._db().execute(
                """
                UPDATE notify_outbox
                   SET status = 'dead', claimer = '', lease_until = NULL,
                       next_retry_at = NULL,
                       last_error = 'manual_interrupted_before_send',
                       updated_at = ?
                 WHERE status = 'sending'
                   AND lease_until IS NOT NULL
                   AND lease_until < ?
                   AND call_made = 0
                   AND claimer LIKE 'manual:%'
                """,
                (now, now),
            )
            # Manual resend interrupted after the call started is an unknown
            # result, not an automatic failure; attempts stays unchanged.
            self._db().execute(
                """
                UPDATE notify_outbox
                   SET status = 'send_unknown', claimer = '',
                       lease_until = NULL, result_unknown_at = ?,
                       last_error = 'manual_interrupted_after_call',
                       updated_at = ?
                 WHERE status = 'sending'
                   AND lease_until IS NOT NULL
                   AND lease_until < ?
                   AND call_made = 1
                   AND claimer LIKE 'manual:%'
                """,
                (now, now, now),
            )
            self._db().execute(
                """
                UPDATE manual_resend_requests
                   SET status = 'interrupted_before_send',
                       result_code = 'manual_interrupted_before_send',
                       new_status = 'dead', updated_at = ?
                 WHERE status = 'sending'
                   AND outbox_id IN (
                     SELECT id FROM notify_outbox
                      WHERE status = 'dead'
                        AND last_error = 'manual_interrupted_before_send'
                   )
                """,
                (now,),
            )
            self._db().execute(
                """
                UPDATE manual_resend_requests
                   SET status = 'interrupted_after_call',
                       result_code = 'manual_interrupted_after_call',
                       new_status = 'send_unknown', updated_at = ?
                 WHERE status = 'sending'
                   AND outbox_id IN (
                     SELECT id FROM notify_outbox
                      WHERE status = 'send_unknown'
                        AND last_error = 'manual_interrupted_after_call'
                   )
                """,
                (now,),
            )
        return requeued, unknown

    def dead_fallback(self, batch: int = 200) -> int:
        with self._lock:
            cursor = self._db().execute(
                """
                UPDATE notify_outbox
                   SET status = 'dead', next_retry_at = NULL, updated_at = ?
                 WHERE id IN (
                   SELECT id FROM notify_outbox
                    WHERE (status = 'platform_not_found' AND attempts >= 4)
                       OR (status = 'send_error' AND attempts >= 2)
                    ORDER BY id ASC
                    LIMIT ?
                 )
                """,
                (now_iso(), int(batch)),
            )
            return cursor.rowcount

    def requeue_due(self, now: str, batch: int = 200) -> tuple[int, int]:
        pnf = 0
        err = 0
        with self._lock:
            cursor = self._db().execute(
                """
                UPDATE notify_outbox
                   SET status = 'pending', claimer = '', lease_until = NULL,
                       platform_found = NULL, call_made = 0, updated_at = ?
                 WHERE id IN (
                   SELECT id FROM notify_outbox
                    WHERE status = 'platform_not_found'
                      AND next_retry_at IS NOT NULL
                      AND next_retry_at <= ?
                      AND attempts < 4
                    ORDER BY next_retry_at ASC, id ASC
                    LIMIT ?
                 )
                """,
                (now, now, int(batch)),
            )
            pnf = cursor.rowcount
            cursor = self._db().execute(
                """
                UPDATE notify_outbox
                   SET status = 'pending', claimer = '', lease_until = NULL,
                       platform_found = NULL, call_made = 0, updated_at = ?
                 WHERE id IN (
                   SELECT id FROM notify_outbox
                    WHERE status = 'send_error'
                      AND next_retry_at IS NOT NULL
                      AND next_retry_at <= ?
                      AND attempts < 2
                    ORDER BY next_retry_at ASC, id ASC
                    LIMIT ?
                 )
                """,
                (now, now, int(batch)),
            )
            err = cursor.rowcount
        return pnf, err

    def orphan_rows(self, limit: int = 200) -> list[dict[str, Any]]:
        return self._all(
            """
            SELECT id, status, attempts, claim_count, resend_count,
                   last_error, updated_at
              FROM notify_outbox
             WHERE status IN ('platform_not_found', 'send_error')
               AND next_retry_at IS NULL
             ORDER BY id ASC
             LIMIT ?
            """,
            (int(limit),),
        )

    def get(self, row_id: int) -> dict[str, Any] | None:
        return self._one("SELECT * FROM notify_outbox WHERE id = ?", (int(row_id),))

    def find_ref(self, ref: str) -> dict[str, Any] | None:
        text = str(ref or "").strip()
        if not text:
            return None
        if text.isdigit():
            found = self.get(int(text))
            if found is not None:
                return found
        return self._one(
            """
            SELECT * FROM notify_outbox
             WHERE ref_id = ?
             ORDER BY id DESC
             LIMIT 1
            """,
            (text,),
        )

    def get_manual_request(self, request_key: str) -> dict[str, Any] | None:
        return self._one(
            "SELECT * FROM manual_resend_requests WHERE request_key = ?",
            (str(request_key or ""),),
        )

    def claim_manual_request(
        self,
        ref: str,
        request_key: str,
        message_hash: str,
        actor_umo: str,
        tenant_key: str,
        claimer: str,
        now: str,
        lease_until: str,
    ) -> tuple[str, dict[str, Any] | None, dict[str, Any] | None]:
        """Claim exactly once for a stable manual request key.

        The request row and the outbox CAS share one SQLite transaction.  A
        duplicate key never reaches the update, and a crash after the insert
        can safely retry the same request.
        """
        row = self.find_ref(ref)
        if row is None:
            return "NOT_FOUND", None, None
        row_id = int(row["id"])
        ref_type = str(row.get("ref_type") or "")
        ref_id = str(row.get("ref_id") or "")
        terminal = {
            "succeeded",
            "platform_not_found",
            "send_unknown",
            "rejected",
            "interrupted_before_send",
            "interrupted_after_call",
        }
        with self._lock:
            db = self._db()
            try:
                db.execute("BEGIN IMMEDIATE")
                existing = db.execute(
                    "SELECT * FROM manual_resend_requests WHERE request_key = ?",
                    (str(request_key),),
                ).fetchone()
                if existing is not None:
                    request = dict(existing)
                    if request.get("actor_umo") != actor_umo:
                        db.execute("ROLLBACK")
                        return "REQUEST_ACTOR_MISMATCH", self.get(row_id), request
                    if request.get("status") in terminal:
                        db.execute("COMMIT")
                        return "DUPLICATE", self.get(row_id), request
                    if request.get("status") == "sending":
                        outbox = db.execute(
                            "SELECT * FROM notify_outbox WHERE id = ?", (row_id,)
                        ).fetchone()
                        outbox = dict(outbox) if outbox is not None else {}
                        if outbox.get("status") == "sending":
                            db.execute("COMMIT")
                            return "IN_PROGRESS", outbox, request
                        mapped = self._request_status_from_outbox(outbox)
                        db.execute(
                            """
                            UPDATE manual_resend_requests
                               SET status = ?, result_code = ?, new_status = ?,
                                   resend_count = ?, attempts = ?, updated_at = ?
                             WHERE request_key = ?
                            """,
                            (
                                mapped,
                                str(outbox.get("last_error") or ""),
                                str(outbox.get("status") or ""),
                                int(outbox.get("resend_count") or 0),
                                int(outbox.get("attempts") or 0),
                                now,
                                str(request_key),
                            ),
                        )
                        db.execute("COMMIT")
                        request["status"] = mapped
                        return "DUPLICATE", outbox, request
                    # receiving: a previous process died before the CAS; fall through.
                else:
                    same_message = db.execute(
                        """
                        SELECT * FROM manual_resend_requests
                         WHERE outbox_id = ? AND message_hash = ?
                        """,
                        (row_id, str(message_hash)),
                    ).fetchone()
                    if same_message is not None:
                        request = dict(same_message)
                        db.execute("ROLLBACK")
                        if request.get("actor_umo") != actor_umo:
                            return "REQUEST_ACTOR_MISMATCH", self.get(row_id), request
                        return "DUPLICATE", self.get(row_id), request
                    db.execute(
                        """
                        INSERT INTO manual_resend_requests
                          (request_key, message_hash, outbox_id, actor_umo,
                           tenant_key, ref_type, ref_id, status, result_code,
                           old_status, new_status, resend_count, attempts,
                           created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, 'receiving', '', ?, '',
                                0, 0, ?, ?)
                        """,
                        (
                            str(request_key),
                            str(message_hash),
                            row_id,
                            str(actor_umo),
                            str(tenant_key),
                            ref_type,
                            ref_id,
                            str(row.get("status") or ""),
                            now,
                            now,
                        ),
                    )
                cursor = db.execute(
                    """
                    UPDATE notify_outbox
                       SET status = 'sending',
                           claimer = ?,
                           lease_until = ?,
                           call_made = 0,
                           next_retry_at = NULL,
                           platform_found = NULL,
                           last_error = '',
                           resend_count = resend_count + 1,
                           claim_count = claim_count + 1,
                           updated_at = ?
                     WHERE id = ? AND status IN ('send_unknown', 'dead')
                    """,
                    (claimer, lease_until, now, row_id),
                )
                if cursor.rowcount != 1:
                    db.execute(
                        """
                        UPDATE manual_resend_requests
                           SET status = 'rejected', result_code = 'STATUS_NOT_RESENDABLE',
                               new_status = ?, updated_at = ?
                         WHERE request_key = ?
                        """,
                        (str(row.get("status") or ""), now, str(request_key)),
                    )
                    db.execute("COMMIT")
                    return "ALREADY_SAVED", self.get(row_id), self.get_manual_request(request_key)
                db.execute(
                    """
                    UPDATE manual_resend_requests
                       SET status = 'sending', new_status = 'sending',
                           resend_count = resend_count + 1, updated_at = ?
                     WHERE request_key = ?
                    """,
                    (now, str(request_key)),
                )
                db.execute("COMMIT")
                return "SAVED", self.get(row_id), self.get_manual_request(request_key)
            except Exception:
                try:
                    db.execute("ROLLBACK")
                except Exception:
                    pass
                raise

    def complete_manual_request(
        self,
        request_key: str,
        status: str,
        *,
        result_code: str = "",
        now: str,
    ) -> None:
        row = self.get_manual_request(request_key)
        if row is None:
            return
        outbox = self.get(int(row["outbox_id"])) or {}
        self._execute(
            """
            UPDATE manual_resend_requests
               SET status = ?, result_code = ?, new_status = ?,
                   resend_count = ?, attempts = ?, updated_at = ?
             WHERE request_key = ?
            """,
            (
                str(status),
                str(result_code or "")[:500],
                str(outbox.get("status") or ""),
                int(outbox.get("resend_count") or 0),
                int(outbox.get("attempts") or 0),
                now,
                str(request_key),
            ),
        )

    @staticmethod
    def _request_status_from_outbox(outbox: dict[str, Any]) -> str:
        status = str(outbox.get("status") or "")
        last_error = str(outbox.get("last_error") or "")
        if status == "platform_found":
            return "succeeded"
        if status == "dead" and last_error == "manual_interrupted_before_send":
            return "interrupted_before_send"
        if status == "send_unknown" and last_error == "manual_interrupted_after_call":
            return "interrupted_after_call"
        if status == "dead":
            return "platform_not_found"
        if status == "send_unknown":
            return "send_unknown"
        return "interrupted_after_call"

    def claim_manual(
        self, ref: str, claimer: str, now: str, lease_until: str
    ) -> tuple[str, dict[str, Any] | None]:
        """Atomically move an unresolved notification into a manual send attempt.

        ``resend_count`` is the manual audit counter.  It is incremented here,
        once per accepted manual request, and never touches ``attempts``.
        """
        row = self.find_ref(ref)
        if row is None:
            return "NOT_FOUND", None
        with self._lock:
            cursor = self._db().execute(
                """
                UPDATE notify_outbox
                   SET status = 'sending',
                       claimer = ?,
                       lease_until = ?,
                       call_made = 0,
                       next_retry_at = NULL,
                       platform_found = NULL,
                       last_error = '',
                       resend_count = resend_count + 1,
                       claim_count = claim_count + 1,
                       updated_at = ?
                 WHERE id = ? AND status IN ('send_unknown', 'dead')
                """,
                (claimer, lease_until, now, int(row["id"])),
            )
        if cursor.rowcount == 1:
            return "SAVED", self.get(int(row["id"]))
        return "ALREADY_SAVED", self.get(int(row["id"]))

    def resend(self, ref: str, now: str) -> tuple[str, dict[str, Any] | None]:
        row = self.find_ref(ref)
        if row is None:
            return "NOT_FOUND", None
        with self._lock:
            cursor = self._db().execute(
                """
                UPDATE notify_outbox
                   SET status = 'pending', call_made = 0, claimer = '',
                       lease_until = NULL, next_retry_at = ?,
                       platform_found = NULL,
                       resend_count = resend_count + 1, updated_at = ?
                 WHERE id = ? AND status IN ('send_unknown', 'dead')
                """,
                (now, now, int(row["id"])),
            )
        if cursor.rowcount == 1:
            return "SAVED", self.get(int(row["id"]))
        return "ALREADY_SAVED", self.get(int(row["id"]))

    def stats(self) -> dict[str, int]:
        rows = self._all(
            "SELECT status, COUNT(*) AS count FROM notify_outbox GROUP BY status"
        )
        result = {name: 0 for name in sorted(OUTBOX_STATUSES)}
        for row in rows:
            result[str(row["status"])] = int(row["count"])
        return result

    def count_unresolved(self) -> int:
        row = self._one(
            """
            SELECT COUNT(*) AS count FROM notify_outbox
             WHERE status IN ('send_unknown', 'dead')
            """
        )
        return int((row or {}).get("count") or 0)

    def pending_count(self) -> int:
        row = self._one(
            "SELECT COUNT(*) AS count FROM notify_outbox WHERE status = 'pending'"
        )
        return int((row or {}).get("count") or 0)

    async def async_stats(self) -> dict[str, int]:
        await asyncio.sleep(0)
        return self.stats()
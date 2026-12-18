"""P1-0 服务边界补充测试：拒绝路径、撤回漂移、事件分页、幂等作用域、TEST 写拒绝、迁移备份。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

from astrbot_plugin_mama_memory.core.db import Database

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_p10_identity_isolation import (  # noqa: E402
    ActiveEvent,
    OWNER,
    OTHER,
    PROD,
    TEST,
    make_env,
)


class ServiceEdgesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp, self.plugin, self.service = make_env()
        self.db = self.plugin.db
        self.owner_umo = f"{PROD}:FriendMessage:{OWNER}"
        self.story_umo = f"{PROD}:FriendMessage:{OTHER}"
        self.test_umo = f"{TEST}:FriendMessage:{OWNER}"

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def payload(self, doc_id: str, text: str) -> dict:
        doc = self.db.get_document(doc_id)
        return {
            "doc_id": doc_id,
            "new_content": (doc["content"] or "") + "\n\n" + text,
            "reason": "edge",
            "impact": "low",
            "before_hash": doc["content_hash"],
        }

    def propose(self, doc_id: str, text: str, key: str) -> str:
        with ActiveEvent(self.owner_umo):
            result = self.service.propose_persona_change(
                self.service.handle, self.owner_umo, self.payload(doc_id, text), key
            )
        self.assertEqual(result["code"], "SAVED")
        return result["data"]["proposal"]["proposal_id"]

    def test_reject_terminal_and_event(self) -> None:
        pid = self.propose("core_persona", "拒绝路径。", "rej-1")
        with ActiveEvent(self.owner_umo):
            rejected = self.service.decide_persona_proposal(
                self.service.handle, self.owner_umo, pid, "reject", "rej-2"
            )
            self.assertEqual(rejected["code"], "SAVED")
            self.assertEqual(rejected["data"]["proposal"]["status"], "rejected")
            again = self.service.decide_persona_proposal(
                self.service.handle, self.owner_umo, pid, "reject", "rej-3"
            )
            self.assertEqual(again["code"], "ALREADY_SAVED")
            approve = self.service.decide_persona_proposal(
                self.service.handle, self.owner_umo, pid, "approve", "rej-4"
            )
            self.assertEqual(approve["code"], "CONFLICT")
            self.assertEqual(approve["reason_code"], "TERMINAL_STATE")
            events = self.service.list_proposal_events(self.service.handle, self.owner_umo)
            self.assertEqual(
                [item["event_type"] for item in events["data"]["items"]],
                ["proposed", "rejected"],
            )

    def test_revoke_after_external_drift_conflicts(self) -> None:
        pid = self.propose("core_persona", "撤回漂移。", "rev-1")
        with ActiveEvent(self.owner_umo):
            approved = self.service.decide_persona_proposal(
                self.service.handle, self.owner_umo, pid, "approve", "rev-2"
            )
            self.assertEqual(approved["code"], "SAVED")
        doc = self.db.get_document("core_persona")
        self.plugin.persona_store.save_document(
            "core_persona",
            (doc["content"] or "") + "\n\n外部直接改动",
            allow_builtin_write=True,
        )
        with ActiveEvent(self.owner_umo):
            revoked = self.service.revoke_persona_change(
                self.service.handle, self.owner_umo, pid, "rev-3"
            )
        self.assertEqual(revoked["code"], "CONFLICT")
        self.assertEqual(revoked["reason_code"], "DOC_CHANGED_SINCE_APPLY")

    def test_event_cursor_pagination_is_stable(self) -> None:
        first = self.propose("core_persona", "分页 A。", "pg-1")
        second = self.propose("worldview", "分页 B。", "pg-2")
        with ActiveEvent(self.owner_umo):
            for pid, key in ((first, "pg-3"), (second, "pg-4")):
                self.service.decide_persona_proposal(
                    self.service.handle, self.owner_umo, pid, "reject", key
                )
            page1 = self.service.list_proposal_events(
                self.service.handle, self.owner_umo, limit=2
            )
            self.assertEqual(len(page1["data"]["items"]), 2)
            self.assertTrue(page1["data"]["has_more"])
            cursor = page1["data"]["next_cursor"]
            self.assertIsInstance(cursor, dict)
            page2 = self.service.list_proposal_events(
                self.service.handle, self.owner_umo, cursor=cursor, limit=2
            )
        ids = [item["event_id"] for item in page1["data"]["items"] + page2["data"]["items"]]
        self.assertEqual(ids, sorted(ids))
        self.assertEqual(len(ids), 4)
        self.assertEqual(len(set(ids)), 4)

    def test_same_key_different_operations_do_not_collide(self) -> None:
        self.propose("core_persona", "同键不同操作。", "shared-key")
        with ActiveEvent(self.owner_umo):
            switched = self.service.set_persona_approval(
                self.service.handle, self.owner_umo, False, "shared-key"
            )
        self.assertEqual(switched["code"], "SAVED")
        rows = self.db.conn.execute(
            "SELECT COUNT(*) AS c FROM idem_ops WHERE idem_key='shared-key'"
        ).fetchone()["c"]
        self.assertEqual(rows, 2)

    def test_test_role_all_writes_denied(self) -> None:
        with ActiveEvent(self.test_umo):
            h = self.service.handle
            self.assertEqual(
                self.service.propose_persona_change(
                    h, self.test_umo, self.payload("core_persona", "x"), "t-1"
                )["code"],
                "DENIED",
            )
            self.assertEqual(
                self.service.decide_persona_proposal(h, self.test_umo, "p", "approve", "t-2")["code"],
                "DENIED",
            )
            self.assertEqual(
                self.service.revoke_persona_change(h, self.test_umo, "p", "t-3")["code"],
                "DENIED",
            )
            self.assertEqual(
                self.service.set_persona_approval(h, self.test_umo, True, "t-4")["code"],
                "DENIED",
            )
            self.assertEqual(
                self.service.submit_memory_candidate(
                    h, self.test_umo, {"content": "x", "category": "habit", "subject": "gaga"}, "t-5"
                )["code"],
                "DENIED",
            )

    def test_legacy_owner_configured_can_read(self) -> None:
        self.db.insert_memory(
            {
                "id": None,
                "content": "历史归属已配置。",
                "normalized": "历史归属已配置。",
                "content_hash": "legacy-configured",
                "category": "habit",
                "subject": "gaga",
                "knowledge_status": "told",
                "review_status": "confirmed",
                "confidence": 0.9,
                "importance": 3,
                "is_long_term": 1,
                "status": "active",
                "evidence_count": 1,
                "event_time_precision": "",
                "tenant_key": "",
            }
        )
        self.assertEqual(
            len(self.db.list_memories(tenant_key=PROD, legacy_owner=PROD)["items"]), 1
        )
        self.assertEqual(
            len(self.db.list_memories(tenant_key=TEST, legacy_owner=PROD)["items"]), 0
        )

    def test_list_proposals_status_filter(self) -> None:
        first = self.propose("core_persona", "筛选 A。", "flt-1")
        self.propose("worldview", "筛选 B。", "flt-2")
        with ActiveEvent(self.owner_umo):
            self.service.decide_persona_proposal(
                self.service.handle, self.owner_umo, first, "reject", "flt-3"
            )
            rejected = self.service.list_persona_proposals(
                self.service.handle, self.owner_umo, status="rejected"
            )
            proposed = self.service.list_persona_proposals(
                self.service.handle, self.owner_umo, status="proposed"
            )
        self.assertEqual([row["proposal_id"] for row in rejected["data"]["items"]], [first])
        self.assertEqual(len(proposed["data"]["items"]), 1)


class MigrationBackupTest(unittest.TestCase):
    def test_upgrade_creates_verified_backup(self) -> None:
        with tempfile.TemporaryDirectory(
            prefix="szw_p10_bak_", ignore_cleanup_errors=True
        ) as tmp:
            path = Path(tmp) / "memory.db"
            db = Database(path)
            db.conn.execute(
                "INSERT INTO memories(id, category, subject, content, normalized, content_hash,"
                " status, event_time_precision, recorded_at, updated_at, created_at)"
                " VALUES ('m1','habit','gaga','历史','历史','h1','active','','','','')"
            )
            db.conn.execute("UPDATE schema_meta SET value='3' WHERE key='schema_version'")
            db.conn.commit()
            db.close()
            db2 = Database(path)
            self.assertEqual(db2.get_meta("schema_version"), "4")
            self.assertEqual(db2.migration_report["integrity"], "ok")
            backups = list(Path(tmp).glob("memory.db.bak-v4-*"))
            self.assertEqual(len(backups), 1)
            self.assertGreater(backups[0].stat().st_size, 0)
            db2.close()

    def test_fresh_database_is_v4(self) -> None:
        with tempfile.TemporaryDirectory(prefix="szw_p10_new_") as tmp:
            db = Database(Path(tmp) / "memory.db")
            self.assertEqual(db.get_meta("schema_version"), "4")
            tables = {
                row["name"]
                for row in db.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            self.assertTrue(
                {
                    "persona_proposals",
                    "memory_candidates",
                    "audit_events",
                    "persona_proposal_events",
                    "idem_ops",
                }
                <= tables
            )
            db.close()


if __name__ == "__main__":
    unittest.main()
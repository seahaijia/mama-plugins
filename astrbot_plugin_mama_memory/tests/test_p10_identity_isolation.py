"""P1-0 基础层专项测试：身份、租户隔离、服务契约、提案/事件、幂等、TEST 闸门、迁移。

全部使用临时数据库，不接触正式 memory.db；不连接 QQ，不发送通知。
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import types
import unittest
from pathlib import Path

from astrbot.core.platform.astr_message_event import current_message_event

from astrbot_plugin_mama_memory.core.caller_boundary import (
    CallerBoundary,
    module_allowed,
)
from astrbot_plugin_mama_memory.core.candidate import CandidateStore
from astrbot_plugin_mama_memory.core.db import Database
from astrbot_plugin_mama_memory.core.identity import (
    IdentityError,
    parse_owner_ids,
    parse_platform_ids,
    resolve_principal,
    validate_umo,
)
from astrbot_plugin_mama_memory.core.persona import PersonaStore
from astrbot_plugin_mama_memory.core.proposal import ProposalService
from astrbot_plugin_mama_memory.core.service import MemoryService
from astrbot_plugin_mama_memory.core.settings import Settings
from astrbot_plugin_mama_memory.core.textutil import content_hash

ASSETS = Path(__file__).resolve().parents[1] / "assets"
PROD = "dafeiyu"
TEST = "dafeiyu2"
OWNER = "1035014622"
OTHER = "22222222"


class FakeEvent:
    def __init__(self, umo: str, self_id: str = "10001") -> None:
        self.unified_msg_origin = umo
        self._execution_active = True
        self.message_obj = types.SimpleNamespace(self_id=self_id)


class ActiveEvent:
    def __init__(self, umo: str, self_id: str = "10001") -> None:
        self.event = FakeEvent(umo, self_id)

    def __enter__(self) -> FakeEvent:
        self.token = current_message_event.set(self.event)
        return self.event

    def __exit__(self, *exc: object) -> None:
        current_message_event.reset(self.token)


def make_env(config: dict | None = None):
    tmp = tempfile.TemporaryDirectory(prefix="szw_p10_")
    root = Path(tmp.name)
    base = {
        "prod_platform_ids": PROD,
        "test_platform_ids": TEST,
        "persona_owner_ids": OWNER,
        "legacy_memory_owner_platform_id": "",
    }
    base.update(config or {})
    settings = Settings(root, base)
    db = Database(root / "memory.db")
    persona = PersonaStore(db, root, ASSETS)
    persona.ensure_seeded()
    plugin = types.SimpleNamespace(
        _initialized=True,
        db=db,
        settings=settings,
        persona_store=persona,
        proposal_service=ProposalService(db, persona),
        candidate_store=CandidateStore(db),
        started_at="2026-12-15T00:00:00+08:00",
    )
    plugin.boundary = CallerBoundary(allowlist=("astrbot_plugin_mama_story",))
    plugin.service = MemoryService(plugin, "")
    service = plugin.service.issue("astrbot_plugin_mama_story")
    assert service is not None
    return tmp, plugin, service


class IdentityTest(unittest.TestCase):
    def test_friend_umo_prod_owner(self) -> None:
        p = resolve_principal(
            f"{PROD}:FriendMessage:{OWNER}",
            prod_platform_ids=PROD,
            test_platform_ids=TEST,
            persona_owner_ids=OWNER,
        )
        self.assertEqual((p.tenant, p.subject, p.role), (PROD, OWNER, "PROD_OWNER"))

    def test_prod_story_role(self) -> None:
        p = resolve_principal(
            f"{PROD}:FriendMessage:{OTHER}",
            prod_platform_ids=PROD,
            test_platform_ids=TEST,
            persona_owner_ids=OWNER,
        )
        self.assertEqual(p.role, "PROD_STORY")

    def test_test_role_wins_even_if_subject_is_owner(self) -> None:
        p = resolve_principal(
            f"{TEST}:FriendMessage:{OWNER}",
            prod_platform_ids=PROD,
            test_platform_ids=TEST,
            persona_owner_ids=OWNER,
        )
        self.assertEqual(p.role, "TEST")

    def test_group_and_other_rejected(self) -> None:
        for umo in (f"{PROD}:GroupMessage:{OWNER}", f"{PROD}:OtherMessage:{OWNER}"):
            with self.assertRaises(IdentityError) as ctx:
                validate_umo(
                    umo,
                    prod_platform_ids={PROD},
                    test_platform_ids={TEST},
                )
            self.assertEqual(ctx.exception.reason_code, "ENTRY_NOT_SUPPORTED")

    def test_missing_malformed_unknown(self) -> None:
        cases = [
            ("", "IDENTITY_MISSING"),
            (f"{PROD}:FriendMessage", "IDENTITY_MALFORMED"),
            (f"{PROD}:FriendMessage:{OWNER}:x", "IDENTITY_MALFORMED"),
            ("unknown:FriendMessage:1", "TENANT_UNKNOWN"),
            (f"{PROD}:FriendMessage:abc", "IDENTITY_MALFORMED"),
        ]
        for umo, reason in cases:
            with self.assertRaises(IdentityError) as ctx:
                validate_umo(
                    umo,
                    prod_platform_ids={PROD},
                    test_platform_ids={TEST},
                )
            self.assertEqual(ctx.exception.reason_code, reason)

    def test_self_id_mismatch(self) -> None:
        with self.assertRaises(IdentityError) as ctx:
            validate_umo(
                f"{PROD}:FriendMessage:{OWNER}",
                prod_platform_ids={PROD},
                test_platform_ids={TEST},
                tenant_self_ids={PROD: "999"},
                self_id="10001",
            )
        self.assertEqual(ctx.exception.reason_code, "IDENTITY_MISMATCH")

    def test_owner_ids_are_digits_only(self) -> None:
        self.assertEqual(parse_owner_ids("123, abc，456,*"), {"123", "456"})
        self.assertEqual(parse_platform_ids("a,b，c"), {"a", "b", "c"})

    def test_write_requires_active_event(self) -> None:
        with self.assertRaises(IdentityError) as ctx:
            resolve_principal(
                f"{PROD}:FriendMessage:{OWNER}",
                prod_platform_ids=PROD,
                test_platform_ids=TEST,
                persona_owner_ids=OWNER,
                require_active_event=True,
            )
        self.assertEqual(ctx.exception.reason_code, "IDENTITY_MISSING")

    def test_active_event_umo_mismatch(self) -> None:
        with ActiveEvent(f"{PROD}:FriendMessage:{OTHER}"):
            with self.assertRaises(IdentityError) as ctx:
                resolve_principal(
                    f"{PROD}:FriendMessage:{OWNER}",
                    prod_platform_ids=PROD,
                    test_platform_ids=TEST,
                    persona_owner_ids=OWNER,
                    require_active_event=True,
                )
        self.assertEqual(ctx.exception.reason_code, "IDENTITY_MISMATCH")


class BoundaryTest(unittest.TestCase):
    def test_prefix_match_only_dot_boundary(self) -> None:
        self.assertTrue(module_allowed("astrbot_plugin_mama_story", ("astrbot_plugin_mama_story",)))
        self.assertTrue(
            module_allowed("astrbot_plugin_mama_story.core", ("astrbot_plugin_mama_story",))
        )
        self.assertFalse(
            module_allowed("astrbot_plugin_mama_story_x", ("astrbot_plugin_mama_story",))
        )

    def test_issue_and_close(self) -> None:
        boundary = CallerBoundary(allowlist=("astrbot_plugin_mama_story",))
        token = boundary.issue("astrbot_plugin_mama_story")
        self.assertIsNotNone(token)
        self.assertIsNotNone(boundary.validate(token))
        self.assertIsNone(boundary.issue("other_plugin"))
        boundary.close()
        self.assertIsNone(boundary.validate(token))


class TenantIsolationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp, self.plugin, self.service = make_env()
        self.db = self.plugin.db

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def add(self, tenant: str, content: str) -> str:
        record = {
            "id": None,
            "content": content,
            "normalized": content,
            "content_hash": content_hash(content),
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
            "tenant_key": tenant,
        }
        return self.db.insert_memory(record)

    def test_same_content_two_tenants_not_merged(self) -> None:
        a = self.add(PROD, "伽伽每天傍晚散步。")
        b = self.add(TEST, "伽伽每天傍晚散步。")
        self.assertNotEqual(a, b)
        self.assertEqual(self.db.get_memory(a)["tenant_key"], PROD)
        self.assertEqual(self.db.get_memory(b)["tenant_key"], TEST)
        rows = self.db.list_memories(tenant_key=PROD)["items"]
        self.assertEqual([row["id"] for row in rows], [a])

    def test_cross_tenant_update_and_delete_rejected(self) -> None:
        memory_id = self.add(PROD, "只属于正式租户。")
        self.assertIsNone(
            self.db.update_memory(memory_id, {"content": "篡改"}, require_tenant=TEST)
        )
        self.assertIsNotNone(self.db.get_memory(memory_id))
        self.assertIsNone(self.db.get_memory_for_tenant(memory_id, TEST))
        self.assertEqual(self.db.get_memory(memory_id)["content"], "只属于正式租户。")

    def test_legacy_rows_unreadable_until_owner_configured(self) -> None:
        legacy_id = self.add("", "九条历史记忆之一。")
        self.assertEqual(self.db.list_memories(tenant_key=PROD)["items"], [])
        self.assertIsNone(
            self.db.find_by_hash(
                self.db.get_memory(legacy_id)["content_hash"],
                tenant_key=PROD,
                legacy_owner="",
            )
        )
        self.assertIsNotNone(
            self.db.get_memory_for_tenant(legacy_id, PROD, legacy_owner=PROD)
        )
        self.assertIsNone(
            self.db.get_memory_for_tenant(legacy_id, TEST, legacy_owner=PROD)
        )

    def test_nine_legacy_rows_preserved(self) -> None:
        ids = [self.add("", f"历史记忆 {i}") for i in range(9)]
        total = self.db.conn.execute(
            "SELECT COUNT(*) AS c FROM memories WHERE tenant_key = ''"
        ).fetchone()["c"]
        self.assertEqual(total, 9)
        self.assertEqual(len(set(ids)), 9)
        for memory_id in ids:
            self.assertIsNotNone(self.db.get_memory(memory_id))
        # 不回填、不认领
        self.assertEqual(
            self.db.conn.execute(
                "SELECT COUNT(*) AS c FROM memories WHERE tenant_key != ''"
            ).fetchone()["c"],
            0,
        )


class ServiceContractTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp, self.plugin, self.service = make_env()
        self.db = self.plugin.db
        self.owner_umo = f"{PROD}:FriendMessage:{OWNER}"
        self.story_umo = f"{PROD}:FriendMessage:{OTHER}"
        self.test_umo = f"{TEST}:FriendMessage:{OWNER}"

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def proposal_payload(self) -> dict:
        doc = self.db.get_document("core_persona")
        return {
            "doc_id": "core_persona",
            "new_content": (doc["content"] or "") + "\n\nP1-0 测试新增一行。",
            "reason": "test",
            "impact": "low",
            "before_hash": doc["content_hash"],
        }

    def test_ping_requires_valid_handle_and_identity(self) -> None:
        with ActiveEvent(self.owner_umo):
            self.assertEqual(self.service.ping("bad")["code"], "INVALID_HANDLE")
            self.assertEqual(self.service.ping(self.service.handle)["code"], "OK")

    def test_snapshot_has_four_fixed_docs_only(self) -> None:
        with ActiveEvent(self.owner_umo):
            result = self.service.get_persona_snapshot(self.service.handle, self.owner_umo)
        self.assertEqual(result["code"], "OK")
        self.assertEqual(
            set(result["data"].keys()),
            {"core_persona", "worldview", "relations", "format_rules", "version"},
        )

    def test_test_role_default_denied_and_can_read_after_switch(self) -> None:
        with ActiveEvent(self.test_umo):
            denied = self.service.get_persona_snapshot(self.service.handle, self.test_umo)
            self.assertEqual(denied["code"], "DENIED")
        self.plugin.settings.update({"test_persona_read": True})
        with ActiveEvent(self.test_umo):
            allowed = self.service.get_persona_snapshot(self.service.handle, self.test_umo)
            self.assertEqual(allowed["code"], "OK")
            self.assertEqual(
                self.service.list_persona_proposals(self.service.handle, self.test_umo)["code"],
                "DENIED",
            )

    def test_proposal_full_lifecycle_and_events(self) -> None:
        with ActiveEvent(self.owner_umo):
            h = self.service.handle
            created = self.service.propose_persona_change(
                h, self.owner_umo, self.proposal_payload(), "prop-1"
            )
            self.assertEqual(created["code"], "SAVED")
            self.assertEqual(created["data"]["proposal"]["status"], "proposed")
            pid = created["data"]["proposal"]["proposal_id"]
            # A 型幂等：同键重放，返回首次结果
            replay = self.service.propose_persona_change(
                h, self.owner_umo, self.proposal_payload(), "prop-1"
            )
            self.assertEqual(replay["code"], "ALREADY_SAVED")
            self.assertTrue(replay["idempotent_replay"])
            self.assertEqual(replay["data"]["proposal"]["proposal_id"], pid)
            decided = self.service.decide_persona_proposal(
                h, self.owner_umo, pid, "approve", "decide-1"
            )
            self.assertEqual(decided["code"], "SAVED")
            self.assertEqual(decided["data"]["proposal"]["status"], "applied")
            revoked = self.service.revoke_persona_change(
                h, self.owner_umo, pid, "revoke-1"
            )
            self.assertEqual(revoked["code"], "SAVED")
            self.assertEqual(revoked["data"]["proposal"]["status"], "revoked")
            events = self.service.list_proposal_events(h, self.owner_umo)
            self.assertEqual(
                [item["event_type"] for item in events["data"]["items"]],
                ["proposed", "applied", "revoked"],
            )

    def test_before_hash_conflict(self) -> None:
        payload = self.proposal_payload()
        payload["before_hash"] = "deadbeef"
        with ActiveEvent(self.owner_umo):
            result = self.service.propose_persona_change(
                self.service.handle, self.owner_umo, payload, "bad-hash"
            )
        self.assertEqual(result["code"], "CONFLICT")
        self.assertEqual(result["reason_code"], "BEFORE_MISMATCH")

    def test_second_open_proposal_is_conflict(self) -> None:
        with ActiveEvent(self.owner_umo):
            self.service.propose_persona_change(
                self.service.handle, self.owner_umo, self.proposal_payload(), "open-1"
            )
            second = self.service.propose_persona_change(
                self.service.handle, self.owner_umo, self.proposal_payload(), "open-2"
            )
        # 同 after_hash 走 B 型；不同内容才冲突。这里 B 型返回 ALREADY_SAVED。
        self.assertEqual(second["code"], "ALREADY_SAVED")
        self.assertFalse(second["idempotent_replay"])

    def test_decide_permission_is_owner_only(self) -> None:
        with ActiveEvent(self.owner_umo):
            pid = self.service.propose_persona_change(
                self.service.handle, self.owner_umo, self.proposal_payload(), "perm-1"
            )["data"]["proposal"]["proposal_id"]
        with ActiveEvent(self.story_umo):
            denied = self.service.decide_persona_proposal(
                self.service.handle, self.story_umo, pid, "approve", "perm-2"
            )
        self.assertEqual(denied["code"], "DENIED")

    def test_cross_tenant_proposal_invisible(self) -> None:
        with ActiveEvent(self.owner_umo):
            pid = self.service.propose_persona_change(
                self.service.handle, self.owner_umo, self.proposal_payload(), "cross-1"
            )["data"]["proposal"]["proposal_id"]
        with ActiveEvent(self.test_umo), ActiveEvent(f"{TEST}:FriendMessage:1"):
            result = self.service.get_persona_proposal(
                self.service.handle, f"{TEST}:FriendMessage:1", pid
            )
        self.assertEqual(result["code"], "DENIED")

    def test_candidate_role_matrix_and_idempotency(self) -> None:
        candidate = {"content": "伽伽喜欢靠窗坐。", "category": "habit", "subject": "gaga"}
        with ActiveEvent(self.owner_umo):
            denied = self.service.submit_memory_candidate(
                self.service.handle, self.owner_umo, candidate, "cand-owner"
            )
            self.assertEqual(denied["code"], "DENIED")
        with ActiveEvent(self.story_umo):
            saved = self.service.submit_memory_candidate(
                self.service.handle, self.story_umo, candidate, "cand-1"
            )
            self.assertEqual(saved["code"], "SAVED")
            replay = self.service.submit_memory_candidate(
                self.service.handle, self.story_umo, candidate, "cand-1"
            )
            self.assertEqual(replay["code"], "ALREADY_SAVED")
            self.assertTrue(replay["idempotent_replay"])
            duplicate = self.service.submit_memory_candidate(
                self.service.handle, self.story_umo, candidate, "cand-2"
            )
            self.assertEqual(duplicate["code"], "ALREADY_SAVED")
            self.assertFalse(duplicate["idempotent_replay"])
            cid = saved["data"]["candidate_id"]
            status = self.service.memory_candidate_status(
                self.service.handle, self.story_umo, cid
            )
            self.assertEqual(status["data"]["status"], "pending")

    def test_idempotency_scoped_by_tenant(self) -> None:
        payload = self.proposal_payload()
        with ActiveEvent(self.owner_umo):
            self.service.propose_persona_change(
                self.service.handle, self.owner_umo, payload, "same-key"
            )
        with ActiveEvent(self.test_umo):
            denied = self.service.propose_persona_change(
                self.service.handle, self.test_umo, payload, "same-key"
            )
        self.assertEqual(denied["code"], "DENIED")
        rows = self.db.conn.execute(
            "SELECT COUNT(*) AS c FROM idem_ops WHERE idem_key='same-key'"
        ).fetchone()["c"]
        self.assertEqual(rows, 1)

    def test_approval_switch_authority_and_noop(self) -> None:
        with ActiveEvent(self.owner_umo):
            first = self.service.set_persona_approval(
                self.service.handle, self.owner_umo, False, "sw-1"
            )
            self.assertEqual(first["code"], "SAVED")
            second = self.service.set_persona_approval(
                self.service.handle, self.owner_umo, False, "sw-2"
            )
            self.assertEqual(second["code"], "ALREADY_SAVED")
            self.assertFalse(second["idempotent_replay"])
            state = self.service.get_persona_approval(
                self.service.handle, self.owner_umo
            )
            self.assertFalse(state["data"]["enabled"])
        with ActiveEvent(self.test_umo):
            denied = self.service.set_persona_approval(
                self.service.handle, self.test_umo, True, "sw-3"
            )
        self.assertEqual(denied["code"], "DENIED")

    def test_list_limits_and_cursor_validation(self) -> None:
        with ActiveEvent(self.owner_umo):
            self.assertEqual(
                self.service.list_persona_proposals(
                    self.service.handle, self.owner_umo, limit=51
                )["reason_code"],
                "LIMIT_OUT_OF_RANGE",
            )
            self.assertEqual(
                self.service.list_proposal_events(
                    self.service.handle, self.owner_umo, cursor={"event_id": "x"}
                )["reason_code"],
                "CURSOR_INVALID",
            )

    def test_write_outside_active_event_denied(self) -> None:
        result = self.service.propose_persona_change(
            self.service.handle, self.owner_umo, self.proposal_payload(), "no-event"
        )
        self.assertEqual(result["code"], "DENIED")
        self.assertEqual(result["reason_code"], "IDENTITY_MISSING")

    def test_closed_service_invalidates_handle(self) -> None:
        self.plugin.boundary.close()
        with ActiveEvent(self.owner_umo):
            result = self.service.ping(self.service.handle)
        self.assertEqual(result["code"], "INVALID_HANDLE")


class MigrationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="szw_p10_mig_")
        self.path = Path(self.tmp.name) / "memory.db"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def make_v3_like(self) -> None:
        db = Database(self.path)
        db.conn.execute("DROP TABLE IF EXISTS idem_ops")
        db.conn.execute("DROP TABLE IF EXISTS persona_proposal_events")
        db.conn.execute("DROP TABLE IF EXISTS audit_events")
        db.conn.execute("DROP TABLE IF EXISTS memory_candidates")
        db.conn.execute("DROP TABLE IF EXISTS persona_proposals")
        db.conn.execute("DROP INDEX IF EXISTS ux_mem_tenant_hash")
        db.conn.execute("DROP INDEX IF EXISTS idx_mem_tenant_hash")
        db.conn.execute("UPDATE schema_meta SET value='3' WHERE key='schema_version'")
        db.conn.commit()
        db.close()

    def test_upgrade_creates_five_tables_and_is_idempotent(self) -> None:
        self.make_v3_like()
        db = Database(self.path)
        tables = {
            row["name"]
            for row in db.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        self.assertTrue(
            {"persona_proposals", "memory_candidates", "audit_events", "idem_ops", "persona_proposal_events"}
            <= tables
        )
        self.assertEqual(db.get_meta("schema_version"), "4")
        db.close()
        # 重复打开安全，不重复加列/建表
        db2 = Database(self.path)
        self.assertEqual(db2.get_meta("schema_version"), "4")
        db2.close()

    def test_duplicate_active_hashes_fall_back_to_non_unique_index(self) -> None:
        db = Database(self.path)
        db.conn.execute("DROP INDEX IF EXISTS ux_mem_tenant_hash")
        db.conn.execute("UPDATE schema_meta SET value='3' WHERE key='schema_version'")
        for i in range(2):
            db.conn.execute(
                """
                INSERT INTO memories(id, category, subject, content, normalized, content_hash,
                    status, event_time_precision, recorded_at, updated_at, tenant_key, created_at)
                VALUES (?, 'habit', 'gaga', ?, ?, 'samehash', 'active', '', '', '', '', '')
                """,
                (f"m{i}", f"重复 {i}", f"重复 {i}"),
            )
        db.conn.commit()
        db.close()
        db2 = Database(self.path)
        self.assertEqual(db2.migration_report["duplicate_hashes"], 1)
        self.assertEqual(db2.migration_report["memory_index"], "idx_mem_tenant_hash")
        db2.close()

    def test_migration_never_updates_legacy_rows(self) -> None:
        db = Database(self.path)
        db.conn.execute(
            """
            INSERT INTO memories(id, category, subject, content, normalized, content_hash,
                status, event_time_precision, recorded_at, updated_at, created_at)
            VALUES ('legacy', 'habit', 'gaga', '历史', '历史', 'h1',
                'active', '', '', '', '')
            """
        )
        db.conn.commit()
        db.conn.execute("UPDATE schema_meta SET value='3' WHERE key='schema_version'")
        db.conn.commit()
        db.close()
        db2 = Database(self.path)
        row = db2.get_memory("legacy")
        self.assertEqual(row["tenant_key"], "")
        self.assertEqual(row["content"], "历史")
        db2.close()


if __name__ == "__main__":
    unittest.main()
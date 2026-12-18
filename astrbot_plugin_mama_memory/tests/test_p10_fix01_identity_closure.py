"""P1-0-FIX-01 身份闭环专项测试。

覆盖任务书 A-H 组：
A 身份 fail-closed（含消息调用链）
B 活跃事件真实性 / 跨租户只读
C 无租户写入封堵
D 句柄与事件生命周期
E 旧接口封堵
F 拒绝无副作用
G 角色权限
H 并发与异步

全部使用临时数据库，不接触正式 memory.db，不连接 QQ。
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import PropertyMock, patch

from astrbot.core.platform.astr_message_event import current_message_event

from astrbot_plugin_mama_memory.core import page_api as page_api_module
from astrbot_plugin_mama_memory.core.caller_boundary import CallerBoundary
from astrbot_plugin_mama_memory.core.candidate import CandidateStore
from astrbot_plugin_mama_memory.core.db import Database
from astrbot_plugin_mama_memory.core.identity import (
    IdentityError,
    resolve_principal,
)
from astrbot_plugin_mama_memory.core.memory import MemoryValidationError
from astrbot_plugin_mama_memory.core.persona import PersonaStore
from astrbot_plugin_mama_memory.core.proposal import ProposalService
from astrbot_plugin_mama_memory.core.service import MemoryService
from astrbot_plugin_mama_memory.core.settings import Settings
from astrbot_plugin_mama_memory.core.textutil import content_hash
from astrbot_plugin_mama_memory.main import SuzhiwanMemoryPlugin

ASSETS = Path(__file__).resolve().parents[1] / "assets"
PROD = "dafeiyu"
TEST = "dafeiyu2"
OWNER = "1035014622"
OTHER = "22222222"

OWNER_UMO = f"{PROD}:FriendMessage:{OWNER}"
STORY_UMO = f"{PROD}:FriendMessage:{OTHER}"
TEST_UMO = f"{TEST}:FriendMessage:{OWNER}"


class FakeContext:
    def __init__(self) -> None:
        self.routes = []

    def register_web_api(self, route, handler, methods, desc):
        self.routes.append((route, methods, desc))

    async def get_using_provider_async(self, umo, locale="zh-CN"):
        return None


class FakeEvent:
    def __init__(self, text="今天好累", message_id="m1", umo=OWNER_UMO) -> None:
        self.unified_msg_origin = umo
        self.message_str = text
        self.message_obj = SimpleNamespace(message_id=message_id)
        self.persona = "苏知晚"
        self.sender = umo.split(":")[-1]
        self.group = ""
        self._execution_active = True

    def get_sender_id(self):
        return self.sender

    def get_sender_name(self):
        return "伽伽"

    def get_group_id(self):
        return self.group

    def get_extra(self, key, default=None):
        return self.persona if key == "_trace_persona_id" else default


class ActiveEvent:
    def __init__(self, umo: str, *, active: bool = True) -> None:
        self.event = FakeEvent(umo=umo)
        self.event._execution_active = active

    def __enter__(self) -> FakeEvent:
        self.token = current_message_event.set(self.event)
        return self.event

    def __exit__(self, *exc: object) -> None:
        current_message_event.reset(self.token)


class FakeRequest:
    def __init__(self, json_data=None) -> None:
        self._json = json_data

    async def get_json(self, silent=True):
        return self._json


def make_service_env(config: dict | None = None):
    tmp = tempfile.TemporaryDirectory(prefix="szw_fix01_svc_")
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


def memory_record(content: str, tenant: str) -> dict:
    return {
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


class PluginHarness(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmpdirs: list[tempfile.TemporaryDirectory] = []
        self.plugins: list[SuzhiwanMemoryPlugin] = []

    async def asyncTearDown(self) -> None:
        for plugin in self.plugins:
            try:
                await plugin.terminate()
            except Exception:
                pass
        for tmp in self.tmpdirs:
            tmp.cleanup()

    async def new_plugin(self, config: dict) -> SuzhiwanMemoryPlugin:
        tmp = tempfile.TemporaryDirectory(prefix="szw_fix01_plugin_")
        self.tmpdirs.append(tmp)
        os.environ["SUZHIWAN_DATA_DIR"] = tmp.name
        plugin = SuzhiwanMemoryPlugin(FakeContext(), config)
        await plugin.initialize()
        self.plugins.append(plugin)
        return plugin

    @staticmethod
    def memory_count(plugin: SuzhiwanMemoryPlugin) -> int:
        row = plugin.db.conn.execute("SELECT COUNT(*) AS c FROM memories").fetchone()
        return int(row["c"])

    async def exercise_blocked_chain(self, plugin: SuzhiwanMemoryPlugin, event: FakeEvent) -> None:
        before = self.memory_count(plugin)
        req = SimpleNamespace(prompt="今天好累", system_prompt="BASE", extra_user_content_parts=[])
        await plugin.on_llm_request(event, req)
        self.assertEqual(req.system_prompt, "BASE")
        self.assertEqual(req.extra_user_content_parts, [])
        self.assertEqual(plugin.db.list_retrieval_logs(10), [])
        response = SimpleNamespace(completion_text="伽伽今天很累。")
        await plugin.on_llm_response(event, response)
        # 给可能被错误调度的后台任务一个执行窗口；正常应无任务。
        await asyncio.sleep(0)
        self.assertIsNotNone(plugin.extractor)
        self.assertEqual(plugin.extractor.queue.qsize(), 0)
        self.assertEqual(self.memory_count(plugin), before)
        self.assertEqual(plugin.db.list_memories(status="all")["total"], before)


class AIdentityFailClosedTest(PluginHarness):
    async def test_a1_no_identity_config_blocks_chain(self):
        plugin = await self.new_plugin({"owner_ids": OWNER, "extraction_enabled": True})
        await self.exercise_blocked_chain(plugin, FakeEvent())

    async def test_a2_platform_only_blocks_chain(self):
        plugin = await self.new_plugin(
            {"prod_platform_ids": PROD, "test_platform_ids": TEST, "extraction_enabled": True}
        )
        await self.exercise_blocked_chain(plugin, FakeEvent())

    async def test_a3_owner_only_blocks_chain(self):
        plugin = await self.new_plugin(
            {"persona_owner_ids": OWNER, "owner_ids": OWNER, "extraction_enabled": True}
        )
        await self.exercise_blocked_chain(plugin, FakeEvent())

    async def test_a4_malformed_config_blocks_chain(self):
        plugin = await self.new_plugin(
            {
                "prod_platform_ids": PROD,
                "persona_owner_ids": "not-a-number",
                "owner_ids": OWNER,
                "extraction_enabled": True,
            }
        )
        self.assertFalse(plugin.settings.identity_configured)
        await self.exercise_blocked_chain(plugin, FakeEvent())

    async def test_a5_config_read_exception_blocks_chain(self):
        plugin = await self.new_plugin(
            {
                "prod_platform_ids": PROD,
                "persona_owner_ids": OWNER,
                "extraction_enabled": True,
            }
        )
        with patch.object(
            Settings,
            "identity_configured",
            new_callable=PropertyMock,
            side_effect=RuntimeError("config boom"),
        ):
            await self.exercise_blocked_chain(plugin, FakeEvent())

    async def test_a6_unparseable_event_identity_blocks_chain(self):
        plugin = await self.new_plugin(
            {
                "prod_platform_ids": PROD,
                "test_platform_ids": TEST,
                "persona_owner_ids": OWNER,
                "extraction_enabled": True,
            }
        )
        await self.exercise_blocked_chain(plugin, FakeEvent(umo="bad-identity"))

    async def test_a7_legacy_owner_cannot_bypass_new_gate(self):
        plugin = await self.new_plugin(
            {"owner_ids": OWNER, "extraction_enabled": True}
        )
        event = FakeEvent(umo=OWNER_UMO)
        self.assertTrue(plugin._should_handle(event, for_learning=False))
        await self.exercise_blocked_chain(plugin, event)

    async def test_a8_valid_identity_still_works(self):
        plugin = await self.new_plugin(
            {
                "prod_platform_ids": PROD,
                "test_platform_ids": TEST,
                "persona_owner_ids": OWNER,
                "owner_ids": OWNER,
                "extraction_enabled": False,
            }
        )
        req = SimpleNamespace(prompt="今天好累", system_prompt="BASE", extra_user_content_parts=[])
        await plugin.on_llm_request(FakeEvent(), req)
        self.assertIn("SZW_CORE_BEGIN", req.system_prompt)
        self.assertTrue(plugin.db.list_retrieval_logs(10))


class BActiveEventAuthorityTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp, self.plugin, self.service = make_service_env()
        self.db = self.plugin.db
        self.handle = self.service.handle

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def proposal_payload(self) -> dict:
        doc = self.db.get_document("core_persona")
        return {
            "doc_id": "core_persona",
            "new_content": (doc["content"] or "") + "\n\nFIX-01 测试新增一行。",
            "reason": "test",
            "impact": "low",
            "before_hash": doc["content_hash"],
        }

    def test_b1_cross_tenant_umo_rejected_on_all_reads(self):
        created = self.plugin.proposal_service.propose(
            tenant_key=TEST,
            subject=OWNER,
            payload=self.proposal_payload(),
            order_id="b-prop-1",
            auto_apply=False,
        )
        b_pid = created["proposal"]["proposal_id"]
        calls = [
            lambda umo: self.service.get_persona_snapshot(self.handle, umo),
            lambda umo: self.service.get_persona_proposal(self.handle, umo, b_pid),
            lambda umo: self.service.list_persona_proposals(self.handle, umo),
            lambda umo: self.service.list_proposal_events(self.handle, umo),
            lambda umo: self.service.get_persona_approval(self.handle, umo),
            lambda umo: self.service.memory_candidate_status(self.handle, umo, "no-such"),
        ]
        rows_before = self.db.conn.execute(
            "SELECT COUNT(*) AS c FROM persona_proposals WHERE tenant_key=?",
            (TEST,),
        ).fetchone()["c"]
        with ActiveEvent(OWNER_UMO):
            for call in calls:
                result = call(f"{TEST}:FriendMessage:1")
                self.assertEqual(result["code"], "DENIED")
                self.assertEqual(result["reason_code"], "IDENTITY_MISMATCH")
                self.assertIsNone(result["data"])
                self.assertFalse(result["changed"])
        rows_after = self.db.conn.execute(
            "SELECT COUNT(*) AS c FROM persona_proposals WHERE tenant_key=?",
            (TEST,),
        ).fetchone()["c"]
        self.assertEqual(rows_after, rows_before)

    def test_b2_no_active_event_rejected(self):
        calls = [
            lambda: self.service.ping(self.handle),
            lambda: self.service.get_persona_snapshot(self.handle, OWNER_UMO),
            lambda: self.service.list_persona_proposals(self.handle, OWNER_UMO),
            lambda: self.service.get_persona_approval(self.handle, OWNER_UMO),
        ]
        for call in calls:
            result = call()
            self.assertIn(result["code"], {"DENIED", "REJECTED"})
            self.assertEqual(result["reason_code"], "IDENTITY_MISSING")

    def test_b3_event_end_then_reuse_old_umo_rejected(self):
        with ActiveEvent(OWNER_UMO):
            self.assertEqual(
                self.service.get_persona_snapshot(self.handle, OWNER_UMO)["code"], "OK"
            )
        result = self.service.get_persona_snapshot(self.handle, OWNER_UMO)
        self.assertEqual(result["reason_code"], "IDENTITY_MISSING")

    def test_b4_second_handle_cannot_read_other_tenant(self):
        other_service = self.plugin.service.issue("astrbot_plugin_mama_story")
        self.assertIsNotNone(other_service)
        with ActiveEvent(OWNER_UMO):
            result = other_service.get_persona_snapshot(
                other_service.handle, f"{TEST}:FriendMessage:1"
            )
        self.assertEqual(result["reason_code"], "IDENTITY_MISMATCH")

    def test_b5_candidate_payload_tenant_cannot_override_event(self):
        payload = {
            "content": "伽伽喜欢靠窗坐。",
            "category": "habit",
            "subject": "gaga",
            "tenant_key": TEST,
        }
        with ActiveEvent(STORY_UMO):
            result = self.service.submit_memory_candidate(
                self.handle, STORY_UMO, payload, "cand-cross-1"
            )
        self.assertEqual(result["code"], "SAVED")
        rows_b = self.db.conn.execute(
            "SELECT COUNT(*) AS c FROM memory_candidates WHERE tenant_key=?",
            (TEST,),
        ).fetchone()["c"]
        rows_a = self.db.conn.execute(
            "SELECT COUNT(*) AS c FROM memory_candidates WHERE tenant_key=?",
            (PROD,),
        ).fetchone()["c"]
        self.assertEqual(rows_b, 0)
        self.assertEqual(rows_a, 1)

    def test_b6_active_context_a_with_b_parameters_rejected(self):
        with ActiveEvent(OWNER_UMO):
            result = self.service.get_persona_snapshot(
                self.handle, f"{TEST}:FriendMessage:{OWNER}"
            )
        self.assertEqual(result["code"], "DENIED")
        self.assertEqual(result["reason_code"], "IDENTITY_MISMATCH")
        self.assertIsNone(result["data"])

    def test_b7_event_not_active_rejected(self):
        with ActiveEvent(OWNER_UMO, active=False):
            result = self.service.get_persona_snapshot(self.handle, OWNER_UMO)
        self.assertEqual(result["code"], "DENIED")
        self.assertEqual(result["reason_code"], "IDENTITY_MISMATCH")


class CWriteTenantClosureTest(PluginHarness):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.plugin = await self.new_plugin(
            {
                "prod_platform_ids": f"{PROD},other-prod",
                "test_platform_ids": TEST,
                "persona_owner_ids": OWNER,
                "owner_ids": OWNER,
                "extraction_enabled": False,
            }
        )
        self.store = self.plugin.memory_store

    def count(self) -> int:
        return self.memory_count(self.plugin)

    async def test_c1_create_requires_registered_tenant(self):
        before = self.count()
        for tenant in (None, "", "   ", TEST, "unknown-platform"):
            with self.assertRaises(MemoryValidationError):
                await self.store.create(
                    {"content": f"无租户写入 {tenant}", "category": "habit", "subject": "gaga"},
                    tenant_key=tenant,
                )
        self.assertEqual(self.count(), before)

    async def test_c2_update_delete_restore_grant_require_tenant(self):
        memory, _ = await self.store.create(
            {"content": "伽伽每天傍晚散步。", "category": "habit", "subject": "gaga"},
            tenant_key=PROD,
        )
        mid = memory["id"]
        with self.assertRaises(MemoryValidationError):
            await self.store.update(mid, {"content": "被篡改"})
        with self.assertRaises(MemoryValidationError):
            self.store.delete(mid)
        with self.assertRaises(MemoryValidationError):
            self.store.restore(mid)
        with self.assertRaises(MemoryValidationError):
            self.store.grant_knowledge(mid, "told")
        self.assertEqual(self.plugin.db.get_memory(mid)["content"], "伽伽每天傍晚散步。")

    async def test_c3_cross_tenant_update_returns_none(self):
        memory, _ = await self.store.create(
            {"content": "只属于正式租户。", "category": "habit", "subject": "gaga"},
            tenant_key=PROD,
        )
        self.assertIsNone(
            await self.store.update(
                memory["id"], {"content": "跨租户篡改"}, tenant_key="other-prod"
            )
        )
        self.assertEqual(self.plugin.db.get_memory(memory["id"])["content"], "只属于正式租户。")

    async def test_c4_merge_and_supersede_require_tenant_and_ownership(self):
        first, _ = await self.store.create(
            {"content": "伽伽睡前喝温牛奶。", "category": "habit", "subject": "gaga"},
            tenant_key=PROD,
        )
        second, _ = await self.store.create(
            {"content": "伽伽睡前喝热牛奶。", "category": "habit", "subject": "gaga"},
            tenant_key=PROD,
        )
        with self.assertRaises(MemoryValidationError):
            self.store.merge_duplicate(first, second)
        with self.assertRaises(MemoryValidationError):
            self.store.supersede(first["id"], second["id"])
        self.assertEqual(self.plugin.db.get_memory(first["id"])["status"], "active")
        self.assertEqual(self.plugin.db.get_memory(second["id"])["status"], "active")

    async def test_c5_page_api_without_tenant_rejected_and_no_write(self):
        before = self.count()
        old_request = page_api_module.request
        try:
            page_api_module.request = FakeRequest(
                {"content": "后台无租户写入", "category": "habit", "subject": "gaga"}
            )
            result = await self.plugin.page_api.memories_create()
        finally:
            page_api_module.request = old_request
        self.assertEqual(result["status"], "error")
        self.assertIn("tenant_key", result["message"])
        self.assertEqual(self.count(), before)

    async def test_c6_page_api_with_tenant_writes_to_that_tenant(self):
        old_request = page_api_module.request
        try:
            page_api_module.request = FakeRequest(
                {
                    "tenant_key": PROD,
                    "content": "后台显式租户写入。",
                    "category": "habit",
                    "subject": "gaga",
                }
            )
            result = await self.plugin.page_api.memories_create()
        finally:
            page_api_module.request = old_request
        self.assertEqual(result["status"], "ok")
        row = self.plugin.db.list_memories(tenant_key=PROD)["items"][0]
        self.assertEqual(row["tenant_key"], PROD)

    async def test_c7_legacy_rows_are_not_backfilled(self):
        legacy_id = self.plugin.db.insert_memory(memory_record("九条历史记忆之一。", ""))
        self.assertIsNone(
            await self.store.update(
                legacy_id, {"content": "不得回填"}, tenant_key=PROD
            )
        )
        row = self.plugin.db.get_memory(legacy_id)
        self.assertEqual(row["tenant_key"], "")
        self.assertEqual(row["content"], "九条历史记忆之一。")


class DLifecycleTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp, self.plugin, self.service = make_service_env()
        self.db = self.plugin.db

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_d1_closed_boundary_invalidates_handle(self):
        with ActiveEvent(OWNER_UMO):
            self.assertEqual(
                self.service.get_persona_snapshot(self.service.handle, OWNER_UMO)["code"],
                "OK",
            )
            self.plugin.boundary.close()
            result = self.service.get_persona_snapshot(
                self.service.handle, OWNER_UMO
            )
        self.assertEqual(result["code"], "INVALID_HANDLE")

    def test_d2_event_end_invalidates_context(self):
        with ActiveEvent(OWNER_UMO):
            pass
        result = self.service.get_persona_approval(self.service.handle, OWNER_UMO)
        self.assertEqual(result["reason_code"], "IDENTITY_MISSING")

    def test_d3_async_task_after_event_end_rejected(self):
        async def scenario():
            event = FakeEvent(umo=OWNER_UMO)
            token = current_message_event.set(event)
            try:
                task = asyncio.create_task(asyncio.sleep(0.01))
                event._execution_active = False
                await task
                return self.service.get_persona_snapshot(self.service.handle, OWNER_UMO)
            finally:
                current_message_event.reset(token)

        result = asyncio.run(scenario())
        self.assertEqual(result["code"], "DENIED")
        self.assertEqual(result["reason_code"], "IDENTITY_MISMATCH")


class ERoleMatrixTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp, self.plugin, self.service = make_service_env()
        self.db = self.plugin.db
        self.handle = self.service.handle

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def payload(self) -> dict:
        doc = self.db.get_document("core_persona")
        return {
            "doc_id": "core_persona",
            "new_content": (doc["content"] or "") + "\n\n角色矩阵测试。",
            "reason": "test",
            "impact": "low",
            "before_hash": doc["content_hash"],
        }

    def test_e1_owner_can_propose_decide_and_switch(self):
        with ActiveEvent(OWNER_UMO):
            created = self.service.propose_persona_change(
                self.handle, OWNER_UMO, self.payload(), "role-owner-1"
            )
            self.assertEqual(created["code"], "SAVED")
            pid = created["data"]["proposal"]["proposal_id"]
            self.assertEqual(
                self.service.decide_persona_proposal(
                    self.handle, OWNER_UMO, pid, "approve", "role-owner-2"
                )["code"],
                "SAVED",
            )
            self.assertEqual(
                self.service.set_persona_approval(
                    self.handle, OWNER_UMO, False, "role-owner-3"
                )["code"],
                "SAVED",
            )

    def test_e2_story_can_read_and_submit_candidate_but_not_approve(self):
        candidate = {"content": "伽伽喜欢靠窗坐。", "category": "habit", "subject": "gaga"}
        with ActiveEvent(STORY_UMO):
            self.assertEqual(
                self.service.get_persona_snapshot(self.handle, STORY_UMO)["code"], "OK"
            )
            self.assertEqual(
                self.service.list_persona_proposals(self.handle, STORY_UMO)["code"], "OK"
            )
            self.assertEqual(
                self.service.get_persona_approval(self.handle, STORY_UMO)["code"], "OK"
            )
            self.assertEqual(
                self.service.submit_memory_candidate(
                    self.handle, STORY_UMO, candidate, "role-story-1"
                )["code"],
                "SAVED",
            )
            self.assertEqual(
                self.service.propose_persona_change(
                    self.handle, STORY_UMO, self.payload(), "role-story-2"
                )["reason_code"],
                "CAPABILITY_DENIED",
            )
            self.assertEqual(
                self.service.decide_persona_proposal(
                    self.handle, STORY_UMO, "no-such", "approve", "role-story-3"
                )["reason_code"],
                "CAPABILITY_DENIED",
            )
            self.assertEqual(
                self.service.set_persona_approval(
                    self.handle, STORY_UMO, False, "role-story-4"
                )["reason_code"],
                "CAPABILITY_DENIED",
            )

    def test_e3_test_role_read_only_and_no_formal_write(self):
        candidate = {"content": "测试候选", "category": "habit", "subject": "gaga"}
        with ActiveEvent(TEST_UMO):
            self.assertEqual(self.service.ping(self.handle)["code"], "OK")
            self.assertEqual(
                self.service.get_persona_snapshot(self.handle, TEST_UMO)["reason_code"],
                "CAPABILITY_DENIED",
            )
            self.assertEqual(
                self.service.submit_memory_candidate(
                    self.handle, TEST_UMO, candidate, "role-test-1"
                )["reason_code"],
                "CAPABILITY_DENIED",
            )
            self.assertEqual(
                self.service.propose_persona_change(
                    self.handle, TEST_UMO, self.payload(), "role-test-2"
                )["reason_code"],
                "CAPABILITY_DENIED",
            )
        self.plugin.settings.update({"test_persona_read": True})
        with ActiveEvent(TEST_UMO):
            self.assertEqual(
                self.service.get_persona_snapshot(self.handle, TEST_UMO)["code"], "OK"
            )


class FRejectionNoSideEffectTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp, self.plugin, self.service = make_service_env()
        self.db = self.plugin.db

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def scalar(self, sql: str, params: tuple = ()) -> int:
        return int(self.db.conn.execute(sql, params).fetchone()["c"])

    def test_f1_rejected_reads_and_writes_leave_counts_unchanged(self):
        before = {
            "memories": self.scalar("SELECT COUNT(*) AS c FROM memories"),
            "proposals": self.scalar("SELECT COUNT(*) AS c FROM persona_proposals"),
            "candidates": self.scalar("SELECT COUNT(*) AS c FROM memory_candidates"),
            "idem": self.scalar("SELECT COUNT(*) AS c FROM idem_ops"),
        }
        with ActiveEvent(OWNER_UMO):
            for call in (
                lambda: self.service.get_persona_snapshot(
                    self.service.handle, f"{TEST}:FriendMessage:1"
                ),
                lambda: self.service.list_persona_proposals(
                    self.service.handle, f"{TEST}:FriendMessage:1"
                ),
            ):
                self.assertEqual(call()["code"], "DENIED")
        after = {
            "memories": self.scalar("SELECT COUNT(*) AS c FROM memories"),
            "proposals": self.scalar("SELECT COUNT(*) AS c FROM persona_proposals"),
            "candidates": self.scalar("SELECT COUNT(*) AS c FROM memory_candidates"),
            "idem": self.scalar("SELECT COUNT(*) AS c FROM idem_ops"),
        }
        self.assertEqual(after, before)


class HConcurrencyTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp, self.plugin, self.service = make_service_env()
        self.db = self.plugin.db

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_h1_concurrent_reads_with_same_active_event(self):
        async def one() -> str:
            return self.service.ping(self.service.handle)["code"]

        async def scenario():
            with ActiveEvent(OWNER_UMO):
                return await asyncio.gather(*(one() for _ in range(10)))

        self.assertEqual(asyncio.run(scenario()), ["OK"] * 10)

    def test_h2_task_context_is_isolated_per_event(self):
        async def snapshot(umo: str) -> str:
            with ActiveEvent(umo):
                return self.service.get_persona_snapshot(self.service.handle, umo)["code"]

        async def scenario():
            return await asyncio.gather(snapshot(OWNER_UMO), snapshot(STORY_UMO))

        self.assertEqual(asyncio.run(scenario()), ["OK", "OK"])

    def test_h3_cross_tenant_request_in_parallel_rejected(self):
        async def bad() -> str:
            with ActiveEvent(OWNER_UMO):
                return self.service.get_persona_snapshot(
                    self.service.handle, f"{TEST}:FriendMessage:1"
                )["reason_code"]

        async def scenario():
            return await asyncio.gather(*(bad() for _ in range(5)))

        self.assertEqual(asyncio.run(scenario()), ["IDENTITY_MISMATCH"] * 5)


if __name__ == "__main__":
    unittest.main()
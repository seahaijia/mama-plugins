"""MAMA-MEMORY-DEV-01 专项测试：Memory 正式剧本管理与 Story 只读读取接口。

覆盖任务书阶段 4 场景：
- 创建新剧本获得稳定 script_id；重复/非法 script_id 拒绝且不覆盖。
- 上传完整剧本，人设底稿与剧情规则正确关联。
- 查询已发布剧本返回正确内容和身份/版本/完整性。
- 查询不存在 -> SCRIPT_NOT_FOUND；草稿/停用 -> SCRIPT_NOT_PUBLISHED。
- 修改剧本版本递增，修改后读取返回新版本及新哈希；无变化不升版。
- 内容损坏 -> SCRIPT_INTEGRITY_ERROR；发布前不完整 -> SCRIPT_INCOMPLETE。
- 请求 A 返回 B（mock store 返回错误身份）-> SCRIPT_ID_MISMATCH。
- 多剧本并存时内容和身份严格隔离，无跨剧本回退/混读。
- Memory 服务不可用/无 script_store/无活跃事件等明确拒绝。
- 后台 PageAPI 管理接口与前端入口/静态契约。
- 原有 get_persona_snapshot 与四份内置人设文档不变。

全部使用临时目录与临时数据库，不接触正式 data、不连接 QQ、不调用模型。
"""

from __future__ import annotations

import asyncio
import os
import tempfile
import types
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from astrbot.core.platform.astr_message_event import current_message_event

from astrbot_plugin_mama_memory.core import page_api as page_api_module
from astrbot_plugin_mama_memory.core.caller_boundary import CallerBoundary
from astrbot_plugin_mama_memory.core.candidate import CandidateStore
from astrbot_plugin_mama_memory.core.constants import FIXED_INJECT_DOC_IDS, SCHEMA_VERSION
from astrbot_plugin_mama_memory.core.db import Database
from astrbot_plugin_mama_memory.core.page_api import PageAPI
from astrbot_plugin_mama_memory.core.persona import PersonaStore
from astrbot_plugin_mama_memory.core.proposal import ProposalService
from astrbot_plugin_mama_memory.core.script_store import (
    ScriptError,
    ScriptStore,
    compute_content_hash,
    integrity_ok,
)
from astrbot_plugin_mama_memory.core.service import MemoryService
from astrbot_plugin_mama_memory.core.settings import Settings
from astrbot_plugin_mama_memory.main import SuzhiwanMemoryPlugin

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "assets"
PROD = "dafeiyu"
TEST = "dafeiyu2"
OWNER = "1035014622"
OTHER = "22222222"

OWNER_UMO = f"{PROD}:FriendMessage:{OWNER}"
STORY_UMO = f"{PROD}:FriendMessage:{OTHER}"
TEST_UMO = f"{TEST}:FriendMessage:{OWNER}"

PERSONA_A = "苏知晚原始人设底稿：冷静、克制、说话简短。"
STORY_A = "第一阶段：初识；第二阶段：信任建立；第三阶段：长期共处。"
PERSONA_B = "另一份剧本的原始人设：温柔、耐心，喜欢旧书。"
STORY_B = "主线：旧书店相遇 → 每周通信 → 共同整理书房。"


class ScriptTestError(AssertionError):
    pass


def expect_script_error(code: str, fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except ScriptError as exc:
        if exc.code != code:
            raise AssertionError(f"期望错误码 {code}，实际 {exc.code}: {exc.message}")
        return exc
    raise AssertionError(f"期望抛出 ScriptError({code})，但调用成功")


class FakeEvent:
    def __init__(self, umo: str = OWNER_UMO) -> None:
        self.unified_msg_origin = umo
        self.message_str = "测试消息"
        self.message_obj = SimpleNamespace(message_id="m-script")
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
    def __init__(self, umo: str) -> None:
        self.event = FakeEvent(umo)

    def __enter__(self) -> FakeEvent:
        self.token = current_message_event.set(self.event)
        return self.event

    def __exit__(self, *exc: object) -> None:
        current_message_event.reset(self.token)


class FakeRequest:
    def __init__(self, args=None, json_data=None) -> None:
        self.args = args or {}
        self._json = json_data

    async def get_json(self, silent=True):
        return self._json


class FakeContext:
    def __init__(self) -> None:
        self.routes: list[tuple[str, list[str], str]] = []

    def register_web_api(self, route, handler, methods, desc):
        self.routes.append((route, methods, desc))

    async def get_using_provider_async(self, umo, locale="zh-CN"):
        return None


def make_env():
    tmp = tempfile.TemporaryDirectory(prefix="szw_dev01_")
    root = Path(tmp.name)
    settings = Settings(
        root,
        {
            "prod_platform_ids": PROD,
            "test_platform_ids": TEST,
            "persona_owner_ids": OWNER,
            "legacy_memory_owner_platform_id": "",
        },
    )
    db = Database(root / "memory.db")
    persona = PersonaStore(db, root, ASSETS)
    persona.ensure_seeded()
    script_store = ScriptStore(db)
    plugin = types.SimpleNamespace(
        _initialized=True,
        db=db,
        settings=settings,
        persona_store=persona,
        script_store=script_store,
        proposal_service=ProposalService(db, persona),
        candidate_store=CandidateStore(db),
        started_at="2026-12-16T00:00:00+08:00",
    )
    plugin.boundary = CallerBoundary(allowlist=("astrbot_plugin_mama_story",))
    plugin.service = MemoryService(plugin, "")
    service = plugin.service.issue("astrbot_plugin_mama_story")
    assert service is not None
    return tmp, root, plugin, service


def make_published(store: ScriptStore, script_id: str, title: str, persona: str, story: str):
    store.create_script(script_id, title, persona, story)
    return store.publish_script(script_id)


class ScriptStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="szw_dev01_store_")
        self.db = Database(Path(self.tmp.name) / "memory.db")
        self.store = ScriptStore(self.db)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_create_returns_stable_script_id_and_does_not_overwrite(self):
        row = self.store.create_script("suzhiwan-main", "苏知晚主线", PERSONA_A, STORY_A)
        self.assertEqual(row["script_id"], "suzhiwan-main")
        self.assertEqual(row["status"], "draft")
        self.assertEqual(row["revision"], 1)
        self.assertEqual(row["persona_source"], PERSONA_A)
        self.assertEqual(row["story_source"], STORY_A)
        self.assertEqual(
            row["content_hash"],
            compute_content_hash("suzhiwan-main", "苏知晚主线", PERSONA_A, STORY_A),
        )
        # 重复 script_id（即便标题不同）必须拒绝，不能覆盖已有剧本。
        exc = expect_script_error(
            "SCRIPT_ID_EXISTS",
            self.store.create_script,
            "suzhiwan-main",
            "另一个标题",
            "覆盖人设",
            "覆盖剧情",
        )
        self.assertIn("不能覆盖", exc.message)
        again = self.store.get_script("suzhiwan-main")
        self.assertEqual(again["title"], "苏知晚主线")
        self.assertEqual(again["persona_source"], PERSONA_A)
        self.assertEqual(again["story_source"], STORY_A)
        self.assertEqual(again["revision"], 1)

    def test_invalid_script_id_rejected(self):
        for bad in ("", "Upper", "a b", "中文", "-abc", "a/b", "a" * 65, "a\nb"):
            expect_script_error("SCRIPT_ID_INVALID", self.store.create_script, bad, "标题")
        self.assertEqual(self.store.list_scripts(), [])

    def test_complete_parts_associated_and_publish_lifecycle(self):
        created = self.store.create_script("script-a", "剧本A", PERSONA_A, STORY_A)
        self.assertTrue(created["persona_source"])
        self.assertTrue(created["story_source"])
        # 草稿可管理查看，但正式读取需发布。
        self.assertEqual(created["status"], "draft")
        published = self.store.publish_script("script-a")
        self.assertEqual(published["status"], "published")
        self.assertTrue(published["published_at"])
        # 已发布重复发布幂等。
        again = self.store.publish_script("script-a")
        self.assertEqual(again["revision"], published["revision"])
        self.assertEqual(again["content_hash"], published["content_hash"])
        # 停用不删除记录，保留身份与版本，Story 不能继续读。
        disabled = self.store.disable_script("script-a")
        self.assertEqual(disabled["status"], "disabled")
        self.assertTrue(disabled["disabled_at"])
        self.assertIsNotNone(self.store.get_script("script-a"))
        self.assertEqual(len(self.store.list_versions("script-a")), 1)
        # 重新发布恢复可读。
        republished = self.store.publish_script("script-a")
        self.assertEqual(republished["status"], "published")

    def test_publish_rejects_incomplete_parts(self):
        self.store.create_script("draft-empty", "空剧本")
        expect_script_error("SCRIPT_INCOMPLETE", self.store.publish_script, "draft-empty")
        self.store.create_script("draft-persona-only", "只有底稿", PERSONA_A, "")
        expect_script_error("SCRIPT_INCOMPLETE", self.store.publish_script, "draft-persona-only")
        self.store.create_script("draft-story-only", "只有剧情", "   \n\t", STORY_A)
        expect_script_error("SCRIPT_INCOMPLETE", self.store.publish_script, "draft-story-only")
        self.store.create_script("draft-blank", "空白", "  ", "\n\n")
        expect_script_error("SCRIPT_INCOMPLETE", self.store.publish_script, "draft-blank")
        for sid in ("draft-empty", "draft-persona-only", "draft-story-only", "draft-blank"):
            self.assertEqual(self.store.get_script(sid)["status"], "draft")

    def test_update_increments_revision_and_version_history(self):
        self.store.create_script("script-a", "剧本A", PERSONA_A, STORY_A)
        self.store.publish_script("script-a")
        first = self.store.get_script("script-a")
        updated = self.store.update_script(
            "script-a",
            title="剧本A·修订",
            persona_source=PERSONA_A + "\n补充设定。",
            story_source=STORY_A + "\n第四阶段：约定。",
            expected_revision=1,
        )
        self.assertEqual(updated["status"], "published")
        self.assertEqual(updated["revision"], 2)
        self.assertNotEqual(updated["content_hash"], first["content_hash"])
        self.assertIn("补充设定", updated["persona_source"])
        self.assertIn("第四阶段", updated["story_source"])
        self.assertEqual(
            updated["content_hash"],
            compute_content_hash(
                "script-a", updated["title"], updated["persona_source"], updated["story_source"]
            ),
        )
        versions = self.store.list_versions("script-a")
        self.assertEqual([v["revision"] for v in versions], [2, 1])
        self.assertNotEqual(versions[0]["content_hash"], versions[1]["content_hash"])
        # 无实际变化不升版本。
        unchanged = self.store.update_script(
            "script-a",
            title=updated["title"],
            persona_source=updated["persona_source"],
            story_source=updated["story_source"],
            expected_revision=2,
        )
        self.assertEqual(unchanged["revision"], 2)
        self.assertEqual(len(self.store.list_versions("script-a")), 2)
        # 旧 expected_revision 冲突。
        expect_script_error(
            "SCRIPT_REVISION_CONFLICT",
            self.store.update_script,
            "script-a",
            story_source=STORY_A + "\n冲突修改",
            expected_revision=1,
        )
        # 历史版本详情可读，且版本查询按 script_id 隔离。
        v1 = self.store.get_version("script-a", versions[1]["id"])
        self.assertEqual(v1["revision"], 1)
        self.assertEqual(v1["persona_source"], PERSONA_A)
        self.assertEqual(v1["story_source"], STORY_A)
        expect_script_error("SCRIPT_VERSION_NOT_FOUND", self.store.get_version, "script-a", 99999)

    def test_corrupted_content_fails_integrity_and_publish_guard(self):
        self.store.create_script("script-a", "剧本A", PERSONA_A, STORY_A)
        self.store.publish_script("script-a")
        self.assertTrue(integrity_ok(self.store.get_script("script-a")))
        with self.db._lock, self.db._write():
            self.db.conn.execute(
                "UPDATE scripts SET persona_source = ? WHERE script_id = ?",
                ("被篡改的人设内容", "script-a"),
            )
        corrupted = self.store.get_script("script-a")
        self.assertFalse(integrity_ok(corrupted))
        self.assertFalse(self.store.get_script_detail("script-a")["integrity_ok"])
        expect_script_error("SCRIPT_INTEGRITY_ERROR", self.store.publish_script, "script-a")

    def test_multiple_scripts_strict_isolation(self):
        make_published(self.store, "script-a", "剧本A", PERSONA_A, STORY_A)
        make_published(self.store, "script-b", "剧本B", PERSONA_B, STORY_B)
        a = self.store.get_script("script-a")
        b = self.store.get_script("script-b")
        self.assertEqual(a["persona_source"], PERSONA_A)
        self.assertEqual(a["story_source"], STORY_A)
        self.assertEqual(b["persona_source"], PERSONA_B)
        self.assertEqual(b["story_source"], STORY_B)
        self.assertNotEqual(a["content_hash"], b["content_hash"])
        self.assertEqual([v["revision"] for v in self.store.list_versions("script-a")], [1])
        self.assertEqual(len(self.store.list_versions("script-b")), 1)
        # 不存在/标题相似都不回退到其他剧本。
        self.assertIsNone(self.store.get_script("script-c"))
        expect_script_error("SCRIPT_NOT_FOUND", self.store.publish_script, "script-c")
        expect_script_error("SCRIPT_NOT_FOUND", self.store.disable_script, "script-c")
        expect_script_error("SCRIPT_NOT_FOUND", self.store.update_script, "script-c", title="x")
        expect_script_error("SCRIPT_NOT_FOUND", self.store.list_versions, "script-c")

    def test_persistence_and_legacy_database_gets_empty_new_tables(self):
        # 先确保四份内置人设文档存在（模拟已有旧库）。
        persona = PersonaStore(self.db, Path(self.tmp.name), ASSETS)
        persona.ensure_seeded()
        before_docs = [self.db.get_document(doc_id) for doc_id in FIXED_INJECT_DOC_IDS]
        self.db.close()
        # 删除剧本表并重开：应自动补建新表，既有 documents 行不变。
        import sqlite3

        conn = sqlite3.connect(Path(self.tmp.name) / "memory.db")
        conn.execute("DROP TABLE IF EXISTS script_versions")
        conn.execute("DROP TABLE IF EXISTS scripts")
        conn.commit()
        conn.close()
        self.db = Database(Path(self.tmp.name) / "memory.db")
        self.store = ScriptStore(self.db)
        for doc_id in FIXED_INJECT_DOC_IDS:
            self.assertEqual(self.db.get_document(doc_id), before_docs[0 if doc_id == FIXED_INJECT_DOC_IDS[0] else FIXED_INJECT_DOC_IDS.index(doc_id)])
        self.assertEqual(self.store.list_scripts(), [])
        make_published(self.store, "script-a", "剧本A", PERSONA_A, STORY_A)
        self.db.close()
        self.db = Database(Path(self.tmp.name) / "memory.db")
        self.store = ScriptStore(self.db)
        row = self.store.get_script("script-a")
        self.assertEqual(row["status"], "published")
        self.assertEqual(row["persona_source"], PERSONA_A)
        self.assertEqual(str(SCHEMA_VERSION), "4")


class ScriptServiceTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp, self.root, self.plugin, self.service = make_env()

    def tearDown(self) -> None:
        self.plugin.db.close()
        self.tmp.cleanup()

    async def test_get_script_success_returns_identity_revision_hash_and_sources(self):
        row = make_published(
            self.plugin.script_store, "suzhiwan-main", "苏知晚主线", PERSONA_A, STORY_A
        )
        with ActiveEvent(OWNER_UMO):
            resp = self.service.get_script(self.service.handle, "suzhiwan-main")
        self.assertEqual(resp["code"], "OK", resp)
        data = resp["data"]
        self.assertEqual(data["script_id"], "suzhiwan-main")
        self.assertEqual(data["title"], "苏知晚主线")
        self.assertEqual(data["revision"], 1)
        self.assertEqual(data["content_hash"], row["content_hash"])
        self.assertEqual(data["persona_source"], PERSONA_A)
        self.assertEqual(data["story_source"], STORY_A)
        self.assertEqual(data["status"], "published")
        self.assertFalse(resp["changed"])

    async def test_nonexistent_and_unpublished_errors(self):
        self.plugin.script_store.create_script("draft-only", "草稿", PERSONA_A, STORY_A)
        make_published(self.plugin.script_store, "published-a", "已发布", PERSONA_A, STORY_A)
        with ActiveEvent(OWNER_UMO):
            missing = self.service.get_script(self.service.handle, "does-not-exist")
            draft = self.service.get_script(self.service.handle, "draft-only")
            blank = self.service.get_script(self.service.handle, "")
            invalid = self.service.get_script(self.service.handle, "Bad Id")
        self.assertEqual(missing["code"], "SCRIPT_NOT_FOUND")
        self.assertEqual(missing["reason_code"], "SCRIPT_NOT_FOUND")
        self.assertEqual(draft["code"], "SCRIPT_NOT_PUBLISHED")
        self.assertEqual(blank["code"], "INVALID_ARGUMENT")
        # 非法 script_id 也不应回退到其他剧本。
        self.assertEqual(invalid["code"], "SCRIPT_NOT_FOUND")

    async def test_missing_or_corrupted_or_wrong_identity_rejected(self):
        make_published(self.plugin.script_store, "script-a", "剧本A", PERSONA_A, STORY_A)
        with ActiveEvent(OWNER_UMO):
            # 1) 返回身份不匹配（例如内部错误返回了另一份剧本）。
            original_get = self.plugin.script_store.get_script

            def wrong_identity(_sid):
                row = dict(original_get("script-a"))
                row["script_id"] = "script-b"
                return row

            self.plugin.script_store.get_script = wrong_identity
            mismatch = self.service.get_script(self.service.handle, "script-a")
            self.assertEqual(mismatch["code"], "SCRIPT_ID_MISMATCH")
            self.plugin.script_store.get_script = original_get

            # 2) 数据结构不符合预期。
            self.plugin.script_store.get_script = lambda _sid: ["not", "a", "row"]
            malformed = self.service.get_script(self.service.handle, "script-a")
            self.assertEqual(malformed["code"], "SCRIPT_INVALID_RESPONSE")
            self.plugin.script_store.get_script = original_get

            # 3) 已发布剧本缺少 story_source -> SCRIPT_INCOMPLETE。
            with self.plugin.db._lock, self.plugin.db._write():
                self.plugin.db.conn.execute(
                    "UPDATE scripts SET story_source = '' WHERE script_id = 'script-a'"
                )
            incomplete = self.service.get_script(self.service.handle, "script-a")
            self.assertEqual(incomplete["code"], "SCRIPT_INCOMPLETE")

            # 4) 恢复内容但篡改正文不改哈希 -> SCRIPT_INTEGRITY_ERROR。
            with self.plugin.db._lock, self.plugin.db._write():
                self.plugin.db.conn.execute(
                    "UPDATE scripts SET story_source = ?, persona_source = ? WHERE script_id = 'script-a'",
                    (STORY_A, PERSONA_A + "（篡改）"),
                )
            integrity = self.service.get_script(self.service.handle, "script-a")
            self.assertEqual(integrity["code"], "SCRIPT_INTEGRITY_ERROR")

    async def test_disable_blocks_story_read_and_keeps_record(self):
        make_published(self.plugin.script_store, "script-a", "剧本A", PERSONA_A, STORY_A)
        self.plugin.script_store.disable_script("script-a")
        with ActiveEvent(OWNER_UMO):
            resp = self.service.get_script(self.service.handle, "script-a")
        self.assertEqual(resp["code"], "SCRIPT_NOT_PUBLISHED")
        self.assertIsNotNone(self.plugin.script_store.get_script("script-a"))

    async def test_multiple_scripts_isolated_through_service(self):
        make_published(self.plugin.script_store, "script-a", "剧本A", PERSONA_A, STORY_A)
        make_published(self.plugin.script_store, "script-b", "剧本B", PERSONA_B, STORY_B)
        self.plugin.script_store.update_script(
            "script-b", persona_source=PERSONA_B + "\n新版", expected_revision=1
        )
        with ActiveEvent(OWNER_UMO):
            a = self.service.get_script(self.service.handle, "script-a")
            b = self.service.get_script(self.service.handle, "script-b")
            c = self.service.get_script(self.service.handle, "script-c")
        self.assertEqual(a["code"], "OK")
        self.assertEqual(b["code"], "OK")
        self.assertEqual(c["code"], "SCRIPT_NOT_FOUND")
        self.assertEqual(a["data"]["script_id"], "script-a")
        self.assertEqual(a["data"]["revision"], 1)
        self.assertEqual(a["data"]["persona_source"], PERSONA_A)
        self.assertEqual(a["data"]["story_source"], STORY_A)
        self.assertEqual(b["data"]["script_id"], "script-b")
        self.assertEqual(b["data"]["revision"], 2)
        self.assertEqual(b["data"]["persona_source"], PERSONA_B + "\n新版")
        self.assertEqual(b["data"]["story_source"], STORY_B)
        self.assertNotEqual(a["data"]["content_hash"], b["data"]["content_hash"])

    async def test_service_unavailable_and_identity_fail_closed(self):
        make_published(self.plugin.script_store, "script-a", "剧本A", PERSONA_A, STORY_A)
        # 无活跃事件：fail-closed，不泄漏剧本。
        no_event = self.service.get_script(self.service.handle, "script-a")
        self.assertNotEqual(no_event["code"], "OK")
        # 句柄无效。
        with ActiveEvent(OWNER_UMO):
            bad_handle = self.service.get_script("bogus-handle", "script-a")
        self.assertEqual(bad_handle["code"], "INVALID_HANDLE")
        # 插件未初始化 -> SERVICE_UNAVAILABLE。
        self.plugin._initialized = False
        with ActiveEvent(OWNER_UMO):
            unavailable = self.service.get_script(self.service.handle, "script-a")
        self.assertEqual(unavailable["code"], "SERVICE_UNAVAILABLE")
        self.plugin._initialized = True
        # script_store 缺失 -> SERVICE_UNAVAILABLE。
        saved_store = self.plugin.script_store
        del self.plugin.script_store
        with ActiveEvent(OWNER_UMO):
            no_store = self.service.get_script(self.service.handle, "script-a")
        self.assertEqual(no_store["code"], "SERVICE_UNAVAILABLE")
        self.plugin.script_store = saved_store

    async def test_test_role_and_prod_story_role_can_read_only(self):
        make_published(self.plugin.script_store, "script-a", "剧本A", PERSONA_A, STORY_A)
        with ActiveEvent(TEST_UMO):
            test_resp = self.service.get_script(self.service.handle, "script-a")
        self.assertEqual(test_resp["code"], "OK", test_resp)
        with ActiveEvent(STORY_UMO):
            story_resp = self.service.get_script(self.service.handle, "script-a")
        self.assertEqual(story_resp["code"], "OK", story_resp)

    async def test_get_persona_snapshot_and_persona_docs_unchanged(self):
        # 读取剧本不改人设、记忆、审计与剧本行。
        make_published(self.plugin.script_store, "script-a", "剧本A", PERSONA_A, STORY_A)
        docs_before = {
            doc_id: self.plugin.db.get_document(doc_id) for doc_id in FIXED_INJECT_DOC_IDS
        }
        script_before = self.plugin.script_store.get_script("script-a")
        with ActiveEvent(OWNER_UMO):
            resp = self.service.get_script(self.service.handle, "script-a")
            snapshot = self.service.get_persona_snapshot(self.service.handle, OWNER_UMO)
        self.assertEqual(resp["code"], "OK")
        self.assertEqual(snapshot["code"], "OK", snapshot)
        for doc_id in FIXED_INJECT_DOC_IDS:
            self.assertEqual(self.plugin.db.get_document(doc_id), docs_before[doc_id])
            self.assertTrue(snapshot["data"][doc_id])
        self.assertEqual(self.plugin.script_store.get_script("script-a"), script_before)
        # 原人设快照可见四份文档，剧本原文没有写入 documents。
        self.assertEqual(len(self.plugin.script_store.list_scripts()), 1)
        self.assertEqual(self.plugin.db.list_documents() and len(self.plugin.db.list_documents()), 4)


class ScriptPageAPITest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp, self.root, self.plugin, self.service = make_env()
        self.api = PageAPI(self.plugin)

    def tearDown(self) -> None:
        self.plugin.db.close()
        self.tmp.cleanup()

    @contextmanager
    def _req(self, args=None, json_data=None):
        old = getattr(page_api_module, "request", None)
        page_api_module.request = FakeRequest(args, json_data)
        try:
            yield
        finally:
            page_api_module.request = old

    async def test_page_api_lifecycle_and_feedback(self):
        with self._req(json_data={"script_id": "page-a", "title": "页面剧本", "persona_source": PERSONA_A, "story_source": STORY_A}):
            created = await self.api.scripts_create()
        self.assertEqual(created["status"], "ok", created)
        self.assertEqual(created["data"]["script_id"], "page-a")
        self.assertEqual(created["data"]["status"], "draft")

        # 重复创建明确失败，不覆盖。
        with self._req(json_data={"script_id": "page-a", "title": "覆盖", "persona_source": "x", "story_source": "y"}):
            duplicate = await self.api.scripts_create()
        self.assertEqual(duplicate["status"], "error")
        self.assertIn("SCRIPT_ID_EXISTS", duplicate["message"])

        # 缺少 script_id 明确失败。
        with self._req(json_data={"title": "无身份"}):
            missing_id = await self.api.scripts_create()
        self.assertEqual(missing_id["status"], "error")
        self.assertIn("script_id", missing_id["message"])

        # 不完整剧本发布失败。
        with self._req(json_data={"script_id": "page-draft", "title": "只有底稿", "persona_source": PERSONA_A}):
            await self.api.scripts_create()
        with self._req(json_data={"script_id": "page-draft"}):
            incomplete = await self.api.scripts_publish()
        self.assertEqual(incomplete["status"], "error")
        self.assertIn("SCRIPT_INCOMPLETE", incomplete["message"])

        # 发布完整剧本成功。
        with self._req(json_data={"script_id": "page-a", "expected_revision": 1}):
            published = await self.api.scripts_publish()
        self.assertEqual(published["status"], "ok", published)
        self.assertEqual(published["data"]["status"], "published")

        # 编辑生成新版本，返回新哈希。
        old_hash = published["data"]["content_hash"]
        with self._req(json_data={"script_id": "page-a", "persona_source": PERSONA_A + "改", "expected_revision": 1}):
            updated = await self.api.scripts_update()
        self.assertEqual(updated["status"], "ok", updated)
        self.assertEqual(updated["data"]["revision"], 2)
        self.assertNotEqual(updated["data"]["content_hash"], old_hash)

        # 列表/详情/版本列表/版本详情。
        with self._req():
            listed = await self.api.scripts_list()
        self.assertEqual(listed["status"], "ok")
        ids = {it["script_id"] for it in listed["data"]["items"]}
        self.assertEqual(ids, {"page-a", "page-draft"})
        with self._req(args={"script_id": "page-a"}):
            detail = await self.api.scripts_get()
        self.assertEqual(detail["status"], "ok")
        self.assertEqual(detail["data"]["persona_source"], PERSONA_A + "改")
        with self._req(args={"script_id": "page-a"}):
            versions = await self.api.scripts_versions()
        self.assertEqual(versions["status"], "ok")
        self.assertEqual([v["revision"] for v in versions["data"]["items"]], [2, 1])
        v1_id = versions["data"]["items"][1]["id"]
        with self._req(args={"script_id": "page-a", "version_id": str(v1_id)}):
            version = await self.api.scripts_version()
        self.assertEqual(version["status"], "ok")
        self.assertEqual(version["data"]["persona_source"], PERSONA_A)

        # 停用后 Story 服务拒绝读取，管理端仍可查看记录。
        with self._req(json_data={"script_id": "page-a"}):
            disabled = await self.api.scripts_disable()
        self.assertEqual(disabled["status"], "ok")
        self.assertEqual(disabled["data"]["status"], "disabled")
        with ActiveEvent(OWNER_UMO):
            read = self.service.get_script(self.service.handle, "page-a")
        self.assertEqual(read["code"], "SCRIPT_NOT_PUBLISHED")

        # 不存在剧本明确失败。
        with self._req(args={"script_id": "nope"}):
            missing = await self.api.scripts_get()
        self.assertEqual(missing["status"], "error")
        self.assertIn("SCRIPT_NOT_FOUND", missing["message"])


class ScriptPluginWiringAndFrontendTest(unittest.IsolatedAsyncioTestCase):
    async def test_plugin_initialize_wires_script_store_and_routes(self):
        tmp = tempfile.TemporaryDirectory(prefix="szw_dev01_plugin_")
        os.environ["SUZHIWAN_DATA_DIR"] = tmp.name
        context = FakeContext()
        plugin = SuzhiwanMemoryPlugin(
            context,
            {
                "owner_ids": OWNER,
                "extraction_max_per_hour": 0,
                "prod_platform_ids": PROD,
                "test_platform_ids": TEST,
                "persona_owner_ids": OWNER,
            },
        )
        try:
            await plugin.initialize()
            self.assertTrue(plugin._initialized)
            self.assertIsInstance(plugin.script_store, ScriptStore)
            routes = {route for route, _methods, _desc in context.routes}
            for suffix in (
                "/scripts/list",
                "/scripts/get",
                "/scripts/create",
                "/scripts/update",
                "/scripts/publish",
                "/scripts/disable",
                "/scripts/versions",
                "/scripts/version",
            ):
                self.assertIn(f"/astrbot_plugin_mama_memory/page{suffix}", routes)
            # 初始化后正式剧本表存在且不影响既有四份文档。
            self.assertEqual(plugin.script_store.list_scripts(), [])
            self.assertEqual(len(plugin.persona_store.list_documents()), 4)
        finally:
            await plugin.terminate()
            tmp.cleanup()

    async def test_frontend_has_script_panel_and_uses_page_dialogs(self):
        html = (ROOT / "pages" / "memory" / "index.html").read_text(encoding="utf-8")
        js = (ROOT / "pages" / "memory" / "app.js").read_text(encoding="utf-8")
        for marker in (
            'data-page="scripts"',
            'id="panel-scripts"',
            'id="script-id"',
            'id="script-title"',
            'id="script-persona"',
            'id="script-story"',
            'id="btn-script-save"',
            'id="btn-script-publish"',
            'id="btn-script-disable"',
            'id="btn-script-versions"',
            'id="btn-script-persona-file"',
            'id="btn-script-story-file"',
        ):
            self.assertIn(marker, html)
        for endpoint in (
            'api("scripts/list"',
            'api("scripts/get"',
            'api("scripts/create"',
            'api("scripts/update"',
            'api("scripts/publish"',
            'api("scripts/disable"',
            'api("scripts/versions"',
            'api("scripts/version"',
        ):
            self.assertIn(endpoint, js)
        self.assertIn("loadScripts", js)
        self.assertIn("PAGE_META", js)
        self.assertIn('scripts: ["正式剧本"', js)
        # v0.4.14 既有前端契约：withTenant 调用计数必须保持 1+6=7。
        self.assertEqual(js.count("withTenant("), 7)
        # 不使用原生弹窗（忽略注释行）；所有 confirmDialog 调用均已 await。
        self.assertNotRegex(js, r"\bwindow\.(confirm|alert|prompt)\s*\(")
        for line in js.splitlines():
            code = line.split("//", 1)[0]
            self.assertNotRegex(code, r"(?<![\w.])(confirm|alert|prompt)\s*\(")
        for match in __import__("re").finditer(r"confirmDialog\(", js):
            if js[max(0, match.start() - 9):match.start()].endswith("function "):
                continue
            prefix = js[max(0, match.start() - 20):match.start()]
            self.assertIn("await ", prefix, "confirmDialog 必须 await 调用")


if __name__ == "__main__":
    unittest.main()
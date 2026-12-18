"""v0.4.0 剧情自动解锁测试（C1–C18）。

原则与既有测试一致：
- 不碰正式数据目录，只用 %TEMP% 隔离副本（SUZHIWAN_DATA_DIR）；
- 真实启动插件、真实 Ollama bge-m3 嵌入；只有「判定模型」用可编程假实现，
  因为真实 LLM 不稳定，不能拿来做 CI 断言；
- 泄露类断言一律落在最终 `InjectionResult.text`（System Prompt），
  不是数据库字段、不是中间变量。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from astrbot_plugin_mama_memory.core import page_api as page_api_module
from astrbot_plugin_mama_memory.core.unlock import (
    ngram_overlap,
    split_plot_text,
    validate_signal,
    verify_fact,
    verify_quote,
)
from astrbot_plugin_mama_memory.main import SuzhiwanMemoryPlugin

SECRET_NEEDLE = "当众批评"
HABIT_NEEDLE = "攥紧衣角"
SECOND_SECRET = "雨夜走丢"

DOC = """# 潘海伽｜人格与心理档案

## 童年秘密

伽伽七岁时在幼儿园汇演上被老师当众批评，从此害怕人多的场合。

## 现在的习惯

伽伽紧张的时候会攥紧衣角。

## 另一段往事

伽伽五岁那年在雨夜走丢过一次，被警察送回家。
"""

DOC_SINGLE = """# 潘海伽｜人格与心理档案

## 童年秘密

伽伽七岁时在幼儿园汇演上被老师当众批评，从此害怕人多的场合。
"""

DUP_DOC = """# 重复片段测试

## 甲

伽伽七岁时在幼儿园汇演上被老师当众批评，从未告诉苏知晚。

## 乙

伽伽七岁时在幼儿园汇演上被老师当众批评，从未告诉苏知晚。
"""

PLOT_MENTION = """苏知晚把杯子放下，声音很轻。
「你七岁那年，幼儿园汇演，老师当着所有人的面说你。」
伽伽低着头，很久才开口：「从那以后我就不敢上台了。」
"""

PLOT_UNRELATED = """今天下了很大的雨，两个人窝在沙发上看了一部老电影。
苏知晚问要不要加一床毯子，伽伽说不用。
"""

PLOT_PARTIAL = """伽伽忽然说：「那次汇演之后，她就再也不敢上台了。」
苏知晚没有接话。
"""

PLOT_TOPIC_ONLY = """伽伽含糊地说：「幼儿园的事我不想提。」
苏知晚点点头，把话题岔开了。
"""


class FakeContext:
    def __init__(self) -> None:
        self.routes: list[tuple[str, list[str], str]] = []

    def register_web_api(self, route, handler, methods, desc):
        self.routes.append((route, methods, desc))

    async def get_using_provider_async(self, umo, locale="zh-CN"):
        return None


class FakeRequest:
    def __init__(self, args=None, json_data=None) -> None:
        self.args = args or {}
        self._json = json_data

    async def get_json(self, silent=True):
        return self._json


_BLOCK_RE = re.compile(
    r"^\[(\d+)\] 档案《.*?》｜.*?\n(.*?)(?=\n\[\d+\] 档案|\n只输出|\Z)",
    re.S | re.M,
)


class FakeJudge:
    """按 prompt 里的候选正文匹配规则，返回固定 JSON。"""

    def __init__(self, rules: list[dict[str, Any]]) -> None:
        self.rules = rules
        self.calls = 0
        self.last_prompt = ""

    async def text_chat(self, prompt: str, system_prompt: str = "") -> Any:
        self.calls += 1
        self.last_prompt = prompt
        blocks = {int(m.group(1)): m.group(2) for m in _BLOCK_RE.finditer(prompt)}
        decisions: list[dict[str, Any]] = []
        for index, block in blocks.items():
            for rule in self.rules:
                if rule["needle"] in block:
                    item = {
                        "id": index,
                        "unlock": rule.get("unlock", True),
                        "quote": rule.get("quote", ""),
                        "fact": rule.get("fact", ""),
                        "reason": rule.get("reason", "test"),
                    }
                    decisions.append(item)
                    break
        return SimpleNamespace(completion_text=json.dumps({"decisions": decisions}))


class UnlockBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="szw_unlock_")
        os.environ["SUZHIWAN_DATA_DIR"] = self.tmp.name
        self.plugin = SuzhiwanMemoryPlugin(
            FakeContext(),
            {"owner_ids": "1035014622", "extraction_max_per_hour": 0},
        )
        await self.plugin.initialize()
        self.assertTrue(self.plugin._initialized)
        if self.plugin._setting_task is not None:
            await self.plugin._setting_task
        if self.plugin._unlock_task is not None:
            await self.plugin._unlock_task
        self.index = self.plugin.setting_index
        self.db = self.plugin.db
        self.service = self.plugin.unlock_service
        self.assertIsNotNone(self.index)
        self.assertIsNotNone(self.service)

    async def asyncTearDown(self) -> None:
        await self.plugin.terminate()
        self.tmp.cleanup()
        os.environ.pop("SUZHIWAN_DATA_DIR", None)

    async def import_doc(self, title: str, content: str, kind: str = "setting") -> dict:
        doc = self.plugin.persona_store.create_import(
            title, content, kind=kind, active=True, priority=100
        )
        await self.index.sync(doc_ids=[doc["id"]])
        return doc

    def chunk_of(self, doc_id: str, needle: str) -> dict:
        for chunk in self.db.setting_chunks_for(doc_id):
            if needle in (chunk.get("text") or ""):
                return chunk
        raise AssertionError(f"没有找到包含 {needle!r} 的片段")

    def use_judge(self, rules: list[dict[str, Any]]) -> FakeJudge:
        judge = FakeJudge(rules)

        async def provider(umo: str):
            return judge

        self.service.provider_getter = provider
        return judge

    def payload(self, text: str, plot_id: str = "plot-1", **extra: Any) -> dict:
        data = {
            "schema": 1,
            "plot_id": plot_id,
            "session": "u",
            "source": "api",
            "completion_evidence": {"from_status": "manual", "to_status": "completed"},
            "text": text,
        }
        data.update(extra)
        return data

    async def build_text(self, query: str) -> str:
        result = await self.plugin.injector.build(
            query=query, umo="u", persona_id="苏知晚"
        )
        return result.text

    def decisions_file(self, run_key: str) -> dict:
        path = Path(self.tmp.name) / "plot_runs" / f"{run_key}.decisions.json"
        if not path.exists():
            return {}
        return json.loads(path.read_text(encoding="utf-8"))


# ---------------- 纯函数 ----------------
class UnlockUnitTest(unittest.TestCase):
    def test_validate_rejects_unfinished_plot(self):
        payload = {
            "schema": 1,
            "plot_id": "p1",
            "source": "api",
            "completion_evidence": {"from_status": "active", "to_status": "active"},
            "text": "这是一段足够长的剧情文本，用来验证未完成剧情不会被当成结束。" * 2,
        }
        signal, error = validate_signal(payload)
        self.assertIsNone(signal)
        self.assertEqual(error, "plot_not_completed")

    def test_validate_rejects_missing_fields(self):
        for payload, expect in [
            ({}, "schema_unsupported"),
            ({"schema": 1}, "plot_id_invalid"),
            ({"schema": 1, "plot_id": "p1"}, "source_invalid"),
            (
                {
                    "schema": 1,
                    "plot_id": "p1",
                    "source": "api",
                    "completion_evidence": {"to_status": "completed"},
                    "text": "足够长的剧情文本" * 5,
                },
                "completion_from_status_invalid",
            ),
            (
                {
                    "schema": 1,
                    "plot_id": "p1",
                    "source": "api",
                    "completion_evidence": {
                        "from_status": "active",
                        "to_status": "completed",
                    },
                    "text": "太短",
                },
                "text_too_short",
            ),
        ]:
            signal, error = validate_signal(payload)
            self.assertIsNone(signal)
            self.assertEqual(error, expect)

    def test_split_caps_segments(self):
        text = "\n\n".join(["一段剧情。" * 100 for _ in range(20)])
        segments, truncated = split_plot_text(text)
        self.assertLessEqual(len(segments), 8)
        self.assertTrue(truncated)
        self.assertTrue(all(len(seg) <= 600 for seg in segments))

    def test_fact_gate_blocks_topic_only(self):
        chunk = "伽伽七岁时在幼儿园汇演上被老师当众批评，从此害怕人多的场合。"
        for weak in (
            "伽伽小时候在幼儿园发生过一件事",
            "伽伽幼儿园的事被老师知道了",
        ):
            ok, reason = verify_fact(weak, chunk, min_overlap=0.35)
            self.assertFalse(ok, weak)
            self.assertTrue(reason.startswith("fact_"), reason)
        for strong in (
            "伽伽七岁在幼儿园汇演上被老师当众批评",
            "伽伽七岁汇演被老师批评后不敢上台",
        ):
            ok, _ = verify_fact(strong, chunk, min_overlap=0.35)
            self.assertTrue(ok, strong)

    def test_quote_must_be_verbatim(self):
        plot = "苏知晚说：「你七岁那年，幼儿园汇演，老师当着所有人的面说你。」"
        from astrbot_plugin_mama_memory.core.textutil import normalize_text

        ok, _ = verify_quote("你七岁那年，幼儿园汇演，老师当着所有人的面说你。", normalize_text(plot))
        self.assertTrue(ok)
        ok, reason = verify_quote("你八岁那年在小学被老师表扬", normalize_text(plot))
        self.assertFalse(ok)
        self.assertEqual(reason, "quote_not_found")

    def test_overlap_ratio_sanity(self):
        self.assertGreater(ngram_overlap("幼儿园汇演被老师批评", "幼儿园汇演上被老师当众批评"), 0.5)
        self.assertLess(ngram_overlap("幼儿园", "雨夜走丢了一次"), 0.1)


# ---------------- C1 / C2：两种策略的基线 ----------------
class PolicyBaselineTest(UnlockBase):
    async def test_c1_known_policy_injects(self):
        doc = await self.import_doc("潘海伽｜人格与心理档案", DOC_SINGLE)
        self.index.set_document_policy(doc["id"], policy="known")
        text = await self.build_text("你小时候在幼儿园汇演上发生过什么")
        self.assertIn(SECRET_NEEDLE, text)

    async def test_c2_unrelated_plot_unlocks_nothing(self):
        doc = await self.import_doc("潘海伽｜人格与心理档案", DOC_SINGLE)
        self.use_judge([{"needle": SECRET_NEEDLE, "quote": "", "fact": ""}])
        result = await self.service.handle_payload(self.payload(PLOT_UNRELATED))
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["unlocked"], 0)
        self.assertEqual(
            self.chunk_of(doc["id"], SECRET_NEEDLE)["knowledge_status"], "inherit"
        )
        text = await self.build_text("你小时候在幼儿园汇演上发生过什么")
        self.assertNotIn(SECRET_NEEDLE, text)


# ---------------- C3 / C5 / C16：提及即解锁 ----------------
class UnlockOnMentionTest(UnlockBase):
    async def test_c3_mention_unlocks_and_injects_immediately(self):
        doc = await self.import_doc("潘海伽｜人格与心理档案", DOC_SINGLE)
        self.use_judge(
            [
                {
                    "needle": SECRET_NEEDLE,
                    "quote": "你七岁那年，幼儿园汇演，老师当着所有人的面说你。",
                    "fact": "伽伽七岁在幼儿园汇演上被老师当众批评",
                }
            ]
        )
        result = await self.service.handle_payload(self.payload(PLOT_MENTION))
        self.assertEqual(result["status"], "done", result)
        self.assertGreaterEqual(result["candidates"], 1)
        self.assertEqual(result["unlocked"], 1)
        self.assertEqual(
            self.chunk_of(doc["id"], SECRET_NEEDLE)["knowledge_status"], "known"
        )
        # C16：不重启、不重建索引，下一轮立刻能看到（代际已 bump）。
        text = await self.build_text("你小时候在幼儿园汇演上发生过什么")
        self.assertIn(SECRET_NEEDLE, text)

    async def test_c5_partial_detail_still_unlocks(self):
        doc = await self.import_doc("潘海伽｜人格与心理档案", DOC_SINGLE)
        self.use_judge(
            [
                {
                    "needle": SECRET_NEEDLE,
                    "quote": "那次汇演之后，她就再也不敢上台了。",
                    "fact": "伽伽七岁汇演被老师批评后不敢上台",
                }
            ]
        )
        result = await self.service.handle_payload(self.payload(PLOT_PARTIAL, "plot-5"))
        self.assertEqual(result["unlocked"], 1, self.decisions_file(result.get("run_key", "")))
        self.assertEqual(
            self.chunk_of(doc["id"], SECRET_NEEDLE)["knowledge_status"], "known"
        )


# ---------------- C4 / C6 / C12：只解锁被提到的那一段 ----------------
class ScopedUnlockTest(UnlockBase):
    async def test_c4_only_matched_chunk_and_final_prompt_scoped(self):
        doc = await self.import_doc("潘海伽｜人格与心理档案", DOC)
        self.use_judge(
            [
                {
                    "needle": SECRET_NEEDLE,
                    "quote": "你七岁那年，幼儿园汇演，老师当着所有人的面说你。",
                    "fact": "伽伽七岁在幼儿园汇演上被老师当众批评",
                }
            ]
        )
        result = await self.service.handle_payload(self.payload(PLOT_MENTION, "plot-4"))
        self.assertEqual(result["unlocked"], 1)
        status = {
            (c.get("heading") or ""): c["knowledge_status"]
            for c in self.db.setting_chunks_for(doc["id"])
        }
        self.assertEqual(status.get("童年秘密"), "known")
        self.assertEqual(status.get("现在的习惯"), "inherit")
        self.assertEqual(status.get("另一段往事"), "inherit")

        text = await self.build_text("幼儿园汇演 雨夜走丢 衣角")
        self.assertIn(SECRET_NEEDLE, text)
        self.assertNotIn(HABIT_NEEDLE, text)
        self.assertNotIn(SECOND_SECRET, text)


# ---------------- C7：只有主题词不算知情 ----------------
class TopicOnlyTest(UnlockBase):
    async def test_c7_topic_only_does_not_unlock(self):
        doc = await self.import_doc("潘海伽｜人格与心理档案", DOC_SINGLE)
        self.use_judge(
            [
                {
                    "needle": SECRET_NEEDLE,
                    "quote": "幼儿园的事我不想提。",
                    "fact": "伽伽小时候在幼儿园发生过一件事",
                }
            ]
        )
        result = await self.service.handle_payload(self.payload(PLOT_TOPIC_ONLY, "plot-7"))
        self.assertEqual(result["unlocked"], 0, result)
        detail = self.decisions_file(result["run_key"])
        reasons = [item.get("reason", "") for item in detail.get("rejected", [])]
        self.assertTrue(any(str(r).startswith("fact_") for r in reasons), reasons)
        self.assertEqual(
            self.chunk_of(doc["id"], SECRET_NEEDLE)["knowledge_status"], "inherit"
        )
        text = await self.build_text("幼儿园的事你还记得吗")
        self.assertNotIn(SECRET_NEEDLE, text)


# ---------------- C8：重复投递幂等 ----------------
class IdempotencyTest(UnlockBase):
    async def test_c8_same_payload_three_times(self):
        doc = await self.import_doc("潘海伽｜人格与心理档案", DOC_SINGLE)
        judge = self.use_judge(
            [
                {
                    "needle": SECRET_NEEDLE,
                    "quote": "你七岁那年，幼儿园汇演，老师当着所有人的面说你。",
                    "fact": "伽伽七岁在幼儿园汇演上被老师当众批评",
                }
            ]
        )
        first = await self.service.handle_payload(self.payload(PLOT_MENTION, "plot-8"))
        second = await self.service.handle_payload(self.payload(PLOT_MENTION, "plot-8"))
        third = await self.service.handle_payload(self.payload(PLOT_MENTION, "plot-8"))
        self.assertEqual(first["status"], "done")
        self.assertEqual(second["status"], "duplicate")
        self.assertEqual(third["status"], "duplicate")
        self.assertLessEqual(judge.calls, 2)  # 首次可能解析重试一次
        self.assertEqual(self.db.count_unlock_runs(), 1)
        self.assertEqual(self.db.count_setting_unlocks(), 1)
        self.assertEqual(
            self.chunk_of(doc["id"], SECRET_NEEDLE)["knowledge_status"], "known"
        )


# ---------------- C9：写入失败整体回滚 ----------------
class RollbackTest(UnlockBase):
    async def test_c9_failed_write_leaves_no_partial_grant(self):
        doc = await self.import_doc("潘海伽｜人格与心理档案", DOC_SINGLE)
        self.use_judge(
            [
                {
                    "needle": SECRET_NEEDLE,
                    "quote": "你七岁那年，幼儿园汇演，老师当着所有人的面说你。",
                    "fact": "伽伽七岁在幼儿园汇演上被老师当众批评",
                }
            ]
        )
        with patch.object(
            self.db, "insert_setting_unlock", side_effect=RuntimeError("boom")
        ):
            result = await self.service.handle_payload(self.payload(PLOT_MENTION, "plot-9"))
        self.assertEqual(result["status"], "failed")
        self.assertEqual(
            self.chunk_of(doc["id"], SECRET_NEEDLE)["knowledge_status"], "inherit"
        )
        self.assertEqual(self.db.count_setting_unlocks(), 0)
        text = await self.build_text("你小时候在幼儿园汇演上发生过什么")
        self.assertNotIn(SECRET_NEEDLE, text)


# ---------------- C10：重启后保持已知 ----------------
class RestartTest(UnlockBase):
    async def test_c10_restart_keeps_known(self):
        doc = await self.import_doc("潘海伽｜人格与心理档案", DOC_SINGLE)
        self.use_judge(
            [
                {
                    "needle": SECRET_NEEDLE,
                    "quote": "你七岁那年，幼儿园汇演，老师当着所有人的面说你。",
                    "fact": "伽伽七岁在幼儿园汇演上被老师当众批评",
                }
            ]
        )
        await self.service.handle_payload(self.payload(PLOT_MENTION, "plot-10"))
        await self.plugin.terminate()
        self.plugin = SuzhiwanMemoryPlugin(
            FakeContext(),
            {"owner_ids": "1035014622", "extraction_max_per_hour": 0},
        )
        await self.plugin.initialize()
        if self.plugin._setting_task is not None:
            await self.plugin._setting_task
        if self.plugin._unlock_task is not None:
            await self.plugin._unlock_task
        chunk = self.plugin.db.setting_chunks_for(doc["id"])
        self.assertTrue(any(c["knowledge_status"] == "known" for c in chunk))
        text = await self.build_text("你小时候在幼儿园汇演上发生过什么")
        self.assertIn(SECRET_NEEDLE, text)


# ---------------- C11：编辑正文后新片段不获得授权 ----------------
class EditAfterUnlockTest(UnlockBase):
    async def test_c11_new_chunk_stays_gated(self):
        doc = await self.import_doc("潘海伽｜人格与心理档案", DOC_SINGLE)
        self.use_judge(
            [
                {
                    "needle": SECRET_NEEDLE,
                    "quote": "你七岁那年，幼儿园汇演，老师当着所有人的面说你。",
                    "fact": "伽伽七岁在幼儿园汇演上被老师当众批评",
                }
            ]
        )
        await self.service.handle_payload(self.payload(PLOT_MENTION, "plot-11"))
        edited = DOC_SINGLE + "\n## 新的秘密\n\n伽伽其实偷偷养过一只流浪猫，没告诉任何人。\n"
        self.plugin.persona_store.save_document(doc["id"], edited)
        await self.index.sync(doc_ids=[doc["id"]])
        chunks = {c["heading"]: c for c in self.db.setting_chunks_for(doc["id"])}
        self.assertEqual(chunks["童年秘密"]["knowledge_status"], "known")
        self.assertIn(chunks["新的秘密"]["knowledge_status"], ("inherit", "gated"))
        text = await self.build_text("流浪猫 幼儿园汇演")
        self.assertIn(SECRET_NEEDLE, text)
        self.assertNotIn("流浪猫", text)


# ---------------- C13：同文片段整组解锁且重建后不丢 ----------------
class DuplicateGroupTest(UnlockBase):
    async def test_c13_duplicate_group_survives_reindex(self):
        doc = await self.import_doc("重复片段测试", DUP_DOC)
        self.use_judge(
            [
                {
                    "needle": SECRET_NEEDLE,
                    "quote": "你七岁那年，幼儿园汇演，老师当着所有人的面说你。",
                    "fact": "伽伽七岁在幼儿园汇演上被老师当众批评从未告诉苏知晚",
                }
            ]
        )
        result = await self.service.handle_payload(self.payload(PLOT_MENTION, "plot-13"))
        self.assertEqual(result["unlocked"], 1)
        chunks = self.db.setting_chunks_for(doc["id"])
        self.assertEqual(len(chunks), 2)
        self.assertTrue(all(c["knowledge_status"] == "known" for c in chunks))
        # 重建索引：同文组不得被保守化降回 gated。
        await self.index.sync(force=True, doc_ids=[doc["id"]])
        self.assertTrue(
            all(
                c["knowledge_status"] == "known"
                for c in self.db.setting_chunks_for(doc["id"])
            )
        )
        text = await self.build_text("幼儿园汇演那件事")
        self.assertIn(SECRET_NEEDLE, text)


# ---------------- C14 / C15：契约不全一律拒收 ----------------
class RejectTest(UnlockBase):
    async def test_c14_unfinished_rejected(self):
        await self.import_doc("潘海伽｜人格与心理档案", DOC_SINGLE)
        judge = self.use_judge([])
        payload = self.payload(PLOT_MENTION, "plot-14")
        payload["completion_evidence"] = {
            "from_status": "active",
            "to_status": "active",
        }
        result = await self.service.handle_payload(payload)
        self.assertEqual(result["status"], "rejected")
        self.assertEqual(judge.calls, 0)
        self.assertEqual(self.db.count_setting_unlocks(), 0)

    async def test_c15_missing_plot_id_rejected(self):
        payload = self.payload(PLOT_MENTION)
        payload.pop("plot_id")
        result = await self.service.handle_payload(payload)
        self.assertEqual(result["status"], "rejected")
        self.assertEqual(self.db.count_setting_unlocks(), 0)


# ---------------- C18：关闭索引总开关 ----------------
class IndexDisabledTest(UnlockBase):
    async def test_c18_index_disabled_skips(self):
        await self.import_doc("潘海伽｜人格与心理档案", DOC_SINGLE)
        self.plugin.settings.update({"setting_index_enabled": False})
        judge = self.use_judge([])
        result = await self.service.handle_payload(self.payload(PLOT_MENTION, "plot-18"))
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(judge.calls, 0)
        self.assertEqual(self.db.count_setting_unlocks(), 0)


# ---------------- API 层 ----------------
class PageApiTest(UnlockBase):
    async def call(self, handler, args=None, json_data=None):
        old = page_api_module.request
        page_api_module.request = FakeRequest(args, json_data)
        try:
            return await handler()
        finally:
            page_api_module.request = old

    async def test_unlock_routes_and_legacy_revoke_rejected(self):
        doc = await self.import_doc("潘海伽｜人格与心理档案", DOC_SINGLE)
        api = self.plugin.page_api
        routes = [route for route in dir(api) if route.startswith("unlocks_")]
        self.assertTrue({"unlocks_list", "unlocks_run", "unlocks_revoke"} <= set(routes))
        listing = await self.call(api.unlocks_list, {"limit": "5"})
        self.assertEqual(listing["status"], "ok")
        # 整篇收回（文档级 gated）必须被拒绝。
        denied = await self.call(
            api.settings_grant, json_data={"doc_id": doc["id"], "knowledge": "gated"}
        )
        self.assertEqual(denied["status"], "error")
        self.assertIn("整篇收回已废弃", denied["message"])
        # 整篇设为已知仍然可用。
        allowed = await self.call(
            api.settings_grant, json_data={"doc_id": doc["id"], "knowledge": "known"}
        )
        self.assertEqual(allowed["status"], "ok")
        self.assertEqual(
            self.chunk_of(doc["id"], SECRET_NEEDLE)["knowledge_status"], "known"
        )


ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "pages" / "memory"


def _read(name: str) -> str:
    return (APP_DIR / name).read_text(encoding="utf-8")


def _strip_comments(js: str) -> str:
    js = re.sub(r"/\*.*?\*/", "", js, flags=re.S)
    return re.sub(r"(?m)^\s*//.*$", "", js)


class FrontendContractTest(unittest.TestCase):
    """v0.4.0 界面契约：两种知情状态 + 取消整篇收回 + 解锁面板。"""

    def setUp(self):
        self.html = _read("index.html")
        self.code = _strip_comments(_read("app.js"))

    def test_whole_doc_revoke_entry_removed(self):
        self.assertNotIn('id="btn-doc-revoke"', self.html)
        self.assertNotIn("btn-doc-revoke", self.code)
        self.assertNotIn("整篇收回", self.code)
        self.assertNotIn("整篇收回", self.html)

    def test_whole_doc_grant_still_available_and_known_only(self):
        self.assertIn('id="btn-doc-grant"', self.code)
        block = self.code.split("async function grantCurrentDocKnown", 1)[1].split(
            "async function loadUnlocks", 1
        )[0]
        self.assertIn('api("settings/grant"', block)
        self.assertIn('knowledge: "known"', block)
        self.assertNotIn('"gated"', block)

    def test_two_state_copy_replaces_three_state_copy(self):
        # 旧的三种状态文案必须消失，「需授权」与「自动解锁」必须出现。
        self.assertNotIn("显式禁止", self.code)
        self.assertNotIn("未显式授权，默认不注入", self.code)
        self.assertIn("需授权", self.code)
        self.assertIn("自动解锁", self.code)
        self.assertIn("框架已知", self.code)
        # 界面不再暴露第三种状态到用户。
        self.assertIn("知情状态只有两种", self.code)

    def test_cues_folded_into_gated_without_new_state(self):
        block = self.code.split("function renderDocIndexPanel", 1)[1].split(
            "async function refreshSettingIndexPanel", 1
        )[0]
        self.assertIn("需授权", block)
        # cues 在库里保留原值，但界面不得单列成第三种用户可见状态。
        self.assertNotIn("仅迹象", block)
        # 下拉仍只有 auto / known / gated 三个码值（auto 是解析器，不是状态）。
        self.assertIn('["auto", "known", "gated"]', block)

    def test_unlock_panel_present_and_wired(self):
        self.assertIn('id="btn-unlock-run"', self.html)
        self.assertIn('id="unlock-text"', self.html)
        self.assertIn('id="unlock-runs"', self.html)
        self.assertIn('id="unlock-list"', self.html)
        self.assertIn('api("unlocks/run"', self.code)
        self.assertIn('api("unlocks/list"', self.code)
        self.assertIn('api("unlocks/revoke"', self.code)
        # 面板随「检索与注入」页加载。
        block = self.code.split("async function loadRetrieval", 1)[1].split(
            "async function loadSettingIndex", 1
        )[0]
        self.assertIn("loadUnlocks()", block)

    def test_unlock_run_posts_session_and_handles_status(self):
        block = self.code.split("async function runPlotUnlock", 1)[1].split(
            "async function revokeUnlockRun", 1
        )[0]
        self.assertIn("session:", block)
        self.assertIn("data.status", block)
        self.assertIn("plot_id: plotId", block)

    def test_no_native_alert_in_unlock_panel(self):
        self.assertNotIn("alert(", self.code)
        self.assertIn("confirmDialog(", self.code)


if __name__ == "__main__":
    unittest.main()

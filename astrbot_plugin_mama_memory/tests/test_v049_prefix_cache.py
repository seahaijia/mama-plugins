"""v0.4.9 前缀缓存优化：静态/动态分层、异常回退、模拟 20 轮载荷一致性与真实 AstrBot 集成测试。"""

from __future__ import annotations

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from astrbot_plugin_mama_memory import main as main_module
from astrbot_plugin_mama_memory.core.constants import CORE_BEGIN, MEM_BEGIN
from astrbot_plugin_mama_memory.main import SuzhiwanMemoryPlugin, _AstrTextPart

try:
    from astrbot.core.provider.entities import ProviderRequest as RealProviderRequest  # type: ignore
    from astrbot.core.agent.message import TextPart as RealTextPart  # type: ignore

    _HAS_REAL_ASTRBOT = hasattr(RealProviderRequest, "assemble_context") and hasattr(
        RealTextPart, "mark_as_temp"
    )
except Exception:
    RealProviderRequest = None  # type: ignore
    RealTextPart = None  # type: ignore
    _HAS_REAL_ASTRBOT = False


class FakeContext:
    def __init__(self):
        self.routes = []

    def register_web_api(self, route, handler, methods, desc):
        self.routes.append((route, methods, desc))

    async def get_using_provider_async(self, umo, locale="zh-CN"):
        return None


class FakeEvent:
    def __init__(
        self,
        text="今天好累",
        message_id="m1",
        *,
        persona="苏知晚",
        sender="1035014622",
        group="",
    ):
        self.unified_msg_origin = f"dafeiyu:FriendMessage:{sender}"
        self.message_str = text
        self.message_obj = SimpleNamespace(message_id=message_id)
        self.persona = persona
        self.sender = sender
        self.group = group

    def get_sender_id(self):
        return self.sender

    def get_sender_name(self):
        return "伽伽"

    def get_group_id(self):
        return self.group

    def get_extra(self, key, default=None):
        return self.persona if key == "_trace_persona_id" else default


def simulate_astrbot_assemble_and_save(req, history_messages, assistant_reply):
    """[自定义模拟函数，非 AstrBot 真实运行时]
    按 AstrBot 4.29.3 文档与源码逻辑模拟 ProviderRequest.assemble_context() 与 _save_to_history()。
    """
    user_parts = [{"type": "text", "text": req.prompt, "temp": False}]
    for part in req.extra_user_content_parts:
        user_parts.append(
            {
                "type": "text",
                "text": getattr(part, "text", ""),
                "temp": bool(getattr(part, "_no_save", False)),
            }
        )
    assembled_messages = (
        [{"role": "system", "content": req.system_prompt}]
        + list(history_messages)
        + [{"role": "user", "parts": user_parts}]
    )

    saved_user_text = "\n".join(
        p["text"] for p in user_parts if not p["temp"] and p["text"]
    )
    new_history = list(history_messages) + [
        {"role": "user", "parts": [{"type": "text", "text": saved_user_text, "temp": False}]},
        {"role": "assistant", "content": assistant_reply},
    ]
    return assembled_messages, new_history


class PrefixCacheV049Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="szw_v049_test_")
        os.environ["SUZHIWAN_DATA_DIR"] = self.tmp.name
        self.plugin = SuzhiwanMemoryPlugin(
            FakeContext(),
            {
                "owner_ids": "1035014622",
                "prod_platform_ids": "dafeiyu",
                "test_platform_ids": "dafeiyu2",
                "persona_owner_ids": "1035014622",
                "extraction_enabled": False,
                "prefix_cache_mode": True,
            },
        )
        await self.plugin.initialize()

    async def asyncTearDown(self):
        await self.plugin.terminate()
        self.tmp.cleanup()

    async def test_prefix_cache_mode_splits_static_core_and_temp_memory(self):
        req = SimpleNamespace(
            prompt="今天好累",
            system_prompt="BASE_SYSTEM",
            extra_user_content_parts=[],
        )
        await self.plugin.on_llm_request(FakeEvent("今天好累"), req)

        self.assertIn(CORE_BEGIN, req.system_prompt)
        self.assertNotIn(MEM_BEGIN, req.system_prompt)
        self.assertNotIn("<szw_runtime_context>", req.system_prompt)
        self.assertEqual(req.prompt, "今天好累")

        self.assertEqual(len(req.extra_user_content_parts), 1)
        part = req.extra_user_content_parts[0]
        self.assertIn(MEM_BEGIN, part.text)
        self.assertIn("<szw_runtime_context>", part.text)
        self.assertTrue(getattr(part, "_no_save", False))

    async def test_legacy_fallback_when_prefix_cache_mode_disabled(self):
        self.plugin.settings.update({"prefix_cache_mode": False})
        req = SimpleNamespace(
            prompt="今天好累",
            system_prompt="BASE_SYSTEM",
            extra_user_content_parts=[],
        )
        await self.plugin.on_llm_request(FakeEvent("今天好累"), req)

        self.assertIn(CORE_BEGIN, req.system_prompt)
        self.assertIn(MEM_BEGIN, req.system_prompt)
        self.assertEqual(req.extra_user_content_parts, [])

    async def test_temp_part_exception_falls_back_to_legacy_without_losing_memory(self):
        """TextPart / mark_as_temp 抛异常时必须记录诊断并回退旧模式，绝不丢失动态记忆。"""
        await self.plugin.memory_store.create(
            {
                "content": "异常回退测试记忆：伽伽喜欢喝热牛奶。",
                "category": "habit",
                "subject": "gaga",
                "knowledge_status": "told",
                "review_status": "confirmed",
                "confidence": 0.9,
                "is_long_term": True,
            },
            tenant_key="dafeiyu",
        )

        class BrokenTextPart:
            def __init__(self, text=""):
                self.text = text

            def mark_as_temp(self):
                raise RuntimeError("simulated mark_as_temp failure")

        existing_part = SimpleNamespace(text="KEEP_ME", _no_save=False)
        req = SimpleNamespace(
            prompt="热牛奶",
            system_prompt="BASE_SYSTEM",
            extra_user_content_parts=[existing_part],
        )
        with patch.object(main_module, "_AstrTextPart", BrokenTextPart):
            with self.assertLogs(main_module.logger, level="WARNING") as cm:
                await self.plugin.on_llm_request(FakeEvent("热牛奶"), req)

        self.assertTrue(any("临时记忆块注入异常" in line for line in cm.output))
        self.assertIn(CORE_BEGIN, req.system_prompt)
        self.assertIn(MEM_BEGIN, req.system_prompt)
        self.assertIn("喜欢喝热牛奶", req.system_prompt)
        # 原子性：异常时不应破坏原有的 extra_user_content_parts
        self.assertEqual(req.extra_user_content_parts, [existing_part])

    async def test_missing_text_part_falls_back_with_warning_and_keeps_memory(self):
        """TextPart 导入缺失（None）时必须记录诊断并回退旧模式。"""
        await self.plugin.memory_store.create(
            {
                "content": "缺失TextPart测试记忆：伽伽怕冷。",
                "category": "habit",
                "subject": "gaga",
                "knowledge_status": "told",
                "review_status": "confirmed",
                "confidence": 0.9,
                "is_long_term": True,
            },
            tenant_key="dafeiyu",
        )
        req = SimpleNamespace(
            prompt="好冷",
            system_prompt="BASE_SYSTEM",
            extra_user_content_parts=[],
        )
        with patch.object(main_module, "_AstrTextPart", None):
            with self.assertLogs(main_module.logger, level="WARNING") as cm:
                await self.plugin.on_llm_request(FakeEvent("好冷"), req)

        self.assertTrue(any("无法导入 TextPart" in line for line in cm.output))
        self.assertIn(MEM_BEGIN, req.system_prompt)
        self.assertIn("怕冷", req.system_prompt)

    async def test_other_plugins_extra_parts_preserved_and_repeated_hook_dedupes(self):
        other_part = (
            _AstrTextPart(text="OTHER_PLUGIN_CONTEXT")
            if _AstrTextPart
            else SimpleNamespace(text="OTHER_PLUGIN_CONTEXT", _no_save=False)
        )
        req = SimpleNamespace(
            prompt="今天好累",
            system_prompt="BASE_SYSTEM",
            extra_user_content_parts=[other_part],
        )
        event = FakeEvent("今天好累")
        await self.plugin.on_llm_request(event, req)
        await self.plugin.on_llm_request(event, req)

        texts = [getattr(p, "text", "") for p in req.extra_user_content_parts]
        self.assertIn("OTHER_PLUGIN_CONTEXT", texts)
        mem_parts = [t for t in texts if MEM_BEGIN in t]
        self.assertEqual(len(mem_parts), 1)
        self.assertEqual(req.system_prompt.count(CORE_BEGIN), 1)

    async def test_user_prompt_with_markers_is_never_stripped(self):
        tricky = f"你刚才说的 {MEM_BEGIN} 和 {CORE_BEGIN} 是什么意思？"
        req = SimpleNamespace(
            prompt=tricky,
            system_prompt="BASE_SYSTEM",
            extra_user_content_parts=[],
        )
        event = FakeEvent(tricky)
        await self.plugin.on_llm_request(event, req)
        await self.plugin.on_llm_request(event, req)
        self.assertEqual(req.prompt, tricky)

    async def test_simulated_20_turn_payload_prefix_consistency(self):
        """[模拟测试] 20 轮连续会话（每轮改记忆与剧情状态）的模拟载荷前缀一致性校验。"""
        umo = "dafeiyu:FriendMessage:1035014622"
        persona_id = "苏知晚"
        history = []
        prev_messages = None
        system_prompts = []

        for turn in range(1, 21):
            await self.plugin.memory_store.create(
                {
                    "content": f"第{turn}轮测试记忆：伽伽在海边捡了一枚白色贝壳（编号{turn}）。",
                    "category": "experience",
                    "subject": "gaga",
                    "knowledge_status": "told",
                    "review_status": "confirmed",
                    "confidence": 0.9,
                    "is_long_term": True,
                },
                tenant_key="dafeiyu",
            )
            self.plugin.db.upsert_session_state(
                umo,
                persona_id=persona_id,
                current_scene=f"场景-{turn}：客厅落地窗前",
                plot_summary=f"第{turn}轮剧情推进：刚聊完第{turn}件日常小事。",
            )

            user_text = f"第{turn}轮：妈妈，我刚从海边回来，给你看编号{turn}的贝壳。"
            req = SimpleNamespace(
                prompt=user_text,
                system_prompt="BASE_SYSTEM",
                extra_user_content_parts=[],
            )
            await self.plugin.on_llm_request(FakeEvent(user_text, message_id=f"m{turn}"), req)

            system_prompts.append(req.system_prompt)
            self.assertNotIn(f"场景-{turn}", req.system_prompt)
            self.assertNotIn(f"第{turn}轮测试记忆", req.system_prompt)
            self.assertIn(f"场景-{turn}", req.extra_user_content_parts[0].text)

            assembled, history = simulate_astrbot_assemble_and_save(
                req, history, f"（接过贝壳看了一眼）第{turn}轮回复。"
            )

            history_blob = repr(history)
            self.assertNotIn(MEM_BEGIN, history_blob)
            self.assertNotIn("<szw_runtime_context>", history_blob)

            if prev_messages is not None:
                shared_prefix_len = len(prev_messages) - 1
                self.assertEqual(
                    assembled[:shared_prefix_len],
                    prev_messages[:shared_prefix_len],
                    f"第 {turn} 轮共享前缀发生偏移！",
                )
            prev_messages = assembled

        self.assertEqual(len(set(system_prompts)), 1)


@unittest.skipUnless(
    _HAS_REAL_ASTRBOT,
    "当前沙盒未安装真实 AstrBot 4.29.3 运行时，跳过真实 ProviderRequest.assemble_context 集成测试",
)
class RealAstrBotIntegrationV049Test(unittest.IsolatedAsyncioTestCase):
    """基于真实 AstrBot 4.29.3 ProviderRequest / TextPart 类的集成测试（仅在真实 AstrBot 环境执行）。"""

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="szw_v049_real_")
        os.environ["SUZHIWAN_DATA_DIR"] = self.tmp.name
        self.plugin = SuzhiwanMemoryPlugin(
            FakeContext(),
            {"owner_ids": "1035014622", "prod_platform_ids": "dafeiyu",
             "test_platform_ids": "dafeiyu2", "persona_owner_ids": "1035014622",
             "extraction_enabled": False, "prefix_cache_mode": True},
        )
        await self.plugin.initialize()

    async def asyncTearDown(self):
        await self.plugin.terminate()
        self.tmp.cleanup()

    async def test_real_provider_request_assemble_context(self):
        req = RealProviderRequest(prompt="今天好累", system_prompt="BASE_SYSTEM")
        await self.plugin.on_llm_request(FakeEvent("今天好累"), req)
        self.assertIn(CORE_BEGIN, req.system_prompt)
        self.assertNotIn(MEM_BEGIN, req.system_prompt)
        self.assertTrue(any(MEM_BEGIN in getattr(p, "text", "") for p in req.extra_user_content_parts))
        assembled = req.assemble_context()
        self.assertTrue(isinstance(assembled, list) and len(assembled) >= 2)


if __name__ == "__main__":
    unittest.main()

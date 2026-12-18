"""v1.1.2：文档变更后底稿自动同步（所有状态剧本跟随文档，不改多余 revision）。"""
from __future__ import annotations

import importlib
import sys
import tempfile
import types
import unittest
from pathlib import Path

MEM_ROOT = Path(__file__).resolve().parent.parent


def _install_stubs() -> None:
    if "astrbot" not in sys.modules:
        astrbot_mod = types.ModuleType("astrbot")
        api_mod = types.ModuleType("astrbot.api")
        star_mod = types.ModuleType("astrbot.api.star")
        event_mod = types.ModuleType("astrbot.api.event")
        provider_mod = types.ModuleType("astrbot.api.provider")

        class _Logger:
            def info(self, *a, **kw): pass
            def warning(self, *a, **kw): pass
            def error(self, *a, **kw): pass
            def debug(self, *a, **kw): pass

        api_mod.logger = _Logger()
        api_mod.AstrBotConfig = dict
        star_mod.Context = object
        star_mod.Star = object
        star_mod.register = lambda *a, **kw: (lambda cls: cls)
        event_mod.AstrMessageEvent = object
        event_mod.filter = types.SimpleNamespace(
            on_astrbot_loaded=lambda: (lambda fn: fn),
            on_llm_request=lambda: (lambda fn: fn),
            on_llm_response=lambda: (lambda fn: fn),
            after_message_sent=lambda: (lambda fn: fn),
        )
        provider_mod.ProviderRequest = object
        provider_mod.LLMResponse = object

        sys.modules["astrbot"] = astrbot_mod
        sys.modules["astrbot.api"] = api_mod
        sys.modules["astrbot.api.star"] = star_mod
        sys.modules["astrbot.api.event"] = event_mod
        sys.modules["astrbot.api.provider"] = provider_mod
    if "quart" not in sys.modules:
        try:
            importlib.import_module("quart")
        except Exception:
            quart_mod = types.ModuleType("quart")
            quart_mod.request = types.SimpleNamespace()
            sys.modules["quart"] = quart_mod


class TestV112AutoSync(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _install_stubs()
        if "mem_v112_pkg" not in sys.modules:
            pkg = types.ModuleType("mem_v112_pkg")
            pkg.__path__ = [str(MEM_ROOT)]
            sys.modules["mem_v112_pkg"] = pkg

    def test_auto_sync_all_scripts_follow_docs(self):
        db_mod = importlib.import_module("mem_v112_pkg.core.db")
        persona_mod = importlib.import_module("mem_v112_pkg.core.persona")
        script_mod = importlib.import_module("mem_v112_pkg.core.script_store")
        page_mod = importlib.import_module("mem_v112_pkg.core.page_api")

        with tempfile.TemporaryDirectory() as tmp:
            db = db_mod.Database(Path(tmp) / "m.db")
            persona = persona_mod.PersonaStore(db, Path(tmp), Path(tmp))
            persona.ensure_seeded()
            scripts = script_mod.ScriptStore(db)
            scripts.create_script(
                script_id="s-pub", title="已启用", persona_source="旧底稿", story_source="旧剧情"
            )
            scripts.publish_script("s-pub")
            scripts.create_script(
                script_id="s-disabled", title="停用", persona_source="旧底稿", story_source="旧剧情"
            )
            scripts.disable_script("s-disabled")

            persona.save_document("core_persona", "新核心人设正文", note="测试")

            dummy_plugin = types.SimpleNamespace(
                db=db, persona_store=persona, script_store=scripts
            )
            api = page_mod.PageAPI(dummy_plugin)
            api._auto_sync_scripts_from_docs("测试自动同步")

            for sid in ("s-pub", "s-disabled"):
                row = scripts.get_script(sid)
                self.assertIn("新核心人设正文", row["persona_source"])
                self.assertEqual(row["revision"], 2)

            # 内容未再变化：不追加 revision
            api._auto_sync_scripts_from_docs("测试自动同步")
            for sid in ("s-pub", "s-disabled"):
                self.assertEqual(scripts.get_script(sid)["revision"], 2)

            # published 状态保持不变
            self.assertEqual(scripts.get_script("s-pub")["status"], "published")
            self.assertEqual(scripts.get_script("s-disabled")["status"], "disabled")

            # 没有任何剧情类文档时：旧 story_source 必须被清空，不能保留已删除文档的残留
            self.assertEqual(scripts.get_script("s-pub")["story_source"], "")

            # 导入剧情文档后同步进去；再删除后必须重新清空
            plot = persona.create_import("测试主线", "这是剧情正文", kind="event_pool", active=True)
            plot_id = str(plot["id"])
            api._auto_sync_scripts_from_docs("测试自动同步：导入")
            self.assertIn("这是剧情正文", scripts.get_script("s-pub")["story_source"])
            persona.delete_document(plot_id)
            api._auto_sync_scripts_from_docs("测试自动同步：删除")
            self.assertEqual(scripts.get_script("s-pub")["story_source"], "")
            db.close()


if __name__ == "__main__":
    unittest.main()
from __future__ import annotations

import importlib.util
import sys
import tempfile
import types
import unittest
from pathlib import Path

MEM_ROOT = Path(__file__).resolve().parent.parent
STORY_ROOT = MEM_ROOT.parent.parent / "story_111" / "astrbot_plugin_mama_story"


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


class TestV111Interface(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _install_stubs()
        if "mem_v111_pkg" not in sys.modules:
            pkg = types.ModuleType("mem_v111_pkg")
            pkg.__path__ = [str(MEM_ROOT)]
            sys.modules["mem_v111_pkg"] = pkg

    def test_memory_service_get_active_script_and_story_client_strict_boundary(self):
        import importlib

        db_mod = importlib.import_module("mem_v111_pkg.core.db")
        persona_mod = importlib.import_module("mem_v111_pkg.core.persona")
        script_mod = importlib.import_module("mem_v111_pkg.core.script_store")
        service_mod = importlib.import_module("mem_v111_pkg.core.service")
        settings_mod = importlib.import_module("mem_v111_pkg.core.settings")

        with tempfile.TemporaryDirectory() as tmp:
            db = db_mod.Database(Path(tmp) / "m.db")
            persona = persona_mod.PersonaStore(db, Path(tmp), Path(tmp))
            persona.ensure_seeded()
            scripts = script_mod.ScriptStore(db)
            scripts.create_script(
                script_id="suzhiwan-main",
                title="苏知晚主线",
                persona_source="旧版底稿6917字",
                story_source="旧版剧情35914字",
            )
            scripts.publish_script("suzhiwan-main")

            settings = settings_mod.Settings(
                Path(tmp),
                {"prod_platform_ids": "dafeiyu", "persona_owner_ids": "1035014622"},
            )
            boundary = types.SimpleNamespace(
                validate=lambda h: {
                    "client": "astrbot_plugin_mama_story",
                    "handle": h,
                    "scopes": ["*"],
                }
            )
            dummy_plugin = types.SimpleNamespace(
                _initialized=True,
                db=db,
                persona=persona,
                script_store=scripts,
                boundary=boundary,
                proposal_service=None,
                candidate_store=None,
                settings=settings,
                started_at="2026-12-16T00:00:00Z",
                _audit_service_denied=lambda *a, **kw: None,
                _canonical_umo=lambda u: u,
                page_api=types.SimpleNamespace(
                    _collect_sources_from_persona_docs=lambda: ("核心人设正文", "主线剧情正文")
                ),
            )
            svc = service_mod.MemoryService(dummy_plugin, handle="story_handle_1")

            # Web-UI context (no active QQ event, prod_platform_ids="dafeiyu")
            ping_res = svc.ping("story_handle_1")
            self.assertEqual(ping_res["code"], "OK")

            active_res = svc.get_active_script("story_handle_1")
            self.assertEqual(active_res["code"], "OK")
            self.assertEqual(active_res["data"]["script_id"], "suzhiwan-main")
            self.assertEqual(active_res["data"]["persona_source"], "核心人设正文")
            self.assertEqual(active_res["data"]["story_source"], "主线剧情正文")

            # Write methods still fail without active QQ event
            write_res = svc.propose_persona_change(
                "story_handle_1",
                "",
                {"doc_id": "core_persona", "before_hash": "x", "after_content": "y", "reason": "test"},
                "k1",
            )
            self.assertIn(write_res["code"], {"DENIED", "REJECTED"})

            # Verify Story MemoryClient works strictly via MemoryService (no script_store bypass)
            if STORY_ROOT.exists():
                mc_path = STORY_ROOT / "growth" / "memory_client.py"
                mc_txt = mc_path.read_text(encoding="utf-8")
                self.assertNotIn("script_store", mc_txt)
                self.assertNotIn("_memory_plugin_instance", mc_txt)

                spec = importlib.util.spec_from_file_location("story_mc_v111", mc_path)
                mc_mod = importlib.util.module_from_spec(spec)
                assert spec and spec.loader
                spec.loader.exec_module(mc_mod)
                ctx = types.SimpleNamespace(get_registered_star=lambda name: types.SimpleNamespace(star_cls=types.SimpleNamespace(get_service=lambda: svc)))
                client = mc_mod.MemoryClient(ctx)
                self.assertEqual(client.ping()["code"], "OK")
                self.assertEqual(client.get_active_script_id(), "suzhiwan-main")
                got = client.get_script("suzhiwan-main")
                self.assertEqual(got["code"], "OK")
                self.assertEqual(got["data"]["script_id"], "suzhiwan-main")

            db.close()


if __name__ == "__main__":
    unittest.main()

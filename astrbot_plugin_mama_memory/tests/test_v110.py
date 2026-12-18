from __future__ import annotations

import asyncio
import importlib.util
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _install_astrbot_stubs() -> None:
    if "astrbot" in sys.modules:
        return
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
        q_mod = types.ModuleType("quart")
        q_mod.request = types.SimpleNamespace(args={}, get_json=None)
        sys.modules["quart"] = q_mod


def _load_pkg():
    _install_astrbot_stubs()
    pkg_name = "mem_v110_pkg"
    if pkg_name in sys.modules:
        return sys.modules[pkg_name]
    pkg = types.ModuleType(pkg_name)
    pkg.__path__ = [str(ROOT)]
    sys.modules[pkg_name] = pkg
    return pkg


class TestV110(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _load_pkg()

    def _import(self, sub: str):
        return importlib.import_module(f"mem_v110_pkg.{sub}")

    def test_version_and_diary_constants(self):
        constants = self._import("core.constants")
        self.assertEqual(constants.PLUGIN_VERSION, "1.3.0")
        self.assertIn("diary", constants.DOC_KIND_LABELS)
        self.assertEqual(constants.AUTO_POLICY_BY_KIND.get("diary"), "known")
        meta = (ROOT / "metadata.yaml").read_text(encoding="utf-8")
        self.assertIn("version: 1.3.0", meta)

    def test_db_script_id_migration_and_filter(self):
        db_mod = self._import("core.db")
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "test.db"
            # 先建一个没有 script_id 列的旧库
            conn = sqlite3.connect(db_path)
            conn.execute(
                """CREATE TABLE memories (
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
                    tenant_key TEXT NOT NULL DEFAULT ''
                )"""
            )
            conn.execute(
                """INSERT INTO memories (
                    id, category, content, normalized, content_hash, recorded_at, updated_at, created_at
                ) VALUES ('m_legacy', 'fact', '历史记忆', '历史记忆', 'h1', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"""
            )
            conn.execute("CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT)")
            conn.execute("INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('schema_version', '4')")
            conn.commit()
            conn.close()

            db = db_mod.Database(db_path)
            db.insert_memory(
                {
                    "id": "m_s1",
                    "category": "fact",
                    "subject": "gaga",
                    "content": "剧本1记忆",
                    "normalized": "剧本1记忆",
                    "content_hash": "h2",
                    "event_time_precision": "unknown",
                    "recorded_at": "2026-01-01T00:00:00Z",
                    "updated_at": "2026-01-01T00:00:00Z",
                    "knowledge_status": "unknown",
                    "confidence": 0.8,
                    "importance": 3,
                    "is_long_term": 1,
                    "review_status": "confirmed",
                    "status": "active",
                    "evidence_count": 1,
                    "created_at": "2026-01-01T00:00:00Z",
                    "script_id": "script-one",
                }
            )
            all_res = db.list_memories()
            self.assertEqual(all_res["total"], 2)

            legacy_res = db.list_memories(script_id="__none__")
            self.assertEqual([x["id"] for x in legacy_res["items"]], ["m_legacy"])

            s1_res = db.list_memories(script_id="script-one")
            self.assertEqual([x["id"] for x in s1_res["items"]], ["m_s1"])
            db.close()

    def test_diary_single_unlocked_doc_and_append(self):
        db_mod = self._import("core.db")
        persona_mod = self._import("core.persona")
        diary_mod = self._import("core.diary")
        with tempfile.TemporaryDirectory() as tmp:
            db = db_mod.Database(Path(tmp) / "diary.db")
            persona = persona_mod.PersonaStore(db, Path(tmp), Path(tmp))
            doc1 = diary_mod.ensure_diary_doc(persona, "script-a")
            self.assertEqual(doc1["id"], "diary_script-a")
            self.assertEqual(doc1["kind"], "diary")
            self.assertFalse(bool(doc1.get("locked")))

            doc2 = diary_mod.append_diary_entry(persona, "script-a", "今天伽伽来吃饭了，没多说话。")
            self.assertEqual(doc2["id"], "diary_script-a")
            self.assertIn("今天伽伽来吃饭了", doc2["content"])

            doc3 = diary_mod.append_diary_entry(persona, "script-a", "晚上又聊了几句。")
            self.assertIn("今天伽伽来吃饭了", doc3["content"])
            self.assertIn("晚上又聊了几句", doc3["content"])
            self.assertFalse(bool(doc3.get("locked")))
            db.close()

    def test_publish_without_sources_and_dynamic_fallback(self):
        db_mod = self._import("core.db")
        persona_mod = self._import("core.persona")
        script_mod = self._import("core.script_store")
        service_mod = self._import("core.service")
        with tempfile.TemporaryDirectory() as tmp:
            db = db_mod.Database(Path(tmp) / "svc.db")
            persona = persona_mod.PersonaStore(db, Path(tmp), Path(tmp))
            persona.ensure_seeded()
            persona.create_import("主线事件池", "阶段1：初次见面。", kind="event_pool")
            scripts = script_mod.ScriptStore(db)
            scripts.create_script(
                script_id="s-empty",
                title="纯文档剧本",
                persona_source="",
                story_source="",
            )
            pub = scripts.publish_script("s-empty")
            self.assertEqual(pub["status"], "published")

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
                settings=self._import("core.settings").Settings(Path(tmp), {"test_platform_ids": "local"}),
                _audit_service_denied=lambda *a, **kw: None,
                _canonical_umo=lambda u: u or "local:FriendMessage:0",
            )
            dummy_plugin.page_api = types.SimpleNamespace(_collect_sources_from_persona_docs=lambda: ("人设正文", "剧情正文"))
            svc = service_mod.MemoryService(dummy_plugin, handle="mama_story")
            res = svc.get_script("mama_story", "s-empty")
            self.assertEqual(res["code"], "OK")
            self.assertTrue(res["data"]["persona_source"])
            db.close()

    def test_frontend_v110_controls_and_drawer_removed(self):
        html = (ROOT / "pages" / "memory" / "index.html").read_text(encoding="utf-8")
        js = (ROOT / "pages" / "memory" / "app.js").read_text(encoding="utf-8")
        self.assertNotIn("script-story-drawer", html)
        self.assertNotIn("btn-script-story-toggle", html)
        self.assertIn("btn-script-diary-write", html)
        self.assertIn("btn-script-memories", html)
        self.assertIn('id="mem-script"', html)
        self.assertIn('value="diary"', html)
        self.assertIn("diary/write", js)
        self.assertIn("mem-script", js)
        self.assertIn("await self.plugin._get_bg_provider()", (ROOT / "core" / "page_api.py").read_text(encoding="utf-8"))
        self.assertNotIn("self._get_extraction_provider()", (ROOT / "main.py").read_text(encoding="utf-8"))
        self.assertNotIn("self.persona_store", (ROOT / "core" / "page_api.py").read_text(encoding="utf-8"))
        self.assertNotIn("self.plugin.persona\n", (ROOT / "core" / "page_api.py").read_text(encoding="utf-8"))
        self.assertNotIn("self.plugin.persona)", (ROOT / "core" / "page_api.py").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()

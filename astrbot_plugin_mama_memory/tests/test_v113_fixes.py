"""v1.1.3：配置同步（AstrBot 插件配置为唯一来源）与事件池关键词保底检索。"""
from __future__ import annotations

import asyncio
import importlib
import json
import os
import sys
import tempfile
import time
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


class FakeAstrBotConfig(dict):
    """模拟 AstrBotConfig：字典 + config_path + save_config()。"""

    def __init__(self, path: Path, data: dict):
        super().__init__(data)
        self.config_path = str(path)

    def save_config(self) -> None:
        Path(self.config_path).write_text(
            json.dumps(dict(self), ensure_ascii=False, indent=2), encoding="utf-8"
        )


class TestV113Fixes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _install_stubs()
        if "mem_v113_pkg" not in sys.modules:
            pkg = types.ModuleType("mem_v113_pkg")
            pkg.__path__ = [str(MEM_ROOT)]
            sys.modules["mem_v113_pkg"] = pkg

    def test_plugin_config_is_single_source_of_truth(self):
        settings_mod = importlib.import_module("mem_v113_pkg.core.settings")
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_path = tmp_path / "plugin_config.json"
            # 真实 AstrBot 配置文件常带 UTF-8 BOM，读取必须兼容
            cfg_path.write_text(
                json.dumps({"max_memories": 10, "reply_char_limit": 120}, ensure_ascii=False),
                encoding="utf-8-sig",
            )
            # 旧版遗留的 settings.json 覆盖文件：必须被忽略
            (tmp_path / "settings.json").write_text(
                json.dumps({"max_memories": 6, "reply_char_limit": 150}), encoding="utf-8"
            )
            cfg = FakeAstrBotConfig(cfg_path, json.loads(cfg_path.read_text(encoding="utf-8-sig")))
            settings = settings_mod.Settings(tmp_path, cfg)
            self.assertEqual(settings.get("max_memories"), 10)
            self.assertEqual(settings.get("reply_char_limit"), 120)

            # 页面保存写回 AstrBot 插件配置，不再写 settings.json
            settings.update({"max_memories": 7})
            saved = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["max_memories"], 7)
            self.assertEqual(
                json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))["max_memories"],
                6,
            )
            settings.reload()
            self.assertEqual(settings.get("max_memories"), 7)

            # 模拟从 AstrBot 配置面板直接改配置文件：无需重启即同步
            saved["reply_char_limit"] = 90
            cfg_path.write_text(json.dumps(saved, ensure_ascii=False), encoding="utf-8")
            st = os.stat(cfg_path)
            os.utime(cfg_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
            self.assertEqual(settings.get("reply_char_limit"), 90)

            # 页面字段由 schema 驱动（含 diary_interval_turns，排除身份键）
            fields = settings.editable_fields()
            keys = {f["key"] for f in fields}
            self.assertIn("diary_interval_turns", keys)
            self.assertIn("setting_event_char_budget", keys)
            self.assertNotIn("prod_platform_ids", keys)
            self.assertNotIn("persona_owner_ids", keys)

    def test_search_guarantees_event_pool_keyword_hit(self):
        import numpy as np
        index_mod = importlib.import_module("mem_v113_pkg.core.setting_index")

        class FakeSettings:
            def get(self, key, default=None):
                return {
                    "setting_retrieval_enabled": True,
                    "setting_top_k": 6,
                    "setting_min_score": 0.42,
                }.get(key, default)

        class FakeEmbedder:
            async def embed(self, texts, use_cache=True):
                return [[1.0, 0.0, 0.0] for _ in texts]

        idx = object.__new__(index_mod.SettingIndex)
        idx.settings = FakeSettings()
        idx.embedder = FakeEmbedder()
        idx.version = 0
        idx.invalidate = lambda: None
        idx._db_generation = lambda: 1

        entries = []
        entries.append(
            {
                "doc": {"id": "evt", "kind": "event_pool", "title": "固定主线"},
                "chunk": {
                    "doc_id": "evt",
                    "doc_kind": "event_pool",
                    "chunk_index": 1,
                    "heading": "21｜训诫室：前期高压顶峰",
                    "text": "训诫室事件正文",
                    "observable_cues": "",
                    "knowledge_status": "known",
                    "event_status": "untriggered",
                },
                "vector": np.asarray([0.6, 0.8, 0.0], dtype=np.float32),
            }
        )
        for i in range(6):
            entries.append(
                {
                    "doc": {"id": f"d{i}", "kind": "setting", "title": "家庭规则"},
                    "chunk": {
                        "doc_id": f"d{i}",
                        "doc_kind": "setting",
                        "chunk_index": i,
                        "heading": f"七、训诫室的背景{i}",
                        "text": f"训诫室规则说明唯一内容{i}",
                        "observable_cues": "",
                        "knowledge_status": "known",
                    },
                    "vector": np.asarray([1.0, 0.0, 0.0], dtype=np.float32),
                }
            )
        idx._acquire_cache = lambda: (0, 1, entries, {})

        result = asyncio.run(idx.search("训诫室", top_k=6))
        self.assertEqual(result.status, "ok")
        self.assertEqual(len(result.items), 6)
        self.assertTrue(any(it.doc_kind == "event_pool" for it in result.items))
        self.assertIn("训诫室事件正文", [it.text for it in result.items if it.doc_kind == "event_pool"])

    def test_search_reserves_diary_slot_when_relevant(self):
        import numpy as np
        index_mod = importlib.import_module("mem_v113_pkg.core.setting_index")

        class FakeSettings:
            def get(self, key, default=None):
                return {
                    "setting_retrieval_enabled": True,
                    "setting_top_k": 6,
                    "setting_min_score": 0.42,
                }.get(key, default)

        class FakeEmbedder:
            async def embed(self, texts, use_cache=True):
                return [[1.0, 0.0, 0.0] for _ in texts]

        idx = object.__new__(index_mod.SettingIndex)
        idx.settings = FakeSettings()
        idx.embedder = FakeEmbedder()
        idx.version = 0
        idx.invalidate = lambda: None
        idx._db_generation = lambda: 1

        entries = []
        for i in range(6):
            entries.append(
                {
                    "doc": {"id": f"d{i}", "kind": "setting", "title": "普通设定"},
                    "chunk": {
                        "doc_id": f"d{i}",
                        "doc_kind": "setting",
                        "chunk_index": i,
                        "heading": f"设定{i}",
                        "text": f"普通设定正文唯一内容{i}",
                        "observable_cues": "",
                        "knowledge_status": "known",
                    },
                    "vector": np.asarray([0.95, 0.3122, 0.0], dtype=np.float32),
                }
            )
        entries.append(
            {
                "doc": {"id": "diary_s1", "kind": "diary", "title": "苏知晚｜日记"},
                "chunk": {
                    "doc_id": "diary_s1",
                    "doc_kind": "diary",
                    "chunk_index": 0,
                    "heading": "日记",
                    "text": "今天她顶嘴了，我嘴上没让，心里却记住了。",
                    "observable_cues": "",
                    "knowledge_status": "known",
                },
                "vector": np.asarray([0.62, 0.7846, 0.0], dtype=np.float32),
            }
        )
        idx._acquire_cache = lambda: (0, 1, entries, {})

        result = asyncio.run(idx.search("今天她怎么样", top_k=6))
        self.assertEqual(result.status, "ok")
        self.assertEqual(len(result.items), 6)
        self.assertTrue(any(it.doc_kind == "diary" for it in result.items))


if __name__ == "__main__":
    unittest.main()
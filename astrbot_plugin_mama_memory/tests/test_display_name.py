"""显示名称调整测试：插件面向用户显示的名称为「妈妈专属记忆」。

约束：
- 内部插件标识 astrbot_plugin_mama_memory、Python 包名、目录名、
  数据库名称、数据目录、配置键、API 路由全部保持不变；
- 仅显示名称（display_name、页面标题、README 标题等用户可见位置）调整；
- 避免新旧显示名称混用。
"""

from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

import yaml

from astrbot_plugin_mama_memory.core import page_api as page_api_module
from astrbot_plugin_mama_memory.core.constants import (
    PLUGIN_DISPLAY_NAME,
    PLUGIN_NAME,
    PLUGIN_VERSION,
)
from astrbot_plugin_mama_memory import __version__

ROOT = Path(__file__).resolve().parents[1]
NEW_DISPLAY_NAME = "妈妈专属记忆"
OLD_DISPLAY_NAME = "苏知晚专属记忆"
INTERNAL_ID = "astrbot_plugin_mama_memory"


class DisplayNameTest(unittest.TestCase):
    def test_metadata_display_name_updated_and_internal_id_unchanged(self):
        metadata = yaml.safe_load((ROOT / "metadata.yaml").read_text(encoding="utf-8"))
        self.assertEqual(metadata["display_name"], NEW_DISPLAY_NAME)
        self.assertEqual(metadata["name"], INTERNAL_ID)
        self.assertEqual(str(metadata["version"]), PLUGIN_VERSION)
        # v0.3.8：版本号断言随发布版本同步升级（断言强度不变，仍为精确相等）。
        self.assertEqual(PLUGIN_VERSION, "1.3.0")

    def test_constants_and_package_version_consistent(self):
        self.assertEqual(PLUGIN_NAME, INTERNAL_ID)
        self.assertEqual(PLUGIN_DISPLAY_NAME, NEW_DISPLAY_NAME)
        self.assertEqual(__version__, "1.3.0")
        self.assertEqual(PLUGIN_VERSION, __version__)

    def test_i18n_display_name_updated(self):
        data = json.loads(
            (ROOT / ".astrbot-plugin" / "i18n" / "zh-CN.json").read_text(encoding="utf-8")
        )
        self.assertEqual(data["metadata"]["display_name"], NEW_DISPLAY_NAME)
        self.assertNotIn(OLD_DISPLAY_NAME, json.dumps(data, ensure_ascii=False))

    def test_management_page_title_updated(self):
        html = (ROOT / "pages" / "memory" / "index.html").read_text(encoding="utf-8")
        self.assertIn(f"<title>{NEW_DISPLAY_NAME}", html)
        self.assertNotIn(OLD_DISPLAY_NAME, html)
        # 管理页面加载的 API 前缀（page/）不变。
        js = (ROOT / "pages" / "memory" / "app.js").read_text(encoding="utf-8")
        self.assertIn('const API_PREFIX = "page/";', js)

    def test_readme_title_updated_without_old_name_mixing(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertTrue(readme.startswith(f"# {NEW_DISPLAY_NAME}（{INTERNAL_ID}）"))
        self.assertNotIn(OLD_DISPLAY_NAME, readme)
        self.assertIn(INTERNAL_ID, readme)

    def test_no_old_display_name_in_user_visible_metadata_files(self):
        for relative in ("metadata.yaml", ".astrbot-plugin/i18n/zh-CN.json"):
            text = (ROOT / relative).read_text(encoding="utf-8")
            self.assertNotIn(OLD_DISPLAY_NAME, text, relative)

    def test_api_routes_still_use_internal_plugin_name(self):
        # 路由前缀 = f"/{PLUGIN_NAME}/page"，内部标识不变。
        self.assertEqual(page_api_module.PREFIX, f"/{INTERNAL_ID}/page")
        self.assertIn("astrbot_plugin_mama_memory", page_api_module.PREFIX)


if __name__ == "__main__":
    unittest.main()

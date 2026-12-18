"""v0.3.8 前端静态契约测试：文档操作区的「更新导入」入口。

真实交互在浏览器中验证（见 TEST_REPORT.md），本文件锁定可回归的源码契约：
- 按钮、文件选择器、预览面板存在，且只接受 TXT；
- 复用既有 TXT 解码与大小限制，不引入第二套读取逻辑；
- 走 `persona/update_import`，不调用 `persona/import`（绝不新建重复文档）；
- 失败路径使用页内弹窗，不使用原生 alert/confirm。
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_JS = (ROOT / "pages" / "memory" / "app.js").read_text(encoding="utf-8")
INDEX_HTML = (ROOT / "pages" / "memory" / "index.html").read_text(encoding="utf-8")


def _strip_comments(js: str) -> str:
    js = re.sub(r"/\*.*?\*/", "", js, flags=re.S)
    return re.sub(r"(?m)^\s*//.*$", "", js)


CODE = _strip_comments(APP_JS)


class UpdateImportEntryTest(unittest.TestCase):
    def test_button_and_file_input_present(self):
        self.assertIn('id="btn-doc-update-import"', INDEX_HTML)
        self.assertIn(">更新导入</button>", INDEX_HTML)
        self.assertIn('id="doc-update-file"', INDEX_HTML)
        self.assertIn('accept=".txt,text/plain"', INDEX_HTML)
        self.assertIn('id="doc-update-preview"', INDEX_HTML)

    def test_entry_lives_in_document_action_area(self):
        block = INDEX_HTML.split('id="doc-meta"', 1)[1].split(
            'id="version-box"', 1
        )[0]
        self.assertIn('id="btn-doc-update-import"', block)

    def test_reuses_txt_decode_and_limits(self):
        self.assertIn("decodeTxtBuffer(await file.arrayBuffer())", CODE)
        self.assertIn("MAX_TXT_BYTES", CODE)
        self.assertIn("function stageUpdateFile(", CODE)
        self.assertIn("function confirmUpdateImport(", CODE)

    def test_posts_update_import_not_import(self):
        block = CODE.split("async function confirmUpdateImport", 1)[1].split(
            "function fillSelects(", 1
        )[0]
        self.assertIn('api("persona/update_import"', block)
        self.assertNotIn('api("persona/import"', block)
        self.assertIn("id: doc.id", block)

    def test_failure_path_is_explicit_and_keeps_old_content(self):
        block = CODE.split("async function confirmUpdateImport", 1)[1].split(
            "function fillSelects(", 1
        )[0]
        self.assertIn('title: "更新失败"', block)
        # 失败直接 return，不做 loadPersona/selectDoc（页面继续显示旧正文）。
        fail_branch = block.split("catch (err)", 1)[1].split("const update", 1)[0]
        self.assertIn("return;", fail_branch)
        self.assertNotIn("loadPersona()", fail_branch)

    def test_switching_document_clears_staged_update(self):
        block = CODE.split("async function selectDoc", 1)[1].split(
            "function renderDocIndexPanel", 1
        )[0]
        self.assertIn("clearStagedUpdate()", block)

    def test_no_native_modal_in_update_flow(self):
        block = CODE.split("function clearStagedUpdate", 1)[1].split(
            "function fillSelects(", 1
        )[0]
        for name in ("confirm", "alert", "prompt"):
            self.assertIsNone(
                re.search(rf"(?<![\w.]){name}\s*\(", block),
                f"更新导入流程不得使用原生 {name}()",
            )
        self.assertIn("await confirmDialog(", block)
        self.assertIn("await alertDialog(", block)


if __name__ == "__main__":
    unittest.main()

"""v0.3.2 前端静态契约测试。

真实交互在浏览器中完成（见 `tests/browser/browser_test.js` 与测试报告），
本文件只锁定“不再使用原生 confirm/alert/prompt”这一可回归的源码契约，
防止后续修改把 sandbox 报错带回来。
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_JS = (ROOT / "pages" / "memory" / "app.js").read_text(encoding="utf-8")
INDEX_HTML = (ROOT / "pages" / "memory" / "index.html").read_text(encoding="utf-8")
STYLE_CSS = (ROOT / "pages" / "memory" / "style.css").read_text(encoding="utf-8")


def _strip_comments(js: str) -> str:
    """去掉 // 行注释与 /* */ 块注释，避免注释里的示例文本误判。"""
    js = re.sub(r"/\*.*?\*/", "", js, flags=re.S)
    return re.sub(r"(?m)^\s*//.*$", "", js)


CODE = _strip_comments(APP_JS)


class NoNativeModalTest(unittest.TestCase):
    def test_no_native_confirm_alert_prompt_calls(self):
        for name in ("confirm", "alert", "prompt"):
            pattern = re.compile(rf"(?<![\w.]){name}\s*\(")
            hits = pattern.findall(CODE)
            self.assertFalse(
                hits,
                f"app.js 仍存在原生 {name}() 调用；在 sandbox iframe 中会被浏览器忽略",
            )

    def test_page_dialogs_defined(self):
        for fn in ("confirmDialog", "alertDialog", "promptDialog", "openDialog", "closeDialog"):
            self.assertIn(f"function {fn}(", CODE, f"缺少页内弹窗函数 {fn}")

    def test_dialog_uses_text_content_not_inner_html(self):
        # 弹窗正文必须用 textContent 渲染，防止后端文本注入。
        block = CODE.split("function openDialog", 1)[1].split("function confirmDialog", 1)[0]
        self.assertIn("textContent = message", block)

    def test_all_confirm_sites_are_awaited(self):
        # 每个 confirmDialog 调用都必须 await（否则会拿到 Promise 恒真）。
        calls = re.findall(r"confirmDialog\(", CODE)
        awaited = re.findall(r"await confirmDialog\(", CODE)
        # 函数定义本身算一次非调用。
        self.assertEqual(len(calls) - 1, len(awaited), calls)

    def test_modal_styles_present(self):
        for selector in (".modal-mask", ".modal-panel", ".modal-body", "body.modal-open"):
            self.assertIn(selector, STYLE_CSS)


class TxtUploadContractTest(unittest.TestCase):
    def test_upload_entry_present(self):
        self.assertIn('id="btn-import-file"', INDEX_HTML)
        self.assertIn('id="import-file"', INDEX_HTML)
        self.assertIn('accept=".txt,text/plain"', INDEX_HTML)
        self.assertIn('id="import-file-preview"', INDEX_HTML)

    def test_manual_paste_still_available(self):
        self.assertIn('id="import-content"', INDEX_HTML)
        self.assertIn('id="btn-import-submit"', INDEX_HTML)

    def test_limits_and_encoding_handled(self):
        self.assertIn("MAX_TXT_BYTES", CODE)
        self.assertIn("MAX_IMPORT_CHARS", CODE)
        self.assertIn("utf-8", CODE)
        self.assertIn("gb18030", CODE)
        # BOM 必须显式剥离。
        self.assertIn("0xef", CODE)

    def test_sandbox_not_relaxed(self):
        # 前端不得通过 postMessage / 属性修改放宽 iframe sandbox。
        self.assertNotIn("allow-modals", CODE)
        self.assertNotIn('setAttribute("sandbox"', CODE)


if __name__ == "__main__":
    unittest.main()

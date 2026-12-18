import json
import os
import tempfile
import unittest

from core.caller_boundary import CallerBoundary
from core.constants import PLUGIN_VERSION
from core.db import Database
from core.identity import ROLE_PROD_OWNER, resolve_principal
from core.script_store import ScriptError, ScriptStore


class TestV100(unittest.TestCase):
    def test_version_is_100(self):
        self.assertEqual(PLUGIN_VERSION, "1.3.0")

    def test_single_active_script_and_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(os.path.join(tmp, "memory.db"))
            try:
                store = ScriptStore(db)
                store.create_script("s1", title="剧本一", persona_source="人设1", story_source="剧情1")
                store.create_script("s2", title="剧本二", persona_source="人设2", story_source="剧情2")
                p1 = store.publish_script("s1")
                self.assertEqual(p1["status"], "published")
                p2 = store.publish_script("s2")
                self.assertEqual(p2["status"], "published")
                self.assertEqual(store.get_script("s1")["status"], "disabled")

                res = store.delete_script("s1")
                self.assertTrue(res["deleted"])
                self.assertIsNone(store.get_script("s1"))
                with self.assertRaises(ScriptError):
                    store.delete_script("s1")
            finally:
                db.close()

    def test_single_user_identity_and_caller_boundary_relaxed(self):
        cb = CallerBoundary()
        handle = cb.issue("any_local_plugin.client")
        self.assertIsNotNone(handle)
        self.assertIsNotNone(cb.validate(handle))

        principal = resolve_principal(
            "dafeiyu:FriendMessage:1035014622",
            prod_platform_ids="",
            test_platform_ids="",
            persona_owner_ids="",
            require_active_event=False,
        )
        self.assertEqual(principal.role, ROLE_PROD_OWNER)

    def test_frontend_merged_and_delete_button_present(self):
        with open("pages/memory/index.html", encoding="utf-8") as f:
            html = f.read()
        self.assertNotIn('data-page="scripts"', html)
        self.assertIn('id="btn-script-delete"', html)
        self.assertIn('id="script-list"', html)

        with open("pages/memory/app.js", encoding="utf-8") as f:
            js = f.read()
        self.assertIn("scripts/delete", js)
        self.assertNotIn("无法后台写入", js)

        with open("_conf_schema.json", encoding="utf-8") as f:
            schema = json.load(f)
        self.assertNotIn("test_platform_ids", schema)
        self.assertNotIn("service_client_modules", schema)


if __name__ == "__main__":
    unittest.main()

    def test_page_api_scripts_delete_signature(self):
        import inspect
        from core.page_api import PageAPI
        sig = inspect.signature(PageAPI.scripts_delete)
        self.assertEqual(list(sig.parameters.keys()), ["self"])

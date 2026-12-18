"""v1.2.5 专项回归：_pending_event_checks 残留清理。"""

from __future__ import annotations

import unittest

from astrbot_plugin_mama_memory.main import SuzhiwanMemoryPlugin


class PendingEventPruneTest(unittest.TestCase):
    def _plugin(self):
        plugin = object.__new__(SuzhiwanMemoryPlugin)
        plugin._pending_event_checks = {}
        return plugin

    def test_same_umo_old_request_replaced(self):
        plugin = self._plugin()
        plugin._pending_event_checks["umoA:old"] = [{"heading": "07｜家长会"}]
        plugin._pending_event_checks["umoB:keep"] = [{"heading": "08｜x"}]
        plugin._prune_pending_event_checks("umoA", keep_key="umoA:new")
        self.assertEqual(list(plugin._pending_event_checks), ["umoB:keep"])

    def test_prefix_umo_is_not_mistaken_for_same_umo(self):
        plugin = self._plugin()
        plugin._pending_event_checks["a:12:new"] = [{"heading": "x"}]
        plugin._prune_pending_event_checks("a:1", keep_key="a:1:other")
        self.assertIn("a:12:new", plugin._pending_event_checks)

    def test_overflow_drops_oldest_entries(self):
        plugin = self._plugin()
        for i in range(plugin._PENDING_EVENT_CHECKS_MAX + 5):
            plugin._pending_event_checks[f"umo{i % 3}:msg{i}"] = [{"i": i}]
        plugin._prune_pending_event_checks("umoX", keep_key="umoX:cur")
        self.assertLessEqual(
            len(plugin._pending_event_checks), plugin._PENDING_EVENT_CHECKS_MAX
        )
        self.assertNotIn("umo0:msg0", plugin._pending_event_checks)


if __name__ == "__main__":
    unittest.main()
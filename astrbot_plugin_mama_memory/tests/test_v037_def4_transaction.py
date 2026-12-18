"""v0.3.7 DEF-4 专项测试：备份恢复后代际更新必须已提交、连接不留残事务。

缺陷（v0.3.6）：`BackupManager.restore()` 在数据库锁与写事务之外直接调用
`bump_setting_cache_generation()`。Windows/Python sqlite3 下这会在连接上开一个
**隐式事务且不提交**，随后任何 `Database.transaction()`（BEGIN IMMEDIATE）都会
`OperationalError: cannot start a transaction within a transaction`，
并可能一直持有 RESERVED 写锁，直到某个无关写入「顺手」把它提交掉。

方法学：
- 真实 ZIP 备份 + 真实文件替换 + 真实 sqlite3 连接，不 mock 数据库；
- 恢复后**立即**执行 grant → revoke → set_event_status 等事务型写操作，
  断言全部成功、审计正确；
- 事务残留用 `conn.in_transaction` 与 `Database._tx_depth` 检查；
- RESERVED 锁用**独立连接** `BEGIN IMMEDIATE` 探针检查；
- 另起独立子进程验证跨进程可写、代际可见。
"""

from __future__ import annotations

import unittest

from _v037_common import CONTENT, NORMAL, NORMAL_QUERY, SECRET, SECRET_QUERY, V037Base


class Def4TransactionHealth(V037Base):
    PREFIX = "szw_v037_def4_"

    def assert_connection_clean(self, where: str) -> None:
        self.assertFalse(
            self.residual_transaction(), f"{where}：连接仍停在未提交事务里"
        )
        self.assertEqual(self.tx_depth(), 0, f"{where}：事务深度未归零")

    async def prepare(self, title: str) -> tuple[dict, dict, dict, str]:
        """建立「备份时秘密 gated → 备份后误授权 known」的前置状态。"""
        doc = await self.import_indexed(title, CONTENT)
        secret_chunk = self.chunk_of(doc["id"], SECRET)
        normal_chunk = self.chunk_of(doc["id"], NORMAL)
        self.assertTrue(
            self.grant(doc["id"], normal_chunk["chunk_index"], "known", "备份前正常授权")
        )
        name = self.make_backup("def4")
        self.assertTrue(
            self.grant(doc["id"], secret_chunk["chunk_index"], "known", "恢复前误授权")
        )
        return doc, secret_chunk, normal_chunk, name

    async def test_page_api_restore_then_transactional_writes(self):
        doc, secret_chunk, normal_chunk, name = await self.prepare("DEF-4｜页面恢复档案")
        secret_idx = int(secret_chunk["chunk_index"])
        normal_idx = int(normal_chunk["chunk_index"])

        response = await self.call_api(self.plugin.page_api.backup_restore, {"name": name})
        self.assertEqual(response["status"], "ok", f"恢复失败：{response}")
        self.assertTrue(response["data"]["cache_invalidated"])
        self.assert_connection_clean("PageAPI 恢复后")

        # ---------- 恢复后立刻：grant → revoke → set_event_status ----------
        self.assertTrue(
            self.grant(doc["id"], secret_idx, "known", "恢复后再授权"),
            "恢复后第一次授权必须成功（不得报 transaction within transaction）",
        )
        self.assert_connection_clean("恢复后 grant 之后")
        self.assertTrue(self.grant(doc["id"], secret_idx, "gated", "恢复后收回"))
        self.assert_connection_clean("恢复后 revoke 之后")
        self.assertTrue(
            self.db.set_event_status(doc["id"], normal_idx, "conditions_met"),
            "恢复后事件状态写入必须成功",
        )
        self.assert_connection_clean("恢复后 set_event_status 之后")

        # 状态与审计必须真实提交到磁盘（独立只读连接）
        self.assertEqual(self.effective(doc["id"], secret_idx), "gated")
        self.assertEqual(
            self.disk_event_status(doc["id"], normal_idx), "conditions_met"
        )
        audit = self.disk_audit(doc["id"])
        evidences = [a["evidence"] for a in audit]
        self.assertIn("备份前正常授权", evidences, "备份内的审计记录丢失")
        self.assertNotIn("恢复前误授权", evidences, "恢复后的临时授权审计必须被回滚")
        self.assertIn("恢复后再授权", evidences)
        self.assertIn("恢复后收回", evidences)
        pair = [
            a
            for a in audit
            if a["evidence"] in ("恢复后再授权", "恢复后收回")
        ]
        self.assertEqual(
            [a["to_status"] for a in pair],
            ["known", "gated"],
            f"授权/撤权审计顺序不对：{pair}",
        )
        self.assertEqual(
            pair[1]["from_status"], "known", f"撤权审计的 from_status 必须取提交后状态：{pair}"
        )

        # 独立连接：能读、能立刻拿 RESERVED 写锁（无遗留锁）
        probe = self.probe_other_connection()
        self.assertTrue(probe["read_ok"])
        self.assertTrue(
            probe["write_lock_ok"], f"恢复后仍有残留写锁：{probe.get('write_lock_error')}"
        )
        self.assertEqual(probe["generation"], self.disk_generation())

        # 独立子进程：恢复后别的进程也能写
        child = self.run_child("probe", doc["id"], secret_idx)
        self.assertTrue(child["write_lock_ok"], f"跨进程写锁探针失败：{child}")
        self.assertEqual(child["generation_before"], child["generation_after"])

        # 恢复后检索链路正常：秘密不返回、正常 known 仍可注入
        result = await self.index.search(SECRET_QUERY)
        self.assertIn(result.status, ("ok", "degraded"))
        self.assertFalse(
            [
                i
                for i in result.items
                if i.doc_id == doc["id"] and SECRET in i.text and i.knowledge == "known"
            ],
            "恢复后的检索不得返回恢复前的 known 快照",
        )
        self.assertIn(NORMAL, await self.inject("周末在厨房烤饼干", "def4-after"))
        self.assert_connection_clean("恢复后检索之后")

    async def test_backup_manager_direct_restore_transaction_health(self):
        doc, secret_chunk, normal_chunk, name = await self.prepare("DEF-4｜直调恢复档案")
        secret_idx = int(secret_chunk["chunk_index"])
        normal_idx = int(normal_chunk["chunk_index"])

        # 直接调用底层恢复接口（不经 PageAPI）
        result = self.plugin.backup.restore(name, keep=10)
        self.assertEqual(result["restored"], name)
        self.assertTrue(result["cache_invalidated"])
        self.assert_connection_clean("BackupManager 直调恢复后")
        # 代际必须在恢复当时就已真正提交（全新只读连接可见）
        self.assertEqual(self.disk_generation(), result["setting_cache_generation"])

        # 恢复后立刻连续事务型写：任何一次失败都说明存在隐式事务残留
        self.assertTrue(self.grant(doc["id"], secret_idx, "known", "直调后授权"))
        self.assertTrue(self.grant(doc["id"], secret_idx, "gated", "直调后收回"))
        self.assertTrue(self.db.set_event_status(doc["id"], normal_idx, "conditions_met"))
        self.assert_connection_clean("直调恢复后的连续写入之后")

        # 显式走一次事务上下文，确认 BEGIN IMMEDIATE 可用（这些写操作各自 +1）
        with self.db.transaction():
            self.assertGreaterEqual(
                self.db.get_setting_cache_generation(), result["setting_cache_generation"]
            )

        self.assertEqual(self.effective(doc["id"], secret_idx), "gated")
        self.assertEqual(self.disk_generation(), self.db.get_setting_cache_generation())

        probe = self.probe_other_connection()
        self.assertTrue(probe["read_ok"])
        self.assertTrue(probe["write_lock_ok"], f"直调恢复后仍有残留写锁：{probe}")

        # 另一进程真实写入（含审计），失败即说明锁未释放
        child = self.run_child("write", doc["id"], secret_idx)
        self.assertTrue(child.get("changed"), f"子进程写入失败：{child}")
        self.assertGreater(child["generation_after"], result["setting_cache_generation"])
        audit = self.disk_audit(doc["id"])
        self.assertTrue(any(a["evidence"] == "DEF-4 子进程恢复后写入" for a in audit))
        self.assertEqual(self.effective(doc["id"], secret_idx), "gated")

    async def test_repeated_restores_keep_connection_clean(self):
        doc, secret_chunk, _normal_chunk, name = await self.prepare("DEF-4｜连续恢复档案")
        secret_idx = int(secret_chunk["chunk_index"])

        generations = []
        for round_no in range(2):
            result = self.plugin.backup.restore(name, keep=10)
            self.assert_connection_clean(f"第 {round_no + 1} 次恢复后")
            generations.append(int(result["setting_cache_generation"]))
            self.assertEqual(self.disk_generation(), result["setting_cache_generation"])
            self.assertTrue(
                self.grant(doc["id"], secret_idx, "known", f"第 {round_no + 1} 次恢复后授权")
            )
            self.assertTrue(
                self.grant(doc["id"], secret_idx, "gated", f"第 {round_no + 1} 次恢复后收回")
            )
            self.assert_connection_clean(f"第 {round_no + 1} 次恢复 + 写操作后")

        self.assertGreater(
            generations[1], generations[0], "连续恢复的代际必须严格递增"
        )
        self.assertEqual(self.effective(doc["id"], secret_idx), "gated")

    async def test_generation_commit_visible_to_other_process(self):
        doc, secret_chunk, _normal_chunk, name = await self.prepare("DEF-4｜跨进程可见性档案")
        secret_idx = int(secret_chunk["chunk_index"])
        result = self.plugin.backup.restore(name, keep=10)

        probe = self.probe_other_connection()
        self.assertEqual(probe["generation"], result["setting_cache_generation"])
        child = self.run_child("probe", doc["id"], secret_idx)
        self.assertEqual(
            child["generation_before"],
            result["setting_cache_generation"],
            "其他进程必须能看到恢复后提交的代际",
        )
        self.assertFalse(child["in_transaction_on_open"], "子进程打开库时不应处于事务中")


if __name__ == "__main__":
    unittest.main()

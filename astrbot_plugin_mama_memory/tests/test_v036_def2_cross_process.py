"""v0.3.6 DEF-2 专项测试：跨进程缓存失效。

方法学：
- **两个独立 Python 进程**：父进程（本测试进程）持有插件与检索缓存；
  子进程由 `subprocess` 启动 `_v036_child_worker.py`，用**独立 SQLite 连接**
  直连同一个临时 memory.db，真实提交/真实回滚权限变更；
- 父进程**不重启、不手动 invalidate()**，只做一次普通检索，验证其能否通过
  持久化代际发现其他进程的提交；
- 断言对象：真实 `search()` 结果、真实 `Injector.build()` 生成的 System Prompt、
  全新连接的磁盘状态与审计记录。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

from _v036_common import (  # noqa: E402
    CONTENT,
    NORMAL,
    NORMAL_QUERY,
    SECRET,
    SECRET_QUERY,
    V036Base,
)

WORKER = Path(__file__).resolve().parent / "_v036_child_worker.py"


class CrossProcessCacheTest(V036Base):
    PREFIX = "szw_v036_def2_"

    def run_child(self, doc_id: str, chunk_index: int, mode: str) -> dict:
        """启动真正的独立子进程，解析其单行 JSON 结果。"""
        env = dict(os.environ)
        env.pop("SUZHIWAN_DATA_DIR", None)  # 子进程只按显式路径打开数据库
        proc = subprocess.run(
            [
                sys.executable,
                str(WORKER),
                str(self.data_dir),
                doc_id,
                str(int(chunk_index)),
                mode,
            ],
            capture_output=True,
            text=True,
            timeout=120,
            env=env,
            cwd=str(Path(__file__).resolve().parents[1]),
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"子进程失败：mode={mode}\nstdout={proc.stdout}\nstderr={proc.stderr}",
        )
        line = next(
            (ln for ln in proc.stdout.splitlines() if ln.startswith("CHILD_RESULT ")),
            None,
        )
        self.assertIsNotNone(line, f"子进程未输出结果：{proc.stdout!r}")
        return json.loads(line[len("CHILD_RESULT ") :])

    async def _prepare_known_cache(self) -> tuple[dict, dict, dict]:
        doc = await self.import_indexed("DEF-2｜跨进程档案", CONTENT)
        secret_chunk = self.chunk_of(doc["id"], SECRET)
        normal_chunk = self.chunk_of(doc["id"], NORMAL)
        # 导入档案默认 gated：显式授权两个片段为 known（真实产品路径 + 审计）。
        self.assertTrue(
            self.grant(doc["id"], secret_chunk["chunk_index"], "known", "DEF-2 授权秘密")
        )
        self.assertTrue(
            self.grant(doc["id"], normal_chunk["chunk_index"], "known", "DEF-2 授权普通")
        )
        # 真实检索：构建并验证 known 缓存（秘密此刻可注入）。
        result = await self.index.search(SECRET_QUERY)
        self.assertIn(result.status, ("ok", "degraded"))
        self.assertTrue(
            [i for i in result.items if SECRET in i.text and i.knowledge == "known"],
            "前置条件：授权后秘密片段必须已进入缓存",
        )
        self.assertIn(SECRET, await self.inject(SECRET_QUERY, "def2-pre"))
        return doc, secret_chunk, normal_chunk

    async def test_cross_process_revoke_is_observed_without_restart(self):
        doc, secret_chunk, normal_chunk = await self._prepare_known_cache()
        generation_before = self.db.get_setting_cache_generation()
        self.assertEqual(generation_before, self.disk_generation())
        self.assertEqual(self.index._cache_generation, generation_before)

        # ---- 独立进程：真实连接、真实事务、收回授权并提交 ----
        child = self.run_child(doc["id"], secret_chunk["chunk_index"], "revoke")
        self.assertTrue(child["changed"], f"子进程未更新到片段：{child}")
        self.assertEqual(child["chunk_status"], "gated")
        self.assertEqual(child["generation_before"], generation_before)
        self.assertEqual(
            child["generation_after"],
            generation_before + 1,
            "权限写必须同事务推进持久化代际",
        )

        # ---- 父进程：不重启、不 invalidate，直接再检索 ----
        result = await self.index.search(SECRET_QUERY)
        leaked = [i for i in result.items if SECRET in i.text and i.knowledge == "known"]
        self.assertFalse(leaked, "跨进程收回后，父进程不得再返回 known 快照")
        self.assertNotEqual(result.status, "unavailable", "代际变化应触发重建而非中止")
        prompt = await self.inject(SECRET_QUERY, "def2-post")
        self.assertNotIn(SECRET, prompt, "System Prompt 不得包含已撤销的秘密")

        # 父进程确实「看见」了子进程的代际
        self.assertEqual(self.index._cache_generation, child["generation_after"])
        self.assertEqual(self.index._cache_version, self.index.version)

        # 正常授权内容仍然可检索、可注入
        normal = await self.index.search(NORMAL_QUERY)
        self.assertTrue(
            [
                i
                for i in normal.items
                if i.doc_id == doc["id"] and NORMAL in i.text and i.knowledge == "known"
            ],
            "未被收回的 known 片段必须仍可检索（不得因跨进程失效而无差别清空）",
        )
        self.assertIn(NORMAL, await self.inject(NORMAL_QUERY, "def2-post-normal"))

        # 审计完整：known → gated 的事件来自子进程提交
        audit = self.disk_audit(doc["id"])
        self.assertTrue(
            any(
                a["from_status"] == "known"
                and a["to_status"] == "gated"
                and "子进程" in (a["evidence"] or "")
                for a in audit
            ),
            f"审计记录缺失：{audit}",
        )
        # 磁盘最终状态
        self.assertEqual(
            self.disk_chunk(doc["id"], secret_chunk["chunk_index"])["knowledge_status"],
            "gated",
        )
        self.assertEqual(
            self.disk_chunk(doc["id"], normal_chunk["chunk_index"])["knowledge_status"],
            "known",
        )

    async def test_cross_process_rollback_leaves_no_wrong_state(self):
        doc, secret_chunk, _normal_chunk = await self._prepare_known_cache()
        generation_before = self.disk_generation()
        audit_before = self.disk_audit(doc["id"])

        child = self.run_child(doc["id"], secret_chunk["chunk_index"], "rollback")
        self.assertIn("rollback_reason", child)
        # 事务回滚：权限、审计、代际都不得变化
        self.assertEqual(child["chunk_status"], "known")
        self.assertEqual(child["generation_after"], generation_before)
        self.assertEqual(child["audit_count"], len(audit_before))
        self.assertEqual(self.disk_generation(), generation_before)
        self.assertEqual(
            self.disk_chunk(doc["id"], secret_chunk["chunk_index"])["knowledge_status"],
            "known",
        )
        # 父进程缓存未被误判失效：秘密仍是合法 known，可正常注入
        result = await self.index.search(SECRET_QUERY)
        self.assertTrue(
            [i for i in result.items if SECRET in i.text and i.knowledge == "known"]
        )
        self.assertIn(SECRET, await self.inject(SECRET_QUERY, "def2-rb"))

    async def test_generation_read_failure_is_fail_closed(self):
        """代际读取失败时绝不继续使用无法确认有效性的旧缓存。"""
        doc, _secret_chunk, _normal_chunk = await self._prepare_known_cache()
        original = self.db.get_setting_cache_generation

        def broken() -> int:
            raise RuntimeError("注入失败：代际不可读")

        self.db.get_setting_cache_generation = broken
        try:
            result = await self.index.search(SECRET_QUERY)
            # 故障持续期间的注入同样不得使用无法确认有效性的旧缓存
            prompt = await self.inject(SECRET_QUERY, "def2-broken")
        finally:
            self.db.get_setting_cache_generation = original
        self.assertEqual(result.status, "unavailable")
        self.assertIn("stale_cache_build", result.reason)
        self.assertEqual(result.items, [])
        self.assertNotIn(SECRET, prompt, "代际不可读时不得凭旧缓存注入秘密")

        # 恢复可读后，正常检索立即恢复（fail-closed 不粘滞）
        again = await self.index.search(SECRET_QUERY)
        self.assertIn(again.status, ("ok", "degraded"))
        self.assertTrue([i for i in again.items if i.doc_id == doc["id"]])


if __name__ == "__main__":
    unittest.main()

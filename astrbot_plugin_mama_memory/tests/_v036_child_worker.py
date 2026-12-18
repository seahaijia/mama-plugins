"""v0.3.6 DEF-2 专项测试用**独立子进程**工作脚本。

用途：模拟「另一个进程」直连同一个测试数据库，真实提交（或真实回滚）
一次权限变更，用于验证跨进程缓存代际是否被正确感知。

约束：
- 不导入插件对象、不复用父进程连接，只使用 `core.db.Database` 打开同一个
  memory.db 文件（真正的独立进程 + 独立 SQLite 连接）；
- 不修改正式运行数据：数据库路径由父进程以临时目录传入；
- 结果以单行 `CHILD_RESULT {json}` 输出到 stdout，供父进程断言。

用法：
    python _v036_child_worker.py <data_dir> <doc_id> <chunk_index> <mode>

mode：
    revoke   —— known → gated，权限写与审计同事务提交
    rollback —— 同样的写入后主动抛错，验证事务整体回滚（不得留下任何状态）
    noop     —— 只读，打印代际，用于交叉核对
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))
ASTRBOT_ROOT = Path(os.environ.get("ASTRBOT_ROOT") or (Path(__file__).resolve().parents[2] / "astrbot"))
sys.path.insert(0, str(ASTRBOT_ROOT))

from astrbot_plugin_mama_memory.core.db import Database  # noqa: E402


def main() -> int:
    data_dir = Path(sys.argv[1])
    doc_id = sys.argv[2]
    chunk_index = int(sys.argv[3])
    mode = sys.argv[4]

    db = Database(data_dir / "memory.db")
    out: dict[str, object] = {"mode": mode, "pid": os.getpid()}
    try:
        out["generation_before"] = db.get_setting_cache_generation()
        if mode == "revoke":
            with db.transaction():
                changed = db.update_setting_chunk_knowledge(
                    doc_id, chunk_index, knowledge_status="gated"
                )
                db.add_setting_knowledge_event(
                    doc_id,
                    chunk_index=chunk_index,
                    from_status="known",
                    to_status="gated",
                    evidence="DEF-2 子进程收回授权",
                    actor="user",
                )
            out["changed"] = changed
        elif mode == "rollback":
            try:
                with db.transaction():
                    db.update_setting_chunk_knowledge(
                        doc_id, chunk_index, knowledge_status="gated"
                    )
                    db.add_setting_knowledge_event(
                        doc_id,
                        chunk_index=chunk_index,
                        from_status="known",
                        to_status="gated",
                        evidence="DEF-2 子进程（应回滚）",
                        actor="user",
                    )
                    raise RuntimeError("注入失败：事务必须整体回滚")
            except RuntimeError as exc:
                out["rollback_reason"] = str(exc)
        elif mode == "noop":
            pass
        else:
            raise SystemExit(f"未知 mode：{mode}")

        out["generation_after"] = db.get_setting_cache_generation()
        chunk = next(
            (
                row
                for row in db.setting_chunks_for(doc_id)
                if int(row["chunk_index"]) == chunk_index
            ),
            None,
        )
        out["chunk_status"] = chunk["knowledge_status"] if chunk else None
        out["audit_count"] = len(db.list_setting_knowledge_events(doc_id, limit=500))
    finally:
        db.close()

    print("CHILD_RESULT " + json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""人格与设定文档管理：原文保存、版本、导入、注入块生成。"""

from __future__ import annotations

import hashlib
import logging
import uuid
from pathlib import Path
from typing import Any

from .constants import (
    DOC_KIND_LABELS,
    DOC_KINDS,
    FIXED_INJECT_DOC_IDS,
    HARD_RULE_DOC_ID,
    RETIRED_ANCHOR_DOC_IDS,
)
from .db import Database
from .paths import atomic_write_text, safe_filename
from .textutil import content_hash, now_iso, truncate_text

CORE_ID = "core_persona"
# 1.2.0：三份固定锚点文档（固定世界观 / 人物关系锚点 / 表达格式）已退役，
# 不再创建或固定注入；旧数据库里的同名文档仅用于排除索引。
ANCHOR_DOC_IDS: tuple[str, ...] = ()

_LOG = logging.getLogger(__name__)

# v0.4.1（E4）：超预算时每篇非硬性锚点至少保留的字符数，避免整篇被吃掉。
MIN_ANCHOR_CHARS = 120


class DocumentUpdateConflict(RuntimeError):
    """v0.3.8：更新导入期间文档被其他操作修改（内容哈希已变化）。

    两阶段更新的前提是「阶段 1 读取的旧正文」在提交时仍是最新版本；
    一旦被并发编辑/更新，本次更新整体放弃，不覆盖任何人的写入。
    """
DEFAULT_DOCS = {
    "core_persona": {
        "title": "苏知晚｜核心人格",
        "filename": "core_persona.md",
        "priority": 10,
        "asset": "persona_core.md",
    },
}


class PersonaStore:
    def __init__(self, db: Database, data_dir: Path, assets_dir: Path) -> None:
        self.db = db
        self.data_dir = Path(data_dir)
        self.assets_dir = Path(assets_dir)
        self.persona_dir = self.data_dir / "persona"
        self.persona_dir.mkdir(parents=True, exist_ok=True)

    # ---------- 初始化 ----------
    def ensure_seeded(self) -> None:
        for kind, meta in DEFAULT_DOCS.items():
            doc_id = CORE_ID if kind == "core_persona" else kind
            existing = self.db.get_document(doc_id)
            if existing:
                # 文件丢失时从数据库镜像恢复
                path = self.data_dir / existing["path"]
                if not path.exists():
                    atomic_write_text(path, existing["content"])
                continue

            asset_path = self.assets_dir / meta["asset"]
            content = ""
            if asset_path.exists():
                content = asset_path.read_text(encoding="utf-8")
            elif kind == "core_persona":
                content = (
                    "# 苏知晚核心人格\n\n"
                    "（核心人格文件为空。请在管理页面「人格设定」中导入或编辑。）\n"
                )
            if kind != "core_persona" and not content.strip():
                # 可选文档为空时不创建，避免注入空段落。
                continue

            path = self.persona_dir / meta["filename"]
            atomic_write_text(path, content)
            self.db.upsert_document(
                {
                    "id": doc_id,
                    "kind": kind,
                    "title": meta["title"],
                    "path": str(path.relative_to(self.data_dir)).replace("\\", "/"),
                    "content": content,
                    "content_hash": content_hash(content),
                    "is_active": 1,
                    "priority": meta["priority"],
                }
            )
            self.db.add_document_version(
                doc_id, content, content_hash(content), note="首次初始化"
            )
        self.enforce_builtin_index_flags()

    def enforce_builtin_index_flags(self) -> list[str]:
        """v0.4.1（E3）：把四份内置文档的索引/检索标记修正为 0（幂等）。

        只写 `index_enabled` / `retrieval_enabled` 两个标记位；
        正文、content_hash、标题、类型、优先级、启用状态一律不动。
        已经是 0/0 的文档不会产生任何写入。
        """
        changed: list[str] = []
        try:
            for doc_id in FIXED_INJECT_DOC_IDS:
                doc = self.db.get_document(doc_id)
                if not doc:
                    continue
                if int(doc.get("index_enabled", 1) or 0) == 0 and int(
                    doc.get("retrieval_enabled", 1) or 0
                ) == 0:
                    continue
                self.db.set_document_flags(
                    doc_id, index_enabled=0, retrieval_enabled=0
                )
                changed.append(doc_id)
        except Exception as exc:  # noqa: BLE001
            # 标记修正只是让库与现实一致，失败绝不能拖垮插件启动。
            _LOG.warning("[SZW] 内置文档索引标记修正失败（不影响启动）：%s", exc)
            return changed
        if changed:
            _LOG.info(
                "[SZW] 内置文档索引标记已修正为不参与索引/检索：%s", ",".join(changed)
            )
        return changed

    # ---------- 读取 ----------
    def list_documents(self, *, include_inactive: bool = True) -> list[dict[str, Any]]:
        docs = self.db.list_documents(include_inactive=include_inactive)
        for doc in docs:
            doc["kind_label"] = DOC_KIND_LABELS.get(doc["kind"], doc["kind"])
            doc["char_count"] = len(doc.get("content") or "")
        return docs

    def get_document(self, doc_id: str) -> dict[str, Any] | None:
        doc = self.db.get_document(doc_id)
        if doc:
            doc["kind_label"] = DOC_KIND_LABELS.get(doc["kind"], doc["kind"])
        return doc

    def get_active_documents(self) -> list[dict[str, Any]]:
        return [
            doc
            for doc in self.list_documents(include_inactive=False)
            if doc.get("is_active") and (doc.get("content") or "").strip()
        ]

    # ---------- 写入 ----------
    def save_document(
        self,
        doc_id: str,
        content: str,
        *,
        title: str | None = None,
        kind: str | None = None,
        actor: str = "user",
        note: str = "手动编辑",
        expected_hash: str | None = None,
        allow_builtin_write: bool = True,
    ) -> dict[str, Any]:
        existing = self.db.get_document(doc_id)
        if not existing:
            raise KeyError(f"文档不存在：{doc_id}")
        if doc_id in FIXED_INJECT_DOC_IDS and not allow_builtin_write:
            raise DocumentUpdateConflict(f"内置人设 {doc_id} 只能经提案-审批路径修改")
        if expected_hash is not None:
            current = str(existing.get("content_hash") or "")
            if str(expected_hash) != current:
                raise DocumentUpdateConflict("before_hash 与当前正文不一致")
        content = str(content or "")
        new_title = str(title if title is not None else existing["title"]).strip() or existing["title"]
        new_kind = str(kind or existing["kind"])
        if new_kind not in DOC_KINDS:
            new_kind = existing["kind"]

        self.db.add_document_version(
            doc_id,
            existing["content"],
            existing["content_hash"],
            note=note,
            actor=actor,
        )
        path = self.data_dir / existing["path"]
        atomic_write_text(path, content)
        self.db.upsert_document(
            {
                **existing,
                "title": new_title,
                "kind": new_kind,
                "content": content,
                "content_hash": content_hash(content),
            }
        )
        return self.get_document(doc_id) or existing

    def create_import(
        self,
        title: str,
        content: str,
        *,
        kind: str = "setting",
        active: bool = True,
        priority: int = 100,
        actor: str = "user",
        tenant_key: str | None = None,
    ) -> dict[str, Any]:
        content = str(content or "")
        if not content.strip():
            raise ValueError("导入内容为空")
        if len(content) > 2_000_000:
            raise ValueError("导入内容超过 2MB 限制")
        if kind not in DOC_KINDS:
            kind = "setting"
        title = str(title or "未命名设定").strip()[:120]
        digest = hashlib.sha1(content.encode("utf-8")).hexdigest()[:8]
        filename = f"{safe_filename(title, 'setting')}_{digest}.md"
        doc_id = uuid.uuid4().hex
        path = self.persona_dir / "imported" / filename
        # v0.3.2：文件写入 + 文档 + 首个版本必须在同一失败边界内；
        # 任一步失败都回滚数据库并删除刚写入的文件，绝不留下半成品文档。
        try:
            atomic_write_text(path, content)
            with self.db.transaction():
                self.db.upsert_document(
                    {
                        "id": doc_id,
                        "kind": kind,
                        "title": title,
                        "path": str(path.relative_to(self.data_dir)).replace("\\", "/"),
                        "content": content,
                        "content_hash": content_hash(content),
                        "is_active": 1 if active else 0,
                        "priority": int(priority),
                        "tenant_key": tenant_key,
                    }
                )
                self.db.add_document_version(
                    doc_id, content, content_hash(content), note="导入原文", actor=actor
                )
        except BaseException:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return self.get_document(doc_id) or {}

    # ---------- v0.3.8：更新导入（原位置原子替换） ----------
    @staticmethod
    def _is_indexable(doc: dict[str, Any], setting_index: Any | None) -> bool:
        """该文档是否参与设定索引（与 sync() 的可索引集合保持一致）。"""
        if setting_index is None:
            return False
        if str(doc.get("kind") or "") == "core_persona":
            return False
        if str(doc.get("id") or "") in ANCHOR_DOC_IDS:
            return False
        if str(doc.get("id") or "") in RETIRED_ANCHOR_DOC_IDS:
            return False
        if not int(doc.get("index_enabled", 1) or 0):
            return False
        try:
            return bool(setting_index.settings.get("setting_index_enabled", True))
        except Exception:  # noqa: BLE001
            return False

    async def update_import(
        self,
        doc_id: str,
        content: str,
        *,
        setting_index: Any | None = None,
        note: str = "管理页面「更新导入」",
    ) -> dict[str, Any]:
        """用新 TXT 正文替换原文档内容，保持 ID / 标题 / 路径 / 分类 / 权限不变。

        原子性（两阶段）：
        1. 事务外：校验 + 切片 + 生成缺失向量。任何失败（读取、处理、分块、
           向量索引）都在写入前抛出，原文档、原片段、原索引完整保留；
        2. 同一个写事务：校验文档未被并发修改 → 重建片段/授权审计/索引元数据
           → 写入「更新前内容」历史版本 → 更新文档正文与哈希；
           任一步失败整体回滚，不会出现「正文已换、索引没换」或反向错配；
        3. 事务提交后：原子替换原位置镜像文件（数据库为权威数据源）。

        权限：文档级策略、索引/检索开关、标题、分类、路径、优先级全部原样保留；
        片段级授权按既有规则继承/降级（整篇统一 known/gated 会保留）。
        """
        existing = self.db.get_document(doc_id)
        if not existing:
            raise KeyError(f"文档不存在：{doc_id}")
        content = str(content or "")
        if not content.strip():
            raise ValueError("更新内容为空或只有空白字符")
        if len(content) > 2_000_000:
            raise ValueError("更新内容超过 2MB 限制（2,000,000 字符）")

        new_hash = content_hash(content)
        old_hash = str(existing.get("content_hash") or "")
        indexable = self._is_indexable(existing, setting_index)

        if new_hash == old_hash:
            meta = self.db.get_setting_meta(doc_id) or {}
            return {
                "document": self.get_document(doc_id) or existing,
                "unchanged": True,
                "indexed": bool(indexable),
                "chunk_count": int(meta.get("chunk_count") or 0),
                "vector_count": int(meta.get("vector_count") or 0),
                "status": str(
                    meta.get("status")
                    or ("pending" if indexable else "not_indexed")
                ),
                "carried_grant": None,
                "downgraded": 0,
                "reused_vectors": 0,
                "embedded_vectors": 0,
                "file_warning": "",
                "kept_version_id": None,
            }

        prepared: dict[str, Any] | None = None
        if indexable:
            prepared = await setting_index.prepare_content_update(existing, content)

        with self.db.transaction():
            latest = self.db.get_document(doc_id)
            if latest is None:
                raise KeyError(f"文档不存在：{doc_id}")
            if str(latest.get("content_hash") or "") != old_hash:
                raise DocumentUpdateConflict(
                    "文档在更新过程中被其他操作修改，本次更新已取消，请重试"
                )

            if indexable:
                stats = setting_index.apply_content_update(
                    latest, content, prepared or {}
                )
            else:
                # 核心人格 / 固定锚点 / 关闭索引的文档：清掉可能残留的旧片段，
                # 保证旧内容不会继续作为当前版本被检索。
                if self.db.setting_chunks_for(doc_id):
                    self.db.delete_setting_chunks(doc_id)
                if self.db.get_setting_meta(doc_id):
                    self.db.delete_setting_meta(doc_id)
                stats = {
                    "chunk_count": 0,
                    "vector_count": 0,
                    "status": "not_indexed",
                    "carried_grant": None,
                    "downgraded": 0,
                    "reused_vectors": 0,
                    "embedded_vectors": 0,
                }

            self.db.add_document_version(
                doc_id,
                str(latest.get("content") or ""),
                old_hash,
                note=f"{note}：更新前内容自动保留",
            )
            self.db.upsert_document(
                {
                    **latest,
                    "content": content,
                    "content_hash": new_hash,
                }
            )

        file_warning = ""
        try:
            atomic_write_text(self.data_dir / str(latest["path"]), content)
        except Exception as exc:  # noqa: BLE001
            # 数据库已是权威状态；镜像文件可下次保存时重建，但必须明确告警。
            file_warning = f"数据库已更新，但原文镜像文件写入失败：{exc}"

        if setting_index is not None:
            setting_index.invalidate()

        versions = self.db.list_document_versions(doc_id)
        return {
            "document": self.get_document(doc_id) or latest,
            "unchanged": False,
            "indexed": bool(indexable),
            "chunk_count": int(stats.get("chunk_count") or 0),
            "vector_count": int(stats.get("vector_count") or 0),
            "status": str(stats.get("status") or "not_indexed"),
            "carried_grant": stats.get("carried_grant"),
            "downgraded": int(stats.get("downgraded") or 0),
            "reused_vectors": int(stats.get("reused_vectors") or 0),
            "embedded_vectors": int(stats.get("embedded_vectors") or 0),
            "file_warning": file_warning,
            "kept_version_id": int(versions[0]["id"]) if versions else None,
            "old_chars": len(str(existing.get("content") or "")),
            "new_chars": len(content),
        }

    def set_active(self, doc_id: str, active: bool) -> dict[str, Any]:
        doc = self.db.get_document(doc_id)
        if not doc:
            raise KeyError(doc_id)
        self.db.upsert_document({**doc, "is_active": 1 if active else 0})
        return self.get_document(doc_id) or doc

    def delete_document(self, doc_id: str) -> bool:
        if doc_id == CORE_ID:
            raise ValueError("核心人格不能删除；可以清空内容或恢复默认。")
        doc = self.db.get_document(doc_id)
        if not doc:
            return False
        self.db.delete_document(doc_id)
        return True

    def restore_version(self, doc_id: str, version_id: int) -> dict[str, Any]:
        version = self.db.get_document_version(version_id)
        if not version or version["document_id"] != doc_id:
            raise KeyError("版本不存在")
        return self.save_document(
            doc_id,
            version["content"],
            note=f"恢复版本 #{version_id}",
        )

    def reset_default(self, doc_id: str) -> dict[str, Any]:
        kind = "core_persona" if doc_id == CORE_ID else doc_id
        meta = DEFAULT_DOCS.get(kind)
        if not meta:
            raise ValueError("该文档没有内置默认内容")
        asset_path = self.assets_dir / meta["asset"]
        if not asset_path.exists():
            raise FileNotFoundError("内置默认文件不存在")
        content = asset_path.read_text(encoding="utf-8")
        return self.save_document(doc_id, content, note="恢复内置默认")

    # ---------- 注入 ----------
    def render_settings_block(self, max_chars: int) -> str:
        """固定锚点：世界观 / 人物关系 / 表达格式，按优先级拼接（v0.4.1 预算保护）。

        v0.3.0 起导入设定（kind=setting）与开放事件池（kind=event_pool）
        不再整篇注入，改由 SettingIndex 按当前话题检索，避免详细档案
        反复全文塞进提示词、并挤占固定注入预算。

        顺序与每篇内容保持原样；只有**总长度超过预算**时才分配预算：
        1. 表达格式（硬性规则）优先保留完整，只有它单独超预算时才截断它自己；
        2. 其余锚点按长度比例分配剩余预算，且尽量不低于 `MIN_ANCHOR_CHARS`，
           避免某一篇被整段静默吃掉；
        3. 任何截断都会写 warning 日志，并在被截断处留下「已截断」标记。
        """
        text, _report = self.compose_settings_block(max_chars)
        return text

    def compose_settings_block(
        self, max_chars: int
    ) -> tuple[str, list[dict[str, Any]]]:
        """与 `render_settings_block` 相同，但额外返回每篇锚点的预算明细。"""
        entries: list[tuple[dict[str, Any], str]] = []
        for doc in self.get_active_documents():
            if doc["id"] not in ANCHOR_DOC_IDS:
                continue
            content = (doc.get("content") or "").strip()
            if not content:
                continue
            entries.append((doc, f"### {doc['title']}\n{content}"))
        if not entries:
            return "", []
        if max_chars <= 0:
            _LOG.warning(
                "[SZW] 固定注入预算为 %s，本轮未注入任何锚点：%s",
                max_chars,
                ",".join(doc["id"] for doc, _block in entries),
            )
            return "", [
                {
                    "doc_id": doc["id"],
                    "title": doc["title"],
                    "chars": len(block),
                    "kept": 0,
                    "truncated": True,
                }
                for doc, block in entries
            ]

        report = [
            {
                "doc_id": doc["id"],
                "title": doc["title"],
                "chars": len(block),
                "kept": len(block),
                "truncated": False,
            }
            for doc, block in entries
        ]
        total = sum(item["chars"] for item in report) + 2 * (len(entries) - 1)
        if total <= max_chars:
            return "\n\n".join(block for _doc, block in entries), report

        # ---- 超预算：先保住硬性规则，再按比例分配剩余预算 ----
        limits = [item["chars"] for item in report]
        hard_index = next(
            (
                index
                for index, (doc, _block) in enumerate(entries)
                if doc["id"] == HARD_RULE_DOC_ID
            ),
            None,
        )
        if hard_index is not None:
            limits[hard_index] = min(limits[hard_index], max_chars)
        separators = 2 * (len(entries) - 1)
        remaining = max_chars - separators - (
            limits[hard_index] if hard_index is not None else 0
        )
        others = [
            index for index in range(len(entries)) if index != hard_index
        ]
        others_total = sum(limits[index] for index in others)
        if others and remaining > 0 and others_total > 0:
            if remaining < others_total:
                floor_min = min(MIN_ANCHOR_CHARS, remaining // len(others))
                allocated = [
                    max(floor_min, int(remaining * limits[index] / others_total))
                    for index in others
                ]
                overflow = sum(allocated) - remaining
                while overflow > 0:
                    biggest = max(
                        range(len(allocated)), key=lambda i: allocated[i]
                    )
                    cut = min(overflow, allocated[biggest] - floor_min)
                    if cut <= 0:
                        break
                    allocated[biggest] -= cut
                    overflow -= cut
                for slot, index in enumerate(others):
                    limits[index] = min(limits[index], allocated[slot])
        elif others:
            # 硬性规则已占满预算：其余锚点本轮无法注入，必须明确告警。
            for index in others:
                limits[index] = 0

        parts: list[str] = []
        truncated_ids: list[str] = []
        for index, (doc, block) in enumerate(entries):
            limit = limits[index]
            if limit >= len(block):
                parts.append(block)
                continue
            kept = truncate_text(block, limit) if limit > 0 else ""
            report[index]["kept"] = len(kept)
            report[index]["truncated"] = True
            truncated_ids.append(doc["id"])
            if kept:
                parts.append(kept)
        text = "\n\n".join(parts)
        if len(text) > max_chars:
            text = truncate_text(text, max_chars)

        _LOG.warning(
            "[SZW] 固定注入预算不足（max=%s，需要 %s）：已截断 %s；明细 %s",
            max_chars,
            total,
            ",".join(truncated_ids) or "无",
            "; ".join(
                f"{item['doc_id']} {item['kept']}/{item['chars']}"
                for item in report
            ),
        )
        return text, report

    def render_core(self, max_chars: int) -> str:
        core = self.get_document(CORE_ID)
        content = (core or {}).get("content") or ""
        if not content.strip():
            content = (
                "# 苏知晚核心人格\n\n"
                "（核心人格为空，请立即在管理页面补全。）\n"
            )
        return truncate_text(content.strip(), max_chars)

    def looks_like_existing_persona(self, system_prompt: str) -> bool:
        """检测 AstrBot 现有 Persona 是否已经是同一份核心人格，避免重复注入。"""
        prompt = str(system_prompt or "")
        core = self.render_core(20000)
        if len(prompt) < 100 or len(core) < 100:
            return False
        signatures: list[str] = []
        for line in core.splitlines():
            line = line.strip().lstrip("#").strip()
            if len(line) >= 12 and not line.startswith("（"):
                signatures.append(line)
            if len(signatures) >= 6:
                break
        if not signatures:
            return False
        hit = sum(1 for line in signatures if line[:20] in prompt)
        return hit >= max(2, len(signatures) // 2)

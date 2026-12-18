"""数据备份与恢复（ZIP），避免破坏性测试进入正式目录。"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from .db import Database
from .paths import atomic_write_text
from .textutil import now_iso

logger = logging.getLogger(__name__)


class BackupError(RuntimeError):
    pass


class BackupManager:
    def __init__(
        self,
        data_dir: Path,
        db: Database,
        *,
        cache_invalidator: Callable[[str], Any] | None = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.db = db
        self.backup_dir = self.data_dir / "backups"
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        # v0.3.7（DEF-5）：缓存失效职责下沉到恢复接口本身。
        # 由装配层显式注入（main.py 传入 plugin.invalidate_setting_caches），
        # 不使用全局单例/模块级隐式依赖：谁构造 BackupManager 谁负责注入。
        self._cache_invalidator = cache_invalidator
        # 最近一次成功恢复的元数据，便于页面/日志与测试核对（只读快照）。
        self.last_restore: dict[str, Any] | None = None

    def set_cache_invalidator(self, invalidator: Callable[[str], Any] | None) -> None:
        """显式注册/替换缓存失效回调（装配层使用，晚于构造时）。"""
        self._cache_invalidator = invalidator

    def create(self, label: str = "manual", keep: int = 10) -> dict[str, Any]:
        label = "".join(ch for ch in str(label or "manual") if ch.isalnum() or ch in "-_")[:30]
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        name = f"backup_{stamp}_{label or 'manual'}.zip"
        target = self.backup_dir / name

        with tempfile.TemporaryDirectory(prefix="szw_backup_") as tmp:
            tmp_path = Path(tmp)
            db_snapshot = tmp_path / "memory.db"
            dst = sqlite3.connect(str(db_snapshot))
            try:
                with self.db._lock:
                    self.db.conn.backup(dst)
            finally:
                dst.close()

            manifest = {
                "plugin": "astrbot_plugin_mama_memory",
                "created_at": now_iso(),
                "label": label,
                "stats": self.db.stats(),
                "files": [],
            }
            with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.write(db_snapshot, "memory.db")
                manifest["files"].append("memory.db")

                persona_dir = self.data_dir / "persona"
                if persona_dir.exists():
                    for path in persona_dir.rglob("*"):
                        if path.is_file():
                            arc = path.relative_to(self.data_dir).as_posix()
                            zf.write(path, arc)
                            manifest["files"].append(arc)

                settings_path = self.data_dir / "settings.json"
                if settings_path.exists():
                    zf.write(settings_path, "settings.json")
                    manifest["files"].append("settings.json")

                zf.writestr(
                    "manifest.json",
                    json.dumps(manifest, ensure_ascii=False, indent=2),
                )

        self._prune(keep)
        return {
            "name": name,
            "size": target.stat().st_size,
            "created_at": now_iso(),
            "manifest": manifest,
        }

    def list(self) -> list[dict[str, Any]]:
        items = []
        for path in sorted(self.backup_dir.glob("backup_*.zip"), reverse=True):
            item = {
                "name": path.name,
                "size": path.stat().st_size,
                "modified_at": datetime.fromtimestamp(path.stat().st_mtime).astimezone().isoformat(timespec="seconds"),
            }
            try:
                with zipfile.ZipFile(path) as zf:
                    if "manifest.json" in zf.namelist():
                        item["manifest"] = json.loads(zf.read("manifest.json").decode("utf-8"))
            except Exception:
                item["manifest_error"] = True
            items.append(item)
        return items

    @staticmethod
    def _peek_generation(db_file: Path) -> int:
        """只读读取**备份内**数据库的缓存代际（v0.3.7 / DEF-5）。

        - v0.3.5 及更早的备份没有该键：按 0 处理（与
          `Database.get_setting_cache_generation()` 的缺失语义一致）。
        - 备份内的数据库无法打开/读取：抛 BackupError，在替换当前库**之前**中止，
          避免用坏备份覆盖现有数据。
        """
        try:
            conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
        except sqlite3.Error as exc:
            raise BackupError(f"备份内的数据库无法打开：{exc}") from exc
        try:
            row = conn.execute(
                "SELECT value FROM schema_meta WHERE key = 'setting_cache_generation'"
            ).fetchone()
        except sqlite3.Error as exc:
            raise BackupError(f"备份内的数据库无法读取缓存代际：{exc}") from exc
        finally:
            conn.close()
        if not row or row[0] is None:
            return 0
        try:
            return max(0, int(row[0]))
        except (TypeError, ValueError):
            return 0

    def _invalidate_caches(self, reason: str, warnings: list[str] | None = None) -> bool:
        """调用装配层注入的缓存失效回调，返回是否成功（v0.3.7 / DEF-5）。

        只在恢复真正成功（数据库已重开、代际已提交）之后调用：恢复失败时
        旧缓存可能仍然有效，不能擅自清空。
        回调失败时**不回滚恢复**：代际已经在同一事务里提交，本进程与其他进程
        下一次检索都会因代际变化丢弃旧快照（DEF-2 兜底），因此记为告警。
        """
        if self._cache_invalidator is None:
            if warnings is not None:
                warnings.append("未注册缓存失效回调，仅依赖持久化代际兜底")
            return False
        try:
            self._cache_invalidator(reason)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.exception("[SZW] 备份恢复后缓存失效失败：%s", exc)
            if warnings is not None:
                warnings.append(f"缓存失效回调失败：{exc}")
            return False

    def restore(self, name: str, keep: int = 10) -> dict[str, Any]:
        safe_name = Path(str(name)).name
        if not safe_name.startswith("backup_") or not safe_name.endswith(".zip"):
            raise BackupError("备份文件名不合法")
        source = self.backup_dir / safe_name
        if not source.exists():
            raise BackupError("备份不存在")

        # v0.3.7（DEF-5）：必须在**动手替换数据库之前**取得恢复前的代际。
        # 整库被换成备份快照后就再也读不到「恢复前」的值，无法防碰撞。
        # 该读取失败时 fail-closed 中止，且此时尚未改动任何文件。
        try:
            pre_generation = self.db.get_setting_cache_generation()
        except Exception as exc:  # noqa: BLE001
            raise BackupError(f"无法读取恢复前的缓存代际，已中止恢复：{exc}") from exc

        # 恢复前再备份一次当前状态。
        pre = self.create(label="pre_restore", keep=keep)

        with tempfile.TemporaryDirectory(prefix="szw_restore_") as tmp:
            tmp_path = Path(tmp)
            with zipfile.ZipFile(source) as zf:
                for member in zf.infolist():
                    target = (tmp_path / member.filename).resolve()
                    if not str(target).startswith(str(tmp_path.resolve()) + os.sep):
                        raise BackupError("备份包含非法路径")
                    if member.is_dir():
                        target.mkdir(parents=True, exist_ok=True)
                zf.extractall(tmp_path)

            db_file = tmp_path / "memory.db"
            if not db_file.exists():
                raise BackupError("备份缺少 memory.db")

            # 替换前校验备份库可读，并取出备份内部的代际值。
            restored_generation = self._peek_generation(db_file)

            self.db.checkpoint_wal()
            self.db.close()
            try:
                # v0.3.7（DEF-4 附属加固）：先写旁路临时文件，再原子替换目标库。
                # v0.3.6 是「先删目标库再 copyfile」：一旦复制失败（磁盘满、
                # 权限、瞬时 IO 错误），原数据库已经不存在，恢复变成数据丢失。
                # 现在复制/替换失败时目标库分毫未动，原连接重开后仍可用。
                target = Path(self.db.path)
                staged = target.with_name(target.name + ".restore_tmp")
                try:
                    shutil.copyfile(db_file, staged)
                    os.replace(staged, target)
                except OSError as exc:
                    staged.unlink(missing_ok=True)
                    raise BackupError(f"恢复文件替换失败，原数据库保持可用：{exc}") from exc
                # 旧库的 WAL/SHM 属于被替换掉的文件，替换成功后才清理，
                # 避免「先删 WAL 再替换失败」导致旧库丢失已提交数据。
                for suffix in ("-wal", "-shm"):
                    sidecar = Path(str(target) + suffix)
                    if sidecar.exists():
                        try:
                            sidecar.unlink()
                        except OSError:
                            logger.warning("[SZW] 恢复后清理残留 %s 失败", sidecar)

                restored_persona = tmp_path / "persona"
                persona_dir = self.data_dir / "persona"
                if restored_persona.exists():
                    if persona_dir.exists():
                        shutil.rmtree(persona_dir)
                    shutil.copytree(restored_persona, persona_dir)

                settings_file = tmp_path / "settings.json"
                if settings_file.exists():
                    atomic_write_text(
                        self.data_dir / "settings.json",
                        settings_file.read_text(encoding="utf-8"),
                    )
            finally:
                self.db.reopen()

        # v0.3.7（DEF-4）：代际更新必须走数据库锁 + 写事务并真正提交。
        # v0.3.6 在锁和事务之外裸写，会让 sqlite3 开启隐式事务且不提交，
        # 后续 Database.transaction() 直接 OperationalError，
        # 直到某个无关写入「顺手」把它提交掉。
        # 目标值用绝对值而不是当前值 +1（v0.3.7 / DEF-5 防碰撞）：
        #   new = max(恢复前代际, 备份内代际, 恢复后库内代际) + 1
        # 依据：任何进程缓存持有的代际都是它此前从库里读到的值，而「恢复前代际」
        # 是替换前最后读到的值，单调不减；取三者最大值再 +1 必然严格大于它，
        # 不会与旧缓存代际相等。
        try:
            with self.db.transaction():
                current_generation = self.db.get_setting_cache_generation()
                target_generation = (
                    max(
                        int(current_generation),
                        int(restored_generation),
                        int(pre_generation),
                    )
                    + 1
                )
                new_generation = self.db.set_setting_cache_generation(target_generation)
        except Exception as exc:  # noqa: BLE001
            # 数据文件已替换但代际未能提交：属于「恢复未完成」，必须报错而不是返回成功。
            # 同时立即失效本进程缓存，避免本进程继续用恢复前的快照。
            self._invalidate_caches("backup_restore_generation_failed")
            raise BackupError(
                "数据库已恢复但缓存代际提交失败，恢复未完成；请重启插件后重新执行恢复："
                f"{exc}"
            ) from exc

        # v0.3.7（DEF-5）：缓存失效是恢复接口自身的职责，不再只依赖 PageAPI。
        # 时序：数据库已成功重开 → 代际已提交 → 才失效缓存 → 才返回成功。
        warnings: list[str] = []
        cache_invalidated = self._invalidate_caches("backup_restore", warnings=warnings)

        result: dict[str, Any] = {
            "restored": safe_name,
            "pre_restore_backup": pre["name"],
            "restored_at": now_iso(),
            "setting_cache_generation": new_generation,
            "cache_invalidated": cache_invalidated,
        }
        if warnings:
            result["warnings"] = warnings
        self.last_restore = dict(result)
        return result

    def _prune(self, keep: int) -> None:
        keep = max(1, min(int(keep or 10), 100))
        items = sorted(self.backup_dir.glob("backup_*.zip"), key=lambda p: p.stat().st_mtime, reverse=True)
        for path in items[keep:]:
            try:
                path.unlink()
            except OSError:
                pass

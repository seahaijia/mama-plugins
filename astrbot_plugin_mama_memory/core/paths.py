"""路径与原子文件写入工具。

所有数据都保存在插件自己的数据目录中：
    <AstrBot>/data/plugin_data/astrbot_plugin_mama_memory/
测试或开发时可用环境变量 SUZHIWAN_DATA_DIR 覆盖，避免污染正式数据。
"""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path


def resolve_data_dir(default_factory) -> Path:
    override = os.environ.get("SUZHIWAN_DATA_DIR", "").strip()
    if override:
        root = Path(override).expanduser().resolve()
    else:
        root = Path(default_factory()).expanduser().resolve()
    ensure_layout(root)
    return root


def ensure_layout(root: Path) -> None:
    for name in (
        "persona",
        "persona/imported",
        "persona/versions",
        "backups",
        "logs",
        "exports",
    ):
        (root / name).mkdir(parents=True, exist_ok=True)


def atomic_write_text(path: Path, text: str, encoding: str = "utf-8") -> None:
    """原子写入文本，失败时保留旧文件。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def safe_filename(name: str, fallback: str = "document") -> str:
    """把标题变成安全的文件名，保留中文。"""
    cleaned = "".join(
        ch for ch in str(name).strip() if ch not in '\\/:*?"<>|\r\n\t'
    ).strip(" .")
    cleaned = cleaned[:80]
    return cleaned or fallback


def copy_file_atomic(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{dst.name}.", suffix=".tmp", dir=str(dst.parent)
    )
    os.close(fd)
    try:
        shutil.copyfile(src, tmp_name)
        os.replace(tmp_name, dst)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


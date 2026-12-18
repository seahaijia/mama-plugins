"""插件运行设置：唯一配置来源为 AstrBot 插件配置（_conf_schema.json 对应的配置）。

- 默认值 = 内置 DEFAULTS + _conf_schema.json 中的 default；
- 运行值直接读取 AstrBot 插件配置（AstrBotConfig / 同路径配置文件）；
- 页面保存时写回同一份插件配置，不再生成覆盖用的 settings.json；
- 页面字段列表也由 _conf_schema.json 驱动，新增配置项无需再手改页面。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .paths import atomic_write_text

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "owner_ids": "1035014622",
    "scope_mode": "owner",  # owner | persona | owner_and_persona | all
    "persona_filter_enabled": True,
    "persona_id": "苏知晚",
    "allow_unknown_persona": False,
    "inject_in_group": False,
    "learn_in_group": False,
    "max_memories": 6,
    "min_score": 0.48,
    "memory_char_budget": 900,
    "core_char_budget": 12000,
    "setting_char_budget": 2500,
    "history_char_budget": 500,
    # v0.3.0：详细设定语义检索（与固定注入层预算完全独立）
    "setting_index_enabled": True,
    "setting_retrieval_enabled": True,
    "setting_top_k": 3,
    "setting_min_score": 0.42,
    "setting_retrieval_char_budget": 900,
    "setting_event_char_budget": 800,
    "proactive_event_enabled": True,
    "proactive_cooldown_turns": 2,
    # v0.4.7：每 N 次主动注入里留一次给随机事件，避免顺序事件长期把随机事件挤掉。
    "proactive_random_every": 3,
    "setting_chunk_chars": 480,
    # v0.4.0：剧情结束后的自动解锁（只把 gated 片段写成显式 known）
    "auto_unlock_enabled": True,
    "auto_unlock_min_score": 0.42,
    "auto_unlock_per_doc": 4,
    "auto_unlock_max_candidates": 30,
    "auto_unlock_max_per_run": 12,
    "auto_unlock_min_overlap": 0.35,
    "auto_unlock_include_event_pool": False,
    "auto_unlock_judge_timeout": 60,
    "dedupe_existing_persona": True,
    "prefix_cache_mode": True,
    # v0.4.7：默认关闭自动提取，用户明确开启后才调用后台模型。
    "extraction_enabled": False,
    "extraction_provider_id": "",
    # 默认 10 分钟一次、每小时最多 6 次，且累计 5 条候选才批量调用一次。
    "extraction_min_interval": 600,
    "extraction_max_per_hour": 6,
    "extraction_batch_size": 5,
    "extraction_max_retries": 1,
    "extraction_timeout": 60,
    "embedding_url": "http://127.0.0.1:11434",
    "embedding_model": "bge-m3",
    "embedding_dim": 1024,
    "embedding_timeout": 8,
    "keyword_fallback": True,
    "temporary_ttl_hours": 24,
    "observation_ttl_days": 14,
    "backup_keep": 10,
    "format_guard": True,
    # v0.4.12：每轮回复整条字数上限（含（）内动作与台词），0 = 不注入字数约束。
    "reply_char_limit": 0,
    # v0.4.12：本轮无事件时的「临场自由空间」强度：default | weak | off。
    "free_play_mode": "default",
    "debug": False,
    # ---------- P1-0：身份与 TEST 隔离 ----------
    # 历史 tenant_key='' 数据的唯一可读平台；空 = 无人可读（fail-closed）。
    "legacy_memory_owner_platform_id": "",
    # TEST 默认不读任何正式内容；显式开启后仅可只读四份固定基础人设。
    "test_persona_read": False,
    "diary_interval_turns": 12,
}

# 只允许在 AstrBot 插件配置面板查看/修改、不得被页面设置改写的身份键。
_CONFIG_ONLY_KEYS = {
    "prod_platform_ids",
    "test_platform_ids",
    "persona_owner_ids",
    "tenant_self_ids",
    "service_client_modules",
}

_INT_KEYS = {
    "max_memories",
    "memory_char_budget",
    "core_char_budget",
    "setting_char_budget",
    "history_char_budget",
    "extraction_min_interval",
    "extraction_max_per_hour",
    "extraction_batch_size",
    "extraction_max_retries",
    "extraction_timeout",
    "proactive_cooldown_turns",
    "proactive_random_every",
    "reply_char_limit",
    "embedding_dim",
    "embedding_timeout",
    "temporary_ttl_hours",
    "observation_ttl_days",
    "backup_keep",
    "setting_top_k",
    "setting_retrieval_char_budget",
    "setting_event_char_budget",
    "setting_chunk_chars",
    "auto_unlock_per_doc",
    "auto_unlock_max_candidates",
    "auto_unlock_max_per_run",
    "auto_unlock_judge_timeout",
    "diary_interval_turns",
}
_FLOAT_KEYS = {
    "min_score",
    "setting_min_score",
    "auto_unlock_min_score",
    "auto_unlock_min_overlap",
}
_BOOL_KEYS = {
    "enabled",
    "persona_filter_enabled",
    "allow_unknown_persona",
    "inject_in_group",
    "learn_in_group",
    "dedupe_existing_persona",
    "prefix_cache_mode",
    "extraction_enabled",
    "keyword_fallback",
    "format_guard",
    "debug",
    "test_persona_read",
    "setting_index_enabled",
    "setting_retrieval_enabled",
    "proactive_event_enabled",
    "auto_unlock_enabled",
    "auto_unlock_include_event_pool",
}
_STR_KEYS = {
    "owner_ids",
    "scope_mode",
    "persona_id",
    "embedding_url",
    "embedding_model",
    "extraction_provider_id",
    "free_play_mode",
}


def _load_conf_schema() -> dict[str, dict[str, Any]]:
    path = Path(__file__).resolve().parent.parent / "_conf_schema.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    return {
        str(key): spec
        for key, spec in raw.items()
        if not str(key).startswith("@") and isinstance(spec, dict)
    }


class Settings:
    def __init__(self, data_dir: Path, plugin_config: dict | None = None) -> None:
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / "settings.json"  # 仅保留路径兼容；不再读写覆盖
        self._plugin_config = plugin_config if plugin_config is not None else {}
        self._config_path = getattr(plugin_config, "config_path", None)
        self._schema = _load_conf_schema()
        self._defaults: dict[str, Any] = dict(DEFAULTS)
        for key, spec in self._schema.items():
            if key in _CONFIG_ONLY_KEYS:
                continue
            if "default" in spec:
                self._defaults[key] = spec["default"]
        self._config_mtime: tuple[int, int] | None = None
        self._values: dict[str, Any] = {}
        self.reload()

    # ---------- 读取插件配置 ----------
    def _read_plugin_config(self) -> dict[str, Any]:
        if self._config_path:
            try:
                raw = json.loads(Path(self._config_path).read_text(encoding="utf-8-sig"))
                if isinstance(raw, dict):
                    return raw
            except Exception:
                pass
        try:
            return dict(self._plugin_config)
        except Exception:
            return {}

    def _stat_config(self) -> tuple[int, int] | None:
        if not self._config_path:
            return None
        try:
            st = os.stat(self._config_path)
            return (int(st.st_mtime_ns), int(st.st_size))
        except OSError:
            return None

    def _refresh_if_config_changed(self) -> None:
        """AstrBot 配置面板改动落盘后，无需重启即可反映到运行中的设置。"""
        if not self._config_path:
            return
        current = self._stat_config()
        if current is not None and current != self._config_mtime:
            self.reload()

    def reload(self) -> None:
        conf = self._read_plugin_config()
        values = dict(self._defaults)
        for key in self._defaults:
            if key in conf:
                values[key] = conf[key]
        self._values = {key: self._coerce(key, value) for key, value in values.items()}
        self._config_mtime = self._stat_config()

    def _coerce(self, key: str, value: Any) -> Any:
        schema_type = str((self._schema.get(key) or {}).get("type") or "").lower()
        try:
            if schema_type == "bool" or key in _BOOL_KEYS:
                if isinstance(value, str):
                    return value.strip().lower() in ("1", "true", "yes", "on", "是")
                return bool(value)
            if schema_type == "int" or key in _INT_KEYS:
                return int(value)
            if schema_type == "float" or key in _FLOAT_KEYS:
                return float(value)
            if schema_type == "string" or key in _STR_KEYS:
                return str(value)
        except (TypeError, ValueError):
            return self._defaults.get(key, DEFAULTS.get(key))
        return value

    def get(self, key: str, default: Any = None) -> Any:
        self._refresh_if_config_changed()
        if key in self._values:
            return self._values[key]
        return self._defaults.get(key, DEFAULTS.get(key, default))

    def __getitem__(self, key: str) -> Any:
        return self.get(key)

    @property
    def defaults(self) -> dict[str, Any]:
        return dict(self._defaults)

    @property
    def owner_ids(self) -> set[str]:
        raw = str(self.get("owner_ids") or "")
        return {part.strip() for part in raw.replace("，", ",").split(",") if part.strip()}

    # ---------- 仅插件配置可读的身份键（settings.json 不得覆盖） ----------
    def config_value(self, key: str, default: Any = None) -> Any:
        """只读插件配置（AstrBot 配置面板）；刻意不回退运行期文件。

        用于 prod_platform_ids / test_platform_ids / persona_owner_ids 等
        授权相关键，避免运行期文件被静默改写审批权（见《数据库Schema》S-9）。
        """
        conf = self._read_plugin_config()
        return conf.get(key, default)

    @property
    def prod_platform_ids(self) -> str:
        return str(self.config_value("prod_platform_ids", "") or "")

    @property
    def test_platform_ids(self) -> str:
        return str(self.config_value("test_platform_ids", "") or "")

    @property
    def persona_owner_ids(self) -> str:
        return str(self.config_value("persona_owner_ids", "") or "")

    @property
    def tenant_self_ids(self) -> Any:
        return self.config_value("tenant_self_ids", {})

    @property
    def service_client_modules(self) -> str:
        return str(
            self.config_value(
                "service_client_modules", "astrbot_plugin_mama_story"
            )
            or "astrbot_plugin_mama_story"
        )

    @property
    def identity_configured(self) -> bool:
        """身份配置是否完整到可以安全放行。

        正式环境必须同时配置平台 ID 与 owner；只配置平台没有 owner 属于
        不完整配置，不能退化成“所有私聊都是 PROD_STORY”。
        纯 TEST 环境允许只配置 test_platform_ids。
        """
        prod = str(self.prod_platform_ids or "").strip()
        test = str(self.test_platform_ids or "").strip()
        owners = str(self.persona_owner_ids or "").strip()
        from .identity import parse_owner_ids, parse_platform_ids

        prod_ids = parse_platform_ids(prod)
        test_ids = parse_platform_ids(test)
        owner_ids = parse_owner_ids(owners)
        if prod or owners:
            # 正式配置必须两侧都解析出有效值：只有一边成立时不放行。
            if not prod_ids or not owner_ids:
                return False
        if test and not test_ids:
            return False
        if not prod_ids and not test_ids:
            return False
        # 同一平台不能既作为正式租户又作为 TEST 租户。
        if prod_ids & test_ids:
            return False
        return bool(prod_ids and owner_ids) or bool(test_ids)

    @property
    def legacy_memory_owner(self) -> str:
        return str(self.get("legacy_memory_owner_platform_id") or "").strip()

    def as_dict(self) -> dict[str, Any]:
        self._refresh_if_config_changed()
        return dict(self._values)

    def editable_fields(self) -> list[dict[str, Any]]:
        """根据 _conf_schema.json 生成页面表单字段，避免页面硬编码再次失配。"""
        fields: list[dict[str, Any]] = []
        for key, spec in self._schema.items():
            if key in _CONFIG_ONLY_KEYS or key not in self._defaults:
                continue
            options = spec.get("options")
            schema_type = str(spec.get("type") or "string").lower()
            if isinstance(options, list) and options:
                ui_type = "select"
            elif schema_type == "bool":
                ui_type = "bool"
            elif schema_type in ("int", "float"):
                ui_type = "number"
            else:
                ui_type = "text"
            fields.append(
                {
                    "key": key,
                    "label": str(spec.get("description") or key),
                    "type": ui_type,
                    "hint": str(spec.get("hint") or ""),
                    "options": options if isinstance(options, list) else [],
                    "step": 1 if schema_type == "int" else "any",
                }
            )
        return fields

    def update(self, patch: dict[str, Any]) -> dict[str, Any]:
        changed: dict[str, Any] = {}
        for key, value in (patch or {}).items():
            if key in _CONFIG_ONLY_KEYS or key not in self._defaults:
                continue
            self._values[key] = self._coerce(key, value)
            changed[key] = self._values[key]
        if changed:
            self._persist_plugin_config(changed)
        return self.as_dict()

    def _persist_plugin_config(self, changed: dict[str, Any]) -> None:
        """把修改写回 AstrBot 插件配置本身，而不是旁路 settings.json。"""
        old_values: dict[str, Any] = {}
        try:
            if hasattr(self._plugin_config, "__setitem__"):
                for key, value in changed.items():
                    old_values[key] = self._plugin_config.get(key)
                    self._plugin_config[key] = value
                saver = getattr(self._plugin_config, "save_config", None)
                if callable(saver):
                    saver()
                elif self._config_path:
                    current = dict(self._plugin_config)
                    atomic_write_text(
                        self._config_path,
                        json.dumps(current, ensure_ascii=False, indent=2),
                    )
                self._config_mtime = self._stat_config()
            elif self._config_path:
                current = self._read_plugin_config()
                current.update(changed)
                atomic_write_text(
                    self._config_path,
                    json.dumps(current, ensure_ascii=False, indent=2),
                )
                self._config_mtime = self._stat_config()
        except Exception:
            # 持久化失败时回滚内存中的插件配置对象，避免“内存生效、文件没变”。
            if hasattr(self._plugin_config, "__setitem__"):
                for key, old in old_values.items():
                    try:
                        self._plugin_config[key] = old
                    except Exception:
                        pass
            raise

    def reset_override(self) -> dict[str, Any]:
        """页面“重新读取配置”：丢弃内存中未保存的值，重新读取插件配置。"""
        self.reload()
        return self.as_dict()
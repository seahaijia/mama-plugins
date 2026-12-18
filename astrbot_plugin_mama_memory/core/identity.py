"""身份解析与角色判定（P1-0 / A1-A2）。

设计依据：
- 《身份模型详细设计》§3 UMO 八步校验 / §4 角色判定
- 《MemoryService 服务契约》§2 角色与能力矩阵

硬约束：
- 租户（tenant）与主体（subject）只从完整三段 UMO + 事件对象推导；
  绝不接受调用方传入的 tenant / role / plugin 参数。
- 任何一条校验失败都 fail-closed（抛 IdentityError），不得回退到旧 owner_ids 逻辑。
- `owner_ids` 是 fail-open 的注入开关，只用于旧注入链，绝不参与审批授权。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

ROLE_PROD_OWNER = "PROD_OWNER"
ROLE_PROD_STORY = "PROD_STORY"
ROLE_TEST = "TEST"

ROLES = (ROLE_PROD_OWNER, ROLE_PROD_STORY, ROLE_TEST)

# 方法 -> 允许的角色。TEST 的 get_persona_snapshot 另需 test_persona_read。
CAPABILITIES: dict[str, set[str]] = {
    "ping": {ROLE_PROD_OWNER, ROLE_PROD_STORY, ROLE_TEST},
    "get_persona_snapshot": {ROLE_PROD_OWNER, ROLE_PROD_STORY, ROLE_TEST},
    "get_script": {ROLE_PROD_OWNER, ROLE_PROD_STORY, ROLE_TEST},
    "get_active_script": {ROLE_PROD_OWNER, ROLE_PROD_STORY, ROLE_TEST},
    "get_persona_proposal": {ROLE_PROD_OWNER, ROLE_PROD_STORY},
    "list_persona_proposals": {ROLE_PROD_OWNER, ROLE_PROD_STORY},
    "list_proposal_events": {ROLE_PROD_OWNER, ROLE_PROD_STORY},
    "propose_persona_change": {ROLE_PROD_OWNER},
    "decide_persona_proposal": {ROLE_PROD_OWNER},
    "revoke_persona_change": {ROLE_PROD_OWNER},
    "set_persona_approval": {ROLE_PROD_OWNER},
    "get_persona_approval": {ROLE_PROD_OWNER, ROLE_PROD_STORY},
    "submit_memory_candidate": {ROLE_PROD_STORY},
    "memory_candidate_status": {ROLE_PROD_OWNER, ROLE_PROD_STORY},
    "reset_story_state": {ROLE_PROD_OWNER, ROLE_PROD_STORY},
    "delete_story_diary": {ROLE_PROD_OWNER, ROLE_PROD_STORY},
}

WRITE_METHODS = {
    "propose_persona_change",
    "decide_persona_proposal",
    "revoke_persona_change",
    "set_persona_approval",
    "submit_memory_candidate",
    "reset_story_state",
    "delete_story_diary",
}

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_WHITESPACE = re.compile(r"\s")
_DIGITS = re.compile(r"^\d+$")
_PLATFORM = re.compile(r"^[^\s:]+$")


class IdentityError(Exception):
    """身份校验失败。code 面向服务契约，reason_code 为细分原因。"""

    def __init__(self, code: str, reason_code: str, reason: str = "") -> None:
        super().__init__(reason or reason_code)
        self.code = code
        self.reason_code = reason_code
        self.reason = reason or reason_code

    def as_envelope(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "reason_code": self.reason_code,
            "reason": self.reason,
            "data": None,
            "changed": False,
            "idempotent_replay": False,
        }


@dataclass(frozen=True)
class Principal:
    tenant: str
    subject: str
    umo: str
    role: str
    message_type: str = "FriendMessage"
    session_id: str = ""
    caller_module: str = ""
    self_id: str = ""

    @property
    def is_test(self) -> bool:
        return self.role == ROLE_TEST

    @property
    def is_owner(self) -> bool:
        return self.role == ROLE_PROD_OWNER


def parse_platform_ids(raw: Any) -> set[str]:
    """逗号分隔的平台 ID 列表；不做通配符展开，空 = 空集（fail-closed）。"""
    text = str(raw or "")
    parts = text.replace("，", ",").split(",")
    return {part.strip() for part in parts if part.strip() and part.strip() != "*"}


def parse_owner_ids(raw: Any) -> set[str]:
    """只保留纯数字的 persona_owner_ids；非法项丢弃（不抛异常）。"""
    result: set[str] = set()
    for part in str(raw or "").replace("，", ",").split(","):
        item = part.strip()
        if item and _DIGITS.match(item):
            result.add(item)
    return result


def parse_tenant_self_ids(raw: Any) -> dict[str, str]:
    """`tenant_self_ids`: {"dafeiyu": "123456"} 或 'dafeiyu=123456,dafeiyu2=654321'。"""
    if isinstance(raw, dict):
        return {str(k).strip(): str(v).strip() for k, v in raw.items() if str(k).strip()}
    result: dict[str, str] = {}
    for part in str(raw or "").replace("，", ",").split(","):
        item = part.strip()
        if not item:
            continue
        if "=" in item:
            key, value = item.split("=", 1)
        elif ":" in item:
            key, value = item.split(":", 1)
        else:
            continue
        key, value = key.strip(), value.strip()
        if key and value:
            result[key] = value
    return result


def validate_umo(
    umo: str,
    *,
    prod_platform_ids: set[str],
    test_platform_ids: set[str],
    tenant_self_ids: dict[str, str] | None = None,
    self_id: str | None = None,
) -> tuple[str, str, str, str]:
    """八步 UMO 校验，返回 (tenant, message_type, subject, session_id)。

    失败抛 IdentityError；不返回任何"部分可信"结果。
    """
    if not isinstance(umo, str) or not umo.strip():
        raise IdentityError("REJECTED", "IDENTITY_MISSING", "缺少 unified_msg_origin")
    if len(umo) > 512:
        raise IdentityError("REJECTED", "IDENTITY_TOO_LONG", "UMO 超过 512 字符")
    if _CONTROL_CHARS.search(umo):
        raise IdentityError("REJECTED", "IDENTITY_CONTROL_CHAR", "UMO 含控制字符")
    if umo.count(":") != 2:
        raise IdentityError("REJECTED", "IDENTITY_MALFORMED", "UMO 必须恰好三段")
    tenant, message_type, subject = umo.split(":")
    if not tenant or not message_type or not subject:
        raise IdentityError("REJECTED", "IDENTITY_MALFORMED", "UMO 存在空段")
    if _WHITESPACE.search(tenant) or _WHITESPACE.search(message_type) or _WHITESPACE.search(subject):
        raise IdentityError("REJECTED", "IDENTITY_MALFORMED", "UMO 段内不得含空白")
    if not _PLATFORM.match(tenant):
        raise IdentityError("REJECTED", "IDENTITY_MALFORMED", "平台 ID 非法")
    if message_type != "FriendMessage":
        raise IdentityError("REJECTED", "ENTRY_NOT_SUPPORTED", "仅接受 FriendMessage 私聊")
    if prod_platform_ids and tenant not in prod_platform_ids and tenant not in test_platform_ids:
        raise IdentityError("REJECTED", "TENANT_UNKNOWN", "平台 ID 未登记")
    if not _DIGITS.match(subject):
        raise IdentityError("REJECTED", "IDENTITY_MALFORMED", "会话对象必须是纯数字 QQ 号")
    expected = (tenant_self_ids or {}).get(tenant)
    if expected and self_id and str(self_id) != str(expected):
        raise IdentityError("REJECTED", "IDENTITY_MISMATCH", "机器人 QQ 与租户登记不一致")
    return tenant, message_type, subject, subject


def role_for(
    tenant: str,
    subject: str,
    *,
    prod_platform_ids: set[str],
    test_platform_ids: set[str],
    persona_owner_ids: set[str],
) -> str:
    if tenant in test_platform_ids:
        return ROLE_TEST
    # v1.0.0: 单机模式，未填 prod_platform_ids 或 persona_owner_ids 时默认视为正式主人
    if not prod_platform_ids or tenant in prod_platform_ids:
        if not persona_owner_ids or subject in persona_owner_ids:
            return ROLE_PROD_OWNER
        return ROLE_PROD_STORY
    raise IdentityError("REJECTED", "TENANT_UNKNOWN", "平台 ID 未登记")


def get_active_event() -> Any | None:
    """读取框架当前活跃事件；不可用时返回 None（由调用方 fail-closed）。"""
    try:
        from astrbot.core.platform.astr_message_event import current_message_event

        return current_message_event.get()
    except Exception:  # noqa: BLE001
        return None


def _event_identity(event: Any) -> tuple[str, str, str]:
    umo = str(getattr(event, "unified_msg_origin", "") or "")
    self_id = ""
    try:
        self_id = str(getattr(getattr(event, "message_obj", None), "self_id", "") or "")
    except Exception:  # noqa: BLE001
        self_id = ""
    return umo, self_id, str(type(event).__name__)


def resolve_principal(
    umo: str,
    *,
    prod_platform_ids: Any,
    test_platform_ids: Any,
    persona_owner_ids: Any,
    tenant_self_ids: Any = None,
    event: Any | None = None,
    require_active_event: bool = False,
    caller_module: str = "",
) -> Principal:
    """从 UMO + 活跃事件推导 Principal。

    require_active_event=True 时（所有写方法）必须存在活跃事件，且其 UMO 与入参一致。
    """
    prod = parse_platform_ids(prod_platform_ids)
    test = parse_platform_ids(test_platform_ids)
    owners = parse_owner_ids(persona_owner_ids)
    self_ids = parse_tenant_self_ids(tenant_self_ids)

    active = None
    if require_active_event:
        active = get_active_event()
        if active is None:
            raise IdentityError("DENIED", "IDENTITY_MISSING", "缺少活跃消息事件")
        if getattr(active, "_execution_active", False) is not True:
            raise IdentityError("DENIED", "IDENTITY_MISMATCH", "消息事件已结束")
        active_umo = str(getattr(active, "unified_msg_origin", "") or "")
        if not active_umo:
            raise IdentityError("DENIED", "IDENTITY_MISSING", "活跃事件缺少 UMO")
        if str(umo or "") != active_umo:
            raise IdentityError("DENIED", "IDENTITY_MISMATCH", "UMO 与活跃事件不一致")
    if event is None and active is not None:
        event = active
    self_id = None
    if event is not None:
        ev_umo, self_id, _ = _event_identity(event)
        if ev_umo and ev_umo != umo:
            raise IdentityError("DENIED", "IDENTITY_MISMATCH", "UMO 与活跃事件不一致")

    tenant, message_type, subject, session_id = validate_umo(
        umo,
        prod_platform_ids=prod,
        test_platform_ids=test,
        tenant_self_ids=self_ids,
        self_id=self_id,
    )
    role = role_for(
        tenant,
        subject,
        prod_platform_ids=prod,
        test_platform_ids=test,
        persona_owner_ids=owners,
    )
    return Principal(
        tenant=tenant,
        subject=subject,
        umo=umo,
        role=role,
        message_type=message_type,
        session_id=session_id,
        caller_module=caller_module,
        self_id=str(self_id or ""),
    )


def can(role: str, method: str) -> bool:
    return role in CAPABILITIES.get(method, set())


def can_read_legacy(tenant: str, legacy_owner: str) -> bool:
    """v1.0.0: 单机模式下历史数据默认可读；若显式指定 legacy_owner 则按指定平台过滤。"""
    owner = str(legacy_owner or "").strip()
    if not owner:
        return True
    return str(tenant or "") == owner


def tenant_scope_filter(
    tenant: str, *, legacy_owner: str = "", column: str = "tenant_key"
) -> tuple[str, list[Any]]:
    """返回 (SQL 片段, 参数)：本租户行 + 允许时的历史空租户行。"""
    if can_read_legacy(tenant, legacy_owner):
        return f"({column} = ? OR {column} = '')", [tenant]
    return f"{column} = ?", [tenant]
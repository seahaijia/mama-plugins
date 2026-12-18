"""Read-only stage rules from Memory formal scripts.

``script_id`` identifies a formal Memory script; ``story_id`` only identifies
the story space.  Story reads the script through the existing Memory service
channel and never scans a user-owned script directory.  This module verifies
the returned script identity, published status, revision and content hash,
extracts the current phase and matching stage section, and returns a bounded
block for the existing low-frequency reflection call.

The script remains the authority.  Story never writes the script, never copies
Memory's current persona document, and never stores a second persona authority.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from ..paths import validate_script_id

LOGGER = logging.getLogger(__name__)

MAX_RULE_CHARS = 30_000
PUBLISHED_STATUS = "published"
_SCRIPT_HASH_RE = re.compile(r"^[0-9a-f]{64}$")

# v1.2.5：阶段标记不再要求固定措辞。
# 1) 【当前阶段：X】 / 【当前阶段硬性锁死：X】 / 【当前阶段（任意修饰）：X】 都接受；
# 2) 没写「当前阶段」时，允许剧本开头整行的裸括号标题【X】，只要标题里能看出是哪个阶段。
_PHASE_RE = re.compile(r"【\s*当前阶段[^：:【】]{0,24}[：:]\s*([^】]+)】")
_PHASE_HEADING_RE = re.compile(r"^\s*【\s*([^【】]{1,60}?)\s*】\s*$")
_PHASE_HEADING_LINES = 30
_PHASE_KEYWORDS = ("第一阶段", "第二阶段", "初期", "中期", "缓和", "隐藏主线")
_NUM_HEADING_RE = re.compile(r"^\s*([一二三四五六七八九十]+)、\s*(.+?)\s*$")
_HIDDEN_RE = re.compile(r"^\s*隐藏主线([一二三四五])｜\s*(.+?)\s*$")


@dataclass(slots=True)
class StageRuleSet:
    status: str
    script_id: str
    phase: str
    text: str
    rule_ids: tuple[str, ...]
    source_hash: str
    reason: str = ""
    phase_source: str = ""
    verification_capability: str = "MODEL_ONLY"
    deterministic_result: str = ""
    deterministic_reason: str = ""
    deterministic_rules: tuple[Any, ...] = field(default_factory=tuple)
    identity_state: str = "OK"
    identity_source: str = ""
    identity_detail: str = ""
    script_title: str = ""
    revision: int = 0
    content_hash: str = ""
    script_status: str = ""
    version_changed: bool = False
    previous_revision: int = 0
    previous_content_hash: str = ""

    @property
    def available(self) -> bool:
        return self.status == "OK"


@dataclass(frozen=True, slots=True)
class StageVerification:
    kind: str
    reason: str
    rule_ids: tuple[str, ...]
    evidence: str
    script_id: str
    phase: str
    capability: str


@dataclass(slots=True)
class _Section:
    title: str
    text: str


@dataclass(frozen=True, slots=True)
class _ScriptRecord:
    script_id: str
    title: str
    revision: int
    content_hash: str
    status: str
    persona_source: str
    story_source: str
    version_changed: bool = False
    previous_revision: int = 0
    previous_content_hash: str = ""


def _extract_phase(persona_text: str) -> str:
    """从剧本提取当前阶段，尽量不挑措辞（v1.2.5）。"""
    text = str(persona_text or "")
    match = _PHASE_RE.search(text)
    if match:
        value = match.group(1).strip()
        if value:
            return value
    # 没写「当前阶段」前缀：只看剧本开头若干行的整行括号标题，并要求含阶段关键词。
    for line in text.splitlines()[:_PHASE_HEADING_LINES]:
        head = _PHASE_HEADING_RE.match(line)
        if not head:
            continue
        inner = head.group(1).strip()
        if inner and any(keyword in inner for keyword in _PHASE_KEYWORDS):
            return inner
    return ""


def _sections(text: str) -> list[_Section]:
    lines = text.splitlines()
    starts: list[tuple[int, str]] = []
    for index, line in enumerate(lines):
        match = _NUM_HEADING_RE.match(line)
        if match:
            starts.append((index, f"{match.group(1)}、{match.group(2).strip()}"))
    out: list[_Section] = []
    for pos, (start, title) in enumerate(starts):
        end = starts[pos + 1][0] if pos + 1 < len(starts) else len(lines)
        out.append(_Section(title=title, text="\n".join(lines[start:end]).strip()))
    return out


def _hidden_sections(text: str) -> list[_Section]:
    lines = text.splitlines()
    starts: list[tuple[int, str, str]] = []
    for index, line in enumerate(lines):
        match = _HIDDEN_RE.match(line)
        if match:
            starts.append((index, match.group(1), f"隐藏主线{match.group(1)}｜{match.group(2).strip()}"))
    out: list[_Section] = []
    for pos, (start, number, title) in enumerate(starts):
        end = starts[pos + 1][0] if pos + 1 < len(starts) else len(lines)
        out.append(_Section(title=title, text="\n".join(lines[start:end]).strip()))
    return out


def _find_section(sections: list[_Section], needle: str) -> _Section | None:
    for section in sections:
        if needle in section.title:
            return section
    return None


def _pick_sections(
    phase: str, sections: list[_Section], hidden: list[_Section]
) -> tuple[list[_Section], str]:
    if "隐藏主线" in phase:
        for section in hidden:
            match = re.match(r"隐藏主线([一二三四五])", phase)
            if match and section.title.startswith(f"隐藏主线{match.group(1)}｜"):
                return [section], ""
        return [], "HIDDEN_SECTION_NOT_FOUND"

    if "第二阶段" in phase:
        picked = [s for s in hidden if not s.title.startswith("隐藏主线一")]
        picked.append(_find_section(sections, "缓和期"))
        picked = [s for s in picked if s is not None]
        return picked, "" if picked else "SECOND_STAGE_NOT_FOUND"

    if "第一阶段" in phase:
        picked = [
            _find_section(sections, "初期适应"),
            _find_section(sections, "中期暗线"),
        ]
        picked.extend(s for s in hidden if s.title.startswith("隐藏主线一"))
        picked = [s for s in picked if s is not None]
        return picked, "" if picked else "FIRST_STAGE_NOT_FOUND"

    if "缓和" in phase:
        section = _find_section(sections, "缓和期")
        return ([section], "") if section else ([], "RECOVERY_SECTION_NOT_FOUND")

    if "初期" in phase or "工具化" in phase:
        section = _find_section(sections, "初期适应")
        return ([section], "") if section else ([], "EARLY_SECTION_NOT_FOUND")

    if "中期" in phase:
        section = _find_section(sections, "中期暗线")
        return ([section], "") if section else ([], "MIDDLE_SECTION_NOT_FOUND")

    for token in re.findall(r"[\u4e00-\u9fff]{2,}", phase):
        if token in {"关系", "阶段", "当前", "时期", "状态", "剧情", "人格", "规则", "评估", "工具化"}:
            continue
        for section in sections:
            if token in section.title:
                return [section], ""
    return [], "PHASE_SECTION_NOT_FOUND"


def _script_content_hash(data: dict[str, Any]) -> str:
    """Compute the same canonical hash contract as Memory's ScriptStore."""
    canonical = {
        "script_id": data.get("script_id"),
        "title": data.get("title"),
        "persona_source": data.get("persona_source"),
        "story_source": data.get("story_source"),
    }
    raw = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class StageRuleProvider:
    """Load stage rules from Memory's formal read-only ``get_script`` API."""

    def __init__(self, memory: Any, logger: logging.Logger | None = None) -> None:
        self._memory = memory
        self.logger = logger or LOGGER
        # Runtime-only record of the last successfully read version per script.
        # It is not persisted to Story's database or story meta.
        self._seen_versions: dict[str, tuple[int, str]] = {}

    @property
    def observed_versions(self) -> dict[str, tuple[int, str]]:
        return dict(self._seen_versions)

    def _normalize_request(self, script_id: Any, phase: str) -> tuple[str, StageRuleSet | None]:
        if script_id is None or (isinstance(script_id, str) and not script_id.strip()):
            return "", self._unavailable(
                "",
                phase,
                "SCRIPT_ID_MISSING",
                identity_state="UNAVAILABLE",
                identity_source="none",
                identity_detail="SCRIPT_ID_MISSING",
            )
        try:
            script = validate_script_id(script_id)
        except (TypeError, ValueError):
            return str(script_id or ""), self._unavailable(
                str(script_id or ""),
                phase,
                "SCRIPT_ID_INVALID",
                identity_state="INVALID_DECLARATION",
                identity_source="request",
                identity_detail="REQUEST_ID_INVALID",
            )
        return script, None

    def verify_script(self, script_id: str) -> StageRuleSet:
        """Verify one script through Memory without requiring a current phase."""
        script, error = self._normalize_request(script_id, "")
        if error is not None:
            return error
        record, read_error = self._read_script(script)
        if read_error is not None:
            return read_error
        assert record is not None
        phase = _extract_phase(record.persona_source)
        return StageRuleSet(
            status="OK",
            script_id=record.script_id,
            phase=phase,
            text="",
            rule_ids=(),
            source_hash="",
            reason="",
            phase_source="script" if phase else "",
            identity_state="OK",
            identity_source="memory",
            identity_detail="",
            script_title=record.title,
            revision=record.revision,
            content_hash=record.content_hash,
            script_status=record.status,
            version_changed=record.version_changed,
            previous_revision=record.previous_revision,
            previous_content_hash=record.previous_content_hash,
        )

    def load(self, script_id: str, phase_hint: str = "") -> StageRuleSet:
        hint = str(phase_hint or "").strip()
        script, error = self._normalize_request(script_id, hint)
        if error is not None:
            return error
        record, read_error = self._read_script(script)
        if read_error is not None:
            return read_error
        assert record is not None

        meta = {
            "title": record.title,
            "revision": record.revision,
            "content_hash": record.content_hash,
            "script_status": record.status,
            "version_changed": record.version_changed,
            "previous_revision": record.previous_revision,
            "previous_content_hash": record.previous_content_hash,
        }
        script_phase = _extract_phase(record.persona_source)
        phase = script_phase or hint
        if not phase:
            return self._unavailable(
                script,
                phase,
                "PHASE_MISSING",
                identity_state="OK",
                identity_source="memory",
                identity_detail="",
                **meta,
            )

        sections = _sections(record.story_source)
        hidden = _hidden_sections(record.story_source)
        picked, reason = _pick_sections(phase, sections, hidden)
        if not picked:
            return self._unavailable(
                script,
                phase,
                reason or "PHASE_SECTION_NOT_FOUND",
                identity_state="OK",
                identity_source="memory",
                identity_detail="",
                **meta,
            )

        parts = [f"【当前阶段】{phase}"]
        for section in picked:
            parts.append(section.text)
        text = "\n\n".join(parts).strip()
        status = "OK"
        if len(text) > MAX_RULE_CHARS:
            text = text[:MAX_RULE_CHARS].rstrip()
            status = "PARTIAL"
            reason = "RULE_TEXT_TRUNCATED"
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        return StageRuleSet(
            status=status,
            script_id=script,
            phase=phase,
            text=text,
            rule_ids=tuple(section.title for section in picked),
            source_hash=digest,
            reason=reason,
            phase_source="script" if script_phase else "plot",
            identity_state="OK",
            identity_source="memory",
            identity_detail="",
            script_title=record.title,
            revision=record.revision,
            content_hash=record.content_hash,
            script_status=record.status,
            version_changed=record.version_changed,
            previous_revision=record.previous_revision,
            previous_content_hash=record.previous_content_hash,
        )

    @staticmethod
    def _map_error_code(code: str, reason_code: str) -> str:
        if code in {
            "SCRIPT_NOT_FOUND",
            "SCRIPT_NOT_PUBLISHED",
            "SCRIPT_INCOMPLETE",
            "SCRIPT_ID_MISMATCH",
            "SCRIPT_INTEGRITY_ERROR",
            "SERVICE_UNAVAILABLE",
            "SCRIPT_INVALID_RESPONSE",
            "DENIED",
            "INVALID_HANDLE",
        }:
            return code
        if code == "UNAVAILABLE":
            return "SERVICE_UNAVAILABLE"
        if code == "INVALID_ARGUMENT":
            if reason_code == "SCRIPT_ID_INVALID":
                return "SCRIPT_ID_INVALID"
            return "INVALID_ARGUMENT"
        return code or "MEMORY_ERROR"

    def _call_get_script(self, script: str) -> tuple[Any, StageRuleSet | None]:
        if self._memory is None:
            return None, self._unavailable(
                script,
                "",
                "SERVICE_UNAVAILABLE",
                identity_state="UNAVAILABLE",
                identity_source="memory",
                identity_detail="MEMORY_CLIENT_MISSING",
            )
        try:
            getter = getattr(self._memory, "get_script", None)
            if callable(getter):
                return getter(script), None
            return self._memory.call("get_script", script), None
        except Exception as exc:
            self.logger.warning("Memory get_script call failed", exc_info=True)
            return None, self._unavailable(
                script,
                "",
                "SERVICE_UNAVAILABLE",
                identity_state="UNAVAILABLE",
                identity_source="memory",
                identity_detail=f"MEMORY_CALL_FAILED:{type(exc).__name__}",
            )

    def _read_script(self, script: str) -> tuple[_ScriptRecord | None, StageRuleSet | None]:
        envelope, call_error = self._call_get_script(script)
        if call_error is not None:
            return None, call_error
        if not isinstance(envelope, dict):
            return None, self._unavailable(
                script,
                "",
                "SCRIPT_INVALID_RESPONSE",
                identity_state="UNAVAILABLE",
                identity_source="memory",
                identity_detail="ENVELOPE_NOT_OBJECT",
            )

        code = str(envelope.get("code") or "")
        reason_code = str(envelope.get("reason_code") or "")
        if code != "OK":
            reason = self._map_error_code(code, reason_code)
            detail = f"code={code}"
            if reason_code:
                detail = f"{detail};reason_code={reason_code}"
            return None, self._unavailable(
                script,
                "",
                reason,
                identity_state="UNAVAILABLE",
                identity_source="memory",
                identity_detail=detail,
            )

        data = envelope.get("data")
        if data is None:
            return None, self._unavailable(
                script,
                "",
                "SCRIPT_INCOMPLETE",
                identity_state="UNAVAILABLE",
                identity_source="memory",
                identity_detail="DATA_MISSING",
            )
        if not isinstance(data, dict):
            return None, self._unavailable(
                script,
                "",
                "SCRIPT_INVALID_RESPONSE",
                identity_state="UNAVAILABLE",
                identity_source="memory",
                identity_detail="DATA_NOT_OBJECT",
            )

        required = (
            "script_id",
            "title",
            "revision",
            "content_hash",
            "persona_source",
            "story_source",
            "status",
        )
        missing = [key for key in required if key not in data]
        if missing:
            return None, self._unavailable(
                script,
                "",
                "SCRIPT_INCOMPLETE",
                identity_state="UNAVAILABLE",
                identity_source="memory",
                identity_detail=f"MISSING_FIELDS={','.join(missing)}",
            )

        returned_id = data.get("script_id")
        if not isinstance(returned_id, str) or not returned_id.strip():
            return None, self._unavailable(
                script,
                "",
                "SCRIPT_INCOMPLETE",
                identity_state="UNAVAILABLE",
                identity_source="memory",
                identity_detail="RETURNED_SCRIPT_ID_EMPTY",
            )
        if returned_id != script:
            return None, self._unavailable(
                script,
                "",
                "SCRIPT_ID_MISMATCH",
                identity_state="UNAVAILABLE",
                identity_source="memory",
                identity_detail=f"returned={returned_id};requested={script}",
            )

        status = data.get("status")
        if status != PUBLISHED_STATUS:
            return None, self._unavailable(
                script,
                "",
                "SCRIPT_NOT_PUBLISHED",
                identity_state="OK",
                identity_source="memory",
                identity_detail=f"status={status!r}",
            )

        title = data.get("title")
        if not isinstance(title, str) or not title.strip():
            return None, self._unavailable(
                script,
                "",
                "SCRIPT_INCOMPLETE",
                identity_state="OK",
                identity_source="memory",
                identity_detail="TITLE_MISSING",
            )

        persona_source = data.get("persona_source")
        if not isinstance(persona_source, str) or not persona_source.strip():
            return None, self._unavailable(
                script,
                "",
                "SCRIPT_INCOMPLETE",
                identity_state="OK",
                identity_source="memory",
                identity_detail="PERSONA_SOURCE_MISSING",
            )
        story_source = data.get("story_source")
        if not isinstance(story_source, str) or not story_source.strip():
            return None, self._unavailable(
                script,
                "",
                "SCRIPT_INCOMPLETE",
                identity_state="OK",
                identity_source="memory",
                identity_detail="STORY_SOURCE_MISSING",
            )

        revision = data.get("revision")
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
            return None, self._unavailable(
                script,
                "",
                "SCRIPT_INCOMPLETE",
                identity_state="OK",
                identity_source="memory",
                identity_detail=f"REVISION_INVALID={revision!r}",
            )

        content_hash = data.get("content_hash")
        if not isinstance(content_hash, str) or not _SCRIPT_HASH_RE.fullmatch(content_hash):
            return None, self._unavailable(
                script,
                "",
                "SCRIPT_INTEGRITY_ERROR",
                identity_state="OK",
                identity_source="memory",
                identity_detail="CONTENT_HASH_FORMAT_INVALID",
            )
        expected_hash = _script_content_hash(
            {
                "script_id": returned_id,
                "title": title,
                "persona_source": persona_source,
                "story_source": story_source,
            }
        )
        if content_hash != expected_hash:
            return None, self._unavailable(
                script,
                "",
                "SCRIPT_INTEGRITY_ERROR",
                identity_state="OK",
                identity_source="memory",
                identity_detail=f"expected={expected_hash};returned={content_hash}",
            )

        changed, previous_revision, previous_hash = self._record_version(
            script, revision, content_hash, title
        )
        return (
            _ScriptRecord(
                script_id=script,
                title=title,
                revision=revision,
                content_hash=content_hash,
                status=PUBLISHED_STATUS,
                persona_source=persona_source,
                story_source=story_source,
                version_changed=changed,
                previous_revision=previous_revision,
                previous_content_hash=previous_hash,
            ),
            None,
        )

    def _record_version(
        self, script_id: str, revision: int, content_hash: str, title: str
    ) -> tuple[bool, int, str]:
        previous = self._seen_versions.get(script_id)
        if previous is None:
            self._seen_versions[script_id] = (revision, content_hash)
            self.logger.info(
                "script read from Memory: script_id=%s title=%s revision=%s content_hash=%s",
                script_id,
                title,
                revision,
                content_hash,
            )
            return False, 0, ""
        previous_revision, previous_hash = previous
        if previous == (revision, content_hash):
            self.logger.info(
                "script read from Memory: script_id=%s title=%s revision=%s content_hash=%s",
                script_id,
                title,
                revision,
                content_hash,
            )
            return False, previous_revision, previous_hash
        self._seen_versions[script_id] = (revision, content_hash)
        self.logger.warning(
            "script version changed: script_id=%s old_revision=%s new_revision=%s old_hash=%s new_hash=%s",
            script_id,
            previous_revision,
            revision,
            previous_hash,
            content_hash,
        )
        return True, previous_revision, previous_hash

    def _unavailable(
        self,
        script_id: str,
        phase: str,
        reason: str,
        *,
        identity_state: str = "UNAVAILABLE",
        identity_source: str = "memory",
        identity_detail: str = "",
        title: str = "",
        revision: int = 0,
        content_hash: str = "",
        script_status: str = "",
        version_changed: bool = False,
        previous_revision: int = 0,
        previous_content_hash: str = "",
    ) -> StageRuleSet:
        return StageRuleSet(
            status="UNAVAILABLE",
            script_id=script_id,
            phase=phase,
            text="",
            rule_ids=(),
            source_hash="",
            reason=reason,
            verification_capability="UNAVAILABLE",
            identity_state=identity_state,
            identity_source=identity_source,
            identity_detail=identity_detail,
            script_title=title,
            revision=revision,
            content_hash=content_hash,
            script_status=script_status,
            version_changed=version_changed,
            previous_revision=previous_revision,
            previous_content_hash=previous_content_hash,
        )


def _normalize(value: str) -> str:
    return "".join(str(value or "").split())


def evaluate_stage_rule(
    rule_set: StageRuleSet | None, check: Any, evidence: Any
) -> StageVerification:
    """Classify the result honestly.

    Model output is only ``MODEL_*``.  ``DETERMINISTIC_PASS`` requires a local
    deterministic rule execution result on the rule set; natural-language
    scripts never set one.
    """
    if rule_set is None:
        return StageVerification("UNAVAILABLE", "RULE_SET_MISSING", (), "", "", "", "UNAVAILABLE")
    if not rule_set.available:
        return StageVerification(
            "UNAVAILABLE",
            rule_set.reason or "RULE_SET_UNAVAILABLE",
            rule_set.rule_ids,
            "",
            rule_set.script_id,
            rule_set.phase,
            rule_set.verification_capability,
        )

    deterministic = str(rule_set.deterministic_result or "").upper()
    if deterministic == "PASS":
        return StageVerification(
            "DETERMINISTIC_PASS",
            rule_set.deterministic_reason or "本地确定性规则全部通过",
            rule_set.rule_ids,
            "",
            rule_set.script_id,
            rule_set.phase,
            "DETERMINISTIC",
        )
    if deterministic in {"CONFLICT", "FAIL", "VIOLATION"}:
        return StageVerification(
            "DETERMINISTIC_CONFLICT",
            rule_set.deterministic_reason or "本地确定性规则未通过",
            rule_set.rule_ids,
            "",
            rule_set.script_id,
            rule_set.phase,
            "DETERMINISTIC",
        )
    if deterministic == "UNAVAILABLE":
        return StageVerification(
            "UNAVAILABLE",
            rule_set.deterministic_reason or "确定性规则无法执行",
            rule_set.rule_ids,
            "",
            rule_set.script_id,
            rule_set.phase,
            "DETERMINISTIC",
        )

    verdict = str(check or "").strip().lower()
    if verdict in {"conflict", "冲突", "violate", "violation"}:
        return StageVerification(
            "MODEL_CONFLICT",
            "模型判定与当前阶段规则冲突",
            rule_set.rule_ids,
            str(evidence or "").strip(),
            rule_set.script_id,
            rule_set.phase,
            "MODEL_ONLY",
        )
    if verdict in {"unknown", "不确定", "unavailable", "不可用"}:
        return StageVerification(
            "MODEL_UNKNOWN",
            "模型无法确定是否与当前阶段规则冲突",
            rule_set.rule_ids,
            str(evidence or "").strip(),
            rule_set.script_id,
            rule_set.phase,
            "MODEL_ONLY",
        )
    if verdict not in {"pass", "通过", "ok"}:
        return StageVerification(
            "MODEL_UNKNOWN",
            "缺少有效的阶段规则判定",
            rule_set.rule_ids,
            str(evidence or "").strip(),
            rule_set.script_id,
            rule_set.phase,
            "MODEL_ONLY",
        )

    quote = _normalize(str(evidence or "").strip().strip('"“”\'‘’'))
    if not quote:
        return StageVerification("MODEL_UNKNOWN", "缺少阶段规则原文引用", rule_set.rule_ids, "", rule_set.script_id, rule_set.phase, "MODEL_ONLY")
    if len(quote) < 12:
        return StageVerification("MODEL_UNKNOWN", "阶段规则引用过短，不足以证明已核对规则", rule_set.rule_ids, "", rule_set.script_id, rule_set.phase, "MODEL_ONLY")
    if quote in {_normalize(rule_id) for rule_id in rule_set.rule_ids}:
        return StageVerification("MODEL_UNKNOWN", "仅引用了阶段标题，未引用具体规则", rule_set.rule_ids, "", rule_set.script_id, rule_set.phase, "MODEL_ONLY")
    if quote not in _normalize(rule_set.text):
        return StageVerification("MODEL_UNKNOWN", "阶段规则引用未在已加载的规则原文中找到", rule_set.rule_ids, "", rule_set.script_id, rule_set.phase, "MODEL_ONLY")
    return StageVerification(
        "MODEL_PASS",
        "模型辅助判断通过，不是确定性通过",
        rule_set.rule_ids,
        quote,
        rule_set.script_id,
        rule_set.phase,
        "MODEL_ONLY",
    )
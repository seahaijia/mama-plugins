"""文本处理：归一化、切片、关键词评分、宽松 JSON 解析等。"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from datetime import datetime
from typing import Any

_PUNCT_RE = re.compile(r"[\s\u3000!-\/:-@\[-`{-~，。！？；：、“”‘’（）《》【】…—～·]+")
_SENTENCE_RE = re.compile(r"(?<=[。！？!?；;\n])")

# v0.4.7：事件池的纯标题式元信息行（「触发时机：」「剧情方向：」等）。
_EVENT_META_RE = re.compile(
    r"^(?:触发时机|触发条件|触发|前置条件|前置事件|条件|剧情方向|事件类型|类型|"
    r"适用场景|场景|关键词|标签|备注|时间线)[：:]\s*(.*)$"
)


def strip_event_meta_lines(text: str) -> str:
    """去掉长度不超过 16 字的纯标题式元信息行，保留实际正文。"""
    kept: list[str] = []
    for line in str(text or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        match = _EVENT_META_RE.match(stripped)
        if match and len(stripped) <= 16:
            continue
        kept.append(line.rstrip())
    return "\n".join(kept).strip()

_NEGATIVE_PATTERNS = (
    "不喜欢",
    "不爱",
    "讨厌",
    "不想",
    "不要",
    "不再",
    "不打算",
    "戒了",
    "受不了",
    "害怕",
    "怕",
    "反感",
    "拒绝",
)
_POSITIVE_PATTERNS = (
    "喜欢",
    "爱喝",
    "爱吃",
    "爱看",
    "想要",
    "想",
    "要",
    "习惯",
    "每天",
    "总是",
    "一直",
)
_OBJECT_MARKERS = (
    "不喜欢",
    "不爱",
    "喜欢",
    "爱喝",
    "爱吃",
    "爱看",
    "讨厌",
    "习惯",
    "每天",
    "一直",
    "想",
    "要",
)


def nfkc(text: str) -> str:
    return unicodedata.normalize("NFKC", str(text or ""))


def normalize_text(text: str) -> str:
    """用于去重/关键词比对的归一化文本（不用于展示）。"""
    value = nfkc(text).lower()
    return _PUNCT_RE.sub("", value)


def content_hash(text: str) -> str:
    return hashlib.sha256(normalize_text(text).encode("utf-8")).hexdigest()


def sha1_short(*parts: str, length: int = 16) -> str:
    h = hashlib.sha1()
    for part in parts:
        h.update(str(part or "").encode("utf-8", "replace"))
        h.update(b"\x1f")
    return h.hexdigest()[:length]


def chunk_uid(doc_id: str, content_hash: str, ordinal: int) -> str:
    """片段稳定标识（v0.3.1）：sha1(f"{doc_id}|{content_hash}|{ordinal}")[:16]。

    - 确定性派生，无随机源，迁移/重建可重复执行；
    - ordinal 是同一 content_hash 在本文档中的出现序号（从 0），
      同文片段增删会使后续 UID 漂移 —— UID 只作引用标识，
      绝不参与授权判定（授权继承只看 content_hash 匹配 + 最保守值）。
    """
    raw = f"{doc_id}|{content_hash}|{int(ordinal)}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def char_ngrams(text: str, n: int = 2) -> set[str]:
    value = normalize_text(text)
    if len(value) < n:
        return {value} if value else set()
    return {value[i : i + n] for i in range(len(value) - n + 1)}


def keyword_score(query: str, document: str) -> float:
    """0~1 的关键词/字面重合分，仅作为向量检索的辅助。"""
    q_norm = normalize_text(query)
    d_norm = normalize_text(document)
    if not q_norm or not d_norm:
        return 0.0

    q_bigram = char_ngrams(q_norm, 2)
    d_bigram = char_ngrams(d_norm, 2)
    bigram = 0.0
    if q_bigram and d_bigram:
        bigram = len(q_bigram & d_bigram) / max(1, len(q_bigram))

    q_chars = set(q_norm)
    d_chars = set(d_norm)
    char = len(q_chars & d_chars) / max(1, len(q_chars))

    # 完整短语命中给一点额外奖励。
    bonus = 1.0 if len(q_norm) >= 4 and q_norm in d_norm else 0.0
    return min(1.0, 0.55 * bigram + 0.35 * char + 0.10 * bonus)


def split_sentences(text: str) -> list[str]:
    value = str(text or "").strip()
    if not value:
        return []
    parts = [p.strip() for p in _SENTENCE_RE.split(value) if p.strip()]
    return parts or [value]


def split_chunks(
    text: str,
    max_chars: int = 320,
    overlap: int = 60,
) -> list[str]:
    """按段落/句子切片，带少量重叠，保证语义完整。"""
    value = str(text or "").strip()
    if not value:
        return []
    max_chars = max(80, int(max_chars))
    overlap = max(0, min(int(overlap), max_chars // 2))

    paragraphs = [p.strip() for p in re.split(r"\n{2,}", value) if p.strip()]
    units: list[str] = []
    for para in paragraphs:
        if len(para) <= max_chars:
            units.append(para)
            continue
        for sentence in split_sentences(para):
            if len(sentence) <= max_chars:
                units.append(sentence)
            else:
                for i in range(0, len(sentence), max_chars - overlap):
                    piece = sentence[i : i + max_chars]
                    if piece.strip():
                        units.append(piece.strip())

    chunks: list[str] = []
    current = ""
    for unit in units:
        if not current:
            current = unit
        elif len(current) + 1 + len(unit) <= max_chars:
            current = f"{current}\n{unit}"
        else:
            chunks.append(current.strip())
            tail = current[-overlap:] if overlap else ""
            current = f"{tail}\n{unit}".strip() if tail else unit
    if current.strip():
        chunks.append(current.strip())

    # 过滤纯空白/重复块
    seen: set[str] = set()
    result: list[str] = []
    for chunk in chunks:
        key = normalize_text(chunk)
        if not key or key in seen:
            continue
        seen.add(key)
        result.append(chunk)
    return result


def truncate_text(text: str, max_chars: int, suffix: str = "……（已截断）") -> str:
    value = str(text or "")
    max_chars = max(0, int(max_chars))
    if len(value) <= max_chars:
        return value
    if max_chars <= len(suffix):
        return value[:max_chars]
    cut = value[: max_chars - len(suffix)]
    # 尽量在段落或句末截断
    for sep in ("\n\n", "\n", "。", "！", "？", "；", "，"):
        idx = cut.rfind(sep)
        if idx >= max_chars * 0.55:
            cut = cut[: idx + len(sep)]
            break
    return cut.rstrip() + suffix


def parse_json_loose(raw: str) -> Any:
    """尽最大努力解析模型返回的 JSON。"""
    text = str(raw or "").strip()
    if not text:
        raise ValueError("empty json")
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*```$", "", text).strip()

    candidates = [text]
    first_obj = text.find("{")
    last_obj = text.rfind("}")
    if first_obj != -1 and last_obj > first_obj:
        candidates.append(text[first_obj : last_obj + 1])
    first_arr = text.find("[")
    last_arr = text.rfind("]")
    if first_arr != -1 and last_arr > first_arr:
        candidates.append(text[first_arr : last_arr + 1])

    last_error: Exception | None = None
    for candidate in candidates:
        for attempt in (candidate, re.sub(r",\s*([}\]])", r"\1", candidate)):
            try:
                return json.loads(attempt)
            except Exception as exc:  # noqa: BLE001
                last_error = exc
    raise ValueError(f"invalid json: {last_error}")


def polarity(text: str) -> int:
    value = normalize_text(text)
    neg = sum(1 for p in _NEGATIVE_PATTERNS if normalize_text(p) in value)
    pos = sum(1 for p in _POSITIVE_PATTERNS if normalize_text(p) in value)
    if neg > pos:
        return -1
    if pos > neg:
        return 1
    return 0


def object_phrase(text: str) -> str:
    """提取“喜欢/讨厌/习惯……”后面的对象短语，用于冲突判断。"""
    value = str(text or "")
    for marker in _OBJECT_MARKERS:
        idx = value.find(marker)
        if idx != -1:
            return normalize_text(value[idx + len(marker) :])[:60]
    return ""


def same_object(a: str, b: str) -> bool:
    obj_a = object_phrase(a)
    obj_b = object_phrase(b)
    if not obj_a or not obj_b:
        return False
    if obj_a in obj_b or obj_b in obj_a:
        return True
    grams_a = char_ngrams(obj_a, 2)
    grams_b = char_ngrams(obj_b, 2)
    if not grams_a or not grams_b:
        return False
    return len(grams_a & grams_b) / min(len(grams_a), len(grams_b)) >= 0.5


def parse_datetime(value: str) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    text = text.replace("Z", "+00:00")
    candidates = [
        text,
        text.replace("/", "-"),
        text.replace("年", "-").replace("月", "-").replace("日", ""),
    ]
    for candidate in candidates:
        try:
            return datetime.fromisoformat(candidate)
        except ValueError:
            continue
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d", "%Y-%m", "%Y"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def human_time(iso_text: str | None) -> str:
    dt = parse_datetime(iso_text or "")
    if not dt:
        return str(iso_text or "时间不明")
    return dt.strftime("%Y-%m-%d %H:%M")


def estimate_tokens(text: str) -> int:
    """粗略 token 估算：中文按 1 字≈1 token，英文按 4 字符≈1 token。"""
    value = str(text or "")
    chinese = len(re.findall(r"[\u4e00-\u9fff]", value))
    others = len(re.sub(r"[\u4e00-\u9fff]", "", value))
    return chinese + max(1, others // 4)

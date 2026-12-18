"""Text helpers shared by the P1-A growth layer.

The hash function is a byte-for-byte reimplementation of the Memory plugin's
``core/textutil.content_hash``.  Story never imports Memory internals; keeping
the algorithm here is the only way to produce a ``before_hash`` that Memory will
accept.  A fixed-vector test guards this coupling.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from datetime import datetime, timezone
from typing import Any

_PUNCT_RE = re.compile(
    r"[\s\u3000!-\/:-@\[-`{-~，。！？；：、“”‘’（）《》【】…—～·]+"
)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def nfkc(text: str) -> str:
    return unicodedata.normalize("NFKC", str(text or ""))


def normalize_text(text: str) -> str:
    """Memory-compatible normalization used only for hashing."""
    return _PUNCT_RE.sub("", nfkc(text).lower())


def content_hash(text: str) -> str:
    return hashlib.sha256(normalize_text(text).encode("utf-8")).hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()


def sha8(text: str) -> str:
    return sha256_text(text)[:8]


def truncate(text: str, limit: int = 300) -> tuple[str, bool]:
    value = str(text or "")
    if len(value) <= limit:
        return value, False
    return value[:limit].rstrip() + "…", True


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def payload_hash(payload: dict[str, Any]) -> str:
    return sha256_text(canonical_json(payload))


def extract_json_object(text: str) -> dict[str, Any] | None:
    """Extract the first JSON object from a model response.

    Models occasionally wrap JSON in ```json fences or add a short preamble.
    This parser is deliberately strict about the object itself and returns
    ``None`` rather than guessing a partial result.
    """
    raw = str(text or "").strip()
    if not raw:
        return None
    if raw.startswith("```"):
        lines = raw.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        raw = "\n".join(lines).strip()
    start = raw.find("{")
    end = raw.rfind("}")
    if start < 0 or end <= start:
        return None
    candidate = raw[start : end + 1]
    try:
        value = json.loads(candidate)
    except Exception:
        return None
    return value if isinstance(value, dict) else None
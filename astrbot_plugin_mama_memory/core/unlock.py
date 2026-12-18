"""v0.4.0 剧情结束后的自动解锁。

职责边界：
- 只读设定片段与向量，不重新切片、不重新嵌向量、不改片段 ID；
- 只把「当前解析为 gated」的片段写成显式 known，不引入第三种知情状态；
- 不读写 documents.knowledge_policy，不碰锚点、核心人格与事件池（默认）；
- 全程 fail-closed：契约不全、缓存不可信、判定失败、写入失败，一律不解锁。
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable

from .constants import (
    UNLOCK_JUDGE_TEXT_CHARS,
    UNLOCK_MAX_ATTEMPTS,
    UNLOCK_MAX_SEGMENTS,
    UNLOCK_MAX_TEXT_CHARS,
    UNLOCK_MIN_TEXT_CHARS,
    UNLOCK_SEGMENT_CHARS,
    UNLOCK_SOURCE_CODES,
    UNLOCK_STALE_RUN_SECONDS,
)
from .db import Database
from .paths import atomic_write_text
from .setting_index import SettingIndex, _paragraphs
from .settings import Settings
from .textutil import (
    normalize_text,
    now_iso,
    parse_json_loose,
    sha1_short,
    truncate_text,
)

ProviderGetter = Callable[[str], Awaitable[Any]]

_PLOT_ID_RE = re.compile(r"^[A-Za-z0-9:_.\-]{1,200}$")
_ALLOWED_FROM = {"active", "pending", "manual"}


@dataclass
class PlotSignal:
    plot_id: str
    session: str | None
    source: str
    text: str
    text_hash: str
    truncated: bool = False


def validate_signal(payload: Any) -> tuple[PlotSignal | None, str]:
    """校验剧情结束契约。任何一项不满足都拒收，绝不猜测「应该结束了」。"""
    if not isinstance(payload, dict):
        return None, "payload_not_object"
    try:
        schema = int(payload.get("schema") or 0)
    except (TypeError, ValueError):
        schema = 0
    if schema != 1:
        return None, "schema_unsupported"
    plot_id = str(payload.get("plot_id") or "").strip()
    if not _PLOT_ID_RE.match(plot_id):
        return None, "plot_id_invalid"
    source = str(payload.get("source") or "").strip()
    if source not in UNLOCK_SOURCE_CODES:
        return None, "source_invalid"
    evidence = payload.get("completion_evidence")
    if not isinstance(evidence, dict):
        return None, "completion_evidence_missing"
    if str(evidence.get("to_status") or "") != "completed":
        return None, "plot_not_completed"
    if str(evidence.get("from_status") or "") not in _ALLOWED_FROM:
        return None, "completion_from_status_invalid"
    text = str(payload.get("text") or "").strip()
    if len(text) < UNLOCK_MIN_TEXT_CHARS:
        return None, "text_too_short"

    truncated = False
    if len(text) > UNLOCK_MAX_TEXT_CHARS:
        text = text[:UNLOCK_MAX_TEXT_CHARS]
        truncated = True

    digest = sha1_short(normalize_text(text))
    declared = str(payload.get("text_hash") or "").strip()
    if declared and declared != digest:
        return None, "text_hash_mismatch"

    return (
        PlotSignal(
            plot_id=plot_id,
            session=str(payload.get("session") or "").strip() or None,
            source=source,
            text=text,
            text_hash=digest,
            truncated=truncated,
        ),
        "",
    )


def split_plot_text(text: str) -> tuple[list[str], bool]:
    """按段落切分剧情文本；超长段落硬切，超量段落截断（标记 truncated）。"""
    blocks = _paragraphs(str(text or "").splitlines())
    segments: list[str] = []
    truncated = False
    for block in blocks:
        value = block.strip()
        if not value:
            continue
        while value:
            if len(segments) >= UNLOCK_MAX_SEGMENTS:
                truncated = True
                break
            segments.append(value[:UNLOCK_SEGMENT_CHARS])
            value = value[UNLOCK_SEGMENT_CHARS:]
        if truncated:
            break
    return segments[:UNLOCK_MAX_SEGMENTS], truncated


def ngram_shared(left_text: str, right_text: str, size: int = 2) -> int:
    left = normalize_text(left_text)
    right = normalize_text(right_text)
    if len(left) < size or len(right) < size:
        return 0
    grams = {left[i : i + size] for i in range(len(left) - size + 1)}
    return sum(1 for gram in grams if gram in right)


def ngram_overlap(quote: str, chunk_text: str, size: int = 2) -> float:
    """quote 的归一化 n-gram 有多少比例出现在片段文本里。

    用来挡住「只出现了同一个名词」的假阳性：剧情提到「幼儿园」，
    并不等于揭示了「七岁汇演被当众批评」。
    """
    left = normalize_text(quote)
    if len(left) < size:
        return 0.0
    grams = {left[i : i + size] for i in range(len(left) - size + 1)}
    if not grams:
        return 0.0
    right = normalize_text(chunk_text)
    hit = sum(1 for gram in grams if gram in right)
    return hit / len(grams)


def verify_quote(quote: str, plot_norm: str, *, min_chars: int = 8) -> tuple[bool, str]:
    """第一道：依据必须原样出现在剧情文本里（防模型编造依据）。"""
    value = normalize_text(quote)
    if len(value) < min_chars:
        return False, "quote_too_short"
    if value not in plot_norm:
        return False, "quote_not_found"
    return True, ""


def verify_fact(
    fact: str,
    chunk_text: str,
    *,
    min_overlap: float,
    min_chars: int = 8,
    min_shared: int = 6,
) -> tuple[bool, str]:
    """第二道：模型复述的「被确认的具体事实」必须与片段本身字面吻合。

    只出现同一个名词（如「幼儿园」）凑不出与片段重合的事实描述，
    因此这一道能挡住「宽泛相似就解锁整段」。比值与绝对命中数同时要求，
    避免短句靠两个字的巧合拿到高比例。
    """
    value = str(fact or "").strip()
    if len(normalize_text(value)) < min_chars:
        return False, "fact_too_short"
    shared = ngram_shared(value, chunk_text)
    overlap = ngram_overlap(value, chunk_text)
    if shared < min_shared:
        return False, f"fact_shared_too_few:{shared}"
    if overlap < min_overlap:
        return False, f"fact_overlap_too_low:{overlap:.2f}"
    return True, ""


class UnlockService:
    def __init__(
        self,
        db: Database,
        settings: Settings,
        setting_index: SettingIndex,
        provider_getter: ProviderGetter,
        data_dir: Any,
    ) -> None:
        self.db = db
        self.settings = settings
        self.setting_index = setting_index
        self.provider_getter = provider_getter
        self.data_dir = data_dir
        self.inbox_dir = data_dir / "plot_inbox"
        self.runs_dir = data_dir / "plot_runs"
        self._inflight: set[str] = set()

    # ---------- 信号入口 ----------
    def has_pending(self) -> bool:
        """每轮只做一次目录枚举；不读正文、不做匹配。"""
        try:
            if not self.inbox_dir.exists():
                return False
            for entry in self.inbox_dir.iterdir():
                if entry.suffix == ".json":
                    return True
        except Exception:
            return False
        return False

    async def consume_inbox(self) -> list[dict[str, Any]]:
        """消费 inbox 中的全部信号文件（处理后立即归档/删除）。"""
        results: list[dict[str, Any]] = []
        if not self.inbox_dir.exists():
            return results
        for path in sorted(self.inbox_dir.glob("*.json")):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except Exception as exc:  # noqa: BLE001
                results.append({"status": "rejected", "error": f"bad_json: {exc}"})
                self._archive(path, ok=False)
                continue
            try:
                result = await self.handle_payload(payload)
            except Exception as exc:  # noqa: BLE001
                result = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"}
            results.append(result)
            self._archive(path, ok=result.get("status") in ("done", "duplicate", "skipped"))
        return results

    def _archive(self, path, *, ok: bool) -> None:
        try:
            target_dir = self.runs_dir / ("inbox_failed" if not ok else "inbox_done")
            target_dir.mkdir(parents=True, exist_ok=True)
            path.replace(target_dir / path.name)
        except Exception:
            try:
                path.unlink(missing_ok=True)
            except Exception:
                pass

    async def handle_payload(self, payload: Any) -> dict[str, Any]:
        signal, error = validate_signal(payload)
        if signal is None:
            await self._record_rejected(payload, error)
            return {"status": "rejected", "error": error}
        return await self._handle_signal(signal)

    async def _record_rejected(self, payload: Any, error: str) -> None:
        try:
            plot_id = str((payload or {}).get("plot_id") or "unknown")[:200] or "unknown"
            run_key = sha1_short("rejected", plot_id, error, now_iso())[:16]
            self.db.claim_unlock_run(
                run_key,
                plot_id,
                session=str((payload or {}).get("session") or "") or None,
                source=str((payload or {}).get("source") or "api"),
                text_hash="",
                text_path=None,
                text_chars=0,
            )
            self.db.update_unlock_run(
                run_key, status="rejected", error=error, finished_at=now_iso()
            )
        except Exception:
            pass

    async def _handle_signal(self, signal: PlotSignal) -> dict[str, Any]:
        run_key = sha1_short(signal.plot_id, signal.text_hash)[:16]
        existing = self.db.get_unlock_run(run_key)
        if existing:
            status = str(existing.get("status") or "")
            if status in ("done", "skipped", "rejected"):
                return {
                    "status": "duplicate",
                    "run_key": run_key,
                    "unlocked": int(existing.get("unlocked") or 0),
                }
            if status == "running" and run_key in self._inflight:
                return {"status": "duplicate", "run_key": run_key, "unlocked": 0}

        if not self.db.claim_unlock_run(
            run_key,
            signal.plot_id,
            session=signal.session,
            source=signal.source,
            text_hash=signal.text_hash,
            text_path=str(self.runs_dir / f"{run_key}.txt"),
            text_chars=len(signal.text),
            truncated=signal.truncated,
        ):
            existing = self.db.get_unlock_run(run_key)
            return {
                "status": "duplicate",
                "run_key": run_key,
                "unlocked": int((existing or {}).get("unlocked") or 0),
            }

        try:
            self.runs_dir.mkdir(parents=True, exist_ok=True)
            atomic_write_text(self.runs_dir / f"{run_key}.txt", signal.text)
        except Exception:
            pass
        return await self._execute(run_key, signal)

    async def _execute(
        self,
        run_key: str,
        signal: PlotSignal,
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        run = self.db.get_unlock_run(run_key) or {}
        attempts = int(run.get("attempts") or 0) + 1
        if attempts > UNLOCK_MAX_ATTEMPTS and not force:
            self.db.update_unlock_run(
                run_key,
                status="failed",
                attempts=attempts,
                error="max_attempts_exceeded",
                finished_at=now_iso(),
            )
            return {"status": "failed", "run_key": run_key, "error": "max_attempts"}

        self._inflight.add(run_key)
        self.db.update_unlock_run(
            run_key, status="running", attempts=attempts, started_at=now_iso(), error=None
        )
        started = time.perf_counter()
        try:
            if not self.settings.get("auto_unlock_enabled", True):
                self.db.update_unlock_run(
                    run_key, status="skipped", error="disabled", finished_at=now_iso()
                )
                return {"status": "skipped", "run_key": run_key, "error": "disabled"}

            segments, dropped = split_plot_text(signal.text)
            recall = await self.setting_index.recall_for_unlock(
                segments,
                min_score=float(
                    self.settings.get("auto_unlock_min_score")
                    or self.settings.get("setting_min_score")
                    or 0.42
                ),
                per_doc=int(self.settings.get("auto_unlock_per_doc") or 4),
                max_candidates=int(self.settings.get("auto_unlock_max_candidates") or 30),
                include_event_pool=bool(
                    self.settings.get("auto_unlock_include_event_pool", False)
                ),
            )
            if recall.get("status") == "skipped":
                self.db.update_unlock_run(
                    run_key,
                    status="skipped",
                    error=str(recall.get("reason") or "skipped"),
                    finished_at=now_iso(),
                )
                return {"status": "skipped", "run_key": run_key, "reason": recall.get("reason")}
            if recall.get("status") != "ok":
                raise RuntimeError(f"recall_unavailable: {recall.get('reason')}")

            candidates = recall.get("candidates") or []
            self.db.update_unlock_run(
                run_key,
                candidates=len(candidates),
                degraded=1 if recall.get("degraded") else 0,
            )
            if not candidates:
                self.db.update_unlock_run(
                    run_key, status="done", unlocked=0, finished_at=now_iso()
                )
                return {"status": "done", "run_key": run_key, "unlocked": 0, "candidates": 0}

            decisions, judge_error = await self._judge(signal, candidates)
            hits, rejected = self._verify(signal, candidates, decisions)

            limit = int(self.settings.get("auto_unlock_max_per_run") or 12)
            if len(hits) > limit:
                hits = sorted(hits, key=lambda item: item["score"], reverse=True)[:limit]

            applied = {"groups": 0, "chunks": 0, "skipped": []}
            if hits:
                applied = self.setting_index.apply_unlocks(
                    run_key=run_key,
                    plot_id=signal.plot_id,
                    session=signal.session,
                    hits=hits,
                )

            self._write_decisions(
                run_key,
                {
                    "plot_id": signal.plot_id,
                    "segments": len(segments),
                    "truncated": dropped or signal.truncated,
                    "degraded": bool(recall.get("degraded")),
                    "judge_error": judge_error,
                    "candidates": [
                        {
                            "doc_id": item["doc_id"],
                            "content_hash": item["content_hash"],
                            "score": item["score"],
                            "heading": item["heading"],
                        }
                        for item in candidates
                    ],
                    "unlocked": hits,
                    "rejected": rejected,
                },
            )
            self.db.update_unlock_run(
                run_key,
                status="done",
                unlocked=int(applied.get("groups") or 0),
                error=judge_error or None,
                finished_at=now_iso(),
            )
            return {
                "status": "done",
                "run_key": run_key,
                "candidates": len(candidates),
                "unlocked": int(applied.get("groups") or 0),
                "chunks": int(applied.get("chunks") or 0),
                "rejected": len(rejected),
                "degraded": bool(recall.get("degraded")),
                "latency_ms": round((time.perf_counter() - started) * 1000, 1),
            }
        except Exception as exc:  # noqa: BLE001
            self.db.update_unlock_run(
                run_key,
                status="failed",
                error=f"{type(exc).__name__}: {exc}",
                finished_at=now_iso(),
            )
            return {
                "status": "failed",
                "run_key": run_key,
                "error": f"{type(exc).__name__}: {exc}",
            }
        finally:
            self._inflight.discard(run_key)

    # ---------- 判定 ----------
    def _build_prompt(self, signal: PlotSignal, candidates: list[dict[str, Any]]) -> str:
        lines = [
            "下面是一段已经结束的剧情文本，以及若干条「设定片段」。",
            "请逐条判断：剧情文本里是否实际出现、提及或揭示了这条片段所述的内容。",
            "只要有人在对话里说出、回忆、转述、或旁白写到，就算提及；不要求这件事最终真的发生。",
            "仅仅主题相近、情绪相似、出现相同名词但没有涉及具体事实的，一律不算。",
            "",
            "【剧情文本】",
            truncate_text(signal.text, UNLOCK_JUDGE_TEXT_CHARS),
            "",
            "【候选片段】",
        ]
        for index, item in enumerate(candidates, start=1):
            lines.append(
                f"[{index}] 档案《{item.get('doc_title') or ''}》"
                f"｜{item.get('heading') or '正文'}"
            )
            lines.append(truncate_text(str(item.get("text") or ""), 400))
            lines.append("")
        lines.extend(
            [
                "只输出一个 JSON 对象，不要解释、不要 Markdown：",
                '{"decisions":[{"id":1,"unlock":true,'
                '"quote":"剧情原文里能证明这一点的一整句",'
                '"fact":"这条片段中被剧情确认的具体事实（一句话）",'
                '"reason":"一句话说明"}]}',
                "对每一条候选都要给出 id；不想解锁的写 \"unlock\": false 并省略 quote/fact。",
                "quote 必须逐字摘自【剧情文本】，不要改写、不要拼接。",
                "fact 要写片段里的具体事实（谁、几岁、发生了什么），不要只写主题词。",
            ]
        )
        return "\n".join(lines)

    async def _judge(
        self, signal: PlotSignal, candidates: list[dict[str, Any]]
    ) -> tuple[dict[int, dict[str, Any]], str]:
        provider = None
        try:
            provider = await self.provider_getter(signal.session or "")
        except Exception as exc:  # noqa: BLE001
            return {}, f"no_provider: {type(exc).__name__}"
        if provider is None:
            return {}, "no_provider"

        prompt = self._build_prompt(signal, candidates)
        timeout = float(self.settings.get("auto_unlock_judge_timeout") or 60)
        raw = ""
        parsed: Any = None
        error = ""
        for attempt in range(2):
            try:
                message = prompt if attempt == 0 else (
                    "上一次输出无法解析。重新阅读任务，只输出一个合法 JSON 对象。\n\n" + prompt
                )
                response = await asyncio.wait_for(
                    provider.text_chat(
                        prompt=message,
                        system_prompt=(
                            "你是内容分级系统的后台知情判定器，不是角色，不参与对话。"
                            "你只判断剧情文本是否实际涉及指定片段，并原样引用依据。"
                            "只输出 JSON。"
                        ),
                    ),
                    timeout=timeout,
                )
                raw = str(getattr(response, "completion_text", "") or "")
                parsed = parse_json_loose(raw)
                error = ""
                break
            except Exception as exc:  # noqa: BLE001
                error = f"{type(exc).__name__}: {exc}"

        decisions: dict[int, dict[str, Any]] = {}
        if parsed is None:
            return decisions, error or "judge_unparsed"
        items = parsed.get("decisions") if isinstance(parsed, dict) else parsed
        if not isinstance(items, list):
            return decisions, "judge_shape_invalid"
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                index = int(item.get("id"))
            except (TypeError, ValueError):
                continue
            if index < 1 or index > len(candidates):
                continue
            decisions[index] = {
                "unlock": bool(item.get("unlock")),
                "quote": str(item.get("quote") or "").strip(),
                "fact": str(item.get("fact") or "").strip(),
                "reason": str(item.get("reason") or "")[:200],
            }
        return decisions, error

    def _verify(
        self,
        signal: PlotSignal,
        candidates: list[dict[str, Any]],
        decisions: dict[int, dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        plot_norm = normalize_text(signal.text)
        min_overlap = float(self.settings.get("auto_unlock_min_overlap") or 0.35)
        hits: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        for index, item in enumerate(candidates, start=1):
            decision = decisions.get(index)
            if not decision:
                continue
            if not decision.get("unlock"):
                rejected.append({**self._brief(item), "reason": "judge_declined"})
                continue
            quote = str(decision.get("quote") or "")
            fact = str(decision.get("fact") or "")
            ok_flag, reason = verify_quote(quote, plot_norm)
            if not ok_flag:
                rejected.append(
                    {**self._brief(item), "reason": reason, "quote": quote[:200]}
                )
                continue
            ok_flag, reason = verify_fact(
                fact, str(item.get("text") or ""), min_overlap=min_overlap
            )
            if not ok_flag:
                rejected.append(
                    {
                        **self._brief(item),
                        "reason": reason,
                        "quote": quote[:200],
                        "fact": fact[:200],
                    }
                )
                continue
            hits.append(
                {
                    "doc_id": item["doc_id"],
                    "content_hash": item["content_hash"],
                    "chunk_uid": item.get("chunk_uid"),
                    "quote": quote,
                    "fact": fact,
                    "score": item.get("score"),
                    "judge": "llm",
                }
            )
        return hits, rejected

    @staticmethod
    def _brief(item: dict[str, Any]) -> dict[str, Any]:
        return {
            "doc_id": item.get("doc_id"),
            "content_hash": item.get("content_hash"),
            "heading": item.get("heading"),
            "score": item.get("score"),
        }

    def _write_decisions(self, run_key: str, payload: dict[str, Any]) -> None:
        try:
            self.runs_dir.mkdir(parents=True, exist_ok=True)
            atomic_write_text(
                self.runs_dir / f"{run_key}.decisions.json",
                json.dumps(payload, ensure_ascii=False, indent=2),
            )
        except Exception:
            pass

    # ---------- 恢复 ----------
    async def recover(self) -> dict[str, Any]:
        """启动时处理被中断的 run：标记 interrupted，可重试的重新排队执行。"""
        retried = 0
        marked = 0
        now = time.time()
        for run in self.db.list_unlock_runs(status="running", limit=50):
            started = str(run.get("started_at") or "")
            try:
                started_ts = datetime.fromisoformat(started).timestamp()
            except Exception:
                started_ts = 0.0
            if started_ts and now - started_ts < UNLOCK_STALE_RUN_SECONDS:
                continue
            run_key = str(run["run_key"])
            self.db.update_unlock_run(
                run_key, status="interrupted", error="interrupted_on_start"
            )
            marked += 1
            if int(run.get("attempts") or 0) >= UNLOCK_MAX_ATTEMPTS:
                continue
            text_path = str(run.get("text_path") or "")
            if not text_path:
                continue
            try:
                text = Path(text_path).read_text(encoding="utf-8")
            except Exception:
                continue
            signal = PlotSignal(
                plot_id=str(run.get("plot_id") or ""),
                session=str(run.get("session") or "") or None,
                source=str(run.get("source") or "api"),
                text=text,
                text_hash=str(run.get("text_hash") or ""),
                truncated=bool(run.get("truncated")),
            )
            self.db.update_unlock_run(run_key, status="queued")
            await self._execute(run_key, signal, force=True)
            retried += 1
        return {"marked": marked, "retried": retried}

    def status(self) -> dict[str, Any]:
        rows = self.db.list_unlock_runs(limit=20)
        return {
            "enabled": bool(self.settings.get("auto_unlock_enabled", True)),
            "pending_inbox": self.has_pending(),
            "runs": rows,
            "active_unlocks": self.db.count_setting_unlocks(),
        }

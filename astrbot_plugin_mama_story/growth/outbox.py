"""FIX-04-R1 notification outbox: claim CAS, lease, retry and recovery.

The outbox deliberately does not promise exactly-once delivery.  It promises:
- one local task per business event (UNIQUE key);
- at most one active claimer per task (CAS + lease);
- at least one attempt for provable "not sent" failures;
- an explicit ``send_unknown`` state when the external result is unknowable.

``context.send_message`` returns True only when a platform instance was found
and the send call did not raise.  It never proves acceptance or delivery, so
``platform_accepted`` and ``delivered`` stay NULL forever.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from .notify import NotificationSender
from .store import GrowthStore
from .text import now_iso

LOGGER = logging.getLogger(__name__)

LEASE_SECONDS = 60
SEND_TIMEOUT_SECONDS = 15
TICK_SECONDS = 30
BATCH = 200
PNF_BACKOFF_MINUTES = (1, 5, 15)
PNF_MAX_ATTEMPTS = 4
SEND_ERROR_BACKOFF_MINUTES = 1


def manual_request_key(outbox_id: int, actor_umo: str, message_id: str) -> str:
    raw = f"manual-resend|{int(outbox_id)}|{str(actor_umo)}|{str(message_id)}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def message_id_hash(message_id: str) -> str:
    return hashlib.sha256(str(message_id or "").encode("utf-8")).hexdigest()
SEND_ERROR_MAX_ATTEMPTS = 2


def _future(minutes: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat(
        timespec="microseconds"
    )


def _lease_until() -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=LEASE_SECONDS)).isoformat(
        timespec="microseconds"
    )


class NotifyOutbox:
    def __init__(
        self,
        store: GrowthStore,
        sender: NotificationSender,
        *,
        tick_seconds: int = TICK_SECONDS,
        send_timeout: float = SEND_TIMEOUT_SECONDS,
    ) -> None:
        self.store = store
        self.sender = sender
        self.tick_seconds = max(1, int(tick_seconds))
        self.send_timeout = max(1.0, float(send_timeout))
        self._stop = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._orphan_warned: set[int] = set()

    @property
    def claimer(self) -> str:
        return f"mama_story:{os.getpid()}:{uuid.uuid4().hex[:8]}"

    async def initialize(self, *, start_loop: bool = True) -> None:
        if start_loop and self._task is None:
            self._task = asyncio.create_task(self.maintenance_loop())

    async def terminate(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None

    async def maintenance_loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self.maintenance_tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("growth outbox maintenance tick failed")
            try:
                await asyncio.wait_for(
                    self._stop.wait(), timeout=self.tick_seconds
                )
            except asyncio.TimeoutError:
                pass

    async def maintenance_tick(self, batch: int = BATCH) -> dict[str, int]:
        """Run the four FIX-04-R1 steps in their fixed order."""
        now = now_iso()
        requeued, unknown = self.store.lease_recover(now)
        dead = self.store.dead_fallback(batch)
        pnf, error = self.store.requeue_due(now, batch)
        self._orphan_scan()
        sent = await self.claim_and_send(batch)
        return {
            "lease_requeued": int(requeued),
            "lease_unknown": int(unknown),
            "dead": int(dead),
            "requeued_pnf": int(pnf),
            "requeued_error": int(error),
            "processed": int(sent),
        }

    def _orphan_scan(self) -> None:
        rows = self.store.orphan_rows()
        new_rows = [row for row in rows if int(row.get("id") or 0) not in self._orphan_warned]
        if not new_rows:
            return
        for row in new_rows:
            self._orphan_warned.add(int(row.get("id") or 0))
        LOGGER.warning(
            "growth outbox orphan rows (next_retry_at IS NULL): %s",
            [
                {
                    "id": row.get("id"),
                    "status": row.get("status"),
                    "attempts": row.get("attempts"),
                    "claim_count": row.get("claim_count"),
                    "resend_count": row.get("resend_count"),
                }
                for row in new_rows
            ],
        )

    async def claim_and_send(self, limit: int = BATCH) -> int:
        processed = 0
        for _ in range(max(0, int(limit))):
            now = now_iso()
            row = self.store.next_pending(now)
            if row is None:
                break
            claimer = self.claimer
            if not self.store.claim(
                int(row["id"]), claimer, now, _lease_until()
            ):
                continue
            if not self.store.mark_call_started(int(row["id"]), claimer, now):
                LOGGER.warning(
                    "growth outbox claim lost before call: id=%s", row["id"]
                )
                continue
            payload_text = self._payload_text(row)
            attempts_after = int(row.get("attempts") or 0) + 1
            try:
                ok = await asyncio.wait_for(
                    self.sender.send(str(row["target_umo"]), payload_text),
                    timeout=self.send_timeout,
                )
            except asyncio.TimeoutError:
                self.store.finish_unknown(
                    row_id=int(row["id"]),
                    claimer=claimer,
                    last_error="TimeoutError",
                    now=now_iso(),
                )
                processed += 1
                continue
            except Exception as exc:
                self._finish_error(
                    row=row,
                    claimer=claimer,
                    attempts_after=attempts_after,
                    error=f"{type(exc).__name__}: {exc}",
                )
                processed += 1
                continue
            if bool(ok):
                self.store.finish_result(
                    row_id=int(row["id"]),
                    claimer=claimer,
                    status="platform_found",
                    platform_found=1,
                    last_error="",
                    next_retry_at=None,
                    now=now_iso(),
                )
            else:
                self._finish_not_found(
                    row=row,
                    claimer=claimer,
                    attempts_after=attempts_after,
                )
            processed += 1
        return processed

    def _payload_text(self, row: dict[str, Any]) -> str:
        import json

        try:
            payload = json.loads(str(row.get("payload_json") or "{}"))
        except Exception:
            payload = {}
        text = str(payload.get("text") or "").strip()
        if text:
            return text
        return "【苏知晚 · 成长通知】\n通知内容缺失，请发 /成长 列表 查看。"

    def _finish_not_found(
        self, *, row: dict[str, Any], claimer: str, attempts_after: int
    ) -> None:
        if attempts_after >= PNF_MAX_ATTEMPTS:
            self.store.finish_result(
                row_id=int(row["id"]),
                claimer=claimer,
                status="dead",
                platform_found=0,
                last_error="platform_not_found",
                next_retry_at=None,
                now=now_iso(),
            )
            return
        backoff = PNF_BACKOFF_MINUTES[max(0, attempts_after - 1)]
        self.store.finish_result(
            row_id=int(row["id"]),
            claimer=claimer,
            status="platform_not_found",
            platform_found=0,
            last_error="platform_not_found",
            next_retry_at=_future(backoff),
            now=now_iso(),
        )

    def _finish_error(
        self,
        *,
        row: dict[str, Any],
        claimer: str,
        attempts_after: int,
        error: str,
    ) -> None:
        if attempts_after >= SEND_ERROR_MAX_ATTEMPTS:
            self.store.finish_result(
                row_id=int(row["id"]),
                claimer=claimer,
                status="dead",
                platform_found=None,
                last_error=error,
                next_retry_at=None,
                now=now_iso(),
            )
            return
        self.store.finish_result(
            row_id=int(row["id"]),
            claimer=claimer,
            status="send_error",
            platform_found=None,
            last_error=error,
            next_retry_at=_future(SEND_ERROR_BACKOFF_MINUTES),
            now=now_iso(),
        )

    async def resend(
        self,
        ref: str,
        *,
        confirmed: bool,
        actor_umo: str = "",
        tenant: str = "",
        message_id: str = "",
    ) -> tuple[str, dict[str, Any] | None, dict[str, Any] | None]:
        if not str(message_id or "").strip():
            return "MESSAGE_ID_MISSING", self.store.find_ref(ref), None
        row = self.store.find_ref(ref)
        if row is None:
            return "NOT_FOUND", None, None
        row_id = int(row["id"])
        request_key = manual_request_key(row_id, actor_umo, message_id)
        existing = self.store.get_manual_request(request_key)
        if existing is not None:
            if existing.get("actor_umo") != actor_umo:
                return "REQUEST_ACTOR_MISMATCH", row, existing
            if existing.get("status") in {
                "succeeded",
                "platform_not_found",
                "send_unknown",
                "rejected",
                "interrupted_before_send",
                "interrupted_after_call",
            }:
                self._log_manual(
                    request_key,
                    ref,
                    row,
                    str(existing.get("old_status") or row.get("status") or ""),
                    str(existing.get("status") or ""),
                    "DUPLICATE",
                    "",
                    actor_umo=actor_umo,
                    tenant=tenant,
                )
                return "DUPLICATE", row, existing
        if not confirmed:
            return "CONFIRM_REQUIRED", row, existing

        claimer = f"manual:{self.claimer}"
        old_status = str(row.get("status") or "")
        code, current, request = self.store.claim_manual_request(
            ref,
            request_key,
            message_id_hash(message_id),
            actor_umo,
            tenant,
            claimer,
            now_iso(),
            _lease_until(),
        )
        if code != "SAVED" or current is None:
            return code, current, request

        row_id = int(current["id"])
        if not self.store.mark_call_started(row_id, claimer, now_iso()):
            self.store.complete_manual_request(
                request_key,
                "interrupted_before_send",
                result_code="MANUAL_CLAIM_LOST",
                now=now_iso(),
            )
            self._log_manual(request_key, ref, current, old_status, "interrupted_before_send", "ALREADY_SAVED", "manual claim lost", actor_umo=actor_umo, tenant=tenant)
            return "ALREADY_SAVED", self.store.get(row_id), self.store.get_manual_request(request_key)

        self._log_manual(request_key, ref, current, old_status, "sending", "CLAIMED", "", actor_umo=actor_umo, tenant=tenant)
        try:
            payload_text = self._payload_text(current)
            ok = await asyncio.wait_for(
                self.sender.send(str(current["target_umo"]), payload_text),
                timeout=self.send_timeout,
            )
        except asyncio.TimeoutError:
            self.store.finish_unknown(
                row_id=row_id,
                claimer=claimer,
                last_error="manual:TimeoutError",
                now=now_iso(),
                count_attempt=False,
            )
            self.store.complete_manual_request(
                request_key,
                "send_unknown",
                result_code="TimeoutError",
                now=now_iso(),
            )
            self._log_manual(request_key, ref, self.store.get(row_id) or {}, old_status, "send_unknown", "SAVED", "TimeoutError", actor_umo=actor_umo, tenant=tenant)
            return "SAVED", self.store.get(row_id), self.store.get_manual_request(request_key)
        except Exception as exc:
            error = f"manual:{type(exc).__name__}: {exc}"
            self.store.finish_unknown(
                row_id=row_id,
                claimer=claimer,
                last_error=error,
                now=now_iso(),
                count_attempt=False,
            )
            self.store.complete_manual_request(
                request_key,
                "send_unknown",
                result_code=type(exc).__name__,
                now=now_iso(),
            )
            self._log_manual(request_key, ref, self.store.get(row_id) or {}, old_status, "send_unknown", "SAVED", error, actor_umo=actor_umo, tenant=tenant)
            return "SAVED", self.store.get(row_id), self.store.get_manual_request(request_key)

        if bool(ok):
            self.store.finish_result(
                row_id=row_id,
                claimer=claimer,
                status="platform_found",
                platform_found=1,
                last_error="",
                next_retry_at=None,
                now=now_iso(),
                count_attempt=False,
            )
            self.store.complete_manual_request(
                request_key,
                "succeeded",
                result_code="platform_found",
                now=now_iso(),
            )
            self._log_manual(request_key, ref, self.store.get(row_id) or {}, old_status, "platform_found", "SAVED", "", actor_umo=actor_umo, tenant=tenant)
        else:
            self.store.finish_result(
                row_id=row_id,
                claimer=claimer,
                status="dead",
                platform_found=0,
                last_error="manual_platform_not_found",
                next_retry_at=None,
                now=now_iso(),
                count_attempt=False,
            )
            self.store.complete_manual_request(
                request_key,
                "platform_not_found",
                result_code="manual_platform_not_found",
                now=now_iso(),
            )
            self._log_manual(request_key, ref, self.store.get(row_id) or {}, old_status, "dead", "SAVED", "manual_platform_not_found", actor_umo=actor_umo, tenant=tenant)
        return "SAVED", self.store.get(row_id), self.store.get_manual_request(request_key)

    def _log_manual(
        self,
        request_key: str,
        ref: str,
        row: dict[str, Any],
        old_status: str,
        new_status: str,
        result: str,
        error: str,
        *,
        actor_umo: str = "",
        tenant: str = "",
    ) -> None:
        LOGGER.info(
            "growth outbox manual resend: outbox_id=%s ref_type=%s ref_id=%s "
            "actor_umo=%s tenant=%s request_key=%s old_status=%s "
            "new_status=%s result=%s resend_count=%s attempts=%s error=%s",
            row.get("id"),
            row.get("ref_type"),
            row.get("ref_id"),
            actor_umo,
            tenant,
            request_key,
            old_status,
            new_status,
            result,
            row.get("resend_count"),
            row.get("attempts"),
            str(error or "")[:200],
        )
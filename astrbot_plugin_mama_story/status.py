"""Mama Story M2-T005 stage 1: shared status and error contracts."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class OperationStatus(str, Enum):
    OK = "OK"
    SAVED = "SAVED"
    ALREADY_SAVED = "ALREADY_SAVED"
    SKIPPED = "SKIPPED"
    PENDING = "PENDING"
    FAILED = "FAILED"
    CONFLICT = "CONFLICT"
    STORY_BUSY = "STORY_BUSY"
    STALE_TURN = "STALE_TURN"
    STALE_WORKSPACE = "STALE_WORKSPACE"
    STALE_GENERATION = "STALE_GENERATION"
    STORY_NOT_WRITABLE = "STORY_NOT_WRITABLE"
    TEST_CLEANING = "TEST_CLEANING"
    REPAIR_REQUIRED = "REPAIR_REQUIRED"
    NOT_FOUND = "NOT_FOUND"
    INVALID_ARGUMENT = "INVALID_ARGUMENT"
    UNKNOWN = "UNKNOWN"


@dataclass(slots=True)
class OperationResult:
    status: OperationStatus
    code: str = ""
    message: str = ""
    retryable: bool = False
    data: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status in {
            OperationStatus.OK,
            OperationStatus.SAVED,
            OperationStatus.ALREADY_SAVED,
            OperationStatus.SKIPPED,
        }

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
            "data": self.data,
        }


class StoreError(Exception):
    def __init__(self, code: str, message: str, *, status: OperationStatus | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


class CorruptDataError(StoreError):
    def __init__(self, code: str, message: str):
        super().__init__(code, message, status=OperationStatus.REPAIR_REQUIRED)


class LockTimeoutError(StoreError):
    def __init__(self, message: str = "story lock timeout"):
        super().__init__("LOCK_TIMEOUT", message, status=OperationStatus.STORY_BUSY)


class InvalidPathError(StoreError):
    def __init__(self, message: str):
        super().__init__("INVALID_PATH", message, status=OperationStatus.STALE_WORKSPACE)

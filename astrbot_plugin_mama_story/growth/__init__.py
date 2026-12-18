"""P1-A growth layer for Mama Story.

This package owns Story-side *operational* state only: counters, event cursors
and the notification outbox.  The persona itself remains exclusively in the
Memory plugin's ``documents`` table.
"""

from __future__ import annotations

__all__ = [
    "MemoryClient",
    "MemoryUnavailable",
    "GrowthStore",
    "NotifyOutbox",
    "GrowthService",
]
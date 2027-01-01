"""How often an hour the bridge does what Instagram watches most closely.

Looking up accounts and writing to strangers is what gets an account blocked. The limits
are built in, count every attempt and survive a restart, so no caller, however broken, can
go past them.
"""

from __future__ import annotations

import math
import time
from typing import TYPE_CHECKING, Literal

from instagram_mcp.errors import ApiError
from instagram_mcp.sqlite_store import SqliteStore

if TYPE_CHECKING:
    from pathlib import Path

type Action = Literal["resolve", "first_message", "approve"]

PER_HOUR: dict[Action, int] = {"resolve": 10, "first_message": 5, "approve": 10}
_HOUR_S = 3600.0

_SCHEMA = """
CREATE TABLE IF NOT EXISTS calls (
    action TEXT NOT NULL,
    called_at REAL NOT NULL
);
"""


class HourlyLimits(SqliteStore):
    """The calls of the last hour, by what they did. Never to whom."""

    def __init__(self, path: Path) -> None:
        super().__init__(path, _SCHEMA)

    def take(self, action: Action, now: float | None = None) -> None:
        """Count one call, or refuse it.

        Raises:
            ApiError: 429 ``hourly_limit`` when this hour's calls are used up, with the
                seconds until the next one in ``Retry-After``.
        """
        at = time.time() if now is None else now
        with self._lock, self._db:  # one transaction: nobody counts in between
            self._db.execute("DELETE FROM calls WHERE called_at <= ?", (at - _HOUR_S,))
            calls = self._db.execute(
                "SELECT called_at FROM calls WHERE action = ? ORDER BY called_at", (action,)
            ).fetchall()
            if len(calls) < PER_HOUR[action]:
                self._db.execute("INSERT INTO calls VALUES (?, ?)", (action, at))
                return
        wait = math.ceil(calls[-PER_HOUR[action]][0] + _HOUR_S - at)
        msg = f"only {PER_HOUR[action]} of these calls an hour"
        raise ApiError(429, "hourly_limit", msg, headers={"Retry-After": str(wait)})

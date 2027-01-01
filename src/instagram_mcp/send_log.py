"""The bridge's own sends of the last day: who asked, under which key, as which message.

Kept on disk so a key still holds after a restart. Ids and times only, never the text.
"""

from __future__ import annotations

import dataclasses
import time
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from instagram_mcp.sqlite_store import SqliteStore

if TYPE_CHECKING:
    from pathlib import Path

KEEP_S = 24 * 60 * 60.0

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sends (
    token TEXT PRIMARY KEY,
    idempotency_key TEXT UNIQUE,
    sent_by TEXT,
    message_id TEXT,
    thread_id TEXT,
    sent_at TEXT,
    logged_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS sends_message ON sends (message_id);
"""
_COLUMNS = "token, idempotency_key, sent_by, message_id, thread_id, sent_at"


@dataclass(frozen=True)
class SendMark:
    """What a caller says about a send: the key it must not go out twice under, and who it is."""

    idempotency_key: str | None = None
    sent_by: str | None = None


@dataclass(frozen=True)
class SentMessage:
    """A message that went out."""

    message_id: str
    thread_id: str | None = None
    sent_at: datetime | None = None
    client_context: str | None = None


@dataclass(frozen=True)
class LoggedSend:
    """One marked send: the token it goes out under, and the message once it is confirmed."""

    token: str
    mark: SendMark
    sent: SentMessage | None = None


class SendLog(SqliteStore):
    """Marked sends by token, key and message id."""

    def __init__(self, path: Path) -> None:
        super().__init__(path, _SCHEMA)

    def begin(self, token: str, mark: SendMark, now: float | None = None) -> LoggedSend:
        """Write a send down before it goes out; also forgets what is older than a day."""
        at = time.time() if now is None else now
        self._write("DELETE FROM sends WHERE logged_at <= ?", (at - KEEP_S,))
        self._write(
            "INSERT INTO sends (token, idempotency_key, sent_by, logged_at) VALUES (?, ?, ?, ?)",
            (token, mark.idempotency_key, mark.sent_by, at),
        )
        return LoggedSend(token, mark)

    def confirm(self, token: str, sent: SentMessage, now: float | None = None) -> None:
        """Note which message a send became; its key holds for a day from here."""
        sent_at = sent.sent_at.astimezone().isoformat() if sent.sent_at else None
        at = time.time() if now is None else now
        self._write(
            "UPDATE sends SET message_id = ?, thread_id = COALESCE(?, thread_id),"
            " sent_at = COALESCE(?, sent_at), logged_at = ? WHERE token = ?",
            (sent.message_id, sent.thread_id, sent_at, at, token),
        )

    def by_key(self, key: str, now: float | None = None) -> LoggedSend | None:
        """The send a key stands for, if it is younger than a day."""
        return self._one("idempotency_key = ?", (key,), now)

    def match(
        self, token: str | None, message_id: str | None = None, now: float | None = None
    ) -> LoggedSend | None:
        """The send a message came from, by its token or else by its id."""
        return self._one("(token = ? OR message_id = ?)", (token, message_id), now)

    def _one(self, where: str, values: tuple[Any, ...], now: float | None) -> LoggedSend | None:
        oldest = (time.time() if now is None else now) - KEEP_S
        rows = self._read(
            f"SELECT {_COLUMNS} FROM sends WHERE {where} AND logged_at > ? LIMIT 1",  # noqa: S608
            (*values, oldest),
        )
        return _logged(rows[0]) if rows else None


def _logged(row: tuple[Any, ...]) -> LoggedSend:
    """A row of _COLUMNS."""
    token, key, sent_by, message_id, thread_id, sent_at = row
    entry = LoggedSend(token, SendMark(key, sent_by))
    if message_id is None:
        return entry
    at = datetime.fromisoformat(sent_at) if sent_at else None
    return dataclasses.replace(entry, sent=SentMessage(message_id, thread_id, at, token))

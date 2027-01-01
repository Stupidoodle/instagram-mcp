"""Sends with an ``Idempotency-Key`` or an ``X-Sent-By``: at most once, and recognised again.

A marked send is written down with the token it will go out under (``send_token``) before
Instagram is asked, so its message is known whichever comes first, the answer to the call
or the realtime event. A key that already stands for a confirmed message gets that answer
again. One whose outcome is unknown (a timeout, a restart in the middle) is first looked
for in the chat, and only sent again, under the same token, when it isn't there.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from instagram_mcp.errors import ApiError
from instagram_mcp.send_log import LoggedSend, SendMark, SentMessage
from instagram_mcp.send_token import sending_as

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Mapping

    from instagram_mcp.models.schemas import DirectMessage
    from instagram_mcp.mqtt.events import MessageEvent
    from instagram_mcp.send_log import SendLog

logger = logging.getLogger("instagram_mcp.marked_sends")

KEY_HEADER = "Idempotency-Key"
SENT_BY_HEADER = "X-Sent-By"
_LENGTHS = {KEY_HEADER: 255, SENT_BY_HEADER: 40}

HOLD_S = 5.0
"""How long an event that carries no token waits for a send that is still running."""


def mark_from_headers(headers: Mapping[str, str]) -> SendMark | None:
    """The mark a request carries, or None when it has neither header.

    Raises:
        ApiError: If a header is too long or not printable ASCII.
    """
    mark = SendMark(_header(headers, KEY_HEADER), _header(headers, SENT_BY_HEADER))
    return None if mark == SendMark() else mark


def _header(headers: Mapping[str, str], name: str) -> str | None:
    value = headers.get(name)
    if not value:
        return None
    if len(value) > _LENGTHS[name] or not all(" " <= char <= "~" for char in value):
        msg = f"{name} must be printable ASCII, at most {_LENGTHS[name]} characters"
        raise ApiError(400, "bad_request", msg)
    return value


class _KeyLock(asyncio.Lock):
    users = 0


class MarkedSends:
    """Runs marked sends and puts their marks on the messages that come back.

    Everything but the calls it is given runs on the event loop.
    """

    def __init__(self, log: SendLog, new_token: Callable[[], str], hold: float = HOLD_S) -> None:
        self._log = log
        self._new_token = new_token
        self._hold = hold
        self._locks: dict[str, _KeyLock] = {}
        self._running: dict[asyncio.Future[None], str | None] = {}

    def close(self) -> None:
        """Close the log."""
        self._log.close()

    def answered(self, mark: SendMark | None) -> SentMessage | None:
        """The message a mark's key already stands for, if it is confirmed."""
        found = self._log.by_key(mark.idempotency_key) if mark and mark.idempotency_key else None
        return found.sent if found else None

    async def send(
        self,
        mark: SendMark,
        call: Callable[[], Awaitable[SentMessage | None]],
        find: Callable[[str], Awaitable[SentMessage | None]],
        *,
        thread_id: str | None = None,
    ) -> SentMessage | None:
        """Send once per key.

        Args:
            mark: The key and the sender's name; at least one is set.
            call: Sends the message; None means Instagram didn't confirm it.
            find: Looks in the chat for a message with a token.
            thread_id: The chat it goes to, if there is one yet.

        Returns:
            The message, or None when nothing confirmed it.
        """
        key = mark.idempotency_key
        if key is None:
            return await self._run(self._log.begin(self._new_token(), mark), call, thread_id)
        async with self._one_at_a_time(key):
            entry = self._log.by_key(key)
            if entry is None:
                entry = self._log.begin(self._new_token(), mark)
            elif entry.sent is not None:
                return entry.sent
            else:
                sent = await find(entry.token)
                if sent is not None:
                    self._log.confirm(entry.token, sent)
                    return sent
            return await self._run(entry, call, thread_id)

    async def mark_event(self, event: MessageEvent) -> MessageEvent:
        """An own message as it came back, with the marks of the send it came from.

        Normally its token says which one. Should Instagram leave the token out, the message
        id does, once the send has returned: then the event waits for it, briefly.
        """
        if event.edited:
            return event
        if not event.client_context:
            await self._returned(event.thread_id)
        entry = self._log.match(event.client_context, event.item_id)
        if entry is None:
            return event
        if entry.sent is None:
            at = datetime.fromtimestamp(event.timestamp / 1_000_000, UTC)
            self._log.confirm(entry.token, SentMessage(event.item_id, event.thread_id, at))
        return dataclasses.replace(
            event, idempotency_key=entry.mark.idempotency_key, sent_by=entry.mark.sent_by
        )

    def mark_of(self, message: DirectMessage) -> SendMark:
        """The marks of a message from the history, as long as its send is remembered."""
        found = message.is_sent_by_viewer and self._log.match(
            message.client_context, message.message_id
        )
        return found.mark if found else SendMark()

    async def _run(
        self,
        entry: LoggedSend,
        call: Callable[[], Awaitable[SentMessage | None]],
        thread_id: str | None,
    ) -> SentMessage | None:
        running = asyncio.get_running_loop().create_future()
        self._running[running] = thread_id
        try:
            with sending_as(entry.token):
                sent = await call()
            if sent is None or self._is_anothers(sent, entry):
                return self._came_back(entry)
            self._log.confirm(entry.token, sent)
            return sent
        except Exception as exc:
            sent = self._came_back(entry)
            if sent is None:
                raise
            logger.warning(
                "A send failed but its message came back",
                extra={"message_id": sent.message_id, "error_type": type(exc).__name__},
            )
            return sent
        finally:
            del self._running[running]
            running.set_result(None)

    def _is_anothers(self, sent: SentMessage, entry: LoggedSend) -> bool:
        """Whether an answer names the message of another marked send.

        instagrapi keeps the last answer on the client, so two calls at the same moment
        can, rarely, read each other's.
        """
        other = self._log.match(sent.client_context) if sent.client_context else None
        return other is not None and other.token != entry.token

    def _came_back(self, entry: LoggedSend) -> SentMessage | None:
        """The message of a send without an answer, if its event has already arrived."""
        found = self._log.match(entry.token)
        return found.sent if found else None

    async def _returned(self, thread_id: str) -> None:
        """Wait until the sends running into a chat (or a new one) returned, or give up."""
        running = [done for done, into in self._running.items() if into in (thread_id, None)]
        if running:
            await asyncio.wait(running, timeout=self._hold)

    @contextlib.asynccontextmanager
    async def _one_at_a_time(self, key: str) -> AsyncIterator[None]:
        lock = self._locks.setdefault(key, _KeyLock())
        lock.users += 1
        try:
            async with lock:
                yield
        finally:
            lock.users -= 1
            if not lock.users:
                del self._locks[key]

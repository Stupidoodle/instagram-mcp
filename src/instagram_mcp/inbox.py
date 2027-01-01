"""The list of chats, one page at a time, newest first.

instagrapi pages too, but reads the newest messages of every chat along the way, and one
message or chat it can't read would end the whole page. This asks the same endpoints with the
same parameters, leaves the messages alone and reads the chats one by one.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from instagram_mcp import thread_reader

if TYPE_CHECKING:
    from instagrapi import Client
    from instagrapi.types import DirectThread


@dataclass(frozen=True)
class Page:
    """Some chats, without their messages."""

    threads: list[DirectThread]
    next_cursor: str | None  # where the older ones start; None at the end


def page(client: Client, cursor: str | None = None, *, pending: bool = False) -> Page:
    """One page of the chats, in one request.

    Args:
        client: The logged-in instagrapi client.
        cursor: The ``next_cursor`` of the page before; None starts at the newest.
        pending: The message requests in place of the inbox.
    """
    if pending:
        endpoint, params = "direct_v2/pending_inbox/", _pending_params(client, cursor)
    else:
        endpoint, params = "direct_v2/inbox/", _inbox_params(client, cursor)
    raw = client.private_request(endpoint, params=params)["inbox"]
    threads = [
        thread_reader.read(thread, thread_id)
        for thread in raw.get("threads", [])
        if (thread_id := thread_reader.id_of(thread))
    ]
    older = raw.get("oldest_cursor")
    # The same cursor again would bring the same page again, for ever.
    more = threads and raw.get("has_older") is not False and older and str(older) != cursor
    return Page(threads, str(older) if more else None)


def _inbox_params(client: Client, cursor: str | None) -> dict[str, Any]:
    """What instagrapi's ``direct_threads_chunk`` sends."""
    params = {
        **client._direct_request_tracking_params(),
        "visual_message_return_type": "unseen",
        "thread_message_limit": "10",
        "persistentBadging": "true",
        "limit": "20",
        "is_prefetching": "false",
        "fetch_reason": "initial_snapshot",
        "include_old_mrs": "false",
        "no_pending_badge": "true",
        "push_disabled": client._bool_to_ig_string(client.push_disabled),
    }
    if cursor:
        params |= {"cursor": cursor, "direction": "older", "fetch_reason": "page_scroll"}
    return params


def _pending_params(client: Client, cursor: str | None) -> dict[str, Any]:
    """What instagrapi's ``direct_pending_chunk`` sends."""
    params = {
        "visual_message_return_type": "unseen",
        "persistentBadging": "true",
        "is_prefetching": "false",
        "request_session_id": client.request_id,
    }
    return params | ({"cursor": cursor} if cursor else {})

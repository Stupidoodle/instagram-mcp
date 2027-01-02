"""A chat's history, one page at a time, back to its first message.

instagrapi pages too, but always from the newest message on and without handing out the
cursor, so an import could never go on where it stopped. This asks the same endpoint with
the same parameters and keeps the cursor. Messages are read one by one: one that
instagrapi can't read (a kind Instagram just added) comes back without its contents
instead of ending the page.
"""

from __future__ import annotations

import copy
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

# By module, never by name: instagrapi_patches replaces functions in it.
from instagrapi import extractors

from instagram_mcp import thread_reader

if TYPE_CHECKING:
    from collections.abc import Callable
    from types import UnionType

    from instagrapi.types import DirectMessage, DirectThread

    type Request = Callable[..., dict[str, Any]]

logger = logging.getLogger("instagram_mcp.history")

PAGE = 20
"""Messages per request; what the app and instagrapi ask for."""

SEARCH_PAGES = 5
"""How far back ``find`` looks."""

_FIRST_PAGE_REACHED = "MINCURSOR"
_BARE: dict[str, type | UnionType] = {
    "item_id": str | int,
    "user_id": str | int,
    "timestamp": str | int,
    "item_type": str,
    "is_sent_by_viewer": bool,
    "text": str,
    "client_context": str,
    "replied_to_message": dict,
}


@dataclass(frozen=True)
class Page:
    """Some messages of a chat, newest first."""

    thread: DirectThread
    next_cursor: str | None  # where the older ones start; None at the first message


def page(request: Request, thread_id: str, cursor: str | None = None) -> Page:
    """One page of a chat.

    Args:
        request: instagrapi's ``private_request``, or something around it.
        thread_id: ID of the thread.
        cursor: The ``next_cursor`` of the page before; None starts at the newest.
    """
    params = {
        "visual_message_return_type": "unseen",
        "direction": "older",
        "seq_id": "40065",
        "limit": str(PAGE),
    }
    if cursor:
        params["cursor"] = cursor
    raw = request(f"direct_v2/threads/{int(thread_id)}/", params=params)["thread"]
    items = raw["items"]
    thread = thread_reader.read(raw, thread_id)
    thread.messages = [message for item in items if (message := _message(item, thread_id))]
    return Page(thread, _next_cursor(raw, cursor) if items else None)


def find(
    request: Request, thread_id: str, message_id: str, cursor: str | None = None
) -> DirectMessage | None:
    """A message among the newest 100 of a chat, or the 100 from a cursor on."""
    for _ in range(SEARCH_PAGES):
        found = page(request, thread_id, cursor)
        for message in found.thread.messages:
            if message.id == message_id:
                return message
        cursor = found.next_cursor
        if cursor is None or any(_is_older(m.id, message_id) for m in found.thread.messages):
            return None
    return None


def _next_cursor(raw: dict[str, Any], cursor: str | None) -> str | None:
    """Where the next page starts, or None when this one holds the first message."""
    older = raw.get("oldest_cursor")
    if raw.get("has_older") is False or raw.get("prev_cursor") == _FIRST_PAGE_REACHED:
        return None
    # The same cursor again would bring the same page again, for ever.
    return str(older) if older and str(older) != cursor else None


def _message(item: Any, thread_id: str) -> DirectMessage | None:
    """One message; None for what the app doesn't show either, or what has no id or time."""
    if not isinstance(item, dict) or item.get("hide_in_thread"):
        return None
    item_id, at = item.get("item_id"), item.get("timestamp")
    if not item_id or not isinstance(item_id, str | int) or thread_reader.time_of(at) is None:
        return None
    data = {**item, "item_id": str(item_id), "thread_id": thread_id}
    quoted = data.pop("replied_to_message", None)
    quoted_id = quoted.get("item_id") if isinstance(quoted, dict) else None
    if quoted_id and isinstance(quoted_id, str | int):
        # Only its id is used, and instagrapi can't read every quoted message.
        quote = {"item_id": str(quoted_id), "user_id": "", "timestamp": at}
        data["replied_to_message"] = quote
    try:
        return extractors.extract_direct_message(copy.deepcopy(data))
    except Exception as exc:
        logger.warning(
            "A message could not be read in full",
            extra={"item_type": str(item.get("item_type")), "error_type": type(exc).__name__},
        )
        return extractors.extract_direct_message({**_bare(data), "thread_id": thread_id})


def _bare(item: dict[str, Any]) -> dict[str, Any]:
    """A message without its contents; a link keeps its words and its token inside."""
    bare = {name: item[name] for name, kind in _BARE.items() if isinstance(item.get(name), kind)}
    link = item.get("link")
    if isinstance(link, dict):
        inside = {name: link.get(name) for name in ("text", "client_context")}
        bare |= {k: v for k, v in inside.items() if isinstance(v, str) and not bare.get(k)}
    return bare


def _is_older(message_id: str, than: str) -> bool:
    """Whether one message id comes before another: they grow over time."""
    return message_id.isdigit() and than.isdigit() and int(message_id) < int(than)

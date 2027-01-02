"""One chat of Instagram's, whatever state it is in.

instagrapi wants some twenty fields of a chat and of everybody in it, and raises when one is
missing or new. A page of chats would end at the first deleted account. A chat it can't read
comes back with what clients need: who is in it, its title, whether it is a group.
"""

from __future__ import annotations

import copy
import logging
from datetime import datetime
from typing import Any

# By module, never by name: instagrapi_patches replaces functions in it.
from instagrapi import extractors
from instagrapi.types import DirectThread, LastSeenInfo, UserShort

logger = logging.getLogger("instagram_mcp.thread_reader")


def id_of(raw: Any) -> str | None:
    """The id of a chat or an account as Instagram sent it, if it has one."""
    if not isinstance(raw, dict):
        return None
    found = raw.get("thread_id") or raw.get("pk") or raw.get("id")
    return str(found) if found and isinstance(found, str | int) else None


def time_of(microseconds: Any) -> datetime | None:
    """Instagram's time as instagrapi gives it, local and to the second; None if it is none."""
    try:
        text = str(microseconds)
        return datetime.fromtimestamp(int(text) // 1_000_000) if text.isdecimal() else None
    except ValueError, OverflowError, OSError:  # far outside the calendar
        return None


def read(raw: dict[str, Any], thread_id: str) -> DirectThread:
    """A chat without its messages."""
    whole = {**raw, "thread_id": thread_id, "items": []}
    try:
        return extractors.extract_direct_thread(copy.deepcopy(whole))
    except Exception as exc:
        logger.warning("A chat could not be read in full", extra={"error_type": type(exc).__name__})
        return _bare(raw, thread_id)


def _bare(raw: dict[str, Any], thread_id: str) -> DirectThread:
    listed = raw.get("users")
    people = listed if isinstance(listed, list) else []
    is_group, inviter = raw.get("is_group"), raw.get("inviter")
    return DirectThread.model_construct(
        id=thread_id,
        thread_title=_text(raw.get("thread_title")) or "",
        users=[_person(person, pk) for person in people if (pk := id_of(person))],
        inviter=_person(inviter, pk) if inviter and (pk := id_of(inviter)) else None,
        is_group=is_group if isinstance(is_group, bool) else len(people) > 1,
        muted=raw.get("muted") is True,
        read_state=1 if raw.get("read_state") else 0,
        last_activity_at=time_of(raw.get("last_activity_at")),
        last_seen_at=_seen(raw.get("last_seen_at")),
        messages=[],
    )


def _person(raw: dict[str, Any], pk: str) -> UserShort:
    username, full_name = _text(raw.get("username")), _text(raw.get("full_name"))
    return UserShort(pk=pk, username=username, full_name=full_name)


def _seen(raw: Any) -> dict[str, LastSeenInfo]:
    """How far everybody has read, by account, as far as it can be read."""
    return {
        str(user_id): LastSeenInfo.model_construct(item_id=str(seen.get("item_id")), timestamp=at)
        for user_id, seen in (raw.items() if isinstance(raw, dict) else ())
        if isinstance(seen, dict) and (at := time_of(seen.get("timestamp")))
    }


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) else None

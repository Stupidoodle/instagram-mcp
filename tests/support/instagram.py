"""Instagram's private API from memory, behind a real instagrapi client.

instagrapi's own code runs (request bodies, tokens, extractors); only the HTTP call is
replaced. Nothing here can reach the network.
"""

from __future__ import annotations

import itertools
import json
import zlib
from typing import TYPE_CHECKING, Any

from instagrapi.exceptions import ClientNotFoundError

from instagram_mcp.client import InstagramClient
from instagram_mcp.mqtt.parser import parse_payload

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from instagram_mcp.mqtt.events import Event

ME = 1000
HER = 2000
THREAD = "340282366841700000000000000000000000077"
NEW_THREAD = "340282366841700000000000000000000000088"
START_US = 1_770_000_000_000_000
FIRST_ID = 30_000_000_000_000_000_000_000_000_000_000_000


def user(pk: int = HER, username: str = "alex.m", full_name: str = "Alex M") -> dict[str, Any]:
    """A user as a thread lists them."""
    return {
        "pk": str(pk),
        "username": username,
        "full_name": full_name,
        "profile_pic_url": "https://cdn.test/p.jpg",
        "is_private": False,
    }


class FakeInstagram:
    """One account's chats; ``private_request`` stands in for instagrapi's."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.threads: dict[str, list[dict[str, Any]]] = {THREAD: []}
        self.requested: list[str] = []  # the chats in the message requests
        self.users = [user()]
        self.is_group = False
        self.accounts = {"alex.m": HER}
        self.shared_thread: str | None = None  # the one-to-one thread with HER
        self.page_size = 20
        self.before_answer: Callable[[dict[str, Any]], None] = lambda _item: None
        self.answer_with: Exception | None = None
        self.edit_page: Callable[[dict[str, Any]], None] = lambda _thread: None
        self.edit_chat: Callable[[dict[str, Any]], object] = lambda _thread: None  # in a list
        self._numbers = itertools.count(1)

    def client(self, folder: Path) -> InstagramClient:
        """An InstagramClient that talks to this."""
        client = InstagramClient(session_file=folder / "session")
        client.client.authorization_data = {"ds_user_id": str(ME)}
        client.client.private_request = self.private_request
        return client

    def add(self, *, sender: int = HER, thread_id: str = THREAD, **fields: Any) -> dict[str, Any]:
        """A new message in a thread."""
        number = next(self._numbers)
        item = {
            "item_id": str(FIRST_ID + number * 1000),
            "user_id": sender,
            "timestamp": START_US + number * 1_000_000,
            "item_type": "text",
            "is_sent_by_viewer": sender == ME,
            **fields,
        }
        self.threads.setdefault(thread_id, []).append(item)
        return item

    def paths(self) -> list[str]:
        """The endpoints asked so far."""
        return [endpoint for endpoint, _ in self.requests]

    def private_request(
        self,
        endpoint: str,
        data: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        """Answer one request."""
        self.requests.append((endpoint, dict(data or params or {})))
        if endpoint == "direct_v2/threads/get_by_participants/":
            return self._by_participants()
        if "/broadcast/" in endpoint:
            return self._broadcast(data or {})
        if self.answer_with is not None:
            raise self.answer_with
        if endpoint in ("direct_v2/inbox/", "direct_v2/pending_inbox/"):
            return {"inbox": self._inbox(endpoint, params or {}), "status": "ok"}
        if endpoint.startswith("users/"):
            return self._account(endpoint.split("/")[1])
        if endpoint.endswith("/approve/"):
            return {"status": "ok"}
        if endpoint.startswith("direct_v2/threads/"):
            return self._thread(endpoint.split("/")[2], params or {})
        raise AssertionError(endpoint)

    def _broadcast(self, data: dict[str, Any]) -> dict[str, Any]:
        if "recipient_users" in data:
            assert json.loads(data["recipient_users"]) == [[HER]]
            thread_id = self.shared_thread = NEW_THREAD
        else:
            thread_id = str(json.loads(data["thread_ids"])[0])
        fields = {"text": data.get("text"), "client_context": data["client_context"]}
        if "replied_to_item_id" in data:
            fields["replied_to_message"] = {"item_id": data["replied_to_item_id"]}
        item = self.add(sender=ME, thread_id=thread_id, **fields)
        self.before_answer(item)
        if self.answer_with is not None:
            raise self.answer_with
        keys = ("item_id", "client_context", "timestamp")
        payload = {key: item[key] for key in keys} | {"thread_id": thread_id}
        return {"status": "ok", "payload": payload}

    def _by_participants(self) -> dict[str, Any]:
        if self.shared_thread is None:
            return {"users": [user()], "status": "ok"}
        return {"thread": {"thread_id": self.shared_thread}, "users": [user()], "status": "ok"}

    def _account(self, username: str) -> dict[str, Any]:
        if username not in self.accounts:
            raise ClientNotFoundError("User not found")
        private = {"biography": "private words", "follower_count": 12}
        return {"user": user(self.accounts[username], username) | private}

    def _inbox(self, endpoint: str, params: dict[str, Any]) -> dict[str, Any]:
        chats = self.requested if "pending" in endpoint else list(self.threads)
        start = int(params.get("cursor", 0))
        end = start + self.page_size
        unreadable = {"item_id": "1"}  # instagrapi can't: no time, no sender, no kind
        page = [_thread_json(self, chat, [unreadable], True) for chat in chats[start:end]]
        for chat in page:
            self.edit_chat(chat)
        return {
            "threads": page,
            "has_older": end < len(chats),
            "oldest_cursor": str(end) if page else None,
        }

    def _thread(self, thread_id: str, params: dict[str, Any]) -> dict[str, Any]:
        newest_first = self.threads[thread_id][::-1]
        cursor = params.get("cursor")
        older = [i for i in newest_first if cursor is None or int(i["item_id"]) < int(cursor)]
        page, rest = older[: self.page_size], older[self.page_size :]
        thread = _thread_json(self, thread_id, page, bool(rest))
        self.edit_page(thread)
        return {"thread": thread}


def _thread_json(
    fake: FakeInstagram, thread_id: str, page: list[dict[str, Any]], has_older: bool
) -> dict[str, Any]:
    return {
        "thread_id": thread_id,
        "thread_v2_id": "17000000000000001",
        "items": [dict(item) for item in page],
        "users": [dict(u) for u in fake.users],
        "admin_user_ids": [],
        "last_activity_at": START_US,
        "muted": False,
        "read_state": 0,
        "named": False,
        "canonical": True,
        "pending": False,
        "archived": False,
        "thread_type": "private",
        "thread_title": "Alex M",
        "folder": 0,
        "vc_muted": False,
        "is_group": fake.is_group,
        "mentions_muted": False,
        "approval_required_for_new_members": False,
        "input_mode": 0,
        "has_older": has_older,
        "oldest_cursor": page[-1]["item_id"] if page else None,
        "prev_cursor": page[-1]["item_id"] if has_older else "MINCURSOR",
    }


def realtime(item: dict[str, Any], *, thread_id: str = THREAD, op: str = "add") -> Event:
    """The event a message arrives as over MQTT, through the real parser."""
    path = f"/direct_v2/threads/{thread_id}/items/{item['item_id']}"
    patch = {"op": op, "path": path, "value": json.dumps(item)}
    body = [{"event": "patch", "data": [patch], "seq_id": 1}]
    (event,), _ = parse_payload("146", zlib.compress(json.dumps(body).encode()))
    return event

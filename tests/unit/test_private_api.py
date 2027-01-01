"""Several threads on one instagrapi client: everybody gets their own answer."""

from __future__ import annotations

import contextlib
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import instagrapi
import requests
from requests.adapters import BaseAdapter

from instagram_mcp import private_api
from instagram_mcp.client import InstagramClient
from tests.support.instagram import user

if TYPE_CHECKING:
    from pathlib import Path

ACCOUNTS = {"alex.m": "2000", "sam.k": "3000"}


class _Instagram(BaseAdapter):
    """Instagram below instagrapi and requests: it gets the finished HTTP request."""

    def __init__(self) -> None:
        super().__init__()
        self.together = threading.Barrier(2)
        self.running = self.most_at_once = 0
        self.content_types: dict[str, str | None] = {}

    def send(self, request: requests.PreparedRequest, **_kwargs: Any) -> requests.Response:
        """Answer one request."""
        self.running += 1
        self.most_at_once = max(self.most_at_once, self.running)
        self.meet()
        self.content_types[str(request.method)] = request.headers.get("Content-Type")
        handle = str(request.url).split("/users/")[1].split("/")[0]
        response = requests.Response()
        response.status_code, response.url, response.request = 200, str(request.url), request
        response._content = json.dumps(
            {"user": user(int(ACCOUNTS[handle]), handle), "status": "ok"}
        ).encode()
        self.running -= 1
        return response

    def close(self) -> None:
        """Nothing to close."""

    def meet(self) -> None:
        """Wait for the other thread to get here too; go on alone when it can't."""
        with contextlib.suppress(threading.BrokenBarrierError):
            self.together.wait(0.2)


def _on(client: instagrapi.Client) -> _Instagram:
    """Put a client on a fake Instagram, with both threads at the worst spot at once."""
    fake = _Instagram()
    client.request_timeout = 0
    client.private.mount("https://", fake)

    def debug(message: str, *_args: Any) -> None:
        if message.startswith("last_json"):  # kept on the client, not yet returned
            fake.meet()

    client.logger = MagicMock(debug=debug)
    return fake


def _both(call: Any) -> dict[str, Any]:
    with ThreadPoolExecutor(len(ACCOUNTS)) as threads:
        return dict(zip(ACCOUNTS, threads.map(call, ACCOUNTS), strict=True))


def _look_up(client: instagrapi.Client) -> dict[str, str]:
    answers = _both(lambda handle: client.private_request(f"users/{handle}/usernameinfo/"))
    return {handle: answer["user"]["pk"] for handle, answer in answers.items()}


def test_two_lookups_at_once_never_swap_two_people(tmp_path: Path) -> None:
    client = InstagramClient(session_file=tmp_path / "session")
    fake = _on(client.client)
    found = _both(client.account_of)
    assert {handle: account.user_id for handle, account in found.items()} == ACCOUNTS
    assert fake.most_at_once == 1


def test_instagrapi_alone_swaps_them() -> None:
    """Why private_api exists. Once this fails, instagrapi can do it itself."""
    client = instagrapi.Client()
    fake = _on(client)
    assert _look_up(client) != ACCOUNTS
    assert fake.most_at_once == 2


def test_the_last_answer_stays_that_of_the_thread() -> None:
    """Errors above all are made from it, after the request."""
    client = private_api.Client()
    _on(client)
    client.private_request("users/alex.m/usernameinfo/")
    with ThreadPoolExecutor(1) as other:
        other.submit(client.private_request, "users/sam.k/usernameinfo/").result()
    assert client.last_json["user"]["username"] == "alex.m"
    assert "alex.m" in client.last_response.url


def test_a_read_never_takes_the_headers_of_a_send() -> None:
    client = private_api.Client()
    fake = _on(client)
    bodies: dict[str, Any] = {"alex.m": None, "sam.k": {"text": "hi"}}
    _both(lambda handle: client.private_request(f"users/{handle}/", data=bodies[handle]))
    assert fake.content_types == {
        "GET": None,
        "POST": "application/x-www-form-urlencoded; charset=UTF-8",
    }

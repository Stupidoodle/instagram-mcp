"""Choosing the ``client_context`` a message is sent under, before it is sent.

Every direct message carries a token its sender made up (``client_context``), and
Instagram hands it back with the message: in the answer to the send, in the realtime
event and in the history. Knowing it before the send is what makes the event of a send
recognisable even when it arrives first. instagrapi draws the token inside each send
method, so this makes it draw the one set for the running send.
"""

from __future__ import annotations

import contextlib
from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from instagrapi import Client

_chosen: ContextVar[str | None] = ContextVar("instagram_send_token", default=None)


@contextlib.contextmanager
def sending_as(token: str) -> Iterator[None]:
    """Messages sent inside go out under ``token`` (worker threads started inside too)."""
    reset = _chosen.set(token)
    try:
        yield
    finally:
        _chosen.reset(reset)


def install(client: Client) -> None:
    """Make an instagrapi client use the chosen token; without one it draws its own."""
    draw: Callable[[], str] = client.generate_mutation_token

    def generate_mutation_token() -> str:
        return _chosen.get() or draw()

    client.generate_mutation_token = generate_mutation_token

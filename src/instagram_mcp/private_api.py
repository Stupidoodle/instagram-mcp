"""instagrapi's client, safe to call from several threads at once.

instagrapi keeps the state of the request it is making on the client: the answer, the
response and the headers of one HTTP session. ``private_request`` even drops the answer it
was given and returns ``last_json``, so of two calls at the same moment each could get the
other's: two handles looked up at once would swap two people.

Here every thread has its own answer, and only one request uses the session at a time. What
instagrapi does between requests (a pause before it tries again, an upload, a download) has
its own connection or none and keeps nobody waiting.
"""

from __future__ import annotations

import threading
from typing import Any

import instagrapi


class Client(instagrapi.Client):  # type: ignore[misc]  # it has no type hints to offer
    """An instagrapi client that several threads can share."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._answer = threading.local()
        self._session_in_use = threading.RLock()
        super().__init__(*args, **kwargs)

    @property
    def last_json(self) -> Any:
        """The JSON of this thread's last request; instagrapi reads it back in many places."""
        return getattr(self._answer, "json", {})

    @last_json.setter
    def last_json(self, value: Any) -> None:
        self._answer.json = value

    @property
    def last_response(self) -> Any:
        """The response to this thread's last request."""
        return getattr(self._answer, "response", None)

    @last_response.setter
    def last_response(self, value: Any) -> None:
        self._answer.response = value

    def _send_private_request(self, *args: Any, **kwargs: Any) -> Any:
        with self._session_in_use:
            return super()._send_private_request(*args, **kwargs)

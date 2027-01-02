"""instagrapi's client, safe to call from several threads and quiet on a challenge.

instagrapi keeps the state of the request it is making on the client: the answer, the
response and the headers of one HTTP session. ``private_request`` even drops the answer it
was given and returns ``last_json``, so of two calls at the same moment each could get the
other's: two handles looked up at once would swap two people.

Here every thread has its own answer, and only one request uses the session at a time. What
instagrapi does between requests (a pause before it tries again, an upload, a download) has
its own connection or none and keeps nobody waiting.

A challenge ("was this you?") is raised and left alone. instagrapi would answer it by
itself: pick a way to get a code, which sends the owner a text message or a mail, and wait
for it. Only the login in a terminal, where somebody can type the code, switches that on.
"""

from __future__ import annotations

import sys
import threading
from typing import Any

import instagrapi
from instagrapi.exceptions import (
    AccountSuspended,
    ChallengeRequired,
    ClientError,
    ClientThrottledError,
    ClientUnauthorizedError,
    FeedbackRequired,
    LoginRequired,
    PleaseWaitFewMinutes,
    PrivateError,
    RateLimitError,
    SentryBlock,
)

# Instagram wants fewer requests. PleaseWaitFewMinutes can come with status 401.
RATE_LIMITS = (
    PleaseWaitFewMinutes,
    RateLimitError,
    ClientThrottledError,
    FeedbackRequired,
    SentryBlock,
)
RATE_LIMIT_STATUSES = frozenset({429, 467})  # 467 is Instagram's own


class BareNotFoundError(PrivateError):  # type: ignore[misc]  # no type hints there either
    """Status 404 with nothing but "Not Found".

    instagrapi calls it a hidden challenge, which is a guess: it may be one, or a post that
    is gone. So it is neither that the account is signed out nor that something doesn't
    exist (``ClientNotFoundError``), only that this one request failed.
    """


# Only the owner can get the account in again, or so it looks; the session may go on then.
NEEDS_OWNER = (ChallengeRequired, AccountSuspended, BareNotFoundError)


class SessionRefusedError(Exception):
    """The app's API didn't take a saved session; what it said is the ``__cause__``.

    Not one of instagrapi's errors, which ``login_by_sessionid`` would catch.
    """


class Client(instagrapi.Client):  # type: ignore[misc]  # it has no type hints to offer
    """An instagrapi client that several threads can share."""

    with_challenge_flow = False
    password_sent = False  # whether this client has tried to log in with the password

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

    def _user_short_from_private_stream(self, user_id: str) -> Any:
        """Where ``login_by_sessionid`` goes on when its first request failed.

        After this one it asks the website, and its answer hides the one that counts. So when
        the app's API has said what is wrong, to either request, nobody else is asked.
        """
        said_it = (LoginRequired, ClientUnauthorizedError, *NEEDS_OWNER, *RATE_LIMITS)

        def is_decisive(error: BaseException | None) -> bool:
            code = getattr(error, "code", None)
            return isinstance(error, said_it) or (
                isinstance(code, int) and code in RATE_LIMIT_STATUSES
            )

        answer = sys.exception()
        if not is_decisive(answer):
            try:
                return super()._user_short_from_private_stream(user_id)
            except ClientError as exc:
                answer = exc.__context__  # instagrapi makes a UserNotFound of whatever it was
                if not is_decisive(answer):
                    raise
        raise SessionRefusedError from answer

    def password_encrypt(self, password: str) -> str:
        """The password as a login sends it; every kind of login does so right after this."""
        encrypted: str = super().password_encrypt(password)
        self.password_sent = True
        return encrypted

    def bloks_caa_resolve_two_step_verification(
        self, send_result: dict[str, Any], verification_code: str = "", domain: str | None = None
    ) -> Any:
        """The steps of a login that wants a code; ``with_challenge_flow`` counts here too.

        instagrapi takes the first two, which can make Instagram send one, before it asks
        whether anybody can type it.
        """
        if not self.with_challenge_flow and not verification_code:
            raise ChallengeRequired("Instagram wants a code to log in")
        return super().bloks_caa_resolve_two_step_verification(
            send_result, verification_code, domain
        )

    def _send_private_request(self, *args: Any, **kwargs: Any) -> Any:
        with self._session_in_use:
            try:
                return super()._send_private_request(*args, **kwargs)
            except ChallengeRequired as exc:
                if getattr(self.last_response, "status_code", None) != 404:
                    raise
                raise BareNotFoundError("404 Not Found", response=self.last_response) from exc

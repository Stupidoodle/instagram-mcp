"""What the bridge answers when something goes wrong: JSON with a stable ``code``.

Clients branch on ``code``; ``error`` is for people and never names anybody. The codes
of calls that failed at Instagram say whether a send can have gone out: ``limited``,
``signed_out``, ``not_allowed``, ``not_found`` and ``refused`` mean Instagram said no,
``no_answer`` means it may have taken it.
"""

from __future__ import annotations

import logging
from subprocess import CalledProcessError
from typing import TYPE_CHECKING, NamedTuple

from instagrapi.exceptions import (
    AccountSuspended,
    CaptchaChallengeRequired,
    ChallengeError,
    ClientConnectionError,
    ClientError,
    ClientIncompleteReadError,
    ClientJSONDecodeError,
    ClientLoginRequired,
    ClientNotFoundError,
    ClientRequestTimeout,
    ClientThrottledError,
    ClientUnauthorizedError,
    DirectMessageRequestsDisabled,
    FeedbackRequired,
    InvalidTargetUser,
    LoginRequired,
    NotFoundError,
    PleaseWaitFewMinutes,
    PrivateAccount,
    RateLimitError,
    SentryBlock,
)
from PIL import UnidentifiedImageError
from starlette.responses import JSONResponse

from instagram_mcp.client import DownloadError, MessageNotFoundError, NoMediaError
from instagram_mcp.video import FFmpegError

if TYPE_CHECKING:
    from collections.abc import Mapping

    from starlette.requests import Request

logger = logging.getLogger("instagram_mcp.errors")


class Failure(NamedTuple):
    """An error as a client sees it."""

    status: int
    code: str
    message: str


class ApiError(Exception):
    """A request the bridge refuses or could not carry out, with its answer."""

    def __init__(
        self, status: int, code: str, message: str, *, headers: Mapping[str, str] | None = None
    ) -> None:
        super().__init__(message)
        self.failure = Failure(status, code, message)
        self.headers = headers


NO_ANSWER = Failure(502, "no_answer", "Instagram gave no answer; a send may have gone out")
REFUSED = Failure(502, "refused", "Instagram refused it")
SIGNED_OUT = Failure(503, "signed_out", "Instagram wants this account to sign in again")
_LIMITED = Failure(429, "limited", "Instagram is limiting this account")
_RATE_LIMIT_STATUSES = frozenset({429, 467})  # 467 is Instagram's own
# The request may have arrived, but its answer didn't, or made no sense.
_CUT_OFF = (
    ClientConnectionError,
    ClientIncompleteReadError,
    ClientJSONDecodeError,
    ClientRequestTimeout,
)

_KNOWN: tuple[tuple[tuple[type[Exception], ...], Failure], ...] = (
    (
        (
            PleaseWaitFewMinutes,
            RateLimitError,
            ClientThrottledError,
            FeedbackRequired,
            SentryBlock,
        ),
        _LIMITED,
    ),
    (
        (
            AccountSuspended,
            CaptchaChallengeRequired,
            ChallengeError,
            ClientLoginRequired,
            ClientUnauthorizedError,
            LoginRequired,
        ),
        SIGNED_OUT,
    ),
    (
        (DirectMessageRequestsDisabled, InvalidTargetUser, PrivateAccount),
        Failure(403, "not_allowed", "Instagram does not let this account write to them"),
    ),
    ((MessageNotFoundError,), Failure(404, "not_found", "no such message in this chat")),
    ((ClientNotFoundError, NotFoundError), Failure(404, "not_found", "Instagram has no such item")),
    ((NoMediaError,), Failure(422, "no_media", "this message has no file, or no longer")),
    ((DownloadError,), Failure(502, "download_failed", "Instagram did not hand over the file")),
    (
        (CalledProcessError, FFmpegError, UnidentifiedImageError),
        Failure(415, "unsupported_media", "the file could not be converted"),
    ),
)


def failure_of(exc: Exception) -> Failure:
    """What an exception from a call to Instagram means to a client."""
    for classes, failure in _KNOWN:
        if isinstance(exc, classes):
            return failure
    if not isinstance(exc, ClientError) or isinstance(exc, _CUT_OFF):
        return NO_ANSWER
    status = exc.code if isinstance(exc.code, int) else 0
    if status in _RATE_LIMIT_STATUSES:
        return _LIMITED
    return NO_ANSWER if status >= 500 else REFUSED


def _answer(status: int, failure: Failure, headers: Mapping[str, str] | None) -> JSONResponse:
    body = {"success": False, "error": failure.message, "code": failure.code}
    return JSONResponse(body, status_code=status, headers=headers)


async def refused(_request: Request, exc: Exception) -> JSONResponse:
    """The answer to an ``ApiError``."""
    assert isinstance(exc, ApiError)
    return _answer(exc.failure.status, exc.failure, exc.headers)


async def crashed(_request: Request, exc: Exception) -> JSONResponse:
    """The body of a 500: the code says what the exception behind it means.

    Starlette still raises the exception afterwards, so it is logged and traced as before.
    """
    return _answer(500, failure_of(exc), None)

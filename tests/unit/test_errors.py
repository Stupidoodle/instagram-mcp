"""What a failed call to Instagram means to a client, above all whether a send went out."""

from __future__ import annotations

from types import SimpleNamespace

import httpx2
import pytest
from instagrapi.exceptions import (
    CaptchaChallengeRequired,
    ChallengeRequired,
    ClientConnectionError,
    ClientError,
    ClientJSONDecodeError,
    DirectMessageRequestsDisabled,
    FeedbackRequired,
    LoginRequired,
    UnknownError,
    UserNotFound,
)
from PIL import UnidentifiedImageError

from instagram_mcp.errors import failure_of


def _http(status: int) -> SimpleNamespace:
    return SimpleNamespace(status_code=status)


@pytest.mark.parametrize(
    ("exc", "code"),
    [
        (FeedbackRequired("feedback_required"), "limited"),
        (ClientError("x", response=_http(467)), "limited"),
        (ChallengeRequired("x"), "signed_out"),
        (LoginRequired("x"), "signed_out"),
        (CaptchaChallengeRequired(), "signed_out"),
        (UnidentifiedImageError("x"), "unsupported_media"),
        (DirectMessageRequestsDisabled("x"), "not_allowed"),
        (UserNotFound("x"), "not_found"),
        (UnknownError("x"), "refused"),
        (ClientError("x", response=_http(400)), "refused"),
        (ClientError("x", response=_http(200)), "refused"),
        (ClientError("x", response=_http(502)), "no_answer"),
        (ClientJSONDecodeError("x", response=_http(200)), "no_answer"),
        (ClientConnectionError("x"), "no_answer"),
        (httpx2.ReadTimeout("x"), "no_answer"),
        (KeyError("payload"), "no_answer"),
    ],
)
def test_codes(exc: Exception, code: str) -> None:
    assert failure_of(exc).code == code

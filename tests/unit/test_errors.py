"""What a failed call to Instagram means to a client, above all whether a send went out."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import httpx2
import pytest
from instagrapi.exceptions import (
    AccountSuspended,
    CaptchaChallengeRequired,
    ChallengeRequired,
    ClientConnectionError,
    ClientError,
    ClientJSONDecodeError,
    DirectMessageRequestsDisabled,
    FeedbackRequired,
    LoginRequired,
    PleaseWaitFewMinutes,
    UnknownError,
    UserNotFound,
)
from PIL import UnidentifiedImageError

from instagram_mcp.client import MessageNotFoundError
from instagram_mcp.errors import failure_of
from tests.support.instagram import THREAD

if TYPE_CHECKING:
    from tests.support.bridge_app import Bridge


def _http(status: int) -> SimpleNamespace:
    return SimpleNamespace(status_code=status)


@pytest.mark.parametrize(
    ("exc", "code"),
    [
        (FeedbackRequired("feedback_required"), "limited"),
        (PleaseWaitFewMinutes("x", response=_http(401)), "limited"),
        (ClientError("x", response=_http(467)), "limited"),
        (AccountSuspended("x"), "signed_out"),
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


@pytest.mark.parametrize(
    ("exc", "error"),
    [
        (RuntimeError("alex.m said no: https://cdn.test/p.jpg?signature=1"), "RuntimeError"),
        (FeedbackRequired("alex.m said no"), "Instagram is limiting this account"),
        (MessageNotFoundError("message 1 not found in this thread"), "message 1 not found"),
    ],
)
@pytest.mark.parametrize("path", ["/typing", "/download", "/open_share", "/transcribe_share"])
async def test_only_our_own_words_go_out(
    app: Bridge, path: str, exc: Exception, error: str
) -> None:
    failing: Any = MagicMock(side_effect=exc)
    app.gateway.mqtt = MagicMock(indicate_activity=failing)
    app.gateway.client.open_share = failing
    app.gateway.client.download_message_media = failing
    answer = await app.http.post(path, json={"thread_id": THREAD, "message_id": "1"})
    assert (answer.status_code, answer.json()["success"]) == (502, False)
    assert error in answer.json()["error"]
    assert "alex.m" not in answer.text

"""What an answer that is, or looks like, a challenge sets off: nothing of its own."""

from __future__ import annotations

import base64
import io
import json
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import httpx2
import instagrapi
import pytest
import requests
from Cryptodome.PublicKey import RSA
from instagrapi.exceptions import ClientError
from requests.adapters import BaseAdapter

from instagram_mcp import bridge
from instagram_mcp.client import InstagramClient, SessionError
from instagram_mcp.config import Settings
from tests.support.instagram import HER, ME, THREAD, user

if TYPE_CHECKING:
    from pathlib import Path

    from starlette.applications import Starlette

    from tests.support.bridge_app import Bridge

type Answer = tuple[int, str]

CHALLENGE: Answer = (
    400,
    json.dumps(
        {
            "message": "challenge_required",
            "challenge": {
                "url": "https://i.instagram.com/challenge/1000/abc/",
                "api_path": "/challenge/1000/abc/",
                "lock": True,
                "logout": False,
            },
            "status": "fail",
        }
    ),
)
BARE_404: Answer = (404, "Not Found")  # instagrapi takes it for a challenge
UNAUTHORIZED: Answer = (401, "{}")
WRONG_PASSWORD: Answer = (400, json.dumps({"error_type": "bad_password", "status": "fail"}))
ALEX: Answer = (200, json.dumps({"user": user(HER), "status": "ok"}))


class _Instagram(BaseAdapter):
    """Instagram below instagrapi and requests: the app's API and the website."""

    def __init__(self) -> None:
        super().__init__()
        self.api, self.website = ALEX, UNAUTHORIZED
        self.drops_second = False  # the connection, on the second request
        self.asked: list[str] = []

    def send(self, request: requests.PreparedRequest, **_kwargs: Any) -> requests.Response:
        """Answer one request."""
        url = str(request.url)
        self.asked.append(url)
        if self.drops_second and len(self.asked) == 2:
            raise requests.ConnectionError
        response = requests.Response()
        response.url, response.request = url, request
        response.status_code, text = self.website if "//www." in url else self.api
        response.raw = io.BytesIO(text.encode())
        return response

    def close(self) -> None:
        """Nothing to close."""


@pytest.fixture
def instagram(monkeypatch: pytest.MonkeyPatch) -> _Instagram:
    """Takes every request of every session, also after instagrapi changes its adapters."""
    fake = _Instagram()
    monkeypatch.setattr(requests.Session, "get_adapter", lambda *_args, **_kwargs: fake)
    never_waits = SimpleNamespace(**vars(time) | {"sleep": lambda _seconds: None})
    for module in ("private", "public", "challenge"):
        monkeypatch.setattr(f"instagrapi.mixins.{module}.time", never_waits)
    return fake


ROUTES: list[tuple[str, dict[str, Any]]] = [
    ("/resolve", {"username": "alex.m"}),
    ("/first_message", {"user_id": str(HER), "text": "hi"}),
    ("/approve", {"thread_id": THREAD}),
]


@pytest.mark.parametrize(("path", "body"), ROUTES)
async def test_a_challenge_is_reported_and_left_alone(
    instagram: _Instagram, app: Bridge, path: str, body: dict[str, Any]
) -> None:
    del app.gateway.client.client.private_request  # the real one, down to the HTTP request
    instagram.api = CHALLENGE
    answer = await app.http.post(path, json=body)
    assert (answer.status_code, answer.json()["code"]) == (503, "signed_out")
    assert len(instagram.asked) == 1  # nobody was asked to send a code


@pytest.mark.parametrize(("path", "body"), ROUTES)
async def test_a_bare_404_fails_only_its_own_call(
    instagram: _Instagram, app: Bridge, path: str, body: dict[str, Any]
) -> None:
    del app.gateway.client.client.private_request
    instagram.api = BARE_404
    answer = await app.http.post(path, json=body)
    assert (answer.status_code, answer.json()["code"]) == (502, "refused")
    assert len(instagram.asked) == 1
    instagram.api = ALEX
    assert (await app.http.post("/resolve", json={"username": "alex.m"})).status_code == 200


def test_instagrapi_alone_trips_over_a_bare_404(instagram: _Instagram) -> None:
    """Why private_api turns it into an error of its own."""
    client = instagrapi.Client()
    instagram.api = BARE_404
    with pytest.raises(KeyError, match="challenge"):
        client.user_info_by_username_v1("alex.m")


@pytest.fixture
def client(tmp_path: Path) -> InstagramClient:
    """One with a saved session that hasn't been loaded yet."""
    path = tmp_path / "session"
    settings = InstagramClient(session_file=path).client.get_settings()
    settings["authorization_data"] = {"ds_user_id": str(ME), "sessionid": f"{ME}%3A{'x' * 40}"}
    path.write_text(json.dumps(settings))
    return InstagramClient(session_file=path)


@pytest.mark.parametrize("drops_second", [False, True])
@pytest.mark.parametrize("api", [CHALLENGE, BARE_404])
def test_the_saved_session_survives(
    client: InstagramClient, instagram: _Instagram, api: Answer, drops_second: bool
) -> None:
    """The website's 401, asked in place of an API that didn't answer, says nothing about it."""
    instagram.api, instagram.drops_second = api, drops_second
    before = client.session_file.read_text()
    with pytest.raises(SessionError):
        client.load_session()
    assert "www.instagram.com" in instagram.asked[-1]
    assert client.session_file.read_text() == before


def test_a_session_the_api_refuses_is_deleted(
    client: InstagramClient, instagram: _Instagram
) -> None:
    instagram.api = UNAUTHORIZED
    with pytest.raises(SessionError):
        client.load_session()
    assert not client.session_file.exists()


@pytest.fixture
def starting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Starlette:
    """A bridge with a password and no saved session, before it starts."""
    settings = Settings(
        _env_file=None,
        instagram_username="alex.m",
        instagram_password="secret",
        instagram_session_file=tmp_path / "session",
        instagram_state_db=tmp_path / "bridge.db",
        instagram_media_dir=tmp_path / "media",
        instagram_ephemeral_dir=tmp_path / "temporary",
    )
    monkeypatch.setattr(bridge, "get_settings", lambda: settings)
    monkeypatch.setattr(bridge, "gateway", None)
    key = base64.b64encode(RSA.generate(2048).public_key().export_key()).decode()
    monkeypatch.setattr(instagrapi.Client, "password_publickeys", lambda _self: (1, key))

    def prepare(client: instagrapi.Client, **_kwargs: Any) -> bool:
        client.caa_aac = "{}"
        return True

    monkeypatch.setattr(instagrapi.Client, "bloks_caa_login_prepare", prepare)
    return bridge.build_app()


@pytest.mark.parametrize("answer", [CHALLENGE, WRONG_PASSWORD, BARE_404, (200, "{}"), (500, "")])
async def test_a_refused_password_is_not_tried_again(
    starting: Starlette, instagram: _Instagram, answer: Answer
) -> None:
    """An exit would be a restart by systemd and the next try with the password."""
    instagram.api = answer
    async with starting.router.lifespan_context(starting):
        assert len(instagram.asked) == 1
        transport = httpx2.ASGITransport(app=starting)
        async with httpx2.AsyncClient(transport=transport, base_url="http://bridge") as http:
            for path, body in ROUTES:
                refused = await http.post(path, json=body)
                assert (refused.status_code, refused.json()["code"]) == (503, "signed_out")
            assert (await http.get("/health")).status_code == 200
            ready = await http.get("/ready")
            assert (ready.status_code, ready.json()["reason"]) == (503, "not_logged_in")
    assert len(instagram.asked) == 1


async def test_a_start_that_never_sent_the_password_is_tried_again(
    starting: Starlette, instagram: _Instagram, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a network, say: the process ends, and systemd starts it again."""
    monkeypatch.setattr(instagrapi.Client, "bloks_caa_login_prepare", lambda *_a, **_k: False)
    with pytest.raises(ClientError, match="preflight"):
        async with starting.router.lifespan_context(starting):
            pass
    assert instagram.asked == []

"""What an answer that is, or looks like, a challenge sets off: nothing of its own."""

from __future__ import annotations

import base64
import io
import json
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import httpx2
import instagrapi
import pytest
import requests
from Cryptodome.PublicKey import RSA
from instagrapi.exceptions import ClientConnectionError, ClientError, ClientThrottledError
from requests.adapters import BaseAdapter

from instagram_mcp import bridge
from instagram_mcp.client import InstagramClient, SessionError, interactive_login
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
SUSPENDED: Answer = (
    400,
    json.dumps(
        {
            "message": "challenge_required",
            "challenge": {"url": "https://www.instagram.com/accounts/suspended/?next=abc"},
            "status": "fail",
        }
    ),
)
BARE_404: Answer = (404, "Not Found")  # instagrapi takes it for a challenge
UNAUTHORIZED: Answer = (401, "{}")
LOGIN_REQUIRED: Answer = (403, json.dumps({"message": "login_required", "status": "fail"}))
SLOW_DOWN: Answer = (400, json.dumps({"error_type": "rate_limit_error", "status": "fail"}))
PLEASE_WAIT: Answer = (
    401,
    json.dumps({"message": "Please wait a few minutes before you try again.", "status": "fail"}),
)
TOO_MANY: Answer = (429, "{}")
LIMITED_467: Answer = (467, "{}")
ODD: Answer = (400, json.dumps({"message": "Something went wrong", "status": "fail"}))
WRONG_PASSWORD: Answer = (400, json.dumps({"error_type": "bad_password", "status": "fail"}))
# A login that goes on with a code. One text for all its steps, each of which looks for its own.
_STEPS = ("entrypoint_async", "code_entry", "code_entry_async")
_GOES_ON = " ".join(
    f'("com.bloks.www.ap.two_step_verification.{step}" (f4i (dkc "context_data") (dkc "abc")))'
    for step in _STEPS
)
WANTS_A_CODE: Answer = (
    200,
    json.dumps({"layout": {"bloks_payload": {"action": _GOES_ON}}, "status": "ok"}),
)
ALEX: Answer = (200, json.dumps({"user": user(HER), "status": "ok"}))


class _Instagram(BaseAdapter):
    """Instagram below instagrapi and requests: the app's API and the website."""

    def __init__(self) -> None:
        super().__init__()
        self.api: Answer | None = ALEX  # None: no connection
        self.website, self.password = UNAUTHORIZED, WRONG_PASSWORD
        self.stream: list[Answer | None] = []  # for the app's second request, when it differs
        self.inbox: list[Answer | None] = []  # for the inbox request after login, when it differs
        self.asked: list[str] = []
        self.logins: list[requests.PreparedRequest] = []  # the ones with the password

    def send(self, request: requests.PreparedRequest, **_kwargs: Any) -> requests.Response:
        """Answer one request."""
        url = str(request.url)
        self.asked.append(url)
        answer = self.website if "//www." in url else self.api
        if self.stream and "/info_stream/" in url:
            (answer,) = self.stream
        if self.inbox and "/direct_v2/inbox/" in url:
            (answer,) = self.inbox
        if "send_login_request" in url:
            self.logins.append(request)
            answer = self.password
        if answer is None:
            raise requests.ConnectionError
        response = requests.Response()
        response.url, response.request = url, request
        response.status_code, text = answer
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


@pytest.fixture(scope="module")
def public_key() -> str:
    """Instagram's, which the password is encrypted with."""
    return base64.b64encode(RSA.generate(2048).public_key().export_key()).decode()


@pytest.fixture
def starting(tmp_path: Path, public_key: str, monkeypatch: pytest.MonkeyPatch) -> Starlette:
    """A bridge with a password and no saved session, before it starts."""
    settings = Settings(
        _env_file=None,
        instagram_username="alex.m",
        instagram_password="secret",
        instagram_session_file=tmp_path / "session",
        instagram_seen_db=tmp_path / "seen.db",
        instagram_state_db=tmp_path / "bridge.db",
        instagram_media_dir=tmp_path / "media",
        instagram_ephemeral_dir=tmp_path / "temporary",
    )
    monkeypatch.setattr(bridge, "get_settings", lambda: settings)
    monkeypatch.setattr(bridge, "gateway", None)
    monkeypatch.setattr(instagrapi.Client, "password_publickeys", lambda _self: (1, public_key))

    def prepare(client: instagrapi.Client, **_kwargs: Any) -> bool:
        client.caa_aac = "{}"
        return True

    monkeypatch.setattr(instagrapi.Client, "bloks_caa_login_prepare", prepare)
    return bridge.build_app()


@pytest.mark.parametrize(
    "answer",
    [CHALLENGE, SUSPENDED, WRONG_PASSWORD, WANTS_A_CODE, BARE_404, (200, "{}"), (500, "")],
)
async def test_a_refused_password_is_not_tried_again(
    starting: Starlette, instagram: _Instagram, answer: Answer
) -> None:
    """An exit would be a restart by systemd and the next try with the password."""
    instagram.password = answer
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


@pytest.fixture
def session(starting: Starlette, tmp_path: Path) -> Path:
    """The saved session of an account that was logged in before."""
    path = tmp_path / "session"
    settings = InstagramClient(session_file=path).client.get_settings()
    settings["authorization_data"] = {"ds_user_id": str(ME), "sessionid": f"{ME}%3A{'x' * 40}"}
    path.write_text(json.dumps(settings))
    return path


def _read(path: Path) -> str | None:
    return path.read_text() if path.exists() else None


async def _reason(starting: Starlette) -> str | None:
    """Start the bridge and ask it why it isn't ready; None when it is."""
    async with starting.router.lifespan_context(starting):
        transport = httpx2.ASGITransport(app=starting)
        async with httpx2.AsyncClient(transport=transport, base_url="http://bridge") as http:
            reason: str | None = (await http.get("/ready")).json().get("reason")
            return reason


OVER = [UNAUTHORIZED, LOGIN_REQUIRED]


@pytest.mark.parametrize("answer", OVER)
async def test_a_session_that_is_over_makes_room_for_a_new_one(
    starting: Starlette,
    session: Path,
    instagram: _Instagram,
    monkeypatch: pytest.MonkeyPatch,
    answer: Answer,
) -> None:
    device = json.loads(_read(session))["uuids"]

    def log_in(client: instagrapi.Client, _result: dict[str, Any]) -> bool:
        client.authorization_data = {"ds_user_id": str(ME), "sessionid": "new"}
        instagram.api = (200, json.dumps({"seq_id": 1, "snapshot_at_ms": 2, "status": "ok"}))
        return True

    monkeypatch.setattr(instagrapi.Client, "bloks_apply_login_response", log_in)
    monkeypatch.setattr(instagrapi.Client, "login_flow", lambda _self: True)
    monkeypatch.setattr(bridge, "MQTTManager", MagicMock())
    instagram.api, instagram.password = answer, (200, "{}")
    assert await _reason(starting) is None
    assert len(instagram.asked) == 3  # the old session, the password, the inbox
    (login,) = instagram.logins
    assert "Authorization" not in login.headers
    saved = json.loads(_read(session))
    assert saved["authorization_data"]["sessionid"] == "new"
    assert saved["uuids"] == device  # a login from a new device looks suspicious


@pytest.mark.parametrize("answer", OVER)
async def test_a_session_that_is_over_and_a_refused_password(
    starting: Starlette, session: Path, instagram: _Instagram, answer: Answer
) -> None:
    instagram.api = answer
    assert await _reason(starting) == "not_logged_in"
    assert (len(instagram.asked), len(instagram.logins)) == (2, 1)
    assert _read(session) is None


@pytest.mark.parametrize("website", [UNAUTHORIZED, ALEX])
@pytest.mark.parametrize("answer", [CHALLENGE, SUSPENDED, BARE_404])
async def test_a_challenged_session_waits_for_its_owner(
    starting: Starlette, session: Path, instagram: _Instagram, answer: Answer, website: Answer
) -> None:
    """Whatever the website says, which instagrapi would ask next."""
    before = _read(session)
    instagram.api, instagram.website = answer, website
    assert await _reason(starting) == "not_logged_in"
    assert (len(instagram.asked), len(instagram.logins)) == (1, 0)
    assert _read(session) == before


async def test_no_answer_says_nothing_about_the_session(
    starting: Starlette, session: Path, instagram: _Instagram
) -> None:
    before = _read(session)
    instagram.api = None
    with pytest.raises(ClientConnectionError):
        await _reason(starting)
    assert (len(instagram.asked), len(instagram.logins)) == (1, 0)
    assert _read(session) == before


@pytest.mark.parametrize("website", [UNAUTHORIZED, ALEX])
@pytest.mark.parametrize(
    "answers",
    [
        [PLEASE_WAIT],
        [SLOW_DOWN],
        [TOO_MANY],
        [ODD, PLEASE_WAIT],
        [ODD, TOO_MANY],
        [ODD, LIMITED_467],
    ],
)
async def test_a_rate_limit_ends_the_start_at_once(
    starting: Starlette,
    session: Path,
    instagram: _Instagram,
    answers: list[Answer],
    website: Answer,
) -> None:
    """Also one with status 401: nobody else is asked, and the session may be good."""
    before = _read(session)
    instagram.api, *instagram.stream = answers
    instagram.website = website
    with pytest.raises((SessionError, ClientThrottledError)):
        await _reason(starting)
    assert (len(instagram.asked), len(instagram.logins)) == (len(answers), 0)
    assert _read(session) == before


@pytest.mark.parametrize("answer", [CHALLENGE, SUSPENDED, BARE_404])
async def test_the_second_request_can_ask_for_the_owner(
    starting: Starlette, session: Path, instagram: _Instagram, answer: Answer
) -> None:
    before = _read(session)
    instagram.api, instagram.stream = ODD, [answer]
    assert await _reason(starting) == "not_logged_in"
    assert (len(instagram.asked), len(instagram.logins)) == (2, 0)
    assert _read(session) == before


@pytest.mark.parametrize("website", [UNAUTHORIZED, ALEX])
async def test_the_second_request_can_say_the_session_is_over(
    starting: Starlette, session: Path, instagram: _Instagram, website: Answer
) -> None:
    instagram.api, instagram.stream, instagram.website = ODD, [UNAUTHORIZED], website
    assert await _reason(starting) == "not_logged_in"
    assert (len(instagram.asked), len(instagram.logins)) == (3, 1)
    assert _read(session) is None


@pytest.mark.parametrize("stream", [[], [None]])
async def test_the_website_has_no_say_in_it(
    starting: Starlette, session: Path, instagram: _Instagram, stream: list[Answer | None]
) -> None:
    """Instagrapi asks it when the app's API makes no sense, and it refuses good sessions too."""
    before = _read(session)
    instagram.api, instagram.stream = ODD, stream
    with pytest.raises(SessionError):
        await _reason(starting)
    assert "//www.instagram.com/" in instagram.asked[-1]
    assert instagram.logins == []
    assert _read(session) == before


async def _assert_signed_out(starting: Starlette, tmp_path: Path) -> None:
    g = bridge.running()
    assert g.self_user_id == ""
    assert g._sweeper is None
    assert g.seen_log is None
    assert not (tmp_path / "seen.db").exists()
    transport = httpx2.ASGITransport(app=starting)
    async with httpx2.AsyncClient(transport=transport, base_url="http://bridge") as http:
        assert (await http.get("/health")).status_code == 200
        ready = await http.get("/ready")
        assert (ready.status_code, ready.json()["reason"]) == (503, "not_logged_in")
        refused = await http.post("/resolve", json={"username": "alex.m"})
        assert (refused.status_code, refused.json()["code"]) == (503, "signed_out")


@pytest.mark.parametrize("answer", [CHALLENGE, SUSPENDED, BARE_404])
async def test_an_inbox_challenge_at_startup_waits_for_its_owner(
    starting: Starlette,
    session: Path,
    instagram: _Instagram,
    tmp_path: Path,
    answer: Answer,
) -> None:
    """Session loaded, then get_iris_info() hits NEEDS_OWNER: signed out, nothing leaked."""
    before = _read(session)
    instagram.api, instagram.inbox = ALEX, [answer]
    async with starting.router.lifespan_context(starting):
        await _assert_signed_out(starting, tmp_path)
    assert (len(instagram.asked), len(instagram.logins)) == (2, 0)
    assert _read(session) == before


@pytest.mark.parametrize("answer", [CHALLENGE, SUSPENDED, BARE_404])
async def test_a_login_prepare_challenge_waits_for_its_owner(
    starting: Starlette,
    instagram: _Instagram,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    answer: Answer,
) -> None:
    """NEEDS_OWNER before password_sent still stays signed out instead of restart-looping."""
    session_path = tmp_path / "session"
    before = _read(session_path)

    def prepare(client: instagrapi.Client, **_kwargs: Any) -> bool:
        client.private_request("bloks/apps/com.bloks.www.caa.login.process_client_data/")
        return True

    monkeypatch.setattr(instagrapi.Client, "bloks_caa_login_prepare", prepare)
    instagram.api = answer
    async with starting.router.lifespan_context(starting):
        assert not bridge.running().client.client.password_sent
        await _assert_signed_out(starting, tmp_path)
    assert (len(instagram.asked), len(instagram.logins)) == (1, 0)
    assert _read(session_path) == before


def test_the_login_in_a_terminal_asks_for_the_code(
    starting: Starlette, instagram: _Instagram, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one place that goes on to the steps that make Instagram send one."""
    monkeypatch.setattr("instagram_mcp.config.get_settings", bridge.get_settings)
    monkeypatch.setattr("instagram_mcp.config.setup_logging", lambda _level: None)
    monkeypatch.setattr("builtins.input", lambda: "123456")
    instagram.api = instagram.password = WANTS_A_CODE
    with pytest.raises(ClientError, match="did not return a session"):  # the fake never lets go
        interactive_login()
    steps = [url.rstrip("/").rpartition(".")[2] for url in instagram.asked]
    assert steps == ["send_login_request", *_STEPS]

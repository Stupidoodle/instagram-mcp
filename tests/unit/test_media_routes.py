"""Media as bytes: a message's file out, and uploads in."""

from __future__ import annotations

import io
import time
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import httpx2
import pytest
from instagrapi.exceptions import ClientThrottledError
from PIL import Image

from instagram_mcp import uploads
from instagram_mcp.client import media_stem
from instagram_mcp.ephemeral import sweep
from tests.support.instagram import ME, THREAD

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from tests.support.bridge_app import Bridge

MESSAGE = "30000000000000000000000000000000001"
STEM = media_stem(THREAD, MESSAGE)
CDN = {
    "thumbnail_url": "https://cdn.test/p.jpg",
    "image_versions2": {"candidates": [{"url": "https://cdn.test/p.jpg", "height": 1, "width": 1}]},
    "id": "1",
    "media_type": 1,
}


def _photo(kind: str) -> bytes:
    out = io.BytesIO()
    Image.effect_noise((400, 400), 50).convert("RGB").save(out, kind)
    return out.getvalue()


def _jpeg() -> bytes:
    return _photo("JPEG")


def _cdn(content: bytes = b"jpeg", status: int = 200) -> Any:
    request = httpx2.Request("GET", "https://cdn.test/p.jpg")
    headers = {"content-type": "image/jpeg"}
    answer = httpx2.Response(status, content=content, headers=headers, request=request)
    return patch("instagram_mcp.client.httpx2.get", return_value=answer)


async def _get(app: Bridge, message_id: str = MESSAGE, **params: str) -> httpx2.Response:
    query = {"thread_id": THREAD, "message_id": message_id} | params
    return await app.http.get("/media", params=query)


def _keep(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


class TestStoredFiles:
    @pytest.mark.parametrize(
        ("place", "content_type"),
        [
            (f"media/{THREAD}/{STEM}.jpg", "image/jpeg"),  # came in live
            (f"media/{STEM}.mp4", "video/mp4"),  # fetched with /download
            (f"temporary/{STEM}.jpg", "image/jpeg"),  # view once
            (f"media/{THREAD}/{STEM}-cover.webp", "image/webp"),  # a shared reel
            (f"media/{THREAD}/{STEM}.bin", "application/octet-stream"),
        ],
    )
    async def test_it_comes_as_bytes(self, app: Bridge, place: str, content_type: str) -> None:
        _keep(app.folder / place, b"the file")
        answer = await _get(app)
        assert (answer.status_code, answer.content) == (200, b"the file")
        assert answer.headers["content-type"] == content_type
        assert answer.headers["content-length"] == "8"
        assert answer.headers["cache-control"] == "no-store"
        assert app.instagram.requests == []

    @pytest.mark.parametrize(
        "ids",
        [
            {"thread_id": ".."},
            {"thread_id": f"{THREAD}/../.."},
            {"thread_id": ""},
            {"message_id": "*"},
            {"message_id": "../../secret"},
            {"message_id": "/etc/passwd"},
        ],
    )
    async def test_only_ids_are_taken(self, app: Bridge, ids: dict[str, str]) -> None:
        _keep(app.folder / "secret.jpg", b"secret")
        query = {"thread_id": THREAD, "message_id": MESSAGE} | ids
        answer = await app.http.get("/media", params=query)
        assert (answer.status_code, answer.json()["code"]) == (400, "bad_request")
        assert app.instagram.requests == []

    @pytest.mark.parametrize("linked", ["the file", "its folder"])
    async def test_a_link_out_of_the_folders_is_not_followed(
        self, app: Bridge, linked: str
    ) -> None:
        outside = app.folder / "outside"
        _keep(outside / f"{STEM}.jpg", b"secret")
        folder = app.media / THREAD
        if linked == "the file":
            folder.mkdir(parents=True)
            (folder / f"{STEM}.jpg").symlink_to(outside / f"{STEM}.jpg")
        else:
            app.media.mkdir()
            folder.symlink_to(outside, target_is_directory=True)
        answer = await _get(app)
        assert (answer.status_code, answer.json()["code"]) == (404, "not_found")


class TestFetchedFiles:
    async def test_it_lies_in_the_temporary_folder_and_expires(self, app: Bridge) -> None:
        item = app.instagram.add(item_type="media", media=CDN)
        with _cdn():
            answer = await _get(app, item["item_id"])
        assert (answer.status_code, answer.content) == (200, b"jpeg")
        (kept,) = app.temporary.iterdir()
        assert kept.stat().st_mode & 0o777 == 0o600
        assert app.temporary.stat().st_mode & 0o777 == 0o700
        assert not app.media.exists()
        with _cdn() as again:
            assert (await _get(app, item["item_id"])).content == b"jpeg"
        again.assert_not_called()
        assert sweep(app.temporary, max_age_s=900, now=time.time() + 901) == 1

    @pytest.mark.parametrize("view_mode", ["once", "replayable"])
    @pytest.mark.parametrize("keep", [True, False])
    async def test_view_once_is_kept_while_the_switch_is_on(
        self, app: Bridge, view_mode: str, keep: bool
    ) -> None:
        assert app.gateway.client.PERMANENT_MEDIA is True
        app.gateway.client.PERMANENT_MEDIA = keep
        visual = {"view_mode": view_mode, "media": CDN}
        item = app.instagram.add(item_type="raven_media", visual_media=visual)
        with _cdn():
            assert (await _get(app, item["item_id"])).content == b"jpeg"
        name = f"{media_stem(THREAD, item['item_id'])}.jpg"
        assert (app.media / THREAD / name).exists() is keep
        assert (app.temporary / name).exists() is not keep

    async def test_an_old_one_is_found_from_its_page(self, app: Bridge) -> None:
        item = app.instagram.add(item_type="media", media=CDN)
        for _ in range(130):
            app.instagram.add(text="...")
        cursor = app.instagram.threads[THREAD][5]["item_id"]
        with _cdn():
            assert (await _get(app, item["item_id"])).status_code == 404
            assert (await _get(app, item["item_id"], cursor=cursor)).status_code == 200

    async def test_the_cover_of_a_share(self, app: Bridge) -> None:
        card = {"preview_url": "https://cdn.test/p.jpg", "target_url": "https://cdn.test/reel/A/"}
        item = app.instagram.add(item_type="xma_clip", xma_clip=[card])
        with _cdn(b"cover"):
            assert (await _get(app, item["item_id"])).content == b"cover"

    async def test_what_has_no_file(self, app: Bridge) -> None:
        item = app.instagram.add(text="hi")
        answer = await _get(app, item["item_id"])
        assert (answer.status_code, answer.json()["code"]) == (422, "no_media")

    async def test_a_limit_is_passed_on_at_once(self, app: Bridge) -> None:
        app.instagram.answer_with = ClientThrottledError("429 Too Many Requests")
        with patch("instagram_mcp.client.time.sleep") as wait:
            answer = await _get(app)
        wait.assert_not_called()
        assert (answer.status_code, answer.json()["code"]) == (429, "limited")
        assert len(app.instagram.requests) == 1

    async def test_a_file_instagram_keeps(self, app: Bridge) -> None:
        item = app.instagram.add(item_type="media", media=CDN)
        with _cdn(status=403):
            answer = await _get(app, item["item_id"])
        assert (answer.status_code, answer.json()["code"]) == (502, "download_failed")
        assert "cdn.test" not in answer.text
        assert list(app.temporary.iterdir()) == []


async def _upload(
    app: Bridge, path: str, content: bytes, content_type: str, **extra: Any
) -> httpx2.Response:
    headers = {"content-type": content_type} | extra.pop("headers", {})
    params = {"thread_id": THREAD} | extra
    return await app.http.post(path, params=params, content=content, headers=headers)


class TestUploads:
    async def test_a_photo(self, app: Bridge) -> None:
        sent: list[bytes] = []
        ig = app.gateway.client.client
        ig._photo_rupload = lambda photo, _name: sent.append(photo) or "555"
        headers = {"Idempotency-Key": "key-1", "X-Sent-By": "crm"}
        answer = await _upload(app, "/send_media", _jpeg(), "image/jpeg", headers=headers)
        (item,) = app.instagram.threads[THREAD]
        assert answer.status_code == 200, answer.text
        assert answer.json()["message_id"] == item["item_id"]
        again = await _upload(app, "/send_media", _jpeg(), "image/jpeg", headers=headers)
        assert again.json() == answer.json()
        assert len(sent) == 1
        app.push(item | {"item_type": "text"})
        (event,) = await app.events()
        assert (event["idempotency_key"], event["sent_by"]) == ("key-1", "crm")

    @pytest.mark.parametrize(
        ("content", "content_type", "method"),
        [
            (_photo("PNG"), "image/png", "send_photo"),
            (_photo("WEBP"), "image/webp; x=y", "send_photo"),
            (b"\0\0\0\x18ftypmp42", "video/mp4", "send_video"),
        ],
    )
    async def test_the_type_decides_how_it_is_sent(
        self, app: Bridge, content: bytes, content_type: str, method: str
    ) -> None:
        seen = _watch(app, method)
        answer = await _upload(app, "/send_media", content, content_type)
        assert answer.status_code == 502  # the stand-in confirms nothing
        ((path, held, mode),) = seen
        assert (held, mode) == (content, 0o700)
        assert not path.parent.exists()  # gone with the request

    async def test_view_once(self, app: Bridge) -> None:
        with patch.object(app.gateway.client, "send_disappearing", return_value="9") as send:
            answer = await _upload(app, "/send_media", _jpeg(), "image/jpeg", view_mode="once")
        assert answer.json() == {"success": True, "message_id": "9", "timestamp": None}
        assert send.call_args.args[1:] == (THREAD, "once")

    @pytest.mark.parametrize("content_type", ["audio/ogg; codecs=opus", "audio/mp4"])
    async def test_a_voice_message_is_always_converted(
        self, app: Bridge, content_type: str
    ) -> None:
        uploaded: list[bytes] = []
        ig = app.gateway.client.client
        ig._voice_rupload = lambda audio, _id, _key: uploaded.append(audio) or "555"

        def to_m4a(source: Path, folder: Path) -> Path:
            assert source.read_bytes() == b"a recording"
            (folder / "clip.m4a").write_bytes(b"aac")
            return folder / "clip.m4a"

        with patch("instagram_mcp.client.to_m4a", side_effect=to_m4a) as convert:
            answer = await _upload(app, "/send_voice", b"a recording", content_type)
        convert.assert_called_once()
        assert uploaded == [b"aac"]
        (item,) = app.instagram.threads[THREAD]
        assert answer.json()["message_id"] == item["item_id"]
        assert item["user_id"] == ME

    @pytest.mark.parametrize(
        ("path", "content", "content_type", "expected"),
        [
            ("/send_media", b"", "image/jpeg", (400, "bad_request")),
            ("/send_media", b"GIF89a", "image/gif", (415, "unsupported_media")),
            ("/send_media", b"<html>", "image/jpeg", (415, "unsupported_media")),
            ("/send_media", b"a recording", "audio/ogg", (415, "unsupported_media")),
            ("/send_media", b"%PDF" * 100, "application/pdf", (415, "unsupported_media")),
            ("/send_media", b"x" * 100, "application/octet-stream", (415, "unsupported_media")),
            ("/send_media", b"x" * 100, "", (413, "too_large")),
            ("/send_voice", b"x" * 100, "application/octet-stream", (415, "unsupported_media")),
            ("/send", b"x" * 100, "application/json", (413, "too_large")),
            ("/first_message", b"x" * 100, "application/json", (413, "too_large")),
            ("/send_media", b"\xff\xd8\xff" + b"x" * 100, "image/jpeg", (413, "too_large")),
            ("/send_voice", _jpeg(), "image/jpeg", (415, "unsupported_media")),
            ("/send_voice", b"x" * 100, "audio/ogg", (413, "too_large")),
        ],
    )
    async def test_refusals(  # noqa: PLR0917
        self,
        app: Bridge,
        monkeypatch: pytest.MonkeyPatch,
        path: str,
        content: bytes,
        content_type: str,
        expected: tuple[int, str],
    ) -> None:
        monkeypatch.setattr(uploads, "MAX_BYTES", 99)
        answer = await _upload(app, path, content, content_type)
        assert (answer.status_code, answer.json()["code"]) == expected
        assert app.instagram.requests == []

    @pytest.mark.parametrize(
        ("photo", "content_type"),
        [
            (_jpeg()[:2000], "image/jpeg"),  # cut off on the way
            (b"\x89PNG\r\n\x1a\n" + b"x" * 500, "image/png"),
            (b"RIFF\0\0\0\0WEBPVP8 ", "image/webp"),
        ],
    )
    async def test_a_broken_photo_never_leaves(
        self, app: Bridge, photo: bytes, content_type: str
    ) -> None:
        answer = await _upload(app, "/send_media", photo, content_type)
        assert (answer.status_code, answer.json()["code"]) == (415, "unsupported_media")
        assert app.instagram.requests == []

    async def test_a_body_without_a_length_is_cut_off_too(
        self, app: Bridge, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(uploads, "MAX_BYTES", 99)

        async def endless() -> Any:
            while True:
                yield b"\xff\xd8\xff" * 10

        headers = {"content-type": "image/jpeg"}
        answer = await app.http.post(
            "/send_media", params={"thread_id": THREAD}, content=endless(), headers=headers
        )
        assert answer.status_code == 413

    async def test_a_bad_view_mode_or_chat(self, app: Bridge) -> None:
        for query in ({"view_mode": "twice"}, {"thread_id": "../1"}):
            answer = await _upload(app, "/send_media", _jpeg(), "image/jpeg", **query)
            assert (answer.status_code, answer.json()["code"]) == (400, "bad_request")


def _watch(app: Bridge, method: str) -> list[tuple[Path, bytes, int]]:
    """Stands in for one of the client's sends and notes the file it was given."""
    seen: list[tuple[Path, bytes, int]] = []

    def send(path: Path, **_kwargs: Any) -> None:
        seen.append((path, path.read_bytes(), path.parent.stat().st_mode & 0o777))

    stand_in: Callable[..., None] = send
    setattr(app.gateway.client, method, stand_in)
    return seen

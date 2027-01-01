"""A file sent as the request's body, on disk only while it is being passed on."""

from __future__ import annotations

import contextlib
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from starlette.concurrency import run_in_threadpool

from instagram_mcp.errors import ApiError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from starlette.requests import Request

MAX_BYTES = 25 * 1024 * 1024


class _Format(NamedTuple):
    suffix: str
    offset: int
    magic: bytes


_VISUAL = {
    "image/jpeg": _Format(".jpg", 0, b"\xff\xd8\xff"),
    "image/png": _Format(".png", 0, b"\x89PNG"),
    "image/webp": _Format(".webp", 8, b"WEBP"),
    "video/mp4": _Format(".mp4", 4, b"ftyp"),
}


def is_upload(request: Request) -> bool:
    """Whether the body is the file itself, and not JSON that names a path."""
    return _type(request).startswith(("image/", "video/", "audio/"))


@contextlib.asynccontextmanager
async def received_visual(request: Request) -> AsyncIterator[Path]:
    """The body as a photo or video file; it is gone when the block ends.

    Raises:
        ApiError: If it is empty, too large, or not what Instagram takes.
    """
    wanted = _VISUAL.get(_type(request))
    if wanted is None:
        raise ApiError(415, "unsupported_media", f"send one of {', '.join(_VISUAL)}")
    data = await _read(request)
    if not data.startswith(wanted.magic, wanted.offset):
        raise ApiError(415, "unsupported_media", f"this is not {_type(request)}")
    async with _as_file(data, wanted.suffix) as path:
        yield path


@contextlib.asynccontextmanager
async def received_audio(request: Request) -> AsyncIterator[Path]:
    """The body as a sound file, of any kind ffmpeg reads; gone when the block ends.

    Raises:
        ApiError: If it is empty, too large, or not audio.
    """
    if not _type(request).startswith("audio/"):
        raise ApiError(415, "unsupported_media", "send audio")
    # No .m4a suffix, whatever it is: that would skip the conversion to what Instagram takes.
    async with _as_file(await _read(request), ".audio") as path:
        yield path


def _type(request: Request) -> str:
    return request.headers.get("content-type", "").partition(";")[0].strip().lower()


async def _read(request: Request) -> bytearray:
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_BYTES:
        raise _too_large()
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > MAX_BYTES:
            raise _too_large()
    if not data:
        raise ApiError(400, "bad_request", "the body is empty")
    return data


def _too_large() -> ApiError:
    return ApiError(413, "too_large", f"at most {MAX_BYTES // (1024 * 1024)} MiB")


@contextlib.asynccontextmanager
async def _as_file(data: bytearray, suffix: str) -> AsyncIterator[Path]:
    """Bytes as a file in a folder only this user can open."""
    with tempfile.TemporaryDirectory(prefix="instagram-upload-") as folder:
        path = Path(folder) / f"upload{suffix}"
        await run_in_threadpool(path.write_bytes, data)
        yield path

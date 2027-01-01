"""The files the bridge keeps of messages, found by chat and message id alone.

No path ever comes from a request: ids are digits, and a file counts only when it really
lies in one of the media folders, whatever a link in them points to.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from instagram_mcp.client import SUFFIXES, media_stem

if TYPE_CHECKING:
    from pathlib import Path

_TYPES = {suffix: content_type for content_type, suffix in SUFFIXES.items()}


def content_type(path: Path) -> str:
    """The type a stored file is served as."""
    return _TYPES.get(path.suffix.lower(), "application/octet-stream")


class MediaFiles:
    """Looks up what was saved for a message."""

    def __init__(self, media_dir: Path, temporary_dir: Path) -> None:
        self._media_dir = media_dir
        self.temporary_dir = temporary_dir

    def stored(self, thread_id: str, message_id: str) -> Path | None:
        """A message's photo, video or voice clip, or the cover of what it shares."""
        stem = media_stem(thread_id, message_id)
        for name in (f"{stem}.*", f"{stem}-cover.*"):
            # Live media lies in a folder per chat, /download saves beside those folders.
            for root, folder in (
                (self._media_dir, thread_id),
                (self._media_dir, ""),
                (self.temporary_dir, ""),
            ):
                for path in sorted((root / folder).glob(name)):
                    if path.is_file() and path.resolve().is_relative_to(root.resolve()):
                        return path
        return None

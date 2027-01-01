"""A running bridge on a fake Instagram: HTTP routes, the event stream, real instagrapi code."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

from instagram_mcp.bridge import Gateway
from instagram_mcp.event_log import EventLog
from instagram_mcp.hourly_limits import HourlyLimits
from instagram_mcp.marked_sends import MarkedSends
from instagram_mcp.media import InboundMedia
from instagram_mcp.media_files import MediaFiles
from instagram_mcp.send_log import SendLog
from tests.support.instagram import ME, THREAD, FakeInstagram, realtime

if TYPE_CHECKING:
    from pathlib import Path

    import httpx2

TEXT = {"thread_id": THREAD, "text": "see you at nine"}


class Bridge:
    """A running bridge on a fake Instagram, with one client on its event stream."""

    def __init__(self, folder: Path, http: httpx2.AsyncClient) -> None:
        self.http = http
        self.folder = folder
        self.media, self.temporary = folder / "media", folder / "temporary"
        self.instagram = FakeInstagram()
        self.start()

    def start(self) -> None:
        """(Re)start the gateway; the state file stays."""
        g = self.gateway = Gateway.__new__(Gateway)  # no login, no MQTT
        g.settings = MagicMock(
            instagram_media_dir=self.media, instagram_ephemeral_dir=self.temporary
        )
        g.client = self.instagram.client(self.folder)
        g.self_user_id, g.mqtt, g.seen_log = str(ME), None, None
        g.events, g._subscribers, g._loop = EventLog(10), set(), asyncio.get_running_loop()
        log = SendLog(self.folder / "bridge.db")
        g.sends = MarkedSends(log, g.client.new_send_token, hold=0.5)
        g.limits = HourlyLimits(self.folder / "bridge.db")
        g.files = MediaFiles(self.media, self.temporary)
        g._media = InboundMedia(
            self_user_id=str(ME),
            download=g._download_media,
            transcribe=g._transcribe,
            describe_share=g._describe_share,
            deliver=g._deliver,
            mark_own=g.sends.mark_event,
        )
        self.stream = g.add_subscriber()

    def stop(self) -> None:
        """Close the state file."""
        self.gateway.sends.close()
        self.gateway.limits.close()

    def push(self, item: dict[str, Any], **kwargs: Any) -> None:
        """A message arrives over MQTT (callable from any thread, like the reader's)."""
        self.gateway._on_event(realtime(item, **kwargs))

    async def events(self) -> list[dict[str, Any]]:
        """What went out on the stream so far."""
        await asyncio.sleep(0.01)
        assert self.gateway._media is not None
        await self.gateway._media.drain()
        frames = [self.stream.get_nowait() for _ in range(self.stream.qsize())]
        return [json.loads(str(f).split("data: ", 1)[1]) for f in frames]

    async def send(self, headers: dict[str, str] | None = None, **body: Any) -> httpx2.Response:
        """POST /send."""
        return await self.http.post("/send", json=TEXT | body, headers=headers or {})

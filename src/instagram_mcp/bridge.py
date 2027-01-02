"""Instagram gateway daemon — the single owner of the Instagram connection.

One process holds the one MQTT (Iris) connection and the one instagrapi login,
and exposes the *domain* of Instagram DMs, not the plumbing:

- Commands over HTTP: send / send_media / send_voice / react / mark_read /
  typing / download, plus reads threads / thread / messages / search.
- Domain events over SSE (GET /events): message, reaction, read, typing,
  unsent, edited — broadcast to every subscriber; each client filters to the
  threads it cares about.

This mirrors the WhatsApp Go bridge: many Claude sessions share ONE upstream
connection instead of each opening its own (which Instagram's Iris starves down
to the most-recent socket). The per-session `instagram-mcp` is a thin client of
this daemon — it consumes /events and POSTs commands, and never touches MQTT.

Run: `uv run instagram-bridge` (defaults to 127.0.0.1:8082).
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import re
import sys
import time
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import httpx2
import uvicorn
from opentelemetry import trace
from opentelemetry.propagate import inject
from opentelemetry.trace import SpanKind, StatusCode
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.requests import ClientDisconnect
from starlette.responses import FileResponse, JSONResponse, StreamingResponse
from starlette.routing import Route

from instagram_mcp import instruments, replies
from instagram_mcp.client import (
    AuthenticationError,
    InstagramClient,
    InstagramClientError,
    MessageNotFoundError,
    PasswordRefusedError,
    SessionChallengedError,
    SessionError,
    media_stem,
    save_url,
    share_downloads,
)
from instagram_mcp.config import get_settings, setup_logging
from instagram_mcp.ephemeral import sweep
from instagram_mcp.errors import (
    NO_ANSWER,
    REFUSED,
    SIGNED_OUT,
    ApiError,
    crashed,
    failure_of,
    refused,
)
from instagram_mcp.event_log import EventLog
from instagram_mcp.hourly_limits import HourlyLimits
from instagram_mcp.http_telemetry import HttpServerTelemetry
from instagram_mcp.marked_sends import MarkedSends, mark_from_headers
from instagram_mcp.media import InboundMedia
from instagram_mcp.media_files import MediaFiles, content_type
from instagram_mcp.models.api import (
    ApproveRequest,
    DoneAnswer,
    FirstMessageAnswer,
    FirstMessageRequest,
    HistoryAnswer,
    InboxAnswer,
    MessageRow,
    PersonRow,
    ResolveAnswer,
    ResolveRequest,
    SentAnswer,
    ThreadRow,
)
from instagram_mcp.mqtt.events import (
    Event,
    MessageEvent,
    ReactionEvent,
    SeenEvent,
    ThreadEvent,
    TypingEvent,
    UnsendEvent,
)
from instagram_mcp.mqtt.manager import MQTTManager
from instagram_mcp.private_api import NEEDS_OWNER
from instagram_mcp.seen_log import SeenLog
from instagram_mcp.send_log import SendLog, SentMessage
from instagram_mcp.telemetry import (
    BRIDGE,
    bridge_identity,
    configure_telemetry,
    shutdown_telemetry,
)
from instagram_mcp.uploads import is_upload, read_body, received_audio, received_visual
from instagram_mcp.video import VIDEO_SUFFIXES, duration, frame_strip, has_audio, to_m4a

if TYPE_CHECKING:
    import socket
    from collections.abc import (
        AsyncGenerator,
        AsyncIterator,
        Awaitable,
        Callable,
        Iterator,
        Sequence,
    )

    from opentelemetry.trace import Span
    from pydantic import BaseModel
    from starlette.requests import Request
    from starlette.types import Receive, Scope, Send

    from instagram_mcp.models.schemas import DirectMessage, DirectThread
    from instagram_mcp.raven import ViewMode

logger = logging.getLogger("instagram_mcp.bridge")

PLATFORM = instruments.PLATFORM
NOBODY = "0"
"""The ``user_id`` of an event that doesn't say whose it is, as most unsends."""

# The SSE ``type`` of each event class (the values of ``dm.bridge.events.published``).
_EVENT_TYPES: dict[type[Event], str] = {
    MessageEvent: "message",
    ReactionEvent: "reaction",
    SeenEvent: "read",
    TypingEvent: "typing",
    UnsendEvent: "unsent",
    ThreadEvent: "thread",
}


def event_to_dict(event: Event) -> dict[str, Any] | None:  # noqa: PLR0911
    """Serialize a domain event for the SSE stream, or None to skip it."""
    if isinstance(event, MessageEvent):
        return {
            "type": "message",
            "thread_id": event.thread_id,
            "item_id": event.item_id,
            "user_id": str(event.user_id),
            "text": event.text,
            "item_type": event.item_type,
            "timestamp": event.timestamp,
            "edited": event.edited,
            "link_url": event.link_url,
            "link_title": event.link_title,
            "share": event.share.to_dict() if event.share else None,
            "media_path": event.media_path,
            "transcript": event.transcript,
            "media_error": event.media_error,
            "view_mode": event.view_mode,
            "quoted_message_id": event.quoted_message_id,
            "idempotency_key": event.idempotency_key,
            "sent_by": event.sent_by,
        }
    if isinstance(event, ReactionEvent):
        return {
            "type": "reaction",
            "thread_id": event.thread_id,
            "item_id": event.item_id,
            "user_id": str(event.user_id),
            "reaction_type": event.reaction_type,
            "emoji": event.emoji,
            "action": event.action,
        }
    if isinstance(event, SeenEvent):
        return {
            "type": "read",
            "thread_id": event.thread_id,
            "user_id": str(event.user_id),
            "item_id": event.item_id,
            "timestamp": event.timestamp,
        }
    if isinstance(event, TypingEvent):
        return {
            "type": "typing",
            "thread_id": event.thread_id,
            "user_id": str(event.user_id),
            "activity_status": event.activity_status,
            "ttl": event.ttl,
        }
    if isinstance(event, UnsendEvent):
        return {
            "type": "unsent",
            "thread_id": event.thread_id,
            "item_id": event.item_id,
            "user_id": str(event.user_id),
        }
    if isinstance(event, ThreadEvent):
        return {"type": "thread", "thread_id": event.thread_id, "op": event.op, "path": event.path}
    return None


class Gateway:
    """Holds the connection and fans domain events out to SSE subscribers."""

    def __init__(self) -> None:
        self.settings = get_settings()
        self.client = InstagramClient(
            session_file=self.settings.instagram_session_file,
            app_version=self.settings.instagram_app_version,
        )
        self.mqtt: MQTTManager | None = None
        self.self_user_id = ""
        self._subscribers: set[asyncio.Queue[str | None]] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._media: InboundMedia | None = None
        self._sweeper: asyncio.Task[None] | None = None
        self.seen_log: SeenLog | None = None
        self.sends = MarkedSends(
            SendLog(self.settings.instagram_state_db), new_token=self.client.new_send_token
        )
        self.limits = HourlyLimits(self.settings.instagram_state_db)
        self.files = MediaFiles(
            self.settings.instagram_media_dir, self.settings.instagram_ephemeral_dir
        )
        self.events = EventLog(self.settings.instagram_replay_events)

    # ── lifecycle ──────────────────────────────────────────────────────────

    def start(self) -> None:
        """Log in and open the single MQTT connection (called on app startup).

        When only its owner can get the account in, the bridge runs on, signed out, until
        somebody did that and restarts it. To fail here would be to try again: systemd
        restarts a bridge that ends, and every login with the password can lock the account
        or send its owner another code.
        """
        self._loop = asyncio.get_running_loop()
        self.self_user_id = ""
        instruments.sources.bridge_connected = self.mqtt_connected
        instruments.sources.bridge_sse_clients = self.sse_clients
        instruments.sources.bridge_queues = self.queue_depths
        try:
            self.client.login_or_load_session(
                username=self.settings.instagram_username,
                password=self.settings.instagram_password.get_secret_value(),
            )
            iris = self.client.get_iris_info()
        except (PasswordRefusedError, SessionChallengedError, *NEEDS_OWNER) as exc:
            self.self_user_id = ""
            cause = exc if isinstance(exc, NEEDS_OWNER) else (exc.__cause__ or exc)
            logger.error(
                "Instagram is signed out; confirm the login in the app or run "
                "instagram-mcp-login, then restart the bridge",
                extra={"error_type": type(cause).__name__},
            )
            return
        self.self_user_id = str(self.client.client.user_id or "")
        self._media = InboundMedia(
            self_user_id=self.self_user_id,
            download=self._download_media,
            transcribe=self._transcribe,
            describe_share=self._describe_share,
            deliver=self._deliver,
            mark_own=self.sends.mark_event,
        )
        self._sweeper = self._loop.create_task(self._sweep_ephemeral())
        self.seen_log = SeenLog(self.settings.instagram_seen_db)
        self.mqtt = MQTTManager()
        self.mqtt.set_listener(self._on_event)
        try:
            self.mqtt.connect(
                session_file=self.settings.instagram_session_file,
                seq_id=iris["seq_id"],
                snapshot_at_ms=iris["snapshot_at_ms"],
                app_version=iris["app_version"],
                iris_state=self.client.get_iris_info,
            )
            logger.info("Instagram gateway connected", extra={"seq_id": iris["seq_id"]})
        except Exception:
            logger.warning("MQTT connect failed; watchdog will keep retrying", exc_info=True)
        self.mqtt.start_watchdog()

    def mqtt_connected(self) -> bool:
        """Whether the MQTT connection is up."""
        return self.mqtt is not None and self.mqtt.is_connected

    def sse_clients(self) -> int:
        """How many SSE subscribers are connected."""
        return len(self._subscribers)

    def queue_depths(self) -> dict[str, int]:
        """Items waiting in the bridge's queues, by queue."""
        return {
            "media": self._media.pending if self._media is not None else 0,
            "sse_backlog": sum(q.qsize() for q in list(self._subscribers)),
            "event_log": len(self.events),
        }

    def stop(self) -> None:
        """Disconnect the MQTT connection (called on app shutdown)."""
        if self._sweeper is not None:
            self._sweeper.cancel()
        if self.mqtt is not None:
            self.mqtt.disconnect()
        if self.seen_log is not None:
            self.seen_log.close()
        self.sends.close()
        self.limits.close()

    # ── event fan-out (called on the MQTT reader thread) ───────────────────

    def _on_event(self, event: Event) -> None:
        if self._loop is None or self._media is None:
            return
        span = self._event_span(event)
        # Hop from the reader thread onto the event loop; InboundMedia keeps chat order
        # and keeps the span current until the event went out.
        try:
            self._loop.call_soon_threadsafe(self._media.submit, event, span)
        except RuntimeError:  # the loop closed under us (shutdown)
            span.end()
            raise

    def _event_span(self, event: Event) -> Span:
        """A CONSUMER span for one MQTT event: its type, kind, direction and message id.

        Every event comes through here, so it also stamps the type's freshness.
        """
        event_type = _EVENT_TYPES.get(type(event), "other")
        instruments.event_seen(event_type)
        attributes: dict[str, str] = {"dm.platform": PLATFORM, "dm.event.type": event_type}
        user_id = getattr(event, "user_id", None)
        if user_id is not None:
            attributes["dm.direction"] = instruments.direction(user_id, self.self_user_id)
        item_id = getattr(event, "item_id", None)
        if item_id:
            attributes["messaging.message.id"] = item_id
        kind = _counted_kind(event)
        if kind is not None:
            attributes["dm.message.kind"] = kind
        return instruments.tracer.start_span(
            f"instagram.event {event_type}", kind=SpanKind.CONSUMER, attributes=attributes
        )

    def _deliver(self, event: Event) -> None:
        """Publish one (enriched) event to every SSE subscriber, inside its span."""
        kind = _counted_kind(event)
        if kind is not None:
            who = instruments.direction(getattr(event, "user_id", ""), self.self_user_id)
            attributes = {"platform": PLATFORM, "direction": who, "kind": kind}
            instruments.bridge_messages.add(1, attributes)
            trace.get_current_span().set_attribute("dm.message.kind", kind)  # now known
            # Only the other side's messages: the account's own come back as echoes.
            if isinstance(event, MessageEvent) and who == "in":
                replies.note(event.thread_id, trace.get_current_span(), from_me=False)
        if isinstance(event, SeenEvent) and self.seen_log is not None:
            try:
                self.seen_log.add(event)
            except Exception:
                logger.warning("Could not record a seen event", exc_info=True)
        payload = event_to_dict(event)
        if payload is not None:
            if "user_id" in payload:
                payload["is_from_me"] = self._is_from_me(payload["user_id"])
            carrier: dict[str, str] = {}
            inject(carrier)  # the event span's context, so consumers continue its trace
            if "traceparent" in carrier:
                payload["traceparent"] = carrier["traceparent"]
            self._fan_out(self.events.record(json.dumps(payload)))
            instruments.events_published.add(1, {"platform": PLATFORM, "type": payload["type"]})

    def _is_from_me(self, user_id: str) -> bool | None:
        """Whether the account itself did it; None when the raw event names nobody."""
        return None if user_id == NOBODY else user_id == self.self_user_id

    def _download_media(self, event: MessageEvent) -> Path:
        """Download an inbound message's media (on a worker thread)."""
        folder = self.settings.instagram_media_dir.resolve() / event.thread_id
        ephemeral = self.settings.instagram_ephemeral_dir.resolve()
        try:
            return self.client.download_message_media(
                event.thread_id, event.item_id, folder, ephemeral
            )
        except InstagramClientError:
            # The push can beat the REST API by a moment; try once more.
            time.sleep(2)
            return self.client.download_message_media(
                event.thread_id, event.item_id, folder, ephemeral
            )

    async def open_share(self, thread_id: str, message_id: str) -> dict[str, Any]:
        """Download a share; each video gets its length and a preview of its frames."""
        folder = self.settings.instagram_media_dir.resolve() / thread_id
        share, files = await run_in_threadpool(
            self.client.open_share, thread_id, message_id, folder
        )
        photos, videos, errors = [], [], []
        for path in files:
            if path.suffix.lower() not in VIDEO_SUFFIXES:
                photos.append(str(path))
                continue
            video: dict[str, Any] = {"file": str(path)}
            try:
                video["seconds"] = round(await run_in_threadpool(duration, path), 1)
                video["preview"] = str(await run_in_threadpool(frame_strip, path))
            except Exception as exc:
                errors.append(f"preview of {path.name}: {exc}")
            videos.append(video)
        opened: dict[str, Any] = {"share": share.to_dict(), "photos": photos, "videos": videos}
        return opened | ({"errors": errors} if errors else {})

    async def transcribe_share(self, thread_id: str, message_id: str) -> dict[str, Any]:
        """What is said in a share's videos, reusing an open_share download."""
        folder = self.settings.instagram_media_dir.resolve() / thread_id
        files = share_downloads(folder, thread_id, message_id)
        if not files:
            _, files = await run_in_threadpool(
                self.client.open_share, thread_id, message_id, folder
            )
        videos = [path for path in files if path.suffix.lower() in VIDEO_SUFFIXES]
        if not videos:
            msg = "this share has no video to transcribe"
            raise InstagramClientError(msg)
        transcripts = []
        for path in videos:
            if not await run_in_threadpool(has_audio, path):
                transcripts.append({"file": str(path), "silent": True})
                continue
            audio = await run_in_threadpool(to_m4a, path, path.parent)
            transcripts.append({"file": str(path), "text": await self._transcribe(audio)})
        return {"transcripts": transcripts}

    def _describe_share(self, event: MessageEvent) -> MessageEvent:
        """A shared reel or post with its caption and cover (on a worker thread)."""
        share, errors = event.share, []
        assert share is not None
        try:
            share = self.client.share_details(share)
        except Exception as exc:
            errors.append(f"caption lookup failed: {exc}")
        cover = None
        if share.preview_url:
            folder = self.settings.instagram_media_dir.resolve() / event.thread_id
            stem = f"{media_stem(event.thread_id, event.item_id)}-cover"
            try:
                cover = str(save_url(share.preview_url, folder, stem))
            except Exception as exc:
                errors.append(f"cover download failed: {exc}")
        return dataclasses.replace(
            event, share=share, media_path=cover, media_error="; ".join(errors) or None
        )

    async def _sweep_ephemeral(self) -> None:
        """Delete what lies in the temporary folder once its time is up."""
        ttl = self.settings.instagram_ephemeral_ttl_minutes * 60
        while True:
            try:
                removed = await asyncio.to_thread(sweep, self.settings.instagram_ephemeral_dir, ttl)
            except OSError:
                logger.warning("Sweeping view-once downloads failed", exc_info=True)
            else:
                if removed:
                    logger.info("Deleted expired view-once downloads", extra={"count": removed})
            await asyncio.sleep(60)

    async def _transcribe(self, path: Path) -> str:
        url = httpx2.URL(self.settings.instagram_transcriber_url.rstrip("/") + "/transcribe")
        attributes: dict[str, str | int] = {
            "http.request.method": "POST",
            "server.address": url.host,
            "server.port": url.port or 80,
            "url.full": str(url),
        }
        client = SpanKind.CLIENT
        with instruments.span("POST /transcribe", kind=client, attributes=attributes) as span:
            headers: dict[str, str] = {}
            inject(headers)  # the transcriber continues this trace
            async with httpx2.AsyncClient(timeout=150) as http:
                resp = await http.post(url, json={"path": str(path)}, headers=headers)
            span.set_attribute("http.response.status_code", resp.status_code)
            if resp.status_code >= 400:
                span.set_attribute("error.type", str(resp.status_code))
                span.set_status(StatusCode.ERROR)
        if resp.status_code != 200:
            raise RuntimeError(resp.json().get("error", f"HTTP {resp.status_code}"))
        return str(resp.json()["text"])

    def _fan_out(self, line: str) -> None:
        for q in list(self._subscribers):
            try:
                q.put_nowait(line)
            except asyncio.QueueFull:
                logger.warning("Dropping event for a slow SSE subscriber")
                attributes = {"platform": PLATFORM, "reason": "slow_subscriber"}
                instruments.events_dropped.add(1, attributes)

    def add_subscriber(self) -> asyncio.Queue[str | None]:
        """Register a new SSE subscriber queue."""
        q: asyncio.Queue[str | None] = asyncio.Queue(maxsize=1000)
        self._subscribers.add(q)
        return q

    def remove_subscriber(self, q: asyncio.Queue[str | None]) -> None:
        """Drop an SSE subscriber queue."""
        self._subscribers.discard(q)

    def close_streams(self) -> None:
        """End every SSE stream (None is the end marker); clients reconnect."""
        for q in list(self._subscribers):
            with contextlib.suppress(asyncio.QueueFull):
                q.put_nowait(None)


def _counted_kind(event: Event) -> str | None:
    """The kind a new message or a reaction counts as; None for anything else."""
    if isinstance(event, MessageEvent) and not event.edited:
        share = event.share is not None
        return instruments.message_kind(event.item_type, event.media_path, share=share)
    if isinstance(event, ReactionEvent):
        return "reaction"
    return None


gateway: Gateway | None = None


def running() -> Gateway:
    """Return the running gateway singleton."""
    if gateway is None:  # pragma: no cover - set at startup
        msg = "gateway not initialized"
        raise RuntimeError(msg)
    return gateway


def gw() -> Gateway:
    """The gateway for a route that needs the account; ``signed_out`` when it isn't logged in."""
    g = running()
    if not g.self_user_id:
        raise ApiError(*SIGNED_OUT)
    return g


# ── HTTP: domain event stream ──────────────────────────────────────────────


async def event_stream(g: Gateway, last_event_id: str | None) -> AsyncGenerator[str]:
    """One subscriber's SSE lines (what it missed, then live), until the stream closes.

    It subscribes here and not before: a client can be gone before its first line.
    """
    # No await between the snapshot and subscribing: nothing can slip in between.
    replay, gap = g.events.since(last_event_id)
    q = g.add_subscriber()
    try:
        yield ": connected\n\n"
        yield g.events.hello(gap)
        for frame in replay:
            yield frame
        while True:
            try:
                line = await asyncio.wait_for(q.get(), timeout=20)
            except TimeoutError:
                yield ": keepalive\n\n"  # keeps proxies/clients from timing out
                continue
            if line is None:
                return
            yield line
    finally:
        g.remove_subscriber(q)


class _EventStream(StreamingResponse):
    """Closes its lines once the client is gone, also in the middle of writing one."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async with contextlib.aclosing(cast("AsyncGenerator[str]", self.body_iterator)):
            await super().__call__(scope, receive, send)


async def sse_events(request: Request) -> StreamingResponse:
    """SSE stream of every domain event; clients filter to their threads.

    A client that sends ``Last-Event-ID`` gets the events it missed replayed first.
    """
    g = running()
    last = request.headers.get("last-event-id") or request.query_params.get("last_event_id")
    return _EventStream(event_stream(g, last), media_type="text/event-stream")


# ── HTTP: commands + reads (each delegates to the one instagrapi login) ─────


_IDS = ("thread_id", "message_id", "quoted_message_id", "user_id")


async def _json(request: Request) -> dict[str, Any]:
    """The request's JSON object, with its ids checked, or {} when there is none."""
    try:
        body = json.loads(await read_body(request))
    except ValueError, RecursionError, ClientDisconnect:
        return {}
    if not isinstance(body, dict):
        return {}
    return body | {name: _digits(name, body[name]) for name in _IDS if body.get(name)}


def _digits(name: str, value: Any) -> str:
    """A number from a request as text; ids go into paths, so nothing else will do."""
    text = str(value)
    if not re.fullmatch(r"[0-9]{1,40}", text):
        raise ApiError(400, "bad_request", f"{name} must be a number")
    return text


async def _platform_send[T](
    kind: str,
    size: int | None,
    send_call: Callable[..., T],
    *args: Any,
    reply_thread: str | None = None,
    **kwargs: Any,
) -> T:
    """Run one instagrapi send on a worker thread in an ``instagram.send`` span, timed.

    A falsy result (no message back, or False) is Instagram not confirming it: an error.
    ``reply_thread`` is the thread a message goes to, so a confirmed one can count as a
    reply there (replies.py); reactions pass none.
    """
    attributes: dict[str, str | int] = {
        "dm.platform": PLATFORM,
        "dm.message.kind": kind,
        "dm.outcome": "error",
    }
    if size is not None:
        attributes["dm.message.bytes"] = size
    outcome = "error"
    start = time.perf_counter()
    try:
        client = SpanKind.CLIENT
        with instruments.span("instagram.send", kind=client, attributes=attributes) as span:
            result = await run_in_threadpool(send_call, *args, **kwargs)
            if result:
                outcome = "ok"
                span.set_attribute("dm.outcome", outcome)
                if reply_thread:
                    replies.note(reply_thread, span, from_me=True)  # while the span is current
            else:
                span.set_attribute("error.type", "not_confirmed")
                span.set_status(StatusCode.ERROR)
            return result
    finally:
        labels = {"platform": PLATFORM, "kind": kind, "outcome": outcome}
        instruments.send_duration.record(time.perf_counter() - start, labels)


def _file_size(path: Path) -> int | None:
    """The size of a file to send, if it can be read."""
    try:
        return path.stat().st_size
    except OSError, ValueError:
        return None


def _sent(message: DirectMessage | None) -> SentMessage | None:
    """What a send gave back, or None when Instagram didn't confirm it."""
    if message is None:
        return None
    return SentMessage(message.message_id, message.thread_id or None, message.timestamp)


async def _send_to_thread(
    request: Request, thread_id: str, call: Callable[[], Awaitable[SentMessage | None]]
) -> SentMessage | None:
    """Run a send into a chat; with an Idempotency-Key or X-Sent-By as a marked one."""
    mark = mark_from_headers(request.headers)
    if mark is None:
        return await call()
    g = gw()

    async def find(token: str) -> SentMessage | None:
        return _sent(await run_in_threadpool(g.client.find_sent, thread_id, token))

    return await g.sends.send(mark, call, find, thread_id=thread_id)


def _sent_answer(sent: SentMessage | None) -> JSONResponse:
    """The answer to a send; an unconfirmed one is an error."""
    if sent is None:
        raise ApiError(NO_ANSWER.status, NO_ANSWER.code, "not confirmed")
    return _model(SentAnswer(message_id=sent.message_id, timestamp=sent.sent_at))


async def _ask[T](call: Callable[..., T], *args: Any) -> T:
    """A call to Instagram on a worker thread; what goes wrong there becomes the answer."""
    with _failures_answered():
        return await run_in_threadpool(call, *args)


@contextlib.contextmanager
def _failures_answered() -> Iterator[None]:
    """Turns what a call to Instagram raises into the answer to the request."""
    try:
        yield
    except ApiError:
        raise
    except Exception as exc:
        failure = failure_of(exc)
        logger.warning(
            "A call to Instagram failed",
            extra={"code": failure.code, "error_type": type(exc).__name__},
        )
        raise ApiError(*failure) from exc


async def _body[M: BaseModel](request: Request, model: type[M]) -> M:
    """A request body as its model."""
    try:
        return model.model_validate_json(await read_body(request))
    except ValidationError as exc:
        fields = sorted({str(error["loc"][0]) for error in exc.errors() if error["loc"]})
        msg = f"missing or wrong: {', '.join(fields) or 'the JSON body'}"
        raise ApiError(400, "bad_request", msg) from exc


def _id_param(request: Request, name: str) -> str:
    """An id from the query."""
    value = request.query_params.get(name)
    if not value:
        raise ApiError(400, "bad_request", f"{name} required")
    return _digits(name, value)


def _amount(request: Request) -> int:
    """How many a read asks for."""
    return int(_digits("amount", request.query_params.get("amount") or 20))


def _model(answer: BaseModel) -> JSONResponse:
    """A Pydantic model as the response."""
    return JSONResponse(answer.model_dump(mode="json"))


def _done(*, ok: bool) -> JSONResponse:
    """The answer to an action; its status stays 200, as the clients expect."""
    if ok:
        return _model(DoneAnswer())
    return JSONResponse({"success": False, "error": REFUSED.message, "code": REFUSED.code})


def _err(message: str, code: int = 400) -> JSONResponse:
    """A {success: false, error} response; a bad request says so in ``code`` too."""
    body = {"success": False, "error": message} | ({"code": "bad_request"} if code == 400 else {})
    return JSONResponse(body, status_code=code)


def _failed(exc: Exception) -> JSONResponse:
    """A 502 in our own words; what a library says can hold names, ids and links."""
    kind, failure = type(exc).__name__, failure_of(exc)
    logger.warning("A request failed", extra={"error_type": kind})
    if isinstance(exc, InstagramClientError):
        return _err(str(exc), 502)
    return _err(f"it did not work: {kind}" if failure is NO_ANSWER else failure.message, 502)


async def health(_request: Request) -> JSONResponse:
    """Liveness plus the logged-in user id and MQTT status."""
    g = running()
    return JSONResponse(
        {"ok": True, "self_user_id": g.self_user_id, "mqtt_connected": g.mqtt_connected()}
    )


async def ready(_request: Request) -> JSONResponse:
    """Readiness: 200 while the session is logged in and MQTT is up, else 503 and why.

    The reason is ``not_logged_in`` (no account id yet) or ``disconnected`` (MQTT down; the
    watchdog reconnects it). Unlike ``/health`` it carries no id.
    """
    g = running()
    if not g.self_user_id:
        return JSONResponse({"ready": False, "reason": "not_logged_in"}, status_code=503)
    if not g.mqtt_connected():
        return JSONResponse({"ready": False, "reason": "disconnected"}, status_code=503)
    return JSONResponse({"ready": True})


async def send(request: Request) -> JSONResponse:
    """Send a text message to a thread."""
    body = await _json(request)
    thread_id, text = body.get("thread_id"), body.get("text", "")
    if not thread_id or not text:
        raise ApiError(400, "bad_request", "thread_id and text required")
    size = len(str(text).encode())
    quoted = str(body.get("quoted_message_id") or "") or None

    async def call() -> SentMessage | None:
        reply = gw().client.reply_to_thread
        what = {"thread_id": thread_id, "text": text, "quoted_message_id": quoted}
        try:
            message = await _platform_send("text", size, reply, reply_thread=thread_id, **what)
        except MessageNotFoundError as exc:
            raise ApiError(404, "not_found", "the quoted message is not in this chat") from exc
        return _sent(message)

    return _sent_answer(await _send_to_thread(request, thread_id, call))


async def send_media(request: Request) -> JSONResponse:
    """Send a photo or video to a thread: an uploaded one, or a file on this machine."""
    if is_upload(request):
        return await _send_uploaded_visual(request)
    body = await _json(request)
    thread_id, file, kind = body.get("thread_id"), body.get("path"), body.get("kind", "photo")
    if not thread_id or not file:
        raise ApiError(400, "bad_request", "thread_id and path required")
    view_mode = _view_mode(body.get("view_mode"))
    return await _send_visual(
        request, thread_id, Path(file), video=kind == "video", view_mode=view_mode
    )


async def _send_uploaded_visual(request: Request) -> JSONResponse:
    thread_id = _id_param(request, "thread_id")
    view_mode = _view_mode(request.query_params.get("view_mode"))
    async with received_visual(request) as path:
        video = path.suffix in VIDEO_SUFFIXES
        with _failures_answered():
            return await _send_visual(request, thread_id, path, video=video, view_mode=view_mode)


def _view_mode(value: Any) -> ViewMode | None:
    """How often a photo or video may be seen; None for a normal one."""
    if not value:
        return None
    if value not in ("once", "replayable"):
        raise ApiError(400, "bad_request", "view_mode must be 'once' or 'replayable'")
    return cast("ViewMode", value)


async def _send_visual(
    request: Request,
    thread_id: str,
    path: Path,
    *,
    video: bool,
    view_mode: ViewMode | None,
) -> JSONResponse:
    """Send a photo or video file, for good or to be seen once or twice."""
    media, size = ("video" if video else "image"), _file_size(path)
    client = gw().client

    async def call() -> SentMessage | None:
        fn = client.send_video if video else client.send_photo
        message = await _platform_send(
            media, size, fn, path=path, thread_ids=[thread_id], reply_thread=thread_id
        )
        return _sent(message)

    async def call_disappearing() -> SentMessage | None:
        send_call = client.send_disappearing
        item_id = await _platform_send(
            media, size, send_call, path, thread_id, view_mode, reply_thread=thread_id
        )
        return SentMessage(item_id, thread_id) if item_id else None

    if not view_mode:
        return _sent_answer(await _send_to_thread(request, thread_id, call))
    sent = await _send_to_thread(request, thread_id, call_disappearing)
    # Instagram took it even when its answer names no message: the event brings the id.
    return _sent_answer(sent) if sent else _model(SentAnswer(message_id=None))


async def send_voice(request: Request) -> JSONResponse:
    """Send a voice message to a thread: an uploaded one, or a file on this machine."""
    if is_upload(request):
        return await _send_uploaded_voice(request)
    body = await _json(request)
    thread_id, file = body.get("thread_id"), body.get("path")
    if not thread_id or not file:
        raise ApiError(400, "bad_request", "thread_id and path required")
    return await _send_audio(request, thread_id, Path(file))


async def _send_uploaded_voice(request: Request) -> JSONResponse:
    thread_id = _id_param(request, "thread_id")
    async with received_audio(request) as path:
        with _failures_answered():
            return await _send_audio(request, thread_id, path)


async def _send_audio(request: Request, thread_id: str, path: Path) -> JSONResponse:
    async def call() -> SentMessage | None:
        voice, size = gw().client.send_voice, _file_size(path)
        message = await _platform_send(
            "audio", size, voice, path, thread_id, reply_thread=thread_id
        )
        return _sent(message)

    return _sent_answer(await _send_to_thread(request, thread_id, call))


async def resolve(request: Request) -> JSONResponse:
    """The user id behind one handle."""
    body = await _body(request, ResolveRequest)
    g = gw()
    g.limits.take("resolve")
    account = await _ask(g.client.account_of, body.username)
    return _model(ResolveAnswer(user_id=account.user_id, username=account.username))


async def first_message(request: Request) -> JSONResponse:
    """Send a text to one person, opening the chat when there is none."""
    body = await _body(request, FirstMessageRequest)
    mark = mark_from_headers(request.headers)
    g = gw()

    def allow() -> None:
        g.limits.take("first_message")

    async def call() -> SentMessage | None:
        size = len(body.text.encode())
        write = g.client.write_to_user
        return _sent(await _platform_send("text", size, write, body.user_id, body.text))

    async def find(token: str) -> SentMessage | None:
        found = g.client.find_sent_to_user
        return _sent(await run_in_threadpool(found, body.user_id, token))

    with _failures_answered():
        if mark:
            sent = await g.sends.send(mark, call, find, allow=allow)
        else:
            allow()
            sent = await call()
    if sent is None:
        raise ApiError(*NO_ANSWER)
    return _model(
        FirstMessageAnswer(
            message_id=sent.message_id, thread_id=sent.thread_id, timestamp=sent.sent_at
        )
    )


async def approve(request: Request) -> JSONResponse:
    """Accept one message request."""
    body = await _body(request, ApproveRequest)
    g = gw()
    g.limits.take("approve")
    if not await _ask(g.client.approve_request, body.thread_id):
        raise ApiError(*REFUSED)
    return _model(DoneAnswer())


async def react(request: Request) -> JSONResponse:
    """Add or remove a reaction on a message."""
    body = await _json(request)
    thread_id, message_id = body.get("thread_id"), body.get("message_id")
    emoji, remove = body.get("emoji", ""), bool(body.get("remove", False))
    if not thread_id or not message_id:
        return _err("thread_id and message_id required")
    react_call = gw().client.react
    ok = await _platform_send(
        "reaction", None, react_call, thread_id, message_id, emoji, remove=remove
    )
    return _done(ok=ok)


async def mark_read(request: Request) -> JSONResponse:
    """Send a read receipt up to a message."""
    body = await _json(request)
    thread_id, message_id = body.get("thread_id"), body.get("message_id")
    if not thread_id or not message_id:
        return _err("thread_id and message_id required")
    ok = await run_in_threadpool(gw().client.mark_seen, thread_id, message_id)
    return _done(ok=ok)


async def typing(request: Request) -> JSONResponse:
    """Show or clear the typing indicator in a thread."""
    body = await _json(request)
    thread_id, active = body.get("thread_id"), bool(body.get("active", True))
    g = gw()
    if not thread_id:
        return _err("thread_id required")
    if g.mqtt is None:
        return _err("no mqtt connection", 503)
    try:
        await run_in_threadpool(g.mqtt.indicate_activity, thread_id, active=active)
    except Exception as exc:
        return _failed(exc)
    return JSONResponse({"success": True})


async def unsend(request: Request) -> JSONResponse:
    """Unsend (delete for everyone) one of our own messages."""
    body = await _json(request)
    thread_id, message_id = body.get("thread_id"), body.get("message_id")
    if not thread_id or not message_id:
        return _err("thread_id and message_id required")
    ok = await run_in_threadpool(gw().client.delete_message, thread_id, message_id)
    return _done(ok=ok)


async def seen(request: Request) -> JSONResponse:
    """Read receipts of a thread since an epoch time (from the live seen log)."""
    thread_id = request.query_params.get("thread_id", "")
    if not thread_id:
        return _err("thread_id required")
    try:
        since = float(request.query_params.get("since", "0"))
    except ValueError:
        return _err("since must be epoch seconds")
    log = gw().seen_log
    rows = [] if log is None else await run_in_threadpool(log.since, thread_id, since)
    return JSONResponse({"thread_id": thread_id, "seen": rows})


async def open_share(request: Request) -> JSONResponse:
    """Download a shared reel, post or story, with a frame preview per video."""
    return await _share_route(request, gw().open_share)


async def transcribe_share(request: Request) -> JSONResponse:
    """Transcribe the videos of a shared reel, post or story."""
    return await _share_route(request, gw().transcribe_share)


async def _share_route(
    request: Request, action: Callable[[str, str], Awaitable[dict[str, Any]]]
) -> JSONResponse:
    body = await _json(request)
    thread_id, message_id = body.get("thread_id"), body.get("message_id")
    if not thread_id or not message_id:
        return _err("thread_id and message_id required")
    try:
        result = await action(thread_id, message_id)
    except Exception as exc:
        return _failed(exc)
    return JSONResponse({"success": True, **result})


async def download(request: Request) -> JSONResponse:
    """Download a message's media and return the local path."""
    body = await _json(request)
    thread_id, message_id = body.get("thread_id"), body.get("message_id")
    if not thread_id or not message_id:
        return _err("thread_id and message_id required")
    g = gw()
    try:
        path = await run_in_threadpool(
            g.client.download_message_media,
            thread_id,
            message_id,
            g.settings.instagram_media_dir,
            g.settings.instagram_ephemeral_dir,
        )
    except Exception as exc:
        return _failed(exc)
    return JSONResponse({"success": True, "path": str(path.resolve())})


async def media(request: Request) -> FileResponse:
    """The file of a message: as it was kept, or fetched now."""
    thread_id, message_id = _id_param(request, "thread_id"), _id_param(request, "message_id")
    cursor = request.query_params.get("cursor") or None
    g = gw()
    path = await run_in_threadpool(g.files.stored, thread_id, message_id)
    if path is None:
        folder = g.settings.instagram_media_dir.resolve() / thread_id
        temporary = g.files.temporary_dir.resolve()
        path = await _ask(g.client.fetch_media, thread_id, message_id, folder, temporary, cursor)
    headers = {"Cache-Control": "no-store"}
    return FileResponse(path, media_type=content_type(path), headers=headers)


def _thread_json(thread: DirectThread) -> dict[str, Any]:
    """Serialize a thread to the bridge's JSON shape."""
    return ThreadRow.of(thread).model_dump(mode="json")


async def threads(request: Request) -> JSONResponse:
    """List recent DM threads."""
    result = await run_in_threadpool(gw().client.get_threads, _amount(request))
    return JSONResponse({"threads": [_thread_json(t) for t in result]})


async def inbox(request: Request) -> JSONResponse:
    """One page of the chats, from a cursor on."""
    cursor = request.query_params.get("cursor") or None
    which = request.query_params.get("pending") or "false"
    if which not in ("true", "false"):
        raise ApiError(400, "bad_request", "pending is true or false")
    page = await _ask(partial(gw().client.get_inbox, cursor, pending=which == "true"))
    threads = [ThreadRow.of(thread) for thread in page.threads]
    return _model(InboxAnswer(threads=threads, cursor=cursor, next_cursor=page.next_cursor))


async def search(request: Request) -> JSONResponse:
    """Search DM threads by query."""
    query = request.query_params.get("query", "")
    result = await run_in_threadpool(gw().client.search_threads, query)
    return JSONResponse({"threads": [_thread_json(t) for t in result]})


def _message_rows(messages: Sequence[DirectMessage]) -> list[MessageRow]:
    """Messages as the history routes give them, with the marks of the sends they came from."""
    sends = gw().sends
    return [MessageRow.of(message, sends.mark_of(message)) for message in messages]


def _messages_json(messages: Sequence[DirectMessage]) -> list[dict[str, Any]]:
    return [row.model_dump(mode="json") for row in _message_rows(messages)]


async def messages(request: Request) -> JSONResponse:
    """Get recent messages in a thread."""
    thread_id, amount = _id_param(request, "thread_id"), _amount(request)
    result = await run_in_threadpool(gw().client.get_messages, thread_id, amount)
    return JSONResponse({"thread_id": thread_id, "messages": _messages_json(result)})


async def history(request: Request) -> JSONResponse:
    """One page of a thread's messages, from a cursor on."""
    thread_id = _id_param(request, "thread_id")
    cursor = request.query_params.get("cursor") or None
    page = await _ask(gw().client.get_history, thread_id, cursor)
    users = [PersonRow.of(user) for user in page.thread.users]
    return _model(
        HistoryAnswer(
            thread_id=thread_id,
            is_group=page.thread.is_group,
            users=users,
            messages=_message_rows(page.thread.messages),
            cursor=cursor,
            next_cursor=page.next_cursor,
        )
    )


async def thread(request: Request) -> JSONResponse:
    """Get one thread with its recent messages."""
    thread_id, amount = _id_param(request, "thread_id"), _amount(request)
    t = await run_in_threadpool(gw().client.get_thread, thread_id, amount)
    data = _thread_json(t)
    data["messages"] = _messages_json(t.messages)
    return JSONResponse(data)


async def pending(_request: Request) -> JSONResponse:
    """List pending (message-request) threads."""
    result = await run_in_threadpool(gw().client.get_pending_threads)
    return JSONResponse({"threads": [_thread_json(t) for t in result]})


async def hide(request: Request) -> JSONResponse:
    """Hide/delete a thread from the inbox."""
    body = await _json(request)
    if not body.get("thread_id"):
        return _err("thread_id required")
    ok = await run_in_threadpool(gw().client.hide_thread, body["thread_id"])
    return JSONResponse({"success": bool(ok)})


async def mark_unread(request: Request) -> JSONResponse:
    """Mark a thread unread."""
    body = await _json(request)
    if not body.get("thread_id"):
        return _err("thread_id required")
    ok = await run_in_threadpool(gw().client.mark_thread_unread, body["thread_id"])
    return JSONResponse({"success": bool(ok)})


async def mute(request: Request) -> JSONResponse:
    """Mute a thread."""
    body = await _json(request)
    if not body.get("thread_id"):
        return _err("thread_id required")
    ok = await run_in_threadpool(gw().client.mute_thread, body["thread_id"])
    return JSONResponse({"success": bool(ok)})


async def unmute(request: Request) -> JSONResponse:
    """Unmute a thread."""
    body = await _json(request)
    if not body.get("thread_id"):
        return _err("thread_id required")
    ok = await run_in_threadpool(gw().client.unmute_thread, body["thread_id"])
    return JSONResponse({"success": bool(ok)})


async def share_media(request: Request) -> JSONResponse:
    """Share a media post into a thread."""
    body = await _json(request)
    media_id, thread_id = body.get("media_id"), body.get("thread_id")
    if not media_id or not thread_id:
        return _err("media_id and thread_id required")
    return await _share_into(request, thread_id, gw().client.share_media, media_id)


async def share_profile(request: Request) -> JSONResponse:
    """Share a user profile into a thread."""
    body = await _json(request)
    user_id, thread_id = body.get("user_id"), body.get("thread_id")
    if not user_id or not thread_id:
        return _err("user_id and thread_id required")
    return await _share_into(request, thread_id, gw().client.share_profile, user_id)


async def _share_into(
    request: Request, thread_id: str, share: Callable[..., DirectMessage | None], what: str
) -> JSONResponse:
    async def call() -> SentMessage | None:
        into = [thread_id]
        return _sent(
            await _platform_send("share", None, share, what, None, into, reply_thread=thread_id)
        )

    sent = await _send_to_thread(request, thread_id, call)
    return JSONResponse({"success": sent is not None})


def build_app() -> Starlette:
    """Build the Starlette app: routes + connection lifespan."""
    routes = [
        Route("/events", sse_events),
        Route("/health", health),
        Route("/ready", ready),
        Route("/send", send, methods=["POST"]),
        Route("/send_media", send_media, methods=["POST"]),
        Route("/send_voice", send_voice, methods=["POST"]),
        Route("/resolve", resolve, methods=["POST"]),
        Route("/first_message", first_message, methods=["POST"]),
        Route("/approve", approve, methods=["POST"]),
        Route("/react", react, methods=["POST"]),
        Route("/mark_read", mark_read, methods=["POST"]),
        Route("/typing", typing, methods=["POST"]),
        Route("/media", media),
        Route("/download", download, methods=["POST"]),
        Route("/open_share", open_share, methods=["POST"]),
        Route("/transcribe_share", transcribe_share, methods=["POST"]),
        Route("/seen", seen),
        Route("/unsend", unsend, methods=["POST"]),
        Route("/threads", threads),
        Route("/inbox", inbox),
        Route("/thread", thread),
        Route("/thread_search", search),
        Route("/messages", messages),
        Route("/history", history),
        Route("/pending", pending),
        Route("/hide", hide, methods=["POST"]),
        Route("/mark_unread", mark_unread, methods=["POST"]),
        Route("/mute", mute, methods=["POST"]),
        Route("/unmute", unmute, methods=["POST"]),
        Route("/share_media", share_media, methods=["POST"]),
        Route("/share_profile", share_profile, methods=["POST"]),
    ]

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        global gateway  # noqa: PLW0603
        gateway = Gateway()
        try:
            gateway.start()
            yield
        finally:
            gateway.stop()

    # The SSE stream is left out of the request spans and durations: it lasts as long
    # as its client (dm.bridge.sse.clients counts those).
    telemetry = Middleware(HttpServerTelemetry, exclude={"/events"})
    return Starlette(
        routes=routes,
        lifespan=lifespan,
        middleware=[telemetry],
        exception_handlers={ApiError: refused, Exception: crashed},
    )


class BridgeServer(uvicorn.Server):
    """Ends the SSE streams before uvicorn waits for connections to close.

    Without this, the never-ending streams hold every shutdown until systemd
    kills the process, and the MQTT connection is never closed.
    """

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        """Close the streams, then shut down as usual."""
        if gateway is not None:
            gateway.close_streams()
        await super().shutdown(sockets)


def main() -> None:
    """Entry point for `uv run instagram-bridge`."""
    settings = get_settings()
    configure_telemetry(bridge_identity())
    setup_logging(settings.log_level, service=BRIDGE, stream=sys.stdout)
    host = settings.instagram_bridge_host
    port = settings.instagram_bridge_port
    logger.info("Starting Instagram bridge", extra={"host": host, "port": port})
    config = uvicorn.Config(
        build_app(),
        host=host,
        port=port,
        log_level=settings.log_level.lower(),
        # uvicorn's lines go through the JSON handler; no access log, whose request
        # lines carry thread ids in the query (HTTP spans and metrics replace it).
        log_config=None,
        access_log=False,
        timeout_graceful_shutdown=5,  # backstop for a client that won't let go
    )
    server = BridgeServer(config)
    try:
        server.run()
    except (AuthenticationError, SessionError) as e:
        logger.error(
            "Instagram auth failed; run instagram-mcp-login first",
            extra={"error_type": type(e).__name__},
        )
        raise
    finally:
        shutdown_telemetry()
    if not server.started:
        sys.exit(3)  # uvicorn's startup-failure code, so systemd restarts us


if __name__ == "__main__":
    main()

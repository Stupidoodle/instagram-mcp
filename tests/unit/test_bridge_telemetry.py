"""The bridge's event pipeline: a CONSUMER span per MQTT event, counters, gauges, context."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import httpx2
import pytest
from opentelemetry import trace
from opentelemetry._logs import get_logger_provider
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk.metrics.export import HistogramDataPoint
from opentelemetry.trace import SpanContext, SpanKind, StatusCode, TraceFlags

from instagram_mcp import bridge, instruments, logs, replies
from instagram_mcp.bridge import Gateway, _platform_send
from instagram_mcp.event_log import EventLog
from instagram_mcp.instruments import SEND_BUCKETS, message_kind
from instagram_mcp.media import InboundMedia
from instagram_mcp.mqtt.events import (
    Event,
    MessageEvent,
    ReactionEvent,
    SeenEvent,
    ThreadEvent,
    TypingEvent,
)
from instagram_mcp.shares import Share

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from opentelemetry.sdk.trace import ReadableSpan

    from tests.support.telemetry import Telemetry

ME = "1000"
HER = 5550001234
THREAD = "340282366841700000000000000000000000077"
TEXT = "see you at nine"
PRIVATE = (THREAD, str(HER), TEXT, "grüezi mitenand")


class Transcriber:
    """A stand-in for the transcriber service, recording the trace context it gets."""

    def __init__(self, status: int = 200) -> None:
        self.status = status
        self.traceparents: list[str | None] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.traceparents.append(request.headers.get("traceparent"))
        if self.status != 200:
            return httpx2.Response(self.status, json={"error": "all engines failed"})
        return httpx2.Response(200, json={"text": "grüezi mitenand"})


def _gateway(tmp_path: Path) -> Gateway:
    g = Gateway.__new__(Gateway)  # no login: the event plumbing only
    g.settings = MagicMock(
        instagram_media_dir=tmp_path,
        instagram_ephemeral_dir=tmp_path / "eph",
        instagram_transcriber_url="http://127.0.0.1:8090",
    )
    g.client = MagicMock()
    g.client.download_message_media.side_effect = lambda _t, item, *_a: tmp_path / f"{item}.m4a"
    g.self_user_id = ME
    g.mqtt = None
    g.seen_log = None
    g._subscribers = set()
    g._loop = asyncio.get_running_loop()
    g.events = EventLog(10)
    g._media = InboundMedia(
        self_user_id=ME,
        download=g._download_media,
        transcribe=g._transcribe,
        describe_share=g._describe_share,
        deliver=g._deliver,
    )
    return g


@pytest.fixture
def transcriber() -> Iterator[Transcriber]:
    fake = Transcriber()
    real = httpx2.AsyncClient

    def client(**kwargs: Any) -> httpx2.AsyncClient:
        return real(transport=httpx2.MockTransport(fake), **kwargs)

    with patch("instagram_mcp.bridge.httpx2.AsyncClient", client):
        yield fake


async def _feed(g: Gateway, *events: Event) -> list[dict[str, Any]]:
    """Hand events over as the MQTT reader thread does; returns the SSE payloads."""
    q = g.add_subscriber()
    for event in events:
        await asyncio.to_thread(g._on_event, event)
    await asyncio.sleep(0)
    assert g._media is not None
    await g._media.drain()
    frames = [q.get_nowait() for _ in range(q.qsize())]
    return [json.loads(str(f).split("data: ", 1)[1]) for f in frames]


def _message(item_type: str = "text", user: int = HER, item_id: str = "i1") -> MessageEvent:
    return MessageEvent(THREAD, item_id, user, TEXT, item_type, 1_770_000_000_000_000)


def _traceparent(span: ReadableSpan) -> str:
    ctx = span.get_span_context()
    assert ctx is not None
    return f"00-{ctx.trace_id:032x}-{ctx.span_id:016x}-{int(ctx.trace_flags):02x}"


def _attributes(telemetry: Telemetry) -> str:
    return json.dumps([dict(s.attributes or {}) for s in telemetry.spans()])


class TestEventSpans:
    async def test_a_voice_note_is_one_trace(
        self, tmp_path: Path, telemetry: Telemetry, transcriber: Transcriber
    ) -> None:
        g = _gateway(tmp_path)
        (payload,) = await _feed(g, _message("voice_media"))
        (event,) = telemetry.named("instagram.event message")
        assert event.kind is SpanKind.CONSUMER
        assert dict(event.attributes or {}) == {
            "dm.platform": "instagram",
            "dm.event.type": "message",
            "dm.direction": "in",
            "messaging.message.id": "i1",
            "dm.message.kind": "audio",
        }
        (download,) = telemetry.named("instagram.media.download")
        (post,) = telemetry.named("POST /transcribe")
        assert download.parent is not None and download.parent.span_id == event.context.span_id
        assert post.parent is not None and post.parent.span_id == event.context.span_id
        assert post.kind is SpanKind.CLIENT
        assert (post.attributes or {})["http.response.status_code"] == 200
        assert transcriber.traceparents == [_traceparent(post)]
        assert payload["traceparent"] == _traceparent(event)
        assert payload["transcript"] == "grüezi mitenand"
        for secret in PRIVATE:
            assert secret not in _attributes(telemetry)

    async def test_a_failed_transcription_is_a_client_error(
        self, tmp_path: Path, telemetry: Telemetry, transcriber: Transcriber
    ) -> None:
        transcriber.status = 502
        g = _gateway(tmp_path)
        (payload,) = await _feed(g, _message("voice_media"))
        (post,) = telemetry.named("POST /transcribe")
        assert post.status.status_code is StatusCode.ERROR
        assert (post.attributes or {})["error.type"] == "502"
        assert payload["media_error"].startswith("transcription failed")

    async def test_a_failed_download_marks_its_span(
        self, tmp_path: Path, telemetry: Telemetry
    ) -> None:
        g = _gateway(tmp_path)
        g._media._download = MagicMock(side_effect=RuntimeError(THREAD))  # type: ignore[union-attr]
        await _feed(g, _message("media"))
        (download,) = telemetry.named("instagram.media.download")
        assert download.status.status_code is StatusCode.ERROR
        assert download.status.description is None
        assert (download.attributes or {})["error.type"] == "RuntimeError"
        assert THREAD not in _attributes(telemetry)

    async def test_every_event_type(self, tmp_path: Path, telemetry: Telemetry) -> None:
        g = _gateway(tmp_path)
        events: list[Event] = [
            ReactionEvent(THREAD, "i1", int(ME), "emojis", "🔥"),
            SeenEvent(THREAD, HER, "i1", 1),
            TypingEvent(THREAD, HER, 1, 10_000),
            ThreadEvent(THREAD, "add", "/x"),
        ]
        payloads = await _feed(g, *events)
        assert [p["type"] for p in payloads] == ["reaction", "read", "typing", "thread"]
        names = {s.name for s in telemetry.spans()}
        assert names == {f"instagram.event {t}" for t in ("reaction", "read", "typing", "thread")}
        (reaction,) = telemetry.named("instagram.event reaction")
        assert (reaction.attributes or {})["dm.direction"] == "out"
        assert (reaction.attributes or {})["dm.message.kind"] == "reaction"
        (thread,) = telemetry.named("instagram.event thread")
        assert "dm.direction" not in (thread.attributes or {})

    async def test_no_traceparent_while_tracing_is_off(
        self, tmp_path: Path, telemetry: Telemetry, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(instruments, "tracer", trace.NoOpTracer())
        g = _gateway(tmp_path)
        (payload,) = await _feed(g, _message())
        assert "traceparent" not in payload
        assert telemetry.spans() == []

    async def test_a_closed_loop_ends_the_span(self, tmp_path: Path, telemetry: Telemetry) -> None:
        g = _gateway(tmp_path)
        g._loop = MagicMock()
        g._loop.call_soon_threadsafe.side_effect = RuntimeError("Event loop is closed")
        with pytest.raises(RuntimeError):
            g._on_event(_message())
        assert len(telemetry.named("instagram.event message")) == 1

    async def test_nothing_before_start(self, tmp_path: Path, telemetry: Telemetry) -> None:
        g = _gateway(tmp_path)
        g._loop = None
        g._on_event(_message())
        assert telemetry.spans() == []


class TestEventMetrics:
    async def test_messages_by_direction_and_kind(
        self, tmp_path: Path, telemetry: Telemetry, transcriber: Transcriber
    ) -> None:
        g = _gateway(tmp_path)
        g.client.download_message_media.side_effect = lambda _t, item, *_a: tmp_path / f"{item}.mp4"
        name = "dm.bridge.messages"
        labels = [
            {"direction": "in", "kind": "video"},
            {"direction": "out", "kind": "text"},
            {"direction": "in", "kind": "reaction"},
        ]
        before = [telemetry.total(name, platform="instagram", **x) for x in labels]
        published = telemetry.total(
            "dm.bridge.events.published", platform="instagram", type="message"
        )
        await _feed(
            g,
            _message("media", item_id="v1"),
            _message("text", user=int(ME), item_id="t1"),
            MessageEvent(THREAD, "t1", int(ME), "edited", "text", 1, edited=True),
            ReactionEvent(THREAD, "t1", HER, "emojis", "🔥"),
            TypingEvent(THREAD, HER, 1, 1),
        )
        after = [telemetry.total(name, platform="instagram", **x) for x in labels]
        assert [a - b for a, b in zip(after, before, strict=True)] == [1, 1, 1]
        published_after = telemetry.total(
            "dm.bridge.events.published", platform="instagram", type="message"
        )
        assert published_after - published == 3  # the edit goes out too, uncounted as new
        (video,) = [
            s
            for s in telemetry.named("instagram.event message")
            if (s.attributes or {}).get("messaging.message.id") == "v1"
        ]
        assert (video.attributes or {})["dm.message.kind"] == "video"

    async def test_media_duration(
        self, tmp_path: Path, telemetry: Telemetry, transcriber: Transcriber
    ) -> None:
        g = _gateway(tmp_path)
        labels = {"platform": "instagram", "kind": "audio", "outcome": "ok"}
        before = telemetry.total("dm.bridge.media.duration", **labels)
        await _feed(g, _message("voice_media"))
        assert telemetry.total("dm.bridge.media.duration", **labels) == before + 1
        metric = telemetry.metric("dm.bridge.media.duration")
        assert metric is not None and metric.unit == "s"
        assert tuple(metric.data.data_points[0].explicit_bounds) == SEND_BUCKETS  # type: ignore[union-attr]

    async def test_a_share_lookup_is_timed_as_a_share(
        self, tmp_path: Path, telemetry: Telemetry
    ) -> None:
        g = _gateway(tmp_path)
        g.client.share_details.side_effect = RuntimeError("gone")
        labels = {"platform": "instagram", "kind": "share", "outcome": "error"}
        before = telemetry.total("dm.bridge.media.duration", **labels)
        share = Share(kind="reel", media_id="1")
        await _feed(g, MessageEvent(THREAD, "s1", HER, None, "xma_clip", 1, share=share))
        assert telemetry.total("dm.bridge.media.duration", **labels) == before + 1
        assert len(telemetry.named("instagram.share.describe")) == 1

    async def test_a_slow_subscriber_drops_events(
        self, tmp_path: Path, telemetry: Telemetry
    ) -> None:
        g = _gateway(tmp_path)
        full: asyncio.Queue[str | None] = asyncio.Queue(maxsize=1)
        full.put_nowait("x")
        g._subscribers.add(full)
        labels = {"platform": "instagram", "reason": "slow_subscriber"}
        before = telemetry.total("dm.bridge.events.dropped", **labels)
        g._fan_out("data: {}\n\n")
        assert telemetry.total("dm.bridge.events.dropped", **labels) == before + 1

    async def test_sse_clients_and_queue_depths(self, tmp_path: Path, telemetry: Telemetry) -> None:
        g = _gateway(tmp_path)
        g.add_subscriber().put_nowait("a")
        g.add_subscriber().put_nowait("b")
        g.events.record("{}")
        instruments.sources.bridge_sse_clients = g.sse_clients
        instruments.sources.bridge_queues = g.queue_depths
        try:
            assert telemetry.total("dm.bridge.sse.clients", platform="instagram") == 2
            depth = "dm.bridge.queue.depth"
            assert telemetry.total(depth, queue="sse_backlog", platform="instagram") == 2
            assert telemetry.total(depth, queue="event_log", platform="instagram") == 1
            assert telemetry.total(depth, queue="media", platform="instagram") == 0
            g._media = None
            assert g.queue_depths()["media"] == 0
        finally:
            instruments.sources.bridge_sse_clients = None
            instruments.sources.bridge_queues = None
        assert telemetry.points("dm.bridge.queue.depth") == []

    async def test_freshness_by_event_type(self, tmp_path: Path, telemetry: Telemetry) -> None:
        g = _gateway(tmp_path)
        before = time.time()
        await _feed(g, _message(), TypingEvent(THREAD, HER, 1, 10_000))
        after = time.time()
        metric = telemetry.metric("dm.bridge.last_event.timestamp")
        assert metric is not None and metric.unit == "s"
        stamps = {
            dict(p.attributes or {})["type"]: p.value  # type: ignore[union-attr]
            for p in metric.data.data_points
            if dict(p.attributes or {})["platform"] == "instagram"
        }
        assert before <= stamps["message"] <= after
        assert before <= stamps["typing"] <= after
        assert all(set(p) == {"platform", "type"} for p in telemetry.points(metric.name))


@pytest.mark.parametrize(
    ("item_type", "path", "share", "kind"),
    [
        ("text", None, False, "text"),
        ("link", None, False, "text"),
        ("media", None, False, "image"),
        ("media", "/m/a.MOV", False, "video"),
        ("raven_media", "/m/a.jpg", False, "image"),
        ("voice_media", "/m/a.m4a", False, "audio"),
        ("animated_media", None, False, "sticker"),
        ("like", None, False, "sticker"),
        ("clip", None, False, "share"),
        ("xma_story_share", None, False, "share"),
        ("text", None, True, "share"),
        ("location", None, False, "location"),
        ("action_log", None, False, "other"),
    ],
)
def test_message_kinds(item_type: str, path: str | None, share: bool, kind: str) -> None:
    assert message_kind(item_type, path, share=share) == kind


# ── Reply latency (replies.py) ──────────────────────────────────────────────


class Clock:
    """A settable monotonic clock for the reply tracker."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Iterator[Clock]:
    fake = Clock()
    with patch.object(replies, "tracker", replies.Conversations(fake)):
        yield fake


def _ctx(n: int) -> SpanContext:
    return SpanContext(n, n, is_remote=False, trace_flags=TraceFlags(TraceFlags.SAMPLED))


@pytest.mark.parametrize(
    ("steps", "want"),
    [
        # (seconds after the last step, from_me) ... -> the reply each step counts as
        ([(0, False), (45, True), (1200, False)], [None, ("me", 45), ("them", 1200)]),
        ([(0, False), (60, False), (30, True)], [None, None, ("me", 30)]),
        ([(0, True), (5, True)], [None, None]),
        ([(0, True), (7200, False), (7199, True)], [None, None, ("me", 7199)]),
    ],
    ids=["back and forth", "from the last message", "same side", "the gap"],
)
def test_reply_rule(
    clock: Clock, steps: list[tuple[float, bool]], want: list[tuple[str, float] | None]
) -> None:
    for i, ((after, from_me), expected) in enumerate(zip(steps, want, strict=True)):
        clock.now += after
        reply = replies.tracker.observe(THREAD, from_me=from_me, span=_ctx(i + 1))
        if expected is None:
            assert reply is None, i
        else:
            assert reply is not None and (reply.side, reply.seconds) == expected, i
            assert reply.answers == _ctx(i)


def test_threads_past_the_gap_are_forgotten(clock: Clock) -> None:
    for thread in ("a", "b", "c"):
        replies.tracker.observe(thread, from_me=False, span=_ctx(1))
        clock.now += 3600
    assert len(replies.tracker) == 2


async def _send(telemetry: Telemetry, thread: str | None) -> ReadableSpan:
    def sent() -> SimpleNamespace:
        return SimpleNamespace(message_id="m1")

    await _platform_send("text", 4, sent, reply_thread=thread)
    return telemetry.named("instagram.send")[-1]


def _replies(telemetry: Telemetry, side: str) -> tuple[float, set[int | None]]:
    """One collection: how many replies of a side so far, and their exemplars' span ids.

    The SDK hands each exemplar out once, so both come from the same collection.
    """
    metric = telemetry.metric("dm.bridge.reply.duration")
    points = [
        p
        for p in (metric.data.data_points if metric else [])
        if isinstance(p, HistogramDataPoint)
        and dict(p.attributes or {}) == {"platform": "instagram", "side": side}
    ]
    return sum(p.count for p in points), {e.span_id for p in points for e in p.exemplars}


class TestReplies:
    async def test_a_reply_and_its_answer_link_to_what_they_answer(
        self, tmp_path: Path, telemetry: Telemetry, clock: Clock
    ) -> None:
        g = _gateway(tmp_path)
        (me, _), (them, _) = _replies(telemetry, "me"), _replies(telemetry, "them")
        await _feed(g, _message(item_id="in1"))
        (inbound,) = telemetry.named("instagram.event message")
        clock.now += 45
        reply = await _send(telemetry, THREAD)
        assert dict(reply.attributes or {})["dm.reply.side"] == "me"
        assert dict(reply.attributes or {})["dm.reply.seconds"] == 45
        assert [link.context.span_id for link in reply.links] == [inbound.context.span_id]
        assert dict(reply.links[0].attributes or {}) == {"dm.link.type": "reply_to"}
        assert _replies(telemetry, "me") == (me + 1, {reply.context.span_id})

        # The echo of our own send changes nothing; the answer counts from the send.
        clock.now += 2
        await _feed(g, _message(user=int(ME), item_id="m1"))
        clock.now += 1200
        await _feed(g, _message(item_id="in2"))
        answer = telemetry.named("instagram.event message")[-1]
        assert dict(answer.attributes or {})["dm.reply.side"] == "them"
        assert dict(answer.attributes or {})["dm.reply.seconds"] == 1202
        assert [link.context.span_id for link in answer.links] == [reply.context.span_id]
        assert _replies(telemetry, "them") == (them + 1, {answer.context.span_id})

    async def test_what_never_counts(
        self, tmp_path: Path, telemetry: Telemetry, clock: Clock
    ) -> None:
        g = _gateway(tmp_path)
        (me, _), (them, _) = _replies(telemetry, "me"), _replies(telemetry, "them")
        # The owner's own chats: inbound only, and the owner's phone messages (echoes).
        await _feed(g, _message(item_id="a"), _message(user=int(ME), item_id="b"))
        clock.now += 30
        await _feed(g, _message(item_id="c"))
        # A reaction sent through the API is no reply; neither is an edit or a reaction in.
        clock.now += 30
        await _send(telemetry, None)
        edit = MessageEvent(THREAD, "c", HER, "edited", "text", 1, edited=True)
        await _feed(g, edit, ReactionEvent(THREAD, "c", HER, "❤️", "add"))
        assert (_replies(telemetry, "me")[0], _replies(telemetry, "them")[0]) == (me, them)
        assert not any("dm.reply.side" in (s.attributes or {}) for s in telemetry.spans())


# ── No text leaves ──────────────────────────────────────────────────────────


def _span_strings(spans: list[ReadableSpan]) -> list[str]:
    """Every string a span exports: name, status, attributes, events and links."""
    out: list[str] = []
    for s in spans:
        out += [f"span {s.name}", f"status {s.status.description}"]
        out += [f"{s.name} {k}={v}" for k, v in (s.attributes or {}).items()]
        for e in s.events:
            out += [f"{s.name} event {e.name}", json.dumps(dict(e.attributes or {}), default=str)]
        out += [json.dumps(dict(link.attributes or {})) for link in s.links]
    return out


def _metric_strings(telemetry: Telemetry) -> list[str]:
    """Every data point's attributes, and its exemplars', of every metric."""
    data = telemetry.reader.get_metrics_data()
    out: list[str] = []
    for resource in data.resource_metrics if data else []:
        for scope in resource.scope_metrics:
            for metric in scope.metrics:
                for point in metric.data.data_points:
                    out.append(f"{metric.name} {dict(point.attributes or {})}")
                    for exemplar in getattr(point, "exemplars", None) or []:
                        filtered = dict(exemplar.filtered_attributes or {})
                        out.append(f"{metric.name} exemplar {filtered}")
    return out


def _log_strings(telemetry: Telemetry, stream: io.StringIO) -> list[str]:
    """The JSON lines, and every OTLP log record's body and attributes."""
    out = stream.getvalue().splitlines()
    for finished in telemetry.logs.get_finished_logs():
        record = finished.log_record
        out.append(f"{record.body} {dict(record.attributes or {})}")
    return out


_HTTP_CLIENT = httpx2.AsyncClient  # the real one: the transcriber fixture patches the module's


class TestNoTextLeaves:
    async def test_no_text_or_ids_in_any_signal(
        self,
        tmp_path: Path,
        telemetry: Telemetry,
        transcriber: Transcriber,
        clock: Clock,
        restore_logging: None,
    ) -> None:
        stream = io.StringIO()
        provider = get_logger_provider()
        assert isinstance(provider, LoggerProvider)
        logs.setup("INFO", service="instagram-bridge", stream=stream, provider=provider)
        g = _gateway(tmp_path)
        # In: a text and a voice note whose transcription fails (a warning is logged).
        transcriber.status = 502
        await _feed(g, _message(), _message("voice_media", item_id="i2"))
        # Out: a reply that counts, and a send whose error names the thread and the text.
        clock.now += 30
        await _send(telemetry, THREAD)

        def leaky() -> None:
            raise RuntimeError(f"/direct_v2/threads/{THREAD}/ {TEXT!r} for {HER}")

        with contextlib.suppress(RuntimeError):
            await _platform_send("text", 4, leaky, reply_thread=THREAD)
        # HTTP: the thread in a body and in a query string.
        gateway = MagicMock()
        gateway.client.reply_to_thread.return_value = SimpleNamespace(
            message_id="m2", thread_id=THREAD, timestamp=None, client_context=None
        )
        gateway.client.get_messages.return_value = []
        with patch.object(bridge, "gateway", gateway):
            transport = httpx2.ASGITransport(app=bridge.build_app(), raise_app_exceptions=False)
            async with _HTTP_CLIENT(transport=transport, base_url="http://b") as http:
                await http.post("/send", json={"thread_id": THREAD, "text": TEXT})
                await http.get("/messages", params={"thread_id": THREAD})

        spans = telemetry.spans()
        assert any(s.links for s in spans), "the reply path did not run"
        assert telemetry.named("POST /send") and telemetry.named("GET /messages")
        log_lines = _log_strings(telemetry, stream)
        assert stream.getvalue() and telemetry.logs.get_finished_logs(), "nothing was logged"
        exported = _span_strings(spans) + _metric_strings(telemetry) + log_lines
        leaks = [(secret, line) for line in exported for secret in PRIVATE if secret in line]
        assert leaks == []

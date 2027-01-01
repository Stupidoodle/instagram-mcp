"""Unit tests for MQTT event parser."""

import json
import zlib

import pytest

from instagram_mcp.mqtt.events import (
    MessageEvent,
    ReactionEvent,
    SeenEvent,
    ThreadEvent,
    TypingEvent,
    UnsendEvent,
)
from instagram_mcp.mqtt.parser import (
    parse_iris_sub_response,
    parse_payload,
    parse_publish_packet,
)
from instagram_mcp.mqtt.thrift import ThriftCompactWriter
from instagram_mcp.shares import Share


class TestParsePublishPacket:
    def test_qos0(self) -> None:
        # Topic "146" (3 bytes), no packet ID, payload "test"
        import struct

        topic = b"146"
        payload = b"test"
        body = struct.pack("!H", len(topic)) + topic + payload
        first_byte = 0x30  # PUBLISH, QoS 0

        t, pid, p = parse_publish_packet(first_byte, body)
        assert t == "146"
        assert pid is None
        assert p == b"test"

    def test_qos1(self) -> None:
        import struct

        topic = b"146"
        packet_id = 42
        payload = b"data"
        body = struct.pack("!H", len(topic)) + topic + struct.pack("!H", packet_id) + payload
        first_byte = 0x32  # PUBLISH, QoS 1

        t, pid, p = parse_publish_packet(first_byte, body)
        assert t == "146"
        assert pid == 42
        assert p == b"data"


class TestParseIrisMessageEvent:
    def _make_payload(self, patches: list[dict]) -> bytes:
        """Create a zlib-compressed topic 146 payload."""
        data = [{"event": "patch", "data": patches, "seq_id": 1, "realtime": True}]
        return zlib.compress(json.dumps(data).encode())

    def test_new_text_message(self) -> None:
        value = json.dumps(
            {
                "item_id": "123456",
                "user_id": 99999,
                "timestamp": "1770628773364437",
                "item_type": "text",
                "text": "hello world",
            }
        )
        payload = self._make_payload(
            [
                {
                    "op": "add",
                    "path": "/direct_v2/threads/THREAD123/items/123456",
                    "value": value,
                }
            ]
        )

        events, _ = parse_payload("146", payload)
        assert len(events) == 1
        assert isinstance(events[0], MessageEvent)
        msg = events[0]
        assert msg.thread_id == "THREAD123"
        assert msg.item_id == "123456"
        assert msg.user_id == 99999
        assert msg.text == "hello world"
        assert msg.item_type == "text"
        assert msg.timestamp == 1770628773364437
        assert msg.edited is False

    def test_media_message(self) -> None:
        value = json.dumps(
            {
                "item_id": "789",
                "user_id": 11111,
                "timestamp": "1770628773000000",
                "item_type": "media",
                "text": None,
            }
        )
        payload = self._make_payload(
            [
                {
                    "op": "add",
                    "path": "/direct_v2/threads/T1/items/789",
                    "value": value,
                }
            ]
        )

        events, _ = parse_payload("146", payload)
        assert len(events) == 1
        assert isinstance(events[0], MessageEvent)
        assert events[0].item_type == "media"
        assert events[0].text is None

    def test_multiple_patches_in_one_payload(self) -> None:
        patches = [
            {
                "op": "add",
                "path": "/direct_v2/threads/T1/items/A",
                "value": json.dumps(
                    {
                        "item_id": "A",
                        "user_id": 1,
                        "timestamp": "0",
                        "item_type": "text",
                        "text": "first",
                    }
                ),
            },
            {
                "op": "add",
                "path": "/direct_v2/threads/T1/items/B",
                "value": json.dumps(
                    {
                        "item_id": "B",
                        "user_id": 2,
                        "timestamp": "0",
                        "item_type": "text",
                        "text": "second",
                    }
                ),
            },
        ]
        payload = self._make_payload(patches)

        events, _ = parse_payload("146", payload)
        assert len(events) == 2
        assert all(isinstance(e, MessageEvent) for e in events)
        assert events[0].text == "first"
        assert events[1].text == "second"


class TestParseIrisSeqId:
    """Tests for seq_id extraction from Iris payloads."""

    def test_seq_id_returned(self) -> None:
        data = [
            {
                "event": "patch",
                "data": [
                    {
                        "op": "add",
                        "path": "/direct_v2/threads/T1/items/I1",
                        "value": json.dumps(
                            {
                                "item_id": "I1",
                                "user_id": 1,
                                "timestamp": "0",
                                "item_type": "text",
                                "text": "hi",
                            }
                        ),
                    }
                ],
                "seq_id": 42000,
            }
        ]
        payload = zlib.compress(json.dumps(data).encode())
        events, seq_id = parse_payload("146", payload)
        assert len(events) == 1
        assert seq_id == 42000

    def test_max_seq_id_across_items(self) -> None:
        data = [
            {"event": "patch", "data": [], "seq_id": 100},
            {"event": "patch", "data": [], "seq_id": 300},
            {"event": "patch", "data": [], "seq_id": 200},
        ]
        payload = zlib.compress(json.dumps(data).encode())
        _, seq_id = parse_payload("146", payload)
        assert seq_id == 300

    def test_seq_id_zero_for_non_iris(self) -> None:
        payload = zlib.compress(json.dumps({"test": True}).encode())
        _, seq_id = parse_payload("88", payload)
        assert seq_id == 0

    def test_seq_id_zero_for_unknown_topic(self) -> None:
        payload = zlib.compress(json.dumps({"test": True}).encode())
        _, seq_id = parse_payload("999", payload)
        assert seq_id == 0


class TestParseIrisUnsendEvent:
    def test_message_unsend(self) -> None:
        data = [
            {
                "event": "patch",
                "data": [
                    {
                        "op": "remove",
                        "path": "/direct_v2/threads/T1/items/ITEM123",
                        "value": json.dumps({"user_id": 55555}),
                    }
                ],
                "seq_id": 2,
            }
        ]
        payload = zlib.compress(json.dumps(data).encode())

        events, _ = parse_payload("146", payload)
        assert len(events) == 1
        assert isinstance(events[0], UnsendEvent)
        assert events[0].thread_id == "T1"
        assert events[0].item_id == "ITEM123"
        assert events[0].user_id == 55555

    def test_unsend_no_user_id(self) -> None:
        """Unsend with empty value still works."""
        data = [
            {
                "event": "patch",
                "data": [
                    {
                        "op": "remove",
                        "path": "/direct_v2/threads/T2/items/X",
                        "value": "{}",
                    }
                ],
                "seq_id": 3,
            }
        ]
        payload = zlib.compress(json.dumps(data).encode())

        events, _ = parse_payload("146", payload)
        assert len(events) == 1
        assert isinstance(events[0], UnsendEvent)
        assert events[0].user_id == 0


class TestParseIrisSeenEvent:
    def test_read_receipt(self) -> None:
        data = [
            {
                "event": "patch",
                "data": [
                    {
                        "op": "replace",
                        "path": "/direct_v2/threads/T1/participants/99999/has_seen",
                        "value": json.dumps(
                            {"item_id": "ITEM456", "timestamp": "1770600000000000"}
                        ),
                    }
                ],
                "seq_id": 4,
            }
        ]
        payload = zlib.compress(json.dumps(data).encode())

        events, _ = parse_payload("146", payload)
        assert len(events) == 1
        assert isinstance(events[0], SeenEvent)
        assert events[0].thread_id == "T1"
        assert events[0].user_id == 99999
        assert events[0].item_id == "ITEM456"
        assert events[0].timestamp == 1770600000000000


class TestParseIrisReactionEvent:
    def test_reaction_add(self) -> None:
        data = [
            {
                "event": "patch",
                "data": [
                    {
                        "op": "add",
                        "path": "/direct_v2/threads/T1/items/ITEM789/reactions/emojis/88888",
                        "value": json.dumps({"emoji": "\u2764\ufe0f"}),
                    }
                ],
                "seq_id": 5,
            }
        ]
        payload = zlib.compress(json.dumps(data).encode())

        events, _ = parse_payload("146", payload)
        assert len(events) == 1
        assert isinstance(events[0], ReactionEvent)
        assert events[0].thread_id == "T1"
        assert events[0].item_id == "ITEM789"
        assert events[0].user_id == 88888
        assert events[0].reaction_type == "emojis"
        assert events[0].emoji == "\u2764\ufe0f"

    def test_reaction_remove(self) -> None:
        data = [
            {
                "event": "patch",
                "data": [
                    {
                        "op": "remove",
                        "path": "/direct_v2/threads/T1/items/ITEM789/reactions/likes/77777",
                        "value": "{}",
                    }
                ],
                "seq_id": 6,
            }
        ]
        payload = zlib.compress(json.dumps(data).encode())

        events, _ = parse_payload("146", payload)
        assert len(events) == 1
        assert isinstance(events[0], ReactionEvent)
        assert events[0].emoji is None
        assert events[0].reaction_type == "likes"


@pytest.mark.parametrize(
    ("op", "action", "emoji"),
    [
        ("add", "added", "\U0001f525"),
        ("replace", "added", "\U0001f525"),  # a changed emoji
        ("remove", "removed", None),
        ("merge", "unknown", "\U0001f525"),  # nothing Instagram is known to send
    ],
)
def test_what_happened_to_a_reaction(op: str, action: str, emoji: str | None) -> None:
    path = "/direct_v2/threads/1/items/2/reactions/emojis/3"
    patch = {"op": op, "path": path, "value": json.dumps({"emoji": "\U0001f525"})}
    (event,), _ = parse_payload("146", _patches(patch))
    assert event == ReactionEvent("1", "2", 3, "emojis", emoji, action)


def _patches(*patches: dict[str, str], seq_id: int = 10) -> bytes:
    return zlib.compress(
        json.dumps([{"event": "patch", "data": list(patches), "seq_id": seq_id}]).encode()
    )


class TestParseAppReaction:
    """A reaction made in the Instagram app, as captured on 2026-09-27 (ids faked).

    The app sends the reaction patch plus a hidden "Liked a message" action_log
    item, and removing the reaction also removes that hidden item.
    """

    T = "340282366841700000000000000000000000001"
    TARGET = "30000000000000000000000000000000001"

    def _react(self, log_item: str) -> bytes:
        return _patches(
            {
                "op": "add",
                "path": f"/direct_v2/threads/{self.T}/items/{self.TARGET}/reactions/likes/42",
                "value": json.dumps(
                    {"emoji": "\u2764", "super_react_type": "none", "timestamp": 1790518733608965}
                ),
            },
            {
                "op": "add",
                "path": f"/direct_v2/threads/{self.T}/items/{log_item}",
                "value": json.dumps(
                    {
                        "item_id": log_item,
                        "timestamp": 1790518733608965,
                        "user_id": 42,
                        "item_type": "action_log",
                        "action_log": {
                            "description": "Liked a message",
                            "text_parts": [{"text": "Liked a message"}],
                            "is_reaction_log": True,
                        },
                        "hide_in_thread": 1,
                    }
                ),
            },
        )

    def test_only_the_reaction_is_emitted(self) -> None:
        events, _ = parse_payload("146", self._react("30000000000000000000000000000000002"))
        assert len(events) == 1
        assert isinstance(events[0], ReactionEvent)
        assert events[0].item_id == self.TARGET
        assert events[0].emoji == "\u2764"

    def test_removing_it_is_not_an_unsend(self) -> None:
        log_item = "30000000000000000000000000000000003"
        parse_payload("146", self._react(log_item))
        events, _ = parse_payload(
            "146",
            _patches(
                {
                    "op": "remove",
                    "path": f"/direct_v2/threads/{self.T}/items/{self.TARGET}/reactions/likes/42",
                    "value": json.dumps({"emoji": "\u2764", "super_react_type": "none"}),
                },
                # The app sends the bare item id as the value here.
                {
                    "op": "remove",
                    "path": f"/direct_v2/threads/{self.T}/items/{log_item}",
                    "value": log_item,
                },
            ),
        )
        assert len(events) == 1
        assert isinstance(events[0], ReactionEvent)
        assert events[0].emoji is None

    def test_visible_action_log_carries_its_description(self) -> None:
        item = "30000000000000000000000000000000004"
        events, _ = parse_payload(
            "146",
            _patches(
                {
                    "op": "add",
                    "path": f"/direct_v2/threads/{self.T}/items/{item}",
                    "value": json.dumps(
                        {
                            "item_id": item,
                            "timestamp": 1,
                            "user_id": 42,
                            "item_type": "action_log",
                            "action_log": {"description": "You missed a video chat"},
                            "hide_in_thread": 0,
                        }
                    ),
                }
            ),
        )
        assert len(events) == 1
        assert isinstance(events[0], MessageEvent)
        assert events[0].item_type == "action_log"
        assert events[0].text == "You missed a video chat"


class TestParseLinkItem:
    """Link messages as captured on 2026-09-27: all content sits under `link`."""

    def _link(self, text: str, url: str) -> bytes:
        value = {
            "item_id": "30000000000000000000000000000000005",
            "user_id": 42,
            "timestamp": 1,
            "item_type": "link",
            "link": {
                "text": text,
                "link_context": {
                    "link_url": "https://l.instagram.com/?u="
                    + url.replace(":", "%3A").replace("/", "%2F")
                    + "&e=AUBf",
                    "link_title": "Example Domain",
                    "link_summary": "",
                },
            },
        }
        return _patches(
            {"op": "add", "path": "/direct_v2/threads/T1/items/X", "value": json.dumps(value)}
        )

    def test_text_with_a_link(self) -> None:
        events, _ = parse_payload(
            "146", self._link("survey: https://example.com/s", "https://example.com/s")
        )
        assert isinstance(events[0], MessageEvent)
        assert events[0].text == "survey: https://example.com/s"
        assert events[0].link_url == "https://example.com/s"
        assert events[0].link_title == "Example Domain"

    def test_only_a_link(self) -> None:
        events, _ = parse_payload(
            "146", self._link("https://example.com/s", "https://example.com/s")
        )
        assert isinstance(events[0], MessageEvent)
        assert events[0].text == "https://example.com/s"
        assert events[0].link_url == "https://example.com/s"


class TestParseRavenItem:
    """Disappearing photos carry their view mode (once / replayable / permanent)."""

    def test_view_mode_is_kept(self) -> None:
        value = {
            "item_id": "30000000000000000000000000000000006",
            "user_id": 42,
            "timestamp": 1,
            "item_type": "raven_media",
            "visual_media": {"view_mode": "permanent", "media": {"media_type": 1}},
        }
        events, _ = parse_payload(
            "146",
            _patches(
                {"op": "add", "path": "/direct_v2/threads/T1/items/X", "value": json.dumps(value)}
            ),
        )
        assert isinstance(events[0], MessageEvent)
        assert events[0].view_mode == "permanent"


class TestParseShareItem:
    """A shared reel arrives as an xma_clip card."""

    def test_the_share_is_parsed(self) -> None:
        card = {
            "header_title_text": "someone.cooks",
            "target_url": "https://www.instagram.com/reel/ABC/?id=1_2",
            "preview_url_info": {"url": "https://cdn.test/c.jpg"},
        }
        value = {
            "item_id": "30000000000000000000000000000000007",
            "user_id": 42,
            "timestamp": 1,
            "item_type": "xma_clip",
            "xma_clip": [card],
            "original_media_igid": "111",
        }
        events, _ = parse_payload(
            "146",
            _patches(
                {"op": "add", "path": "/direct_v2/threads/T1/items/X", "value": json.dumps(value)}
            ),
        )
        assert isinstance(events[0], MessageEvent)
        assert events[0].share == Share(
            kind="reel",
            url="https://www.instagram.com/reel/ABC/",
            author="someone.cooks",
            media_id="111",
            preview_url="https://cdn.test/c.jpg",
        )


class TestParseIrisTypingEvent:
    def test_activity_indicator(self) -> None:
        """Typing indicator via topic 146 activity_indicator path."""
        data = [
            {
                "event": "patch",
                "data": [
                    {
                        "op": "replace",
                        "path": "/direct_v2/threads/T1/activity_indicator_id/123",
                        "value": json.dumps(
                            {
                                "sender_id": "44444",
                                "activity_status": 1,
                                "ttl": 10000,
                            }
                        ),
                    }
                ],
                "seq_id": 7,
            }
        ]
        payload = zlib.compress(json.dumps(data).encode())

        events, _ = parse_payload("146", payload)
        assert len(events) == 1
        assert isinstance(events[0], TypingEvent)
        assert events[0].thread_id == "T1"
        assert events[0].user_id == 44444
        assert events[0].activity_status == 1
        assert events[0].ttl == 10000


class TestParseIrisThreadEvent:
    def test_inbox_thread_event(self) -> None:
        data = [
            {
                "event": "patch",
                "data": [
                    {
                        "op": "replace",
                        "path": "/direct_v2/inbox/threads/T99",
                        "value": "{}",
                    }
                ],
                "seq_id": 8,
            }
        ]
        payload = zlib.compress(json.dumps(data).encode())

        events, _ = parse_payload("146", payload)
        assert len(events) == 1
        assert isinstance(events[0], ThreadEvent)
        assert events[0].thread_id == "T99"
        assert events[0].op == "replace"


class TestParsePubsubTyping:
    def test_typing_from_topic_88(self) -> None:
        data = {
            "path": "/direct_v2/threads/T5/activity_indicator_id/xyz",
            "value": json.dumps(
                {
                    "sender_id": "33333",
                    "activity_status": 1,
                    "ttl": 5000,
                }
            ),
        }
        payload = zlib.compress(json.dumps(data).encode())

        events, _ = parse_payload("88", payload)
        assert len(events) == 1
        assert isinstance(events[0], TypingEvent)
        assert events[0].thread_id == "T5"
        assert events[0].user_id == 33333
        assert events[0].activity_status == 1


def _realtime_sub(topic: str, payload: object) -> bytes:
    """A /ig_realtime_sub message as Instagram sends it: zlib over a two-field thrift struct."""
    w = ThriftCompactWriter()
    w.write_string(1, topic)
    w.write_string(2, payload if isinstance(payload, str) else json.dumps(payload))
    w.write_stop()
    return zlib.compress(w.getvalue())


def _typing_patch(thread_id: str, status: int) -> dict[str, object]:
    # Shape captured live on 2026-10-04 from the GraphQL direct-typing subscription.
    value = {
        "timestamp": 1791137489142127,
        "sender_id": 4400000001,
        "ttl": 22000,
        "activity_status": status,
        "attribution": None,
    }
    return {
        "event": "patch",
        "data": [
            {
                "op": "add",
                "path": f"/direct_v2/threads/{thread_id}/activity_indicator_id/ab0c9747",
                "value": json.dumps(value),
            }
        ],
    }


class TestParseRealtimeSubTyping:
    def test_typing_started_and_stopped(self) -> None:
        started, seq = parse_payload("149", _realtime_sub("direct", _typing_patch("T7", 1)))
        stopped, _ = parse_payload("149", _realtime_sub("direct", _typing_patch("T7", 0)))

        assert seq == 0  # realtime subs never move the Iris cursor
        assert started == [
            TypingEvent(thread_id="T7", user_id=4400000001, activity_status=1, ttl=22000)
        ]
        assert stopped[0].activity_status == 0

    def test_other_sub_topics_are_ignored(self) -> None:
        events, _ = parse_payload("149", _realtime_sub("app_presence", _typing_patch("T7", 1)))
        assert events == []

    def test_only_typing_is_taken(self) -> None:
        """A message patch on 149 is dropped: messages come from Iris, never twice."""
        message = {
            "op": "add",
            "path": "/direct_v2/threads/T7/items/I1",
            "value": json.dumps({"item_id": "I1", "user_id": 1, "item_type": "text", "text": "hi"}),
        }
        patch = _typing_patch("T7", 1)
        patch["data"] = [message, *patch["data"]]  # type: ignore[misc]

        events, _ = parse_payload("149", _realtime_sub("direct", patch))
        assert [type(e) for e in events] == [TypingEvent]

    def test_unreadable_wrapper_is_skipped(self) -> None:
        events, _ = parse_payload("149", zlib.compress(b'{"not": "thrift"}'))
        assert events == []


class TestParseEdgeCases:
    def test_unhandled_topic(self) -> None:
        payload = zlib.compress(b'{"test": true}')
        events, _ = parse_payload("999", payload)
        assert events == []

    def test_invalid_zlib(self) -> None:
        events, _ = parse_payload("146", b"not-zlib-data")
        assert events == []

    def test_invalid_json(self) -> None:
        payload = zlib.compress(b"not json")
        events, _ = parse_payload("146", payload)
        assert events == []

    def test_empty_data_array(self) -> None:
        data = [{"event": "patch", "data": [], "seq_id": 0}]
        payload = zlib.compress(json.dumps(data).encode())
        events, _ = parse_payload("146", payload)
        assert events == []

    def test_non_list_iris_payload(self) -> None:
        """Single object (not array) is wrapped to list."""
        data = {
            "event": "patch",
            "data": [
                {
                    "op": "add",
                    "path": "/direct_v2/threads/T1/items/I1",
                    "value": json.dumps(
                        {
                            "item_id": "I1",
                            "user_id": 1,
                            "timestamp": "0",
                            "item_type": "text",
                            "text": "hi",
                        }
                    ),
                }
            ],
            "seq_id": 1,
        }
        payload = zlib.compress(json.dumps(data).encode())
        events, _ = parse_payload("146", payload)
        assert len(events) == 1
        assert isinstance(events[0], MessageEvent)

    def test_non_dict_sync_item_skipped(self) -> None:
        data = ["not_a_dict", 42]
        payload = zlib.compress(json.dumps(data).encode())
        events, _ = parse_payload("146", payload)
        assert events == []

    def test_non_dict_patch_skipped(self) -> None:
        data = [{"event": "patch", "data": ["not_a_dict"], "seq_id": 0}]
        payload = zlib.compress(json.dumps(data).encode())
        events, _ = parse_payload("146", payload)
        assert events == []

    def test_unrecognized_path(self) -> None:
        """Path that doesn't match any known pattern returns None."""
        data = [
            {
                "event": "patch",
                "data": [{"op": "add", "path": "/unknown/path", "value": "{}"}],
                "seq_id": 0,
            }
        ]
        payload = zlib.compress(json.dumps(data).encode())
        events, _ = parse_payload("146", payload)
        assert events == []

    def test_short_thread_path(self) -> None:
        """Path with too few segments for thread routing."""
        data = [
            {
                "event": "patch",
                "data": [{"op": "add", "path": "/direct_v2/threads", "value": "{}"}],
                "seq_id": 0,
            }
        ]
        payload = zlib.compress(json.dumps(data).encode())
        events, _ = parse_payload("146", payload)
        assert events == []

    def test_message_invalid_value_json(self) -> None:
        """Invalid JSON in value field returns None for that patch."""
        data = [
            {
                "event": "patch",
                "data": [
                    {
                        "op": "add",
                        "path": "/direct_v2/threads/T1/items/I1",
                        "value": "not-json{{{",
                    }
                ],
                "seq_id": 0,
            }
        ]
        payload = zlib.compress(json.dumps(data).encode())
        events, _ = parse_payload("146", payload)
        assert events == []

    def test_message_non_dict_value(self) -> None:
        """Non-dict JSON value returns None."""
        data = [
            {
                "event": "patch",
                "data": [
                    {
                        "op": "add",
                        "path": "/direct_v2/threads/T1/items/I1",
                        "value": json.dumps([1, 2, 3]),
                    }
                ],
                "seq_id": 0,
            }
        ]
        payload = zlib.compress(json.dumps(data).encode())
        events, _ = parse_payload("146", payload)
        assert events == []

    def test_seen_invalid_user_id(self) -> None:
        """has_seen path with non-numeric user_id."""
        data = [
            {
                "event": "patch",
                "data": [
                    {
                        "op": "replace",
                        "path": "/direct_v2/threads/T1/participants/not_a_number/has_seen",
                        "value": json.dumps({"item_id": "X", "timestamp": "0"}),
                    }
                ],
                "seq_id": 0,
            }
        ]
        payload = zlib.compress(json.dumps(data).encode())
        events, _ = parse_payload("146", payload)
        assert events == []

    def test_reaction_short_path(self) -> None:
        """Reaction path with too few segments falls to message parse."""
        data = [
            {
                "event": "patch",
                "data": [
                    {
                        "op": "add",
                        "path": "/direct_v2/threads/T1/items/I1/reactions/emojis",
                        "value": "{}",
                    }
                ],
                "seq_id": 0,
            }
        ]
        payload = zlib.compress(json.dumps(data).encode())
        events, _ = parse_payload("146", payload)
        # Path has items subpath + op=add but < 9 parts so reaction check fails.
        # Falls through to message add (items + len >= 6 + op=add).
        assert len(events) == 1
        assert isinstance(events[0], MessageEvent)

    def test_reaction_invalid_user_id(self) -> None:
        """Reaction path with non-numeric user_id returns no event."""
        data = [
            {
                "event": "patch",
                "data": [
                    {
                        "op": "add",
                        "path": "/direct_v2/threads/T1/items/I1/reactions/emojis/not_number",
                        "value": "{}",
                    }
                ],
                "seq_id": 0,
            }
        ]
        payload = zlib.compress(json.dumps(data).encode())
        events, _ = parse_payload("146", payload)
        # _parse_reaction returns None (ValueError on int("not_number"))
        assert len(events) == 0

    def test_activity_indicator_invalid_value(self) -> None:
        """activity_indicator with bad value JSON."""
        data = [
            {
                "event": "patch",
                "data": [
                    {
                        "op": "replace",
                        "path": "/direct_v2/threads/T1/activity_indicator_id/123",
                        "value": "not-json",
                    }
                ],
                "seq_id": 0,
            }
        ]
        payload = zlib.compress(json.dumps(data).encode())
        events, _ = parse_payload("146", payload)
        # Returns None from _parse_activity_indicator, no event
        assert events == []

    def test_activity_indicator_non_dict_value(self) -> None:
        data = [
            {
                "event": "patch",
                "data": [
                    {
                        "op": "replace",
                        "path": "/direct_v2/threads/T1/activity_indicator_id/123",
                        "value": json.dumps([1, 2]),
                    }
                ],
                "seq_id": 0,
            }
        ]
        payload = zlib.compress(json.dumps(data).encode())
        events, _ = parse_payload("146", payload)
        assert events == []

    def test_generic_thread_subpath(self) -> None:
        """Unknown subpath under threads returns ThreadEvent."""
        data = [
            {
                "event": "patch",
                "data": [
                    {
                        "op": "replace",
                        "path": "/direct_v2/threads/T1/some_unknown_field",
                        "value": "{}",
                    }
                ],
                "seq_id": 0,
            }
        ]
        payload = zlib.compress(json.dumps(data).encode())
        events, _ = parse_payload("146", payload)
        assert len(events) == 1
        assert isinstance(events[0], ThreadEvent)

    def test_non_numeric_topic(self) -> None:
        payload = zlib.compress(b"{}")
        events, _ = parse_payload("not_a_number", payload)
        assert events == []

    def test_pubsub_non_dict_data(self) -> None:
        payload = zlib.compress(json.dumps("just a string").encode())
        events, _ = parse_payload("88", payload)
        assert events == []

    def test_pubsub_non_dict_item(self) -> None:
        payload = zlib.compress(json.dumps([42, "not_dict"]).encode())
        events, _ = parse_payload("88", payload)
        assert events == []

    def test_pubsub_no_sender_id(self) -> None:
        """Pubsub item without sender_id is skipped."""
        data = {"path": "/something", "value": json.dumps({"no_sender": True})}
        payload = zlib.compress(json.dumps(data).encode())
        events, _ = parse_payload("88", payload)
        assert events == []

    def test_pubsub_invalid_value_json(self) -> None:
        """Pubsub item with invalid JSON value string is skipped."""
        data = {"path": "/something", "value": "not-json{{{"}
        payload = zlib.compress(json.dumps(data).encode())
        events, _ = parse_payload("88", payload)
        assert events == []

    def test_pubsub_list_format(self) -> None:
        """Pubsub data as a list of items."""
        data = [
            {
                "path": "/direct_v2/threads/T1/activity_indicator_id/x",
                "value": json.dumps({"sender_id": "111", "activity_status": 2, "ttl": 3000}),
            },
        ]
        payload = zlib.compress(json.dumps(data).encode())
        events, _ = parse_payload("88", payload)
        assert len(events) == 1
        assert isinstance(events[0], TypingEvent)
        assert events[0].activity_status == 2

    def test_seen_invalid_value_json(self) -> None:
        data = [
            {
                "event": "patch",
                "data": [
                    {
                        "op": "replace",
                        "path": "/direct_v2/threads/T1/participants/123/has_seen",
                        "value": "not-json",
                    }
                ],
                "seq_id": 0,
            }
        ]
        payload = zlib.compress(json.dumps(data).encode())
        events, _ = parse_payload("146", payload)
        assert events == []

    def test_unsend_invalid_value_json(self) -> None:
        """Unsend with invalid value JSON still creates event with user_id=0."""
        data = [
            {
                "event": "patch",
                "data": [
                    {
                        "op": "remove",
                        "path": "/direct_v2/threads/T1/items/X",
                        "value": "not-json",
                    }
                ],
                "seq_id": 0,
            }
        ]
        payload = zlib.compress(json.dumps(data).encode())
        events, _ = parse_payload("146", payload)
        assert len(events) == 1
        assert isinstance(events[0], UnsendEvent)
        assert events[0].user_id == 0

    def test_replace_message(self) -> None:
        """op=replace on items path creates a MessageEvent flagged as an edit."""
        value = json.dumps(
            {
                "item_id": "I1",
                "user_id": 5,
                "timestamp": "0",
                "item_type": "text",
                "text": "edited",
            }
        )
        data = [
            {
                "event": "patch",
                "data": [
                    {
                        "op": "replace",
                        "path": "/direct_v2/threads/T1/items/I1",
                        "value": value,
                    }
                ],
                "seq_id": 0,
            }
        ]
        payload = zlib.compress(json.dumps(data).encode())
        events, _ = parse_payload("146", payload)
        assert len(events) == 1
        assert isinstance(events[0], MessageEvent)
        assert events[0].text == "edited"
        assert events[0].edited is True

    def test_pubsub_inline_sender_id(self) -> None:
        """Pubsub data where sender_id is directly in item (no nested value)."""
        data = {
            "sender_id": "222",
            "activity_status": 0,
            "ttl": 0,
            "thread_id": "T8",
        }
        payload = zlib.compress(json.dumps(data).encode())
        events, _ = parse_payload("88", payload)
        assert len(events) == 1
        assert isinstance(events[0], TypingEvent)
        assert events[0].thread_id == "T8"
        assert events[0].user_id == 222

    def test_message_with_dict_value_not_str(self) -> None:
        """Value is already a dict (not a JSON string) — should still parse."""
        from instagram_mcp.mqtt.parser import _parse_message

        result = _parse_message(
            "T1",
            "I1",
            {
                "item_id": "I1",
                "user_id": 7,
                "text": "raw dict",
                "item_type": "text",
                "timestamp": 100,
            },
        )
        assert result is not None
        assert isinstance(result, MessageEvent)
        assert result.text == "raw dict"

    def test_unsend_with_non_dict_value(self) -> None:
        """Unsend where parsed value is a list → user_id stays 0."""
        from instagram_mcp.mqtt.parser import _parse_unsend

        result = _parse_unsend("T1", "I1", json.dumps([1, 2, 3]))
        assert isinstance(result, UnsendEvent)
        assert result.user_id == 0

    def test_unsend_with_dict_value_object(self) -> None:
        """Unsend where value is already a dict (not str)."""
        from instagram_mcp.mqtt.parser import _parse_unsend

        result = _parse_unsend("T1", "I1", {"user_id": 42})
        assert isinstance(result, UnsendEvent)
        assert result.user_id == 42

    def test_unsend_with_value_error_in_user_id(self) -> None:
        """Unsend where user_id is non-numeric → falls back to 0."""
        from instagram_mcp.mqtt.parser import _parse_unsend

        result = _parse_unsend("T1", "I1", json.dumps({"user_id": "not_a_number"}))
        assert isinstance(result, UnsendEvent)
        assert result.user_id == 0

    def test_seen_with_non_dict_value(self) -> None:
        """Seen event where value is a list → still returns SeenEvent."""
        from instagram_mcp.mqtt.parser import _parse_seen

        result = _parse_seen("T1", "123", json.dumps([1, 2]))
        assert result is not None
        assert isinstance(result, SeenEvent)
        assert result.item_id == ""  # No dict to extract from
        assert result.timestamp == 0

    def test_seen_with_dict_value_object(self) -> None:
        """Seen where value is already a dict."""
        from instagram_mcp.mqtt.parser import _parse_seen

        result = _parse_seen("T1", "456", {"item_id": "X", "timestamp": 999})
        assert result is not None
        assert isinstance(result, SeenEvent)
        assert result.item_id == "X"
        assert result.timestamp == 999

    def test_reaction_remove_no_emoji(self) -> None:
        """Reaction remove op → emoji is None."""
        from instagram_mcp.mqtt.parser import _parse_reaction

        parts = ["", "direct_v2", "threads", "T1", "items", "I1", "reactions", "likes", "555"]
        result = _parse_reaction("T1", "I1", "remove", parts, "{}")
        assert result is not None
        assert isinstance(result, ReactionEvent)
        assert result.emoji is None

    def test_reaction_with_dict_value(self) -> None:
        """Reaction where value is already a dict."""
        from instagram_mcp.mqtt.parser import _parse_reaction

        parts = ["", "direct_v2", "threads", "T1", "items", "I1", "reactions", "emojis", "777"]
        result = _parse_reaction("T1", "I1", "add", parts, {"emoji": "😂"})
        assert result is not None
        assert result.emoji == "😂"

    def test_reaction_with_invalid_emoji_json(self) -> None:
        """Reaction with invalid JSON value → emoji is None."""
        from instagram_mcp.mqtt.parser import _parse_reaction

        parts = ["", "direct_v2", "threads", "T1", "items", "I1", "reactions", "emojis", "777"]
        result = _parse_reaction("T1", "I1", "add", parts, "not-json")
        assert result is not None
        assert result.emoji is None

    def test_activity_indicator_with_dict_value(self) -> None:
        """Activity indicator where value is already a dict."""
        from instagram_mcp.mqtt.parser import _parse_activity_indicator

        result = _parse_activity_indicator(
            "T1", {"sender_id": 11, "activity_status": 2, "ttl": 5000}
        )
        assert result is not None
        assert isinstance(result, TypingEvent)
        assert result.user_id == 11

    def test_pubsub_thread_id_from_path_and_fallback(self) -> None:
        """Pubsub extracts thread_id from path, falls back to value."""
        data = {
            "path": "/direct_v2/threads/T_FROM_PATH/something",
            "value": json.dumps(
                {
                    "sender_id": "100",
                    "activity_status": 1,
                    "ttl": 1000,
                    "thread_id": "T_FROM_VALUE",
                }
            ),
        }
        payload = zlib.compress(json.dumps(data).encode())
        events, _ = parse_payload("88", payload)
        assert len(events) == 1
        # path extraction wins over value
        assert events[0].thread_id == "T_FROM_PATH"

    def test_pubsub_no_path_uses_value_thread_id(self) -> None:
        """Pubsub with no path falls back to thread_id from value."""
        data = {
            "sender_id": "100",
            "activity_status": 0,
            "ttl": 0,
            "thread_id": "T_FALLBACK",
        }
        payload = zlib.compress(json.dumps(data).encode())
        events, _ = parse_payload("88", payload)
        assert len(events) == 1
        assert events[0].thread_id == "T_FALLBACK"

    def test_items_with_unknown_op(self) -> None:
        """Items path with op that's not add/remove/replace → no event."""
        data = [
            {
                "event": "patch",
                "data": [
                    {
                        "op": "test",
                        "path": "/direct_v2/threads/T1/items/I1",
                        "value": "{}",
                    }
                ],
                "seq_id": 0,
            }
        ]
        payload = zlib.compress(json.dumps(data).encode())
        events, _ = parse_payload("146", payload)
        # op=test doesn't match add/remove/replace → falls through to
        # An unknown op on an items path (not add/remove/replace) falls through the
        # items branch, then past participants and activity_indicator_id, to a
        # generic ThreadEvent.
        assert len(events) == 1
        assert isinstance(events[0], ThreadEvent)


class TestParseIrisSubResponse:
    def test_compressed_refusal(self) -> None:
        body = {"succeeded": False, "error_type": 1, "error_message": "snapshot too old"}
        assert parse_iris_sub_response(zlib.compress(json.dumps(body).encode())) == body

    def test_uncompressed_acceptance(self) -> None:
        assert parse_iris_sub_response(b'{"succeeded": true, "seq_id": 7}') == {
            "succeeded": True,
            "seq_id": 7,
        }

    def test_no_json_object(self) -> None:
        assert parse_iris_sub_response(b"\xff\xfe not json") is None
        assert parse_iris_sub_response(zlib.compress(b"[1, 2]")) is None

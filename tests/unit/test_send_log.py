"""The log of marked sends: keys hold for a day, and never longer."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from instagram_mcp.send_log import KEEP_S, LoggedSend, SendLog, SendMark, SentMessage

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

MARK = SendMark("key-1", "crm")
AT = datetime(2026, 11, 14, 17, 0, tzinfo=UTC)


@pytest.fixture
def log(tmp_path: Path) -> Iterator[SendLog]:
    opened = SendLog(tmp_path / "state" / "bridge.db")
    yield opened
    opened.close()


def test_a_send_is_found_by_key_token_and_message(log: SendLog) -> None:
    assert log.begin("t1", MARK, now=100.0) == LoggedSend("t1", MARK)
    assert log.by_key("key-1", now=100.0) == LoggedSend("t1", MARK)
    log.confirm("t1", SentMessage("m1", "42", AT), now=100.0)
    sent = LoggedSend("t1", MARK, SentMessage("m1", "42", AT, "t1"))
    assert log.by_key("key-1", now=100.0) == sent
    assert log.match("t1", now=100.0) == sent
    assert log.match(None, "m1", now=100.0) == sent
    assert log.match(None, None, now=100.0) is None


def test_a_key_is_free_again_after_a_day(log: SendLog) -> None:
    log.begin("t1", MARK, now=0.0)
    log.confirm("t1", SentMessage("m1"), now=10.0)
    assert log.by_key("key-1", now=KEEP_S) is not None  # a day from the confirmation
    assert log.by_key("key-1", now=10.0 + KEEP_S) is None
    log.begin("t2", MARK, now=10.0 + KEEP_S)
    assert log._read("SELECT token FROM sends") == [("t2",)]


def test_sends_without_a_key_stand_side_by_side(log: SendLog) -> None:
    for token in ("t1", "t2"):
        log.begin(token, SendMark(sent_by="crm"), now=1.0)
    assert log.match("t2", now=1.0) == LoggedSend("t2", SendMark(sent_by="crm"))

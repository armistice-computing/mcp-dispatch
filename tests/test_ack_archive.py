"""Ack and expiry archive instead of unlinking — and the archive stays light.

Delta's 4v1 audit (The More Beautiful Game §7, 2026-09-02): ack was
`f.unlink()` on the recipient's only copy, so the hivemind's history survived
by negligence. Eschaton's review (2026-09-06): the archive must not change
what dispatch is — a pager, not a mail client — so it is a safety net with
bounded reads, not a search engine.

These tests pin: ack clears the inbox and lands the message in the recipient's
month file (`_archive/{agent}/YYYY-MM.jsonl`); expiry does the same; legacy
per-message archive files fold into month files; months before the current one
gzip in place and still read; archive reads default to metadata, newest first,
twenty items, and honour thread / since / until / sender / query / limit; every
peek is byte-capped with a cursor; nothing in the archive is ever marked read
or re-delivered.
"""

from __future__ import annotations

import gzip
import json
import sys
import time
import uuid
from pathlib import Path

import pytest


@pytest.fixture
def isolated_dispatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    config_dir = tmp_path / "dispatch"
    monkeypatch.setenv("MCP_DISPATCH_DIR", str(config_dir))
    monkeypatch.setenv("MCP_DISPATCH_AGENT_ID", "alpha")
    monkeypatch.setenv("MCP_DISPATCH_NO_WATCH", "1")
    sys.modules.pop("server", None)
    repo_root = Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(repo_root))
    import server as srv  # noqa: E402

    yield srv

    sys.modules.pop("server", None)
    sys.path.remove(str(repo_root))


_SEQ = iter(range(1, 10_000))


def _deliver(
    srv,
    sender: str,
    body: str,
    *,
    thread_id: str | None = None,
    ttl: int | None = None,
    age_seconds: int = 0,
    timestamp: str | None = None,
) -> str:
    inbox = srv.DISPATCH_DIR / "alpha"
    inbox.mkdir(parents=True, exist_ok=True)
    # Several deliveries can land in one millisecond; keep ids and filenames unique.
    seq = next(_SEQ)
    ts = f"{int(time.time() * 1000)}{seq:04d}"
    msg_id = f"msg-{uuid.uuid4().hex[:8]}"
    sent = time.gmtime(time.time() - age_seconds)
    msg = {
        "id": msg_id,
        "from": sender,
        "to": "alpha",
        "timestamp": timestamp or time.strftime("%Y-%m-%dT%H:%M:%SZ", sent),
        "priority": "normal",
        "content": body,
        "payload": None,
        "thread_id": thread_id,
        "reply_to": None,
        "ttl": ttl,
        "must_read": False,
        "state": "pending",
    }
    (inbox / f"{ts}-{sender}.json").write_text(json.dumps(msg))
    return msg_id


def _month_lines(srv, month: str) -> list[dict]:
    path = srv._archive_dir("alpha") / f"{month}.jsonl"
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def test_ack_moves_message_into_its_month_file_and_out_of_inbox(isolated_dispatch) -> None:
    srv = isolated_dispatch
    msg_id = _deliver(srv, "beta", "hold this", thread_id="t-1")

    result = srv.ack_tool([msg_id])
    assert result["acked"] == 1
    assert result["not_found"] is None

    assert srv.peek_tool(include_read=True)["count"] == 0, "inbox is clear"
    archive = srv._archive_dir("alpha")
    assert list(archive.glob("*.json")) == [], "no per-message files"
    lines = _month_lines(srv, srv._current_month())
    assert len(lines) == 1
    stored = lines[0]
    assert stored["id"] == msg_id
    assert stored["state"] == "acked"
    assert stored["archived_reason"] == "ack"
    assert stored["archived_at"]
    assert stored["content"] == "hold this"


def test_archive_read_defaults_to_metadata_newest_first_and_filters_by_thread(isolated_dispatch) -> None:
    srv = isolated_dispatch
    a = _deliver(srv, "beta", "thread one", thread_id="t-1", timestamp="2026-09-06T10:00:00Z")
    b = _deliver(srv, "gamma", "thread two", thread_id="t-2", timestamp="2026-09-06T11:00:00Z")
    _deliver(srv, "delta", "still in inbox", thread_id="t-1")
    srv.ack_tool([a, b])

    archived = srv.peek_tool(archived=True)
    assert archived["archived"] is True
    assert archived["mode"] == "metadata", "archive reads are metadata unless asked"
    assert archived["limit"] == srv.ARCHIVE_DEFAULT_LIMIT
    assert archived["truncated"] is False
    assert [m["id"] for m in archived["messages"]] == [b, a], "newest first"
    assert all("content" not in m for m in archived["messages"])

    full = srv.peek_tool(archived=True, thread_id="t-1", mode="full")
    assert [m["id"] for m in full["messages"]] == [a]
    assert full["messages"][0]["content"] == "thread one"
    assert "_file" not in full["messages"][0]

    # The live inbox is untouched by archive reads: the un-acked message is
    # still there (ack's piggyback delivery already marked it read, which is
    # existing behaviour, so ask for read messages too).
    live = srv.peek_tool(include_read=True, mode="metadata")
    assert live["count"] == 1
    assert live["messages"][0]["from"] == "delta"
    assert live["messages"][0]["state"] in ("pending", "read")


def test_expired_messages_are_archived_not_destroyed(isolated_dispatch) -> None:
    srv = isolated_dispatch
    expired = _deliver(srv, "beta", "old news", ttl=60, age_seconds=600)
    fresh = _deliver(srv, "beta", "fresh", ttl=60)

    live = srv.peek_tool(include_read=True)
    assert [m["id"] for m in live["messages"]] == [fresh]

    archived = srv.peek_tool(archived=True, mode="full")
    assert [m["id"] for m in archived["messages"]] == [expired]
    assert archived["messages"][0]["state"] == "expired"
    assert archived["messages"][0]["archived_reason"] == "expired"


def test_archive_filters_since_until_sender_query_and_limit(isolated_dispatch) -> None:
    srv = isolated_dispatch
    ids = {}
    for hour, sender, body in [
        (8, "beta", "deploy finished on main"),
        (9, "gamma", "reviewing the lock file"),
        (10, "beta", "the Chronicle landed"),
        (11, "delta", "punchlist groups 1-3 shipped"),
    ]:
        ids[hour] = _deliver(srv, sender, body, timestamp=f"2026-09-06T{hour:02d}:00:00Z")
    srv.ack_tool(list(ids.values()))

    by_sender = srv.peek_tool(archived=True, sender="beta")
    assert [m["id"] for m in by_sender["messages"]] == [ids[10], ids[8]]

    window = srv.peek_tool(archived=True, since="2026-09-06T09:00:00Z", until="2026-09-06T10:00:00Z")
    assert [m["id"] for m in window["messages"]] == [ids[10], ids[9]]

    regex = srv.peek_tool(archived=True, query="chronicle|punchlist")
    assert [m["id"] for m in regex["messages"]] == [ids[11], ids[10]]

    literal = srv.peek_tool(archived=True, query="groups 1-3")
    assert [m["id"] for m in literal["messages"]] == [ids[11]]

    # An unbalanced regex falls back to a literal search instead of erroring.
    broken = srv.peek_tool(archived=True, query="lock (file")
    assert broken["count"] == 0

    limited = srv.peek_tool(archived=True, limit=2)
    assert [m["id"] for m in limited["messages"]] == [ids[11], ids[10]]
    assert limited["limit"] == 2

    capped = srv.peek_tool(archived=True, limit=10_000)
    assert capped["limit"] == srv.ARCHIVE_MAX_LIMIT

    with pytest.raises(ValueError):
        srv.peek_tool(archived=True, limit=0)


def test_legacy_per_message_archive_files_fold_into_month_files(isolated_dispatch) -> None:
    srv = isolated_dispatch
    archive = srv._archive_dir("alpha")
    archive.mkdir(parents=True)
    legacy = {
        "id": "msg-legacy1",
        "from": "gamma",
        "to": "alpha",
        "timestamp": "2026-08-24T17:06:39Z",
        "priority": "normal",
        "content": "guide format spec",
        "payload": None,
        "thread_id": "gardend-guides-format",
        "reply_to": None,
        "ttl": None,
        "must_read": False,
        "state": "acked",
        "archived_at": "2026-09-06T00:30:00Z",
        "archived_reason": "ack",
        "_file": "/should/be/dropped",
    }
    (archive / "1756055199000-gamma.json").write_text(json.dumps(legacy))

    read = srv.peek_tool(archived=True, mode="full")
    assert [m["id"] for m in read["messages"]] == ["msg-legacy1"]
    assert "_file" not in read["messages"][0]
    assert list(archive.glob("*.json")) == [], "legacy file folded away"
    # August is before the current month, so it was compressed on the same pass.
    assert (archive / "2026-08.jsonl.gz").is_file()
    assert not (archive / "2026-08.jsonl").exists()
    with gzip.open(archive / "2026-08.jsonl.gz", "rt") as fh:
        assert json.loads(fh.readline())["id"] == "msg-legacy1"

    # Idempotent: a second read changes nothing and finds the same message.
    again = srv.peek_tool(archived=True, mode="full")
    assert [m["id"] for m in again["messages"]] == ["msg-legacy1"]


def test_old_months_gzip_in_place_and_late_arrivals_merge(isolated_dispatch) -> None:
    srv = isolated_dispatch
    first = _deliver(srv, "beta", "july one", timestamp="2026-07-01T00:00:00Z")
    srv.ack_tool([first])
    srv.peek_tool(archived=True)  # compresses 2026-07
    archive = srv._archive_dir("alpha")
    assert (archive / "2026-07.jsonl.gz").is_file()

    # A late ack of another July message lands in a plain file beside the gz…
    second = _deliver(srv, "beta", "july two", timestamp="2026-07-15T00:00:00Z")
    srv.ack_tool([second])
    assert (archive / "2026-07.jsonl").is_file()
    # …and the next read merges them into one compressed month.
    read = srv.peek_tool(archived=True, sender="beta")
    assert [m["id"] for m in read["messages"]] == [second, first]
    assert not (archive / "2026-07.jsonl").exists()
    with gzip.open(archive / "2026-07.jsonl.gz", "rt") as fh:
        assert len([line for line in fh if line.strip()]) == 2

    # The current month is never compressed.
    now_id = _deliver(srv, "beta", "now")
    srv.ack_tool([now_id])
    srv.peek_tool(archived=True)
    assert (archive / f"{srv._current_month()}.jsonl").is_file()


def test_time_filters_open_only_the_months_in_range(isolated_dispatch, monkeypatch) -> None:
    srv = isolated_dispatch
    ids = []
    for stamp in ("2026-06-01T00:00:00Z", "2026-07-01T00:00:00Z", "2026-08-01T00:00:00Z"):
        ids.append(_deliver(srv, "beta", stamp, timestamp=stamp))
    srv.ack_tool(ids)
    srv.peek_tool(archived=True)  # roll + compress

    opened: list[str] = []
    real = srv._read_month_file

    def spy(path):
        opened.append(path.name)
        return real(path)

    monkeypatch.setattr(srv, "_read_month_file", spy)
    read = srv.peek_tool(archived=True, since="2026-07-01T00:00:00Z", until="2026-07-31T00:00:00Z")
    assert [m["id"] for m in read["messages"]] == [ids[1]]
    assert opened == ["2026-07.jsonl.gz"], f"opened {opened}"


def test_every_peek_is_byte_capped_with_a_cursor(isolated_dispatch, monkeypatch) -> None:
    srv = isolated_dispatch
    monkeypatch.setattr(srv, "MAX_PEEK_BYTES", 1200)
    ids = []
    for hour in range(6):
        ids.append(_deliver(srv, "beta", "x" * 400, timestamp=f"2026-09-06T{hour:02d}:00:00Z"))

    # Inbox, full mode: chronological; the cut-off messages stay PENDING so
    # nothing is consumed that was not delivered.
    first = srv.peek_tool(include_read=True)
    assert first["truncated"] is True
    assert 1 <= first["count"] < 6
    # The cursor is the last delivered timestamp, stepped forward by one
    # second when the cap fit only a single message (progress guarantee).
    edge = first["messages"][-1]["timestamp"]
    assert first["next_since"] == (edge if first["count"] > 1 else srv._shift_timestamp(edge, 1))
    delivered = {m["id"] for m in first["messages"]}
    # Read states straight from the inbox files (a peek would be capped too).
    states = {}
    for f in (srv.DISPATCH_DIR / "alpha").glob("*.json"):
        msg = json.loads(f.read_text())
        states[msg["id"]] = msg.get("state", "pending")
    assert all(states[i] == "read" for i in delivered)
    assert all(states[i] == "pending" for i in ids if i not in delivered)

    # Archive, full mode: newest first; continue with until=<next_until>.
    srv.ack_tool(ids)
    page = srv.peek_tool(archived=True, mode="full", limit=50)
    assert page["truncated"] is True
    assert page["messages"][0]["id"] == ids[-1]
    edge = page["messages"][-1]["timestamp"]
    assert page["next_until"] == (edge if page["count"] > 1 else srv._shift_timestamp(edge, -1))
    seen = [m["id"] for m in page["messages"]]
    while page["truncated"]:
        page = srv.peek_tool(archived=True, mode="full", limit=50, until=page["next_until"])
        seen.extend(m["id"] for m in page["messages"] if m["id"] not in seen)
    assert set(seen) == set(ids), "paging by until reaches every message"

    # A single oversized message is still returned rather than an empty page.
    monkeypatch.setattr(srv, "MAX_PEEK_BYTES", 10)
    one = srv.peek_tool(archived=True, mode="full")
    assert one["count"] == 1 and one["truncated"] is True


def test_archive_reads_never_mark_read_or_redeliver(isolated_dispatch) -> None:
    srv = isolated_dispatch
    msg_id = _deliver(srv, "beta", "once")
    srv.ack_tool([msg_id])
    for _ in range(3):
        read = srv.peek_tool(archived=True, mode="full")
        assert read["messages"][0]["state"] == "acked"
        assert "read_at" not in read["messages"][0]
    assert srv.peek_tool(include_read=True)["count"] == 0
    assert srv.dispatch_tool(message="ping", target="beta")["unread_count"] == 0

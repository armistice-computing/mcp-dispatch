"""Ack and expiry archive instead of unlinking.

Delta's 4v1 audit (The More Beautiful Game §7, 2026-09-02): ack was
`f.unlink()` on the recipient's only copy, so the hivemind's history survived
by negligence. These tests pin the replacement: ack clears the inbox and lands
the message in `{dispatch_dir}/_archive/{agent}/`; expiry does the same; the
archive is readable through `peek(archived=True)` and never marked read or
re-delivered.
"""

from __future__ import annotations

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


def _deliver(srv, sender: str, body: str, *, thread_id: str | None = None, ttl: int | None = None, age_seconds: int = 0) -> str:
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
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", sent),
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


def test_ack_moves_message_to_archive_and_out_of_inbox(isolated_dispatch) -> None:
    srv = isolated_dispatch
    msg_id = _deliver(srv, "beta", "hold this", thread_id="t-1")

    result = srv.ack_tool([msg_id])
    assert result["acked"] == 1
    assert result["not_found"] is None

    assert srv.peek_tool(include_read=True)["count"] == 0, "inbox is clear"
    archive = srv._archive_dir("alpha")
    files = list(archive.glob("*.json"))
    assert len(files) == 1
    stored = json.loads(files[0].read_text())
    assert stored["id"] == msg_id
    assert stored["state"] == "acked"
    assert stored["archived_reason"] == "ack"
    assert stored["archived_at"]
    assert stored["content"] == "hold this"


def test_peek_archived_reads_archive_only_and_filters_by_thread(isolated_dispatch) -> None:
    srv = isolated_dispatch
    a = _deliver(srv, "beta", "thread one", thread_id="t-1")
    b = _deliver(srv, "gamma", "thread two", thread_id="t-2")
    _deliver(srv, "delta", "still in inbox", thread_id="t-1")
    srv.ack_tool([a, b])

    archived = srv.peek_tool(archived=True)
    assert archived["archived"] is True
    assert {m["id"] for m in archived["messages"]} == {a, b}
    assert all("_file" not in m for m in archived["messages"])

    only_t1 = srv.peek_tool(archived=True, thread_id="t-1")
    assert [m["id"] for m in only_t1["messages"]] == [a]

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

    archived = srv.peek_tool(archived=True)
    assert [m["id"] for m in archived["messages"]] == [expired]
    assert archived["messages"][0]["state"] == "expired"
    assert archived["messages"][0]["archived_reason"] == "expired"


def test_peek_archived_metadata_mode_works_and_is_empty_without_archive(isolated_dispatch) -> None:
    srv = isolated_dispatch
    assert srv.peek_tool(archived=True)["count"] == 0
    msg_id = _deliver(srv, "beta", "x" * 300)
    srv.ack_tool([msg_id])
    meta = srv.peek_tool(archived=True, mode="metadata")
    assert meta["count"] == 1
    assert meta["messages"][0]["state"] == "acked"
    assert len(meta["messages"][0]["preview_120"]) == 120

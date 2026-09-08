"""Agent-id claims survive Claude Code's daemon forks.

Backgrounding or parking a session makes the claude daemon fork it: the job,
a duplicate, and a nameless spare all inherit SOPHIA_AGENT_ID and start their
own dispatch server. Before 2026-09-07 each silently took the name over and a
departing copy unlinked the live holder's presence file.

These tests pin: a presence file carries the session id; a server whose
session is anonymous (no record, a spare, or a derived name) refuses to take
a name from a live holder; a named session takes over from a parked holder;
release only unlinks a presence file that is ours.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest


def _load(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, session_id: str):
    config_dir = tmp_path / "dispatch"
    sessions = tmp_path / "sessions"
    sessions.mkdir(exist_ok=True)
    monkeypatch.setenv("MCP_DISPATCH_DIR", str(config_dir))
    monkeypatch.setenv("MCP_DISPATCH_AGENT_ID", "beta")
    monkeypatch.setenv("MCP_DISPATCH_NO_WATCH", "1")
    monkeypatch.setenv("MCP_DISPATCH_CLAUDE_SESSIONS", str(sessions))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", session_id)
    sys.modules.pop("server", None)
    repo_root = Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(repo_root))
    try:
        import server as srv  # noqa: E402
    finally:
        sys.path.remove(str(repo_root))
    return srv, sessions


def _session_file(sessions: Path, pid: int, session_id: str, **extra) -> None:
    meta = {"pid": pid, "sessionId": session_id, "kind": "interactive", "name": "Beta", "nameSource": "user"}
    meta.update(extra)
    (sessions / f"{pid}.json").write_text(json.dumps(meta))


def _plant_holder(tmp_path: Path, session_id: str, pid: int) -> Path:
    presence = tmp_path / "dispatch" / ".presence"
    presence.mkdir(parents=True, exist_ok=True)
    pf = presence / "beta.json"
    pf.write_text(json.dumps({"agent_id": "beta", "pid": pid, "session_id": session_id, "started": "x"}))
    return pf


def test_presence_records_session_id(tmp_path, monkeypatch):
    srv, _ = _load(tmp_path, monkeypatch, session_id="sess-a")
    data = json.loads((srv.DISPATCH_DIR / ".presence" / "beta.json").read_text())
    assert data["pid"] == os.getpid()
    assert data["session_id"] == "sess-a"
    sys.modules.pop("server", None)


def test_anonymous_session_refuses_live_holder(tmp_path, monkeypatch):
    _plant_holder(tmp_path, "sess-holder", os.getppid())  # a live pid that is not us
    monkeypatch.setattr("time.sleep", lambda *_: None)
    with pytest.raises(RuntimeError, match="refusing to claim 'beta'"):
        _load(tmp_path, monkeypatch, session_id="sess-spare")  # no session record at all
    sys.modules.pop("server", None)


def test_spare_session_refuses_live_holder(tmp_path, monkeypatch):
    _plant_holder(tmp_path, "sess-holder", os.getppid())
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    _session_file(sessions, 4242, "sess-spare", spare=True, name="", nameSource="derived")
    with pytest.raises(RuntimeError, match="daemon spare"):
        _load(tmp_path, monkeypatch, session_id="sess-spare")
    sys.modules.pop("server", None)


def test_named_session_takes_over_parked_holder(tmp_path, monkeypatch, capsys):
    pf = _plant_holder(tmp_path, "sess-parked", os.getppid())
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    _session_file(sessions, 1111, "sess-parked", parkedJobId="job1")
    _session_file(sessions, 2222, "sess-job", kind="bg", name="Beta (4)", nameSource="peer")
    srv, _ = _load(tmp_path, monkeypatch, session_id="sess-job")
    data = json.loads(pf.read_text())
    assert data["session_id"] == "sess-job"
    assert "taking over" in capsys.readouterr().err
    sys.modules.pop("server", None)


def test_same_session_restart_takes_over_silently(tmp_path, monkeypatch):
    pf = _plant_holder(tmp_path, "sess-a", os.getpid())
    srv, _ = _load(tmp_path, monkeypatch, session_id="sess-a")
    assert json.loads(pf.read_text())["pid"] == os.getpid()
    sys.modules.pop("server", None)


def test_release_only_unlinks_own_presence(tmp_path, monkeypatch):
    srv, _ = _load(tmp_path, monkeypatch, session_id="sess-a")
    pf = srv.DISPATCH_DIR / ".presence" / "beta.json"
    pf.write_text(json.dumps({"agent_id": "beta", "pid": os.getpid() + 100000, "session_id": "other"}))
    srv._release_id("beta")
    assert pf.exists(), "a departing copy must not unlink the live holder's presence"
    pf.write_text(json.dumps({"agent_id": "beta", "pid": os.getpid(), "session_id": "sess-a"}))
    srv._release_id("beta")
    assert not pf.exists()
    sys.modules.pop("server", None)

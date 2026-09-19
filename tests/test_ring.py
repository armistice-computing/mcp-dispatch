"""ring(): dispatch writes one signed line into the Ear; the Ear delivers it."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

EAR_SRC = Path("~/.sophia/ear/ear.py").expanduser()


def _load(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MCP_DISPATCH_DIR", str(tmp_path / "dispatch"))
    monkeypatch.setenv("MCP_DISPATCH_AGENT_ID", "gamma")
    monkeypatch.setenv("MCP_DISPATCH_NO_WATCH", "1")
    monkeypatch.setenv("MCP_DISPATCH_CLAUDE_SESSIONS", str(tmp_path / "sessions"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-gamma")
    # a private Ear for the test: the real module, an isolated root
    ear_home = tmp_path / "ear-home"
    ear_home.mkdir()
    (ear_home / "ear.py").write_text(EAR_SRC.read_text())
    monkeypatch.setenv("EAR_HOME", str(ear_home))
    monkeypatch.setenv("EAR_ROOT", str(tmp_path / "ear"))
    monkeypatch.setenv("EAR_ESCALATION_DIR", str(tmp_path / "escalation"))
    sys.modules.pop("server", None)
    repo_root = Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(repo_root))
    try:
        import server as srv  # noqa: E402
    finally:
        sys.path.remove(str(repo_root))
    return srv


@pytest.mark.skipif(not EAR_SRC.exists(), reason="the Ear is not installed on this machine")
def test_ring_writes_a_signed_line_for_the_target(tmp_path, monkeypatch):
    srv = _load(tmp_path, monkeypatch)
    out = srv.ring_tool("epsilon", "review waiting on thread x", "knock", ref="msg-1")
    assert out["rung"] is True and out["to"] == "epsilon" and out["from"] == "gamma"
    ring_file = tmp_path / "ear" / "rings" / "epsilon.ring"
    lines = [json.loads(l) for l in ring_file.read_text().splitlines()]
    assert len(lines) == 1
    line = lines[0]
    assert line["id"] == out["id"] and line["ref"] == "msg-1" and line["priority"] == "knock"
    ear = srv._ear_module()
    assert ear.verify(line)


@pytest.mark.skipif(not EAR_SRC.exists(), reason="the Ear is not installed on this machine")
def test_ring_refuses_broadcast_self_and_whisper(tmp_path, monkeypatch):
    srv = _load(tmp_path, monkeypatch)
    with pytest.raises(ValueError):
        srv.ring_tool("all", "x")
    with pytest.raises(ValueError):
        srv.ring_tool("gamma", "x")
    with pytest.raises(ValueError):
        srv.ring_tool("beta", "x", "whisper")
    assert not (tmp_path / "ear" / "rings").exists() or not list((tmp_path / "ear" / "rings").iterdir())

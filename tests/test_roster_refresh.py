"""A long-lived server reaches agents added to the roster after it started.

Before 2026-10-16 the roster was read once at startup, so a session begun
before Zeta and Eta joined got "Unknown agent" for them until it restarted.
These tests pin: an unknown target re-reads the config once and then
succeeds; a broadcast reaches the new agent; a name still missing is still
refused; an emptied config never wipes the roster.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest


def _write_config(path: Path, agents: list[str], dispatch_dir: Path) -> None:
    names = ", ".join(f'"{a}"' for a in agents)
    path.write_text(f'agents = [{names}]\ndispatch_dir = "{dispatch_dir}"\n')


def _load(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    dispatch_dir = tmp_path / "dispatch"
    config = tmp_path / "config.toml"
    _write_config(config, ["alpha", "beta"], dispatch_dir)
    monkeypatch.setenv("MCP_DISPATCH_CONFIG", str(config))
    monkeypatch.delenv("MCP_DISPATCH_DIR", raising=False)
    monkeypatch.delenv("DISPATCH_DIR", raising=False)
    monkeypatch.setenv("MCP_DISPATCH_AGENT_ID", "beta")
    monkeypatch.setenv("MCP_DISPATCH_NO_WATCH", "1")
    monkeypatch.setenv("MCP_DISPATCH_CLAUDE_SESSIONS", str(tmp_path / "sessions"))
    sys.modules.pop("server", None)
    repo_root = Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(repo_root))
    try:
        import server as srv  # noqa: E402
    finally:
        sys.path.remove(str(repo_root))
    return srv, config, dispatch_dir


def test_unknown_target_rereads_the_roster(tmp_path, monkeypatch):
    srv, config, dispatch_dir = _load(tmp_path, monkeypatch)
    assert srv.AGENT_IDS == ["alpha", "beta"]
    _write_config(config, ["alpha", "beta", "zeta"], dispatch_dir)

    srv._send("beta", "zeta", "hello zeta")

    assert srv.AGENT_IDS == ["alpha", "beta", "zeta"]
    assert len(list((dispatch_dir / "zeta").glob("*.json"))) == 1


def test_broadcast_reaches_an_agent_added_later(tmp_path, monkeypatch):
    srv, config, dispatch_dir = _load(tmp_path, monkeypatch)
    _write_config(config, ["alpha", "beta", "eta"], dispatch_dir)

    srv._send("beta", "all", "hello house")

    assert len(list((dispatch_dir / "eta").glob("*.json"))) == 1
    assert not list((dispatch_dir / "beta").glob("*.json")), "no echo to the sender"


def test_a_name_still_missing_is_refused(tmp_path, monkeypatch):
    srv, _config, _dispatch_dir = _load(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="Unknown agent 'omega'"):
        srv._send("beta", "omega", "nobody home")


def test_an_emptied_config_never_wipes_the_roster(tmp_path, monkeypatch):
    srv, config, _dispatch_dir = _load(tmp_path, monkeypatch)
    config.write_text("agents = []\n")
    assert srv._refresh_roster() is False
    assert srv.AGENT_IDS == ["alpha", "beta"]

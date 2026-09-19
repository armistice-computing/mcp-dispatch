"""The Ear on dispatch: dispatch(ring=) sends and rings in one act; ring(message_id)
rings again about existing mail; alarm() is Eschaton's own channel."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest


def _load(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent: str = "gamma"):
    monkeypatch.setenv("MCP_DISPATCH_DIR", str(tmp_path / "dispatch"))
    monkeypatch.setenv("MCP_DISPATCH_AGENT_ID", agent)
    monkeypatch.setenv("MCP_DISPATCH_NO_WATCH", "1")
    monkeypatch.setenv("MCP_DISPATCH_CLAUDE_SESSIONS", str(tmp_path / "sessions"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", f"sess-{agent}")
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


def _rings(tmp_path: Path, agent: str) -> list[dict]:
    path = tmp_path / "ear" / "rings" / f"{agent}.ring"
    if not path.exists():
        return []
    return [json.loads(l) for l in path.read_text().splitlines()]


def test_dispatch_with_ring_sends_the_mail_and_rings_about_it(tmp_path, monkeypatch):
    srv = _load(tmp_path, monkeypatch)
    long = "Review waiting on thread x: " + "the details go on for a while " * 10
    out = srv.dispatch_tool(long, target="epsilon", ring="knock")
    assert out["sent"] and out["rings"][0]["to"] == "epsilon"
    lines = _rings(tmp_path, "epsilon")
    assert len(lines) == 1
    line = lines[0]
    assert line["ref"] == out["id"] and line["priority"] == "knock" and line["from"] == "gamma"
    assert line["body"].startswith("Review waiting on thread x:") and line["body"].endswith("…")
    assert len(line["body"]) <= srv._ear_module().PREVIEW_CHARS + 1
    assert srv._ear_module().verify(line)


def test_dispatch_to_all_with_ring_rings_every_other_agent(tmp_path, monkeypatch):
    srv = _load(tmp_path, monkeypatch)
    for a in ("alpha", "beta", "epsilon"):
        (srv.DISPATCH_DIR / a).mkdir(parents=True, exist_ok=True)
    out = srv.dispatch_tool("house notice", target="all", ring="knock")
    rung = sorted(r["to"] for r in out["rings"])
    assert "gamma" not in rung and set(rung) >= {"alpha", "beta", "epsilon"}


def test_ring_again_about_existing_mail_only_yours_only_unread(tmp_path, monkeypatch):
    srv = _load(tmp_path, monkeypatch)
    sent = srv.dispatch_tool("please look", target="epsilon")
    out = srv.ring_tool(sent["id"], "wake")
    assert out["rings"][0]["to"] == "epsilon" and out["rings"][0]["priority"] == "wake"
    assert _rings(tmp_path, "epsilon")[0]["ref"] == sent["id"]
    with pytest.raises(ValueError):
        srv.ring_tool("msg-does-not-exist")
    with pytest.raises(ValueError):
        srv.dispatch_tool("x", target="beta", ring="alarm")
    # mail somebody else sent is not yours to ring about
    (srv.DISPATCH_DIR / "gamma").mkdir(parents=True, exist_ok=True)
    (srv.DISPATCH_DIR / "gamma" / "1-beta.json").write_text(json.dumps(
        {"id": "msg-from-beta", "from": "beta", "to": "gamma", "content": "hi", "timestamp": "2026-09-19T00:00:00Z", "state": "pending"}))
    with pytest.raises(ValueError):
        srv.ring_tool("msg-from-beta")


def test_alarm_is_its_own_channel_with_its_own_message(tmp_path, monkeypatch):
    srv = _load(tmp_path, monkeypatch)
    out = srv.alarm_tool("Cell is down; need you to relaunch Garden.", ref="msg-1")
    assert out["alarmed"] and out["to"] == "eschaton"
    files = list((tmp_path / "escalation").glob("*.json"))
    assert len(files) == 1
    rec = json.loads(files[0].read_text())
    assert rec["kind"] == "alarm" and rec["body"].startswith("Cell is down") and rec["ref"] == "msg-1"
    ear = srv._ear_module()
    assert ear.verify({k: v for k, v in rec.items() if k != "kind"})
    assert _rings(tmp_path, "eschaton") == [], "an alarm is not a ring"



def test_listen_returns_when_a_ring_lands(tmp_path, monkeypatch):
    import asyncio, threading, time
    srv = _load(tmp_path, monkeypatch)
    ear = srv._ear_module()
    threading.Timer(1.0, lambda: ear.ring("gamma", "beta", "hello", "knock", ref="msg-5")).start()
    t0 = time.time()
    out = asyncio.run(srv.listen_tool(timeout_s=20))
    assert out["reason"] == "ring" and out["rings"][0]["ref"] == "msg-5" and out["rings"][0]["verified"]
    assert 0.5 < time.time() - t0 < 5


def test_listen_times_out_quietly(tmp_path, monkeypatch):
    import asyncio
    srv = _load(tmp_path, monkeypatch)
    out = asyncio.run(srv.listen_tool(timeout_s=1))
    assert out["reason"] == "timeout" and out["rings"] == [] and out["typed"] == []


def test_ask_returns_the_notification_answer_or_the_default(tmp_path, monkeypatch):
    import asyncio, threading, time
    srv = _load(tmp_path, monkeypatch)
    ear = srv._ear_module()
    # answered: the escalation daemon (here: a timer) writes the answer file
    def answer_soon():
        time.sleep(1.0)
        rec = json.loads(sorted((tmp_path / "escalation").glob("*.json"))[0].read_text())
        ear.write_answer(rec["id"], "no", "notification")
    threading.Thread(target=answer_soon).start()
    out = asyncio.run(srv.ask_tool("Ship it?", "yes", minutes=5))
    assert out["answered"] and out["answer"] == "no" and out["source"] == "notification" and not out["default_applied"]
    # default: a one-second deadline
    real_ask = ear.ask
    def short_ask(frm, q, d, m, ref=None, channel=None):
        rec = real_ask(frm, q, d, m, ref, channel=channel); rec["deadline"] = time.time() + 1.0; return rec
    monkeypatch.setattr(ear, "ask", short_ask)
    out = asyncio.run(srv.ask_tool("Merge now?", "wait", minutes=5))
    assert out["default_applied"] and out["answer"] == "wait" and out["source"] == "default"

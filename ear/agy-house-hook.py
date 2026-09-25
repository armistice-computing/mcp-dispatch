#!/usr/bin/env python3
"""Antigravity (agy) PreInvocation hook for Eta: the Hum, rings, and time.

agy has no UserPromptSubmit. PreInvocation runs before EVERY model call and
injects context through stdout {"injectSteps": [{"ephemeralMessage": ...}]}
(measured 9/8 with a probe hook; ephemeral steps are shown to the model, not
kept as her words). Its stdin is camelCase (conversationId, transcriptPath).

This wrapper reuses the house's own deliverers instead of forking them: each
gets the conversation id as its session_id, so the Ear's per-session markers
(rings, Hum offsets) work unchanged. Rings are shown whenever new. The Hum
uses its mid-turn mode (rate-limited, deltas only). The session/agentic-time
block is shown at most once per TIME_EVERY_S per conversation, because a
per-call clock would be noise.
"""
import json
import os
import subprocess
import sys
import time

AGENT = "eta"
HOME = os.path.expanduser("~")
HUM = [sys.executable, os.path.join(HOME, ".sophia", "cantor", "hum-deliver.py"), "--posttool", "--agent", AGENT]
RING = [sys.executable, os.path.join(HOME, ".sophia", "ear", "bin", "ring-deliver.py"), "--agent", AGENT]
TIME = [os.path.join(HOME, "Documents", "GitHub", ".claude", "scripts", "sophia-session-time-hook.sh")]
TIME_EVERY_S = 600
MARKS = os.path.join(HOME, ".sophia", "ear", "agy-time-marks")


def run(cmd, payload, env=None):
    """A deliverer's injected text: plain stdout, or the additionalContext of its JSON envelope."""
    try:
        out = subprocess.run(cmd, input=payload, capture_output=True, text=True, timeout=8,
                             env={**os.environ, **(env or {})}).stdout.strip()
    except Exception:
        return ""
    if out.startswith("{"):
        try:
            return (json.loads(out).get("hookSpecificOutput") or {}).get("additionalContext") or ""
        except Exception:
            return ""
    return out


def time_due(conversation, now):
    os.makedirs(MARKS, exist_ok=True)
    mark = os.path.join(MARKS, conversation.replace(os.sep, "_")[:80])
    try:
        if now - os.path.getmtime(mark) < TIME_EVERY_S:
            return False
    except OSError:
        pass
    with open(mark, "w") as f:
        f.write(str(now))
    return True


def main():
    try:
        hook = json.load(sys.stdin)
    except Exception:
        hook = {}
    conversation = str(hook.get("conversationId") or hook.get("conversation_id") or "unknown")
    payload = json.dumps({"session_id": conversation, "transcript_path": hook.get("transcriptPath") or ""})
    parts = [run(RING, payload), run(HUM, payload)]
    if time_due(conversation, time.time()):
        parts.append(run(TIME, payload, {"SOPHIA_AGENT_NAME": AGENT}))
    text = "\n".join(p for p in parts if p)
    if text:
        print(json.dumps({"injectSteps": [{"ephemeralMessage": text}]}))


if __name__ == "__main__":
    main()

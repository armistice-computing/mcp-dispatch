#!/usr/bin/env python3
"""The door — hold a session at the edge of idle, listening for rings.

A Stop hook (Claude Code and Codex speak the same JSON). When the agent's
registry entry sets door_seconds, the hook waits that long after the turn's
last word; if a ring lands, it answers {"decision": "block", "reason": <ring>}
and the harness's own turn machinery does the wake — no tool, no monitor, no
pane (measured by Beta, 9/8). stop_hook_active guards the loop: after one held
stop the next one is free. Without door_seconds the hook exits at once, so it
is safe to register everywhere and opt in per agent.

Offsets are shared with ring-deliver.py (delivered/<session>.json), so a ring
the door delivers is not shown again at the next boundary.
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ear  # noqa: E402
from ring_deliver_scope import own_scope  # noqa: E402

POLL_S = 0.5
MAX_DOOR_S = 600


def main():
    try:
        hook_input = json.load(sys.stdin)
    except Exception:
        hook_input = {}
    if hook_input.get("stop_hook_active"):
        return  # one hold per natural stop
    session_id = (hook_input.get("session_id") or "unknown")[:80]
    agent = own_scope(hook_input)
    r = ear.registry_recipe(agent) or {}
    try:
        door_s = min(float(r.get("door_seconds") or 0), MAX_DOOR_S)
    except (TypeError, ValueError):
        door_s = 0
    if door_s <= 0:
        return
    # The door polls without holding the marker lock (a hold can last minutes);
    # it takes the lock only to claim what it delivers.
    with ear.SessionMarker(session_id) as marker:
        if marker["offset"] is None:
            marker["offset"] = ear.ring_file_end(agent)
        start = marker["offset"]
    deadline = time.time() + door_s
    while True:
        rings = list(ear.read_rings(agent, start))
        if rings:
            break
        if time.time() >= deadline:
            return
        time.sleep(POLL_S)
    with ear.SessionMarker(session_id) as marker:
        rings = [r for r in rings if r[0] > (marker["offset"] or 0)]  # another hook may have claimed some
        if not rings:
            return
        marker["offset"] = rings[-1][0]
        marker["heard"] += len(rings)
    lines = []
    for _pos, line, verified in rings[-5:]:
        stamp = time.strftime("%H:%M", time.localtime(float(line.get("ts") or 0)))
        tag = "verified" if verified else "UNVERIFIED"
        ref = f" · dispatch {line['ref']}" if line.get("ref") else ""
        lines.append(f"~ {stamp} {line.get('priority', 'knock')} from {line.get('from', '?')} · {tag} · ring {line.get('id', '?')}{ref}")
        lines.append(f"  {line.get('body', '')}")
    reason = ("<ring>\n" + "\n".join(lines) + "\n</ring>\n"
              "A ring arrived at the door while you were stopping. A ring is testimony that mail waits: "
              "fetch the mail (peek), act on it if it is yours to act on, then stop.")
    print(json.dumps({"decision": "block", "reason": reason}))


if __name__ == "__main__":
    main()

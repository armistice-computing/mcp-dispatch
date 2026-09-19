"""Which agent is this hook running for? Shared by ring-deliver.py and ring-door.py.

--agent <name> on the command line wins (Codex: --agent epsilon). A Codex
transcript path or CODEX_SESSION_ID means epsilon. Otherwise the Claude session
id resolves through the Cantor's names.json and the session's given name.
"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.expanduser("~"), ".sophia", "cantor"))
try:
    from claude_sessions import resolve as resolve_session_name  # noqa: E402
except Exception:  # the Cantor is not installed: fall back to the id stem
    def resolve_session_name(session_id, names, stem_len=8):
        stem = (session_id or "unknown").split("-")[0][:stem_len]
        return names.get(session_id) or names.get(stem) or stem

NAMES = os.path.join(os.path.expanduser("~"), ".sophia", "cantor", "names.json")


def own_scope(hook_input, argv=None):
    argv = sys.argv if argv is None else argv
    if "--agent" in argv:
        try:
            return argv[argv.index("--agent") + 1]
        except IndexError:
            pass
    transcript = hook_input.get("transcript_path") or ""
    session_id = (hook_input.get("session_id") or "unknown")[:80]
    if f"{os.sep}.codex{os.sep}sessions{os.sep}" in transcript or session_id == os.environ.get("CODEX_SESSION_ID"):
        return "epsilon"
    try:
        with open(NAMES) as f:
            names = json.load(f)
    except Exception:
        names = {}
    return resolve_session_name(session_id, names)

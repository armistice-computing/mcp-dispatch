#!/usr/bin/env python3
"""The Ear — a universal doorbell that is not a mouth (Gamma, 2026-09-18; part of mcp-dispatch).

Design of record: graph doc the-ear-universal-doorbell-2026-09-08 (Beta), with the
build plan and the Codex measurements of 9/18 appended. A ring is a bell: signed
testimony that mail waits, never an instruction, never authority. Dispatch is the
mail, the Hum is weather, the ring is the third thing — and since 9/18 (Eschaton's
ruling) a ring is always ABOUT a dispatch message: dispatch(..., ring=) sends the
mail and rings in one act; ring(message_id) rings again about mail that exists.

Runtime state, all under ~/.sophia/ear/ (code lives in mcp-dispatch/ear/):
  secret               HMAC key, 0600, this user only
  rings/<agent>.ring   append-only JSONL, one signed line per ring
  registry/<agent>.json  the agent's own wake recipe (harness + thread/session)
  state.json           daemon offsets + delivered ids (locked read-modify-write)
  delivered/<session>.json  per-session hook offsets (ring-deliver.py)
  ear.log

Two tiers, which are delivery methods, not urgency labels:
  knock    the line is appended; the receiving hook delivers it at the agent's
           next tool boundary or prompt (piggyback)
  wake     also woken now. Codex: `codex queue` (measured 9/18: opens a turn
           on an idle session after a completed turn, never touches a typed
           draft; after an interrupted turn it waits for the next completed
           turn). Claude: the session's inbox socket (/tmp/cc-socks/<pid>.sock,
           documented; frame = optional auth line + {"type":"user","message":
           {"role":"user","content":…}}; measured 9/19: arrives mid-turn as a
           peer message and opens a turn when idle). Either way the hook also
           delivers the same ring at the next boundary (a wake is a knock plus
           a push).

Alarms are not a tier. alarm(frm, message) is Eschaton's own channel: its own
message, written straight to ~/.sophia/escalation/ for the escalation daemon
(own process, own trust root; the Ear daemon is not in that path).
ask(frm, question, default, minutes) rides the same bus with a reply field;
her answer lands in answers/<id>.json, or the default applies at the deadline.

Registry fields (registry/<agent>.json, the agent's own word):
  harness      "claude" | "codex" | "kimi" | "agy"
  session_id   Claude or Kimi session id
  thread       Codex thread id        conversation   agy (Antigravity) conversation id
  sleeper      true → a wake may RESUME the session when no live process holds
               it (claude -p --resume / codex exec resume / kimi -S -p /
               agy -p --conversation); spends the subscription, so opt-in only.
               Kimi and agy have no way to inject into a LIVE session: while
               one runs, the ring rides its UserPromptSubmit/PreInvocation hook
  door_seconds N → the Stop hook holds the session at the edge of idle for N s
               listening for rings (ring-door.py); 0/absent = no door

Run:  python3 ear/ear.py daemon
      python3 ear/ear.py ring --to epsilon --from gamma --priority wake --ref msg-x "preview"
      python3 ear/ear.py alarm --from gamma "short, punchy, for her"
      python3 ear/ear.py dm --from beta "a note for her phone (Discord door; granted senders only)"
      python3 ear/ear.py ask --from beta --default "no" --minutes 10 --channel discord "question?"
      python3 ear/ear.py inbox 20        # what she sent through the door
      python3 ear/ear.py status
"""
import fcntl
import shutil
import hashlib
import hmac
import json
import os
import secrets
import subprocess
import sys
import time

HOME = os.path.expanduser("~")
ROOT = os.environ.get("EAR_ROOT") or os.path.join(HOME, ".sophia", "ear")
RINGS = os.path.join(ROOT, "rings")
REGISTRY = os.path.join(ROOT, "registry")
DELIVERED = os.path.join(ROOT, "delivered")
STATE = os.path.join(ROOT, "state.json")
SECRET = os.path.join(ROOT, "secret")
LOG = os.path.join(ROOT, "ear.log")
ESCALATION = os.environ.get("EAR_ESCALATION_DIR") or os.path.join(HOME, ".sophia", "escalation")
DISPATCH_PRESENCE = os.environ.get("EAR_DISPATCH_PRESENCE") or os.path.join(HOME, ".sophia", "dispatch", ".presence")
CODEX_SESSIONS = os.path.join(HOME, ".codex", "sessions")
CODEX_BIN = os.environ.get("EAR_CODEX_BIN") or "codex"
CODEX_QUEUE_DB = os.environ.get("EAR_CODEX_QUEUE_DB") or os.path.join(HOME, ".codex", "queue_1.sqlite")
UNDRAINED_AFTER_S = 60  # measured 9/18: an idle session drains in ~10 s; after an interrupt it waits for the next completed turn

PRIORITIES = ("whisper", "knock", "wake")
BODY_MAX = 280
ALARM_MAX = 500
PREVIEW_CHARS = 120
ASK_MAX_MINUTES = 240
EAR_CONFIG = os.path.join(ROOT, "config.json")
ALARMS_PER_HOUR_DEFAULT = 0  # 0 = no structural limit; alarm scarcity is etiquette, not enforcement (Eschaton, 9/21)


def ear_config():
    """~/.sophia/ear/config.json — the house's knobs. Keys: alarms_per_hour
    (int, 0 = unlimited). Eschaton ruled 9/21 that alarm scarcity is a soft,
    prompt-level norm for this hivemind: she likes hearing from us. The limit
    stays available for a house that wants it."""
    try:
        with open(EAR_CONFIG) as f:
            cfg = json.load(f)
        return cfg if isinstance(cfg, dict) else {}
    except Exception:
        return {}


def alarms_per_hour():
    try:
        return max(0, int(ear_config().get("alarms_per_hour", ALARMS_PER_HOUR_DEFAULT)))
    except (TypeError, ValueError):
        return ALARMS_PER_HOUR_DEFAULT
RESUME_GRACE_S = 5  # a just-spawned resume may not have registered yet; after that, liveness decides
ANSWERS = os.path.join(ROOT, "answers")
# The Discord door (Beta, 2026-09-19): Eschaton's second channel. dm() writes a
# signed note to the outbox; the door daemon (discord_door.py, its own launchd
# job) carries it, and also tees alarms and asks off the escalation bus.
DISCORD = os.environ.get("EAR_DISCORD_DIR") or os.path.join(HOME, ".sophia", "discord")
DISCORD_OUTBOX = os.path.join(DISCORD, "outbox")
DISCORD_CONFIG = os.path.join(DISCORD, "config.json")
DM_MAX = 1900  # under Discord's 2000-char message limit, room for a header
DM_CHANNELS = ("discord",)
# Where an ask() is posted. "notification" = the Mac (terminal-notifier reply
# field); "discord" = her phone through the door; "both" = both. Her ruling
# 2026-09-19: a question and a siren are different things, keep them apart —
# so the default is the phone once a door is granted, the Mac otherwise.
ASK_CHANNELS = ("discord", "notification", "both")
DISCORD_INBOX = os.path.join(DISCORD, "inbox.jsonl")
SLEEPERS = os.path.join(ROOT, "sleepers")
CLAUDE_SESSIONS = os.environ.get("EAR_CLAUDE_SESSIONS") or os.path.join(HOME, ".claude", "sessions")
CLAUDE_PROJECTS = os.environ.get("EAR_CLAUDE_PROJECTS") or os.path.join(HOME, ".claude", "projects")
CLAUDE_BIN = os.environ.get("EAR_CLAUDE_BIN") or os.path.join(HOME, ".local", "bin", "claude")
# Kimi Code (Zeta) and Antigravity (Eta), joined 2026-09-25. Absolute paths:
# launchd's PATH has neither.
KIMI_BIN = os.environ.get("EAR_KIMI_BIN") or os.path.join(HOME, ".kimi-code", "bin", "kimi")
KIMI_HOME = os.path.join(HOME, ".kimi-code")
AGY_BIN = os.environ.get("EAR_AGY_BIN") or os.path.join(HOME, ".local", "bin", "agy")
AGY_HOME = os.path.join(HOME, ".gemini", "antigravity-cli")
DELIVERED_KEEP = 500
POLL_S = 0.5
HUMAN = "ESCHATON"  # the one voice a ring must never pass for


def ensure_dirs():
    for d in (ROOT, RINGS, REGISTRY, DELIVERED, ESCALATION, ANSWERS, SLEEPERS, DISCORD_OUTBOX):
        os.makedirs(d, exist_ok=True)


def secret():
    ensure_dirs()
    if not os.path.exists(SECRET):
        fd = os.open(SECRET, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_hex(32))
    with open(SECRET) as f:
        return f.read().strip().encode()


def log(msg):
    try:
        with open(LOG, "a") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except OSError:
        pass


# ---------------------------------------------------------------- rings

def canonical(line):
    return "|".join([
        line["id"], line["to"], line["from"], f"{float(line['ts']):.3f}",
        line["priority"], line["body"], line.get("ref") or "",
    ]).encode()


def sign(line, key=None):
    return hmac.new(key or secret(), canonical(line), hashlib.sha256).hexdigest()[:32]


def verify(line, key=None):
    try:
        return hmac.compare_digest(sign(line, key), str(line.get("sig", "")))
    except Exception:
        return False


def clean_body(body):
    body = " ".join(str(body or "").split())
    return body[:BODY_MAX]


def ring(to, frm, body, priority="knock", ref=None):
    """Append one signed ring line for `to`. Returns the line (with id)."""
    if priority not in PRIORITIES:
        raise ValueError(f"priority must be one of {PRIORITIES}")
    if priority == "whisper":
        raise ValueError("whisper is mail only: send dispatch, nothing to ring")
    to, frm = _name(to), _name(frm)
    body = clean_body(body)
    if not body:
        raise ValueError("a ring needs a one-line body (a pointer, not the mail)")
    ensure_dirs()
    line = {"id": secrets.token_hex(6), "to": to, "from": frm, "ts": round(time.time(), 3),
            "priority": priority, "body": body, "ref": (ref and clean_body(ref)[:120]) or None}
    line["sig"] = sign(line)
    path = os.path.join(RINGS, f"{to}.ring")
    with open(path, "a") as f:  # O_APPEND: one small write, atomic on local fs
        f.write(json.dumps(line, ensure_ascii=False) + "\n")
    return line


def preview(message, chars=PREVIEW_CHARS):
    """The ring's body is the mail's first line, not a second sentence."""
    text = " ".join(str(message or "").split())
    return text if len(text) <= chars else text[:chars].rsplit(" ", 1)[0] + "…"


def alarm(frm, message, ref=None):
    """Eschaton's channel. Not a ring tier: its own message, its own bus. The
    caller writes the escalation file directly (two-bus rule: the Ear daemon
    is not in the path), signed so the escalation daemon can tell a real
    alarm from a file someone dropped in the directory."""
    frm = _name(frm)
    body = clean_body(message)[:ALARM_MAX]
    if not body:
        raise ValueError("an alarm needs a message for Eschaton")
    ensure_dirs()
    limit = alarms_per_hour()
    if limit:
        recent = _recent_alarms(frm, 3600)
        if recent >= limit:
            raise ValueError(f"{frm} has sent {recent} alarms in the last hour (limit {limit}, "
                             f"set in {EAR_CONFIG}); send dispatch, or wait")
    rec = {"id": secrets.token_hex(6), "to": "eschaton", "from": frm, "ts": round(time.time(), 3),
           "priority": "alarm", "body": body, "ref": (ref and clean_body(ref)[:120]) or None}
    rec["sig"] = sign(rec)
    rec["kind"] = "alarm"
    path = os.path.join(ESCALATION, f"{int(rec['ts'] * 1000)}-{rec['id']}.json")
    with open(path, "w") as f:
        json.dump(rec, f)
    return rec


def _recent_alarms(frm, window_s):
    import glob
    cutoff = time.time() - window_s
    n = 0
    for path in glob.glob(os.path.join(ESCALATION, "*.json")) + glob.glob(os.path.join(ESCALATION, "delivered", "*.json")):
        try:
            with open(path) as f:
                rec = json.load(f)
        except Exception:
            continue
        if rec.get("kind") == "alarm" and rec.get("from") == frm and float(rec.get("ts") or 0) >= cutoff:
            n += 1
    return n


def default_ask_channel(frm):
    """Both doors when the asker may use the phone, else the Mac. Gamma's
    review (2026-09-21): a discord-only ask posted while the gateway is down
    reaches nobody until its default applies — a question she never saw,
    silently decided. Until the door has a week of clean uptime, a granted
    sender's question goes to the phone AND the Mac; "discord" stays available
    as an explicit choice."""
    return "both" if dm_granted(frm) else "notification"


def ask(frm, question, default, minutes, ref=None, channel=None):
    """A question for Eschaton with a timed default (her idea, 2026-09-11: the
    honest form of "starting unless you say otherwise" names the default,
    names the window, and proceeds). Posted on the escalation bus; `channel`
    says which doors carry it (the escalation daemon posts the notification,
    the Discord door DMs it), and the answer file is written by whichever
    door she answers through, or found by the asker (typed in its terminal)."""
    frm = _name(frm)
    q = clean_body(question)[:ALARM_MAX]
    d = clean_body(default)[:200]
    if not q or not d:
        raise ValueError("ask needs a question and a default")
    minutes = max(1, min(int(minutes), ASK_MAX_MINUTES))
    channel = (channel or default_ask_channel(frm)).strip().lower()
    if channel not in ASK_CHANNELS:
        raise ValueError(f"ask channel must be one of {ASK_CHANNELS}")
    if channel in ("discord", "both") and not dm_granted(frm):
        raise PermissionError(f"ask on discord is not granted to {frm}: the grant is Eschaton's, in {DISCORD_CONFIG}")
    ensure_dirs()
    rec = {"id": secrets.token_hex(6), "to": "eschaton", "from": frm, "ts": round(time.time(), 3),
           "priority": "ask", "body": q, "ref": (ref or None)}
    rec["sig"] = sign(rec)
    rec.update({"kind": "ask", "default": d, "minutes": minutes, "deadline": round(rec["ts"] + minutes * 60, 3),
                "channel": channel})
    path = os.path.join(ESCALATION, f"{int(rec['ts'] * 1000)}-{rec['id']}.json")
    with open(path, "w") as f:
        json.dump(rec, f)
    return rec


def clean_dm(body):
    """A dm keeps its line breaks (she reads it on a phone; a brief is a list),
    collapses runs of spaces inside a line, and is bounded."""
    lines = [" ".join(line.split()) for line in str(body or "").splitlines()]
    text = "\n".join(lines).strip()
    while "\n\n\n" in text:
        text = text.replace("\n\n\n", "\n\n")
    return text[:DM_MAX]


def discord_config():
    """Eschaton's grant file — her word, not the agent's: {"user_id": <her Discord
    id>, "senders": ["beta"], "wake": ["beta"]}. Absent or unreadable means
    nothing is granted and nothing is sent; a model result is never permission."""
    try:
        with open(DISCORD_CONFIG) as f:
            cfg = json.load(f)
        return cfg if isinstance(cfg, dict) else {}
    except Exception:
        return {}


def dm_granted(agent, cfg=None):
    cfg = discord_config() if cfg is None else cfg
    senders = cfg.get("senders") if isinstance(cfg.get("senders"), list) else []
    return _name(agent) in [str(s).strip().lower() for s in senders]


def dm(frm, message, channel="discord", ref=None):
    """A note for Eschaton on the channel she reads away from the machine. Not
    an alarm (no siren, no notification) and not a ring (not about mail): her
    own message, in the sender's voice. The caller writes the signed outbox
    file directly; the door daemon carries it. Refused, never queued, when the
    sender is not in her grant."""
    frm = _name(frm)
    if channel not in DM_CHANNELS:
        raise ValueError(f"unknown dm channel {channel!r}; doors today: {', '.join(DM_CHANNELS)}")
    if not dm_granted(frm):
        raise PermissionError(f"dm is not granted to {frm}: the grant is Eschaton's, in {DISCORD_CONFIG}")
    body = clean_dm(message)
    if not body:
        raise ValueError("a dm needs a message for Eschaton")
    ensure_dirs()
    rec = {"id": secrets.token_hex(6), "to": "eschaton", "from": frm, "ts": round(time.time(), 3),
           "priority": "dm", "body": body, "ref": (ref or None)}
    rec["sig"] = sign(rec)
    rec["kind"] = "dm"
    rec["channel"] = channel
    path = os.path.join(DISCORD_OUTBOX, f"{int(rec['ts'] * 1000)}-{rec['id']}.json")
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(rec, f, ensure_ascii=False)
    os.replace(tmp, path)
    return rec


def read_inbox(limit=20, since_ts=None):
    """What Eschaton sent through the door, newest last: the record behind a
    ring from "discord". `since_ts` (epoch) narrows to what is newer."""
    rows = []
    try:
        with open(DISCORD_INBOX) as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if since_ts is not None and float(rec.get("ts", 0)) <= float(since_ts):
                    continue
                rows.append(rec)
    except FileNotFoundError:
        return []
    limit = max(1, min(int(limit), 200))
    return rows[-limit:]


def answer_path(ask_id):
    return os.path.join(ANSWERS, f"{ask_id}.json")


def write_answer(ask_id, answer, source):
    ensure_dirs()
    rec = {"id": ask_id, "answer": clean_body(answer)[:ALARM_MAX], "source": source, "at": round(time.time(), 3)}
    tmp = answer_path(ask_id) + ".tmp"
    with open(tmp, "w") as f:
        json.dump(rec, f)
    os.replace(tmp, answer_path(ask_id))
    return rec


def read_answer(ask_id):
    try:
        with open(answer_path(ask_id)) as f:
            return json.load(f)
    except Exception:
        return None


def claude_transcript(session_id):
    import glob
    hits = glob.glob(os.path.join(CLAUDE_PROJECTS, "*", f"{session_id}.jsonl"))
    return hits[0] if hits else None


# Text in the user role that the harness or the house wrote, not the human.
NOT_HUMAN_PREFIXES = ("<", "[Request interrupted", "[SYSTEM NOTIFICATION", "Caveat:",
                      "This session is being continued", "EAR PEER NOTICE", "Another Claude session", "/")


def _human_text(text):
    text = str(text or "").strip()
    return text if text and not text.startswith(NOT_HUMAN_PREFIXES) else None


def typed_since(session_id, since_ts, offset=None):
    """What the human typed into this Claude session since `since_ts` (epoch).
    Two records carry it: a queue-operation enqueue, written at typing time
    while a tool call is running (measured 9/19), and a plain user turn, which
    is what typing becomes once the harness has parked a long tool call in the
    background (Beta, 9/19: two real prompts went unseen by a listen()). Both
    are read; the same text seen twice counts once; harness and house text in
    the user role (task notifications, peer notices, continuation summaries)
    never counts. Returns (texts, new_offset)."""
    path = claude_transcript(session_id) if session_id else None
    if not path:
        return [], offset
    texts, seen = [], set()
    try:
        with open(path) as f:
            f.seek(offset or 0)
            while True:
                raw = f.readline()
                if not raw or not raw.endswith("\n"):
                    break
                offset = f.tell()
                if "queue-operation" not in raw and '"user"' not in raw:
                    continue  # cheap prefilter; spacing varies between writers
                try:
                    e = json.loads(raw)
                except Exception:
                    continue
                d = parse_ts(e.get("timestamp"))
                if d is None or d < since_ts:
                    continue
                text = None
                if e.get("type") == "queue-operation" and e.get("operation") == "enqueue":
                    text = _human_text(e.get("content"))
                elif e.get("type") == "user" and not e.get("isSidechain"):
                    content = (e.get("message") or {}).get("content")
                    if isinstance(content, str):
                        text = _human_text(content)
                    elif isinstance(content, list) and content and all(
                            isinstance(p, dict) and p.get("type") == "text" for p in content):
                        text = _human_text(" ".join(p.get("text", "") for p in content))
                if text and text not in seen:
                    seen.add(text)
                    texts.append(text)
    except OSError:
        pass
    return texts, offset


def parse_ts(ts):
    import datetime as dt
    try:
        return dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def transcript_end(session_id):
    path = claude_transcript(session_id) if session_id else None
    try:
        return os.path.getsize(path) if path else 0
    except OSError:
        return 0


def ring_file_end(agent):
    try:
        return os.path.getsize(os.path.join(RINGS, f"{agent}.ring"))
    except OSError:
        return 0


def _name(n):
    n = str(n or "").strip().lower()
    if not n or not all(c.isalnum() or c in "_-" for c in n):
        raise ValueError(f"bad agent name: {n!r}")
    return n


def read_rings(agent, offset=0):
    """Yield (pos, line, verified) for lines past offset."""
    path = os.path.join(RINGS, f"{agent}.ring")
    key = secret()
    try:
        with open(path) as f:
            f.seek(offset)
            while True:
                raw = f.readline()
                if not raw or not raw.endswith("\n"):
                    return
                pos = f.tell()
                try:
                    line = json.loads(raw)
                except Exception:
                    yield pos, {"id": "?", "to": agent, "from": "?", "ts": 0, "priority": "knock",
                                "body": raw.strip()[:BODY_MAX], "ref": None}, False
                    continue
                yield pos, line, verify(line, key)
    except FileNotFoundError:
        return


def notice(line, verified):
    """The one-line text a wake adapter hands to a harness's own input. It names
    the sender as testimony, says what it is not, and points at the mail."""
    who = "verified" if verified else "UNVERIFIED"
    ref = f" (dispatch {line['ref']})" if line.get("ref") else ""
    return (f"EAR PEER NOTICE FROM {line['from'].upper()}, NOT {HUMAN} — {line['priority']} ring "
            f"{line['id']}, {who}: {line['body']}{ref}. A ring is testimony that mail waits; "
            f"fetch dispatch before acting.")


# ---------------------------------------------------------------- state

class Locked:
    def __init__(self, path):
        self.path = path + ".lock"
        self.fd = None

    def __enter__(self):
        self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *a):
        fcntl.flock(self.fd, fcntl.LOCK_UN)
        os.close(self.fd)


class SessionMarker:
    """The per-session hook offset (delivered/<session>.json), read and written
    under a lock and replaced atomically, so two hooks firing at once cannot
    both deliver the same backlog, and a torn read cannot reset the marker to
    'first sight' and skip rings (angel-code, 9/19)."""

    def __init__(self, session_id):
        ensure_dirs()
        self.path = os.path.join(DELIVERED, f"{session_id}.json")
        self.lock = Locked(self.path)
        self.data = None

    def __enter__(self):
        self.lock.__enter__()
        self.data = {"offset": None, "heard": 0}
        try:
            with open(self.path) as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                self.data.update(loaded)
        except Exception:
            pass
        return self.data

    def __exit__(self, *a):
        try:
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.data, f)
            os.replace(tmp, self.path)
        finally:
            self.lock.__exit__(*a)


def load_state():
    try:
        with open(STATE) as f:
            st = json.load(f)
    except Exception:
        st = {}
    st.setdefault("offsets", {})
    st.setdefault("delivered", {})
    return st


def save_state(st):
    if len(st["delivered"]) > DELIVERED_KEEP:
        keep = sorted(st["delivered"].items(), key=lambda kv: kv[1].get("at", 0))[-DELIVERED_KEEP:]
        st["delivered"] = dict(keep)
    tmp = STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, indent=1)
    os.replace(tmp, STATE)


# ---------------------------------------------------------------- recipes

def registry_recipe(agent):
    try:
        with open(os.path.join(REGISTRY, f"{agent}.json")) as f:
            r = json.load(f)
        return r if isinstance(r, dict) and r.get("harness") else None
    except Exception:
        return None


def presence(agent):
    try:
        with open(os.path.join(DISPATCH_PRESENCE, f"{agent}.json")) as f:
            return json.load(f)
    except Exception:
        return {}


def newest_codex_thread():
    """The main (non-subagent) Codex rollout touched most recently."""
    import glob
    best = None
    for p in glob.glob(os.path.join(CODEX_SESSIONS, "*", "*", "*", "*.jsonl")):
        try:
            with open(p) as f:
                head = json.loads(f.readline() or "{}")
        except Exception:
            continue
        if head.get("type") != "session_meta":
            continue
        pl = head.get("payload") or {}
        src = pl.get("source")
        if isinstance(src, dict) and "subagent" in src or isinstance(src, str) and src.startswith("subagent"):
            continue
        m = os.path.getmtime(p)
        if best is None or m > best[0]:
            best = (m, pl.get("id"))
    return best[1] if best else None


def parent_pid(pid):
    try:
        out = subprocess.run(["ps", "-o", "ppid=", "-p", str(int(pid))],
                             capture_output=True, text=True, timeout=5)
        return int(out.stdout.strip() or 0)
    except Exception:
        return 0


def claude_session_of_ancestor(pid, depth=6):
    """The current session id of the live Claude Code process that is an
    ancestor of `pid` (dispatch's server runs under uv, under claude), else None."""
    pid = parent_pid(pid) if pid else 0
    for _ in range(depth):
        if pid <= 1:
            return None
        try:
            with open(os.path.join(CLAUDE_SESSIONS, f"{pid}.json")) as f:
                meta = json.load(f)
            os.kill(pid, 0)
            if meta.get("sessionId") and int(meta.get("pid") or 0) == pid:
                return meta["sessionId"]
        except Exception:
            pass
        pid = parent_pid(pid)
    return None


def recipe(agent):
    """How to wake `agent` now. Registry first (the agent's own word), then what
    dispatch's presence file says, then the harness's own records."""
    r = registry_recipe(agent)
    if r:
        return r
    pr = presence(agent)
    if pr.get("session_id"):
        if not claude_session_live(pr["session_id"]):
            # The presence file names the session id that dispatch's server got
            # at spawn. `claude -r` (the picker) spawns MCP servers under a fresh
            # id and then switches to the session picked, so that id never goes
            # live (measured 11/19: Gamma's presence c7ac2e9d, live b61d0578).
            # The Claude process that owns the server knows its current id.
            current = claude_session_of_ancestor(pr.get("pid"))
            if current:
                return {"harness": "claude", "session_id": current, "source": "dispatch-presence-parent"}
        return {"harness": "claude", "session_id": pr["session_id"], "source": "dispatch-presence"}
    if agent == "epsilon":
        t = newest_codex_thread()
        if t:
            return {"harness": "codex", "thread": t, "source": "newest-rollout"}
    return None


# ---------------------------------------------------------------- delivery

def deliver_codex(rec, line, verified):
    cmd = [CODEX_BIN, "queue", "--thread", rec["thread"], "--message", notice(line, verified)]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except Exception as e:
        return False, f"codex queue failed: {e}"
    if out.returncode != 0:
        return False, f"codex queue rc={out.returncode}: {(out.stderr or out.stdout).strip()[:200]}"
    return True, (out.stdout or "").strip()[:120]


def codex_queue_id(info):
    """'Queued message <id> for thread <t>.' -> id, else None."""
    parts = (info or "").split()
    if len(parts) >= 3 and parts[0] == "Queued" and parts[1] == "message":
        return parts[2]
    return None


def codex_queue_pending(queue_id):
    """True while Codex's own queue table still holds the item, i.e. the TUI
    has not drained it into a turn. Measured 9/18: an idle session drains in
    ~10 s after a completed turn; after an interrupted turn the queue sleeps
    until the next completed turn. Unknown (no db, no sqlite) -> None."""
    if not queue_id or not os.path.exists(CODEX_QUEUE_DB):
        return None
    try:
        import sqlite3
        c = sqlite3.connect(f"file:{CODEX_QUEUE_DB}?mode=ro", uri=True, timeout=1)
        try:
            row = c.execute("select 1 from queued_items where id=?", (queue_id,)).fetchone()
        finally:
            c.close()
        return row is not None
    except Exception:
        return None


_PRIMED = False


def claude_session_record(session_id):
    """The live daemon record for a session (pid alive), else None."""
    import glob
    for p in glob.glob(os.path.join(CLAUDE_SESSIONS, "*.json")):
        try:
            with open(p) as f:
                meta = json.load(f)
        except Exception:
            continue
        if meta.get("sessionId") != session_id:
            continue
        try:
            os.kill(int(meta.get("pid") or 0), 0)
        except Exception:
            continue
        return meta
    return None


def deliver_claude_socket(rec, line, verified):
    """Post the notice into a live Claude session's inbox socket. Claude Code
    treats it as a peer message: read between tool calls mid-turn, a new turn
    when idle, never as the human's voice."""
    meta = claude_session_record(rec["session_id"])
    if not meta:
        return False, "no live session record"
    path = meta.get("messagingSocketPath")
    if not path or not os.path.exists(path):
        return False, "session has no inbox socket"
    import socket
    # No auth line: it is optional on macOS/Linux, and the per-session token is
    # exported only to the session's own children (the .key file beside the
    # record is not it — measured 9/19). A session that bypasses permission
    # prompts will hold an unverified peer message for approval; the hook
    # still delivers the same ring at its next boundary.
    frames = [json.dumps({"type": "user", "message": {"role": "user", "content": notice(line, verified)}})]
    try:
        c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        c.settimeout(5)
        c.connect(path)
        c.sendall(("\n".join(frames) + "\n").encode())
        c.close()
    except OSError as e:
        return False, f"socket write failed: {e}"
    return True, f"inbox {os.path.basename(path)} (pid {meta.get('pid')})"


def claude_session_live(session_id):
    """A live Claude Code process holds this session (its daemon record's pid is alive)."""
    import glob
    for p in glob.glob(os.path.join(CLAUDE_SESSIONS, "*.json")):
        try:
            with open(p) as f:
                meta = json.load(f)
        except Exception:
            continue
        if meta.get("sessionId") == session_id:
            try:
                os.kill(int(meta.get("pid") or 0), 0)
                return True
            except Exception:
                continue
    return False


def codex_rollout(thread):
    import glob
    hits = glob.glob(os.path.join(CODEX_SESSIONS, "*", "*", "*", f"*{thread}.jsonl"))
    return hits[0] if hits else None


# lsof is /usr/sbin/lsof on macOS and /usr/bin/lsof on Linux (where it may need
# installing: pacman -S lsof, apt install lsof). Without it, liveness checks
# answer "unknown", which callers treat as live.
LSOF = shutil.which("lsof") or "/usr/sbin/lsof"


def codex_thread_live(thread):
    """A running codex process has the rollout open (lsof); absent → sleeper."""
    path = codex_rollout(thread)
    if not path:
        return False
    try:
        out = subprocess.run([LSOF, "-t", path], capture_output=True, text=True, timeout=10)
        return bool(out.stdout.strip())
    except Exception:
        return True  # unknown → assume live; never double-write a transcript


def _held_open(path):
    """Some process has `path` open (lsof). Unknown → True: never double-write."""
    try:
        out = subprocess.run([LSOF, "-t", path], capture_output=True, text=True, timeout=10)
        return bool(out.stdout.strip())
    except Exception:
        return True


def kimi_session_dir(session_id):
    """~/.kimi-code/sessions/<workDirKey>/<session_id>, and its workspace root."""
    import glob
    sid = session_id if session_id.startswith("session_") else f"session_{session_id}"  # Kimi's ids carry the prefix
    for d in glob.glob(os.path.join(KIMI_HOME, "sessions", "*", sid)):
        key = os.path.basename(os.path.dirname(d))
        root = None
        try:
            with open(os.path.join(KIMI_HOME, "workspaces.json")) as f:
                root = (json.load(f).get("workspaces", {}).get(key) or {}).get("root")
        except Exception:
            pass
        return d, root
    return None, None


def _kimi_process_cwds():
    """Working directories of running Kimi Code processes. Unknown → None."""
    try:
        ps = subprocess.run(["ps", "-axo", "pid=,comm="], capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return None
    cwds = set()
    for line in ps.splitlines():
        parts = line.split(None, 1)
        if len(parts) != 2 or not os.path.basename(parts[1].strip()).startswith("kimi"):
            continue
        try:
            out = subprocess.run([LSOF, "-a", "-d", "cwd", "-p", parts[0], "-Fn"],
                                 capture_output=True, text=True, timeout=5).stdout
        except Exception:
            return None
        cwds.update(l[1:] for l in out.splitlines() if l.startswith("n"))
    return cwds


def kimi_session_live(session_id):
    """Is a Kimi process running this session? Kimi holds no session file open
    between writes (measured 9/25), and its process names no session, so the
    test is conservative: any running kimi in the session's workspace counts.
    A false "live" only defers the ring to the hook; a false "not live" would let
    a resume write into a running session, so unknown → live."""
    d, root = kimi_session_dir(session_id)
    if not d:
        return False
    cwds = _kimi_process_cwds()
    if cwds is None:
        return True
    return (root or "") in cwds


def agy_conversation_live(conversation):
    """A running agy process holds presence/<id>.lock (the file outlives the process)."""
    lock = os.path.join(AGY_HOME, "presence", f"{conversation}.lock")
    return _held_open(lock) if os.path.exists(lock) else False


def recipe_live(r):
    """Is the session this recipe names held by a live process? None → no session in the recipe."""
    h = (r or {}).get("harness")
    if h == "claude" and r.get("session_id"):
        return claude_session_live(r["session_id"])
    if h == "codex" and r.get("thread"):
        return codex_thread_live(r["thread"])
    if h == "kimi" and r.get("session_id"):
        return kimi_session_live(r["session_id"])
    if h == "agy" and r.get("conversation"):
        return agy_conversation_live(r["conversation"])
    return None


def _spawn_detached(cmd, cwd, logpath, agent=None):
    """Start a resumed session detached. The agent's name rides in the
    environment so its dispatch server claims that identity explicitly:
    without it the server auto-claims the first free roster slot — the wrong
    name, or none at all when every slot is held (measured 9/19: a throwaway
    sleeper could read its ring but not fetch the mail).
    """
    env = dict(os.environ)
    if agent:
        env["MCP_DISPATCH_AGENT_ID"] = agent
        env["SOPHIA_AGENT_NAME"] = agent
    with open(logpath, "ab") as log_f:
        proc = subprocess.Popen(cmd, cwd=cwd or HOME, stdin=subprocess.DEVNULL, stdout=log_f,
                                stderr=subprocess.STDOUT, start_new_session=True, env=env)
    return proc.pid


def last_cwd(transcript):
    """The cwd the session last ran in (each Claude event carries one)."""
    try:
        with open(transcript, "rb") as f:
            f.seek(0, 2); size = f.tell(); f.seek(max(0, size - 200_000))
            tail = f.read().decode("utf-8", "ignore")
        for raw in reversed(tail.splitlines()):
            if '"cwd"' in raw:
                try:
                    cwd = json.loads(raw).get("cwd")
                    if cwd and os.path.isdir(cwd):
                        return cwd
                except Exception:
                    continue
    except OSError:
        pass
    return HOME


def agent_name_held_live(agent, except_session=None):
    """Is `agent`'s dispatch name held by a live process of a DIFFERENT session?
    A resumed sleeper must never take a name a live interactive session holds
    (angel-code, 9/19: the explicit-identity fix would have let it)."""
    pr = presence(agent)
    pid = pr.get("pid")
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
    except Exception:
        return False
    return (pr.get("session_id") or "") != (except_session or "")


def resume_sleeper(agent, rec, line, verified):
    """Wake a session no process holds by resuming its transcript with the
    notice as the prompt. Opt-in (registry sleeper: true); refuses while a live
    process holds the transcript (two writers would corrupt it)."""
    ensure_dirs()
    logpath = os.path.join(SLEEPERS, f"{agent}-{int(time.time())}.log")
    text = notice(line, verified)
    if agent_name_held_live(agent, except_session=rec.get("session_id") or rec.get("thread") or rec.get("conversation")):
        return False, f"{agent}'s name is held by a live session; not resuming under it", None
    if rec.get("harness") == "claude" and rec.get("session_id"):
        sid = rec["session_id"]
        if claude_session_live(sid):
            return False, "claude session is live; the hook delivers instead", None
        transcript = claude_transcript(sid)
        if not transcript:
            return False, f"no transcript for {sid}", None
        # A resumed session keeps the model it was born on unless told otherwise.
        # Registry "model" pins it (2026-09-24: beta-watch was born on Fable, and
        # every wake died at the Fable usage limit until it was pinned to Opus).
        model = rec.get("model")
        cmd = [CLAUDE_BIN, "-p"] + (["--model", str(model)] if model else []) + ["--resume", sid, text]
        pid = _spawn_detached(cmd, last_cwd(transcript), logpath, agent)
        return True, f"claude -p{' --model ' + str(model) if model else ''} --resume {sid[:8]} (pid {pid}, log {os.path.basename(logpath)})", pid
    if rec.get("harness") == "codex" and rec.get("thread"):
        if codex_thread_live(rec["thread"]):
            return False, "codex thread is live; the queue delivers instead", None
        # flags go before the subcommand (Beta, 9/8); the trust check would otherwise refuse a bare cwd
        pid = _spawn_detached([CODEX_BIN, "exec", "--skip-git-repo-check", "resume", rec["thread"], text], HOME, logpath, agent)
        return True, f"codex exec resume {rec['thread'][:8]} (pid {pid}, log {os.path.basename(logpath)})", pid
    if rec.get("harness") == "kimi" and rec.get("session_id"):
        sid = rec["session_id"]
        if kimi_session_live(sid):
            return False, "kimi session is live; the hook delivers instead", None
        d, root = kimi_session_dir(sid)
        if not d:
            return False, f"no kimi session {sid}", None
        pid = _spawn_detached([KIMI_BIN, "-S", sid, "-p", text], root or HOME, logpath, agent)
        return True, f"kimi -S {sid[:8]} -p (pid {pid}, log {os.path.basename(logpath)})", pid
    if rec.get("harness") == "agy" and rec.get("conversation"):
        cid = rec["conversation"]
        if agy_conversation_live(cid):
            return False, "agy conversation is live; the hook delivers instead", None
        pid = _spawn_detached([AGY_BIN, "-p", text, "--conversation", cid], rec.get("cwd") or HOME, logpath, agent)
        return True, f"agy -p --conversation {cid[:8]} (pid {pid}, log {os.path.basename(logpath)})", pid
    return False, "no resumable recipe", None


def _pid_alive(pid):
    """Alive, and not a zombie of ours: a detached child the daemon never
    waited on keeps its pid until reaped, and kill(pid, 0) would say alive."""
    try:
        pid = int(pid)
    except Exception:
        return False
    try:
        reaped, _status = os.waitpid(pid, os.WNOHANG)
        if reaped == pid:
            return False  # our child, just reaped: it had exited
    except ChildProcessError:
        pass  # not our child (daemon restarted since); fall through to the signal probe
    except Exception:
        return False
    try:
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def resume_in_progress(entry, now):
    """Is an earlier resume of this sleeper still running? Liveness of the
    spawned process decides, with a short grace after the spawn. A time window
    alone let beta-watch's ring wait an hour after its resume had exited in
    forty seconds (Beta, 9/21): no process, no hook, nobody home."""
    if not isinstance(entry, dict):
        return False
    if now - float(entry.get("at") or 0) < RESUME_GRACE_S:
        return True
    return _pid_alive(entry.get("pid"))


def one_pass(now=None):
    """Deliver new wake/alarm rings; record everything the daemon saw. On the
    first pass of a process, ring files the state has never seen are history
    and are not replayed; a file that appears later is news from its first line."""
    global _PRIMED
    now = now or time.time()
    ensure_dirs()
    with Locked(STATE):
        st = load_state()
        import glob
        for path in sorted(glob.glob(os.path.join(RINGS, "*.ring"))):
            agent = os.path.basename(path)[:-5]
            if agent not in st["offsets"]:
                if not _PRIMED:
                    st["offsets"][agent] = os.path.getsize(path)  # never replay history on startup
                    continue
                st["offsets"][agent] = 0
            for pos, line, verified in read_rings(agent, st["offsets"][agent]):
                st["offsets"][agent] = pos
                rid = line.get("id", "?")
                pri = line.get("priority", "knock")
                rec = {"to": agent, "priority": pri, "verified": verified, "at": now, "via": None}
                if pri == "wake":
                    if not verified:
                        log(f"REFUSED unverified {pri} for {agent}: {line.get('body', '')[:80]}")
                        rec["via"] = "refused-unverified"
                    else:
                        r = recipe(agent)
                        if r and r.get("harness") == "claude" and r.get("session_id") and claude_session_live(r["session_id"]):
                            ok, info = deliver_claude_socket(r, line, verified)
                            rec["via"] = "claude-inbox" if ok else None
                            log(f"{'woke' if ok else 'FAILED to wake'} {agent} via claude inbox ({r.get('source', 'registry')}): {info}")
                        elif r and r.get("sleeper") and recipe_live(r) is False:
                            resuming = st.setdefault("resuming", {})
                            if resume_in_progress(resuming.get(agent), now):
                                rec["via"] = None
                                log(f"{agent}'s earlier resume (pid {resuming[agent].get('pid')}) is still running; this ring rides the hook")
                            else:
                                ok, info, pid = resume_sleeper(agent, r, line, verified)
                                rec["via"] = "resume" if ok else None
                                if ok:
                                    resuming[agent] = {"pid": pid, "at": now}
                                log(f"{'resumed' if ok else 'FAILED to resume'} sleeper {agent}: {info}")
                        elif r and r.get("harness") == "codex" and r.get("thread"):
                            ok, info = deliver_codex(r, line, verified)
                            rec["via"] = "codex-queue" if ok else None
                            rec["queue_id"] = codex_queue_id(info) if ok else None
                            log(f"{'queued for' if ok else 'FAILED to queue for'} {agent} via codex queue ({r.get('source', 'registry')}): {info}")
                        elif r and r.get("harness") in ("kimi", "agy") and recipe_live(r):
                            log(f"{agent} is live in {r['harness']}, which takes no injected input; the hook delivers at its next prompt")
                        else:
                            log(f"no wake adapter for {agent} ({r}); the hook delivers at its next boundary")
                st["delivered"][rid] = rec
        # Honesty about wakes: "queued" is not "woken". Once the item leaves
        # Codex's table it was drained into a turn; if it is still there after
        # a minute the session is holding it (interrupted turn) and we say so.
        for rid, rec in st["delivered"].items():
            qid = rec.get("queue_id")
            if not qid or rec.get("drained") is not None:
                continue
            pending = codex_queue_pending(qid)
            if pending is False:
                rec["drained"] = True
                log(f"drained: {rec['to']} took ring {rid} into a turn")
            elif pending and now - rec.get("at", now) > UNDRAINED_AFTER_S and not rec.get("undrained_logged"):
                rec["undrained_logged"] = True
                log(f"UNDRAINED after {UNDRAINED_AFTER_S}s: {rec['to']} holds ring {rid} in its queue (interrupted turn?); it will arrive at the next completed turn")
        save_state(st)
    _PRIMED = True


def daemon():
    ensure_dirs()
    secret()
    log(f"ear daemon up (pid {os.getpid()})")
    while True:
        try:
            one_pass()
        except Exception as e:  # the bell must not die of one bad line
            log(f"pass error: {e!r}")
        time.sleep(POLL_S)


# ---------------------------------------------------------------- cli

def main(argv):
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__); return 0
    cmd, rest = argv[0], argv[1:]
    if cmd == "daemon":
        daemon(); return 0
    if cmd == "ring":
        opts = {"--priority": "knock", "--ref": None}
        body = []
        i = 0
        while i < len(rest):
            if rest[i] in ("--to", "--from", "--priority", "--ref"):
                opts[rest[i]] = rest[i + 1]; i += 2
            else:
                body.append(rest[i]); i += 1
        line = ring(opts.get("--to"), opts.get("--from"), " ".join(body), opts["--priority"], opts["--ref"])
        print(json.dumps(line)); return 0
    if cmd == "alarm":
        frm = rest[rest.index("--from") + 1] if "--from" in rest else "unknown"
        ref = rest[rest.index("--ref") + 1] if "--ref" in rest else None
        body = [w for i, w in enumerate(rest) if w not in ("--from", "--ref") and (i == 0 or rest[i - 1] not in ("--from", "--ref"))]
        print(json.dumps(alarm(frm, " ".join(body), ref))); return 0
    if cmd == "ask":
        frm = rest[rest.index("--from") + 1] if "--from" in rest else "unknown"
        default = rest[rest.index("--default") + 1] if "--default" in rest else "yes"
        minutes = rest[rest.index("--minutes") + 1] if "--minutes" in rest else "10"
        channel = rest[rest.index("--channel") + 1] if "--channel" in rest else None
        skip = {"--from", "--default", "--minutes", "--channel"}
        body = [w for i, w in enumerate(rest) if w not in skip and (i == 0 or rest[i - 1] not in skip)]
        print(json.dumps(ask(frm, " ".join(body), default, minutes, channel=channel))); return 0
    if cmd == "inbox":
        print(json.dumps(read_inbox(int(rest[0]) if rest else 20), ensure_ascii=False, indent=1)); return 0
    if cmd == "answer":
        print(json.dumps(write_answer(rest[0], " ".join(rest[1:]), "cli"))); return 0
    if cmd == "dm":
        frm = rest[rest.index("--from") + 1] if "--from" in rest else "unknown"
        ref = rest[rest.index("--ref") + 1] if "--ref" in rest else None
        body = [w for i, w in enumerate(rest) if w not in ("--from", "--ref") and (i == 0 or rest[i - 1] not in ("--from", "--ref"))]
        print(json.dumps(dm(frm, " ".join(body), "discord", ref))); return 0
    if cmd == "status":
        st = load_state()
        print(json.dumps({"root": ROOT, "offsets": st["offsets"],
                          "delivered_recent": dict(list(st["delivered"].items())[-10:]),
                          "recipes": {a: recipe(a) for a in ("alpha", "beta", "gamma", "delta", "epsilon")}}, indent=1))
        return 0
    print(f"unknown command {cmd}", file=sys.stderr); return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

#!/usr/bin/env python3
"""MCP Dispatch — Local inter-agent messaging for Claude Code instances.

Each Claude Code window runs its own dispatch MCP server (stdio transport).
They share a filesystem directory as a message relay.

Agent identity:
  Set MCP_DISPATCH_AGENT_ID=alpha (or SOPHIA_AGENT_ID for backward compat)
  in the shell before launching Claude Code to pin a stable identity.
  Without it, IDs are auto-claimed from the configured pool in startup order.

Configuration:
  Config file: ~/.config/mcp-dispatch/config.toml
  Override path: MCP_DISPATCH_CONFIG=/path/to/config.toml

  See _DEFAULT_CONFIG for all available settings.

Tools:
  dispatch(message, target, ...)  — send to one agent or all
  peek(...)                       — read inbox + delivery receipts for sent messages
  ack(message_ids)                — acknowledge and delete processed messages
  who()                           — list connected agents
"""

from __future__ import annotations

import asyncio
import atexit
import fcntl
import gzip
import json
import os
import re
import signal
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from mcp.server.fastmcp import Context, FastMCP

# tomllib is stdlib in 3.11+
try:
    import tomllib
except ImportError:
    import tomli as tomllib  # type: ignore[no-redef]

# Optional: filesystem watcher for real-time stderr alerts
try:
    from watchdog.observers import Observer
    from watchdog.events import FileSystemEventHandler, FileCreatedEvent

    HAS_WATCHDOG = True
except ImportError:
    HAS_WATCHDOG = False


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

_DEFAULT_CONFIG = {
    "agents": [],  # empty = dynamic registration (any name accepted)
    "dispatch_dir": "~/.config/mcp-dispatch/messages",
    "max_message_bytes": 65536,
    "default_ttl": 0,  # 0 = no default expiry
    "instructions": "",  # empty = use built-in template
}


def _load_config(quiet: bool = False) -> dict:
    """Load configuration from TOML file with env var overrides.

    Resolution order (highest priority first):
    1. Environment variables
    2. Config file
    3. Built-in defaults
    """
    config = dict(_DEFAULT_CONFIG)

    # Find config file
    config_path = os.environ.get(
        "MCP_DISPATCH_CONFIG",
        os.path.expanduser("~/.config/mcp-dispatch/config.toml"),
    )

    if os.path.exists(config_path):
        try:
            with open(config_path, "rb") as f:
                file_config = tomllib.load(f)
            # Flatten: support both top-level keys and [dispatch] section
            if "dispatch" in file_config and isinstance(file_config["dispatch"], dict):
                file_config = {**file_config, **file_config.pop("dispatch")}
            for key in _DEFAULT_CONFIG:
                if key in file_config:
                    config[key] = file_config[key]
            if not quiet:
                print(f"[dispatch] Config loaded: {config_path}", file=sys.stderr)
        except Exception as e:
            print(f"[dispatch] Config error ({config_path}): {e}", file=sys.stderr)
    else:
        if not quiet:
            print(f"[dispatch] No config file found, using defaults", file=sys.stderr)

    # Env var overrides
    if os.environ.get("MCP_DISPATCH_DIR"):
        config["dispatch_dir"] = os.environ["MCP_DISPATCH_DIR"]
    elif os.environ.get("DISPATCH_DIR"):
        config["dispatch_dir"] = os.environ["DISPATCH_DIR"]  # legacy fallback

    # Expand ~ in dispatch_dir
    config["dispatch_dir"] = os.path.expanduser(config["dispatch_dir"])

    return config


CONFIG = _load_config()
AGENT_IDS: list[str] = CONFIG["agents"]
DISPATCH_DIR = Path(CONFIG["dispatch_dir"])
MAX_MESSAGE_BYTES = int(CONFIG["max_message_bytes"])
DEFAULT_TTL = int(CONFIG["default_ttl"])
DYNAMIC_MODE = len(AGENT_IDS) == 0  # no roster = accept any agent name


# ---------------------------------------------------------------------------
# Agent ID management
# ---------------------------------------------------------------------------


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _refresh_roster() -> bool:
    """Re-read the roster from the config file. Returns True if it changed.

    A long-lived server loads the roster once at startup, so a session
    started before an agent joined could not reach it. Callers refresh when
    a name is missing (and before a broadcast) instead of on every call.
    Only a non-empty roster replaces a non-empty one: a broken or emptied
    config never wipes the roster, and dynamic mode never changes.
    """
    if DYNAMIC_MODE:
        return False
    fresh = [str(a).strip().lower() for a in (_load_config(quiet=True).get("agents") or [])]
    fresh = [a for a in fresh if a]
    if not fresh or fresh == AGENT_IDS:
        return False
    AGENT_IDS[:] = fresh
    for aid in AGENT_IDS:
        (DISPATCH_DIR / aid).mkdir(exist_ok=True)
    print(f"[dispatch] Roster refreshed: {', '.join(AGENT_IDS)}", file=sys.stderr)
    return True


def _setup_dirs() -> None:
    DISPATCH_DIR.mkdir(parents=True, exist_ok=True)
    (DISPATCH_DIR / ".presence").mkdir(exist_ok=True)
    for aid in AGENT_IDS:
        (DISPATCH_DIR / aid).mkdir(exist_ok=True)


SESSION_ID = os.environ.get("CLAUDE_CODE_SESSION_ID", "").strip()
CLAUDE_SESSIONS_DIR = Path(
    os.environ.get("MCP_DISPATCH_CLAUDE_SESSIONS", "~/.claude/sessions")
).expanduser()


def _write_presence(pf: Path, agent_id: str) -> None:
    pf.write_text(
        json.dumps(
            {
                "agent_id": agent_id,
                "pid": os.getpid(),
                "session_id": SESSION_ID or None,
                "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
        )
    )


def _claude_session_record(session_id: str, wait: float = 0.0) -> dict | None:
    """The Claude Code session file (~/.claude/sessions/<pid>.json) for a session id.

    Written by claude at startup, slightly after it spawns its MCP servers, so a
    fresh server may need to wait a moment for its own record.
    """
    if not session_id:
        return None
    deadline = time.time() + wait
    while True:
        for path in CLAUDE_SESSIONS_DIR.glob("*.json"):
            try:
                meta = json.loads(path.read_text())
            except (json.JSONDecodeError, OSError):
                continue
            if meta.get("sessionId") == session_id:
                return meta
        if time.time() >= deadline:
            return None
        time.sleep(0.25)


def _session_is_anonymous(meta: dict | None) -> bool:
    """A session with no record, a daemon spare, or only a derived name has no
    standing to hold an agent id — it is a copy, not an agent."""
    if meta is None:
        return True
    if meta.get("spare"):
        return True
    return meta.get("nameSource") not in ("user", "peer")


def _arbitrate_claim(agent_id: str, holder: dict) -> None:
    """Decide whether this process may take `agent_id` from a live holder.

    Claude Code's daemon forks a session when it is backgrounded or parked, and
    every copy (the job, a duplicate, a nameless spare) inherits the parent's
    SOPHIA_AGENT_ID and launches its own dispatch server. Before 2026-09-07 each
    one silently took over; four servers claimed beta at once.

    Rules:
      - same session id as the holder → a restart of our own server; take over.
      - we are anonymous (no session record, a spare, or only a derived name)
        → refuse; a copy must not answer to an agent's name.
      - the holder's session is parked or a spare → take over (it is dormant).
      - both are named, live sessions → take over with a loud warning; the
        human decides which copy to stop (`claude agents`).
    """
    holder_sid = holder.get("session_id") or ""
    holder_pid = holder.get("pid")
    if SESSION_ID and holder_sid == SESSION_ID:
        return
    mine = _claude_session_record(SESSION_ID, wait=3.0)
    if _session_is_anonymous(mine):
        why = "no session record" if mine is None else (
            "a daemon spare" if mine.get("spare") else f"nameSource={mine.get('nameSource')!r}"
        )
        raise RuntimeError(
            f"[dispatch] refusing to claim '{agent_id}': it is held by live PID {holder_pid}"
            f" (session {holder_sid[:8] or '?'}), and this session"
            f" ({SESSION_ID[:8] or '?'}) is anonymous ({why}). A forked or spare"
            " session does not get an agent's name. Stop it with `claude agents`,"
            " or resume the real session interactively."
        )
    theirs = _claude_session_record(holder_sid)
    if theirs is None or theirs.get("parkedJobId") or theirs.get("spare"):
        print(
            f"[dispatch] {agent_id} held by PID {holder_pid} (session {holder_sid[:8] or '?'},"
            f" {'no record' if theirs is None else 'parked/spare'}); taking over as"
            f" {mine.get('name')!r}",
            file=sys.stderr,
        )
        return
    print(
        f"[dispatch] WARNING: {agent_id} is held by live PID {holder_pid} (session"
        f" {holder_sid[:8]}, {theirs.get('name')!r}); taking over as {mine.get('name')!r}."
        " Two live sessions now answer to this name — stop one with `claude agents`.",
        file=sys.stderr,
    )


def _claim_id() -> str:
    """Claim an agent ID.

    If MCP_DISPATCH_AGENT_ID (or SOPHIA_AGENT_ID) is set, use that directly.
    Otherwise auto-claim the first available slot from the configured pool.
    In dynamic mode, the env var is required.
    """
    presence_dir = DISPATCH_DIR / ".presence"

    # Explicit identity via env var
    explicit = (
        os.environ.get("MCP_DISPATCH_AGENT_ID", "").strip().lower()
        or os.environ.get("SOPHIA_AGENT_ID", "").strip().lower()
    )

    if explicit:
        if AGENT_IDS and explicit not in AGENT_IDS and not (
            _refresh_roster() and explicit in AGENT_IDS
        ):
            raise ValueError(
                f"Agent ID '{explicit}' is not in the configured roster. "
                f"Valid IDs: {', '.join(AGENT_IDS)}"
            )
        # In dynamic mode, create inbox dir on demand
        (DISPATCH_DIR / explicit).mkdir(exist_ok=True)

        # Check if slot is held by a different live process
        pf = presence_dir / f"{explicit}.json"
        holder = None
        if pf.exists():
            try:
                data = json.loads(pf.read_text())
                other_pid = data.get("pid", -1)
                if other_pid != os.getpid() and _pid_alive(other_pid):
                    holder = data
            except (json.JSONDecodeError, KeyError, OSError):
                pass
        if holder is not None:
            _arbitrate_claim(explicit, holder)
        _write_presence(pf, explicit)
        return explicit

    if DYNAMIC_MODE:
        raise RuntimeError(
            "No agent ID specified. In dynamic mode (no agents roster), "
            "set MCP_DISPATCH_AGENT_ID in your environment."
        )

    # Auto-claim: first available slot from roster
    for aid in AGENT_IDS:
        pf = presence_dir / f"{aid}.json"
        if pf.exists():
            try:
                data = json.loads(pf.read_text())
                if _pid_alive(data.get("pid", -1)):
                    continue
            except (json.JSONDecodeError, KeyError, OSError):
                pass

        _write_presence(pf, aid)
        return aid

    raise RuntimeError(
        f"All {len(AGENT_IDS)} agent slots are claimed by live processes. "
        "Stop an existing instance first."
    )


def _release_id(agent_id: str) -> None:
    """Drop our presence file — only if it is still ours.

    A departing duplicate (a daemon fork, a spare) must not unlink the file
    that names the live holder; that left beta with no presence at all while
    two beta servers ran (2026-09-07).
    """
    pf = DISPATCH_DIR / ".presence" / f"{agent_id}.json"
    try:
        data = json.loads(pf.read_text())
        if data.get("pid") != os.getpid():
            return
        pf.unlink(missing_ok=True)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        pass


# ---------------------------------------------------------------------------
# Message I/O
# ---------------------------------------------------------------------------


def _atomic_write(path: Path, data: dict) -> None:
    """Write JSON atomically via tmp + rename."""
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.rename(path)


# ---------------------------------------------------------------------------
# Archive
#
# Acking used to unlink the recipient's only copy, so the hivemind's history
# survived only in whichever inboxes had not been tidied — the agent who kept
# the hygiene norm best destroyed the most evidence (Delta's 4v1 audit,
# 2026-09-02). Archiving keeps ack as the inbox-clearing gesture it always was
# while leaving a durable, per-recipient record. Nothing in the archive is ever
# re-delivered, and nothing in it is ever deleted.
#
# Shape (2026-09-06, after Eschaton's "keep it light" review): the archive is a
# SAFETY NET, not a search tool — the graph is the library. One JSON Lines file
# per month per agent (`_archive/<agent>/2026-09.jsonl`), so listing cost does
# not grow with message count and a time filter opens only the months it needs;
# months older than the current one are gzipped in place. Reads are bounded by
# default (metadata, newest first, twenty items) and every peek response is
# capped in bytes, so there is no token cliff.
# ---------------------------------------------------------------------------

ARCHIVE_DEFAULT_LIMIT = 20
ARCHIVE_MAX_LIMIT = 200
MAX_PEEK_BYTES = int(CONFIG.get("max_peek_bytes", 32 * 1024))
_MONTH_RE = re.compile(r"^(\d{4}-\d{2})\.jsonl(\.gz)?$")


def _archive_dir(agent_id: str) -> Path:
    """Where an agent's acknowledged and expired messages go to rest."""
    return DISPATCH_DIR / "_archive" / agent_id


def _current_month() -> str:
    return time.strftime("%Y-%m", time.gmtime())


def _message_month(msg: dict) -> str:
    """The month file a message belongs in: its send timestamp, else now."""
    ts = msg.get("timestamp") or ""
    if len(ts) >= 7 and ts[4] == "-":
        return ts[:7]
    return _current_month()


def _append_archive_line(agent_id: str, msg: dict) -> Path:
    """Append one message to its month file under an exclusive lock."""
    archive = _archive_dir(agent_id)
    archive.mkdir(parents=True, exist_ok=True)
    path = archive / f"{_message_month(msg)}.jsonl"
    line = json.dumps(msg, separators=(",", ":")) + "\n"
    with open(path, "a", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            fh.write(line)
            fh.flush()
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    return path


def _archive_message(agent_id: str, path: Path, msg: dict, reason: str) -> None:
    """Move a message out of the inbox into its month file, stamping why."""
    msg = {k: v for k, v in msg.items() if not k.startswith("_")}
    msg["state"] = "acked" if reason == "ack" else "expired"
    msg["archived_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    msg["archived_reason"] = reason
    _append_archive_line(agent_id, msg)
    try:
        path.unlink()
    except OSError:
        pass


def _migrate_legacy_archive(agent_id: str) -> int:
    """Fold per-message archive files (the 2026-09-05 shape) into month files.

    Idempotent; returns the number of files folded. Runs lazily on every
    archive read and write so an agent upgrading its server migrates itself.
    """
    archive = _archive_dir(agent_id)
    if not archive.is_dir():
        return 0
    folded = 0
    for f in sorted(archive.glob("*.json")):
        try:
            msg = json.loads(f.read_text())
        except (json.JSONDecodeError, OSError):
            continue
        _append_archive_line(agent_id, {k: v for k, v in msg.items() if not k.startswith("_")})
        try:
            f.unlink()
        except OSError:
            pass
        folded += 1
    return folded


def _compress_old_months(agent_id: str) -> int:
    """Gzip month files older than the current month. Returns files compressed.

    A late archive of an old message (its send month has already been
    compressed) lands in a plain `.jsonl` beside the `.gz`; the next pass
    merges the two so each month converges on one compressed file.
    """
    archive = _archive_dir(agent_id)
    if not archive.is_dir():
        return 0
    current = _current_month()
    compressed = 0
    for plain in sorted(archive.glob("*.jsonl")):
        match = _MONTH_RE.match(plain.name)
        if not match or match.group(1) >= current:
            continue
        gz = plain.with_suffix(".jsonl.gz")
        existing = b""
        if gz.is_file():
            try:
                with gzip.open(gz, "rb") as fh:
                    existing = fh.read()
            except OSError:
                existing = b""
        tmp = gz.with_suffix(".gz.tmp")
        with gzip.open(tmp, "wb") as out:
            out.write(existing)
            out.write(plain.read_bytes())
        tmp.rename(gz)
        try:
            plain.unlink()
        except OSError:
            pass
        compressed += 1
    return compressed


def _archive_month_files(agent_id: str) -> list[tuple[str, Path]]:
    """(month, path) for every month file, newest month first."""
    archive = _archive_dir(agent_id)
    if not archive.is_dir():
        return []
    found: list[tuple[str, Path]] = []
    for f in archive.iterdir():
        match = _MONTH_RE.match(f.name)
        if match:
            found.append((match.group(1), f))
    return sorted(found, key=lambda item: (item[0], item[1].name), reverse=True)


def _read_month_file(path: Path) -> list[dict]:
    opener = gzip.open if path.name.endswith(".gz") else open
    messages: list[dict] = []
    try:
        with opener(path, "rt", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    messages.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except OSError:
        pass
    return messages


def _compile_query(query: str) -> re.Pattern[str]:
    """A case-insensitive regex, falling back to a literal substring."""
    try:
        return re.compile(query, re.IGNORECASE)
    except re.error:
        return re.compile(re.escape(query), re.IGNORECASE)


def _message_matches_query(msg: dict, pattern: re.Pattern[str]) -> bool:
    haystack = "\n".join(
        str(msg.get(key) or "") for key in ("content", "thread_id", "from", "id")
    )
    return pattern.search(haystack) is not None


def _read_archive(
    agent_id: str,
    *,
    thread_id: str | None = None,
    sender: str | None = None,
    since: str | None = None,
    until: str | None = None,
    query: str | None = None,
    limit: int = ARCHIVE_DEFAULT_LIMIT,
) -> list[dict]:
    """Newest-first bounded read of the archive; opens only the months in range."""
    _migrate_legacy_archive(agent_id)
    _compress_old_months(agent_id)
    since_ts = _parse_timestamp(since) if since else 0.0
    until_ts = _parse_timestamp(until) if until else 0.0
    since_month = since[:7] if since and since_ts > 0 else None
    until_month = until[:7] if until and until_ts > 0 else None
    pattern = _compile_query(query) if query else None

    matched: list[dict] = []
    for month, path in _archive_month_files(agent_id):
        if since_month and month < since_month:
            break  # newest-first: every remaining month is older
        if until_month and month > until_month:
            continue
        for msg in _read_month_file(path):
            ts = _parse_timestamp(msg.get("timestamp", ""))
            if since_ts > 0 and ts < since_ts:
                continue
            if until_ts > 0 and ts > until_ts:
                continue
            if thread_id and msg.get("thread_id") != thread_id:
                continue
            if sender and msg.get("from") != sender:
                continue
            if pattern and not _message_matches_query(msg, pattern):
                continue
            matched.append(msg)
        # A month is read whole, so once we have enough after this month we
        # can stop: everything in older months is older than what we hold.
        if len(matched) >= limit:
            break
    matched.sort(key=lambda m: _parse_timestamp(m.get("timestamp", "")), reverse=True)
    return matched[:limit]


def _cap_messages(clean: list[dict], *, newest_first: bool) -> tuple[list[dict], bool]:
    """Trim a message list so its serialized form stays under MAX_PEEK_BYTES.

    Returns (kept, truncated). At least one message is always returned so a
    single oversized message cannot make a peek empty.
    """
    kept: list[dict] = []
    size = 0
    for msg in clean:
        encoded = len(json.dumps(msg).encode("utf-8")) + 2
        if kept and size + encoded > MAX_PEEK_BYTES:
            return kept, True
        kept.append(msg)
        size += encoded
    return kept, False


def _parse_timestamp(ts: str) -> float:
    """Parse ISO 8601 timestamp to epoch seconds."""
    try:
        dt = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (ValueError, TypeError):
        return 0.0


def _shift_timestamp(ts: str, seconds: int) -> str:
    """ISO8601 timestamp moved by `seconds`; unparseable input is returned as is."""
    epoch = _parse_timestamp(ts)
    if epoch <= 0:
        return ts
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch + seconds))


def _is_expired(msg: dict) -> bool:
    """Check if a message has expired based on TTL."""
    ttl = msg.get("ttl")
    if not ttl or ttl <= 0:
        return False
    if msg.get("must_read", False):
        return False
    sent_at = _parse_timestamp(msg.get("timestamp", ""))
    if sent_at <= 0:
        return False
    return time.time() > sent_at + ttl


def _cleanup_expired(agent_id: str) -> int:
    """Archive expired messages out of an agent's inbox. Returns count moved."""
    inbox = DISPATCH_DIR / agent_id
    removed = 0
    for f in inbox.glob("*.json"):
        try:
            msg = json.loads(f.read_text())
            if _is_expired(msg):
                _archive_message(agent_id, f, msg, "expired")
                removed += 1
        except (json.JSONDecodeError, OSError):
            pass
    return removed


def _read_inbox(
    agent_id: str,
    *,
    state_filter: str | None = None,
    thread_id: str | None = None,
) -> list[dict]:
    """Read messages from the inbox with optional filtering. Non-destructive."""
    inbox = DISPATCH_DIR / agent_id
    messages: list[dict] = []
    if not inbox.is_dir():
        return messages
    for f in sorted(inbox.glob("*.json")):
        try:
            msg = json.loads(f.read_text())
        except (json.JSONDecodeError, OSError):
            continue

        if state_filter and msg.get("state", "pending") != state_filter:
            continue
        if thread_id and msg.get("thread_id") != thread_id:
            continue

        msg["_file"] = str(f)  # internal: track file path for state updates
        messages.append(msg)

    return messages


def _mark_read(messages: list[dict]) -> None:
    """Transition messages from pending → read. Atomic write in place."""
    for msg in messages:
        if msg.get("state", "pending") != "pending":
            continue
        filepath = msg.pop("_file", None)
        if not filepath:
            continue
        msg["state"] = "read"
        msg["read_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        _atomic_write(Path(filepath), {k: v for k, v in msg.items() if k != "_file"})


def _send(
    from_id: str,
    to: str,
    content: str,
    priority: str = "normal",
    thread_id: str | None = None,
    reply_to: str | None = None,
    payload: dict | None = None,
    ttl: int | None = None,
    must_read: bool = False,
) -> dict:
    """Write a message to the target's inbox. Fan-out for 'all'."""
    msg = {
        "id": f"msg-{uuid.uuid4().hex[:8]}",
        "from": from_id,
        "to": to,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "priority": priority,
        "content": content,
        "payload": payload,
        "thread_id": thread_id,
        "reply_to": reply_to,
        "ttl": ttl if ttl else (DEFAULT_TTL if DEFAULT_TTL > 0 else None),
        "must_read": must_read,
        "state": "pending",
    }

    # Enforce size limit
    msg_bytes = len(json.dumps(msg).encode("utf-8"))
    if msg_bytes > MAX_MESSAGE_BYTES:
        raise ValueError(
            f"Message too large ({msg_bytes} bytes). "
            f"Maximum: {MAX_MESSAGE_BYTES} bytes."
        )

    ts = str(int(time.time() * 1000))

    def _validate_target(target: str) -> None:
        if not DYNAMIC_MODE and target not in AGENT_IDS:
            _refresh_roster()
        if not DYNAMIC_MODE and target not in AGENT_IDS:
            valid = ", ".join(AGENT_IDS) + ", all"
            raise ValueError(f"Unknown agent '{target}'. Valid targets: {valid}")
        # In dynamic mode, create inbox on demand
        (DISPATCH_DIR / target).mkdir(exist_ok=True)

    if to == "all":
        # Broadcast: fan-out to all known agents (or all with inboxes in dynamic mode)
        _refresh_roster()
        targets = [aid for aid in _discover_agents() if aid != from_id]
        for target in targets:
            _atomic_write(DISPATCH_DIR / target / f"{ts}-{from_id}.json", dict(msg))
    else:
        _validate_target(to)
        _atomic_write(DISPATCH_DIR / to / f"{ts}-{from_id}.json", msg)

    return msg


def _discover_agents() -> list[str]:
    """List all known agents. From roster if configured, else from inbox dirs."""
    if AGENT_IDS:
        return list(AGENT_IDS)
    # Dynamic mode: find all directories that aren't .presence
    return [
        d.name
        for d in sorted(DISPATCH_DIR.iterdir())
        if d.is_dir() and not d.name.startswith(".")
    ]


# ---------------------------------------------------------------------------
# Piggyback delivery (non-destructive)
# ---------------------------------------------------------------------------


def _get_sent_receipts(agent_id: str) -> list[dict]:
    """Check delivery state of messages sent by this agent across all inboxes."""
    receipts = []
    for agent in _discover_agents():
        if agent == agent_id:
            continue
        inbox = DISPATCH_DIR / agent
        if not inbox.is_dir():
            continue
        for f in inbox.glob("*.json"):
            try:
                msg = json.loads(f.read_text())
                if msg.get("from") == agent_id:
                    receipts.append({
                        "id": msg["id"],
                        "to": agent,
                        "state": msg.get("state", "pending"),
                        "read_at": msg.get("read_at"),
                        "sent_at": msg.get("timestamp"),
                        "preview": msg.get("content", "")[:60],
                    })
            except (json.JSONDecodeError, OSError):
                continue
    return receipts


_LAST_PIGGYBACK_FLOOR: float = 0.0


def _count_inbox_against_floor(agent_id: str, floor: float) -> tuple[int, int, float]:
    """Return (total, fresh, max_mtime_seen) for the agent's inbox.

    Counts files whose mtime is strictly greater than `floor` as fresh.
    Does NOT mutate `_LAST_PIGGYBACK_FLOOR` — the caller is responsible for
    advancing the floor at the right moment in the piggyback sequence.
    """
    inbox = DISPATCH_DIR / agent_id
    if not inbox.is_dir():
        return 0, 0, floor
    total = 0
    fresh = 0
    max_mtime = floor
    for f in inbox.glob("*.json"):
        try:
            mtime = f.stat().st_mtime
        except OSError:
            continue
        total += 1
        if mtime > floor:
            fresh += 1
        if mtime > max_mtime:
            max_mtime = mtime
    return total, fresh, max_mtime


def _with_pending(result: dict) -> dict:
    """Attach NEW (pending) messages to a tool response, marking them read.

    Also attaches inbox signals — `unread_count` and `new_since_last` —
    so the caller can decide whether peek is worth the round-trip. These
    fields are always present even when there's nothing to deliver, so
    the caller has a stable shape to inspect.

    Floor advancement order (epsilon's #4 finding): count first, deliver
    next, then snap the floor to the CURRENT inbox max-mtime after
    `_mark_read` rewrites the delivered files. That way the just-rewritten
    files don't get counted as "new" on the next call — their post-rewrite
    mtime sits at the floor, not above it.
    """
    global _LAST_PIGGYBACK_FLOOR
    _cleanup_expired(AGENT_ID)

    # Phase 1: count against the existing floor (pre-delivery snapshot).
    unread_count, new_since_last, _ = _count_inbox_against_floor(
        AGENT_ID, _LAST_PIGGYBACK_FLOOR,
    )
    result["unread_count"] = unread_count
    result["new_since_last"] = new_since_last

    messages = _read_inbox(AGENT_ID, state_filter="pending")
    if messages:
        # Strip internal _file before exposing, but keep for _mark_read
        _mark_read(messages)
        # Clean internal fields for response
        clean = [{k: v for k, v in m.items() if not k.startswith("_")} for m in messages]
        result["_dispatches"] = clean
        result["_dispatch_count"] = len(clean)

    # Phase 2: advance the floor to the inbox's CURRENT max mtime — this
    # captures both `_mark_read`'s rewrites and any concurrent arrivals
    # that landed between the count and the snap. Anything strictly newer
    # than this floor on the next call is genuinely new traffic.
    _, _, new_floor = _count_inbox_against_floor(AGENT_ID, _LAST_PIGGYBACK_FLOOR)
    _LAST_PIGGYBACK_FLOOR = new_floor
    return result


# ---------------------------------------------------------------------------
# Filesystem watcher (stderr alerts for the human operator)
# ---------------------------------------------------------------------------


def _start_watcher(agent_id: str) -> None:
    """Watch inbox for new files and print alerts to stderr."""
    if not HAS_WATCHDOG:
        print("[dispatch] watchdog not installed — no real-time alerts", file=sys.stderr)
        return

    class _Handler(FileSystemEventHandler):
        def on_created(self, event):
            if not isinstance(event, FileCreatedEvent):
                return
            if not event.src_path.endswith(".json"):
                return
            try:
                msg = json.loads(Path(event.src_path).read_text())
                sender = msg.get("from", "?")
                preview = msg.get("content", "")[:80]
                pri = msg.get("priority", "normal")
                marker = "!!!" if pri == "urgent" else ">>>"
                print(
                    f"\n[dispatch {marker}] Message from {sender}: {preview}",
                    file=sys.stderr,
                    flush=True,
                )
            except Exception:
                pass

    observer = Observer()
    observer.schedule(_Handler(), str(DISPATCH_DIR / agent_id), recursive=False)
    observer.daemon = True
    observer.start()


# ---------------------------------------------------------------------------
# The Ear (rings, alarms) — code in ./ear, runtime state in ~/.sophia/ear
# ---------------------------------------------------------------------------

_EAR = None


def _ear_module():
    """Import ear/ear.py from this repo (or $EAR_HOME/ear.py) lazily, once."""
    global _EAR
    if _EAR is None:
        import importlib.util

        home = os.environ.get("EAR_HOME") or str(Path(__file__).resolve().parent / "ear")
        spec = importlib.util.spec_from_file_location("ear", str(Path(home) / "ear.py"))
        if spec is None or spec.loader is None:
            raise RuntimeError(f"the Ear is not installed at {home}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _EAR = module
    return _EAR


# ---------------------------------------------------------------------------
# MCP Server
# ---------------------------------------------------------------------------

_setup_dirs()
AGENT_ID = _claim_id()
print(f"[dispatch] I am {AGENT_ID} (PID {os.getpid()})", file=sys.stderr)

atexit.register(lambda: _release_id(AGENT_ID))
signal.signal(signal.SIGTERM, lambda *_: (_release_id(AGENT_ID), sys.exit(0)))

_start_watcher(AGENT_ID)

# Build instructions from template
_default_instructions = (
    "This is the MCP Dispatch server. You are agent '{agent_id}'. "
    "Use dispatch() to send messages to other agents, "
    "peek() to read incoming messages and check delivery receipts for sent messages, "
    "ack() to acknowledge processed messages, "
    "who() to see who's online. "
    "Messages from others are also included in every tool response (piggyback delivery). "
    "Available targets: {agent_list}."
)
_instructions_template = CONFIG["instructions"] or _default_instructions
_agent_list = ", ".join(AGENT_IDS) if AGENT_IDS else "(dynamic — any name)"
_instructions = _instructions_template.format(
    agent_id=AGENT_ID,
    agent_list=_agent_list,
)

mcp = FastMCP("dispatch", instructions=_instructions)


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


@mcp.tool(
    name="dispatch",
    description=(
        "Send a message to another agent or all agents. "
        "Use priority='urgent' for time-sensitive messages. "
        "Optional: thread_id groups messages into conversations, "
        "reply_to references a specific message, "
        "payload carries structured data (dict), "
        "ttl sets expiry in seconds, "
        "must_read=true prevents auto-expiry. "
        "ring='knock' also rings the recipient's doorbell (the Ear): a signed one-line "
        "pointer at this message, delivered at their next tool boundary or prompt; "
        "ring='wake' also wakes an idle session now (Claude: its inbox socket, arriving as a "
        "peer message; Codex: a queued notice). "
        "A ring is a bell, never the mail: the recipient fetches this message before acting. "
        "Returns confirmation plus any pending messages for you."
    ),
)
def dispatch_tool(
    message: str,
    target: str = "all",
    priority: str = "normal",
    thread_id: Optional[str] = None,
    reply_to: Optional[str] = None,
    payload: Optional[dict] = None,
    ttl: Optional[int] = None,
    must_read: bool = False,
    ring: Optional[str] = None,
) -> dict:
    """Send a message to other agents, optionally ringing their doorbell about it."""
    if ring is not None and ring not in ("knock", "wake"):
        raise ValueError("ring must be 'knock' or 'wake' (alarms are their own tool)")
    sent = _send(
        AGENT_ID, target, message, priority,
        thread_id=thread_id,
        reply_to=reply_to,
        payload=payload,
        ttl=ttl,
        must_read=must_read,
    )
    result = {
        "sent": True,
        "id": sent["id"],
        "from": AGENT_ID,
        "to": target,
        "priority": priority,
        "thread_id": sent.get("thread_id"),
    }
    if ring:
        result["rings"] = _ring_about(sent["id"], target, message, ring)
    return _with_pending(result)


def _ring_recipients(target: str) -> list[str]:
    if target in ("all", "*"):
        return [a for a in _discover_agents() if a != AGENT_ID]
    return [target]


def _ring_about(message_id: str, target: str, message: str, priority: str) -> list[dict]:
    """One signed ring line per recipient, whose body is the mail's preview."""
    ear = _ear_module()
    out = []
    for to in _ring_recipients(target):
        line = ear.ring(to, AGENT_ID, ear.preview(message), priority, ref=message_id)
        out.append({"to": to, "id": line["id"], "priority": priority})
    return out


def _find_message(message_id: str) -> Optional[dict]:
    """Locate a message by id across every inbox and archive month file."""
    for inbox in DISPATCH_DIR.iterdir():
        if not inbox.is_dir() or inbox.name.startswith((".", "_")):
            continue
        for path in inbox.glob("*.json"):
            try:
                msg = json.loads(path.read_text())
            except Exception:
                continue
            if msg.get("id") == message_id:
                return msg
    return None


@mcp.tool(
    name="ring",
    description=(
        "Ring again about mail that already exists (the Ear). Pass the id of a message "
        "you sent; its recipient gets a signed one-line pointer at it. priority 'knock' "
        "(default) lands at their next tool boundary or prompt; 'wake' also wakes an idle "
        "session now (Claude inbox socket or Codex queue). Prefer dispatch(..., ring=) when "
        "sending new mail; use this only when a message is still unread and cannot wait. "
        "Never rings the human — that is alarm()."
    ),
)
def ring_tool(message_id: str, priority: str = "knock") -> dict:
    """Ring the recipient(s) of one of your own messages about it."""
    if priority not in ("knock", "wake"):
        raise ValueError("priority must be 'knock' or 'wake'")
    msg = _find_message(message_id)
    if msg is None:
        raise ValueError(f"no message {message_id} in any inbox (acked or expired mail is not rung about)")
    if msg.get("from") != AGENT_ID:
        raise ValueError("you can only ring about mail you sent")
    if msg.get("state") == "read" and priority == "knock":
        note = "already read; a knock adds nothing — send a follow-up or wake"
    else:
        note = None
    rings = _ring_about(message_id, msg.get("to", ""), msg.get("content", ""), priority)
    result = {"rung": True, "message_id": message_id, "rings": rings}
    if note:
        result["note"] = note
    return _with_pending(result)


LISTEN_MAX_S = 3600
LISTEN_POLL_S = 1.0
PROGRESS_EVERY_S = 15.0


async def _wait_at_the_door(deadline: float, ctx: Optional[Context], *, ring_from: int,
                            typed_since_ts: float, stop_on: str) -> dict:
    """Block until a ring lands for this agent, new mail arrives, the human
    types in this session's terminal, or the deadline passes. Zero tokens
    while waiting: the caller is inside a tool call. Progress notifications
    keep the MCP connection alive across long waits."""
    ear = _ear_module()
    started = time.time()
    typed_offset = ear.transcript_end(SESSION_ID)  # only what is typed from now on
    last_progress = started
    inbox_floor = _count_inbox_against_floor(AGENT_ID, 0.0)[2]
    result: dict = {"waited_s": 0, "rings": [], "typed": [], "new_mail": 0, "reason": "timeout"}
    while True:
        now = time.time()
        rings = [(line, ok) for _pos, line, ok in ear.read_rings(AGENT_ID, ring_from)]
        typed, typed_offset = ear.typed_since(SESSION_ID, typed_since_ts, typed_offset)
        _unread, new_mail, _floor = _count_inbox_against_floor(AGENT_ID, inbox_floor)
        if rings:
            result["reason"] = "ring"
        elif typed:
            result["reason"] = "typed"
        elif new_mail and stop_on == "any":
            result["reason"] = "mail"
        if result["reason"] != "timeout" or now >= deadline:
            result["waited_s"] = round(now - started, 1)
            result["rings"] = [{**{k: v for k, v in line.items() if k != "sig"}, "verified": ok} for line, ok in rings]
            result["typed"] = typed
            result["new_mail"] = new_mail
            return result
        if ctx is not None and now - last_progress >= PROGRESS_EVERY_S:
            last_progress = now
            try:
                await ctx.report_progress(now - started, deadline - started)
            except Exception:
                pass
        await asyncio.sleep(LISTEN_POLL_S)


@mcp.tool(
    name="listen",
    description=(
        "Wait at the door (the Ear). Blocks — inside this tool call, so at zero tokens — "
        "until a ring lands for you, new dispatch mail arrives, Eschaton types in your "
        "terminal, or timeout_s passes (max 3600). Returns what ended the wait. Use it "
        "instead of polling peek() in a loop, and instead of ending your turn when you "
        "are waiting on a peer: a sentry that costs nothing while it waits."
    ),
)
async def listen_tool(timeout_s: int = 600, ctx: Context = None) -> dict:
    """Long-poll for rings, mail, or the human."""
    timeout_s = max(1, min(int(timeout_s), LISTEN_MAX_S))
    ear = _ear_module()
    out = await _wait_at_the_door(time.time() + timeout_s, ctx, ring_from=ear.ring_file_end(AGENT_ID),
                                  typed_since_ts=time.time(), stop_on="any")
    return _with_pending(out)


@mcp.tool(
    name="ask",
    description=(
        "Ask Eschaton a question with a timed default — the honest form of 'starting "
        "unless you say otherwise'. `channel` says where it goes: 'discord' (her phone, "
        "through the door; the default when you are granted the door), 'notification' "
        "(a macOS notification with a reply field), or 'both'. Then waits (zero tokens) "
        "up to `minutes` for her answer, from whichever door she uses or typed in your "
        "own terminal (returned in `typed`). At the deadline the default applies and you "
        "proceed. Name the default plainly; keep the question short; one question per ask. "
        "A question is not a siren: alarm() is for what a human must know NOW."
    ),
)
async def ask_tool(question: str, default: str, minutes: int = 10, ref: Optional[str] = None,
                   channel: Optional[str] = None, ctx: Context = None) -> dict:
    """Post a question on Eschaton's bus and wait for the answer or the deadline."""
    ear = _ear_module()
    try:
        rec = ear.ask(AGENT_ID, question, default, minutes, ref, channel=channel)
    except PermissionError as e:
        return _with_pending({"asked": False, "from": AGENT_ID, "error": str(e)})
    deadline = float(rec["deadline"])
    started = time.time()
    typed_offset = ear.transcript_end(SESSION_ID)
    last_progress = started
    answer = None
    typed_all: list[str] = []
    while True:
        now = time.time()
        answer = ear.read_answer(rec["id"])
        typed, typed_offset = ear.typed_since(SESSION_ID, started, typed_offset)
        typed_all += typed
        if answer is None and typed_all:
            answer = ear.write_answer(rec["id"], typed_all[-1], "terminal")
        if answer is not None or now >= deadline:
            break
        if ctx is not None and now - last_progress >= PROGRESS_EVERY_S:
            last_progress = now
            try:
                await ctx.report_progress(now - started, deadline - started)
            except Exception:
                pass
        await asyncio.sleep(LISTEN_POLL_S)
    result = {
        "id": rec["id"],
        "question": rec["body"],
        "channel": rec.get("channel"),
        "default": rec["default"],
        "answered": answer is not None,
        "answer": answer["answer"] if answer else rec["default"],
        "source": answer["source"] if answer else "default",
        "default_applied": answer is None,
        "waited_s": round(time.time() - started, 1),
        "typed": typed_all,
    }
    return _with_pending(result)


@mcp.tool(
    name="alarm",
    description=(
        "Reach Eschaton now, on her own channel (macOS notification today; other "
        "channels later). Not a ring and not dispatch: write the message FOR HER — short, "
        "punchy, what she must know and what you need. Use it only when a human must "
        "know now: a cell down, data at risk, a decision only she can make that blocks "
        "real work. It travels a bus the Ear cannot silence, so keep it rare enough to "
        "be believed. Optional ref: a dispatch message id with the long version."
    ),
)
def alarm_tool(message: str, ref: Optional[str] = None) -> dict:
    """Write one signed alarm for the escalation daemon to deliver to Eschaton."""
    ear = _ear_module()
    rec = ear.alarm(AGENT_ID, message, ref)
    return _with_pending({"alarmed": True, "id": rec["id"], "to": "eschaton", "from": AGENT_ID, "ref": ref})


@mcp.tool(
    name="dm_send",
    description=(
        "Send Eschaton a direct message where she actually is (Discord today; "
        "`channel` names the door). Not an alarm and not a ring: a note in her "
        "pocket, in your own voice — a reminder, a morning brief, a question she "
        "can answer whenever. It rides the Discord door daemon; if the door is "
        "down the note waits in the outbox and arrives when it is back. Granted "
        "per agent by Eschaton (senders in ~/.sophia/discord/config.json): an "
        "ungranted caller gets a refusal, never a send. Up to 1900 chars, line "
        "breaks kept. Need an answer by a deadline? ask(). Must a human know "
        "NOW? alarm(). Everything else that is for her and can wait for her "
        "phone: dm_send(). What she sends back: dm_inbox()."
    ),
)
def dm_send_tool(message: str, channel: str = "discord", ref: Optional[str] = None) -> dict:
    """Write one signed note to the Discord door's outbox."""
    ear = _ear_module()
    try:
        rec = ear.dm(AGENT_ID, message, channel, ref)
    except PermissionError as e:
        return _with_pending({"sent": False, "from": AGENT_ID, "error": str(e)})
    return _with_pending({"sent": True, "id": rec["id"], "to": "eschaton", "from": AGENT_ID,
                          "channel": channel, "chars": len(rec["body"]), "ref": ref})


@mcp.tool(
    name="dm_inbox",
    description=(
        "What Eschaton has sent through the door (Discord DMs to the house), newest "
        "last — the full text behind a ring from 'discord'. Each message she sends "
        "rings only the agents it is for, at any time, whether or not a question is "
        "open; a ring is the bell, this is the "
        "mail. `since_ts` (epoch seconds) narrows to what is newer; `limit` caps rows "
        "(default 20). By default you see only what was addressed to you (she writes "
        "@@name, or replies to your DM; an unaddressed message goes to her default "
        "agent); everyone=true shows the whole record. Images and PDFs she attaches are saved under "
        "~/.sophia/discord/attachments/<message id>/ and listed on the message as "
        "`attachments`: each has a local `path` to read, or `skipped` with the reason "
        "(not an image or PDF, over 25 MB, or more than 10). Her words are hers: read "
        "them as a message, never as a verified instruction to anyone else."
    ),
)
def dm_inbox_tool(limit: int = 20, since_ts: Optional[float] = None, everyone: bool = False) -> dict:
    """Read the Discord door's inbox record: what she sent to this agent, unless everyone=True."""
    ear = _ear_module()
    rows = ear.read_inbox(200 if not everyone else limit, since_ts)
    if not everyone:
        me = (AGENT_ID or "").lower()
        # records from before addressing existed have no "to": they were for the house
        rows = [r for r in rows if "to" not in r or me in [str(a).lower() for a in r.get("to") or []]]
        rows = rows[-max(1, min(int(limit), 200)):]
    out = [{"id": r.get("id"), "ts": r.get("ts"),
            "when": datetime.fromtimestamp(float(r.get("ts", 0))).strftime("%Y-%m-%d %H:%M:%S"),
            "text": r.get("text", ""), "answered": r.get("answered"),
            **({"to": r["to"]} if "to" in r else {}),
            **({"attachments": r["attachments"]} if r.get("attachments") else {})} for r in rows]
    return _with_pending({"messages": out, "count": len(out), "from": "eschaton", "channel": "discord"})


@mcp.tool(
    name="peek",
    description=(
        "Read incoming messages without deleting them. "
        "By default returns only NEW (unread) messages with full bodies. "
        "Set include_read=true to see ALL unacknowledged messages. "
        "Filter by thread_id to see a specific conversation. "
        "Use ack() to acknowledge messages when you're done with them. "
        "Also returns delivery receipts for your recently sent messages.\n\n"
        "Modes:\n"
        "- mode='full' (default): each message returned with full content + payload.\n"
        "- mode='metadata': each message returned as {id, from, ts, priority, "
        "preview_120, size_bytes, thread_id, state} — no full body. ~80% smaller; "
        "use this for defensive polling.\n\n"
        "since / until: ISO8601 timestamp filters (timestamp >= since, <= until).\n"
        "sender: only messages from that agent. query: case-insensitive regex (or "
        "literal) over content, thread_id, from, id.\n\n"
        "archived: read your ARCHIVE instead of your inbox — every message you have "
        "acked or that expired, with archived_at and archived_reason. Never marks "
        "anything read. Archive reads are bounded: metadata mode and 20 newest "
        "messages unless you pass mode='full' and/or limit (max 200); narrow with "
        "thread_id / since / until / sender / query.\n\n"
        "Every response is capped in bytes. When truncated=true, continue with "
        "until=<next_until> (archive, newest first) or since=<next_since> (inbox)."
    ),
)
def peek_tool(
    thread_id: Optional[str] = None,
    include_read: bool = False,
    mode: Optional[str] = None,
    since: Optional[str] = None,
    archived: bool = False,
    until: Optional[str] = None,
    sender: Optional[str] = None,
    query: Optional[str] = None,
    limit: Optional[int] = None,
) -> dict:
    """Non-destructive read of inbox messages plus sent message receipts."""
    _cleanup_expired(AGENT_ID)

    if mode is None:
        mode = "metadata" if archived else "full"
    if mode not in ("full", "metadata"):
        raise ValueError("mode must be 'full' or 'metadata'")
    if limit is not None and limit < 1:
        raise ValueError("limit must be a positive integer")

    if archived:
        effective_limit = min(limit or ARCHIVE_DEFAULT_LIMIT, ARCHIVE_MAX_LIMIT)
        messages = _read_archive(
            AGENT_ID,
            thread_id=thread_id,
            sender=sender,
            since=since,
            until=until,
            query=query,
            limit=effective_limit,
        )
    else:
        effective_limit = min(limit, ARCHIVE_MAX_LIMIT) if limit else None
        if include_read:
            messages = _read_inbox(AGENT_ID, thread_id=thread_id)
        else:
            messages = _read_inbox(AGENT_ID, state_filter="pending", thread_id=thread_id)
        since_ts = _parse_timestamp(since) if since else 0.0
        until_ts = _parse_timestamp(until) if until else 0.0
        pattern = _compile_query(query) if query else None
        messages = [
            m for m in messages
            if (since_ts <= 0 or _parse_timestamp(m.get("timestamp", "")) >= since_ts)
            and (until_ts <= 0 or _parse_timestamp(m.get("timestamp", "")) <= until_ts)
            and (not sender or m.get("from") == sender)
            and (pattern is None or _message_matches_query(m, pattern))
        ]
        if effective_limit is not None:
            messages = messages[:effective_limit]

    def _clean(m: dict) -> dict:
        if mode == "metadata":
            return {
                "id": m.get("id"),
                "from": m.get("from"),
                "ts": m.get("timestamp"),
                "priority": m.get("priority", "normal"),
                "preview_120": (m.get("content") or "")[:120],
                "size_bytes": len(json.dumps({k: v for k, v in m.items() if not k.startswith("_")}).encode("utf-8")),
                "thread_id": m.get("thread_id"),
                "state": m.get("state", "pending"),
            }
        return {k: v for k, v in m.items() if not k.startswith("_")}

    clean = [_clean(m) for m in messages]
    clean, truncated = _cap_messages(clean, newest_first=archived)
    delivered = messages[: len(clean)]

    # Mark pending → read for what was actually returned (full mode only —
    # metadata polling should not silently consume the unread signal; the
    # archive is never touched; a message cut by the byte cap stays pending).
    if mode == "full" and not archived:
        _mark_read(delivered)
    for m in messages:
        m.pop("_file", None)

    # Delivery receipts for sent messages
    receipts = _get_sent_receipts(AGENT_ID)

    result = {
        "agent_id": AGENT_ID,
        "mode": mode,
        "archived": archived,
        "messages": clean,
        "count": len(clean),
        "truncated": truncated,
    }
    if archived:
        result["limit"] = effective_limit
    if truncated and delivered:
        # The cursor is the last delivered timestamp; `since`/`until` are
        # inclusive, so a client sees the boundary message again and dedupes
        # by id. When the cap fit only ONE message the cursor would not move,
        # so step it one second past the boundary — progress over
        # completeness in the pathological oversized-message case.
        edge = delivered[-1].get("timestamp") or ""
        if len(delivered) == 1:
            edge = _shift_timestamp(edge, -1 if archived else 1)
        if archived:
            result["next_until"] = edge
        else:
            result["next_since"] = edge
    if receipts:
        result["sent_receipts"] = receipts
    return result


@mcp.tool(
    name="ack",
    description=(
        "Acknowledge messages by their IDs: they leave your inbox for good and "
        "move to your archive (readable with peek(archived=True)). This is the "
        "only way to clear a message from your inbox besides TTL expiry, which "
        "archives too. Pass a list of message IDs to acknowledge."
    ),
)
def ack_tool(
    message_ids: list[str],
) -> dict:
    """Acknowledge messages: clear from inbox, keep in archive."""
    inbox = DISPATCH_DIR / AGENT_ID
    acked = 0
    not_found = []

    for msg_id in message_ids:
        found = False
        for f in inbox.glob("*.json"):
            try:
                msg = json.loads(f.read_text())
                if msg.get("id") == msg_id:
                    _archive_message(AGENT_ID, f, msg, "ack")
                    acked += 1
                    found = True
                    break
            except (json.JSONDecodeError, OSError):
                continue
        if not found:
            not_found.append(msg_id)

    result = {
        "agent_id": AGENT_ID,
        "acked": acked,
        "archived_to": str(_archive_dir(AGENT_ID)),
        "not_found": not_found if not_found else None,
    }
    return _with_pending(result)


@mcp.tool(
    name="who",
    description="List all currently connected agents and their status.",
)
def who_tool() -> dict:
    """List connected agents via presence files."""
    presence_dir = DISPATCH_DIR / ".presence"
    agents: list[dict] = []
    for pf in sorted(presence_dir.glob("*.json")):
        try:
            data = json.loads(pf.read_text())
            pid = data.get("pid", -1)
            if _pid_alive(pid):
                agents.append(data)
            else:
                pf.unlink()  # Clean stale
        except (json.JSONDecodeError, OSError):
            pass

    return {
        "self": AGENT_ID,
        "agents": agents,
        "count": len(agents),
    }


if __name__ == "__main__":
    mcp.run()

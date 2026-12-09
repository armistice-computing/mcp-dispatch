#!/usr/bin/env python3
"""The Discord door — Eschaton's second channel (Beta, 2026-09-19; part of the Ear).

Design of record: graph doc beta-discord-gateway-v0-plan-2026-09-19. The Ear
already has her channel: alarm() and ask() write signed files to the escalation
bus and a separate daemon delivers them by macOS notification. This is the
other channel that daemon's own description promised: a Discord bot that DMs
her, and reads what she DMs back. Three kinds of message reach her, no more:

  dm      a note in an agent's voice (ear.dm → outbox/). Discord only, no siren.
  ask     a question with a timed default, teed off the escalation bus; her
          reply here writes the same answer file the notification would.
  alarm   teed off the escalation bus; the notification still fires on its own.

What she sends back is appended to inbox.jsonl (the record), answers the open
ask if there is one, and rings only the agents it is FOR with a `wake`
(her ask, 2026-09-25: every message was waking both of Beta's voices and
spending usage on the one it wasn't for). Addressing, in order:
  a reply that answers an open ask     -> the asker
  @@name anywhere in the message       -> those agents (@@all = everyone;
                                          aliases like @@beta2 in config)
  a Discord reply to an agent's DM      -> that agent
  otherwise                             -> config "default_to" (else "wake")
@@who alone asks the door for the roster: who is online, asleep but
wakeable, or offline, and who may message her. Anything not from her
Discord user id is dropped on the floor and logged. The door holds the bot
token (macOS keychain, never a file); no agent session ever sees it.

Runtime state under ~/.sophia/discord/:
  config.json      HER grant: {"user_id": <her Discord id>, "senders": [agents
                   allowed to dm], "default_to": [agents an unaddressed
                   message rings] (legacy key "wake"), "aliases": {"beta2":
                   "beta"}}
  outbox/          signed dm records written by ear.dm(); moved to delivered/
  delivered/       every record the door carried, for the log
  inbox.jsonl      one line per message she sent, newest last
  attachments/     images and PDFs she sent, one folder per Discord message id;
                   the inbox line names each saved path
  state.json       ids already carried off the escalation bus; open asks
  door.log / daemon.log

Run:  python3 ear/discord_door.py daemon
      python3 ear/discord_door.py send "one message, then exit"   (the first handshake)
      python3 ear/discord_door.py status
"""
import asyncio
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ear  # noqa: E402

DISCORD = ear.DISCORD
OUTBOX = ear.DISCORD_OUTBOX
DELIVERED = os.path.join(DISCORD, "delivered")
INBOX = os.path.join(DISCORD, "inbox.jsonl")
ATTACHMENTS = os.path.join(DISCORD, "attachments")
STATE = os.path.join(DISCORD, "state.json")
LOG = os.path.join(DISCORD, "door.log")
ESCALATION = ear.ESCALATION
ESC_DELIVERED = os.path.join(ESCALATION, "delivered")
POLL_S = 1.0
# The gateway can die while the process lives (measured 2026-09-20: the Mac
# slept, discord.py never re-established the websocket, and a morning DM was
# missed for two hours). The loop watches the client's own closed/latency state
# and exits the process when the gateway has been gone this long, so launchd
# restarts a fresh one; on every (re)connect the door backfills DMs newer than
# the last inbox line by REST, so nothing sent while it was deaf is lost.
GATEWAY_DEAD_S = 120.0
BACKFILL_LIMIT = 50
ASK_BIND_WINDOW_S = 600.0  # an unreplied-to DM answers an ask only this soon after it, with nothing said between
CHUNK = 2000  # Discord's hard limit per message
SEEN_KEEP = 2000
SENT_FROM_KEEP = 500  # which agent sent which of the door's DMs, so her reply finds its way back
ADDRESS_RE = re.compile(r"@@([A-Za-z0-9_-]+)")
DEFAULT_ALIASES = {}  # house nicknames live in config "aliases" (e.g. {"beta2": "beta"})
DISPATCH_CONFIG = os.environ.get("EAR_DISPATCH_CONFIG") or os.path.expanduser("~/.config/mcp-dispatch/config.toml")


def roster():
    """The house's agents: dispatch's configured roster (read without tomllib;
    the door's venv is Python 3.10), else whoever has a registry or presence file."""
    names = []
    try:
        with open(DISPATCH_CONFIG) as f:
            m = re.search(r"^\s*agents\s*=\s*\[(.*?)\]", f.read(), re.M | re.S)
        if m:
            names = re.findall(r"[\"']([^\"']+)[\"']", m.group(1))
    except OSError:
        pass
    if not names:
        for d in (ear.REGISTRY, ear.DISPATCH_PRESENCE):
            names += [os.path.splitext(n)[0] for n in sorted(os.listdir(d))] if os.path.isdir(d) else []
    out = []
    for n in names:
        n = n.strip().lower()
        if n and n not in out:
            out.append(n)
    return out


def parse_address(text, known, aliases):
    """@@tokens in her message -> (recipients, unknown names, asked for who, text without tokens)."""
    to, unknown, who = [], [], False
    for tok in ADDRESS_RE.findall(text or ""):
        name = aliases.get(tok.lower(), tok.lower())
        if name == "who":
            who = True
        elif name == "all":
            to += known
        elif name in known:
            to.append(name)
        else:
            unknown.append(tok)
    stripped = " ".join(ADDRESS_RE.sub(" ", text or "").split())
    return list(dict.fromkeys(to)), unknown, who, stripped


def _alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except Exception:
        return False


def agent_status(agent):
    """How reachable one agent is right now, in her words, not ours."""
    pr = ear.presence(agent) or {}
    if pr.get("pid") and _alive(pr["pid"]):
        return "online"
    try:
        with open(os.path.join(ear.REGISTRY, f"{agent}.json")) as f:
            reg = json.load(f)
    except Exception:
        reg = {}
    if reg.get("harness") == "codex" and reg.get("thread"):
        return "asleep (a message wakes it)"
    if reg.get("sleeper"):
        return "asleep (a message wakes it" + (f", on {reg['model']}" if reg.get("model") else "") + ")"
    return "offline (the message waits for its next session)"
# What she may hand the house through the door (her ask, 2026-09-22): images
# and PDFs, from her only, bounded. SVG is left out on purpose: it is a script
# container wearing an image's name.
ATTACH_MAX_BYTES = 25 * 1024 * 1024
ATTACH_MAX_COUNT = 10
ATTACH_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".heif", ".tif", ".tiff", ".bmp", ".pdf"}
TOKEN_ACCOUNT, TOKEN_SERVICE = "sophia", "sophia-discord-bot"
NO_TOKEN_RETRY_S = 60.0


def log(msg):
    try:
        os.makedirs(DISCORD, exist_ok=True)
        with open(LOG, "a") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except OSError:
        pass


def token():
    """The bot token: an env override for tests, else the login keychain
    (`security add-generic-password -a sophia -s sophia-discord-bot -w …`).
    Never a file under this tree."""
    env = os.environ.get("EAR_DISCORD_TOKEN", "").strip()
    if env:
        return env
    if sys.platform.startswith("linux"):
        # libsecret (GNOME Keyring, KWallet): secret-tool store --label=... service sophia-discord-bot account sophia
        try:
            out = subprocess.run(["secret-tool", "lookup", "service", TOKEN_SERVICE, "account", TOKEN_ACCOUNT],
                                 capture_output=True, text=True, timeout=15)
            return out.stdout.strip() if out.returncode == 0 else ""
        except Exception:
            return ""
    try:
        out = subprocess.run(["/usr/bin/security", "find-generic-password", "-a", TOKEN_ACCOUNT,
                              "-s", TOKEN_SERVICE, "-w"], capture_output=True, text=True, timeout=15)
        return out.stdout.strip() if out.returncode == 0 else ""
    except Exception:
        return ""


def load_state():
    """The door's memory of what it carried. A door with NO state file is new:
    it must not replay every alarm and ask already sitting in the escalation
    daemon's delivered/ (measured 2026-09-19: a fresh door re-sent a morning
    alarm to her phone). `primed` says the first pass has marked history."""
    try:
        with open(STATE) as f:
            st = json.load(f)
        if not isinstance(st, dict):
            raise ValueError
    except Exception:
        st = {"primed": False}
    st.setdefault("seen", [])
    st.setdefault("asks", {})
    st.setdefault("primed", True)
    return st


def save_state(st):
    os.makedirs(DISCORD, exist_ok=True)
    st["seen"] = st["seen"][-SEEN_KEEP:]
    tmp = STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f)
    os.replace(tmp, STATE)


def chunks(text, size=CHUNK):
    """Split at line breaks under the limit; a single line longer than the
    limit is cut hard."""
    out = []
    rest = str(text or "")
    while len(rest) > size:
        cut = rest.rfind("\n", 0, size)
        if cut <= 0:
            cut = size
        out.append(rest[:cut].rstrip("\n"))
        rest = rest[cut:].lstrip("\n")
    if rest or not out:
        out.append(rest)
    return out


def _verified(rec):
    """Strip the bus's own extras before checking the signature (same rule as
    the escalation daemon)."""
    extra = {"kind", "channel", "default", "minutes", "deadline"}
    return ear.verify({k: v for k, v in rec.items() if k not in extra})


class Door:
    """The part with no Discord in it, so it can be tested with a fake sender.
    `send` is an async callable taking one string (chunking happens here)."""

    def __init__(self, send, cfg=None, now=None):
        self._send = send
        self.cfg = ear.discord_config() if cfg is None else cfg
        self.now = now or time.time
        self.state = load_state()
        self._locks = {}

    def _inbound_lock(self):
        """One lock per event loop. Live delivery and a reconnect backfill are
        separate tasks; without this both can pass the duplicate check before
        either writes the inbox line (angel review, 2026-09-23)."""
        loop = asyncio.get_running_loop()
        lock = self._locks.get(id(loop))
        if lock is None:
            self._locks = {id(loop): asyncio.Lock()}
            lock = self._locks[id(loop)]
        return lock

    # ---- rendering -----------------------------------------------------
    def render(self, rec, verified):
        who = rec.get("from", "?")
        tag = "" if verified else " (UNVERIFIED)"
        kind = rec.get("kind")
        body = rec.get("body", "")
        if kind == "dm":
            senders = [str(s).lower() for s in (self.cfg.get("senders") or [])]
            solo = senders == [str(who).lower()]
            return body if (solo and verified) else f"**{who}{tag}**\n{body}"
        if kind == "ask":
            # Her rule (2026-09-23): she answers by Discord's reply-to, so the
            # message says so up front, with the clock time the default lands.
            try:
                until = time.strftime("%H:%M", time.localtime(float(rec["deadline"])))
            except Exception:
                until = None
            when = f"by {until} ({rec.get('minutes', '?')} min)" if until else f"within {rec.get('minutes', '?')} min"
            also = "" if rec.get("channel") == "discord" else " (or in the Mac notification)"
            return (f"❓ **QUESTION from {who}{tag}** — reply to this message to answer{also}\n{body}\n"
                    f"_if no answer {when}: “{rec.get('default', '')}”_")
        return f"🔔 **alarm from {who}{tag}**\n{body}"

    async def send(self, text):
        """Send, and return the Discord message id of the LAST part when the
        sender gives one back (the daemon's does; tests' fake may not)."""
        last = None
        for part in chunks(text):
            sent = await self._send(part)
            last = getattr(sent, "id", None)
        return last

    # ---- outbound ------------------------------------------------------
    async def drain_outbox(self):
        carried = 0
        os.makedirs(DELIVERED, exist_ok=True)
        for path in sorted(glob.glob(os.path.join(OUTBOX, "*.json"))):
            try:
                with open(path) as f:
                    rec = json.load(f)
            except Exception as e:
                log(f"unreadable {os.path.basename(path)}: {e!r}")
                continue
            verified = _verified(rec)
            if not verified:
                log(f"REFUSED unverified dm {rec.get('id', '?')} from {rec.get('from', '?')}")
                shutil.move(path, os.path.join(DELIVERED, os.path.basename(path)))
                continue
            if not ear.dm_granted(rec.get("from", ""), self.cfg):
                # the grant can change after the file was written; the door is the last check
                log(f"REFUSED dm {rec.get('id', '?')}: {rec.get('from', '?')} is not in the grant")
                shutil.move(path, os.path.join(DELIVERED, os.path.basename(path)))
                continue
            try:
                sent_id = await self.send(self.render(rec, True))
            except Exception as e:
                log(f"FAILED dm {rec.get('id', '?')}: {e!r} (left in outbox)")
                return carried
            if sent_id is not None:
                sf = self.state.setdefault("sent_from", {})
                sf[str(sent_id)] = rec.get("from")
                for k in list(sf)[:-SENT_FROM_KEEP]:
                    sf.pop(k, None)
            shutil.move(path, os.path.join(DELIVERED, os.path.basename(path)))
            log(f"carried dm {rec['id']} from {rec.get('from', '?')} ({len(rec.get('body', ''))} chars)")
            carried += 1
        return carried

    def _bus_paths(self):
        return sorted(glob.glob(os.path.join(ESCALATION, "*.json")) + glob.glob(os.path.join(ESC_DELIVERED, "*.json")))

    def prime(self):
        """First pass of a new door: everything already on the bus is history,
        not news. Marked seen, never sent. Same rule as the Ear daemon."""
        if self.state.get("primed"):
            return 0
        seen = set(self.state["seen"])
        for path in self._bus_paths():
            try:
                with open(path) as f:
                    rid = json.load(f).get("id")
            except Exception:
                continue
            if rid:
                seen.add(rid)
        self.state["seen"] = sorted(seen)
        self.state["primed"] = True
        log(f"primed: {len(seen)} bus records treated as history")
        return len(seen)

    async def tee_escalation(self):
        """Alarms and asks reach Discord too. Read both the pending directory
        and the escalation daemon's delivered/ so a file that daemon moved
        before we saw it is still carried once (ids dedupe). The notification
        path is untouched: this is a tee, not a replacement."""
        self.prime()
        carried = 0
        seen = set(self.state["seen"])
        paths = self._bus_paths()
        for path in paths:
            try:
                with open(path) as f:
                    rec = json.load(f)
            except Exception:
                continue
            rid = rec.get("id")
            if not rid or rid in seen:
                continue
            kind = rec.get("kind")
            if kind not in ("ask", "alarm"):
                continue
            verified = _verified(rec)
            if not verified:
                log(f"skipped unverified {kind} {rid}")
                seen.add(rid)
                continue
            if kind == "ask" and float(rec.get("deadline", 0)) <= self.now():
                seen.add(rid)  # already decided by its default; never ask a dead question
                continue
            if kind == "ask" and rec.get("channel", "both") == "notification":
                seen.add(rid)  # hers to answer on the Mac; the phone stays quiet
                continue
            try:
                sent_id = await self.send(self.render(rec, True))
            except Exception as e:
                log(f"FAILED {kind} {rid}: {e!r} (will retry)")
                break
            seen.add(rid)
            if kind == "ask":
                self.state["asks"][rid] = {"from": rec.get("from"), "deadline": rec.get("deadline"),
                                           "default": rec.get("default"), "body": rec.get("body", ""),
                                           "message_id": sent_id, "sent_at": self.now()}
            log(f"carried {kind} {rid} from {rec.get('from', '?')}")
            carried += 1
        self.state["seen"] = [i for i in self.state["seen"] if i in seen] + [i for i in seen if i not in self.state["seen"]]
        return carried

    def last_inbox_message_id(self):
        """The newest Discord message id the inbox holds (snowflakes sort by time)."""
        newest = 0
        try:
            with open(INBOX) as f:
                for line in f:
                    try:
                        rid = str(json.loads(line).get("id", ""))
                    except Exception:
                        continue
                    if rid.startswith("discord:") and rid[8:].isdigit():
                        newest = max(newest, int(rid[8:]))
        except FileNotFoundError:
            pass
        return newest

    def _inbox_has(self, rid):
        try:
            with open(INBOX) as f:
                return any(json.loads(l).get("id") == rid for l in f if l.strip())
        except FileNotFoundError:
            return False

    def open_ask(self):
        """The newest ask whose deadline is ahead and which nobody answered yet."""
        now = self.now()
        live = []
        for rid, a in list(self.state["asks"].items()):
            if float(a.get("deadline") or 0) <= now:
                self.state["asks"].pop(rid, None)
                continue
            if ear.read_answer(rid) is None:
                live.append((float(a.get("deadline") or 0), rid, a))
        if not live:
            return None
        live.sort()
        _, rid, a = live[-1]
        return rid, a

    def bind_ask(self, reply_to=None, now=None):
        """Which open ask, if any, her message answers (Gamma's review, 2026-09-21:
        a "lol" while "merge to main?" is open must not become the answer).
        A reply-to on the ask's own Discord message binds outright. Otherwise
        only the single open ask sent within the last ASK_BIND_WINDOW_S binds,
        and only when she has sent nothing since it went out. Anything else is
        a message, not an answer, and the ask waits for its default."""
        now = self.now() if now is None else now
        live = []
        for rid, a in list(self.state["asks"].items()):
            if float(a.get("deadline") or 0) <= now:
                self.state["asks"].pop(rid, None)
                continue
            if ear.read_answer(rid) is None:
                live.append((rid, a))
        if not live:
            return None
        if reply_to is not None:
            for rid, a in live:
                if a.get("message_id") is not None and str(a["message_id"]) == str(reply_to):
                    return rid, a
            return None
        if len(live) != 1:
            return None
        rid, a = live[0]
        sent_at = float(a.get("sent_at") or 0)
        if not sent_at or now - sent_at > ASK_BIND_WINDOW_S:
            return None
        if self._last_inbox_ts() > sent_at:
            return None  # she has said something else since; do not guess
        return rid, a

    def _last_inbox_ts(self):
        last = 0.0
        try:
            with open(INBOX) as f:
                for line in f:
                    try:
                        last = max(last, float(json.loads(line).get("ts", 0)))
                    except Exception:
                        continue
        except FileNotFoundError:
            pass
        return last

    # ---- addressing ----------------------------------------------------
    def aliases(self):
        al = dict(DEFAULT_ALIASES)
        al.update({str(k).lower(): str(v).lower() for k, v in (self.cfg.get("aliases") or {}).items()})
        return al

    def default_to(self):
        return [str(a).lower() for a in (self.cfg.get("default_to") or self.cfg.get("wake") or [])]

    def who_text(self):
        known = roster()
        senders = [str(s).lower() for s in (self.cfg.get("senders") or [])]
        default = self.default_to()
        lines = ["**who's in the house**"]
        for a in known:
            tags = []
            if a in default:
                tags.append("default")
            if a in senders:
                tags.append("can message you")
            lines.append(f"• **{a}**: {agent_status(a)}" + (f"  _({', '.join(tags)})_" if tags else ""))
        al = {k: v for k, v in self.aliases().items() if v in known}
        if al:
            lines.append("aliases: " + ", ".join(f"@@{k} → {v}" for k, v in sorted(al.items())))
        lines.append("_@@name to address someone, @@all for everyone, or reply to an agent's DM to answer them. "
                     "No address goes to " + (", ".join(default) or "nobody") + "._")
        return "\n".join(lines)

    # ---- attachments ---------------------------------------------------
    async def save_attachments(self, attachments, message_id):
        """Save the images and PDFs on one of her messages under
        attachments/<message_id>/. Each attachment only needs .filename,
        .size, .content_type and an async .save(path), which is what
        discord.Attachment has. Returns one entry per attachment: saved ones
        carry a path, refused ones carry the reason."""
        out = []
        folder = os.path.join(ATTACHMENTS, str(message_id if message_id is not None else int(self.now() * 1000)))
        for i, att in enumerate(list(attachments or [])):
            name = getattr(att, "filename", "") or "file"
            size = int(getattr(att, "size", 0) or 0)
            ctype = (getattr(att, "content_type", "") or "").split(";")[0].strip().lower()
            entry = {"name": name, "type": ctype or None, "size": size}
            reason = attachment_refusal(name, ctype, size, i)
            if reason:
                entry["skipped"] = reason
                log(f"attachment {name!r} skipped: {reason}")
                out.append(entry)
                continue
            path = os.path.join(folder, f"{i + 1:02d}-{safe_filename(name)}")
            part = path + ".part"
            try:
                os.makedirs(folder, exist_ok=True)
                await att.save(part)
                if os.path.getsize(part) > ATTACH_MAX_BYTES:
                    raise ValueError("larger than the limit once downloaded")
                os.replace(part, path)
                entry["path"] = path
                log(f"attachment saved: {path} ({size} bytes)")
            except Exception as e:
                try:
                    os.remove(part)
                except OSError:
                    pass
                entry["skipped"] = f"save failed: {e!r}"[:200]
                log(f"attachment {name!r} failed: {e!r}")
            out.append(entry)
        return out

    # ---- inbound -------------------------------------------------------
    async def inbound(self, author_id, text, message_id=None, sent_at=None, reply_to=None, attachments=None):
        """One message from Discord. Only hers counts; it is recorded (with any
        images or PDFs saved beside the inbox), answers the open ask it is
        bound to (see bind_ask), and wakes the agents she named."""
        owner = str(self.cfg.get("user_id") or "")
        if not owner or str(author_id) != owner:
            log(f"dropped message from {author_id} (not the owner)")
            return {"accepted": False}
        text = str(text or "").strip()
        attachments = list(attachments or [])
        if not text and not attachments:
            return {"accepted": False}
        async with self._inbound_lock():
            return await self._inbound_owned(text, message_id, sent_at, reply_to, attachments)

    async def _inbound_owned(self, text, message_id, sent_at, reply_to, attachments):
        """inbound() after the owner check, under the inbound lock."""
        if message_id is not None and int(message_id) <= self.last_inbox_message_id() and self._inbox_has(f"discord:{message_id}"):
            return {"accepted": False, "duplicate": True}  # live delivery and a reconnect backfill can overlap
        # A backfilled message keeps the time she SENT it, so order inside a
        # backfill is hers, not the door's (measured 2026-09-20: identical ts).
        ts = round(float(sent_at) if sent_at is not None else self.now(), 3)
        rec = {"id": f"discord:{message_id}" if message_id is not None else f"discord:{int(self.now() * 1000)}",
               "ts": ts, "from": "eschaton", "text": text[:4000], "answered": None}
        known = roster()
        named, unknown, wants_who, stripped = parse_address(text, known, self.aliases())
        if wants_who and not stripped and not named and not attachments:
            # a question to the door itself: answer it, record it for the backfill's
            # sake, ring nobody
            rec["to"], rec["command"] = [], "who"
            os.makedirs(DISCORD, exist_ok=True)
            with open(INBOX, "a") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            try:
                await self.send(self.who_text())
            except Exception as e:
                log(f"who reply failed: {e!r}")
            return {"accepted": True, "answered": None, "rung": [], "id": rec["id"], "attachments": [], "to": []}
        if attachments:
            # an attachment problem must never cost her the message itself
            try:
                rec["attachments"] = await self.save_attachments(attachments, message_id)
            except Exception as e:
                log(f"attachments on {rec['id']} failed as a whole: {e!r}")
                rec["attachments"] = [{"name": getattr(a, "filename", "file"), "skipped": f"save failed: {e!r}"[:200]}
                                      for a in attachments]
        # A reply-to on the question answers it, words or only a picture. A
        # picture with no words and no reply-to is never an answer.
        ask = self.bind_ask(reply_to, now=ts) if (text or reply_to is not None) else None
        if ask is not None:
            rid, a = ask
            saved = [a["path"] for a in rec.get("attachments", []) if a.get("path")]
            answer = (text + (" " if text and saved else "") +
                      ("[attached: " + ", ".join(saved) + "]" if saved else "")) or "[an attachment that could not be saved]"
            ear.write_answer(rid, answer, "discord")
            rec["answered"] = rid
            self.state["asks"].pop(rid, None)
            log(f"ask {rid} answered on Discord")
        # who it is FOR, in order: the asker it answered, whoever she @@named,
        # the agent whose DM she replied to, else the default
        if rec["answered"]:
            to = [str(ask[1].get("from") or "").lower()] + named
        elif named:
            to = named
        elif reply_to is not None and str(reply_to) in self.state.get("sent_from", {}):
            to = [str(self.state["sent_from"][str(reply_to)]).lower()]
        else:
            to = self.default_to()
        rec["to"] = [a for a in dict.fromkeys(to) if a]
        if unknown:
            rec["unknown"] = unknown
        os.makedirs(DISCORD, exist_ok=True)
        with open(INBOX, "a") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        if unknown:
            try:
                await self.send("⚠ no agent named " + ", ".join("@@" + u for u in unknown) +
                                "; this went to " + (", ".join(rec["to"]) or "nobody") + ". @@who lists everyone.")
            except Exception:
                pass
        rung = []
        for agent in rec["to"]:
            try:
                said = stripped if (named or unknown or wants_who) else text
                if rec.get("attachments"):
                    names = ", ".join(a["name"] for a in rec["attachments"] if a.get("path"))
                    note = f"[{len([a for a in rec['attachments'] if a.get('path')])} attachment(s){': ' + names if names else ''}]"
                    said = (said + " " + note).strip()
                body = ear.preview(("answered " + rec["answered"] + ": " if rec["answered"] else "Eschaton on Discord: ") + said)
                ear.ring(agent, "discord", body, "wake", ref=rec["id"])
                rung.append(agent)
            except Exception as e:
                log(f"ring {agent} failed: {e!r}")
        if rec["answered"]:
            try:
                await self.send(f"✓ that answered {self.state.get('asks', {}).get(rec['answered'], {}).get('from') or ask[1].get('from', '?')}'s question")
            except Exception:
                pass
        return {"accepted": True, "answered": rec["answered"], "rung": rung, "id": rec["id"],
                "attachments": rec.get("attachments", []), "to": rec["to"]}

    async def one_pass(self):
        n = await self.drain_outbox()
        n += await self.tee_escalation()
        save_state(self.state)
        return n


def safe_filename(name):
    """Her filename, reduced to something that cannot climb out of its folder."""
    base = os.path.basename(str(name).replace("\\", "/")) or "file"
    kept = "".join(c if (c.isalnum() or c in "._-") else "_" for c in base).lstrip(".")
    return (kept or "file")[:120]


def attachment_refusal(name, ctype, size, index):
    """Why an attachment is not saved, or None when it is."""
    if index >= ATTACH_MAX_COUNT:
        return f"more than {ATTACH_MAX_COUNT} attachments on one message"
    if size > ATTACH_MAX_BYTES:
        return f"larger than {ATTACH_MAX_BYTES // (1024 * 1024)} MB"
    ext = os.path.splitext(str(name))[1].lower()
    if ctype:
        if ctype == "image/svg+xml":
            return "SVG is not accepted"
        if not (ctype.startswith("image/") or ctype == "application/pdf"):
            return f"only images and PDFs ({ctype})"
        return None
    if ext not in ATTACH_EXTS:
        return f"only images and PDFs ({ext or 'no extension'})"
    return None


# ---- the Discord side ---------------------------------------------------

def _client(cfg):
    import discord  # only the daemon needs it; tests never import it
    intents = discord.Intents.default()  # DMs need no privileged intent
    # Gamma's review: discord.py's 60 s heartbeat timeout plus a laptop's wifi
    # power save is the usual cause of "gateway gone"; give it 120 s.
    return discord, discord.Client(intents=intents, heartbeat_timeout=120.0)


def run_daemon():
    cfg = ear.discord_config()
    if not cfg.get("user_id"):
        log(f"no user_id in {ear.DISCORD_CONFIG}; the door stays shut")
        time.sleep(NO_TOKEN_RETRY_S)
        return 2
    tok = token()
    if not tok:
        log("no bot token in the keychain; the door stays shut (retry in 60s)")
        time.sleep(NO_TOKEN_RETRY_S)
        return 2
    discord, client = _client(cfg)
    door = {"d": None}

    async def backfill(user):
        """DMs she sent while the door was deaf: everything newer than the last
        inbox line, oldest first, through the same inbound path."""
        try:
            after = door["d"].last_inbox_message_id()
            channel = user.dm_channel or await user.create_dm()
            kwargs = {"limit": BACKFILL_LIMIT, "oldest_first": True}
            if after:
                kwargs["after"] = discord.Object(id=after)
            count = 0
            async for message in channel.history(**kwargs):
                if message.author.id == user.id and (not after or message.id > after):
                    await door["d"].inbound(message.author.id, message.content, message.id, message.created_at.timestamp(),
                                            reply_to=getattr(message.reference, "message_id", None),
                                            attachments=message.attachments)
                    count += 1
            if count:
                log(f"backfilled {count} message(s) missed while the gateway was down")
        except Exception as e:
            log(f"backfill failed: {e!r}")

    @client.event
    async def on_ready():
        user = await client.fetch_user(int(cfg["user_id"]))
        if door["d"] is not None:
            log("gateway reconnected")
            await backfill(user)
            return

        async def send(text):
            return await user.send(text)

        door["d"] = Door(send, cfg)
        log(f"door open as {client.user} for user {user.id}")
        await backfill(user)

        async def loop():
            dead_since = None
            while True:
                try:
                    await door["d"].one_pass()
                except Exception as e:
                    log(f"pass failed: {e!r}")
                # discord.py reports an unhealthy socket as closed or as infinite latency
                gone = client.is_closed() or client.latency != client.latency or client.latency == float("inf")
                if gone:
                    dead_since = dead_since or time.time()
                    if time.time() - dead_since > GATEWAY_DEAD_S:
                        log(f"gateway gone for {int(time.time() - dead_since)}s; exiting so launchd restarts the door")
                        os._exit(3)
                else:
                    dead_since = None
                await asyncio.sleep(POLL_S)
        client.loop.create_task(loop())

    @client.event
    async def on_resumed():
        log("gateway session resumed")

    @client.event
    async def on_disconnect():
        # discord.py does not hand the close code here; latency and is_closed tell the rest
        log(f"gateway disconnected (closed={client.is_closed()}, latency={client.latency})")

    @client.event
    async def on_message(message):
        if door["d"] is None or client.user is None or message.author.id == client.user.id:
            return
        if message.guild is not None:
            return  # DMs only; the guild is just the room the bot has to share with her
        try:
            await door["d"].inbound(message.author.id, message.content, message.id, message.created_at.timestamp(),
                                    reply_to=getattr(message.reference, "message_id", None),
                                    attachments=message.attachments)
        except Exception as e:
            log(f"inbound failed: {e!r}")

    client.run(tok, log_handler=None)
    return 0


def run_send_once(text):
    """The first handshake: log in, DM once, exit. No state, no tee."""
    cfg = ear.discord_config()
    tok = token()
    if not cfg.get("user_id") or not tok:
        print("need config.json user_id and a keychain token", file=sys.stderr)
        return 2
    discord, client = _client(cfg)

    outcome = {"rc": 1}

    @client.event
    async def on_ready():
        try:
            user = await client.fetch_user(int(cfg["user_id"]))
            for part in chunks(text):
                await user.send(part)
            print(f"sent to {user} as {client.user}")
            outcome["rc"] = 0
        except Exception as e:  # discord.py would swallow this silently
            print(f"send failed: {e!r}", file=sys.stderr)
        finally:
            await client.close()

    client.run(tok, log_handler=None)
    return outcome["rc"]


def main(argv):
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__); return 0
    cmd, rest = argv[0], argv[1:]
    if cmd == "daemon":
        while True:
            rc = run_daemon()
            if rc == 0:
                return 0
    if cmd == "send":
        return run_send_once(" ".join(rest))
    if cmd == "status":
        st = load_state()
        print(json.dumps({"dir": DISCORD, "config": ear.discord_config(), "token": bool(token()),
                          "outbox": len(glob.glob(os.path.join(OUTBOX, "*.json"))),
                          "seen": len(st["seen"]), "open_asks": list(st["asks"])}, indent=1))
        return 0
    print(f"unknown command {cmd}", file=sys.stderr); return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

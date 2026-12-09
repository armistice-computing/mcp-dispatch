#!/usr/bin/env python3
"""The escalation bus — Eschaton's ear, on its own trust root (slice 2, 2026-09-18).

The two-bus rule (The Meta-Orchestrator — Initial Thoughts; the Ear doc):
the escalation path must not run through the coordination layer it might be
escalating about. So this is a separate launchd job with its own code path.
It watches ~/.sophia/escalation/ for files the CALLER wrote (ear.alarm() writes
the file itself; the Ear daemon is not in the path — alarms are not rings),
verifies the signature with the shared 0600 secret, and delivers to the human
through the machine's own notification center. Then it moves the file to
delivered/. The Ear daemon can be dead; an alarm still arrives — that is the
test: `launchctl bootout gui/$UID/ai.sophia.ear; ear.py ring --priority alarm …`.

Run:  python3 ear/escalation.py daemon
      python3 ear/escalation.py once
"""
import glob
import json
import os
import shutil
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ear  # noqa: E402  (only for the secret + verify; no daemon state is shared)

ESCALATION = ear.ESCALATION
DELIVERED = os.path.join(ESCALATION, "delivered")
LOG = os.path.join(ESCALATION, "escalation.log")
POLL_S = 1.0
TITLE = "Sophia · alarm"


def log(msg):
    try:
        with open(LOG, "a") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except OSError:
        pass


NOTIFIER = next((p for p in ("/opt/homebrew/bin/terminal-notifier", "/usr/local/bin/terminal-notifier")
                 if os.path.exists(p)), None)


NOTIFY_SEND = shutil.which("notify-send") if sys.platform.startswith("linux") else None


def notify(title, subtitle, text):
    """On Linux, notify-send (libnotify): no reply field, so an ask posted this
    way is answered on Discord or in the terminal. On macOS, notification center. terminal-notifier posts under its own name
    (allowed once by Eschaton in System Settings > Notifications); osascript is
    the fallback, and on macOS 15 it is silently dropped unless "Script Editor"
    has been allowed — measured 9/18, which is why the binary exists here."""
    if NOTIFY_SEND:
        try:
            out = subprocess.run([NOTIFY_SEND, "-a", "Sophia", str(title), f"{subtitle}\n{text}"],
                                 capture_output=True, text=True, timeout=15)
            return out.returncode == 0, "notify-send: " + (out.stderr or "").strip()[:140]
        except Exception as e:
            return False, repr(e)
    if NOTIFIER:
        cmd = [NOTIFIER, "-title", str(title), "-subtitle", str(subtitle), "-message", str(text),
               "-sound", "default", "-group", "sophia-alarm"]
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
            return out.returncode == 0, (out.stderr or "").strip()[:160]
        except Exception as e:
            return False, repr(e)
    def q(s):
        return str(s).replace("\\", "\\\\").replace('"', '\\"')
    script = f'display notification "{q(text)}" with title "{q(title)}" subtitle "{q(subtitle)}" sound name "Glass"'
    try:
        out = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=15)
        return out.returncode == 0, "osascript fallback: " + (out.stderr or "").strip()[:140]
    except Exception as e:
        return False, repr(e)


def ask_notification(rec):
    """Post a question with a reply field and wait (in this thread) up to the
    deadline for what Eschaton types; write the answer file. terminal-notifier
    prints the typed text, or @TIMEOUT (rc 6) when the window closes."""
    ask_id = rec.get("id", "?")
    remaining = max(5, int(float(rec.get("deadline", 0)) - time.time()))
    title = f"Sophia · question from {rec.get('from', '?')}"
    subtitle = f"default \"{rec.get('default', '')}\" in {rec.get('minutes', '?')} min — reply here"
    if NOTIFIER:
        cmd = [NOTIFIER, "-title", title, "-subtitle", subtitle, "-message", rec.get("body", ""),
               "-reply", "answer", "-timeout", str(remaining), "-sound", "default", "-group", f"sophia-ask-{ask_id}"]
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=remaining + 15)
            text = (out.stdout or "").strip()
        except Exception as e:
            log(f"ask {ask_id}: notifier failed {e!r}")
            return
        if text and text != "@TIMEOUT" and not text.startswith("@"):
            if ear.read_answer(ask_id) is None:  # the terminal may have answered first
                ear.write_answer(ask_id, text, "notification")
                log(f"ask {ask_id}: answered by notification")
            return
        log(f"ask {ask_id}: notification closed without an answer ({text or 'no output'})")
        return
    ok, err = notify(title, subtitle, rec.get("body", ""))
    log(f"ask {ask_id}: no reply field available (plain notification {'ok' if ok else err}); answer via terminal or `ear.py answer`")


def deliver(path):
    try:
        with open(path) as f:
            rec = json.load(f)
    except Exception as e:
        log(f"unreadable {os.path.basename(path)}: {e!r}")
        return False
    if rec.get("kind") == "ask":
        verified = ear.verify({k: v for k, v in rec.items() if k not in ("kind", "default", "minutes", "deadline", "channel")})
        if not verified:
            log(f"REFUSED unverified ask {rec.get('id', '?')}")
            return True  # consumed, never posted
        if rec.get("channel", "notification") == "discord":
            log(f"ask {rec.get('id', '?')} from {rec.get('from', '?')} is for the Discord door; no notification")
            return True  # consumed here so the file moves to delivered/ for the door to find
        threading.Thread(target=ask_notification, args=(rec,), daemon=True).start()
        log(f"ask {rec.get('id', '?')} from {rec.get('from', '?')} posted: {rec.get('body', '')[:80]}")
        return True
    verified = ear.verify({k: v for k, v in rec.items() if k != "kind"})
    if not verified:
        # A file dropped in the directory without the secret is not an alarm.
        # It is consumed and logged, never shown: a bus she cannot silence must
        # not be ringable by whoever can write a directory (angel-code, 9/19).
        log(f"REFUSED unverified alarm {rec.get('id', '?')} claiming from={rec.get('from', '?')}")
        return True
    who = rec.get("from", "?")
    to = rec.get("to", "?")
    body = rec.get("body", "")
    ref = f"dispatch {rec['ref']}" if rec.get("ref") else time.strftime("%H:%M", time.localtime(float(rec.get("ts") or 0)))
    ok, err = notify(f"{TITLE} from {who}", ref, body)
    log(f"{'delivered' if ok else 'FAILED'} alarm {rec.get('id', '?')} from {who} to {to} verified={verified}{' ' + err if err else ''}")
    return ok


RETRY_S = 30.0
_last_try = {}


def one_pass(now=None):
    """Deliver every alarm file; an alarm that cannot be delivered yet (no
    notification permission) stays in place and is retried every RETRY_S,
    never dropped — it is the one message that must not be lost."""
    now = now or time.time()
    os.makedirs(DELIVERED, exist_ok=True)
    for path in sorted(glob.glob(os.path.join(ESCALATION, "*.json"))):
        if now - _last_try.get(path, 0) < RETRY_S:
            continue
        _last_try[path] = now
        if deliver(path):
            _last_try.pop(path, None)
            shutil.move(path, os.path.join(DELIVERED, os.path.basename(path)))


def main(argv):
    os.makedirs(DELIVERED, exist_ok=True)
    if argv[:1] == ["once"]:
        one_pass(); return 0
    if argv[:1] == ["daemon"]:
        log(f"escalation daemon up (pid {os.getpid()})")
        while True:
            try:
                one_pass()
            except Exception as e:
                log(f"pass error: {e!r}")
            time.sleep(POLL_S)
    print(__doc__); return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

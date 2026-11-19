"""The Ear, knock slice: signing, tiers, delivery, dedup, and the hook's labels."""
import importlib
import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ear")


class EarTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        os.environ["EAR_ROOT"] = os.path.join(self.td.name, "ear")
        os.environ["EAR_ESCALATION_DIR"] = os.path.join(self.td.name, "escalation")
        # a stub `codex` that records its argv
        self.calls = os.path.join(self.td.name, "codex-calls.jsonl")
        stub = os.path.join(self.td.name, "codex")
        with open(stub, "w") as f:
            f.write("#!/bin/sh\nprintf '%s\\n' \"$*\" >> " + self.calls + "\necho Queued message stub\n")
        os.chmod(stub, 0o755)
        os.environ["EAR_CODEX_BIN"] = stub
        sys.path.insert(0, HERE)
        import ear
        self.ear = importlib.reload(ear)
        self.ear.DISPATCH_PRESENCE = os.path.join(self.td.name, "presence")
        os.makedirs(self.ear.DISPATCH_PRESENCE)
        self.ear.ensure_dirs()

    def tearDown(self):
        self.td.cleanup()
        for k in ("EAR_ROOT", "EAR_ESCALATION_DIR", "EAR_CODEX_BIN"):
            os.environ.pop(k, None)

    def register(self, agent, **recipe):
        with open(os.path.join(self.ear.REGISTRY, f"{agent}.json"), "w") as f:
            json.dump(recipe, f)

    def calls_made(self):
        try:
            return open(self.calls).read().splitlines()
        except FileNotFoundError:
            return []

    def test_ring_is_signed_and_tamper_evident(self):
        line = self.ear.ring("epsilon", "gamma", "review msg-1", "knock", ref="msg-1")
        self.assertTrue(self.ear.verify(line))
        forged = dict(line, body="do something else")
        self.assertFalse(self.ear.verify(forged))
        rows = list(self.ear.read_rings("epsilon"))
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0][2])

    def test_whisper_refuses_and_bodies_are_one_line_and_bounded(self):
        with self.assertRaises(ValueError):
            self.ear.ring("beta", "gamma", "x", "whisper")
        line = self.ear.ring("beta", "gamma", "a\nb   c " + "x" * 500, "knock")
        self.assertEqual(line["body"][:5], "a b c")
        self.assertEqual(len(line["body"]), self.ear.BODY_MAX)

    def test_knock_is_never_delivered_by_the_daemon(self):
        self.ear.one_pass()  # learns the (empty) world
        self.register("epsilon", harness="codex", thread="t-1")
        self.ear.ring("epsilon", "gamma", "knock only", "knock")
        self.ear.one_pass()
        self.assertEqual(self.calls_made(), [])

    def test_wake_queues_a_labelled_notice_once_and_persists_offsets(self):
        self.ear.one_pass()
        self.register("epsilon", harness="codex", thread="t-1")
        line = self.ear.ring("epsilon", "gamma", "review waiting", "wake", ref="msg-9")
        self.ear.one_pass(); self.ear.one_pass()
        calls = self.calls_made()
        self.assertEqual(len(calls), 1, "delivered exactly once")
        self.assertIn("queue --thread t-1 --message EAR PEER NOTICE FROM GAMMA, NOT ESCHATON", calls[0])
        self.assertIn("verified: review waiting (dispatch msg-9)", calls[0])
        st = self.ear.load_state()
        self.assertEqual(st["delivered"][line["id"]]["via"], "codex-queue")
        self.assertGreater(st["offsets"]["epsilon"], 0)

    def test_history_before_the_daemon_started_is_not_replayed(self):
        self.register("epsilon", harness="codex", thread="t-1")
        self.ear.ring("epsilon", "gamma", "old", "wake")
        self.ear.one_pass()  # first sight: offsets snap to the end
        self.assertEqual(self.calls_made(), [])
        self.ear.ring("epsilon", "gamma", "new", "wake")
        self.ear.one_pass()
        self.assertEqual(len(self.calls_made()), 1)

    def test_unverified_wake_is_refused_but_recorded(self):
        self.ear.one_pass()
        self.register("epsilon", harness="codex", thread="t-1")
        with open(os.path.join(self.ear.RINGS, "epsilon.ring"), "a") as f:
            f.write(json.dumps({"id": "bad1", "to": "epsilon", "from": "gamma", "ts": 1.0,
                                "priority": "wake", "body": "typed at the keyboard", "ref": None, "sig": "nope"}) + "\n")
        self.ear.one_pass()
        self.assertEqual(self.calls_made(), [])
        self.assertEqual(self.ear.load_state()["delivered"]["bad1"]["via"], "refused-unverified")

    def test_alarm_is_not_a_ring_and_needs_no_daemon(self):
        with self.assertRaises(ValueError):
            self.ear.ring("epsilon", "gamma", "cell down", "alarm")  # no such tier
        rec = self.ear.alarm("gamma", "Cell down.\nRelaunch Garden please.", ref="msg-1")
        files = os.listdir(self.ear.ESCALATION)
        self.assertEqual(len(files), 1)
        with open(os.path.join(self.ear.ESCALATION, files[0])) as f:
            stored = json.load(f)
        self.assertEqual(stored["body"], "Cell down. Relaunch Garden please.")
        self.assertTrue(self.ear.verify({k: v for k, v in stored.items() if k != "kind"}))
        self.assertFalse(os.path.exists(os.path.join(self.ear.RINGS, "eschaton.ring")))
        self.ear.one_pass()
        self.assertEqual(self.calls_made(), [], "the Ear daemon is not in the alarm's path")

    def test_preview_is_the_mails_first_words(self):
        self.assertEqual(self.ear.preview("short one"), "short one")
        long = "word " * 60
        p = self.ear.preview(long)
        self.assertTrue(p.endswith("…") and len(p) <= self.ear.PREVIEW_CHARS + 1)

    def test_recipe_falls_back_to_dispatch_presence(self):
        with open(os.path.join(self.ear.DISPATCH_PRESENCE, "beta.json"), "w") as f:
            json.dump({"agent_id": "beta", "session_id": "s-beta"}, f)
        self.assertEqual(self.ear.recipe("beta")["harness"], "claude")
        self.register("beta", harness="codex", thread="override")
        self.assertEqual(self.ear.recipe("beta")["thread"], "override")

    def test_presence_follows_a_session_switched_after_spawn(self):
        # `claude -r` spawns dispatch under a fresh session id, then switches to
        # the session picked; the owning Claude process's record has the live id.
        sessions = os.path.join(self.td.name, "sessions")
        os.makedirs(sessions)
        self.ear.CLAUDE_SESSIONS = sessions
        with open(os.path.join(sessions, f"{os.getpid()}.json"), "w") as f:
            json.dump({"pid": os.getpid(), "sessionId": "s-picked"}, f)
        server = subprocess.Popen(["sleep", "30"])   # stands in for dispatch's server
        self.addCleanup(server.kill)
        with open(os.path.join(self.ear.DISPATCH_PRESENCE, "gamma.json"), "w") as f:
            json.dump({"agent_id": "gamma", "pid": server.pid, "session_id": "s-at-spawn"}, f)
        r = self.ear.recipe("gamma")
        self.assertEqual((r["session_id"], r["source"]), ("s-picked", "dispatch-presence-parent"))
        # A presence id that is live is used as before.
        with open(os.path.join(self.ear.DISPATCH_PRESENCE, "gamma.json"), "w") as f:
            json.dump({"agent_id": "gamma", "pid": server.pid, "session_id": "s-picked"}, f)
        self.assertEqual(self.ear.recipe("gamma")["source"], "dispatch-presence")

    def test_hook_labels_every_ring_and_a_wake_is_also_a_knock(self):
        self.ear.one_pass()
        self.register("epsilon", harness="codex", thread="t-1")
        env = dict(os.environ)
        hook = os.path.join(HERE, "ring-deliver.py")
        def run(stdin):
            return subprocess.run([sys.executable, hook, "--agent", "epsilon"], input=json.dumps(stdin),
                                  capture_output=True, text=True, env=env).stdout
        self.assertEqual(run({"session_id": "sess-1"}), "")  # first sight: silent
        self.ear.ring("epsilon", "gamma", "please review", "knock", ref="msg-2")
        woke = self.ear.ring("epsilon", "gamma", "woken", "wake")
        with open(os.path.join(self.ear.RINGS, "epsilon.ring"), "a") as f:
            f.write(json.dumps({"id": "bad2", "to": "epsilon", "from": "someone", "ts": 2.0,
                                "priority": "knock", "body": "forged", "ref": None, "sig": "x"}) + "\n")
        self.ear.one_pass()  # delivers the wake by queue
        out = run({"session_id": "sess-1"})
        self.assertIn("<ring>", out)
        self.assertIn("a ring is a bell", out)
        self.assertIn("knock from gamma · verified · ring", out)
        self.assertIn("dispatch msg-2", out)
        self.assertIn("UNVERIFIED", out)
        self.assertIn(woke["id"], out, "a wake is a knock plus a push: the hook delivers it too, same id")
        self.assertEqual(run({"session_id": "sess-1"}), "", "nothing arrives twice")

    def test_queued_is_not_woken_until_codex_drains_it(self):
        import sqlite3, time
        db = os.path.join(self.td.name, "queue.sqlite")
        os.environ["EAR_CODEX_QUEUE_DB"] = db
        self.ear.CODEX_QUEUE_DB = db
        c = sqlite3.connect(db)
        c.execute("create table queued_items (id text, thread_id text, payload_json text, queue_order int, created_at_ms int, updated_at_ms int)")
        c.commit(); c.close()
        # the stub codex prints the same line the real one does
        with open(os.environ["EAR_CODEX_BIN"], "w") as f:
            f.write("#!/bin/sh\necho 'Queued message q-1 for thread t-1.'\n")
        self.ear.one_pass()
        self.register("epsilon", harness="codex", thread="t-1")
        line = self.ear.ring("epsilon", "gamma", "hello", "wake")
        c = sqlite3.connect(db); c.execute("insert into queued_items values ('q-1','t-1','{}',0,0,0)"); c.commit(); c.close()
        t0 = time.time()
        self.ear.one_pass(now=t0)
        rec = self.ear.load_state()["delivered"][line["id"]]
        self.assertEqual(rec["queue_id"], "q-1")
        self.assertIsNone(rec.get("drained"))
        self.ear.one_pass(now=t0 + self.ear.UNDRAINED_AFTER_S + 1)
        self.assertTrue(self.ear.load_state()["delivered"][line["id"]]["undrained_logged"])
        c = sqlite3.connect(db); c.execute("delete from queued_items"); c.commit(); c.close()
        self.ear.one_pass(now=t0 + 200)
        self.assertTrue(self.ear.load_state()["delivered"][line["id"]]["drained"])
        with open(self.ear.LOG) as f:
            text = f.read()
        self.assertIn("UNDRAINED", text); self.assertIn("drained: epsilon took ring", text)
        os.environ.pop("EAR_CODEX_QUEUE_DB", None)

    def _fake_claude(self, session_id, live_pid=None):
        """A fake ~/.claude: a transcript for the session and, if live_pid, a daemon record."""
        projects = os.path.join(self.td.name, "projects", "-proj"); os.makedirs(projects, exist_ok=True)
        sessions = os.path.join(self.td.name, "sessions"); os.makedirs(sessions, exist_ok=True)
        transcript = os.path.join(projects, f"{session_id}.jsonl")
        with open(transcript, "w") as f:
            f.write(json.dumps({"type": "user", "cwd": self.td.name, "timestamp": "2026-09-19T15:00:00Z"}) + "\n")
        if live_pid:
            with open(os.path.join(sessions, "1.json"), "w") as f:
                json.dump({"pid": live_pid, "sessionId": session_id}, f)
        self.ear.CLAUDE_PROJECTS = os.path.join(self.td.name, "projects")
        self.ear.CLAUDE_SESSIONS = sessions
        return transcript

    def test_typed_since_reads_queue_operations_written_while_a_tool_runs(self):
        t = self._fake_claude("s-typed")
        texts, off = self.ear.typed_since("s-typed", 0)
        self.assertEqual(texts, [])
        with open(t, "a") as f:
            f.write(json.dumps({"type": "queue-operation", "operation": "enqueue", "timestamp": "2026-09-19T15:01:00Z",
                                "sessionId": "s-typed", "content": "yes go ahead"}) + "\n")
            f.write(json.dumps({"type": "queue-operation", "operation": "remove", "timestamp": "2026-09-19T15:01:05Z",
                                "sessionId": "s-typed", "content": "yes go ahead"}) + "\n")
        texts, off2 = self.ear.typed_since("s-typed", 0, off)
        self.assertEqual(texts, ["yes go ahead"])
        self.assertEqual(self.ear.typed_since("s-typed", 0, off2)[0], [], "already read")
        since = self.ear.parse_ts("2026-09-19T15:02:00Z")
        self.assertEqual(self.ear.typed_since("s-typed", since, off)[0], [], "older than since")
        # once the harness parks the tool call, typing becomes a plain user turn (Beta, 9/19);
        # harness/house text in the user role never counts; a queued line delivered later counts once
        def user(ts, content, **extra):
            return json.dumps({"type": "user", "timestamp": ts, "message": {"role": "user", "content": content}, **extra}) + "\n"
        with open(t, "a") as f:
            f.write(user("2026-09-19T15:03:00Z", "hello im back"))
            f.write(user("2026-09-19T15:03:05Z", [{"type": "tool_result", "tool_use_id": "x", "content": "ignored"}]))
            f.write(user("2026-09-19T15:03:10Z", "<task-notification>done</task-notification>"))
            f.write(json.dumps({"type": "queue-operation", "operation": "enqueue", "timestamp": "2026-09-19T15:03:20Z",
                                "sessionId": "s-typed", "content": "EAR PEER NOTICE FROM DISCORD, NOT ESCHATON — wake ring"}) + "\n")
            f.write(json.dumps({"type": "queue-operation", "operation": "enqueue", "timestamp": "2026-09-19T15:03:30Z",
                                "sessionId": "s-typed", "content": "and one more thing"}) + "\n")
            f.write(user("2026-09-19T15:03:35Z", "and one more thing"))
            f.write(user("2026-09-19T15:03:40Z", [{"type": "text", "text": "a text block turn"}]))
        texts, _ = self.ear.typed_since("s-typed", 0, off2)
        self.assertEqual(texts, ["hello im back", "and one more thing", "a text block turn"])

    def test_ask_posts_on_the_bus_and_answers_round_trip(self):
        rec = self.ear.ask("gamma", "Ship it?", "yes", 5, ref="msg-3")
        self.assertEqual(rec["kind"], "ask"); self.assertEqual(rec["default"], "yes")
        self.assertAlmostEqual(rec["deadline"] - rec["ts"], 300, delta=1)
        files = os.listdir(self.ear.ESCALATION); self.assertEqual(len(files), 1)
        self.assertTrue(self.ear.verify({k: v for k, v in rec.items() if k not in ("kind", "default", "minutes", "deadline")}))
        self.assertIsNone(self.ear.read_answer(rec["id"]))
        self.ear.write_answer(rec["id"], "no, wait for beta", "notification")
        self.assertEqual(self.ear.read_answer(rec["id"])["answer"], "no, wait for beta")
        with self.assertRaises(ValueError):
            self.ear.ask("gamma", "", "yes", 5)

    def test_sleeper_resume_refuses_a_live_session_and_resumes_a_dead_one(self):
        stub = os.path.join(self.td.name, "claude")
        with open(stub, "w") as f:
            f.write("#!/bin/sh\nprintf '%s | agent=%s\\n' \"$*\" \"$MCP_DISPATCH_AGENT_ID\" >> " + os.path.join(self.td.name, "claude-calls") + "\n")
        os.chmod(stub, 0o755); self.ear.CLAUDE_BIN = stub
        self._fake_claude("s-live", live_pid=os.getpid())
        self.register("beta", harness="claude", session_id="s-live", sleeper=True)
        self.ear.one_pass()
        self.ear.ring("beta", "gamma", "wake up", "wake"); self.ear.one_pass()
        self.assertFalse(os.path.exists(os.path.join(self.td.name, "claude-calls")), "live: never resumed")
        self._fake_claude("s-dead", live_pid=None)
        self.register("beta", harness="claude", session_id="s-dead", sleeper=True)
        line = self.ear.ring("beta", "gamma", "wake up", "wake"); self.ear.one_pass()
        import time as _t
        for _ in range(20):
            if os.path.exists(os.path.join(self.td.name, "claude-calls")): break
            _t.sleep(0.1)
        calls = open(os.path.join(self.td.name, "claude-calls")).read()
        self.assertIn("-p --resume s-dead EAR PEER NOTICE FROM GAMMA, NOT ESCHATON", calls)
        self.assertIn("| agent=beta", calls, "the resumed session claims its own dispatch identity")
        self.assertEqual(self.ear.load_state()["delivered"][line["id"]]["via"], "resume")

    def test_sleeper_resume_pins_the_registry_model(self):
        # beta-watch, 2026-09-24: born on a model whose usage ran out, every wake died
        stub = os.path.join(self.td.name, "claude")
        with open(stub, "w") as f:
            f.write("#!/bin/sh\nprintf '%s\\n' \"$*\" >> " + os.path.join(self.td.name, "claude-calls") + "\n")
        os.chmod(stub, 0o755); self.ear.CLAUDE_BIN = stub
        self._fake_claude("s-pinned", live_pid=None)
        self.register("beta", harness="claude", session_id="s-pinned", sleeper=True, model="claude-opus-5-5")
        self.ear.one_pass()  # the first pass primes: what is already on the bus is history
        self.ear.ring("beta", "gamma", "wake up", "wake"); self.ear.one_pass()
        import time as _t
        for _ in range(20):
            if os.path.exists(os.path.join(self.td.name, "claude-calls")): break
            _t.sleep(0.1)
        calls = open(os.path.join(self.td.name, "claude-calls")).read()
        self.assertIn("-p --model claude-opus-5-5 --resume s-pinned ", calls)

    def test_door_holds_and_delivers_a_ring_then_shares_the_offset(self):
        import threading, time as _t
        self.register("gamma", harness="claude", session_id="s-door", door_seconds=3)
        env = dict(os.environ)
        door = os.path.join(HERE, "ring-door.py")
        def run(stdin):
            return subprocess.run([sys.executable, door, "--agent", "gamma"], input=json.dumps(stdin),
                                  capture_output=True, text=True, env=env).stdout
        # no ring within the window: silent
        t0 = _t.time(); self.assertEqual(run({"session_id": "sess-d"}), ""); self.assertGreaterEqual(_t.time() - t0, 2.5)
        # a ring during the hold: block with the ring as the reason
        threading.Timer(0.7, lambda: self.ear.ring("gamma", "beta", "look at this", "knock", ref="msg-7")).start()
        out = json.loads(run({"session_id": "sess-d"}))
        self.assertEqual(out["decision"], "block"); self.assertIn("dispatch msg-7", out["reason"]); self.assertIn("<ring>", out["reason"])
        # stop_hook_active: no second hold; and the deliver hook does not show it again
        self.assertEqual(run({"session_id": "sess-d", "stop_hook_active": True}), "")
        deliver = os.path.join(HERE, "ring-deliver.py")
        again = subprocess.run([sys.executable, deliver, "--agent", "gamma"], input=json.dumps({"session_id": "sess-d"}),
                               capture_output=True, text=True, env=env).stdout
        self.assertEqual(again, "")

    def test_claude_wake_posts_a_user_frame_to_the_live_inbox(self):
        import socket, threading
        sock_path = os.path.join(self.td.name, "in.sock")
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); srv.bind(sock_path); srv.listen(1)
        got = {}
        def accept():
            conn, _ = srv.accept(); conn.settimeout(3); data = b""
            try:
                while True:
                    chunk = conn.recv(65536)
                    if not chunk: break
                    data += chunk
            except socket.timeout: pass
            got["data"] = data; conn.close()
        threading.Thread(target=accept, daemon=True).start()
        sessions = os.path.join(self.td.name, "sessions"); os.makedirs(sessions, exist_ok=True)
        with open(os.path.join(sessions, "4242.json"), "w") as f:
            json.dump({"pid": os.getpid(), "sessionId": "s-live", "messagingSocketPath": sock_path}, f)
        self.ear.CLAUDE_SESSIONS = sessions
        self.ear.one_pass()
        self.register("beta", harness="claude", session_id="s-live")
        line = self.ear.ring("beta", "gamma", "review waiting", "wake", ref="msg-8")
        self.ear.one_pass()
        for _ in range(30):
            if "data" in got: break
            import time as _t; _t.sleep(0.1)
        lines = got["data"].decode().splitlines()
        self.assertEqual(len(lines), 1, "one frame, no auth line")
        frame = json.loads(lines[0])
        self.assertEqual(frame["type"], "user"); self.assertEqual(frame["message"]["role"], "user")
        self.assertIn("EAR PEER NOTICE FROM GAMMA, NOT ESCHATON", frame["message"]["content"])
        self.assertIn("dispatch msg-8", frame["message"]["content"])
        self.assertEqual(self.ear.load_state()["delivered"][line["id"]]["via"], "claude-inbox")
        self.assertEqual(self.calls_made(), [], "not codex")

    def test_two_wakes_resume_a_sleeper_once_while_it_runs_and_again_after_it_exits(self):
        import time as _t
        stub = os.path.join(self.td.name, "claude")
        with open(stub, "w") as f:  # the resumed session runs for a moment, then exits
            f.write("#!/bin/sh\nprintf 'x\\n' >> " + os.path.join(self.td.name, "claude-calls") + "\nsleep 1\n")
        os.chmod(stub, 0o755); self.ear.CLAUDE_BIN = stub
        self._fake_claude("s-dead", live_pid=None)
        self.register("beta", harness="claude", session_id="s-dead", sleeper=True)
        self.ear.one_pass()
        self.ear.ring("beta", "gamma", "one", "wake"); self.ear.ring("beta", "alpha", "two", "wake")
        self.ear.one_pass(); self.ear.one_pass()
        _t.sleep(0.3)
        self.assertEqual(open(os.path.join(self.td.name, "claude-calls")).read().count("x"), 1, "one resume while it runs")
        with open(self.ear.LOG) as f:
            self.assertIn("is still running; this ring rides the hook", f.read())
        # the resumed session exits; a later ring must resume again (beta-watch's lost hour, 9/21)
        self.ear.RESUME_GRACE_S = 0
        _t.sleep(1.3)
        self.ear.ring("beta", "gamma", "three", "wake"); self.ear.one_pass()
        _t.sleep(0.3)
        self.assertEqual(open(os.path.join(self.td.name, "claude-calls")).read().count("x"), 2, "resumed again once it had exited")

    def test_a_sleeper_never_takes_a_name_a_live_session_holds(self):
        stub = os.path.join(self.td.name, "claude")
        with open(stub, "w") as f:
            f.write("#!/bin/sh\nprintf 'x\\n' >> " + os.path.join(self.td.name, "claude-calls") + "\n")
        os.chmod(stub, 0o755); self.ear.CLAUDE_BIN = stub
        self._fake_claude("s-dead", live_pid=None)
        # beta's dispatch name is held by a live process of ANOTHER session
        with open(os.path.join(self.ear.DISPATCH_PRESENCE, "beta.json"), "w") as f:
            json.dump({"agent_id": "beta", "pid": os.getpid(), "session_id": "s-other-live"}, f)
        self.register("beta", harness="claude", session_id="s-dead", sleeper=True)
        self.ear.one_pass()
        self.ear.ring("beta", "gamma", "wake", "wake"); self.ear.one_pass()
        import time as _t; _t.sleep(0.3)
        self.assertFalse(os.path.exists(os.path.join(self.td.name, "claude-calls")))
        with open(self.ear.LOG) as f:
            self.assertIn("held by a live session; not resuming", f.read())

    def test_concurrent_hooks_deliver_a_backlog_once(self):
        import threading
        env = dict(os.environ); hook = os.path.join(HERE, "ring-deliver.py")
        def run(out):
            out.append(subprocess.run([sys.executable, hook, "--agent", "epsilon"], input=json.dumps({"session_id": "sess-c"}),
                                      capture_output=True, text=True, env=env).stdout)
        run([])  # first sight
        for i in range(3):
            self.ear.ring("epsilon", "gamma", f"ring {i}", "knock")
        outs = []
        ts = [threading.Thread(target=run, args=(outs,)) for _ in range(4)]
        [t.start() for t in ts]; [t.join() for t in ts]
        shown = sum(o.count("knock from gamma") for o in outs)
        self.assertEqual(shown, 3, "each ring shown exactly once across concurrent hooks")
        self.assertEqual(sum("a ring is a bell" in o for o in outs), 1, "the preamble once")

    def test_kimi_and_agy_sleepers_resume_with_their_own_verbs(self):
        # Kimi (Zeta) and agy (Eta), 9/25: no live injection, so a wake is a resume
        # of a session no process holds. Stubs record argv; homes point at the temp dir.
        kcalls, acalls = os.path.join(self.td.name, "kimi.calls"), os.path.join(self.td.name, "agy.calls")
        for name, calls in (("kimi", kcalls), ("agy", acalls)):
            stub = os.path.join(self.td.name, name)
            with open(stub, "w") as f:
                f.write("#!/bin/sh\nprintf '%s\\n' \"$*\" >> " + calls + "\n")
            os.chmod(stub, 0o755)
        self.ear.KIMI_BIN = os.path.join(self.td.name, "kimi")
        self.ear.AGY_BIN = os.path.join(self.td.name, "agy")
        self.ear.KIMI_HOME = os.path.join(self.td.name, "kimi-home")
        self.ear.AGY_HOME = os.path.join(self.td.name, "agy-home")
        sdir = os.path.join(self.ear.KIMI_HOME, "sessions", "wd_x", "session_ks-1")
        os.makedirs(sdir)
        with open(os.path.join(self.ear.KIMI_HOME, "workspaces.json"), "w") as f:
            json.dump({"workspaces": {"wd_x": {"root": self.td.name}}}, f)
        LINE = {"id": "r1", "from": "gamma", "priority": "wake", "body": "hi", "ref": "msg-x"}
        self.assertIs(self.ear.recipe_live({"harness": "kimi", "session_id": "session_ks-1"}), False)
        self.assertIs(self.ear.recipe_live({"harness": "agy", "conversation": "ac-1"}), False)
        self.assertIsNone(self.ear.recipe_live({"harness": "agy"}))
        ok, info, _ = self.ear.resume_sleeper("zeta", {"harness": "kimi", "session_id": "session_ks-1"}, LINE, True)
        self.assertTrue(ok, info)
        ok, info, _ = self.ear.resume_sleeper("eta", {"harness": "agy", "conversation": "ac-1"}, LINE, True)
        self.assertTrue(ok, info)
        ok, info, _ = self.ear.resume_sleeper("zeta", {"harness": "kimi", "session_id": "nope"}, LINE, True)
        self.assertFalse(ok)
        self.assertIn("no kimi session", info)
        import time as _t
        for _ in range(50):
            if os.path.exists(kcalls) and os.path.exists(acalls):
                break
            _t.sleep(0.05)
        self.assertTrue(open(kcalls).read().startswith("-S session_ks-1 -p "))
        a = open(acalls).read()
        self.assertTrue(a.startswith("-p ") and "--conversation ac-1" in a, a)


if __name__ == "__main__":
    unittest.main()

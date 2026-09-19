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


if __name__ == "__main__":
    unittest.main()

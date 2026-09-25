"""The Discord door: dm() grant + signing, carrying the outbox, teeing the bus,
her replies answering asks and waking agents. No Discord in these tests: the
Door takes a fake sender."""
import asyncio
import importlib
import json
import os
import sys
import tempfile
import time
import unittest

HERE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ear")


class DoorTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        os.environ["EAR_ROOT"] = os.path.join(self.td.name, "ear")
        os.environ["EAR_ESCALATION_DIR"] = os.path.join(self.td.name, "escalation")
        os.environ["EAR_DISCORD_DIR"] = os.path.join(self.td.name, "discord")
        os.environ["EAR_DISPATCH_PRESENCE"] = os.path.join(self.td.name, "presence")  # never the real house
        sys.path.insert(0, HERE)
        import ear
        import discord_door
        self.ear = importlib.reload(ear)
        self.door_mod = importlib.reload(discord_door)
        self.ear.ensure_dirs()
        self.sent = []
        self.cfg = {"user_id": "881729836371046492", "senders": ["beta"], "wake": ["beta"]}
        self.grant(self.cfg)

    def tearDown(self):
        self.td.cleanup()
        for k in ("EAR_ROOT", "EAR_ESCALATION_DIR", "EAR_DISCORD_DIR", "EAR_DISPATCH_PRESENCE"):
            os.environ.pop(k, None)

    def grant(self, cfg):
        os.makedirs(self.ear.DISCORD, exist_ok=True)
        with open(self.ear.DISCORD_CONFIG, "w") as f:
            json.dump(cfg, f)

    async def fake_send(self, text):
        self.sent.append(text)
        return type("Msg", (), {"id": 9_000_000 + len(self.sent)})()

    def door(self, **kw):
        return self.door_mod.Door(self.fake_send, cfg=kw.pop("cfg", self.cfg), **kw)

    def go(self, coro):
        return asyncio.run(coro)

    # ---- dm() ------------------------------------------------------------
    def test_dm_is_signed_bounded_keeps_lines_and_lands_in_outbox(self):
        rec = self.ear.dm("beta", "  Morning brief:\n\n\n- tour at 2   pm\n- call   Lucy  \n")
        self.assertEqual(rec["body"], "Morning brief:\n\n- tour at 2 pm\n- call Lucy")
        self.assertEqual(rec["kind"], "dm")
        self.assertEqual(rec["channel"], "discord")
        stripped = {k: v for k, v in rec.items() if k not in ("kind", "channel")}
        self.assertTrue(self.ear.verify(stripped))
        files = os.listdir(self.ear.DISCORD_OUTBOX)
        self.assertEqual(len(files), 1)
        self.assertTrue(files[0].endswith(f"-{rec['id']}.json"))
        long = self.ear.dm("beta", "x" * 5000)
        self.assertEqual(len(long["body"]), self.ear.DM_MAX)

    def test_dm_refuses_ungranted_sender_unknown_channel_and_empty(self):
        with self.assertRaises(PermissionError):
            self.ear.dm("gamma", "hello")
        with self.assertRaises(ValueError):
            self.ear.dm("beta", "hello", channel="signal")
        with self.assertRaises(ValueError):
            self.ear.dm("beta", "   \n  ")
        self.assertEqual(os.listdir(self.ear.DISCORD_OUTBOX), [])
        # no grant file at all: nothing is granted
        os.remove(self.ear.DISCORD_CONFIG)
        with self.assertRaises(PermissionError):
            self.ear.dm("beta", "hello")

    # ---- outbound --------------------------------------------------------
    def test_door_carries_outbox_in_order_and_moves_to_delivered(self):
        a = self.ear.dm("beta", "first")
        time.sleep(0.002)
        b = self.ear.dm("beta", "second")
        n = self.go(self.door().one_pass())
        self.assertEqual(n, 2)
        self.assertEqual(self.sent, ["first", "second"])  # the solo granted sender speaks bare
        self.assertEqual(os.listdir(self.ear.DISCORD_OUTBOX), [])
        delivered = sorted(os.listdir(self.door_mod.DELIVERED))
        self.assertTrue(delivered[0].endswith(f"-{a['id']}.json") and delivered[1].endswith(f"-{b['id']}.json"))

    def test_door_refuses_tampered_and_revoked_outbox_files_without_sending(self):
        rec = self.ear.dm("beta", "genuine")
        path = os.path.join(self.ear.DISCORD_OUTBOX, os.listdir(self.ear.DISCORD_OUTBOX)[0])
        rec["body"] = "forged"
        with open(path, "w") as f:
            json.dump(rec, f)
        self.go(self.door().one_pass())
        self.assertEqual(self.sent, [])
        self.assertEqual(os.listdir(self.ear.DISCORD_OUTBOX), [])  # consumed, never sent
        # a grant revoked after the note was written: the door is the last check
        self.ear.dm("beta", "written while granted")
        self.grant({"user_id": "881729836371046492", "senders": [], "wake": []})
        self.go(self.door(cfg=self.ear.discord_config()).one_pass())
        self.assertEqual(self.sent, [])

    def test_send_failure_leaves_the_note_in_the_outbox(self):
        async def broken(text):
            raise RuntimeError("gateway down")
        self.ear.dm("beta", "keep me")
        door = self.door_mod.Door(broken, cfg=self.cfg)
        self.go(door.one_pass())
        self.assertEqual(len(os.listdir(self.ear.DISCORD_OUTBOX)), 1)

    def test_multiple_granted_senders_are_named(self):
        cfg = dict(self.cfg, senders=["beta", "gamma"])
        self.grant(cfg)
        self.ear.dm("gamma", "cell is fine")
        self.go(self.door(cfg=cfg).one_pass())
        self.assertEqual(self.sent, ["**gamma**\ncell is fine"])

    def test_chunks_split_on_lines_under_the_limit(self):
        text = "\n".join(["line %03d " % i + "y" * 90 for i in range(60)])
        parts = self.door_mod.chunks(text)
        self.assertTrue(all(len(p) <= 2000 for p in parts))
        self.assertEqual("\n".join(parts), text)
        self.assertEqual(self.door_mod.chunks("z" * 4500), ["z" * 2000, "z" * 2000, "z" * 500])
        self.assertEqual(self.door_mod.chunks(""), [""])

    # ---- the tee ---------------------------------------------------------
    def test_alarms_and_asks_are_teed_once_from_pending_or_delivered(self):
        door = self.door()
        self.go(door.one_pass())  # a new door primes on an empty bus
        alarm = self.ear.alarm("gamma", "cell down")
        ask = self.ear.ask("beta", "push the tour to 3?", "no", 10)
        self.go(door.one_pass())
        self.assertEqual(len(self.sent), 2)
        self.assertIn("🔔 **alarm from gamma**\ncell down", self.sent)
        q = [s for s in self.sent if s.startswith("❓ **QUESTION from beta**")]
        self.assertEqual(len(q), 1, self.sent)
        self.assertIn("reply to this message to answer", q[0])
        self.assertIn("\npush the tour to 3?\n", q[0])
        until = time.strftime("%H:%M", time.localtime(float(ask["deadline"])))
        self.assertTrue(q[0].endswith(f"_if no answer by {until} (10 min): “no”_"), q[0])
        # the escalation daemon moves the files; a second pass carries nothing twice
        esc_delivered = os.path.join(self.ear.ESCALATION, "delivered")
        os.makedirs(esc_delivered, exist_ok=True)
        for name in os.listdir(self.ear.ESCALATION):
            if name.endswith(".json"):
                os.replace(os.path.join(self.ear.ESCALATION, name), os.path.join(esc_delivered, name))
        self.go(door.one_pass())
        self.assertEqual(len(self.sent), 2)
        # and a fresh door (restart) remembers what was carried
        self.go(self.door().one_pass())
        self.assertEqual(len(self.sent), 2)
        self.assertIn(ask["id"], self.door_mod.load_state()["asks"])
        self.assertIn(alarm["id"], self.door_mod.load_state()["seen"])

    def test_a_new_door_treats_the_existing_bus_as_history(self):
        old_alarm = self.ear.alarm("gamma", "yesterday's cell down")
        old_ask = self.ear.ask("beta", "yesterday's question?", "no", 10)
        door = self.door()  # no state file yet: new
        self.go(door.one_pass())
        self.assertEqual(self.sent, [], "history is never replayed to her phone")
        state = self.door_mod.load_state()
        self.assertTrue(state["primed"])
        self.assertIn(old_alarm["id"], state["seen"])
        self.assertIn(old_ask["id"], state["seen"])
        self.assertNotIn(old_ask["id"], state["asks"], "a historical ask is not open")
        fresh = self.ear.alarm("gamma", "today's cell down")
        self.go(door.one_pass())
        self.assertEqual(self.sent, ["🔔 **alarm from gamma**\ntoday's cell down"])
        self.assertIn(fresh["id"], self.door_mod.load_state()["seen"])

    def test_expired_and_unverified_bus_files_are_never_sent(self):
        door = self.door()
        self.go(door.one_pass())  # primed on an empty bus, so what follows is news
        rec = self.ear.ask("beta", "stale?", "yes", 1)
        path = os.path.join(self.ear.ESCALATION, [n for n in os.listdir(self.ear.ESCALATION) if n.endswith(".json")][0])
        rec["deadline"] = time.time() - 1
        with open(path, "w") as f:
            json.dump(rec, f)
        forged = self.ear.alarm("gamma", "real")
        fpath = os.path.join(self.ear.ESCALATION, [n for n in os.listdir(self.ear.ESCALATION) if forged["id"] in n][0])
        forged["body"] = "forged"
        with open(fpath, "w") as f:
            json.dump(forged, f)
        self.go(door.one_pass())
        self.assertEqual(self.sent, [])

    # ---- inbound ---------------------------------------------------------
    def test_her_reply_answers_the_open_ask_and_wakes_the_named_agents(self):
        door = self.door()
        self.go(door.one_pass())
        ask = self.ear.ask("beta", "tour at 3?", "no", 10)
        self.go(door.one_pass())
        self.sent.clear()
        out = self.go(door.inbound("881729836371046492", "yes, 3 works", message_id=777))
        self.assertTrue(out["accepted"])
        self.assertEqual(out["answered"], ask["id"])
        self.assertEqual(out["rung"], ["beta"])
        ans = self.ear.read_answer(ask["id"])
        self.assertEqual((ans["answer"], ans["source"]), ("yes, 3 works", "discord"))
        rows = list(self.ear.read_rings("beta"))
        self.assertEqual(len(rows), 1)
        line = rows[0][1]
        self.assertEqual((line["from"], line["priority"], line["ref"]), ("discord", "wake", "discord:777"))
        self.assertTrue(rows[0][2], "the door's ring is signed by the house")
        self.assertIn("answered " + ask["id"], line["body"])
        with open(self.door_mod.INBOX) as f:
            inbox = [json.loads(l) for l in f]
        self.assertEqual(inbox[0]["text"], "yes, 3 works")
        self.assertEqual(inbox[0]["answered"], ask["id"])
        self.assertTrue(self.sent and self.sent[0].startswith("✓"))
        # a second reply has no open ask: recorded and rung, nothing answered twice
        out2 = self.go(door.inbound("881729836371046492", "also buy milk", message_id=778))
        self.assertIsNone(out2["answered"])
        self.assertEqual(len(list(self.ear.read_rings("beta"))), 2)

    def test_last_inbox_message_id_is_the_newest_snowflake(self):
        door = self.door()
        self.assertEqual(door.last_inbox_message_id(), 0)
        self.go(door.inbound("881729836371046492", "one", message_id=1550000000000000001))
        self.go(door.inbound("881729836371046492", "two", message_id=1550000000000000009))
        self.go(door.inbound("881729836371046492", "three", message_id=1550000000000000005))
        self.assertEqual(door.last_inbox_message_id(), 1550000000000000009)
        # a REST-backfilled line without a numeric id does not confuse it
        with open(self.door_mod.INBOX, "a") as f:
            f.write(json.dumps({"id": "discord:rest-backfill-x", "ts": 1.0, "from": "eschaton", "text": "x"}) + "\n")
        self.assertEqual(door.last_inbox_message_id(), 1550000000000000009)

    def test_a_message_already_in_the_inbox_is_not_delivered_twice(self):
        door = self.door()
        first = self.go(door.inbound("881729836371046492", "once", message_id=1550000000000000001))
        again = self.go(door.inbound("881729836371046492", "once", message_id=1550000000000000001))
        self.assertTrue(first["accepted"])
        self.assertEqual(again, {"accepted": False, "duplicate": True})
        self.assertEqual(len(list(self.ear.read_rings("beta"))), 1, "one ring, not two")
        self.assertEqual(len(self.ear.read_inbox()), 1)

    def test_backfilled_messages_keep_the_time_she_sent_them(self):
        door = self.door()
        self.go(door.inbound("881729836371046492", "sent earlier", message_id=1550000000000000002, sent_at=1789926000.5))
        row = self.ear.read_inbox()[-1]
        self.assertEqual(row["ts"], 1789926000.5)

    def test_strangers_and_empty_messages_are_dropped(self):
        door = self.door()
        out = self.go(door.inbound("123", "hi", message_id=1))
        self.assertFalse(out["accepted"])
        out = self.go(door.inbound("881729836371046492", "   ", message_id=2))
        self.assertFalse(out["accepted"])
        self.assertFalse(os.path.exists(self.door_mod.INBOX))
        self.assertEqual(list(self.ear.read_rings("beta")), [])
        # no owner configured at all: everything is a stranger
        door = self.door(cfg={"senders": ["beta"], "wake": ["beta"]})
        out = self.go(door.inbound("881729836371046492", "hi", message_id=3))
        self.assertFalse(out["accepted"])

    # ---- attachments -----------------------------------------------------
    class FakeAttachment:
        """Just what the door uses of discord.Attachment."""
        def __init__(self, filename, content_type, data=b"x", size=None, fail=False):
            self.filename, self.content_type, self.data, self.fail = filename, content_type, data, fail
            self.size = len(data) if size is None else size
            self.saved_to = None

        async def save(self, fp):
            if self.fail:
                raise OSError("cdn went away")
            self.saved_to = fp
            with open(fp, "wb") as f:
                f.write(self.data)

    def test_her_images_and_pdfs_are_saved_and_named_in_the_inbox(self):
        door = self.door()
        A = self.FakeAttachment
        png, pdf = A("V on stage.png", "image/png", b"PNG!"), A("candidacy.pdf", "application/pdf", b"%PDF")
        out = self.go(door.inbound("881729836371046492", "for the site", message_id=777, attachments=[png, pdf]))
        self.assertTrue(out["accepted"])
        folder = os.path.join(self.door_mod.ATTACHMENTS, "777")
        self.assertEqual(sorted(os.listdir(folder)), ["01-V_on_stage.png", "02-candidacy.pdf"])
        with open(os.path.join(folder, "02-candidacy.pdf"), "rb") as f:
            self.assertEqual(f.read(), b"%PDF")
        rec = self.ear.read_inbox()[-1]
        self.assertEqual([a["path"] for a in rec["attachments"]],
                         [os.path.join(folder, "01-V_on_stage.png"), os.path.join(folder, "02-candidacy.pdf")])
        ring = list(self.ear.read_rings("beta"))[-1]
        self.assertIn("2 attachment(s)", json.dumps(ring))

    def test_a_picture_with_no_words_is_accepted_but_never_answers_an_ask(self):
        door = self.door()
        self.go(door.one_pass())
        ask = self.ear.ask("beta", "ship tonight?", "no", 10)
        self.go(door.one_pass())
        out = self.go(door.inbound("881729836371046492", "", message_id=50,
                                   attachments=[self.FakeAttachment("a.jpg", "image/jpeg")]))
        self.assertTrue(out["accepted"])
        self.assertIsNone(out["answered"])
        self.assertIsNone(self.ear.read_answer(ask["id"]))

    def test_attachments_outside_the_grant_are_skipped_with_a_reason(self):
        door = self.door()
        A = self.FakeAttachment
        big = A("huge.png", "image/png", b"x", size=self.door_mod.ATTACH_MAX_BYTES + 1)
        atts = [A("run.sh", "text/x-shellscript"), A("logo.svg", "image/svg+xml"), big,
                A("../../escape.pdf", "application/pdf", b"%PDF"), A("noext", None), A("scan.HEIC", None),
                A("gone.jpg", "image/jpeg", fail=True)]
        out = self.go(door.inbound("881729836371046492", "mixed bag", message_id=90, attachments=atts))
        got = {a["name"]: a for a in out["attachments"]}
        for name in ("run.sh", "logo.svg", "huge.png", "noext", "gone.jpg"):
            self.assertIn("skipped", got[name], name)
            self.assertNotIn("path", got[name], name)
        # a hostile filename lands inside its own folder, flattened
        esc = got["../../escape.pdf"]["path"]
        self.assertEqual(os.path.dirname(esc), os.path.join(self.door_mod.ATTACHMENTS, "90"))
        self.assertTrue(os.path.basename(esc).endswith("escape.pdf"))
        # no content type, but an image extension, is enough
        self.assertIn("path", got["scan.HEIC"])
        # a failed download leaves no half file behind
        self.assertFalse(any(f.endswith(".part") for f in os.listdir(os.path.join(self.door_mod.ATTACHMENTS, "90"))))

    def test_more_than_the_count_limit_are_skipped(self):
        door = self.door()
        n = self.door_mod.ATTACH_MAX_COUNT + 2
        atts = [self.FakeAttachment(f"p{i}.jpg", "image/jpeg") for i in range(n)]
        out = self.go(door.inbound("881729836371046492", "", message_id=91, attachments=atts))
        saved = [a for a in out["attachments"] if a.get("path")]
        self.assertEqual(len(saved), self.door_mod.ATTACH_MAX_COUNT)

    def test_strangers_attachments_are_never_downloaded(self):
        door = self.door()
        att = self.FakeAttachment("a.png", "image/png")
        out = self.go(door.inbound("123", "", message_id=92, attachments=[att]))
        self.assertFalse(out["accepted"])
        self.assertIsNone(att.saved_to)
        self.assertFalse(os.path.exists(self.door_mod.ATTACHMENTS))

    def test_a_duplicate_delivery_does_not_download_twice(self):
        door = self.door()
        first = self.FakeAttachment("a.png", "image/png")
        self.go(door.inbound("881729836371046492", "pic", message_id=93, attachments=[first]))
        again = self.FakeAttachment("a.png", "image/png")
        out = self.go(door.inbound("881729836371046492", "pic", message_id=93, attachments=[again]))
        self.assertTrue(out.get("duplicate"))
        self.assertIsNone(again.saved_to)

    def test_a_picture_sent_as_a_reply_to_a_question_answers_it(self):
        door = self.door()
        self.go(door.one_pass())
        ask = self.ear.ask("beta", "which cover?", "the first", 10)
        self.go(door.one_pass())
        sent_id = self.door_mod.load_state()["asks"][ask["id"]]["message_id"]
        out = self.go(door.inbound("881729836371046492", "", message_id=60, reply_to=sent_id,
                                   attachments=[self.FakeAttachment("cover-b.jpg", "image/jpeg")]))
        self.assertEqual(out["answered"], ask["id"])
        answer = self.ear.read_answer(ask["id"])["answer"]
        self.assertTrue(answer.startswith("[attached: ") and answer.endswith("01-cover-b.jpg]"), answer)
        # words and a picture together: both reach the asker
        ask2 = self.ear.ask("beta", "and the back?", "none", 10)
        self.go(door.one_pass())
        sent2 = self.door_mod.load_state()["asks"][ask2["id"]]["message_id"]
        self.go(door.inbound("881729836371046492", "this one", message_id=61, reply_to=sent2,
                             attachments=[self.FakeAttachment("back.png", "image/png")]))
        answer2 = self.ear.read_answer(ask2["id"])["answer"]
        self.assertTrue(answer2.startswith("this one [attached: "), answer2)

    def test_a_broken_attachment_folder_never_costs_her_the_message(self):
        # angel review 2026-09-23: a file squatting where the folder goes used to
        # throw before the inbox line was written, losing her words too
        door = self.door()
        os.makedirs(self.door_mod.ATTACHMENTS, exist_ok=True)
        with open(os.path.join(self.door_mod.ATTACHMENTS, "94"), "w") as f:
            f.write("not a folder")
        out = self.go(door.inbound("881729836371046492", "keep these words", message_id=94,
                                   attachments=[self.FakeAttachment("a.png", "image/png")]))
        self.assertTrue(out["accepted"])
        rec = self.ear.read_inbox()[-1]
        self.assertEqual(rec["text"], "keep these words")
        self.assertIn("skipped", rec["attachments"][0])
        self.assertTrue(list(self.ear.read_rings("beta")))

    def test_live_and_backfill_at_once_record_one_message(self):
        # angel review 2026-09-23: the duplicate check and the append are one step
        door = self.door()

        class Slow(self.FakeAttachment):
            async def save(self, fp):
                await asyncio.sleep(0.05)
                await super().save(fp)

        async def both():
            return await asyncio.gather(
                door.inbound("881729836371046492", "same", message_id=95, attachments=[Slow("a.png", "image/png")]),
                door.inbound("881729836371046492", "same", message_id=95, attachments=[Slow("a.png", "image/png")]))
        first, second = self.go(both())
        self.assertEqual(sorted([bool(first["accepted"]), bool(second["accepted"])]), [False, True])
        self.assertEqual(len([r for r in self.ear.read_inbox() if r["id"] == "discord:95"]), 1)
        self.assertEqual(len(list(self.ear.read_rings("beta"))), 1)

    def test_a_file_bigger_than_it_claimed_is_removed_after_download(self):
        # discord.py buffers the whole body, so this check is defense in depth, not a preflight
        door = self.door()
        liar = self.FakeAttachment("liar.png", "image/png", b"x" * (self.door_mod.ATTACH_MAX_BYTES + 1), size=100)
        out = self.go(door.inbound("881729836371046492", "", message_id=96, attachments=[liar]))
        self.assertIn("skipped", out["attachments"][0])
        self.assertEqual(os.listdir(os.path.join(self.door_mod.ATTACHMENTS, "96")), [])

    # ---- addressing (her ask, 2026-09-25) ---------------------------------
    OWNER = "881729836371046492"

    def house(self, default_to=("beta-watch",), senders=("beta", "beta-watch", "gamma")):
        cfgpath = os.path.join(self.td.name, "dispatch.toml")
        with open(cfgpath, "w") as f:
            f.write('agents = ["alpha", "beta", "gamma", "delta", "epsilon", "beta-watch"]  # a comment\n')
        self.door_mod.DISPATCH_CONFIG = cfgpath
        cfg = {"user_id": self.OWNER, "senders": list(senders), "wake": ["beta", "beta-watch"],
               "default_to": list(default_to), "aliases": {"beta2": "beta-watch"}}
        self.grant(cfg)
        return self.door(cfg=cfg)

    def rung(self, agent):
        return [line.get("body", "") for _pos, line, _v in self.ear.read_rings(agent)]

    def test_an_unaddressed_message_wakes_only_the_default_voice(self):
        door = self.house()
        out = self.go(door.inbound(self.OWNER, "gm, remind me at 3", message_id=100))
        self.assertEqual(out["to"], ["beta-watch"])
        self.assertTrue(self.rung("beta-watch"))
        self.assertEqual(self.rung("beta"), [], "the terminal voice is not woken for the phone's mail")
        self.assertEqual(self.ear.read_inbox()[-1]["to"], ["beta-watch"])

    def test_at_at_name_routes_to_exactly_those_agents_and_aliases_work(self):
        door = self.house()
        out = self.go(door.inbound(self.OWNER, "@@gamma is the ear ok? @@beta2 fyi", message_id=101))
        self.assertEqual(out["to"], ["gamma", "beta-watch"])
        self.assertTrue(any("is the ear ok? fyi" in b for b in self.rung("gamma")), self.rung("gamma"))
        self.assertEqual(self.rung("beta"), [])
        self.assertEqual(self.rung("alpha"), [])
        rec = self.ear.read_inbox()[-1]
        self.assertEqual(rec["text"], "@@gamma is the ear ok? @@beta2 fyi", "her words are recorded as written")

    def test_at_at_all_reaches_the_whole_roster(self):
        door = self.house()
        out = self.go(door.inbound(self.OWNER, "@@all dinner's ready", message_id=102))
        self.assertEqual(out["to"], ["alpha", "beta", "gamma", "delta", "epsilon", "beta-watch"])
        for a in out["to"]:
            self.assertTrue(self.rung(a), a)

    def test_at_at_who_answers_with_the_roster_and_rings_nobody(self):
        door = self.house()
        self.register_presence("gamma", os.getpid())
        out = self.go(door.inbound(self.OWNER, "@@who", message_id=103))
        self.assertEqual(out["to"], [])
        reply = self.sent[-1]
        self.assertIn("**gamma**: online", reply)
        self.assertIn("**beta-watch**", reply)
        self.assertIn("default", reply)
        self.assertIn("@@beta2 → beta-watch", reply)
        for a in ("alpha", "beta", "gamma", "beta-watch"):
            self.assertEqual(self.rung(a), [], a)
        self.assertEqual(self.ear.read_inbox()[-1]["command"], "who", "recorded, so a reconnect backfill won't answer it twice")

    def test_an_unknown_name_is_flagged_and_falls_back_to_the_default(self):
        door = self.house()
        out = self.go(door.inbound(self.OWNER, "@@zeta hello", message_id=104))
        self.assertEqual(out["to"], ["beta-watch"])
        self.assertTrue(any("no agent named @@zeta" in s for s in self.sent), self.sent)

    def test_a_reply_to_an_agents_dm_goes_back_to_that_agent(self):
        door = self.house()
        self.go(door.one_pass())
        self.ear.dm("gamma", "the ear is fixed")
        self.go(door.one_pass())
        gamma_msg = 9_000_000 + len(self.sent)  # the fake sender's id for the last message it carried
        self.assertEqual(self.door_mod.load_state()["sent_from"][str(gamma_msg)], "gamma")
        out = self.go(door.inbound(self.OWNER, "thank you!!", message_id=105, reply_to=gamma_msg))
        self.assertEqual(out["to"], ["gamma"])
        self.assertEqual(self.rung("beta-watch"), [])

    def register_presence(self, agent, pid):
        self.assertTrue(self.ear.DISPATCH_PRESENCE.startswith(self.td.name), "tests must not write real presence")
        os.makedirs(self.ear.DISPATCH_PRESENCE, exist_ok=True)
        with open(os.path.join(self.ear.DISPATCH_PRESENCE, f"{agent}.json"), "w") as f:
            json.dump({"agent_id": agent, "pid": pid}, f)

    def test_ask_channel_routes_to_the_phone_the_mac_or_both(self):
        door = self.door()
        self.go(door.one_pass())
        # granted sender: default channel is the phone
        phone = self.ear.ask("beta", "phone?", "no", 10, channel="discord")
        self.assertEqual(phone["channel"], "discord")
        self.assertEqual(self.ear.ask("beta", "default?", "no", 10)["channel"], "both")
        mac = self.ear.ask("beta", "mac?", "no", 10, channel="notification")
        both = self.ear.ask("beta", "both?", "no", 10, channel="both")
        self.go(door.one_pass())
        texts = "\n".join(self.sent)
        self.assertIn("phone?", texts)
        self.assertIn("both?", texts)
        self.assertNotIn("mac?", texts, "a notification-only ask never reaches the phone")
        self.assertIn(mac["id"], self.door_mod.load_state()["seen"])
        phone_q = [s for s in self.sent if "phone?" in s][0]
        self.assertIn("reply to this message to answer\n", phone_q, "a phone-only ask does not mention the Mac")
        both_q = [s for s in self.sent if "both?" in s][0]
        self.assertIn("(or in the Mac notification)", both_q)
        # ungranted sender: default is the Mac, and the phone is refused
        ungranted = self.ear.ask("gamma", "gamma?", "no", 10)
        self.assertEqual(ungranted["channel"], "notification")
        with self.assertRaises(PermissionError):
            self.ear.ask("gamma", "gamma phone?", "no", 10, channel="discord")
        with self.assertRaises(ValueError):
            self.ear.ask("beta", "where?", "no", 10, channel="carrier-pigeon")
        # the escalation daemon consumes a discord-only ask without posting it
        import escalation
        esc = importlib.reload(escalation)
        posted = []
        esc.ask_notification = lambda rec: posted.append(rec["id"])
        path = [p for p in os.listdir(self.ear.ESCALATION) if phone["id"] in p][0]
        self.assertTrue(esc.deliver(os.path.join(self.ear.ESCALATION, path)))
        self.assertEqual(posted, [])
        path = [p for p in os.listdir(self.ear.ESCALATION) if both["id"] in p][0]
        self.assertTrue(esc.deliver(os.path.join(self.ear.ESCALATION, path)))
        self.assertEqual(posted, [both["id"]])

    def test_inbox_reads_newest_last_with_since_and_limit(self):
        import itertools
        ticks = itertools.count(1_789_000_000.0, 1.0)  # three inbound lines in one real ms share a ts
        door = self.door_mod.Door(self.fake_send, cfg=self.cfg, now=lambda: next(ticks))
        self.go(door.one_pass())
        for i, text in enumerate(["first", "second", "third"]):
            self.go(door.inbound("881729836371046492", text, message_id=100 + i))
        rows = self.ear.read_inbox()
        self.assertEqual([r["text"] for r in rows], ["first", "second", "third"])
        self.assertEqual([r["text"] for r in self.ear.read_inbox(limit=2)], ["second", "third"])
        self.assertEqual([r["text"] for r in self.ear.read_inbox(since_ts=rows[0]["ts"])], ["second", "third"])
        os.remove(self.door_mod.INBOX)
        self.assertEqual(self.ear.read_inbox(), [])

    def test_a_dm_binds_to_an_ask_only_by_reply_or_when_fresh_and_alone(self):
        import itertools
        ticks = itertools.count(1_789_000_000.0, 1.0)
        door = self.door_mod.Door(self.fake_send, cfg=self.cfg, now=lambda: next(ticks))
        self.go(door.one_pass())
        ask = self.ear.ask("beta", "merge to main?", "no", 10)
        self.go(door.one_pass())
        sent_id = self.door_mod.load_state()["asks"][ask["id"]]["message_id"]
        self.assertIsNotNone(sent_id)
        # past the window, a plain DM is a message, not an answer
        for _ in range(int(self.door_mod.ASK_BIND_WINDOW_S) + 5):
            next(ticks)
        self.go(door.inbound("881729836371046492", "lol", message_id=1))
        self.assertIsNone(self.ear.read_answer(ask["id"]), "'lol' long after the ask is a message, not an answer")
        # but a reply-to on the ask's own message binds at any time before the deadline
        out = self.go(door.inbound("881729836371046492", "yes, merge", message_id=2, reply_to=sent_id))
        self.assertEqual(out["answered"], ask["id"])
        self.assertEqual(self.ear.read_answer(ask["id"])["answer"], "yes, merge")
        # a second ask: the first plain DM soon after, with nothing said since, binds
        ask2 = self.ear.ask("beta", "ship tonight?", "no", 10)
        self.go(door.one_pass())
        out = self.go(door.inbound("881729836371046492", "yes", message_id=3))
        self.assertEqual(out["answered"], ask2["id"])
        # a stale ask (sent long ago) does not grab a plain DM
        ask3 = self.ear.ask("beta", "old question?", "no", 240)
        self.go(door.one_pass())
        for _ in range(int(self.door_mod.ASK_BIND_WINDOW_S) + 5):
            next(ticks)
        out = self.go(door.inbound("881729836371046492", "hey", message_id=4))
        self.assertIsNone(out["answered"])
        # two open asks at once: a plain DM binds to neither
        ask4 = self.ear.ask("beta", "a?", "no", 10)
        ask5 = self.ear.ask("beta", "b?", "no", 10)
        self.go(door.one_pass())
        out = self.go(door.inbound("881729836371046492", "sure", message_id=5))
        self.assertIsNone(out["answered"])

    def test_granted_askers_default_to_both_doors(self):
        self.assertEqual(self.ear.default_ask_channel("beta"), "both")
        self.assertEqual(self.ear.default_ask_channel("gamma"), "notification")

    def test_answered_ask_is_not_answered_again_by_the_next_reply(self):
        door = self.door()
        self.go(door.one_pass())
        ask = self.ear.ask("beta", "q?", "no", 10)
        self.go(door.one_pass())
        self.ear.write_answer(ask["id"], "typed in the terminal", "terminal")
        out = self.go(door.inbound("881729836371046492", "late reply", message_id=9))
        self.assertIsNone(out["answered"])
        self.assertEqual(self.ear.read_answer(ask["id"])["source"], "terminal")


if __name__ == "__main__":
    unittest.main()

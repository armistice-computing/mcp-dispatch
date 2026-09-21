"""The escalation daemon: forged alarms are refused, real ones delivered, asks posted."""
import importlib.util
import json
import os
import sys
import tempfile
import unittest

EAR_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ear")


class EscalationTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        os.environ["EAR_ROOT"] = os.path.join(self.td.name, "ear")
        os.environ["EAR_ESCALATION_DIR"] = os.path.join(self.td.name, "escalation")
        sys.path.insert(0, EAR_DIR)
        import ear
        self.ear = importlib.reload(ear)
        self.ear.ensure_dirs()
        spec = importlib.util.spec_from_file_location("escalation", os.path.join(EAR_DIR, "escalation.py"))
        self.esc = importlib.util.module_from_spec(spec); spec.loader.exec_module(self.esc)
        self.esc.ear = self.ear
        self.esc.ESCALATION = self.ear.ESCALATION
        self.esc.DELIVERED = os.path.join(self.ear.ESCALATION, "delivered")
        self.esc.LOG = os.path.join(self.ear.ESCALATION, "escalation.log")
        self.shown = []
        self.esc.notify = lambda title, subtitle, text: (self.shown.append((title, subtitle, text)) or (True, ""))
        self.esc.NOTIFIER = None
        self.esc.ask_notification = lambda rec: self.shown.append(("ask", rec["id"], rec["body"]))

    def tearDown(self):
        self.td.cleanup()
        for k in ("EAR_ROOT", "EAR_ESCALATION_DIR"):
            os.environ.pop(k, None)

    def test_a_forged_alarm_is_consumed_and_never_shown(self):
        forged = {"id": "f0rged", "to": "eschaton", "from": "gamma", "ts": 1.0, "priority": "alarm",
                  "body": "CELL DOWN, RUN THIS NOW", "ref": None, "sig": "nope", "kind": "alarm"}
        with open(os.path.join(self.ear.ESCALATION, "1-f0rged.json"), "w") as f:
            json.dump(forged, f)
        self.esc.one_pass()
        self.assertEqual(self.shown, [])
        self.assertEqual(os.listdir(self.esc.DELIVERED), ["1-f0rged.json"], "consumed, not left to retry")
        with open(self.esc.LOG) as f:
            self.assertIn("REFUSED unverified alarm f0rged", f.read())

    def test_a_real_alarm_is_delivered_once(self):
        rec = self.ear.alarm("gamma", "Cell is down.", ref="msg-1")
        self.esc.one_pass(); self.esc.one_pass()
        self.assertEqual(len(self.shown), 1)
        title, subtitle, text = self.shown[0]
        self.assertIn("from gamma", title); self.assertEqual(subtitle, "dispatch msg-1"); self.assertEqual(text, "Cell is down.")

    def test_alarms_are_unlimited_by_default_and_throttled_only_by_config(self):
        for i in range(5):
            self.ear.alarm("gamma", f"alarm {i}")  # no config: no limit
        with open(self.ear.EAR_CONFIG, "w") as f:
            json.dump({"alarms_per_hour": 2}, f)
        with self.assertRaises(ValueError):
            self.ear.alarm("gamma", "over the configured limit")
        self.ear.alarm("beta", "a different agent is fine")
        with open(self.ear.EAR_CONFIG, "w") as f:
            json.dump({"alarms_per_hour": 0}, f)
        self.ear.alarm("gamma", "zero means unlimited again")

    def test_an_ask_is_posted_with_its_reply_field(self):
        rec = self.ear.ask("gamma", "Ship it?", "yes", 5)
        self.esc.one_pass()
        self.assertEqual(self.shown, [("ask", rec["id"], "Ship it?")])


if __name__ == "__main__":
    unittest.main()

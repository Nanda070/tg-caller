"""sans CLI (separate from AI Nanda), offline: fake REST, fake clock."""
import io
import json
import unittest

from sans.cli import Rest, Sans, SansError, parse_duration


class Clock:
    def __init__(self, t=0.0):
        self.t = t

    def __call__(self):
        return self.t


class SansTests(unittest.TestCase):
    def make(self, script):
        """script: dict path-prefix -> list of responses (popped in order) or a callable."""
        self.calls = []
        clock = Clock(0)

        def rest(method, path, body=None, files=None):
            self.calls.append((method, path, body))
            for k, v in script.items():
                if path.startswith(k):
                    return v.pop(0) if isinstance(v, list) else v
            return None

        def sleep(s):
            clock.t += s

        out = io.StringIO()
        return Sans(rest, "G", bot_id="SANS", out=out, clock=clock, sleep=sleep), out

    def test_watch_prints_new_messages_and_stops_when_quiet(self):
        m = lambda i, a="U1": {"id": str(i), "author": {"id": a, "username": "luna"}, "content": f"msg {i}",
                               "timestamp": "t", "attachments": [{"url": "http://x/a.png"}] if i == 11 else []}
        sans, out = self.make({
            "/channels/C/messages?limit": [[m(10)]],
            "/channels/C/messages?after": [[m(11)], [m(12, "SANS")], [], [], [], [], [], []],
            "/channels/C": {"type": 11, "guild_id": "G"},
        })
        code = sans.watch(["C"], every=40, quiet_stop=100)
        self.assertEqual(code, 0)
        lines = [json.loads(l) for l in out.getvalue().splitlines()]
        self.assertEqual(lines[0]["event"], "watching")
        self.assertEqual((lines[1]["id"], lines[1]["author"], lines[1]["attachments"]), ("11", "luna", ["http://x/a.png"]))
        self.assertEqual(lines[-1]["event"], "quiet_stop")
        self.assertNotIn("12", [l.get("id") for l in lines])     # Sans' own message is not printed
        afters = [p for _, p, _ in self.calls if "after=" in p]
        self.assertTrue(afters[1].endswith("after=11&limit=100") and afters[2].endswith("after=12&limit=100"))
        self.assertEqual(len(afters), 4)  # 40s polls: quiet since t=40, stop at t=160

    def test_refuses_dms_and_foreign_guilds(self):
        sans, _ = self.make({"/channels/D": {"type": 1}})
        with self.assertRaises(SansError):
            sans.post("D", "hi")
        sans, _ = self.make({"/channels/X": {"type": 0, "guild_id": "OTHER"}})
        with self.assertRaises(SansError):
            sans.fetch("X")

    def test_post_reply_and_threads(self):
        sans, _ = self.make({"/channels/C/messages": {"id": "99"}, "/channels/C": {"type": 0, "guild_id": "G"},
                             "/guilds/G/threads/active": {"threads": [
                                 {"id": "T1", "parent_id": "200000000000000003", "name": "dark mode pls"},
                                 {"id": "T2", "parent_id": "other", "name": "x"}]}})
        self.assertEqual(sans.post("C", "hello", reply_to="5"), ["99"])
        body = [b for m, p, b in self.calls if m == "POST"][0]
        self.assertEqual(body["message_reference"]["message_id"], "5")
        self.assertEqual([t["id"] for t in sans.threads(["200000000000000003"])], ["T1"])

    def test_watch_survives_network_loss(self):
        import urllib.error

        def opener(req, timeout):
            if "after=" in req.full_url:
                raise urllib.error.URLError("no route")
            return io.BytesIO(json.dumps({"type": 0, "guild_id": "G"} if req.full_url.endswith("/C") else []).encode())
        clock, out = Clock(0), io.StringIO()

        def sleep(s):
            clock.t += s
        sans = Sans(Rest("t", opener=opener), "G", out=out, clock=clock, sleep=sleep)
        self.assertEqual(sans.watch(["C"], every=40, quiet_stop=100), 0)
        self.assertEqual([json.loads(x)["event"] for x in out.getvalue().splitlines()],
                         ["watching", "error", "error", "error", "quiet_stop"])

    def test_durations(self):
        self.assertEqual((parse_duration("40"), parse_duration("3m"), parse_duration("15m"), parse_duration("1h")),
                         (40, 180, 900, 3600))



if __name__ == "__main__":
    unittest.main()

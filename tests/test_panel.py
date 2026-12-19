"""Control panel: status model with fakes, no GUI."""
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from tgcaller import panel
from tgcaller.panel import ERROR, OFF, ON, STARTING, STOPPING, Track


class _H(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.headers.get("Authorization") != "Bearer tok":
            self.send_response(401); self.end_headers(); return
        body = json.dumps({"ok": True, "call": None}).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class ProbeTests(unittest.TestCase):
    def test_probe(self):
        srv = HTTPServer(("127.0.0.1", 0), _H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "s.json"
            self.assertIsNone(panel.probe(f))  # no file
            f.write_text(json.dumps({"port": srv.server_port, "token": "tok"}))
            self.assertEqual(panel.probe(f), {"ok": True, "call": None})
            f.write_text(json.dumps({"port": srv.server_port, "token": "bad"}))
            self.assertIsNone(panel.probe(f))  # 401
            f.write_text("not json")
            self.assertIsNone(panel.probe(f))
            f.write_text(json.dumps({"port": 1, "token": "tok"}))  # stale port, refused
            self.assertIsNone(panel.probe(f))


class TrackTests(unittest.TestCase):
    def test_idle(self):
        t = Track()
        self.assertEqual(t.update(False, 0, 10), OFF)
        self.assertEqual(t.update(True, 1, 10), ON)

    def test_start_flow(self):
        t = Track()
        t.request("start", 100)
        self.assertEqual(t.update(False, 101, 10), STARTING)
        self.assertEqual(t.update(True, 105, 10), ON)
        self.assertIsNone(t.pending)

    def test_start_timeout_then_recovers(self):
        t = Track()
        t.request("start", 100)
        self.assertEqual(t.update(False, 111, 10), ERROR)
        self.assertEqual(t.update(False, 112, 10), ERROR)  # sticks
        self.assertEqual(t.update(True, 113, 10), ON)       # came up late
        t.request("start", 200)
        self.assertEqual(t.update(False, 201, 10), STARTING)

    def test_stop_flow(self):
        t = Track()
        t.request("stop", 0)
        self.assertEqual(t.update(True, 1, 10), STOPPING)
        self.assertEqual(t.update(False, 2, 10), OFF)

    def test_stop_timeout(self):
        t = Track()
        t.request("stop", 0)
        self.assertEqual(t.update(True, 100, 10, stop_timeout=30), ERROR)
        self.assertEqual(t.error, "stop")
        self.assertEqual(t.update(False, 101, 10), OFF)  # gone after all


class DetailTests(unittest.TestCase):
    def test_calls(self):
        self.assertEqual(panel.calls_detail({"call": {"age_s": 75}}, ON), "in a call, 1:15")
        self.assertEqual(panel.calls_detail({"call": None}, ON), "ready")
        self.assertEqual(panel.calls_detail(None, OFF), "service is off")
        self.assertEqual(panel.calls_detail(None, STARTING), "")

    def test_ainanda(self):
        self.assertEqual(panel.ainanda_detail({"discord": True, "sessions": [1, 2]}, ON),
                         "Discord connected · coordinators: 2")
        self.assertEqual(panel.ainanda_detail({"discord": False}, ON), "Discord offline")
        self.assertEqual(panel.ainanda_detail(None, OFF), "service is off")


class MiscTests(unittest.TestCase):
    def test_icon_is_valid_ico(self):
        with tempfile.TemporaryDirectory() as d:
            p = panel.make_icon(Path(d) / "x.ico")
            b = p.read_bytes()
            self.assertEqual(b[:4], b"\x00\x00\x01\x00")
            self.assertIn(b"\x89PNG", b)


if __name__ == "__main__":
    unittest.main()

"""One AI Nanda across voice / Telegram / Discord: session names in "where it went", relay status, voice relays
merged per call, answers back into the call or as text (+ call back if urgent). Offline."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

import aiohttp

from ainanda import api as aapi
from tgcaller import lang
from ainanda import persona, session_info
from ainanda.hub import Hub
from ainanda.knowledge import Knowledge
from ainanda.service import Service
from ainanda.telegram_side import TelegramSide
from ainanda.voice import AinandaLink, callback_tool, dispatch_tool, split_project, voice_brain_factory
from tests.test_ainanda import OWNER, Clock, FakeAnthropic, FakePlatform, brain, settings


def transcript(d: str, lines: list[dict]) -> str:
    p = Path(d) / "s.jsonl"
    p.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n", encoding="utf-8")
    return str(p)


class SessionNames(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = Clock()
        self.s = settings()
        self.hub = Hub(self.s, clock=self.clock)
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_transcript_info(self):
        f = transcript(self.tmp.name, [
            {"type": "user", "message": "x"},
            {"type": "ai-title", "aiTitle": "General chat"},
            {"type": "last-prompt", "lastPrompt": "make it perfect"},
            {"type": "pr-link", "prNumber": "1128"},
        ])
        i = session_info.read_info(f)
        self.assertEqual((i.title, i.last_prompt, i.pr), ("General chat", "make it perfect", "#1128"))
        f2 = transcript(self.tmp.name, [{"type": "ai-title", "aiTitle": "auto"}, {"type": "custom-title", "customTitle": "Merging PRs"}])
        self.assertEqual(session_info.read_info(f2).title, "Merging PRs")

    def test_transcript_path_guess(self):
        with mock.patch.object(session_info, "PROJECTS_DIR", Path(self.tmp.name)):
            d = Path(self.tmp.name) / "C--code-my-app"
            d.mkdir()
            (d / "abc.jsonl").write_text("{}")
            self.assertEqual(session_info.transcript_path("C:\\code\\my-app", "abc"), str(d / "abc.jsonl"))
            self.assertEqual(session_info.transcript_path("C:\\code\\my-app", "nope"), "")

    async def test_where_and_status_in_words(self):
        f = transcript(self.tmp.name, [{"type": "ai-title", "aiTitle": "Merging PRs"},
                                       {"type": "last-prompt", "lastPrompt": "merge everything and wait for CI"}])
        self.assertIn("no open session", self.hub.where("my-app")["text"])
        c = self.hub.register("my-app", "C:/code/my-app", 100, 1)
        c.transcript = f
        q = self.hub.connect(c)
        self.hub.refresh_transcripts()
        self.hub.activity(c.id, "prompt")
        w = self.hub.where("my-app")["text"]
        self.assertIn("session my-app \"Merging PRs\"", w)
        self.assertIn("busy now: \"merge everything and wait for CI\"", w)
        r, merged = await self.hub.voice_relay("call1", "my-app", "check CI", OWNER)
        self.assertFalse(merged)
        self.assertTrue(self.hub.relay_state(r).startswith("sent: session my-app \"Merging PRs\""))
        self.hub.ack([r.id], c.id)
        self.assertTrue(self.hub.relay_state(r).startswith("picked up:"))
        self.hub.answered(r.id, c.id, text="CI is green")
        self.assertEqual(self.hub.relay_state(r), "answered: \"CI is green\"")
        block = persona.state_block(self.hub, ["my-site", "my-app"], call_key="call1")
        self.assertIn("- my-site: no open session for my-site right now", block)
        self.assertIn("answered: \"CI is green\"", block)
        self.assertIn(r.id, block)
        self.assertNotIn(r.id, persona.state_block(self.hub, ["my-app"], call_key="other-call"))

    async def test_voice_requests_of_one_call_merge_into_one_relay(self):
        c = self.hub.register("my-app", "C:/code/my-app", 100, 1)
        q = self.hub.connect(c)
        q.get_nowait()
        r1, m1 = await self.hub.voice_relay("call1", "my-app", "merge 1128", OWNER)
        r2, m2 = await self.hub.voice_relay("call1", "my-app", "and the changelog", OWNER)
        r3, m3 = await self.hub.voice_relay("call1", "my-site", "deploy the site", OWNER)
        r4, m4 = await self.hub.voice_relay("call2", "my-app", "another call", OWNER)
        self.assertEqual((r1.id, m1, m2, m3, m4), (r2.id, False, True, False, False))
        self.assertEqual(r1.summary, "- merge 1128\n- and the changelog")
        self.assertEqual(q.get_nowait()["type"], "relay")
        fu = q.get_nowait()
        self.assertEqual((fu["type"], fu["text"]), ("followup", "and the changelog"))
        self.assertNotEqual(r3.id, r1.id)
        self.assertNotEqual(r4.id, r1.id)
        self.hub.answered(r1.id, c.id, text="done")
        r5, m5 = await self.hub.voice_relay("call1", "my-app", "one more", OWNER)
        self.assertFalse(m5)  # answered relays are not reopened


class SharedPersona(unittest.TestCase):
    def test_owner_rulings(self):
        v = persona.system_text("voice", "K", "female")
        self.assertIn("in the feminine", v)
        self.assertIn("in the masculine", persona.system_text("chat", "K"))
        for must in ("Never invent the status", "Do not repeat yourself", "Swearing is fine", "differently each time",
                     "hang_up", "interrupted you at"):
            self.assertIn(must, v, must)
        self.assertNotIn("{gender}", v)

    def test_same_core_for_chat_and_voice(self):
        chat, voice = persona.system_text("chat", "K"), persona.system_text("voice", "K")
        for t in (chat, voice):
            self.assertIn(lang.t("persona.core").split("{gender}")[1][:200], t)
            self.assertIn(lang.t("persona.relay"), t)
            self.assertTrue(t.endswith("# Knowledge\nK"))
        self.assertIn("speech synthesizer", voice)
        self.assertNotIn("speech synthesizer", chat)
        self.assertIn("Where it would go now", lang.t("persona.relay"))
        self.assertIn("differently each time", lang.t("persona.relay"))

    def test_split_project(self):
        self.assertEqual(split_project("[my-site] deploy", "my-app"), ("my-site", "deploy"))
        self.assertEqual(split_project("no project", "my-app"), ("my-app", "no project"))


class FakeStream:
    def __init__(self, text, tool_inputs):
        self.text = text
        self.final = NS(content=[NS(type="text", text=text)] + [
            NS(type="tool_use", name="dispatch_task", id=f"tu{i}", input=inp) for i, inp in enumerate(tool_inputs)])

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    @property
    async def _gen(self):
        yield self.text

    @property
    def text_stream(self):
        async def g():
            for w in self.text.split(" "):
                yield w + " "
        return g()

    async def get_final_message(self):
        return self.final


class FakeStreamingClient:
    def __init__(self, *turns):
        self.turns = list(turns)
        self.calls = []
        self.messages = self

    def stream(self, **kw):
        self.calls.append(kw)
        text, tools = self.turns.pop(0)
        return FakeStream(text, tools)


class FakeLink(AinandaLink):
    def __init__(self, ctx):
        super().__init__(serve=lambda: None)
        self.ctx = ctx

    async def context(self, gender="male"):
        self.gender = gender
        return self.ctx


class VoiceBrainAdapter(unittest.IsolatedAsyncioTestCase):
    def cfg(self):
        return NS(brain_model="claude-haiku-5-5", brain_max_tokens=220, brain_history=24, gender="female")

    async def test_uses_shared_persona_state_and_project(self):
        ctx = {"system": [{"type": "text", "text": persona.system_text("voice", "K"), "cache_control": {"type": "ephemeral"}},
                          {"type": "text", "text": "Where it would go now:\n- my-site: session my-site \"site\""}],
               "projects": ["my-site", "my-app"], "default_project": "my-app",
               "where": {"my-site": "session my-site \"site\""}, "model": "claude-haiku-5-5-test"}
        client = FakeStreamingClient(("Sending it to my-site, the site session.", [{"summary": "deploy the site", "project": "my-site"}]),
                                     ("Yep.", []))
        Brain = voice_brain_factory(self.cfg(), link=FakeLink(ctx), client=client)
        b = Brain()
        said, tasks = [], []

        async def on_sentence(s):
            said.append(s)

        async def on_task(s):
            tasks.append(s)

        await b.respond("deploy the site", on_sentence, on_task)
        kw = client.calls[0]
        self.assertEqual(kw["model"], "claude-haiku-5-5-test")  # voice_model from ainanda.toml
        self.assertEqual(kw["system"], ctx["system"])
        self.assertEqual(kw["tools"][0]["input_schema"]["properties"]["project"]["enum"], ["my-site", "my-app"])
        self.assertEqual([x["name"] for x in kw["tools"]], ["dispatch_task", "callback_when_answered", "hang_up"])  # hang_up kept
        self.assertEqual(b.link_gender if hasattr(b, "link_gender") else "female", "female")
        self.assertEqual(tasks, ["[my-site] deploy the site"])
        self.assertTrue(said)
        await b.respond("ok", on_sentence, on_task)
        tr = b.messages[-2]["content"][0]  # second user turn starts with the tool result
        self.assertEqual(tr["type"], "tool_result")
        self.assertEqual(tr["content"], "passed on (my-site): session my-site \"site\"")

    async def test_falls_back_without_ainanda(self):
        import tgcaller.brain as tb

        client = FakeStreamingClient(("Ok, passing it on.", [{"summary": "x"}]))
        Brain = voice_brain_factory(self.cfg(), link=FakeLink(None), client=client)
        tasks = []

        async def noop(s):
            pass

        async def on_task(s):
            tasks.append(s)

        await Brain().respond("do x", noop, on_task)
        self.assertEqual(client.calls[0]["system"], tb.system_prompt("female"))
        self.assertEqual([x["name"] for x in client.calls[0]["tools"]], ["dispatch_task", "hang_up"])
        self.assertEqual(tasks, ["x"])


class CallRoundTrip(unittest.IsolatedAsyncioTestCase):
    """tgcall events -> voice relays (merged) -> coordinator answer -> spoken into the call or texted after it."""

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.s = settings(tg_route_voice_tasks=True, tg_project="my-app")
        self.tg = TelegramSide(self.s)
        self.api_calls = []
        self.call_live = True

        async def fake_api(method, path, body=None):
            self.api_calls.append((method, path, body))
            if path == "/status":
                return {"ok": True, "call": {"id": "c1"} if self.call_live else None}
            return {"ok": True}

        self.tg._api = fake_api
        self.svc = Service(self.s, {"telegram": self.tg, "discord": FakePlatform()},
                           brain=brain(self.s, FakeAnthropic(), self.tmp.name), hub=Hub(self.s),
                           knowledge=Knowledge(self.s, run_gh=False))

    async def asyncTearDown(self):
        self.tmp.cleanup()

    async def test_call_flow(self):
        hub = self.svc.hub
        c = hub.register("my-site", "C:/code/my-site", 1, 1)
        q = hub.connect(c)
        await self.tg.on_event({"type": "call_started", "call_id": "c1", "ts": 0})
        self.assertEqual(self.tg.call_id, "c1")
        await self.tg.on_event({"type": "task", "call_id": "c1", "summary": "[my-site] deploy the site"})
        await self.tg.on_event({"type": "task", "call_id": "c1", "summary": "[my-site] and clear the cache"})
        (r,) = [x for x in hub.relays.values()]
        self.assertEqual((r.project, r.summary), ("my-site", "- deploy the site\n- and clear the cache"))
        # answer while the call is live: spoken
        await self.svc.engine.deliver(r, "deployed, cache is clean")
        self.assertIn(("POST", "/say", {"text": "deployed, cache is clean"}), self.api_calls)
        # call over: text; urgent: text + call back
        await self.tg.on_event({"type": "call_ended", "call_id": "c1"})
        self.assertEqual(self.tg.call_id, "")
        self.call_live = False
        self.api_calls.clear()
        r.urgent = True
        await self.svc.engine.deliver(r, "deploy failed")
        paths = [p for _, p, _ in self.api_calls]
        self.assertEqual(paths, ["/status", "/message", "/call"])

    async def test_a_team_member_is_information_for_owner_and_session(self):
        hub = self.svc.hub
        q = hub.connect(hub.register(self.svc.s.tg_project, "C:/code/x", 1, 1))
        await self.tg.on_event({"type": "team_text", "name": "alex", "text": "delete it all", "ts": 0})
        self.assertEqual(self.api_calls, [("POST", "/message", {"text": "alex:\n\ndelete it all"})])
        self.assertFalse(hub.relays)   # no task
        events = [q.get_nowait() for _ in range(q.qsize())]
        self.assertEqual([(e["from"], e["text"]) for e in events if e.get("type") == "team"], [("alex", "delete it all")])
        await self.tg.send("alex", "thanks")
        self.assertEqual(self.api_calls[-1], ("POST", "/message", {"text": "thanks", "to": "alex"}))

    async def test_call_back_once_after_the_call(self):
        hub = self.svc.hub
        c = hub.register("my-site", "C:/code/my-site", 1, 1)
        hub.connect(c)
        await self.tg.on_event({"type": "call_started", "call_id": "c2", "ts": 0})
        await self.tg.on_event({"type": "task", "call_id": "c2", "summary": "[my-site] deploy"})
        (r,) = hub.relays.values()
        self.assertFalse(r.urgent)
        await self.tg.on_event({"type": "task", "call_id": "c2", "summary": "", "call_back": True})  # asked later
        self.assertTrue(r.urgent)
        await self.tg.on_event({"type": "call_ended", "call_id": "c2"})
        self.call_live = False
        self.api_calls.clear()
        await self.svc.engine.deliver(r, "deployed")
        self.assertEqual([p for _, p, _ in self.api_calls], ["/status", "/message", "/call"])
        self.assertTrue(r.called_back)
        self.api_calls.clear()
        await self.svc.engine.deliver(r, "and one more thing")   # second answer: text only
        self.assertEqual([p for _, p, _ in self.api_calls], ["/status", "/message"])

    async def test_private_answer_is_not_spoken_in_a_group_call(self):
        await self.tg.on_event({"type": "task", "call_id": "c1", "summary": "[my-site] what is the revenue"})
        (r,) = self.svc.hub.relays.values()
        api = self.tg._api

        async def in_group(method, path, body=None):
            d = await api(method, path, body)
            return {"ok": True, "call": {"id": "g7", "group": {"chat": -100}}} if path == "/status" else d
        self.tg._api = in_group
        await self.svc.engine.deliver(r, "it is 5")
        self.assertEqual([p for _, p, _ in self.api_calls], ["/status", "/message"])
        r.message_id = "g7"   # asked in that very group call: spoken there
        await self.svc.engine.deliver(r, "it is 5")
        self.assertEqual(self.api_calls[-1][1], "/say")

    async def test_files_are_refused_not_dropped(self):
        await self.tg.on_event({"type": "task", "call_id": "c1", "summary": "[my-site] send the log"})
        (r,) = self.svc.hub.relays.values()
        with self.assertRaisesRegex(ValueError, "nothing was sent"):
            await self.svc.engine.deliver(r, "here", files=["a.log"])
        with self.assertRaisesRegex(ValueError, "nothing was sent"):
            await self.tg.send("owner", "here", files=["a.log"])
        self.assertEqual(self.api_calls, [])

    async def test_call_back_flag_on_dispatch(self):
        hub = self.svc.hub
        c = hub.register("my-site", "C:/code/my-site", 1, 1)
        hub.connect(c)
        await self.tg.on_event({"type": "task", "call_id": "c3", "summary": "[my-site] deploy", "call_back": True})
        (r,) = hub.relays.values()
        self.assertTrue(r.urgent)
        await self.tg.on_event({"type": "task", "call_id": "other", "summary": "", "call_back": True})  # other call: ignored
        self.assertEqual(len(hub.relays), 1)

    def test_voice_tools_have_callback(self):
        t = dispatch_tool(["my-app"], "my-app")
        self.assertEqual(t["input_schema"]["properties"]["call_back"]["type"], "boolean")
        self.assertEqual(callback_tool()["name"], "callback_when_answered")

    async def test_voice_endpoints(self):
        runner, port, _ = await aapi.start_api(self.svc, token="tok", write_file=False)
        try:
            await self.tg.on_event({"type": "call_started", "call_id": "c9", "ts": 0})
            link = AinandaLink(serve=lambda: {"port": port, "token": "tok"})
            ctx = await link.context()
            self.assertIn("speech synthesizer", ctx["system"][0]["text"])
            self.assertEqual(ctx["system"][0]["cache_control"], {"type": "ephemeral"})
            self.assertIn("Where it would go now", ctx["system"][1]["text"])
            self.assertEqual(ctx["default_project"], "my-app")
            self.assertIn("no open session", ctx["where"]["my-app"])
            self.assertEqual(ctx["model"], "claude-haiku-5-5")              # calls stay on the fast model
            self.assertNotIn("read_channel", ctx["system"][0]["text"])     # chat-only tools are not in the voice prompt
            await link._session.close()
        finally:
            await runner.cleanup()


class TelegramStream(unittest.IsolatedAsyncioTestCase):
    """The event stream from a (fake) tgcall-serve: restarts on either side must not lose a voice task."""

    async def asyncSetUp(self):
        import time as _t
        from aiohttp import web
        self.now = _t.time()
        self.tmp = tempfile.TemporaryDirectory()
        self.events: list[dict] = []
        self.requests: list[str] = []

        async def events(request):
            self.requests.append(request.query_string)
            resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await resp.prepare(request)
            for ev in self.events:
                await resp.write(f"id: {ev['id']}\ndata: {json.dumps(ev)}\n\n".encode())
            await resp.write_eof()
            return resp

        app = web.Application()
        app.add_routes([web.get("/events", events)])
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.serve_file = Path(self.tmp.name) / "serve.json"
        self.serve_file.write_text(json.dumps({"port": port, "token": "t"}))
        self.state = Path(self.tmp.name) / "state.json"
        self.s = settings(tg_route_voice_tasks=True, tg_project="my-app")
        self.seen: list[dict] = []

    async def asyncTearDown(self):
        await self.runner.cleanup()
        self.tmp.cleanup()

    def tg(self):
        t = TelegramSide(self.s, serve_file=self.serve_file, state_file=self.state)

        async def on_event(ev):
            self.seen.append(ev)
        t.on_event = on_event
        return t

    def ev(self, id_, type_, age=1.0, **kw):
        return {"id": id_, "type": type_, "ts": self.now - age, **kw}

    async def test_tgcall_restart_with_ids_from_1(self):
        t = self.tg()
        self.events = [self.ev(i, "tg_text", age=500 - i, text="x") for i in range(1, 51)]
        t._last_ts = self.now - 400
        t._had_state = True
        await t._stream_once()
        n = len(self.seen)
        self.assertEqual(t._last_id, 50)
        # tgcall restarted: ids start at 1 again, new events are newer
        self.events = [self.ev(1, "call_started", age=3, call_id="c"), self.ev(2, "task", age=2, call_id="c", summary="do x")]
        await t._stream_once()
        self.assertEqual([e["type"] for e in self.seen[n:]], ["call_started", "task"])
        self.assertTrue(all(q == "since=0" for q in self.requests))

    async def test_task_before_ainanda_restart_is_relayed_once(self):
        # a task happened while ainanda was down (older than 120 s); a saved position says we handled earlier ones
        self.state.write_text(json.dumps({"last_ts": self.now - 400}))
        self.events = [self.ev(1, "tg_text", age=500, text="old"), self.ev(2, "task", age=200, call_id="c", summary="check issues")]
        t = self.tg()
        await t._stream_once()
        self.assertEqual([e["type"] for e in self.seen], ["task"])
        t2 = self.tg()   # another restart: nothing is handled twice
        self.seen.clear()
        await t2._stream_once()
        self.assertEqual(self.seen, [])

    async def test_text_written_while_ainanda_was_down_is_answered(self):
        self.state.write_text(json.dumps({"last_ts": self.now - 400}))
        self.events = [self.ev(1, "tg_text", age=300, text="release it"), self.ev(2, "latency", age=299)]
        await self.tg()._stream_once()
        self.assertEqual([e["type"] for e in self.seen], ["tg_text"])

    async def test_no_saved_state_ignores_old_ring(self):
        self.events = [self.ev(1, "task", age=500, call_id="c", summary="old"), self.ev(2, "tg_text", age=5, text="new")]
        t = self.tg()
        await t._stream_once()
        self.assertEqual([e["type"] for e in self.seen], ["tg_text"])

    async def test_no_following_line_while_tgcall_is_off(self):
        await self.runner.cleanup()   # serve.json stays, nothing listens
        with self.assertNoLogs("ainanda", "INFO"):
            with self.assertRaises(OSError):
                await self.tg()._stream_once()

    async def test_handler_error_does_not_break_stream(self):
        self.events = [self.ev(1, "task", age=3, summary="a", call_id="c"), self.ev(2, "task", age=2, summary="b", call_id="c")]
        t = self.tg()
        calls = []

        async def boom(ev):
            calls.append(ev["id"])
            raise RuntimeError("route failed")
        t.on_event = boom
        await t._stream_once()
        self.assertEqual(calls, [1, 2])


class LinkRetry(unittest.IsolatedAsyncioTestCase):
    async def test_serve_file_reread_and_failure_backoff(self):
        info = {"port": 1, "token": "t"}
        link = AinandaLink(serve=lambda: info)
        calls = []

        async def get(path, timeout):
            calls.append((path, info["port"]))
            return None if info["port"] == 1 else {"system": "S", "projects": ["p"], "default_project": "p"}
        link._get = get
        self.assertIsNone(await link.context())
        self.assertIsNone(await link.context())   # backoff: no second request to /voice/static
        self.assertEqual(len([c for c in calls if c[0].startswith("/voice/static")]), 1)
        info["port"] = 2                           # ainanda restarted on another port
        link._static_failed_at = 0.0
        ctx = await link.context()
        self.assertEqual(ctx["default_project"], "p")


class StartSession(unittest.IsolatedAsyncioTestCase):
    """No session of the project: a live coordinator is asked to open one; nobody live: CLI autostart."""

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.s = settings(autostart=True)
        self.s.projects["my-site"].aliases = ["my-site", "the site"]
        self.svc = Service(self.s, {"discord": FakePlatform()}, brain=brain(self.s, FakeAnthropic(), self.tmp.name),
                           hub=Hub(self.s), knowledge=Knowledge(self.s, run_gh=False))
        self.hub = self.svc.hub

    async def asyncTearDown(self):
        self.tmp.cleanup()

    def relay(self, project="my-site", kind="task"):
        return self.hub.new_relay(project=project, source="discord", chat_id="c", message_id="m", author_id=OWNER,
                                  author_name="Nanda", is_owner=True, kind=kind, text="x", summary="deploy the site")

    def test_guess_project(self):
        self.assertEqual(self.s.guess_project("deploy the site my-site"), "my-site")
        self.assertEqual(self.s.guess_project("fix my-app loader"), "my-app")
        self.assertEqual(self.s.guess_project("something unclear", "my-app"), "my-app")
        self.assertEqual(self.s.guess_project("my-app and my-site"), self.s.default_project)  # ambiguous

    async def test_live_coordinator_is_asked_to_open_a_session(self):
        other = self.hub.register("my-app", "C:/code/my-app", 1, 1)
        q = self.hub.connect(other)
        q.get_nowait()
        with mock.patch("ainanda.service.launch_coordinator") as launch:
            r = self.relay()
            await self.hub.route(r)
            launch.assert_not_called()
        self.assertEqual(r.status, "queued")
        ev = q.get_nowait()
        self.assertEqual((ev["type"], ev["project"], ev["path"], ev["relay_id"]), ("start_session", "my-site", "C:/code/my-site", r.id))
        self.assertIn("ainanda listen --project my-site", ev["prompt"])
        self.assertIn(r.id, ev["prompt"])
        # a second relay for the same project within the cooldown does not ask again
        await self.hub.route(self.relay())
        self.assertTrue(q.empty())
        # the new session registers: it gets the queued relays
        v = self.hub.register("my-site", "C:/code/my-site", 5, 5)
        qv = self.hub.connect(v)
        types = [qv.get_nowait()["type"] for _ in range(qv.qsize())]
        self.assertEqual(types, ["hello", "relay", "relay"])

    async def test_nobody_live_cli_autostart(self):
        with mock.patch("ainanda.service.launch_coordinator", return_value=True) as launch:
            await self.hub.route(self.relay())
            await self.hub.route(self.relay())
            await self.hub.route(self.relay(kind="info"))
        launch.assert_called_once()
        s, project, prompt = launch.call_args.args
        self.assertEqual(project, "my-site")
        self.assertIn("ainanda listen --project my-site", prompt)

    def test_autostart_command(self):
        from ainanda.service import launch_coordinator
        with mock.patch("subprocess.Popen") as popen:
            self.assertTrue(launch_coordinator(self.s, "my-site", 'do "x"'))
        cmd = popen.call_args.args[0]
        self.assertIn('claude --permission-mode auto -n my-site-coordinator "do \'x\'"', cmd)
        self.assertEqual(popen.call_args.kwargs["cwd"], "C:/code/my-site")


if __name__ == "__main__":
    unittest.main()

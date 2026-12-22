"""AI Nanda service, offline: fake Discord/Telegram platforms, fake Anthropic client, fake clock. No network."""
import os
import asyncio
import contextlib
import io
import json
import socket
import tempfile
import unittest
from unittest import mock
from pathlib import Path
from types import SimpleNamespace as NS

import aiohttp

from ainanda import api as aapi
from ainanda.chat import Budget, ChatBrain, Turn, humanize, is_ban_question
from ainanda.config import Project, Settings
from ainanda.engine import Engine, Msg
from ainanda.gate import Gate, Incoming
from ainanda.hub import Hub
from ainanda.knowledge import Knowledge, phase2_tasks
from ainanda.service import Service
from ainanda.telegram_side import TelegramSide

OWNER = "100000000000000001"
ALEX = "100000000000000004"
GEN = "100000000000000003"


def settings(**kw) -> Settings:
    s = Settings(debounce_s=0.05, typing=False, agent_md="", access_file="", autostart=False,
                 owner_id=OWNER, bot_id="100000000000000002", gate_channel=GEN, default_project="my-app", tg_project="my-app")  # never spawn claude in tests
    s.projects = {"my-app": Project("my-app", "C:/code/my-app", "your-org/my-app"),
                  "my-site": Project("my-site", "C:/code/my-site", "your-org/my-site")}
    s.public_channels = ["200000000000000001"]
    for k, v in kw.items():
        setattr(s, k, v)
    return s


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class FakeAnthropic:
    """messages.create returns the next scripted reply: list of ('text', str) / ('relay', {...}) / ('react', emoji)."""

    def __init__(self, *scripts):
        self.scripts = list(scripts)
        self.calls = []
        self.messages = self

    async def create(self, **kw):
        self.calls.append(kw)
        blocks = []
        for kind, val in (self.scripts.pop(0) if self.scripts else [("say", "ok")]):
            if kind == "text":
                blocks.append(NS(type="text", text=val))
            elif kind == "say":
                blocks.append(NS(type="tool_use", name="say", input={"text": val}, id="t0"))
            elif kind == "silent":
                blocks.append(NS(type="tool_use", name="stay_silent", input={}, id="t3"))
            elif kind == "relay":
                blocks.append(NS(type="tool_use", name="relay_to_session", input=val, id="t1"))
            elif kind == "react":
                blocks.append(NS(type="tool_use", name="react", input={"emoji": val}, id="t2"))
        return NS(content=blocks, usage=NS(input_tokens=100, output_tokens=10, cache_read_input_tokens=0,
                                           cache_creation_input_tokens=0))


class FakePlatform:
    def __init__(self, name="discord"):
        self.name = name
        self.sent, self.reacts, self.unreacts = [], [], []
        self.engine = None
        self.n = 0

    async def send(self, chat_id, text, reply_to=None, files=None):
        self.n += 1
        self.sent.append((chat_id, text, reply_to))
        return [f"out{self.n}"]

    async def react(self, chat_id, message_id, emoji):
        self.reacts.append((message_id, emoji))

    async def unreact(self, chat_id, message_id, emoji):
        self.unreacts.append((message_id, emoji))

    def typing(self, chat_id):
        return contextlib.nullcontext()

    async def history(self, chat_id, limit, before=None):
        return ["[12:00] alex: yo"]

    def chat_label(self, chat_id):
        return f"#{chat_id}"

    def default_project(self, chat_id):
        return "my-app"

    async def say_or_send(self, text, urgent=False, call_id=""):
        self.sent.append(("voice", text, "urgent" if urgent else None))


def brain(s, client, tmp):
    k = Knowledge(s, run_gh=False)
    return ChatBrain(s, k, client=client, budget=Budget(s.daily_call_cap, Path(tmp) / "usage.json"))


class HubRouting(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = Clock()
        self.s = settings()
        self.hub = Hub(self.s, clock=self.clock)

    def reg(self, started, pid, project="my-app"):
        c = self.hub.register(project, f"C:/code/{project}", started, pid)
        q = self.hub.connect(c)
        return c, q

    async def test_routes_to_the_working_session_not_the_newest(self):
        old, qold = self.reg(100, 1)
        self.clock.t += 500
        new, qnew = self.reg(900, 2)          # newer, but idle since registration
        self.clock.t += 300
        self.hub.activity(old.id, "prompt")   # the old session is mid-turn right now
        self.assertEqual(self.hub.pick("my-app").id, old.id)
        self.hub.activity(old.id, "stop")
        self.clock.t += 1000                  # both idle: the most recently active one wins
        self.assertEqual(self.hub.pick("my-app").id, old.id)
        self.hub.touch(new)
        self.assertEqual(self.hub.pick("my-app").id, new.id)

    async def test_newest_breaks_ties(self):
        a, _ = self.reg(100, 1)
        b, _ = self.reg(200, 2)
        self.assertEqual(self.hub.pick("my-app").id, b.id)

    async def test_skips_idle_and_dead_sessions(self):
        c, q = self.reg(100, 1)
        self.clock.t += self.s.idle_skip_s + 1
        self.assertIsNone(self.hub.pick("my-app"))
        self.hub.touch(c)
        self.assertIsNotNone(self.hub.pick("my-app"))
        self.hub.disconnect(c, q)
        self.assertIsNotNone(self.hub.pick("my-app"))  # grace period
        self.clock.t += self.s.dead_after_s + 1
        self.assertIsNone(self.hub.pick("my-app"))

    async def test_queue_then_flush_on_connect(self):
        r = self.hub.new_relay(project="my-site", source="discord", chat_id="c", message_id="m", author_id=OWNER,
                               author_name="Nanda", is_owner=True, kind="task", text="x", summary="deploy")
        self.assertIsNone(await self.hub.route(r))
        self.assertEqual(r.status, "queued")
        c, q = self.reg(100, 5, project="my-site")
        self.assertEqual(q.get_nowait()["type"], "hello")
        ev = q.get_nowait()
        self.assertEqual((ev["type"], ev["id"]), ("relay", r.id))
        self.assertEqual((r.status, r.coord_id), ("assigned", c.id))

    async def test_dead_session_relays_are_rerouted(self):
        a, qa = self.reg(100, 1)
        r = self.hub.new_relay(project="my-app", source="discord", chat_id="c", message_id="m", author_id=OWNER,
                               author_name="Nanda", is_owner=True, kind="task", text="x", summary="y")
        await self.hub.route(r)
        self.assertEqual(r.coord_id, a.id)
        b, qb = self.reg(200, 2)
        self.hub.disconnect(a, qa)
        self.clock.t += self.s.dead_after_s + 1
        orphans = self.hub.reap()
        self.assertEqual([o.id for o in orphans], [r.id])
        await self.hub.route(orphans[0])
        self.assertEqual(r.coord_id, b.id)

    async def test_hook_links_session_and_transcript_activity(self):
        with tempfile.TemporaryDirectory() as d:
            tr = Path(d) / "s.jsonl"
            tr.write_text("{}")
            self.hub.link_session(4242, "sess-1", str(tr), "C:/code/my-app")   # hook before the MCP server
            c = self.hub.register("my-app", "C:/code/my-app", 100, 7, claude_pid=4242)
            self.assertEqual(c.session_id, "sess-1")
            self.assertIs(self.hub.find("sess-1"), c)
            self.assertIs(self.hub.activity("sess-1", "prompt"), c)
            self.assertTrue(c.busy)
            self.hub.activity("sess-1", "stop")
            self.assertFalse(c.busy)

    async def test_send_to_session_and_handover(self):
        a, qa = self.reg(100, 1)
        v, qv = self.reg(100, 2, project="my-site")
        qa.get_nowait(), qv.get_nowait()
        self.assertEqual(self.hub.send_to_session(a.id, "my-site", "check the deploy").id, v.id)
        ev = qv.get_nowait()
        self.assertEqual((ev["type"], ev["from"], ev["text"]), ("peer", a.id, "check the deploy"))
        r = self.hub.new_relay(project="my-app", source="discord", chat_id="c", message_id="m", author_id=OWNER,
                               author_name="Nanda", is_owner=True, kind="task", text="x", summary="y")
        await self.hub.route(r)
        qa.get_nowait()
        c = await self.hub.handover(r.id, "my-site", note="this is about the site")
        self.assertEqual(c.id, v.id)
        self.assertEqual(qv.get_nowait()["id"], r.id)
        self.assertEqual(self.hub.find(v.id), v)

    async def test_project_from_cwd(self):
        self.assertEqual(self.s.project_for_cwd("C:\\code\\my-app\\crates"), "my-app")
        self.assertEqual(self.s.project_for_cwd("C:/code/my-app-rel"), "my-app")
        self.assertEqual(self.s.project_for_cwd("D:/x/other"), "other")


class GateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.s = settings()
        self.viewers = {OWNER, ALEX, "999"}
        self.access = {"allowFrom": [OWNER], "groups": {GEN: {"requireMention": True, "allowFrom": []},
                                                        "200000000000000002": {"requireMention": True, "allowFrom": [ALEX]}}}

        async def can_view(uid):
            return uid in self.viewers

        self.g = Gate(self.s, can_view, lambda: "DEV", lambda: self.access)

    async def check(self, **kw):
        base = dict(author_id="999", author_is_bot=False, is_dm=False, channel_id=GEN, guild_id="DEV")
        base.update(kw)
        return (await self.g.check(Incoming(**base))).deliver

    async def test_anyone_who_sees_gen_dev_chat(self):
        self.assertFalse(await self.check())                         # no mention
        self.assertTrue(await self.check(mentions_bot=True))         # 999 is not in any allowlist but can view
        self.assertTrue(await self.check(reply_to_bot=True))
        self.assertFalse(await self.check(author_id="555", mentions_bot=True))  # cannot view gen dev chat

    async def test_dms(self):
        self.assertTrue(await self.check(is_dm=True, guild_id="", author_id="999"))
        self.assertFalse(await self.check(is_dm=True, guild_id="", author_id="555"))

    async def test_other_dev_channels_threads_and_public(self):
        self.assertTrue(await self.check(channel_id="777", mentions_bot=True))               # dev guild, not listed
        self.assertTrue(await self.check(channel_id="t1", parent_id=GEN, mentions_bot=True))  # thread inherits
        self.assertFalse(await self.check(channel_id="200000000000000001", guild_id="PH", mentions_bot=True, author_id=OWNER))
        self.assertFalse(await self.check(channel_id="888", guild_id="OTHER", mentions_bot=True))
        self.assertTrue(await self.check(channel_id="200000000000000002", guild_id="PH", author_id=ALEX, mentions_bot=True))
        self.assertFalse(await self.check(author_id=self.s.bot_id, mentions_bot=True))

    async def test_mention_patterns(self):
        self.access["mentionPatterns"] = [r"\bnanda\b"]
        self.assertTrue(await self.check(text="nanda look"))


class Guards(unittest.TestCase):
    def test_ban_questions(self):
        for q in ("will my-app get me banned?", "is it bannable", "how risky would my-app be compared to vencord",
                  "is this against ToS?", "can I get a ban for it", "can discord detect mods", "is it safe for my account"):
            self.assertTrue(is_ban_question(q), q)
        for q in ("go to the bank", "banana", "the plugin crashed", "risk of regression in the loader", "make a bundle"):
            self.assertFalse(is_ban_question(q), q)

    def test_humanize(self):
        self.assertEqual(humanize("done — merged\n- AI Nanda"), "done - merged")
        self.assertEqual(humanize("a — b `x—y` ```\nc — d\n```"), "a - b `x—y` ```\nc — d\n```")

    def test_phase2_parse(self):
        t = phase2_tasks("| **P.2** | MutualGroupDMs | a live check | profile | alex | v1.0 | PLUGINS.md | ✅ |\n| x |")
        self.assertEqual(t, "P.2 MutualGroupDMs - alex - v1.0 - ✅")

    def test_phase2_real_file(self):
        f = Path(os.getenv("PHASE2_README", "phase-2-plugins/README.md"))  # optional local file
        if f.exists():
            self.assertGreater(len(phase2_tasks(f.read_text(encoding="utf-8")).splitlines()), 20)


class EngineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.s = settings()
        self.clock = Clock()
        self.hub = Hub(self.s)
        self.disc = FakePlatform("discord")
        self.tg = FakePlatform("telegram")

    async def asyncTearDown(self):
        self.tmp.cleanup()

    def engine(self, *scripts):
        self.ai = FakeAnthropic(*scripts)
        self.e = Engine(self.s, brain(self.s, self.ai, self.tmp.name), self.hub,
                        {"discord": self.disc, "telegram": self.tg})
        return self.e

    def msg(self, text, author=ALEX, name="alex", mid="m1", **kw):
        return Msg("discord", GEN, mid, author, name, text, **kw)

    async def settle(self):
        await asyncio.sleep(self.s.debounce_s * 3)

    async def test_small_talk_answered_by_itself(self):
        e = self.engine([("say", "fine — cutting the release")])
        await e.incoming(self.msg("how are you?"))
        await self.settle()
        self.assertEqual(self.disc.sent, [(GEN, "fine - cutting the release", None)])
        self.assertEqual(self.hub.relays, {})
        kw = self.ai.calls[0]
        self.assertEqual(kw["model"], "claude-sonnet-5-5")
        self.assertEqual(kw["tool_choice"], {"type": "auto"})          # Sonnet 5.5 rejects forced tool use
        self.assertNotIn("thinking", kw)                                # adaptive (default) ...
        self.assertEqual(kw["extra_body"]["output_config"], {"effort": "low"})  # ... at low effort
        self.assertEqual(kw["system"][0]["cache_control"], {"type": "ephemeral"})
        self.assertIn("alex", kw["messages"][0]["content"][0]["text"])

    async def test_free_text_dropped_when_say_used(self):
        e = self.engine([("text", "thinking out loud"), ("say", "the real answer")])
        await e.incoming(self.msg("hello?"))
        await self.settle()
        self.assertEqual(self.disc.sent, [(GEN, "the real answer", None)])

    async def test_stay_silent_posts_no_text_only_seen(self):
        e = self.engine([("text", "should not appear"), ("silent", None)])
        await e.incoming(self.msg("talking to someone else", direct=False))  # channel without requireMention
        await self.settle()
        self.assertEqual(self.disc.sent, [])
        self.assertEqual(self.disc.reacts, [])  # not addressed (no mention needed there): no 👀 on everything
        self.assertEqual(len(self.ai.calls), 1)

    async def test_haiku_still_forces_a_tool_call(self):
        self.s.chat_model = "claude-haiku-5-5"
        self.s.web_enabled = False  # with web search on it is "auto": it may search first
        e = self.engine([("say", "yo")])
        await e.incoming(self.msg("hey"))
        await self.settle()
        kw = self.ai.calls[0]
        self.assertEqual((kw["tool_choice"], kw["thinking"]), ({"type": "any"}, {"type": "disabled"}))

    async def test_burst_is_debounced_into_one_call(self):
        e = self.engine([("say", "yep")])
        await e.incoming(self.msg("listen", mid="m1"))
        await e.incoming(self.msg("who is doing P.2?", mid="m2"))
        await self.settle()
        self.assertEqual(len(self.ai.calls), 1)
        self.assertIn("who is doing P.2", self.ai.calls[0]["messages"][0]["content"][0]["text"])

    async def test_ban_question_no_model_no_answer_owner_told(self):
        e = self.engine()
        sess = self.hub.register("my-app", "C:/code/my-app", 1, 1)
        q = self.hub.connect(sess)
        q.get_nowait()
        await e.incoming(self.msg("can my-app get you banned?"))
        await self.settle()
        self.assertEqual(self.ai.calls, [])
        self.assertEqual(self.disc.sent, [])
        ev = q.get_nowait()
        self.assertEqual((ev["type"], ev["kind"], ev["source"]), ("relay", "info", "note"))

    async def test_task_from_non_owner_becomes_question(self):
        e = self.engine([("say", "let me ask the session, but Nanda decides"),
                         ("relay", {"project": "my-app", "kind": "task", "summary": "alex asks to merge #990"})])
        await e.incoming(self.msg("merge #990"))
        await self.settle()
        (r,) = self.hub.relays.values()
        self.assertEqual((r.kind, r.status), ("question", "queued"))
        self.assertIn(("m1", "⏳"), self.disc.reacts)  # no session open: queued, visible to the person

    async def test_relay_round_trip_and_followup_to_same_session(self):
        e = self.engine([("say", "passed it to the session"),
                         ("relay", {"project": "my-app", "kind": "task", "summary": "release 1.3.4"})])
        sess = self.hub.register("my-app", "C:/code/my-app", 1, 1)
        q = self.hub.connect(sess)
        q.get_nowait()
        await e.incoming(self.msg("go release 1.3.4", author=OWNER, name="Nanda"))
        await self.settle()
        ev = q.get_nowait()
        self.assertEqual((ev["kind"], ev["summary"], ev["is_owner"]), ("task", "release 1.3.4", True))
        # the owner replies to the bot's "passed it to the session" message: goes to the same session, no model call
        calls = len(self.ai.calls)
        await e.incoming(self.msg("and do not forget the changelog", author=OWNER, name="Nanda", mid="m9", reply_to="out1"))
        fu = q.get_nowait()
        self.assertEqual((fu["type"], fu["relay_id"]), ("followup", ev["id"]))
        self.assertEqual(len(self.ai.calls), calls)
        # the session answers
        r = self.hub.relays[ev["id"]]
        ids = await e.deliver(r, "done — 1.3.4 is out")
        self.assertEqual(self.disc.sent[-1], (GEN, "done - 1.3.4 is out", "m1"))
        self.assertEqual(e.msg_relay[("discord", ids[0])], r.id)

    async def test_only_the_owner_adds_to_his_task(self):
        e = self.engine([("say", "passed it on"), ("relay", {"project": "my-app", "kind": "task", "summary": "release"})],
                        [("say", "Nanda decides that")])
        q = self.hub.connect(self.hub.register("my-app", "C:/code/my-app", 1, 1))
        await e.incoming(self.msg("release it", author=OWNER, name="Nanda"))
        await self.settle()
        while not q.empty():
            q.get_nowait()
        (r,) = self.hub.relays.values()
        await e.incoming(self.msg("and drop the old database", author=ALEX, name="Nanda", mid="m9", reply_to="out1"))
        await self.settle()
        self.assertTrue(q.empty())
        self.assertEqual(r.followups, [])
        self.assertEqual(self.disc.sent[-1][1], "Nanda decides that")
        await e.incoming(self.msg("and the changelog", author=OWNER, name="Nanda", mid="m10", reply_to="out1"))
        self.assertTrue(q.get_nowait()["is_owner"])

    async def test_owners_task_survives_a_failed_model_call(self):
        e = self.engine()
        with mock.patch.object(self.ai, "create", side_effect=ConnectionError("network is down")):
            await e.incoming(self.msg("release 1.3.4", author=OWNER, name="Nanda"))
            await e.incoming(self.msg("release 1.3.4", mid="m2"))   # not the owner: no task
            await self.settle()
        (r,) = self.hub.relays.values()
        self.assertEqual((r.author_id, r.kind, r.summary), (OWNER, "task", "release 1.3.4"))

    async def test_owners_task_survives_a_refusal(self):
        e = self.engine()
        refusal = NS(content=[], usage=None, stop_reason="refusal")
        with mock.patch.object(self.ai, "create", mock.AsyncMock(return_value=refusal)):
            await e.incoming(self.msg("release 1.3.4", author=OWNER, name="Nanda"))
            await self.settle()
        self.assertEqual([r.summary for r in self.hub.relays.values()], ["release 1.3.4"])

    async def test_relay_survives_a_failed_post(self):
        e = self.engine([("say", "passed it on"), ("relay", {"project": "my-app", "kind": "task", "summary": "release"})])
        with mock.patch.object(self.disc, "send", side_effect=OSError("discord is down")):
            await e.incoming(self.msg("release it", author=OWNER, name="Nanda"))
            await self.settle()
        self.assertEqual([r.summary for r in self.hub.relays.values()], ["release"])

    async def test_react_only(self):
        e = self.engine([("react", "👍")])
        await e.incoming(self.msg("ok, got it"))
        await self.settle()
        self.assertEqual(self.disc.sent, [])
        self.assertEqual(self.disc.reacts, [("m1", "👍")])

    async def test_bot_loop_guard(self):
        self.s.bot_reply_limit = 2
        e = self.engine(*[[("say", f"answer {i}")] for i in range(5)])
        for i in range(4):
            await e.incoming(self.msg(f"other bot {i}", author="100000000000000005", name="Other Bot", mid=f"b{i}",
                                      author_is_bot=True))
            await self.settle()
        self.assertEqual(len(self.disc.sent), 2)

    async def test_budget_exhausted(self):
        self.s.daily_call_cap = 0
        e = self.engine()
        await e.incoming(self.msg("yo"))
        await e.incoming(self.msg("cut a release", author=OWNER, name="Nanda", mid="m5"))
        await self.settle()
        self.assertEqual(self.ai.calls, [])
        (r,) = self.hub.relays.values()
        self.assertEqual((r.author_id, r.kind), (OWNER, "task"))

    async def test_telegram_text_and_voice_delivery(self):
        e = self.engine([("say", "will look")])
        await e.incoming(Msg("telegram", "owner", "5", OWNER, "Nanda", "how is the build?"))
        await self.settle()
        self.assertEqual(self.tg.sent, [("owner", "will look", None)])
        r = self.hub.new_relay(project="my-app", source="telegram_voice", chat_id="owner", message_id="c1",
                               author_id=OWNER, author_name="Nanda", is_owner=True, kind="task", text="x", summary="x")
        await e.deliver(r, "build is green")
        self.assertEqual(self.tg.sent[-1], ("voice", "build is green", None))


class ApiTests(unittest.IsolatedAsyncioTestCase):
    """The local HTTP API the plugin uses: SSE registration, reply, post, send, sessions, auth."""

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.s = settings()
        self.disc = FakePlatform("discord")
        self.svc = Service(self.s, {"discord": self.disc}, brain=brain(self.s, FakeAnthropic(), self.tmp.name),
                           hub=Hub(self.s), knowledge=Knowledge(self.s, run_gh=False))
        self.runner, self.port, _ = await aapi.start_api(self.svc, token="tok", write_file=False)
        self.http = aiohttp.ClientSession(headers={"Authorization": "Bearer tok"})
        self.base = f"http://127.0.0.1:{self.port}"

    async def asyncTearDown(self):
        await self.http.close()
        await self.runner.cleanup()
        self.tmp.cleanup()

    async def events(self, query: str, out: list, ready: asyncio.Event):
        async with self.http.get(self.base + "/coord/events?" + query) as r:
            buf = ""
            async for raw in r.content:
                buf += raw.decode()
                while "\n\n" in buf:
                    block, buf = buf.split("\n\n", 1)
                    data = [l[6:] for l in block.split("\n") if l.startswith("data: ")]
                    if data:
                        out.append(json.loads(data[0]))
                        ready.set()

    async def test_unauthorized(self):
        async with aiohttp.ClientSession() as s:
            async with s.get(self.base + "/status") as r:
                self.assertEqual(r.status, 401)

    async def test_round_trip(self):
        got, ready = [], asyncio.Event()
        t = asyncio.create_task(self.events("cwd=C:/code/my-app&started=100&pid=7&claude_pid=55", got, ready))
        await asyncio.wait_for(ready.wait(), 3)
        self.assertEqual(got[0]["type"], "hello")
        cid = got[0]["coord_id"]
        async with self.http.post(self.base + "/coord/hook", json={"event": "session_start", "session_id": "S1",
                                                                     "claude_pid": 55, "transcript_path": ""}) as r:
            self.assertEqual((await r.json())["coord_id"], cid)
        r0 = self.svc.hub.new_relay(project="my-app", source="discord", chat_id=GEN, message_id="m1", author_id=OWNER,
                                    author_name="Nanda", is_owner=True, kind="task", text="t", summary="s")
        await self.svc.hub.route(r0)
        await asyncio.sleep(0.2)
        self.assertEqual(got[-1]["id"], r0.id)
        async with self.http.post(self.base + "/coord/reply", json={"coord_id": cid, "relay_id": r0.id, "text": "done"}) as r:
            d = await r.json()
            self.assertTrue(d["ok"], d)
        self.assertEqual(self.disc.sent[-1], (GEN, "done", "m1"))
        self.assertEqual(r0.status, "answered")
        async with self.http.post(self.base + "/coord/post", json={"coord_id": cid, "chat_id": "123", "text": "yo"}) as r:
            self.assertTrue((await r.json())["ok"])
        async with self.http.get(self.base + "/sessions") as r:
            ss = (await r.json())["sessions"]
            self.assertEqual((ss[0]["id"], ss[0]["session_id"], ss[0]["active_for_project"]), (cid, "S1", True))
        async with self.http.post(self.base + "/coord/send", json={"coord_id": cid, "to": "nobody", "text": "x"}) as r:
            self.assertEqual(r.status, 404)
        async with self.http.post(self.base + "/coord/reply", json={"relay_id": "nope", "text": "x"}) as r:
            self.assertEqual(r.status, 404)
        t.cancel()


class TelegramDown(ApiTests):
    """`ainanda post telegram` while tgcall-serve is off, with the serve.json a Windows restart leaves behind."""

    async def post(self) -> tuple[int, dict]:
        async with self.http.post(self.base + "/coord/post", json={"chat_id": "telegram", "text": "hi"}) as r:
            return r.status, await r.json(content_type=None) if r.content_type == "application/json" else {}

    def telegram(self, port: int | None) -> None:
        f = Path(self.tmp.name) / "tgcall.json"
        if port:
            f.write_text(json.dumps({"port": port, "token": "t"}))
        self.svc.platforms["telegram"] = TelegramSide(self.s, serve_file=f)

    async def test_stale_serve_file(self):
        with socket.socket() as sock:   # bound, not listening: nothing else can take the port, connects are refused
            sock.bind(("127.0.0.1", 0))
            self.telegram(sock.getsockname()[1])
            status, d = await self.post()
        self.assertEqual(status, 503)
        self.assertIn("tgcall-serve is not running", d["error"])

    async def test_no_serve_file(self):
        self.telegram(None)
        status, d = await self.post()
        self.assertEqual(status, 503)
        self.assertIn("tgcall-serve is not running", d["error"])

    async def test_connection_lost_mid_request_is_not_called_off(self):
        async def drop(reader, writer):
            await reader.read(100)
            writer.close()
        srv = await asyncio.start_server(drop, "127.0.0.1", 0)
        self.telegram(srv.sockets[0].getsockname()[1])
        status, d = await self.post()
        srv.close()
        self.assertEqual(status, 503)
        self.assertIn("may have gone through", d["error"])

    async def test_unexpected_error_has_a_reason_and_is_logged(self):
        with mock.patch.object(self.disc, "send", side_effect=OSError("boom")), self.assertLogs("ainanda", "ERROR"):
            async with self.http.post(self.base + "/coord/post", json={"chat_id": "123", "text": "yo"}) as r:
                self.assertEqual(r.status, 500)
                self.assertEqual((await r.json())["error"], "OSError: boom")

    async def test_unknown_path_stays_404(self):
        async with self.http.get(self.base + "/nope") as r:
            self.assertEqual(r.status, 404)


class ListenCli(ApiTests):
    """`ainanda listen` (no plugin): registers by session id, prints JSON lines, acks, re-attaches after a restart."""

    async def test_listen_reattach(self):
        import threading
        from unittest import mock

        from ainanda import cli

        aapi.PING_S = 0.3
        self.addCleanup(setattr, aapi, "PING_S", 15.0)
        with tempfile.TemporaryDirectory() as d:
            sf = Path(d, "serve.json")
            sf.write_text(json.dumps({"port": self.port, "token": "tok"}))
            with mock.patch.object(cli, "CHANNEL_SERVE_FILE", sf), mock.patch.object(cli, "SERVE_FILE", sf), \
                    mock.patch.dict("os.environ", {"CLAUDE_PID": "321"}):
                ident = cli.Identity("my-app", "abcdef1234")
                self.assertEqual(ident.key, "my-app-abcdef12")

                def run(out, secs):
                    th = threading.Thread(target=cli.listen, args=(ident, out, secs, 0.2), daemon=True)
                    th.start()
                    return th

                out1 = io.StringIO()
                th = run(out1, 1.5)
                for _ in range(40):
                    if "my-app-abcdef12" in self.svc.hub.coords:
                        break
                    await asyncio.sleep(0.05)
                c = self.svc.hub.coords["my-app-abcdef12"]
                self.assertEqual((c.session_id, c.claude_pid), ("abcdef1234", 321))
                self.assertIs(self.svc.hub.find("abcdef1234"), c)       # hooks can mark it busy by session id
                mk = lambda s: self.svc.hub.new_relay(project="my-app", source="discord", chat_id=GEN, message_id="m",
                                                      author_id=OWNER, author_name="Nanda", is_owner=True, kind="task",
                                                      text=s, summary=s)
                r1 = mk("first")
                await self.svc.hub.route(r1)
                await asyncio.to_thread(th.join, 5)
                lines = [json.loads(l) for l in out1.getvalue().splitlines()]
                self.assertEqual(lines[0]["event"], "listening")
                rel = [l for l in lines if l["event"] == "relay"]
                self.assertEqual((rel[0]["relay_id"], rel[0]["is_owner"]), (r1.id, True))
                self.assertTrue(r1.acked)
                # Monitor expired: the listener is gone but within the grace period the record stays the target
                for _ in range(40):
                    if c.connections == 0:
                        break
                    await asyncio.sleep(0.05)
                r2 = mk("nobody yet")
                await self.svc.hub.route(r2)
                self.assertEqual((r2.coord_id, r2.acked), (c.id, False))
                out2 = io.StringIO()
                th = run(out2, 1.0)
                await asyncio.to_thread(th.join, 5)
                ids = [json.loads(l).get("relay_id") for l in out2.getvalue().splitlines()]
                self.assertIn(r2.id, ids)          # re-attached to the same record, got what it missed
                self.assertNotIn(r1.id, ids)       # already acked: not repeated
                self.assertEqual(len([k for k in self.svc.hub.coords if k.startswith("my-app")]), 1)


class CliTimeout(unittest.TestCase):
    """The service takes the request but answers too late (Discord is slow)."""

    def setUp(self):
        from ainanda import cli
        self.cli = cli
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen()
        self.addCleanup(srv.close)
        p = mock.patch.object(cli, "serve_info", lambda: {"port": srv.getsockname()[1], "token": "t"})
        p.start()
        self.addCleanup(p.stop)

    def test_is_a_clear_error(self):
        with self.assertRaisesRegex(self.cli.CliError, "may have gone through"):
            self.cli.call("POST", "/coord/reply", {}, timeout=0.2)


class HookE2E(ApiTests):
    """The real hook.ts (bun) against the real API: session_start links, prompt/stop mark busy/idle."""

    async def test_hook_script(self):
        import os
        import shutil
        import subprocess

        bun = shutil.which("bun")
        if not bun:
            self.skipTest("bun not installed")
        plugin = Path(__file__).resolve().parent.parent / "ainanda-channel"
        if not (plugin / "node_modules").exists():
            self.skipTest("run bun install in ainanda-channel")
        with tempfile.TemporaryDirectory() as d:
            Path(d, "serve.json").write_text(json.dumps({"port": self.port, "token": "tok"}))
            c = self.svc.hub.register("", "C:/code/my-app", 100, 1, claude_pid=777)
            env = {**os.environ, "AINANDA_STATE_DIR": d, "AINANDA_CLAUDE_PID": "777", "AINANDA_COORDINATOR": "1"}

            def hook(event, payload):
                return asyncio.to_thread(subprocess.run, [bun, str(plugin / "hook.ts"), event], input=json.dumps(payload),
                                         text=True, env=env, capture_output=True, timeout=20)

            p = await hook("session_start", {"session_id": "S9", "cwd": "C:/code/my-site", "transcript_path": ""})
            self.assertEqual((p.returncode, p.stdout), (0, ""))   # silent, never blocks
            for _ in range(50):
                if c.session_id == "S9":
                    break
                await asyncio.sleep(0.1)
            self.assertEqual((c.session_id, c.project), ("S9", "my-site"))  # real folder comes from the hook
            await hook("prompt", {"session_id": "S9"})
            self.assertTrue(c.busy)
            await hook("stop", {"session_id": "S9"})
            self.assertFalse(c.busy)


class CliProjectOption(unittest.TestCase):
    """--project/--session are accepted before and after the command."""

    def run_listen(self, argv):
        from ainanda import cli
        seen = {}

        def fake_identity(project, session):
            seen["project"], seen["session"] = project, session
            return NS(key=f"{project}-x")

        with mock.patch.object(cli, "Identity", fake_identity), \
                mock.patch.object(cli, "listen", lambda ident, max_s=0: 0):
            with self.assertRaises(SystemExit):
                cli.main(argv)
        return seen

    def test_before_command(self):
        self.assertEqual(self.run_listen(["--project", "a", "listen"]), {"project": "a", "session": ""})

    def test_after_command(self):
        self.assertEqual(self.run_listen(["listen", "--project", "a", "--session", "s1"]),
                         {"project": "a", "session": "s1"})

    def test_before_kept_when_not_repeated(self):
        self.assertEqual(self.run_listen(["--project", "a", "--session", "s1", "listen", "--max", "1"]),
                         {"project": "a", "session": "s1"})


if __name__ == "__main__":
    unittest.main()

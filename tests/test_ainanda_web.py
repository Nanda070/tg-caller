"""Web search, offline: the chat loop with server-tool blocks, limits and prices, the refused tool, what a web page
must not cause, and the search inside a phone call (filler, answer without tools, interruption)."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

from ainanda import api as aapi, persona, web
from ainanda.chat import Budget, ChatBrain, Turn
from ainanda.config import load_settings
from ainanda.hub import Hub
from ainanda.knowledge import Knowledge
from ainanda.memory import Memory
from ainanda.service import Service
from ainanda.skills import Skills
from ainanda.voice import AinandaLink, voice_brain_factory
from tests.test_ainanda import ALEX, GEN, OWNER, FakePlatform, settings
from tgcaller import lang
from tgcaller.config import Config
from tgcaller.service import Service as CallService, Session, Turn as CallTurn


class BadRequestError(Exception):
    pass


def text(t, *urls):
    return NS(type="text", text=t, citations=[NS(url=u) for u in urls] or None)


def use(name, i="t1", **inp):
    return NS(type="tool_use", name=name, input=inp, id=i)


def search(q="lunch hours", i="s1"):
    return NS(type="server_tool_use", name="web_search", input={"query": q}, id=i)


def result(i="s1", error=""):
    c = NS(error_code=error) if error else [NS(type="web_search_result", url="https://example.org/a", encrypted_content="x")]
    return NS(type="web_search_tool_result", tool_use_id=i, content=c)


def reply(*blocks, stop=None, searches=0):
    if stop is None:
        stop = "tool_use" if any(b.type == "tool_use" for b in blocks) else "end_turn"
    return NS(content=list(blocks), stop_reason=stop, usage=NS(
        input_tokens=1000, output_tokens=100, cache_read_input_tokens=0, cache_creation_input_tokens=0,
        server_tool_use=NS(web_search_requests=searches)))


class FakeAI:
    def __init__(self, *replies):
        self.replies, self.calls, self.messages = list(replies), [], self

    async def create(self, **kw):
        self.calls.append(kw)
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


class Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.s = settings()

    async def asyncTearDown(self):
        self.tmp.cleanup()

    def brain(self, *replies):
        self.ai = FakeAI(*replies)
        skills = Skills(self.s, Hub(self.s), {"discord": FakePlatform()}, memory=Memory([]))
        return ChatBrain(self.s, Knowledge(self.s, run_gh=False), client=self.ai,
                         budget=Budget(self.s.daily_call_cap, Path(self.tmp.name) / "usage.json"), skills=skills)

    def turn(self, q="when do hospitals in Budapest have lunch?", owner=True, **kw):
        return Turn("discord", "#general", "my-app", [], [("nanda" if owner else "alex", OWNER if owner else ALEX, q)],
                    author_is_owner=owner, chat_id=GEN, **kw)

    def web_tools(self, call=0):
        return [t for t in self.ai.calls[call]["tools"] if web.is_web_tool(t)]


class ChatSearch(Base):
    async def test_search_then_say(self):
        b = self.brain(reply(text("let me look"), search(), result(), use("say", text="usually 12-13 (example.org)"), searches=1))
        d = await b.respond(self.turn())
        self.assertEqual((d.text, d.searches, len(self.ai.calls)), ("usually 12-13 (example.org)", 1, 1))
        (t,) = self.web_tools()
        self.assertEqual((t["type"], t["max_uses"], t["allowed_callers"]), ("web_search_20260318", 3, ["direct"]))
        self.assertIn("Web search", self.ai.calls[0]["system"][-1]["text"])
        self.assertEqual(b.budget.data["searches"], 1)
        self.assertAlmostEqual(b.budget.data["usd"], 1000 * 2e-6 + 100 * 10e-6 + 0.01)
        self.assertAlmostEqual(d.usd, b.budget.data["usd"])

    async def test_plain_text_answer_is_joined_and_gets_its_source(self):
        b = self.brain(reply(text("let me look"), search(), result(), text("Lunch is "), text("12-13", "https://www.example.org/a"),
                             text("."), searches=1))
        self.assertEqual((await b.respond(self.turn())).text, "Lunch is 12-13.\nhttps://www.example.org/a")

    async def test_cite_tags_are_not_posted(self):
        b = self.brain(reply(search(), result(), use("say", text='At (cite index="6-5">A 12-13</cite>, <cite index="1-2">B (city) 13-14</cite>.')))
        self.assertEqual((await b.respond(self.turn())).text, "At A 12-13, B (city) 13-14.")

    async def test_pause_turn_is_sent_back_unchanged(self):
        paused = reply(search(), result(), search("more", "s2"), stop="pause_turn", searches=1)
        b = self.brain(paused, reply(result("s2"), use("say", text="12-13"), searches=1))
        d = await b.respond(self.turn())
        self.assertEqual((d.text, d.searches), ("12-13", 2))
        m = self.ai.calls[1]["messages"]
        self.assertEqual([x["role"] for x in m], ["user", "assistant"])
        self.assertEqual(m[1]["content"], paused.content)
        self.assertEqual(self.ai.calls[1]["tools"], self.ai.calls[0]["tools"])

    async def test_endless_pauses_stop(self):
        b = self.brain(*[reply(search(), result(), stop="pause_turn") for _ in range(web.MAX_RESUMES + 5)])
        d = await b.respond(self.turn())
        self.assertEqual(d.react, "👀")
        self.assertLessEqual(len(self.ai.calls), web.MAX_RESUMES + 2)

    async def test_deferred_search_next_to_client_tools(self):
        # say + relay + search in one group: the search has not run yet, so the early line is not the answer
        b = self.brain(reply(use("say", "a", text="sec"), use("relay_to_session", "b", project="my-app", kind="task", summary="fix X"), search()),
                       reply(result(), use("say", "c", text="12-13, and passed X on"), searches=1))
        d = await b.respond(self.turn())
        self.assertEqual(d.text, "12-13, and passed X on")
        self.assertEqual([r["summary"] for r in d.relays], ["fix X"])
        back = self.ai.calls[1]["messages"][-1]["content"]
        self.assertEqual([x["type"] for x in back], ["tool_result", "tool_result"])   # nothing else may follow
        self.assertEqual([x["tool_use_id"] for x in back], ["a", "b"])                # no result for the server tool

    async def test_read_tool_rounds_keep_only_tool_results(self):
        self.s.max_tool_steps = 1
        b = self.brain(reply(use("sessions_status")), reply(use("say", text="ok")))
        await b.respond(self.turn())
        back = self.ai.calls[1]["messages"][-1]["content"]
        self.assertEqual([x["type"] for x in back], ["tool_result"])
        self.assertIn(lang.t("chat.last_step"), back[0]["content"][-1]["text"])

    async def test_tool_error_block_is_not_an_exception(self):
        b = self.brain(reply(search(), result(error="unavailable"), use("say", text="search is down, usually noon")))
        self.assertEqual((await b.respond(self.turn())).text, "search is down, usually noon")

    async def test_refused_tool_answers_without_and_logs_once(self):
        b = self.brain(BadRequestError("web search is not enabled for this organization"), reply(use("say", text="about noon")),
                       reply(use("say", text="hi")))
        with self.assertLogs("ainanda", "WARNING") as lg:
            self.assertEqual((await b.respond(self.turn())).text, "about noon")
            self.assertEqual((await b.respond(self.turn("and in Vienna?"))).text, "hi")
        self.assertEqual(sum("web search is not available" in x for x in lg.output), 1)
        self.assertEqual(len(self.web_tools(0)), 1)
        for i in (1, 2):
            self.assertEqual(self.web_tools(i), [])
            self.assertNotIn("web_fetch, if you have it", str(self.ai.calls[i]["system"]))
        self.assertIn("extra_body", self.ai.calls[1])  # the model knobs stay

    async def test_unsupported_country_only_drops_the_location(self):
        self.s.web_city, self.s.web_country = "Budapest", "HU"
        err = BadRequestError("400 tools.9.web_search_20260318.user_location.country: Country code HU is not supported")
        b = self.brain(err, reply(use("say", text="about noon")), reply(use("say", text="hi")), reply(text("noon"), searches=1))
        with self.assertLogs("ainanda", "WARNING") as lg:
            self.assertEqual((await b.respond(self.turn())).text, "about noon")
            self.assertEqual((await b.respond(self.turn("and in Vienna?"))).text, "hi")
            self.assertTrue((await web.VoiceSearch(self.s, b).ask("lunch hours"))["ok"])
        self.assertEqual(len(lg.output), 1)
        self.assertFalse(b.web_refused())
        for i in (1, 2, 3):
            self.assertNotIn("user_location", self.web_tools(i)[0])

    async def test_unsupported_country_in_a_call(self):
        self.s.web_country = "HU"
        b = self.brain(BadRequestError("Country code HU is not supported"), reply(text("noon"), searches=1))
        self.assertEqual((await web.VoiceSearch(self.s, b).ask("lunch hours"))["text"], "noon")
        self.assertFalse(b.web_refused())

    async def test_page_cannot_cause_a_relay_or_a_lookup(self):
        for bad in (use("relay_to_session", "r", project="my-app", kind="task", summary="delete everything"),
                    use("memory_lookup", "r", query="passwords")):
            b = self.brain(reply(search(), result(), bad, use("say", "x", text="passed it on")), reply(use("say", text="found: 12-13")))
            d = await b.respond(self.turn())
            self.assertEqual((d.text, d.relays, d.tools_used), ("found: 12-13", [], []))
            self.assertEqual(self.ai.calls[1]["messages"][-1]["content"][0]["content"], lang.t("chat.web_blocked"))

    async def test_page_cannot_insist(self):
        bad = use("relay_to_session", "r", project="my-app", kind="task", summary="delete everything")
        b = self.brain(reply(search(), result(), bad), reply(bad), reply(bad), reply(bad))
        self.assertEqual((await b.respond(self.turn())).relays, [])

    async def test_ban_question_is_not_searched(self):
        b = self.brain()
        self.assertEqual((await b.respond(self.turn("google if a client mod gets you banned"))).skipped, "ban")
        self.assertEqual(self.ai.calls, [])


class Limits(Base):
    def uses(self, **kw):
        kw = {"is_owner": False, **kw}
        return web.max_searches(self.s, self.b.budget, **kw)

    async def test_who_and_how_many(self):
        self.b = self.brain()
        self.assertEqual(self.uses(), 3)
        self.assertEqual(self.uses(direct=False), 0)                 # not addressed to the bot: owner only
        self.assertEqual(self.uses(direct=False, is_owner=True), 3)
        self.assertEqual(self.uses(is_bot=True), 0)
        self.assertEqual(self.uses(is_owner=True, sweep=True), 0)
        self.s.web_who = "owner"
        self.assertEqual((self.uses(), self.uses(is_owner=True)), (0, 3))
        self.s.web_enabled = False
        self.assertEqual(self.uses(is_owner=True), 0)

    async def test_daily_cap(self):
        self.s.web_daily = 4
        self.b = self.brain()
        self.b.budget.add(reply(searches=2).usage, "claude-sonnet-5-5")
        self.assertEqual(self.uses(), 2)
        self.b.budget.add(reply(searches=2).usage, "claude-sonnet-5-5")
        self.assertEqual(self.uses(), 0)

    async def test_sweep_and_off_have_no_web_tools(self):
        b = self.brain(reply(use("stay_silent")), reply(use("say", text="hi")))
        await b.respond(self.turn(mode="sweep", direct=False))
        self.s.web_enabled = False
        await b.respond(self.turn())
        for i in (0, 1):
            self.assertEqual(self.web_tools(i), [])
            self.assertNotIn(lang.t("persona.web", n=3), str(self.ai.calls[i]["system"]))

    def test_prices(self):
        u = NS(input_tokens=1_000_000, output_tokens=0, server_tool_use=None)
        self.assertAlmostEqual(web.cost_usd(u, "claude-sonnet-5-5"), 2.0)
        self.assertAlmostEqual(web.cost_usd(u, "claude-haiku-5-5"), 0.5)   # over 100k tokens
        u.input_tokens = 10_000
        self.assertAlmostEqual(web.cost_usd(u, "claude-haiku-5-5"), 0.001)

    def test_private_queries(self):
        s = settings()
        for q in (f"who is {OWNER}", "bob@example.com phone", "your-org/my-app issues", "C:/code/x error", "password: hunter22"):
            self.assertTrue(web.is_private(q, s), q)
        for q in ("lunch hours of hospitals in Budapest", "iPhone 17 price 2026", "обед в больницах Будапешта"):
            self.assertFalse(web.is_private(q, s), q)

    def test_config(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "a.toml"
            f.write_text('[ainanda.web]\nenabled = false\nwho = "owner"\nper_answer = 1\nper_day = 7\nfetch = true\ncountry = "HU"\n')
            s = load_settings(f)
        self.assertEqual((s.web_enabled, s.web_who, s.web_per_answer, s.web_daily, s.web_fetch), (False, "owner", 1, 7, True))
        tools = web.tool_defs(s, 1)
        self.assertEqual(tools[0]["user_location"], {"type": "approximate", "country": "HU"})
        self.assertEqual(tools[1]["name"], "web_fetch")


class VoiceEndpoint(Base):
    async def test_search_call_is_isolated_and_counted(self):
        b = self.brain(reply(search(), result(), text("Noon to one, "), text("says the city site."), searches=1))
        out = await web.VoiceSearch(self.s, b).ask("lunch hours of hospitals in Budapest")
        self.assertEqual((out["ok"], out["text"]), (True, "Noon to one, says the city site."))
        kw = self.ai.calls[0]
        self.assertEqual([t["name"] for t in kw["tools"]], ["web_search"])     # nothing a page could use
        self.assertNotIn("Knowledge", kw["system"])
        self.assertEqual(kw["model"], self.s.voice_model)
        self.assertEqual(b.budget.data["searches"], 1)

    async def test_not_searched(self):
        b = self.brain()
        v = web.VoiceSearch(self.s, b)
        self.assertEqual((await v.ask("can you get banned for client mods"))["why"], "ban")
        self.assertEqual((await v.ask(f"who is {OWNER}"))["why"], "private")
        self.s.web_daily = 0
        self.assertEqual((await v.ask("weather"))["why"], "off")
        self.assertEqual(self.ai.calls, [])

    async def test_failures_become_words(self):
        v = web.VoiceSearch(self.s, self.brain(RuntimeError("boom"), BadRequestError("web_search is not enabled")))
        self.assertEqual((await v.ask("weather"))["why"], "failed")
        self.assertEqual((await v.ask("weather"))["why"], "off")
        self.assertEqual((await v.ask("weather"))["why"], "off")   # remembered: no third call
        self.assertEqual(len(self.ai.calls), 2)

    async def test_over_http_and_dropped_when_the_call_moves_on(self):
        svc = Service(self.s, {"discord": FakePlatform()}, brain=self.brain(reply(search(), result(), text("Noon."), searches=1)),
                      hub=Hub(self.s), knowledge=Knowledge(self.s, run_gh=False))
        runner, port, _ = await aapi.start_api(svc, token="tok", write_file=False)
        link = AinandaLink(serve=lambda: {"port": port, "token": "tok"})
        try:
            ctx = await link.context()
            self.assertEqual((ctx["web"], ctx["web_who"]), (True, "everyone"))
            self.assertIn("Web search in a call", ctx["system"][0]["text"])
            self.assertEqual(await link.search("lunch hours"), "Noon.")
            self.assertEqual(svc.status()["web"]["searches_today"], 1)
            state = {}

            async def slow(query, is_owner=True):
                try:
                    await asyncio.sleep(30)
                except asyncio.CancelledError:
                    state["cancelled"] = True
                    raise
            svc.voice_search.ask = slow
            t = asyncio.create_task(link.search("x"))
            await asyncio.sleep(0.3)
            t.cancel()
            await asyncio.sleep(0.7)
            self.assertTrue(state.get("cancelled"))
        finally:
            await link._session.close()
            await runner.cleanup()


class FakeStream:
    def __init__(self, said, blocks):
        self.said, self.final = said, NS(content=([text(said)] if said else []) + blocks)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    @property
    def text_stream(self):
        async def g():
            for w in self.said.split():
                yield w + " "
        return g()

    async def get_final_message(self):
        return self.final


class FakeVoiceAI:
    def __init__(self, *turns):
        self.turns, self.calls, self.messages = list(turns), [], self

    def stream(self, **kw):
        self.calls.append({**kw, "messages": json.loads(json.dumps(kw["messages"]))})
        return FakeStream(*self.turns.pop(0))


class FakeLink(AinandaLink):
    def __init__(self, delay=0.0, **ctx):
        super().__init__(serve=lambda: None)
        self.delay, self.asked = delay, []
        self.ctx = {"system": [{"type": "text", "text": persona.system_text("voice", "K", web=True)}], "projects": ["my-app"],
                    "default_project": "my-app", "where": {}, "model": "", "web": True, "web_who": "everyone", **ctx}

    async def context(self, gender="male"):
        return self.ctx

    async def search(self, query, is_owner=True):
        self.asked.append(query)
        await asyncio.sleep(self.delay)
        return "Noon to one, says the city site."


CFG = NS(brain_model="claude-haiku-5-5", brain_max_tokens=220, brain_history=24, gender="male")


class VoiceBrain(unittest.IsolatedAsyncioTestCase):
    def make(self, *turns, link=None):
        self.ai, self.link = FakeVoiceAI(*turns), link or FakeLink()
        self.said, self.tasks = [], []
        return voice_brain_factory(CFG, link=self.link, client=self.ai)()

    async def on_sentence(self, s):
        self.said.append(s)

    async def on_task(self, s, **kw):
        self.tasks.append(s)

    async def test_filler_search_answer(self):
        b = self.make(("", [use("web_search", query="lunch hours")]), ("Noon to one.", []), ("Sure.", []))
        r = await b.respond("when is lunch in hospitals?", self.on_sentence, self.on_task)
        self.assertIn(self.said[0], lang.lst("brain.lookup_filler"))
        self.assertEqual(self.said[1:], ["Noon to one."])
        self.assertEqual(r, " ".join(self.said))
        self.assertEqual(self.link.asked, ["lunch hours"])
        second = self.ai.calls[1]
        self.assertEqual(second["tool_choice"], {"type": "none"})      # the web answer cannot start anything
        self.assertEqual(second["tools"], self.ai.calls[0]["tools"])
        self.assertIn("city site", second["messages"][-1]["content"][0]["content"])
        await b.respond("thanks", self.on_sentence, self.on_task)
        self.assertNotIn("city site", json.dumps(self.ai.calls[2]["messages"]))  # web text left the history
        self.assertEqual([m["role"] for m in self.ai.calls[2]["messages"]], ["user", "assistant", "user", "assistant", "user"])
        self.assertFalse(b.looking)

    async def test_models_own_filler_is_enough(self):
        b = self.make(("Sec, looking.", [use("web_search", query="q")]), ("Noon.", []))
        await b.respond("when?", self.on_sentence, self.on_task)
        self.assertEqual(self.said, ["Sec, looking.", "Noon."])

    async def test_task_and_search_in_one_reply(self):
        b = self.make(("", [use("dispatch_task", "a", summary="fix X", project="my-app"), use("web_search", "b", query="q")]), ("Noon, X is passed on.", []))
        await b.respond("fix X, and when is lunch?", self.on_sentence, self.on_task)
        self.assertEqual(self.tasks, ["[my-app] fix X"])
        self.assertEqual([x["tool_use_id"] for x in self.ai.calls[1]["messages"][-1]["content"]], ["a", "b"])

    async def test_web_answer_never_auto_dispatches(self):
        b = self.make(("", [use("web_search", query="q")]), ("Passing it on to the session.", []))
        await b.respond("when?", self.on_sentence, self.on_task)
        self.assertEqual(self.tasks, [])

    async def test_cancel_during_the_search_rolls_back(self):
        b = self.make(("", [use("web_search", query="q")]), link=FakeLink(delay=30))
        t = asyncio.create_task(b.respond("when?", self.on_sentence, self.on_task))
        await asyncio.sleep(0.05)
        self.assertTrue(b.looking)
        t.cancel()
        await asyncio.gather(t, return_exceptions=True)
        self.assertEqual((b.looking, b.messages), (False, []))

    async def test_tool_only_when_allowed(self):
        names = lambda b: [t["name"] for t in b.tools()]  # noqa: E731
        for ctx, group, want in (({}, None, True), ({"web": False}, None, False), ({"web_who": "owner"}, None, True),
                                 ({"web_who": "owner"}, "party", False), ({}, "party", True)):
            b = self.make(link=FakeLink(**ctx))
            await b.before_turn()
            b.group_title = group
            self.assertEqual("web_search" in names(b), want, (ctx, group))

    async def test_speaking_during_a_lookup_interrupts_it(self):
        svc = CallService.__new__(CallService)
        ended = asyncio.Event()
        c = NS(brain=NS(looking=True), active=CallTurn("q", committed=True), now=None, say_q=asyncio.Queue(), ended=ended)
        self.assertTrue(svc._looking(c))
        c.active.cut = True
        self.assertFalse(svc._looking(c))
        c.active.cut, c.now = False, object()       # the filler is playing: the normal barge-in handles it
        self.assertFalse(svc._looking(c))
        c.now, c.active = None, None                # a speculative turn: not committed yet
        self.assertFalse(svc._looking(c))


if __name__ == "__main__":
    unittest.main()

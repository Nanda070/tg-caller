"""AI Nanda as a call-center teammate, offline: tool loop, direct-mention guarantee, clarify-then-relay, follow-ups
with a fake clock, the 15-minute sweep, history rendering, sessions/memory tools, config."""
import asyncio
import datetime as dt
import tempfile
import unittest
from unittest import mock
from pathlib import Path
from types import SimpleNamespace as NS

from ainanda.chat import Budget, ChatBrain
from ainanda.config import load_settings
from ainanda.discord_side import image_blocks, render
from ainanda.engine import Engine, Msg
from ainanda.hub import Hub
from ainanda.knowledge import Knowledge
from ainanda.memory import Memory, clean
from ainanda.skills import Skills
from tests.test_ainanda import ALEX, GEN, OWNER, Clock, FakePlatform, settings

KEN = "100000000000000006"


class ScriptedAnthropic:
    """Each create() returns the next script: list of ('say', text) / ('say_to', (text, id)) / ('relay', {...}) /
    ('react', e) / ('silent', None) / ('tool', (name, input)) / ('text', str). Default: say 'ok'."""

    def __init__(self, *scripts):
        self.scripts = list(scripts)
        self.calls = []
        self.messages = self
        self.n = 0

    async def create(self, **kw):
        self.calls.append(kw)
        blocks = []
        for kind, val in (self.scripts.pop(0) if self.scripts else [("say", "ok")]):
            self.n += 1
            tid = f"tu{self.n}"
            if kind == "text":
                blocks.append(NS(type="text", text=val))
            elif kind == "say":
                blocks.append(NS(type="tool_use", name="say", input={"text": val}, id=tid))
            elif kind == "say_to":
                blocks.append(NS(type="tool_use", name="say", input={"text": val[0], "reply_to": val[1]}, id=tid))
            elif kind == "silent":
                blocks.append(NS(type="tool_use", name="stay_silent", input={}, id=tid))
            elif kind == "relay":
                blocks.append(NS(type="tool_use", name="relay_to_session", input=val, id=tid))
            elif kind == "react":
                blocks.append(NS(type="tool_use", name="react", input={"emoji": val}, id=tid))
            elif kind == "tool":
                blocks.append(NS(type="tool_use", name=val[0], input=val[1], id=tid))
        return NS(content=blocks, stop_reason="tool_use",
                  usage=NS(input_tokens=100, output_tokens=10, cache_read_input_tokens=50, cache_creation_input_tokens=0))


class SweepPlatform(FakePlatform):
    """Discord fake with a message log for since() / history() and read()."""

    def __init__(self):
        super().__init__("discord")
        self.log: list[dict] = []
        self.read_calls = []

    def add(self, mid, author, text, bot=False):
        self.log.append({"id": mid, "author_id": author, "is_bot": bot, "line": f"[18:00] {author}: {text} #{mid}"})

    async def since(self, chat_id, after, limit=60):
        return [i for i in self.log if after is None or int(i["id"]) > int(after)][-limit:]

    async def history(self, chat_id, limit, before=None):
        b = int(before) if before and before.isdigit() else None
        return [i["line"] for i in self.log if b is None or int(i["id"]) < b][-limit:]

    async def read(self, ref, limit, before, thread=False, current=""):
        self.read_calls.append((ref, limit, before, thread))
        if ref == "public":
            raise PermissionError("public community channel (Sans' area)")
        lines = [i["line"] for i in self.log][-limit:]
        return lines, f"Discord #{ref}", "123" if len(self.log) > limit else ""


class Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.clock = Clock(10_000.0)
        self.s = settings(nudge_after_s=600, max_nudges=3, sweep_interval_s=900)
        self.hub = Hub(self.s, clock=self.clock)
        self.disc = SweepPlatform()
        self.tg = FakePlatform("telegram")

    async def asyncTearDown(self):
        self.tmp.cleanup()

    def engine(self, *scripts, memory=None):
        self.ai = ScriptedAnthropic(*scripts)
        platforms = {"discord": self.disc, "telegram": self.tg}
        self.skills = Skills(self.s, self.hub, platforms, memory=memory or Memory([]))
        brain = ChatBrain(self.s, Knowledge(self.s, run_gh=False), client=self.ai,
                          budget=Budget(self.s.daily_call_cap, Path(self.tmp.name) / "usage.json"), skills=self.skills)
        self.e = Engine(self.s, brain, self.hub, platforms, clock=self.clock)
        return self.e

    def msg(self, text, author=ALEX, name="alex", mid="m1", **kw):
        return Msg("discord", GEN, mid, author, name, text, **kw)

    async def settle(self):
        await asyncio.sleep(self.s.debounce_s * 3)

    def session(self, project="my-app", title="Merge PRs"):
        c = self.hub.register(project, f"C:/code/{project}", 1, 1)
        c.title = title
        q = self.hub.connect(c)
        q.get_nowait()
        return c, q


class ToolLoop(Base):
    async def test_reads_sessions_then_answers(self):
        c, _ = self.session()
        self.hub.activity(c.id, "prompt")
        e = self.engine([("tool", ("sessions_status", {}))], [("say", "my-app is busy merging PRs")])
        await e.incoming(self.msg("what is the session doing?", author=OWNER, name="Nanda"))
        await self.settle()
        self.assertEqual(len(self.ai.calls), 2)
        second = self.ai.calls[1]["messages"]
        self.assertEqual([m["role"] for m in second], ["user", "assistant", "user"])
        result = second[2]["content"][0]
        self.assertEqual(result["type"], "tool_result")
        self.assertIn("Merge PRs", result["content"])
        self.assertIn("busy", result["content"])
        self.assertIn("my-site: no live session", result["content"])   # honest: nothing there
        self.assertEqual(self.disc.sent, [(GEN, "my-app is busy merging PRs", None)])
        self.assertEqual(self.hub.relays, {})                           # answered itself, no relay

    async def test_tool_list_is_stable_and_cached(self):
        e = self.engine([("tool", ("read_channel", {"channel": "here"}))], [("say", "read it")])
        self.disc.add("1", ALEX, "hello")
        await e.incoming(self.msg("what did alex say?"))
        await self.settle()
        a, b = self.ai.calls
        self.assertEqual([t["name"] for t in a["tools"]], [t["name"] for t in b["tools"]])
        self.assertIn("read_channel", [t["name"] for t in a["tools"]])
        self.assertEqual(a["messages"][0]["content"][0]["cache_control"], {"type": "ephemeral"})
        self.assertEqual(self.disc.read_calls[0][0], GEN)               # "here" = this chat
        self.assertIn("hello", b["messages"][2]["content"][0]["content"])

    async def test_step_cap_then_must_answer(self):
        self.s.max_tool_steps = 2
        reads = [[("tool", ("memory_lookup", {"query": "x"}))] for _ in range(3)]
        e = self.engine(*reads)
        await e.incoming(self.msg("who owns P.5?"))
        await self.settle()
        # 2 lookups, a 3rd response that still only reads, then one direct-answer nudge (script runs out: "ok")
        self.assertEqual(len(self.ai.calls), 4)
        last_step = self.ai.calls[2]["messages"][-1]["content"]
        self.assertEqual([b["type"] for b in last_step], ["tool_result"])  # web search on: only results may follow
        self.assertIn("last lookup", last_step[0]["content"][-1]["text"])
        self.assertEqual(self.disc.sent, [(GEN, "ok", None)])

    async def test_public_channel_is_refused(self):
        e = self.engine([("tool", ("read_channel", {"channel": "public"}))], [("say", "can't read that")])
        await e.incoming(self.msg("read #general of phoecord"))
        await self.settle()
        self.assertIn("Not allowed", self.ai.calls[1]["messages"][2]["content"][0]["content"])

    async def test_usage_is_counted_per_call(self):
        e = self.engine([("tool", ("sessions_status", {}))], [("say", "x")])
        await e.incoming(self.msg("status?"))
        await self.settle()
        self.assertEqual(e.brain.budget.data["calls"], 2)
        self.assertEqual(e.brain.budget.data["by_model"], {"claude-sonnet-5-5": 2})


class DirectMentions(Base):
    async def test_silent_on_a_mention_gets_a_second_chance(self):
        # ken: "<@bot> alo" got only 👀 before
        e = self.engine([("silent", None)], [("say", "алло, чё как?")])
        await e.incoming(self.msg("alo", author=KEN, name="ken"))
        await self.settle()
        self.assertEqual(len(self.ai.calls), 2)
        self.assertEqual(self.disc.sent, [(GEN, "алло, чё как?", None)])
        self.assertEqual(self.disc.reacts, [])

    async def test_bare_mention_looks_at_the_chat(self):
        e = self.engine([("react", "👀")], [("say", "ken, про билд: он зелёный по снапшоту")])
        await e.incoming(self.msg("", author=KEN, name="ken"))
        await self.settle()
        first = self.ai.calls[0]["messages"][0]["content"][0]["text"]
        self.assertIn("tagged you with no text", first)
        self.assertEqual(self.disc.sent[0][1], "ken, про билд: он зелёный по снапшоту")

    async def test_no_word_for_word_repeat(self):
        e = self.engine([("say", "first answer")], [("say", "first answer")], [("say", "something new")])
        await e.incoming(self.msg("q1", mid="m1"))
        await self.settle()
        await e.incoming(self.msg("", mid="m2"))
        await self.settle()
        self.assertEqual([x[1] for x in self.disc.sent], ["first answer", "something new"])
        self.assertIn("first answer", self.ai.calls[1]["messages"][0]["content"][0]["text"])  # it was shown its lines

    async def test_reaction_is_enough_for_thanks(self):
        e = self.engine([("react", "👍")])
        await e.incoming(self.msg("ok thanks"))
        await self.settle()
        self.assertEqual((len(self.ai.calls), self.disc.sent, self.disc.reacts), (1, [], [("m1", "👍")]))

    async def test_teammate_request_is_not_a_task(self):
        e = self.engine([("say", "спрошу, но решает Nanda"),
                         ("relay", {"project": "my-app", "kind": "task", "summary": "ken: merge #5"})])
        await e.incoming(self.msg("merge #5", author=KEN, name="ken"))
        await self.settle()
        (r,) = self.hub.relays.values()
        self.assertEqual(r.kind, "question")
        self.assertEqual(self.e.tracks, {})  # follow-ups only for the owner's relays


class ClarifyThenRelay(Base):
    async def test_vague_task_one_question_then_relay(self):
        c, q = self.session()
        e = self.engine([("say", "куда, my-app или my-site?")],
                        [("say", "кинул в my-site"),
                         ("relay", {"project": "my-site", "kind": "task", "summary": "deploy my-site to prod"})])
        await e.incoming(self.msg("задеплой", author=OWNER, name="Nanda", mid="m1"))
        await self.settle()
        self.assertEqual(self.hub.relays, {})                           # asked first, nothing relayed
        self.assertIn("ONE short clarifying question", self.ai.calls[0]["system"][0]["text"])
        await e.incoming(self.msg("сайт", author=OWNER, name="Nanda", mid="m2"))
        await self.settle()
        (r,) = self.hub.relays.values()
        self.assertEqual((r.project, r.kind, r.is_owner), ("my-site", "task", True))
        self.assertIn(r.id, e.tracks)


class FollowUps(Base):
    async def owner_relay(self, with_session=True):
        if with_session:
            self.c, self.q = self.session()
        e = self.engine([("say", "кинул"), ("relay", {"project": "my-app", "kind": "task", "summary": "release 1.3.4"})])
        await e.incoming(self.msg("го релиз 1.3.4", author=OWNER, name="Nanda"))
        await self.settle()
        (r,) = self.hub.relays.values()
        return e, r

    async def test_taken_then_nudges_then_answer_stops_them(self):
        e, r = await self.owner_relay()
        self.disc.sent.clear()
        self.hub.ack([r.id], self.c.id)
        await e.relays_acked(self.hub.take_acked())
        self.assertEqual(self.disc.sent, [(GEN, 'session my-app "Merge PRs" took it', "m1")])
        await e.relays_acked(self.hub.take_acked())                      # only once
        self.assertEqual(len(self.disc.sent), 1)
        self.clock.t += 599
        await e.followup_tick()
        self.assertEqual(len(self.disc.sent), 1)
        self.clock.t += 2
        await e.followup_tick()
        self.assertEqual(len(self.disc.sent), 2)
        self.assertIn(f"{r.id}: no answer yet (10 min)", self.disc.sent[-1][1])
        self.assertIn("picked up", self.disc.sent[-1][1])               # honest state from the hub
        self.clock.t += 300
        await e.followup_tick()
        self.assertEqual(len(self.disc.sent), 2)                         # not more often than every 10 min
        # a progress update resets the timer
        await e.deliver(r, "building…")
        self.hub.answered(r.id, self.c.id, final=False, text="building…")
        self.clock.t += 400
        await e.followup_tick()
        self.assertEqual(len(self.disc.sent), 3)                         # the progress line, no nudge
        await e.deliver(r, "1.3.4 is out")
        self.hub.answered(r.id, self.c.id, final=True, text="1.3.4 is out")
        self.clock.t += 5000
        await e.followup_tick()
        self.assertEqual(self.disc.sent[-1][1], "1.3.4 is out")
        self.assertEqual(e.tracks, {})

    async def test_still_followed_after_a_restart(self):
        e = self.engine()
        r = self.hub.new_relay(project="my-app", source="discord", chat_id=GEN, message_id="m1", author_id=OWNER,
                               author_name="Nanda", is_owner=True, kind="task", text="x", summary="x")
        await self.hub.route(r)
        e = self.engine()   # a new process with the relay loaded from its file
        self.clock.t += self.s.nudge_after_s + 1
        await e.followup_tick()
        self.assertEqual(len(self.disc.sent), 1)
        self.assertIn(r.id, self.disc.sent[0][1])

    async def test_queued_relay_nudge_says_so_and_caps(self):
        e, r = await self.owner_relay(with_session=False)
        self.disc.sent.clear()
        for _ in range(6):
            self.clock.t += 601
            await e.followup_tick()
        self.assertEqual(len(self.disc.sent), 3)                         # max_nudges
        self.assertIn("queued", self.disc.sent[0][1])

    async def test_telegram_owner_gets_taken(self):
        c, q = self.session()
        e = self.engine([("relay", {"project": "my-app", "kind": "task", "summary": "check CI"})])
        await e.incoming(Msg("telegram", "owner", "5", OWNER, "Nanda", "глянь CI"))
        await self.settle()
        (r,) = self.hub.relays.values()
        self.hub.ack([r.id])
        await e.relays_acked(self.hub.take_acked())
        self.assertEqual(self.tg.sent[-1], ("owner", 'session my-app "Merge PRs" took it', None))


class Sweep(Base):
    async def test_first_look_only_remembers_then_new_messages_go_to_the_brain(self):
        e = self.engine([("silent", None)], [("say_to", ("кст, может через кеш? быстрее", "3"))])
        self.disc.add("1", ALEX, "old stuff")
        await e.sweep_tick()                                             # first look: marker only
        self.assertEqual(self.ai.calls, [])
        self.disc.add("2", KEN, "how do we speed up the loader?")
        self.clock.t += 100
        await e.sweep_tick()                                             # too early
        self.assertEqual(self.ai.calls, [])
        self.clock.t += 900
        await e.sweep_tick()
        self.assertEqual(len(self.ai.calls), 1)
        text = self.ai.calls[0]["messages"][0]["content"][0]["text"]
        self.assertIn("Nobody tagged you", text)
        self.assertIn("speed up the loader", text)
        self.assertNotIn("old stuff\n", text.split("Nobody tagged you")[1])
        self.assertEqual(self.disc.sent, [])                             # stayed silent, no 👀 either
        self.assertEqual(self.disc.reacts, [])
        self.disc.add("3", ALEX, "maybe cache the plugin list?")
        self.clock.t += 901
        await e.sweep_tick()
        self.assertEqual(self.disc.sent, [(GEN, "кст, может через кеш? быстрее", "3")])

    async def test_nothing_new_or_only_own_or_handled_no_model_call(self):
        e = self.engine()
        self.disc.add("1", ALEX, "x")
        await e.sweep(GEN)
        self.disc.add("2", self.s.bot_id, "my own line", bot=True)
        await e.sweep(GEN)
        e._handled.append("3")
        self.disc.add("3", ALEX, "<@bot> already answered")
        await e.sweep(GEN)
        self.disc.add("4", ALEX, "can phoecord get me banned?")
        await e.sweep(GEN)
        self.assertEqual(self.ai.calls, [])

    async def test_sweep_never_creates_tasks_or_relays(self):
        e = self.engine([("relay", {"project": "my-app", "kind": "task", "summary": "x"})])
        self.disc.add("1", OWNER, "x")
        await e.sweep(GEN)
        self.disc.add("2", OWNER, "someone should fix the build")
        await e.sweep(GEN)
        self.assertEqual(self.hub.relays, {})

    async def test_message_waiting_for_its_answer_is_not_swept(self):
        e = self.engine([("say", "yes")])
        self.disc.add("1", ALEX, "hi")
        await e.sweep(GEN)
        self.disc.add("2", ALEX, "@bot is it ready?")
        await e.incoming(self.msg("is it ready?", mid="2"))
        await e.sweep(GEN)   # inside the debounce pause
        await self.settle()
        self.assertEqual([t for _, t, _ in self.disc.sent], ["yes"])

    async def test_off_when_interval_zero(self):
        self.s.sweep_interval_s = 0
        e = self.engine()
        self.disc.add("1", ALEX, "x")
        await e.sweep_tick()
        self.assertEqual(e._seen, {})


class HistoryRendering(unittest.TestCase):
    def m(self, **kw):
        base = dict(id=55, content="look", created_at=dt.datetime(2026, 12, 19, 17, 46, tzinfo=dt.timezone.utc),
                    author=NS(id=7, display_name="ken", bot=False), attachments=[], embeds=[], stickers=[],
                    reference=None)
        base.update(kw)
        return NS(**base)

    def test_files_embeds_stickers_reply(self):
        bot = NS(id=99, display_name="AI Nanda", bot=True)
        line = render(self.m(attachments=[NS(filename="crash.png"), NS(filename="loader.log")],
                             embeds=[NS(title="PR #12: fix splash", type="rich")], stickers=[NS(name="pepe")],
                             reference=NS(message_id=44, resolved=NS(author=bot))), bot_id=99)
        self.assertIn("ken (7) ↪ AI Nanda: look", line)
        self.assertIn("[files: crash.png, loader.log]", line)
        self.assertIn("[embed: PR #12: fix splash]", line)
        self.assertIn("[sticker: pepe]", line)
        self.assertTrue(line.endswith("#55"))

    def test_own_lines_and_gif_embed(self):
        line = render(self.m(author=NS(id=99, display_name="AI Nanda", bot=True), content="",
                             embeds=[NS(title="", description="", url="https://tenor.com/x", type="gifv")]), bot_id=99)
        self.assertIn("AI Nanda (you)", line)
        self.assertIn("[embed: https://tenor.com/x]", line)

    def test_partial_note_in_prompt(self):
        from ainanda.chat import Turn
        t = Turn(source="discord", chat_label="#x", default_project="my-app", history=["[1] a: b"],
                 new=[("alex", ALEX, "hi")], author_is_owner=False)
        self.assertIn("only the last 1 messages", ChatBrain.render(t))


class SkillsAndMemory(Base):
    async def test_sessions_status_lists_relays_with_age(self):
        c, q = self.session()
        r = self.hub.new_relay(project="my-app", source="discord", chat_id=GEN, message_id="m", author_id=OWNER,
                               author_name="Nanda", is_owner=True, kind="task", text="x", summary="release 1.3.4")
        await self.hub.route(r)
        self.hub.ack([r.id])
        self.clock.t += 360
        self.engine()
        out = self.skills.sessions_status()
        self.assertIn(f"{r.id} [task] from Nanda, 6m ago: release 1.3.4 -> taken, no answer yet", out)
        self.assertIn("[new requests go here]", out)
        self.assertIn("my-site: no live session", out)

    async def test_read_here_from_telegram_is_its_own_history(self):
        self.engine()
        out = await self.skills.run("read_channel", {"channel": "here"}, source="telegram", chat_id="owner")
        self.assertIn("alex: yo", out)          # FakePlatform's Telegram history, not a Discord lookup
        self.assertEqual(self.disc.read_calls, [])

    def test_memory_lookup_and_secret_filter(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "ken-does-own-re.md").write_text(
                "# ken\nken does his own reverse engineering, never route to Nanda.\nDISCORD_BOT_TOKEN=abc123456789\n",
                encoding="utf-8")
            (Path(d) / "other.md").write_text("# release\nreleases go in order 1.3.6 -> 1.3.7\n", encoding="utf-8")
            (Path(d) / "sub").mkdir()
            (Path(d) / "sub" / "ledger.md").write_text("Ruling: no squash merges, rebase only\n", encoding="utf-8")
            m = Memory([d])
            out = m.lookup("who does reverse engineering for ken?")
            self.assertIn("own reverse engineering", out)
            self.assertNotIn("abc123456789", out)
            self.assertIn("rebase only", m.lookup("squash merge"))
            self.assertEqual(m.lookup("zzzz qqqq"), "")
            g = Memory([str(Path(d) / "*" / "ledger.md")])
            self.assertIn("rebase", g.lookup("squash"))

    def test_clean(self):
        self.assertEqual(clean("a\napi_key: sk-ant-xyz123456\nb\npassword = hunter2hunter"), "a\nb")


IMG = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "aGk="}}


class Pictures(Base):
    async def test_new_message_pictures_go_to_the_model(self):
        e = self.engine([("say", "timeout to dl2")])
        await e.incoming(self.msg("what is this error?", mid="555", images=[IMG]))
        await self.settle()
        first = self.ai.calls[0]["messages"][0]["content"]
        self.assertEqual(first[0]["cache_control"], {"type": "ephemeral"})
        self.assertIn("alex #555", first[1]["text"])
        self.assertEqual(first[2], IMG)

    async def test_view_image_returns_image_blocks(self):
        async def images(ref, message_id, current=""):
            self.seen = (ref, message_id, current)
            return [IMG], "[18:00] mark: look #777"
        self.disc.images = images
        e = self.engine([("tool", ("view_image", {"message_id": "#777"}))], [("say", "quests in activities")])
        await e.incoming(self.msg("what is on mark's screenshot?"))
        await self.settle()
        self.assertEqual(self.seen, (GEN, "777", GEN))
        result = self.ai.calls[1]["messages"][2]["content"][0]
        self.assertEqual(result["type"], "tool_result")
        self.assertEqual(result["content"][0]["type"], "text")
        self.assertEqual(result["content"][1], IMG)

    async def test_media_type_comes_from_the_bytes(self):
        def att(name, ct, data):
            return NS(filename=name, content_type=ct, size=10, read=mock.AsyncMock(**data))
        out = await image_blocks([att("a.webp", "image/webp", {"return_value": b"\x89PNG\r\n\x1a\n..."}),   # live 2026-12-22
                                  att("b.png", "image/png", {"side_effect": ConnectionError()}),
                                  att("c.png", "image/png", {"return_value": b"RIFF1234WEBPVP8 "})])
        self.assertEqual([b["source"]["media_type"] for b in out], ["image/png", "image/webp"])

    async def test_view_image_off_when_disabled(self):
        self.s.see_images = False
        self.disc.images = None
        self.engine()
        out = await self.skills.run("view_image", {"message_id": "1"}, source="discord", chat_id=GEN)
        self.assertIsInstance(out, str)

    async def test_image_blocks_keep_only_small_pictures(self):
        class A:
            def __init__(self, name, ct, size):
                self.filename, self.content_type, self.size = name, ct, size
            async def read(self):
                return b"hi"
        out = await image_blocks([A("a.png", "image/png", 10), A("log.txt", "text/plain", 10),
                                  A("big.jpg", "image/jpeg", 10_000_000), A("b.JPG", None, 10)])
        self.assertEqual([b["source"]["media_type"] for b in out], ["image/png", "image/jpeg"])
        self.assertEqual(out[0]["source"]["data"], "aGk=")


class Config(unittest.TestCase):
    def test_new_keys_and_old_model_key(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "a.toml"
            f.write_text('[ainanda]\nchat_model = "claude-sonnet-5-5"\nvoice_model = "claude-haiku-5-5"\n'
                         'memory_paths = ["C:/x"]\nsweep_interval_s = 600\nsweep_channels = ["1"]\nmax_tool_steps = 2\n',
                         encoding="utf-8")
            s = load_settings(f)
            self.assertEqual((s.chat_model, s.voice_model, s.memory_paths, s.sweep_interval_s, s.sweep_channels,
                              s.max_tool_steps), ("claude-sonnet-5-5", "claude-haiku-5-5", ["C:/x"], 600.0, ["1"], 2))
            f.write_text('[ainanda]\nmodel = "claude-haiku-5-5"\n', encoding="utf-8")
            self.assertEqual(load_settings(f).chat_model, "claude-haiku-5-5")
            f.write_text('[ainanda]\n', encoding="utf-8")
            self.assertEqual(load_settings(f).chat_model, "claude-sonnet-5-5")


if __name__ == "__main__":
    unittest.main()

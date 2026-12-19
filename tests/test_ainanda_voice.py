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
from ainanda import persona, session_info
from ainanda.hub import Hub
from ainanda.knowledge import Knowledge
from ainanda.service import Service
from ainanda.telegram_side import TelegramSide
from ainanda.voice import AinandaLink, split_project, voice_brain_factory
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
            {"type": "ai-title", "aiTitle": "Генерал чат"},
            {"type": "last-prompt", "lastPrompt": "давай доведём до идеала"},
            {"type": "pr-link", "prNumber": "1128"},
        ])
        i = session_info.read_info(f)
        self.assertEqual((i.title, i.last_prompt, i.pr), ("Генерал чат", "давай доведём до идеала", "#1128"))
        f2 = transcript(self.tmp.name, [{"type": "ai-title", "aiTitle": "auto"}, {"type": "custom-title", "customTitle": "PR сливаем"}])
        self.assertEqual(session_info.read_info(f2).title, "PR сливаем")

    def test_transcript_path_guess(self):
        with mock.patch.object(session_info, "PROJECTS_DIR", Path(self.tmp.name)):
            d = Path(self.tmp.name) / "C--code-phoecord"
            d.mkdir()
            (d / "abc.jsonl").write_text("{}")
            self.assertEqual(session_info.transcript_path("C:\\code\\phoecord", "abc"), str(d / "abc.jsonl"))
            self.assertEqual(session_info.transcript_path("C:\\code\\phoecord", "nope"), "")

    async def test_where_and_status_in_words(self):
        f = transcript(self.tmp.name, [{"type": "ai-title", "aiTitle": "PR сливаем"},
                                       {"type": "last-prompt", "lastPrompt": "смержи всё и подожди CI"}])
        self.assertIn("нет открытой сессии", self.hub.where("phoecord")["text"])
        c = self.hub.register("phoecord", "C:/code/phoecord", 100, 1)
        c.transcript = f
        q = self.hub.connect(c)
        self.hub.refresh_transcripts()
        self.hub.activity(c.id, "prompt")
        w = self.hub.where("phoecord")["text"]
        self.assertIn("сессия phoecord «PR сливаем»", w)
        self.assertIn("сейчас занята: «смержи всё и подожди CI»", w)
        r, merged = await self.hub.voice_relay("call1", "phoecord", "проверь CI", OWNER)
        self.assertFalse(merged)
        self.assertTrue(self.hub.relay_state(r).startswith("отправлено: сессия phoecord «PR сливаем»"))
        self.hub.ack([r.id], c.id)
        self.assertTrue(self.hub.relay_state(r).startswith("взяла:"))
        self.hub.answered(r.id, c.id, text="CI зелёный")
        self.assertEqual(self.hub.relay_state(r), "ответила: «CI зелёный»")
        block = persona.state_block(self.hub, ["VALORANT", "phoecord"], call_key="call1")
        self.assertIn("- VALORANT: по VALORANT сейчас нет открытой сессии", block)
        self.assertIn("ответила: «CI зелёный»", block)
        self.assertIn(r.id, block)
        self.assertNotIn(r.id, persona.state_block(self.hub, ["phoecord"], call_key="other-call"))

    async def test_voice_requests_of_one_call_merge_into_one_relay(self):
        c = self.hub.register("phoecord", "C:/code/phoecord", 100, 1)
        q = self.hub.connect(c)
        q.get_nowait()
        r1, m1 = await self.hub.voice_relay("call1", "phoecord", "смержи 1128", OWNER)
        r2, m2 = await self.hub.voice_relay("call1", "phoecord", "и changelog", OWNER)
        r3, m3 = await self.hub.voice_relay("call1", "VALORANT", "задеплой сайт", OWNER)
        r4, m4 = await self.hub.voice_relay("call2", "phoecord", "другой звонок", OWNER)
        self.assertEqual((r1.id, m1, m2, m3, m4), (r2.id, False, True, False, False))
        self.assertEqual(r1.summary, "- смержи 1128\n- и changelog")
        self.assertEqual(q.get_nowait()["type"], "relay")
        fu = q.get_nowait()
        self.assertEqual((fu["type"], fu["text"]), ("followup", "и changelog"))
        self.assertNotEqual(r3.id, r1.id)
        self.assertNotEqual(r4.id, r1.id)
        self.hub.answered(r1.id, c.id, text="готово")
        r5, m5 = await self.hub.voice_relay("call1", "phoecord", "ещё одно", OWNER)
        self.assertFalse(m5)  # answered relays are not reopened


class SharedPersona(unittest.TestCase):
    def test_owner_rulings(self):
        v = persona.system_text("voice", "K", "female")
        self.assertIn("в женском роде", v)
        self.assertIn("в мужском роде", persona.system_text("chat", "K"))
        for must in ("Никогда не придумывай статус", "Не повторяйся", "Мат можно свободно", "каждый раз по-разному",
                     "hang_up", "перебил тебя"):
            self.assertIn(must, v, must)
        self.assertNotIn("{gender}", v)

    def test_same_core_for_chat_and_voice(self):
        chat, voice = persona.system_text("chat", "K"), persona.system_text("voice", "K")
        for t in (chat, voice):
            self.assertIn(persona.CORE.split("{gender}")[1][:200], t)
            self.assertIn(persona.RELAY, t)
            self.assertTrue(t.endswith("# Знания\nK"))
        self.assertIn("синтезатор речи", voice)
        self.assertNotIn("синтезатор речи", chat)
        self.assertIn("Куда уйдёт сейчас", persona.RELAY)
        self.assertIn("по-разному", persona.RELAY)

    def test_split_project(self):
        self.assertEqual(split_project("[VALORANT] задеплой", "phoecord"), ("VALORANT", "задеплой"))
        self.assertEqual(split_project("без проекта", "phoecord"), ("phoecord", "без проекта"))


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
                          {"type": "text", "text": "Куда уйдёт сейчас:\n- VALORANT: сессия VALORANT «сайт»"}],
               "projects": ["VALORANT", "phoecord"], "default_project": "phoecord",
               "where": {"VALORANT": "сессия VALORANT «сайт»"}}
        client = FakeStreamingClient(("Кидаю в VALORANT, в сессию про сайт.", [{"summary": "задеплой сайт", "project": "VALORANT"}]),
                                     ("Ага.", []))
        Brain = voice_brain_factory(self.cfg(), link=FakeLink(ctx), client=client)
        b = Brain()
        said, tasks = [], []

        async def on_sentence(s):
            said.append(s)

        async def on_task(s):
            tasks.append(s)

        await b.respond("задеплой сайт вал", on_sentence, on_task)
        kw = client.calls[0]
        self.assertEqual(kw["system"], ctx["system"])
        self.assertEqual(kw["tools"][0]["input_schema"]["properties"]["project"]["enum"], ["VALORANT", "phoecord"])
        self.assertEqual([x["name"] for x in kw["tools"]], ["dispatch_task", "hang_up"])  # hang_up kept
        self.assertEqual(b.link_gender if hasattr(b, "link_gender") else "female", "female")
        self.assertEqual(tasks, ["[VALORANT] задеплой сайт"])
        self.assertTrue(said)
        await b.respond("ок", on_sentence, on_task)
        tr = b.messages[-2]["content"][0]  # second user turn starts with the tool result
        self.assertEqual(tr["type"], "tool_result")
        self.assertEqual(tr["content"], "передано (VALORANT): сессия VALORANT «сайт»")

    async def test_falls_back_without_ainanda(self):
        import tgcaller.brain as tb

        client = FakeStreamingClient(("Ок, кидаю.", [{"summary": "x"}]))
        Brain = voice_brain_factory(self.cfg(), link=FakeLink(None), client=client)
        tasks = []

        async def noop(s):
            pass

        async def on_task(s):
            tasks.append(s)

        await Brain().respond("сделай x", noop, on_task)
        self.assertEqual(client.calls[0]["system"], tb.system_prompt("female"))
        self.assertEqual([x["name"] for x in client.calls[0]["tools"]], ["dispatch_task", "hang_up"])
        self.assertEqual(tasks, ["x"])


class CallRoundTrip(unittest.IsolatedAsyncioTestCase):
    """tgcall events -> voice relays (merged) -> coordinator answer -> spoken into the call or texted after it."""

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.s = settings(tg_route_voice_tasks=True, tg_project="phoecord")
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
        c = hub.register("VALORANT", "C:/code/VALORANT", 1, 1)
        q = hub.connect(c)
        await self.tg.on_event({"type": "call_started", "call_id": "c1", "ts": 0})
        self.assertEqual(self.tg.call_id, "c1")
        await self.tg.on_event({"type": "task", "call_id": "c1", "summary": "[VALORANT] задеплой сайт"})
        await self.tg.on_event({"type": "task", "call_id": "c1", "summary": "[VALORANT] и почисти кэш"})
        (r,) = [x for x in hub.relays.values()]
        self.assertEqual((r.project, r.summary), ("VALORANT", "- задеплой сайт\n- и почисти кэш"))
        # answer while the call is live: spoken
        await self.svc.engine.deliver(r, "задеплоил, кэш чистый")
        self.assertIn(("POST", "/say", {"text": "задеплоил, кэш чистый"}), self.api_calls)
        # call over: text; urgent: text + call back
        await self.tg.on_event({"type": "call_ended", "call_id": "c1"})
        self.assertEqual(self.tg.call_id, "")
        self.call_live = False
        self.api_calls.clear()
        r.urgent = True
        await self.svc.engine.deliver(r, "упал деплой")
        paths = [p for _, p, _ in self.api_calls]
        self.assertEqual(paths, ["/status", "/message", "/call"])

    async def test_voice_endpoints(self):
        runner, port, _ = await aapi.start_api(self.svc, token="tok", write_file=False)
        try:
            await self.tg.on_event({"type": "call_started", "call_id": "c9", "ts": 0})
            link = AinandaLink(serve=lambda: {"port": port, "token": "tok"})
            ctx = await link.context()
            self.assertIn("синтезатор речи", ctx["system"][0]["text"])
            self.assertEqual(ctx["system"][0]["cache_control"], {"type": "ephemeral"})
            self.assertIn("Куда уйдёт сейчас", ctx["system"][1]["text"])
            self.assertEqual(ctx["default_project"], "phoecord")
            self.assertIn("нет открытой сессии", ctx["where"]["phoecord"])
            await link._session.close()
        finally:
            await runner.cleanup()


class StartSession(unittest.IsolatedAsyncioTestCase):
    """No session of the project: a live coordinator is asked to open one; nobody live: CLI autostart."""

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.s = settings(autostart=True)
        self.s.projects["VALORANT"].aliases = ["валорант", "val qauym"]
        self.svc = Service(self.s, {"discord": FakePlatform()}, brain=brain(self.s, FakeAnthropic(), self.tmp.name),
                           hub=Hub(self.s), knowledge=Knowledge(self.s, run_gh=False))
        self.hub = self.svc.hub

    async def asyncTearDown(self):
        self.tmp.cleanup()

    def relay(self, project="VALORANT", kind="task"):
        return self.hub.new_relay(project=project, source="discord", chat_id="c", message_id="m", author_id=OWNER,
                                  author_name="Nanda", is_owner=True, kind=kind, text="x", summary="задеплой сайт")

    def test_guess_project(self):
        self.assertEqual(self.s.guess_project("задеплой сайт валорант"), "VALORANT")
        self.assertEqual(self.s.guess_project("почини phoecord loader"), "phoecord")
        self.assertEqual(self.s.guess_project("что-то непонятное", "phoecord"), "phoecord")
        self.assertEqual(self.s.guess_project("phoecord и валорант"), self.s.default_project)  # ambiguous

    async def test_live_coordinator_is_asked_to_open_a_session(self):
        other = self.hub.register("phoecord", "C:/code/phoecord", 1, 1)
        q = self.hub.connect(other)
        q.get_nowait()
        with mock.patch("ainanda.service.launch_coordinator") as launch:
            r = self.relay()
            await self.hub.route(r)
            launch.assert_not_called()
        self.assertEqual(r.status, "queued")
        ev = q.get_nowait()
        self.assertEqual((ev["type"], ev["project"], ev["path"], ev["relay_id"]), ("start_session", "VALORANT", "C:/code/VALORANT", r.id))
        self.assertIn("ainanda listen --project VALORANT", ev["prompt"])
        self.assertIn(r.id, ev["prompt"])
        # a second relay for the same project within the cooldown does not ask again
        await self.hub.route(self.relay())
        self.assertTrue(q.empty())
        # the new session registers: it gets the queued relays
        v = self.hub.register("VALORANT", "C:/code/VALORANT", 5, 5)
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
        self.assertEqual(project, "VALORANT")
        self.assertIn("ainanda listen --project VALORANT", prompt)

    def test_autostart_command(self):
        from ainanda.service import launch_coordinator
        with mock.patch("subprocess.Popen") as popen:
            self.assertTrue(launch_coordinator(self.s, "VALORANT", 'сделай "x"'))
        cmd = popen.call_args.args[0]
        self.assertIn('claude --permission-mode auto -n VALORANT-coordinator "сделай \'x\'"', cmd)
        self.assertEqual(popen.call_args.kwargs["cwd"], "C:/code/VALORANT")


if __name__ == "__main__":
    unittest.main()

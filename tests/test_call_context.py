"""A call a session started (/call listen): the brain speaks for that session, treats the owner's words as the answer
to the opening text, confirms, and the answer goes back in the /call result and the call_ended event. Offline."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

import aiohttp

from ainanda.voice import AinandaLink, voice_brain_factory
from tests.test_ainanda_voice import FakeLink
from tests.test_service import (TARGET, FakeBackend, FakeTr, f_phrase, f_prepare, f_speech, pcm)
from tgcaller import api, service, tts
from tgcaller.brain import Brain, system_prompt
from tgcaller.config import Config

OPENING = ("Hi, this is the PhoeCord coordinator. To check the plugin search on screen, confirm full control of the "
           "screen in Claude on the computer. Confirm when you are at the PC, or say to postpone.")


class AnswerStream:
    def __init__(self, text, answer=None):
        self.text = text
        content = [NS(type="text", text=text)]
        if answer:
            content.append(NS(type="tool_use", name="record_answer", id="tu1", input=answer))
        self.final = NS(content=content)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    @property
    def text_stream(self):
        async def g():
            for w in self.text.split(" "):
                yield w + " "
        return g()

    async def get_final_message(self):
        return self.final


class ScriptClient:
    def __init__(self, *turns):
        self.turns, self.calls = list(turns), []
        self.messages = self

    def stream(self, **kw):
        self.calls.append(kw)
        return AnswerStream(*self.turns.pop(0))


ANSWER = {"kind": "yes", "summary": "will confirm in a minute"}


def sys_text(kw) -> str:
    s = kw["system"]
    return s if isinstance(s, str) else "\n".join(b["text"] for b in s)


async def noop(*a, **k):
    pass


class CallBrain(unittest.IsolatedAsyncioTestCase):
    async def test_plain_brain_knows_the_call_purpose_and_records_the_answer(self):
        client = ScriptClient(("Ok, waiting for your confirmation at the PC.", ANSWER))
        b = Brain(client=client)
        b.set_call_context(OPENING, "the PhoeCord coordinator")
        tasks = []

        async def on_task(s):
            tasks.append(s)

        await b.respond("yes, I will confirm in a minute", noop, on_task)
        kw = client.calls[0]
        self.assertIn(OPENING, sys_text(kw))
        self.assertIn("never say you cannot touch the machine", sys_text(kw))
        self.assertIn("record_answer", [t["name"] for t in kw["tools"]])
        self.assertEqual(b.answer, ANSWER)
        self.assertEqual(tasks, [])  # not turned into a task for the session
        self.assertEqual(b._pending_tool_results[0]["content"], "recorded, it goes back to the session")

    async def test_no_call_context_no_answer_tool(self):
        client = ScriptClient(("Hi.", None))
        b = Brain(client=client)
        await b.respond("hi", noop, noop)
        self.assertEqual(sys_text(client.calls[0]), system_prompt("male"))
        self.assertNotIn("record_answer", [t["name"] for t in client.calls[0]["tools"]])

    async def test_voice_brain_adds_context_block_and_tool(self):
        ctx = {"system": [{"type": "text", "text": "PERSONA", "cache_control": {"type": "ephemeral"}}],
               "projects": ["phoecord"], "default_project": "phoecord", "where": {}}
        client = ScriptClient(("Ok, I will hold it.", {"kind": "later", "summary": "postponed"}))
        cfg = NS(brain_model="m", brain_max_tokens=220, brain_history=24, gender="male")
        b = voice_brain_factory(cfg, link=FakeLink(ctx), client=client)()
        b.set_call_context(OPENING)
        await b.respond("later, I am busy", noop, noop)
        kw = client.calls[0]
        self.assertEqual(kw["system"][0], ctx["system"][0])  # the cached persona block is untouched
        self.assertIn(OPENING, kw["system"][-1]["text"])
        self.assertEqual([t["name"] for t in kw["tools"]],
                         ["dispatch_task", "callback_when_answered", "record_answer", "hang_up"])
        self.assertEqual(b.answer["kind"], "later")

    async def test_dropped_speculative_turn_forgets_its_answer(self):
        b = Brain(client=ScriptClient(("Ok.", ANSWER)))
        b.set_call_context(OPENING)
        snap = b.snapshot()
        await b.respond("yes", noop, noop)
        self.assertIsNotNone(b.answer)
        b.restore(snap)
        self.assertIsNone(b.answer)


class CallResult(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = Path(tempfile.mkdtemp())
        for p in (mock.patch.object(service, "STATE_FILE", tmp / "state.json"), mock.patch.object(service, "RUN_DIR", tmp),
                  mock.patch.object(tts, "prepare", f_prepare), mock.patch.object(tts, "speech_file", f_speech),
                  mock.patch.object(tts, "phrase", f_phrase), mock.patch.object(tts, "duration", lambda p: 0.1),
                  mock.patch.object(tts, "cleanup", lambda *a: None)):
            p.start()
            self.addCleanup(p.stop)
        self.client = ScriptClient(("Ok, waiting for your confirmation at the PC.", ANSWER))
        client = self.client
        self.brains = []

        def factory():
            b = Brain(client=client)
            self.brains.append(b)
            return b

        self.be = FakeBackend()
        cfg = Config(1, "h", "me", "v", silence_s=0.5, eot_unfinished_s=0.5)
        self.svc = service.Service(cfg, self.be, FakeTr(), brain_factory=factory)
        self.svc.fast = True  # the brain is scripted, no API key needed
        await self.svc.start()
        self.runner, self.port, self.token = await api.start_api(self.svc, write_file=False)
        self.s = aiohttp.ClientSession(headers={"Authorization": f"Bearer {self.token}"})
        self.base = f"http://127.0.0.1:{self.port}"

    async def asyncTearDown(self):
        await self.s.close()
        await self.runner.cleanup()
        if self.svc.call:
            await self.svc.hangup()

    async def test_answer_comes_back_in_the_call_result_and_event(self):
        req = asyncio.create_task(self.s.post(self.base + "/call", json={
            "text": OPENING, "listen": True, "wait": True, "caller": "PhoeCord coordinator"}))
        for _ in range(100):
            if self.svc.call and ("record", TARGET) in self.be.log:
                break
            await asyncio.sleep(0.02)
        self.assertEqual(self.brains[-1].call_purpose, OPENING)
        self.assertEqual(self.brains[-1].call_caller, "PhoeCord coordinator")
        for chunk in (pcm(0.5, 100), pcm(1.0, 6000), pcm(1.5, 100)):  # the fake transcriber hears "hello world"
            for i in range(0, len(chunk), 1920):
                self.be.on_frame(TARGET, chunk[i:i + 1920])
        for _ in range(100):
            if self.brains[-1].answer:
                break
            await asyncio.sleep(0.05)
        self.assertIn(OPENING, sys_text(self.client.calls[0]))
        await asyncio.sleep(0.3)
        await self.s.post(self.base + "/hangup")
        r = await asyncio.wait_for(req, 5)
        d = await r.json()
        self.assertEqual((d["status"], d["exit"]), ("answered", 0))
        self.assertEqual(d["answer"], ANSWER)
        self.assertEqual(d["heard"], ["hello world"])
        ended = [e for e in self.svc.hub.ring if e["type"] == "call_ended"][-1] if hasattr(self.svc.hub, "ring") else None
        if ended:
            self.assertEqual(ended["answer"], ANSWER)

    async def test_plain_call_has_no_answer_fields(self):
        st = await self.s.post(self.base + "/call", json={"text": "hello", "wait": True})
        d = await st.json()
        self.assertNotIn("answer", d)


if __name__ == "__main__":
    unittest.main()

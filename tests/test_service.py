"""Service + control API with a fake Telegram backend (no network, no calls)."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import aiohttp
import numpy as np

from tgcaller import api, service, tts
from tgcaller.backend import ANSWERED, Backend
from tgcaller.config import Config

TARGET = 111


class FakeBackend(Backend):
    def __init__(self):
        self.log = []
        self.place_result = ANSWERED

    async def start(self): self.log.append("start")
    async def stop(self): self.log.append("stop")
    async def resolve(self, target): return TARGET
    async def place_call(self, uid, wav, timeout): self.log.append(("place", uid)); return self.place_result
    async def accept_call(self, uid, wav): self.log.append(("accept", uid))
    async def start_record(self, uid): self.log.append(("record", uid))
    async def play(self, uid, audio):
        self.log.append(("play", Path(audio).name.split("_")[0]))
        asyncio.get_event_loop().call_later(0.05, self.on_stream_end, uid)
    async def leave(self, uid): self.log.append(("leave", uid))
    async def decline(self, uid, busy): self.log.append(("decline", uid, busy))
    async def send_text(self, uid, text): self.log.append(("text", uid, text))


class FakeTr:
    loaded = False
    def load(self): self.loaded = True
    def unload(self): self.loaded = False
    def transcribe(self, audio): return "hello world" if len(audio) else ""


def wav(name):
    p = Path(tempfile.gettempdir()) / name
    p.write_bytes(b"x")
    return p


async def f_prepare(text, voice, repeat): return wav("call_t.wav"), 0.2
async def f_speech(text, voice): return wav("say_t.mp3"), 0.1
async def f_phrase(text, voice, lead=0.4): return wav("keep_t.wav"), 0.1


def pcm(sec, amp):
    t = np.arange(int(48000 * sec)) / 48000
    return (amp * np.sin(2 * np.pi * 300 * t)).astype("<i2").tobytes()


class ServiceTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = Path(tempfile.mkdtemp())
        patches = [
            mock.patch.object(service, "STATE_FILE", tmp / "state.json"), mock.patch.object(service, "RUN_DIR", tmp),
            mock.patch.object(tts, "prepare", f_prepare), mock.patch.object(tts, "speech_file", f_speech),
            mock.patch.object(tts, "phrase", f_phrase), mock.patch.object(tts, "duration", lambda p: 0.1),
            mock.patch.object(tts, "cleanup", lambda *a: None), mock.patch.object(service, "FILLER_AFTER_S", 0.3),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.be, self.tr = FakeBackend(), FakeTr()
        self.svc = service.Service(Config(1, "h", "me", "v", busy_text="busy", silence_s=0.5, eot_unfinished_s=0.5), self.be, self.tr)
        await self.svc.start()
        self.runner, self.port, self.token = await api.start_api(self.svc, write_file=False)
        self.s = aiohttp.ClientSession(headers={"Authorization": f"Bearer {self.token}"})
        self.base = f"http://127.0.0.1:{self.port}"

    async def asyncTearDown(self):
        await self.s.close()
        await self.runner.cleanup()
        if self.svc.call:
            await self.svc.hangup()

    async def post(self, path, **body):
        async with self.s.post(self.base + path, json=body) as r:
            return r.status, await r.json()

    async def events(self, n, timeout=3):
        out = []
        async with self.s.get(self.base + "/events?since=0") as r:
            async def rd():
                async for line in r.content:
                    if line.startswith(b"data: "):
                        out.append(json.loads(line[6:]))
                        if len(out) >= n:
                            return
            await asyncio.wait_for(rd(), timeout)
        return out

    async def test_auth_and_local_bind(self):
        async with aiohttp.ClientSession() as s:
            async with s.get(self.base + "/status") as r:
                self.assertEqual(r.status, 401)
            async with s.get(self.base + "/status", headers={"Authorization": "Bearer nope"}) as r:
                self.assertEqual(r.status, 401)
        socks = self.runner.sites and list(self.runner.addresses)
        self.assertEqual(socks[0][0], "127.0.0.1")

    async def test_status_busy_and_bad_input(self):
        async with self.s.get(self.base + "/status") as r:
            self.assertFalse((await r.json())["busy"])
        st, d = await self.post("/busy", on=True, notify=True)
        self.assertTrue(d["busy"])
        self.assertEqual((await self.post("/busy", on="yes"))[0], 400)
        self.assertEqual((await self.post("/say", text="x"))[0], 409)   # no call
        self.assertEqual((await self.post("/hangup"))[0], 409)
        self.assertEqual((await self.post("/call"))[0], 400)

    async def test_long_message_is_split_not_cut(self):
        text = "\n".join(f"line {i} of a long report" for i in range(400))
        self.assertEqual((await self.post("/message", text=text))[0], 200)
        parts = [x[2] for x in self.be.log if x[0] == "text"]
        self.assertEqual("\n".join(parts), text)
        self.assertLessEqual(max(map(len, parts)), 4096)

    async def test_only_the_team_is_passed_on_and_written_to(self):
        async def resolve(name):
            return {"alex_tg": 77}[name]
        self.be.resolve = resolve
        self.svc.cfg.team = {"alex": "@alex_tg", "gone": "@gone"}
        await self.svc._resolve_team()
        self.assertEqual(self.svc.team, {"alex": 77})
        for uid in (77, 78, TARGET):
            await self.svc._on_text(uid, 1, "hi")
            await self.svc._on_media(uid, 2, "")
        got = [(e["type"], e.get("name"), e["text"][:2]) for e in self.svc.hub._ring if e["type"].endswith("_text")]
        self.assertEqual(got, [("team_text", "alex", "hi"), ("team_text", "alex", "[p"), ("tg_text", None, "hi")])
        self.assertEqual((await self.post("/message", text="to alex", to="alex"))[0], 200)
        self.assertEqual((await self.post("/message", text="to nobody", to="eve"))[0], 404)
        self.assertEqual([x for x in self.be.log if x[0] == "text"], [("text", 77, "to alex")])

    async def test_event_times_never_repeat(self):
        with mock.patch.object(service.time, "time", side_effect=[1797939106.5, 1797939106.5, 1797939100.0]):   # one tick, then set back
            ts = [json.loads(json.dumps(self.svc.hub.publish("task", summary=s)))["ts"] for s in "abc"]
        self.assertLess(ts[0], ts[1])
        self.assertLess(ts[1], ts[2])

    async def test_incoming_rules(self):
        await self.be.on_incoming(999)  # stranger
        self.assertIn(("decline", 999, False), self.be.log)
        self.svc.set_busy(True, notify=True)
        await self.be.on_incoming(TARGET)
        self.assertIn(("decline", TARGET, True), self.be.log)
        self.assertIn(("text", TARGET, "busy"), self.be.log)
        n = len([x for x in self.be.log if x[0] == "text"]); await self.be.on_incoming(TARGET)
        self.assertEqual(n, len([x for x in self.be.log if x[0] == "text"]))  # cooldown
        self.assertIsNone(self.svc.call)

    async def test_incoming_conversation(self):
        await self.be.on_incoming(TARGET)
        self.assertIn(("accept", TARGET), self.be.log)
        self.assertIn(("record", TARGET), self.be.log)
        self.assertTrue(self.svc.status()["call"])
        # remote speaks ~1 s then is silent: VAD -> whisper(fake) -> transcript event
        for chunk in (pcm(0.5, 100) * 2, pcm(1.0, 6000), pcm(1.5, 100)):
            for i in range(0, len(chunk), 1920):
                self.be.on_frame(TARGET, chunk[i:i + 1920])
        evs = await self.events(2)
        types = [e["type"] for e in evs]
        self.assertEqual(types[:2], ["call_started", "transcript"])
        self.assertEqual(evs[1]["text"], "hello world")
        cid = evs[1]["call_id"]
        st, d = await self.post("/say", text="Done")
        self.assertEqual(st, 200)
        await asyncio.sleep(0.4)
        self.assertIn(("play", "say"), self.be.log)
        st, d = await self.post("/hangup")
        self.assertEqual(d["call_id"], cid)
        self.assertIn(("leave", TARGET), self.be.log)
        self.assertTrue(self.tr.loaded)  # resident: stays loaded between calls
        self.assertIsNone(self.svc.call)
        self.svc.set_busy(True)  # gaming: STT model leaves the GPU
        await asyncio.sleep(0.05)
        self.assertFalse(self.tr.loaded)
        self.svc.set_busy(False)
        await asyncio.sleep(0.05)
        self.assertTrue(self.tr.loaded)

    async def test_filler_after_slow_reply(self):
        await self.be.on_incoming(TARGET)
        for chunk in (pcm(0.5, 100), pcm(1.0, 6000), pcm(1.5, 100)):
            for i in range(0, len(chunk), 1920):
                self.be.on_frame(TARGET, chunk[i:i + 1920])
        await asyncio.sleep(1.2)
        self.assertEqual([x for x in self.be.log if x == ("play", "keep")].__len__(), 1)  # exactly one "one sec"

    async def test_remote_hangup_ends_call(self):
        await self.be.on_incoming(TARGET)
        with mock.patch.object(tts, "cleanup") as clean:
            self.be.on_left(TARGET)
            await asyncio.sleep(0.3)
        clean.assert_called_once()   # incoming calls clean the old sentence files too
        self.assertIsNone(self.svc.call)
        self.assertNotIn(("leave", TARGET), self.be.log)

    async def _say_then_hangup(self, wait):
        await self.be.on_incoming(TARGET)
        self.assertEqual((await self.post("/say", text="The build is green"))[0], 200)
        await asyncio.sleep(wait)
        self.be.on_left(TARGET)
        await asyncio.sleep(0.2)
        return [x[2] for x in self.be.log if x[0] == "text"]

    async def test_answer_he_did_not_hear_is_sent_as_text(self):
        self.assertEqual(await self._say_then_hangup(0), ["The build is green"])

    async def test_spoken_answer_is_not_sent_again(self):
        self.assertEqual(await self._say_then_hangup(1.5), [])

    async def test_say_while_it_rings_and_nobody_picks_up(self):
        async def ring(uid, wav, timeout):
            await asyncio.sleep(0.5)
            return "no_answer"
        with mock.patch.object(self.be, "place_call", ring):
            t = asyncio.create_task(self.post("/call", text="hello", listen=True))
            while self.svc.call is None:
                await asyncio.sleep(0.01)
            self.assertEqual((await self.post("/say", text="The build is green"))[0], 200)
            await t
        self.assertIn(("text", TARGET, "The build is green"), self.be.log)

    async def test_he_calls_while_our_call_is_prepared(self):
        async def slow_prepare(text, voice, repeat):
            await self.be.on_incoming(TARGET)
            return wav("call_t.wav"), 0.2
        with mock.patch.object(tts, "prepare", slow_prepare):
            _, d = await self.post("/call", text="hello", listen=True)
        self.assertFalse(d["ok"])
        self.assertEqual(self.svc.call.direction, "incoming")
        self.assertNotIn(("place", TARGET), self.be.log)

    async def test_lost_connection_ends_the_call(self):
        async def hang(uid):
            await asyncio.sleep(60)
        with mock.patch.object(service, "LOST_GRACE_S", 0.05), mock.patch.object(service, "LEAVE_TIMEOUT_S", 0.05), \
                mock.patch.object(self.be, "leave", hang):   # no network: leaving hangs too
            await self.be.on_incoming(TARGET)
            self.be.on_lost(TARGET)
            for _ in range(40):
                await asyncio.sleep(0.05)
                if self.svc.call is None:
                    break
        self.assertIsNone(self.svc.call)
        self.assertEqual(self.svc.hub._ring[-1]["reason"], "connection_lost")
        await self.be.on_incoming(TARGET)   # and the next call is answered
        self.assertIsNotNone(self.svc.call)

    async def test_backend_reports_a_lost_connection(self):
        from types import SimpleNamespace as NS

        from tgcaller.backend import PyTgBackend

        async def own(chat_id, info):
            raise TypeError("discard_call() missing 1 required positional argument: 'is_missed'")   # py-tgcalls
        calls = NS(_handle_connection_changed=own, _wait_connect={5: None})
        be, lost = PyTgBackend(self.svc.cfg), []
        be.on_lost = lost.append
        be._watch_connection(calls)
        for uid, state in ((1, "CONNECTED"), (2, "FAILED"), (3, "TIMEOUT"), (5, "FAILED")):
            await calls._handle_connection_changed(uid, NS(state=NS(name=state)))
        self.assertEqual(lost, [2, 3])

    async def test_outgoing_call(self):
        st, d = await self.post("/call", text="hello", wait=True)
        self.assertEqual((st, d["status"], d["exit"]), (200, "answered", 0))
        self.assertIn(("place", TARGET), self.be.log)
        self.assertIn(("leave", TARGET), self.be.log)
        self.be.place_result = "no_answer"
        st, d = await self.post("/call", text="hello", wait=True)
        self.assertEqual((d["status"], d["exit"]), ("no_answer", 2))
        self.assertIsNone(self.svc.call)

    async def test_outgoing_listen_then_second_call_rejected(self):
        st, d = await self.post("/call", text="hello", listen=True)
        self.assertEqual(d["status"], "answered")
        self.assertIn(("record", TARGET), self.be.log)
        self.assertEqual((await self.post("/call", text="again"))[0], 409)
        self.assertEqual((await self.post("/hangup"))[0], 200)

    async def test_cli_uses_service(self):
        from tgcaller.control import Control
        c = Control(self.port, self.token)
        r = await c.request("POST", "/call", {"text": "x", "wait": True})
        self.assertEqual(r["exit"], 0)


if __name__ == "__main__":
    unittest.main()

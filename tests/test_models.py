"""Light mode: models load when a call starts and unload a bit after it; /warm keeps them; /shutdown stops."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import aiohttp

from tgcaller import api, service, tts
from tgcaller.config import Config
from tests.test_service import FakeBackend, FakeTr, TARGET, f_phrase, f_prepare, f_speech, pcm

STATE = {"tts": False}


async def f_warm(voice):
    await asyncio.sleep(0.05)
    STATE["tts"] = True
    return 0.05


def f_unload_all():
    STATE["tts"] = False


class SlowTr(FakeTr):
    def load(self):
        import time
        time.sleep(0.3)  # a cold model
        self.loaded = True


class LightModeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        STATE["tts"] = False
        tmp = Path(tempfile.mkdtemp())
        for p in [mock.patch.object(service, "STATE_FILE", tmp / "state.json"), mock.patch.object(service, "RUN_DIR", tmp),
                  mock.patch.object(tts, "prepare", f_prepare), mock.patch.object(tts, "speech_file", f_speech),
                  mock.patch.object(tts, "phrase", f_phrase), mock.patch.object(tts, "duration", lambda p: 0.1),
                  mock.patch.object(tts, "cleanup", lambda *a: None), mock.patch.object(tts, "warm", f_warm),
                  mock.patch.object(tts, "unload_all", f_unload_all),
                  mock.patch.object(tts, "phrase_cached", lambda *a: True)]:
            p.start()
            self.addCleanup(p.stop)
        self.be, self.tr = FakeBackend(), SlowTr()
        cfg = Config(1, "h", "me", "v", stt_resident=False, unload_after_s=0.3, silence_s=0.5, eot_unfinished_s=0.5)
        self.svc = service.Service(cfg, self.be, self.tr)
        await self.svc.start()
        self.runner, self.port, self.token = await api.start_api(self.svc, write_file=False)

    async def asyncTearDown(self):
        await self.runner.cleanup()
        if self.svc.call:
            await self.svc.hangup()

    async def post(self, path, **body):
        async with aiohttp.ClientSession(headers={"Authorization": f"Bearer {self.token}"}) as s:
            async with s.post(f"http://127.0.0.1:{self.port}{path}", json=body) as r:
                return await r.json()

    async def test_lazy_load_on_call_and_unload_after(self):
        await asyncio.sleep(0.1)
        self.assertFalse(self.tr.loaded)  # nothing loaded at start
        self.assertFalse(STATE["tts"])
        await self.be.on_incoming(TARGET)
        for chunk in (pcm(0.3, 100), pcm(1.0, 6000), pcm(0.8, 100)):  # he talks at once, model still cold
            for i in range(0, len(chunk), 1920):
                self.be.on_frame(TARGET, chunk[i:i + 1920])
        for _ in range(100):
            if any(e["type"] == "transcript" for e in self.svc.hub._ring):
                break
            await asyncio.sleep(0.02)
        self.assertTrue(self.tr.loaded and STATE["tts"])
        self.assertIn(("play", "keep"), self.be.log)  # "hold on, one sec" while loading
        await self.svc.hangup()
        self.assertTrue(self.tr.loaded)  # not right away
        await asyncio.sleep(0.6)
        self.assertFalse(self.tr.loaded)
        self.assertFalse(STATE["tts"])

    async def test_warm_keeps_models_and_shutdown(self):
        d = await self.post("/warm", on=True)
        self.assertTrue(d["warm"])
        await asyncio.sleep(0.5)
        self.assertTrue(self.tr.loaded and STATE["tts"])
        await self.be.on_incoming(TARGET)
        await self.svc.hangup()
        await asyncio.sleep(0.6)
        self.assertTrue(self.tr.loaded)  # warm: stays
        await self.post("/warm", on=False)
        await asyncio.sleep(0.2)
        self.assertFalse(self.tr.loaded)
        self.assertFalse(self.svc.stop_event.is_set())
        await self.post("/shutdown")
        self.assertTrue(self.svc.stop_event.is_set())


if __name__ == "__main__":
    unittest.main()

"""Discord side with a broken network, offline (no gateway, no REST)."""
import unittest
from unittest import mock

import discord

from ainanda import discord_side
from ainanda.discord_side import DiscordSide

from .test_ainanda import GEN, settings


class NetworkLoss(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.d = DiscordSide(settings())
        for p in (mock.patch.object(discord_side, "secret", lambda *a: "t"),
                  mock.patch.object(discord_side, "LOGIN_RETRY_S", (0.01, 0.02))):
            p.start()
            self.addCleanup(p.stop)

    async def test_no_network_at_start_is_waited_out(self):
        with mock.patch.object(self.d.client, "login", mock.AsyncMock(side_effect=[OSError("dns"), OSError("dns"), None])) as li, \
                mock.patch.object(self.d.client, "connect", mock.AsyncMock()) as co:
            await self.d.start()
        self.assertEqual((li.await_count, co.await_count), (3, 1))

    async def test_wrong_token_is_not_retried(self):
        with mock.patch.object(self.d.client, "login", mock.AsyncMock(side_effect=discord.LoginFailure("bad"))) as li:
            with self.assertRaises(discord.LoginFailure):
                await self.d.start()
        self.assertEqual(li.await_count, 1)

    async def test_failed_history_and_typing_do_not_stop_the_answer(self):
        class Channel:
            async def history(self, limit):
                raise OSError("connection reset")
                yield

            def typing(self):
                t = mock.MagicMock()
                t.__aenter__.side_effect = OSError("connection reset")
                return t
        with mock.patch.object(self.d, "_channel", mock.AsyncMock(return_value=Channel())):
            self.assertEqual(await self.d.history(GEN, 30), [])
            self.assertNotIn(GEN, self.d._hist)
            self.assertEqual(await self.d.since(GEN, None), [])
            async with self.d.typing(GEN):
                pass

    async def test_history_is_read_again_after_a_new_session(self):
        self.d._hist[GEN] = []
        await self.d.client.on_ready()
        self.assertEqual(self.d._hist, {})


if __name__ == "__main__":
    unittest.main()

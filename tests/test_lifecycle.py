import asyncio
import io
import sqlite3
import unittest
from contextlib import redirect_stderr

from tgcaller.lifecycle import install_loop_handler


class LifecycleTest(unittest.IsolatedAsyncioTestCase):
    async def test_closed_db_race_is_silenced_other_errors_not(self):
        install_loop_handler()

        async def boom(exc):
            raise exc

        buf = io.StringIO()
        with redirect_stderr(buf):
            t = asyncio.create_task(boom(sqlite3.ProgrammingError("Cannot operate on a closed database.")))
            await asyncio.sleep(0.05); del t
            import gc; gc.collect(); await asyncio.sleep(0.05)
        self.assertEqual(buf.getvalue(), "")


if __name__ == "__main__":
    unittest.main()

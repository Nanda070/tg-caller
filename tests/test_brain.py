"""Brain: sentence splitting, streaming, task tool path, history. Anthropic client is mocked (no network)."""
import unittest
from types import SimpleNamespace as NS

from tgcaller.brain import Brain, clean_for_speech, split_sentences


class FakeStream:
    def __init__(self, chunks, blocks):
        self.chunks, self.blocks = chunks, blocks

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    @property
    def text_stream(self):
        async def gen():
            for c in self.chunks:
                yield c
        return gen()

    async def get_final_message(self):
        return NS(content=self.blocks, stop_reason="end_turn")


class FakeClient:
    def __init__(self, *turns):
        self.turns, self.calls = list(turns), []
        self.messages = NS(stream=self._stream)

    def _stream(self, **kw):
        import copy
        self.calls.append(copy.deepcopy(kw))
        return FakeStream(*self.turns.pop(0))


def text_turn(*chunks):
    return list(chunks), [NS(type="text", text="".join(chunks))]


class SplitTest(unittest.TestCase):
    def test_basic(self):
        s, rest = split_sentences("Привет! Как дела? Нор")
        self.assertEqual(s, ["Привет!", "Как дела?"])
        self.assertEqual(rest, "Нор")

    def test_waits_at_buffer_end(self):
        s, rest = split_sentences("Версия 3.")  # could be "3.5": do not cut yet
        self.assertEqual((s, rest), ([], "Версия 3."))
        s, rest = split_sentences("Версия 3.", final=True)
        self.assertEqual(s, ["Версия 3."])

    def test_decimals_and_files_stay_whole(self):
        s, rest = split_sentences("Открой main.py и 3.5 раза. Дальше")
        self.assertEqual(s, ["Открой main.py и 3.5 раза."])

    def test_flush_and_newline(self):
        self.assertEqual(split_sentences("раз\nдва", final=True)[0], ["раз", "два"])

    def test_long_run_cut_at_comma(self):
        text = "слово " * 15 + "и, " + "дальше " * 20
        s, rest = split_sentences(text)
        self.assertEqual(len(s), 1)
        self.assertTrue(s[0].endswith(","))

    def test_first_clause_cut(self):
        s, rest = split_sentences("Слушай, я глянул логи, там упал билд", first_clause=12)
        self.assertEqual(s, ["Слушай, я глянул логи,"])
        self.assertEqual(rest, "там упал билд")
        s, rest = split_sentences("Ок, кидаю в сессию", first_clause=12)  # comma too early: wait
        self.assertEqual(s, [])

    def test_clean(self):
        self.assertEqual(clean_for_speech("**Ок** — го `x`"), "Ок , го x".replace(" ,", ","))


class BrainTest(unittest.IsolatedAsyncioTestCase):
    async def run_turn(self, brain, text="привет"):
        said, tasks = [], []

        async def on_s(s): said.append(s)
        async def on_t(t): tasks.append(t)
        reply = await brain.respond(text, on_s, on_t)
        return reply, said, tasks

    async def test_streams_sentence_by_sentence(self):
        cl = FakeClient(text_turn("Здорово! ", "Я тут. ", "Го?"))
        reply, said, tasks = await self.run_turn(Brain(client=cl))
        self.assertEqual(said, ["Здорово!", "Я тут.", "Го?"])
        self.assertEqual(reply, "Здорово! Я тут. Го?")
        self.assertEqual(tasks, [])
        kw = cl.calls[0]
        self.assertEqual(kw["model"], "claude-haiku-5-5")
        self.assertIn("AI Nanda", kw["system"])
        self.assertEqual(kw["messages"][0]["role"], "user")

    async def test_first_sentence_is_emitted_before_stream_ends(self):
        order = []

        class Late(FakeStream):
            @property
            def text_stream(self):
                async def gen():
                    yield "Первая фраза. "
                    order.append("after-first-chunk")
                    yield "Вторая"
                return gen()

        cl = FakeClient()
        cl._stream = lambda **kw: Late([], [NS(type="text", text="Первая фраза. Вторая")])
        cl.messages = NS(stream=cl._stream)
        brain = Brain(client=cl)

        async def on_s(s): order.append(s)
        async def on_t(t): pass
        await brain.respond("x", on_s, on_t)
        self.assertEqual(order, ["after-first-chunk"][:0] + ["Первая фраза.", "after-first-chunk", "Вторая"])

    async def test_task_tool_emits_task_and_keeps_history_valid(self):
        blocks = [NS(type="text", text="Ок, кидаю в сессию."),
                  NS(type="tool_use", id="tu1", name="dispatch_task", input={"summary": "запусти тесты и сделай коммит"})]
        cl = FakeClient((["Ок, кидаю в сессию."], blocks), text_turn("Ага."))
        brain = Brain(client=cl)
        reply, said, tasks = await self.run_turn(brain, "запусти тесты")
        self.assertEqual(tasks, ["запусти тесты и сделай коммит"])
        self.assertEqual(said, ["Ок, кидаю в сессию."])
        # next turn: tool_result must come first in the user message after the tool_use
        await self.run_turn(brain, "и ещё привет")
        msgs = cl.calls[1]["messages"]
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant", "user"])
        self.assertEqual(msgs[1]["content"][1]["type"], "tool_use")
        self.assertEqual(msgs[2]["content"][0]["type"], "tool_result")
        self.assertEqual(msgs[2]["content"][0]["tool_use_id"], "tu1")
        self.assertEqual(msgs[2]["content"][1]["type"], "text")

    async def test_session_say_is_noted_once(self):
        cl = FakeClient(text_turn("Окей."), text_turn("Ага."))
        brain = Brain(client=cl)
        brain.note("тесты прошли")
        await self.run_turn(brain, "ну что")
        self.assertIn("тесты прошли", cl.calls[0]["messages"][0]["content"][-1]["text"])
        await self.run_turn(brain, "ещё")
        self.assertNotIn("тесты прошли", cl.calls[1]["messages"][-1]["content"][-1]["text"])

    async def test_history_trim_keeps_valid_start(self):
        cl = FakeClient(*[text_turn("Ок.") for _ in range(6)])
        brain = Brain(client=cl, history=4)
        for i in range(6):
            await self.run_turn(brain, f"м{i}")
        msgs = cl.calls[-1]["messages"]
        self.assertLessEqual(len(msgs), 5)
        self.assertEqual(msgs[0]["role"], "user")

    async def test_api_failure_removes_turn(self):
        class Boom:
            messages = NS(stream=lambda **kw: (_ for _ in ()).throw(RuntimeError("down")))
        brain = Brain(client=Boom())
        with self.assertRaises(RuntimeError):
            await self.run_turn(brain)
        self.assertEqual(brain.messages, [])


if __name__ == "__main__":
    unittest.main()

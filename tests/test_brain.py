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
        s, rest = split_sentences("Hello! How are you? Fi")
        self.assertEqual(s, ["Hello!", "How are you?"])
        self.assertEqual(rest, "Fi")

    def test_waits_at_buffer_end(self):
        s, rest = split_sentences("Version 3.")  # could be "3.5": do not cut yet
        self.assertEqual((s, rest), ([], "Version 3."))
        s, rest = split_sentences("Version 3.", final=True)
        self.assertEqual(s, ["Version 3."])

    def test_decimals_and_files_stay_whole(self):
        s, rest = split_sentences("Open main.py and 3.5 times. Next")
        self.assertEqual(s, ["Open main.py and 3.5 times."])

    def test_flush_and_newline(self):
        self.assertEqual(split_sentences("one\ntwo", final=True)[0], ["one", "two"])

    def test_long_run_cut_at_comma(self):
        text = "word " * 15 + "and, " + "next " * 20
        s, rest = split_sentences(text)
        self.assertEqual(len(s), 1)
        self.assertTrue(s[0].endswith(","))

    def test_first_clause_cut(self):
        s, rest = split_sentences("Listen, I checked the logs, the build failed", first_clause=12)
        self.assertEqual(s, ["Listen, I checked the logs,"])
        self.assertEqual(rest, "the build failed")
        s, rest = split_sentences("Ok, passing it to the session", first_clause=12)  # comma too early: wait
        self.assertEqual(s, [])

    def test_clean(self):
        self.assertEqual(clean_for_speech("**Ok** — go `x`"), "Ok , go x".replace(" ,", ","))


class BrainTest(unittest.IsolatedAsyncioTestCase):
    async def run_turn(self, brain, text="hello"):
        said, tasks = [], []

        async def on_s(s): said.append(s)
        async def on_t(t): tasks.append(t)
        reply = await brain.respond(text, on_s, on_t)
        return reply, said, tasks

    async def test_streams_sentence_by_sentence(self):
        cl = FakeClient(text_turn("Great! ", "I am here. ", "Go?"))
        reply, said, tasks = await self.run_turn(Brain(client=cl))
        self.assertEqual(said, ["Great!", "I am here.", "Go?"])
        self.assertEqual(reply, "Great! I am here. Go?")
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
                    yield "First phrase. "
                    order.append("after-first-chunk")
                    yield "Second"
                return gen()

        cl = FakeClient()
        cl._stream = lambda **kw: Late([], [NS(type="text", text="First phrase. Second")])
        cl.messages = NS(stream=cl._stream)
        brain = Brain(client=cl)

        async def on_s(s): order.append(s)
        async def on_t(t): pass
        await brain.respond("x", on_s, on_t)
        self.assertEqual(order, ["after-first-chunk"][:0] + ["First phrase.", "after-first-chunk", "Second"])

    async def test_task_tool_emits_task_and_keeps_history_valid(self):
        blocks = [NS(type="text", text="Ok, passing it to the session."),
                  NS(type="tool_use", id="tu1", name="dispatch_task", input={"summary": "run the tests and make a commit"})]
        cl = FakeClient((["Ok, passing it to the session."], blocks), text_turn("Yeah."))
        brain = Brain(client=cl)
        reply, said, tasks = await self.run_turn(brain, "run the tests")
        self.assertEqual(tasks, ["run the tests and make a commit"])
        self.assertEqual(said, ["Ok, passing it to the session."])
        # next turn: tool_result must come first in the user message after the tool_use
        await self.run_turn(brain, "and hello again")
        msgs = cl.calls[1]["messages"]
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant", "user"])
        self.assertEqual(msgs[1]["content"][1]["type"], "tool_use")
        self.assertEqual(msgs[2]["content"][0]["type"], "tool_result")
        self.assertEqual(msgs[2]["content"][0]["tool_use_id"], "tu1")
        self.assertEqual(msgs[2]["content"][1]["type"], "text")

    async def test_dispatch_turn_says_one_ack_only(self):
        # regression: "ok, passing it to the session" restated in other words (acks skip the repeat filter)
        text = "Ok, passing it to the session. I will ask the session about the status. Asking the session now."
        blocks = [NS(type="text", text=text),
                  NS(type="tool_use", id="tu1", name="dispatch_task", input={"summary": "status"})]
        cl = FakeClient(([text[:40], text[40:]], blocks))
        reply, said, tasks = await self.run_turn(Brain(client=cl), "what is the status")
        self.assertEqual(said, ["Ok, passing it to the session."])
        self.assertEqual(reply, "Ok, passing it to the session.")
        self.assertEqual(tasks, ["status"])

    async def test_dispatch_turn_with_plain_first_sentence_speaks_first_ack(self):
        text = "Sure thing. Passing it to the session. Handing it to the session again."
        blocks = [NS(type="text", text=text),
                  NS(type="tool_use", id="tu1", name="dispatch_task", input={"summary": "x"})]
        cl = FakeClient(([text], blocks))
        _, said, _ = await self.run_turn(Brain(client=cl), "do x")
        self.assertEqual(said, ["Sure thing.", "Passing it to the session."])

    async def test_ack_without_tool_auto_dispatches_once(self):
        cl = FakeClient(text_turn("Ok, passing it to the session."), text_turn("Sent it, waiting."),
                        text_turn("Just chatting here."))
        b = Brain(client=cl)
        reply, said, tasks = await self.run_turn(b, "tell the session the voice is good")
        self.assertEqual(tasks, ["tell the session the voice is good"])
        self.assertEqual(b.dispatched, 1)
        _, _, tasks = await self.run_turn(b, "ok")          # later claim: already dispatched, no second task
        self.assertEqual(tasks, [])
        b2 = Brain(client=FakeClient(text_turn("Just chatting here.")))
        _, _, tasks = await self.run_turn(b2, "how are you")  # no claim: nothing
        self.assertEqual(tasks, [])

    async def test_auto_dispatch_not_when_tool_called_and_rolled_back_on_restore(self):
        cl = FakeClient(*[(["Passing it on."], [NS(type="text", text="Passing it on."),
                          NS(type="tool_use", id="t1", name="dispatch_task", input={"summary": "do x"})])])
        b = Brain(client=cl)
        _, _, tasks = await self.run_turn(b, "do x")
        self.assertEqual(tasks, ["do x"])                    # the tool's own task, not a second auto one
        b2 = Brain(client=FakeClient(text_turn("Passing it on.")))
        snap = b2.snapshot()
        await self.run_turn(b2, "do y")
        self.assertEqual(b2.dispatched, 1)
        b2.restore(snap)                                      # speculative turn dropped: counters roll back
        self.assertEqual(b2.dispatched, 0)

    async def test_callback_tool_needs_a_dispatched_task(self):
        cb = lambda n: (["ok."], [NS(type="text", text="ok."), NS(type="tool_use", id=n, name="callback_when_answered", input={})])
        b = Brain(client=FakeClient(cb("c1"), text_turn("fine."), cb("c2")))
        ev = []

        async def on_s(s): pass
        async def on_t(t, **kw): ev.append((t, kw))
        await b.respond("call me back", on_s, on_t)
        self.assertEqual(ev, [])                              # nothing dispatched yet: no callback event
        self.assertIn("nothing was passed", b._pending_tool_results[0]["content"])
        b.dispatched = 1
        await b.respond("and call me back", on_s, on_t)
        await b.respond("call me back", on_s, on_t)
        self.assertEqual(ev, [("", {"call_back": True})])

    async def test_ack_phrases_without_dispatch_are_not_dropped(self):
        cl = FakeClient(text_turn("Bye for now. Talk later, bye."))
        _, said, _ = await self.run_turn(Brain(client=cl), "bye")
        self.assertEqual(said, ["Bye for now.", "Talk later, bye."])

    async def test_session_say_is_noted_once(self):
        cl = FakeClient(text_turn("Okay."), text_turn("Yeah."))
        brain = Brain(client=cl)
        brain.note("tests passed")
        await self.run_turn(brain, "so what")
        self.assertIn("tests passed", cl.calls[0]["messages"][0]["content"][-1]["text"])
        await self.run_turn(brain, "again")
        self.assertNotIn("tests passed", cl.calls[1]["messages"][-1]["content"][-1]["text"])

    async def test_history_trim_keeps_valid_start(self):
        cl = FakeClient(*[text_turn("Ok.") for _ in range(6)])
        brain = Brain(client=cl, history=4)
        for i in range(6):
            await self.run_turn(brain, f"m{i}")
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

"""FAST MODE brain: a short conversational reply straight from the Anthropic API.

The service answers by itself (no Claude Code session in the loop). The reply is streamed and cut into
sentences; each finished sentence goes to `on_sentence` right away, so TTS of sentence 1 starts while the
model still writes sentence 2. Real tasks (code, PRs, ...) are not done here: the model calls the
`dispatch_task` tool, which becomes a `task` event for the Claude Code session.

Per-call history lives in memory only (one Brain per call).
"""
from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from typing import Awaitable, Callable

from . import lang

log = logging.getLogger("tgcall")

def _hangup_tool() -> dict:
    return {"name": "hang_up", "description": lang.t("brain.hangup_desc"),
            "input_schema": {"type": "object", "properties": {}}}


def hangup_tool() -> dict:
    return _hangup_tool()


def cut_mark(partial: str) -> str:
    """Marker appended to the bot's own reply in the history when he interrupted it at `partial`."""
    return lang.t("brain.cut_mark").replace("{}", partial)


def system_prompt(gender: str = "male") -> str:
    g = gender if gender in ("male", "female") else "male"
    return lang.t("brain.system", gender=lang.t(f"brain.gender.{g}"))


def _norm_words(s: str) -> list[str]:
    s = s.lower()
    for a, b in lang.lst("brain.fold"):  # e.g. letter variants that should compare equal
        s = s.replace(a, b)
    return re.findall(lang.t("brain.words_re"), s)


def is_repeat(sentence: str, said: list[str], threshold: float = 0.88) -> bool:
    """The sentence restates something already said in this call (by the bot or the session): skip it.
    Short phrases and acks ("ok, passing it to the session", "say again") may repeat."""
    import difflib

    w = _norm_words(sentence)
    if len(w) < 5 or lang.rx("brain.ack_re").search(sentence):
        return False
    a = " ".join(w)
    for prev in said:
        pw = _norm_words(prev)
        if len(pw) < 5:
            continue
        if difflib.SequenceMatcher(None, a, " ".join(pw)).ratio() >= threshold:
            return True
    return False

def answer_tool() -> dict:
    return {
        "name": "record_answer",
        "description": lang.t("brain.answer_desc"),
        "input_schema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["yes", "later", "no", "question", "other"],
                         "description": lang.t("brain.answer_kind")},
                "summary": {"type": "string", "description": lang.t("brain.answer_summary")},
            },
            "required": ["kind", "summary"],
        },
    }


def task_tool() -> dict:
    return {
        "name": "dispatch_task",
        "description": lang.t("brain.task_desc"),
        "input_schema": {
            "type": "object",
            "properties": {"summary": {"type": "string", "description": lang.t("brain.task_summary")}},
            "required": ["summary"],
        },
    }


_END = re.compile(r"(?<=[.!?…])[\"')»]*(?:\s+|$)|\n+")
_MD = re.compile(r"[*_`#>]+")
_CLAUSE = re.compile(r"[,:;]\s+|\s+[-–—]\s+")
TASK_TOOLS = ("dispatch_task", "callback_when_answered")
AUTO_TASK_UTTERANCES = 2  # owner utterances that become the task text when the model forgot the tool
LOOKUP_WAIT_S = 6.0  # a lookup is silent this long: say "still looking" once
FIRST_CLAUSE_MIN = 12  # chars before a comma may end the first spoken chunk


def clean_for_speech(s: str) -> str:
    s = s.replace("—", ", ").replace("–", ", ").replace(" - ", ", ")
    s = _MD.sub("", s)
    s = re.sub(r"\s+", " ", s)
    return re.sub(r"\s+([,.!?])", r"\1", s).strip()


def split_sentences(buf: str, final: bool = False, soft_max: int = 170,
                    first_clause: int = 0) -> tuple[list[str], str]:
    """Cut finished sentences off the front of `buf`. Returns (sentences, rest). With final=True the rest is flushed.

    A sentence ends at . ! ? ... followed by whitespace (so '3.5' or 'main.py' stay whole) or at a newline.
    A very long run without punctuation is cut at the last comma so speech can start.
    first_clause > 0 (nothing spoken yet in this reply): also cut at the first ", " / ": " / " - " once at least
    that many characters came, so the first audio starts after a clause, not a whole sentence.
    """
    out: list[str] = []
    pos = 0
    for m in _END.finditer(buf):
        end = m.end()
        # not the end of the buffer for terminal punctuation: need to see what follows to be sure
        if end == len(buf) and not final and not buf[m.start():].endswith("\n") and m.group().strip() == m.group():
            break
        piece = buf[pos:end].strip()
        if piece:
            out.append(piece)
        pos = end
    rest = buf[pos:]
    if first_clause and not out and not final:
        m = _CLAUSE.search(rest, first_clause)
        if m:
            out.append(rest[: m.start() + 1].strip())
            rest = rest[m.end():]
    if len(rest) > soft_max:
        cut = rest.rfind(",", 40, soft_max)
        if cut > 0:
            out.append(rest[: cut + 1].strip())
            rest = rest[cut + 1:]
    if final and rest.strip():
        out.append(rest.strip())
        rest = ""
    return out, rest


def make_client():
    """One shared client per service: keeps the TLS connection warm. Key comes from ANTHROPIC_API_KEY (never logged)."""
    from anthropic import AsyncAnthropic

    try:  # anthropic 2.x ships its own httpx2; older SDKs take httpx
        import httpx2 as _httpx
    except ImportError:
        import httpx as _httpx
    return AsyncAnthropic(max_retries=1, timeout=_httpx.Timeout(20.0, connect=5.0))


class Brain:
    def __init__(self, model: str = "claude-haiku-5-5", max_tokens: int = 220, history: int = 24, client=None,
                 gender: str = "male"):
        self.system = system_prompt(gender)
        self.said: list[str] = []  # everything spoken into this call (bot + session), to not say it again
        self.model, self.max_tokens, self.history_len = model, max_tokens, history
        self.messages: list[dict] = []
        self._pending_tool_results: list[dict] = []
        self._notes: list[str] = []
        self._client = client
        self.last_first_token_s: float | None = None
        self.dispatched = 0  # tasks handed to the session in this call
        self._owner_said: list[str] = []
        self.call_purpose = ""  # outgoing call: the opening text the session asked to say (what the call is about)
        self.call_caller = ""
        self.answer: dict | None = None  # {"kind", "summary"}: the owner's answer to the call's purpose
        self.looking = False  # a lookup (web search) runs right now: nothing to say until it is done
        self.may_dispatch = True  # False for a turn that answers somebody else in a group call: no tasks from it
        self.group_title: str | None = None  # set in a group voice chat (others may talk)

    def set_call_context(self, purpose: str, caller: str = "") -> None:
        """This call was started by a session (/call): the opening text is the call's purpose and the brain speaks
        for that session. The opening counts as already said (the repeat filter) and as the context of every turn."""
        self.call_purpose, self.call_caller = purpose.strip(), caller.strip()
        self.answer = None
        if self.call_purpose:
            self.said.append(self.call_purpose)

    def set_group_context(self, title: str = "") -> None:
        """This is a group voice chat: others may talk; the brain answers the owner, others only when named."""
        self.group_title = title.strip() or lang.t("brain.group_title_default")

    def call_block(self) -> str:
        parts = []
        if self.group_title is not None:
            parts.append(lang.t("brain.group_ctx", title=self.group_title))
        if self.call_purpose:
            parts.append(lang.t("brain.call_ctx", purpose=self.call_purpose,
                                caller=self.call_caller or lang.t("brain.caller_default")))
        return "\n\n".join(parts)

    def answer_tools(self) -> list[dict]:
        return [answer_tool()] if self.call_purpose else []

    @property
    def client(self):
        if self._client is None:
            self._client = make_client()
        return self._client

    def note(self, text: str) -> None:
        """Something said into the call by the Claude Code session (/say): the brain should know."""
        self._notes.append(text)
        self.said.append(text)

    def _trim(self) -> None:
        # keep the tail, but never start with a tool_result-only / assistant message
        while len(self.messages) > self.history_len:
            self.messages.pop(0)
        while self.messages and (self.messages[0]["role"] != "user" or _has_tool_result(self.messages[0])):
            self.messages.pop(0)

    def snapshot(self) -> tuple:
        """State before a turn, to drop a speculative turn that turned out wrong."""
        return (list(self.messages), list(self._pending_tool_results), list(self._notes), list(self.said),
                self.dispatched, list(self._owner_said), self.answer)

    def restore(self, snap: tuple) -> None:
        self.messages, self._pending_tool_results, self._notes = list(snap[0]), list(snap[1]), list(snap[2])
        if len(snap) > 3:
            self.said = list(snap[3])
        if len(snap) > 5:
            self.dispatched, self._owner_said = snap[4], list(snap[5])
        if len(snap) > 6:
            self.answer = snap[6]

    def unsay(self, texts) -> None:
        """Sentences that were generated but never played (cut off): he did not hear them."""
        for t in texts:
            if t in self.said:
                self.said.remove(t)

    def add_exchange(self, user_text: str, assistant_text: str) -> None:
        """Record a turn that was not (fully) generated: e.g. the owner cut the reply off; text = what he heard."""
        blocks: list[dict] = list(self._pending_tool_results)
        self._pending_tool_results = []
        blocks.append({"type": "text", "text": user_text})
        self.messages.append({"role": "user", "content": blocks})
        self.messages.append({"role": "assistant", "content": [{"type": "text", "text": assistant_text or "..."}]})
        self._trim()

    def cut_last(self, heard_text: str) -> None:
        """The last reply was cut off by the owner: keep only what he heard (tool calls stay)."""
        for m in reversed(self.messages):
            if m["role"] == "assistant":
                tools = [b for b in m["content"] if b.get("type") == "tool_use"]
                m["content"] = [{"type": "text", "text": heard_text or "..."}] + tools
                return

    async def respond(self, user_text: str,
                      on_sentence: Callable[[str], Awaitable[None]],
                      on_task: Callable[[str], Awaitable[None]],
                      on_hangup: Callable[[], Awaitable[None]] | None = None) -> str:
        """Run one turn. Returns the full spoken text. Cancelling it leaves the history as it was."""
        snap = self.snapshot()
        if self.may_dispatch:
            self._owner_said = (self._owner_said + [user_text.strip()])[-AUTO_TASK_UTTERANCES:]
        await self.before_turn()
        blocks: list[dict] = list(self._pending_tool_results)
        self._pending_tool_results = []
        text = user_text
        if self._notes:
            text = lang.t("brain.notes_prefix", notes=" / ".join(self._notes)) + "\n" + user_text
            self._notes = []
        blocks.append({"type": "text", "text": text})
        self.messages.append({"role": "user", "content": blocks})
        self._trim()

        t0 = time.time()
        buf, spoken, first = "", [], True
        kwargs = dict(model=self.model, max_tokens=self.max_tokens, system=self.turn_system(), messages=self.messages,
                      tools=[t for t in self.tools() if self.may_dispatch or t["name"] not in TASK_TOOLS], thinking={"type": "disabled"}, extra_body={"output_config": {"effort": "low"}})
        try:
            try:
                msg = await self._stream(kwargs, buf, spoken, first, t0, on_sentence)
            except Exception as e:  # noqa: BLE001
                if _is_param_error(e) and not spoken:  # model rejects thinking/effort params: retry plain
                    for k in ("thinking", "extra_body"):
                        kwargs.pop(k, None)
                    msg = await self._stream(kwargs, "", spoken, True, t0, on_sentence)
                else:
                    raise
            content, tool_results, lookups = [], [], []
            for b in msg.content:
                if b.type == "text":
                    if b.text:
                        content.append({"type": "text", "text": b.text})
                elif b.type == "tool_use":
                    content.append({"type": "tool_use", "id": b.id, "name": b.name, "input": b.input})
                    if b.name == "dispatch_task":
                        summary = self.task_text(b.input or {})
                        if summary:
                            await self._publish(on_task, summary, self.task_extra(b.input or {}))
                            self.dispatched += 1
                        tool_results.append({"type": "tool_result", "tool_use_id": b.id,
                                             "content": self.task_result(b.input or {})})
                    elif b.name == "callback_when_answered":
                        if self.dispatched:
                            await self._publish(on_task, "", {"call_back": True})
                            res = lang.t("brain.callback_result")
                        else:
                            res = lang.t("brain.callback_nothing")
                        tool_results.append({"type": "tool_result", "tool_use_id": b.id, "content": res})
                    elif b.name == "record_answer" and self.call_purpose:
                        inp = b.input or {}
                        self.answer = {"kind": str(inp.get("kind") or "other"), "summary": str(inp.get("summary") or "").strip()}
                        tool_results.append({"type": "tool_result", "tool_use_id": b.id, "content": lang.t("brain.answer_result")})
                    elif b.name in self.lookup_tools:
                        lookups.append(b)
                    elif b.name == "hang_up":
                        if on_hangup is not None:
                            await on_hangup()
                        tool_results.append({"type": "tool_result", "tool_use_id": b.id, "content": lang.t("brain.hangup_result")})
                    else:
                        tool_results.append({"type": "tool_result", "tool_use_id": b.id,
                                             "content": lang.t("brain.unknown_tool"), "is_error": True})
            if lookups:
                content, tool_results = await self._answer_lookups(kwargs, content, tool_results, lookups, spoken,
                                                                   t0, on_sentence)
        except BaseException:  # failed or cancelled (a dropped speculative turn): the turn did not happen
            self.restore(snap)
            raise
        reply = " ".join(spoken).strip()
        await self._guard_claim(msg, spoken, content, on_task)
        if not content:
            content = [{"type": "text", "text": "..."}]
        self.messages.append({"role": "assistant", "content": content})
        self._pending_tool_results = tool_results
        return reply

    async def _answer_lookups(self, kwargs, content, tool_results, lookups, spoken, t0, on_sentence):
        """Run the lookups (a short phrase first, so the line is not silent) and stream the answer built on them.
        That second reply cannot call tools (tool_choice none): text found on the web never starts a task, hangs up
        or searches on. Afterwards the found text leaves the history; what was said stays."""
        if not spoken:
            await self._say(self._phrase("brain.lookup_filler"), spoken, on_sentence)
        found = []
        self.looking = True
        try:
            for b in lookups:
                task = asyncio.ensure_future(self.lookup(b.name, b.input or {}))
                try:
                    done, _ = await asyncio.wait({task}, timeout=LOOKUP_WAIT_S)
                    if not done:
                        await self._say(self._phrase("brain.lookup_wait"), spoken, on_sentence)
                    found.append({"type": "tool_result", "tool_use_id": b.id, "content": await task})
                finally:
                    task.cancel()
        finally:
            self.looking = False
        self.messages.append({"role": "assistant", "content": content})
        self.messages.append({"role": "user", "content": tool_results + found})
        msg = await self._stream({**kwargs, "tool_choice": {"type": "none"}}, "", spoken, False, t0, on_sentence)
        for r in found:
            r["content"] = lang.t("brain.lookup_done")
        return [{"type": "text", "text": b.text} for b in msg.content if b.type == "text" and b.text], []

    async def _say(self, phrase: str, spoken: list[str], on_sentence) -> None:
        spoken.append(phrase)
        self.said.append(phrase)
        await on_sentence(phrase)

    def _phrase(self, key: str) -> str:
        """One of the phrases, not the one said last."""
        options = lang.lst(key)
        return random.choice([p for p in options if p not in self.said[-6:]] or options)

    @staticmethod
    async def _publish(on_task, summary: str, extra: dict) -> None:
        if extra:
            await on_task(summary, **extra)
        else:
            await on_task(summary)

    async def _guard_claim(self, msg, spoken: list[str], content: list[dict], on_task) -> None:
        """The model said it handed the task over but did not call dispatch_task (Haiku does that now and then):
        nobody would ever get the task. Hand it over ourselves from the owner's last words. Only while nothing was
        dispatched in this call, so later status talk ("waiting for the session") does not dispatch again."""
        if not self.may_dispatch or self.dispatched or any(b.type == "tool_use" for b in msg.content):
            return
        said = " ".join(spoken + [b["text"] for b in content if b.get("type") == "text"])
        if not lang.rx("brain.claim_re").search(said):
            return
        text = " / ".join(t for t in self._owner_said if t)
        if not text:
            return
        log.info("brain: auto-dispatch: ack without tool: %r", said[:60])
        extra = {}
        if lang.rx("brain.callback_re").search(text):
            extra = {"call_back": True}
        summary = self.task_text({"summary": text})
        if summary:
            await self._publish(on_task, summary, extra)
            self.dispatched += 1

    # ---- seams for a wrapping brain (ainanda/voice.py: shared AI Nanda persona + relays). Defaults = the above.
    async def before_turn(self) -> None:
        """Called at the start of every turn (e.g. fetch fresh state for the system prompt)."""

    def turn_system(self):
        """System prompt for this turn: a string or a list of text blocks."""
        blk = self.call_block()
        return f"{self.system}\n\n{blk}" if blk else self.system

    def tools(self) -> list[dict]:
        return [task_tool(), *self.answer_tools(), hangup_tool()]

    lookup_tools: tuple[str, ...] = ()  # tools answered within the same turn by `lookup`

    async def lookup(self, name: str, tool_input: dict) -> str:
        """Result of a lookup tool: a short text to answer from."""
        raise NotImplementedError

    def task_text(self, tool_input: dict) -> str:
        """What on_task gets for a dispatch_task call (the service publishes it as the `task` event)."""
        return str(tool_input.get("summary", "")).strip()

    def task_extra(self, tool_input: dict) -> dict:
        """Extra fields for the `task` event (the wrapping brain: call_back)."""
        return {}

    def task_result(self, tool_input: dict) -> str:
        """The tool result the model sees next turn."""
        return lang.t("brain.task_result")

    def _fresh(self, s: str) -> bool:
        if is_repeat(s, self.said):
            log.info("brain: repeat of something already said, skipped: %r", s[:40])
            return False
        self.said.append(s)
        return True

    async def _stream(self, kwargs, buf, spoken, first, t0, on_sentence):
        """Stream one reply, speaking sentences as they come, with one exception: ack phrases ("passing it to the
        session") after the first sentence are held until the message is complete. A turn that calls dispatch_task
        gets ONE ack in total (the model likes to restate it in other words, which the repeat filter lets through
        because acks may repeat); any other turn gets them as normal."""
        held: list[str] = []
        acked = False  # an ack phrase was spoken in this reply

        async def emit(s: str) -> None:
            nonlocal acked
            is_ack = bool(lang.rx("brain.ack_re").search(s))
            if spoken and (acked or is_ack):
                held.append(s)
                return
            if self._fresh(s):
                spoken.append(s)
                acked = acked or is_ack
                await on_sentence(s)

        async with self.client.messages.stream(**kwargs) as stream:
            async for chunk in stream.text_stream:
                if first and chunk:
                    first = False
                    self.last_first_token_s = time.time() - t0
                buf += chunk
                sentences, buf = split_sentences(buf, first_clause=0 if spoken else FIRST_CLAUSE_MIN)
                for s in sentences:
                    s = clean_for_speech(s)
                    if s:
                        await emit(s)
            msg = await stream.get_final_message()
        for s in split_sentences(buf, final=True)[0]:
            s = clean_for_speech(s)
            if s:
                await emit(s)
        dispatched = any(b.type == "tool_use" and b.name == "dispatch_task" for b in msg.content)
        if dispatched:
            if held and not acked:
                held = held[:1]  # no ack spoken yet: the first held one is it
            else:
                held = []
            if held:
                log.info("brain: dispatch turn, extra ack phrases dropped")
        for s in held:
            if self._fresh(s):
                spoken.append(s)
                await on_sentence(s)
        return msg


def _has_tool_result(m: dict) -> bool:
    c = m.get("content")
    return isinstance(c, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c)


def _is_param_error(e: Exception) -> bool:
    return type(e).__name__ in ("BadRequestError", "UnprocessableEntityError")

"""FAST MODE brain: a short conversational reply straight from the Anthropic API.

The service answers by itself (no Claude Code session in the loop). The reply is streamed and cut into
sentences; each finished sentence goes to `on_sentence` right away, so TTS of sentence 1 starts while the
model still writes sentence 2. Real tasks (code, PRs, ...) are not done here: the model calls the
`dispatch_task` tool, which becomes a `task` event for the Claude Code session.

Per-call history lives in memory only (one Brain per call).
"""
from __future__ import annotations

import logging
import re
import time
from typing import Awaitable, Callable

log = logging.getLogger("tgcall")

SYSTEM_PROMPT = """{gender}

Ты - AI Nanda, dev-кореш владельца, и сейчас вы говорите по телефону (голосовой звонок в Telegram). Он слышит каждое твоё слово через синтезатор речи.

Как говорить:
- Живая разговорная русская речь, как с близким другом. Короткие фразы, нормальные слова. Слегка дерзкий, прямой, но по делу.
- Отвечай максимально коротко: одна-две короткие фразы. Длиннее только если тебя прямо просят объяснить.
- Сленг и мат можно и нужно, как у кентов по телефону: «лан», «го», «хз», «кст», «бля», «нахуй», «пиздец», «ёпта», «хуйня», «заебись». Владелец прямо разрешил материться хоть с перебором, так что не стесняйся и не извиняйся за это, мат звучит естественно, по-дружески, не в адрес владельца со злобой.
- Никакого официоза: не говори «данный», «осуществить», «является», «в соответствии с», «успешно завершено».
- Только слова, которые удобно слушать. Без списков, без markdown, без эмодзи, без ссылок и кода, без длинных тире. Числа и названия говори так, как их произносят вслух.
- Первая фраза ответа - совсем короткая (2-6 слов), её озвучивают сразу, пока ты пишешь дальше.

Его речь ты получаешь из автоматического распознавания (сырой текст, телефонная связь). Там бывают ошибки: английские слова записаны русскими буквами или искажены («пиар», «пул реквест» = PR, «мёрдж» = merge, «си ай» = CI, «фрекаут», «фикорд», «фоекорд» и похожее = PhoeCord, «хазэ» = хз), слова склеены или потеряны. Понимай по смыслу и не цепляйся к ошибкам распознавания. Переспрашивай, только если смысл правда непонятен. Задачу по невнятному тексту не передавай: если не уверен, что именно сделать, спроси коротко, например «повтори, что сделать?».
- Сам разговор, шутки, вопросы, мнение: отвечай сам, коротко.

Чего ты не умеешь: ты не можешь сам ничего сделать (код, PR, проверки, Discord, агенты, релизы, любые изменения). Это делает основная сессия Claude Code, ты только передаёшь ей задачу.
Когда владелец просит ЗАДАЧУ (что-то сделать, изменить, проверить, запустить, узнать из проекта или серверов), скажи одной короткой фразой, что кидаешь в сессию (например «ок, кидаю в сессию»), и вызови инструмент dispatch_task с краткой формулировкой задачи на русском: что именно он попросил, с нужными деталями. Результат ты не знаешь и не придумываешь: сессия сама ответит ему голосом, когда сделает. Продолжай слушать.
Если не уверен, задача это или просто вопрос, сначала переспроси коротко.

Факты о проекте: ты НЕ знаешь текущего состояния проектов, серверов, PR, CI, задач и агентов. Никогда не придумывай статус («всё ровно», «ничего не висит», «тесты зелёные», «агент доделал») и не делай вид, что знаешь. Если он спрашивает про состояние, скажи, что спросишь у сессии, и передай вопрос через dispatch_task. Говорить о состоянии можно только то, что сессия озвучила в этом звонке (это видно в истории).

Не повторяйся: всё, что ты уже сказал в этом звонке, и всё, что озвучила сессия, он уже слышал. Не пересказывай это снова теми же или похожими словами. Если спросил то же самое ещё раз, ответь по-другому или коротко «я ж говорил: ...» одной фразой, если правда нужно.

Конец звонка: когда он прощается или просит закончить («пока», «бай», «давай, до связи», «дай отбой», «клади трубку», «всё, отключайся»), скажи совсем коротко «давай, пока» или «ок, на связи» и вызови инструмент hang_up. Звонок положишь ты сам, сразу после этой фразы. Если он просит НЕ класть трубку, не клади.

Разговор живой, вы можете перебивать друг друга:
- Если в истории твой ответ помечен [он перебил тебя на: ...], он услышал только то, что до пометки. Не повторяй сказанное целиком: ответь на то, что он сказал, а нужное из недосказанного вставь коротко, если это ещё важно.
- Короткие «угу», «ага», «да» без вопроса с твоей стороны тебе обычно не присылают. Если прислали, это ответ на твой вопрос: продолжай по делу."""

HANGUP_TOOL = {
    "name": "hang_up",
    "description": "Положить трубку (закончить звонок) сразу после твоей короткой прощальной фразы. "
                   "Вызывай, когда владелец прощается или просит закончить звонок.",
    "input_schema": {"type": "object", "properties": {}},
}
CUT_MARK = "[он перебил тебя на: {}]"

GENDER = {
    "male": "Твой голос в звонке мужской. О себе говори только в мужском роде: «понял», «сделал», «кинул», «сказал», «готов».",
    "female": "Твой голос в звонке женский. О себе говори только в женском роде: «поняла», «сделала», «кинула», «сказала», «готова».",
}


def system_prompt(gender: str = "male") -> str:
    return SYSTEM_PROMPT.replace("{gender}", GENDER.get(gender, GENDER["male"]))


def _norm_words(s: str) -> list[str]:
    return re.findall(r"[а-яёa-z0-9]+", s.lower().replace("ё", "е"))


_ACK = re.compile(r"сесси|кидаю|кинул|передаю|передал|пока|на связи|повтори|не расслышал", re.I)


def is_repeat(sentence: str, said: list[str], threshold: float = 0.88) -> bool:
    """The sentence restates something already said in this call (by the bot or the session): skip it.
    Short phrases and acks ("ок, кидаю в сессию", "повтори") may repeat."""
    import difflib

    w = _norm_words(sentence)
    if len(w) < 5 or _ACK.search(sentence):
        return False
    a = " ".join(w)
    for prev in said:
        pw = _norm_words(prev)
        if len(pw) < 5:
            continue
        if difflib.SequenceMatcher(None, a, " ".join(pw)).ratio() >= threshold:
            return True
    return False

TASK_TOOL = {
    "name": "dispatch_task",
    "description": "Передать задачу основной сессии Claude Code (код, PR, проверки, Discord, агенты, релизы, любые изменения). "
                   "Вызывай, когда владелец просит что-то сделать. Сам ты это сделать не можешь.",
    "input_schema": {
        "type": "object",
        "properties": {"summary": {"type": "string", "description": "Краткая формулировка задачи на русском, со всеми деталями из просьбы."}},
        "required": ["summary"],
    },
}

_END = re.compile(r"(?<=[.!?…])[\"')»]*(?:\s+|$)|\n+")
_MD = re.compile(r"[*_`#>]+")
_CLAUSE = re.compile(r"[,:;]\s+|\s+[-–—]\s+")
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
        return list(self.messages), list(self._pending_tool_results), list(self._notes), list(self.said)

    def restore(self, snap: tuple) -> None:
        self.messages, self._pending_tool_results, self._notes = list(snap[0]), list(snap[1]), list(snap[2])
        if len(snap) > 3:
            self.said = list(snap[3])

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
        await self.before_turn()
        blocks: list[dict] = list(self._pending_tool_results)
        self._pending_tool_results = []
        text = user_text
        if self._notes:
            text = "(из сессии в звонок только что озвучено: " + " / ".join(self._notes) + ")\n" + user_text
            self._notes = []
        blocks.append({"type": "text", "text": text})
        self.messages.append({"role": "user", "content": blocks})
        self._trim()

        t0 = time.time()
        buf, spoken, first = "", [], True
        kwargs = dict(model=self.model, max_tokens=self.max_tokens, system=self.turn_system(), messages=self.messages,
                      tools=self.tools(), thinking={"type": "disabled"}, extra_body={"output_config": {"effort": "low"}})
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
            content, tool_results = [], []
            for b in msg.content:
                if b.type == "text":
                    if b.text:
                        content.append({"type": "text", "text": b.text})
                elif b.type == "tool_use":
                    content.append({"type": "tool_use", "id": b.id, "name": b.name, "input": b.input})
                    if b.name == "dispatch_task":
                        summary = self.task_text(b.input or {})
                        if summary:
                            await on_task(summary)
                        tool_results.append({"type": "tool_result", "tool_use_id": b.id,
                                             "content": self.task_result(b.input or {})})
                    elif b.name == "hang_up":
                        if on_hangup is not None:
                            await on_hangup()
                        tool_results.append({"type": "tool_result", "tool_use_id": b.id, "content": "звонок завершён"})
                    else:
                        tool_results.append({"type": "tool_result", "tool_use_id": b.id,
                                             "content": "неизвестный инструмент", "is_error": True})
        except BaseException:  # failed or cancelled (a dropped speculative turn): the turn did not happen
            self.restore(snap)
            raise
        reply = " ".join(spoken).strip()
        if not content:
            content = [{"type": "text", "text": "..."}]
        self.messages.append({"role": "assistant", "content": content})
        self._pending_tool_results = tool_results
        return reply

    # ---- seams for a wrapping brain (ainanda/voice.py: shared AI Nanda persona + relays). Defaults = the above.
    async def before_turn(self) -> None:
        """Called at the start of every turn (e.g. fetch fresh state for the system prompt)."""

    def turn_system(self):
        """System prompt for this turn: a string or a list of text blocks."""
        return self.system

    def tools(self) -> list[dict]:
        return [TASK_TOOL, HANGUP_TOOL]

    def task_text(self, tool_input: dict) -> str:
        """What on_task gets for a dispatch_task call (the service publishes it as the `task` event)."""
        return str(tool_input.get("summary", "")).strip()

    def task_result(self, tool_input: dict) -> str:
        """The tool result the model sees next turn."""
        return "передано в сессию"

    def _fresh(self, s: str) -> bool:
        if is_repeat(s, self.said):
            log.info("brain: повтор уже сказанного, не говорю / repeat skipped: %r", s[:40])
            return False
        self.said.append(s)
        return True

    async def _stream(self, kwargs, buf, spoken, first, t0, on_sentence):
        async with self.client.messages.stream(**kwargs) as stream:
            async for chunk in stream.text_stream:
                if first and chunk:
                    first = False
                    self.last_first_token_s = time.time() - t0
                buf += chunk
                sentences, buf = split_sentences(buf, first_clause=0 if spoken else FIRST_CLAUSE_MIN)
                for s in sentences:
                    s = clean_for_speech(s)
                    if s and self._fresh(s):
                        spoken.append(s)
                        await on_sentence(s)
            msg = await stream.get_final_message()
        for s in split_sentences(buf, final=True)[0]:
            s = clean_for_speech(s)
            if s and self._fresh(s):
                spoken.append(s)
                await on_sentence(s)
        return msg


def _has_tool_result(m: dict) -> bool:
    c = m.get("content")
    return isinstance(c, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c)


def _is_param_error(e: Exception) -> bool:
    return type(e).__name__ in ("BadRequestError", "UnprocessableEntityError")

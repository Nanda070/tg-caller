"""AI Nanda's own text replies (Discord, Telegram text): one Haiku call per addressed message burst.

Stateless per call: the channel's recent history is the memory. The model answers small talk and what it
knows by itself, reacts instead of "принял", and calls `relay_to_session` for anything that needs real work
or information it does not have. Code-level guards run before and after the model:
- ban / ToS / "how risky" questions never reach the model and get no answer (owner's rule 2026-12-18);
- only the owner can create a task; anyone else's request is relayed as a question/info;
- long dashes and signatures are removed from the text.
"""
from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from .config import RUN_DIR, Settings
from .knowledge import Knowledge

log = logging.getLogger("ainanda")

from . import persona

RULES = persona.CORE.replace("{gender}", persona.GENDER["male"]) + "\n\n" + persona.CHAT_STYLE  # for rewrite()

BAN_RE = re.compile(
    r"(\b(за|раз)?бан(ят|ит|ишь|ил[аи]?|ы|а|у|ом|ов|е|ен[ыа]?|нут|нет|ить|ют)?\b|\bban(s|ned|ning|nable)?\b|"
    r"\btos\b|terms of service|правил[аи] (discord|дискорд)|\bдетект|\bdetect(ed|ion|able)?\b|"
    r"(риск|risk|safe|безопасн|опасн).{0,40}(\bакк|account)|safe to use|насколько (рискованно|опасно)|"
    r"(рискованн|risky).{0,40}(vencord|венкорд|phoecord|фоекорд))",
    re.I)

DASH_RE = re.compile(r"\s*[—–]\s*")
SIGN_RE = re.compile(r"\n?\s*[-—–]\s*(ии|ai)\s*nanda\s*$", re.I)


def is_ban_question(text: str) -> bool:
    return bool(BAN_RE.search(text or ""))


def humanize(text: str) -> str:
    """Voice rules in code: no long dashes (outside code blocks / inline code), no signature."""
    t = SIGN_RE.sub("", (text or "").strip())
    parts = re.split(r"(```.*?```|`[^`\n]*`)", t, flags=re.S)
    t = "".join(x if i % 2 else DASH_RE.sub(" - ", x) for i, x in enumerate(parts))
    return t.strip()


@dataclass
class Turn:
    source: str                    # discord | telegram
    chat_label: str                # "#general-dev-chat (dev server)" / "Telegram, личка с Nanda"
    default_project: str
    history: list[str]             # older lines, oldest first: "[12:03] ken: text"
    new: list[tuple[str, str, str]]  # (author_name, author_id, text) addressed to the bot
    author_is_owner: bool
    author_is_bot: bool = False
    open_relays: list[str] = field(default_factory=list)
    state: str = ""                # persona.state_block: where a relay goes now + this chat's relays with status


@dataclass
class Decision:
    text: str = ""
    react: str = ""
    relays: list[dict] = field(default_factory=list)  # {project, kind, summary}
    skipped: str = ""              # why the model was not called (ban, budget)


class Budget:
    """Daily cap on model calls + token accounting (run/ainanda-usage.json)."""

    def __init__(self, cap: int, file: Path | None = None):
        self.cap = cap
        self.file = file if file is not None else RUN_DIR / "ainanda-usage.json"
        self.day = time.strftime("%Y-%m-%d")
        self.data = {"day": self.day, "calls": 0, "input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
        try:
            d = json.loads(self.file.read_text(encoding="utf-8"))
            if d.get("day") == self.day:
                self.data.update(d)
        except Exception:  # noqa: BLE001
            pass

    def _roll(self) -> None:
        today = time.strftime("%Y-%m-%d")
        if today != self.data["day"]:
            self.data = {"day": today, "calls": 0, "input": 0, "output": 0, "cache_read": 0, "cache_write": 0}

    def allow(self) -> bool:
        self._roll()
        return self.data["calls"] < self.cap

    def add(self, usage) -> None:
        self._roll()
        self.data["calls"] += 1
        if usage is not None:
            self.data["input"] += getattr(usage, "input_tokens", 0) or 0
            self.data["output"] += getattr(usage, "output_tokens", 0) or 0
            self.data["cache_read"] += getattr(usage, "cache_read_input_tokens", 0) or 0
            self.data["cache_write"] += getattr(usage, "cache_creation_input_tokens", 0) or 0
        try:
            self.file.parent.mkdir(parents=True, exist_ok=True)
            self.file.write_text(json.dumps(self.data), encoding="utf-8")
        except OSError:
            pass


def make_client(env_file: str):
    from anthropic import AsyncAnthropic

    from .config import secret

    try:
        import httpx2 as _httpx
    except ImportError:
        import httpx as _httpx
    return AsyncAnthropic(api_key=secret(env_file, "ANTHROPIC_API_KEY") or None, max_retries=2,
                          timeout=_httpx.Timeout(30.0, connect=5.0))


class ChatBrain:
    def __init__(self, s: Settings, knowledge: Knowledge, client=None, budget: Budget | None = None):
        self.s = s
        self.k = knowledge
        self._client = client
        self.budget = budget or Budget(s.daily_call_cap)

    @property
    def client(self):
        if self._client is None:
            self._client = make_client(self.s.anthropic_env)
        return self._client

    def tools(self) -> list[dict]:
        projects = sorted(self.s.projects) or [self.s.default_project]
        return [
            {
                "name": "relay_to_session",
                "description": "Передать сессии-координатору проекта задачу (только от Nanda), вопрос или инфу. "
                               "Сессия ответит, и её ответ будет опубликован в этом же чате.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "project": {"type": "string", "enum": projects},
                        "kind": {"type": "string", "enum": ["task", "question", "info"]},
                        "summary": {"type": "string",
                                    "description": "Что нужно от сессии, по-русски, со всеми деталями из сообщений (кто просит, что именно, ссылки/номера)."},
                    },
                    "required": ["project", "kind", "summary"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "react",
                "description": "Поставить реакцию-эмодзи на последнее сообщение человека (вместо ответа «принял» или вместе с ответом).",
                "input_schema": {"type": "object", "properties": {"emoji": {"type": "string"}},
                                 "required": ["emoji"], "additionalProperties": False},
            },
        ]

    def system(self, dynamic: str) -> list[dict]:
        static = persona.system_text("chat", self.k.static_text())
        blocks = [{"type": "text", "text": static, "cache_control": {"type": "ephemeral"}}]
        if dynamic:
            blocks.append({"type": "text", "text": dynamic})
        return blocks

    @staticmethod
    def render(t: Turn) -> str:
        lines = [f"Где: {t.chat_label}. Проект по умолчанию для relay: {t.default_project}. Сейчас {time.strftime('%d.%m %H:%M')}."]
        if t.state:
            lines.append(t.state)
        elif t.open_relays:
            lines.append("Открытые запросы в сессии из этого чата (ещё без ответа):\n" + "\n".join(t.open_relays))
        if t.history:
            lines.append("История чата (старые сверху):\n" + "\n".join(t.history))
        who = "Nanda (владелец, может давать задачи)" if t.author_is_owner else ("бот" if t.author_is_bot else "не владелец: задач не даёт")
        lines.append(f"Новое тебе ({who}):\n" + "\n".join(f"{n} ({i}): {x}" for n, i, x in t.new))
        lines.append("Ответь как AI Nanda (или только реакция, или ничего).")
        return "\n\n".join(lines)

    async def respond(self, t: Turn) -> Decision:
        joined = " \n".join(x for _, _, x in t.new)
        if is_ban_question(joined):
            return Decision(skipped="ban")
        if not self.budget.allow():
            return Decision(skipped="budget")
        kwargs = dict(model=self.s.model, max_tokens=self.s.max_tokens, system=self.system(await self.k.dynamic_text()),
                      messages=[{"role": "user", "content": self.render(t)}], tools=self.tools(),
                      thinking={"type": "disabled"}, extra_body={"output_config": {"effort": "low"}})
        try:
            msg = await self.client.messages.create(**kwargs)
        except Exception as e:  # noqa: BLE001
            if type(e).__name__ in ("BadRequestError", "UnprocessableEntityError"):
                kwargs.pop("thinking", None)
                kwargs.pop("extra_body", None)
                msg = await self.client.messages.create(**kwargs)
            else:
                raise
        self.budget.add(getattr(msg, "usage", None))
        d = Decision()
        texts = []
        for b in msg.content:
            if b.type == "text" and b.text.strip():
                texts.append(b.text)
            elif b.type == "tool_use" and b.name == "relay_to_session":
                inp = b.input or {}
                kind = str(inp.get("kind", "question"))
                if kind == "task" and not t.author_is_owner:
                    kind = "question"  # tasks only from the owner, whatever the model thinks
                proj = str(inp.get("project") or t.default_project)
                if proj not in self.s.projects:
                    proj = t.default_project
                summary = str(inp.get("summary", "")).strip()
                if summary:
                    d.relays.append({"project": proj, "kind": kind, "summary": summary})
            elif b.type == "tool_use" and b.name == "react":
                d.react = str((b.input or {}).get("emoji", "")).strip()[:16]
        d.text = humanize("\n".join(texts))
        u = getattr(msg, "usage", None)
        if u is not None:
            log.info("haiku: in %s (cache %s) out %s", getattr(u, "input_tokens", "?"),
                     getattr(u, "cache_read_input_tokens", "?"), getattr(u, "output_tokens", "?"))
        return d

    async def rewrite(self, text: str, context: str) -> str:
        """Optional: put a coordinator's answer into AI Nanda's voice (style='voice'). Facts unchanged."""
        if not self.budget.allow():
            return humanize(text)
        msg = await self.client.messages.create(
            model=self.s.model, max_tokens=max(self.s.max_tokens, 600),
            system=[{"type": "text", "text": RULES, "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content":
                       f"Перепиши ответ сессии своим голосом для чата ({context}). Факты, числа, ссылки, код и имена "
                       f"не меняй и не добавляй новых. Только текст ответа.\n\nОтвет сессии:\n{text}"}],
            thinking={"type": "disabled"}, extra_body={"output_config": {"effort": "low"}})
        self.budget.add(getattr(msg, "usage", None))
        out = "".join(b.text for b in msg.content if b.type == "text").strip()
        return humanize(out or text)

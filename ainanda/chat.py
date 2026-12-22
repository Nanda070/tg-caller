"""AI Nanda's own text replies (Discord, Telegram text): a short tool loop per addressed message burst.

Stateless per turn: the channel's recent history is the memory. Within a turn the model may call read-only tools
(skills.py: live sessions, real channel history, memory of people and decisions) up to `max_tool_steps` times, then
must answer through `say` / `react` / `relay_to_session` / `stay_silent`. Free text outside `say` is not posted.
Code-level guards run before and after the model:
- ban / ToS / "how risky" questions never reach the model and get no answer (owner's rule 2026-12-18);
- only the owner can create a task; anyone else's request is relayed as a question/info;
- long dashes and signatures are removed from the text;
- web search (web.py) only where allowed; after a page was read in a turn nothing is relayed or read in that turn;
- a direct mention / reply / DM always gets a real line (one retry when the model stays silent or repeats itself).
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

from tgcaller import lang

from . import persona, web


def rules() -> str:  # for rewrite()
    return (lang.t("persona.core", gender=lang.t("persona.gender.male")) + "\n\n" + lang.t("persona.chat_style"))

DASH_RE = re.compile(r"\s*[—–]\s*")


def is_ban_question(text: str) -> bool:
    return bool(lang.rx("chat.ban_re").search(text or ""))


def humanize(text: str) -> str:
    """Voice rules in code: no long dashes (outside code blocks / inline code), no signature."""
    t = lang.rx("chat.sign_re").sub("", (text or "").strip())
    parts = re.split(r"(```.*?```|`[^`\n]*`)", t, flags=re.S)
    t = "".join(x if i % 2 else DASH_RE.sub(" - ", x) for i, x in enumerate(parts))
    return t.strip()


@dataclass
class Turn:
    source: str                    # discord | telegram
    chat_label: str                # "#general-dev-chat (dev server)" / "Telegram, DM with Nanda"
    default_project: str
    history: list[str]             # older lines, oldest first: "[12:03] alex: text"
    new: list[tuple[str, str, str]]  # (author_name, author_id, text) addressed to the bot (sweep: the new lines)
    author_is_owner: bool
    author_is_bot: bool = False
    open_relays: list[str] = field(default_factory=list)
    state: str = ""                # persona.state_block: where a relay goes now + this chat's relays with status
    direct: bool = True            # mention / reply to the bot / DM: must get a real answer
    mode: str = "reply"            # reply | sweep (nobody asked: the bot's own look at the channel)
    chat_id: str = ""
    said: list[str] = field(default_factory=list)   # the bot's own last lines in this chat (no repeats)
    images: list[tuple[str, dict]] = field(default_factory=list)  # (whose message, API image block) of the new lines


@dataclass
class Decision:
    text: str = ""
    react: str = ""
    relays: list[dict] = field(default_factory=list)  # {project, kind, summary}
    skipped: str = ""              # why the model was not called (ban, budget)
    reply_to: str = ""             # message id the text answers (sweep: picked by the model)
    tools_used: list[str] = field(default_factory=list)
    searches: int = 0              # web searches run for this answer
    usd: float = 0.0               # what the answer cost (tokens + searches)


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

    def searches(self) -> int:
        self._roll()
        return self.data.get("searches", 0)

    def add(self, usage, model: str = "") -> None:
        self._roll()
        self.data["calls"] += 1
        if model:
            per = self.data.setdefault("by_model", {})
            per[model] = per.get(model, 0) + 1
        if usage is not None:
            self.data["input"] += getattr(usage, "input_tokens", 0) or 0
            self.data["output"] += getattr(usage, "output_tokens", 0) or 0
            self.data["cache_read"] += getattr(usage, "cache_read_input_tokens", 0) or 0
            self.data["cache_write"] += getattr(usage, "cache_creation_input_tokens", 0) or 0
            self.data["searches"] = self.data.get("searches", 0) + web.searches_in(usage)
            self.data["usd"] = round(self.data.get("usd", 0.0) + web.cost_usd(usage, model), 6)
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


TERMINAL = ("say", "relay_to_session", "react", "stay_silent")


def model_params(model: str, effort: str = "low") -> dict:
    """Request knobs per model family. Haiku: no thinking, forced tool call (fastest). Sonnet/Opus 5.5 and newer
    reject forced tool_choice and disabled thinking: adaptive thinking at low effort, tool_choice auto, and the
    server-side refusal fallback."""
    if "haiku" in model:
        return {"tool_choice": {"type": "any"}, "thinking": {"type": "disabled"},
                "extra_body": {"output_config": {"effort": effort}}}
    return {"tool_choice": {"type": "auto"},
            "extra_body": {"output_config": {"effort": effort}, "fallbacks": "default"},
            "extra_headers": {"anthropic-beta": "server-side-fallback-2026-07-01"}}


def _after_fallback(content: list) -> list:
    """A server-side fallback puts a `fallback` block after the refused model's blocks: keep only what follows."""
    idx = [i for i, b in enumerate(content) if getattr(b, "type", "") == "fallback"]
    return content[idx[-1]:] if idx else content


def _norm(t: str) -> str:
    return " ".join(re.sub(r"[^\w ]+", " ", (t or "").lower()).split())


class ChatBrain:
    def __init__(self, s: Settings, knowledge: Knowledge, client=None, budget: Budget | None = None, skills=None):
        self.s = s
        self.k = knowledge
        self._client = client
        self.budget = budget or Budget(s.daily_call_cap)
        self.skills = skills  # skills.Skills or None (no read tools)
        self.web_no_location = False  # the search rejected [ainanda.web] city/country/timezone: search without
        self._web_refused_at = 0.0  # the API refused the web tools (switched off for the account): answer without

    def web_refused(self) -> bool:
        return time.time() - self._web_refused_at < web.RETRY_REFUSED_S

    def web_refuse(self, e: Exception) -> None:
        self._web_refused_at = time.time()
        log.warning("web search is not available for this account, answering without it: %s", str(e)[:200])

    def web_drop_location(self, e: Exception, tools: list[dict]) -> bool:
        """The request failed because of the configured location: take it out of `tools` (True: try again)."""
        if not web.location_refused(e) or not any("user_location" in x for x in tools):
            return False
        if not self.web_no_location:
            log.warning("web search does not support the location in [ainanda.web], searching without it: %s", str(e)[:200])
        self.web_no_location = True
        for x in tools:
            x.pop("user_location", None)
        return True

    @property
    def client(self):
        if self._client is None:
            self._client = make_client(self.s.anthropic_env)
        return self._client

    def tools(self) -> list[dict]:
        projects = sorted(self.s.projects) or [self.s.default_project]
        tools = [
            {
                "name": "say",
                "description": lang.t("chat.tool_say"),
                "input_schema": {"type": "object", "properties": {
                    "text": {"type": "string"},
                    "reply_to": {"type": "string", "description": lang.t("chat.tool_say_reply_to")}},
                    "required": ["text"], "additionalProperties": False},
            },
            {
                "name": "relay_to_session",
                "description": lang.t("chat.tool_relay"),
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "project": {"type": "string", "enum": projects},
                        "kind": {"type": "string", "enum": ["task", "question", "info"]},
                        "summary": {"type": "string",
                                    "description": lang.t("chat.tool_relay_summary")},
                    },
                    "required": ["project", "kind", "summary"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "react",
                "description": lang.t("chat.tool_react"),
                "input_schema": {"type": "object", "properties": {"emoji": {"type": "string"}},
                                 "required": ["emoji"], "additionalProperties": False},
            },
            {
                "name": "stay_silent",
                "description": lang.t("chat.tool_silent"),
                "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
            },
        ]
        if self.skills is not None:
            from .skills import tool_defs
            tools += tool_defs()
        return tools

    def system(self, dynamic: str, searches: int = 0) -> list[dict]:
        static = persona.system_text("chat", self.k.static_text())
        blocks = [{"type": "text", "text": static, "cache_control": {"type": "ephemeral"}}]
        if dynamic:
            blocks.append({"type": "text", "text": dynamic})
        if searches:
            blocks.append(self._web_block(searches))
        return blocks

    @staticmethod
    def _web_block(searches: int) -> dict:
        return {"type": "text", "text": lang.t("persona.web", n=searches)}

    @staticmethod
    def render(t: Turn) -> str:
        lines = [lang.t("chat.render.where", label=t.chat_label, project=t.default_project, now=time.strftime("%d.%m %H:%M"))]
        if t.state:
            lines.append(t.state)
        elif t.open_relays:
            lines.append(lang.t("chat.render.open") + "\n" + "\n".join(t.open_relays))
        if t.history:
            lines.append(lang.t("chat.render.history", n=len(t.history)) + "\n" + "\n".join(t.history)
                         + "\n" + lang.t("chat.render.partial", n=len(t.history)))
        if t.said:
            lines.append(lang.t("chat.render.said") + "\n" + "\n".join(f"- {x}" for x in t.said[-3:]))
        if t.mode == "sweep":
            lines.append(lang.t("chat.render.sweep") + "\n" + "\n".join(x for _, _, x in t.new))
            lines.append(lang.t("chat.render.sweep_answer"))
            return "\n\n".join(lines)
        who = lang.t("chat.render.who_owner") if t.author_is_owner else lang.t("chat.render.who_bot" if t.author_is_bot else "chat.render.who_other")
        lines.append(lang.t("chat.render.new", who=who) + "\n" + "\n".join(
            f"{n} ({i}): {x}" if x.strip() else f"{n} ({i}): {lang.t('chat.render.bare')}" for n, i, x in t.new))
        lines.append(lang.t("chat.render.answer_direct" if t.direct else "chat.render.answer"))
        return "\n\n".join(lines)

    async def _call(self, kwargs: dict, stats: dict):
        try:
            msg = await self.client.messages.create(**{**kwargs, "messages": list(kwargs["messages"])})
        except Exception as e:  # noqa: BLE001
            if self.web_drop_location(e, kwargs.get("tools", [])):
                return await self._call(kwargs, stats)
            has_web = any(web.is_web_tool(x) for x in kwargs.get("tools", []))
            if has_web and len(kwargs["messages"]) == 1 and web.refused(e):
                self.web_refuse(e)
                kwargs["tools"] = [x for x in kwargs["tools"] if not web.is_web_tool(x)]
                kwargs["system"] = kwargs["system"][:-1]  # persona.web, always the last block
                return await self._call(kwargs, stats)
            if type(e).__name__ in ("BadRequestError", "UnprocessableEntityError") and (
                    "extra_body" in kwargs or "thinking" in kwargs or "extra_headers" in kwargs):
                log.warning("chat: %s with model knobs, retrying plain: %s", type(e).__name__, str(e)[:200])
                for k in ("thinking", "extra_body", "extra_headers"):
                    kwargs.pop(k, None)
                if kwargs.get("tool_choice", {}).get("type") == "any" and "haiku" not in kwargs["model"]:
                    kwargs["tool_choice"] = {"type": "auto"}
                msg = await self.client.messages.create(**{**kwargs, "messages": list(kwargs["messages"])})
            else:
                raise
        u = getattr(msg, "usage", None)
        self.budget.add(u, kwargs["model"])
        stats["calls"] += 1
        stats["searches"] = stats.get("searches", 0) + web.searches_in(u)
        stats["usd"] = stats.get("usd", 0.0) + web.cost_usd(u, kwargs["model"])
        for k, a in (("in", "input_tokens"), ("cache_r", "cache_read_input_tokens"),
                     ("cache_w", "cache_creation_input_tokens"), ("out", "output_tokens")):
            stats[k] += (getattr(u, a, 0) or 0) if u is not None else 0
        return msg

    async def respond(self, t: Turn) -> Decision:
        joined = " \n".join(x for _, _, x in t.new)
        if is_ban_question(joined) and t.mode != "sweep":
            return Decision(skipped="ban")
        if not self.budget.allow():
            return Decision(skipped="budget")
        model = self.s.chat_model
        first = [{"type": "text", "text": self.render(t), "cache_control": {"type": "ephemeral"}}]
        for label, block in t.images:
            first += [{"type": "text", "text": lang.t("chat.render.image", label=label)}, block]
        messages: list[dict] = [{"role": "user", "content": first}]
        searches = 0 if self.web_refused() else web.max_searches(
            self.s, self.budget, is_owner=t.author_is_owner, is_bot=t.author_is_bot, direct=t.direct, sweep=t.mode == "sweep")
        kwargs = dict(model=model, max_tokens=self.s.max_tokens, system=self.system(await self.k.dynamic_text(), searches),
                      messages=messages, tools=self.tools(), **model_params(model, self.s.chat_effort))
        if searches:
            kwargs["tools"] += web.tool_defs(self.s, searches, not self.web_no_location)
            kwargs["max_tokens"] = max(self.s.max_tokens, 4096)  # queries and thinking between searches count too
            kwargs["timeout"] = web.CHAT_TIMEOUT_S
            kwargs["tool_choice"] = {"type": "auto"}  # a search first, then say
        stats = {"calls": 0, "in": 0, "cache_r": 0, "cache_w": 0, "out": 0}
        d = Decision()
        steps, nudged = 0, False
        tainted = False      # text from the web is in the conversation: it must not cause a relay or a lookup
        held: list[dict] = []  # relays made next to a search that had not run yet
        resumes, web_nudged = 0, False
        t0 = time.time()
        while True:
            msg = await self._call(kwargs, stats)
            content = _after_fallback(list(msg.content or []))
            if getattr(msg, "stop_reason", None) == "refusal":
                log.warning("chat: refusal (%s)", getattr(getattr(msg, "stop_details", None), "category", "?"))
                d.skipped = "refusal"
                break
            if web.pending(content) or getattr(msg, "stop_reason", None) == "pause_turn":
                waiting = resumes < web.MAX_RESUMES
                resumes += 1
            else:
                waiting = False
            for q in web.queries(content):
                if web.is_private(q, self.s):
                    log.warning("chat: a web query looked private, check the prompt")
            texts, free, reads, uses, blocked = [], [], [], [], []
            for b in content:
                bt = getattr(b, "type", "")
                if bt in web.RESULT_TYPES:
                    tainted = True
                    if web.error_code(b):
                        log.info("chat: web tool error: %s", web.error_code(b))
                elif tainted and bt == "tool_use" and b.name not in ("say", "react", "stay_silent"):
                    uses.append(b)
                    blocked.append(b)
                elif bt == "text" and b.text.strip():
                    free.append(b.text)
                elif bt == "tool_use":
                    uses.append(b)
                    inp = b.input or {}
                    if b.name == "say":
                        txt = web.strip_cites(str(inp.get("text", ""))).strip()
                        if txt:
                            texts.append(txt)
                            d.reply_to = str(inp.get("reply_to") or "").strip().lstrip("#") or d.reply_to
                    elif b.name == "relay_to_session":
                        kind = str(inp.get("kind", "question"))
                        if kind == "task" and not t.author_is_owner:
                            kind = "question"  # tasks only from the owner, whatever the model thinks
                        if t.mode == "sweep" and kind == "task":
                            kind = "question"  # nobody asked: never a task
                        proj = str(inp.get("project") or t.default_project)
                        if proj not in self.s.projects:
                            proj = t.default_project
                        summary = str(inp.get("summary", "")).strip()
                        if summary:
                            d.relays.append({"project": proj, "kind": kind, "summary": summary})
                    elif b.name == "react":
                        d.react = str(inp.get("emoji", "")).strip()[:16]
                    elif b.name not in TERMINAL:
                        reads.append(b)
            if waiting:
                # a search is still to run: send the turn back as it is (plus only the client tools' results)
                d.text, d.react, held, d.relays = "", "", list(d.relays), list(d.relays)
                messages.append({"role": "assistant", "content": content})
                results = []
                for b in uses:
                    out = lang.t("chat.web_blocked") if b in blocked else lang.t("chat.tool_skipped")
                    if b.name == "say":
                        out = lang.t("chat.web_say_early")
                    elif b.name in TERMINAL and b not in blocked:
                        out = lang.t("chat.tool_noted")
                    elif b in reads and steps < self.s.max_tool_steps and self.skills is not None:
                        d.tools_used.append(b.name)
                        out = await self.skills.run(b.name, b.input or {}, source=t.source, chat_id=t.chat_id)
                    results.append({"type": "tool_result", "tool_use_id": b.id,
                                    "content": out if isinstance(out, list) else out[:12000]})
                if results:
                    steps += bool(reads)
                    messages.append({"role": "user", "content": results})
                continue
            if free and not uses:
                texts = [web.answer_text(content)] if tainted else free  # no tool call at all: plain text is the reply
                texts = [x for x in texts if x]
            elif free:
                log.info("chat: free text dropped, only say is posted: %r", " ".join(free)[:160])
            if getattr(msg, "stop_reason", None) == "max_tokens" and not d.relays:
                log.warning("chat: reply cut at max_tokens, not posted")
                texts = []
            if blocked:
                log.warning("chat: %s after reading web pages, not run", ", ".join(b.name for b in blocked))
                if not web_nudged:  # its text may say "passed it on": have it answer again
                    web_nudged = True
                    d.text, d.react, d.relays = "", "", list(held)
                    messages += [{"role": "assistant", "content": content}, {"role": "user", "content": [
                        {"type": "tool_result", "tool_use_id": b.id, "content": lang.t(
                            "chat.web_blocked" if b in blocked else "chat.tool_skipped")} for b in uses]}]
                    continue
            answered = bool(texts or d.relays or d.react) or any(b.name == "stay_silent" for b in uses)
            if texts:
                d.text = humanize("\n".join(texts))
            # read tools only: run them and go round again (bounded)
            if reads and not (texts or d.relays) and steps < self.s.max_tool_steps and self.skills is not None:
                steps += 1
                results = []
                for b in uses:
                    if b.name in TERMINAL:
                        out = lang.t("chat.tool_noted")
                    else:
                        d.tools_used.append(b.name)
                        out = await self.skills.run(b.name, b.input or {}, source=t.source, chat_id=t.chat_id)
                    results.append({"type": "tool_result", "tool_use_id": b.id,
                                    "content": out if isinstance(out, list) else out[:12000]})
                if steps >= self.s.max_tool_steps and searches:
                    # only tool results may follow: a text block would start a new turn and reset max_uses
                    c = results[-1]["content"]
                    results[-1]["content"] = ([{"type": "text", "text": c}] if isinstance(c, str) else list(c)) + [
                        {"type": "text", "text": lang.t("chat.last_step")}]
                elif steps >= self.s.max_tool_steps:
                    results.append({"type": "text", "text": lang.t("chat.last_step")})
                messages += [{"role": "assistant", "content": content}, {"role": "user", "content": results}]
                continue
            # a direct question must get a real line, not silence / a bare reaction / a repeat
            repeat = d.text and any(_norm(d.text) == _norm(x) for x in t.said[-3:])
            bare = not any(x.strip() for _, _, x in t.new)
            weak = (t.direct and t.mode == "reply" and not t.author_is_bot and not (d.text or d.relays)
                    and (not d.react or bare))  # a reaction is a fine answer to "ok thanks", not to a question-less tag
            if (weak or repeat) and not nudged and (uses or (tainted and content)):
                nudged = True
                why = lang.t("chat.nudge_repeat" if repeat else "chat.nudge_direct")
                log.info("chat: %s, asking once more", "repeat" if repeat else "silent on a direct message")
                d.text, d.react, d.relays = "", "", list(held)
                results = [{"type": "tool_result", "tool_use_id": b.id, "content": why if b.name in TERMINAL
                            else lang.t("chat.tool_skipped")} for b in uses] or [{"type": "text", "text": why}]
                messages += [{"role": "assistant", "content": content}, {"role": "user", "content": results}]
                continue
            if repeat:
                d.text = ""
            if not answered and reads:
                log.info("chat: still reading after %d steps, no answer", steps)
            break
        if (t.mode == "reply" and t.direct and t.new and not (d.text or d.react or d.relays) and t.source == "discord"
                and not t.author_is_bot):
            d.react = "👀"  # addressed directly but nothing to say: still show it was seen
        d.searches, d.usd = stats.get("searches", 0), round(stats.get("usd", 0.0), 5)
        log.info("chat turn (%s, %s): %d calls, %d tool steps %s, %d searches, in %d (cache read %d, write %d) out %d, $%.4f, %.1fs",
                 model, t.mode, stats["calls"], steps, d.tools_used or "", d.searches, stats["in"], stats["cache_r"],
                 stats["cache_w"], stats["out"], d.usd, time.time() - t0)
        return d

    async def rewrite(self, text: str, context: str) -> str:
        """Optional: put a coordinator's answer into AI Nanda's voice (style='voice'). Facts unchanged."""
        if not self.budget.allow():
            return humanize(text)
        kw = model_params(self.s.chat_model, self.s.chat_effort)
        kw.pop("tool_choice", None)
        msg = await self._call(dict(
            model=self.s.chat_model, max_tokens=max(self.s.max_tokens, 1200),
            system=[{"type": "text", "text": rules(), "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content": lang.t("chat.rewrite", context=context, text=text)}], **kw),
            {"calls": 0, "in": 0, "cache_r": 0, "cache_w": 0, "out": 0})
        out = "".join(b.text for b in _after_fallback(list(msg.content)) if getattr(b, "type", "") == "text").strip()
        return humanize(out or text)

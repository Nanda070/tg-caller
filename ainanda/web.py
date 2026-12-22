"""Web search for AI Nanda: the server tools the chat brain gets, helpers for their result blocks, real prices, and
one separate search call for phone calls.

Anthropic runs the search (`web_search`, optional `web_fetch`); nothing here opens a page itself. The tools are
called directly (`allowed_callers: ["direct"]`): no code-execution container, and `max_uses` counts over the whole turn.

Rules enforced in code, not only in the prompt (`[ainanda.web]` in ainanda.toml):
- who gets it: `max_searches()` (never in a sweep, never for other bots, daily and per-answer caps);
- text: once a page was read in a turn, relays and the team's read tools no longer run in that turn (chat.py);
- voice: the pages are read by a separate call that has no other tool; the call's brain only gets its short answer
  and cannot call any tool in the reply built on it (tgcaller/brain.py).
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from urllib.parse import urlparse

from tgcaller import lang

from .config import Settings
from .memory import SECRET_RE

log = logging.getLogger("ainanda")

SEARCH_TYPE, FETCH_TYPE = "web_search_20260318", "web_fetch_20260318"
RESULT_TYPES = ("web_search_tool_result", "web_fetch_tool_result")
SEARCH_USD = 0.01           # $10 per 1000 searches; a failed search is not billed, web_fetch costs only tokens
FETCH_MAX_USES, FETCH_MAX_TOKENS = 2, 8000
MAX_RESUMES = 4             # pause_turn / deferred searches: continuations per turn
CHAT_TIMEOUT_S = 120.0      # one request holds all its searches
VOICE_SEARCHES = 2
VOICE_TIMEOUT_S = 18.0
VOICE_MAX_TOKENS = 700
RETRY_REFUSED_S = 6 * 3600  # the account refused the tool: ask again after this long

# $ per 1M tokens: input, output, cache read, cache write (5 min)
PRICES = {"haiku": (0.10, 0.50, 0.01, 0.125), "sonnet": (2.0, 10.0, 0.10, 2.5), "opus": (4.0, 20.0, 0.20, 5.0)}


def searches_in(usage) -> int:
    return int(getattr(getattr(usage, "server_tool_use", None), "web_search_requests", 0) or 0)


def cost_usd(usage, model: str) -> float:
    """Price of one response: tokens + searches. An unknown model counts as Opus (rather too much than too little)."""
    if usage is None:
        return 0.0
    n = [getattr(usage, k, 0) or 0 for k in ("input_tokens", "output_tokens", "cache_read_input_tokens",
                                             "cache_creation_input_tokens")]
    price = next((p for k, p in PRICES.items() if k in model), PRICES["opus"])
    mult = 5 if "haiku" in model and n[0] + n[2] + n[3] > 100_000 else 1  # Haiku 5.5: long prompts cost 5x
    return sum(a * b for a, b in zip(n, price)) * mult / 1e6 + searches_in(usage) * SEARCH_USD


def max_searches(s: Settings, budget, *, is_owner: bool, is_bot: bool = False, direct: bool = True,
                 sweep: bool = False) -> int:
    """How many searches this answer may use; 0 = no web tools at all."""
    if not s.web_enabled or sweep or is_bot or not budget.allow():
        return 0
    if not is_owner and (s.web_who == "owner" or not direct):
        return 0
    return max(0, min(s.web_per_answer, s.web_daily - budget.searches()))


def tool_defs(s: Settings, uses: int, location: bool = True) -> list[dict]:
    search: dict = {"type": SEARCH_TYPE, "name": "web_search", "max_uses": uses, "allowed_callers": ["direct"]}
    loc = {k: v for k, v in (("city", s.web_city), ("country", s.web_country), ("timezone", s.web_timezone)) if v}
    if loc and location:
        search["user_location"] = {"type": "approximate", **loc}
    tools = [search]
    if s.web_fetch:
        tools.append({"type": FETCH_TYPE, "name": "web_fetch", "max_uses": FETCH_MAX_USES, "allowed_callers": ["direct"],
                      "max_content_tokens": FETCH_MAX_TOKENS,
                      "url_sources": {"client_tool_results": {"type": "none"}}})  # not links from the team's notes
    return tools


def is_web_tool(tool: dict) -> bool:
    return str(tool.get("type", "")).startswith(("web_search_", "web_fetch_"))


def refused(e: Exception) -> bool:
    """The API rejected the request because of the web tools (switched off for the organization, not supported)."""
    return (type(e).__name__ in ("BadRequestError", "UnprocessableEntityError", "PermissionDeniedError")
            and bool(re.search(r"web[ _](search|fetch)", str(e), re.I)))


def location_refused(e: Exception) -> bool:
    """The search does not know the place in `user_location` ("Country code HU is not supported"): it works without it."""
    return (type(e).__name__ in ("BadRequestError", "UnprocessableEntityError")
            and bool(re.search(r"user_location|country|time ?zone", str(e), re.I)))


def pending(content: list) -> bool:
    """A server tool call without its result: the API runs it in the next request."""
    done = {getattr(b, "tool_use_id", "") for b in content if getattr(b, "type", "").endswith("_tool_result")}
    return any(getattr(b, "type", "") == "server_tool_use" and b.id not in done for b in content)


CITE_RE = re.compile(r"[<(]\s*cite\b[^>\n]*>|</\s*cite\s*>", re.I)


def strip_cites(text: str) -> str:
    """After a search the model writes citation tags into tool arguments, where the API does not turn them into
    citations: `<cite index="6-5">12:00</cite>` (seen live also with "(" for the first "<")."""
    return CITE_RE.sub("", text)


def error_code(block) -> str:
    c = getattr(block, "content", None)
    return "" if isinstance(c, list) else str(getattr(c, "error_code", "") or "")


def queries(content: list) -> list[str]:
    return [str((b.input or {}).get("query") or (b.input or {}).get("url") or "") for b in content
            if getattr(b, "type", "") == "server_tool_use"]


def answer_text(content: list) -> str:
    """Plain-text answer after the last web result (what comes before is "let me look"). A cited answer arrives in
    pieces that belong together; its sources are added when the text names none."""
    last = max((i for i, b in enumerate(content) if getattr(b, "type", "") in RESULT_TYPES), default=-1)
    blocks = [b for b in content[last + 1:] if getattr(b, "type", "") == "text"]
    text = strip_cites("".join(b.text for b in blocks)).strip()
    if not text:
        return ""
    urls: list[str] = []
    for b in blocks:
        for c in getattr(b, "citations", None) or []:
            u = str(getattr(c, "url", "") or "")
            if u and u not in urls:
                urls.append(u)
    if urls and not any(_host(u) in text.lower() for u in urls):
        text += "\n" + " ".join(urls[:2])
    return text


def _host(url: str) -> str:
    return urlparse(url).netloc.lower().removeprefix("www.")


PRIVATE_RE = re.compile(r"\d{15,}|[\w.+-]+@[\w-]+\.\w+|\b[a-z]:[\\/]|\bsk-[\w-]{8,}|\b(127\.0\.0\.1|localhost)\b", re.I)


def is_private(query: str, s: Settings) -> bool:
    """Looks like something that must not leave the house: secrets, ids, mail addresses, local paths, our repos."""
    q = query or ""
    return bool(SECRET_RE.search(q) or PRIVATE_RE.search(q)
                or any(p.repo and p.repo.lower() in q.lower() for p in s.projects.values()))


class VoiceSearch:
    """One question from a call -> a short answer to say. A call of its own: only the search tool, no persona, no
    project knowledge, so a page has nothing to steer and nothing to leak."""

    def __init__(self, s: Settings, brain):
        self.s, self.brain = s, brain  # ChatBrain: its client, its budget, its memory of a refused tool

    async def ask(self, query: str, is_owner: bool = True) -> dict:
        from .chat import is_ban_question

        query = " ".join((query or "").split())[:400]
        if not query:
            return self._no("failed")
        if is_ban_question(query):
            return self._no("ban")
        if is_private(query, self.s):
            log.warning("voice search: the query looks private, not sent")
            return self._no("private")
        uses = min(VOICE_SEARCHES, max_searches(self.s, self.brain.budget, is_owner=is_owner))
        if uses < 1 or self.brain.web_refused():
            return self._no("off")
        t0 = time.time()
        try:
            out = await asyncio.wait_for(self._run(query, uses), VOICE_TIMEOUT_S)
        except asyncio.TimeoutError:
            log.warning("voice search: no answer in %.0fs", VOICE_TIMEOUT_S)
            return self._no("failed")
        except Exception as e:  # noqa: BLE001
            if refused(e):
                self.brain.web_refuse(e)
                return self._no("off")
            log.warning("voice search failed: %s", type(e).__name__)
            return self._no("failed")
        log.info("voice search: %.1fs, %d searches, $%.4f", time.time() - t0, out["searches"], out["usd"])
        return out

    async def _run(self, query: str, uses: int) -> dict:
        model = self.s.voice_model
        messages: list[dict] = [{"role": "user", "content": lang.t("voice.web_question", query=query,
                                                                  now=time.strftime("%d.%m.%Y %H:%M"))}]
        kw: dict = dict(model=model, max_tokens=VOICE_MAX_TOKENS, system=lang.t("voice.web_system"),
                        tools=tool_defs(self.s, uses, not self.brain.web_no_location)[:1], timeout=VOICE_TIMEOUT_S)
        if "haiku" in model:
            kw["thinking"] = {"type": "disabled"}
        else:
            kw["max_tokens"] = 2048  # thinking counts toward it
        kw["extra_body"] = {"output_config": {"effort": "low"}}
        n, usd, content = 0, 0.0, []
        for _ in range(MAX_RESUMES):
            try:
                msg = await self.brain.client.messages.create(**kw, messages=list(messages))
            except Exception as e:  # noqa: BLE001
                if not self.brain.web_drop_location(e, kw["tools"]):
                    raise
                msg = await self.brain.client.messages.create(**kw, messages=list(messages))
            u = getattr(msg, "usage", None)
            self.brain.budget.add(u, model)
            n, usd = n + searches_in(u), usd + cost_usd(u, model)
            content = list(msg.content or [])
            if getattr(msg, "stop_reason", None) != "pause_turn":
                break
            messages.append({"role": "assistant", "content": content})
        text = answer_text(content)
        if not text or getattr(msg, "stop_reason", None) == "refusal":
            return {**self._no("failed"), "searches": n, "usd": usd}
        return {"ok": True, "text": text[:1500], "searches": n, "usd": usd}

    @staticmethod
    def _no(why: str) -> dict:
        return {"ok": False, "why": why, "text": lang.t(f"voice.web_{why}"), "searches": 0, "usd": 0.0}

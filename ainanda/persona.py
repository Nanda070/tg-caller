"""One AI Nanda for every channel: Discord, Telegram text and voice calls share this persona, the relay rules and
the knowledge; only the style layer differs (chat text vs. speech).

    system = persona.system_text("chat" | "voice", knowledge_static)
    state  = persona.state_block(hub, ...)   # where a relay would go now, open relays and their status

The static part sits under a prompt-cache breakpoint; the state block changes per turn and goes after it.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from tgcaller import lang

from .config import preview

if TYPE_CHECKING:
    from .hub import Hub

from . import lang_defaults  # noqa: F401  (registers the English defaults)


def system_text(layer: str, knowledge_static: str, gender: str = "male", web: bool = False) -> str:
    style = lang.t("persona.voice_style" if layer == "voice" else "persona.chat_style")
    core = lang.t("persona.core", gender=lang.t("persona.gender." + (gender if gender in ("male", "female") else "male")))
    skills = "" if layer == "voice" else "\n\n" + lang.t("persona.chat_skills")
    if web and layer == "voice":  # in chats persona.web is a block of its own, only in turns that may search
        skills = "\n\n" + lang.t("persona.web_voice")
    return (f"{core}\n\n{lang.t('persona.relay')}\n\n{style}{skills}\n\n"
            f"{lang.t('persona.knowledge_header')}\n{knowledge_static}")


def state_block(hub: "Hub | None", projects: list[str], *, source: str = "", chat_id: str = "",
                call_key: str = "", max_relays: int = 6) -> str:
    """"Where it would go now" for every project + this conversation's open/answered relays with status."""
    if hub is None:
        return ""
    lines = [lang.t("persona.where_header")]
    for p in projects:
        lines.append(f"- {p}: {hub.where(p)['text']}")
    mine = []
    for r in sorted(hub.relays.values(), key=lambda r: r.created):
        if call_key and r.message_id != call_key:
            continue
        if not call_key and (r.source != source or r.chat_id != chat_id):
            continue
        if r.status == "closed":
            continue
        mine.append(f"- {r.id} ({r.project}): {preview(r.summary.replace(chr(10), ' '), 90)} -> {hub.relay_state(r)}")
    if mine:
        lines.append(lang.t("persona.open_header"))
        lines += mine[-max_relays:]
    return "\n".join(lines)

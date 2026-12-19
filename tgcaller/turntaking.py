"""Text heuristics for turn-taking on a phone call (no prosody available, only the transcript).

    normalize("hmm")                  -> "Mm-hmm."     (garbled interjections are mapped to one canonical word)
    is_filler("uh-huh")               -> True          (a lone backchannel: not worth an answer unless we asked)
    looks_unfinished("i think that")  -> True          (wait longer before answering: he is mid-thought)
    goodbye("hang up now")            -> "command"     (end the call), "bye" for a plain goodbye, "" otherwise

All word lists and patterns come from the language pack (tgcaller/lang.py, keys `turntaking.*`).
"""
from __future__ import annotations

import re

from . import lang


def _interjections() -> list:
    return [(re.compile(rf"^\s*(?:{p})\s*[.!?,…]*\s*$", re.I), canon) for p, canon in lang.lst("turntaking.interjections")]


def normalize(text: str) -> str:
    """Map garbled interjections to their canonical word (language pack); leave everything else as is."""
    t = (text or "").strip()
    for rx, canon in _interjections():
        if rx.match(t):
            return canon + ("?" if t.endswith("?") else ".")
    return t


def _words(text: str) -> list[str]:
    return [w.lower() for w in lang.rx("turntaking.word_re").findall(text or "")]


def _set(key: str) -> set:
    return set(lang.lst(key))


def is_filler(text: str) -> bool:
    """Only a backchannel / hesitation ("uh-huh", "yeah, got it", "okay then"): nothing to answer by itself."""
    ws = _words(normalize(text))
    if not ws or len(ws) > 3:
        return not ws
    fillers = _set("turntaking.fillers")
    return " ".join(ws) in fillers or all(w in fillers for w in ws)


def looks_unfinished(text: str) -> bool:
    """True when the transcript looks cut mid-thought: ends with a conjunction/preposition/hesitation, a comma,
    a dash or an ellipsis. Terminal . ! ? after a normal last word = finished."""
    t = (text or "").strip()
    if not t:
        return True
    if t.endswith(("...", "…", ",", "-", "–", "—", ":", ";")):
        return True
    ws = _words(t)
    if not ws:
        return True
    if len(ws) >= 2 and " ".join(ws[-2:]) in _set("turntaking.tail2"):
        return True
    last = ws[-1]
    if last in _set("turntaking.trailing"):
        return True
    if t[-1] in ".!?":
        return False
    # no punctuation: a hanging function word means more is coming; a content word is treated as finished
    return last in _set("turntaking.weak") and not goodbye(t)


def goodbye(text: str) -> str:
    """'command' (asked to hang up), 'bye' (the whole utterance is a farewell), or ''."""
    t = normalize(text)
    if lang.rx("turntaking.hangup_cmd").search(t.lower()):
        return "command"
    ws = _words(t)
    if not ws or len(ws) > 6:
        return ""
    bye_words, bye_core = _set("turntaking.bye_words"), _set("turntaking.bye_core")
    if any(w in bye_core for w in ws) and all(w in bye_words for w in ws):
        return "bye"
    return ""


def is_stop(text: str) -> bool:
    """He wants the bot to shut up right now ("stop", "wait", "shut up", ...)."""
    return bool(lang.rx("turntaking.stop_re").search(normalize(text)))


_CLAUSE = re.compile(r"[,;:]\s+|\s+[-–—]\s+")


def speech_chunks(text: str, soft: int = 60, hard: int = 110) -> list[str]:
    """Sentences, and long sentences cut into clauses (at ", " / ": " / " - ", else a word break), so the bot can
    stop at the next chunk when he talks over it: a chunk is ~1-2 s of speech."""
    from .brain import split_sentences

    out: list[str] = []
    for s in split_sentences(text.strip(), final=True)[0]:
        while len(s) > soft:
            cut = None
            for m in _CLAUSE.finditer(s):
                if 25 <= m.start() <= hard:
                    cut = (m.start() + (1 if s[m.start()] in ",;:" else 0), m.end())
                    break
            if cut is None:
                if len(s) <= soft + 20:
                    break
                sp = s.rfind(" ", 25, soft + 10)
                if sp < 0:
                    break
                cut = (sp, sp + 1)
            out.append(s[:cut[0]].strip())
            s = s[cut[1]:].strip()
        if s:
            out.append(s)
    return out

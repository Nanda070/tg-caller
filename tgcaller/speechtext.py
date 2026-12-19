"""Make text speakable for TTS engines that cannot read everything.

    speakable("CI is green, release 1.3.3") -> "CI is green, release one point three point three"

Numbers become words (num2words, language `speech.num_lang`), symbols are spoken. With `speech.latin = true` in the
language pack (needed for TTS voices that read only one script, e.g. Silero/Piper with Cyrillic), Latin words are
also rewritten: known tech words come from the `speech.words` table, short all-caps words are spelled letter by
letter (`speech.letters`), other Latin words get a rough phonetic transliteration (`speech.translit`).
"""
from __future__ import annotations

import re

from . import lang

_LAT = re.compile(r"[A-Za-z][A-Za-z0-9'/-]*[A-Za-z0-9]|[A-Za-z]")
_NUM = re.compile(r"\d+(?:[.,]\d+)*")


def _translit(word: str) -> str:
    w, out, i = word.lower(), [], 0
    table = lang.lst("speech.translit")
    while i < len(w):
        for src, dst in table:
            if w.startswith(src, i):
                out.append(dst)
                i += len(src)
                break
        else:
            out.append(w[i] if not w[i].isalpha() else "")
            i += 1
    s = "".join(out)
    silent = lang.t("speech.silent_e")  # the spoken form of a final "e" that is not pronounced ("merge")
    return s[:-1] if silent and len(s) > 2 and s.endswith(silent) and w.endswith("e") else s


def _latin(m: re.Match) -> str:
    word = m.group(0)
    key = word.lower()
    words, letters = lang.table("speech.words"), lang.table("speech.letters")
    if key in words:
        return words[key]
    parts = re.split(r"[-/]", word)
    if len(parts) > 1:
        return " ".join(_latin(re.match(r".+", p)) for p in parts if p)
    if word.isupper() and len(word) <= 5 or len(word) == 1:
        return " ".join(letters.get(ch.lower(), ch) for ch in word if ch.isalpha())
    # CamelCase -> parts (e.g. "QuestMaster")
    camel = re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+", word)
    if len(camel) > 1:
        return " ".join(words.get(c.lower()) or (" ".join(letters.get(ch.lower(), ch) for ch in c)
                                                 if c.isupper() else _translit(c)) for c in camel)
    return _translit(word)


def _number(m: re.Match) -> str:
    from num2words import num2words

    nl = lang.t("speech.num_lang")
    s = m.group(0)
    if re.fullmatch(r"\d+[.,]\d+", s) and len(s.split(".")[-1].split(",")[-1]) <= 2 and "," in s:
        a, b = re.split(r"[.,]", s)
        nl = lang.t("speech.num_lang")
        return f"{num2words(int(a), lang=nl)}{lang.t('speech.comma_join')}{num2words(int(b), lang=nl)}"
    parts = re.split(r"[.,]", s)
    if len(parts) > 1:  # versions, dates, decimals: read each part
        return lang.t("speech.dot_join").join(num2words(int(p), lang=nl) for p in parts if p)
    return num2words(int(s), lang=nl) if len(s) <= 12 else " ".join(num2words(int(d), lang=nl) for d in s)


def speakable(text: str) -> str:
    text = _NUM.sub(lambda m: " " + _number(m) + " ", text)
    if lang.get_bool("speech.latin"):
        text = _LAT.sub(_latin, text)
    for k, v in lang.table("speech.symbols").items():
        text = text.replace(k, v)
    text = re.sub(r"\s+", " ", text)
    return re.sub(r"\s+([,.!?:;])", r"\1", text).strip()

"""Make text speakable for local Russian TTS (Silero/Piper read only Cyrillic; Latin words and digits vanish).

    speakable("Глянул PR, CI зелёный, релиз 1.3.3") -> "Глянул пи ар, си ай зелёный, релиз один точка три точка три"

Known tech words come from a dictionary, short all-caps words are spelled letter by letter, other Latin words get
a rough phonetic transliteration, numbers become words.
"""
from __future__ import annotations

import re

WORDS = {
    "pr": "пи ар", "prs": "пи ары", "ci": "си ай", "cd": "си ди", "ci/cd": "си ай си ди",
    "github": "гитхаб", "gitlab": "гитлаб", "git": "гит", "main": "мейн", "master": "мастер",
    "merge": "мёрдж", "merged": "смёржен", "commit": "коммит", "commits": "коммиты", "push": "пуш", "pull": "пулл",
    "request": "реквест", "branch": "ветка", "rebase": "ребейз", "issue": "ишью", "issues": "ишьюс",
    "phoecord": "фикорд", "phoenix": "феникс", "discord": "дискорд", "telegram": "телеграм", "claude": "клод",
    "code": "код", "haiku": "хайку", "sonnet": "соннет", "opus": "опус", "anthropic": "антропик",
    "python": "пайтон", "rust": "раст", "cargo": "карго", "node": "нод", "bun": "бан", "npm": "эн пи эм",
    "build": "билд", "deploy": "деплой", "release": "релиз", "bug": "баг", "fix": "фикс", "test": "тест",
    "tests": "тесты", "api": "апи", "ok": "окей", "okay": "окей", "ai": "эй ай", "id": "айди", "ui": "ю ай",
    "valorant": "валорант", "windows": "виндоус", "linux": "линукс", "macos": "мак ос", "mac": "мак",
    "json": "джейсон", "url": "урл", "log": "лог", "logs": "логи", "plugin": "плагин", "plugins": "плагины",
    "agent": "агент", "session": "сессия", "server": "сервер", "bot": "бот", "chat": "чат", "vs": "против",
    "the": "зе", "and": "энд", "of": "оф", "to": "ту", "for": "фор", "nanda": "нанда", "ken": "кен",
    "canary": "канари", "stable": "стейбл", "wiki": "вики", "faq": "фак", "changelog": "чейнджлог",
    "midnight": "миднайт", "vencord": "венкорд", "gpu": "джи пи ю", "cpu": "си пи ю", "ram": "рам",
    "usrbg": "ю эс ар би джи", "lol": "лол", "wtf": "вэ тэ эф", "pc": "пи си", "tts": "ти ти эс",
}
LETTERS = {
    "a": "эй", "b": "би", "c": "си", "d": "ди", "e": "и", "f": "эф", "g": "джи", "h": "эйч", "i": "ай", "j": "джей",
    "k": "кей", "l": "эл", "m": "эм", "n": "эн", "o": "оу", "p": "пи", "q": "кью", "r": "ар", "s": "эс", "t": "ти",
    "u": "ю", "v": "ви", "w": "дабл ю", "x": "экс", "y": "уай", "z": "зед",
}
# rough English-ish -> Russian letters, longest first
TRANSLIT = [
    ("tion", "шн"), ("sh", "ш"), ("ch", "ч"), ("th", "т"), ("ph", "ф"), ("ck", "к"), ("qu", "кв"), ("oo", "у"),
    ("ee", "и"), ("ea", "и"), ("ou", "ау"), ("ow", "оу"), ("ai", "эй"), ("ay", "эй"), ("oy", "ой"), ("kh", "х"),
    ("zh", "ж"), ("ts", "ц"), ("ya", "я"), ("yu", "ю"), ("yo", "ё"),
    ("a", "а"), ("b", "б"), ("c", "к"), ("d", "д"), ("e", "е"), ("f", "ф"), ("g", "г"), ("h", "х"), ("i", "и"),
    ("j", "дж"), ("k", "к"), ("l", "л"), ("m", "м"), ("n", "н"), ("o", "о"), ("p", "п"), ("q", "к"), ("r", "р"),
    ("s", "с"), ("t", "т"), ("u", "у"), ("v", "в"), ("w", "в"), ("x", "кс"), ("y", "и"), ("z", "з"),
]
SYMBOLS = {"%": " процентов", "+": " плюс ", "&": " и ", "#": " номер ", "@": " собака ", "=": " равно ",
           "/": " ", "\\": " ", "_": " ", "*": " ", "~": " примерно "}

_LAT = re.compile(r"[A-Za-z][A-Za-z0-9'/-]*[A-Za-z0-9]|[A-Za-z]")
_NUM = re.compile(r"\d+(?:[.,]\d+)*")


def _translit(word: str) -> str:
    w, out, i = word.lower(), [], 0
    while i < len(w):
        for src, dst in TRANSLIT:
            if w.startswith(src, i):
                out.append(dst)
                i += len(src)
                break
        else:
            out.append(w[i] if not w[i].isalpha() else "")
            i += 1
    s = "".join(out)
    return s[:-1] if len(s) > 2 and s.endswith("е") and w.endswith("e") else s  # silent final e: "merge"


def _latin(m: re.Match) -> str:
    word = m.group(0)
    key = word.lower()
    if key in WORDS:
        return WORDS[key]
    parts = re.split(r"[-/]", word)
    if len(parts) > 1:
        return " ".join(_latin(re.match(r".+", p)) for p in parts if p)
    if word.isupper() and len(word) <= 5 or len(word) == 1:
        return " ".join(LETTERS.get(ch.lower(), ch) for ch in word if ch.isalpha())
    # CamelCase -> parts (PhoeCord handled above; e.g. "QuestMaster")
    camel = re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+", word)
    if len(camel) > 1:
        return " ".join(WORDS.get(c.lower()) or (" ".join(LETTERS.get(ch.lower(), ch) for ch in c)
                                                 if c.isupper() else _translit(c)) for c in camel)
    return _translit(word)


def _number(m: re.Match) -> str:
    from num2words import num2words

    s = m.group(0)
    if re.fullmatch(r"\d+[.,]\d+", s) and len(s.split(".")[-1].split(",")[-1]) <= 2 and "," in s:
        a, b = re.split(r"[.,]", s)
        return f"{num2words(int(a), lang='ru')} и {num2words(int(b), lang='ru')}"
    parts = re.split(r"[.,]", s)
    if len(parts) > 1:  # versions, dates, decimals: read each part
        return " точка ".join(num2words(int(p), lang="ru") for p in parts if p)
    return num2words(int(s), lang="ru") if len(s) <= 12 else " ".join(num2words(int(d), lang="ru") for d in s)


def speakable(text: str) -> str:
    text = _NUM.sub(lambda m: " " + _number(m) + " ", text)
    text = _LAT.sub(_latin, text)
    for k, v in SYMBOLS.items():
        text = text.replace(k, v)
    text = re.sub(r"\s+", " ", text)
    return re.sub(r"\s+([,.!?:;])", r"\1", text).strip()

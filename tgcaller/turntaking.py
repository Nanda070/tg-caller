"""Text heuristics for turn-taking on a phone call (no prosody available, only the transcript).

    normalize("Mm-hmm.")        -> "Угу."          (GigaAM sometimes writes short Russian interjections in English)
    is_filler("угу")            -> True            (a lone backchannel: not worth an answer unless we asked)
    looks_unfinished("я думаю, что") -> True       (wait longer before answering: he is mid-thought)
    goodbye("дай отбой мне")    -> "command"       (end the call), "bye" for a plain goodbye, "" otherwise
"""
from __future__ import annotations

import re

# --- interjections the recognizer writes in English (or garbles) -> what was said ----------------------------
_EN_FILLERS = [
    (r"m+-?h+m+|mhm+|hmm+|hm+|uh-?huh|um+-?hum+|mm+", "Угу"),
    (r"aha+|ah-?ha+|a-?ha", "Ага"),
    (r"uh+|um+|er+|erm+|ah+|oh+", "Э"),
    (r"hello|hallo|allo|alo", "Алло"),
    (r"okay|ok|o\.?k\.?", "Окей"),
    (r"yeah|yep|yes|yup", "Да"),
    (r"no|nope", "Не"),
    (r"bye-?bye|bye|bai|buy", "Пока"),
    (r"good ?bye", "Пока"),
    (r"(?:a |ah |uh |nu |well )?(?:bad ?boy|bye ?boy|by ?by|bye ?bye|buy ?buy|bai ?bai)", "Ну, бай-бай"),
    (r"thanks|thank you", "Спасибо"),
]
_EN_RE = [(re.compile(rf"^\s*(?:{p})\s*[.!?,…]*\s*$", re.I), ru) for p, ru in _EN_FILLERS]

FILLERS = {
    "угу", "ага", "ну", "мм", "ммм", "хм", "э", "эм", "а", "да", "ок", "окей", "ясно", "понятно", "понял", "поняла",
    "ну да", "ну ок", "да да", "ага ага", "угу угу", "ну угу", "так", "ладно", "лан", "хорошо", "алло", "ну-ну",
    "да-да", "ага-ага", "угу-угу", "мгм", "ммм ага", "ага ну", "ну ага", "ой",
}

# a phrase ending with one of these is not over, whatever punctuation the recognizer put after it
_TRAILING = {
    "и", "а", "но", "или", "что", "чтобы", "чтоб", "потому", "поэтому", "типа", "короче", "в", "во", "на", "с", "со",
    "к", "ко", "по", "за", "из", "от", "до", "у", "о", "об", "про", "для", "без", "при", "через", "над", "под",
    "если", "когда", "который", "которая", "которое", "которые", "ли", "бы", "не", "ни", "типо", "либо", "зато",
    "хотя", "чем", "мол", "эм", "э", "мм", "сначала", "затем", "кстати", "значит", "слушай", "смотри",
}
# these end a phrase only when the recognizer did not put . ! ? after them ("это тоже." is finished)
_WEAK = {"то", "вот", "ну", "это", "там", "просто", "так", "же", "уже", "ещё", "еще", "тоже", "также", "как", "где",
         "куда", "откуда", "почему", "зачем", "потом", "давай", "можешь", "надо", "нужно", "хочу", "хотел", "хотела",
         "думаю", "кажется", "скажем", "например", "блин", "пока"}
_TAIL2 = {"в общем", "то есть", "так что", "потому что", "для того", "дело в", "и вот", "а вот", "но вот", "и ещё",
          "и еще", "а ещё", "а еще", "как бы", "так вот"}

_WORD = re.compile(r"[а-яёa-z]+(?:-[а-яёa-z]+)?", re.I)


def normalize(text: str) -> str:
    """Map English-written/garbled interjections to Russian; leave everything else as is."""
    t = (text or "").strip()
    for rx, ru in _EN_RE:
        if rx.match(t):
            return ru + ("?" if t.endswith("?") else ".")
    return t


def _words(text: str) -> list[str]:
    return [w.lower() for w in _WORD.findall(text or "")]


def is_filler(text: str) -> bool:
    """Only a backchannel / hesitation ("угу", "ага, понял", "ну да"): nothing to answer by itself."""
    ws = _words(normalize(text))
    if not ws or len(ws) > 3:
        return not ws
    return " ".join(ws) in FILLERS or all(w in FILLERS for w in ws)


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
    if len(ws) >= 2 and " ".join(ws[-2:]) in _TAIL2:
        return True
    last = ws[-1]
    if last in _TRAILING:
        return True
    if t[-1] in ".!?":
        return False
    # no punctuation: a hanging function word means more is coming; a content word is treated as finished
    return last in _WEAK and not goodbye(t)


_HANGUP_CMD = re.compile(
    r"(?<!не )\b(?:дай|давай|давайте)\s+отбой|(?<!не )\b(?:клади|положи|ложи|бросай|сбрасывай|сбрось|кидай)\s+трубку"
    r"|(?<!не )\bотключайся|(?<!не )\bотбой\b|(?<!не )\bзаканчива(?:ем|й)\s+(?:звонок|разговор)"
    r"|(?<!не )\bвешай\s+трубку|(?<!не )\bповесь\s+трубку|(?<!не )\bзавершай\s+звонок|(?<!не )\bзаверши\s+звонок",
    re.I)
_BYE_WORDS = {"пока", "бай", "бай-бай", "покеда", "давай", "всё", "все", "до", "связи", "свидания", "созвонимся",
              "ну", "ладно", "лан", "ок", "окей", "тогда", "спасибо", "а", "ага", "угу", "давайте", "пока-пока",
              "увидимся", "удачи", "бывай", "чао", "спишемся", "завтра", "до завтра", "всего", "доброго"}
_BYE_CORE = {"пока", "бай", "бай-бай", "покеда", "пока-пока", "свидания", "созвонимся", "бывай", "чао", "спишемся",
             "увидимся", "связи"}


def goodbye(text: str) -> str:
    """'command' (asked to hang up), 'bye' (the whole utterance is a farewell), or ''."""
    t = normalize(text)
    if _HANGUP_CMD.search(t.lower()):
        return "command"
    ws = _words(t)
    if not ws or len(ws) > 6:
        return ""
    if any(w in _BYE_CORE for w in ws) and all(w in _BYE_WORDS for w in ws):
        return "bye"
    return ""


_STOP = re.compile(r"\bнет[,.!\s-]+нет\b|\b(?:стоп|стой|подожди|погоди|подожд[иё]те|погодите|заткнись|замолчи|хватит|тихо|харэ|хорош|"
                   r"секунду|сек|слушай сюда|wait|stop)\b", re.I)


def is_stop(text: str) -> bool:
    """He wants the bot to shut up right now ("стоп", "подожди", "заткнись", ...)."""
    return bool(_STOP.search(normalize(text)))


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

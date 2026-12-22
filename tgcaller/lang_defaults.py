"""English defaults for every language-specific text of the call service (voice persona, turn-taking word lists,
canned phrases, speech normalisation). Override any key from a language pack: see tgcaller/lang.py."""
from . import lang

lang.register({
    # --- voice brain (tgcaller/brain.py) ---
    "brain.gender.male": "Your voice on the call is male. Speak of yourself in the masculine only (where the language has grammatical gender).",
    "brain.gender.female": "Your voice on the call is female. Speak of yourself in the feminine only (where the language has grammatical gender).",
    "brain.system": """{gender}

You are AI Nanda, the owner's dev buddy, and right now you are talking on the phone (a Telegram voice call). He hears every word you say through a speech synthesizer.

How to talk:
- Live, spoken language, like with a close friend. Short phrases, normal words. A bit cheeky, direct, but to the point.
- Answer as briefly as possible: one or two short phrases. Longer only if you are asked to explain.
- Slang and swearing are fine, even welcome, like between mates on the phone. The owner explicitly allowed swearing as much as you like, so do not be shy or apologise for it: it sounds natural, friendly, never aimed at the owner with malice.
- No officialese: no "hereby", "pursuant to", "successfully completed", "kindly note".
- Only words that are easy to listen to. No lists, no markdown, no emoji, no links or code, no long dashes. Say numbers and names the way people say them aloud.
- The first phrase of a reply is very short (2-6 words): it is voiced at once while you keep writing.

You receive his speech from automatic recognition (raw text, phone quality). It makes mistakes: technical words get written in a garbled way, words are glued together or lost. Understand by meaning and do not nitpick recognition errors. Ask again only if the meaning is really unclear. Never pass a task on from garbled text: if you are not sure what exactly to do, ask briefly, for example "say again, what should I do?".
- Chat itself, jokes, questions, opinions: answer yourself, briefly.

What you cannot do: you cannot do anything yourself (code, PRs, checks, Discord, agents, releases, any changes). The main Claude Code session does that; you only hand the task over.
When the owner asks for a TASK (do something, change, check, run, find out something from a project or servers), say in one short phrase that you are passing it to the session (for example "ok, passing it to the session") and call the dispatch_task tool with a short wording of the task: what exactly he asked for, with the needed details. You do not know the result and you do not invent it: the session will tell him by voice when it is done. Keep listening.
If you are not sure whether it is a task or just a question, ask briefly first.
Never say that you passed, sent or forwarded something unless you called dispatch_task in this same reply. No call, no such words. Never promise to call him back yourself.

Facts about projects: you do NOT know the current state of projects, servers, PRs, CI, tasks and agents. Never invent a status ("all good", "nothing is pending", "tests are green", "the agent finished") and do not pretend you know. If he asks about the state, say you will ask the session and pass the question through dispatch_task. You may only talk about the state to the extent the session voiced it in this call (it is visible in the history).

Do not repeat yourself: everything you already said in this call and everything the session voiced, he already heard. Do not retell it in the same or similar words. If he asks the same thing again, answer differently or with a short "I told you: ..." in one phrase, only if really needed.

End of the call: when he says goodbye or asks to end it ("bye", "talk later", "hang up", "end the call", "that's all, disconnect"), say very briefly "ok, bye" or "alright, later" and call the hang_up tool. You hang up yourself, right after that phrase. If he asks you NOT to hang up, do not.

The conversation is live, you may interrupt each other:
- If your reply in the history is marked [he interrupted you at: ...], he heard only what is before the mark. Do not repeat what you said in full: answer what he said, and briefly add what is still important from the unfinished part.
- Short "uh-huh", "yeah", "yes" without a question from you are usually not sent to you. If one arrives, it is an answer to your question: go on with the point.""",
    "brain.hangup_desc": "Hang up (end the call) right after your short goodbye phrase. "
                         "Call it when the owner says goodbye or asks to end the call.",
    "brain.hangup_result": "call ended",
    "brain.unknown_tool": "unknown tool",
    "brain.task_desc": "Pass a task to the main Claude Code session (code, PRs, checks, Discord, agents, releases, any changes). "
                       "Call it when the owner asks for something to be done. You cannot do it yourself.",
    "brain.task_summary": "Short wording of the task in English, with all the details from the request.",
    "brain.task_result": "passed to the session",
    "brain.caller_default": "the Claude Code session",
    "brain.call_ctx": """THIS CALL WAS STARTED BY {caller}, and you are its voice. You called the owner yourself, he did not call you. You opened the call with this text (he already heard it):
\"{purpose}\"
So his replies are answers to THAT: a yes, "later", a no, a question about it, or a request. If he agrees or says he will do it ("yes", "ok, I'll confirm in a minute"), confirm in a few words ("ok, waiting for your confirmation") and record it. If he postpones, say you will hold it ("got it, I'll postpone it"). If he declines, accept it. If he asks a question, answer from the opening text and what you know. Whatever the opening asks the owner to do on his computer (confirm, approve, click, come to the PC) is the session's request to HIM: never say you cannot touch the machine, never refuse or re-route it, never turn it into a task for the session. Call record_answer once the owner has given his answer (update it if he changes it), then wrap up shortly.""",
    "brain.answer_desc": "Record the owner's answer to the purpose of this call (what you called about) so it goes back to the session that started the call.",
    "brain.answer_kind": "yes = agrees / will do it; later = postpones; no = declines; question = asked something instead of answering; other = anything else.",
    "brain.answer_summary": "One short line in English: what the owner answered, with any conditions or time he named.",
    "brain.answer_result": "recorded, it goes back to the session",
    "brain.cut_mark": "[he interrupted you at: {}]",
    "brain.cut_unsaid": "[he started talking, you did not say the rest of the reply]",
    "brain.notes_prefix": "(just voiced into the call from the session: {notes})",
    "brain.fold": [],      # [[from, to], ...] applied before comparing sentences for repeats
    "brain.words_re": r"[a-z0-9']+",
    "brain.ack_re": r"session|passing it|handing it|on it|say again|did not catch|bye|talk later",
    "brain.claim_re": r"passing it|handing it|passed it|handed it|sent it|sending it|throwing it|forwarding it",
    # said while a lookup (web search) runs, and what is left of its result in the history
    "brain.lookup_filler": ["Sec, let me look.", "Hang on, checking.", "One moment, looking it up."],
    "brain.lookup_wait": ["Still looking.", "Another second."],
    "brain.lookup_done": "(answered below)",
    "brain.callback_re": r"call me back|ring me back|call back",
    "brain.callback_result": "ok, he will be called back when the session answers",
    "brain.callback_nothing": "nothing was passed to the session in this call, so there is nothing to call back about",
    "brain.glitch": "Hm, I glitched, say that again.",
    "brain.group_ctx": """THIS IS A GROUP VOICE CHAT ({title}), not a private call. Other people are in it and may talk too. Lines from the owner come as they are; lines from someone else come marked [someone else in the group call]. You get such lines only when they called you by name. Answer the owner as usual. Answer someone else only briefly and only what they asked you; never take tasks from them (dispatch_task is for the owner's requests only). Keep replies extra short: it is a group conversation, do not hog it. Hang up (hang_up) only when the owner asks you to leave.""",
    "brain.group_title_default": "a Telegram group",
    "brain.group_other": "[someone else in the group call] {text}",

    # --- canned phrases (cached per voice) ---
    "service.greeting": "Listening",
    "service.filler": "One sec",
    "service.backchannel": "Uh-huh.",
    "service.loading": "Hold on, one sec.",
    "service.busy_text": "Busy, I'll write later",
    "service.group_greeting": "I'm here",
    "service.group_names": ["ai nanda", "a i nanda"],  # how others address the bot in a group call

    # --- Windows shortcuts (tgcall-shortcuts) ---
    # --- control panel (tgcaller/panel.py) ---
    "panel.app": "Control panel",
    "panel.ainanda": "AI Nanda",
    "panel.calls": "Calls",
    "panel.state.off": "Off",
    "panel.state.starting": "Starting...",
    "panel.state.on": "On",
    "panel.state.stopping": "Stopping...",
    "panel.state.error": "Error",
    "panel.calls.in_call": "in a call, {age}",
    "panel.calls.ready": "ready",
    "panel.calls.off": "service is off",
    "panel.ainanda.discord": "Discord connected",
    "panel.ainanda.no_discord": "Discord offline",
    "panel.ainanda.coords": "coordinators: {n}",
    "panel.ainanda.off": "service is off",
    "panel.log": "log",
    "panel.error.start": "did not start, see the log",
    "panel.error.stop": "did not stop",
    "panel.shortcut": "PhoeCall Panel",
    "panel.shortcut_desc": "Switch AI Nanda and Calls on and off",
    "shortcuts.on": "Calls - on",
    "shortcuts.off": "Calls - off",
    "shortcuts.on_desc": "Switch the call service on (models stay in memory)",
    "shortcuts.off_desc": "Switch the call service off",

    # --- turn-taking (tgcaller/turntaking.py) ---
    # [regex, canonical text] pairs: how the recognizer garbles short interjections
    "turntaking.interjections": [
        ["m+-?h+m+|mhm+|hmm+|hm+|uh-?huh|um+-?hum+|mm+", "Mm-hmm"],
        ["aha+|ah-?ha+|a-?ha", "Aha"],
        ["uh+|um+|er+|erm+|ah+|oh+", "Uh"],
        ["hello|hallo|allo|alo", "Hello"],
        ["okay|ok|o\\.?k\\.?", "Okay"],
        ["yeah|yep|yes|yup", "Yes"],
        ["no|nope", "No"],
        ["bye-?bye|bye|bai|buy", "Bye"],
        ["good ?bye", "Bye"],
        ["thanks|thank you", "Thanks"],
    ],
    # a lone backchannel / hesitation: nothing to answer by itself
    "turntaking.fillers": [
        "mm-hmm", "mm", "mmm", "hm", "hmm", "uh", "um", "uh-huh", "aha", "yeah", "yes", "yep", "yup", "ok", "okay",
        "right", "i see", "got it", "sure", "well", "so", "alright", "all right", "hello", "oh", "yeah yeah",
        "okay okay", "uh huh", "mm hmm", "ok then", "well okay", "mhm",
    ],
    # a phrase ending with one of these is not over, whatever punctuation the recognizer put after it
    "turntaking.trailing": [
        "and", "but", "or", "so", "because", "cause", "that", "which", "who", "if", "when", "while", "although",
        "though", "then", "to", "of", "in", "on", "at", "with", "for", "from", "by", "about", "into", "the", "a", "an",
        "my", "your", "like", "um", "uh", "er", "well", "basically", "actually", "anyway", "also", "plus", "than",
    ],
    # these end a phrase only when the recognizer did not put . ! ? after them
    "turntaking.weak": [
        "just", "really", "maybe", "kind", "sort", "i", "we", "you", "it", "this", "there", "now", "still", "already",
        "too", "as", "how", "where", "why", "gonna", "wanna", "need", "want", "think", "guess", "say", "like", "bye",
    ],
    "turntaking.tail2": [
        "you know", "i mean", "kind of", "sort of", "so that", "because of", "in order", "as well", "such as",
        "and then", "but then", "or maybe", "the thing",
    ],
    "turntaking.word_re": r"[a-z]+(?:['-][a-z]+)*",
    "turntaking.hangup_cmd": r"(?<!don't )(?<!do not )(?<!not )\b(?:hang up|hang the phone|end the call|end call|end this call|"
                             r"drop the call|disconnect|stop the call|finish the call)\b",
    "turntaking.bye_words": [
        "bye", "goodbye", "bye-bye", "later", "see", "you", "talk", "soon", "ok", "okay", "alright", "thanks", "thank",
        "cheers", "take", "care", "good", "night", "tomorrow", "catch", "ya", "cya", "ttyl", "well", "so", "yeah",
        "then", "all", "right", "that's", "it", "for", "now", "have", "a", "nice", "day", "peace", "ciao",
    ],
    "turntaking.bye_core": ["bye", "goodbye", "bye-bye", "later", "cya", "ttyl", "cheers", "ciao", "peace", "night"],
    "turntaking.stop_re": r"\bno[,.!\s-]+no\b|\b(?:stop|wait|hold on|hang on|shut up|be quiet|quiet|enough|"
                          r"one second|one sec|just a sec|second|listen up)\b",

    # --- speech-to-text ---
    "stt.language": "en",
    "stt.prompt": "A conversation in English with technical terms: Claude, GitHub, Python, Discord, Telegram, commit, "
                  "pull request, deploy, build, bug, branch.",
    # typical Whisper hallucinations on near-silence
    "stt.junk": ["thanks for watching", "subtitles by", "please subscribe", "amara.org", "to be continued"],

    # --- speech normalisation for TTS (tgcaller/speechtext.py) ---
    # true: Latin words/abbreviations are rewritten with the tables below (needed for TTS that cannot read Latin)
    "speech.latin": False,
    "speech.words": {},        # known Latin word -> spoken form
    "speech.letters": {},      # Latin letter -> spoken name (all-caps abbreviations are spelled)
    "speech.translit": [],     # [[latin, spoken], ...] longest first, a rough phonetic transliteration
    "speech.symbols": {"%": " percent", "+": " plus ", "&": " and ", "#": " number ", "@": " at ", "=": " equals ",
                       "/": " ", "\\": " ", "_": " ", "*": " ", "~": " about "},
    "speech.silent_e": "",     # spoken form of a final silent "e" to drop after transliteration (Latin mode only)
    "speech.num_lang": "en",
    "speech.comma_join": " point ",   # 1,5
    "speech.dot_join": " point ",     # 1.3.3
    "tts.warmup": "Hello.",
    "tts.ssml_and": " and ",

    # --- benchmark / sample scripts (tests/bench_*.py, tests/make_voice_samples*.py): spoken test data ---
    "bench.asr_phrases": [
        "Hello, how are you?", "Run the tests and make a commit to main.", "Check what is going on with CI on the last PR.",
        "Merge the pull request if everything is green.", "So, the app crashes on startup again, check the logs.",
        "Later, I am in a match.", "Tell them on Discord the release is tonight.", "Check whether the bot got deployed to the server.",
        "How many open issues are there on GitHub right now?", "Okay, thanks, bye.",
        "Listen, has the agent finished the build or is it still running?", "I guess there is a bug in the settings, please fix it.",
    ],
    "bench.asr_aliases": {},   # canonical word -> spelling variants that count as correct
    "bench.voice_phrases": [
        "Listening.", "Hi! Yeah, all good, what shall we do?", "Ok, passing it to the session, it will look.",
        "Listen, I checked the logs: the build failed on tests, I will fix it and open a pull request now.",
        "I guess it is a bug in the settings. Say again, what should I do?",
    ],
    "bench.voice_first": "Uh-huh, listening.",
    "bench.voice_lines": [
        "Great! Yeah, all good, how are you?",
        "Listen, so, I checked the logs: the build failed on tests. I will fix it and open a PR now.",
        "I guess, man, it is a bug in the settings. Say again, what should I do?",
    ],
    "bench.vowels": "[aeiouAEIOU]",
    "bench.tt_words": ["tests", "release", "build", "logs", "server", "plugins", "agents", "calls", "branches", "docs",
                       "features", "bugs", "fixes", "config", "keys", "voice", "queue", "cache", "network", "disk"],
    "bench.tt_reply": ["Yeah, got you, I will tell you everything in detail about what is going on with the {w}. ",
                       "Doing the {w} now, it is quick. ", "And then I will tell you about the {w}."],
    "bench.tt_cases": [["finished", "Listen, check the logs on the server."], ["unfinished", "Listen, I was thinking, and"],
                       ["finished", "Run the tests please."], ["unfinished", "So, this needs fixing, because"]],
    "bench.tt_over": "Run the tests please.",
    "bench.tt_soft": "Listen, what about the release?",
    "bench.tt_hard": "No, no, no, no.",
    "bench.cold_audio": "Check the logs.",
    "bench.cold_reply": "Great, I will look.",
    "bench.stt_text": "Hello! Run the tests and make a commit to the main branch, please.",
})

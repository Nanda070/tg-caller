# tg-caller

A Telegram voice/text bridge for [Claude Code](https://claude.com/claude-code). A **second Telegram account** (a userbot) calls you, or answers when you call it, talks to you in near-real time, and hands your spoken tasks to Claude Code sessions running on your PC.

- **Outgoing and incoming calls** through a userbot account (`py-tgcalls` + `ntgcalls`, Pyrogram fork).
- **Speech-to-text** with GigaAM v4 (Russian, with punctuation) via `onnx-asr`, on the GPU through DirectML or on the CPU; faster-whisper as a fallback.
- **Text-to-speech**, all local by default: Silero (v5 / v5_6 / CIS), Piper, Vosk; `edge-tts` (Microsoft cloud) as an option and fallback.
- **Natural turn-taking**: you can interrupt the bot (barge-in), it waits for you to finish a thought, it says "uh-huh" during long monologues, and hangs up when you say goodbye.
- **Fast mode**: a Claude Haiku "brain" answers on the phone in about 1.3 s after you stop talking, streamed sentence by sentence. Real work is forwarded to a Claude Code session as a `task`.
- **Claude Code channel plugin** (`channel/`): transcripts arrive in your session as channel messages; Claude answers with the `speak` tool.
- **AI Nanda** (`ainanda/`): an always-on service that serves a Discord bot and Telegram text, one persona shared with voice calls, and routes requests to the right *coordinator session* of each of your projects (see [docs/ainanda.md](docs/ainanda.md)). In chat it runs on Claude Sonnet and works like a call-center teammate: it checks live sessions, real chat history and the team's notes by itself, asks one clarifying question on a vague task, follows up on what it handed over, and reads the dev chat on its own every 15 minutes.
- **Sans** (`sans/`): a small REST-only Discord CLI for coordinator sessions that talk to a community (see [docs/sans.md](docs/sans.md)).

> **Language note.** Everything in the repository is English: code, docs, log messages and the built-in persona prompts. The *default speech models* are Russian (GigaAM STT, Silero TTS), because the project was built for Russian calls, and they are not multilingual; see [Languages](#languages) for how to run in English or another language.

> **Risk.** Automating a normal Telegram *user* account violates Telegram's Terms of Service. The account can be limited or banned. Use a **secondary account** (ideally not a brand-new number), do not call excessively, and never use your main account as the userbot. See [Risks](#risks).

## Contents

1. [Architecture](#architecture)
2. [Install (Windows)](#install-windows)
3. [Telegram setup](#telegram-setup)
4. [Usage](#usage)
5. [The service and its local API](#the-service-and-its-local-api)
6. [Claude Code channel plugin](#claude-code-channel-plugin)
7. [Configuration reference](#configuration-reference)
8. [Conversation: barge-in and end of turn](#conversation-barge-in-and-end-of-turn)
9. [Fast mode (Haiku)](#fast-mode-haiku)
10. [Performance and resource use](#performance-and-resource-use)
11. [Voices and models](#voices-and-models)
12. [Languages](#languages)
13. [AI Nanda and Sans](#ai-nanda-and-sans)
14. [Tests](#tests)
15. [Troubleshooting](#troubleshooting)
16. [Risks](#risks) · [Third-party licences](#third-party-licences) · [License](#license)

## Architecture

```mermaid
flowchart LR
  you([You: Telegram main account]) <-- voice call --> tg[(Telegram)]
  tg <--> serve
  subgraph pc [Your Windows PC]
    serve["tgcall-serve<br/>Pyrogram + py-tgcalls<br/>VAD, STT (GigaAM), TTS (Silero/Piper/edge)<br/>turn-taking, barge-in"]
    brain["Fast brain<br/>Claude Haiku (API key)"]
    chan["channel plugin (bun, MCP)"]
    cc["Claude Code session"]
    ain["ainanda-serve<br/>Discord gateway, hub, persona"]
    coord["Coordinator sessions<br/>(one per project)"]
    serve <--> brain
    serve -- "SSE /events, HTTP 127.0.0.1" --> chan --> cc
    serve -- "tg_text events / POST /message" --> ain
    ain <-- "SSE + HTTP 127.0.0.1" --> coord
  end
  ain <--> discord[(Discord)]
```

Two long-running processes, both local-only:

| Process | Package | Owns |
|:--|:--|:--|
| `tgcall-serve` | `tgcaller/` | the Telegram session file (only one process may hold it), calls, STT/TTS, local HTTP API |
| `ainanda-serve` | `ainanda/` | the Discord bot token, the persona, the coordinator hub; talks to `tgcall-serve` over HTTP only |

Both APIs bind to `127.0.0.1` on a random port; the port and a bearer token are written to `run/serve.json` / `run/ainanda.json` (gitignored).

## Install (Windows)

Requirements: Windows 10/11, [uv](https://docs.astral.sh/uv/), [ffmpeg](https://ffmpeg.org/) on `PATH` (`winget install Gyan.FFmpeg`), Python 3.11-3.12 (uv fetches it), [bun](https://bun.sh/) only for the Claude Code plugins. A DirectX 12 GPU (AMD/NVIDIA/Intel) is optional: it gives faster STT through DirectML; otherwise use `stt_device = "cpu"`.

```powershell
git clone https://github.com/Nanda070/tg-caller
cd tg-caller
uv sync
copy .env.example .env             # then fill it in
copy config.example.toml config.toml   # optional, defaults work without it
```

Only the Windows path is tested. Linux/macOS might work for the Telegram part (drop the DirectML wheel), but the shortcuts and autostart helpers are Windows-specific.

### Models (downloaded, not shipped)

`models/` is gitignored and **no model weights are in this repository**.

- **GigaAM v4 ONNX**: downloaded automatically on first start by `onnx-asr` (Hugging Face `istupakov/gigaam-v4-onnx`, ~1 GB). For the GPU a patched copy is written to `models/onnx-dml/` (DirectML does not support `Reshape allowzero=1`).
- **Silero**: download `v5_6_ru.pt` (and optionally `v5_ru.pt`, `v4_ru.pt`, `v5_cis_base_nostress.pt`) from <https://models.silero.ai/models/tts/ru/> into `models/silero/`.
- **Piper**: `ru_RU-<voice>-medium.onnx` and `.onnx.json` from Hugging Face `rhasspy/piper-voices` (`ru/ru_RU/<voice>/medium/`) into `models/piper/`.
- Missing voice file: the service logs it and falls back to `edge-tts` (cloud).

## Telegram setup

1. Log in to <https://my.telegram.org> with the **second** account → "API development tools" → create an app → note `api_id` and `api_hash`.
2. Put them into `.env`: `TG_API_ID`, `TG_API_HASH`, and `TG_TARGET` = the `@username` of your **main** account (the one you will be called on). Never commit `.env`.
3. On the **main** account: Settings → Privacy → Calls → allow calls from the second account (or "Everybody"), and add the second account to your contacts.
4. Sign in once with the second account (you type the phone number, code and 2FA password yourself):

```powershell
uv run tgcall-login
```

This creates `tgcaller.session`: **it is full access to that account**; it is gitignored, never share it.

## Usage

```powershell
uv run tgcall "Build finished"                       # call and read the text aloud
uv run tgcall "Text" --repeat 2 --voice edge:ru-RU-SvetlanaNeural --timeout 40
uv run tgcall --text-only "Just a message instead of a call"
uv run tgcall --dry-run "Check TTS without Telegram"
```

First test: `uv run tgcall --dry-run "test"`, then a real call, and answer on the main account.

Exit codes: `0` ok, `1` error, `2` not answered/declined, `3` not logged in (run `tgcall-login`) or the session is held by another process, `4` `.env` incomplete.

Only one process may hold the session file. While the service runs, `tgcall "text"` goes through it automatically.

## The service and its local API

```powershell
uv run tgcall-shortcuts --install    # Start-menu/desktop shortcuts "Calls - on" / "Calls - off" (no window, output in `run/serve.out`)
uv run tgcall-serve                  # run in a window; Ctrl+C stops
uv run tgcall-serve --resident       # keep models loaded (what the "on" shortcut does)
uv run tgcall-serve --lazy           # light mode: load models when a call starts, unload after
uv run tgcall-serve --stop           # stop a running service
```

Authentication: `Authorization: Bearer <token>`; port and token are in `run/serve.json` (a copy for the plugin goes to `~/.claude/channels/tgcall/serve.json`).

| Endpoint | Purpose |
|:--|:--|
| `POST /call {text, listen?, timeout?, repeat?, voice?, wait?}` | outgoing call; `listen:true` keeps it open for a conversation |
| `POST /say {text}` | speak into the current call (queued) |
| `POST /hangup` | hang up (a group call too) |
| `POST /group/join {chat}` | join the group voice chat of `chat` (id or `@username`); see [Group voice chats](#group-voice-chats) |
| `POST /group/leave` | leave the current group voice chat |
| `POST /warm {on}` | keep models loaded (`on:false` releases them in light mode) |
| `POST /shutdown` | stop the service |
| `GET /status` | busy?, current call (`direction: group` + `group: {chat, title, via, owner_present, participants}` in a group call), model loaded? |
| `POST /busy {on, notify?}` | busy mode: incoming calls are declined; `notify:true` sends a short text (`BUSY_TEXT`, at most once a minute) |
| `POST /message {text}` | send a text message to the target |
| `GET /events` | SSE: `call_started`, `transcript`, `reply`, `task`, `latency`, `call_ended`, `busy`, `incoming_declined`, `say_queued`, `barge_in`, `barge_latency`, `barge_resumed`, `barge_cut`, `merged`, `backchannel`, `tg_text`, `group_call_joined`, `group_call_left`, `group_call_skipped`, `group_transcript` |

**Incoming calls:** only calls from `TG_TARGET` are accepted (everything else is silently declined). After answering, the bot says a short greeting, then loops: record your voice → end of turn → GigaAM transcript → `transcript` event → answer (fast mode or `/say`) spoken with the local voice. If there is no answer for 6 s it says "one second" once.

### Group voice chats

The service also takes part in Telegram group voice chats (video chats in groups and supergroups) and in conference calls (Telegram's "group calls" started from a private chat), with the same voice loop as a private call (listen → GigaAM → brain → voice, same pause, voice and turn-taking).

- **When it joins.** Only for the owner (`TG_TARGET`, the same check as for private calls): the owner starts a voice chat in a group this account is in, invites this account into a running voice chat ("Invite to voice chat"), or sends this account a conference call invite. Anybody else starting or inviting is ignored. With `group_chats` set, only those groups count (ids like `-1001234567890` or `@usernames`); empty = any group. A session can also ask it to join: `POST /group/join {"chat": "@group"}` (the `group_chats` allowlist applies there too). The bot never starts a voice chat itself.
- **Who it answers.** Telegram sends one audio stream per speaker; the service mixes them for listening and checks who spoke each phrase (the participant list maps streams to users). The owner's phrases are answered as usual. Somebody else is answered only when the phrase names the bot (`group_names`, default from the language pack `service.group_names`), and the brain gets it marked as someone else's line; other people's talk is only published as `group_transcript`. Only the owner's voice can interrupt the bot (barge-in) or say "stop". In a conference call there is no participant list, so every voice counts as the owner's.
- **When it leaves.** The owner leaves the voice chat, the voice chat ends, the bot is removed, nobody talked for `group_idle_s` (default 10 min), `POST /group/leave` or `/hangup`, or the owner says goodbye (the brain hangs up as in a private call).
- **Events.** `call_started` (`direction: group`, `chat`), `group_call_joined {call_id, chat, title, via, owner_present}`, then the usual `transcript` / `reply` / `task`, and at the end `group_call_left {call_id, chat, reason, duration_s}` plus `call_ended` (with `chat`). Reasons: `owner_left`, `call_closed`, `removed`, `idle`, `api`, `bot_hangup`, `join_failed`. A join that did not happen (another call on, busy mode) is `group_call_skipped {chat, via, reason}`.
- **One call at a time.** While the bot is in a group call, a private call from the owner is declined as busy (`incoming_declined` with `reason: in_call`), the same as during any other call: hang up the group call first (say bye, or leave the voice chat). While a private call is on, a group voice chat is not joined (`group_call_skipped`). In busy mode group voice chats are not joined either.

## Control panel

A small dark window with two switches, **AI Nanda** and **Calls**: `pythonw -m tgcaller.panel` (or `uv run tgcall-panel`).
`python -m tgcaller.panel --install-shortcut` puts a "PhoeCall Panel" shortcut (with `assets/panel.ico`) on the Desktop and in
the Start menu; the name comes from the language pack (`panel.shortcut`).

*Screenshot (placeholder): a 360 px wide dark window, title on top, two rounded cards. Each card has the service name, a
coloured status dot with Off / Starting... / On / Stopping... / Error, a grey detail line (Calls: "ready" or "in a call, 1:15";
AI Nanda: "Discord connected, coordinators: 2"), a small "log" link and a rounded switch on the right that slides when clicked.*

Status comes from each service's own API (`run/serve.json`, `run/ainanda.json`, a 300 ms `GET /status`, polled every 1.5 s in a
background thread). Switching on starts the service detached and without a window (Calls through `cmd.exe` so it keeps real
std handles); switching off asks Calls to shut down cleanly and ends the AI Nanda process. The window position is remembered
in `run/panel.json`. Texts: `panel.*` keys of the language pack.

## Claude Code channel plugin

`channel/` is an MCP server (bun) that turns service events into Claude Code channel messages (`<channel source="tgcall" event="transcript" call_id=... seq=...>`). Besides transcripts you get `reply` (what the fast assistant said) and `task` (a spoken task, text starts with `TASK:`). Tools: `speak(text)`, `hangup()`, `call(text, listen?, timeout?)`, `busy(on, notify?)`, `status()`.

```powershell
claude plugin marketplace add C:\path\to\tg-caller
claude plugin install tgcall@tgcall-local
claude --dangerously-load-development-channels plugin:tgcall@tgcall-local
```

`--dangerously-load-development-channels` is required because this channel is not in Claude Code's official allowlist; it is a local development plugin. Start `tgcall-serve` first (the channel reconnects by itself if the service starts later). Without the plugin system: `claude mcp add --scope user tgcall -- bun run --cwd C:\path\to\tg-caller\channel --shell=bun --silent start` and start with `--dangerously-load-development-channels server:tgcall`.

## Configuration reference

Non-secret settings live in `config.toml` (optional; copy `config.example.toml`). Every key can be overridden by an environment variable or a `.env` line with the upper-case name (e.g. `TTS_RATE`). Priority: environment/`.env` > `config.toml` > defaults. Note: a `TTS_VOICE=` line in `.env` overrides `tts_voice` in `config.toml`; change the voice in one place.

Secrets are **only** in `.env`: `TG_API_ID`, `TG_API_HASH`, `TG_TARGET`, `ANTHROPIC_API_KEY` (optional), `BUSY_TEXT` (optional).

| Key | Default | Meaning |
|:--|:--|:--|
| `tts_voice` | `silero:aidar` | `engine:voice`: `silero:aidar/eugene/xenia/baya/kseniya` (v5_6), `silero5:...` (v5), `silerocis:dmitriy/roman/...`, `silero4:...`, `piper:ruslan/dmitri/denis/irina`, `edge:ru-RU-DmitryNeural` / `edge:ru-RU-SvetlanaNeural` (cloud) |
| `tts_rate` | `+0%` | speech rate for all engines (per voice: `[tts_rates]`) |
| `tts_pitch` | `+0Hz` | pitch, edge only |
| `stt_backend` | `onnx` | `onnx` (GigaAM via onnx-asr) or `faster-whisper` (CPU) |
| `stt_model` | `gigaam-v4-e2e-rnnt` | onnx-asr model: `gigaam-v4-e2e-rnnt`, `gigaam-v3-e2e-rnnt`, `gigaam-v4-e2e-ctc`, `whisper-turbo` |
| `stt_device` | `dml` | `dml` = GPU via DirectML (AMD too), `cpu`; falls back to CPU if the GPU fails |
| `models_resident` | `true` | keep STT+TTS loaded; in busy mode STT is unloaded (frees VRAM for a game). `false` = light mode |
| `unload_after_s` | `90` | light mode: unload models this long after a call |
| `early_stt_s` | `0.2` | pause after which an early transcript is made and the brain starts thinking (held until the phrase really ends). `0` = off |
| `whisper_model` / `whisper_threads` | `small` / `8` | faster-whisper model / CPU threads (fallback or chosen backend) |
| `silence_s` | `1.1` | pause that ends a turn after a finished-looking phrase |
| `eot_unfinished_s` | `1.9` | pause for a phrase that looks cut off ("and", "that", "like", trailing comma) |
| `max_utt_s` | `30` | long monologue is cut into pieces, but answered once when you really stop |
| `min_rms` | `350` | minimum level for speech to start (raise it in noisy rooms) |
| `barge_in` | `true` | your voice stops the bot |
| `barge_min_s` / `barge_min_rms` | `0.12` / `500` | how much of your voice over the bot counts as barge-in / level for it |
| `barge_soft_max_s` | `0.7` | after you start, the current chunk plays at most this long |
| `barge_hard_s` | `1.0` | talking over the bot this long (or saying "stop", "no, no", "wait", "shut up") stops it mid-word |
| `barge_resume_s` | `1.0` | noise without words or one "mm-hmm": the bot resumes after this much silence |
| `backchannel_after_s` | `25` | monologue longer than this: quiet "uh-huh" in a pause; `0` = never |
| `hangup_on_goodbye` | `true` | "bye", "hang up": short goodbye, then the bot hangs up |
| `persona_gender` | `auto` | grammatical gender the bot uses about itself: `auto` (from the voice), `male`, `female` |
| `lang_pack` | (empty) | file or directory of TOML files overriding the English prompt / word-list texts, see [Languages](#languages) |
| `fast_mode` | `auto` | `auto`: on if `ANTHROPIC_API_KEY` is set; `off` |
| `brain_model` / `brain_max_tokens` | `claude-haiku-5-5` / `220` | fast-assistant model and reply cap |
| `[tts_rates]` | | per-voice rate table, e.g. `"silero:eugene" = "-5%"` |
| `busy_text`, `busy_notify` | | see `/busy` |
| `group_calls` | `true` | join the owner's group voice chats / conference calls, see [Group voice chats](#group-voice-chats) |
| `group_chats` | `[]` | allowlist of groups (ids or `@usernames`; env: comma-separated); empty = any group the owner starts the call in or invites the bot to |
| `group_idle_s` | `600` | leave a group call after this long with nobody talking |
| `group_names` | `[]` | names that address the bot in a group call (case and punctuation ignored); empty = language pack `service.group_names` |

AI Nanda settings: `ainanda.toml` (copy `ainanda.example.toml`); Sans: `sans.toml` (copy `sans.example.toml`). See the docs. `ainanda-serve` warns clearly if `ainanda.toml` is missing, and `AINANDA_CONFIG` / `SANS_CONFIG` point to a different file. All three local config files are gitignored because they hold your personal ids and paths.

## Conversation: barge-in and end of turn

The call behaves like a live conversation (fast mode):

- **The bot always listens**, also while it speaks: Telegram does not echo our own voice, so incoming audio is you. Words spoken over the bot are not lost.
- **You can interrupt.** Replies are cut into chunks at commas (~1-2 s of speech). When your voice is detected (`barge_min_s`, ~0.12 s, louder than `barge_min_rms`) the current chunk plays at most `barge_soft_max_s` longer and the rest is held. While you speak over it, your words are transcribed every ~0.3 s: "stop", "no, no", "wait", "enough", "shut up" silence it mid-word, and so does talking over it longer than `barge_hard_s`. If you said real words the bot does not continue the old answer but replies to you; after noise or a lone "mm-hmm" it resumes after `barge_resume_s` of silence. It never starts a new chunk while you talk.
- **The bot does not interrupt you.** The *text* decides the end of turn: at a 0.2 s pause the phrase is transcribed early; if it looks finished the answer follows after `silence_s`, if it ends on a conjunction/preposition/comma/ellipsis the bot waits `eot_unfinished_s`. If you continue while the answer is still thinking (no sound yet) it is cancelled and both parts are merged. A long monologue (`max_utt_s`) is not interrupted by answers.
- **Back-channelling.** After `backchannel_after_s` of monologue the bot may quietly say "uh-huh" in a short pause. Recognizer artefacts like "Mm-hmm" are mapped to one canonical spelling (language pack); a lone filler without a question from the bot is not sent to the assistant.
- **End of call.** Goodbyes ("bye", "hang up", "that's all") → short goodbye and the bot hangs up (`call_ended` with `reason: bot_hangup`). "Don't hang up" does not count.
- **The assistant** speaks in the gender of the voice, never invents project state (it asks the session), does not repeat what it or the session already said in the call (near-duplicates are filtered in code).

Extra events in `/events`: `barge_in` (`mode: soft|hard`), `barge_latency` (`stop_ms`), `barge_resumed`, `barge_cut`, `merged`, `backchannel`; `transcript` carries `pause_s` and `filler: true` for unanswered fillers.

## Fast mode (Haiku)

With `ANTHROPIC_API_KEY` in `.env` the service answers by itself: the transcript goes to Claude Haiku (`claude-haiku-5-5`, no thinking), the answer is streamed, and every finished sentence is spoken while the model writes the next. The assistant does nothing itself: when you ask for real work (code, PRs, checks, a release) it says it is passing the task on and emits a `task` event to your Claude Code session, which answers by voice via `speak` when done. Conversation memory lasts for the call only. Without a key fast mode is off and answers come only from `/say`.

Cost: per-token pricing, see <https://www.anthropic.com/pricing>. A turn is a couple of hundred input tokens plus a dozen or two output tokens, so a minute of conversation costs a fraction of a cent.

`tgcall.log` records per turn: STT time, first model token, first-sentence TTS ready and `LATENCY end of speech -> first sound`; the `latency` event carries the same number.

## Performance and resource use

Measured on a Ryzen 5 7600, RX 6700 XT, 32 GB RAM.

- **End of speech → first sound:** mean **1.27 s** with the former 0.5 s pause (`tests/bench_pipeline.py`, 8 phrases, real Haiku, GigaAM on GPU, Silero); previously 5-12 s in live calls. With today's defaults (`silence_s` 1.1 / 1.9 s, chosen so the bot stops barging into pauses): finished phrase → first sound 1.13-1.22 s, unfinished 1.94-2.02 s, plus Haiku ~0.6 s (partly hidden because it starts thinking at a 0.2 s pause). Barge-in is noticed after ~0.12 s; "stop" silences the bot ~0.6 s after the word starts.

| Stage | Before | Now |
|:--|--:|--:|
| waiting for silence | 0.65 s | 0.2 s early start (end-of-turn thresholds above) |
| transcribing a 3-4 s phrase | 2.7-10 s (Whisper medium, CPU) | 0.13-0.2 s (GigaAM v4) |
| Haiku to first token | ~0.6 s | ~0.6 s (overlaps the pause) |
| first-sentence voice | 1.1-2 s (edge-tts, cloud) | 0.03-0.1 s (Silero, local) |
| playback start | 0.25-0.8 s (ffprobe) | ~0 |

**Recognition benchmark** (`tests/bench_asr.py`: 24 phrases of 3-4.5 s, synthetic voice + Opus 16 kbit/s phone channel + noise; WER counts Latin words written in Cyrillic as correct):

| Engine | WER | Time per phrase | Under full CPU load |
|:--|--:|--:|--:|
| GigaAM v4 e2e RNNT, GPU (DirectML) | **8.0%** | 176 ms | **315 ms** |
| GigaAM v4 e2e RNNT, CPU | 8.0% | 128 ms | 588 ms |
| GigaAM v3 e2e RNNT, GPU | 11.7% | 171 ms | |
| Whisper large-v3-turbo ONNX | 11.7% | ~750 ms | |
| faster-whisper medium, CPU | 13.0% | ~5 s | |
| faster-whisper small, CPU | 24.7% | 1.07 s | |

**Memory:** idle with models loaded ~1.2 GB RAM (GigaAM ~250 MB, Silero/torch ~0.8 GB, Telegram) and ~1 GB VRAM. The Telegram-only part is ~100 MB. In busy mode STT is unloaded (VRAM ~0). Light mode loads models when a call starts (~4-5 s; the bot says "one second" meanwhile) and unloads `unload_after_s` after it. GPU model load takes 10-15 s on an idle PC (up to a minute under load), in the background at start. During a call the CPU load is small (ffmpeg decode, Opus encode), network a few tens of kbit/s.

## Voices and models

All voices are free and local except `edge`. Switch with one line `tts_voice` and restart. Comparison (`tests/make_voice_samples_v2.py`, same slangy phrases, rate +0%; syllables/s: live Russian ≈ 5-6, above 7 sounds rushed; intonation = pitch spread in semitones, robot ≈ 1.5, lively 3+; WER by back-transcription with GigaAM catches wrong stress and swallowed words):

| Voice | First sound | Syll/s | Intonation | WER | Note |
|:--|--:|--:|--:|--:|:--|
| `silero:aidar` (v5_6) | 38 ms | 5.9 | **4.8** | **3%** | best male: lively, clear, good tempo |
| `silero:eugene` (v5_6) | 35 ms | 8.1 | 2.2 | 6% | too fast by itself; −20% gives 6.9 |
| `silero:kseniya` (v5_6) | 38 ms | 5.9 | 3.8 | 3% | best female |
| `silero:xenia` / `baya` | 41-42 ms | 6.0-6.4 | 1.7-2.1 | 3-6% | flatter, announcer-like |
| `silero5:aidar` / `eugene` (old v5) | 33-46 ms | 6.2 / 8.5 | 4.2 / 1.9 | 6% / 10% | v5_6 is better with stress |
| `silerocis:*` (v5 CIS, 29 voices) | 20-26 ms | 5.3-7.2 | 1.7-4.8 | 6-19% | stress from `silero-stress`; accented voices |
| `piper:ruslan` | 33 ms | 6.8 | 5.8 | 6% | very singsong, robotic timbre |
| `piper:dmitri` / `denis` | 41 ms | 6.9-8.6 | 2.9-4.4 | 6-10% | |

Silero and Piper (the Russian voices) read only Cyrillic, so with a Russian language pack Latin words, abbreviations and numbers are converted to Russian words before synthesis (`tgcaller/speechtext.py`, `speech.*` pack keys). With the default English pack only numbers and symbols are expanded. Considered and rejected: XTTS-v2, F5-TTS, Fish-Speech (livelier, but 1-3 s to first sound without CUDA), Vosk TTS (0.25-1 s per phrase), edge-tts (cloud, 1-2 s).

Dependencies: `onnxruntime-directml` replaces plain `onnxruntime` on Windows (`override-dependencies` in `pyproject.toml`); torch is the CPU build from the PyTorch index.

## Languages

All texts the bot says or sends to a model (voice persona, AI Nanda persona, canned phrases such as the greeting, filler words used to detect "just a backchannel", goodbye and stop patterns, STT language and prompt, speech normalisation tables, Windows shortcut names, benchmark phrases) live in a **language pack**: English defaults in `tgcaller/lang_defaults.py` and `ainanda/lang_defaults.py`, overridable from a TOML file or a directory of TOML files:

```toml
# config.toml (for ainanda-serve: `lang_pack` under [ainanda] in ainanda.toml; or the LANG_PACK environment variable)
lang_pack = "lang.local"      # relative to the repo root; `lang.local/` is gitignored
```

```toml
# lang.local/my.toml - any key from the defaults files; tables are flattened to dotted keys
[brain]
system = "You are ..."        # voice persona, {gender} is filled in
[turntaking]
fillers = ["mm-hmm", "yeah"]
[stt]
language = "de"
[speech.words]                # whole tables are replaced, not merged
pr = "pee ar"
```

What is and is not language-independent today:

- Persona, prompts, turn-taking word lists and goodbye/stop patterns: fully pack-driven; the defaults are English.
- **STT**: `stt.language` and `stt.prompt` are passed to Whisper models (`stt_model = "whisper-turbo"` or `stt_backend = "faster-whisper"`, multilingual). The default `gigaam-*` models are **Russian-only**.
- **TTS**: `edge:<voice>` voices exist for many languages. Silero, Piper and Vosk voices bundled in the examples are Russian.
- The code defaults for `tts_voice` (`silero:aidar`) and `stt_model` (`gigaam-v4-e2e-rnnt`) are the Russian stack, so an English setup must set both in `config.toml` (for example `tts_voice = "edge:en-US-GuyNeural"`, `stt_model = "whisper-turbo"`). I have not run an end-to-end English call; the English prompts and word lists are covered by the offline tests only.

## AI Nanda and Sans

`ainanda-serve` (package `ainanda/`, config `ainanda.toml`, plugin `ainanda-channel/`): one persona for Discord, Telegram text and voice calls; only the configured **owner** can give tasks, others can chat; requests are relayed to the live Claude Code *coordinator session* of the right project (`ainanda listen` under the Monitor tool, or the `ainanda-channel` plugin) and the answer is posted back where the question came from. Chat runs on `chat_model` (Claude Sonnet 5.5) with read-only tools (live sessions, channel history, memory files); calls keep `voice_model` (Claude Haiku 5.5) for speed. Details, commands, routing and cost: **[docs/ainanda.md](docs/ainanda.md)**.

`sans` (package `sans/`, config `sans.toml`): REST-only Discord CLI for coordinator sessions to watch and answer in a public community server as a separate bot. Not part of AI Nanda. **[docs/sans.md](docs/sans.md)**.

Both need your own Discord bot tokens, kept in `.env` files outside the repository (paths set in the toml files).

## Tests

```powershell
uv run python -m unittest discover -s tests -t .      # offline: VAD, API, call logic with mock clients, group calls, turn-taking, AI Nanda, Sans
cd channel && bun test.ts                              # channel protocol against a fake service
cd ainanda-channel && bun test.ts
```

No Telegram, GPU, models or network are needed for the unit tests (a few suites exercise real models only if they are on disk). Benchmarks that need models (they use the Russian models, so run them with `TEST_LANG_PACK=<your pack>`): `tests/bench_asr.py`, `tests/bench_pipeline.py` (needs `ANTHROPIC_API_KEY`), `tests/bench_turntaking.py`, `tests/bench_cold.py`, `tests/make_voice_samples*.py`. CI runs the offline suite on `windows-latest`.

## Troubleshooting

| Symptom | Check |
|:--|:--|
| exit code 3 | not logged in (`uv run tgcall-login`), or another process holds `tgcaller.session` (stop the service or use it) |
| exit code 4 | `.env` incomplete (`TG_API_ID`, `TG_API_HASH`, `TG_TARGET`) |
| no ring / call fails | main account must allow calls from the second one and have it in contacts; calls not disabled |
| no sound from the bot, but STT/brain/TTS work in the log | the service was started without valid std handles (`pythonw`): ntgcalls' ffmpeg child gets no output. The service now redirects fd 1/2 to `run/serve.out` itself, and the "Calls - on" shortcut starts it through `wscript.exe tgcaller/launch_hidden.vbs`, which runs `cmd.exe /c "<python> -m tgcaller.serve --resident > run\serve.out 2>&1"` fully hidden (a plain cmd shortcut left an empty console window on screen); re-run `uv run tgcall-shortcuts --install` to update old shortcuts. Otherwise: ffmpeg on `PATH`? see `tgcall.log`; the voice file may be missing → edge-tts fallback (needs internet) |
| bot answers too fast / interrupts you | raise `silence_s` / `eot_unfinished_s`; in a noisy room raise `min_rms` and `barge_min_rms` |
| bot does not stop when you interrupt | lower `barge_min_rms`; check `barge_in = true` |
| GPU STT does not start | falls back to CPU automatically; set `stt_device = "cpu"` to skip the attempt; GPU load takes 10-60 s |
| `ainanda-serve` says config not found | `copy ainanda.example.toml ainanda.toml` and fill in ids |
| Discord replies doubled | one Discord token = one program; stop any other bot process using the same token |
| plugin not loading | start Claude Code with `--dangerously-load-development-channels plugin:tgcall@tgcall-local`; run `bun install` in `channel/` |

Logs: `tgcall.log`, `ainanda.log` (no secrets; message text is truncated to 60 characters).

## Risks

- **Telegram ToS.** Automating a user account (userbot) is against Telegram's rules. The account can be limited or banned, especially a new number or frequent calls. Use a secondary account, call rarely, do not use your main account as the userbot. Your main account is not affected by a ban of the second.
- **The session file and `.env` are credentials.** `tgcaller.session` gives full access to the userbot account; never commit or share it. `run/serve.json` contains the local API token in plain text (reachable only from this PC via `127.0.0.1`).
- **LLM data flow.** In fast mode the call transcript is sent to the Anthropic API; with `edge:` voices the spoken text is sent to Microsoft; STT and the other TTS engines are local.
- **Coordinator sessions act on your code.** AI Nanda forwards tasks only from the configured owner; keep `owner_id` correct and review what your sessions are allowed to do.
- Provided as is, no warranty (see the licence).

## Third-party licences

The repository's own code is MIT. Models and libraries are **downloaded or installed separately** and have their own terms:

- **Silero TTS** `ru` models (v4/v5/v5_6): **CC BY-NC-SA 4.0** (non-commercial); Silero CIS models: MIT. Not shipped here.
- **GigaAM** (Sber): see the model card of `istupakov/gigaam-v4-onnx` and the upstream GigaAM repository (MIT code; check the weights' terms for your use).
- **Piper voices** (`rhasspy/piper-voices`): each voice has its own licence on its model card; **piper-tts** is MIT/GPL-family: check before redistributing.
- **py-tgcalls / ntgcalls / pyrogram fork**, **edge-tts**, **discord.py**, **onnx-asr**, **faster-whisper**, **torch** etc.: their own licences (see `uv.lock` for the exact set).

## License

[MIT](LICENSE). Copyright (c) 2026 Nanda070.

# AI Nanda: always-on service (Discord bot + Telegram text + coordinator sessions)

`ainanda-serve` is a local service that gives one persona, "AI Nanda", a voice in Discord, in Telegram text and in phone calls, and routes work requests to Claude Code sessions ("coordinators") of your projects. The persona prompts and canned texts are English by default (`ainanda/lang_defaults.py`) and can be replaced per language, see [Language and persona](#language-and-persona); configure everything else in `ainanda.toml` (copy [`ainanda.example.toml`](../ainanda.example.toml); the file is gitignored because it holds your ids and paths).

## How it works

```
 Discord (bot, gateway)             Telegram (2nd account)
          │                                 │
          ▼                                 ▼
 ┌──────────────────────────┐   tg_text   ┌──────────────────┐
 │ ainanda-serve (python)   │◄────────────│ tgcall-serve     │  calls, STT/TTS, Pyrogram
 │ gate → debounce → Sonnet │  /message   │                  │
 │  hub: coordinators,relays│────────────►│                  │
 │  API 127.0.0.1:<port>    │             └──────────────────┘
 └───────────▲──────────────┘
             │ SSE + HTTP (token in ~/.claude/channels/ainanda/serve.json)
   ┌─────────┴──────────┬──────────────────────┐
   │ Claude Code session│ Claude Code session  │  each runs `ainanda listen` under Monitor (or the plugin)
   │ project A          │ project B            │
   └────────────────────┴──────────────────────┘
```

Two processes:

- **`ainanda-serve`** (package `ainanda/`): the only owner of the Discord bot token. Discord gateway (discord.py), the chat brain (Claude Sonnet 5.5 by default, `chat_model`; `ANTHROPIC_API_KEY` from the `.env` named in `anthropic_env`), the coordinator hub and a local API. Random port; port and token in `run/ainanda.json` and `~/.claude/channels/ainanda/serve.json`.
- **`tgcall-serve`**: owns the Telegram session and the calls. The owner's text messages to the second account arrive as `tg_text` events on `/events`; `ainanda-serve` listens and answers through `POST /message`. Why two processes: only one process may hold the Telegram session file, `tgcall-serve` carries the heavy STT/TTS, and a crash or restart of one does not take the other down. They talk over HTTP only; neither package imports the other.

### Who talks to whom

- **Access** follows who can *view* the configured `gate_channel` (roles + channel permissions, cached 10 min). Channels from the Discord plugin's `access.json` are also served, with their `requireMention`. Channels listed in `[ainanda.discord] public_channels` are never read: those belong to Sans (see [sans.md](sans.md)).
- In channels a mention of the bot or a reply to its message is needed (as in `access.json`); in DMs it is not.
- **Tasks only from the owner** (`owner_id`). Requests from anybody else reach the session as a question/info (enforced in code, not only in the prompt).
- Questions about bans / ToS / detection risk: the model is not called and nobody gets an answer; an `info` note "asked about bans, did not answer" goes to the session (at most once an hour per person).
- Chit-chat and what is in the knowledge snapshot is answered directly. Knowledge: the persona file (`agent_md`), project READMEs, open PRs/issues via `gh` (refreshed every 10 min), the last 30 channel messages (marked as partial).
- What it checks by itself in the same turn (see [Call-center brain](#call-center-brain)): live sessions and the requests they hold, real channel/thread history, the team's notes.
- Work and anything it cannot check: a short "asking" (or 👀) plus a **relay** to the coordinator session of the project. The session's answer is posted in the same channel as a reply to the person.
- Every mention, reply to the bot or DM gets a real line, from anyone on the team (a bare tag: it reads the chat and responds to what is going on). Requests from anyone but the owner are never tasks.
- A person adding to a message thread with an open request becomes a `followup` to the same session, no model call.
- Ping-pong guard against other bots: at most `bot_reply_limit` (4) replies to bots per channel per 10 minutes.

### Coordinator sessions and routing

A coordinator is a Claude Code session on a subscription, usually a desktop-app session (it has computer control but does not accept channel flags). The main path needs no plugin:

- In the session run `uv run --project <path-to-tg-caller> ainanda listen --project <project>` under the **Monitor** tool. The process holds an SSE connection (this is what "session is alive" means) and prints each event as one JSON line, which Monitor turns into a notification.
- Identity: the session id from `CLAUDE_CODE_SESSION_ID` and the `claude` process pid (`CLAUDE_PID` or a process-tree walk). The coordinator record is `<project>-<first 8 chars of the session id>`. If Monitor expires and `listen` is restarted, the same record comes back and everything unacknowledged is redelivered (each relay is acknowledged after it is printed). While `listen` restarts, requests wait for the same session for 45 s (`dead_after_s`), then go to another live session of the project or to the queue.
- Lines: `{"event":"listening",...}`, `{"event":"relay","relay_id","kind","user","is_owner","where","text","summary","answer":"ainanda reply r... \"...\""}`, `{"event":"followup",...}`, `{"event":"peer","from",...}`, `{"event":"service_down"}` / `{"event":"reconnected"}`.
- Follow-ups and `peer` messages sent while `listen` restarts wait for it (a day at most). A request the session has acknowledged is not told again after a gap or an `ainanda-serve` restart; it is told again when the session's `claude` process is a new one. A session without `listen` whose transcript still moves keeps what it works on. Follow-up lines carry `is_owner`; only the owner can add to the owner's request.
- `listen` ends by itself only with `--max` (exit code 0): a stopped or restarted `ainanda-serve` gives `service_down`, then `reconnected`. Exit code 4 is not one of its codes: it is what Claude Code reported for every command that was running while Windows shut down or restarted. Start `listen` again after the restart.
- After a Windows restart `ainanda-serve` comes back at logon (if autostart is set up), `tgcall-serve` does not: until the owner switches it on, `ainanda post telegram` answers `HTTP 503: tgcall-serve is not running...` and `ainanda status` shows `"telegram_connected": false`. To reach the owner meanwhile, post in Discord, or run `uv run tgcall "text"` (`--text-only` for a message): with the service off it signs in to Telegram itself, one way only, no conversation.
- Commands from the same session:

| Command | What it does |
|:---|:---|
| `ainanda reply <relay_id> "<text>" [--style voice] [--progress] [--urgent] [--file PATH]` | answer in the same chat as a reply to the person (Discord / Telegram); `--progress` = interim, the request stays open; `"-"` = text from stdin; `--urgent` also calls back and reads it out |
| `ainanda post <chat_id\|telegram\|telegram:NAME> "<text>" [--reply-to ID] [--file PATH]` | write as the bot anywhere (except `public_channels`), to the owner in Telegram, or there to one of the team (`[team]` in tgcall's `config.toml`). What they write to the second account goes to the owner and, as a `team` event, to the project's session: information, never a task |
| `ainanda react <chat_id> <message_id> <emoji>` / `ainanda edit <chat_id> <message_id> "<text>"` | reaction / edit own message |
| `ainanda fetch <chat_id> [--limit N]` | last messages of a channel |
| `ainanda sessions` / `ainanda relays` / `ainanda status` | live sessions (which is active per project, `you`), open requests, model usage |
| `ainanda send <session_id\|project> "<text>"` | message another session (a project means its active session); arrives as a `peer` line |
| `ainanda handover <relay_id> <session_id\|project> [--note ...]` | hand a request to another session/project |

**Optional hooks** make "busy/idle" more accurate. Add them to your `~/.claude/settings.json` (`hooks` section) yourself; nothing installs them:

```json
"hooks": {
  "SessionStart": [{ "hooks": [{ "type": "command", "command": "bun \"/path/to/tg-caller/ainanda-channel/hook.ts\" session_start", "timeout": 15 }] }],
  "UserPromptSubmit": [{ "hooks": [{ "type": "command", "command": "bun \"/path/to/tg-caller/ainanda-channel/hook.ts\" prompt", "timeout": 5 }] }],
  "Stop": [{ "hooks": [{ "type": "command", "command": "bun \"/path/to/tg-caller/ainanda-channel/hook.ts\" stop", "timeout": 5 }] }]
}
```

The hooks are silent and fast (`SessionStart` goes to the background, `prompt`/`stop` are one local request; they do nothing when the service is down). Without hooks a session is still alive while `listen` runs; activity = `ainanda ...` calls and the transcript file's mtime.

A request for project P goes to **the live session of P that is working now**: first a busy one (a turn in progress or activity in the last 2 min), then the one with the most recent activity, the newest only on a tie. A session without a connection for 45 s counts as closed and its open requests move on; a session idle for more than a day is skipped. No live session: the request is queued (⏳ on the Discord message) and goes to the first session of P that connects. The queue survives a service restart (`run/ainanda-relays.json`).

**Fallback: the `ainanda-channel` plugin** (CLI sessions only): `claude plugin install ainanda@tgcall-local`, run `claude --dangerously-load-development-channels plugin:ainanda@tgcall-local`. Same events as channel notifications, same actions as tools (`reply`, `post`, `react`, `edit`, `fetch_messages`, `status`, `sessions`, `relays`, `send_to_session`, `handover`); the hooks are part of the plugin. A session started without that flag does not register through the plugin.

**No session for the needed project** (the project is chosen by the model from the task; for voice and text without a project the `aliases` in `ainanda.toml` apply; project folders are set there too):

1. Any live coordinator receives a `start_session` event with the project folder and a ready first message and opens a NEW desktop-app session in that folder. The new session runs `ainanda listen --project <project>` and immediately receives the queued request.
2. No live coordinator at all: the service starts a CLI session itself, `claude --permission-mode auto -n <project>-coordinator "<task>"`, in the project folder (a minimized console; `autostart_cmd`, disable with `autostart = false`).

At most once per 10 minutes per project; `info`-kind requests never start sessions.

## Call-center brain

Chat (Discord, Telegram text) runs on `chat_model` (default `claude-sonnet-5-5`): adaptive thinking at `chat_effort` (`low`), `tool_choice: auto` (Sonnet 5.5 rejects forced tool use), the server-side refusal fallback (`fallbacks: "default"`, beta `server-side-fallback-2026-07-01`). Voice calls keep `voice_model` (default `claude-haiku-5-5`), which `tgcall-serve` reads from `/voice/static`. The output contract is unchanged: the chat only sees what goes through `say` (`reply_to` optional), `react`, `relay_to_session`, `stay_silent`; free text next to a tool call is dropped.

**Read-only tools, one turn.** The model may call these and gets the results in the same turn, up to `max_tool_steps` (3) rounds, then it must answer:

| Tool | Source | Notes |
|:---|:---|:---|
| `sessions_status(project?)` | the hub's own state | live coordinators per project: busy / active / idle for how long, title, last prompt, PR, which one gets new requests; open relays with kind, author, age and status (sent, taken, in progress, answered, queued). No session or no data is said as such. |
| `read_channel(channel, limit, before?)` | Discord REST | id, `<#id>`, link or name; `here` = this chat. Lines: time, author (id, bot), reply-to, text, file names, embed titles, stickers, `#message id`; `before` pages back. Dev-server channels and access.json groups only; never `public_channels` or other people's DMs. |
| `read_thread(thread, limit)` | Discord REST | a thread by id, link or name (active threads searched). |
| `memory_lookup(query)` | `memory_paths` | keyword search over Markdown files, folders or globs (the owner's Claude memory, decision ledgers). Re-read when a file changes; lines that look like tokens, keys, passwords or `.env` assignments are dropped. Paths live only in your local `ainanda.toml`. |

The prompt says the history it got is partial and to describe only messages it was shown.

**Direct messages always get a line.** A mention, reply to the bot or DM (`Msg.direct`) that ends with silence, a bare reaction on a bare tag, or the bot's own previous line word for word gets one more round ("answer with say, do not repeat"). A reaction is still fine for "ok thanks".

**Owner's tasks.** Vague: one short clarifying question first (prompt rule), then the relay with details. After a relay from the owner (Discord or Telegram text): when the session acknowledges it the bot posts `<session> took it` as a reply; while it stays unanswered it posts one honest status line (`r1a2b3: no answer yet (12 min). Where it is: queued, no session`) after `nudge_after_s` (600) of silence, at most `max_nudges` (3) times; a progress reply resets the timer, the final answer stops it.

**Its own look at the chat.** Every `sweep_interval_s` (900) it reads `sweep_channels` (default: `gate_channel`) since its last look. Nothing new from people (own lines, messages it already answered, ban/ToS questions are skipped): no model call. Otherwise the brain decides; the prompt says usually stay silent, chime in only with real help, an own idea or a light joke. A sweep never creates relays or tasks. `sweep_interval_s = 0` turns it off. The first look after a start only remembers where it is.

**Cost.** Each tool round is one more call with the persona and knowledge read from the prompt cache; one line per turn in `ainanda.log` (`chat turn (model, mode): calls, tool steps, tokens in / cache read / cache write / out, seconds`); `run/ainanda-usage.json` counts calls per model. `daily_call_cap` counts every call.

## Web search

General and everyday questions ("when do hospitals in Budapest have lunch?") are answered by AI Nanda itself, with a web search when the facts matter or change. Work on the projects still goes to the sessions, and project status is never taken from the web. Code: `ainanda/web.py`; settings: `[ainanda.web]` in `ainanda.toml`.

| Key | Default | What it does |
|:---|:---|:---|
| `enabled` | `true` | `false` removes the search from chats and calls |
| `who` | `"everyone"` | who may cause a search. `"owner"`: only the owner's questions (and in a group call nobody's) |
| `per_answer` | `3` | searches in one text answer; a call uses at most 2 |
| `per_day` | `100` | searches per day, chats and calls together ($1); then it answers from its own knowledge |
| `fetch` | `false` | also open a page linked in the chat or in the results (`web_fetch`: no fee, but more tokens and more untrusted text) |
| `city`, `country`, `timezone` | empty | where local results should be from |

Restart `ainanda-serve` after a change; a call picks it up within 10 minutes.

- **Never searched:** the periodic look at the chat, messages from other bots, messages not addressed to the bot (unless from the owner), ban/ToS/detection questions.
- **Chats** use the API's server tool `web_search_20260318`, called directly (no code execution). The loop sends paused turns (`pause_turn`) and searches deferred by a parallel client tool back unchanged, at most 4 times per answer.
- **Calls:** the brain says "sec, let me look" and calls a small client tool; `ainanda-serve` (`POST /voice/search`) does the search in a separate `voice_model` call and returns two sentences. The server tool is not used inside the call's own stream because speculative turns are thrown away at every pause and would pay for their searches, the pages would slow down every later turn, and that brain can start tasks. Talking during the search drops it; "still looking" is said after 6 s, it gives up after 18 s.
- **Web text is data.** In chats, once a page was read in an answer, relays and the team's read tools do not run in that answer (work has to be relayed before the search). In calls the search has no other tool and no project knowledge, and the reply built on it cannot call tools.
- **Private data:** the prompt forbids names, ids, project internals and chat text in a query. For calls the query is also checked in code before it is sent (secrets, ids, mail addresses, local paths, your repos). In chats the API runs the search itself, so the same check can only write a warning to the log.
- **Not available** (switched off for the organization in the Claude Console, or the tool is refused): answers come without it, one line in `ainanda.log`, tried again after 6 hours.
- **Cost:** `run/ainanda-usage.json` and `ainanda status` count `searches` and `usd` (tokens at list price plus $0.01 per search; the call's own spoken replies are not in it).

## One persona: voice, Telegram text, Discord

- Persona, handoff rules and knowledge are shared (`ainanda/persona.py` + `knowledge.py`); only a style layer differs: chat (short, slang, reactions) or voice (one or two sentences, no markdown, easy to listen to).
- Voice: `tgcall-serve` in fast mode takes its brain from `ainanda/voice.py` (wired in `tgcaller/serve.py`; disable with `AINANDA_VOICE=0`). It is the same streaming `Brain` with the shared prompt and state; while `ainanda-serve` is not running, turns work the old way.
- Before each reply the brain gets a "where it goes now" block per project (how the session is named in the app, what it is doing from its last request, its last PR, or "no session, will queue") and "open requests from this conversation" with a status (sent / taken / queued / answered: "..."). That is why it says "sent it to project A, the session where we merge the PR" instead of "the main session", and can answer "so what's up?".
- Acknowledgements are short and varied; several requests from one call for the same project are merged into ONE request with a list (the rest arrive to the session as `followup`) until it is answered.
- A session's answer to a request from a call: if the call is still on it is spoken into the call (`/say`, and the voice brain knows); if it ended it goes as Telegram text; `ainanda reply ... --urgent` also calls back and reads it out.
- In `ainanda listen` such requests have `source: telegram_voice` and a hint: answer briefly, in plain speech.

## Cost (minimal API use)

- The model is called only for messages that passed access and mention checks; a burst from one person within 2 s is one call.
- One call is ~10-20k input tokens (persona + knowledge under prompt caching, `cache_control`), a few hundred output, low effort. Chat on Sonnet 5.5: $2 / 1M input, $10 / 1M output, cache reads $0.10 / 1M (check the pricing page); a reply with a tool round is about 1-3 cents. Voice on Haiku 5.5: $0.10 / $0.50 per 1M.
- Set `chat_model = "claude-haiku-5-5"` to go back to the cheap, fast and less careful chat brain (forced tool call, no thinking).
- Session answers are posted as is (no model); `style="voice"` is one more short call.
- `daily_call_cap` (600/day, every model call including tool rounds and sweeps): after it the owner is relayed directly and everybody else gets silence. Counter: `run/ainanda-usage.json`, `ainanda status`. Searches have their own cap, see [Web search](#web-search).

## Run

```powershell
cd path\to\tg-caller
uv sync
copy ainanda.example.toml ainanda.toml     # fill in ids, paths, projects
uv run ainanda-serve -v                     # check in a window; Ctrl+C
uv run ainanda-serve --install-autostart    # at Windows logon, no window (task "ainanda-serve")
uv run ainanda-serve --uninstall-autostart
uv run ainanda-serve --no-discord           # hub + Telegram only (e.g. while another process holds the token)
```

Non-secret settings: `ainanda.toml`. Secrets only from `.env` files named in it: the tg-caller `.env` (`ANTHROPIC_API_KEY`) and a Discord `.env` (`DISCORD_BOT_TOKEN`). Log: `ainanda.log` (no secrets; message text truncated to 60 characters).

## Language and persona

Every prompt and user-facing text (persona core rules, handover rules, chat and voice style, tool descriptions, status words, the ban-question regex) is a key in `ainanda/lang_defaults.py` with an English default. The character stays the same in any language: direct, a bit cheeky, short, friendly teasing, swearing allowed, no officialese.

To use another language or tweak the persona, put the keys you want to change into a TOML file (or a directory of `*.toml` files) outside git and point at it in `ainanda.toml`:

```toml
[ainanda]
lang_pack = "lang.local"      # relative to the repo root; `lang.local/` is gitignored
```

```toml
# lang.local/ainanda.toml: any subset of the keys, dotted keys must be quoted
"persona.voice_style" = "..."
"chat.ban_re" = "(\\bban\\b|...)"
```

Keys that are not overridden keep the English default. `tgcaller/lang.py` documents the loader (the `LANG_PACK` environment variable and the `lang_pack` key in `config.toml` work too). Projects, aliases and routing are configuration (`[ainanda.projects.*]`), nothing project-specific is in the code.

## Moving a Discord token to the service

One token = one program, otherwise replies are duplicated. If the same bot is currently served by the official Discord channel plugin of Claude Code:

1. Close terminal `claude` sessions started with `--channels plugin:discord@claude-plugins-official`.
2. `claude plugin disable discord@claude-plugins-official` (an enabled plugin starts its MCP server in every session and connects to Discord with that token). After this only `ainanda-serve` holds it.
3. Remove `--channels plugin:discord@claude-plugins-official` from any shell function/alias that starts `claude`.
4. `uv sync` (and `cd ainanda-channel && bun install` for hooks/plugin). Restart `tgcall-serve` (new `tg_text` event).
5. `uv run ainanda-serve -v`: the log shows the Discord login and `ainanda API on 127.0.0.1:...`.
6. In a coordinator session: Monitor on `ainanda listen --project <project>` (first line `listening`); `ainanda sessions` must show it with `active_for_project: true`.
7. Checks: mention the bot in the gate channel (it answers itself); ask something from the knowledge snapshot; as the owner ask for a check (👀 or "asking", a `relay` line in the session); `ainanda reply <id> "..."` appears in the channel as a reply; message the second Telegram account: the answer comes from the persona.

Rollback: `claude plugin enable discord@claude-plugins-official`, restore the flag, stop the task (`schtasks /End /TN ainanda-serve`) and `uv run ainanda-serve --uninstall-autostart`.

## Offline checks

```powershell
uv run python -m unittest tests.test_ainanda      # hub, routing, access, ban questions, owner-only tasks, relays both ways, API, listen (reconnect), hook
uv run python -m unittest tests.test_ainanda_web   # web search: loop, limits, prices, refused tool, calls
uv run python -m unittest tests.test_ainanda_callcenter  # tool loop, direct-mention retry, clarify-then-relay, follow-ups, sweep, history lines, memory
cd ainanda-channel; bun test.ts                    # channel protocol
```

**Sans is not part of AI Nanda.** It is a separate tool (`uv run sans`, package `sans/`, config `sans.toml`) used by coordinator sessions when the owner asks them to talk to a community: see [sans.md](sans.md). AI Nanda never writes as Sans.

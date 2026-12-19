# AI Nanda: always-on service (Discord bot + Telegram text + coordinator sessions)

`ainanda-serve` is a local service that gives one persona, "AI Nanda", a voice in Discord, in Telegram text and in phone calls, and routes work requests to Claude Code sessions ("coordinators") of your projects. The persona prompts and canned texts are English by default (`ainanda/lang_defaults.py`) and can be replaced per language, see [Language and persona](#language-and-persona); configure everything else in `ainanda.toml` (copy [`ainanda.example.toml`](../ainanda.example.toml); the file is gitignored because it holds your ids and paths).

## How it works

```
 Discord (bot, gateway)             Telegram (2nd account)
          │                                 │
          ▼                                 ▼
 ┌──────────────────────────┐   tg_text   ┌──────────────────┐
 │ ainanda-serve (python)   │◄────────────│ tgcall-serve     │  calls, STT/TTS, Pyrogram
 │  gate → debounce → Haiku │  /message   │                  │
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

- **`ainanda-serve`** (package `ainanda/`): the only owner of the Discord bot token. Discord gateway (discord.py), a Claude Haiku brain (`ANTHROPIC_API_KEY` from the `.env` named in `anthropic_env`), the coordinator hub and a local API. Random port; port and token in `run/ainanda.json` and `~/.claude/channels/ainanda/serve.json`.
- **`tgcall-serve`**: owns the Telegram session and the calls. The owner's text messages to the second account arrive as `tg_text` events on `/events`; `ainanda-serve` listens and answers through `POST /message`. Why two processes: only one process may hold the Telegram session file, `tgcall-serve` carries the heavy STT/TTS, and a crash or restart of one does not take the other down. They talk over HTTP only; neither package imports the other.

### Who talks to whom

- **Access** follows who can *view* the configured `gate_channel` (roles + channel permissions, cached 10 min). Channels from the Discord plugin's `access.json` are also served, with their `requireMention`. Channels listed in `[ainanda.discord] public_channels` are never read: those belong to Sans (see [sans.md](sans.md)).
- In channels a mention of the bot or a reply to its message is needed (as in `access.json`); in DMs it is not.
- **Tasks only from the owner** (`owner_id`). Requests from anybody else reach the session as a question/info (enforced in code, not only in the prompt).
- Questions about bans / ToS / detection risk: the model is not called and nobody gets an answer; an `info` note "asked about bans, did not answer" goes to the session (at most once an hour per person).
- Chit-chat and what is in the knowledge snapshot is answered directly. Knowledge: the persona file (`agent_md`), project READMEs, open PRs/issues via `gh` (refreshed every 10 min), the last 30 channel messages.
- Work and anything it does not know: a short "asking" (or 👀) plus a **relay** to the coordinator session of the project. The session's answer is posted in the same channel as a reply to the person.
- A person adding to a message thread with an open request becomes a `followup` to the same session, no model call.
- Ping-pong guard against other bots: at most `bot_reply_limit` (4) replies to bots per channel per 10 minutes.

### Coordinator sessions and routing

A coordinator is a Claude Code session on a subscription, usually a desktop-app session (it has computer control but does not accept channel flags). The main path needs no plugin:

- In the session run `uv run --project <path-to-tg-caller> ainanda listen --project <project>` under the **Monitor** tool. The process holds an SSE connection (this is what "session is alive" means) and prints each event as one JSON line, which Monitor turns into a notification.
- Identity: the session id from `CLAUDE_CODE_SESSION_ID` and the `claude` process pid (`CLAUDE_PID` or a process-tree walk). The coordinator record is `<project>-<first 8 chars of the session id>`. If Monitor expires and `listen` is restarted, the same record comes back and everything unacknowledged is redelivered (each relay is acknowledged after it is printed). While `listen` restarts, requests wait for the same session for 45 s (`dead_after_s`), then go to another live session of the project or to the queue.
- Lines: `{"event":"listening",...}`, `{"event":"relay","relay_id","kind","user","is_owner","where","text","summary","answer":"ainanda reply r... \"...\""}`, `{"event":"followup",...}`, `{"event":"peer","from",...}`, `{"event":"service_down"}` / `{"event":"reconnected"}`.
- Commands from the same session:

| Command | What it does |
|:---|:---|
| `ainanda reply <relay_id> "<text>" [--style voice] [--progress] [--urgent] [--file PATH]` | answer in the same chat as a reply to the person (Discord / Telegram); `--progress` = interim, the request stays open; `"-"` = text from stdin; `--urgent` also calls back and reads it out |
| `ainanda post <chat_id\|telegram> "<text>" [--reply-to ID] [--file PATH]` | write as the bot anywhere (except `public_channels`) or to the owner in Telegram |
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

## One persona: voice, Telegram text, Discord

- Persona, handoff rules and knowledge are shared (`ainanda/persona.py` + `knowledge.py`); only a style layer differs: chat (short, slang, reactions) or voice (one or two sentences, no markdown, easy to listen to).
- Voice: `tgcall-serve` in fast mode takes its brain from `ainanda/voice.py` (wired in `tgcaller/serve.py`; disable with `AINANDA_VOICE=0`). It is the same streaming `Brain` with the shared prompt and state; while `ainanda-serve` is not running, turns work the old way.
- Before each reply the brain gets a "where it goes now" block per project (how the session is named in the app, what it is doing from its last request, its last PR, or "no session, will queue") and "open requests from this conversation" with a status (sent / taken / queued / answered: "..."). That is why it says "sent it to project A, the session where we merge the PR" instead of "the main session", and can answer "so what's up?".
- Acknowledgements are short and varied; several requests from one call for the same project are merged into ONE request with a list (the rest arrive to the session as `followup`) until it is answered.
- A session's answer to a request from a call: if the call is still on it is spoken into the call (`/say`, and the voice brain knows); if it ended it goes as Telegram text; `ainanda reply ... --urgent` also calls back and reads it out.
- In `ainanda listen` such requests have `source: telegram_voice` and a hint: answer briefly, in plain speech.

## Cost (minimal API use)

- The model is called only for messages that passed access and mention checks; a burst from one person within 2 s is one call.
- One call is ~10-12k input tokens (persona + knowledge under prompt caching, `cache_control`), up to 300 output, no thinking, low effort. Haiku 5.5: $0.10 / 1M input, $0.50 / 1M output, cache reads cheaper (check the pricing page): a fraction of a cent per reply.
- Session answers are posted as is (no model); `style="voice"` is one more short call.
- `daily_call_cap` (600/day): after it the owner is relayed directly and everybody else gets silence. Counter: `run/ainanda-usage.json`, `ainanda status`.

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
cd ainanda-channel; bun test.ts                    # channel protocol
```

**Sans is not part of AI Nanda.** It is a separate tool (`uv run sans`, package `sans/`, config `sans.toml`) used by coordinator sessions when the owner asks them to talk to a community: see [sans.md](sans.md). AI Nanda never writes as Sans.

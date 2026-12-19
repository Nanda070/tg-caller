# Sans: a Discord CLI for coordinator sessions

**Not part of AI Nanda.** `sans` is a separate tool (package `sans/`, settings `sans.toml`, nothing shared with `ainanda/`). Only coordinator sessions use it, when the owner asks them to talk to or watch community users. AI Nanda (`ainanda-serve`) never posts as Sans and never watches the public channels.

**Sans** is a community-facing bot (the example config uses placeholder ids): it answers **users** in a public community server's channels (general chat, #help, #feature-request, #unofficial-plugin; see `sans.example.toml`). AI Nanda never reads or posts there. Copy `sans.example.toml` to `sans.toml` and set your guild id, bot id, token env file and forum channel ids.

Sans is **not always on**. It speaks only when the owner tells a coordinator session to check a channel ("check #help", "look at the thread about X"). Then the session watches that channel and answers as Sans until the dialog goes quiet.

## Rules

- Only the `sans` CLI (REST). Never the Discord plugin with Sans' token, never a gateway connection: the same token may run a **modmail** program.
- **Never touch DMs** (typically another program's, e.g. a modmail bot sharing the token). The CLI refuses DM channels and channels outside the configured guild.
- Voice: friendly, helpful, short; same voice rules as AI Nanda (live language, no officialese, no long dashes, no signatures). English with English speakers. Users with a Cyrillic nick: a short Russian `-#` line under the answer.
- **Never answer questions about bans, ToS, account safety or detection risk.** No answer, no FAQ link, no opinion. Tell the owner in the session that it was asked.
- #help: answer from the docs/FAQ, ask for logs (the product's log files). #feature-request: answer, collect; it becomes work only if the owner says so.
- Ping users as `<@id>`, never plain `@name`.

## Commands

Run from anywhere: `uv run --project <path-to-tg-caller> sans ...` (below: `sans ...`).

| Command | What it does |
|:---|:---|
| `sans watch <channel_or_thread_id>... [--every 40s] [--quiet-stop 15m] [--backlog N]` | one JSON line per new message: `channel, id, ts, author_id, author, bot, reply_to, text, attachments`; first line `{"event":"watching"}`, last `{"event":"quiet_stop"}` after the dialog is quiet (Sans' own messages do not count); hard stop after 6 h (`--max`) |
| `sans post <channel_id> "<text>" [--reply-to ID] [--file PATH]...` | post as Sans (`"-"` = text from stdin); prints `{"ok":true,"message_ids":[...]}` |
| `sans edit <channel_id> <message_id> "<text>"` | fix Sans' own message in place |
| `sans react <channel_id> <message_id> <emoji>` | reaction |
| `sans fetch <channel_id> [--limit N]` | last N messages, oldest first (JSON lines) |
| `sans threads [--parent ID]...` | active forum threads (default: #feature-request and #unofficial-plugin) |

Defaults (`sans.toml`): every 40 s, quiet-stop 15 min.

## How a session does "check #help"

1. `sans fetch 200000000000000005 --limit 30`: read what is there, answer what is open (`sans post ... --reply-to <id>`).
2. Start the watcher with the **Monitor** tool (each stdout line becomes a notification):
   `uv run --project <path-to-tg-caller> sans watch 200000000000000005`
3. On each new line: answer with `sans post` (reply to that message), react where a reaction is enough. Questions only the owner can decide: ask the owner in the session, tell the user someone will get back.
4. When the watcher prints `quiet_stop`, the dialog is over: stop. A new "check" from the owner starts it again.
Forums: `sans threads` lists the open threads; watch a thread by its id like a channel.

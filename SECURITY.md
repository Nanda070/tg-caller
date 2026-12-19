# Security

## Reporting a vulnerability

Please do not open a public issue for a security problem. Use GitHub's private vulnerability reporting ("Security" tab → "Report a vulnerability") on this repository.

## What is sensitive

- `tgcaller.session*`: full access to the userbot Telegram account.
- `.env`: Telegram `api_hash`, Anthropic API key. Discord bot tokens live in `.env` files outside the repository.
- `run/serve.json`, `run/ainanda.json`: local API bearer tokens (APIs bind to `127.0.0.1` only).

All of these are gitignored. If you ever committed one, revoke it (log out the session in Telegram → Devices, rotate the API key / bot token) and rewrite the history.

Note: automating a Telegram user account violates Telegram's Terms of Service; use a secondary account.

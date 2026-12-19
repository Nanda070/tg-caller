# Contributing

Thanks for looking! Issues and pull requests are welcome.

- Set up: `uv sync` (Windows is the tested platform; needs ffmpeg on `PATH`).
- Run the offline tests before opening a PR: `uv run python -m unittest discover -s tests -t .` (no Telegram, GPU, models or network needed). Plugin protocol tests: `cd channel && bun test.ts`, `cd ainanda-channel && bun test.ts`.
- Keep PRs focused; add or update a test with each behaviour change.
- **Never commit secrets or personal data**: `.env`, `*.session`, `run/`, `recordings/`, `models/`, or your local `config.toml` / `ainanda.toml` / `sans.toml` (they are gitignored; put new settings with placeholder values into the `*.example.toml` files).
- Code, config, docs, log messages and tests are English. Texts in another language belong in a local language pack (see README, "Languages"), never in tracked files. Do not name private projects, people or servers in tracked files.
- By contributing you agree your contribution is licensed under the MIT licence.

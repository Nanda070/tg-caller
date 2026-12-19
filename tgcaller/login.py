"""One-time interactive login of the SECOND account. Run: uv run tgcall-login

Phone, code and 2FA password are typed by the owner into Pyrogram's own prompts.
They are not read, logged or stored by this code; only Pyrogram's session file
tgcaller.session is written (it is gitignored).
"""
from __future__ import annotations

import asyncio
import sys

from .config import ConfigError, load_config, make_client

INFO = """\
=== Login with the SECOND account ===
Pyrogram will ask for the phone number of the SECOND account (international format, +...),
then the code from Telegram and, if enabled, the cloud password (2FA).
You type everything yourself, here. The script stores nothing except tgcaller.session.
The file tgcaller.session = access to the account. Never send it to anyone, never commit it.
"""


async def _run() -> int:
    try:
        cfg = load_config()
    except ConfigError as e:
        print(e, "\nFill .env first (see README).")
        return 4
    print(INFO)
    app = make_client(cfg)
    app.hide_password = True
    await app.start()  # interactive prompts happen inside Pyrogram
    me = await app.get_me()
    print(f"\nLogged in as: {me.first_name} (@{me.username or 'no username'})")
    print("Make sure this is the SECOND account.")
    await app.stop()
    return 0


def main() -> None:
    sys.exit(asyncio.run(_run()))


if __name__ == "__main__":
    main()

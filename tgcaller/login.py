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
=== Вход вторым аккаунтом / Login with the SECOND account ===
RU: Сейчас Pyrogram спросит номер телефона ВТОРОГО аккаунта (в формате +7...),
    потом код из Telegram и, если включено, облачный пароль (2FA).
    Всё вводишь ты сам, здесь. Скрипт ничего не сохраняет, кроме tgcaller.session.
    Файл tgcaller.session = доступ к аккаунту. Никому не отправляй, в git не клади.
EN: Pyrogram will ask for the SECOND account's phone number (+countrycode...),
    then the login code and the 2FA password if set. You type them here.
    Nothing is stored except tgcaller.session (full account access: keep it private).
"""


async def _run() -> int:
    try:
        cfg = load_config()
    except ConfigError as e:
        print(e, "\nЗаполни .env (см. README) / fill .env first (see README).")
        return 4
    print(INFO)
    app = make_client(cfg)
    app.hide_password = True
    await app.start()  # interactive prompts happen inside Pyrogram
    me = await app.get_me()
    print(f"\nГотово / Logged in as: {me.first_name} (@{me.username or 'без username'})")
    print("Проверь, что это ВТОРОЙ аккаунт / Make sure this is the SECOND account.")
    await app.stop()
    return 0


def main() -> None:
    sys.exit(asyncio.run(_run()))


if __name__ == "__main__":
    main()

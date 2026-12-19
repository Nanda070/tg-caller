"""Tests are hermetic: built-in English language defaults and no local ainanda.toml, whatever lives in the repo folder.
Set TEST_LANG_PACK=<file or dir> to run them against a language pack instead."""
import os

os.environ["AINANDA_CONFIG"] = os.path.join(os.path.dirname(__file__), "no-such-ainanda.toml")

from tgcaller import lang  # noqa: E402

lang.configure(os.environ.get("TEST_LANG_PACK") or None)

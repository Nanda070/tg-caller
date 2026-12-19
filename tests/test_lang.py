"""Language pack loader: English defaults, file/dir packs, dotted keys, whole tables, regex cache."""
import tempfile
import unittest
from pathlib import Path

from tgcaller import lang


class LangPackTest(unittest.TestCase):
    def tearDown(self):
        import os
        lang.configure(os.environ.get("TEST_LANG_PACK") or None)

    def pack(self, **files):
        d = Path(tempfile.mkdtemp())
        for name, text in files.items():
            (d / f"{name}.toml").write_text(text, encoding="utf-8")
        return d

    def test_defaults_are_english(self):
        lang.configure(None)
        self.assertEqual(lang.t("service.greeting"), "Listening")
        self.assertIn("AI Nanda", lang.t("brain.system", gender="x"))
        self.assertEqual(lang.active_pack(), "")

    def test_override_and_placeholders(self):
        d = self.pack(a='[service]\ngreeting = "Hi"\n[brain]\nnotes_prefix = "<{notes}> {x}"\n')
        lang.configure(d)
        self.assertEqual(lang.t("service.greeting"), "Hi")
        self.assertEqual(lang.t("service.filler"), "One sec")  # not overridden: default
        self.assertEqual(lang.t("brain.notes_prefix", notes="n"), "<n> {x}")  # unknown braces stay

    def test_directory_merges_files(self):
        d = self.pack(a='[service]\ngreeting = "A"\n', b='[service]\nfiller = "B"\n')
        lang.configure(d)
        self.assertEqual((lang.t("service.greeting"), lang.t("service.filler")), ("A", "B"))

    def test_tables_stay_whole_lists_and_regex(self):
        d = self.pack(a='[speech.words]\npr = "pee"\n[turntaking]\nfillers = ["zz"]\nstop_re = "\\\\bhalt\\\\b"\n')
        lang.configure(d)
        self.assertEqual(lang.table("speech.words"), {"pr": "pee"})
        self.assertEqual(lang.lst("turntaking.fillers"), ["zz"])
        self.assertTrue(lang.rx("turntaking.stop_re").search("HALT now"))

    def test_unknown_key_raises(self):
        with self.assertRaises(KeyError):
            lang.t("no.such.key")


if __name__ == "__main__":
    unittest.main()

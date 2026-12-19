"""Local TTS helpers: speakable text (Latin, numbers), voice specs, wav output. Offline, no models needed."""
import tempfile
import unittest
from pathlib import Path

import numpy as np

import os

from tgcaller import lang, tts, voices
from tgcaller.speechtext import speakable


class SpeakableTest(unittest.TestCase):
    """Default (English) pack: numbers and symbols only; Latin words are left alone."""

    def test_numbers_and_versions(self):
        self.assertEqual(speakable("at 15 hours"), "at fifteen hours")
        self.assertEqual(speakable("release 1.3.3."), "release one point three point three.")
        self.assertEqual(speakable("50%"), "fifty percent")

    def test_latin_left_alone_by_default(self):
        self.assertEqual(speakable("Merged the PR via GitHub."), "Merged the PR via GitHub.")


class LatinModeTest(unittest.TestCase):
    """`speech.latin = true` with a tiny made-up pack: dictionary words, spelled abbreviations, transliteration."""

    PACK = """
[speech]
latin = true
num_lang = "en"
silent_e = "e"
translit = [["sh", "S"], ["a", "A"], ["b", "B"], ["c", "C"], ["d", "D"], ["e", "E"], ["i", "I"], ["m", "M"], ["n", "N"],
            ["o", "O"], ["r", "R"], ["s", "s"], ["t", "T"], ["u", "U"], ["k", "K"], ["q", "Q"], ["x", "X"]]
[speech.words]
pr = "pee-ar"
github = "git-hub"
[speech.letters]
r = "ar"
m = "em"
"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        (Path(self.tmp.name) / "p.toml").write_text(self.PACK, encoding="utf-8")
        lang.configure(Path(self.tmp.name) / "p.toml")

    def tearDown(self):
        lang.configure(os.environ.get("TEST_LANG_PACK") or None)
        self.tmp.cleanup()

    def test_dictionary_and_spelling(self):
        self.assertEqual(speakable("the PR on GitHub"), "TE pee-ar ON git-hub")
        self.assertEqual(speakable("RM"), "ar em")

    def test_camel_case_is_split(self):
        self.assertEqual(speakable("PrMaker"), "pee-ar MAKER")  # known word + transliterated rest


class VoiceSpecTest(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(voices.parse_spec("silero:aidar"), ("silero", "aidar"))
        self.assertEqual(voices.parse_spec("ru-RU-DmitryNeural"), ("edge", "ru-RU-DmitryNeural"))
        self.assertEqual(voices.parse_spec("edge:ru-RU-SvetlanaNeural"), ("edge", "ru-RU-SvetlanaNeural"))
        self.assertAlmostEqual(voices.rate_to_speed("+15%"), 1.15)
        self.assertAlmostEqual(voices.rate_to_speed("-10%"), 0.9)
        self.assertAlmostEqual(voices.rate_to_speed("x"), 1.0)
        with self.assertRaises(ValueError):
            voices.get_engine("nope:x")
        self.assertIsNone(tts.engine_for("ru-RU-DmitryNeural"))

    def test_wav_and_duration(self):
        p = Path(tempfile.mkdtemp()) / "x.wav"
        voices.write_wav(p, np.ones(4800, np.int16), 48000, lead_s=0.1)
        self.assertAlmostEqual(tts.duration(p), 0.2, places=3)


if __name__ == "__main__":
    unittest.main()

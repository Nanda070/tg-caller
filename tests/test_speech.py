"""Local TTS helpers: speakable text (Latin, numbers), voice specs, wav output. Offline, no models needed."""
import tempfile
import unittest
from pathlib import Path

import numpy as np

from tgcaller import tts, voices
from tgcaller.speechtext import speakable


class SpeakableTest(unittest.TestCase):
    def test_tech_words_and_acronyms(self):
        self.assertEqual(speakable("Глянул PR, CI зелёный."), "Глянул пи ар, си ай зелёный.")
        self.assertEqual(speakable("Сделал merge в main через GitHub."), "Сделал мёрдж в мейн через гитхаб.")
        self.assertIn("фикорд", speakable("PhoeCord обновил"))
        self.assertEqual(speakable("RMCord"), "ар эм корд")

    def test_numbers_and_versions(self):
        self.assertEqual(speakable("в 15 часов"), "в пятнадцать часов")
        self.assertEqual(speakable("релиз 1.3.3."), "релиз один точка три точка три.")
        self.assertEqual(speakable("50%"), "пятьдесят процентов")

    def test_no_latin_or_digits_left(self):
        out = speakable("QuestMaster v2, fix/usrbg-banner, Valorant 2026, ok?")
        self.assertFalse(any("a" <= ch.lower() <= "z" or ch.isdigit() for ch in out), out)

    def test_plain_russian_untouched(self):
        self.assertEqual(speakable("Ок, кидаю в сессию."), "Ок, кидаю в сессию.")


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

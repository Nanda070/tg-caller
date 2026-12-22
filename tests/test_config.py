"""Config defaults, config.toml / env precedence, fast mode only with a key."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tgcaller import config

BASE = {"TG_API_ID": "1", "TG_API_HASH": "h", "TG_TARGET": "@me"}


class ConfigTest(unittest.TestCase):
    def load(self, env, toml=None):
        tmp = Path(tempfile.mkdtemp())
        if toml is not None:
            (tmp / "config.toml").write_text(toml, encoding="utf-8")
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(config, "ROOT", tmp):
            return config.load_config()

    def test_defaults(self):
        c = self.load(BASE)
        self.assertEqual(c.whisper_model, "small")
        self.assertAlmostEqual(c.silence_s, 1.1)
        self.assertEqual(c.voice, config.DEFAULT_VOICE)
        self.assertEqual((c.stt_backend, c.stt_model, c.stt_device), ("onnx", "gigaam-v4-e2e-rnnt", "dml"))
        self.assertTrue(c.stt_resident)
        self.assertAlmostEqual(c.early_stt_s, 0.2)
        self.assertEqual((c.tts_rate, c.tts_pitch), ("+0%", "+0Hz"))
        self.assertTrue(c.barge_in and c.hangup_on_goodbye)
        self.assertAlmostEqual(c.eot_unfinished_s, 1.9)
        self.assertEqual(c.brain_model, "claude-haiku-5-5")

    def test_fast_mode_off_without_key(self):
        self.assertFalse(self.load(BASE).fast_mode)
        self.assertFalse(self.load({**BASE, "ANTHROPIC_API_KEY": "   "}).fast_mode)

    def test_fast_mode_on_with_key_and_can_be_forced_off(self):
        self.assertTrue(self.load({**BASE, "ANTHROPIC_API_KEY": "k"}).fast_mode)
        self.assertFalse(self.load({**BASE, "ANTHROPIC_API_KEY": "k", "FAST_MODE": "off"}).fast_mode)

    def test_toml_then_env_override(self):
        toml = 'whisper_model = "small"\ntts_rate = "+20%"\nsilence_s = 0.5\n'
        c = self.load(BASE, toml)
        self.assertEqual((c.whisper_model, c.tts_rate, c.silence_s), ("small", "+20%", 0.5))
        c = self.load({**BASE, "TTS_RATE": "+5%"}, toml)
        self.assertEqual(c.tts_rate, "+5%")

    def test_stt_settings(self):
        toml = 'stt_backend = "faster-whisper"\nstt_device = "cpu"\nstt_resident = false\nearly_stt_s = 0\ntts_voice = "piper:dmitri"\n'
        c = self.load(BASE, toml)
        self.assertEqual((c.stt_backend, c.stt_device, c.stt_resident, c.early_stt_s, c.voice),
                         ("faster-whisper", "cpu", False, 0.0, "piper:dmitri"))

    def test_group_settings(self):
        c = self.load(BASE)
        self.assertTrue(c.group_calls)
        self.assertEqual((c.group_chats, c.group_names, c.group_idle_s), ([], [], 600.0))
        toml = 'group_calls = false\ngroup_chats = [-100123, "@team"]\ngroup_idle_s = 60\ngroup_names = ["bot"]\n'
        c = self.load(BASE, toml)
        self.assertEqual((c.group_calls, c.group_chats, c.group_idle_s, c.group_names),
                         (False, ["-100123", "@team"], 60.0, ["bot"]))
        c = self.load({**BASE, "GROUP_CHATS": "-1, @x ,"}, toml)
        self.assertEqual(c.group_chats, ["-1", "@x"])

    def test_bad_number(self):
        with self.assertRaises(config.ConfigError):
            self.load({**BASE, "SILENCE_S": "abc"})


class LogRotation(unittest.TestCase):
    def test_big_log_is_put_aside_at_start(self):
        import tempfile
        from pathlib import Path
        from unittest import mock

        from tgcaller import config
        with tempfile.TemporaryDirectory() as d, mock.patch.object(config, "LOG_MAX_BYTES", 10):
            f = Path(d) / "x.log"
            config.rotate_log(f)   # none yet
            f.write_text("short")
            config.rotate_log(f)
            self.assertTrue(f.exists())
            f.write_text("longer than ten bytes")
            config.rotate_log(f)
            self.assertFalse(f.exists())
            self.assertTrue((Path(d) / "x.log.1").exists())


if __name__ == "__main__":
    unittest.main()

import unittest

import numpy as np

from tgcaller.vad import Segmenter

R = 48000


def tone(sec, amp=6000, f=300):
    t = np.arange(int(R * sec)) / R
    return (amp * np.sin(2 * np.pi * f * t)).astype("<i2").tobytes()


def quiet(sec, amp=40, seed=0):
    rng = np.random.default_rng(seed)
    return rng.normal(0, amp, int(R * sec)).astype("<i2").tobytes()


def feed(seg, data, chunk=1920):
    out = []
    for i in range(0, len(data), chunk):
        out += seg.push(data[i:i + chunk])
    return out


class VadTest(unittest.TestCase):
    def test_two_utterances(self):
        seg = Segmenter(R, 1, silence_s=1.0)
        data = quiet(1.0) + tone(1.5) + quiet(1.6) + tone(0.6) + quiet(1.5)
        out = feed(seg, data)
        self.assertEqual(len(out), 2)
        self.assertAlmostEqual(len(out[0]) / 16000, 1.5 + 1.0 + 0.3, delta=0.15)  # speech + silence tail + preroll
        self.assertEqual(out[0].dtype, np.float32)

    def test_short_blip_ignored(self):
        seg = Segmenter(R, 1)
        self.assertEqual(feed(seg, quiet(1) + tone(0.1) + quiet(2)), [])

    def test_noise_does_not_trigger(self):
        seg = Segmenter(R, 1)
        self.assertEqual(feed(seg, quiet(5, amp=200)), [])

    def test_max_length_cut(self):
        seg = Segmenter(R, 1, max_s=5.0)
        out = feed(seg, quiet(0.5) + tone(12) + quiet(1.5))
        self.assertGreaterEqual(len(out), 2)
        self.assertLessEqual(max(len(u) for u in out) / 16000, 5.1)

    def test_odd_chunk_sizes(self):
        seg = Segmenter(R, 1)
        out = feed(seg, quiet(1) + tone(1) + quiet(1.5), chunk=1001)  # not frame aligned, odd
        self.assertEqual(len(out), 1)

    def test_stereo_downmix(self):
        seg = Segmenter(R, 2)
        mono = np.frombuffer(quiet(1) + tone(1) + quiet(1.5), "<i2")
        st = np.repeat(mono, 2).astype("<i2").tobytes()
        self.assertEqual(len(feed(seg, st, chunk=3840)), 1)

    def test_flush(self):
        seg = Segmenter(R, 1)
        feed(seg, quiet(0.5) + tone(1.0))
        self.assertIsNotNone(seg.flush())


if __name__ == "__main__":
    unittest.main()

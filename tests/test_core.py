"""Tests with made-up sound, much faster than real time. No sound device is used."""
import math
import os
import sys
import tempfile
import threading
import time
import unittest
from array import array
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from ffrec import app, audio, engine, ffmpeg, winshell  # noqa: E402

RATE = 8000
FFMPEG = ffmpeg.find_ffmpeg()


class FakeSource:
    """Plays a list of (seconds, amplitude) and can run at a slightly wrong speed."""
    error = None

    def __init__(self, script, speed=1.0, rate=RATE):
        self.device = audio.Device("x", "fake", False, False)
        self.opened = threading.Event()
        self.opened.set()
        self.script = [[int(s * rate * speed), a] for s, a in script]
        self.ready = 0.0
        self.speed = speed
        self.taken = 0

    def feed(self, frames):
        left = sum(s[0] for s in self.script)
        self.ready = min(left, self.ready + frames * self.speed)

    def available(self):
        return int(self.ready)

    def take(self, frames):
        out = array("f")
        need = frames
        while need and self.script:
            count = min(need, self.script[0][0])
            out.extend([self.script[0][1], -self.script[0][1]] * count)
            self.script[0][0] -= count
            need -= count
            if not self.script[0][0]:
                self.script.pop(0)
        self.ready -= frames
        self.taken += frames
        return out.tobytes()

    start = stop = lambda self: None

    def join(self, timeout=None):
        pass


class FakeEncoder:
    error, size = None, 0

    def __init__(self):
        self.data, self.closed = array("f"), False

    def write(self, data):
        assert not self.closed
        self.data.frombytes(data)

    def close(self):
        self.closed = True

    def wait(self):
        pass

    @property
    def seconds(self):
        return len(self.data) / 2 / RATE


def record(sources, seconds, on_step=None, **options):
    made = []

    def make(part):
        made.append(FakeEncoder())
        return made[-1]
    rec = engine.Recorder(sources, RATE, make, **options)
    for i in range(int(seconds * 20)):
        for s in sources:
            s.feed(RATE // 20)
        if on_step:
            on_step(rec, i / 20)
        while not rec.full and rec.step():
            pass
    return rec, made


class EngineTest(unittest.TestCase):
    def test_limit_and_split_are_exact(self):
        rec, made = record([FakeSource([(100, .5)])], 100, limit=75, split=30)
        self.assertEqual([m.seconds for m in made], [30, 30, 15])
        self.assertTrue(rec.full)

    def test_pause(self):
        def on_step(rec, t):
            rec.paused = 10 <= t < 25
        rec, made = record([FakeSource([(40, .5)])], 40, on_step)
        self.assertAlmostEqual(made[0].seconds, 25, delta=.1)

    def test_wait_for_sound_keeps_the_start(self):
        rec, made = record([FakeSource([(20, 0), (5, .5)])], 25, wait_for_sound=True)
        self.assertAlmostEqual(made[0].seconds, 5.5, delta=.15)

    def test_silence_only_makes_no_file(self):
        rec, made = record([FakeSource([(20, 0)])], 20, wait_for_sound=True)
        self.assertEqual(made, [])

    def test_skip_silence(self):
        rec, made = record([FakeSource([(5, .5), (60, 0), (5, .5)])], 70, skip_silence=True)
        self.assertAlmostEqual(made[0].seconds, 12.5, delta=.2)  # 5 + 2 hold + .5 pre-roll + 5

    def test_short_pauses_survive_skip_silence(self):
        rec, made = record([FakeSource([(5, .5), (1.5, 0), (5, .5)])], 11.5, skip_silence=True)
        self.assertAlmostEqual(made[0].seconds, 11.5, delta=.05)

    def test_mix_adds_both(self):
        rec, made = record([FakeSource([(2, .25)]), FakeSource([(2, .5)])], 2)
        self.assertAlmostEqual(max(made[0].data), .75, places=4)

    def test_hours_of_clock_drift_stay_together(self):
        rate = 1000
        slow = FakeSource([(7200, .1)], rate=rate)
        fast = FakeSource([(7200, .1)], 1.0002, rate)
        rec = engine.Recorder([slow, fast], rate)
        worst = 0
        for _ in range(7200 * 5):
            slow.feed(rate // 5)
            fast.feed(rate // 5)
            while rec.step():
                pass
            worst = max(worst, fast.available() - slow.available())
        self.assertLess(worst / rate, .35)

    def test_device_that_never_opens_is_reported(self):
        source = FakeSource([(1, 0)])
        source.opened.clear()
        source.error = "in use"
        with self.assertRaisesRegex(OSError, "in use"):
            engine.Recorder([source], RATE).open_sources()


class SmallPartsTest(unittest.TestCase):
    def test_times(self):
        for text, seconds in (("", None), ("90", 5400), ("1:30", 5400), ("0:00:30", 30)):
            self.assertEqual(app.parse_length(text), seconds)
        for text in ("abc", "0", "1:99", "-5"):
            self.assertRaises(ValueError, app.parse_length, text)
        self.assertEqual(app.parse_position("1:15.5"), 75.5)
        self.assertEqual(app.show_position(3675.5), "1:01:15.5")

    def test_start_time_is_the_next_one(self):
        now = datetime(2026, 12, 31, 21, 30)
        self.assertEqual(app.parse_start("22:00", now), datetime(2026, 12, 31, 22, 0))
        self.assertEqual(app.parse_start("20:00", now), datetime(2027, 1, 1, 20, 0))
        self.assertRaises(ValueError, app.parse_start, "25:00", now)

    def test_hidden_window_opens_and_closes(self):
        tray = winshell.Tray("test")
        tray.start()
        self.assertTrue(tray.ready.wait(5))
        self.assertTrue(tray.hwnd)
        tray.close()
        self.assertFalse(tray.is_alive())


class GapTest(unittest.TestCase):
    def source(self, loopback):
        s = audio.Source(audio.Device("x", "x", loopback, False), 1000)
        s.filled = 0.0
        return s

    def test_loopback_gaps_keep_exact_time(self):
        s, t, sound = self.source(True), 0.0, 0
        for i in range(3000):  # 0.5 s of sound, 0.57 s of nothing, repeated
            t += .01
            if i % 107 < 50:
                s._received(bytes(10 * audio.FRAME_BYTES), t)
            else:
                s._fill_gap(t, .15)
        s._fill_gap(t, 0)
        self.assertAlmostEqual(s.available() / 1000, t, delta=.1)

    def test_late_packets_add_no_silence(self):
        for loopback in (True, False):
            s = self.source(loopback)
            s._received(bytes(10 * audio.FRAME_BYTES), .01)
            s._received(bytes(120 * audio.FRAME_BYTES), .13)  # 120 ms arriving at once
            self.assertEqual(s.available(), 130)


@unittest.skipUnless(FFMPEG, "ffmpeg is not installed")
class FfmpegTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)

    def path(self, name):
        return os.path.join(self.dir.name, name)

    def encode(self, name, quality, seconds=3, amplitude=.5, noise=0, **kw):
        rate = 44100
        wave = array("f")
        seed = 1
        for i in range(int(rate * seconds)):
            seed = seed * 1103515245 + 12345 & 0x7FFFFFFF
            v = amplitude * math.sin(i * .0627) + noise * (seed / 0x3FFFFFFF - 1)
            wave.extend((v, v))
        enc = ffmpeg.Encoder(FFMPEG, rate, quality.args(**kw), self.path(name))
        enc.write(wave.tobytes())
        enc.wait()
        self.assertIsNone(enc.error)
        return enc

    def volume(self, name, kind="max"):
        text = ffmpeg.run(FFMPEG, ["-i", self.path(name), "-af", "volumedetect", "-f", "null",
                                   "-"])[2]
        return float(text.split(kind + "_volume: ")[1].split()[0])

    def test_all_formats_and_options(self):
        jobs = []
        for fmt, (ext, qualities) in ffmpeg.FORMATS.items():
            for q, _ in qualities:
                for ch, rate in (("Same as source",) * 2, ("Mono", "48000 Hz"),
                                 ("Stereo", "44100 Hz")):
                    jobs.append(ffmpeg.Quality(fmt, q, ch, rate))
        for i, quality in enumerate(jobs):
            name = "a%d%s" % (i, quality.extension)
            self.encode(name, quality, 1)
            self.assertAlmostEqual(ffmpeg.duration(FFMPEG, self.path(name)), 1, delta=.08)

    def test_boost_normalize_and_limit(self):
        q = dict(fmt="WAV (uncompressed)", quality="16-bit")
        self.encode("plain.wav", ffmpeg.Quality(**q), amplitude=.05)
        self.encode("boost.wav", ffmpeg.Quality(boost="+10 dB", **q), amplitude=.05)
        self.assertAlmostEqual(self.volume("boost.wav") - self.volume("plain.wav"), 10, delta=.5)
        self.encode("loud.wav", ffmpeg.Quality(boost="+20 dB", **q), amplitude=.5)
        self.assertLess(self.volume("loud.wav"), -.2)
        self.encode("norm.wav", ffmpeg.Quality(normalize=True, **q), amplitude=.1)
        self.assertGreater(self.volume("norm.wav"), -6)
        self.assertAlmostEqual(ffmpeg.duration(FFMPEG, self.path("norm.wav")), 3, delta=.02)

    def test_noise_reduction(self):
        q = dict(fmt="WAV (uncompressed)", quality="16-bit")
        self.encode("n0.wav", ffmpeg.Quality(**q), 4, 0, noise=.01)
        self.encode("n1.wav", ffmpeg.Quality(denoise=True, **q), 4, 0, noise=.01)
        self.assertLess(self.volume("n1.wav", "mean"), self.volume("n0.wav", "mean") - 5)

    def test_tags_convert_and_trim(self):
        self.encode("src.wav", ffmpeg.Quality("WAV (uncompressed)", "16-bit"), 6)
        for fmt in ffmpeg.FORMATS:
            q = ffmpeg.Quality(fmt, ffmpeg.FORMATS[fmt][1][0][0])
            out = self.path("t" + q.extension)
            job = ffmpeg.Conversion(FFMPEG, self.path("src.wav"),
                                    q.args() + ffmpeg.tag_args("Тест = 1", "Me"), out)
            while not job.finished():
                time.sleep(.02)
            self.assertIsNone(job.error)
            self.assertIn("Тест = 1", ffmpeg.run(FFMPEG, ["-i", out])[2])
            cut = self.path("cut" + q.extension)
            ffmpeg.trim(FFMPEG, out, 1, 3.5, cut)
            self.assertAlmostEqual(ffmpeg.duration(FFMPEG, cut), 2.5, delta=.1)
            with self.assertRaises(OSError):
                ffmpeg.trim(FFMPEG, out, 1, 2, cut)  # never overwrites
        self.assertTrue(ffmpeg.waveform(FFMPEG, out, 300, 60).startswith(b"\x89PNG"))

    def test_errors_are_reported(self):
        enc = ffmpeg.Encoder(FFMPEG, 44100, ffmpeg.Quality().args(), self.path("no/dir/x.mp3"))
        with self.assertRaises(OSError):
            for _ in range(200):
                enc.write(bytes(80000))
        self.assertTrue(enc.error)

    def test_unique_path(self):
        open(self.path("a.mp3"), "w").close()
        self.assertEqual(ffmpeg.unique_path(self.path("a.mp3"), [self.path("a (2).mp3")]),
                         self.path("a (3).mp3"))


if __name__ == "__main__":
    unittest.main()

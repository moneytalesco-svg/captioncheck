#!/usr/bin/env python3
"""Tests for captioncheck.

These build tiny synthetic clips with ffmpeg (a flat background with a row of
white blocks where captions would be, plus a sine tone), then check that the
tool finds the band and measures loudness. Run with:

    python3 tests/test_captioncheck.py
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import captioncheck  # noqa: E402

BAND_TOP = 1180
BAND_BOTTOM = 1310
FRAME_W, FRAME_H = 1080, 1920


def draw_band_filter(top=BAND_TOP, bottom=BAND_BOTTOM):
    """Fake two lines of caption text out of white blocks."""
    parts = []
    y = top
    while y + 34 <= bottom:
        x = 60
        while x + 70 <= 1020:
            parts.append("drawbox=x=%d:y=%d:w=70:h=34:color=white:t=fill" % (x, y))
            x += 90
        y += 52
    return ",".join(parts) if parts else "null"


def make_clip(path, duration=3, band=True, audio=True, volume_db=0):
    cmd = ["ffmpeg", "-y", "-v", "error",
           "-f", "lavfi", "-i", "color=c=0x101820:s=%dx%d:d=%s:r=30"
           % (FRAME_W, FRAME_H, duration)]
    if audio:
        cmd += ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=%s" % duration]
    vf = draw_band_filter() if band else "null"
    if audio:
        af = "volume=%sdB" % volume_db if volume_db else "anull"
        cmd += ["-filter_complex", "[0:v]%s[v];[1:a]%s[a]" % (vf, af),
                "-map", "[v]", "-map", "[a]"]
    else:
        cmd += ["-filter_complex", "[0:v]%s[v]" % vf, "-map", "[v]"]
    cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-t", str(duration)]
    if audio:
        cmd += ["-c:a", "aac", "-b:a", "192k"]
    cmd += [path]
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.decode("utf-8", "replace")[-800:])


class Fixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not shutil.which("ffmpeg"):
            raise unittest.SkipTest("ffmpeg not installed")
        cls.tmp = tempfile.mkdtemp(prefix="captioncheck-test-")
        cls.clip = os.path.join(cls.tmp, "band.mp4")
        cls.quiet = os.path.join(cls.tmp, "quiet.mp4")
        cls.silent = os.path.join(cls.tmp, "silent.mp4")
        make_clip(cls.clip, volume_db=0)
        make_clip(cls.quiet, volume_db=-10)
        make_clip(cls.silent, audio=False)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)


class TestBandDetection(Fixture):
    def test_finds_band_position(self):
        report = captioncheck.analyse(self.clip, ["youtube-shorts"])
        band = report["caption_band"]
        self.assertTrue(band["detected"], band)
        self.assertLessEqual(abs(band["y0_px"] - BAND_TOP), 45,
                             "band top %s vs expected %s" % (band["y0_px"], BAND_TOP))
        self.assertLessEqual(abs(band["y1_px"] - BAND_BOTTOM), 60,
                             "band bottom %s vs expected %s" % (band["y1_px"], BAND_BOTTOM))
        self.assertIn(band["confidence"], ("medium", "high"))

    def test_flags_bottom_collision(self):
        report = captioncheck.analyse(self.clip, ["youtube-shorts", "instagram-reels"])
        checks = {c["platform"]: c for c in report["platform_checks"]}
        # 1920 - 672 = 1248 is the safe bottom edge on both platforms.
        self.assertEqual(checks["youtube-shorts"]["safe_bottom_y_px"], 1248)
        self.assertFalse(checks["youtube-shorts"]["ok"])
        self.assertEqual(checks["youtube-shorts"]["issues"][0]["zone"], "bottom UI")
        self.assertFalse(checks["instagram-reels"]["ok"])

    def test_safe_band_passes(self):
        report = captioncheck.analyse(self.clip, ["youtube-shorts"], caption_box="960,1200")
        check = report["platform_checks"][0]
        self.assertTrue(check["ok"], check["issues"])

    def test_caption_box_fractions(self):
        report = captioncheck.analyse(self.clip, ["youtube-shorts"], caption_box="0.5,0.625")
        band = report["caption_band"]
        self.assertEqual(band["y0_px"], 960)
        self.assertEqual(band["y1_px"], 1200)
        self.assertEqual(band["source"], "user-supplied")

    def test_caption_box_rejects_mixed_units(self):
        with self.assertRaises(captioncheck.CheckError):
            captioncheck.parse_box("0.5,1200", FRAME_W, FRAME_H)


class TestLoudness(Fixture):
    def test_measures_lufs_and_peak(self):
        loud = captioncheck.measure_loudness(self.clip)
        self.assertTrue(loud["present"], loud)
        self.assertLess(loud["integrated_lufs"], 0)
        self.assertLess(loud["true_peak_dbtp"], 0.5)

    def test_ten_db_difference_reads_as_ten_lu(self):
        a = captioncheck.measure_loudness(self.clip)["integrated_lufs"]
        b = captioncheck.measure_loudness(self.quiet)["integrated_lufs"]
        self.assertAlmostEqual(a - b, 10.0, delta=1.0)

    def test_no_audio_is_reported_not_crashed(self):
        report = captioncheck.analyse(self.silent, ["tiktok"])
        self.assertFalse(report["loudness"]["present"])
        self.assertIsNone(report["loudness_verdict"]["ok"])


class TestCli(Fixture):
    def test_json_output(self):
        res = subprocess.run([sys.executable, os.path.join(ROOT, "captioncheck.py"),
                              self.clip, "--platform", "tiktok", "--json"],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(res.returncode, 0, res.stderr.decode())
        data = json.loads(res.stdout.decode())
        self.assertEqual(data["platform_checks"][0]["platform"], "tiktok")
        self.assertEqual(data["video"]["width"], FRAME_W)

    def test_strict_exit_code(self):
        res = subprocess.run([sys.executable, os.path.join(ROOT, "captioncheck.py"),
                              self.clip, "--platform", "youtube-shorts", "--strict"],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(res.returncode, 2)

    def test_missing_file(self):
        res = subprocess.run([sys.executable, os.path.join(ROOT, "captioncheck.py"),
                              "/nope/missing.mp4"],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(res.returncode, 2)
        self.assertIn(b"no such file", res.stderr)


class TestBusyBackground(Fixture):
    """A moving, high-detail background is the hard case for detection."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.busy_cap = os.path.join(cls.tmp, "busy_cap.mp4")
        cls.busy_nocap = os.path.join(cls.tmp, "busy_nocap.mp4")
        for path, with_band in ((cls.busy_cap, True), (cls.busy_nocap, False)):
            vf = "scale=540:960," + (draw_band_filter(590, 655) if with_band else "null")
            cmd = ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                   "-i", "testsrc2=s=540x960:d=4:r=30", "-vf", vf,
                   "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                   "-t", "4", path]
            res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            if res.returncode != 0:
                raise RuntimeError(res.stderr.decode("utf-8", "replace")[-500:])

    def test_finds_band_on_busy_background(self):
        band = captioncheck.analyse(self.busy_cap, ["tiktok"])["caption_band"]
        self.assertTrue(band["detected"], band)
        self.assertLessEqual(abs(band["y0_px"] - 590), 20, band)
        # A background this busy can bleed into the band estimate below the
        # captions, so the tool must not claim high confidence here.
        self.assertIn(band["confidence"], ("low", "medium"), band)

    def test_does_not_invent_a_band_on_busy_background(self):
        band = captioncheck.analyse(self.busy_nocap, ["tiktok"])["caption_band"]
        self.assertFalse(band["detected"], band)


if __name__ == "__main__":
    unittest.main(verbosity=2)

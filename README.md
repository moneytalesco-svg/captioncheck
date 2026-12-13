# captioncheck

A small command-line checker for vertical video (Shorts, Reels, TikTok). It
answers two questions about a finished cut:

1. **Is the burned-in caption band inside the platform UI safe zone?** The
   bottom text stack, the right-side button column and the top bar all sit on
   top of your video. Captions that run into them get covered.
2. **Is the audio at a sane loudness, and how much gain can it take before it
   clips?**

It prints a report, exits non-zero in strict mode, and can emit JSON so a
render pipeline can fail a cut before it ships.

Requires Python 3.8+ and `ffmpeg`/`ffprobe` on `PATH`. No Python packages.

```
python3 captioncheck.py clip.mp4
```

## Install

```bash
git clone https://github.com/moneytalesco-svg/captioncheck.git
cd captioncheck
# nothing to install; just make sure ffmpeg is available
ffmpeg -version
```

macOS: `brew install ffmpeg`. Debian/Ubuntu: `sudo apt install ffmpeg`.

## What it reports

```
captioncheck 0.1.0
file: /home/sandbox/captioncheck/examples/demo.mp4
video: 1080x1920 (9:16 vertical), 30 fps, 6.00 s, h264

caption band (auto-detected): y 1180-1300 px  (61.5%-67.7% of height), x 120-825 px
  detection confidence: high (row edge density 0.066 vs 0.000 elsewhere)

safe-zone checks:
  YouTube Shorts   COLLIDES  (safe bottom edge y=1248 px)
      - bottom UI: caption band runs 52 px into the bottom overlay (safe bottom edge is y=1248 px)
  Instagram Reels  COLLIDES  (safe bottom edge y=1248 px)
      - bottom UI: caption band runs 52 px into the bottom overlay (safe bottom edge is y=1248 px)
  TikTok in-feed   COLLIDES  (safe bottom edge y=1260 px)
      - bottom UI: caption band runs 40 px into the bottom overlay (safe bottom edge is y=1260 px)
      - button column: caption band reaches into the button column (x 780-1080 px, from y 840 px down)

audio: -19.8 LUFS integrated, true peak -15.8 dBTP, LRA 0.0 LU
  target -14.0 LUFS, ceiling -1.0 dBTP: needs work
      - needs about +5.8 dB to reach -14.0 LUFS
```

That output is real: it comes from the clip the example script builds.

## Worked example

Build the demo clip (flat background, two lines of captions sitting too low,
a quiet tone) and check it:

```bash
bash examples/make_demo.sh examples/demo.mp4
python3 captioncheck.py examples/demo.mp4
```

The clip is 1080x1920. Its captions end at y 1300 px. Both YouTube Shorts and
Reels keep the bottom 672 px clear, so the safe bottom edge is y 1248 px: the
captions are covered by 52 px. The fix is to move the caption block up by at
least 52 px, which puts its bottom edge at 1248. TikTok's in-feed overlay is
slightly shorter (660 px, safe bottom y 1260) but its right-hand button column
starts at x 780 below y 840, and this caption block reaches x 825, so it also
loses its last ~45 px there.

Run the same check on your own cut:

```bash
# all three platforms
python3 captioncheck.py cut_v3.mp4

# one platform, and fail the build if the cut is not clean
python3 captioncheck.py cut_v3.mp4 --platform youtube-shorts --strict

# you already know where the captions sit, so skip detection
python3 captioncheck.py cut_v3.mp4 --caption-box 0.58,0.65
python3 captioncheck.py cut_v3.mp4 --caption-box 1150,1250
```

`--caption-box` takes `y0,y1` (the vertical band) or `x0,y0,x1,y1`. Values with
a `%` or at or below `1.0` are read as fractions of the frame; larger values are
pixels. A `y0,y1` box leaves the horizontal extent unknown, so left and right
margins are not checked.

## Safe zones

The numbers are fractions of the frame, so they scale to any resolution. The
pixel values below are what they work out to on a 1080x1920 canvas.

| Platform | Top | Bottom | Left | Right | Extra |
| --- | --- | --- | --- | --- | --- |
| YouTube Shorts | 288 px | 672 px | 48 px | 192 px | |
| Instagram Reels | 14% (269 px) | 35% (672 px) | 6% (65 px) | 6% (65 px) | |
| TikTok in-feed | 240 px | 660 px | 120 px | 120 px | button column from y 840 down, 180-300 px wide |

All three come from the platforms' **ad** guidance, which is stricter than
organic posting, so they work as a conservative bound. Sources, read
2026-12-14:

- TikTok, Instagram and YouTube safe zones with per-platform pixel values and
  the note that each comes from the platform's ad guide:
  <https://clipsdk.com/guides/tiktok-safe-zones>
- The same table plus the caveat that platforms publish these for ads only:
  <https://www.socialync.io/tools/safe-zones>
- Pixel margins and placement advice for the same three platforms:
  <https://clipzi.app/en/blog/shorts-tiktok-reels-safe-zones>

Two public readings of TikTok's template disagree on the button column: one
gives 180 px wide, the other a 300 px total right inset. This tool takes the
wider one, so a caption that passes is clear under both readings.

These guides also warn that the overlay depends on the phone, the app version
and how long the post caption is. Treat the numbers as margins with room to
spare, not a pixel-exact spec. If you want different margins, they are plain
fractions at the top of `captioncheck.py`.

## Loudness

Loudness is measured with ffmpeg's EBU R128 meter (`ebur128=peak=true`), which
gives integrated loudness in LUFS and true peak in dBTP. The default target is
-14 LUFS with a -1 dBTP ceiling, which is the usual figure for social video.

Worth knowing: **YouTube does not publish a loudness target.** -14 LUFS is the
level people measure on YouTube's playback and the number nearly every guide
recommends; YouTube turns louder uploads down and generally does not turn quiet
ones up. See:

- <https://thesoundgroup.com/reference/specs/youtube> ("about -14 LUFS
  integrated (measured, not published)")
- <https://www.pipelinevideo.com/blog/nobody-publishes-a-loudness-target/> (the
  case that per-platform LUFS tables are convention, not spec)

Override it when you master for something else:

```bash
python3 captioncheck.py cut.mp4 --target-lufs -16 --true-peak -2
```

The tool reports the gain needed to hit the target, and whether that gain would
push the true peak past the ceiling. It does not apply any processing; it only
measures and tells you what to do in your editor.

## How caption detection works

Frames are sampled at 1 fps, scaled to a 216-px-wide grey strip, and each row
gets a score: the share of pixels whose horizontal gradient is strong. The
median across frames suppresses moving backgrounds. The strongest run of rows
in the lower frame, with nearby runs merged across normal line gaps, becomes
the caption band. The horizontal extent is found the same way per column.

It is a heuristic, and it says so:

- `high` confidence means the band is far more edge-dense than its surroundings.
- `medium` means it is clearly there but the background is busy.
- `low` means "I found something, check it yourself" and the report tells you to
  use `--caption-box`.

On footage with a very detailed lower third (text-heavy graphics, dense
patterns), the estimate can bleed past the bottom of the real captions. If the
caption position is known from your template, pass `--caption-box` and skip
detection entirely.

## JSON and CI

```bash
python3 captioncheck.py cut.mp4 --json > report.json
```

The JSON has `video`, `caption_band`, `platform_checks` (one per platform, each
with `ok` and an `issues` list), `loudness` and `loudness_verdict`.

`--strict` exits 2 when any safe-zone check fails or the loudness verdict is not
OK, and 0 otherwise, so it drops straight into a render step:

```bash
python3 captioncheck.py out/final.mp4 --platform youtube-shorts --strict \
  || echo "fix captions or loudness before upload"
```

Exit codes: `0` report produced, `2` strict failure or bad input.

## Tests

```bash
python3 tests/test_captioncheck.py
```

The tests build their own fixtures with ffmpeg: a caption band drawn as white
blocks on a flat background, the same band on a busy moving test pattern, a clip
with no captions (which must not produce a band), audio at two levels 10 dB
apart (which must read as a 10 LU difference), and a clip with no audio track.

## Limits

- It checks placement, not legibility. Contrast, font size and reading speed are
  yours to judge.
- Safe zones are for a 9:16 canvas. Other ratios get a warning and approximate
  margins.
- One caption band per file. If a cut moves its captions between scenes, check
  the scenes separately with `--caption-box`.
- Loudness is measured over the whole file. Per-scene balance is not reported.

## License

MIT. See [LICENSE](LICENSE).

#!/usr/bin/env python3
"""captioncheck - a safe-zone and loudness checker for vertical video.

Checks two things that bite Shorts/Reels/TikTok creators on every cut:

  1. Whether the burned-in caption band sits inside the platform UI safe zone
     (bottom text stack, right-side button column, top bar).
  2. Whether the audio is at a sane loudness for short-form delivery, and how
     much gain it needs without clipping.

Requires Python 3.8+ and ffmpeg/ffprobe on PATH. No third-party packages.

MIT licensed. See README.md.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from statistics import median

VERSION = "0.1.0"

# Safe zones are expressed as fractions of the frame so they scale to any
# resolution. The pixel numbers in the comments are the published/measured
# values on a 1080x1920 reference frame; sources are listed in README.md.
#
# These come from each platform's ad guidance, which is stricter than organic
# posting, so they work as a conservative upper bound. Platforms move their UI.
PLATFORMS = {
    "youtube-shorts": {
        "label": "YouTube Shorts",
        "top": 288 / 1920,
        "bottom": 672 / 1920,
        "left": 48 / 1080,
        "right": 192 / 1080,
        "regions": [],
        "note": "Google Ads vertical 1080x1920 spec: 288 top, 672 bottom, 48 left, 192 right.",
    },
    "instagram-reels": {
        "label": "Instagram Reels",
        "top": 0.14,
        "bottom": 0.35,
        "left": 0.06,
        "right": 0.06,
        "regions": [],
        "note": "Meta ads guide: 14% top, 35% bottom, 6% left, 6% right.",
    },
    "tiktok": {
        "label": "TikTok in-feed",
        "top": 240 / 1920,
        "bottom": 660 / 1920,
        "left": 120 / 1080,
        "right": 120 / 1080,
        "regions": [
            # Button column on the right edge, from y=840 down. Two public
            # readings of TikTok's template disagree on whether the column is
            # 180 px or 300 px of total right inset, so take the wider one.
            {"name": "button column", "x0": 1 - 300 / 1080, "x1": 1.0,
             "y0": 840 / 1920, "y1": 1.0},
        ],
        "note": "TikTok in-feed ad template: 240 top, 660 bottom, 120 sides, "
                "button column 180-300 px from y 840 down.",
    },
}

DEFAULT_TARGET_LUFS = -14.0
DEFAULT_TRUE_PEAK_CEILING = -1.0
TARGET_TOLERANCE_LU = 1.0


class CheckError(Exception):
    pass


# --------------------------------------------------------------------------
# ffmpeg plumbing
# --------------------------------------------------------------------------

def _require_tools():
    missing = [t for t in ("ffmpeg", "ffprobe") if shutil.which(t) is None]
    if missing:
        raise CheckError(
            "missing required program(s): %s. Install ffmpeg and make sure it is on PATH."
            % ", ".join(missing)
        )


def _run(cmd):
    return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def probe_video(path):
    cmd = [
        "ffprobe", "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=width,height,r_frame_rate,codec_name,nb_frames",
        "-show_entries", "format=duration",
        "-of", "json", path,
    ]
    res = _run(cmd)
    if res.returncode != 0:
        raise CheckError("ffprobe could not read %s: %s"
                         % (path, res.stderr.decode("utf-8", "replace").strip()[:400]))
    data = json.loads(res.stdout.decode("utf-8", "replace") or "{}")
    streams = data.get("streams") or []
    if not streams:
        raise CheckError("%s has no video stream" % path)
    s = streams[0]
    width = int(s.get("width") or 0)
    height = int(s.get("height") or 0)
    fps = _parse_rate(s.get("r_frame_rate"))
    duration = _as_float((data.get("format") or {}).get("duration"))
    if duration is None:
        duration = _as_float(s.get("duration"))
    return {
        "width": width,
        "height": height,
        "codec": s.get("codec_name"),
        "fps": fps,
        "duration_s": duration,
        "aspect": _aspect_label(width, height),
    }


def _parse_rate(rate):
    if not rate or "/" not in str(rate):
        return _as_float(rate)
    num, den = str(rate).split("/", 1)
    try:
        num, den = float(num), float(den)
    except ValueError:
        return None
    return round(num / den, 3) if den else None


def _as_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _aspect_label(width, height):
    if not width or not height:
        return "unknown"
    g = _gcd(width, height)
    w, h = width // g, height // g
    ratio = width / height
    label = "%d:%d" % (w, h) if w <= 40 and h <= 40 else "%.3f:1" % ratio
    if abs(ratio - 9 / 16) < 0.005:
        label += " vertical"
    elif ratio > 1:
        label += " landscape"
    elif abs(ratio - 1) < 0.005:
        label += " square"
    return label


def _gcd(a, b):
    while b:
        a, b = b, a % b
    return a


def measure_loudness(path):
    """Run ffmpeg's EBU R128 meter (ebur128) and parse its summary."""
    cmd = [
        "ffmpeg", "-hide_banner", "-nostats", "-i", path,
        "-map", "0:a:0", "-af", "ebur128=peak=true", "-f", "null", "-",
    ]
    res = _run(cmd)
    err = res.stderr.decode("utf-8", "replace")
    if res.returncode != 0:
        if "matches no streams" in err or "does not contain any stream" in err:
            return {"present": False, "reason": "no audio stream"}
        return {"present": False, "reason": "ffmpeg could not decode audio: %s"
                % err.strip().splitlines()[-1][:200] if err.strip() else "ffmpeg failed"}

    summary = err.split("Summary:", 1)[-1] if "Summary:" in err else err
    integrated = re.search(r"I:\s*(-?\d+(?:\.\d+)?|-inf)\s*LUFS", summary)
    lra = re.search(r"LRA:\s*(-?\d+(?:\.\d+)?)\s*LU", summary)
    peak = re.search(r"Peak:\s*(-?\d+(?:\.\d+)?|-inf)\s*dBFS", summary)

    def num(m):
        if not m:
            return None
        raw = m.group(1)
        if raw.strip() == "-inf":
            return float("-inf")
        return float(raw)

    result = {
        "present": True,
        "integrated_lufs": num(integrated),
        "loudness_range_lu": num(lra),
        "true_peak_dbtp": num(peak),
    }
    if result["integrated_lufs"] is None:
        result["present"] = False
        result["reason"] = "could not read an integrated loudness value from ffmpeg output"
    return result


# --------------------------------------------------------------------------
# Caption band detection
# --------------------------------------------------------------------------

def detect_caption_band(path, width, height, samples=24, scale_width=216):
    """Estimate the burned-in caption band from row-wise edge density.

    Frames are sampled at 1 fps, downscaled to a narrow grey strip, and each
    row gets a score: the share of pixels whose horizontal gradient is strong.
    Taking the median across frames suppresses moving backgrounds; a moving
    camera leaves a much weaker, less stable trace than high-contrast text.
    The contiguous run of rows around the strongest peak is the band.
    """
    w = scale_width
    h = max(2, int(round(height * w / float(width))))
    if h % 2:
        h += 1
    cmd = [
        "ffmpeg", "-v", "error", "-i", path, "-map", "0:v:0",
        "-vf", "fps=1,scale=%d:%d:flags=area,format=gray" % (w, h),
        "-frames:v", str(samples), "-f", "rawvideo", "-",
    ]
    res = _run(cmd)
    raw = res.stdout
    frame_size = w * h
    if not raw or len(raw) < frame_size:
        return {"detected": False, "reason": "could not decode frames for detection"}

    frames = len(raw) // frame_size
    rows = []
    for i in range(frames):
        buf = raw[i * frame_size:(i + 1) * frame_size]
        scores = [0.0] * h
        for y in range(h):
            base = y * w
            prev = buf[base]
            edges = 0
            for x in range(1, w):
                v = buf[base + x]
                if abs(v - prev) > 28:
                    edges += 1
                prev = v
            scores[y] = edges / float(w - 1)
        rows.append(scores)

    per_row = [median([rows[i][y] for i in range(frames)]) for y in range(h)]

    # Smooth over ~9 rows so a band reads as one run, not a comb of text lines.
    k = 9
    half = k // 2
    smooth = []
    for y in range(h):
        lo, hi = max(0, y - half), min(h, y + half + 1)
        window = per_row[lo:hi]
        smooth.append(sum(window) / len(window))

    # Captions live in the lower part of a vertical frame; ignore the top 30%.
    start = int(h * 0.30)
    search = smooth[start:]
    if not search:
        return {"detected": False, "reason": "frame too small to analyse"}
    peak_val = max(search)
    if peak_val < 0.04:
        return {"detected": False,
                "reason": "no high-contrast text band found (row edge density peaked at %.3f)" % peak_val}

    peak = start + search.index(peak_val)
    threshold = max(0.04, peak_val * 0.5)

    # Collect every run of rows above the threshold, then merge runs that are
    # separated by a normal line gap so a two-line caption reads as one band.
    runs = []
    y = start
    while y < h:
        if smooth[y] >= threshold:
            run_start = y
            while y + 1 < h and smooth[y + 1] >= threshold:
                y += 1
            runs.append((run_start, y))
        y += 1
    if not runs:
        return {"detected": False, "reason": "no caption band found"}

    gap_max = max(2, int(round(0.035 * h)))
    groups = [[runs[0]]]
    for run in runs[1:]:
        if run[0] - groups[-1][-1][1] <= gap_max:
            groups[-1].append(run)
        else:
            groups.append([run])
    group = next((g for g in groups if g[0][0] <= peak <= g[-1][1]), groups[0])
    top, bottom = group[0][0], group[-1][1]

    # Trim tails that are much weaker than the peak: on busy footage the run
    # can bleed into a detailed background below the captions.
    strong = peak_val * 0.6
    while bottom > top and smooth[bottom] < strong:
        bottom -= 1
    while top < bottom and smooth[top] < strong:
        top += 1

    # Horizontal extent: count strong edges per column inside the band rows.
    band_rows = max(1, bottom - top + 1)
    cols = [0.0] * w
    for i in range(frames):
        buf = raw[i * frame_size:(i + 1) * frame_size]
        for y in range(top, bottom + 1):
            base = y * w
            prev = buf[base]
            for x in range(1, w):
                v = buf[base + x]
                if abs(v - prev) > 28:
                    cols[x] += 1
                prev = v
    cols = [c / float(frames * band_rows) for c in cols]
    col_peak = max(cols) if cols else 0.0
    col_threshold = max(0.02, col_peak * 0.2)
    hits = [x for x, c in enumerate(cols) if c >= col_threshold]
    if hits and col_peak > 0:
        x_first, x_last = hits[0], hits[-1]
    else:
        x_first, x_last = 0, w - 1
    spans_frame = (x_last - x_first) >= 0.97 * w

    outside = [v for y, v in enumerate(smooth) if y < top - 2 or y > bottom + 2]
    baseline = median(outside) if outside else 0.0
    ratio = peak_val / baseline if baseline > 1e-6 else float("inf")

    if ratio >= 6 or (peak_val >= 0.30 and ratio >= 3):
        confidence = "high"
    elif ratio >= 2.8:
        confidence = "medium"
    else:
        confidence = "low"

    band_frac = (bottom - top + 1) / float(h)
    if ratio < 1.9 or band_frac > 0.45 or band_frac < 0.02:
        return {
            "detected": False,
            "reason": "no distinct high-contrast band in the lower frame "
                      "(edge density %.3f vs %.3f background, band covers %.0f%% of the frame); "
                      "pass --caption-box if you know where the captions sit"
                      % (peak_val, baseline, band_frac * 100),
        }

    def to_px(y):
        return int(round(y * height / float(h)))

    x0_px = 0 if spans_frame else int(round(x_first * width / float(w)))
    x1_px = width if spans_frame else int(round((x_last + 1) * width / float(w)))

    return {
        "detected": True,
        "x0_px": x0_px,
        "x1_px": x1_px,
        "x_known": True,
        "y0_px": to_px(top),
        "y1_px": to_px(bottom + 1),
        "y0_frac": round(to_px(top) / float(height), 4),
        "y1_frac": round(to_px(bottom + 1) / float(height), 4),
        "confidence": confidence,
        "peak_row_edge_density": round(peak_val, 3),
        "background_row_edge_density": round(baseline, 3),
        "contrast_ratio": round(ratio, 2) if ratio != float("inf") else None,
        "frames_sampled": frames,
        "method": "median row edge density over sampled frames",
    }


# --------------------------------------------------------------------------
# Safe-zone checking
# --------------------------------------------------------------------------

def parse_box(value, width, height):
    """Parse --caption-box: 'y0,y1' or 'x0,y0,x1,y1'.

    Numbers with a '%' or <= 1.0 are read as fractions of the frame; larger
    numbers are pixels. Mixing the two is not allowed. A two-value box fixes
    only the vertical band; the horizontal extent is left unknown.
    """
    parts = [p.strip() for p in str(value).split(",") if p.strip()]
    if len(parts) not in (2, 4):
        raise CheckError("--caption-box takes y0,y1 or x0,y0,x1,y1 (got %r)" % value)

    dims = ["h", "h"] if len(parts) == 2 else ["w", "h", "w", "h"]
    vals = []
    fractional = 0
    for t in parts:
        if t.endswith("%"):
            vals.append(float(t[:-1]) / 100.0)
            fractional += 1
        else:
            f = float(t)
            vals.append(f)
            if f <= 1.0:
                fractional += 1
    if 0 < fractional < len(parts):
        raise CheckError("--caption-box mixes fractions and pixels: %r" % value)
    if fractional:
        vals = [v * (width if d == "w" else height) for v, d in zip(vals, dims)]

    if len(vals) == 2:
        box = {"x0": 0.0, "y0": vals[0], "x1": float(width), "y1": vals[1], "x_known": False}
    else:
        box = {"x0": vals[0], "y0": vals[1], "x1": vals[2], "y1": vals[3], "x_known": True}
    if box["y1"] <= box["y0"]:
        raise CheckError("--caption-box needs y1 > y0")
    if box["x_known"] and box["x1"] <= box["x0"]:
        raise CheckError("--caption-box needs x1 > x0")
    return box


def check_platform(platform_key, box, width, height):
    p = PLATFORMS[platform_key]
    top = p["top"] * height
    bottom_start = (1 - p["bottom"]) * height
    left_end = p["left"] * width
    right_start = (1 - p["right"]) * width

    issues = []
    if box["y1"] > bottom_start + 0.5:
        issues.append({
            "zone": "bottom UI",
            "overlap_px": int(round(box["y1"] - bottom_start)),
            "detail": "caption band runs %d px into the bottom overlay (safe bottom edge is y=%d px)"
                      % (round(box["y1"] - bottom_start), round(bottom_start)),
        })
    if box["y0"] < top - 0.5:
        issues.append({
            "zone": "top bar",
            "overlap_px": int(round(top - box["y0"])),
            "detail": "caption band starts %d px inside the top overlay (safe top edge is y=%d px)"
                      % (round(top - box["y0"]), round(top)),
        })
    x_known = box.get("x_known", True)
    if x_known and box["x0"] < left_end - 0.5:
        issues.append({
            "zone": "left margin",
            "overlap_px": int(round(left_end - box["x0"])),
            "detail": "caption band runs %d px into the left margin (safe left edge is x=%d px)"
                      % (round(left_end - box["x0"]), round(left_end)),
        })
    if x_known and box["x1"] > right_start + 0.5:
        issues.append({
            "zone": "right margin",
            "overlap_px": int(round(box["x1"] - right_start)),
            "detail": "caption band runs %d px into the right margin (safe right edge is x=%d px)"
                      % (round(box["x1"] - right_start), round(right_start)),
        })
    for region in p["regions"]:
        rx0, rx1 = region["x0"] * width, region["x1"] * width
        ry0, ry1 = region["y0"] * height, region["y1"] * height
        if x_known and box["x1"] > rx0 and box["x0"] < rx1 and box["y1"] > ry0 and box["y0"] < ry1:
            issues.append({
                "zone": region["name"],
                "overlap_px": int(round(min(box["x1"], rx1) - max(box["x0"], rx0))),
                "detail": "caption band reaches into the %s (x %d-%d px, from y %d px down)"
                          % (region["name"], round(rx0), round(rx1), round(ry0)),
            })

    return {
        "platform": platform_key,
        "label": p["label"],
        "safe_area_px": {
            "x0": round(left_end), "y0": round(top),
            "x1": round(right_start), "y1": round(bottom_start),
        },
        "safe_bottom_y_px": round(bottom_start),
        "ok": not issues,
        "issues": issues,
        "source_note": p["note"],
    }


# --------------------------------------------------------------------------
# Loudness verdict
# --------------------------------------------------------------------------

def loudness_verdict(loudness, target_lufs, ceiling_dbtp):
    if not loudness.get("present"):
        return {"ok": None, "reason": loudness.get("reason", "no audio")}
    integrated = loudness["integrated_lufs"]
    peak = loudness["true_peak_dbtp"]
    gain = round(target_lufs - integrated, 2)
    peak_after = None if peak is None else round(peak + gain, 2)
    max_gain = None if peak is None else round(ceiling_dbtp - peak, 2)

    notes = []
    ok = True
    if abs(gain) > TARGET_TOLERANCE_LU:
        ok = False
        if gain > 0:
            notes.append("needs about +%.1f dB to reach %.1f LUFS" % (gain, target_lufs))
        else:
            notes.append("about %.1f dB louder than %.1f LUFS" % (abs(gain), target_lufs))
    if peak_after is not None and peak_after > ceiling_dbtp + 0.05:
        ok = False
        notes.append("adding %.1f dB would put true peak at %.1f dBTP, above the %.1f dBTP ceiling; "
                     "limit it or apply only +%.1f dB" % (gain, peak_after, ceiling_dbtp, max_gain))

    return {
        "ok": ok,
        "target_lufs": target_lufs,
        "true_peak_ceiling_dbtp": ceiling_dbtp,
        "gain_needed_db": gain,
        "max_gain_before_ceiling_db": max_gain,
        "true_peak_after_gain_dbtp": peak_after,
        "notes": notes,
    }


# --------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------

def analyse(path, platforms, caption_box=None, target_lufs=DEFAULT_TARGET_LUFS,
            ceiling=DEFAULT_TRUE_PEAK_CEILING, samples=24):
    if not os.path.exists(path):
        raise CheckError("no such file: %s" % path)
    _require_tools()

    video = probe_video(path)
    width, height = video["width"], video["height"]
    if not width or not height:
        raise CheckError("could not read frame size from %s" % path)

    if caption_box:
        box = parse_box(caption_box, width, height)
        band = {
            "detected": True,
            "source": "user-supplied",
            "x0_px": round(box["x0"]), "y0_px": round(box["y0"]),
            "x1_px": round(box["x1"]), "y1_px": round(box["y1"]),
            "x_known": box["x_known"],
            "y0_frac": round(box["y0"] / height, 4),
            "y1_frac": round(box["y1"] / height, 4),
        }
    else:
        band = detect_caption_band(path, width, height, samples=samples)
        band["source"] = "auto-detected"
        if band.get("detected"):
            box = {"x0": band["x0_px"], "y0": band["y0_px"],
                   "x1": band["x1_px"], "y1": band["y1_px"],
                   "x_known": band.get("x_known", True)}
        else:
            box = None

    checks = []
    if box:
        checks = [check_platform(p, box, width, height) for p in platforms]

    loudness = measure_loudness(path)
    verdict = loudness_verdict(loudness, target_lufs, ceiling)

    return {
        "file": os.path.abspath(path),
        "tool_version": VERSION,
        "video": video,
        "caption_band": band,
        "platform_checks": checks,
        "loudness": loudness,
        "loudness_verdict": verdict,
    }


def render_text(report):
    v = report["video"]
    out = []
    out.append("captioncheck %s" % report["tool_version"])
    out.append("file: %s" % report["file"])
    out.append("video: %dx%d (%s), %s fps, %s s%s" % (
        v["width"], v["height"], v["aspect"],
        ("%.3f" % v["fps"]).rstrip("0").rstrip(".") if v["fps"] else "?",
        ("%.2f" % v["duration_s"]) if v["duration_s"] is not None else "?",
        (", " + v["codec"]) if v.get("codec") else "",
    ))
    if v["width"] and v["height"] and (v["width"] / float(v["height"])) > 0.7:
        out.append("note: this is not a 9:16 vertical frame; the safe zones assume a "
                   "1080x1920 canvas, so treat the margins as approximate")
    out.append("")

    band = report["caption_band"]
    if band.get("detected"):
        out.append("caption band (%s): y %d-%d px  (%.1f%%-%.1f%% of height), x %d-%d px" % (
            band["source"], band["y0_px"], band["y1_px"],
            band["y0_frac"] * 100, band["y1_frac"] * 100, band["x0_px"], band["x1_px"],
        ))
        if band.get("x_known") is False:
            out.append("  horizontal extent not given; left/right margins not checked")
        if band.get("confidence"):
            out.append("  detection confidence: %s (row edge density %.3f vs %.3f elsewhere)" % (
                band["confidence"], band["peak_row_edge_density"],
                band["background_row_edge_density"]))
            if band["confidence"] == "low":
                out.append("  low confidence: check an exact band with --caption-box y0,y1")
    else:
        out.append("caption band: not detected (%s)" % band.get("reason", "no band"))
        out.append("  pass --caption-box y0,y1 if you know where the captions sit")
    out.append("")

    if report["platform_checks"]:
        out.append("safe-zone checks:")
        for c in report["platform_checks"]:
            status = "OK" if c["ok"] else "COLLIDES"
            out.append("  %-16s %s  (safe bottom edge y=%d px)" % (
                c["label"], status, c["safe_bottom_y_px"]))
            for issue in c["issues"]:
                out.append("      - %s: %s" % (issue["zone"], issue["detail"]))
    else:
        out.append("safe-zone checks: skipped (no caption band)")
    out.append("")

    loud = report["loudness"]
    if loud.get("present"):
        out.append("audio: %.1f LUFS integrated, true peak %.1f dBTP, LRA %.1f LU" % (
            loud["integrated_lufs"], loud["true_peak_dbtp"],
            loud["loudness_range_lu"] if loud["loudness_range_lu"] is not None else float("nan")))
        verdict = report["loudness_verdict"]
        out.append("  target %.1f LUFS, ceiling %.1f dBTP: %s" % (
            verdict["target_lufs"], verdict["true_peak_ceiling_dbtp"],
            "OK" if verdict["ok"] else "needs work"))
        for note in verdict["notes"]:
            out.append("      - %s" % note)
    else:
        out.append("audio: not measured (%s)" % loud.get("reason", "no audio"))
    return "\n".join(out)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="captioncheck",
        description="Check caption safe zones and loudness for vertical video "
                    "(Shorts, Reels, TikTok).",
    )
    parser.add_argument("video", help="video file to check")
    parser.add_argument("--platform", action="append", choices=sorted(PLATFORMS),
                        help="platform to check; repeatable (default: all)")
    parser.add_argument("--caption-box",
                        help="caption band as y0,y1 or x0,y0,x1,y1, in pixels or "
                             "as fractions/percentages (default: auto-detect)")
    parser.add_argument("--target-lufs", type=float, default=DEFAULT_TARGET_LUFS,
                        help="integrated loudness target (default: %.1f)" % DEFAULT_TARGET_LUFS)
    parser.add_argument("--true-peak", type=float, default=DEFAULT_TRUE_PEAK_CEILING,
                        help="true peak ceiling in dBTP (default: %.1f)" % DEFAULT_TRUE_PEAK_CEILING)
    parser.add_argument("--samples", type=int, default=24,
                        help="frames to sample for detection (default: 24)")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("--strict", action="store_true",
                        help="exit 2 when a check fails (useful in CI)")
    parser.add_argument("--version", action="version", version="captioncheck " + VERSION)
    args = parser.parse_args(argv)

    platforms = args.platform or list(PLATFORMS.keys())
    try:
        report = analyse(args.video, platforms, args.caption_box,
                         args.target_lufs, args.true_peak, args.samples)
    except CheckError as exc:
        sys.stderr.write("captioncheck: %s\n" % exc)
        return 2

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(render_text(report))

    if args.strict:
        failed = any(not c["ok"] for c in report["platform_checks"])
        if report["loudness_verdict"].get("ok") is False:
            failed = True
        return 2 if failed else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())

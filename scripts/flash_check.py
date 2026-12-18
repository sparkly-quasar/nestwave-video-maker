#!/usr/bin/env python3
"""Check a video for flashing that may trigger photosensitive seizures.

Follows the rules PEAT (the Trace Center's Photosensitive Epilepsy Analysis
Tool) and the Harding test apply, from WCAG 2.3.1 and ITU-R BT.1702:

- a *general flash* is a pair of opposing changes in relative luminance of
  10% or more of full white, where the darker state is below 0.80;
- a *red flash* is a pair of opposing changes of more than 20 in
  (R - G - B) x 320, counted where red is at least 80% of the colour;
- a video fails where more than 3 flashes happen within one second over at
  least a quarter of a 10-degree field of view, taken here as a third of the
  screen's width and height (PEAT's assumption for a 1024x768 screen).

The picture is averaged into 48x27 cells first (each about 40 pixels at
1080p), so this is an approximation: a fine pattern that flickers pixel by
pixel isn't caught. It's a guide, not a certification.

    scripts/flash_check.py video.mp4 [--start S] [--duration S]
"""

import argparse
import shutil
import subprocess
import sys

GRID_W, GRID_H = 48, 27
REGION_W, REGION_H = GRID_W // 3, GRID_H // 3   # a 10-degree field
REGION_SHARE = 0.25
LUM_STEP, DARK_LIMIT = 0.10, 0.80
RED_STEP = 20.0
MAX_FLASHES = 3


def _linear(c):
    c /= 255.0
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


_LIN = [_linear(float(i)) for i in range(256)]


class _Cell:
    """Counts the opposing transitions of one measure in one cell."""
    __slots__ = ("lo", "hi", "last", "times")

    def __init__(self, v):
        self.lo = self.hi = v
        self.last = 0
        self.times = []

    def add(self, v, t, step, dark_limit):
        self.lo, self.hi = min(self.lo, v), max(self.hi, v)
        if self.last != 1 and v - self.lo >= step and self.lo < dark_limit:
            self.last, self.lo, self.hi = 1, v, v
            self.times.append(t)
        elif self.last != -1 and self.hi - v >= step and v < dark_limit:
            self.last, self.lo, self.hi = -1, v, v
            self.times.append(t)
        while self.times and self.times[0] <= t - 1.0:
            self.times.pop(0)
        return len(self.times) // 2  # flashes in the last second


def _over_area(over):
    """Does any 10-degree region have at least a quarter of its cells over?"""
    need = REGION_SHARE * REGION_W * REGION_H
    if sum(map(sum, over)) < need:
        return False
    # summed-area table over the grid
    sat = [[0] * (GRID_W + 1) for _ in range(GRID_H + 1)]
    for y in range(GRID_H):
        row = 0
        for x in range(GRID_W):
            row += over[y][x]
            sat[y + 1][x + 1] = sat[y][x + 1] + row
    for y in range(GRID_H - REGION_H + 1):
        for x in range(GRID_W - REGION_W + 1):
            n = (sat[y + REGION_H][x + REGION_W] - sat[y][x + REGION_W] - sat[y + REGION_H][x] + sat[y][x])
            if n >= need:
                return True
    return False


def analyze_frames(frames, fps):
    """`frames`: iterable of GRID_W x GRID_H RGB24 frames (bytes).
    Returns {"frames", "seconds", "max_flashes", "failing" (list of
    (start, end) seconds), "red_failing"}."""
    lum = red = None
    worst = 0
    failing, red_failing = [], []
    n = 0
    for n, frame in enumerate(frames):
        t = n / fps
        lums, reds = [], []
        for i in range(0, GRID_W * GRID_H * 3, 3):
            r, g, b = _LIN[frame[i]], _LIN[frame[i + 1]], _LIN[frame[i + 2]]
            lums.append(0.2126 * r + 0.7152 * g + 0.0722 * b)
            total = r + g + b
            reds.append(max(r - g - b, 0.0) * 320 if total > 0 and r / total >= 0.8 else 0.0)
        if lum is None:
            lum = [_Cell(v) for v in lums]
            red = [_Cell(v) for v in reds]
            continue
        over = [[0] * GRID_W for _ in range(GRID_H)]
        red_over = [[0] * GRID_W for _ in range(GRID_H)]
        for i in range(GRID_W * GRID_H):
            f = lum[i].add(lums[i], t, LUM_STEP, DARK_LIMIT)
            worst = max(worst, f)
            if f > MAX_FLASHES:
                over[i // GRID_W][i % GRID_W] = 1
            if red[i].add(reds[i], t, RED_STEP, float("inf")) > MAX_FLASHES:
                red_over[i // GRID_W][i % GRID_W] = 1
        for flags, spans in ((over, failing), (red_over, red_failing)):
            if _over_area(flags):
                if spans and t - spans[-1][1] <= 1.5 / fps:
                    spans[-1] = (spans[-1][0], t)
                else:
                    spans.append((t, t))
    count = n + 1 if lum is not None else 0
    return {"frames": count, "seconds": count / fps if fps else 0, "max_flashes": worst,
            "failing": failing, "red_failing": red_failing}


def video_frames(path, ffmpeg="ffmpeg", fps=30, start=None, duration=None):
    cmd = [ffmpeg, "-v", "error"]
    if start is not None:
        cmd += ["-ss", str(start)]
    if duration is not None:
        cmd += ["-t", str(duration)]
    cmd += ["-i", path, "-an", "-vf", "fps={},scale={}:{}:flags=area".format(fps, GRID_W, GRID_H),
            "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE)
    size = GRID_W * GRID_H * 3
    try:
        while True:
            frame = proc.stdout.read(size)
            if len(frame) < size:
                break
            yield frame
    finally:
        proc.stdout.close()
        proc.wait()


def analyze_video(path, ffmpeg="ffmpeg", fps=30, start=None, duration=None):
    return analyze_frames(video_frames(path, ffmpeg, fps, start, duration), fps)


def _fmt(t):
    return "{}:{:05.2f}".format(int(t // 60), t % 60)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("video")
    parser.add_argument("--start", type=float)
    parser.add_argument("--duration", type=float)
    parser.add_argument("--ffmpeg", default=shutil.which("ffmpeg") or "ffmpeg")
    args = parser.parse_args(argv)
    result = analyze_video(args.video, args.ffmpeg, start=args.start, duration=args.duration)
    print("{} s checked. Most flashes in one second in any area: {}.".format(
        round(result["seconds"], 1), result["max_flashes"]))
    for label, spans in (("General flash", result["failing"]), ("Red flash", result["red_failing"])):
        if spans:
            print("{} over the limit at:".format(label))
            for a, b in spans:
                print("  {} - {}".format(_fmt(a), _fmt(b)))
    ok = not result["failing"] and not result["red_failing"]
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Nestwave Video Maker.

Turn a recorded DJ set (audio) plus a still image or a looping video into a
YouTube-ready 16:9 MP4.

    python3 nestwave_video_maker.py                 # opens the GUI
    python3 nestwave_video_maker.py --audio set.wav --visual cover.png --out set.mp4

Standard library only (plus tkinter for the GUI). Needs ffmpeg and ffprobe.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
except ImportError:  # pragma: no cover - depends on the Python build
    tk = None

__version__ = "0.1.0"
APP_NAME = "Nestwave Video Maker"

AUDIO_EXTS = (".wav", ".flac", ".mp3", ".aiff", ".aif", ".m4a")
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp")
VIDEO_EXTS = (".mp4", ".mov", ".webm", ".gif")

RESOLUTIONS = {"1080": (1920, 1080), "1440": (2560, 1440), "2160": (3840, 2160)}
DEFAULT_RES = "1080"
FPS = 30
DEFAULT_PREVIEW_SECONDS = 20
PREVIEW_MIN_SECONDS, PREVIEW_MAX_SECONDS = 15, 30

# GUI apps on macOS start with a minimal PATH that leaves out Homebrew and
# MacPorts, so look in the usual install locations too.
EXTRA_TOOL_DIRS = (
    "/opt/homebrew/bin",
    "/usr/local/bin",
    "/opt/local/bin",
    "/usr/bin",
    "/snap/bin",
    r"C:\ffmpeg\bin",
)

FFMPEG_INSTALL_HINTS = """\
Install ffmpeg (it includes ffprobe), then try again:

macOS
    brew install ffmpeg            (Homebrew, https://brew.sh)
    sudo port install ffmpeg       (MacPorts)

Windows
    winget install Gyan.FFmpeg
    or: choco install ffmpeg  /  scoop install ffmpeg
    Then open a new terminal or restart this app so PATH is refreshed.

Linux
    sudo apt install ffmpeg        (Debian, Ubuntu)
    sudo dnf install ffmpeg        (Fedora, with RPM Fusion enabled for libx264)
    sudo pacman -S ffmpeg          (Arch)

Check it works with:  ffmpeg -version"""


class VideoMakerError(Exception):
    """A problem the user can fix: bad input, missing tool, ffmpeg failure."""


class FFmpegNotFound(VideoMakerError):
    pass


class Cancelled(VideoMakerError):
    pass


# --------------------------------------------------------------------------
# Pure helpers (no I/O): unit-tested in tests/test_command.py
# --------------------------------------------------------------------------

def visual_kind(path: str) -> str:
    """Return "image" or "video" based on the file extension."""
    ext = os.path.splitext(path)[1].lower()
    if ext in IMAGE_EXTS:
        return "image"
    if ext in VIDEO_EXTS:
        return "video"
    raise ValueError(
        "Unsupported visual file type {!r}. Use an image ({}) or a video ({}).".format(
            ext or path, ", ".join(IMAGE_EXTS), ", ".join(VIDEO_EXTS)
        )
    )


def normalize_res(res) -> str:
    """Accept 1080, "1080" or "1080p" and return the RESOLUTIONS key."""
    key = str(res).strip().lower().rstrip("p")
    if key not in RESOLUTIONS:
        raise ValueError(
            "Unsupported resolution {!r}. Choose one of: {}.".format(res, ", ".join(RESOLUTIONS))
        )
    return key


def _norm_path(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def check_not_input(out: str, inputs) -> None:
    """Raise ValueError if `out` names one of the input files (by path)."""
    out_n = _norm_path(out)
    for p in inputs:
        if p and _norm_path(p) == out_n:
            raise ValueError("Refusing to overwrite an input file: {}".format(p))


def _framing_filter(width: int, height: int, fill: bool) -> str:
    """Scale to the frame, then either pad (fit) or crop (fill)."""
    if fill:
        framing = (
            "scale={w}:{h}:force_original_aspect_ratio=increase:flags=lanczos,"
            "crop={w}:{h}"
        )
    else:
        framing = (
            "scale={w}:{h}:force_original_aspect_ratio=decrease:flags=lanczos,"
            "pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=black"
        )
    return framing.format(w=width, h=height) + ",setsar=1"


# Convert to BT.709 limited-range yuv420p (what YouTube expects).
_TO_BT709 = "scale=out_color_matrix=bt709:out_range=tv,format=yuv420p"


def build_video_filter(width: int, height: int, fill: bool) -> str:
    """Filter for an image or video: frame it, convert to BT.709 yuv420p,
    and set the output frame rate."""
    return _framing_filter(width, height, fill) + "," + _TO_BT709 + ",fps={}".format(FPS)


def _even(x: float) -> int:
    return max(2, int(round(x / 2.0)) * 2)


def _bars_graph(audio: str, w: int, h: int) -> str:
    """Winamp-style LED spectrum bars (green/yellow/red) under an oscilloscope."""
    bars_h = _even(h * 5 / 9)
    scope_h = _even(h * 11 / 36)
    columns = 40
    col_w = w // columns
    row_h = max(bars_h // 40, 3)
    scope_base_h = _even(scope_h * 1280 / w)  # scope drawn at 1280 wide, then scaled
    # The spectrum is drawn small (160x400), averaged into 40 columns and
    # blown up with nearest-neighbour, which is far cheaper than drawing it at
    # full size. Only the top 240 of 400 rows are kept: with a log (dB) scale
    # that shows roughly the loudest 70 dB, so the bars move instead of
    # sitting half full. The colour gradient is drawn once and repeated, and
    # the glow is blurred at quarter size.
    return (
        "[{a}]asplit=2[va1][va2];"
        "color=black:s=160x400:r={fps}[vbk1];"
        "[va1]showfreqs=s=160x400:mode=bar:ascale=log:fscale=log:win_size=4096:"
        "cmode=combined:colors=white:rate={fps}:averaging=2[vfq];"
        "[vbk1][vfq]overlay=shortest=1,crop=160:240:0:0,"
        "scale={cols}:240:flags=area,scale={w}:{bh}:flags=neighbor,"
        "drawgrid=w={cw}:h=100000:t={ct}:c=black,"
        "drawgrid=w=100000:h={rh}:t={rt}:c=black,format=gbrp[vbars];"
        "gradients=s={w}x{bh}:c0=0xff2a1a:c1=0xffd21e:c2=0x28ff50:nb_colors=3:"
        "x0={cx}:y0=0:x1={cx}:y1={by}:speed=0.00001:rate={fps},"
        "trim=end_frame=1,loop=loop=-1:size=1,format=gbrp[vgrad];"
        "[vbars][vgrad]blend=all_mode=multiply:shortest=1[vcbars];"
        "color=black:s=1280x{sbh}:r={fps}[vbk2];"
        "[va2]showwaves=s=1280x{sbh}:mode=p2p:draw=full:colors=0x60ffa0:rate={fps}:scale=lin[vsc];"
        "[vbk2][vsc]overlay=shortest=1,scale={w}:{sh}:flags=bicubic,format=gbrp[vscope];"
        "[vscope][vcbars]vstack,pad={w}:{h}:0:(oh-ih)/2:black,format=gbrp,split[vg0][vg1];"
        "[vg1]scale={qw}:{qh}:flags=area,gblur=sigma={glow},scale={w}:{h}:flags=bilinear,format=gbrp[vglow];"
        "[vg0][vglow]blend=all_mode=screen,format=gbrp[viz]"
    ).format(
        a=audio, w=w, h=h, fps=FPS, bh=bars_h, by=bars_h - 1, sh=scope_h,
        sbh=scope_base_h, cols=columns, cw=col_w, ct=max(round(col_w * 3 / 16), 1),
        rh=row_h, rt=max(round(row_h * 0.3), 1), cx=w // 2,
        qw=_even(w / 4), qh=_even(h / 4), glow=round(1.5 * h / 720, 2),
    )


def _spectrum_graph(audio: str, w: int, h: int) -> str:
    """Constant-Q spectrum (bars per musical note) over a scrolling sonogram."""
    return "[{a}]showcqt=s={w}x{h}:fps={fps}:axis=0,format=gbrp[viz]".format(
        a=audio, w=w, h=h, fps=FPS)


def _scope_graph(audio: str, w: int, h: int) -> str:
    """Stereo vectorscope with trails and colour cycling, mirrored four ways."""
    return (
        "color=black:s=720x720:r={fps}[vbk];"
        "[{a}]avectorscope=s=720x720:mode=lissajous:draw=line:scale=cbrt:zoom=1.2:"
        "rc=255:gc=120:bc=40:rf=60:gf=60:bf=60:rate={fps}[vvs];"
        "[vbk][vvs]overlay=shortest=1,format=gbrp,lagfun=decay=0.93,"
        "hue=h=t*36:s=1.6,format=gbrp,split[vs0][vs1];"
        "[vs1]hflip[vs2];[vs0][vs2]blend=all_mode=lighten,format=gbrp,split[vs3][vs4];"
        "[vs4]vflip[vs5];[vs3][vs5]blend=all_mode=lighten,format=gbrp,split[vk0][vk1];"
        "[vk1]gblur=sigma=12,format=gbrp[vkg];"
        "[vk0][vkg]blend=all_mode=screen,scale={h}:{h}:flags=bicubic,"
        "pad={w}:{h}:(ow-iw)/2:0:black,format=gbrp[viz]"
    ).format(a=audio, w=w, h=h, fps=FPS)


# Note: blend runs on RGB (gbrp) frames on purpose. Some filters only accept
# YUV, and blending YUV chroma planes with multiply/screen tints everything.
VISUALIZERS = {
    "bars": ("Classic bars + scope", _bars_graph),
    "spectrum": ("Spectrum (constant-Q)", _spectrum_graph),
    "scope": ("Mirrored scope", _scope_graph),
}


def normalize_visualizer(style):
    if style in (None, "", "none"):
        return None
    if style not in VISUALIZERS:
        raise ValueError(
            "Unknown visualizer {!r}. Choose one of: {}.".format(style, ", ".join(VISUALIZERS)))
    return style


def build_visualizer_graph(style, width, height, audio_input, background_input=None, fill=False):
    """filter_complex for a visualizer, optionally screen-blended over a
    framed background image/video. Output label: [vout]."""
    # The bars' full-frame RGB blending is slow above 1080p, so draw them at
    # 1080p and upscale. Upscaling after the YUV conversion is about twice as
    # fast as upscaling RGB, so do that when there's no background.
    upscale = style == "bars" and height > 1080
    draw_w, draw_h = (1920, 1080) if upscale else (width, height)
    graph = VISUALIZERS[style][1](audio_input, draw_w, draw_h)
    if background_input is None:
        tail = _TO_BT709
        if upscale:
            tail += ",scale={}:{}:flags=bicubic".format(width, height)
        return graph + ";[viz]{},fps={}[vout]".format(tail, FPS)
    if upscale:
        graph += ";[viz]scale={}:{}:flags=bicubic,format=gbrp[vizup]".format(width, height)
    graph += (
        ";[{bg}]{frame},fps={fps},format=gbrp[vbg]"
        ";[vbg][{viz}]blend=all_mode=screen:shortest=1,{conv},fps={fps}[vout]"
    ).format(bg=background_input, frame=_framing_filter(width, height, fill), fps=FPS,
             viz="vizup" if upscale else "viz", conv=_TO_BT709)
    return graph


def build_ffmpeg_command(
    audio: str,
    visual: str,
    out: str,
    res=DEFAULT_RES,
    fill: bool = False,
    preview: bool = False,
    ffmpeg: str = "ffmpeg",
    progress: bool = True,
    visualizer=None,
    preview_seconds=DEFAULT_PREVIEW_SECONDS,
    preview_start: float = 0.0,
) -> list:
    """Build the ffmpeg argument list. Pure: touches no files.

    Without a visualizer, `visual` (image or video) is required. With one,
    `visual` is an optional background the visualizer is blended over."""
    key = normalize_res(res)
    style = normalize_visualizer(visualizer)
    if not visual and style is None:
        raise ValueError("Choose an image or video, or a visualizer.")
    kind = visual_kind(visual) if visual else None
    check_not_input(out, (audio, visual))
    width, height = RESOLUTIONS[key]

    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-y", "-loglevel", "error"]
    if progress:
        cmd += ["-nostats", "-progress", "pipe:1"]

    if kind == "image":
        # Read the still at 1 fps so it is scaled once a second; the fps
        # filter then duplicates frames up to 30 fps, which is cheap.
        cmd += ["-loop", "1", "-framerate", "1", "-i", visual]
    elif kind == "video":
        cmd += ["-stream_loop", "-1", "-i", visual]
    if preview:
        preview_seconds = check_preview_length(preview_seconds)
        if preview_start:
            cmd += ["-ss", "{:.3f}".format(float(preview_start))]  # seeks the audio only
    cmd += ["-i", audio]
    a = 1 if kind else 0  # index of the audio input

    if style is None:
        cmd += ["-map", "0:v:0", "-map", "1:a:0", "-map_metadata", "1"]
        cmd += ["-vf", build_video_filter(width, height, fill)]
    else:
        graph = build_visualizer_graph(
            style, width, height, "{}:a:0".format(a), "0:v:0" if kind else None, fill)
        cmd += ["-filter_complex", graph]
        cmd += ["-map", "[vout]", "-map", "{}:a:0".format(a), "-map_metadata", str(a)]
    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18"]
    if kind == "image" and style is None:
        cmd += ["-tune", "stillimage"]
    cmd += [
        "-pix_fmt", "yuv420p",
        "-colorspace", "bt709",
        "-color_primaries", "bt709",
        "-color_trc", "bt709",
        "-color_range", "tv",
        "-r", str(FPS),
    ]
    cmd += ["-c:a", "aac", "-profile:a", "aac_low", "-b:a", "384k", "-ar", "48000", "-ac", "2"]
    cmd += ["-movflags", "+faststart", "-shortest"]
    if preview:
        cmd += ["-t", "{:g}".format(preview_seconds)]
    cmd += ["-f", "mp4", out]
    return cmd


def parse_progress_seconds(line: str):
    """Return the encoded time in seconds from an ffmpeg -progress line, or None."""
    key, _, value = line.strip().partition("=")
    if key in ("out_time_us", "out_time_ms"):  # both are microseconds
        try:
            return max(int(value), 0) / 1_000_000
        except ValueError:  # "N/A" early in the encode
            return None
    return None


def parse_timecode(text) -> float:
    """Parse seconds, "mm:ss" or "h:mm:ss" (fractions allowed) into seconds."""
    if isinstance(text, (int, float)):
        value = float(text)
    else:
        parts = str(text).strip().split(":")
        if not 1 <= len(parts) <= 3 or any(p.strip() == "" for p in parts):
            raise ValueError("Not a time: {!r}. Use seconds, mm:ss or h:mm:ss.".format(text))
        try:
            numbers = [float(p) for p in parts]
        except ValueError:
            raise ValueError("Not a time: {!r}. Use seconds, mm:ss or h:mm:ss.".format(text))
        if any(n < 0 for n in numbers) or any(n >= 60 for n in numbers[1:]):
            raise ValueError("Not a time: {!r}. Use seconds, mm:ss or h:mm:ss.".format(text))
        value = 0.0
        for n in numbers:
            value = value * 60 + n
    if value < 0:
        raise ValueError("Time can't be negative: {!r}".format(text))
    return value


def check_preview_length(seconds) -> float:
    seconds = float(seconds)
    if not PREVIEW_MIN_SECONDS <= seconds <= PREVIEW_MAX_SECONDS:
        raise ValueError("Preview length must be {}-{} seconds.".format(
            PREVIEW_MIN_SECONDS, PREVIEW_MAX_SECONDS))
    return seconds


def choose_preview_start(duration: float, length: float, requested=None) -> float:
    """Where a preview starts: the requested time, or the middle of the set,
    kept inside the audio so the preview is full length when possible."""
    latest = max(duration - length, 0.0)
    if requested is None:
        start = latest / 2.0
    else:
        start = float(requested)
    return round(min(max(start, 0.0), latest), 3)


def format_hms(seconds: float) -> str:
    seconds = max(int(round(seconds)), 0)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return "{}:{:02d}:{:02d}".format(h, m, s) if h else "{}:{:02d}".format(m, s)


def suggest_output_path(audio: str, visual: str = "") -> str:
    """<audio name>.mp4 next to the audio, unless that would clash with the visual."""
    stem = os.path.splitext(audio)[0]
    candidate = stem + ".mp4"
    if visual and _norm_path(candidate) == _norm_path(visual):
        candidate = stem + " (YouTube).mp4"
    return candidate


# --------------------------------------------------------------------------
# Running ffmpeg
# --------------------------------------------------------------------------

def _subprocess_kwargs() -> dict:
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if getattr(sys, "frozen", False):
        # PyInstaller bundles may set library paths meant for the bundle;
        # give ffmpeg the environment the user started with.
        env = dict(os.environ)
        for var in ("LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH"):
            orig = env.pop(var + "_ORIG", None)
            if orig is not None:
                env[var] = orig
            else:
                env.pop(var, None)
        kwargs["env"] = env
    return kwargs


def find_tool(name: str):
    found = shutil.which(name)
    if found:
        return found
    dirs = [os.path.dirname(os.path.abspath(sys.argv[0] or __file__))]
    dirs += [d for d in EXTRA_TOOL_DIRS if os.path.isdir(d)]
    for d in dirs:
        found = shutil.which(name, path=d)
        if found:
            return found
    return None


def require_ffmpeg():
    """Return (ffmpeg, ffprobe) paths or raise FFmpegNotFound with install hints."""
    ffmpeg, ffprobe = find_tool("ffmpeg"), find_tool("ffprobe")
    missing = [n for n, p in (("ffmpeg", ffmpeg), ("ffprobe", ffprobe)) if not p]
    if missing:
        raise FFmpegNotFound(
            "{} not found on PATH.\n\n{}".format(" and ".join(missing), FFMPEG_INSTALL_HINTS)
        )
    return ffmpeg, ffprobe


def probe_duration(path: str, ffprobe: str = "ffprobe") -> float:
    cmd = [
        ffprobe, "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        path,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, **_subprocess_kwargs())
    if result.returncode != 0:
        raise VideoMakerError(
            "ffprobe couldn't read {}:\n{}".format(path, result.stderr.strip())
        )
    try:
        duration = float(result.stdout.strip().splitlines()[0])
    except (ValueError, IndexError):
        raise VideoMakerError("ffprobe reported no duration for {}".format(path))
    if duration <= 0:
        raise VideoMakerError("{} has no audio length".format(path))
    return duration


def run_ffmpeg(cmd, total_seconds: float, on_progress=None, cancel_event=None) -> None:
    """Run ffmpeg with -progress pipe:1, reporting (fraction, seconds) as it goes."""
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
        **_subprocess_kwargs()
    )
    errors = []

    def drain_stderr():
        for line in proc.stderr:
            errors.append(line)
            del errors[:-40]

    def stop():
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    def watch_cancel():
        while proc.poll() is None:
            if cancel_event.wait(0.2):
                stop()
                return

    threading.Thread(target=drain_stderr, daemon=True).start()
    if cancel_event is not None:
        threading.Thread(target=watch_cancel, daemon=True).start()

    try:
        for line in proc.stdout:
            seconds = parse_progress_seconds(line)
            if seconds is not None and on_progress:
                on_progress(min(seconds / total_seconds, 1.0) if total_seconds else 0.0, seconds)
            elif line.startswith("progress=end") and on_progress:
                on_progress(1.0, total_seconds)
        proc.wait()
    except KeyboardInterrupt:
        stop()
        raise Cancelled("Cancelled.")

    if cancel_event is not None and cancel_event.is_set():
        raise Cancelled("Cancelled.")
    if proc.returncode != 0:
        time.sleep(0.1)  # let the stderr thread catch up
        detail = "".join(errors).strip() or "(no error output)"
        message = "ffmpeg failed (exit code {}):\n{}".format(proc.returncode, detail)
        if "libx264" in detail and ("Unknown encoder" in detail or "not found" in detail):
            message += "\n\nThis ffmpeg build has no libx264 encoder.\n\n" + FFMPEG_INSTALL_HINTS
        raise VideoMakerError(message)


def _same_file(a: str, b: str) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return _norm_path(a) == _norm_path(b)


def make_video(
    audio: str,
    visual: str,
    out: str,
    res=DEFAULT_RES,
    fill: bool = False,
    preview: bool = False,
    on_progress=None,
    cancel_event=None,
    visualizer=None,
    preview_seconds=DEFAULT_PREVIEW_SECONDS,
    preview_start=None,
) -> float:
    """Render the video. Writes to <out>.part and renames on success, so a
    cancelled or failed render never leaves a partial file (or clobbers an
    existing one). Returns the audio duration in seconds."""
    ffmpeg, ffprobe = require_ffmpeg()
    for label, path in (("Audio", audio), ("Visual", visual)):
        if label == "Visual" and not visual and visualizer:
            continue  # background is optional with a visualizer
        if not os.path.isfile(path):
            raise VideoMakerError("{} file not found: {}".format(label, path))
    check_not_input(out, (audio, visual))
    if os.path.exists(out) and any(_same_file(out, p) for p in (audio, visual) if p):
        raise ValueError("Refusing to overwrite an input file: {}".format(out))
    out_dir = os.path.dirname(os.path.abspath(out))
    if not os.path.isdir(out_dir):
        raise VideoMakerError("Output folder doesn't exist: {}".format(out_dir))

    if preview:
        preview_seconds = check_preview_length(preview_seconds)
    duration = probe_duration(audio, ffprobe)
    start = 0.0
    total = duration
    if preview:
        start = choose_preview_start(duration, preview_seconds, preview_start)
        total = min(preview_seconds, duration - start)
    part = out + ".part"
    cmd = build_ffmpeg_command(audio, visual, part, res, fill, preview, ffmpeg=ffmpeg,
                               visualizer=visualizer, preview_seconds=preview_seconds,
                               preview_start=start)
    try:
        run_ffmpeg(cmd, total, on_progress, cancel_event)
        os.replace(part, out)
    finally:
        if os.path.exists(part):
            try:
                os.remove(part)
            except OSError:
                pass
    return duration


def open_path(path: str, reveal: bool = False) -> None:
    """Open a file with the default app, or reveal it in the file manager."""
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", "-R", path] if reveal else ["open", path])
        elif os.name == "nt":
            if reveal:
                subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
            else:
                os.startfile(path)  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["xdg-open", os.path.dirname(path) if reveal else path])
    except OSError:
        pass


# --------------------------------------------------------------------------
# Updates from GitHub releases
# --------------------------------------------------------------------------

GITHUB_REPO = "sparkly-quasar/nestwave-video-maker"
RELEASES_API = "https://api.github.com/repos/{}/releases/latest".format(GITHUB_REPO)
RELEASES_PAGE = "https://github.com/{}/releases/latest".format(GITHUB_REPO)
MAC_APP_ASSET = "Nestwave-Video-Maker-macOS.zip"
SCRIPT_ASSET = "nestwave_video_maker.py"
CHECKSUMS_ASSET = "SHA256SUMS"
UPDATE_CHECK_INTERVAL = 24 * 3600


def parse_version(text) -> tuple:
    """"v1.2.3" -> (1, 2, 3, 1). A pre-release ("1.2.3-beta") ends in 0 so it
    sorts before the matching release."""
    m = re.match(r"^\s*v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:[-+.]?(.+))?\s*$", str(text))
    if not m:
        raise ValueError("Not a version: {!r}".format(text))
    numbers = tuple(int(g or 0) for g in m.groups()[:3])
    return numbers + ((0,) if m.group(4) else (1,))


def is_newer(latest, current) -> bool:
    try:
        return parse_version(latest) > parse_version(current)
    except ValueError:
        return False


def pick_update_asset(release: dict, frozen: bool, platform: str):
    """Return (kind, url): "mac-app", "script", or "page" (just show the release)."""
    assets = {a.get("name"): a.get("browser_download_url") for a in release.get("assets") or []}
    has_sums = CHECKSUMS_ASSET in assets
    if frozen and platform == "darwin" and MAC_APP_ASSET in assets and has_sums:
        return "mac-app", assets[MAC_APP_ASSET]
    if not frozen and SCRIPT_ASSET in assets and has_sums:
        return "script", assets[SCRIPT_ASSET]
    return "page", release.get("html_url") or RELEASES_PAGE


def parse_checksums(text: str) -> dict:
    """Parse `shasum -a 256` output into {file name: hex digest}."""
    sums = {}
    for line in text.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and re.fullmatch(r"[0-9a-fA-F]{64}", parts[0]):
            sums[parts[1].lstrip("*").strip()] = parts[0].lower()
    return sums


def settings_path() -> str:
    if sys.platform == "darwin":
        base = os.path.expanduser("~/Library/Application Support/" + APP_NAME)
    elif os.name == "nt":
        base = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), APP_NAME)
    else:
        base = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"),
                            "nestwave-video-maker")
    return os.path.join(base, "settings.json")


def load_settings() -> dict:
    try:
        with open(settings_path(), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings(settings: dict) -> None:
    path = settings_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".tmp", "w", encoding="utf-8") as fh:
            json.dump(settings, fh, indent=2)
        os.replace(path + ".tmp", path)
    except OSError:
        pass


def update_check_due(settings: dict, now: float) -> bool:
    if os.environ.get("NESTWAVE_NO_UPDATE_CHECK"):
        return False
    if not settings.get("auto_update_check", True):
        return False
    return now - float(settings.get("last_update_check", 0)) >= UPDATE_CHECK_INTERVAL


def _ssl_context():
    import ssl
    ctx = ssl.create_default_context()
    # Bundled or python.org builds may have no CA certificates configured;
    # macOS and most Linux systems ship a PEM bundle here.
    if not ctx.cert_store_stats().get("x509_ca"):
        for pem in ("/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt"):
            if os.path.exists(pem):
                ctx.load_verify_locations(pem)
                break
    return ctx


def _http_open(url: str, timeout: float):
    import urllib.request
    request = urllib.request.Request(url, headers={
        "User-Agent": "nestwave-video-maker/" + __version__,
        "Accept": "application/vnd.github+json" if "api.github.com" in url else "*/*",
    })
    return urllib.request.urlopen(request, timeout=timeout, context=_ssl_context())


def _http_get(url: str, timeout: float = 15) -> bytes:
    with _http_open(url, timeout) as response:
        return response.read()


def _download(url: str, dest: str, timeout: float = 60) -> str:
    """Stream url to dest; return its SHA-256."""
    digest = hashlib.sha256()
    with _http_open(url, timeout) as response, open(dest, "wb") as fh:
        while True:
            chunk = response.read(1 << 16)
            if not chunk:
                break
            digest.update(chunk)
            fh.write(chunk)
    return digest.hexdigest()


def check_for_update(fetch=None):
    """Ask GitHub for the latest release. Returns a dict describing a newer
    release, or None when up to date. Raises VideoMakerError if offline."""
    fetch = fetch or _http_get
    try:
        release = json.loads(fetch(RELEASES_API).decode("utf-8"))
    except Exception as exc:
        if getattr(exc, "code", None) == 404:  # no published release yet
            return None
        raise VideoMakerError("Couldn't check for updates: {}".format(exc))
    tag = str(release.get("tag_name") or "")
    if release.get("draft") or release.get("prerelease") or not is_newer(tag, __version__):
        return None
    return {
        "version": tag.lstrip("vV"),
        "tag": tag,
        "notes": (release.get("body") or "").strip(),
        "url": release.get("html_url") or RELEASES_PAGE,
        "release": release,
    }


def _expected_sha(info: dict, asset_name: str, fetch) -> str:
    assets = {a.get("name"): a.get("browser_download_url") for a in info["release"].get("assets") or []}
    sums = parse_checksums(fetch(assets[CHECKSUMS_ASSET]).decode("utf-8", "replace"))
    if asset_name not in sums:
        raise VideoMakerError("The release has no checksum for {}.".format(asset_name))
    return sums[asset_name]


def install_script_update(info: dict, target: str = None, fetch=None, download=None) -> str:
    """Replace this .py file with the release's copy. Returns the path."""
    fetch, download = fetch or _http_get, download or _download
    target = os.path.abspath(target or __file__)
    if os.path.isdir(os.path.join(os.path.dirname(target), ".git")):
        raise VideoMakerError("This copy is a git checkout. Update it with:  git pull")
    kind, url = pick_update_asset(info["release"], False, sys.platform)
    if kind != "script":
        raise VideoMakerError("This release has no script to install. Download it from:\n" + info["url"])
    expected = _expected_sha(info, SCRIPT_ASSET, fetch)
    new = target + ".new"
    try:
        if download(url, new) != expected:
            raise VideoMakerError("The download didn't match its checksum; nothing was changed.")
        with open(new, encoding="utf-8") as fh:
            source = fh.read()
        compile(source, target, "exec")
        found = re.search(r'^__version__ = "([^"]+)"', source, re.M)
        if not found or found.group(1) != info["version"]:
            raise VideoMakerError("The downloaded file isn't version {}; nothing was changed.".format(
                info["version"]))
        shutil.copy2(target, target + ".bak")
        os.replace(new, target)
    finally:
        if os.path.exists(new):
            os.remove(new)
    return target


def running_app_bundle():
    """Path of the .app this process runs from (frozen macOS builds), else None."""
    if not (getattr(sys, "frozen", False) and sys.platform == "darwin"):
        return None
    path = os.path.abspath(sys.executable)
    while path and path != os.path.dirname(path):
        if path.endswith(".app"):
            return path
        path = os.path.dirname(path)
    return None


def _bundle_info(app: str) -> dict:
    import plistlib
    with open(os.path.join(app, "Contents", "Info.plist"), "rb") as fh:
        return plistlib.load(fh)


def install_mac_app_update(info: dict, app: str = None, fetch=None, download=None) -> str:
    """Download the release's .app, verify it, and swap it in for this one."""
    fetch, download = fetch or _http_get, download or _download
    app = app or running_app_bundle()
    if not app:
        raise VideoMakerError("Not running from a Mac app bundle.")
    kind, url = pick_update_asset(info["release"], True, "darwin")
    if kind != "mac-app":
        raise VideoMakerError("This release has no Mac app to install. Download it from:\n" + info["url"])
    expected = _expected_sha(info, MAC_APP_ASSET, fetch)
    work = tempfile.mkdtemp(prefix="nestwave-update-")
    try:
        archive = os.path.join(work, MAC_APP_ASSET)
        if download(url, archive) != expected:
            raise VideoMakerError("The download didn't match its checksum; nothing was changed.")
        unpacked = os.path.join(work, "app")
        subprocess.run(["ditto", "-x", "-k", archive, unpacked], check=True, capture_output=True)
        apps = [d for d in os.listdir(unpacked) if d.endswith(".app")]
        if len(apps) != 1:
            raise VideoMakerError("The download doesn't contain a single app.")
        new_app = os.path.join(unpacked, apps[0])
        check = subprocess.run(["codesign", "--verify", "--deep", "--strict", new_app],
                               capture_output=True, text=True)
        if check.returncode != 0:
            raise VideoMakerError("The downloaded app's signature is invalid:\n" + check.stderr.strip())
        new_info, old_info = _bundle_info(new_app), _bundle_info(app)
        if new_info.get("CFBundleIdentifier") != old_info.get("CFBundleIdentifier"):
            raise VideoMakerError("The downloaded app isn't Nestwave Video Maker.")
        if new_info.get("CFBundleShortVersionString") != info["version"]:
            raise VideoMakerError("The downloaded app isn't version {}.".format(info["version"]))

        old = app + ".old"
        if os.path.exists(old):
            shutil.rmtree(old, ignore_errors=True)
        os.rename(app, old)  # the running copy keeps working from here
        try:
            subprocess.run(["ditto", new_app, app], check=True, capture_output=True)
        except (OSError, subprocess.CalledProcessError):
            shutil.rmtree(app, ignore_errors=True)
            os.rename(old, app)
            raise VideoMakerError("Couldn't replace {}; the old version was kept.".format(app))
        return app
    except OSError as exc:
        raise VideoMakerError("Update failed: {}".format(exc))
    finally:
        shutil.rmtree(work, ignore_errors=True)


def cleanup_after_update() -> None:
    """Remove the previous app bundle left behind by an update."""
    app = running_app_bundle()
    if app and os.path.isdir(app + ".old"):
        shutil.rmtree(app + ".old", ignore_errors=True)


def relaunch() -> None:
    """Start the updated copy; the caller should then quit."""
    app = running_app_bundle()
    if app:
        subprocess.Popen(["/bin/sh", "-c", 'sleep 1; open -n "$1"', "sh", app])
    else:
        subprocess.Popen([sys.executable, os.path.abspath(__file__)], **_subprocess_kwargs())


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nestwave_video_maker",
        description="Make a YouTube-ready 16:9 MP4 from a DJ set and an image or looping video. "
        "Run with no arguments to open the GUI.",
    )
    parser.add_argument("--audio", help="audio file: " + " ".join(AUDIO_EXTS))
    parser.add_argument("--visual", help="image or video: " + " ".join(IMAGE_EXTS + VIDEO_EXTS)
                        + " (with --visualizer: optional background)")
    parser.add_argument("--visualizer", choices=list(VISUALIZERS),
                        help="draw an audio visualizer: "
                        + ", ".join("{} = {}".format(k, v[0]) for k, v in VISUALIZERS.items()))
    parser.add_argument("--out", help="output .mp4 path")
    parser.add_argument("--res", default=DEFAULT_RES, choices=list(RESOLUTIONS),
                        help="output height (default %(default)s)")
    parser.add_argument("--fill", action="store_true",
                        help="crop to fill the frame instead of fitting with black bars")
    parser.add_argument("--preview", action="store_true",
                        help="only render a short preview (see --preview-length/--preview-start)")
    parser.add_argument("--preview-length", type=float, default=DEFAULT_PREVIEW_SECONDS,
                        metavar="SECONDS",
                        help="preview length, {}-{} seconds (default %(default)g)".format(
                            PREVIEW_MIN_SECONDS, PREVIEW_MAX_SECONDS))
    parser.add_argument("--preview-start", metavar="TIME",
                        help="where the preview starts: seconds, mm:ss or h:mm:ss "
                        "(default: the middle of the set)")
    parser.add_argument("--check-update", action="store_true",
                        help="check GitHub for a newer release and exit")
    parser.add_argument("--update", action="store_true",
                        help="download and install the latest release, if newer")
    parser.add_argument("--version", action="version", version="%(prog)s " + __version__)
    return parser


def run_update_cli(install: bool) -> int:
    try:
        info = check_for_update()
    except VideoMakerError as exc:
        sys.stderr.write("{}\n".format(exc))
        return 1
    if info is None:
        print("Nestwave Video Maker {} is up to date.".format(__version__))
        return 0
    print("Version {} is available (you have {}): {}".format(info["version"], __version__, info["url"]))
    if not install:
        return 0
    try:
        if running_app_bundle():
            path = install_mac_app_update(info)
        else:
            path = install_script_update(info)
    except VideoMakerError as exc:
        sys.stderr.write("{}\n".format(exc))
        return 1
    print("Updated {} to {}.".format(path, info["version"]))
    return 0


def run_cli(argv) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    if args.check_update or args.update:
        return run_update_cli(install=args.update)
    required = ("audio", "out") if args.visualizer else ("audio", "visual", "out")
    missing = ["--" + n for n in required if not getattr(args, n)]
    if missing:
        parser.error("missing " + ", ".join(missing))

    out = args.out if os.path.splitext(args.out)[1] else args.out + ".mp4"
    try:
        check_preview_length(args.preview_length)
        preview_start = None if args.preview_start is None else parse_timecode(args.preview_start)
    except ValueError as exc:
        parser.error(str(exc))
    started = time.monotonic()
    last = [0.0]

    def on_progress(fraction, seconds):
        now = time.monotonic()
        if now - last[0] < 0.25 and fraction < 1.0:
            return
        last[0] = now
        sys.stderr.write("\r  {:5.1f}%  {} encoded  ".format(fraction * 100, format_hms(seconds)))
        sys.stderr.flush()

    try:
        make_video(args.audio, args.visual or "", out, args.res, args.fill, args.preview,
                   on_progress, visualizer=args.visualizer,
                   preview_seconds=args.preview_length, preview_start=preview_start)
    except Cancelled:
        sys.stderr.write("\nCancelled; partial file deleted.\n")
        return 130
    except (VideoMakerError, ValueError, OSError) as exc:
        sys.stderr.write("\nError: {}\n".format(exc))
        return 1
    sys.stderr.write("\nSaved {} in {}\n".format(out, format_hms(time.monotonic() - started)))
    return 0


# --------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------

RES_LABELS = {
    "1080p  (1920 × 1080)": "1080",
    "1440p  (2560 × 1440)": "1440",
    "2160p  (3840 × 2160, 4K)": "2160",
}
NO_VISUALIZER = "None (image or video only)"
VISUALIZER_LABELS = dict([(NO_VISUALIZER, None)] + [(v[0], k) for k, v in VISUALIZERS.items()])
PREVIEW_LENGTHS = tuple(range(PREVIEW_MIN_SECONDS, PREVIEW_MAX_SECONDS + 1, 5))


class App:
    def __init__(self, root):
        self.root = root
        root.title(APP_NAME)
        root.minsize(640, 0)

        self.audio = tk.StringVar()
        self.visual = tk.StringVar()
        self.out = tk.StringVar()
        self.res = tk.StringVar(value=next(iter(RES_LABELS)))
        self.fill = tk.BooleanVar(value=False)
        self.visualizer = tk.StringVar(value=NO_VISUALIZER)
        self.visual_label = tk.StringVar(value="Image or video")
        self.preview_len = tk.StringVar(value=str(DEFAULT_PREVIEW_SECONDS))
        self.preview_from = tk.StringVar(value="")
        self.status = tk.StringVar(
            value="Pick a recorded set, then an image or looping video, a visualizer, or both.")
        self.progress = tk.DoubleVar(value=0.0)

        self.events = queue.Queue()
        self.worker = None
        self.cancel_event = None
        self.started = 0.0
        self.confirmed_out = None  # path the save dialog already confirmed
        self.settings = load_settings()
        self.auto_update = tk.BooleanVar(value=self.settings.get("auto_update_check", True))
        self.update_busy = False

        self._build()
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.after(100, self._poll)
        root.after(300, self._check_ffmpeg)
        root.after(2000, self._auto_check_update)

    # layout -------------------------------------------------------------

    def _build(self):
        frame = ttk.Frame(self.root, padding=16)
        frame.grid(sticky="nsew")
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(0, weight=1)
        frame.columnconfigure(1, weight=1)

        def file_row(row, label, var, command, button="Choose…"):
            if isinstance(label, str):
                ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", pady=4, padx=(0, 10))
            else:
                ttk.Label(frame, textvariable=label).grid(row=row, column=0, sticky="w", pady=4, padx=(0, 10))
            ttk.Entry(frame, textvariable=var).grid(row=row, column=1, sticky="ew", pady=4)
            ttk.Button(frame, text=button, command=command).grid(row=row, column=2, padx=(8, 0), pady=4)

        file_row(0, "Audio (DJ set)", self.audio, self.choose_audio)

        ttk.Label(frame, text="Visualizer").grid(row=1, column=0, sticky="w", pady=4)
        viz = ttk.Combobox(frame, textvariable=self.visualizer, values=list(VISUALIZER_LABELS),
                           state="readonly", width=26)
        viz.grid(row=1, column=1, sticky="w", pady=4)
        viz.bind("<<ComboboxSelected>>", lambda e: self._visualizer_changed())

        file_row(2, self.visual_label, self.visual, self.choose_visual)
        file_row(3, "Save as", self.out, self.choose_out, "Save as…")

        ttk.Label(frame, text="Resolution").grid(row=4, column=0, sticky="w", pady=4)
        ttk.Combobox(frame, textvariable=self.res, values=list(RES_LABELS), state="readonly",
                     width=26).grid(row=4, column=1, sticky="w", pady=4)

        ttk.Label(frame, text="Framing").grid(row=5, column=0, sticky="w", pady=4)
        framing = ttk.Frame(frame)
        framing.grid(row=5, column=1, columnspan=2, sticky="w", pady=4)
        ttk.Radiobutton(framing, text="Fit (black bars)", variable=self.fill, value=False).pack(side="left")
        ttk.Radiobutton(framing, text="Fill (crop)", variable=self.fill, value=True).pack(side="left", padx=(16, 0))

        ttk.Label(frame, text="Preview").grid(row=6, column=0, sticky="w", pady=4)
        prev = ttk.Frame(frame)
        prev.grid(row=6, column=1, columnspan=2, sticky="w", pady=4)
        length = ttk.Combobox(prev, textvariable=self.preview_len, values=[str(n) for n in PREVIEW_LENGTHS],
                              state="readonly", width=4)
        length.pack(side="left")
        length.bind("<<ComboboxSelected>>", lambda e: self._update_preview_label())
        ttk.Label(prev, text="seconds, starting at").pack(side="left", padx=(6, 6))
        ttk.Entry(prev, textvariable=self.preview_from, width=9).pack(side="left")
        ttk.Label(prev, text="mm:ss (blank = middle of the set)", foreground="gray").pack(side="left", padx=(6, 0))

        ttk.Progressbar(frame, variable=self.progress, maximum=100.0, mode="determinate").grid(
            row=7, column=0, columnspan=3, sticky="ew", pady=(14, 4))
        ttk.Label(frame, textvariable=self.status, wraplength=600).grid(
            row=8, column=0, columnspan=3, sticky="w")

        buttons = ttk.Frame(frame)
        buttons.grid(row=9, column=0, columnspan=3, sticky="e", pady=(14, 0))
        self.preview_btn = ttk.Button(buttons, command=lambda: self.start(True))
        self._update_preview_label()
        self.make_btn = ttk.Button(buttons, text="Make video", command=lambda: self.start(False))
        self.cancel_btn = ttk.Button(buttons, text="Cancel", command=self.cancel, state="disabled")
        self.preview_btn.pack(side="left")
        self.make_btn.pack(side="left", padx=8)
        self.cancel_btn.pack(side="left")

        ttk.Separator(frame).grid(row=10, column=0, columnspan=3, sticky="ew", pady=(14, 8))
        footer = ttk.Frame(frame)
        footer.grid(row=11, column=0, columnspan=3, sticky="ew")
        ttk.Label(footer, text="v" + __version__, foreground="gray").pack(side="left")
        self.update_btn = ttk.Button(footer, text="Check for updates",
                                     command=lambda: self._start_update_check(manual=True))
        self.update_btn.pack(side="right")
        ttk.Checkbutton(footer, text="Check automatically", variable=self.auto_update,
                        command=self._toggle_auto_update).pack(side="right", padx=(0, 10))

    def _update_preview_label(self):
        self.preview_btn.configure(text="Preview {} s".format(self.preview_len.get()))

    def _visualizer_changed(self):
        has_viz = VISUALIZER_LABELS.get(self.visualizer.get()) is not None
        self.visual_label.set("Background (optional)" if has_viz else "Image or video")

    # pickers ------------------------------------------------------------

    def choose_audio(self):
        path = filedialog.askopenfilename(
            title="Choose the recorded set",
            filetypes=[("Audio", " ".join("*" + e for e in AUDIO_EXTS)), ("All files", "*")],
        )
        if path:
            self.audio.set(path)
            if not self.out.get():
                self.out.set(suggest_output_path(path, self.visual.get()))

    def choose_visual(self):
        path = filedialog.askopenfilename(
            title="Choose an image or looping video",
            filetypes=[
                ("Images and videos", " ".join("*" + e for e in IMAGE_EXTS + VIDEO_EXTS)),
                ("Images", " ".join("*" + e for e in IMAGE_EXTS)),
                ("Videos", " ".join("*" + e for e in VIDEO_EXTS)),
                ("All files", "*"),
            ],
        )
        if path:
            self.visual.set(path)
            if self.out.get() and _norm_path(self.out.get()) == _norm_path(path):
                self.out.set(suggest_output_path(self.audio.get() or path, path))

    def choose_out(self):
        current = self.out.get() or suggest_output_path(self.audio.get() or "video.wav", self.visual.get())
        path = filedialog.asksaveasfilename(
            title="Save video as",
            defaultextension=".mp4",
            filetypes=[("MP4 video", "*.mp4")],
            initialdir=os.path.dirname(current) or None,
            initialfile=os.path.basename(current),
        )
        if path:
            self.out.set(path)
            self.confirmed_out = path

    # running ------------------------------------------------------------

    def _check_ffmpeg(self):
        try:
            require_ffmpeg()
        except FFmpegNotFound as exc:
            messagebox.showerror("ffmpeg not found", str(exc), parent=self.root)

    def start(self, preview):
        if self.worker is not None:
            return
        if self.update_busy == "installing":
            messagebox.showinfo(APP_NAME, "An update is being installed. Try again in a moment.",
                                parent=self.root)
            return
        audio, visual = self.audio.get().strip(), self.visual.get().strip()
        out = self.out.get().strip()
        visualizer = VISUALIZER_LABELS.get(self.visualizer.get())
        if not audio:
            messagebox.showwarning(APP_NAME, "Choose the recorded set (audio file) first.", parent=self.root)
            return
        if not visual and not visualizer:
            messagebox.showwarning(APP_NAME, "Choose an image or video, or pick a visualizer.",
                                   parent=self.root)
            return
        try:
            require_ffmpeg()
            if visual:
                visual_kind(visual)
            preview_len = check_preview_length(self.preview_len.get())
            text = self.preview_from.get().strip()
            preview_start = parse_timecode(text) if text else None
        except FFmpegNotFound as exc:
            messagebox.showerror("ffmpeg not found", str(exc), parent=self.root)
            return
        except ValueError as exc:
            messagebox.showerror(APP_NAME, str(exc), parent=self.root)
            return

        if preview:
            out = os.path.join(tempfile.gettempdir(), "nestwave-preview-{}.mp4".format(int(time.time())))
        else:
            if not out:
                self.choose_out()
                out = self.out.get().strip()
                if not out:
                    return
            if not os.path.splitext(out)[1]:
                out += ".mp4"
                self.out.set(out)
            try:
                check_not_input(out, (audio, visual))
                if os.path.exists(out) and any(_same_file(out, p) for p in (audio, visual) if p):
                    raise ValueError("Refusing to overwrite an input file: {}".format(out))
            except ValueError as exc:
                messagebox.showerror(APP_NAME, str(exc), parent=self.root)
                return
            if os.path.exists(out) and out != self.confirmed_out:
                if not messagebox.askyesno(APP_NAME, "{} already exists.\nReplace it?".format(out),
                                           parent=self.root):
                    return

        res = RES_LABELS.get(self.res.get(), DEFAULT_RES)
        self.cancel_event = threading.Event()
        self.started = time.monotonic()
        self.progress.set(0)
        self.status.set("Starting preview…" if preview else "Starting…")
        self._set_running(True)
        self.worker = threading.Thread(
            target=self._work,
            args=(audio, visual, out, res, self.fill.get(), preview, visualizer, preview_len, preview_start),
            daemon=True)
        self.worker.start()

    def _work(self, audio, visual, out, res, fill, preview, visualizer, preview_len, preview_start):
        info = ""
        try:
            duration = make_video(audio, visual, out, res, fill, preview,
                                  on_progress=lambda f, s: self.events.put(("progress", f, s)),
                                  cancel_event=self.cancel_event, visualizer=visualizer,
                                  preview_seconds=preview_len, preview_start=preview_start)
            if preview:
                start = choose_preview_start(duration, preview_len, preview_start)
                info = "{} s from {} of {}".format(
                    int(min(preview_len, duration - start)), format_hms(start), format_hms(duration))
        except Cancelled:
            self.events.put(("cancelled",))
        except FFmpegNotFound as exc:
            self.events.put(("error", "ffmpeg not found", str(exc)))
        except (VideoMakerError, ValueError, OSError) as exc:
            self.events.put(("error", "Couldn't make the video", str(exc)))
        except Exception as exc:  # pragma: no cover - last resort for the GUI
            self.events.put(("error", "Unexpected error", repr(exc)))
        else:
            self.events.put(("done", out, preview, info))

    def cancel(self):
        if self.cancel_event is not None:
            self.cancel_event.set()
            self.status.set("Cancelling…")
            self.cancel_btn.state(["disabled"])

    def _set_running(self, running):
        for btn in (self.preview_btn, self.make_btn):
            btn.state(["disabled"] if running else ["!disabled"])
        self.cancel_btn.state(["!disabled"] if running else ["disabled"])

    def _finish(self):
        self.worker = None
        self.cancel_event = None
        self._set_running(False)

    def _poll(self):
        latest = None
        try:
            while True:
                event = self.events.get_nowait()
                if event[0] == "progress":
                    latest = event
                else:
                    self._handle(event)
        except queue.Empty:
            pass
        if latest is not None and self.worker is not None and not self.cancel_event.is_set():
            _, fraction, seconds = latest
            self.progress.set(fraction * 100)
            elapsed = time.monotonic() - self.started
            text = "{:.1f}%  ·  {} encoded  ·  {} elapsed".format(
                fraction * 100, format_hms(seconds), format_hms(elapsed))
            if 0.02 < fraction < 1.0:
                text += "  ·  about {} left".format(format_hms(elapsed / fraction - elapsed))
            self.status.set(text)
        self.root.after(100, self._poll)

    # updates --------------------------------------------------------------

    def _toggle_auto_update(self):
        self.settings["auto_update_check"] = bool(self.auto_update.get())
        save_settings(self.settings)

    def _auto_check_update(self):
        if update_check_due(self.settings, time.time()):
            self._start_update_check(manual=False)

    def _start_update_check(self, manual):
        if self.update_busy:
            return
        self.update_busy = "checking"
        self.update_btn.state(["disabled"])

        def work():
            try:
                self.events.put(("update-check", check_for_update(), manual, None))
            except VideoMakerError as exc:
                self.events.put(("update-check", None, manual, str(exc)))

        threading.Thread(target=work, daemon=True).start()

    def _handle_update(self, event):
        if event[0] == "update-check":
            _, info, manual, error = event
            self.update_busy = False
            self.update_btn.state(["!disabled"])
            if error:
                if manual:
                    messagebox.showerror(APP_NAME, error, parent=self.root)
                return
            self.settings["last_update_check"] = time.time()
            save_settings(self.settings)
            if info is None:
                if manual:
                    messagebox.showinfo(APP_NAME, "You have the latest version ({}).".format(__version__),
                                        parent=self.root)
                return
            self._offer_update(info)
        elif event[0] == "update-installed":
            _, info, error = event
            self.update_busy = False
            self.update_btn.state(["!disabled"])
            if error:
                if messagebox.askyesno(APP_NAME, "{}\n\nOpen the download page instead?".format(error),
                                       icon="error", parent=self.root):
                    open_path(info["url"])
                return
            self.status.set("Updated to {}. Restart to use it.".format(info["version"]))
            if messagebox.askyesno(APP_NAME, "Updated to version {}. Restart now?".format(info["version"]),
                                   parent=self.root):
                relaunch()
                self.root.destroy()

    def _offer_update(self, info):
        app = running_app_bundle()
        kind, _ = pick_update_asset(info["release"], app is not None, sys.platform)
        notes = info["notes"]
        if len(notes) > 700:
            notes = notes[:700].rstrip() + "…"
        message = "Version {} is available (you have {}).".format(info["version"], __version__)
        if notes:
            message += "\n\n" + notes
        script_in_git = kind == "script" and os.path.isdir(
            os.path.join(os.path.dirname(os.path.abspath(__file__)), ".git"))
        if kind == "page" or script_in_git:
            hint = "\n\nThis copy is a git checkout: update it with  git pull." if script_in_git else ""
            if messagebox.askyesno("Update available", message + hint + "\n\nOpen the release page?",
                                   parent=self.root):
                open_path(info["url"])
            return
        if not messagebox.askyesno("Update available", message + "\n\nDownload and install it now?",
                                   parent=self.root):
            return
        if self.worker is not None:
            messagebox.showinfo(APP_NAME, "Finish or cancel the current render first, then check again.",
                                parent=self.root)
            return
        self.update_busy = "installing"
        self.update_btn.state(["disabled"])
        self.status.set("Downloading version {}…".format(info["version"]))

        def work():
            try:
                if app:
                    install_mac_app_update(info, app)
                else:
                    install_script_update(info)
            except VideoMakerError as exc:
                self.events.put(("update-installed", info, str(exc)))
            except Exception as exc:  # pragma: no cover
                self.events.put(("update-installed", info, "Update failed: {!r}".format(exc)))
            else:
                self.events.put(("update-installed", info, None))

        threading.Thread(target=work, daemon=True).start()

    def _handle(self, event):
        kind = event[0]
        if kind.startswith("update-"):
            self._handle_update(event)
            return
        took = format_hms(time.monotonic() - self.started)
        self._finish()
        if kind == "done":
            _, out, preview, info = event
            self.progress.set(100)
            if preview:
                self.status.set("Preview ready: {} (rendered in {}). Opening it.".format(info, took))
                open_path(out)
            else:
                self.status.set("Saved {} ({}).".format(out, took))
                if messagebox.askyesno(APP_NAME, "Video saved:\n{}\n\nShow it in the folder?".format(out),
                                       parent=self.root):
                    open_path(out, reveal=True)
        elif kind == "cancelled":
            self.progress.set(0)
            self.status.set("Cancelled. The partial file was deleted.")
        elif kind == "error":
            _, title, message = event
            self.progress.set(0)
            self.status.set(title + ".")
            messagebox.showerror(title, message, parent=self.root)

    def on_close(self):
        if self.worker is not None:
            if not messagebox.askyesno(APP_NAME, "A video is still being made. Cancel it and quit?",
                                       parent=self.root):
                return
            self.cancel_event.set()
            self.worker.join(timeout=10)
        self.root.destroy()


def run_gui() -> int:
    if tk is None:
        sys.stderr.write(
            "tkinter isn't available in this Python, so the GUI can't open.\n"
            "Use the command line (--help), or install Tk support "
            "(macOS: brew install python-tk; Debian/Ubuntu: sudo apt install python3-tk).\n"
        )
        return 1
    if sys.platform == "darwin" and tk.TkVersion < 8.6 and not os.environ.get("NESTWAVE_ALLOW_OLD_TK"):
        sys.stderr.write(
            "This Python has Tk {}, which freezes on current macOS.\n"
            "Use the Mac app (scripts/build_macos_app.sh) or a Python with Tk 8.6+:\n"
            "    brew install python python-tk\n"
            "The command line works with any Python: --help\n".format(tk.TkVersion))
        return 1
    cleanup_after_update()
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    root = tk.Tk()
    App(root)
    root.mainloop()
    return 0


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    argv = [a for a in argv if not a.startswith("-psn_")]  # old macOS Finder launch arg
    if not argv:
        return run_gui()
    return run_cli(argv)


if __name__ == "__main__":
    sys.exit(main())

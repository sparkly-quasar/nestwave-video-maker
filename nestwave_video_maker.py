#!/usr/bin/env python3
"""Nestwave Video Maker.

Turn a recorded DJ set (audio) plus a still image or a looping video into a
YouTube-ready 16:9 MP4.

    python3 nestwave_video_maker.py                 # opens the GUI
    python3 nestwave_video_maker.py --audio set.wav --visual cover.png --out set.mp4

Standard library only (plus tkinter for the GUI). Needs ffmpeg and ffprobe.
The optional Milkdrop visualizer also needs the pm_render helper (macOS; it
ships inside the Mac app, or build it with milkdrop/build.sh).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import platform
import queue
import random
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import zlib

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
except ImportError:  # pragma: no cover - depends on the Python build
    tk = None

__version__ = "0.2.5"
APP_NAME = "Nestwave Video Maker"

AUDIO_EXTS = (".wav", ".flac", ".mp3", ".aiff", ".aif", ".m4a")
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp")
VIDEO_EXTS = (".mp4", ".mov", ".webm", ".gif")

RESOLUTIONS = {
    "720": (1280, 720),
    "1080": (1920, 1080),
    "1440": (2560, 1440),
    "2160": (3840, 2160),
}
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


# Convert to BT.709 limited-range yuv420p (what YouTube expects), and tag
# the frames so: ffmpeg 7.1+ writes the frames' colour tags into the file
# and ignores -color_primaries/-color_trc for frames that say "unknown".
_TO_BT709 = ("scale=out_color_matrix=bt709:out_range=tv,format=yuv420p,"
             "setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv")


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


# Milkdrop presets, rendered by the pm_render helper (libprojectM) and piped
# into ffmpeg as raw frames. Not an ffmpeg filter, so it has no graph function.
MILKDROP = "milkdrop"
ALL_VISUALIZERS = dict(VISUALIZERS)
ALL_VISUALIZERS[MILKDROP] = ("Milkdrop (projectM presets)", None)
MILKDROP_MAX_SIZE = (1920, 1080)  # rendered at most at 1080p, then upscaled
DEFAULT_PRESET_SECONDS = 30
# Limit flashing (Milkdrop): no part of the picture may get brighter or darker
# faster than this (linear luminance, 0-1, per second); see milkdrop/pm_flash.h.
# "limit" keeps repeated flashes under the photosensitivity guideline (WCAG
# 2.3.1: at most 3 a second), checked with scripts/flash_check.py.
FLASH_LIMITS = {"limit": 0.6, "more": 0.3, "off": 0.0}
DEFAULT_FLASH_LIMIT = "limit"
FLASH_LABELS = {"Limit flashing (recommended)": "limit", "Limit flashing more": "more",
                "Don't limit flashing": "off"}
PRESET_SECONDS_CHOICES = (15, 30, 60, 120, 300)
MILKDROP_BLEND_SECONDS = 2.5
# Per-pixel preset equations run on the CPU once per mesh point per frame;
# 64x48 looks the same as finer meshes on smooth motion and is much faster.
MILKDROP_MESH = (64, 48)
PRESET_PACK_URL = "https://github.com/projectM-visualizer/presets-cream-of-the-crop"
PM_RENDER_HINT = (
    "The Milkdrop visualizer needs the pm_render helper, which comes with the Mac app.\n\n"
    "Running from source on a Mac? Build it with:\n"
    "    milkdrop/build.sh\n"
    "(needs Xcode command-line tools, cmake and ninja: brew install cmake ninja)\n\n"
    "Or point NESTWAVE_PM_RENDER at a pm_render you built elsewhere."
)


def normalize_visualizer(style):
    if style in (None, "", "none"):
        return None
    if style not in ALL_VISUALIZERS:
        raise ValueError(
            "Unknown visualizer {!r}. Choose one of: {}.".format(style, ", ".join(ALL_VISUALIZERS)))
    return style


def milkdrop_render_size(width: int, height: int):
    """Milkdrop is rendered at the output size up to 1080p; bigger outputs are
    rendered at 1080p and upscaled (presets are soft anyway, and 4K would be
    several times slower)."""
    if height <= MILKDROP_MAX_SIZE[1]:
        return width, height
    return MILKDROP_MAX_SIZE


def flash_rate(limit) -> float:
    """--flash-rate for a FLASH_LIMITS key (None: the default); 0 = off."""
    limit = DEFAULT_FLASH_LIMIT if limit is None else limit
    if limit not in FLASH_LIMITS:
        raise ValueError("Flashing must be one of: {}".format(", ".join(FLASH_LIMITS)))
    return FLASH_LIMITS[limit]


def favourites_path() -> str:
    """favourites.txt beside the settings: one full preset path per line,
    written by the app and by the live window (M)."""
    return os.path.join(os.path.dirname(settings_path()), "favourites.txt")


def load_favourites(path=None):
    """The favourite presets, in the order they were added, without repeats."""
    try:
        with open(path or favourites_path(), encoding="utf-8") as fh:
            lines = [line.rstrip("\r\n") for line in fh]
    except OSError:
        return []
    seen, favs = set(), []
    for line in lines:
        if line and line not in seen:
            seen.add(line)
            favs.append(line)
    return favs


def save_favourites(favs, path=None) -> None:
    path = path or favourites_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w", encoding="utf-8") as fh:
        fh.write("".join(f + "\n" for f in favs))
    os.replace(path + ".tmp", path)


def favourite_presets(path=None):
    """The favourites that are still there, for "Favourites only"."""
    favs = [f for f in load_favourites(path) if os.path.isfile(f)]
    if not favs:
        raise VideoMakerError("You have no favourite presets yet. Press M in the live window to add the "
                              "one playing, or add some with Favourites….")
    return favs


def check_preset_seconds(seconds) -> float:
    seconds = float(seconds)
    if not 5 <= seconds <= 3600:
        raise ValueError("Preset length must be between 5 seconds and 1 hour.")
    return seconds


def order_presets(paths, shuffle: bool = True, seed_text: str = ""):
    """Alphabetical, or shuffled with a seed taken from `seed_text` (the audio
    file name), so a preview and the full render of a set use the same order."""
    ordered = sorted(paths, key=lambda p: (os.path.basename(p).lower(), p))
    if shuffle:
        random.Random(zlib.crc32(seed_text.encode("utf-8"))).shuffle(ordered)
    return ordered


# "Skip slow presets": each preset is timed at the render size first (pm_render
# --benchmark), and ones that can't draw at least this many frames a second
# are left out. Timings are cached per machine, so a preview and the full
# render of the same set leave out the same presets.
SLOW_PRESET_FPS = 30
BENCHMARK_FRAMES = 20


def preset_speed_cache_path() -> str:
    return os.path.join(os.path.dirname(settings_path()), "preset-speed.json")


def load_preset_speeds() -> dict:
    try:
        with open(preset_speed_cache_path(), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_preset_speeds(speeds: dict) -> None:
    path = preset_speed_cache_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".tmp", "w", encoding="utf-8") as fh:
            json.dump(speeds, fh)
        os.replace(path + ".tmp", path)
    except OSError:
        pass


def preset_speed_key(path: str, size) -> str:
    """Changes when the preset file or the render size changes."""
    try:
        st = os.stat(path)
        stamp = "{}:{}".format(st.st_size, int(st.st_mtime))
    except OSError:
        stamp = "?"
    return "{}x{}|{}|{}".format(size[0], size[1], stamp, os.path.abspath(path))


def build_benchmark_command(pm_render: str, playlist: str, size, textures=None,
                            min_fps=SLOW_PRESET_FPS) -> list:
    cmd = [pm_render, "--benchmark", "--size", "{}x{}".format(*size), "--fps", str(FPS),
           "--mesh", "{}x{}".format(*MILKDROP_MESH), "--frames", str(BENCHMARK_FRAMES),
           "--max-ms", "{:.3f}".format(1000.0 / min_fps), "--playlist", playlist]
    if textures:
        cmd += ["--textures", textures]
    return cmd


def slots_needed(start: float, duration: float, preset_seconds: float) -> int:
    """How many preset slots the timeline from 0 to start+duration touches."""
    return int(math.floor((start + duration) / preset_seconds + 1e-9)) + 1


def pick_fast_presets(order, needed: int, speeds: dict, size, min_fps=SLOW_PRESET_FPS):
    """Walk `order` keeping presets fast enough. Pure.

    Returns (kept, unknown): the first `needed` fast presets, and the presets
    that must be timed before that can be decided (empty when done)."""
    limit = 1000.0 / min_fps
    kept = []
    for i, path in enumerate(order):
        if len(kept) >= needed:
            break
        ms = speeds.get(preset_speed_key(path, size))
        if ms is None:  # untimed: time these next, as many as could still be needed
            unknown = []
            for later in order[i:]:
                if preset_speed_key(later, size) not in speeds:
                    unknown.append(later)
                if len(unknown) >= max(8, (needed - len(kept)) * 5 // 4 + 2):
                    break
            return kept, unknown
        if ms != "fail" and float(ms) <= limit:
            kept.append(path)
    return kept, []


def skip_slow_presets(pm_render, order, needed, size, textures=None, on_status=None,
                      cancel_event=None, min_fps=SLOW_PRESET_FPS):
    """The first `needed` presets of `order` that draw at least `min_fps`."""
    speeds = load_preset_speeds()
    checked = 0
    try:
        while True:
            kept, unknown = pick_fast_presets(order, needed, speeds, size, min_fps)
            if not unknown:
                break
            fd, playlist = tempfile.mkstemp(prefix="nestwave-bench-", suffix=".txt")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write("\n".join(unknown) + "\n")
                checked = _run_benchmark(build_benchmark_command(pm_render, playlist, size, textures, min_fps),
                                         speeds, size, checked, len(kept), needed, on_status, cancel_event,
                                         min_fps)
            finally:
                os.remove(playlist)
            for path in unknown:  # anything it didn't report (it crashed on it) counts as failed
                speeds.setdefault(preset_speed_key(path, size), "fail")
    finally:
        save_preset_speeds(speeds)
    if not kept:
        raise VideoMakerError(
            "None of these presets draws fast enough ({} frames a second at {}×{}). "
            "Turn off “Skip slow presets”, or choose other presets.".format(min_fps, *size))
    return kept


def _run_benchmark(cmd, speeds, size, checked, kept, needed, on_status, cancel_event, min_fps) -> int:
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True, **_render_popen_kwargs())
    watchdog = start_watchdog([proc])
    limit = 1000.0 / min_fps
    try:
        for line in proc.stdout:
            if cancel_event is not None and cancel_event.is_set():
                _stop_process(proc, timeout=2)
                raise Cancelled("Cancelled.")
            value, _, path = line.rstrip("\n").partition("\t")
            if not path:
                continue
            if value != "fail":
                try:
                    value = round(float(value), 2)
                except ValueError:
                    value = "fail"
            speeds[preset_speed_key(path, size)] = value
            checked += 1
            if value != "fail" and value <= limit:
                kept += 1
            if on_status:
                on_status("Checking preset speeds: {} checked, {} of {} fast enough so far…".format(
                    checked, min(kept, needed), needed))
        proc.wait()
    except BaseException:
        _stop_process(proc, timeout=2)
        raise
    finally:
        stop_watchdog(watchdog)
    return checked


def build_milkdrop_command(pm_render, ffmpeg, audio, playlist, start, duration, size,
                           preset_seconds=DEFAULT_PRESET_SECONDS, blend=MILKDROP_BLEND_SECONDS,
                           textures=None, flash=0.0) -> list:
    """pm_render argument list: raw RGBA frames of `size` on stdout. Pure."""
    cmd = [
        pm_render, "--ffmpeg", ffmpeg, "--audio", audio,
        "--start", "{:.3f}".format(float(start)), "--duration", "{:.3f}".format(float(duration)),
        "--size", "{}x{}".format(*size), "--fps", str(FPS),
        "--switch", "{:g}".format(float(preset_seconds)), "--blend", "{:g}".format(float(blend)),
        "--mesh", "{}x{}".format(*MILKDROP_MESH), "--playlist", playlist,
    ]
    if textures:
        cmd += ["--textures", textures]
    if flash:
        cmd += ["--flash-rate", "{:g}".format(float(flash))]
    return cmd


def build_visualizer_graph(style, width, height, audio_input, background_input=None, fill=False,
                           video_input=None):
    """filter_complex for a visualizer, optionally screen-blended over a
    framed background image/video. Output label: [vout].

    For Milkdrop, `video_input` is the raw frames from pm_render (bottom-up
    rows, so they are flipped)."""
    if style == MILKDROP:
        draw_w, draw_h = milkdrop_render_size(width, height)
        # Blending needs planar RGB; without a background, convert straight to YUV.
        graph = "[{}]vflip{}[viz]".format(video_input, ",format=gbrp" if background_input else "")
    else:
        # The bars' full-frame RGB blending is slow above 1080p, so draw them
        # at 1080p and upscale.
        draw_w, draw_h = (1920, 1080) if style == "bars" and height > 1080 else (width, height)
        graph = VISUALIZERS[style][1](audio_input, draw_w, draw_h)
    # Upscaling after the YUV conversion is about twice as fast as upscaling
    # RGB, so do that when there's no background.
    upscale = (draw_w, draw_h) != (width, height)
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


# Video encoders. "hardware" is the Mac's VideoToolbox H.264 encoder: about
# 3x faster end to end for Milkdrop at 1080p, and it leaves the CPU free for
# rendering. At quality 75 it measured VMAF 99.2 against 99.1 for x264 at
# CRF 18, with files about 25% bigger (YouTube re-encodes them anyway).
ENCODERS = ("auto", "hardware", "x264")
HARDWARE_ENCODER = "h264_videotoolbox"
HARDWARE_QUALITY = 75
# Intel Macs' VideoToolbox has no constant-quality mode, so use a bitrate.
HARDWARE_BITRATES = {"720": "10M", "1080": "20M", "1440": "35M", "2160": "60M"}
# Constant quality spends whatever a scene needs, and busy Milkdrop presets
# (fine grain that changes every frame) need 60-90 Mbit/s at 720p: a third
# of one 1:41 set made 70% of its 14.6 GB. By default a peak bitrate caps
# those scenes; calmer ones stay under it. At 720p the cap took that set
# from 14.6 to 5.6 GB, and the grain is only a little softer.
# YouTube recommends uploads of 5, 8, 16 and 35-45 Mbit/s for these sizes,
# so the caps leave about twice that. Mbit/s; the buffer is two seconds.
SIZE_LIMITS = {"720": 15, "1080": 25, "1440": 40, "2160": 80}


def normalize_encoder(encoder) -> str:
    encoder = (encoder or "auto").strip().lower()
    if encoder not in ENCODERS:
        raise ValueError("Unknown encoder {!r}. Choose one of: {}.".format(encoder, ", ".join(ENCODERS)))
    return encoder


def size_limit_args(res_key: str) -> list:
    """Peak-bitrate options that keep busy scenes from bloating the file."""
    rate = SIZE_LIMITS[res_key]
    return ["-maxrate", "{}M".format(rate), "-bufsize", "{}M".format(2 * rate)]


def video_codec_args(encoder: str, res_key: str, still_image: bool = False,
                     apple_silicon: bool = True, size_limit: bool = True) -> list:
    """ffmpeg video encoder options for "hardware" or "x264". Pure.

    `size_limit` caps the peak bitrate (see SIZE_LIMITS). Intel Macs'
    hardware encoder already runs at a fixed bitrate, so it is unaffected."""
    if encoder == "hardware":
        args = ["-c:v", HARDWARE_ENCODER, "-profile:v", "high"]
        if apple_silicon:
            args += ["-q:v", str(HARDWARE_QUALITY)]
            if size_limit:
                args += size_limit_args(res_key)
        else:
            args += ["-b:v", HARDWARE_BITRATES[res_key]]
        return args
    args = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18"]
    if still_image:
        args += ["-tune", "stillimage"]
    if size_limit:
        args += size_limit_args(res_key)
    return args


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
    encoder: str = "x264",
    apple_silicon: bool = True,
    size_limit: bool = True,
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

    n = 0  # next input index
    if style == MILKDROP:  # raw frames from pm_render on stdin
        cmd += ["-f", "rawvideo", "-pix_fmt", "rgba",
                "-video_size", "{}x{}".format(*milkdrop_render_size(width, height)),
                "-framerate", str(FPS), "-i", "pipe:0"]
        n += 1
    v = n  # index of the image/video input, if any
    if kind == "image":
        # Read the still at 1 fps so it is scaled once a second; the fps
        # filter then duplicates frames up to 30 fps, which is cheap.
        cmd += ["-loop", "1", "-framerate", "1", "-i", visual]
    elif kind == "video":
        cmd += ["-stream_loop", "-1", "-i", visual]
    if kind:
        n += 1
    if preview:
        preview_seconds = check_preview_length(preview_seconds)
        if preview_start:
            cmd += ["-ss", "{:.3f}".format(float(preview_start))]  # seeks the audio only
    cmd += ["-i", audio]
    a = n  # index of the audio input

    if style is None:
        cmd += ["-map", "0:v:0", "-map", "1:a:0", "-map_metadata", "1"]
        cmd += ["-vf", build_video_filter(width, height, fill)]
    else:
        graph = build_visualizer_graph(
            style, width, height, "{}:a:0".format(a), "{}:v:0".format(v) if kind else None, fill,
            video_input="0:v:0" if style == MILKDROP else None)
        cmd += ["-filter_complex", graph]
        cmd += ["-map", "[vout]", "-map", "{}:a:0".format(a), "-map_metadata", str(a)]
    if encoder not in ("hardware", "x264"):
        raise ValueError("Resolve the encoder first: {!r}".format(encoder))
    cmd += video_codec_args(encoder, key, kind == "image" and style is None, apple_silicon, size_limit)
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


_PRESET_SWITCH = re.compile(r"^pm_(?:render|live): (\d+(?:\.\d+)?)s preset (.+)$")


def parse_preset_switch(line: str):
    """(time in seconds, preset path) from pm_render's or pm_live's
    "12.00s preset X" line, or None."""
    m = _PRESET_SWITCH.match(line.rstrip("\r\n"))
    return (float(m.group(1)), m.group(2)) if m else None


def preset_log_path(out: str) -> str:
    """<video name>.presets.txt next to the video."""
    return os.path.splitext(out)[0] + ".presets.txt"


def format_preset_log(out: str, switches, presets_dir: str, start: float = 0.0) -> str:
    """Which preset played when, on the video's own clock. Pure."""
    lines = ["Milkdrop presets in {}".format(os.path.basename(out)),
             "Presets folder: {}".format(presets_dir), ""]
    for seconds, path in switches:
        try:
            name = os.path.relpath(path, presets_dir)
        except ValueError:  # another drive on Windows
            name = path
        if name.startswith(".."):
            name = path
        lines.append("{:>8}  {}".format(format_hms(seconds - start), name))
    return "\n".join(lines) + "\n"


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


_ENCODER_CACHE = {}


def has_hardware_encoder(ffmpeg: str) -> bool:
    """True if this is a Mac and this ffmpeg build has the VideoToolbox H.264 encoder."""
    if sys.platform != "darwin" or not ffmpeg:
        return False
    if ffmpeg not in _ENCODER_CACHE:
        try:
            out = subprocess.run([ffmpeg, "-hide_banner", "-encoders"], capture_output=True, text=True,
                                 timeout=20, **_subprocess_kwargs()).stdout
        except (OSError, subprocess.SubprocessError):
            out = ""
        _ENCODER_CACHE[ffmpeg] = HARDWARE_ENCODER in out
    return _ENCODER_CACHE[ffmpeg]


def is_apple_silicon() -> bool:
    if sys.platform != "darwin":
        return False
    if platform.machine() == "arm64":
        return True
    try:  # an Intel build running under Rosetta still has the Apple media engine
        out = subprocess.run(["sysctl", "-n", "hw.optional.arm64"], capture_output=True, text=True,
                             timeout=5).stdout
        return out.strip() == "1"
    except (OSError, subprocess.SubprocessError):
        return False


def resolve_encoder(encoder, ffmpeg: str) -> str:
    """Turn "auto" into "hardware" (when available) or "x264"."""
    encoder = normalize_encoder(encoder)
    if encoder == "auto":
        return "hardware" if has_hardware_encoder(ffmpeg) else "x264"
    if encoder == "hardware" and not has_hardware_encoder(ffmpeg):
        raise VideoMakerError(
            "The hardware encoder needs a Mac and an ffmpeg built with VideoToolbox "
            "(Homebrew's is). Use the x264 encoder instead.")
    return encoder


_HARDWARE_FAILURE_MARKERS = ("videotoolbox", "compression session", "opening encoder", "open encoder")


def _hardware_encoder_failed(message: str) -> bool:
    low = message.lower()
    return low.startswith("ffmpeg failed") and any(m in low for m in _HARDWARE_FAILURE_MARKERS)


def _source_dir() -> str:
    return os.path.dirname(os.path.abspath(__file__))


def find_pm_render():
    """The pm_render helper for the Milkdrop visualizer, or None."""
    env = os.environ.get("NESTWAVE_PM_RENDER")
    if env:
        return env if os.path.isfile(env) and os.access(env, os.X_OK) else None
    if sys.platform != "darwin":
        return None
    candidates = []
    bundle = getattr(sys, "_MEIPASS", None)  # inside the Mac app
    if bundle:
        candidates.append(os.path.join(bundle, "pm_render"))
    src = _source_dir()
    candidates += [os.path.join(src, "pm_render"), os.path.join(src, "build", "projectm", "pm_render")]
    for path in candidates:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return shutil.which("pm_render")


def require_pm_render() -> str:
    path = find_pm_render()
    if not path:
        raise VideoMakerError(PM_RENDER_HINT)
    return path


def bundled_presets_dir():
    """The presets that ship with the app (Nestwave originals, MIT), or None."""
    candidates = []
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle:
        candidates.append(os.path.join(bundle, "milkdrop-presets"))
    candidates.append(os.path.join(_source_dir(), "milkdrop", "presets"))
    for path in candidates:
        if os.path.isdir(path):
            return path
    return None


def find_presets(folder: str):
    """All .milk presets under `folder` (searched recursively). Returns
    (paths, number of MilkDrop3 .milk2 files skipped)."""
    if not folder or not os.path.isdir(folder):
        raise VideoMakerError("Presets folder not found: {}".format(folder))
    found, skipped = [], 0
    for root, dirs, files in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in files:
            low = name.lower()
            if name.startswith(".") or "\n" in name:
                continue
            if low.endswith(".milk"):
                found.append(os.path.join(root, name))
            elif low.endswith(".milk2"):
                skipped += 1
    if not found:
        extra = (" It has {} MilkDrop3 .milk2 file(s), which projectM can't play.".format(skipped)
                 if skipped else "")
        raise VideoMakerError("No Milkdrop presets (.milk files) in {}.{}".format(folder, extra))
    return found, skipped


# Live mode ------------------------------------------------------------------
# "Go live" opens a window (pm_live, in Nestwave Live.app) that plays the
# Milkdrop presets to whatever the Mac is playing, or to an audio input, with
# keys to skip, go back, lock and mark presets. It writes a log of the presets
# shown, as they're shown, to a text file per session.

LIVE_SYSTEM_AUDIO = "system"
LIVE_SYSTEM_LABEL = "Computer audio (everything playing)"
LIVE_QUALITIES = ("standard", "airplay", "full")
LIVE_QUALITY_LABELS = {"Standard": "standard", "Best for AirPlay (30 frames a second)": "airplay",
                       "Full resolution (4K and Retina)": "full"}
LIVE_KEYS_HINT = ("In the live window: Space or \u2192 next preset, \u2190 back, L lock, M favourite, "
                  "F full screen, Q quality, H help. Close the window to end the session.")
_LIVE_EXITS = {
    1: "Live mode couldn't start.",
    3: "None of the presets could be loaded.",
    5: "Couldn't record the audio.",
}


def find_pm_live():
    """The pm_live helper (inside Nestwave Live.app) for live mode, or None."""
    env = os.environ.get("NESTWAVE_PM_LIVE")
    if env:
        return env if os.path.isfile(env) and os.access(env, os.X_OK) else None
    if sys.platform != "darwin":
        return None
    inner = os.path.join("Nestwave Live.app", "Contents", "MacOS", "pm_live")
    candidates = []
    bundle = getattr(sys, "_MEIPASS", None)  # Contents/Frameworks inside the Mac app
    if bundle:
        candidates.append(os.path.join(os.path.dirname(bundle), "Helpers", inner))
    src = _source_dir()
    candidates += [os.path.join(src, inner), os.path.join(src, "build", "projectm", inner)]
    for path in candidates:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def default_live_log_dir() -> str:
    return os.path.join(os.path.expanduser("~"), "Music", "Nestwave Live Sessions")


def live_log_path(folder: str, when=None) -> str:
    """"Live 2026-12-17 21.30.txt" in `folder`, numbered if that's taken."""
    stamp = time.strftime("%Y-%m-%d %H.%M", time.localtime(when if when is not None else time.time()))
    path = os.path.join(folder, "Live {}.txt".format(stamp))
    n = 2
    while os.path.exists(path):
        path = os.path.join(folder, "Live {} ({}).txt".format(stamp, n))
        n += 1
    return path


def live_quality(quality) -> str:
    """A LIVE_QUALITIES value, or ValueError (None: the default)."""
    quality = quality or LIVE_QUALITIES[0]
    if quality not in LIVE_QUALITIES:
        raise ValueError("Live quality must be one of: {}".format(", ".join(LIVE_QUALITIES)))
    return quality


def parse_live_inputs(text: str):
    """[(uid, name)] from `pm_live --list-inputs`. Pure."""
    inputs = []
    for line in text.splitlines():
        uid, sep, name = line.partition("\t")
        if sep and uid.strip():
            inputs.append((uid, name.strip() or uid))
    return inputs


def list_live_inputs(pm_live: str):
    """The Mac's audio inputs, as [(uid, name)]; [] if they can't be listed."""
    try:
        out = subprocess.run([pm_live, "--list-inputs"], capture_output=True, text=True, timeout=10,
                             **_subprocess_kwargs()).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return parse_live_inputs(out)


def build_live_command(pm_live, playlist, log, preset_seconds=DEFAULT_PRESET_SECONDS,
                       audio=LIVE_SYSTEM_AUDIO, audio_name=None, presets_dir=None, skip_slow=False,
                       blend=MILKDROP_BLEND_SECONDS, favourites=None, flash=0.0, quality=None) -> list:
    """pm_live argument list. Pure."""
    cmd = [pm_live, "--playlist", playlist, "--log", log,
           "--switch", "{:g}".format(float(preset_seconds)), "--blend", "{:g}".format(float(blend)),
           "--mesh", "{}x{}".format(*MILKDROP_MESH), "--audio", audio, "--quality", live_quality(quality)]
    if audio_name:
        cmd += ["--audio-name", audio_name]
    if presets_dir:
        cmd += ["--presets-dir", presets_dir, "--textures", presets_dir]
    if skip_slow:
        cmd.append("--skip-slow")
    if favourites:
        cmd += ["--favorites", favourites]
    if flash:
        cmd += ["--flash-rate", "{:g}".format(float(flash))]
    return cmd


class LiveSession:
    """One live window: started at once, ended by closing the window or stop().

    Presets are shuffled afresh each session (or alphabetical without shuffle).
    `on_preset(name)` is called, from a background thread, as each one shows."""

    def __init__(self, presets_dir=None, preset_seconds=DEFAULT_PRESET_SECONDS, shuffle=True,
                 skip_slow=False, audio=LIVE_SYSTEM_AUDIO, audio_name=None, log_dir=None,
                 on_preset=None, pm_live=None, flash_limit=None, favourites_only=False,
                 favourites=None, quality=None):
        self.pm_live = pm_live or find_pm_live()
        if not self.pm_live:
            raise VideoMakerError("Live mode isn't available in this copy of the app (pm_live is missing).")
        folder = presets_dir or bundled_presets_dir()
        favourites = favourites or favourites_path()
        found = favourite_presets(favourites) if favourites_only else find_presets(folder)[0]
        presets = order_presets(found, shuffle, "live {}".format(time.time()))
        flash, quality = flash_rate(flash_limit), live_quality(quality)
        os.makedirs(os.path.dirname(favourites), exist_ok=True)
        log_dir = log_dir or default_live_log_dir()
        os.makedirs(log_dir, exist_ok=True)
        self.log = live_log_path(log_dir)
        fd, self.playlist = tempfile.mkstemp(prefix="nestwave-live-", suffix=".txt")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("\n".join(presets) + "\n")
        self.presets_dir = folder
        self.shown = 0
        self._errors = []
        cmd = build_live_command(self.pm_live, self.playlist, self.log, preset_seconds, audio,
                                 audio_name, folder, skip_slow, favourites=favourites, flash=flash,
                                 quality=quality)
        try:
            self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                         stderr=subprocess.PIPE, **_subprocess_kwargs())
        except OSError:
            os.remove(self.playlist)
            raise
        self._reader = threading.Thread(target=self._read, args=(on_preset,), daemon=True)
        self._reader.start()

    def _read(self, on_preset):
        for raw in self.proc.stderr:
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            switch = parse_preset_switch(line)
            if switch:
                self.shown += 1
                if on_preset:
                    name = os.path.relpath(switch[1], self.presets_dir) \
                        if switch[1].startswith(self.presets_dir + os.sep) else os.path.basename(switch[1])
                    on_preset(name)
            elif line.startswith("pm_live: ") and "skipped preset" not in line:
                self._errors = (self._errors + [line[len("pm_live: "):]])[-5:]

    def running(self) -> bool:
        return self.proc.poll() is None

    def stop(self, timeout: float = 5) -> None:
        """End the session as closing its window would (the log gets its summary)."""
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()

    def wait(self) -> int:
        code = self.proc.wait()
        self._reader.join(timeout=5)
        try:
            os.remove(self.playlist)
        except OSError:
            pass
        return code

    def error(self, code: int):
        """What went wrong, for a non-zero exit code; None if nothing did."""
        if code in (0, -signal.SIGTERM):
            return None
        detail = self._errors[-1] if self._errors else ""
        if detail == "no sound yet":
            detail = ""
        base = _LIVE_EXITS.get(code, "Live mode stopped unexpectedly (exit code {}).".format(code))
        return base + ("\n\n" + detail[0].upper() + detail[1:] + "." if detail else "")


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


# A render's processes outlive the app if the app is killed or crashes:
# ffmpeg doesn't notice that nobody reads its progress any more. So each
# render runs in its own process groups, and a tiny shell watchdog holds a
# pipe from the app. If the pipe closes without "done" (the app is gone,
# however it ended), the watchdog stops the groups and deletes the files.
_WATCHDOG_SCRIPT = r"""
IFS= read -r line
[ "$line" = done ] && exit 0
for a; do case $a in -[0-9]*) kill -s TERM -- "$a" 2>/dev/null;; esac; done
sleep 2
for a; do case $a in -[0-9]*) kill -s KILL -- "$a" 2>/dev/null;; *) rm -f -- "$a";; esac; done
"""
_POSIX = os.name == "posix"


def _render_popen_kwargs() -> dict:
    kwargs = _subprocess_kwargs()
    if _POSIX:
        kwargs["start_new_session"] = True  # own process group, killed as a whole
    return kwargs


def _stop_process(p, timeout: float = 5) -> None:
    """Stop a render process and, on POSIX, everything it started."""
    if p is None:
        return

    def signal_it(sig):
        if _POSIX:
            try:
                os.killpg(p.pid, sig)
                return
            except OSError:  # the group is gone
                pass
        if p.poll() is None:
            p.send_signal(sig)

    if _POSIX:
        signal_it(signal.SIGTERM)
    elif p.poll() is None:
        p.terminate()
    try:
        p.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        signal_it(signal.SIGKILL if _POSIX else signal.SIGTERM)
        p.wait()
    if _POSIX:  # leftovers such as pm_render's audio decoder
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass


def start_watchdog(procs, cleanup_paths=()):
    """Start the watchdog for `procs`; None where there's no /bin/sh (Windows)."""
    if not _POSIX or not os.path.exists("/bin/sh"):
        return None
    args = ["-{}".format(p.pid) for p in procs if p is not None]
    args += [os.path.abspath(f) for f in cleanup_paths if f]
    try:
        return subprocess.Popen(["/bin/sh", "-c", _WATCHDOG_SCRIPT, "nestwave-watchdog"] + args,
                                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True,
                                **_subprocess_kwargs())
    except OSError:
        return None


def stop_watchdog(watchdog) -> None:
    """Tell the watchdog the render ended normally."""
    if watchdog is None:
        return
    try:
        watchdog.stdin.write(b"done\n")
        watchdog.stdin.close()
    except OSError:
        pass
    try:
        watchdog.wait(timeout=5)
    except subprocess.TimeoutExpired:
        watchdog.kill()
        watchdog.wait()


def run_ffmpeg(cmd, total_seconds: float, on_progress=None, cancel_event=None, producer=None,
               cleanup_paths=(), preset_switches=None) -> None:
    """Run ffmpeg with -progress pipe:1, reporting (fraction, seconds) as it goes.

    `producer`, if given, is a command whose stdout is piped into ffmpeg's
    stdin (pm_render's raw Milkdrop frames). If this process dies while they
    run, a watchdog stops them and deletes `cleanup_paths`. Each preset it
    switches to is appended to `preset_switches` as (seconds, path)."""
    feeder = None
    if producer:
        feeder = subprocess.Popen(producer, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, **_render_popen_kwargs())
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=feeder.stdout if feeder else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            **_render_popen_kwargs()
        )
    except BaseException:
        _stop_process(feeder, timeout=2)
        raise
    watchdog = start_watchdog([feeder, proc], cleanup_paths)
    if feeder:
        feeder.stdout.close()  # ffmpeg holds the read end now
    try:
        _follow_ffmpeg(proc, feeder, total_seconds, on_progress, cancel_event, preset_switches)
    finally:
        stop_watchdog(watchdog)


def _follow_ffmpeg(proc, feeder, total_seconds, on_progress, cancel_event, preset_switches=None) -> None:
    errors, feeder_errors = [], []
    stopped_feeder = [False]

    def drain(stream, sink, binary):
        for line in stream:
            line = line.decode("utf-8", "replace") if binary else line
            if binary and preset_switches is not None:
                switch = parse_preset_switch(line)
                if switch:
                    preset_switches.append(switch)
                    continue
            sink.append(line)
            del sink[:-40]

    def stop():
        stopped_feeder[0] = True
        _stop_process(feeder)
        _stop_process(proc)

    def watch_cancel():
        while proc.poll() is None:
            if cancel_event.wait(0.2):
                stop()
                return

    threads = [threading.Thread(target=drain, args=(proc.stderr, errors, False), daemon=True)]
    if feeder:
        threads.append(threading.Thread(target=drain, args=(feeder.stderr, feeder_errors, True), daemon=True))
    for t in threads:
        t.start()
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
        if feeder:
            try:  # it stops by itself once ffmpeg closes the pipe
                feeder.wait(timeout=10)
            except subprocess.TimeoutExpired:
                stopped_feeder[0] = True
                _stop_process(feeder)
    except KeyboardInterrupt:
        stop()
        raise Cancelled("Cancelled.")
    except BaseException:  # e.g. an error in on_progress: don't leave ffmpeg running
        stop()
        raise
    for t in threads:
        t.join(timeout=2)

    if cancel_event is not None and cancel_event.is_set():
        raise Cancelled("Cancelled.")
    if feeder and feeder.returncode and not stopped_feeder[0]:
        detail = "".join(l for l in feeder_errors if "skipped preset" not in l).strip()
        detail = "\n".join(detail.splitlines()[-8:]) or "(no error output)"
        raise VideoMakerError("The Milkdrop renderer failed (exit code {}):\n{}".format(
            feeder.returncode, detail))
    if proc.returncode != 0:
        detail = "".join(errors).strip() or "(no error output)"
        message = "ffmpeg failed (exit code {}):\n{}".format(proc.returncode, detail)
        if "libx264" in detail and ("Unknown encoder" in detail or "not found" in detail):
            message += "\n\nThis ffmpeg build has no libx264 encoder.\n\n" + FFMPEG_INSTALL_HINTS
        raise VideoMakerError(message)


def lock_partial_file(part: str, out: str):
    """Claim `part` for this render; refuse if another render is writing it.

    Returns an open file whose lock lasts until it's closed, or None where
    locking isn't available."""
    try:
        import fcntl
    except ImportError:  # Windows
        return None
    try:
        handle = open(part, "ab")
    except OSError as exc:
        raise VideoMakerError("Can't write {}: {}".format(part, exc.strerror or exc))
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        raise VideoMakerError(
            "Another render is already making {}.\n\nWait for it to finish or cancel it, "
            "or save this one under a different name.".format(os.path.basename(out)))
    except OSError:  # some network drives have no locks; go ahead without one
        pass
    return handle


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
    presets_dir=None,
    preset_seconds=DEFAULT_PRESET_SECONDS,
    shuffle=True,
    encoder="auto",
    on_encoder=None,
    skip_slow=False,
    on_status=None,
    size_limit=True,
    flash_limit=None,
    favourites_only=False,
) -> float:
    """Render the video. Writes to <out>.part and renames on success, so a
    cancelled or failed render never leaves a partial file (or clobbers an
    existing one). Returns the audio duration in seconds.

    With the Milkdrop visualizer, presets come from `presets_dir` (default:
    the bundled ones) and change every `preset_seconds`. The presets used are
    listed, with their times, in <out name>.presets.txt.

    `encoder` is "auto", "hardware" or "x264". If the hardware encoder fails
    to start, the render is retried with x264. `on_encoder(name)` is told
    which encoder is in use.

    `skip_slow` leaves out presets too slow to draw in real time (Milkdrop
    only); `on_status(text)` reports that check's progress.

    `size_limit` caps the bitrate of busy scenes (see SIZE_LIMITS); turn it
    off for the largest, highest-quality file.

    `flash_limit` ("limit", the default, "more" or "off") limits how fast the
    Milkdrop picture may flash; `favourites_only` plays only the favourite
    presets (see favourites_path)."""
    ffmpeg, ffprobe = require_ffmpeg()
    style = normalize_visualizer(visualizer)
    encoder = resolve_encoder(encoder, ffmpeg)
    apple_silicon = is_apple_silicon() if encoder == "hardware" else True
    pm_render = presets = None
    if style == MILKDROP:
        pm_render = require_pm_render()
        preset_seconds = check_preset_seconds(preset_seconds)
        presets_dir = presets_dir or bundled_presets_dir()
        if not presets_dir:
            raise VideoMakerError("Choose a folder of Milkdrop presets (.milk files).")
        found = favourite_presets() if favourites_only else find_presets(presets_dir)[0]
        presets = order_presets(found, shuffle, os.path.basename(audio))
        flash = flash_rate(flash_limit)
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

    def command(enc):
        return build_ffmpeg_command(audio, visual, part, res, fill, preview, ffmpeg=ffmpeg,
                                    visualizer=style, preview_seconds=preview_seconds,
                                    preview_start=start, encoder=enc, apple_silicon=apple_silicon,
                                    size_limit=size_limit)

    lock = lock_partial_file(part, out)  # before the finally below, which deletes `part`
    producer = playlist = None
    switches = []
    try:
        if style == MILKDROP:
            size = milkdrop_render_size(*RESOLUTIONS[normalize_res(res)])
            if skip_slow:
                presets = skip_slow_presets(pm_render, presets, slots_needed(start, total, preset_seconds),
                                            size, presets_dir, on_status, cancel_event)
            fd, playlist = tempfile.mkstemp(prefix="nestwave-presets-", suffix=".txt")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write("\n".join(presets) + "\n")
            producer = build_milkdrop_command(pm_render, ffmpeg, audio, playlist, start, total, size,
                                              preset_seconds, textures=presets_dir, flash=flash)
        cleanup = (part, playlist)
        if on_encoder:
            on_encoder(encoder)
        try:
            run_ffmpeg(command(encoder), total, on_progress, cancel_event, producer=producer,
                       cleanup_paths=cleanup, preset_switches=switches)
        except VideoMakerError as exc:
            if encoder != "hardware" or isinstance(exc, Cancelled) or not _hardware_encoder_failed(str(exc)):
                raise
            encoder = "x264"  # e.g. the media engine is busy or refuses this size
            if on_encoder:
                on_encoder(encoder)
            del switches[:]
            run_ffmpeg(command(encoder), total, on_progress, cancel_event, producer=producer,
                       cleanup_paths=cleanup, preset_switches=switches)
        os.replace(part, out)
        if switches:
            try:
                with open(preset_log_path(out), "w", encoding="utf-8") as f:
                    f.write(format_preset_log(out, switches, presets_dir, start))
            except OSError:
                pass  # the video is what matters
    finally:
        for path in (part, playlist):
            if path and os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    pass
        if lock is not None:
            lock.close()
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
    parser.add_argument("--visualizer", choices=list(ALL_VISUALIZERS),
                        help="draw an audio visualizer: "
                        + ", ".join("{} = {}".format(k, v[0]) for k, v in ALL_VISUALIZERS.items()))
    parser.add_argument("--presets", metavar="FOLDER",
                        help="milkdrop: folder of .milk presets, searched recursively "
                        "(default: the presets that come with the app)")
    parser.add_argument("--preset-seconds", type=float, default=DEFAULT_PRESET_SECONDS, metavar="SECONDS",
                        help="milkdrop: change preset this often (default %(default)g)")
    parser.add_argument("--no-shuffle", action="store_true",
                        help="milkdrop: play presets in alphabetical order instead of shuffled")
    parser.add_argument("--out", help="output .mp4 path")
    parser.add_argument("--res", default=DEFAULT_RES, choices=list(RESOLUTIONS),
                        help="output height (default %(default)s)")
    parser.add_argument("--skip-slow-presets", action="store_true",
                        help="Milkdrop: time each preset first and leave out ones that can't draw "
                        "{} frames a second at the render size (faster renders)".format(SLOW_PRESET_FPS))
    parser.add_argument("--encoder", default="auto", choices=list(ENCODERS),
                        help="hardware = the Mac's video encoder (fast), x264 = CPU (smaller files); "
                        "auto picks hardware when available (default)")
    parser.add_argument("--no-size-limit", action="store_true",
                        help="don't cap the bitrate of busy scenes: the best quality, but "
                        "files can be several times bigger")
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
    parser.add_argument("--flash-limit", choices=list(FLASH_LIMITS), default=DEFAULT_FLASH_LIMIT,
                        help="milkdrop: limit flashing (default), limit it more, or don't")
    parser.add_argument("--favourites-only", action="store_true",
                        help="milkdrop: play only your favourite presets (M in the live window)")
    parser.add_argument("--live", action="store_true",
                        help="live mode: play the Milkdrop presets (--presets, --preset-seconds, --no-shuffle, "
                             "--skip-slow-presets) in a window to the computer's sound, logging the presets "
                             "shown; Ctrl-C or closing the window ends it")
    parser.add_argument("--live-audio", metavar="INPUT",
                        help="live mode: record this audio input (name or UID, see --list-live-inputs) "
                             "instead of the computer's sound")
    parser.add_argument("--live-quality", choices=LIVE_QUALITIES, default=LIVE_QUALITIES[0],
                        help="live mode: standard (default), airplay (30 frames a second, so AirPlay's fixed "
                             "data rate goes further) or full (every pixel of a 4K or Retina screen)")
    parser.add_argument("--list-live-inputs", action="store_true", help="list the audio inputs for --live-audio")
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


def run_live_cli(args, parser) -> int:
    pm_live = find_pm_live()
    if not pm_live:
        sys.stderr.write("Live mode needs pm_live (milkdrop/build.sh builds it; macOS only).\n")
        return 1
    inputs = list_live_inputs(pm_live)
    if args.list_live_inputs:
        for uid, name in inputs:
            print("{}\t{}".format(name, uid))
        return 0
    audio, audio_name = LIVE_SYSTEM_AUDIO, "Computer audio"
    if args.live_audio:
        match = [(uid, name) for uid, name in inputs if args.live_audio in (uid, name)]
        if not match:
            parser.error("no audio input called {!r} (see --list-live-inputs)".format(args.live_audio))
        audio, audio_name = match[0]
    try:
        seconds = check_preset_seconds(args.preset_seconds)
        session = LiveSession(args.presets, seconds, not args.no_shuffle, args.skip_slow_presets, audio,
                              audio_name, on_preset=lambda name: print("Now: " + name, flush=True),
                              pm_live=pm_live, flash_limit=args.flash_limit,
                              favourites_only=args.favourites_only, quality=args.live_quality)
    except ValueError as exc:
        parser.error(str(exc))
    except VideoMakerError as exc:
        sys.stderr.write("{}\n".format(exc))
        return 1
    print("Live. Logging the presets to {}".format(session.log), flush=True)
    try:
        code = session.wait()
    except KeyboardInterrupt:
        session.stop()
        code = session.wait()
    error = session.error(code)
    if error:
        sys.stderr.write(error + "\n")
        return 1
    print("Session ended: {} presets shown. Log: {}".format(session.shown, session.log))
    return 0


def run_cli(argv) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    if args.check_update or args.update:
        return run_update_cli(install=args.update)
    if args.live or args.list_live_inputs:
        return run_live_cli(args, parser)
    required = ("audio", "out") if args.visualizer else ("audio", "visual", "out")
    missing = ["--" + n for n in required if not getattr(args, n)]
    if missing:
        parser.error("missing " + ", ".join(missing))

    out = args.out if os.path.splitext(args.out)[1] else args.out + ".mp4"
    try:
        check_preview_length(args.preview_length)
        check_preset_seconds(args.preset_seconds)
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
                   preview_seconds=args.preview_length, preview_start=preview_start,
                   presets_dir=args.presets, preset_seconds=args.preset_seconds,
                   shuffle=not args.no_shuffle, encoder=args.encoder,
                   skip_slow=args.skip_slow_presets, size_limit=not args.no_size_limit,
                   flash_limit=args.flash_limit, favourites_only=args.favourites_only,
                   on_status=lambda text: sys.stderr.write(text + "\r"),
                   on_encoder=lambda name: sys.stderr.write("Encoder: {}\n".format(
                       "Mac hardware (VideoToolbox)" if name == "hardware" else "x264")))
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
    "720p  (1280 × 720)": "720",
    "1080p  (1920 × 1080)": "1080",
    "1440p  (2560 × 1440)": "1440",
    "2160p  (3840 × 2160, 4K)": "2160",
}
ENCODER_LABELS = {
    "Fast (Mac hardware)": "hardware",
    "Standard (x264, smaller files)": "x264",
}
NO_VISUALIZER = "None (image or video only)"
VISUALIZER_LABELS = dict([(NO_VISUALIZER, None)] + [(v[0], k) for k, v in ALL_VISUALIZERS.items()])
PREVIEW_LENGTHS = tuple(range(PREVIEW_MIN_SECONDS, PREVIEW_MAX_SECONDS + 1, 5))


class App:
    def __init__(self, root):
        self.root = root
        root.title(APP_NAME)
        root.minsize(640, 0)

        self.audio = tk.StringVar()
        self.visual = tk.StringVar()
        self.out = tk.StringVar()
        self.res = tk.StringVar(value=next(k for k, v in RES_LABELS.items() if v == DEFAULT_RES))
        self.fill = tk.BooleanVar(value=False)
        self.visualizer = tk.StringVar(value=NO_VISUALIZER)
        self.visual_label = tk.StringVar(value="Image or video")
        self.preview_len = tk.StringVar(value=str(DEFAULT_PREVIEW_SECONDS))
        self.preview_from = tk.StringVar(value="")
        self.settings = load_settings()
        self.pm_render = find_pm_render()
        self.presets_dir = tk.StringVar(value=self.settings.get("milkdrop_presets", ""))
        self.preset_seconds = tk.StringVar(
            value="{:g}".format(self.settings.get("milkdrop_preset_seconds", DEFAULT_PRESET_SECONDS)))
        self.shuffle = tk.BooleanVar(value=self.settings.get("milkdrop_shuffle", True))
        self.skip_slow = tk.BooleanVar(value=self.settings.get("milkdrop_skip_slow", False))
        saved_flash = self.settings.get("milkdrop_flash_limit", DEFAULT_FLASH_LIMIT)
        self.flash_limit = tk.StringVar(value=next(
            (label for label, key in FLASH_LABELS.items() if key == saved_flash), next(iter(FLASH_LABELS))))
        self.favourites_only = tk.BooleanVar(value=self.settings.get("milkdrop_favourites_only", False))
        self.fav_window = None
        self.live_quality = tk.StringVar(value=next(
            (label for label, key in LIVE_QUALITY_LABELS.items() if key == self.settings.get("live_quality")),
            next(iter(LIVE_QUALITY_LABELS))))
        self.size_limit = tk.BooleanVar(value=self.settings.get("size_limit", True))
        ffmpeg = find_tool("ffmpeg")
        self.hardware_ok = bool(ffmpeg) and has_hardware_encoder(ffmpeg)
        saved = self.settings.get("encoder", "hardware")
        self.encoder = tk.StringVar(value=next(
            (k for k, v in ENCODER_LABELS.items() if v == saved), next(iter(ENCODER_LABELS))))
        self.status = tk.StringVar(
            value="Pick a recorded set, then an image or looping video, a visualizer, or both.")
        self.progress = tk.DoubleVar(value=0.0)

        self.events = queue.Queue()
        self.worker = None
        self.cancel_event = None
        self.started = 0.0
        self.confirmed_out = None  # path the save dialog already confirmed
        self.encoder_used = None
        self.encode_started = None
        self.auto_update = tk.BooleanVar(value=self.settings.get("auto_update_check", True))
        self.update_busy = False
        self.pm_live_path = find_pm_live()
        self.live = None  # the LiveSession while live
        self.live_inputs = {LIVE_SYSTEM_LABEL: LIVE_SYSTEM_AUDIO}
        self.live_input = tk.StringVar(value=LIVE_SYSTEM_LABEL)

        self._build()
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        if sys.platform == "darwin":  # Cmd-Q and Quit in the Dock skip WM_DELETE_WINDOW
            root.createcommand("::tk::mac::Quit", self.on_close)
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
        labels = [label for label, key in VISUALIZER_LABELS.items()
                  if key != MILKDROP or self.pm_render]
        viz = ttk.Combobox(frame, textvariable=self.visualizer, values=labels,
                           state="readonly", width=26)
        viz.grid(row=1, column=1, sticky="w", pady=4)
        viz.bind("<<ComboboxSelected>>", lambda e: self._visualizer_changed())

        # Milkdrop options, shown only while Milkdrop is the visualizer.
        self.milkdrop_widgets = [
            ttk.Label(frame, text="Milkdrop presets"),
            ttk.Entry(frame, textvariable=self.presets_dir),
            ttk.Button(frame, text="Choose…", command=self.choose_presets),
        ]
        for col, widget in enumerate(self.milkdrop_widgets):
            widget.grid(row=2, column=col, sticky="ew" if col == 1 else "w", pady=4,
                        padx=(8, 0) if col == 2 else (0, 10) if col == 0 else 0)
        opts = ttk.Frame(frame)
        opts.grid(row=3, column=1, columnspan=2, sticky="w", pady=(0, 4))
        line = ttk.Frame(opts)
        line.pack(anchor="w")
        ttk.Combobox(line, textvariable=self.preset_seconds, state="readonly", width=4,
                     values=[str(n) for n in PRESET_SECONDS_CHOICES]).pack(side="left")
        ttk.Label(line, text="seconds per preset").pack(side="left", padx=(6, 14))
        ttk.Checkbutton(line, text="Shuffle", variable=self.shuffle).pack(side="left")
        ttk.Checkbutton(line, text="Skip slow presets", variable=self.skip_slow).pack(side="left", padx=(14, 0))
        ttk.Button(line, text="Get more presets…", command=lambda: open_path(PRESET_PACK_URL)).pack(
            side="left", padx=(14, 0))
        line = ttk.Frame(opts)
        line.pack(anchor="w", pady=(6, 0))
        ttk.Combobox(line, textvariable=self.flash_limit, values=list(FLASH_LABELS), state="readonly",
                     width=27).pack(side="left")
        ttk.Checkbutton(line, text="Favourites only", variable=self.favourites_only).pack(side="left", padx=(14, 0))
        ttk.Button(line, text="Favourites…", command=self.open_favourites).pack(side="left", padx=(14, 0))
        self.milkdrop_widgets.append(opts)
        hint = ttk.Label(frame, foreground="gray", wraplength=480, text=(
            "Leave the folder blank to use the built-in Nestwave presets, or choose a folder of "
            ".milk files (subfolders are searched too). MilkDrop3 .milk2 presets aren't supported. "
            "Skip slow presets times each preset first and leaves out the ones too heavy to draw in "
            "real time: faster renders, a few presets fewer. Limit flashing turns strobes and sudden "
            "flashes into gentler pulses, for viewers sensitive to flashing light."))
        hint.grid(row=4, column=1, columnspan=2, sticky="w", pady=(0, 6))
        self.milkdrop_widgets.append(hint)

        # Live mode: the same presets, played to the Mac's sound in a window.
        if self.pm_live_path:
            live_label = ttk.Label(frame, text="Live")
            live_label.grid(row=5, column=0, sticky="w", pady=4)
            rows = ttk.Frame(frame)
            rows.grid(row=5, column=1, columnspan=2, sticky="w", pady=4)
            live, quality_row = ttk.Frame(rows), ttk.Frame(rows)
            live.pack(anchor="w")
            quality_row.pack(anchor="w", pady=(6, 0))
            self.live_input_box = ttk.Combobox(live, textvariable=self.live_input, state="readonly", width=34,
                                               postcommand=self._refresh_live_inputs)
            self.live_input_box.pack(side="left")
            self.live_btn = ttk.Button(live, text="Go live", command=self.toggle_live)
            self.live_btn.pack(side="left", padx=(8, 0))
            ttk.Button(live, text="Session logs", command=self.open_live_logs).pack(side="left", padx=(8, 0))
            ttk.Label(quality_row, text="Live quality").pack(side="left")
            ttk.Combobox(quality_row, textvariable=self.live_quality, values=list(LIVE_QUALITY_LABELS),
                         state="readonly", width=36).pack(side="left", padx=(8, 0))
            self._refresh_live_inputs()

        file_row(6, self.visual_label, self.visual, self.choose_visual)
        file_row(7, "Save as", self.out, self.choose_out, "Save as…")

        ttk.Label(frame, text="Resolution").grid(row=8, column=0, sticky="w", pady=4)
        res_row = ttk.Frame(frame)
        res_row.grid(row=8, column=1, columnspan=2, sticky="w", pady=4)
        ttk.Combobox(res_row, textvariable=self.res, values=list(RES_LABELS), state="readonly",
                     width=26).pack(side="left")
        if self.hardware_ok:  # otherwise x264 is the only choice
            ttk.Label(res_row, text="Encoder").pack(side="left", padx=(16, 6))
            ttk.Combobox(res_row, textvariable=self.encoder, values=list(ENCODER_LABELS),
                         state="readonly", width=26).pack(side="left")
        ttk.Checkbutton(res_row, text="Limit file size", variable=self.size_limit).pack(
            side="left", padx=(14, 0))

        ttk.Label(frame, text="Framing").grid(row=9, column=0, sticky="w", pady=4)
        framing = ttk.Frame(frame)
        framing.grid(row=9, column=1, columnspan=2, sticky="w", pady=4)
        ttk.Radiobutton(framing, text="Fit (black bars)", variable=self.fill, value=False).pack(side="left")
        ttk.Radiobutton(framing, text="Fill (crop)", variable=self.fill, value=True).pack(side="left", padx=(16, 0))

        ttk.Label(frame, text="Preview").grid(row=10, column=0, sticky="w", pady=4)
        prev = ttk.Frame(frame)
        prev.grid(row=10, column=1, columnspan=2, sticky="w", pady=4)
        length = ttk.Combobox(prev, textvariable=self.preview_len, values=[str(n) for n in PREVIEW_LENGTHS],
                              state="readonly", width=4)
        length.pack(side="left")
        length.bind("<<ComboboxSelected>>", lambda e: self._update_preview_label())
        ttk.Label(prev, text="seconds, starting at").pack(side="left", padx=(6, 6))
        ttk.Entry(prev, textvariable=self.preview_from, width=9).pack(side="left")
        ttk.Label(prev, text="mm:ss (blank = middle of the set)", foreground="gray").pack(side="left", padx=(6, 0))

        ttk.Progressbar(frame, variable=self.progress, maximum=100.0, mode="determinate").grid(
            row=11, column=0, columnspan=3, sticky="ew", pady=(14, 4))
        ttk.Label(frame, textvariable=self.status, wraplength=600).grid(
            row=12, column=0, columnspan=3, sticky="w")

        buttons = ttk.Frame(frame)
        buttons.grid(row=13, column=0, columnspan=3, sticky="e", pady=(14, 0))
        self.preview_btn = ttk.Button(buttons, command=lambda: self.start(True))
        self._update_preview_label()
        self.make_btn = ttk.Button(buttons, text="Make video", command=lambda: self.start(False))
        self.cancel_btn = ttk.Button(buttons, text="Cancel", command=self.cancel, state="disabled")
        self.preview_btn.pack(side="left")
        self.make_btn.pack(side="left", padx=8)
        self.cancel_btn.pack(side="left")

        ttk.Separator(frame).grid(row=14, column=0, columnspan=3, sticky="ew", pady=(14, 8))
        footer = ttk.Frame(frame)
        footer.grid(row=15, column=0, columnspan=3, sticky="ew")
        ttk.Label(footer, text="v" + __version__, foreground="gray").pack(side="left")
        self.update_btn = ttk.Button(footer, text="Check for updates",
                                     command=lambda: self._start_update_check(manual=True))
        self.update_btn.pack(side="right")
        ttk.Checkbutton(footer, text="Check automatically", variable=self.auto_update,
                        command=self._toggle_auto_update).pack(side="right", padx=(0, 10))
        self._visualizer_changed()

    def _update_preview_label(self):
        self.preview_btn.configure(text="Preview {} s".format(self.preview_len.get()))

    def _visualizer_changed(self):
        style = VISUALIZER_LABELS.get(self.visualizer.get())
        self.visual_label.set("Background (optional)" if style else "Image or video")
        for widget in self.milkdrop_widgets:
            if style == MILKDROP:
                widget.grid()
            else:
                widget.grid_remove()

    def _milkdrop_options(self) -> dict:
        """The Milkdrop settings in the window, checked and saved."""
        folder = self.presets_dir.get().strip()
        options = {"presets_dir": folder or None,
                   "preset_seconds": check_preset_seconds(self.preset_seconds.get()),
                   "shuffle": bool(self.shuffle.get()),
                   "skip_slow": bool(self.skip_slow.get()),
                   "flash_limit": FLASH_LABELS.get(self.flash_limit.get(), DEFAULT_FLASH_LIMIT),
                   "favourites_only": bool(self.favourites_only.get())}
        if options["favourites_only"]:
            favourite_presets()  # says so if there are none
        self.settings.update(milkdrop_presets=folder, milkdrop_preset_seconds=options["preset_seconds"],
                             milkdrop_shuffle=options["shuffle"], milkdrop_skip_slow=options["skip_slow"],
                             milkdrop_flash_limit=options["flash_limit"],
                             milkdrop_favourites_only=options["favourites_only"])
        save_settings(self.settings)
        return options

    # favourites -------------------------------------------------------------

    def open_favourites(self):
        if self.fav_window is not None and self.fav_window.winfo_exists():
            self.fav_window.deiconify()
            self.fav_window.lift()
            self._refresh_favourites()
            return
        win = self.fav_window = tk.Toplevel(self.root)
        win.title("Favourite presets")
        win.minsize(480, 300)
        body = ttk.Frame(win, padding=12)
        body.pack(fill="both", expand=True)
        ttk.Label(body, wraplength=560, text=(
            "Press M in the live window to add the preset that's playing (M again removes it), or add "
            ".milk files here. Tick Favourites only to play just these, live or in a video.")).pack(
            anchor="w", pady=(0, 8))
        box = ttk.Frame(body)
        box.pack(fill="both", expand=True)
        self.fav_list = tk.Listbox(box, selectmode="extended", height=14, activestyle="none")
        bar = ttk.Scrollbar(box, orient="vertical", command=self.fav_list.yview)
        self.fav_list.configure(yscrollcommand=bar.set)
        self.fav_list.pack(side="left", fill="both", expand=True)
        bar.pack(side="right", fill="y")
        self.fav_count = tk.StringVar()
        ttk.Label(body, textvariable=self.fav_count, foreground="gray").pack(anchor="w", pady=(6, 0))
        buttons = ttk.Frame(body)
        buttons.pack(fill="x", pady=(8, 0))
        ttk.Button(buttons, text="Add presets…", command=self._add_favourites).pack(side="left")
        ttk.Button(buttons, text="Remove", command=self._remove_favourites).pack(side="left", padx=(8, 0))
        ttk.Button(buttons, text="Show the list file", command=self._show_favourites_file).pack(
            side="left", padx=(8, 0))
        ttk.Button(buttons, text="Close", command=win.destroy).pack(side="right")
        win.bind("<FocusIn>", lambda e: self._refresh_favourites() if e.widget is win else None)
        self._refresh_favourites()

    def _favourite_label(self, path):
        """The preset's name, with its folder when that isn't the presets folder."""
        name = os.path.basename(path)
        within = lambda folder: folder and path.startswith(folder.rstrip(os.sep) + os.sep)
        folder = self.presets_dir.get().strip()
        if within(folder):
            name = os.path.relpath(path, folder)
        elif within(bundled_presets_dir()):
            name += "   (built-in)"
        else:
            name += "   (in {})".format(os.path.basename(os.path.dirname(path)) or os.path.dirname(path))
        return name if os.path.isfile(path) else name + "   (missing)"

    def _refresh_favourites(self):
        self.fav_paths = load_favourites()
        self.fav_list.delete(0, "end")
        for path in self.fav_paths:
            self.fav_list.insert("end", self._favourite_label(path))
        n = len(self.fav_paths)
        self.fav_count.set("{} favourite{}".format(n, "" if n == 1 else "s") if n else "No favourites yet.")

    def _add_favourites(self):
        folder = self.presets_dir.get().strip() or bundled_presets_dir()
        paths = filedialog.askopenfilenames(parent=self.fav_window, title="Add favourite presets",
                                            initialdir=folder or None,
                                            filetypes=[("Milkdrop presets", "*.milk")])
        if not paths:
            return
        favs = load_favourites()
        favs += [os.path.abspath(p) for p in paths if os.path.abspath(p) not in favs]
        save_favourites(favs)
        self._refresh_favourites()

    def _remove_favourites(self):
        chosen = {self.fav_paths[i] for i in self.fav_list.curselection()}
        if chosen:
            save_favourites([p for p in load_favourites() if p not in chosen])
            self._refresh_favourites()

    def _show_favourites_file(self):
        path = favourites_path()
        if not os.path.exists(path):
            save_favourites([])
        open_path(path, reveal=True)

    # live mode ------------------------------------------------------------

    def _refresh_live_inputs(self):
        inputs = {LIVE_SYSTEM_LABEL: LIVE_SYSTEM_AUDIO}
        for uid, name in list_live_inputs(self.pm_live_path):
            label = name if name not in inputs else "{} ({})".format(name, uid)
            inputs[label] = uid
        self.live_inputs = inputs
        self.live_input_box.configure(values=list(inputs))
        if self.live_input.get() not in inputs:
            self.live_input.set(LIVE_SYSTEM_LABEL)
        saved = self.settings.get("live_audio")
        if saved and self.live_input.get() == LIVE_SYSTEM_LABEL:
            for label, uid in inputs.items():
                if uid == saved:
                    self.live_input.set(label)

    def open_live_logs(self):
        folder = default_live_log_dir()
        os.makedirs(folder, exist_ok=True)
        open_path(folder)

    def toggle_live(self):
        if self.live is not None:
            self.live_btn.state(["disabled"])
            threading.Thread(target=self.live.stop, daemon=True).start()
            return
        if self.worker is not None and not messagebox.askyesno(
                APP_NAME, "A video is being made. Going live at the same time will slow it down.\n\n"
                          "Go live anyway?", parent=self.root):
            return
        label = self.live_input.get()
        audio = self.live_inputs.get(label, LIVE_SYSTEM_AUDIO)
        try:
            options = self._milkdrop_options()
            quality = LIVE_QUALITY_LABELS.get(self.live_quality.get())
            self.settings.update(live_audio=audio, live_quality=quality)
            save_settings(self.settings)
            self.live = LiveSession(options["presets_dir"], options["preset_seconds"], options["shuffle"],
                                    options["skip_slow"], audio,
                                    "Computer audio" if audio == LIVE_SYSTEM_AUDIO else label,
                                    on_preset=lambda name: self.events.put(("live-preset", name)),
                                    pm_live=self.pm_live_path, flash_limit=options["flash_limit"],
                                    favourites_only=options["favourites_only"], quality=quality)
        except (VideoMakerError, ValueError, OSError) as exc:
            self.live = None
            messagebox.showerror("Couldn't go live", str(exc), parent=self.root)
            return
        session = self.live
        threading.Thread(target=lambda: self.events.put(("live-ended", session, session.wait())),
                         daemon=True).start()
        self.live_btn.configure(text="End live session")
        if self.worker is None:
            self.status.set("Live. " + LIVE_KEYS_HINT)

    def _handle_live(self, event):
        if event[0] == "live-preset":
            if self.worker is None and self.live is not None:
                self.status.set("Live: {}.  {}".format(event[1], LIVE_KEYS_HINT))
            return
        _, session, code = event
        if session is self.live:
            self.live = None
        self.live_btn.configure(text="Go live")
        self.live_btn.state(["!disabled"])
        error = session.error(code)
        if self.worker is None:
            self.status.set("Live session ended: {} preset{} shown. Log: {}".format(
                session.shown, "" if session.shown == 1 else "s", session.log))
        if error:
            messagebox.showerror("Live mode", error, parent=self.root)

    def choose_presets(self):
        path = filedialog.askdirectory(title="Choose a folder of Milkdrop presets (.milk)",
                                       initialdir=self.presets_dir.get() or None, mustexist=True)
        if path:
            self.presets_dir.set(path)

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
            milkdrop = None
            if visualizer == MILKDROP:
                milkdrop = self._milkdrop_options()
        except FFmpegNotFound as exc:
            messagebox.showerror("ffmpeg not found", str(exc), parent=self.root)
            return
        except ValueError as exc:
            messagebox.showerror(APP_NAME, str(exc), parent=self.root)
            return
        except VideoMakerError as exc:  # no favourites yet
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
        encoder = ENCODER_LABELS.get(self.encoder.get(), "hardware") if self.hardware_ok else "x264"
        size_limit = bool(self.size_limit.get())
        if (self.settings.get("encoder") != encoder and self.hardware_ok) or \
                self.settings.get("size_limit", True) != size_limit:
            if self.hardware_ok:
                self.settings["encoder"] = encoder
            self.settings["size_limit"] = size_limit
            save_settings(self.settings)
        self.encoder_used = encoder
        self.cancel_event = threading.Event()
        self.started = time.monotonic()
        self.encode_started = None
        self.progress.set(0)
        self.status.set("Starting preview…" if preview else "Starting…")
        self._set_running(True)
        self.worker = threading.Thread(
            target=self._work,
            args=(audio, visual, out, res, self.fill.get(), preview, visualizer, preview_len, preview_start,
                  dict(milkdrop or {}, encoder=encoder, size_limit=size_limit)),
            daemon=True)
        self.worker.start()

    def _work(self, audio, visual, out, res, fill, preview, visualizer, preview_len, preview_start,
              milkdrop):
        info = ""
        try:
            duration = make_video(audio, visual, out, res, fill, preview,
                                  on_progress=lambda f, s: self.events.put(("progress", f, s)),
                                  cancel_event=self.cancel_event, visualizer=visualizer,
                                  preview_seconds=preview_len, preview_start=preview_start,
                                  on_encoder=lambda name: self.events.put(("encoder", name)),
                                  on_status=lambda text: self.events.put(("status", text)),
                                  **milkdrop)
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
                elif event[0] == "encoder":
                    if self.encoder_used is None or self.encode_started is None:
                        self.encode_started = time.monotonic()  # after any preset check
                    self.encoder_used = event[1]
                elif event[0] == "status":
                    if self.worker is not None and not self.cancel_event.is_set():
                        self.status.set(event[1])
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
            if self.encoder_used == "hardware":
                text += "  ·  hardware encoder"
            encoding = time.monotonic() - (self.encode_started or self.started)
            if 0.02 < fraction < 1.0:
                text += "  ·  about {} left".format(format_hms(encoding / fraction - encoding))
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
        if kind.startswith("live-"):
            self._handle_live(event)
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
        if self.live is not None:  # ends the session; its log gets its summary
            self.live.stop()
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

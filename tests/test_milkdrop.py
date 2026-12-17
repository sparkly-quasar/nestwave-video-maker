"""Milkdrop visualizer: command building, presets, and real renders with pm_render."""

import json
import os
import stat
import subprocess
import sys
import threading

import pytest

import nestwave_video_maker as nvm


def value_after(cmd, flag):
    return cmd[cmd.index(flag) + 1]


def inputs_of(cmd):
    return [cmd[i + 1] for i, a in enumerate(cmd) if a == "-i"]


# --- command building (pure) ------------------------------------------------

def test_milkdrop_is_a_visualizer():
    assert nvm.normalize_visualizer("milkdrop") == "milkdrop"
    assert "milkdrop" not in nvm.VISUALIZERS  # not an ffmpeg graph
    assert nvm.ALL_VISUALIZERS["milkdrop"][1] is None


@pytest.mark.parametrize("res,render,out", [
    ("720", (1280, 720), None), ("1080", (1920, 1080), None),
    ("1440", (1920, 1080), "scale=2560:1440"), ("2160", (1920, 1080), "scale=3840:2160"),
])
def test_milkdrop_reads_raw_frames_from_stdin(res, render, out):
    cmd = nvm.build_ffmpeg_command("set.wav", "", "o.mp4", res=res, visualizer="milkdrop")
    assert inputs_of(cmd) == ["pipe:0", "set.wav"]
    assert cmd[cmd.index("pipe:0") - 1] == "-i"
    assert value_after(cmd, "-f") == "rawvideo" and value_after(cmd, "-pix_fmt") == "rgba"
    assert value_after(cmd, "-video_size") == "{}x{}".format(*render)
    assert value_after(cmd, "-framerate") == "30"
    assert "-nostdin" in cmd  # keyboard interaction off; pipe:0 input still works
    graph = value_after(cmd, "-filter_complex")
    assert graph.startswith("[0:v:0]vflip")  # OpenGL rows are bottom-up
    assert "format=gbrp" not in graph  # nothing to blend: straight to YUV
    assert (out in graph) if out else "scale=1280:720" not in graph and "flags=bicubic" not in graph
    maps = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-map"]
    assert maps == ["[vout]", "1:a:0"] and value_after(cmd, "-map_metadata") == "1"


def test_milkdrop_over_background():
    cmd = nvm.build_ffmpeg_command("set.wav", "cover.png", "o.mp4", visualizer="milkdrop", fill=True)
    assert inputs_of(cmd) == ["pipe:0", "cover.png", "set.wav"]
    graph = value_after(cmd, "-filter_complex")
    assert "[0:v:0]vflip,format=gbrp[viz]" in graph
    assert "[1:v:0]" in graph and "crop=1920:1080" in graph
    assert "blend=all_mode=screen" in graph
    assert [cmd[i + 1] for i, a in enumerate(cmd) if a == "-map"] == ["[vout]", "2:a:0"]


def test_milkdrop_preview_seeks_audio_only():
    cmd = nvm.build_ffmpeg_command("set.wav", "", "o.mp4", visualizer="milkdrop", preview=True,
                                   preview_seconds=20, preview_start=90)
    ss = cmd.index("-ss")
    assert cmd[ss + 1] == "90.000" and cmd[ss + 2:ss + 4] == ["-i", "set.wav"]
    assert value_after(cmd, "-t") == "20"


def test_build_milkdrop_command():
    cmd = nvm.build_milkdrop_command("/x/pm_render", "/y/ffmpeg", "set.wav", "list.txt", 90, 20,
                                     (1920, 1080), 60, textures="/presets")
    assert cmd[0] == "/x/pm_render"
    assert value_after(cmd, "--ffmpeg") == "/y/ffmpeg"
    assert value_after(cmd, "--audio") == "set.wav"
    assert value_after(cmd, "--start") == "90.000"
    assert value_after(cmd, "--duration") == "20.000"
    assert value_after(cmd, "--size") == "1920x1080"
    assert value_after(cmd, "--fps") == "30"
    assert value_after(cmd, "--switch") == "60"
    assert value_after(cmd, "--blend") == "2.5"
    assert value_after(cmd, "--mesh") == "64x48"
    assert value_after(cmd, "--playlist") == "list.txt"
    assert value_after(cmd, "--textures") == "/presets"
    assert "--textures" not in nvm.build_milkdrop_command("p", "f", "a", "l", 0, 1, (2, 2))


def test_render_size():
    assert nvm.milkdrop_render_size(1280, 720) == (1280, 720)
    assert nvm.milkdrop_render_size(1920, 1080) == (1920, 1080)
    assert nvm.milkdrop_render_size(3840, 2160) == (1920, 1080)


@pytest.mark.parametrize("seconds", [4, 3601, -1])
def test_preset_seconds_bounds(seconds):
    with pytest.raises(ValueError):
        nvm.check_preset_seconds(seconds)
    assert nvm.check_preset_seconds("30") == 30


def test_preset_order():
    paths = ["/p/b.milk", "/p/A.milk", "/q/c.milk", "/p/d.milk", "/p/e.milk", "/p/f.milk"]
    assert nvm.order_presets(paths, shuffle=False) == [
        "/p/A.milk", "/p/b.milk", "/q/c.milk", "/p/d.milk", "/p/e.milk", "/p/f.milk"]
    one = nvm.order_presets(paths, True, "set.wav")
    assert sorted(one) == sorted(paths)
    # Same set, same order (so a preview matches the full render)...
    assert nvm.order_presets(list(reversed(paths)), True, "set.wav") == one
    # ...and different sets get different orders.
    orders = {tuple(nvm.order_presets(paths, True, "set{}.wav".format(i))) for i in range(10)}
    assert len(orders) > 1


def test_parse_preset_switch():
    assert nvm.parse_preset_switch("pm_render: 30.00s preset /p/a b.milk\n") == (30.0, "/p/a b.milk")
    assert nvm.parse_preset_switch("pm_render: skipped preset /p/x.milk: bad\n") is None
    assert nvm.parse_preset_switch("pm_render: Apple M1, OpenGL 4.1, 3 presets") is None


def test_preset_log(tmp_path):
    out = str(tmp_path / "set.mp4")
    assert nvm.preset_log_path(out) == str(tmp_path / "set.presets.txt")
    text = nvm.format_preset_log(out, [(2700.0, "/p/Geiss/a.milk"), (2730.0, "/elsewhere/b.milk")],
                                 "/p", start=2700.0)
    assert text.splitlines() == ["Milkdrop presets in set.mp4", "Presets folder: /p", "",
                                 "    0:00  Geiss/a.milk", "    0:30  /elsewhere/b.milk"]


def test_find_presets(tmp_path):
    (tmp_path / "pack" / "deep").mkdir(parents=True)
    (tmp_path / ".hidden").mkdir()
    for name in ("a.milk", "B.MILK", "pack/c.milk", "pack/deep/d.milk", "pack/x.milk2",
                 "notes.txt", ".hidden/e.milk", "pack/._f.milk"):
        (tmp_path / name).write_text("[preset00]\n")
    found, skipped = nvm.find_presets(str(tmp_path))
    names = sorted(os.path.relpath(p, str(tmp_path)) for p in found)
    assert names == sorted(["a.milk", "B.MILK", os.path.join("pack", "c.milk"),
                            os.path.join("pack", "deep", "d.milk")])
    assert skipped == 1


def test_find_presets_errors(tmp_path):
    with pytest.raises(nvm.VideoMakerError, match="not found"):
        nvm.find_presets(str(tmp_path / "missing"))
    (tmp_path / "only.milk2").write_text("x")
    with pytest.raises(nvm.VideoMakerError, match=r"\.milk2"):
        nvm.find_presets(str(tmp_path))


def test_bundled_presets_are_ours():
    folder = nvm.bundled_presets_dir()
    assert folder and os.path.isdir(folder)
    found, _ = nvm.find_presets(folder)
    assert len(found) >= 4
    assert all(os.path.basename(p).startswith("Nestwave - ") for p in found)


def test_pm_render_env_override(tmp_path, monkeypatch):
    fake = tmp_path / "pm_render"
    fake.write_text("#!/bin/sh\n")
    fake.chmod(0o755)
    monkeypatch.setenv("NESTWAVE_PM_RENDER", str(fake))
    assert nvm.find_pm_render() == str(fake)
    monkeypatch.setenv("NESTWAVE_PM_RENDER", str(tmp_path / "nope"))
    assert nvm.find_pm_render() is None
    with pytest.raises(nvm.VideoMakerError, match="pm_render"):
        nvm.require_pm_render()


def test_cli_milkdrop_options(monkeypatch):
    seen = {}
    monkeypatch.setattr(nvm, "make_video", lambda *a, **kw: seen.update(kw) or 10.0)
    assert nvm.main(["--audio", "s.wav", "--visualizer", "milkdrop", "--out", "o.mp4",
                     "--presets", "/milk", "--preset-seconds", "60", "--no-shuffle", "--res", "720"]) == 0
    assert seen["visualizer"] == "milkdrop"
    assert seen["presets_dir"] == "/milk" and seen["preset_seconds"] == 60 and seen["shuffle"] is False


# --- real renders -----------------------------------------------------------

FFMPEG = nvm.find_tool("ffmpeg")
FFPROBE = nvm.find_tool("ffprobe")
PM_RENDER = nvm.find_pm_render()
needs_ffmpeg = pytest.mark.skipif(not (FFMPEG and FFPROBE), reason="ffmpeg/ffprobe not installed")
needs_pm = pytest.mark.skipif(not (FFMPEG and FFPROBE and PM_RENDER),
                              reason="pm_render not built (milkdrop/build.sh)")


def probe(path):
    out = subprocess.run([FFPROBE, "-v", "error", "-show_streams", "-show_format", "-of", "json", path],
                         check=True, capture_output=True, text=True).stdout
    data = json.loads(out)
    video = next(s for s in data["streams"] if s["codec_type"] == "video")
    audio = next(s for s in data["streams"] if s["codec_type"] == "audio")
    return video, audio, float(data["format"]["duration"])


@pytest.fixture(scope="module")
def music(tmp_path_factory):
    d = tmp_path_factory.mktemp("milk")
    path = str(d / "beat.wav")
    # A kick-ish pulse over a chord, so presets have something to react to.
    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i",
                    "aevalsrc='0.6*sin(2*PI*55*t)*exp(-8*mod(t,0.5))+0.2*sin(2*PI*440*t)+0.15*sin(2*PI*660*t)'"
                    ":s=44100:d=6", "-ac", "2", path], check=True)
    cover = str(d / "cover.png")
    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=800x800:rate=1",
                    "-frames:v", "1", cover], check=True)
    return {"audio": path, "cover": cover, "dir": d}


@needs_pm
@pytest.mark.parametrize("res,size", [("720", (1280, 720)), ("1080", (1920, 1080))])
def test_render_milkdrop(music, tmp_path, res, size):
    out = str(tmp_path / "m.mp4")
    nvm.make_video(music["audio"], "", out, res, visualizer="milkdrop", preset_seconds=5)
    video, audio, length = probe(out)
    assert (video["width"], video["height"]) == size
    assert video["codec_name"] == "h264" and video["r_frame_rate"] == "30/1"
    assert video.get("color_space") == "bt709"
    assert video.get("color_primaries") == "bt709" and video.get("color_transfer") == "bt709"
    assert audio["codec_name"] == "aac" and int(audio["sample_rate"]) == 48000
    assert length == pytest.approx(6.0, abs=0.2)
    # It actually drew something: the middle frame isn't black.
    stats = subprocess.run(
        [FFMPEG, "-v", "error", "-ss", "3", "-i", out, "-frames:v", "1",
         "-vf", "signalstats,metadata=print:key=lavfi.signalstats.YAVG:file=-", "-f", "null", "-"],
        capture_output=True, text=True, check=True).stdout
    assert float(stats.split("YAVG=")[1].split()[0]) > 20
    assert not os.path.exists(out + ".part")


@needs_pm
def test_milkdrop_preview_over_background_1440(music, tmp_path):
    out = str(tmp_path / "p.mp4")
    nvm.make_video(music["audio"], music["cover"], out, "1440", fill=True, preview=True,
                   visualizer="milkdrop", preview_seconds=15, preview_start=1,
                   presets_dir=nvm.bundled_presets_dir(), shuffle=False)
    video, _, length = probe(out)
    assert (video["width"], video["height"]) == (2560, 1440)
    # A 15 s preview of a 6 s set is the whole set (the start is clamped).
    assert length == pytest.approx(6.0, abs=0.2)


@needs_pm
def test_milkdrop_cancel_stops_both_processes(music, tmp_path):
    long_audio = str(tmp_path / "long.wav")
    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=220:d=120", long_audio],
                   check=True)
    out = str(tmp_path / "c.mp4")
    cancel = threading.Event()
    seen = []

    def progress(fraction, seconds):
        seen.append(seconds)
        if seconds > 1:
            cancel.set()

    with pytest.raises(nvm.Cancelled):
        nvm.make_video(long_audio, "", out, "720", on_progress=progress, cancel_event=cancel,
                       visualizer="milkdrop")
    assert seen and not os.path.exists(out) and not os.path.exists(out + ".part")
    leftover = subprocess.run(["pgrep", "-f", "pm_render.*" + os.path.basename(long_audio)],
                              capture_output=True, text=True).stdout.strip()
    assert leftover == ""


@needs_ffmpeg
def test_renderer_failure_is_reported(music, tmp_path, monkeypatch):
    fake = tmp_path / "pm_render"
    fake.write_text("#!/bin/sh\necho 'pm_render: none of the presets could be loaded' >&2\nexit 3\n")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("NESTWAVE_PM_RENDER", str(fake))
    out = str(tmp_path / "f.mp4")
    with pytest.raises(nvm.VideoMakerError, match="none of the presets could be loaded"):
        nvm.make_video(music["audio"], "", out, "720", visualizer="milkdrop")
    assert not os.path.exists(out) and not os.path.exists(out + ".part")
    leftovers = [n for n in os.listdir(os.path.dirname(out))]
    assert leftovers == ["pm_render"]


@needs_pm
def test_cli_milkdrop_end_to_end(music, tmp_path):
    out = str(tmp_path / "cli.mp4")
    result = subprocess.run([sys.executable, nvm.__file__, "--audio", music["audio"], "--visualizer",
                             "milkdrop", "--res", "720", "--preset-seconds", "5", "--out", out],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    video, _, _ = probe(out)
    assert (video["width"], video["height"]) == (1280, 720)
    log = open(nvm.preset_log_path(out), encoding="utf-8").read().splitlines()
    assert log[3].startswith("    0:00  Nestwave - ") and log[4].startswith("    0:05  ")

"""End-to-end tests: generate tiny inputs with ffmpeg, render, check with ffprobe."""

import json
import os
import subprocess
import threading

import pytest

import nestwave_video_maker as nvm

FFMPEG = nvm.find_tool("ffmpeg")
FFPROBE = nvm.find_tool("ffprobe")

pytestmark = pytest.mark.skipif(not (FFMPEG and FFPROBE), reason="ffmpeg/ffprobe not installed")

AUDIO_SECONDS = 3.0


def ffmpeg(*args):
    subprocess.run([FFMPEG, "-v", "error", "-y", *args], check=True)


def probe(path):
    out = subprocess.run(
        [FFPROBE, "-v", "error", "-show_streams", "-show_format", "-of", "json", path],
        check=True, capture_output=True, text=True,
    ).stdout
    data = json.loads(out)
    video = next(s for s in data["streams"] if s["codec_type"] == "video")
    audio = next(s for s in data["streams"] if s["codec_type"] == "audio")
    return video, audio, float(data["format"]["duration"])


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    d = tmp_path_factory.mktemp("media")
    sine = str(d / "sine.wav")
    image = str(d / "cover.png")
    clip = str(d / "loop.mp4")
    # 44.1 kHz mono on purpose: the output must still be 48 kHz stereo.
    ffmpeg("-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration={}".format(AUDIO_SECONDS), sine)
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=1000x1000:rate=1", "-frames:v", "1", image)
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25:duration=1", "-pix_fmt", "yuv420p", clip)
    return {"audio": sine, "image": image, "clip": clip}


def check_output(path, width=1920, height=1080, duration=AUDIO_SECONDS):
    video, audio, length = probe(path)
    assert (video["width"], video["height"]) == (width, height)
    assert video["codec_name"] == "h264"
    assert video["pix_fmt"] == "yuv420p"
    assert video.get("color_space") == "bt709"
    assert video.get("color_primaries") == "bt709" and video.get("color_transfer") == "bt709"
    assert video["r_frame_rate"] == "30/1"
    assert audio["codec_name"] == "aac"
    assert int(audio["sample_rate"]) == 48000
    assert audio["channels"] == 2
    assert length == pytest.approx(duration, abs=0.2)


@pytest.mark.parametrize("fill", [False, True])
def test_image_to_video(media, tmp_path, fill):
    out = str(tmp_path / "out.mp4")
    seen = []
    duration = nvm.make_video(media["audio"], media["image"], out, fill=fill,
                              on_progress=lambda f, s: seen.append(f))
    assert duration == pytest.approx(AUDIO_SECONDS, abs=0.05)
    check_output(out)
    assert seen and seen[-1] == 1.0
    assert not os.path.exists(out + ".part")


def test_looping_video_covers_whole_set(media, tmp_path):
    # The clip is 1 s long and the audio 3 s, so it must loop.
    out = str(tmp_path / "loop-out.mp4")
    nvm.make_video(media["audio"], media["clip"], out, res="1440")
    check_output(out, 2560, 1440)


def mean_volume(path):
    err = subprocess.run([FFMPEG, "-hide_banner", "-i", path, "-af", "volumedetect", "-f", "null", "-"],
                         capture_output=True, text=True).stderr
    line = next(l for l in err.splitlines() if "mean_volume" in l)
    return float(line.split("mean_volume:")[1].split("dB")[0])


@pytest.fixture(scope="module")
def silence_then_tone(tmp_path_factory):
    """40 s: 20 s of silence, then 20 s of tone, so we can tell where a preview starts."""
    path = str(tmp_path_factory.mktemp("set") / "set.flac")
    ffmpeg("-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo:d=20",
           "-f", "lavfi", "-i", "sine=frequency=220:sample_rate=48000:duration=20",
           "-filter_complex", "[0:a][1:a]concat=n=2:v=0:a=1", path)
    return path


def test_preview_length_and_start(media, silence_then_tone, tmp_path):
    out = str(tmp_path / "late.mp4")
    nvm.make_video(silence_then_tone, media["image"], out, preview=True,
                   preview_seconds=15, preview_start=22)
    check_output(out, duration=15)
    assert mean_volume(out) > -40  # the tone half

    early = str(tmp_path / "early.mp4")
    nvm.make_video(silence_then_tone, media["image"], early, preview=True,
                   preview_seconds=15, preview_start=0)
    check_output(early, duration=15)
    assert mean_volume(early) < -80  # the silent half


def test_preview_defaults_to_middle_of_set(media, silence_then_tone, tmp_path):
    out = str(tmp_path / "middle.mp4")
    nvm.make_video(silence_then_tone, media["image"], out, preview=True, preview_seconds=30)
    check_output(out, duration=30)  # 5 s .. 35 s


def test_preview_of_short_set_is_whole_set(media, tmp_path):
    out = str(tmp_path / "short.mp4")
    nvm.make_video(media["audio"], media["image"], out, preview=True, preview_start=60)
    check_output(out)  # 3 s audio: whole thing


@pytest.mark.parametrize("style", sorted(nvm.VISUALIZERS))
def test_visualizer_styles(media, tmp_path, style):
    out = str(tmp_path / "{}.mp4".format(style))
    nvm.make_video(media["audio"], "", out, visualizer=style)
    check_output(out)


def test_visualizer_over_looping_video_1440_fill(media, tmp_path):
    out = str(tmp_path / "bg.mp4")
    nvm.make_video(media["audio"], media["clip"], out, res="1440", fill=True, visualizer="bars")
    check_output(out, 2560, 1440)


def test_bars_4k(media, tmp_path):
    out = str(tmp_path / "bars4k.mp4")
    nvm.make_video(media["audio"], media["image"], out, res="2160", visualizer="bars")
    check_output(out, 3840, 2160)


def test_cancel_deletes_partial_file(media, tmp_path):
    out = str(tmp_path / "cancelled.mp4")
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(nvm.Cancelled):
        nvm.make_video(media["audio"], media["image"], out, cancel_event=cancel)
    assert not os.path.exists(out)
    assert not os.path.exists(out + ".part")


def test_refuses_to_overwrite_input(media):
    size = os.path.getsize(media["audio"])
    with pytest.raises(ValueError):
        nvm.make_video(media["audio"], media["image"], media["audio"])
    assert os.path.getsize(media["audio"]) == size


def test_cli_end_to_end(media, tmp_path):
    out = str(tmp_path / "cli.mp4")
    code = nvm.main(["--audio", media["audio"], "--visual", media["image"], "--out", out, "--fill"])
    assert code == 0
    check_output(out)

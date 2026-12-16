"""Video encoder choice: x264 or the Mac's hardware (VideoToolbox) encoder."""

import json
import os
import subprocess

import pytest

import nestwave_video_maker as nvm


def value_after(cmd, flag):
    return cmd[cmd.index(flag) + 1]


def test_x264_args():
    assert nvm.video_codec_args("x264", "1080", size_limit=False) == [
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "18"]
    assert nvm.video_codec_args("x264", "1080", still_image=True, size_limit=False)[-2:] == [
        "-tune", "stillimage"]


def test_hardware_args_apple_silicon():
    args = nvm.video_codec_args("hardware", "1080", still_image=True, size_limit=False)
    assert args == ["-c:v", "h264_videotoolbox", "-profile:v", "high", "-q:v", "75"]  # no x264 tune


@pytest.mark.parametrize("encoder", ["x264", "hardware"])
@pytest.mark.parametrize("res,cap,buf", [("720", "15M", "30M"), ("1080", "25M", "50M"),
                                         ("1440", "40M", "80M"), ("2160", "80M", "160M")])
def test_size_limit_caps_peak_bitrate_by_default(encoder, res, cap, buf):
    args = nvm.video_codec_args(encoder, res)
    assert value_after(args, "-maxrate") == cap and value_after(args, "-bufsize") == buf
    assert "-maxrate" not in nvm.video_codec_args(encoder, res, size_limit=False)
    # constant quality still decides calm scenes; the cap only trims busy ones
    assert ("-crf" if encoder == "x264" else "-q:v") in args


def test_size_limit_leaves_intel_fixed_bitrate_alone():
    assert nvm.video_codec_args("hardware", "720", apple_silicon=False) == \
        nvm.video_codec_args("hardware", "720", apple_silicon=False, size_limit=False)


def test_command_passes_size_limit():
    cmd = nvm.build_ffmpeg_command("set.wav", "cover.png", "o.mp4", res="720")
    assert value_after(cmd, "-maxrate") == "15M"
    cmd = nvm.build_ffmpeg_command("set.wav", "cover.png", "o.mp4", res="720", size_limit=False)
    assert "-maxrate" not in cmd and "-bufsize" not in cmd


def test_cli_no_size_limit(monkeypatch):
    seen = {}
    monkeypatch.setattr(nvm, "make_video", lambda *a, **kw: seen.update(kw) or 10.0)
    assert nvm.main(["--audio", "set.wav", "--visual", "c.png", "--out", "o.mp4", "--no-size-limit"]) == 0
    assert seen["size_limit"] is False


@pytest.mark.parametrize("res,rate", [("720", "10M"), ("1080", "20M"), ("1440", "35M"), ("2160", "60M")])
def test_hardware_args_intel_use_bitrate(res, rate):
    args = nvm.video_codec_args("hardware", res, apple_silicon=False)
    assert value_after(args, "-b:v") == rate and "-q:v" not in args


@pytest.mark.parametrize("visualizer", [None, "bars", "milkdrop"])
def test_command_with_hardware_encoder(visualizer):
    cmd = nvm.build_ffmpeg_command("set.wav", "cover.png", "o.mp4", visualizer=visualizer, encoder="hardware")
    assert value_after(cmd, "-c:v") == "h264_videotoolbox"
    assert "-crf" not in cmd and "-tune" not in cmd
    for flag, value in (("-pix_fmt", "yuv420p"), ("-colorspace", "bt709"), ("-color_range", "tv"),
                        ("-c:a", "aac"), ("-movflags", "+faststart")):
        assert value in cmd[cmd.index(flag) + 1:]


def test_command_needs_a_resolved_encoder():
    with pytest.raises(ValueError):
        nvm.build_ffmpeg_command("set.wav", "cover.png", "o.mp4", encoder="auto")


def test_normalize_encoder():
    assert nvm.normalize_encoder(None) == "auto"
    assert nvm.normalize_encoder(" X264 ") == "x264"
    with pytest.raises(ValueError):
        nvm.normalize_encoder("nvenc")


def test_resolve_encoder(monkeypatch):
    monkeypatch.setattr(nvm, "has_hardware_encoder", lambda ffmpeg: True)
    assert nvm.resolve_encoder("auto", "ffmpeg") == "hardware"
    assert nvm.resolve_encoder("x264", "ffmpeg") == "x264"
    monkeypatch.setattr(nvm, "has_hardware_encoder", lambda ffmpeg: False)
    assert nvm.resolve_encoder("auto", "ffmpeg") == "x264"
    with pytest.raises(nvm.VideoMakerError, match="VideoToolbox"):
        nvm.resolve_encoder("hardware", "ffmpeg")


@pytest.mark.parametrize("message,expected", [
    ("ffmpeg failed (exit code 1):\n[h264_videotoolbox @ 0x1] Error: cannot create compression session", True),
    ("ffmpeg failed (exit code 1):\nError while opening encoder for output stream #0:0", True),
    ("ffmpeg failed (exit code 1):\nUnknown encoder 'h264_videotoolbox'", True),
    ("ffmpeg failed (exit code 1):\nset.wav: No such file or directory", False),
    ("The Milkdrop renderer failed (exit code 3):\nnone of the presets could be loaded", False),
])
def test_hardware_failure_detection(message, expected):
    assert nvm._hardware_encoder_failed(message) is expected


def test_cli_encoder_option(monkeypatch):
    seen = {}
    monkeypatch.setattr(nvm, "make_video", lambda *a, **kw: seen.update(kw) or 1.0)
    assert nvm.main(["--audio", "a.wav", "--visual", "b.png", "--out", "c.mp4", "--encoder", "x264"]) == 0
    assert seen["encoder"] == "x264"
    with pytest.raises(SystemExit):
        nvm.main(["--audio", "a.wav", "--visual", "b.png", "--out", "c.mp4", "--encoder", "nvenc"])


# --- real encodes -----------------------------------------------------------

FFMPEG = nvm.find_tool("ffmpeg")
FFPROBE = nvm.find_tool("ffprobe")
HARDWARE = bool(FFMPEG) and nvm.has_hardware_encoder(FFMPEG)
needs_hw = pytest.mark.skipif(not (HARDWARE and FFPROBE), reason="no VideoToolbox encoder here")


def probe(path):
    out = subprocess.run([FFPROBE, "-v", "error", "-show_streams", "-show_format", "-of", "json", path],
                         check=True, capture_output=True, text=True).stdout
    data = json.loads(out)
    return next(s for s in data["streams"] if s["codec_type"] == "video"), float(data["format"]["duration"])


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    d = tmp_path_factory.mktemp("enc")
    audio, image = str(d / "a.wav"), str(d / "c.png")
    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=330:d=3", audio], check=True)
    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=900x900:rate=1",
                    "-frames:v", "1", image], check=True)
    return audio, image


@needs_hw
@pytest.mark.parametrize("visualizer,res,size", [(None, "1080", (1920, 1080)), ("bars", "720", (1280, 720))])
def test_hardware_encode(media, tmp_path, visualizer, res, size):
    audio, image = media
    out = str(tmp_path / "hw.mp4")
    used = []
    nvm.make_video(audio, image, out, res, visualizer=visualizer, encoder="auto", on_encoder=used.append)
    assert used == ["hardware"]
    video, length = probe(out)
    assert (video["width"], video["height"]) == size
    assert video["codec_name"] == "h264" and video["profile"] == "High"
    assert video["pix_fmt"] == "yuv420p" and video.get("color_space") == "bt709"
    assert video.get("color_primaries") == "bt709" and video.get("color_transfer") == "bt709"
    assert video["r_frame_rate"] == "30/1"
    assert length == pytest.approx(3.0, abs=0.2)


@needs_hw
def test_falls_back_to_x264_when_hardware_fails(media, tmp_path, monkeypatch):
    audio, image = media
    monkeypatch.setattr(nvm, "HARDWARE_ENCODER", "h264_videotoolbox_missing")  # makes ffmpeg fail to open it
    monkeypatch.setattr(nvm, "has_hardware_encoder", lambda ffmpeg: True)
    out = str(tmp_path / "fb.mp4")
    used = []
    nvm.make_video(audio, image, out, "720", encoder="hardware", on_encoder=used.append)
    assert used == ["hardware", "x264"]
    video, _ = probe(out)
    assert video["codec_name"] == "h264" and (video["width"], video["height"]) == (1280, 720)
    assert not os.path.exists(out + ".part")

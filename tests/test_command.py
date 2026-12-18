"""Unit tests for the pure command-building helpers (no ffmpeg needed)."""

import os
import re

import pytest

import nestwave_video_maker as nvm


def cmd_for(visual="cover.png", **kwargs):
    return nvm.build_ffmpeg_command("set.wav", visual, "out.mp4", **kwargs)


def value_after(cmd, flag):
    return cmd[cmd.index(flag) + 1]


def test_image_loops_with_loop_1_and_stillimage_tune():
    cmd = cmd_for("cover.png")
    i = cmd.index("cover.png")
    assert cmd[i - 1] == "-i"
    assert cmd[cmd.index("-loop"):cmd.index("-loop") + 2] == ["-loop", "1"]
    assert cmd.index("-loop") < i
    assert "-stream_loop" not in cmd
    assert value_after(cmd, "-tune") == "stillimage"


@pytest.mark.parametrize("visual", ["loop.mp4", "loop.MOV", "loop.webm", "loop.gif"])
def test_video_uses_stream_loop_and_no_tune(visual):
    cmd = cmd_for(visual)
    assert value_after(cmd, "-stream_loop") == "-1"
    assert cmd.index("-stream_loop") < cmd.index(visual)
    assert "-loop" not in cmd
    assert "-tune" not in cmd


@pytest.mark.parametrize("visual", ["a.png", "a.jpg", "a.JPEG", "a.webp"])
def test_image_extensions(visual):
    assert nvm.visual_kind(visual) == "image"


def test_unknown_visual_extension_rejected():
    with pytest.raises(ValueError):
        cmd_for("notes.txt")


def test_video_encoding_settings():
    cmd = cmd_for()
    assert value_after(cmd, "-c:v") == "libx264"
    assert value_after(cmd, "-preset") == "veryfast"
    assert value_after(cmd, "-crf") == "18"
    assert value_after(cmd, "-pix_fmt") == "yuv420p"
    assert value_after(cmd, "-r") == "30"
    for flag in ("-colorspace", "-color_primaries", "-color_trc"):
        assert value_after(cmd, flag) == "bt709"
    assert "bt709" in value_after(cmd, "-vf")


def test_audio_encoding_settings():
    cmd = cmd_for()
    assert value_after(cmd, "-c:a") == "aac"
    assert value_after(cmd, "-profile:a") == "aac_low"
    assert value_after(cmd, "-b:a") == "384k"
    assert value_after(cmd, "-ar") == "48000"
    assert value_after(cmd, "-ac") == "2"


def test_container_settings_and_output_last():
    cmd = cmd_for()
    assert value_after(cmd, "-movflags") == "+faststart"
    assert "-shortest" in cmd
    assert cmd[-1] == "out.mp4"
    assert value_after(cmd, "-f") == "mp4"


def test_inputs_mapped_visual_first_audio_second():
    cmd = cmd_for()
    inputs = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-i"]
    assert inputs == ["cover.png", "set.wav"]
    maps = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-map"]
    assert maps == ["0:v:0", "1:a:0"]


def test_progress_pipe_flag():
    assert value_after(cmd_for(), "-progress") == "pipe:1"
    assert "-progress" not in cmd_for(progress=False)


@pytest.mark.parametrize("res,size", [("720", "1280:720"), ("720p", "1280:720"),
                                      ("1080", "1920:1080"), ("1440", "2560:1440"),
                                      ("2160", "3840:2160"), (2160, "3840:2160"),
                                      ("1440p", "2560:1440")])
def test_resolutions(res, size):
    assert "scale={}".format(size) in value_after(cmd_for(res=res), "-vf")


def test_bad_resolution():
    with pytest.raises(ValueError):
        cmd_for(res="480")


def test_fit_pads_with_black_bars():
    vf = value_after(cmd_for(fill=False), "-vf")
    assert "force_original_aspect_ratio=decrease" in vf
    assert "pad=1920:1080" in vf and "color=black" in vf
    assert "crop" not in vf


def test_fill_crops():
    vf = value_after(cmd_for(fill=True), "-vf")
    assert "force_original_aspect_ratio=increase" in vf
    assert "crop=1920:1080" in vf
    assert "pad=" not in vf


def test_preview_limits_duration():
    cmd = cmd_for(preview=True)
    assert value_after(cmd, "-t") == str(nvm.DEFAULT_PREVIEW_SECONDS)
    assert cmd.index("-t") > cmd.index("set.wav")  # output option, not input
    assert "-t" not in cmd_for(preview=False)
    assert value_after(cmd_for(preview=True, preview_seconds=30), "-t") == "30"


@pytest.mark.parametrize("seconds", [10, 14.9, 31, 60])
def test_preview_length_must_be_15_to_30(seconds):
    with pytest.raises(ValueError, match="15-30"):
        cmd_for(preview=True, preview_seconds=seconds)


def test_preview_start_seeks_only_the_audio():
    cmd = cmd_for("loop.mp4", preview=True, preview_start=2832.5)
    ss = cmd.index("-ss")
    assert cmd[ss + 1] == "2832.500"
    assert cmd[ss + 2:ss + 4] == ["-i", "set.wav"]
    assert ss > cmd.index("loop.mp4")
    assert "-ss" not in cmd_for(preview=True, preview_start=0)
    assert "-ss" not in cmd_for(preview=False, preview_start=100)


@pytest.mark.parametrize("text,seconds", [
    ("90", 90), ("1:30", 90), ("01:30", 90), ("1:00:00", 3600), ("1:02:03.5", 3723.5),
    (" 47:12 ", 2832), ("0", 0), (12.5, 12.5),
])
def test_parse_timecode(text, seconds):
    assert nvm.parse_timecode(text) == seconds


@pytest.mark.parametrize("text", ["", "abc", "1:", "1:60", "-5", "1:2:3:4", "1:-1"])
def test_parse_timecode_rejects(text):
    with pytest.raises(ValueError):
        nvm.parse_timecode(text)


@pytest.mark.parametrize("duration,length,requested,expected", [
    (7200, 20, None, 3590),   # middle of a two-hour set
    (7200, 20, 600, 600),     # as requested
    (7200, 20, 7195, 7180),   # pulled back so the preview is full length
    (7200, 20, -3, 0),
    (12, 20, None, 0),        # shorter than the preview
    (12, 20, 5, 0),
])
def test_choose_preview_start(duration, length, requested, expected):
    assert nvm.choose_preview_start(duration, length, requested) == expected


def test_custom_ffmpeg_path():
    assert nvm.build_ffmpeg_command("a.wav", "b.png", "c.mp4", ffmpeg="/x/ffmpeg")[0] == "/x/ffmpeg"


@pytest.mark.parametrize("out", ["set.wav", "cover.png", "./set.wav"])
def test_refuses_to_overwrite_input(out):
    with pytest.raises(ValueError, match="overwrite"):
        nvm.build_ffmpeg_command("set.wav", "cover.png", out)


def test_refuses_absolute_path_matching_relative_input():
    with pytest.raises(ValueError):
        nvm.build_ffmpeg_command("set.wav", "loop.mp4", os.path.abspath("loop.mp4"))


@pytest.mark.parametrize("line,expected", [
    ("out_time_us=1500000\n", 1.5),
    ("out_time_ms=2000000", 2.0),
    ("out_time_us=N/A", None),
    ("frame=12", None),
    ("progress=continue", None),
])
def test_parse_progress(line, expected):
    assert nvm.parse_progress_seconds(line) == expected


def test_format_hms():
    assert nvm.format_hms(5) == "0:05"
    assert nvm.format_hms(125) == "2:05"
    assert nvm.format_hms(7384) == "2:03:04"


def test_suggest_output_avoids_visual():
    assert nvm.suggest_output_path("/m/set.wav") == "/m/set.mp4"
    assert nvm.suggest_output_path("/m/set.wav", "/m/set.mp4") == "/m/set (YouTube).mp4"


def test_main_with_no_args_opens_gui(monkeypatch):
    called = []
    monkeypatch.setattr(nvm, "run_gui", lambda: called.append(True) or 0)
    assert nvm.main([]) == 0
    assert called
    assert nvm.main(["-psn_0_12345"]) == 0  # macOS Finder launch argument
    assert len(called) == 2


def test_cli_requires_paths(capsys):
    with pytest.raises(SystemExit):
        nvm.main(["--audio", "set.wav"])
    assert "--visual" in capsys.readouterr().err


# --- visualizers -----------------------------------------------------------

STYLE_FILTERS = {"bars": "showfreqs", "spectrum": "showcqt", "scope": "avectorscope"}


@pytest.mark.parametrize("style,marker", sorted(STYLE_FILTERS.items()))
def test_visualizer_without_background(style, marker):
    cmd = nvm.build_ffmpeg_command("set.wav", "", "out.mp4", visualizer=style)
    inputs = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-i"]
    assert inputs == ["set.wav"]
    graph = value_after(cmd, "-filter_complex")
    assert "[0:a:0]" in graph and marker in graph
    assert graph.endswith("[vout]")
    assert "out_color_matrix=bt709" in graph
    maps = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-map"]
    assert maps == ["[vout]", "0:a:0"]
    assert value_after(cmd, "-map_metadata") == "0"
    for absent in ("-vf", "-tune", "-loop", "-stream_loop"):
        assert absent not in cmd
    assert value_after(cmd, "-c:a") == "aac" and value_after(cmd, "-ar") == "48000"


@pytest.mark.parametrize("style", sorted(STYLE_FILTERS))
def test_visualizer_over_image_background(style):
    cmd = nvm.build_ffmpeg_command("set.wav", "cover.png", "out.mp4", visualizer=style, fill=True)
    inputs = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-i"]
    assert inputs == ["cover.png", "set.wav"]
    assert value_after(cmd, "-loop") == "1"
    graph = value_after(cmd, "-filter_complex")
    assert "[1:a:0]" in graph and "[0:v:0]" in graph
    assert "crop=1920:1080" in graph  # fill applies to the background
    assert "blend=all_mode=screen:shortest=1" in graph
    maps = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-map"]
    assert maps == ["[vout]", "1:a:0"]
    assert "-tune" not in cmd  # the frame moves, so stillimage tuning doesn't apply


def test_visualizer_over_looping_video():
    cmd = nvm.build_ffmpeg_command("set.wav", "loop.webm", "out.mp4", visualizer="scope")
    assert value_after(cmd, "-stream_loop") == "-1"
    assert "pad=1920:1080" in value_after(cmd, "-filter_complex")  # fit = black bars


@pytest.mark.parametrize("res,size", [("720", "1280:720"), ("1080", "1920:1080"),
                                      ("1440", "2560:1440"), ("2160", "3840:2160")])
@pytest.mark.parametrize("style", sorted(STYLE_FILTERS))
def test_visualizer_output_size(style, res, size):
    graph = value_after(nvm.build_ffmpeg_command("set.wav", "", "o.mp4", res=res, visualizer=style),
                        "-filter_complex")
    w, h = size.split(":")
    assert "{}:{}".format(w, h) in graph or "{}x{}".format(w, h) in graph or "{}:{}:".format(h, h) in graph


def test_bars_draw_at_1080_and_upscale_for_4k():
    graph = value_after(nvm.build_ffmpeg_command("set.wav", "", "o.mp4", res="2160", visualizer="bars"),
                        "-filter_complex")
    assert "s=1920x" in graph and "scale=3840:2160" in graph


def _parse_graph(graph):
    """{output label: (input labels, filter chain)} for a filter_complex string."""
    produced = {}
    for chain in graph.split(";"):
        m = re.match(r"^((?:\[[^\]]+\])*)(.*?)((?:\[[^\]]+\])*)$", chain)
        ins, body, outs = m.groups()
        for label in re.findall(r"\[([^\]]+)\]", outs):
            produced[label] = (re.findall(r"\[([^\]]+)\]", ins), body)
    return produced


@pytest.mark.parametrize("style", sorted(STYLE_FILTERS) + ["milkdrop"])
@pytest.mark.parametrize("visual", ["", "b.png"])
@pytest.mark.parametrize("res", ["720", "1080", "2160"])
def test_blends_happen_in_rgb(style, visual, res):
    # multiply/screen on YUV chroma planes tints the picture, so both inputs
    # of every blend must be RGB (gbrp) frames.
    graph = value_after(nvm.build_ffmpeg_command("a.wav", visual, "o.mp4", res=res, visualizer=style),
                        "-filter_complex")
    produced = _parse_graph(graph)

    def is_rgb(label):
        ins, body = produced[label]
        last = body.split(",")
        while last and last[-1] in ("split", "hflip", "vflip"):
            last.pop()
        if not last:  # a format-preserving filter: check what fed it
            return all(is_rgb(i) for i in ins)
        return last[-1] == "format=gbrp"

    blends = 0
    for chain in graph.split(";"):
        if "blend=" in chain:
            blends += 1
            inputs = re.findall(r"\[([^\]]+)\]", chain.split("blend=")[0])
            assert len(inputs) == 2
            for label in inputs:
                assert is_rgb(label), (label, produced[label])
    assert blends or style == "spectrum" or (style == "milkdrop" and not visual)


def test_unknown_visualizer():
    with pytest.raises(ValueError):
        nvm.build_ffmpeg_command("a.wav", "", "o.mp4", visualizer="winamp")


def test_needs_visual_or_visualizer():
    with pytest.raises(ValueError):
        nvm.build_ffmpeg_command("a.wav", "", "o.mp4")


def test_cli_visualizer_makes_visual_optional(monkeypatch):
    seen = {}

    def fake_make_video(audio, visual, out, res, fill, preview, on_progress, **kw):
        seen.update(audio=audio, visual=visual, out=out, **kw)
        return 100.0

    monkeypatch.setattr(nvm, "make_video", fake_make_video)
    code = nvm.main(["--audio", "set.wav", "--visualizer", "scope", "--out", "x",
                     "--preview", "--preview-length", "30", "--preview-start", "1:00:00"])
    assert code == 0
    assert callable(seen.pop("on_encoder"))
    assert callable(seen.pop("on_status"))
    assert seen == {"audio": "set.wav", "visual": "", "out": "x.mp4", "visualizer": "scope",
                    "preview_seconds": 30, "preview_start": 3600, "presets_dir": None,
                    "preset_seconds": nvm.DEFAULT_PRESET_SECONDS, "shuffle": True, "encoder": "auto",
                    "skip_slow": False, "size_limit": True, "flash_limit": "limit", "favourites_only": False}


@pytest.mark.parametrize("args", [["--preview-length", "45"], ["--preview-start", "soon"],
                                  ["--visualizer", "winamp"], ["--preset-seconds", "2"]])
def test_cli_rejects_bad_preview_and_style(args):
    with pytest.raises(SystemExit):
        nvm.main(["--audio", "a.wav", "--visual", "b.png", "--out", "c.mp4"] + args)

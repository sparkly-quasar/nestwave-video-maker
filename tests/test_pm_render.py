"""pm_render's frame stream, flat presets, and preset scheduling.

projectM's shader translator prints compile errors to stdout. When that was
also the frame stream, the text shifted every later frame by a few bytes,
so ffmpeg read the colour channels out of step: a whole set turned solid
green, then red or blue. These tests use small presets made for them."""

import os
import re
import subprocess

import pytest

import nestwave_video_maker as nvm

FFMPEG = nvm.find_tool("ffmpeg")
PM_RENDER = os.environ.get("TEST_PM_RENDER") or nvm.find_pm_render()
pytestmark = pytest.mark.skipif(not (FFMPEG and PM_RENDER), reason="pm_render not built (milkdrop/build.sh)")

W, H = 160, 90
PRESETS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "milkdrop", "presets")
NIGHT_DRIVE = os.path.join(PRESETS, "Nestwave - Night Drive.milk")


def write_preset(path, warp, comp):
    """A built-in preset with its warp and composite shaders replaced."""
    base = open(os.path.join(PRESETS, "Nestwave - Aurora.milk"), encoding="utf-8").read().splitlines()
    lines = [l for l in base if not l.startswith(("warp_", "comp_"))]
    for prefix, body in (("warp", warp), ("comp", comp)):
        for i, line in enumerate(["shader_body", "{"] + body + ["}"], 1):
            lines.append("{}_{}=`{}".format(prefix, i, line))
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return str(path)


BROKEN_SHADER = (["ret = tex2D(sampler_main, uv).xyz * 0.97;"],
               ["ret = tex2D(sampler_main, uv).xyz;",
                "float2 texc = frac(q2 + ret.xy*0.2);",
                "ret = tex2D(sampler_rand00, texc) * ret.z*3;"])
FLAT = (["ret = tex2D(sampler_main, uv).xyz * 0.9;"], ["ret = float3(0.2, 0.4, 0.8);"])
# Thin bright lines on black: not one flat colour, but >99% black.
NEARLY_BLACK = (["ret = 0;"], ["ret = step(frac(uv.x*40), 0.008);"])


@pytest.fixture(scope="module")
def audio(tmp_path_factory):
    path = str(tmp_path_factory.mktemp("iso") / "beat.wav")
    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i",
                    "aevalsrc='0.6*sin(2*PI*55*t)*exp(-8*mod(t,0.5))+0.2*sin(2*PI*440*t)':s=44100:d=12",
                    "-ac", "2", path], check=True)
    return path


def render(audio, presets, tmp_path, duration, switch=30.0, blend=1.0, start=0.0, want_stderr=False):
    playlist = tmp_path / "playlist.txt"
    playlist.write_text("\n".join(presets) + "\n", encoding="utf-8")
    result = subprocess.run(
        [PM_RENDER, "--ffmpeg", FFMPEG, "--audio", audio, "--start", str(start), "--duration", str(duration),
         "--size", "{}x{}".format(W, H), "--fps", "30", "--switch", str(switch), "--blend", str(blend),
         "--mesh", "32x24", "--playlist", str(playlist)],
        capture_output=True, timeout=120)
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    n = W * H * 4
    data = result.stdout
    assert len(data) % n == 0
    frames = [data[i:i + n] for i in range(0, len(data), n)]
    stderr = result.stderr.decode(errors="replace")
    switches = [(float(m.group(1)), os.path.basename(m.group(2)))
                for m in re.finditer(r"^pm_render: ([\d.]+)s preset (.+)$", stderr, re.M)]
    return (frames, switches, stderr) if want_stderr else (frames, switches)


def channel(frame, ch):
    return frame[ch::4][::37]  # a spread of pixels


def is_flat(frame):
    for ch in range(3):
        v = channel(frame, ch)
        m = sum(v) / len(v)
        if (sum((x - m) ** 2 for x in v) / len(v)) ** 0.5 >= 4:
            return False
    return True


def test_shader_errors_stay_out_of_the_frames(audio, tmp_path):
    # MilkDrop's "random texture from disk" sampler doesn't translate when no
    # textures are installed, so this preset's composite shader fails.
    broken = write_preset(tmp_path / "broken-shader.milk", *BROKEN_SHADER)
    frames, switches, stderr = render(audio, [broken, NIGHT_DRIVE], tmp_path, duration=9, switch=4, blend=1,
                                      want_stderr=True)
    assert "Undeclared identifier 'sampler_rand00'" in stderr  # reported, but on stderr
    assert len(frames) == 270  # render() also checks there are no stray bytes
    assert [name for _, name in switches] == ["broken-shader.milk", "Nestwave - Night Drive.milk",
                                              "broken-shader.milk"]
    # No colour channel pinned at full across the picture (what a shifted
    # stream looks like: the alpha byte lands in red, green or blue).
    for f in frames[15:]:
        assert all(min(channel(f, ch)) < 250 for ch in range(3))
    # RGBA rows straight from OpenGL: every alpha byte is 255.
    assert all(set(f[3::4]) == {255} for f in frames)


def test_a_flat_preset_is_replaced(audio, tmp_path):
    flat = write_preset(tmp_path / "flat.milk", *FLAT)
    frames, switches = render(audio, [flat, NIGHT_DRIVE], tmp_path, duration=8)
    assert len(frames) == 240
    assert switches[0] == (0.0, "flat.milk")
    t, name = switches[1]
    assert name == "Nestwave - Night Drive.milk" and 3.0 <= t <= 3.2  # after 3 s of one flat colour
    assert all(is_flat(f) for f in frames[:85])
    assert not any(is_flat(f) for f in frames[-30:])


def test_a_nearly_black_preset_is_replaced(audio, tmp_path):
    dark = write_preset(tmp_path / "dark.milk", *NEARLY_BLACK)
    frames, switches = render(audio, [dark, NIGHT_DRIVE], tmp_path, duration=8)
    assert max(max(f[0::4]) for f in frames[10:85]) == 255  # the lines are there...
    assert not any(is_flat(f) for f in frames[10:85])  # ...so it isn't one flat colour
    t, name = switches[1]
    assert name == "Nestwave - Night Drive.milk" and 3.0 <= t <= 3.2


def test_a_flat_preset_with_nothing_to_replace_it(audio, tmp_path):
    flat = write_preset(tmp_path / "flat.milk", *FLAT)
    frames, switches = render(audio, [flat], tmp_path, duration=5)
    assert len(frames) == 150 and switches == [(0.0, "flat.milk")]


def test_presets_change_on_the_sets_clock(audio, tmp_path):
    presets = [os.path.join(PRESETS, n) for n in sorted(os.listdir(PRESETS))]
    frames, switches = render(audio, presets, tmp_path, duration=4, switch=5, blend=1, start=3)
    assert len(frames) == 120
    # slot = floor(set time / 5): 3 s is slot 0, 5 s starts slot 1
    assert switches == [(3.0, os.path.basename(presets[0])), (5.0, os.path.basename(presets[1]))]


def test_a_preset_that_wont_load_is_skipped(audio, tmp_path):
    broken = tmp_path / "broken.milk"
    broken.write_text("this is not a preset\n", encoding="utf-8")
    missing = str(tmp_path / "missing.milk")
    frames, switches = render(audio, [missing, NIGHT_DRIVE], tmp_path, duration=2)
    assert len(frames) == 60 and switches == [(0.0, "Nestwave - Night Drive.milk")]


def test_cross_fades_follow_the_video_clock(audio, tmp_path):
    # projectM times cross-fades by the wall clock; the patch makes them follow
    # the frame time, so at a fast render the new preset still shows on time.
    flat = write_preset(tmp_path / "flat.milk", *FLAT)
    frames, switches = render(audio, [NIGHT_DRIVE, flat], tmp_path, duration=6, switch=3, blend=1)
    assert switches == [(0.0, "Nestwave - Night Drive.milk"), (3.0, "flat.milk")]
    assert not any(is_flat(f) for f in frames[60:90])  # Night Drive, up to the switch
    assert all(is_flat(f) for f in frames[125:])  # faded over by 4 s (and held: one turn each)


def test_the_preset_after_a_flat_one_is_not_blamed(audio, tmp_path):
    # Its cross-fade in still shows the flat picture; that mustn't count against it.
    flat = write_preset(tmp_path / "flat.milk", *FLAT)
    aurora = os.path.join(PRESETS, "Nestwave - Aurora.milk")
    frames, switches = render(audio, [flat, NIGHT_DRIVE, aurora], tmp_path, duration=10, blend=2.5)
    assert [name for _, name in switches] == ["flat.milk", "Nestwave - Night Drive.milk"]


# A hard strobe: the whole picture between black and white 4 times a second.
STROBE = (["ret = 0;"], ["ret = step(0.5, frac(time * 4));"])


def _flash_check():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "flash_check", os.path.join(os.path.dirname(__file__), os.pardir, "scripts", "flash_check.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _limited(audio, presets, tmp_path, duration, rate):
    playlist = tmp_path / "playlist.txt"
    playlist.write_text("\n".join(presets) + "\n", encoding="utf-8")
    cmd = [PM_RENDER, "--audio", audio, "--duration", str(duration), "--size", "{}x{}".format(W, H),
           "--fps", "30", "--switch", "30", "--blend", "1", "--mesh", "32x24", "--playlist", str(playlist)]
    if rate:
        cmd += ["--flash-rate", str(rate)]
    result = subprocess.run(cmd, capture_output=True, timeout=120)
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    n = W * H * 4
    return [result.stdout[i:i + n] for i in range(0, len(result.stdout), n)]


def _grid(frame, fc):
    """An RGBA frame (bottom-up) averaged down to flash_check's grid."""
    out = bytearray()
    cw, ch = W // fc.GRID_W, H // fc.GRID_H
    for gy in range(fc.GRID_H):
        for gx in range(fc.GRID_W):
            for c in range(3):
                total = 0
                for y in range(gy * ch, gy * ch + ch, 2):
                    row = y * W * 4
                    for x in range(gx * cw, gx * cw + cw, 2):
                        total += frame[row + x * 4 + c]
                out.append(total // (((ch + 1) // 2) * ((cw + 1) // 2)))
    return bytes(out)


def test_the_flash_limit_tames_a_strobe(audio, tmp_path):
    fc = _flash_check()
    strobe = write_preset(tmp_path / "strobe.milk", *STROBE)
    wild = fc.analyze_frames((_grid(f, fc) for f in _limited(audio, [strobe], tmp_path, 4, 0)), 30)
    assert wild["max_flashes"] >= 4 and wild["failing"]
    calm = fc.analyze_frames((_grid(f, fc) for f in _limited(audio, [strobe], tmp_path, 4, 0.6)), 30)
    assert calm["max_flashes"] <= 3 and not calm["failing"] and not calm["red_failing"]


def test_the_flash_limit_leaves_a_steady_picture_alone(audio, tmp_path):
    flat = write_preset(tmp_path / "flat.milk", *FLAT)
    plain = _limited(audio, [flat], tmp_path, 2, 0)
    limited = _limited(audio, [flat], tmp_path, 2, 0.6)
    assert len(plain) == len(limited) == 60
    for a, b in zip(plain[30:], limited[30:]):  # once it's settled
        assert max(abs(x - y) for x, y in zip(a[::97], b[::97])) <= 2

"""The optional "Skip slow presets" check."""

import os
import stat
import subprocess
import textwrap
import threading

import pytest

import nestwave_video_maker as nvm

SIZE = (1280, 720)


@pytest.fixture(autouse=True)
def own_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(nvm, "settings_path", lambda: str(tmp_path / "cfg" / "settings.json"))


def presets(tmp_path, names):
    folder = tmp_path / "presets"
    folder.mkdir(exist_ok=True)
    paths = []
    for name in names:
        path = folder / (name + ".milk")
        path.write_text("[preset00]\n")
        paths.append(str(path))
    return paths


@pytest.fixture
def fake_pm_render(tmp_path):
    """Reports 10 ms for most presets, 80 ms for "slow*", fail for "bad*".
    Logs every preset it was asked to time."""
    log = tmp_path / "timed.log"
    script = tmp_path / "pm_render"
    script.write_text(textwrap.dedent("""\
        #!/bin/sh
        while [ $# -gt 0 ]; do
          case $1 in --playlist) list=$2; shift;; esac
          shift
        done
        while IFS= read -r p; do
          echo "$p" >> {log}
          case $(basename "$p") in
            slow*) echo "80.00\t$p";;
            bad*) echo "fail\t$p";;
            *) echo "10.00\t$p";;
          esac
        done < "$list"
        """).format(log=log))
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return str(script), log


def timed(log):
    return log.read_text().splitlines() if log.exists() else []


def test_slots_needed():
    assert nvm.slots_needed(0, 30, 30) == 2  # 0-30 s touches slot 0 and the start of slot 1
    assert nvm.slots_needed(0, 29.9, 30) == 1
    assert nvm.slots_needed(2700, 20, 30) == 91
    assert nvm.slots_needed(0, 6061.7, 30) == 203


def test_benchmark_command():
    cmd = nvm.build_benchmark_command("pm", "list.txt", SIZE, textures="/t")
    assert cmd[:2] == ["pm", "--benchmark"]
    for flag, value in (("--size", "1280x720"), ("--fps", "30"), ("--mesh", "64x48"),
                        ("--max-ms", "33.333"), ("--playlist", "list.txt"), ("--textures", "/t")):
        assert cmd[cmd.index(flag) + 1] == value


def test_pick_fast_presets_is_pure_and_ordered(tmp_path):
    order = presets(tmp_path, ["a", "slow1", "b", "bad1", "c", "d"])
    speeds = {nvm.preset_speed_key(p, SIZE): ms for p, ms in zip(order, [10, 80, 12, "fail", 30, 5])}
    kept, unknown = nvm.pick_fast_presets(order, 3, speeds, SIZE)
    assert [os.path.basename(p) for p in kept] == ["a.milk", "b.milk", "c.milk"] and unknown == []
    kept, unknown = nvm.pick_fast_presets(order, 10, speeds, SIZE)
    assert len(kept) == 4 and unknown == []  # every preset known: fewer than needed is fine


def test_pick_fast_presets_asks_for_what_it_needs(tmp_path):
    order = presets(tmp_path, ["p{:02d}".format(i) for i in range(40)])
    speeds = {nvm.preset_speed_key(order[0], SIZE): 10}
    kept, unknown = nvm.pick_fast_presets(order, 4, speeds, SIZE)
    assert kept == [order[0]]
    assert unknown[0] == order[1] and 8 <= len(unknown) < 40


def test_speed_key_changes_with_size_and_file(tmp_path):
    path = presets(tmp_path, ["a"])[0]
    key = nvm.preset_speed_key(path, SIZE)
    assert key != nvm.preset_speed_key(path, (1920, 1080))
    with open(path, "a") as f:
        f.write("per_frame_1=zoom=1.01;\n")
    assert key != nvm.preset_speed_key(path, SIZE)


def test_skip_slow_presets_with_fake_renderer(tmp_path, fake_pm_render):
    pm, log = fake_pm_render
    order = presets(tmp_path, ["a", "slow1", "b", "bad1", "slow2", "c", "d", "e"])
    status = []
    kept = nvm.skip_slow_presets(pm, order, 3, SIZE, on_status=status.append)
    assert [os.path.basename(p) for p in kept] == ["a.milk", "b.milk", "c.milk"]
    assert status and "3 of 3" in status[-1]
    # cached: a preview asking for fewer gets the same first presets without timing again
    before = len(timed(log))
    assert nvm.skip_slow_presets(pm, order, 2, SIZE) == kept[:2]
    assert len(timed(log)) == before
    assert os.path.exists(nvm.preset_speed_cache_path())


def test_skip_slow_presets_all_slow(tmp_path, fake_pm_render):
    pm, _ = fake_pm_render
    order = presets(tmp_path, ["slow1", "slow2", "bad1"])
    with pytest.raises(nvm.VideoMakerError, match="Skip slow presets"):
        nvm.skip_slow_presets(pm, order, 5, SIZE)


def test_unreported_presets_count_as_failed(tmp_path):
    order = presets(tmp_path, ["a", "b"])
    crash = tmp_path / "crash"
    crash.write_text("#!/bin/sh\nexit 6\n")
    crash.chmod(0o755)
    with pytest.raises(nvm.VideoMakerError):
        nvm.skip_slow_presets(str(crash), order, 1, SIZE)
    assert set(nvm.load_preset_speeds().values()) == {"fail"}


def test_cancel_while_checking(tmp_path, fake_pm_render):
    pm, _ = fake_pm_render
    order = presets(tmp_path, ["p{:02d}".format(i) for i in range(30)])
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(nvm.Cancelled):
        nvm.skip_slow_presets(pm, order, 20, SIZE, cancel_event=cancel)


def test_make_video_passes_the_fast_playlist(tmp_path, fake_pm_render, monkeypatch):
    pm, _ = fake_pm_render
    folder_presets = presets(tmp_path, ["a", "slow1", "b", "bad1", "c"])
    audio = str(tmp_path / "a.wav")
    subprocess.run([nvm.find_tool("ffmpeg"), "-v", "error", "-y", "-f", "lavfi", "-i", "sine=d=40",
                    audio], check=True)
    seen = {}

    def fake_run(cmd, total, on_progress=None, cancel_event=None, producer=None, cleanup_paths=(),
                 preset_switches=None):
        playlist = producer[producer.index("--playlist") + 1]
        seen["playlist"] = open(playlist).read().split()
        raise nvm.VideoMakerError("stop here")

    monkeypatch.setattr(nvm, "require_pm_render", lambda: pm)
    monkeypatch.setattr(nvm, "find_pm_render", lambda: pm)
    monkeypatch.setattr(nvm, "run_ffmpeg", fake_run)
    out = str(tmp_path / "o.mp4")
    with pytest.raises(nvm.VideoMakerError, match="stop here"):
        nvm.make_video(audio, "", out, "720", visualizer="milkdrop", presets_dir=str(tmp_path / "presets"),
                       preset_seconds=15, shuffle=False, skip_slow=True)
    names = [os.path.basename(p) for p in seen["playlist"]]
    assert names == ["a.milk", "b.milk", "c.milk"]  # 40 s at 15 s a preset: 3 slots
    assert not os.path.exists(out + ".part")


def test_cli_flag(monkeypatch):
    seen = {}
    monkeypatch.setattr(nvm, "make_video", lambda *a, **kw: seen.update(kw) or 1.0)
    assert nvm.main(["--audio", "a.wav", "--visualizer", "milkdrop", "--out", "o.mp4",
                     "--skip-slow-presets"]) == 0
    assert seen["skip_slow"] is True


# --- the real renderer (uses the graphics chip) ------------------------------

PM_RENDER = nvm.find_pm_render()
BUILT_IN = nvm.bundled_presets_dir()


@pytest.mark.skipif(not PM_RENDER, reason="pm_render not built")
def test_real_benchmark_times_every_preset(tmp_path):
    order = nvm.find_presets(BUILT_IN)[0]
    broken = tmp_path / "broken.milk"
    broken.write_text("this is not a preset")
    playlist = tmp_path / "list.txt"
    playlist.write_text("\n".join(order + [str(broken)]) + "\n")
    out = subprocess.run(nvm.build_benchmark_command(PM_RENDER, str(playlist), SIZE),
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    rows = [line.split("\t") for line in out.stdout.splitlines()]
    assert [r[1] for r in rows] == order + [str(broken)]
    for value, _ in rows[:-1]:
        assert 0 < float(value) < 1000
    assert rows[-1][0] in ("fail",) or float(rows[-1][0]) > 0  # projectM may accept junk as empty


@pytest.mark.skipif(not PM_RENDER, reason="pm_render not built")
def test_real_slow_preset_is_skipped(tmp_path):
    # a 1 ms budget: nothing is that fast, so even the built-ins count as slow
    order = nvm.find_presets(BUILT_IN)[0]
    with pytest.raises(nvm.VideoMakerError, match="fast enough"):
        nvm.skip_slow_presets(PM_RENDER, order, 2, SIZE, min_fps=1000)
    kept = nvm.skip_slow_presets(PM_RENDER, order, 2, SIZE)
    assert kept == order[:2]  # the built-in presets are light

"""Live mode: pm_live's session log, preset keys and checks (run offscreen on
a simulated clock with a test signal), and the app's side of a session."""

import os
import re
import stat
import subprocess

import pytest

import nestwave_video_maker as nvm
from test_pm_render import FLAT, NIGHT_DRIVE, PRESETS, write_preset

PM_LIVE = os.environ.get("TEST_PM_LIVE") or nvm.find_pm_live()
needs_pm_live = pytest.mark.skipif(not PM_LIVE, reason="pm_live not built (milkdrop/build.sh)")
AURORA = os.path.join(PRESETS, "Nestwave - Aurora.milk")
BASS_BLOOM = os.path.join(PRESETS, "Nestwave - Bass Bloom.milk")


def simulate(tmp_path, presets, seconds, switch=6, keys=None, audio=None, blend=2.5, extra=()):
    playlist = tmp_path / "playlist.txt"
    playlist.write_text("\n".join(presets) + "\n", encoding="utf-8")
    log = tmp_path / "session.txt"
    cmd = [PM_LIVE, "--simulate", str(seconds), "--size", "160x90", "--fps", "30", "--mesh", "32x24",
           "--switch", str(switch), "--blend", str(blend), "--playlist", str(playlist),
           "--presets-dir", PRESETS, "--log", str(log)]
    if keys:
        cmd += ["--keys", keys]
    if audio:
        cmd += ["--audio", audio]
    cmd += list(extra)
    result = subprocess.run(cmd, capture_output=True, timeout=120)
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    text = log.read_text(encoding="utf-8")
    rows = [(m.group(1), m.group(2), (m.group(3) or "").strip())
            for m in re.finditer(r"^\d\d:\d\d:\d\d  +(\d+:\d\d:\d\d)  (.+?)(  \(.+\))?$", text, re.M)]
    return text, rows


@needs_pm_live
def test_the_log_lists_each_preset_with_its_time(tmp_path):
    text, rows = simulate(tmp_path, [AURORA, BASS_BLOOM, NIGHT_DRIVE], 13, switch=6)
    assert text.startswith("Nestwave live session, ")
    assert "Audio: Test signal\n" in text and "Presets folder: {}\n".format(PRESETS) in text
    assert rows == [("0:00:00", "Nestwave - Aurora.milk", ""), ("0:00:06", "Nestwave - Bass Bloom.milk", ""),
                    ("0:00:12", "Nestwave - Night Drive.milk", "")]
    assert re.search(r"\nEnded at \d\d:\d\d:\d\d after 0:00:13\. Presets shown: 3\.\n$", text)


@needs_pm_live
def test_keys_skip_go_back_lock_and_favourite(tmp_path):
    favs = tmp_path / "favourites.txt"
    favs.write_text(NIGHT_DRIVE + "\n", encoding="utf-8")
    text, rows = simulate(tmp_path, [AURORA, BASS_BLOOM, NIGHT_DRIVE], 20, switch=6,
                          keys="1=n,2=n,3=p,4=m,5=l,15=l", extra=["--favorites", str(favs)])
    assert rows == [
        ("0:00:00", "Nestwave - Aurora.milk", ""),
        ("0:00:01", "Nestwave - Bass Bloom.milk", "(next)"),
        ("0:00:02", "Nestwave - Night Drive.milk", "(next)"),
        ("0:00:03", "Nestwave - Bass Bloom.milk", "(back)"),
        ("0:00:04", "* Added to favourites  Nestwave - Bass Bloom.milk", ""),
        ("0:00:05", "Locked on this preset", ""),  # so no switch at 9 s
        ("0:00:15", "Unlocked", ""),
    ]
    assert text.endswith("Presets shown: 4.\n\nAdded to favourites:\n  Nestwave - Bass Bloom.milk\n")
    # saved straight away, after the ones already there
    assert nvm.load_favourites(str(favs)) == [NIGHT_DRIVE, BASS_BLOOM]


@needs_pm_live
def test_m_again_takes_a_favourite_off(tmp_path):
    favs = tmp_path / "favourites.txt"
    favs.write_text(AURORA + "\n" + NIGHT_DRIVE + "\n", encoding="utf-8")
    text, rows = simulate(tmp_path, [AURORA, BASS_BLOOM], 4, switch=30, keys="1=m,2=m,3=m",
                          extra=["--favorites", str(favs)])
    assert [r[1] for r in rows[1:]] == ["Removed from favourites  Nestwave - Aurora.milk",
                                        "* Added to favourites  Nestwave - Aurora.milk",
                                        "Removed from favourites  Nestwave - Aurora.milk"]
    assert "Added to favourites:" not in text  # it didn't stay added
    assert nvm.load_favourites(str(favs)) == [NIGHT_DRIVE]


@needs_pm_live
def test_live_runs_with_the_flash_limit(tmp_path):
    text, rows = simulate(tmp_path, [AURORA, BASS_BLOOM], 7, switch=4, extra=["--flash-rate", "0.6"])
    assert [r[1] for r in rows] == ["Nestwave - Aurora.milk", "Nestwave - Bass Bloom.milk"]


@needs_pm_live
def test_a_flat_preset_is_skipped_once_its_cross_fade_is_over(tmp_path):
    flat = write_preset(tmp_path / "flat.milk", *FLAT)
    _, rows = simulate(tmp_path, [AURORA, flat, NIGHT_DRIVE], 17, switch=10)
    assert [(t, os.path.basename(n), note) for t, n, note in rows] == [
        ("0:00:00", "Nestwave - Aurora.milk", ""),
        ("0:00:10", "flat.milk", ""),
        # 2.5 s of cross-fade, then 3 s of one flat colour
        ("0:00:15", "Nestwave - Night Drive.milk", "(skipped ahead: stuck on one colour)"),
    ]


@needs_pm_live
def test_the_preset_after_a_flat_one_is_not_blamed(tmp_path):
    flat = write_preset(tmp_path / "flat.milk", *FLAT)
    _, rows = simulate(tmp_path, [flat, NIGHT_DRIVE, AURORA], 9, switch=30)
    assert [(os.path.basename(n), note) for _, n, note in rows] == [
        ("flat.milk", ""), ("Nestwave - Night Drive.milk", "(skipped ahead: stuck on one colour)")]


@needs_pm_live
def test_a_quiet_patch_skips_nothing(tmp_path):
    # Everything goes dark without sound; that's no reason to skip a preset.
    flat = write_preset(tmp_path / "flat.milk", *FLAT)
    text, rows = simulate(tmp_path, [flat, NIGHT_DRIVE], 8, switch=30, audio="silent")
    assert "Audio: None\n" in text and [os.path.basename(n) for _, n, _ in rows] == ["flat.milk"]


@needs_pm_live
def test_list_inputs_prints_uid_and_name():
    out = subprocess.run([PM_LIVE, "--list-inputs"], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0
    for line in out.stdout.splitlines():
        assert len(line.split("\t")) == 2


# The app's side ---------------------------------------------------------------


def test_parse_live_inputs():
    text = "BuiltInMicrophoneDevice\tMacBook Air Microphone\nAppleUSB:1\t\n\nno tab here\n"
    assert nvm.parse_live_inputs(text) == [("BuiltInMicrophoneDevice", "MacBook Air Microphone"),
                                            ("AppleUSB:1", "AppleUSB:1")]


def test_live_log_path_is_dated_and_never_reused(tmp_path):
    when = 1797544800  # a fixed moment
    first = nvm.live_log_path(str(tmp_path), when)
    assert re.fullmatch(r"Live \d{4}-\d\d-\d\d \d\d\.\d\d\.txt", os.path.basename(first))
    open(first, "w").close()
    second = nvm.live_log_path(str(tmp_path), when)
    assert second == first[:-4] + " (2).txt"


def test_build_live_command():
    cmd = nvm.build_live_command("/x/pm_live", "/t/pl.txt", "/logs/Live.txt", 30, "system", "Computer audio",
                                 "/presets", skip_slow=True)
    assert cmd == ["/x/pm_live", "--playlist", "/t/pl.txt", "--log", "/logs/Live.txt", "--switch", "30",
                   "--blend", "2.5", "--mesh", "{}x{}".format(*nvm.MILKDROP_MESH), "--audio", "system",
                   "--quality", "standard", "--audio-name", "Computer audio", "--presets-dir", "/presets", "--textures", "/presets",
                   "--skip-slow"]
    bare = nvm.build_live_command("/x/pm_live", "/t/pl.txt", "/l.txt")
    assert "--skip-slow" not in bare and "--presets-dir" not in bare and bare[-2:] == ["--quality", "standard"]


def test_preset_lines_from_both_tools_parse():
    assert nvm.parse_preset_switch("pm_live: 12.50s preset /p/a b.milk\n") == (12.5, "/p/a b.milk")
    assert nvm.parse_preset_switch("pm_render: 3.00s preset /p/x.milk") == (3.0, "/p/x.milk")
    assert nvm.parse_preset_switch("pm_live: skipped preset /p/x.milk: oops") is None


def fake_pm_live(tmp_path, body):
    path = tmp_path / "pm_live"
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


def test_a_session_reports_presets_and_cleans_up(tmp_path):
    # Stands in for pm_live: shows the first preset in the playlist, then ends.
    fake = fake_pm_live(tmp_path, 'pl="$2"; read first < "$pl"\n'
                                  'echo "pm_live: 0.00s preset $first" >&2\n'
                                  'echo "pm_live: skipped preset x: y" >&2\n')
    seen = []
    session = nvm.LiveSession(PRESETS, 30, shuffle=False, log_dir=str(tmp_path / "logs"),
                              on_preset=seen.append, pm_live=fake)
    assert session.wait() == 0
    assert seen == ["Nestwave - Aurora.milk"] and session.shown == 1
    assert session.error(0) is None
    assert not os.path.exists(session.playlist)  # the temporary playlist is gone
    assert os.path.dirname(session.log) == str(tmp_path / "logs")


def test_a_session_that_fails_says_why(tmp_path):
    fake = fake_pm_live(tmp_path, 'echo "pm_live: couldn\'t tap the computer\'s audio" >&2\nexit 5\n')
    session = nvm.LiveSession(PRESETS, 30, log_dir=str(tmp_path), pm_live=fake)
    code = session.wait()
    assert code == 5
    assert session.error(code) == "Couldn't record the audio.\n\nCouldn't tap the computer's audio."


def test_stop_ends_a_session(tmp_path):
    fake = fake_pm_live(tmp_path, "exec sleep 30\n")
    session = nvm.LiveSession(PRESETS, 30, log_dir=str(tmp_path), pm_live=fake)
    assert session.running()
    session.stop(timeout=5)
    code = session.wait()
    assert not session.running() and session.error(code) is None


def test_no_pm_live_is_a_clear_error(tmp_path, monkeypatch):
    monkeypatch.setattr(nvm, "find_pm_live", lambda: None)
    with pytest.raises(nvm.VideoMakerError, match="Live mode isn't available"):
        nvm.LiveSession(PRESETS, 30, log_dir=str(tmp_path))


def test_live_command_passes_favourites_and_flash_rate():
    cmd = nvm.build_live_command("pm_live", "list.txt", "log.txt", favourites="/f/favourites.txt", flash=0.6)
    assert cmd[cmd.index("--favorites") + 1] == "/f/favourites.txt"
    assert cmd[cmd.index("--flash-rate") + 1] == "0.6"
    assert "--flash-rate" not in nvm.build_live_command("pm_live", "list.txt", "log.txt", flash=0)


def test_favourites_round_trip(tmp_path):
    path = str(tmp_path / "sub" / "favourites.txt")
    assert nvm.load_favourites(path) == []
    nvm.save_favourites(["/a.milk", "/b.milk"], path)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("/a.milk\n\n/c.milk\r\n")  # repeats and blank lines are dropped
    assert nvm.load_favourites(path) == ["/a.milk", "/b.milk", "/c.milk"]


def test_favourites_only_keeps_the_ones_still_there(tmp_path):
    path = str(tmp_path / "favourites.txt")
    nvm.save_favourites([AURORA, str(tmp_path / "gone.milk")], path)
    assert nvm.favourite_presets(path) == [AURORA]
    nvm.save_favourites([], path)
    with pytest.raises(nvm.VideoMakerError, match="no favourite presets"):
        nvm.favourite_presets(path)


def test_session_with_favourites_only(tmp_path, monkeypatch):
    favs = str(tmp_path / "favourites.txt")
    nvm.save_favourites([BASS_BLOOM], favs)
    seen = {}

    class FakePopen:
        def __init__(self, cmd, **kw):
            seen["cmd"] = cmd
            seen["playlist"] = open(cmd[cmd.index("--playlist") + 1], encoding="utf-8").read()
            self.stderr = iter(())
            self.pid = 1

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(nvm.subprocess, "Popen", FakePopen)
    session = nvm.LiveSession(None, 30, True, False, log_dir=str(tmp_path), pm_live="pm_live",
                              favourites_only=True, favourites=favs, flash_limit="more")
    session.wait()
    assert seen["playlist"] == BASS_BLOOM + "\n"
    assert seen["cmd"][seen["cmd"].index("--favorites") + 1] == favs
    assert seen["cmd"][seen["cmd"].index("--flash-rate") + 1] == "0.3"


@pytest.mark.parametrize("limit,rate", [(None, 0.6), ("limit", 0.6), ("more", 0.3), ("off", 0.0)])
def test_flash_rates(limit, rate):
    assert nvm.flash_rate(limit) == rate


def test_flash_rate_rejects_unknown():
    with pytest.raises(ValueError):
        nvm.flash_rate("lots")


@pytest.mark.parametrize("given,passed", [(None, "standard"), ("airplay", "airplay"), ("full", "full")])
def test_live_command_passes_the_quality(given, passed):
    cmd = nvm.build_live_command("pm_live", "list.txt", "log.txt", quality=given)
    assert cmd[cmd.index("--quality") + 1] == passed


def test_unknown_live_quality_is_refused():
    with pytest.raises(ValueError, match="standard, airplay, full"):
        nvm.live_quality("4k")
    assert set(nvm.LIVE_QUALITY_LABELS.values()) == set(nvm.LIVE_QUALITIES)


@needs_pm_live
def test_pm_live_knows_the_same_qualities(tmp_path):
    for quality in nvm.LIVE_QUALITIES:
        _, rows = simulate(tmp_path, [AURORA], 1, extra=["--quality", quality])
        assert [r[1] for r in rows] == ["Nestwave - Aurora.milk"]
    bad = subprocess.run([PM_LIVE, "--simulate", "1", "--quality", "4k", AURORA], capture_output=True, timeout=30)
    assert bad.returncode == 1 and b"standard, airplay or full" in bad.stderr


@needs_pm_live
def test_a_stuck_preset_is_caught_on_a_4k_screen(tmp_path):
    """Big frames are checked from a smaller copy."""
    flat = write_preset(tmp_path / "flat.milk", *FLAT)
    _, rows = simulate(tmp_path, [flat, AURORA], 5, switch=30, blend=0, extra=["--size", "3840x2160", "--fps", "8"])
    assert rows[1][1:] == ("Nestwave - Aurora.milk", "(skipped ahead: stuck on one colour)")

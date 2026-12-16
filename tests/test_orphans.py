"""A render must never outlive the app, and two renders must never share a file."""

import os
import signal
import subprocess
import sys
import textwrap
import time

import pytest

import nestwave_video_maker as nvm

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FFMPEG = nvm.find_tool("ffmpeg")
PM_RENDER = nvm.find_pm_render()
posix_only = pytest.mark.skipif(os.name != "posix" or not FFMPEG, reason="POSIX with ffmpeg only")


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # a zombie still answers kill(0); ask ps whether it's really running
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout
    return bool(state.strip()) and not state.strip().startswith("Z")


def descendants(pid):
    lister = subprocess.Popen(["ps", "-axo", "pid=,ppid="], stdout=subprocess.PIPE, text=True)
    out = lister.communicate()[0]
    children = {}
    for line in out.splitlines():
        p, pp = (int(x) for x in line.split())
        if p != lister.pid:  # not ps itself
            children.setdefault(pp, []).append(p)
    found, todo = [], [pid]
    while todo:
        for c in children.get(todo.pop(), []):
            found.append(c)
            todo.append(c)
    return found


def wait_until(check, timeout):
    end = time.time() + timeout
    while time.time() < end:
        if check():
            return True
        time.sleep(0.1)
    return check()


@pytest.fixture(scope="module")
def long_audio(tmp_path_factory):
    path = str(tmp_path_factory.mktemp("orph") / "long.flac")
    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=220:d=900",
                    "-ac", "2", path], check=True)
    return path


def start_render(tmp_path, audio, out, visualizer):
    script = textwrap.dedent("""
        import sys
        sys.path.insert(0, {root!r})
        import nestwave_video_maker as nvm
        nvm.make_video({audio!r}, "", {out!r}, "720", visualizer={viz!r})
    """).format(root=ROOT, audio=audio, out=out, viz=visualizer)
    proc = subprocess.Popen([sys.executable, "-c", script], stderr=subprocess.DEVNULL)
    part = out + ".part"
    assert wait_until(lambda: os.path.exists(part) and os.path.getsize(part) > 0, 30), "render never started"
    return proc, part


@posix_only
@pytest.mark.parametrize("sig", [signal.SIGKILL, signal.SIGTERM])
@pytest.mark.parametrize("visualizer", ["bars", "milkdrop"])
def test_render_stops_when_the_app_dies(tmp_path, long_audio, sig, visualizer):
    if visualizer == "milkdrop" and not PM_RENDER:
        pytest.skip("pm_render not built")
    out = str(tmp_path / "out.mp4")
    app, part = start_render(tmp_path, long_audio, out, visualizer)
    kids = descendants(app.pid)
    workers = [p for p in kids if "watchdog" not in subprocess.run(
        ["ps", "-o", "command=", "-p", str(p)], capture_output=True, text=True).stdout]
    # ffmpeg, plus pm_render and its audio decoder for Milkdrop
    assert len(workers) >= (3 if visualizer == "milkdrop" else 1)
    app.send_signal(sig)
    app.wait()
    assert wait_until(lambda: not any(alive(p) for p in kids), 10), \
        "left running: {}".format([p for p in kids if alive(p)])
    assert not os.path.exists(part)
    assert not os.path.exists(out)


@posix_only
def test_finished_render_leaves_nothing_running(tmp_path):
    audio = str(tmp_path / "a.wav")
    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "sine=d=2", audio], check=True)
    out = str(tmp_path / "done.mp4")
    before = set(descendants(os.getpid()))
    nvm.make_video(audio, "", out, "720", visualizer="bars")
    assert os.path.getsize(out) > 0
    assert set(descendants(os.getpid())) <= before  # no watchdog or ffmpeg left behind


@posix_only
def test_error_in_progress_callback_stops_ffmpeg(tmp_path, long_audio):
    out = str(tmp_path / "boom.mp4")
    before = set(descendants(os.getpid()))

    def progress(fraction, seconds):
        if seconds > 1:
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        nvm.make_video(long_audio, "", out, "720", visualizer="bars", on_progress=progress)
    assert wait_until(lambda: set(descendants(os.getpid())) <= before, 5)
    assert not os.path.exists(out + ".part")


@posix_only
def test_second_render_of_the_same_file_is_refused(tmp_path):
    audio = str(tmp_path / "a.wav")
    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "sine=d=2", audio], check=True)
    out = str(tmp_path / "same.mp4")
    held = nvm.lock_partial_file(out + ".part", out)  # another render is writing it
    try:
        with pytest.raises(nvm.VideoMakerError, match="Another render is already making same.mp4"):
            nvm.make_video(audio, "", out, "720", visualizer="bars")
        assert os.path.exists(out + ".part")  # the other render's file is left alone
    finally:
        held.close()
    nvm.make_video(audio, "", out, "720", visualizer="bars")  # free again
    assert os.path.getsize(out) > 0 and not os.path.exists(out + ".part")


@posix_only
def test_stale_partial_file_from_a_crash_is_reused(tmp_path):
    audio = str(tmp_path / "a.wav")
    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "sine=d=2", audio], check=True)
    out = str(tmp_path / "stale.mp4")
    with open(out + ".part", "wb") as f:
        f.write(b"junk from a crashed render")
    nvm.make_video(audio, "", out, "720", visualizer="bars")
    assert os.path.getsize(out) > 1000 and not os.path.exists(out + ".part")


@posix_only
def test_watchdog_does_nothing_after_done(tmp_path):
    victim = subprocess.Popen(["sleep", "30"], start_new_session=True)
    keep = tmp_path / "keep.txt"
    keep.write_text("x")
    dog = nvm.start_watchdog([victim], [str(keep)])
    nvm.stop_watchdog(dog)
    assert dog.returncode == 0
    time.sleep(0.3)
    assert victim.poll() is None and keep.exists()
    victim.kill()
    victim.wait()


@posix_only
def test_watchdog_acts_when_its_pipe_closes(tmp_path):
    victim = subprocess.Popen(["/bin/sh", "-c", "sleep 30 & sleep 30; wait"], start_new_session=True)
    time.sleep(0.2)
    grandchild = descendants(victim.pid)
    gone = tmp_path / "gone.part"
    gone.write_text("x")
    dog = nvm.start_watchdog([victim], [str(gone)])
    dog.stdin.close()  # what happens when the app dies
    dog.wait(timeout=10)
    victim.wait(timeout=5)
    assert wait_until(lambda: not any(alive(p) for p in grandchild), 5)
    assert not gone.exists()

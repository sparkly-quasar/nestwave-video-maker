"""Tests for the GitHub-release updater. No network: GitHub is faked."""

import hashlib
import json
import os
import plistlib
import shutil
import subprocess
import sys

import pytest

import nestwave_video_maker as nvm

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(os.path.dirname(HERE), "nestwave_video_maker.py")


@pytest.mark.parametrize("text,expected", [
    ("v1.2.3", (1, 2, 3, 1)), ("1.2.3", (1, 2, 3, 1)), ("v2", (2, 0, 0, 1)),
    ("v0.10", (0, 10, 0, 1)), ("v1.2.3-beta.1", (1, 2, 3, 0)),
])
def test_parse_version(text, expected):
    assert nvm.parse_version(text) == expected


@pytest.mark.parametrize("latest,current,newer", [
    ("v0.2.0", "0.1.0", True), ("v0.10.0", "0.9.9", True), ("v1.0.0", "0.99.0", True),
    ("v0.1.0", "0.1.0", False), ("v0.0.9", "0.1.0", False),
    ("v0.2.0-beta", "0.2.0", False), ("v0.2.0", "0.2.0-beta", True),
    ("nightly", "0.1.0", False),
])
def test_is_newer(latest, current, newer):
    assert nvm.is_newer(latest, current) is newer


def release(tag="v9.0.0", assets=(nvm.SCRIPT_ASSET, nvm.MAC_APP_ASSET, nvm.CHECKSUMS_ASSET), **extra):
    data = {
        "tag_name": tag, "html_url": "https://github.com/x/y/releases/tag/" + tag, "body": "Notes",
        "draft": False, "prerelease": False,
        "assets": [{"name": n, "browser_download_url": "https://dl/" + n} for n in assets],
    }
    data.update(extra)
    return data


@pytest.mark.parametrize("frozen,platform,assets,kind", [
    (True, "darwin", None, "mac-app"),
    (False, "darwin", None, "script"),
    (False, "linux", None, "script"),
    (True, "win32", None, "page"),                                         # no Windows build yet
    (True, "darwin", (nvm.MAC_APP_ASSET,), "page"),                        # no checksums: don't install
    (False, "darwin", (nvm.MAC_APP_ASSET, nvm.CHECKSUMS_ASSET), "page"),   # no script asset
])
def test_pick_update_asset(frozen, platform, assets, kind):
    rel = release() if assets is None else release(assets=assets)
    got_kind, url = nvm.pick_update_asset(rel, frozen, platform)
    assert got_kind == kind
    assert url.startswith("https://dl/" if kind != "page" else "https://github.com/")


def test_parse_checksums():
    a, b = "a" * 64, "B" * 64
    text = "{}  nestwave_video_maker.py\n{} *Nestwave-Video-Maker-macOS.zip\ngarbage\n".format(a, b)
    assert nvm.parse_checksums(text) == {
        "nestwave_video_maker.py": a, "Nestwave-Video-Maker-macOS.zip": "b" * 64}


def test_update_check_due(monkeypatch):
    monkeypatch.delenv("NESTWAVE_NO_UPDATE_CHECK", raising=False)
    day = nvm.UPDATE_CHECK_INTERVAL
    assert nvm.update_check_due({}, 1e9)
    assert not nvm.update_check_due({"last_update_check": 1e9 - day + 60}, 1e9)
    assert nvm.update_check_due({"last_update_check": 1e9 - day}, 1e9)
    assert not nvm.update_check_due({"auto_update_check": False}, 1e9)
    monkeypatch.setenv("NESTWAVE_NO_UPDATE_CHECK", "1")
    assert not nvm.update_check_due({}, 1e9)


def test_settings_round_trip(tmp_path, monkeypatch):
    path = str(tmp_path / "sub" / "settings.json")
    monkeypatch.setattr(nvm, "settings_path", lambda: path)
    assert nvm.load_settings() == {}
    nvm.save_settings({"auto_update_check": False, "last_update_check": 5})
    assert nvm.load_settings() == {"auto_update_check": False, "last_update_check": 5}
    with open(path, "w") as fh:
        fh.write("not json")
    assert nvm.load_settings() == {}


def fake_fetch(responses):
    def fetch(url):
        value = responses[url]
        if isinstance(value, Exception):
            raise value
        return value if isinstance(value, bytes) else json.dumps(value).encode()
    return fetch


def test_check_for_update_newer():
    info = nvm.check_for_update(fake_fetch({nvm.RELEASES_API: release("v9.1.0")}))
    assert info["version"] == "9.1.0" and info["tag"] == "v9.1.0" and info["notes"] == "Notes"


@pytest.mark.parametrize("rel", [
    release("v" + nvm.__version__), release("v0.0.1"), release("v9.0.0", prerelease=True),
    release("v9.0.0", draft=True),
])
def test_check_for_update_none(rel):
    assert nvm.check_for_update(fake_fetch({nvm.RELEASES_API: rel})) is None


def test_check_for_update_no_releases_yet():
    import urllib.error
    err = urllib.error.HTTPError(nvm.RELEASES_API, 404, "Not Found", {}, None)
    assert nvm.check_for_update(fake_fetch({nvm.RELEASES_API: err})) is None


def test_check_for_update_offline():
    with pytest.raises(nvm.VideoMakerError, match="Couldn't check"):
        nvm.check_for_update(fake_fetch({nvm.RELEASES_API: OSError("no network")}))


# --- installing the script ---------------------------------------------------

def new_script_source(version):
    with open(SCRIPT, encoding="utf-8") as fh:
        src = fh.read()
    return src.replace('__version__ = "{}"'.format(nvm.__version__), '__version__ = "{}"'.format(version), 1)


def script_update_env(tmp_path, payload, sha=None):
    target = tmp_path / "app" / "nestwave_video_maker.py"
    target.parent.mkdir()
    target.write_text("# old copy\n__version__ = \"0.0.1\"\n")
    sha = sha or hashlib.sha256(payload.encode()).hexdigest()
    rel = release("v9.0.0")
    fetch = fake_fetch({"https://dl/SHA256SUMS": "{}  nestwave_video_maker.py\n".format(sha).encode()})

    def download(url, dest):
        assert url == "https://dl/nestwave_video_maker.py"
        with open(dest, "w", encoding="utf-8") as fh:
            fh.write(payload)
        return hashlib.sha256(payload.encode()).hexdigest()

    info = {"version": "9.0.0", "url": rel["html_url"], "release": rel, "notes": ""}
    return target, info, fetch, download


def test_install_script_update(tmp_path):
    payload = new_script_source("9.0.0")
    target, info, fetch, download = script_update_env(tmp_path, payload)
    nvm.install_script_update(info, str(target), fetch, download)
    assert target.read_text() == payload
    assert "0.0.1" in (tmp_path / "app" / "nestwave_video_maker.py.bak").read_text()
    assert not (tmp_path / "app" / "nestwave_video_maker.py.new").exists()


@pytest.mark.parametrize("problem", ["checksum", "version", "syntax"])
def test_install_script_update_rejects_bad_download(tmp_path, problem):
    payload = new_script_source("9.0.0" if problem != "version" else "8.0.0")
    if problem == "syntax":
        payload += "\ndef broken(:\n"
    sha = "0" * 64 if problem == "checksum" else None
    target, info, fetch, download = script_update_env(tmp_path, payload, sha)
    before = target.read_text()
    with pytest.raises(nvm.VideoMakerError if problem != "syntax" else SyntaxError):
        nvm.install_script_update(info, str(target), fetch, download)
    assert target.read_text() == before
    assert not (tmp_path / "app" / "nestwave_video_maker.py.new").exists()


def test_install_script_update_refuses_git_checkout(tmp_path):
    target, info, fetch, download = script_update_env(tmp_path, new_script_source("9.0.0"))
    (tmp_path / "app" / ".git").mkdir()
    with pytest.raises(nvm.VideoMakerError, match="git pull"):
        nvm.install_script_update(info, str(target), fetch, download)


# --- installing the Mac app (real ditto + codesign, fake network) -------------

def make_app(path, version, bundle_id="local.nestwave.videomaker"):
    macos = os.path.join(path, "Contents", "MacOS")
    os.makedirs(macos)
    with open(os.path.join(path, "Contents", "Info.plist"), "wb") as fh:
        plistlib.dump({"CFBundleIdentifier": bundle_id, "CFBundleShortVersionString": version,
                       "CFBundleExecutable": "app", "CFBundlePackageType": "APPL"}, fh)
    exe = os.path.join(macos, "app")
    with open(exe, "w") as fh:
        fh.write("#!/bin/sh\necho {}\n".format(version))
    os.chmod(exe, 0o755)
    subprocess.run(["codesign", "--force", "--sign", "-", path], check=True, capture_output=True)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS only")
@pytest.mark.parametrize("problem", [None, "bundle_id", "version", "tampered"])
def test_install_mac_app_update(tmp_path, problem):
    installed = str(tmp_path / "Applications" / "Nestwave Video Maker.app")
    make_app(installed, "0.0.1")

    build = str(tmp_path / "build" / "Nestwave Video Maker.app")
    make_app(build, "8.0.0" if problem == "version" else "9.0.0",
             "com.example.other" if problem == "bundle_id" else "local.nestwave.videomaker")
    if problem == "tampered":
        with open(os.path.join(build, "Contents", "MacOS", "app"), "a") as fh:
            fh.write("# changed after signing\n")
    archive = str(tmp_path / nvm.MAC_APP_ASSET)
    subprocess.run(["ditto", "-c", "-k", "--keepParent", build, archive], check=True)
    with open(archive, "rb") as fh:
        sha = hashlib.sha256(fh.read()).hexdigest()

    rel = release("v9.0.0")
    fetch = fake_fetch({"https://dl/SHA256SUMS": "{}  {}\n".format(sha, nvm.MAC_APP_ASSET).encode()})

    def download(url, dest):
        shutil.copy(archive, dest)
        return sha

    info = {"version": "9.0.0", "url": rel["html_url"], "release": rel, "notes": ""}
    if problem is None:
        nvm.install_mac_app_update(info, installed, fetch, download)
        assert nvm._bundle_info(installed)["CFBundleShortVersionString"] == "9.0.0"
        assert os.path.isdir(installed + ".old")  # removed on next launch
        subprocess.run(["codesign", "--verify", "--deep", "--strict", installed], check=True)
    else:
        with pytest.raises(nvm.VideoMakerError):
            nvm.install_mac_app_update(info, installed, fetch, download)
        assert nvm._bundle_info(installed)["CFBundleShortVersionString"] == "0.0.1"
        assert not os.path.exists(installed + ".old")


def test_cli_check_update(monkeypatch, capsys):
    monkeypatch.setattr(nvm, "_http_get", fake_fetch({nvm.RELEASES_API: release("v9.0.0")}))
    assert nvm.main(["--check-update"]) == 0
    assert "9.0.0 is available" in capsys.readouterr().out
    monkeypatch.setattr(nvm, "_http_get", fake_fetch({nvm.RELEASES_API: release("v0.0.1")}))
    assert nvm.main(["--check-update"]) == 0
    assert "up to date" in capsys.readouterr().out

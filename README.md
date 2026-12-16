# Nestwave Video Maker

Turn a recorded DJ set into a YouTube-ready 16:9 MP4. Pick the audio, then
either an image or a looping video, or one of three audio visualizers, which
can also be laid over your image or video.

- Small desktop app (Tkinter) plus a command-line mode
- One Python file, standard library only; the encoding is done by [ffmpeg](https://ffmpeg.org)
- 1080p, 1440p or 2160p (4K); **Fit** (black bars) or **Fill** (crop)
- Three built-in visualizers: classic LED bars + oscilloscope, constant-Q spectrum, mirrored scope
- **Preview** 15–30 seconds from any point in the set before committing to a full render
- Progress bar with time left; **Cancel** deletes the partial file
- Can be built into a double-clickable macOS app
- Updates itself from this repo's GitHub releases

<!-- Screenshots: add docs/screenshot-app.png and docs/screenshot-visualizers.png -->
_Screenshots coming soon._

## Install

You need **Python 3.8+ with Tkinter** and **ffmpeg** (which includes ffprobe).

On macOS, don't use Apple's `/usr/bin/python3` for the window: its Tk 8.5 freezes on current macOS, so
the app refuses to open its window with it. Use Homebrew's or python.org's Python, or the Mac app below.
The command line works with any Python.

**macOS**

```bash
brew install ffmpeg python python-tk
```

**Windows**

```bash
winget install Gyan.FFmpeg
winget install Python.Python.3.12
```

The python.org installer includes Tkinter. Open a new terminal afterwards so `ffmpeg` is on your PATH.

**Linux**

```bash
sudo apt install ffmpeg python3 python3-tk        # Debian / Ubuntu
sudo dnf install ffmpeg python3 python3-tkinter   # Fedora (enable RPM Fusion for libx264)
sudo pacman -S ffmpeg python tk                   # Arch
```

Then get the code:

```bash
git clone <this repo> nestwave-video-maker
cd nestwave-video-maker
```

If ffmpeg can't be found, the app shows these install hints instead of failing silently.

## Usage

### Desktop app

```bash
python3 nestwave_video_maker.py
```

1. **Audio (DJ set):** wav, flac, mp3, aiff or m4a.
2. **Image or video:** png, jpg, webp, or mp4, mov, webm, gif. Videos loop for the whole set.
3. **Visualizer:** *None* uses only the image or video. Choose a style to draw a visualizer instead; any image or video you picked becomes its background.
4. **Save as**, **Resolution** and **Framing** (Fit or Fill).
5. **Preview** renders 15–30 seconds, by default from the middle of the set, and opens the result. Type a time such as `47:30` in *Preview from* to choose the section.
6. **Make video** renders the whole set.

### macOS app

```bash
scripts/build_macos_app.sh
open "dist/Nestwave Video Maker.app"
```

The script uses [PyInstaller](https://pyinstaller.org) at build time only. The resulting app bundles its own
Python and Tk, but still uses the ffmpeg you installed (it looks in Homebrew and MacPorts locations
even when it's launched from Finder). Drag it to `/Applications`. The app is ad-hoc signed, not
notarized. A Mac that didn't build it will block the first launch: right-click the app and choose
**Open**.

### Command line

```bash
# still image, 1080p, black bars
python3 nestwave_video_maker.py --audio set.flac --visual cover.jpg --out set.mp4

# looping video, 4K, cropped to fill
python3 nestwave_video_maker.py --audio set.wav --visual loop.mp4 --out set.mp4 --res 2160 --fill

# visualizer over cover art
python3 nestwave_video_maker.py --audio set.wav --visual cover.png --visualizer bars --out set.mp4

# 30-second preview of the spectrum visualizer, starting 1 hour in
python3 nestwave_video_maker.py --audio set.wav --visualizer spectrum --out preview.mp4 \
    --preview --preview-length 30 --preview-start 1:00:00
```

| Option | Meaning |
|---|---|
| `--audio` | the recorded set |
| `--visual` | image or video; optional background when `--visualizer` is set |
| `--visualizer` | `bars`, `spectrum` or `scope` |
| `--out` | output `.mp4` |
| `--res` | `1080` (default), `1440`, `2160` |
| `--fill` | crop to fill instead of black bars |
| `--preview` | render a short preview only |
| `--preview-length` | 15–30 seconds (default 20) |
| `--preview-start` | where the preview starts: seconds, `mm:ss` or `h:mm:ss` (default: middle of the set) |

With no arguments, the app opens the GUI.

## Updates

The app checks this repo's [latest release](https://github.com/sparkly-quasar/nestwave-video-maker/releases/latest)
at most once a day when it opens. You can also click **Check for updates**, or untick **Check
automatically**. When a newer version exists, it shows the release notes and offers to install it:

- **Mac app:** downloads `Nestwave-Video-Maker-macOS.zip`, checks it against the release's `SHA256SUMS`,
  verifies the app's code signature, bundle ID and version, swaps it in for the running copy, and relaunches.
- **Script:** downloads `nestwave_video_maker.py` the same way, compiles it to check it, keeps the old copy as
  `.bak`, and replaces it. A git checkout is never overwritten; it tells you to `git pull` instead.
- **Anything else:** opens the release page.

The only request is to `api.github.com` (plus the downloads you accept), with no data beyond a
`nestwave-video-maker/<version>` User-Agent. The same works from the command line: `--check-update` and
`--update`. Set `NESTWAVE_NO_UPDATE_CHECK=1` to turn off automatic checks.

## Visualizers

All three are built only from ffmpeg's own filters, so they need nothing beyond ffmpeg.

| Style | Look | Speed (1080p, Apple silicon) |
|---|---|---|
| `bars` | Winamp-style green-to-red LED spectrum bars, with a glowing oscilloscope above | faster than real time |
| `spectrum` | constant-Q spectrum: one bar per musical note, over a scrolling sonogram | several times real time |
| `scope` | stereo vectorscope with colour-cycling trails, mirrored four ways | about 2× real time |

When you pick a background image or video, the visualizer is screen-blended over it: black lets the
background show through, and bright parts glow on top.

## Output settings

H.264 (libx264, `-preset veryfast -crf 18`; `-tune stillimage` for still images), yuv420p, tagged
BT.709, 30 fps. AAC-LC 384 kbit/s, 48 kHz stereo. `+faststart`, so playback can start before the file
has fully downloaded. The video ends exactly when the audio ends. Tags from the audio file, such as the
title, are copied over.

The render writes to `<name>.mp4.part` and renames it when finished, so a cancelled or failed render
never leaves a broken file and never overwrites an existing video. The app also refuses to write over one
of its input files.

## YouTube notes

**Loudness.** YouTube normalises playback to about **-14 LUFS** integrated. A louder upload
is turned down, so mastering hotter gains nothing on YouTube; a quieter upload is generally not turned up.
For a mix, aim for about -14 LUFS with true peaks under -1 dBTP. To measure:

```bash
ffmpeg -i set.wav -af ebur128=peak=true -f null -
```

Look for `I:` (integrated loudness) and `Peak:` in the summary. This tool doesn't change loudness. It
encodes the audio exactly as you mixed it.

**Content ID.** A DJ mix is made of other people's recordings, so expect Content ID matches. A match
can mean the rights holder earns the ad revenue, the video is blocked in some countries, or the
video is blocked entirely. Some labels block on any match, and a long set with many
matches is more likely to be blocked. Upload as *Private* or *Unlisted* first and wait for YouTube's
copyright check before publishing. Tracks you've cleared, or labels that allow DJ use, reduce the risk;
for full mixes, services that license DJ mixes (such as Mixcloud) are another option.

## Development

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest
```

`tests/test_command.py` covers the pure command-building functions; `tests/test_integration.py`
renders short clips with ffmpeg and checks them with ffprobe (skipped if ffmpeg isn't installed).

## Releasing

```bash
# bump __version__ in nestwave_video_maker.py, commit, push main, then:
scripts/release.sh 0.2.0
```

The script runs the tests and builds the Mac app. It then tags `v0.2.0` and publishes a GitHub release with
the three files the updater looks for: `Nestwave-Video-Maker-macOS.zip`, `nestwave_video_maker.py` and
`SHA256SUMS`. It uses the `gh` login for `sparkly-quasar` (set `GH_ACCOUNT` to change it) without
switching `gh` accounts globally.

## Roadmap

- **Milkdrop visualizer (optional).** Real Milkdrop presets rendered offline and streamed into the same
  ffmpeg encode, as an opt-in extra so the core app stays stdlib + ffmpeg. Candidate engines:
  [projectM 4](https://github.com/projectM-visualizer/projectm) (native C++, LGPL) and
  [butterchurn](https://github.com/jberg/butterchurn) (WebGL in headless Chrome; a prototype renders 720p
  at about 2× real time on Apple silicon). Presets would load from a folder you choose; none are bundled.
  - **MilkDrop3 presets:** [MilkDrop3](https://github.com/milkdrop2077/MilkDrop3) is a closed-source
    Windows live player. Its repo holds only an old alpha of the code, and its presets ship inside the
    Windows installer. Classic `.milk` presets from it should mostly work in projectM. Presets that use
    MilkDrop3's extensions (16 waves or shapes, q1–q64, extended ranges) would need those features added
    to projectM. `.milk2` double presets are MilkDrop3-only, and their format isn't public. projectM
    already has MilkDrop3's seven new waveform modes, contributed with the author's permission.
- Visualizer colour themes and placement (for example, bars along the bottom of the cover art)
- Track list overlay from a `.cue` file
- Chapters in the YouTube description from the `.cue` file

## License

MIT, see [LICENSE](LICENSE).

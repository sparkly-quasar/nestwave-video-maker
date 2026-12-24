# Nestwave Video Maker

Turn a recorded DJ set into a YouTube-ready 16:9 MP4. Pick the audio, then
either an image or a looping video, or an audio visualizer (three ffmpeg styles,
or real Milkdrop presets), which can also be laid over your image or video.

- Small desktop app (Tkinter) plus a command-line mode
- One Python file, standard library only; the encoding is done by [ffmpeg](https://ffmpeg.org)
- 720p, 1080p, 1440p or 2160p (4K); **Fit** (black bars) or **Fill** (crop)
- Three built-in visualizers: classic LED bars + oscilloscope, constant-Q spectrum, mirrored scope
- **Milkdrop** visualizer (macOS): classic `.milk` presets rendered with [projectM](https://github.com/projectM-visualizer/projectm), changing on a timer
- **Live mode** (macOS): play the Milkdrop presets in a window, full screen if you like, to whatever your Mac is playing, with keys to skip, go back, lock and favourite presets, and a log of every preset shown
- **Limit flashing** (on by default): Milkdrop strobes and sudden flashes become gentler pulses, to keep under the photosensitive-epilepsy guideline of 3 flashes a second
- **Favourites**: press M in the live window to save a preset; play only your favourites, live or in a video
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
3. **Visualizer:** *None* uses only the image or video. Choose a style to draw a visualizer instead; any image or video you picked becomes its background. With **Milkdrop**, also pick a presets folder (blank = the built-in presets), how long each preset plays, and whether to shuffle.
4. **Save as**, **Resolution**, **Encoder** (Macs only: *Fast* or *Standard*), **Limit file size** (on by default; see [Output settings](#output-settings)) and **Framing** (Fit or Fill).
5. **Preview** renders 15–30 seconds, by default from the middle of the set, and opens the result. Type a time such as `47:30` in *Preview from* to choose the section.
6. **Make video** renders the whole set.
7. **Go live** (macOS) opens a window that plays your Milkdrop presets to your Mac's sound right now. See [Live mode](#live-mode).

### macOS app

```bash
scripts/build_macos_app.sh
open "dist/Nestwave Video Maker.app"
```

The script uses [PyInstaller](https://pyinstaller.org) at build time only, and builds the Milkdrop helper
(needs `brew install cmake ninja`; set `NESTWAVE_SKIP_MILKDROP=1` to build without it). The resulting app
bundles its own Python and Tk, but still uses the ffmpeg you installed (it looks in Homebrew and MacPorts locations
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

# Milkdrop at 720p with your own presets, a new one every minute
python3 nestwave_video_maker.py --audio set.wav --visualizer milkdrop --presets ~/Milkdrop/presets \
    --preset-seconds 60 --res 720 --out set.mp4
```

| Option | Meaning |
|---|---|
| `--audio` | the recorded set |
| `--visual` | image or video; optional background when `--visualizer` is set |
| `--visualizer` | `bars`, `spectrum`, `scope` or `milkdrop` |
| `--presets` | milkdrop: folder of `.milk` presets, searched recursively (default: the built-in ones) |
| `--preset-seconds` | milkdrop: how long each preset plays (default 30) |
| `--no-shuffle` | milkdrop: alphabetical order instead of shuffled |
| `--out` | output `.mp4` |
| `--res` | `720`, `1080` (default), `1440`, `2160` |
| `--skip-slow-presets` | Milkdrop: leave out presets too heavy to draw in real time |
| `--flash-limit` | Milkdrop: `limit` (default), `more`, or `off` (see Limit flashing) |
| `--favourites-only` | Milkdrop: play only your favourite presets |
| `--encoder` | `auto` (default: the Mac hardware encoder when available), `hardware` or `x264` |
| `--no-size-limit` | Don't cap the bitrate of busy scenes (best quality, much bigger files) |
| `--fill` | crop to fill instead of black bars |
| `--preview` | render a short preview only |
| `--preview-length` | 15–30 seconds (default 20) |
| `--preview-start` | where the preview starts: seconds, `mm:ss` or `h:mm:ss` (default: middle of the set) |
| `--live` | live mode instead of a video: uses `--presets`, `--preset-seconds`, `--no-shuffle`, `--skip-slow-presets`, `--flash-limit` and `--favourites-only`; Ctrl-C ends it |
| `--live-audio` | live mode: an audio input (name or UID) instead of the Mac's sound |
| `--live-quality` | live mode: `standard` (default), `airplay` or `full` (see Live mode) |
| `--list-live-inputs` | list the audio inputs for `--live-audio` |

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

### Milkdrop

The Milkdrop style plays classic [MilkDrop](https://en.wikipedia.org/wiki/MilkDrop) `.milk` presets,
rendered offline by [projectM](https://github.com/projectM-visualizer/projectm) 4.1.8 in a small helper,
`pm_render`, and piped frame by frame into the same ffmpeg encode. It's macOS-only for now: the helper
ships inside the Mac app, and from source you build it with `milkdrop/build.sh` (see
[milkdrop/README.md](milkdrop/README.md)).

- **Presets:** four original *Nestwave* presets are built in. For many more, choose a folder of `.milk`
  files, such as the [Cream of the Crop](https://github.com/projectM-visualizer/presets-cream-of-the-crop)
  pack (about 9,800 presets) or the presets from a MilkDrop install. Presets belong to their authors,
  so the app doesn't bundle them.
- **Timing:** presets change every 15 s–5 min with a 2.5-second blend, in shuffled or alphabetical order.
  Presets are scheduled on the set's own clock, so a preview from 45:00 shows the preset the full
  render will show at 45:00. A preset that fails to load is skipped, and one whose picture stays a single
  flat colour, or almost entirely black, for 3 seconds after its blend in is swapped for another for the
  rest of its turn. Blends follow the video's clock, so they last 2.5 s however fast the render runs.
- **Preset log:** each Milkdrop video gets a `<video name>.presets.txt` beside it, listing every preset
  it played and when, even when shuffled, so you can find one you liked later.
- **MilkDrop3:** classic `.milk` presets from MilkDrop3 usually work. Presets that rely on MilkDrop3's
  extensions (16 waves or shapes, q1–q64) may look different, and `.milk2` double presets aren't
  supported. See the roadmap.
- **Speed:** on an M1 with the hardware encoder, 20 s of 1080p takes about 14 s with typical
  presets, against about 24 s with x264. Larger outputs are rendered at 1080p and upscaled. Speed
  depends mostly on the presets: big packs such as Cream of the Crop include some that draw at a
  few frames a second, which can make part of a render several times slower than real time.
- **Skip slow presets** (off by default): before rendering, the app times each preset it's about to
  use at the render size and leaves out the ones that can't draw 30 frames a second. This takes about
  a third of a second per preset on an M1, about a minute for a 2-hour set at 30 s a preset. In a
  test of 60 random Cream of the Crop presets, it left out 12, the slowest drawing 4–8 frames a second. The timings are
  remembered, so the next render and any preview start straight away and pick the same presets.

### Limit flashing

Some Milkdrop presets strobe: the whole screen flips between dark and bright several times a second,
or flashes saturated red. That can trigger seizures in people with photosensitive epilepsy. The
guideline broadcasters and the web use (WCAG 2.3.1, ITU-R BT.1702, the "Harding test") is no more than
3 flashes a second over a large part of the screen, where a flash is a swing in brightness of 10% or
more of white and back.

So the app limits flashing, for videos and Live mode alike, unless you turn it off. After projectM
draws each frame, the picture is followed in small patches, each a 48th of the width across. A patch
that would get brighter or darker faster than the limit is cross-faded from the frame before, so it
changes by exactly the limit; red may only rise half as fast. A strobe becomes a soft pulse, a sudden
white flash a quick fade, and busy high-contrast detail that churns every frame a calmer, softer blur.
Anything that changes more slowly than the limit, which is most of what most presets do, passes
through untouched.

| Setting | Each patch's brightness may change by | |
|---|---|---|
| Limit flashing (recommended) | 60% of white a second | at 3 flashes a second or faster, a swing of at most 10%: under the guideline |
| Limit flashing more | 30% of white a second | for viewers who'd rather avoid flicker altogether |
| Don't limit flashing | no limit | the presets as their authors made them |

Measured on 200 random Cream of the Crop presets, 6 seconds each, to 20 minutes of a DJ set, with
`scripts/flash_check.py`:

| Setting | Presets over the limit | Most flashes in a second, any one patch |
|---|---|---|
| Don't limit flashing | 111 of 200 (46 of them with red flashes too) | 15 |
| Limit flashing (recommended) | 0 | 7, never over a large enough area to count |
| Limit flashing more | 0 | 4 |

The guideline is the one the free [PEAT](https://trace.umd.edu/peat/) tool checks. To check a finished
video yourself, run `scripts/flash_check.py video.mp4`: it applies the same rules (general and red
flashes, more than 3 in any second over a quarter of the central field of view) and lists the times of
anything over the limit. It averages the picture into 48 × 27 areas, so treat it as a guide; for a
certified result, use PEAT or a Harding test.

### Favourites

Press **M** in the live window to add the preset that's playing to your favourites (**M** again takes it
off). **Favourites…** in the app lists them, adds `.milk` files and removes them. Tick **Favourites
only** to play just those, live or in a video. They're saved, one path per line, in `favourites.txt`
beside the app's settings (`~/Library/Application Support/Nestwave Video Maker/`).

### Live mode

**Go live** (or `--live` on the command line) opens a *Nestwave Live* window that plays your Milkdrop
presets, with the same folder, preset length, shuffle, *Skip slow presets*, flashing and favourites settings, to the sound
your Mac is playing right now: Rekordbox, Traktor, Music, a browser, anything. Nothing is recorded or
saved except the log. Pick **Computer audio** (macOS 14.2 or later) or an audio input, such as an audio
interface or mixer that your decks feed, from the menu beside the button.

The first time, macOS asks to let Nestwave Video Maker record your Mac's audio (or the input). If you
said no, or the window says no sound is coming in, allow it in **System Settings › Privacy & Security ›
Screen & System Audio Recording** (under *System Audio Recording Only*), or **Microphone** for an
input, then go live again.

| Key | Does |
|-----|------|
| Space or → | next preset |
| ← | back to the one before |
| L | lock: stay on this preset until you press L again |
| M | add this preset to your favourites (M again takes it off) |
| F, or double-click | full screen (Esc leaves it) |
| Q | the next quality setting: Standard, Best for AirPlay, Full resolution |
| N | show preset names as they change, or not |
| H | the list of keys |

Close the window, or press **End live session**, to stop. Presets are shuffled afresh each session.
Each one changes after its time with a 2.5-second blend. A preset that shows one flat colour or near
black for 3 seconds while music is playing is skipped. With *Skip slow presets*, so is one that draws
fewer than 30 frames a second on your Mac. Quiet patches don't count, since everything goes dark
without sound.

**Live quality:** pick it under **Go live**, or press **Q** in the live window to compare them on your
screen.

| Setting | Draws | For |
|---|---|---|
| Standard | one pixel per point, 60 frames a second | most screens |
| Best for AirPlay | the same, 30 frames a second | a TV over AirPlay |
| Full resolution | every pixel, 60 frames a second | a 4K TV on a cable, or a Retina screen |

AirPlay sends your screen as compressed video: at most 1080p on an Apple TV HD, at about 8 Mbit/s when
measured, however busy the picture is. Milkdrop needs far more than that, so the picture goes soft and blocky. At 30
frames a second each frame gets about twice the data. Full resolution doesn't help over AirPlay, and it's
up to four times the work: heavy presets may stutter, so consider *Skip slow presets* with it.

**Session log:** every session writes `Live <date> <time>.txt` to `~/Music/Nestwave Live Sessions`
(**Session logs** opens the folder) as it goes. It lists the clock time, time into the session and name
of every preset shown, and why one was skipped. When the session ends, it lists the favourites you added:

```
   Clock      Time  Preset
21:30:05   0:00:00  Nestwave - Aurora.milk
21:30:35   0:00:30  Nestwave - Night Drive.milk
21:30:41   0:00:36  * Added to favourites  Nestwave - Night Drive.milk
21:31:02   0:00:57  Nestwave - Tide Pool.milk  (next)
21:31:40   0:01:35  Nestwave - Bass Bloom.milk  (skipped ahead: stuck on one colour)

Ended at 22:45:10 after 1:15:05. Presets shown: 142.

Added to favourites:
  Nestwave - Night Drive.milk
```

## Output settings

H.264, yuv420p, tagged BT.709, 30 fps, from one of two encoders:

- **Fast (Mac hardware)**, the default on Macs: the VideoToolbox encoder (`h264_videotoolbox`, High
  profile, quality 75; a fixed bitrate on Intel Macs). It leaves the CPU free for drawing the
  visualizer. With Milkdrop at 1080p, renders take about half the time. If it can't start, the render
  falls back to x264 by itself.
- **Standard (x264)**: libx264, `-preset veryfast -crf 18`, plus `-tune stillimage` for still images.
  It's the only choice on Windows and Linux and gives files about 25% smaller.

The two scored the same in a quality test (VMAF 99.2 and 99.1 against a lossless original), and YouTube
re-encodes every upload anyway.

**Limit file size** (on by default) caps the peak bitrate at 15, 25, 40 and 80 Mbit/s for 720p, 1080p,
1440p and 4K, about twice what YouTube recommends for uploads. Both encoders work at constant quality,
which spends whatever a scene needs, and some Milkdrop presets (fine grain that changes every frame)
need 60–90 Mbit/s at 720p. In one 1:41 set, those scenes filled a third of the running time but 70% of
a 14.6 GB file. With the cap, calm scenes are unchanged and the grain in busy ones is a little softer;
re-encoded with the 720p cap, that set came to 5.6 GB, 61% smaller. Turn it off for the largest, highest-quality file. (Intel Macs' hardware encoder already
uses a fixed bitrate, so the setting doesn't change it.)

Audio is AAC-LC 384 kbit/s, 48 kHz stereo. `+faststart`, so playback can start before the file
has fully downloaded. The video ends exactly when the audio ends. Tags from the audio file, such as the
title, are copied over.

The render writes to `<name>.mp4.part` and renames it when finished, so a cancelled or failed render
never leaves a broken file and never overwrites an existing video. Only one render at a time can write to
a given file; a second one is refused. If the app is force-quit or crashes mid-render, a small watchdog
process stops ffmpeg and the Milkdrop renderer and deletes the unfinished file (macOS and Linux). The app also refuses to write over one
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
renders short clips with ffmpeg and checks them with ffprobe (skipped if ffmpeg isn't installed);
`tests/test_milkdrop.py` and `tests/test_pm_render.py` cover the Milkdrop pipeline and
`tests/test_live.py` live mode and favourites (their renders are skipped until you run `milkdrop/build.sh`; live mode's
run offscreen on a simulated clock, with no window or sound).

## Releasing

```bash
# bump __version__ in nestwave_video_maker.py, commit, push main, then:
scripts/release.sh 0.2.0
```

Add `NOTES_FILE=notes.md` in front to use your own release notes, which the app's update dialog shows.
The script runs the tests and builds the Mac app. It then tags `v0.2.0` and publishes a GitHub release with
the three files the updater looks for: `Nestwave-Video-Maker-macOS.zip`, `nestwave_video_maker.py` and
`SHA256SUMS`. It uses the `gh` login for `sparkly-quasar` (set `GH_ACCOUNT` to change it) without
switching `gh` accounts globally.

## Roadmap

- **MilkDrop3 preset extensions:** [MilkDrop3](https://github.com/milkdrop2077/MilkDrop3) is a
  closed-source Windows live player (its repo holds only an old alpha of the code). Presets that use its
  extensions (16 waves or shapes, q1–q64, extended ranges) need those features added to projectM, and its
  `.milk2` double presets use a format that isn't public. projectM already has MilkDrop3's seven new
  waveform modes, contributed with the author's permission.
- Milkdrop on Windows and Linux (`pm_render` uses macOS's CGL for its offscreen OpenGL context)
- Visualizer colour themes and placement (for example, bars along the bottom of the cover art)
- Track list overlay from a `.cue` file
- Chapters in the YouTube description from the `.cue` file

## License

MIT, see [LICENSE](LICENSE). The built-in Nestwave presets are MIT too.

The Mac app also contains `pm_render`, which is statically linked with
[libprojectM](https://github.com/projectM-visualizer/projectm), licensed under the
[LGPL 2.1](https://github.com/projectM-visualizer/projectm/blob/master/LICENSE.txt). Its licence text is in
the app at `Contents/Resources/licenses`. To relink `pm_render` against a modified libprojectM, use
[milkdrop/build.sh](milkdrop/build.sh) and the source in [milkdrop/](milkdrop).

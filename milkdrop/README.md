# Milkdrop helpers (`pm_render`, `pm_live`)

The Milkdrop visualizer renders `.milk` presets offline with
[projectM 4.1.8](https://github.com/projectM-visualizer/projectm) and pipes raw frames into the app's ffmpeg
encode. Live mode plays them in a window to the Mac's sound. This folder holds everything needed to
build both helpers. The Mac app bundles the results.

| File | What it is |
|------|------------|
| `pm_render.c` | The renderer. It uses a headless CGL OpenGL 4.1 core context (no window), decodes the audio with ffmpeg, and feeds projectM exactly one frame's worth of samples per frame. It writes RGBA frames to stdout. Presets come from a playlist and are scheduled on the set's own clock, and presets that fail to load are skipped. |
| `pm_live.m` | Live mode: a window (`NSOpenGLView`, 60 fps) that records the Mac's sound with a Core Audio process tap (macOS 14.2+), or an audio input, and plays a playlist of presets to it. Keys skip, go back, lock and mark presets; flat or black presets (while there's sound) and, with `--skip-slow`, slow ones are skipped; every preset shown goes in the `--log` file as it happens. `--simulate SECONDS` runs it offscreen with a test signal on a simulated clock, for the tests. |
| `pm_common.h` | What the two share: the playlist, loading presets (skipping ones that fail), and the flat-picture test. |
| `pm_flash.h` | The flash limiter both helpers use (`--flash-rate R`): a shader pass after projectM that follows the picture in patches a 48th of the width across and cross-fades any patch that would change by more than R (linear luminance) a second from the last frame shown, so it changes by R; red may rise at half that. |
| `pm_live-Info.plist` | The `Nestwave Live.app` bundle around `pm_live`, so macOS names it and can ask permission to record audio. |
| `projectm-4.1.8-offline-render.patch` | About 90 lines changed in libprojectM. `projectm_set_frame_time()` times frames, and preset blends, by the video clock instead of the wall clock, so renders are deterministic, blends last as long in the video however fast it renders, and renders can run faster than real time. `projectm_opengl_render_frame_fbo()` draws into an offscreen framebuffer. |
| `build.sh` | Clones projectM v4.1.8, applies the patch (replacing an older version of it), builds a static libprojectM (macOS 11+), and links `build/projectm/pm_render` and `build/projectm/Nestwave Live.app`. |
| `presets/` | Four original Nestwave presets (MIT), used when no presets folder is chosen. |

## Build

Needs Xcode command-line tools, cmake, ninja and ffmpeg:

```bash
brew install cmake ninja ffmpeg
```

```bash
milkdrop/build.sh
```

The app finds the helpers at `build/projectm/pm_render` and
`build/projectm/Nestwave Live.app/Contents/MacOS/pm_live` (or set `NESTWAVE_PM_RENDER` and
`NESTWAVE_PM_LIVE`). `scripts/build_macos_app.sh` runs this build and bundles them, the live app in
`Contents/Helpers`.

## Run it by hand

```bash
build/projectm/pm_render --audio set.wav --start 900 --duration 20 --size 1280x720 --switch 30 presets/*.milk | ffmpeg -f rawvideo -pix_fmt rgba -video_size 1280x720 -framerate 30 -i - -ss 900 -t 20 -i set.wav -map 0:v -map 1:a -vf vflip -c:v libx264 -pix_fmt yuv420p -c:a aac -shortest out.mp4
```

Frames come out bottom-up (OpenGL), hence the `vflip`. Options: `--fps`, `--blend` (seconds of soft
transition, default 2.5), `--mesh` (per-pixel mesh, default 64x48), `--textures DIR`, `--ffmpeg PATH`,
`--playlist FILE` (one preset path per line).

Exit codes: 0 means done (including when the encoder stops reading early), 1 means bad usage or setup,
3 means no preset could be loaded, and 4 means the audio couldn't be decoded.

## Notes

- A preset whose shader doesn't compile falls back to projectM's default shaders instead of failing.
- libprojectM is LGPL 2.1. `pm_render` links it statically. This folder plus the patch is what you need
  to relink it against a modified libprojectM.
- Upstream: the frame-time and FBO hooks would make a reasonable projectM pull request, which would let
  us drop the patch.

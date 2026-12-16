# Milkdrop helper (`pm_render`)

The Milkdrop visualizer renders `.milk` presets offline with
[projectM 4.1.8](https://github.com/projectM-visualizer/projectm) and pipes raw frames into the app's ffmpeg
encode. This folder holds everything needed to build the helper. The Mac app bundles the result.

| File | What it is |
|------|------------|
| `pm_render.c` | The renderer. It uses a headless CGL OpenGL 4.1 core context (no window), decodes the audio with ffmpeg, and feeds projectM exactly one frame's worth of samples per frame. It writes RGBA frames to stdout. Presets come from a playlist and are scheduled on the set's own clock, and presets that fail to load are skipped. |
| `projectm-4.1.8-offline-render.patch` | About 60 lines added to libprojectM. `projectm_set_frame_time()` times frames by the video clock instead of the wall clock, so renders are deterministic and can run faster than real time. `projectm_opengl_render_frame_fbo()` draws into an offscreen framebuffer. |
| `build.sh` | Clones projectM v4.1.8, applies the patch, builds a static libprojectM (macOS 11+), and links `build/projectm/pm_render`. |
| `presets/` | Four original Nestwave presets (MIT), used when no presets folder is chosen. |

## Build

Needs Xcode command-line tools, cmake, ninja and ffmpeg:

```bash
brew install cmake ninja ffmpeg
```

```bash
milkdrop/build.sh
```

The app finds the helper at `build/projectm/pm_render` (or set `NESTWAVE_PM_RENDER`).
`scripts/build_macos_app.sh` runs this build and bundles the helper.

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

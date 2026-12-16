# projectM offline renderer (prototype)

A proof of concept for the Milkdrop roadmap item. It renders classic MilkDrop `.milk` presets offline with
[projectM 4.1.8](https://github.com/projectM-visualizer/projectm) on macOS and pipes the frames into ffmpeg.
It isn't wired into the app yet.

## What's here

| File | What it is |
|------|------------|
| `projectm-4.1.8-offline-render.patch` | A small patch (about 60 lines) to libprojectM. It adds `projectm_set_frame_time()`, so frames are timed by the video clock instead of the wall clock and renders are deterministic and can run faster than real time. It also adds `projectm_opengl_render_frame_fbo()` to draw into an offscreen framebuffer. |
| `pm_render.c` | A command-line renderer with a headless CGL OpenGL 4.1 core context (no window) that decodes audio with ffmpeg. It feeds projectM exactly one frame's worth of samples per frame and writes raw RGBA frames to stdout. It switches presets on a schedule with soft blends. |
| `build.sh` | Clones projectM v4.1.8, applies the patch, builds a static libprojectM, and links `pm_render` into `build/projectm/`. |

## Build and run

Needs Xcode command-line tools, cmake, ninja and ffmpeg (`brew install cmake ninja ffmpeg`).

```bash
prototypes/projectm/build.sh
```

```bash
build/projectm/pm_render --audio set.wav --start 900 --duration 20 --size 1280x720 --switch 6.67 --blend 2.5 a.milk b.milk c.milk | ffmpeg -f rawvideo -pix_fmt rgba -s 1280x720 -r 30 -i - -ss 900 -t 20 -i set.wav -map 0:v -map 1:a -vf vflip -c:v libx264 -pix_fmt yuv420p -c:a aac -shortest out.mp4
```

Frames come out bottom-up (OpenGL), hence the `vflip`.

## First results (Apple M1)

- 20 s at 1280×720 with three presets rendered and encoded in **9.7 s**, about 2× real time. That's the same speed as
  the butterchurn + headless Chrome prototype, but this is a single native process with no browser.
- All three test presets (`Flexi, martin + geiss - dedicated to the sherwin maxawow`, `Geiss - Cauldron - painterly 2
  (saturation remix)`, `EoS - glowsticks v2 05 and proton lights … _Phat_remix02b`) compiled and rendered with no
  shader errors.
- The output matches the butterchurn render in character, though not pixel for pixel. The two engines implement the
  same presets differently, and the glowsticks preset differed most.

## Open questions before it goes into the app

- **Packaging:** ship `pm_render` inside the `.app` (static, so about 3 MB) as an optional engine, and keep the script
  version ffmpeg-only.
- **Presets:** load from a folder the user picks, since presets belong to their authors and aren't bundled. Validate
  each preset by rendering a few frames and listening for the switch-failed callback.
- **Upstream:** offer the frame-time and FBO hooks to projectM so we don't carry a patch.
- **MilkDrop3-only presets** (16 waves or shapes, q1–q64, `.milk2`) won't render: see the main README's roadmap.

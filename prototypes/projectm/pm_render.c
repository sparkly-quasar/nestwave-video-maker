/*
 * pm_render: render Milkdrop presets offline with libprojectM (macOS prototype).
 *
 * Decodes audio with ffmpeg, renders each video frame with projectM in an
 * offscreen OpenGL 4.1 core context at a fixed frame time (not the wall clock),
 * and writes raw RGBA frames (bottom-up rows) to stdout for ffmpeg to encode:
 *
 *   pm_render --audio set.wav --start 900 --duration 20 --size 1920x1080 \
 *             --switch 6.67 --blend 2.5 a.milk b.milk c.milk \
 *   | ffmpeg -f rawvideo -pix_fmt rgba -s 1920x1080 -r 30 -i - -vf vflip ...
 *
 * Needs libprojectM 4.1.8 with projectm-4.1.8-offline-render.patch applied
 * (adds projectm_set_frame_time and projectm_opengl_render_frame_fbo).
 */
#define GL_SILENCE_DEPRECATION
#include <OpenGL/OpenGL.h>
#include <OpenGL/gl3.h>
#include <projectM-4/projectM.h>

#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define RATE 44100

static void die(const char *msg) {
    fprintf(stderr, "pm_render: %s\n", msg);
    exit(1);
}

static void on_switch_failed(const char *file, const char *message, void *user) {
    (void)user;
    fprintf(stderr, "pm_render: preset failed: %s: %s\n", file, message);
}

static void shell_quote(char *dst, size_t n, const char *src) {
    size_t j = 0;
    dst[j++] = '\'';
    for (const char *p = src; *p && j + 5 < n; p++) {
        if (*p == '\'') { memcpy(dst + j, "'\\''", 4); j += 4; }
        else dst[j++] = *p;
    }
    dst[j++] = '\'';
    dst[j] = 0;
}

int main(int argc, char **argv) {
    const char *audio = NULL, *textures = NULL;
    double start = 0, duration = 0, switch_every = 0, blend = 2.5;
    int width = 1280, height = 720, fps = 30, mesh_x = 128, mesh_y = 96;
    const char *presets[256];
    int npresets = 0;

    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "--audio") && i + 1 < argc) audio = argv[++i];
        else if (!strcmp(argv[i], "--start") && i + 1 < argc) start = atof(argv[++i]);
        else if (!strcmp(argv[i], "--duration") && i + 1 < argc) duration = atof(argv[++i]);
        else if (!strcmp(argv[i], "--size") && i + 1 < argc) sscanf(argv[++i], "%dx%d", &width, &height);
        else if (!strcmp(argv[i], "--fps") && i + 1 < argc) fps = atoi(argv[++i]);
        else if (!strcmp(argv[i], "--switch") && i + 1 < argc) switch_every = atof(argv[++i]);
        else if (!strcmp(argv[i], "--blend") && i + 1 < argc) blend = atof(argv[++i]);
        else if (!strcmp(argv[i], "--mesh") && i + 1 < argc) sscanf(argv[++i], "%dx%d", &mesh_x, &mesh_y);
        else if (!strcmp(argv[i], "--textures") && i + 1 < argc) textures = argv[++i];
        else if (argv[i][0] == '-') die("unknown option");
        else if (npresets < 256) presets[npresets++] = argv[i];
    }
    if (!audio || duration <= 0 || npresets == 0)
        die("usage: pm_render --audio FILE --duration SECONDS [--start S] [--size WxH] [--fps N] "
            "[--switch S] [--blend S] [--mesh WxH] [--textures DIR] preset.milk...");
    if (switch_every <= 0) switch_every = duration / npresets;

    /* Offscreen OpenGL 4.1 core context (no window). */
    CGLPixelFormatAttribute attrs[] = {
        kCGLPFAOpenGLProfile, (CGLPixelFormatAttribute)kCGLOGLPVersion_GL4_Core,
        kCGLPFAColorSize, (CGLPixelFormatAttribute)24,
        kCGLPFAAlphaSize, (CGLPixelFormatAttribute)8,
        kCGLPFAAccelerated, kCGLPFAAllowOfflineRenderers,
        (CGLPixelFormatAttribute)0};
    CGLPixelFormatObj pix;
    GLint npix;
    CGLContextObj ctx;
    if (CGLChoosePixelFormat(attrs, &pix, &npix) != kCGLNoError || !pix) die("no OpenGL 4 pixel format");
    if (CGLCreateContext(pix, NULL, &ctx) != kCGLNoError) die("can't create OpenGL context");
    CGLDestroyPixelFormat(pix);
    CGLSetCurrentContext(ctx);
    fprintf(stderr, "pm_render: %s, OpenGL %s\n", glGetString(GL_RENDERER), glGetString(GL_VERSION));

    /* Target framebuffer. */
    GLuint fbo, color;
    glGenFramebuffers(1, &fbo);
    glBindFramebuffer(GL_FRAMEBUFFER, fbo);
    glGenRenderbuffers(1, &color);
    glBindRenderbuffer(GL_RENDERBUFFER, color);
    glRenderbufferStorage(GL_RENDERBUFFER, GL_RGBA8, width, height);
    glFramebufferRenderbuffer(GL_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_RENDERBUFFER, color);
    if (glCheckFramebufferStatus(GL_FRAMEBUFFER) != GL_FRAMEBUFFER_COMPLETE) die("framebuffer incomplete");

    projectm_handle pm = projectm_create();
    if (!pm) die("projectm_create failed");
    projectm_set_window_size(pm, width, height);
    projectm_set_mesh_size(pm, mesh_x, mesh_y);
    projectm_set_fps(pm, fps);
    projectm_set_preset_locked(pm, true);       /* we switch presets ourselves */
    projectm_set_hard_cut_enabled(pm, false);
    projectm_set_preset_duration(pm, 1e9);
    projectm_set_soft_cut_duration(pm, blend);
    projectm_set_preset_switch_failed_event_callback(pm, on_switch_failed, NULL);
    if (textures) {
        const char *paths[] = {textures};
        projectm_set_texture_search_paths(pm, paths, 1);
    }

    /* Decode the audio section as 44.1 kHz stereo float. */
    char qaudio[4096], cmd[8192];
    shell_quote(qaudio, sizeof qaudio, audio);
    snprintf(cmd, sizeof cmd, "ffmpeg -v error -ss %.3f -t %.3f -i %s -f f32le -ac 2 -ar %d -",
             start, duration, qaudio, RATE);
    FILE *dec = popen(cmd, "r");
    if (!dec) die("can't run ffmpeg");

    long frames = lround(duration * fps);
    size_t frame_bytes = (size_t)width * height * 4;
    unsigned char *pixels = malloc(frame_bytes);
    float *pcm = malloc(sizeof(float) * 2 * (RATE / fps + 2));
    int current = -1;

    for (long f = 0; f < frames; f++) {
        double t = (double)f / fps;
        int want = (int)(t / switch_every);
        if (want >= npresets) want = npresets - 1;
        if (want != current) {
            projectm_load_preset_file(pm, presets[want], current >= 0);
            fprintf(stderr, "pm_render: %.2fs preset %s\n", t, presets[want]);
            current = want;
        }
        long s0 = lround(t * RATE), s1 = lround((double)(f + 1) / fps * RATE);
        size_t want_samples = (size_t)(s1 - s0);
        size_t got = fread(pcm, sizeof(float) * 2, want_samples, dec);
        if (got < want_samples) memset(pcm + 2 * got, 0, sizeof(float) * 2 * (want_samples - got));
        projectm_pcm_add_float(pm, pcm, (unsigned int)want_samples, PROJECTM_STEREO);

        projectm_set_frame_time(pm, t);
        glBindFramebuffer(GL_FRAMEBUFFER, fbo);
        glViewport(0, 0, width, height);
        glClearColor(0, 0, 0, 1);
        glClear(GL_COLOR_BUFFER_BIT);
        projectm_opengl_render_frame_fbo(pm, fbo);
        glBindFramebuffer(GL_READ_FRAMEBUFFER, fbo);
        glReadPixels(0, 0, width, height, GL_RGBA, GL_UNSIGNED_BYTE, pixels);
        if (fwrite(pixels, 1, frame_bytes, stdout) != frame_bytes) break; /* encoder went away */
        if (f % (fps * 5) == 0) fprintf(stderr, "pm_render: frame %ld/%ld\n", f, frames);
    }

    pclose(dec);
    projectm_destroy(pm);
    CGLSetCurrentContext(NULL);
    CGLDestroyContext(ctx);
    free(pixels);
    free(pcm);
    return 0;
}

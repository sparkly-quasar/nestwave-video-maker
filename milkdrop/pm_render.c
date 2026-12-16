/*
 * pm_render: render Milkdrop presets offline with libprojectM (macOS).
 *
 * Decodes the audio with ffmpeg, renders one video frame per 1/fps seconds of
 * audio with projectM in an offscreen OpenGL 4.1 core context, using the
 * video clock rather than the wall clock, and writes raw RGBA frames
 * (bottom-up rows) to stdout for ffmpeg to encode:
 *
 *   pm_render --audio set.wav --duration 20 --size 1920x1080 \
 *             --switch 30 --playlist presets.txt \
 *   | ffmpeg -f rawvideo -pix_fmt rgba -s 1920x1080 -framerate 30 -i - -vf vflip ...
 *
 * Presets are chosen on the set's own timeline: slot = (start + t) / switch,
 * so a preview starting at 45:00 shows the same preset the full render shows
 * at 45:00. A preset that fails to load or compile is skipped.
 *
 * Exit codes: 0 ok (also when the encoder stops reading early), 1 bad usage
 * or setup, 3 no preset could be loaded, 4 the audio couldn't be decoded.
 *
 * Needs libprojectM 4.1.8 with projectm-4.1.8-offline-render.patch applied
 * (adds projectm_set_frame_time and projectm_opengl_render_frame_fbo).
 * Licence: MIT (this file). libprojectM is LGPL-2.1.
 */
#define GL_SILENCE_DEPRECATION
#include <OpenGL/OpenGL.h>
#include <OpenGL/gl3.h>
#include <projectM-4/projectM.h>

#include <math.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define RATE 44100

static int g_failed;

static void die(int code, const char *msg) {
    fprintf(stderr, "pm_render: %s\n", msg);
    exit(code);
}

static void on_switch_failed(const char *file, const char *message, void *user) {
    (void)user;
    g_failed = 1;
    fprintf(stderr, "pm_render: skipped preset %s: %s\n", file ? file : "?", message ? message : "");
}

static void shell_quote(char *dst, size_t n, const char *src) {
    size_t j = 0;
    dst[j++] = '\'';
    for (const char *p = src; *p && j + 6 < n; p++) {
        if (*p == '\'') { memcpy(dst + j, "'\\''", 4); j += 4; }
        else dst[j++] = *p;
    }
    dst[j++] = '\'';
    dst[j] = 0;
}

typedef struct { char **items; int count, cap; } list_t;

static void list_add(list_t *l, const char *s) {
    if (l->count == l->cap) {
        l->cap = l->cap ? l->cap * 2 : 64;
        l->items = realloc(l->items, sizeof(char *) * (size_t)l->cap);
        if (!l->items) die(1, "out of memory");
    }
    l->items[l->count++] = strdup(s);
}

static void read_playlist(list_t *l, const char *path) {
    FILE *f = fopen(path, "r");
    if (!f) die(1, "can't read the playlist file");
    char line[4096];
    while (fgets(line, sizeof line, f)) {
        line[strcspn(line, "\r\n")] = 0;
        if (line[0]) list_add(l, line);
    }
    fclose(f);
}

/* Load the preset for `slot`, skipping ones that fail. Returns the index
 * loaded, or -1 if every preset failed. */
static int load_slot(projectm_handle pm, list_t *presets, long slot, int smooth) {
    for (int tries = 0; tries < presets->count; tries++) {
        int idx = (int)((slot + tries) % presets->count);
        g_failed = 0;
        projectm_load_preset_file(pm, presets->items[idx], smooth);
        if (!g_failed) return idx;
    }
    return -1;
}

int main(int argc, char **argv) {
    const char *audio = NULL, *textures = NULL, *ffmpeg = "ffmpeg";
    double start = 0, duration = 0, switch_every = 0, blend = 2.5;
    int width = 1280, height = 720, fps = 30, mesh_x = 64, mesh_y = 48;
    list_t presets = {0};

    for (int i = 1; i < argc; i++) {
        const char *a = argv[i];
        int more = i + 1 < argc;
        if (!strcmp(a, "--audio") && more) audio = argv[++i];
        else if (!strcmp(a, "--ffmpeg") && more) ffmpeg = argv[++i];
        else if (!strcmp(a, "--start") && more) start = atof(argv[++i]);
        else if (!strcmp(a, "--duration") && more) duration = atof(argv[++i]);
        else if (!strcmp(a, "--size") && more) sscanf(argv[++i], "%dx%d", &width, &height);
        else if (!strcmp(a, "--fps") && more) fps = atoi(argv[++i]);
        else if (!strcmp(a, "--switch") && more) switch_every = atof(argv[++i]);
        else if (!strcmp(a, "--blend") && more) blend = atof(argv[++i]);
        else if (!strcmp(a, "--mesh") && more) sscanf(argv[++i], "%dx%d", &mesh_x, &mesh_y);
        else if (!strcmp(a, "--textures") && more) textures = argv[++i];
        else if (!strcmp(a, "--playlist") && more) read_playlist(&presets, argv[++i]);
        else if (a[0] == '-' && a[1] == '-') die(1, "unknown option (see the usage in pm_render.c)");
        else list_add(&presets, a);
    }
    if (!audio || duration <= 0 || presets.count == 0 || width < 16 || height < 16 || fps < 1)
        die(1, "usage: pm_render --audio FILE --duration SECONDS [--start S] [--size WxH] [--fps N] "
               "[--switch S] [--blend S] [--mesh WxH] [--textures DIR] [--ffmpeg PATH] "
               "[--playlist FILE] [preset.milk...]");
    if (switch_every <= 0) switch_every = 30;
    if (blend < 0) blend = 0;
    if (blend > switch_every / 2) blend = switch_every / 2;

    /* The encoder may stop reading (preview length reached, cancel): treat a
     * closed pipe as "done", not as a crash. */
    signal(SIGPIPE, SIG_IGN);

    /* Offscreen OpenGL 4.1 core context: no window, no display needed. */
    CGLPixelFormatAttribute attrs[] = {
        kCGLPFAOpenGLProfile, (CGLPixelFormatAttribute)kCGLOGLPVersion_GL4_Core,
        kCGLPFAColorSize, (CGLPixelFormatAttribute)24,
        kCGLPFAAlphaSize, (CGLPixelFormatAttribute)8,
        kCGLPFAAccelerated, kCGLPFAAllowOfflineRenderers,
        (CGLPixelFormatAttribute)0};
    CGLPixelFormatObj pix = NULL;
    GLint npix = 0;
    CGLContextObj ctx;
    if (CGLChoosePixelFormat(attrs, &pix, &npix) != kCGLNoError || !pix) die(1, "no OpenGL 4.1 pixel format");
    if (CGLCreateContext(pix, NULL, &ctx) != kCGLNoError) die(1, "can't create an OpenGL context");
    CGLDestroyPixelFormat(pix);
    CGLSetCurrentContext(ctx);
    fprintf(stderr, "pm_render: %s, OpenGL %s, %d presets\n",
            glGetString(GL_RENDERER), glGetString(GL_VERSION), presets.count);

    GLuint fbo, color;
    glGenFramebuffers(1, &fbo);
    glBindFramebuffer(GL_FRAMEBUFFER, fbo);
    glGenRenderbuffers(1, &color);
    glBindRenderbuffer(GL_RENDERBUFFER, color);
    glRenderbufferStorage(GL_RENDERBUFFER, GL_RGBA8, width, height);
    glFramebufferRenderbuffer(GL_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_RENDERBUFFER, color);
    if (glCheckFramebufferStatus(GL_FRAMEBUFFER) != GL_FRAMEBUFFER_COMPLETE) die(1, "framebuffer incomplete");

    projectm_handle pm = projectm_create();
    if (!pm) die(1, "projectm_create failed");
    projectm_set_window_size(pm, (size_t)width, (size_t)height);
    projectm_set_mesh_size(pm, (size_t)mesh_x, (size_t)mesh_y);
    projectm_set_fps(pm, fps);
    projectm_set_preset_locked(pm, true); /* we switch presets ourselves */
    projectm_set_hard_cut_enabled(pm, false);
    projectm_set_preset_duration(pm, 1e9);
    projectm_set_soft_cut_duration(pm, blend);
    projectm_set_preset_switch_failed_event_callback(pm, on_switch_failed, NULL);
    if (textures) {
        const char *paths[] = {textures};
        projectm_set_texture_search_paths(pm, paths, 1);
    }

    char qaudio[8192], qffmpeg[4096], cmd[16384];
    shell_quote(qaudio, sizeof qaudio, audio);
    shell_quote(qffmpeg, sizeof qffmpeg, ffmpeg);
    snprintf(cmd, sizeof cmd, "%s -nostdin -v error -ss %.3f -t %.3f -i %s -vn -f f32le -ac 2 -ar %d -",
             qffmpeg, start, duration, qaudio, RATE);
    FILE *dec = popen(cmd, "r");
    if (!dec) die(1, "can't run ffmpeg to decode the audio");

    long frames = lround(duration * fps);
    size_t frame_bytes = (size_t)width * (size_t)height * 4;
    unsigned char *pixels = malloc(frame_bytes);
    float *pcm = malloc(sizeof(float) * 2 * (size_t)(RATE / fps + 2));
    if (!pixels || !pcm) die(1, "out of memory");
    long slot = -1, decoded = 0;
    int stopped_early = 0, loaded_any = 0;

    for (long f = 0; f < frames; f++) {
        double t = (double)f / fps;
        long want = (long)floor((start + t) / switch_every + 1e-9);
        if (want != slot) {
            int idx = load_slot(pm, &presets, want, loaded_any);
            if (idx < 0 && !loaded_any) {
                pclose(dec);
                die(3, "none of the presets could be loaded");
            }
            if (idx >= 0) {
                loaded_any = 1;
                fprintf(stderr, "pm_render: %.2fs preset %s\n", start + t, presets.items[idx]);
            }
            slot = want;
        }
        long s0 = lround(t * RATE), s1 = lround((double)(f + 1) / fps * RATE);
        size_t want_samples = (size_t)(s1 - s0);
        size_t got = fread(pcm, sizeof(float) * 2, want_samples, dec);
        decoded += (long)got;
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
        if (fwrite(pixels, 1, frame_bytes, stdout) != frame_bytes || fflush(stdout) != 0) {
            stopped_early = 1; /* the encoder went away */
            break;
        }
    }

    int status = pclose(dec);
    projectm_destroy(pm);
    CGLSetCurrentContext(NULL);
    CGLDestroyContext(ctx);
    free(pixels);
    free(pcm);
    if (!stopped_early && (decoded == 0 || status != 0)) die(4, "ffmpeg couldn't decode the audio");
    return 0;
}

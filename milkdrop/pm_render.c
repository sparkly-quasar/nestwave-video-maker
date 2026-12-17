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
 * at 45:00. A preset that fails to load or compile is skipped. A preset whose
 * picture is one flat colour, or all but black, for nearly all of SOLID_SECONDS
 * (a strobe that sits on black between rare flashes counts) is swapped, for the rest of its
 * slot, for one from further along the playlist (not one the next slots play).
 *
 * --benchmark instead times each preset at --size with a fixed test signal
 * (no audio file needed) and prints one line per preset to stdout:
 * "<ms per frame>\t<path>", or "fail\t<path>" if it didn't load. Timing stops
 * early once a preset is clearly slower than --max-ms per frame.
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
#include <time.h>
#include <unistd.h>

#define RATE 44100

static int g_failed;
/* Frames, and --benchmark results, go here: the stdout we were started with.
 * Our own stdout is pointed at stderr, because projectM's shader translator
 * prints compile errors to stdout ("Undeclared identifier 'sampler_rand00'").
 * In the frame stream those bytes shifted every later frame by a few bytes,
 * so ffmpeg read the colour channels out of step and the alpha channel (always
 * full) showed up as solid green, then red or blue, for the rest of the set. */
static FILE *g_out;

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

/* Load the preset at playlist index `first`, or the next one that loads.
 * Returns the index loaded, or -1 if every preset failed. */
static int load_from(projectm_handle pm, list_t *presets, long first, int smooth) {
    for (int tries = 0; tries < presets->count; tries++) {
        int idx = (int)((first + tries) % presets->count);
        g_failed = 0;
        projectm_load_preset_file(pm, presets->items[idx], smooth);
        if (!g_failed) return idx;
    }
    return -1;
}

#define SOLID_SECONDS 3.0  /* a flat picture this long means the preset is stuck... */
#define SOLID_SHARE 0.9    /* ...counting it as flat if this share of those frames are */
#define SOLID_SD 8.0       /* "flat": every channel's spread is below this (0-255), */
#define DARK_MEAN 3.0      /* or the picture is this dark on average: >99% black */
#define MAX_REPLACEMENTS 8 /* per slot, so a playlist of flat presets can't loop */

/* One flat colour (on a 48x27 grid), or nearly all black (every 4th pixel,
 * so thin lines count)? */
static int is_flat(const unsigned char *px, int width, int height) {
    double lit = 0;
    long seen = 0;
    for (int y = 0; y < height; y += 4) {
        const unsigned char *row = px + (size_t)y * (size_t)width * 4;
        for (int x = 0; x < width; x += 4, seen++) lit += row[x * 4] + row[x * 4 + 1] + row[x * 4 + 2];
    }
    if (lit / (3.0 * (double)seen) < DARK_MEAN) return 1;

    double sum[3] = {0}, sq[3] = {0};
    int n = 0;
    for (int gy = 0; gy < 27; gy++) {
        int y = (int)((gy + 0.5) * height / 27);
        for (int gx = 0; gx < 48; gx++) {
            const unsigned char *p = px + ((size_t)y * (size_t)width + (size_t)((gx + 0.5) * width / 48)) * 4;
            for (int ch = 0; ch < 3; ch++) {
                sum[ch] += p[ch];
                sq[ch] += (double)p[ch] * p[ch];
            }
            n++;
        }
    }
    for (int ch = 0; ch < 3; ch++) {
        double m = sum[ch] / n;
        if (sq[ch] / n - m * m >= SOLID_SD * SOLID_SD) return 0;
    }
    return 1;
}

static double now_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return ts.tv_sec * 1000.0 + ts.tv_nsec / 1e6;
}

/* A fixed, music-like test signal for --benchmark: a kick on every beat at
 * 125 bpm, a bass note and some noise, so audio-reactive presets do work. */
static void test_signal(float *pcm, long first_sample, size_t n) {
    static unsigned int seed = 12345;
    for (size_t i = 0; i < n; i++) {
        double t = (double)(first_sample + (long)i) / RATE;
        double beat = fmod(t, 0.48);
        double kick = exp(-beat * 18) * sin(2 * M_PI * (50 + 90 * exp(-beat * 30)) * beat);
        double bass = 0.3 * sin(2 * M_PI * 55 * t);
        seed = seed * 1103515245u + 12345u;
        double noise = 0.15 * ((double)(seed >> 8 & 0xffff) / 32768.0 - 1.0);
        pcm[2 * i] = (float)(0.6 * kick + bass + noise);
        pcm[2 * i + 1] = (float)(0.6 * kick + bass - noise);
    }
}

static void render_one(projectm_handle pm, GLuint fbo, int width, int height, double t) {
    projectm_set_frame_time(pm, t);
    glBindFramebuffer(GL_FRAMEBUFFER, fbo);
    glViewport(0, 0, width, height);
    glClearColor(0, 0, 0, 1);
    glClear(GL_COLOR_BUFFER_BIT);
    projectm_opengl_render_frame_fbo(pm, fbo);
}

/* Time every preset; see --benchmark above. */
static int benchmark(projectm_handle pm, GLuint fbo, list_t *presets, int width, int height, int fps,
                     int frames, double max_ms) {
    const int warmup = 3; /* the first frames compile shaders */
    size_t chunk = (size_t)(RATE / fps);
    float *pcm = malloc(sizeof(float) * 2 * chunk);
    if (!pcm) die(1, "out of memory");
    long sample = 0;
    double t = 0;
    for (int p = 0; p < presets->count; p++) {
        g_failed = 0;
        projectm_load_preset_file(pm, presets->items[p], false);
        if (g_failed) {
            fprintf(g_out, "fail\t%s\n", presets->items[p]);
            fflush(g_out);
            continue;
        }
        double began = 0, spent = 0;
        int timed = 0;
        for (int f = 0; f < warmup + frames; f++) {
            test_signal(pcm, sample, chunk);
            sample += (long)chunk;
            projectm_pcm_add_float(pm, pcm, (unsigned int)chunk, PROJECTM_STEREO);
            if (f == warmup) {
                glFinish();
                began = now_ms();
            }
            render_one(pm, fbo, width, height, t);
            t += 1.0 / fps;
            if (f >= warmup) {
                glFinish();
                timed++;
                spent = now_ms() - began;
                if (spent > max_ms * frames) break; /* clearly too slow already */
            }
        }
        if (fprintf(g_out, "%.2f\t%s\n", spent / timed, presets->items[p]) < 0 || fflush(g_out) != 0) break;
    }
    free(pcm);
    return 0;
}

int main(int argc, char **argv) {
    const char *audio = NULL, *textures = NULL, *ffmpeg = "ffmpeg";
    double start = 0, duration = 0, switch_every = 0, blend = 2.5;
    int width = 1280, height = 720, fps = 30, mesh_x = 64, mesh_y = 48;
    list_t presets = {0};
    int bench = 0, bench_frames = 20;
    double max_ms = 1e9;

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
        else if (!strcmp(a, "--benchmark")) bench = 1;
        else if (!strcmp(a, "--frames") && more) bench_frames = atoi(argv[++i]);
        else if (!strcmp(a, "--max-ms") && more) max_ms = atof(argv[++i]);
        else if (a[0] == '-' && a[1] == '-') die(1, "unknown option (see the usage in pm_render.c)");
        else list_add(&presets, a);
    }
    if ((!bench && (!audio || duration <= 0)) || presets.count == 0 || width < 16 || height < 16 || fps < 1
        || bench_frames < 1)
        die(1, "usage: pm_render --audio FILE --duration SECONDS [--start S] [--size WxH] [--fps N] "
               "[--switch S] [--blend S] [--mesh WxH] [--textures DIR] [--ffmpeg PATH] "
               "[--playlist FILE] [preset.milk...]\n"
               "       pm_render --benchmark [--size WxH] [--fps N] [--mesh WxH] [--frames N] "
               "[--max-ms MS] [--textures DIR] [--playlist FILE] [preset.milk...]");
    if (switch_every <= 0) switch_every = 30;
    if (blend < 0) blend = 0;
    if (blend > switch_every / 2) blend = switch_every / 2;

    /* The encoder may stop reading (preview length reached, cancel): treat a
     * closed pipe as "done", not as a crash. */
    signal(SIGPIPE, SIG_IGN);

    int out_fd = dup(STDOUT_FILENO);
    g_out = out_fd >= 0 ? fdopen(out_fd, "wb") : NULL;
    if (!g_out || dup2(STDERR_FILENO, STDOUT_FILENO) < 0) die(1, "can't set up the output");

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

    if (bench) {
        int rc = benchmark(pm, fbo, &presets, width, height, fps, bench_frames, max_ms);
        projectm_destroy(pm);
        CGLSetCurrentContext(NULL);
        CGLDestroyContext(ctx);
        return rc;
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
    int stopped_early = 0, loaded_any = 0, replacements = 0;
    /* The last SOLID_SECONDS of frames: flat or not. */
    int window = (int)lround(SOLID_SECONDS * fps), seen = 0, flat_count = 0;
    unsigned char *flat = calloc((size_t)window, 1);
    if (!flat) die(1, "out of memory");
    /* Replacements are spread out along the playlist, so none is a preset the
     * next few slots will play (with only a few presets, they take turns). */
    int step = presets.count / (MAX_REPLACEMENTS + 2) > 1 ? presets.count / (MAX_REPLACEMENTS + 2) : 1;

    for (long f = 0; f < frames; f++) {
        double t = (double)f / fps;
        long want = (long)floor((start + t) / switch_every + 1e-9);
        int idx = -1, load = 0;
        if (want != slot) {
            idx = load_from(pm, &presets, want % presets.count, loaded_any);
            load = 1;
            slot = want;
            replacements = 0;
            seen = flat_count = 0;
            memset(flat, 0, (size_t)window);
        } else if (seen >= window && flat_count >= SOLID_SHARE * window && replacements < MAX_REPLACEMENTS
                   && presets.count > 1) {
            /* Stuck on one flat colour: cross-fade to another preset. */
            replacements++;
            idx = load_from(pm, &presets, (slot + (long)replacements * step) % presets.count, 1);
            load = 1;
            seen = flat_count = 0;
            memset(flat, 0, (size_t)window);
        }
        if (load) {
            if (idx < 0 && !loaded_any) {
                pclose(dec);
                die(3, "none of the presets could be loaded");
            }
            if (idx >= 0) {
                loaded_any = 1;
                fprintf(stderr, "pm_render: %.2fs preset %s\n", start + t, presets.items[idx]);
            }
        }
        long s0 = lround(t * RATE), s1 = lround((double)(f + 1) / fps * RATE);
        size_t want_samples = (size_t)(s1 - s0);
        size_t got = fread(pcm, sizeof(float) * 2, want_samples, dec);
        decoded += (long)got;
        if (got < want_samples) memset(pcm + 2 * got, 0, sizeof(float) * 2 * (want_samples - got));
        projectm_pcm_add_float(pm, pcm, (unsigned int)want_samples, PROJECTM_STEREO);

        render_one(pm, fbo, width, height, t);
        glBindFramebuffer(GL_READ_FRAMEBUFFER, fbo);
        glReadPixels(0, 0, width, height, GL_RGBA, GL_UNSIGNED_BYTE, pixels);
        int slot_in_window = seen % window, now_flat = is_flat(pixels, width, height);
        flat_count += now_flat - flat[slot_in_window];
        flat[slot_in_window] = (unsigned char)now_flat;
        seen++;
        if (fwrite(pixels, 1, frame_bytes, g_out) != frame_bytes || fflush(g_out) != 0) {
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
    free(flat);
    if (!stopped_early && (decoded == 0 || status != 0)) die(4, "ffmpeg couldn't decode the audio");
    return 0;
}

/*
 * Shared by pm_render (offline renders) and pm_live (live mode): the preset
 * playlist, loading a preset (skipping ones that fail), and the test for a
 * picture stuck on one flat colour.
 * Licence: MIT (this file).
 */
#ifndef PM_COMMON_H
#define PM_COMMON_H

#include <projectM-4/projectM.h>

#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define RATE 44100 /* audio fed to projectM, stereo float */

static const char *g_prog = "pm_render"; /* for messages */
static int g_failed;

static void die(int code, const char *msg) {
    fprintf(stderr, "%s: %s\n", g_prog, msg);
    exit(code);
}

static void on_switch_failed(const char *file, const char *message, void *user) {
    (void)user;
    g_failed = 1;
    fprintf(stderr, "%s: skipped preset %s: %s\n", g_prog, file ? file : "?", message ? message : "");
}

typedef struct { char **items; int count, cap; } list_t;

static void list_add(list_t *l, const char *s) {
    if (l->count == l->cap) {
        l->cap = l->cap ? l->cap * 2 : 64;
        l->items = (char **)realloc(l->items, sizeof(char *) * (size_t)l->cap);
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
        int idx = (int)(((first + tries) % presets->count + presets->count) % presets->count);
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
 * so thin lines count)? `px` is RGBA, `width` x `height`. */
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

#endif

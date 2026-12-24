/*
 * pm_live: play Milkdrop presets live, in a window, to whatever the Mac is
 * playing (or to an audio input), and log which presets were shown (macOS).
 *
 *   pm_live --playlist presets.txt --switch 30 --log "Live 2026-12-17 21.30.txt" \
 *           [--audio system|test|silent|DEVICE-UID] [--audio-name NAME] \
 *           [--presets-dir DIR] [--blend S] [--skip-slow] [--favorites FILE] [--flash-rate R]
 *           [--quality standard|airplay|full] [--textures DIR] [--icon FILE]
 *   pm_live --list-inputs           one "UID<tab>name" line per audio input, on stdout
 *   pm_live --simulate SECONDS ...  no window or sound: render offscreen with a
 *                                   test signal on a simulated clock (for tests);
 *                                   --keys "2=n,3.5=m" presses keys at those times
 *
 * "system" (the default) records what every app is playing with a Core Audio
 * process tap (macOS 14.2 or later), which asks for permission once. Presets
 * play in playlist order, --switch seconds each, cross-fading. Keys: Space or
 * Right next, Left back, L lock, M favourite (or not: saved to --favorites,
 * one path per line), F full screen, Q quality, N names, H help. --flash-rate limits
 * flashing (see pm_flash.h).
 * A preset that sits on one flat colour, or on black, for 3 seconds while
 * there's sound (after its cross-fade in) is skipped; with --skip-slow so is one that draws at under 30
 * frames a second. Each preset shown goes in the --log file as it happens
 * (clock time, time into the session, name) and on stderr as
 * "pm_live: 12.00s preset PATH".
 *
 * Exit codes: 0 ok, 1 bad usage or setup, 3 no preset could be loaded,
 * 5 the audio couldn't be captured.
 * Licence: MIT (this file). libprojectM is LGPL-2.1.
 */
#define GL_SILENCE_DEPRECATION
#import <Cocoa/Cocoa.h>
#import <CoreAudio/AudioHardwareTapping.h>
#import <CoreAudio/CATapDescription.h>
#import <CoreAudio/CoreAudio.h>
#import <OpenGL/OpenGL.h>
#import <OpenGL/gl3.h>

#include <projectM-4/projectM.h>
#include "pm_common.h"
#include "pm_flash.h"

#include <signal.h>
#include <stdatomic.h>
#include <time.h>

#define CHECK_WIDTH 1920    /* widest frame read back for the flat check */
#define SAMPLE_EVERY 0.25 /* seconds between picture checks */
#define WINDOW_SAMPLES ((int)(SOLID_SECONDS / SAMPLE_EVERY + 0.5))
#define SILENCE_RMS 0.002 /* about -54 dBFS */
#define SLOW_FPS 30.0
#define SLOW_FROM 4.0 /* seconds after a switch: past the cross-fade and shader compiles */
#define SLOW_FOR 3.0
#define NO_SOUND_HINT 8.0 /* seconds of silence at the start before saying so */
#define HISTORY 512

/* ---- audio: a single-producer, single-consumer ring of stereo frames ---- */

#define RING_FRAMES 65536 /* power of two, ~1.4 s at 48 kHz */
static float g_ring[RING_FRAMES * 2];
static _Atomic unsigned long g_ring_w, g_ring_r;

static void ring_push(const float *left, const float *right, int stride, size_t n) {
    unsigned long w = atomic_load_explicit(&g_ring_w, memory_order_relaxed);
    unsigned long r = atomic_load_explicit(&g_ring_r, memory_order_acquire);
    if (w - r + n > RING_FRAMES) return; /* the window isn't drawing: drop */
    for (size_t i = 0; i < n; i++) {
        size_t at = (size_t)((w + i) & (RING_FRAMES - 1)) * 2;
        g_ring[at] = left[i * (size_t)stride];
        g_ring[at + 1] = right[i * (size_t)stride];
    }
    atomic_store_explicit(&g_ring_w, w + n, memory_order_release);
}

/* Up to `max` frames from the ring into `out`, skipping a backlog older than
 * a fifth of a second. */
static size_t ring_pull(float *out, size_t max) {
    unsigned long w = atomic_load_explicit(&g_ring_w, memory_order_acquire);
    unsigned long r = atomic_load_explicit(&g_ring_r, memory_order_relaxed);
    if (w - r > 9600) r = w - 9600;
    size_t n = (size_t)(w - r) < max ? (size_t)(w - r) : max;
    for (size_t i = 0; i < n; i++) {
        size_t at = (size_t)((r + i) & (RING_FRAMES - 1)) * 2;
        out[2 * i] = g_ring[at];
        out[2 * i + 1] = g_ring[at + 1];
    }
    atomic_store_explicit(&g_ring_r, r + n, memory_order_release);
    return n;
}

typedef struct {
    AudioObjectID device, tap; /* device: the input, or our private aggregate around the tap */
    AudioDeviceIOProcID proc;
    UInt32 skip_buffers;       /* the aggregate's own sub-device inputs, before the tap's */
    int own_device;
} capture_t;

static capture_t g_capture;

static OSStatus get_prop(AudioObjectID obj, AudioObjectPropertySelector sel, AudioObjectPropertyScope scope,
                         UInt32 *size, void *data) {
    AudioObjectPropertyAddress a = {sel, scope, kAudioObjectPropertyElementMain};
    return AudioObjectGetPropertyData(obj, &a, 0, NULL, size, data);
}

static NSString *device_string(AudioObjectID dev, AudioObjectPropertySelector sel) {
    CFStringRef s = NULL;
    UInt32 size = sizeof s;
    if (get_prop(dev, sel, kAudioObjectPropertyScopeGlobal, &size, &s) != noErr || !s) return nil;
    return (__bridge_transfer NSString *)s;
}

static UInt32 input_channels(AudioObjectID dev) {
    AudioObjectPropertyAddress a = {kAudioDevicePropertyStreamConfiguration, kAudioObjectPropertyScopeInput,
                                    kAudioObjectPropertyElementMain};
    UInt32 size = 0;
    if (AudioObjectGetPropertyDataSize(dev, &a, 0, NULL, &size) != noErr || size == 0) return 0;
    AudioBufferList *list = malloc(size);
    UInt32 channels = 0;
    if (list && AudioObjectGetPropertyData(dev, &a, 0, NULL, &size, list) == noErr)
        for (UInt32 i = 0; i < list->mNumberBuffers; i++) channels += list->mBuffers[i].mNumberChannels;
    free(list);
    return channels;
}

static UInt32 input_streams(AudioObjectID dev) {
    AudioObjectPropertyAddress a = {kAudioDevicePropertyStreams, kAudioObjectPropertyScopeInput,
                                    kAudioObjectPropertyElementMain};
    UInt32 size = 0;
    if (AudioObjectGetPropertyDataSize(dev, &a, 0, NULL, &size) != noErr) return 0;
    return size / sizeof(AudioStreamID);
}

static NSArray<NSNumber *> *all_devices(void) {
    AudioObjectPropertyAddress a = {kAudioHardwarePropertyDevices, kAudioObjectPropertyScopeGlobal,
                                    kAudioObjectPropertyElementMain};
    UInt32 size = 0;
    if (AudioObjectGetPropertyDataSize(kAudioObjectSystemObject, &a, 0, NULL, &size) != noErr) return @[];
    UInt32 n = size / sizeof(AudioObjectID);
    AudioObjectID *ids = calloc(n ? n : 1, sizeof(AudioObjectID));
    NSMutableArray *out = [NSMutableArray array];
    if (ids && AudioObjectGetPropertyData(kAudioObjectSystemObject, &a, 0, NULL, &size, ids) == noErr)
        for (UInt32 i = 0; i < size / sizeof(AudioObjectID); i++) [out addObject:@(ids[i])];
    free(ids);
    return out;
}

static void list_inputs(void) {
    for (NSNumber *d in all_devices()) {
        AudioObjectID dev = d.unsignedIntValue;
        if (input_channels(dev) == 0) continue;
        NSString *uid = device_string(dev, kAudioDevicePropertyDeviceUID);
        NSString *name = device_string(dev, kAudioObjectPropertyName);
        if (!uid.length) continue;
        name = [[name ?: uid stringByReplacingOccurrencesOfString:@"\t" withString:@" "]
            stringByReplacingOccurrencesOfString:@"\n" withString:@" "];
        printf("%s\t%s\n", uid.UTF8String, name.UTF8String);
    }
}

/* The IO thread: the first two channels after `skip_buffers` go in the ring
 * (one channel twice if that's all there is). Core Audio hands IOProcs 32-bit
 * float samples. */
static void on_audio(const AudioBufferList *in, UInt32 skip) {
    if (!in || in->mNumberBuffers <= skip) return;
    const AudioBuffer *b0 = &in->mBuffers[skip];
    if (!b0->mData || b0->mNumberChannels == 0) return;
    size_t frames = b0->mDataByteSize / (sizeof(float) * b0->mNumberChannels);
    const float *left = b0->mData, *right = left;
    int stride = (int)b0->mNumberChannels;
    if (b0->mNumberChannels >= 2) right = left + 1;
    else if (in->mNumberBuffers > skip + 1 && in->mBuffers[skip + 1].mData
             && in->mBuffers[skip + 1].mNumberChannels == 1
             && in->mBuffers[skip + 1].mDataByteSize >= frames * sizeof(float))
        right = in->mBuffers[skip + 1].mData;
    ring_push(left, right, stride, frames);
}

static int start_io(capture_t *c) {
    UInt32 skip = c->skip_buffers;
    if (AudioDeviceCreateIOProcIDWithBlock(&c->proc, c->device, NULL,
            ^(const AudioTimeStamp *now, const AudioBufferList *in, const AudioTimeStamp *in_time,
              AudioBufferList *out, const AudioTimeStamp *out_time) {
                (void)now; (void)in_time; (void)out; (void)out_time;
                on_audio(in, skip);
            }) != noErr)
        return 0;
    return AudioDeviceStart(c->device, c->proc) == noErr;
}

static void stop_capture(capture_t *c) {
    if (c->proc) {
        AudioDeviceStop(c->device, c->proc);
        AudioDeviceDestroyIOProcID(c->device, c->proc);
        c->proc = NULL;
    }
    if (c->own_device && c->device) AudioHardwareDestroyAggregateDevice(c->device);
    c->device = 0;
    c->own_device = 0;
    if (@available(macOS 14.2, *)) {
        if (c->tap) AudioHardwareDestroyProcessTap(c->tap);
    }
    c->tap = 0;
}

/* Everything the Mac plays, through a private process tap. */
static int start_system_capture(capture_t *c, char *err, size_t errn) {
    if (@available(macOS 14.2, *)) {
        CATapDescription *desc = [[CATapDescription alloc] initStereoGlobalTapButExcludeProcesses:@[]];
        desc.name = @"Nestwave Live";
        desc.privateTap = YES;
        desc.muteBehavior = CATapUnmuted;
        if (AudioHardwareCreateProcessTap(desc, &c->tap) != noErr) {
            snprintf(err, errn, "couldn't tap the computer's audio");
            return 0;
        }
        NSString *tap_uid = device_string(c->tap, kAudioTapPropertyUID);
        AudioObjectID out = 0;
        UInt32 size = sizeof out;
        get_prop(kAudioObjectSystemObject, kAudioHardwarePropertyDefaultOutputDevice,
                 kAudioObjectPropertyScopeGlobal, &size, &out);
        NSString *out_uid = out ? device_string(out, kAudioDevicePropertyDeviceUID) : nil;
        if (!tap_uid || !out_uid) {
            snprintf(err, errn, "no audio output device to tap");
            stop_capture(c);
            return 0;
        }
        NSDictionary *agg = @{
            @kAudioAggregateDeviceNameKey: @"Nestwave Live",
            @kAudioAggregateDeviceUIDKey: [NSUUID UUID].UUIDString,
            @kAudioAggregateDeviceMainSubDeviceKey: out_uid,
            @kAudioAggregateDeviceIsPrivateKey: @YES,
            @kAudioAggregateDeviceIsStackedKey: @NO,
            @kAudioAggregateDeviceTapAutoStartKey: @YES,
            @kAudioAggregateDeviceSubDeviceListKey: @[ @{@kAudioSubDeviceUIDKey: out_uid} ],
            @kAudioAggregateDeviceTapListKey: @[ @{@kAudioSubTapUIDKey: tap_uid,
                                                   @kAudioSubTapDriftCompensationKey: @YES} ],
        };
        if (AudioHardwareCreateAggregateDevice((__bridge CFDictionaryRef)agg, &c->device) != noErr) {
            snprintf(err, errn, "couldn't set up the audio tap");
            stop_capture(c);
            return 0;
        }
        c->own_device = 1;
        c->skip_buffers = input_streams(out); /* an interface's own inputs come before the tap */
        if (!start_io(c)) {
            snprintf(err, errn, "couldn't start recording the computer's audio");
            stop_capture(c);
            return 0;
        }
        return 1;
    }
    snprintf(err, errn, "recording the computer's audio needs macOS 14.2 or later; choose an audio input instead");
    return 0;
}

static int start_input_capture(capture_t *c, const char *uid, char *err, size_t errn) {
    for (NSNumber *d in all_devices()) {
        if ([device_string(d.unsignedIntValue, kAudioDevicePropertyDeviceUID) isEqualToString:@(uid)]
            && input_channels(d.unsignedIntValue) > 0) {
            c->device = d.unsignedIntValue;
            if (start_io(c)) return 1;
            snprintf(err, errn, "couldn't start recording from that audio input");
            stop_capture(c);
            return 0;
        }
    }
    snprintf(err, errn, "that audio input isn't connected");
    return 0;
}

/* ---- the live session: presets, checks and the log ---- */

typedef enum { SRC_CAPTURE, SRC_TEST, SRC_SILENT } source_t;

/* --quality, or Q in the window. Standard draws one pixel per point, 60 times
 * a second. AirPlay sends a screen as video at a fixed rate (about 8 Mbit/s,
 * 1080p), far too little for Milkdrop at 60 frames a second, so "airplay"
 * draws 30 and each frame gets twice the data. "full" draws every pixel of a
 * Retina or 4K screen: up to four times the work. */
typedef enum { Q_STANDARD, Q_AIRPLAY, Q_FULL, Q_COUNT } quality_t;
static const char *const kQualityArgs[Q_COUNT] = {"standard", "airplay", "full"};
static const char *const kQualityNames[Q_COUNT] = {"Standard", "Best for AirPlay", "Full resolution"};
static int quality_fps(int q) { return q == Q_AIRPLAY ? 30 : 60; }

typedef struct {
    projectm_handle pm;
    list_t presets, favs, added; /* favourites (full paths); those added this session (names) */
    const char *fav_path;        /* where favourites are saved, or NULL */
    double flash_rate;           /* > 0: limit flashing (pm_flash.h) */
    flash_t fl;
    int fl_ready;
    double prev_frame_t;
    const char *presets_dir;
    double switch_every, blend;
    int skip_slow, show_names;
    int quality;             /* a quality_t: how big and how often frames are drawn */
    GLuint small_fbo, small_tex; /* for the flat check on big pictures */
    source_t source;
    FILE *log;
    time_t started;          /* wall clock at t = 0 */
    int idx;                 /* preset playing, -1 none yet */
    double loaded_at, settled_at; /* settled: the cross-fade into it is over */
    int locked, shown;
    int history[HISTORY], hist_n;
    double next_check;
    int win_seen, win_flat;
    unsigned char win[64];
    long frames_since;       /* for the speed check */
    int speed_checked;
    double heard_at;         /* last time there was sound; -1 never */
    long test_sample;
    int width, height;
    unsigned char *pixels;
    size_t pixels_cap;
    float *pcm;
    size_t pcm_cap;
    double last_t;
    void (*on_change)(const char *name, const char *note); /* the window's title and overlay */
} live_t;

static const char *short_name(const live_t *L, const char *path) {
    size_t n = L->presets_dir ? strlen(L->presets_dir) : 0;
    if (n && !strncmp(path, L->presets_dir, n) && path[n] == '/') return path + n + 1;
    return path;
}

static void hms(char *buf, size_t n, double seconds) {
    long s = (long)floor(seconds < 0 ? 0 : seconds); /* like the clock column */
    snprintf(buf, n, "%ld:%02ld:%02ld", s / 3600, s / 60 % 60, s % 60);
}

static void clock_at(char *buf, size_t n, const live_t *L, double t) {
    time_t when = L->started + (time_t)floor(t);
    struct tm tm;
    localtime_r(&when, &tm);
    strftime(buf, n, "%H:%M:%S", &tm);
}

static void log_line(live_t *L, double t, const char *text, const char *note) {
    if (!L->log) return;
    char clock[16], at[16];
    clock_at(clock, sizeof clock, L, t);
    hms(at, sizeof at, t);
    fprintf(L->log, "%s  %8s  %s%s%s\n", clock, at, text, note ? "  " : "", note ? note : "");
    fflush(L->log);
}

static void reset_checks(live_t *L, double t) {
    L->win_seen = L->win_flat = 0;
    memset(L->win, 0, sizeof L->win);
    L->next_check = t + SAMPLE_EVERY;
    L->frames_since = 0;
    L->speed_checked = 0;
}

/* Play the preset at playlist index `from` (or the next one that loads). */
static int live_play(live_t *L, long from, double t, const char *note, int remember) {
    int smooth = L->idx >= 0;
    int idx = load_from(L->pm, &L->presets, from, smooth);
    if (idx < 0) return -1;
    L->idx = idx;
    L->loaded_at = t;
    L->settled_at = t + (smooth ? L->blend : 0);
    L->shown++;
    reset_checks(L, t);
    if (remember) {
        if (L->hist_n == HISTORY) {
            memmove(L->history, L->history + 1, sizeof(int) * (HISTORY - 1));
            L->hist_n--;
        }
        L->history[L->hist_n++] = idx;
    }
    const char *name = short_name(L, L->presets.items[idx]);
    log_line(L, t, name, note);
    fprintf(stderr, "pm_live: %.2fs preset %s\n", t, L->presets.items[idx]);
    if (L->on_change) L->on_change(name, note);
    return idx;
}

static int list_find(const list_t *l, const char *s) {
    for (int i = 0; i < l->count; i++)
        if (!strcmp(l->items[i], s)) return i;
    return -1;
}

static void list_remove(list_t *l, int at) {
    free(l->items[at]);
    memmove(l->items + at, l->items + at + 1, sizeof(char *) * (size_t)(l->count - at - 1));
    l->count--;
}

static int is_favourite(const live_t *L) {
    return L->idx >= 0 && list_find(&L->favs, L->presets.items[L->idx]) >= 0;
}

/* Favourites: one full preset path per line. Written whole, through a
 * temporary file, so the app never reads half a list. */
static void favs_load(live_t *L) {
    FILE *f = L->fav_path ? fopen(L->fav_path, "r") : NULL;
    if (!f) return;
    char line[4096];
    while (fgets(line, sizeof line, f)) {
        line[strcspn(line, "\r\n")] = 0;
        if (line[0] && list_find(&L->favs, line) < 0) list_add(&L->favs, line);
    }
    fclose(f);
}

static void favs_save(live_t *L) {
    if (!L->fav_path) return;
    char tmp[4200];
    snprintf(tmp, sizeof tmp, "%s.tmp", L->fav_path);
    FILE *f = fopen(tmp, "w");
    if (!f) {
        fprintf(stderr, "pm_live: can't save favourites\n");
        return;
    }
    for (int i = 0; i < L->favs.count; i++) fprintf(f, "%s\n", L->favs.items[i]);
    if (fclose(f) != 0 || rename(tmp, L->fav_path) != 0) fprintf(stderr, "pm_live: can't save favourites\n");
}

static void live_key(live_t *L, char key, double t) {
    switch (key) {
    case 'n':
        live_play(L, L->idx + 1, t, "(next)", 1);
        break;
    case 'p':
        if (L->hist_n >= 2) {
            L->hist_n--;
            live_play(L, L->history[L->hist_n - 1], t, "(back)", 0);
        }
        break;
    case 'l':
        L->locked = !L->locked;
        if (!L->locked) L->loaded_at = t; /* a full turn from now */
        reset_checks(L, t);
        log_line(L, t, L->locked ? "Locked on this preset" : "Unlocked", NULL);
        break;
    case 'm': { /* favourite, or not */
        const char *path = L->presets.items[L->idx], *name = short_name(L, path);
        int at = list_find(&L->favs, path), added = list_find(&L->added, name);
        if (at < 0) {
            list_add(&L->favs, path);
            if (added < 0) list_add(&L->added, name);
            log_line(L, t, "* Added to favourites", name);
        } else {
            list_remove(&L->favs, at);
            if (added >= 0) list_remove(&L->added, added);
            log_line(L, t, "Removed from favourites", name);
        }
        favs_save(L);
        break;
    }
    }
}

/* Feed projectM the sound since the last frame; returns its loudness (RMS). */
static double live_feed(live_t *L, double t) {
    size_t n;
    if (L->source == SRC_CAPTURE) {
        if (L->pcm_cap < 9600) {
            L->pcm_cap = 9600;
            L->pcm = realloc(L->pcm, sizeof(float) * 2 * L->pcm_cap);
            if (!L->pcm) die(1, "out of memory");
        }
        n = ring_pull(L->pcm, L->pcm_cap);
    } else {
        long upto = lround(t * RATE);
        n = upto > L->test_sample ? (size_t)(upto - L->test_sample) : 0;
        if (n > 9600) n = 9600;
        if (n > L->pcm_cap) {
            L->pcm_cap = n;
            L->pcm = realloc(L->pcm, sizeof(float) * 2 * L->pcm_cap);
            if (!L->pcm) die(1, "out of memory");
        }
        if (L->source == SRC_TEST) test_signal(L->pcm, L->test_sample, n);
        else memset(L->pcm, 0, sizeof(float) * 2 * n);
        L->test_sample = upto;
    }
    if (n == 0) return 0;
    double sq = 0;
    for (size_t i = 0; i < 2 * n; i++) sq += (double)L->pcm[i] * L->pcm[i];
    unsigned int max = projectm_pcm_get_max_samples();
    for (size_t off = 0; off < n; off += max) {
        size_t chunk = n - off < max ? n - off : max;
        projectm_pcm_add_float(L->pm, L->pcm + 2 * off, (unsigned int)chunk, PROJECTM_STEREO);
    }
    return sqrt(sq / (double)(2 * n));
}

/* One frame at session time t into framebuffer `fbo`, `width` x `height`. */
static void live_frame(live_t *L, double t, GLuint fbo, int width, int height, int visible) {
    if (width != L->width || height != L->height) {
        L->width = width;
        L->height = height;
        projectm_set_window_size(L->pm, (size_t)width, (size_t)height);
        reset_checks(L, t);
    }
    double level = live_feed(L, t);
    if (level > SILENCE_RMS) L->heard_at = t;
    int sound = L->heard_at >= 0 && t - L->heard_at < 0.5;

    if (!L->locked && t - L->loaded_at >= L->switch_every) live_play(L, L->idx + 1, t, NULL, 1);

    /* With the flash limiter, projectM draws into its target and the
     * limited picture is copied to `fbo`. */
    GLuint draw = fbo, shown = fbo;
    if (L->flash_rate > 0) {
        if (!L->fl_ready) {
            if (!flash_init(&L->fl, width, height, L->flash_rate)) die(1, "can't set up the flash limiter");
            L->fl_ready = 1;
        } else if (L->fl.width != width || L->fl.height != height) {
            flash_resize(&L->fl, width, height);
        }
        draw = flash_target(&L->fl);
    }
    projectm_set_frame_time(L->pm, t);
    glBindFramebuffer(GL_FRAMEBUFFER, draw);
    glViewport(0, 0, width, height);
    glClearColor(0, 0, 0, 1);
    glClear(GL_COLOR_BUFFER_BIT);
    projectm_opengl_render_frame_fbo(L->pm, draw);
    if (L->flash_rate > 0) {
        shown = flash_apply(&L->fl, L->prev_frame_t >= 0 ? t - L->prev_frame_t : 1.0 / 60);
        glBindFramebuffer(GL_READ_FRAMEBUFFER, shown);
        glBindFramebuffer(GL_DRAW_FRAMEBUFFER, fbo);
        glBlitFramebuffer(0, 0, width, height, 0, 0, width, height, GL_COLOR_BUFFER_BIT, GL_NEAREST);
        glBindFramebuffer(GL_FRAMEBUFFER, fbo);
    }
    L->prev_frame_t = t;
    L->frames_since++;

    if (L->locked || L->presets.count < 2) return;
    if (t >= L->next_check) {
        L->next_check = t + SAMPLE_EVERY;
        if (!sound || !visible || t < L->settled_at) { /* black in a quiet patch is fine */
            L->win_seen = L->win_flat = 0;
            memset(L->win, 0, sizeof L->win);
        } else {
            /* Reading back a 4K frame stalls the picture: check a small copy. */
            GLuint from = shown;
            int rw = width, rh = height;
            if (width > CHECK_WIDTH) {
                rw = CHECK_WIDTH;
                rh = (int)((double)height * CHECK_WIDTH / width);
                if (!L->small_fbo) {
                    glGenFramebuffers(1, &L->small_fbo);
                    glGenTextures(1, &L->small_tex);
                }
                glBindTexture(GL_TEXTURE_2D, L->small_tex);
                glTexImage2D(GL_TEXTURE_2D, 0, GL_RGBA8, rw, rh, 0, GL_RGBA, GL_UNSIGNED_BYTE, NULL);
                glBindTexture(GL_TEXTURE_2D, 0);
                glBindFramebuffer(GL_READ_FRAMEBUFFER, shown);
                glBindFramebuffer(GL_DRAW_FRAMEBUFFER, L->small_fbo);
                glFramebufferTexture2D(GL_DRAW_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, L->small_tex, 0);
                glBlitFramebuffer(0, 0, width, height, 0, 0, rw, rh, GL_COLOR_BUFFER_BIT, GL_NEAREST);
                from = L->small_fbo;
            }
            size_t need = (size_t)rw * (size_t)rh * 4;
            if (need > L->pixels_cap) {
                L->pixels = realloc(L->pixels, need);
                if (!L->pixels) die(1, "out of memory");
                L->pixels_cap = need;
            }
            glBindFramebuffer(GL_READ_FRAMEBUFFER, from);
            glReadPixels(0, 0, rw, rh, GL_RGBA, GL_UNSIGNED_BYTE, L->pixels);
            glBindFramebuffer(GL_FRAMEBUFFER, fbo);
            int at = L->win_seen % WINDOW_SAMPLES, flat = is_flat(L->pixels, rw, rh);
            L->win_flat += flat - L->win[at];
            L->win[at] = (unsigned char)flat;
            L->win_seen++;
            if (L->win_seen >= WINDOW_SAMPLES && L->win_flat >= SOLID_SHARE * WINDOW_SAMPLES) {
                live_play(L, L->idx + 1, t, "(skipped ahead: stuck on one colour)", 1);
                return;
            }
        }
    }
    if (L->skip_slow && !L->speed_checked) {
        double since = t - L->loaded_at;
        if (!visible || since < SLOW_FROM || t < L->settled_at) L->frames_since = 0;
        else if (since >= SLOW_FROM + SLOW_FOR) {
            L->speed_checked = 1;
            double need = fmin(SLOW_FPS, 0.8 * quality_fps(L->quality)); /* some slack when 30 is the aim */
            if (L->frames_since < need * SLOW_FOR * 0.9)
                live_play(L, L->idx + 1, t, "(skipped ahead: too slow to draw smoothly)", 1);
        }
    }
}

static void live_finish(live_t *L, double t) {
    if (!L->log) return;
    char clock[16], at[16];
    clock_at(clock, sizeof clock, L, t);
    hms(at, sizeof at, t);
    fprintf(L->log, "\nEnded at %s after %s. Presets shown: %d.\n", clock, at, L->shown);
    if (L->added.count) {
        fprintf(L->log, "\nAdded to favourites:\n");
        for (int i = 0; i < L->added.count; i++) fprintf(L->log, "  %s\n", L->added.items[i]);
    }
    fclose(L->log);
    L->log = NULL;
}

static void live_start_log(live_t *L, const char *path, const char *audio_name) {
    if (!path) return;
    L->log = fopen(path, "w");
    if (!L->log) die(1, "can't write the session log");
    char when[64];
    struct tm tm;
    localtime_r(&L->started, &tm);
    strftime(when, sizeof when, "%A %e %B %Y, %H:%M", &tm);
    fprintf(L->log, "Nestwave live session, %s\n", when);
    fprintf(L->log, "Audio: %s\n", audio_name);
    if (L->presets_dir) fprintf(L->log, "Presets folder: %s\n", L->presets_dir);
    fprintf(L->log, "\n   Clock      Time  Preset\n");
    fflush(L->log);
}

static void live_setup_projectm(live_t *L, const char *textures, int mesh_x, int mesh_y) {
    L->pm = projectm_create();
    if (!L->pm) die(1, "projectm_create failed");
    projectm_set_mesh_size(L->pm, (size_t)mesh_x, (size_t)mesh_y);
    projectm_set_fps(L->pm, quality_fps(L->quality));
    projectm_set_preset_locked(L->pm, true); /* we switch presets ourselves */
    projectm_set_hard_cut_enabled(L->pm, false);
    projectm_set_preset_duration(L->pm, 1e9);
    projectm_set_soft_cut_duration(L->pm, L->blend);
    projectm_set_preset_switch_failed_event_callback(L->pm, on_switch_failed, NULL);
    if (textures) {
        const char *paths[] = {textures};
        projectm_set_texture_search_paths(L->pm, paths, 1);
    }
}

static double mono_seconds(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec + ts.tv_nsec / 1e9;
}

/* ---- --simulate: offscreen, test signal, simulated clock ---- */

static int simulate(live_t *L, double seconds, int width, int height, int fps, const char *keys,
                    const char *textures, int mesh_x, int mesh_y) {
    CGLPixelFormatAttribute attrs[] = {
        kCGLPFAOpenGLProfile, (CGLPixelFormatAttribute)kCGLOGLPVersion_GL4_Core,
        kCGLPFAColorSize, (CGLPixelFormatAttribute)24, kCGLPFAAlphaSize, (CGLPixelFormatAttribute)8,
        kCGLPFAAccelerated, kCGLPFAAllowOfflineRenderers, (CGLPixelFormatAttribute)0};
    CGLPixelFormatObj pix = NULL;
    GLint npix = 0;
    CGLContextObj ctx;
    if (CGLChoosePixelFormat(attrs, &pix, &npix) != kCGLNoError || !pix) die(1, "no OpenGL 4.1 pixel format");
    if (CGLCreateContext(pix, NULL, &ctx) != kCGLNoError) die(1, "can't create an OpenGL context");
    CGLDestroyPixelFormat(pix);
    CGLSetCurrentContext(ctx);
    GLuint fbo, color;
    glGenFramebuffers(1, &fbo);
    glBindFramebuffer(GL_FRAMEBUFFER, fbo);
    glGenRenderbuffers(1, &color);
    glBindRenderbuffer(GL_RENDERBUFFER, color);
    glRenderbufferStorage(GL_RENDERBUFFER, GL_RGBA8, width, height);
    glFramebufferRenderbuffer(GL_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_RENDERBUFFER, color);
    if (glCheckFramebufferStatus(GL_FRAMEBUFFER) != GL_FRAMEBUFFER_COMPLETE) die(1, "framebuffer incomplete");

    live_setup_projectm(L, textures, mesh_x, mesh_y);
    projectm_set_fps(L->pm, fps);
    if (live_play(L, 0, 0, NULL, 1) < 0) die(3, "none of the presets could be loaded");
    long frames = lround(seconds * fps);
    const char *k = keys ? keys : "";
    for (long f = 1; f <= frames; f++) {
        double t = (double)f / fps;
        while (*k) { /* "2=n,3.5=m" */
            char *end;
            double at = strtod(k, &end);
            if (end == k || *end != '=' || !end[1]) die(1, "bad --keys");
            if (at > t) break;
            live_key(L, end[1], t);
            k = end + 2;
            if (*k == ',') k++;
        }
        live_frame(L, t, fbo, width, height, 1);
        glFinish();
    }
    live_finish(L, seconds);
    projectm_destroy(L->pm);
    CGLSetCurrentContext(NULL);
    CGLDestroyContext(ctx);
    return 0;
}

/* ---- the window ---- */

static live_t g_live;
static double g_t0;

@interface LiveView : NSOpenGLView
@property(nonatomic, copy) NSString *pendingError;
@end

@interface LiveController : NSObject <NSApplicationDelegate, NSWindowDelegate>
@property(strong) NSWindow *window;
@property(strong) LiveView *view;
@property(strong) NSTextField *overlay;
@property(strong) NSTimer *timer, *overlayTimer;
@property(assign) NSPoint lastMouse;
@property(assign) double mouseMovedAt;
@property(assign) BOOL warnedNoSound, started, skipTick;
@property(copy) NSString *textures;
@property(assign) int meshX, meshY;
- (void)showOverlay:(NSString *)text seconds:(double)seconds;
@end

static LiveController *g_controller;

static NSString *const kHelp =
    @"Space or → next preset   ← back   L lock   M favourite   F full screen   Q quality   N names   H help";

static void on_change(const char *name, const char *note) {
    const char *star = is_favourite(&g_live) ? "★ " : "";
    g_controller.window.title = [NSString stringWithFormat:@"Nestwave Live — %s%s", star, name];
    if (g_live.shown > 1 && (g_live.show_names || note)) /* the first time, the help is showing */
        [g_controller showOverlay:[NSString stringWithFormat:@"%s%s%s%s", star, name, note ? "   " : "",
                                                             note ? note : ""]
                          seconds:4];
}

@implementation LiveView
- (BOOL)acceptsFirstResponder { return YES; }

- (void)setQuality:(int)q {
    g_live.quality = q;
    self.wantsBestResolutionOpenGLSurface = q == Q_FULL;
    [self.openGLContext makeCurrentContext];
    [self.openGLContext update];
    projectm_set_fps(g_live.pm, quality_fps(q));
    reset_checks(&g_live, mono_seconds() - g_t0);
    NSRect px = [self convertRectToBacking:self.bounds];
    [g_controller showOverlay:[NSString stringWithFormat:@"Quality: %s (%d × %d, %d frames a second)",
                                  kQualityNames[q], (int)NSWidth(px), (int)NSHeight(px), quality_fps(q)]
                      seconds:4];
}

- (void)prepareOpenGL {
    [super prepareOpenGL];
    GLint swap = 1;
    [self.openGLContext setValues:&swap forParameter:NSOpenGLContextParameterSwapInterval];
    live_setup_projectm(&g_live, g_controller.textures.UTF8String, g_controller.meshX, g_controller.meshY);
    if (live_play(&g_live, 0, 0, NULL, 1) < 0) die(3, "none of the presets could be loaded");
    g_controller.started = YES;
}

- (void)drawRect:(NSRect)dirty {
    (void)dirty;
    if (!g_controller.started) return;
    [self.openGLContext makeCurrentContext];
    GLint fbo = 0;
    glGetIntegerv(GL_FRAMEBUFFER_BINDING, &fbo);
    NSRect px = [self convertRectToBacking:self.bounds];
    BOOL visible = (self.window.occlusionState & NSWindowOcclusionStateVisible) != 0;
    live_frame(&g_live, mono_seconds() - g_t0, (GLuint)fbo, (int)NSWidth(px), (int)NSHeight(px), visible);
    [self.openGLContext flushBuffer];
}

- (void)keyDown:(NSEvent *)e {
    double t = mono_seconds() - g_t0;
    NSString *k = e.charactersIgnoringModifiers.lowercaseString;
    unichar c = k.length ? [k characterAtIndex:0] : 0;
    if (e.modifierFlags & NSEventModifierFlagCommand) {
        [super keyDown:e];
        return;
    }
    unsigned short code = e.keyCode; /* 124 right, 123 left, 49 space, 53 escape */
    [self.openGLContext makeCurrentContext]; /* loading a preset compiles its shaders */
    if (c == ' ' || c == NSRightArrowFunctionKey || code == 124 || code == 49) live_key(&g_live, 'n', t);
    else if (c == NSLeftArrowFunctionKey || code == 123) live_key(&g_live, 'p', t);
    else if (c == 'l') {
        live_key(&g_live, 'l', t);
        [g_controller showOverlay:g_live.locked ? @"Locked: staying on this preset (L to unlock)" : @"Unlocked"
                          seconds:3];
    } else if (c == 'm') {
        live_key(&g_live, 'm', t);
        const char *name = short_name(&g_live, g_live.presets.items[g_live.idx]);
        int fav = is_favourite(&g_live);
        g_controller.window.title = [NSString stringWithFormat:@"Nestwave Live — %s%s", fav ? "★ " : "", name];
        [g_controller showOverlay:[NSString stringWithFormat:fav ? @"★ Added to favourites: %s"
                                                                 : @"Removed from favourites: %s", name]
                          seconds:3];
    } else if (c == 'f') [self.window toggleFullScreen:nil];
    else if (c == 27 || code == 53) {
        if (self.window.styleMask & NSWindowStyleMaskFullScreen) [self.window toggleFullScreen:nil];
    } else if (c == 'n') {
        g_live.show_names = !g_live.show_names;
        [g_controller showOverlay:g_live.show_names ? @"Preset names on" : @"Preset names off" seconds:2];
    } else if (c == 'q') [self setQuality:(g_live.quality + 1) % Q_COUNT];
    else if (c == 'h' || c == '?') [g_controller showOverlay:kHelp seconds:6];
    else [super keyDown:e];
}

- (void)mouseDown:(NSEvent *)e {
    if (e.clickCount == 2) [self.window toggleFullScreen:nil];
}
@end

@implementation LiveController
- (void)applicationDidFinishLaunching:(NSNotification *)n {
    (void)n;
    NSRect frame = NSMakeRect(0, 0, 1280, 720);
    self.window = [[NSWindow alloc]
        initWithContentRect:frame
                  styleMask:NSWindowStyleMaskTitled | NSWindowStyleMaskClosable | NSWindowStyleMaskResizable
                            | NSWindowStyleMaskMiniaturizable
                    backing:NSBackingStoreBuffered
                      defer:NO];
    self.window.title = @"Nestwave Live";
    self.window.delegate = self;
    self.window.collectionBehavior = NSWindowCollectionBehaviorFullScreenPrimary;
    self.window.backgroundColor = NSColor.blackColor;
    self.window.contentMinSize = NSMakeSize(320, 180);
    self.window.contentAspectRatio = NSMakeSize(16, 9);

    NSView *box = [[NSView alloc] initWithFrame:frame];
    box.wantsLayer = YES;
    NSOpenGLPixelFormatAttribute attrs[] = {NSOpenGLPFAOpenGLProfile, NSOpenGLProfileVersion4_1Core,
                                            NSOpenGLPFADoubleBuffer, NSOpenGLPFAColorSize, 24,
                                            NSOpenGLPFAAlphaSize, 8, NSOpenGLPFAAccelerated, 0};
    NSOpenGLPixelFormat *pf = [[NSOpenGLPixelFormat alloc] initWithAttributes:attrs];
    if (!pf) die(1, "no OpenGL 4.1 pixel format");
    self.view = [[LiveView alloc] initWithFrame:frame pixelFormat:pf];
    /* Points, not Retina pixels, unless asked: heavy presets keep up. */
    self.view.wantsBestResolutionOpenGLSurface = g_live.quality == Q_FULL;
    self.view.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
    [box addSubview:self.view];

    self.overlay = [NSTextField labelWithString:@""];
    self.overlay.font = [NSFont systemFontOfSize:15 weight:NSFontWeightMedium];
    self.overlay.textColor = NSColor.whiteColor;
    self.overlay.drawsBackground = YES;
    self.overlay.backgroundColor = [NSColor colorWithWhite:0 alpha:0.55];
    self.overlay.alphaValue = 0;
    self.overlay.translatesAutoresizingMaskIntoConstraints = NO;
    self.overlay.maximumNumberOfLines = 3;
    self.overlay.lineBreakMode = NSLineBreakByWordWrapping;
    [box addSubview:self.overlay];
    [NSLayoutConstraint activateConstraints:@[
        [self.overlay.leadingAnchor constraintEqualToAnchor:box.leadingAnchor constant:20],
        [self.overlay.bottomAnchor constraintEqualToAnchor:box.bottomAnchor constant:-20],
        [self.overlay.trailingAnchor constraintLessThanOrEqualToAnchor:box.trailingAnchor constant:-20],
    ]];
    self.window.contentView = box;
    [self.window makeFirstResponder:self.view];
    [self.window center];
    [self.window makeKeyAndOrderFront:nil];
    if (@available(macOS 14.0, *)) [NSApp activate];
    else [NSApp activateIgnoringOtherApps:YES];

    g_t0 = mono_seconds();
    self.mouseMovedAt = g_t0;
    self.timer = [NSTimer timerWithTimeInterval:1.0 / 60 target:self selector:@selector(tick:) userInfo:nil
                                        repeats:YES];
    [NSRunLoop.mainRunLoop addTimer:self.timer forMode:NSRunLoopCommonModes];
    [self showOverlay:kHelp seconds:6];
}

- (void)tick:(NSTimer *)timer {
    (void)timer;
    self.skipTick = !self.skipTick && quality_fps(g_live.quality) == 30; /* every other one */
    if (!self.skipTick) [self.view setNeedsDisplay:YES];
    double now = mono_seconds();
    NSPoint mouse = NSEvent.mouseLocation;
    if (!NSEqualPoints(mouse, self.lastMouse)) {
        self.lastMouse = mouse;
        self.mouseMovedAt = now;
    } else if (now - self.mouseMovedAt > 2 && (self.window.styleMask & NSWindowStyleMaskFullScreen)) {
        [NSCursor setHiddenUntilMouseMoves:YES];
        self.mouseMovedAt = now + 1e9; /* until it moves again */
    }
    if (!self.warnedNoSound && g_live.source == SRC_CAPTURE && g_live.heard_at < 0
        && now - g_t0 > NO_SOUND_HINT) {
        self.warnedNoSound = YES;
        [self showOverlay:@"No sound is coming in. Play some music. If it's playing, allow Nestwave Video Maker in "
                          @"System Settings › Privacy & Security › Screen & System Audio Recording "
                          @"(System Audio Recording Only), then go live again."
                  seconds:20];
        fprintf(stderr, "pm_live: no sound yet\n");
    }
}

- (void)showOverlay:(NSString *)text seconds:(double)seconds {
    self.overlay.stringValue = [NSString stringWithFormat:@" %@ ", text];
    self.overlay.alphaValue = 1;
    [self.overlayTimer invalidate];
    self.overlayTimer = [NSTimer scheduledTimerWithTimeInterval:seconds repeats:NO block:^(NSTimer *t) {
        (void)t;
        [NSAnimationContext runAnimationGroup:^(NSAnimationContext *ctx) {
            ctx.duration = 0.6;
            self.overlay.animator.alphaValue = 0;
        }];
    }];
}

- (void)windowDidEnterFullScreen:(NSNotification *)n {
    (void)n;
    self.mouseMovedAt = mono_seconds();
}

- (void)windowWillClose:(NSNotification *)n {
    (void)n;
    [NSApp terminate:nil];
}

- (BOOL)applicationShouldTerminateAfterLastWindowClosed:(NSApplication *)app {
    (void)app;
    return YES;
}

- (void)applicationWillTerminate:(NSNotification *)n {
    (void)n;
    [self.timer invalidate];
    stop_capture(&g_capture);
    live_finish(&g_live, mono_seconds() - g_t0);
}
@end

static void build_menu(void) {
    NSMenu *bar = [NSMenu new];
    NSMenuItem *appItem = [NSMenuItem new];
    [bar addItem:appItem];
    NSMenu *appMenu = [NSMenu new];
    [appMenu addItemWithTitle:@"Quit Nestwave Live" action:@selector(terminate:) keyEquivalent:@"q"];
    appItem.submenu = appMenu;
    NSMenuItem *viewItem = [NSMenuItem new];
    [bar addItem:viewItem];
    NSMenu *viewMenu = [[NSMenu alloc] initWithTitle:@"View"];
    NSMenuItem *fs = [viewMenu addItemWithTitle:@"Enter Full Screen" action:@selector(toggleFullScreen:)
                                  keyEquivalent:@"f"];
    fs.keyEquivalentModifierMask = NSEventModifierFlagCommand | NSEventModifierFlagControl;
    viewItem.submenu = viewMenu;
    NSMenuItem *winItem = [NSMenuItem new];
    [bar addItem:winItem];
    NSMenu *winMenu = [[NSMenu alloc] initWithTitle:@"Window"];
    [winMenu addItemWithTitle:@"Minimize" action:@selector(performMiniaturize:) keyEquivalent:@"m"];
    [winMenu addItemWithTitle:@"Close" action:@selector(performClose:) keyEquivalent:@"w"];
    winItem.submenu = winMenu;
    NSApp.mainMenu = bar;
}

int main(int argc, char **argv) {
    @autoreleasepool {
        g_prog = "pm_live";
        const char *log_path = NULL, *audio = "system", *audio_name = NULL, *textures = NULL, *icon = NULL,
                   *keys = NULL;
        double simulate_for = 0;
        int width = 160, height = 90, fps = 30, mesh_x = 64, mesh_y = 48;
        live_t *L = &g_live;
        L->switch_every = 30;
        L->blend = 2.5;
        L->idx = -1;
        L->heard_at = -1;
        L->show_names = 1;
        L->prev_frame_t = -1;

        for (int i = 1; i < argc; i++) {
            const char *a = argv[i];
            int more = i + 1 < argc;
            if (!strcmp(a, "--list-inputs")) {
                list_inputs();
                return 0;
            } else if (!strcmp(a, "--playlist") && more) read_playlist(&L->presets, argv[++i]);
            else if (!strcmp(a, "--switch") && more) L->switch_every = atof(argv[++i]);
            else if (!strcmp(a, "--blend") && more) L->blend = atof(argv[++i]);
            else if (!strcmp(a, "--log") && more) log_path = argv[++i];
            else if (!strcmp(a, "--audio") && more) audio = argv[++i];
            else if (!strcmp(a, "--audio-name") && more) audio_name = argv[++i];
            else if (!strcmp(a, "--presets-dir") && more) L->presets_dir = argv[++i];
            else if (!strcmp(a, "--textures") && more) textures = argv[++i];
            else if (!strcmp(a, "--icon") && more) icon = argv[++i];
            else if (!strcmp(a, "--mesh") && more) sscanf(argv[++i], "%dx%d", &mesh_x, &mesh_y);
            else if (!strcmp(a, "--skip-slow")) L->skip_slow = 1;
            else if (!strcmp(a, "--favorites") && more) L->fav_path = argv[++i];
            else if (!strcmp(a, "--flash-rate") && more) L->flash_rate = atof(argv[++i]);
            else if (!strcmp(a, "--quality") && more) {
                const char *q = argv[++i];
                L->quality = -1;
                for (int k = 0; k < Q_COUNT; k++)
                    if (!strcmp(q, kQualityArgs[k])) L->quality = k;
                if (L->quality < 0) die(1, "--quality is standard, airplay or full");
            } else if (!strcmp(a, "--simulate") && more) simulate_for = atof(argv[++i]);
            else if (!strcmp(a, "--size") && more) sscanf(argv[++i], "%dx%d", &width, &height);
            else if (!strcmp(a, "--fps") && more) fps = atoi(argv[++i]);
            else if (!strcmp(a, "--keys") && more) keys = argv[++i];
            else if (a[0] == '-' && a[1] == '-') die(1, "unknown option (see the usage in pm_live.m)");
            else list_add(&L->presets, a);
        }
        if (L->presets.count == 0 || L->switch_every <= 0 || width < 16 || height < 16 || fps < 1)
            die(1, "usage: pm_live --playlist FILE [--switch S] [--log FILE] "
                   "[--audio system|test|silent|DEVICE-UID] [--audio-name NAME] [--presets-dir DIR] "
                   "[--blend S] [--skip-slow] [--favorites FILE] [--flash-rate R] "
                   "[--quality standard|airplay|full] [--textures DIR] [--icon FILE]\n"
                   "       pm_live --list-inputs");
        if (L->blend < 0) L->blend = 0;
        if (L->blend > L->switch_every / 2) L->blend = L->switch_every / 2;
        if (L->presets_dir) {
            size_t n = strlen(L->presets_dir);
            while (n > 1 && L->presets_dir[n - 1] == '/') n--;
            L->presets_dir = strndup(L->presets_dir, n);
        }
        L->source = !strcmp(audio, "test") ? SRC_TEST : !strcmp(audio, "silent") ? SRC_SILENT : SRC_CAPTURE;
        if (simulate_for > 0 && L->source == SRC_CAPTURE) L->source = SRC_TEST;
        if (!audio_name)
            audio_name = L->source == SRC_TEST ? "Test signal" : L->source == SRC_SILENT ? "None"
                         : !strcmp(audio, "system") ? "Computer audio" : audio;
        L->started = time(NULL);
        favs_load(L);
        live_start_log(L, log_path, audio_name);

        if (simulate_for > 0) return simulate(L, simulate_for, width, height, fps, keys, textures, mesh_x, mesh_y);

        if (L->source == SRC_CAPTURE) {
            char err[256] = "";
            int ok = !strcmp(audio, "system") ? start_system_capture(&g_capture, err, sizeof err)
                                              : start_input_capture(&g_capture, audio, err, sizeof err);
            if (!ok) {
                live_finish(L, 0);
                fprintf(stderr, "pm_live: %s\n", err);
                return 5;
            }
        }

        /* The app stops a session with SIGTERM: end it the same way as closing the window. */
        signal(SIGTERM, SIG_IGN);
        signal(SIGINT, SIG_IGN);
        dispatch_source_t sigs[2];
        int which[2] = {SIGTERM, SIGINT};
        for (int i = 0; i < 2; i++) {
            sigs[i] = dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, (uintptr_t)which[i], 0,
                                             dispatch_get_main_queue());
            dispatch_source_set_event_handler(sigs[i], ^{ [NSApp terminate:nil]; });
            dispatch_resume(sigs[i]);
        }

        [NSApplication sharedApplication];
        NSApp.activationPolicy = NSApplicationActivationPolicyRegular;
        if (icon) {
            NSImage *image = [[NSImage alloc] initWithContentsOfFile:@(icon)];
            if (image) NSApp.applicationIconImage = image;
        }
        build_menu();
        g_controller = [LiveController new];
        g_controller.textures = textures ? @(textures) : nil;
        g_controller.meshX = mesh_x;
        g_controller.meshY = mesh_y;
        L->on_change = on_change;
        NSApp.delegate = g_controller;
        [NSApp run];
    }
    return 0;
}

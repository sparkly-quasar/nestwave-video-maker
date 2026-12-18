/*
 * Reduce flashing: a last pass over each frame that limits how fast any part
 * of the picture can get brighter or darker, so strobes and full-screen
 * flashes become gentle pulses. Shared by pm_render and pm_live.
 *
 * The guideline for photosensitive viewers (WCAG 2.3.1, ITU-R BT.1702) is no
 * more than three flashes a second, a flash being a swing in brightness of
 * 10% or more (unless both states are very bright) over a large part of the
 * screen, with saturated red counting at lower intensity.
 *
 * So the picture is followed in small patches, a 48th of the width across
 * (about the size the flash rules are checked at; average linear luminance,
 * read from mipmaps). Where a patch would change by more than `rate` a second
 * (FLASH_RATE by default), it is cross-faded from the last frame shown so it
 * moves by exactly that much. A swing repeated more than 3 times a second
 * then stays under 10%. Saturated red may rise at half the rate, and changes
 * between two very bright states aren't limited.
 *
 * So a strobe becomes a gentle pulse, a white flash a quick fade, and busy
 * high-contrast detail that changes every frame a softer, trailing blur,
 * while anything changing more slowly passes through untouched.
 *
 * Needs an OpenGL 3.3+ core context current; include <OpenGL/gl3.h> first.
 * Licence: MIT (this file).
 */
#ifndef PM_FLASH_H
#define PM_FLASH_H

#include <math.h>
#include <stdio.h>
#include <string.h>

#define FLASH_RATE 0.6   /* default: most an area's luminance (0-1, linear) may change per second */
#define FLASH_AREAS 48.0 /* patches across the width */

typedef struct {
    GLuint prog, vao, src_tex, src_fbo, out_tex[2], out_fbo[2];
    GLint u_cur, u_prev, u_lod, u_step;
    int width, height, cur, primed;
    double rate;
} flash_t;

static const char *flash_vs =
    "#version 410 core\n"
    "out vec2 uv;\n"
    "void main() {\n"
    "    vec2 p = vec2(float((gl_VertexID << 1) & 2), float(gl_VertexID & 2));\n"
    "    uv = p;\n"
    "    gl_Position = vec4(p * 2.0 - 1.0, 0.0, 1.0);\n"
    "}\n";

static const char *flash_fs =
    "#version 410 core\n"
    "in vec2 uv;\n"
    "out vec4 color;\n"
    "uniform sampler2D cur_tex;\n"
    "uniform sampler2D prev_tex;\n"
    "uniform float lod;\n"
    "uniform float max_step;\n"
    "vec3 lin(vec3 c) { return mix(c / 12.92, pow((c + 0.055) / 1.055, vec3(2.4)), step(0.04045, c)); }\n"
    "vec3 srgb(vec3 c) { return mix(c * 12.92, 1.055 * pow(c, vec3(1.0 / 2.4)) - 0.055, step(0.0031308, c)); }\n"
    "float lum(vec3 l) { return dot(l, vec3(0.2126, 0.7152, 0.0722)); }\n"
    "float red(vec3 l) { return max(l.r - max(l.g, l.b), 0.0); }\n"
    "void main() {\n"
    "    vec3 c = lin(texture(cur_tex, uv).rgb);\n"
    "    vec3 p = lin(texture(prev_tex, uv).rgb);\n"
    "    vec3 cf = lin(textureLod(cur_tex, uv, lod).rgb);\n"
    "    vec3 pf = lin(textureLod(prev_tex, uv, lod).rgb);\n"
    "    float a = lum(cf), b = lum(pf), t = 1.0;\n"
    /* Between two very bright states it isn't a flash. */
    "    if (min(a, b) <= 0.8 && abs(a - b) > max_step) t = max_step / abs(a - b);\n"
    "    float rise = red(cf) - red(pf);\n"
    "    if (rise > 0.5 * max_step) t = min(t, 0.5 * max_step / rise);\n"
    "    vec3 o = mix(p, c, t);\n"
    "    color = vec4(srgb(clamp(o, 0.0, 1.0)), 1.0);\n"
    "}\n";

static GLuint flash_shader(GLenum kind, const char *src) {
    GLuint s = glCreateShader(kind);
    glShaderSource(s, 1, &src, NULL);
    glCompileShader(s);
    GLint ok = 0;
    glGetShaderiv(s, GL_COMPILE_STATUS, &ok);
    if (!ok) {
        char log[1024];
        glGetShaderInfoLog(s, sizeof log, NULL, log);
        fprintf(stderr, "flash limiter shader: %s\n", log);
        return 0;
    }
    return s;
}

static GLuint flash_texture(int width, int height) {
    GLuint t;
    glGenTextures(1, &t);
    glBindTexture(GL_TEXTURE_2D, t);
    glTexImage2D(GL_TEXTURE_2D, 0, GL_RGBA8, width, height, 0, GL_RGBA, GL_UNSIGNED_BYTE, NULL);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_LINEAR_MIPMAP_LINEAR);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_LINEAR);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE);
    glGenerateMipmap(GL_TEXTURE_2D);
    return t;
}

static GLuint flash_fbo_for(GLuint tex) {
    GLuint f;
    glGenFramebuffers(1, &f);
    glBindFramebuffer(GL_FRAMEBUFFER, f);
    glFramebufferTexture2D(GL_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, tex, 0);
    return f;
}

static void flash_free_targets(flash_t *fl) {
    if (!fl->src_fbo) return;
    glDeleteFramebuffers(1, &fl->src_fbo);
    glDeleteFramebuffers(2, fl->out_fbo);
    glDeleteTextures(1, &fl->src_tex);
    glDeleteTextures(2, fl->out_tex);
    fl->src_fbo = 0;
}

/* (Re)create the targets for `width` x `height`; returns 0 on failure. */
static int flash_resize(flash_t *fl, int width, int height) {
    flash_free_targets(fl);
    fl->src_tex = flash_texture(width, height);
    fl->src_fbo = flash_fbo_for(fl->src_tex);
    int ok = glCheckFramebufferStatus(GL_FRAMEBUFFER) == GL_FRAMEBUFFER_COMPLETE;
    for (int i = 0; i < 2; i++) {
        fl->out_tex[i] = flash_texture(width, height);
        fl->out_fbo[i] = flash_fbo_for(fl->out_tex[i]);
        ok &= glCheckFramebufferStatus(GL_FRAMEBUFFER) == GL_FRAMEBUFFER_COMPLETE;
    }
    glBindTexture(GL_TEXTURE_2D, 0);
    fl->width = width;
    fl->height = height;
    fl->cur = 0;
    fl->primed = 0; /* the next frame passes through as it is */
    return ok;
}

static int flash_init(flash_t *fl, int width, int height, double rate) {
    memset(fl, 0, sizeof *fl);
    fl->rate = rate > 0 ? rate : FLASH_RATE;
    GLuint vs = flash_shader(GL_VERTEX_SHADER, flash_vs), fs = flash_shader(GL_FRAGMENT_SHADER, flash_fs);
    if (!vs || !fs) return 0;
    fl->prog = glCreateProgram();
    glAttachShader(fl->prog, vs);
    glAttachShader(fl->prog, fs);
    glLinkProgram(fl->prog);
    glDeleteShader(vs);
    glDeleteShader(fs);
    GLint ok = 0;
    glGetProgramiv(fl->prog, GL_LINK_STATUS, &ok);
    if (!ok) return 0;
    fl->u_cur = glGetUniformLocation(fl->prog, "cur_tex");
    fl->u_prev = glGetUniformLocation(fl->prog, "prev_tex");
    fl->u_lod = glGetUniformLocation(fl->prog, "lod");
    fl->u_step = glGetUniformLocation(fl->prog, "max_step");
    glGenVertexArrays(1, &fl->vao);
    return flash_resize(fl, width, height);
}

/* Where to draw the next frame (then call flash_apply). */
static GLuint flash_target(const flash_t *fl) { return fl->src_fbo; }

/* Limit the frame just drawn into flash_target(), `dt` seconds after the
 * last one; returns the framebuffer holding the result. */
static GLuint flash_apply(flash_t *fl, double dt) {
    GLuint result;
    glBindTexture(GL_TEXTURE_2D, fl->src_tex);
    glGenerateMipmap(GL_TEXTURE_2D);
    if (!fl->primed) {
        /* Nothing to compare with yet: copy the frame through. */
        glBindFramebuffer(GL_READ_FRAMEBUFFER, fl->src_fbo);
        glBindFramebuffer(GL_DRAW_FRAMEBUFFER, fl->out_fbo[fl->cur]);
        glBlitFramebuffer(0, 0, fl->width, fl->height, 0, 0, fl->width, fl->height, GL_COLOR_BUFFER_BIT,
                          GL_NEAREST);
        fl->primed = 1;
        result = fl->out_fbo[fl->cur];
    } else {
        int next = 1 - fl->cur;
        glBindFramebuffer(GL_FRAMEBUFFER, fl->out_fbo[next]);
        glViewport(0, 0, fl->width, fl->height);
        glDisable(GL_BLEND);
        glDisable(GL_DEPTH_TEST);
        glUseProgram(fl->prog);
        glActiveTexture(GL_TEXTURE0);
        glBindTexture(GL_TEXTURE_2D, fl->src_tex);
        glActiveTexture(GL_TEXTURE1);
        glBindTexture(GL_TEXTURE_2D, fl->out_tex[fl->cur]);
        glUniform1i(fl->u_cur, 0);
        glUniform1i(fl->u_prev, 1);
        double lod = log2((double)fl->width / FLASH_AREAS);
        glUniform1f(fl->u_lod, (float)(lod > 0 ? lod : 0));
        glUniform1f(fl->u_step, (float)(fl->rate * (dt > 0 ? dt : 1.0 / 30)));
        glBindVertexArray(fl->vao);
        glDrawArrays(GL_TRIANGLES, 0, 3);
        glBindVertexArray(0);
        glUseProgram(0);
        glBindTexture(GL_TEXTURE_2D, 0);
        glActiveTexture(GL_TEXTURE0);
        glBindTexture(GL_TEXTURE_2D, 0);
        fl->cur = next;
        result = fl->out_fbo[next];
    }
    glBindTexture(GL_TEXTURE_2D, fl->out_tex[fl->cur]);
    glGenerateMipmap(GL_TEXTURE_2D); /* the next frame compares with this one */
    glBindTexture(GL_TEXTURE_2D, 0);
    return result;
}

#endif

"""Bounded shader waits: a running build is waited for at most the frame's budget, never run inline."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'toolchain'))
from host import DEPS, prepare_host_sources
from native import DEFAULT_COMPILER, cflags
import shader_budget


@unittest.skipUnless(DEFAULT_COMPILER.is_file(), 'Native compiler required')
def unwrap_profile(text):
    """The text with each MK8_DP_CALL(kind, call) replaced by its call."""
    out, at, mark = [], 0, 'MK8_DP_CALL('
    while (i := text.find(mark, at)) >= 0:
        comma = text.index(', ', i)
        depth, j = 1, comma + 2
        while depth:
            depth += {'(': 1, ')': -1}.get(text[j], 0)
            j += 1
        out.append(text[at:i] + unwrap_profile(text[comma + 2:j - 1]))
        at = j
    return ''.join(out) + text[at:]


class ShaderBudgetTests(unittest.TestCase):
    def test_budget_bounds_waits_per_frame(self):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder)
            runtime = prepare_host_sources(ROOT/'upstream/smm2recomp/recomp', out)
            execute = (runtime/'nvn/vulkan/exec.c').read_text(encoding='utf-8')
            plain = unwrap_profile(execute)  # (draw_packets.py wraps calls in MK8_DP_CALL(kind, call))
            for _, new in shader_budget.SITES:
                self.assertIn(new, plain)
            budget = execute[execute.index('// MK8 (toolchain/shader_budget.py): MK8_SHADER_WAIT_MS'):
                             execute.index('static bool prog_ready(Prog *p) {')]
            source = out/'budget.c'
            from native import WINDOWS
            platform = (runtime/('platform/windows.c' if WINDOWS else 'platform/linux.c')).read_text(encoding='utf-8')
            timing = platform[platform.index('uint64_t plat_now_ns(void)'):platform.index('void plat_thread_realtime')]
            source.write_text(r'''
#define _GNU_SOURCE
#define LOG(...) ((void)0)
#include <sched.h>
#include <unistd.h>
#include <sys/resource.h>
#include <errno.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include "buildsync.h"
#include "nvn/nvn.h"
#include "nvn/vulkan/vk.h"
VkG g_vk;  /* the extract reads g_vk.props (Intel iGPU rule); zeroed here */
void rt_log(const char *fmt, ...) { (void)fmt; }
#define MK8PX_SHARED() ((void)0)  /* (px_thread_state.py: the shared-state lock of a parallel phase; one thread here) */
/* the draw's targets: a screen-sized one (redrawn each frame) or a 32x32 probe cube (drawn once) */
static TexBackend screen_b = {.scalable = true, .mk8_begun = true}, probe_b = {.scalable = false, .mk8_begun = true};
static NvnTexture screen_t, probe_t;
static struct { struct { int ncolor; NvnTexture *color[8]; NvnTexture *depth; } rt; } st;
static void target(NvnTexture *t) { st.rt.ncolor = 1; st.rt.color[0] = t; }
static uint64_t SDL_GetTicksNS(void) {
    struct timespec ts; clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ull + (uint64_t)ts.tv_nsec;
}
static uint64_t frame_no;
uint64_t vk_frame_counter(void) { return frame_no; }
static void slow(void *arg) { long ms = (long)(uintptr_t)arg; struct timespec d = {ms / 1000, (ms % 1000) * 1000000L}; nanosleep(&d, NULL); }
''' + timing + budget + r'''
int main(int argc, char **argv) {
    (void)argv;
    screen_t.backend = &screen_b; screen_t.target = 1; screen_t.flags = 8;
    probe_t.backend = &probe_b;
    target(&screen_t);
    // Newly scalable lighting resources must retain their previous full shader wait.
    if (!mk8_targets_redrawn()) return 40;
    screen_t.target = 4; if (mk8_targets_redrawn()) return 41; screen_t.target = 1;
    screen_t.flags = 0; if (mk8_targets_redrawn()) return 42; screen_t.flags = 8;
    // A target no pass has begun on (not cleared yet) has no contents: its draws are never skipped.
    screen_b.mk8_begun = false; if (mk8_targets_redrawn()) return 43; screen_b.mk8_begun = true;
    if (argc > 1 && !strcmp(argv[1], "timing")) {
        JobQueue *q = jobq_create(1);
        BuildJob a = {0};
        jobq_submit(q, &a, slow, (void *)(uintptr_t)1000);
        double samples[32];
        for (int i = 0; i < 32; i++) {
            uint64_t t0 = plat_now_ns();
            if (mk8_job_wait_for(&a, 4)) return 12;
            samples[i] = (plat_now_ns() - t0) / 1e6;
        }
        for (int i = 0; i < 32; i++) for (int j = i + 1; j < 32; j++)
            if (samples[j] < samples[i]) { double t = samples[i]; samples[i] = samples[j]; samples[j] = t; }
        printf("4ms shader waits: median %.2f ms, p95 %.2f ms\n", samples[16], samples[30]);
        return samples[30] < 10 ? 0 : 13;
    }
    if (argc > 1 && !strcmp(argv[1], "default")) return mk8_shader_budget_ms() == 4 ? 0 : 11;  /* unset: 4 ms */
    if (argc > 1 && !strcmp(argv[1], "split")) {
        NvnTexture color = {.backend = &probe_b, .target = 1, .flags = 8, .format = 63};
        NvnTexture depth = {.backend = &probe_b, .target = 1, .flags = 8, .format = 52};
        target(&color); st.rt.depth = &depth;
        const int sizes[][2] = {{640,720}, {720,810}, {828,932}, {943,1061}, {960,1080}};
        for (int i = 0; i < 5; i++) {
            color.width = depth.width = sizes[i][0]; color.height = depth.height = sizes[i][1];
            if (!mk8_targets_redrawn()) return 20;
        }
        // A split-screen draw really returns without waiting for a queued compilation.
        JobQueue *q = jobq_create(1);
        BuildJob busy = {0}, draw = {0};
        jobq_submit(q, &busy, slow, (void *)(uintptr_t)120);
        { struct timespec d = {0, 10000000L}; nanosleep(&d, NULL); }
        jobq_submit(q, &draw, slow, (void *)(uintptr_t)1);
        if (mk8_job_ready(q, &draw) || atomic_load(&draw.state) != JOB_QUEUED) return 21;
        color.target = 8; if (mk8_targets_redrawn()) return 22; color.target = 1;
        color.samples = 4; if (mk8_targets_redrawn()) return 23; color.samples = 0;
        color.flags = 0; if (mk8_targets_redrawn()) return 24; color.flags = 8;
        color.format = 61; if (mk8_targets_redrawn()) return 25; color.format = 63;
        depth.format = 63; if (mk8_targets_redrawn()) return 26; depth.format = 52;
        depth.width--; if (mk8_targets_redrawn()) return 27; depth.width++;
        st.rt.depth = NULL; if (mk8_targets_redrawn()) return 28; st.rt.depth = &depth;
        depth.backend = NULL; if (mk8_targets_redrawn()) return 29; depth.backend = &probe_b;
        probe_b.mk8_begun = false; if (mk8_targets_redrawn()) return 34; probe_b.mk8_begun = true;
        color.width = depth.width = 128; color.height = depth.height = 144;
        if (mk8_targets_redrawn()) return 30;
        color.width = depth.width = 960; color.height = depth.height = 960;
        if (mk8_targets_redrawn()) return 31;
        color.height = depth.height = 1080;
        st.rt.ncolor = 2; st.rt.color[1] = &probe_t;
        if (mk8_targets_redrawn()) return 32;
        // One-time targets still complete their jobs, even in the same frame with a spent budget.
        target(&probe_t); st.rt.depth = NULL;
        if (!mk8_job_ready(q, &draw) || atomic_load(&draw.state) != JOB_DONE) return 33;
        return 0;
    }
    if (argc > 1) {  /* negative budget: the upstream wait runs a queued job inline and returns ready */
        JobQueue *q = jobq_create(1);
        BuildJob a = {0}, b = {0};
        jobq_submit(q, &a, slow, (void *)(uintptr_t)60);
        { struct timespec d = {0, 10000000L}; nanosleep(&d, NULL); }
        jobq_submit(q, &b, slow, (void *)(uintptr_t)1);
        return mk8_job_ready(q, &b) && atomic_load(&b.state) == JOB_DONE ? 0 : 10;
    }
    JobQueue *q = jobq_create(1);
    BuildJob a = {0}, b = {0};
    jobq_submit(q, &a, slow, (void *)(uintptr_t)120);  /* the worker is busy with a for 120 ms */
    { struct timespec d = {0, 10000000L}; nanosleep(&d, NULL); }
    jobq_submit(q, &b, slow, (void *)(uintptr_t)1);    /* b waits in the queue behind it */
    uint64_t t0 = SDL_GetTicksNS();
    if (mk8_job_ready(q, &a)) return 1;                 /* 8 ms budget: a is still running */
    double ms = (SDL_GetTicksNS() - t0) / 1e6;
    if (ms < 5 || ms > 40) return 2;
    t0 = SDL_GetTicksNS();
    if (mk8_job_ready(q, &b)) return 3;                 /* same frame: the budget is spent */
    if ((SDL_GetTicksNS() - t0) / 1e6 > 5) return 4;
    if (atomic_load(&b.state) != JOB_QUEUED) return 5;  /* never run inline by the draw */
    frame_no++;                                         /* the next frame has its own budget */
    { struct timespec d = {0, 150000000L}; nanosleep(&d, NULL); }                                         /* both finish on the worker meanwhile */
    if (!mk8_job_ready(q, &a) || !mk8_job_ready(q, &b)) return 6;
    if (mk8_sb_skips != 2) return 7;
    /* a draw into a probe (drawn once) is never skipped: it waits for its build in full */
    BuildJob c = {0};
    jobq_submit(q, &c, slow, (void *)(uintptr_t)60);
    target(&probe_t);
    frame_no++;
    if (!mk8_job_ready(q, &c) || atomic_load(&c.state) != JOB_DONE) return 8;
    /* nor one whose target has no image yet */
    BuildJob d = {0};
    jobq_submit(q, &d, slow, (void *)(uintptr_t)60);
    screen_t.backend = NULL; target(&screen_t);
    frame_no++;
    if (!mk8_job_ready(q, &d) || atomic_load(&d.state) != JOB_DONE) return 9;
    /* nor one whose screen-sized target no pass has begun on yet (not cleared: no contents) */
    BuildJob e = {0};
    jobq_submit(q, &e, slow, (void *)(uintptr_t)60);
    screen_t.backend = &screen_b; screen_b.mk8_begun = false; target(&screen_t);
    frame_no++;
    if (!mk8_job_ready(q, &e) || atomic_load(&e.state) != JOB_DONE) return 11;
    return mk8_sb_skips == 2 ? 0 : 10;
}
''', encoding='utf-8')
            from host import TOOLS
            dep_include = DEPS/'include' if TOOLS.name and __import__('os').name == 'nt' else TOOLS/'deps/linux/include'
            exe = out/'budget.exe'
            env = dict(os.environ, ZIG_GLOBAL_CACHE_DIR=str(ROOT/'local/native-tools/cache'))
            build = subprocess.run([*cflags(), '-O2',
                                    '-DLOG(...)=((void)0)', '-I'+str(runtime/'nvn'), '-I'+str(runtime), '-I'+str(dep_include),
                                    str(source), str(runtime/'nvn/buildsync.c'), '-o', str(exe)],
                                   env=env, capture_output=True, text=True)
            self.assertEqual(build.returncode, 0, build.stderr[-3000:])
            subprocess.run([str(exe), 'timing'], check=True, timeout=30)
            subprocess.run([str(exe), 'split'], check=True, timeout=30,
                           env=dict(os.environ, MK8_SHADER_WAIT_MS='4', MK8_TRACE_SHADER_TARGETS='1'))
            subprocess.run([str(exe)], check=True, timeout=30,
                           env=dict(os.environ, MK8_SHADER_WAIT_MS='8'))
            subprocess.run([str(exe), 'off'], check=True, timeout=30, env=dict(os.environ, MK8_SHADER_WAIT_MS='-1'))
            unset = {k: v for k, v in os.environ.items() if k != 'MK8_SHADER_WAIT_MS'}
            subprocess.run([str(exe), 'default'], check=True, timeout=30, env=unset)

    def test_boundaries_are_checked(self):
        with tempfile.TemporaryDirectory() as folder:
            runtime = Path(folder)
            (runtime/'nvn/vulkan').mkdir(parents=True)
            (runtime/'nvn/buildsync.c').write_text('int x;\n')
            (runtime/'nvn/vulkan/exec.c').write_text('int y;\n')
            with self.assertRaises(ValueError):
                shader_budget.prepare(runtime)


if __name__ == '__main__':
    unittest.main()

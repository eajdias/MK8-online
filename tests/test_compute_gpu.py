"""Without the heap import, compute results stay on the GPU: draws bind them and guest memory gets them once done."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'toolchain'))
from host import DEPS, prepare_host_sources
from native import DEFAULT_COMPILER, cflags, dep_include
import compute_gpu


def between(text, start, end):
    i = text.index(start)
    return text[i:text.index(end, i)]


FIXTURE = r'''
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <pthread.h>
#include <vulkan/vulkan.h>
#define LOG(...) ((void)0)
#define HEAP_MAX (4ull << 20)
static uint8_t guest[HEAP_MAX] __attribute__((aligned(4096)));  /* (pages count from HEAP_BASE) */
#define HEAP_BASE ((uint64_t)(uintptr_t)guest)
#define GPU_READ_PAGE_SHIFT 16
#define GMAP_MAX 16
typedef void *VmaAllocation;
static struct { VkPhysicalDeviceProperties props; void *vma; } g_vk;
static VkBuffer gmem_buf;  /* (no import) */
static uint64_t gmem_size;
static uint64_t gmem_direct_limit(void) { return 0; }
static void gpu_read_mark(uint64_t a, uint64_t s) { (void)a; (void)s; }
typedef struct { uint64_t addr, size; } Range;
typedef struct { uint64_t x[8]; } CmdRec;
static struct { Range vbuf[16], ubuf[6][18], sbuf[6][16]; } st;
static __thread const char *wait_why;
typedef struct { VkBuffer buf; VkDeviceSize off; void *ptr; } VkSpan;
typedef struct { VkBuffer buf; VmaAllocation mem; uint8_t *ptr; uint64_t size, used, seq; } Chunk;
static uint8_t arena[1 << 20] __attribute__((aligned(256)));
static Chunk chunk0 = {(VkBuffer)(uintptr_t)0x77, (VmaAllocation)(uintptr_t)0x99, arena, sizeof arena, 0, 0};
static Chunk *chunks = &chunk0;
static int nchunks = 1;
static uint32_t gmap_tab[(GMAP_MAX + 1) * 4];
static uint64_t pending = 1, done_seq;  /* the submission being recorded, the last one done */
static int flushes, barriers, copies, invalidations;
static uint64_t vk_pending_seq(void) { return pending; }
static VkSpan vk_transient(uint64_t size, uint64_t align) {
    uint64_t off = (chunk0.used + align - 1) & ~(align - 1);
    if (off + size > chunk0.size) abort();
    chunk0.used = off + size;
    chunk0.seq = pending;
    return (VkSpan){chunk0.buf, off, arena + off};
}
static void vk_full_barrier(VkCommandBuffer cb) { (void)cb; barriers++; }
static void stub_copy(VkCommandBuffer cb, VkBuffer src, VkBuffer dst, uint32_t n, const VkBufferCopy *c) {
    (void)cb;  /* (the GPU, here and now: both buffers are the one chunk) */
    if (src != chunk0.buf || dst != chunk0.buf || n != 1) abort();
    memmove(arena + c->dstOffset, arena + c->srcOffset, c->size);
    copies++;
}
#define vkCmdCopyBuffer stub_copy
static void vmaInvalidateAllocation(void *v, VmaAllocation a, VkDeviceSize o, VkDeviceSize s) {
    (void)v; (void)o; (void)s;
    if (a != chunk0.mem) abort();
    invalidations++;
}
static void mk8_cw_clear(void);
static void mk8_cwg_retire(uint64_t done);
static void renderer_flush(void) {  /* submit, wait (vk_wait_seq writes results back), gpu_read_clear */
    flushes++;
    done_seq = pending++;
    mk8_cwg_retire(done_seq);
    mk8_cw_clear();
}
static uint64_t submit_seq;  /* (par_exec_run.py tags compute writes with the next submission) */
#define MK8FL_NOTE() do {} while (0)  /* (flush_causes.py diagnostics: off here) */
'''

CHECKS = r'''
#define G(off) (HEAP_BASE + (off))
static CmdRec r;
/* (the cases set st's bindings directly: count them as rebound, as CMD_BIND_* does for translator_memo.py) */
static int waits(bool indexed) {
#ifdef MK8_CW_BIND_REVS
    for (int k = 0; k < 7; k++) mk8_cw_bind_rev[k]++;
#endif
    int f = flushes; mk8_cw_before_draw(&r, indexed); return flushes - f;
}
/* A storing dispatch over sbufs [a, a + n): prepare, run (the "shader" writes value into its copy), finish, mark. */
static void dispatch(uint64_t a, uint64_t n, uint8_t value, bool store) {
    memset(&st.sbuf, 0, sizeof st.sbuf);
    st.sbuf[5][0] = (Range){a, n};
    memset(gmap_tab, 0, sizeof gmap_tab);
    mk8_cwg_prepare((VkCommandBuffer)0);
    if (mk8_cwg_fast.buffer && store) {
        uint32_t m = gmap_tab[GMAP_MAX * 4];
        for (uint32_t i = 0; i < m; i++) {  /* the shader finds guest offsets through the table */
            uint64_t lo = gmap_tab[i * 4], len = gmap_tab[i * 4 + 1], word = gmap_tab[i * 4 + 2];
            uint8_t *copy = arena + mk8_cwg_fast.offset + word * 4;
            for (uint64_t b = 0; b < len; b++)
                if (HEAP_BASE + lo + b >= a && HEAP_BASE + lo + b < a + n) copy[b] = (uint8_t)(copy[b] + value);
        }
    }
    mk8_cwg_finish(store);
    if (store) mk8_cw_mark(a, n);
}
int main(int argc, char **argv) {
    int mode = atoi(argv[1]);
    for (uint64_t i = 0; i < HEAP_MAX; i++) guest[i] = (uint8_t)i;
    if (mode == 1) {  /* MK8_CW_GPU=0: the old path, every pending read waits */
        dispatch(G(0x1000), 0x180, 1, true);
        st.vbuf[0] = (Range){G(0x1000), 0x100};
        if (mk8_cwg_fast.buffer || mk8_cwg_n || waits(false) != 1) return 10;
        return 0;
    }
    /* 1. A dispatch's results: table over a transient copy, then a live result. */
    dispatch(G(0x1000), 0x180, 1, true);
    if (gmap_tab[GMAP_MAX * 4] != 1 || gmap_tab[0] != 0x1000 || gmap_tab[1] != 0x180 || mk8_cwg_n != 1) return 1;
    if (guest[0x1000] != 0x00) return 2;  /* (not written back while the GPU may still run it) */
    /* 2. A vertex stream inside it: no wait, the draw binds the result's buffer. */
    st.vbuf[0] = (Range){G(0x1040), 0x100};
    if (waits(false)) return 3;
    VkBuffer b; VkDeviceSize o;
    chunk0.seq = 0; pending = 5;
    if (!mk8_cwg_bind(G(0x1040), 0x100, &b, &o) || b != chunk0.buf || arena[o] != (uint8_t)(0x40 + 1)) return 4;
    if (chunk0.seq != 5) return 5;  /* (the ring keeps the chunk until that draw's submission is done) */
    /* 3. The same 64 KB page but other bytes: no wait either. */
    st.vbuf[0] = (Range){G(0x2000), 0x100};
    if (waits(false) || mk8_cwg_bind(G(0x2000), 0x100, &b, &o)) return 6;
    /* 4. Unsized stream (1 MB assumed) over it: waits, and the wait writes the results back. */
    st.vbuf[0] = (Range){G(0x0f00), 0};
    if (waits(false) != 1 || mk8_cwg_n || guest[0x1000] != 0x01 || guest[0x117f] != (uint8_t)(0x7f + 1) || guest[0x1180] != 0x80 ||
        guest[0x0fff] != 0xff || invalidations != 1) return 7;
    /* 5. Partial overlap: waits. */
    dispatch(G(0x3000), 0x100, 2, true);
    st.vbuf[0] = (Range){G(0x30c0), 0x80};
    if (waits(false) != 1 || guest[0x30c0] != (uint8_t)(0xc0 + 2) || guest[0x3100] != 0x00) return 8;
    /* 6. A chain: the second dispatch starts from the first one's results (GPU copy), the newest holds both. */
    memset(&st.vbuf, 0, sizeof st.vbuf);
    int c0 = copies;
    dispatch(G(0x5000), 0x100, 3, true);
    dispatch(G(0x5080), 0x100, 4, true);  /* overlaps [0x5080, 0x5100) of the first */
    if (copies != c0 + 1 || mk8_cwg_n != 2) return 9;
    if (!mk8_cwg_bind(G(0x5080), 0x80, &b, &o) || arena[o] != (uint8_t)(0x80 + 3 + 4) || arena[o + 0x80] != (uint8_t)(0x00 + 4)) return 11;
    st.vbuf[0] = (Range){G(0x5000), 0x100};  /* the newest that overlaps holds only part of it: wait */
    if (waits(false) != 1) return 12;
    if (guest[0x5000] != 3 || guest[0x5080] != (uint8_t)(0x80 + 7) || guest[0x5100] != (uint8_t)(0x00 + 4)) return 13;
    /* 7. Lifetime: only results whose submission is done go back. */
    memset(&st.vbuf, 0, sizeof st.vbuf);
    dispatch(G(0x6000), 0x40, 5, true);       /* submission `pending` */
    pending++;
    dispatch(G(0x7000), 0x40, 6, true);       /* the next one */
    mk8_cwg_retire(pending - 1);
    if (mk8_cwg_n != 1 || guest[0x6000] != 5 || guest[0x7000] != 0x00) return 14;
    mk8_cwg_retire(pending);
    if (mk8_cwg_n || guest[0x7000] != 6) return 15;
    mk8_cw_clear();
    /* 8. 16-bit indices from a result: no wait with sized streams, a wait with an unsized one. */
    dispatch(G(0x8000), 0x100, 7, true);
    r.x[0] = 4; r.x[1] = 1; r.x[2] = 0x40; r.x[3] = G(0x8000);
    st.vbuf[0] = (Range){G(0x20000), 0x1000};
    if (waits(true)) return 16;
    st.vbuf[1] = (Range){G(0x30000), 0};
    if (waits(true) != 1) return 17;
    memset(&st.vbuf, 0, sizeof st.vbuf);
    /* 9. 8-bit indices are widened on the CPU: wait. */
    dispatch(G(0x8000), 0x100, 1, true);
    r.x[1] = 0;
    if (waits(true) != 1) return 18;
    /* 10. A dispatch that only reads: no live result; one too large keeps the old path and every read waits. */
    dispatch(G(0x9000), 0x100, 0, false);
    if (mk8_cwg_n || mk8_cwg_fast.buffer) return 19;
    dispatch(G(0x10000), 9ull << 20, 1, true);
    st.vbuf[0] = (Range){G(0x200000), 0x100};
    if (!mk8_cwg_unsafe || waits(false) != 1 || mk8_cwg_unsafe) return 20;
    /* 11. Uniform buffers: no wait when clear of the results, a wait inside them (copied on the CPU). */
    memset(&st.vbuf, 0, sizeof st.vbuf);
    dispatch(G(0xa000), 0x100, 1, true);
    st.ubuf[0][3] = (Range){G(0xa200), 0x100};
    if (waits(false)) return 21;
    st.ubuf[0][3] = (Range){G(0xa000), 0x100};
    if (waits(false) != 1 || guest[0xa000] != 1) return 22;
    memset(&st.ubuf, 0, sizeof st.ubuf);
    /* 12. A full table flushes first. */
    for (int i = 0; i < CWG_MAX; i++) dispatch(G(0x100000 + i * 0x100), 0x40, 1, true);
    int f = flushes;
    dispatch(G(0x300000), 0x40, 1, true);
    if (flushes != f + 1 || mk8_cwg_n != 1) return 23;
    return 0;
}
'''


@unittest.skipUnless(DEFAULT_COMPILER.is_file(), 'Native compiler required')
class ComputeGpuTests(unittest.TestCase):
    def test_results_bind_on_the_gpu_and_return_to_guest_memory(self):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder)
            runtime = prepare_host_sources(ROOT/'upstream/smm2recomp/recomp', out)
            text = (runtime/'nvn/vulkan/exec.c').read_text(encoding='utf-8')
            forward = between(text, '// MK8 (toolchain/compute_gpu.py): compute results kept on the GPU', 'static void cq_resolve_done(')
            track = between(text, '// MK8 (toolchain/compute_flush.py): guest memory written', 'static void gpu_read_clear(void) {')
            # (thread_local_statics.py makes gx_tab _Thread_local: end at the start of its line)
            gx = text.rindex('\n', 0, text.index('uint32_t gx_tab[(GMAP_MAX + 1) * 4];')) + 1
            impl = between(text, '// ---- MK8 (toolchain/compute_gpu.py): compute results on the GPU', text[gx:text.index('\n', gx)])
            readers = between(text, '// MK8: CPU copies at a command boundary', 'static void dispatch_compute(')
            draw = between(text, '// Vertex streams and indices the draw binds in place', 'static void draw(CmdRec *r, bool indexed) {')
            draw = draw.split('// pipe_revision covers every ExecState input read by pipe_key', 1)[0]
            source = out/'cwg.c'
            revs = '#define MK8_CW_BIND_REVS\n' if 'mk8_cw_bind_rev' in track else ''  # (translator_memo.py's binding revisions)
            source.write_text(FIXTURE + forward + track + impl + readers + draw + revs + CHECKS, encoding='utf-8')
            exe = out/'cwg.exe'
            env = dict(os.environ, ZIG_GLOBAL_CACHE_DIR=str(ROOT/'local/native-tools/cache'))
            build = subprocess.run([*cflags(), '-I'+str(dep_include()), '-O2', '-I'+str(DEPS/'include'),
                                    str(source), '-o', str(exe)], env=env, capture_output=True, text=True)
            self.assertEqual(build.returncode, 0, build.stderr[-3000:])
            clean = {k: v for k, v in os.environ.items() if k not in ('MK8_CW_GPU', 'MK8_DEFER_COMPUTE_FLUSH')}
            for mode, options in [(0, {}), (0, {'MK8_CW_GPU': '1'}), (1, {'MK8_CW_GPU': '0'})]:
                run = subprocess.run([str(exe), str(mode)], env=dict(clean, **options), timeout=30)
                self.assertEqual(run.returncode, 0, f'check {run.returncode} failed ({options})')

    def test_draw_and_dispatch_use_the_results(self):
        with tempfile.TemporaryDirectory() as folder:
            runtime = prepare_host_sources(ROOT/'upstream/smm2recomp/recomp', Path(folder))
            text = (runtime/'nvn/vulkan/exec.c').read_text(encoding='utf-8')
            self.assertIn('if (!gmem_buf) { mk8_cwg_prepare(cb); return; }', text)
            self.assertIn('mk8_cwg_fast.buffer ? mk8_cwg_fast : gfast_info()', text)
            self.assertIn('    mk8_cwg_finish(cp->si->uses_gmem_store);', text)
            self.assertIn('{ cq_resolve_done(seq); mk8_cwg_retire(seq); }', text)
            self.assertIn('    mk8_cwg_retire(done);  // (compute_gpu.py', text)
            self.assertIn('if (v.addr && v.size && (mk8_cwg_bind(v.addr, v.size, &dbuf, &doff) ||', text)
            self.assertIn('mk8_cwg_idx = iaddr % isz == 0 && mk8_cwg_bind(', text)
            # (each submit: no live result and nothing untracked clears the page marks; exact unguarded-copy count)
            self.assertIn('if (mk8_cwg_used && !mk8_cwg_unsafe && !__atomic_load_n(&mk8_cwg_n, __ATOMIC_ACQUIRE)) mk8_cw_clear();', text)
            self.assertIn('mk8_cwg_find((uint64_t)(uintptr_t)data, size) != -2', text)

    def test_boundaries_are_checked_before_writing(self):
        with tempfile.TemporaryDirectory() as folder:
            runtime = Path(folder)
            (runtime/'nvn/vulkan').mkdir(parents=True)
            original = compute_gpu.FORWARD_ANCHOR + compute_gpu.WAIT_OLD
            (runtime/'nvn/vulkan/exec.c').write_text(original, encoding='utf-8')
            with self.assertRaises(ValueError):
                compute_gpu.prepare(runtime)
            self.assertEqual((runtime/'nvn/vulkan/exec.c').read_text(encoding='utf-8'), original)


if __name__ == '__main__':
    unittest.main()

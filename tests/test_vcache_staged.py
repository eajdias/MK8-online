"""Without the heap import, vertex/index ranges come from the device-local cache, refreshed only where the CPU wrote."""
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
import vcache_staged


def between(text, start, end):
    i = text.index(start)
    return text[i:text.index(end, i)]


FIXTURE = r'''
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <vulkan/vulkan.h>
#define LOG(...) ((void)0)
#define MK8PX_SHARED() ((void)0)  /* (px_thread_state.py: the shared-state lock of a parallel phase; one thread here) */
static uint64_t mk8hz_vc[4];  /* (px_hazards.py: vertex-cache counters) */
static bool mk8px_phase_now(void) { return false; }  /* (no parallel phase) */
#define MK8_DP_SCOPE(kind) ((void)0)  /* (draw_profile.inc: MK8_DRAW_PROFILE off) */
#define HEAP_MAX (4ull << 20)
static uint8_t guest[HEAP_MAX] __attribute__((aligned(4096)));  /* (pages count from HEAP_BASE) */
#define HEAP_BASE ((uint64_t)(uintptr_t)guest)
typedef void *VmaAllocation;
typedef struct { int usage; } VmaAllocationCreateInfo;
#define VMA_MEMORY_USAGE_AUTO_PREFER_DEVICE 1
typedef struct { VkBuffer buf; VkDeviceSize off; uint8_t *ptr; } VkSpan;
static struct { VkPhysicalDeviceProperties props; void *vma; VkDevice dev; } g_vk;
static struct { struct { uint64_t addr, size; } sbuf[6][16]; } st;  /* (vc_mark_sbufs: unused here) */
static VkBuffer gmem_buf;  /* (no import) */
static uint64_t gmem_size, gmem_tried, submit_seq, pend = 1, done;
static int reads_marked;
static uint64_t kernel_heap_size(void) { return HEAP_MAX; }
static void gmem_info(void) {}
static uint64_t gmem_direct_limit(void) { return HEAP_MAX; }
static void gpu_read_mark(uint64_t a, uint64_t s) { (void)a; (void)s; reads_marked++; }
static uint64_t SDL_GetTicksNS(void) { return 0; }
static uint64_t vk_pending_seq(void) { return pend; }
static uint64_t vk_completed_seq(void) { return done; }
static void vk_wait_seq(uint64_t s) { (void)s; }
static uint64_t vk_frame_counter(void) { return pend; }
/* the OS's write tracking: pages the test marks, reset when asked (as GetWriteWatch with WRITE_WATCH_FLAG_RESET) */
static bool dirty[HEAP_MAX / 4096];
static int plat_written_pages(uint64_t addr, uint64_t size, uint64_t *pages, int max, uint64_t *page) {
    int n = 0;
    for (uint64_t p = (addr - HEAP_BASE) / 4096; p < (addr - HEAP_BASE + size) / 4096; p++)
        if (dirty[p]) { if (n < max) pages[n] = HEAP_BASE + p * 4096; n++; dirty[p] = false; }
    *page = 4096;
    return n;
}
/* the upload ring and the device-local buffers, in host memory */
static uint8_t ring[8 << 20];
static uint64_t ring_used;
#define RING ((VkBuffer)(uintptr_t)0x5151)
static VkSpan vk_transient_copy(const void *data, uint64_t size, uint64_t align) {
    ring_used = (ring_used + align - 1) & ~(align - 1);
    VkSpan s = {RING, ring_used, ring + ring_used};
    memcpy(ring + ring_used, data, size);
    ring_used += size;
    return s;
}
static VkCommandBuffer vk_upload_cmd(void) { return (VkCommandBuffer)(uintptr_t)1; }
static uint64_t copied;
static void vkCmdCopyBuffer_(VkCommandBuffer cb, VkBuffer src, VkBuffer dst, uint32_t n, const VkBufferCopy *r) {
    (void)cb;
    for (uint32_t i = 0; i < n; i++) {
        const uint8_t *from = src == RING ? ring : (const uint8_t *)(uintptr_t)src;
        memcpy((uint8_t *)(uintptr_t)dst + r[i].dstOffset, from + r[i].srcOffset, r[i].size);
        copied += r[i].size;
    }
}
#define vkCmdCopyBuffer vkCmdCopyBuffer_
static VkResult vmaCreateBuffer(void *a, const VkBufferCreateInfo *bi, const VmaAllocationCreateInfo *ai, VkBuffer *b,
                                VmaAllocation *m, void *info) {
    (void)a; (void)ai; (void)info;
    *b = (VkBuffer)(uintptr_t)calloc(1, bi->size);
    *m = NULL;
    return VK_SUCCESS;
}
static void vmaDestroyBuffer(void *a, VkBuffer b, VmaAllocation m) { (void)a; (void)m; free((void *)(uintptr_t)b); }
#define vkGetDeviceProcAddr(d, n) NULL
#define vkAllocateMemory(...) VK_ERROR_OUT_OF_HOST_MEMORY
#define vkCreateBuffer(...) VK_ERROR_OUT_OF_HOST_MEMORY
#define vkBindBufferMemory(...) VK_SUCCESS
#define vkDestroyBuffer(...) ((void)0)
#define vkFreeMemory(...) ((void)0)
'''

CHECKS = r'''
static void submit(void) { vc_flush(); pend++; done = pend - 1; ring_used = 0; }
static bool same(VkBuffer b, VkDeviceSize off, uint64_t addr, uint64_t size) {
    return !memcmp((uint8_t *)(uintptr_t)b + off, (const void *)(uintptr_t)addr, size);
}
int main(int argc, char **argv) {
    int mode = argc > 1 ? atoi(argv[1]) : 0;  /* 0: staged cache on (default), 1: MK8_VCACHE_STAGED=0 */
    for (uint64_t i = 0; i < HEAP_MAX; i++) guest[i] = (uint8_t)(i * 7 + 3);
    uint64_t a = HEAP_BASE + 0x10100, size = 0x1F000;  /* (pages 0x10..0x2f) */
    VkBuffer b = 0;
    VkDeviceSize off = 0;
    bool hit = guest_direct(a, size, &b, &off);
    if (mode == 1) return hit ? 30 : 0;  /* switched off: the per-draw copies as before */
    if (!hit || !b) return 1;
    if (!reads_marked) return 2;  /* (a later in-stream CPU update to these pages flushes first) */
    submit();
    if (copied != 0x20000) return 3;  /* first use: the whole page range */
    if (!same(b, off, a, size)) return 4;
    /* the CPU rewrites one page: only that page is copied, at submission, with its new bytes */
    memset(guest + 0x18000, 0xAB, 4096);
    dirty[0x18] = true;
    copied = 0;
    VkBuffer b2 = 0;
    VkDeviceSize off2 = 0;
    if (!guest_direct(a, size, &b2, &off2) || b2 != b || off2 != off) return 5;
    submit();
    if (copied != 4096) return 6;
    if (!same(b, off, a, size)) return 7;
    /* nothing written: nothing copied */
    copied = 0;
    if (!guest_direct(a, size, &b2, &off2)) return 8;
    submit();
    if (copied != 0) return 9;
    /* two separate written pages: two runs */
    guest[0x11000] ^= 0xFF; dirty[0x11] = true;
    guest[0x2e000] ^= 0xFF; dirty[0x2e] = true;
    if (!guest_direct(a, size, &b2, &off2)) return 10;
    submit();
    if (copied != 2 * 4096 || !same(b, off, a, size)) return 11;
    /* pages a storing shader may write are never cached: the draw copies them as before */
    vc_mark_gpu(0x200000, 0x210000);
    VkBuffer b3 = 0;
    VkDeviceSize off3 = 0;
    if (guest_direct(HEAP_BASE + 0x200000, 0x8000, &b3, &off3)) return 12;
    return 0;
}
'''


@unittest.skipUnless(DEFAULT_COMPILER.is_file(), 'Native compiler required')
class VcacheStagedNativeTests(unittest.TestCase):
    def test_cache_refreshes_written_pages_from_guest_memory(self):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder)
            runtime = prepare_host_sources(ROOT/'upstream/smm2recomp/recomp', out/'host')
            text = (runtime/'nvn/vulkan/exec.c').read_text(encoding='utf-8')
            cache = between(text, '// ---- vertex / index cache', 'static int g_cs_n;')
            source = out/'vcs.c'
            source.write_text(FIXTURE + cache + CHECKS, encoding='utf-8')
            exe = out/'vcs.exe'
            env = dict(os.environ, ZIG_GLOBAL_CACHE_DIR=str(ROOT/'local/native-tools/cache'))
            build = subprocess.run([*cflags(), '-I'+str(dep_include()), '-O2', '-I'+str(DEPS/'include'),
                                    str(source), '-o', str(exe)], env=env, capture_output=True, text=True)
            self.assertEqual(build.returncode, 0, build.stderr[-3000:])
            clean = {k: v for k, v in os.environ.items() if k not in ('MK8_VCACHE_STAGED', 'LARECOMP_VK_VCACHE')}
            for mode, options in [(0, {}), (1, {'MK8_VCACHE_STAGED': '0'})]:
                run = subprocess.run([str(exe), str(mode)], env=dict(clean, **options), timeout=30)
                self.assertEqual(run.returncode, 0, f'check {run.returncode} failed ({options})')


class VcacheStagedTests(unittest.TestCase):
    def test_boundaries_are_checked_before_writing(self):
        with tempfile.TemporaryDirectory() as folder:
            runtime = Path(folder)
            (runtime/'nvn/vulkan').mkdir(parents=True)
            original = vcache_staged.GUEST_OLD + vcache_staged.LOOKUP_OLD
            (runtime/'nvn/vulkan/exec.c').write_text(original, encoding='utf-8')
            with self.assertRaises(ValueError):
                vcache_staged.prepare(runtime)
            self.assertEqual((runtime/'nvn/vulkan/exec.c').read_text(encoding='utf-8'), original)

    def test_prepared_once_and_idempotent(self):
        with tempfile.TemporaryDirectory() as folder:
            runtime = prepare_host_sources(ROOT/'upstream/smm2recomp/recomp', Path(folder))
            path = runtime/'nvn/vulkan/exec.c'
            text = path.read_text(encoding='utf-8')
            self.assertEqual(text.count('if (nc && !gmem_buf) {  // MK8 (toolchain/vcache_staged.py)'), 1)
            self.assertEqual(text.count('(!gmem_buf && !mk8_vc_staged())'), 2)
            vcache_staged.prepare(runtime)
            self.assertEqual(path.read_text(encoding='utf-8'), text)


if __name__ == '__main__':
    unittest.main()

"""Clears drop only the cleared texture's feedback snapshot, and compute dispatches keep depth snapshots."""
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
import snapshot_precise


def between(text, start, end):
    i = text.index(start)
    return text[i:text.index(end, i)]


FIXTURE = '''#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#define LOG(...) printf(__VA_ARGS__)
typedef void *VkImage;
typedef uint32_t VkImageAspectFlags;
typedef int VkFormat;
#define VK_NULL_HANDLE NULL
#define VK_FORMAT_R32_SFLOAT 100
#define VK_FORMAT_D32_SFLOAT 126
#define VK_IMAGE_ASPECT_COLOR_BIT 1u
#define VK_IMAGE_ASPECT_DEPTH_BIT 2u
typedef struct { VkImage image; VkFormat format; VkImageAspectFlags aspect; } TexBackend;
typedef struct { TexBackend *backend; } NvnTexture;
static int shadow_all;  // (mk8_shadow_array_written(NULL) calls: every shadow array copy dropped)
static void mk8_shadow_array_written(VkImage image) { if (!image) shadow_all++; }
static int mk8hz_on = 0;  /* (px_hazards.py diagnostics: off here) */
static void mk8hz_snap_inval(int i) { (void)i; }
'''

CHECKS = '''
static int images[3];
static TexBackend backends[3] = {{&images[0], VK_FORMAT_D32_SFLOAT, VK_IMAGE_ASPECT_DEPTH_BIT},
                                 {&images[1], 50, VK_IMAGE_ASPECT_COLOR_BIT}, {&images[2], 51, VK_IMAGE_ASPECT_COLOR_BIT}};
static NvnTexture textures[3] = {{&backends[0]}, {&backends[1]}, {&backends[2]}};
static void snapshot_all(void) {  // (as resolve_feedback records them)
    for (int i = 0; i < 3; i++) {
        snap_tex[i] = &textures[i];
        snap_ok[i] = true;
        mk8_snap_sources[i] = backends[i].image;
        mk8_snap_aspect[i] = backends[i].aspect;
    }
}
static int kept(void) { return (snap_ok[0] ? 1 : 0) | (snap_ok[1] ? 2 : 0) | (snap_ok[2] ? 4 : 0); }
int main(int argc, char **argv) {
    bool precise = atoi(argv[1]) != 0;
    snapshot_all();
    mk8_snap_dispatched();
    if (kept() != (precise ? 1 : 0)) return 1;  // only the depth snapshot survives a dispatch
    if (shadow_all != 1) return 2;              // (shadow array copies are still dropped by it)
    snapshot_all();
    mk8_snap_cleared(&textures[1]);
    if (kept() != (precise ? 5 : 0)) return 3;  // a colour clear drops that texture's snapshot only
    snapshot_all();
    mk8_snap_cleared(&textures[0]);
    if (kept() != (precise ? 6 : 0)) return 4;  // a depth clear drops the depth snapshot only
    snapshot_all();
    mk8_snap_cleared(NULL);
    if (kept() != 0) return 5;                  // an unknown target drops everything
    return 0;
}
'''


class SnapshotPreciseTests(unittest.TestCase):
    def test_clears_and_dispatches_use_the_precise_invalidation(self):
        with tempfile.TemporaryDirectory() as folder:
            runtime = prepare_host_sources(ROOT/'upstream/smm2recomp/recomp', Path(folder))
            path = runtime/'nvn/vulkan/exec.c'
            text = path.read_text(encoding='utf-8')
            dispatch = between(text, 'static void dispatch_compute(', 'if (!st.program')
            self.assertIn('mk8_snap_dispatched();', dispatch)
            for reason, call in (('clear-color', 'mk8_snap_cleared((int)r->x[0] < st.rt.ncolor ? st.rt.color[(int)r->x[0]] : NULL);'),
                                 ('clear-texture', 'mk8_snap_cleared(t);'), ('clear-depth', 'mk8_snap_cleared(st.rt.depth);')):
                self.assertIn(call, text[text.index(f'snap_reason = "{reason}";'):][:250])
            self.assertNotIn('snap_reason = "compute"; snapshots_invalidate(NULL);', text)
            # (copies and uploads into textures still drop every snapshot)
            self.assertIn('snap_reason = "tex2tex"; snapshots_invalidate(NULL);', text)
            self.assertIn('snap_reason = "buf2tex"; snapshots_invalidate(NULL);', text)
            self.assertIn('mk8_snap_aspect[si] = src->aspect;', between(text, 'static void resolve_feedback(', 'snap_ok[si] = true;'))
            snapshot_precise.prepare(runtime)
            self.assertEqual(path.read_text(encoding='utf-8'), text)

    def test_boundaries_are_checked_before_writing(self):
        with tempfile.TemporaryDirectory() as folder:
            runtime = Path(folder)
            (runtime/'nvn/vulkan').mkdir(parents=True)
            original = snapshot_precise.ASPECT_OLD + '\n' + snapshot_precise.INVALIDATE_OLD + '\n'
            (runtime/'nvn/vulkan/exec.c').write_text(original, encoding='utf-8')
            with self.assertRaises(ValueError):
                snapshot_precise.prepare(runtime)
            self.assertEqual((runtime/'nvn/vulkan/exec.c').read_text(encoding='utf-8'), original)


@unittest.skipUnless(DEFAULT_COMPILER.is_file(), 'Native compiler required')
class SnapshotPreciseNativeTests(unittest.TestCase):
    def test_which_snapshots_survive(self):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder)
            runtime = prepare_host_sources(ROOT/'upstream/smm2recomp/recomp', out/'host')
            text = (runtime/'nvn/vulkan/exec.c').read_text(encoding='utf-8')
            # (the slot arrays are _Thread_local once the parallel translation patches ran: start at the line)
            start = text.rindex('\n', 0, text.index('NvnTexture *snap_tex[8];')) + 1
            block = between(text, text[start:text.index('\n', start)], 'typedef struct { NvnTexture *key;')
            source = out/'snap.c'
            source.write_text(FIXTURE + block + CHECKS, encoding='utf-8')
            exe = out/'snap.exe'
            env = dict(os.environ, ZIG_GLOBAL_CACHE_DIR=str(ROOT/'local/native-tools/cache'))
            build = subprocess.run([*cflags(), '-I'+str(dep_include()), '-O2', '-I'+str(DEPS/'include'),
                                    str(source), '-o', str(exe)], env=env, capture_output=True, text=True)
            self.assertEqual(build.returncode, 0, build.stderr[-3000:])
            clean = {k: v for k, v in os.environ.items() if k != 'MK8_SNAP_PRECISE'}
            for value, precise in [(None, 1), ('1', 1), ('0', 0)]:
                run_env = dict(clean, **({'MK8_SNAP_PRECISE': value} if value is not None else {}))
                run = subprocess.run([str(exe), str(precise)], env=run_env, capture_output=True, text=True, timeout=30)
                self.assertEqual(run.returncode, 0, f'MK8_SNAP_PRECISE={value}: check {run.returncode} failed')


if __name__ == '__main__':
    unittest.main()

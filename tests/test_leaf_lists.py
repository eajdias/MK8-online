"""The submission fence scan skips marked leaf and tree lists and still finds every fence and touches every list."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'toolchain'))
from host import DEPS, prepare_host_sources
from native import DEFAULT_COMPILER, cflags, compiler_env, dep_include
import leaf_lists


def between(text, start, end):
    i = text.index(start)
    return text[i:text.index(end, i)]


HARNESS = r'''
#include <stddef.h>
#include <stdlib.h>
#include <string.h>
#include <stdio.h>
#undef NDEBUG
#include <assert.h>
#include "nvn/nvn.h"
#undef NVN
#define NVN(name) static void name(Cpu *c)
void rt_log(const char *fmt, ...) { (void)fmt; }
void rt_fatal_trace(void) { abort(); }
static NvnCmdBuf the_cb;
static NvnCmdBuf *cb_of(uint64_t guest) { (void)guest; return &the_cb; }
static uint64_t cmd_used(NvnCmdBuf *cb) { (void)cb; return 0; }
static void trace_call(Cpu *c, const char *what) { (void)c; (void)what; }
static NvnSync syncs[8];
static NvnSync *sync_of(uint64_t guest) { return &syncs[guest - 1]; }
static uint64_t touched[256];
static int ntouched;
void mk8_list_touch(uint64_t handle) { assert(ntouched < 256); touched[ntouched++] = handle; }
/*RECORDERS*/
/*SCAN*/
static Cpu *c;
static void begin(void) {
    NvnCmdBuf *cb = &the_cb;
    cb->buf_used = 0;
/*BEGIN*/}
static uint8_t *end(void) {
    NvnCmdBuf *cb = &the_cb;
    rec(c, cb, CMD_END, 0);
/*ALLOC*/    assert(list);
/*END*/    (void)start; (void)end;
    cb->buf_used = 0;
    return list;
}
static void draw(void) { Snap s = snap(c); record(c, CMD_BIND_PROGRAM, 0, &s); s = snap(c); record(c, CMD_DRAW_ELEMENTS, 0, &s); }
static void fence(uint64_t id) { c->x[2] = id; nvnCommandBufferFenceSync(c); }
static void call(int n, const uint64_t *h) { c->x[1] = (uint64_t)n; c->x[2] = (uint64_t)(uintptr_t)h; nvnCommandBufferCallCommands(c); }
static uint64_t leaf(void) { begin(); draw(); draw(); return (uint64_t)(uintptr_t)end(); }
static uint64_t mark(uint64_t list) { return ((CmdRec *)(uintptr_t)list)->x[6]; }
int main(int argc, char **argv) {
    c = calloc(1, sizeof *c); assert(c);
    uint64_t l1 = leaf(), l2 = leaf();
    begin(); draw(); fence(1); uint64_t f = (uint64_t)(uintptr_t)end();          /* a fence: walked */
    begin(); uint64_t h12[2] = {l1, l2}, h1[1] = {l1};
    call(2, h12); draw(); call(1, h1); uint64_t tree = (uint64_t)(uintptr_t)end(); /* calls only leaves */
    begin(); uint64_t hf[1] = {f};
    call(1, h1); call(1, hf); uint64_t mixed = (uint64_t)(uintptr_t)end();       /* a leaf call, then a fence list */
    begin(); uint64_t ht[1] = {tree};
    call(1, ht); uint64_t nested = (uint64_t)(uintptr_t)end();                  /* calls a tree: not a tree */
    begin(); draw(); rec(c, &the_cb, CMD_CALL, 0); uint64_t copied = (uint64_t)(uintptr_t)end();  /* (CopyCommands) */
    /* a chain to the scan's depth limit: the tree is reached at depth 8, where neither walk enters its calls */
    uint64_t chain[9]; chain[0] = tree;
    for (int i = 1; i < 9; i++) { begin(); call(1, &chain[i - 1]); chain[i] = (uint64_t)(uintptr_t)end(); }
    assert(mark(l1) == MK8_LIST_LEAF_NO_FENCE && mark(l2) == MK8_LIST_LEAF_NO_FENCE);
    assert(mark(f) == 0 && mark(mixed) == 0 && mark(nested) == 0 && mark(copied) == 0);
    assert(mark(tree) == MK8_LIST_TREE_NO_FENCE);
    const CmdRec *t = (const CmdRec *)(uintptr_t)tree;
    const uint64_t *tail = (const uint64_t *)(uintptr_t)(tree + t->x[5]);
    assert(t->x[4] == 3 && tail[0] == l1 && tail[1] == l2 && tail[2] == l1);
    {   /* the tree's own records still end at END, right before its callee list */
        uint64_t p = tree; int calls = 0;
        while (((CmdRec *)(uintptr_t)p)->op != CMD_END) { calls += ((CmdRec *)(uintptr_t)p)->op == CMD_CALL; p += ((CmdRec *)(uintptr_t)p)->size; }
        assert(calls == 2 && p + ((CmdRec *)(uintptr_t)p)->size == tree + t->x[5]);
        p = mixed + ((CmdRec *)(uintptr_t)mixed)->size;  /* mixed's first CALL (leaves only) is marked, its second not */
        assert(((CmdRec *)(uintptr_t)p)->op == CMD_CALL && ((CmdRec *)(uintptr_t)p)->x[6] == MK8_LIST_LEAF_NO_FENCE);
        p += ((CmdRec *)(uintptr_t)p)->size;
        assert(((CmdRec *)(uintptr_t)p)->op == CMD_CALL && ((CmdRec *)(uintptr_t)p)->x[6] == 0);
    }
    if (argc > 1 && !strcmp(argv[1], "poison")) {
        /* a fence written into the marked lists afterwards: found only by a walk that reads them */
        for (int k = 0; k < 2; k++) {
            CmdRec *r = (CmdRec *)(uintptr_t)(k ? l2 : l1);
            r = (CmdRec *)((uint8_t *)r + r->size);
            r->op = CMD_FENCE_SYNC; r->x[1] = 2;
        }
    }
    NvnSync *found[16];
    uint64_t submit[5] = {mixed, nested, tree, copied, chain[8]};
    int n = 0;
    for (int i = 0; i < 5; i++) n = mk8_scan_fences(submit[i], 0, found, n, 16);
    printf("fences");
    for (int i = 0; i < n; i++) printf(" %d", (int)(found[i] - syncs) + 1);
    printf("\ntouched");
    uint64_t names[] = {l1, l2, f, tree, mixed, nested, copied};
    for (int i = 0; i < ntouched; i++) {
        int k = 0;
        while (k < 7 && names[k] != touched[i]) k++;
        if (k < 7) printf(" %c", "abftmnc"[k]);
        else { int d = 0; while (d < 9 && chain[d] != touched[i]) d++; printf(" %d", d); }
    }
    printf("\n");
    return 0;
}
'''


@unittest.skipUnless(DEFAULT_COMPILER.is_file(), 'Native compiler required')
class LeafListTests(unittest.TestCase):
    def test_marked_scan_matches_the_full_walk(self):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder)
            runtime = prepare_host_sources(ROOT/'upstream/smm2recomp/recomp', out)
            commands = (runtime/'nvn/cmdbuf.c').read_text(encoding='utf-8')
            objects = (runtime/'nvn/objects.c').read_text(encoding='utf-8')
            for patched in (leaf_lists.REC_NEW, leaf_lists.BEGIN_NEW, leaf_lists.ALLOC_NEW, leaf_lists.END_NEW,
                            leaf_lists.CALL_NEW, leaf_lists.FINALIZE_NEW, leaf_lists.RESET_NEW):
                self.assertIn(patched, commands)
            with self.assertRaisesRegex(ValueError, 'boundary changed'):
                leaf_lists.prepare(runtime)
            recorders = (between(commands, 'static CmdRec *raw_rec(', '// ---- recording.') +
                         between(commands, 'static CmdRec *rec(', '// Debug: LARECOMP_TRACE_CALLS') +
                         between(commands, 'typedef struct { uint64_t x[8]; float f[4]; } Snap;', '#define PLAIN') +
                         between(commands, 'NVN(nvnCommandBufferFenceSync) {', 'PLAIN(') +
                         between(commands, 'NVN(nvnCommandBufferCallCommands) {', '// CopyCommands copies'))
            scan = between(objects, 'static bool mk8_fence_scan_full(void) {', 'static bool mk8_async_submit(')
            begin = leaf_lists.BEGIN_NEW
            source = (HARNESS.replace('/*RECORDERS*/', recorders).replace('/*SCAN*/', scan)
                      .replace('/*BEGIN*/', begin).replace('/*ALLOC*/', leaf_lists.ALLOC_NEW)
                      .replace('/*END*/', leaf_lists.END_NEW))
            c, exe = out/'leaf_lists.c', out/'leaf_lists.exe'
            c.write_text(source, encoding='utf-8')
            built = subprocess.run([*cflags(), '-O1',
                                    '-I'+str(runtime), '-I'+str(dep_include()), str(c), '-o', str(exe)],
                                   env=compiler_env(), capture_output=True, text=True)
            self.assertEqual(built.returncode, 0, built.stderr[-4000:])

            def run(*args, full=False):
                env = dict(compiler_env())
                env.pop('MK8_FENCE_SCAN_FULL', None)
                if full:
                    env['MK8_FENCE_SCAN_FULL'] = '1'
                result = subprocess.run([str(exe), *args], capture_output=True, text=True, timeout=30, env=env)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                return result.stdout
            marked, walked = run(), run(full=True)
            self.assertEqual(marked, walked)  # same fences, same lists touched, same order
            self.assertIn('fences 1\n', marked)
            # mixed (a, f), nested (t, a, b, a), tree (a, b, a), copied, chain 8..1 and the tree at depth 8 (no callees)
            self.assertEqual(marked.split('\n')[1],
                             'touched m a f n t a b a t a b a c 8 7 6 5 4 3 2 1 t')
            # the marked lists are not read: a fence written into them later is found by the full walk only
            self.assertEqual(run('poison'), marked)
            self.assertIn('fences 2 1 2 2 2 2 2 2\n', run('poison', full=True))


if __name__ == '__main__':
    unittest.main()

"""Stalls seen in a manual session: the pipeline cache is saved during play, and SendSyncRequest frees the core."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'toolchain'))
from host import prepare_host_sources
from native import DEFAULT_COMPILER, cflags, compiler_env
import ipc_core_release
import pipeline_cache_save
import save_file_close
import texture_release_thread
import vram_trace

HARNESS = r'''
#include <stdatomic.h>
#include <stdint.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <time.h>
static void nap(long ms) {
    struct timespec d = {ms / 1000, (ms % 1000) * 1000000L};
    nanosleep(&d, NULL);
}
#define S 1000000000ull
static _Atomic uint64_t now, sleeps;
static uint64_t saves[16];
static _Atomic int nsaves;
uint64_t plat_now_ns(void) { return atomic_load(&now); }
void mk8_pipeline_built(void);
void plat_sleep_until_ns(uint64_t t) {
    // A fake clock: every poll is 5 s later. Pipelines are built at 100 s and every 5 s from 200 s to 300 s.
    if (atomic_load(&sleeps) >= 90) for (;;) nap(1000);
    atomic_store(&now, t);
    if (!getenv("FAIL_FIRST_SAVE") && (t == 100 * S || (t >= 200 * S && t <= 300 * S))) mk8_pipeline_built();
    atomic_fetch_add(&sleeps, 1);
}
bool mk8_pipeline_cache_save(void) {
    int i = atomic_fetch_add(&nsaves, 1);
    saves[i] = atomic_load(&now) / S;
    return !(getenv("FAIL_FIRST_SAVE") && i == 0);
}
void rt_log(const char *fmt, ...) { (void)fmt; }
void mk8_pipeline_saver_start(void);
int main(void) {
    mk8_pipeline_built();  // (one pipeline at 0 s, before the thread starts)
    mk8_pipeline_saver_start();
    mk8_pipeline_saver_start();  // (a second start does nothing)
    while (atomic_load(&sleeps) < 90) nap(1);
    for (int i = 0; i < atomic_load(&nsaves); i++) printf("%llu ", (unsigned long long)saves[i]);
    printf("\n");
    return 0;
}
'''

RETIRE = r"""
#include <pthread.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#define FATAL(...) (fprintf(stderr, __VA_ARGS__), exit(3))
typedef struct NvnTexture { unsigned mk8_refs; int id; } NvnTexture;
static pthread_t translator;
static _Atomic int destroyed, off_translator;
void backend_texture_destroyed(NvnTexture *t) {
    (void)t;
    atomic_fetch_add(&destroyed, 1);
    if (!pthread_equal(pthread_self(), translator)) atomic_fetch_add(&off_translator, 1);
}
#include "texture_refs.inc"
static NvnTexture *make(void) { NvnTexture *t = calloc(1, sizeof *t); t->mk8_refs = 1; return t; }
static _Atomic int stop;
static void *translate(void *arg) {
    (void)arg;
    mk8_texture_translator_thread();
    while (!atomic_load(&stop)) mk8_textures_drain();
    mk8_textures_drain();
    return NULL;
}
int main(void) {
    NvnTexture *early = make();
    mk8_texture_release(early);  // (no translator yet: destroyed at once, on this thread)
    if (atomic_load(&destroyed) != 1) return 4;
    atomic_store(&off_translator, 0);
    pthread_create(&translator, NULL, translate, NULL);
    while (!atomic_load(&mk8_translator_running)) ;
    for (int i = 0; i < 20000; i++) {  // the game thread: finalize, or a list still holding a reference
        NvnTexture *t = make();
        if (i % 3 == 0) mk8_texture_retain(t), mk8_texture_release(t);
        mk8_texture_release(t);
    }
    atomic_store(&stop, 1);
    pthread_join(translator, NULL);
    printf("%d %d\n", atomic_load(&destroyed), atomic_load(&off_translator));
    return 0;
}
"""

AMIIBO = r"""
#include <stdio.h>
#include <string.h>
#include "nfp.c"
static Service *made;
static int events;
static int signals;
static KEvent fake_events[8];
pthread_mutex_t g_klock = PTHREAD_MUTEX_INITIALIZER;
Service *service_new(const char *name, ServiceHandler h, void *state) {
    made = calloc(1, sizeof *made); made->name = name; made->handler = h; made->state = state; return made; }
void ipc_return_object(IpcResp *resp, Service *s) { (void)resp; (void)s; }
KEvent *kernel_create_event_pair(uint32_t *w, uint32_t *r) {
    int idx = events++; *w = 0x100 + idx; *r = 0x200 + idx; return &fake_events[idx % 8]; }
void kernel_signal(KObject *o) { if (o) { o->signaled = true; signals++; } }
void rt_log(const char *fmt, ...) { (void)fmt; }
void rt_fatal_trace(void) { exit(9); }
static IpcResp call_io(Service *s, uint32_t cmd, const void *in, uint32_t in_sz, void *out, size_t out_sz) {
    IpcReq req; IpcResp resp; memset(&req, 0, sizeof req); memset(&resp, 0, sizeof resp);
    req.cmd = cmd; req.data = (const uint8_t *)in; req.data_size = in_sz;
    if (out) { req.nb = 1; req.b[0].addr = (uint64_t)(uintptr_t)out; req.b[0].size = out_sz; }
    if (s) s->handler(s, &req, &resp); else mk8_nfp_user(NULL, &req, &resp);
    return resp;
}
int main(void) {
    call_io(NULL, 0, NULL, 0, NULL, 0);  // CreateUserInterface
    if (!made || made->handler != mk8_nfp_user_interface || !made->on_close) return 2;
    IpcResp r = call_io(made, 19, NULL, 0, NULL, 0);  // GetState before Initialize
    uint32_t s0 = *(uint32_t *)r.data;
    call_io(made, 0, NULL, 0, NULL, 0);               // Initialize
    if (mk8_nfp_is_searching()) return 14;
    r = call_io(made, 19, NULL, 0, NULL, 0);
    uint32_t s1 = *(uint32_t *)r.data;
    uint32_t dev[2] = {0, 0};
    r = call_io(made, 2, NULL, 0, dev, sizeof dev);   // ListDevices
    int32_t count = *(int32_t *)r.data;
    if (r.result != 0 || count != 1 || dev[0] != 1) return 3;
    r = call_io(made, 17, dev, sizeof dev, NULL, 0);  // AttachActivateEvent
    if (r.result != 0 || r.ncopy != 1) return 4;
    r = call_io(made, 3, dev, sizeof dev, NULL, 0);   // StartDetection
    if (r.result != 0) return 5;
    FILE *f = fopen("test_amiibo.bin", "wb");
    if (!f) return 6;
    uint8_t bin[540]; memset(bin, 0, sizeof bin);
    bin[0] = 0x04; bin[1] = 0x11; bin[2] = 0x22; bin[4] = 0x33; bin[5] = 0x44; bin[6] = 0x55; bin[7] = 0x66;
    bin[0x54] = 0x00; bin[0x55] = 0x00; bin[0x56] = 0x00; bin[0x57] = 0x00;
    bin[0x58] = 0x00; bin[0x59] = 0x34; bin[0x5A] = 0x01; bin[0x5B] = 0x02;
    fwrite(bin, 1, sizeof bin, f); fclose(f);
    char err[128];
    if (!mk8_nfp_tap_bin_file("test_amiibo.bin", err, sizeof err)) return 6;
    r = call_io(made, 20, dev, sizeof dev, NULL, 0);  // GetDeviceState -> TagFound (2)
    uint32_t ds_found = *(uint32_t *)r.data;
    uint32_t mount_in[4] = {dev[0], dev[1], 1, 1};
    r = call_io(made, 5, mount_in, sizeof mount_in, NULL, 0);  // Mount
    if (r.result != 0) return 7;
    uint8_t tag[0x58], model[0x40], common[0x40];
    r = call_io(made, 13, dev, sizeof dev, tag, sizeof tag);
    if (r.result != 0 || tag[0x0A] != 7) return 8;
    r = call_io(made, 16, dev, sizeof dev, model, sizeof model);
    if (r.result != 0 || model[0] != 0x00 || model[3] != 0x01 || model[4] != 0x34) return 9;
    r = call_io(made, 15, dev, sizeof dev, common, sizeof common);
    if (r.result != 0) return 10;
    r = call_io(made, 6, dev, sizeof dev, NULL, 0);   // Unmount
    if (r.result != 0) return 11;
    r = call_io(made, 4, dev, sizeof dev, NULL, 0);   // StopDetection
    if (r.result != 0 || mk8_nfp_is_searching() || mk8_nfp_consume_prompt()) return 12;
    uint32_t bad[2] = {99, 0};
    r = call_io(made, 3, bad, sizeof bad, NULL, 0);   // Invalid handle -> DeviceNotFound
    printf("%u %u %d %u %d %x\n", s0, s1, count, ds_found, signals, r.result);
    r = call_io(made, 3, dev, sizeof dev, NULL, 0);   // Search again in the same menu
    if (r.result != 0 || !mk8_nfp_is_searching() || !mk8_nfp_consume_prompt()) return 13;
    if (!mk8_nfp_tap_bin_file("test_amiibo.bin", err, sizeof err)) return 15;
    made->on_close(made);
    return made->state != NULL;
}
"""


class RuntimeStallTests(unittest.TestCase):
    def test_prepared_runtime_saves_pipelines_and_frees_the_core_in_ipc(self):
        with tempfile.TemporaryDirectory() as folder:
            runtime = prepare_host_sources(ROOT/'upstream/smm2recomp/recomp', Path(folder))
            exec_c = (runtime/'nvn/vulkan/exec.c').read_text(encoding='utf-8')
            self.assertEqual(exec_c.count('mk8_pipeline_built();'), 3)
            device_c = (runtime/'nvn/vulkan/device.c').read_text(encoding='utf-8')
            self.assertIn('static bool vk_pipeline_cache_save_locked(void) {', device_c)
            self.assertIn('mk8_pipeline_saver_start();', device_c)
            kernel = (runtime/'kernel.c').read_text(encoding='utf-8')
            dispatch = kernel[kernel.index('case 0x21:'):kernel.index('break;', kernel.index('case 0x21:'))]
            self.assertLess(dispatch.index('kernel_host_wait_begin();'), dispatch.index('ipc_handle_request'))
            self.assertLess(dispatch.index('ipc_handle_request'), dispatch.index('kernel_host_wait_end();'))
            self.assertIn('"inside" : "after"', kernel)
            fs = (runtime/'services/fs.c').read_text(encoding='utf-8')
            self.assertIn('opened->on_close = host_file_close;', fs)
            self.assertIn('opened->on_close = host_dir_close;', fs)
            self.assertIn('close(f->fd);', fs[fs.index('static void host_file_close'):])
            self.assertIn('IFileSystem cmd %u %s -> result', fs)
            objects = (runtime/'nvn/objects.c').read_text(encoding='utf-8')
            self.assertIn('mk8_textures_drain();  //', objects)
            self.assertIn('void mk8_vram_report(void)', exec_c + (runtime/'nvn/vulkan/exec.c').read_text(encoding='utf-8'))
            # Automatic LAN room entry (toolchain/auto_lan.py): per-frame step, menu movie, virtual LAN start and the
            # host's room beacon, which is consumed before the game's own delivery.
            input_c = (runtime/'hle/input.c').read_text(encoding='utf-8')
            self.assertIn('mk8_capture_frame(frame);\n    mk8_auto_lan_frame(frame);', input_c)
            self.assertIn('mk8_auto_lan_movie(path);', (runtime/'hle/movie.c').read_text(encoding='utf-8'))
            vlan = (runtime/'net/vlan.c').read_text(encoding='utf-8')
            self.assertIn('mk8_auto_lan_vlan_up();', vlan)
            beacon = vlan.index('if (dport == 47999) continue;')
            self.assertLess(beacon, vlan.index('if (deliver_fn) deliver_fn('))
            self.assertIn('continue;', vlan[beacon:beacon + 300])

    def test_boundaries_are_checked(self):
        with tempfile.TemporaryDirectory() as folder:
            runtime = Path(folder)
            (runtime/'nvn/vulkan').mkdir(parents=True)
            for name in ('nvn/vulkan/exec.c', 'nvn/vulkan/device.c', 'kernel.c'):
                (runtime/name).write_text('int x;\n')
            with self.assertRaises(ValueError):
                pipeline_cache_save.prepare(runtime)
            with self.assertRaises(ValueError):
                ipc_core_release.prepare(runtime)
            (runtime/'services').mkdir()
            (runtime/'services/fs.c').write_text('int y;' + chr(10))
            with self.assertRaises(ValueError):
                save_file_close.prepare(runtime)
            with self.assertRaises(ValueError):
                vram_trace.prepare(runtime)

    @unittest.skipUnless(DEFAULT_COMPILER.is_file(), 'Native compiler required')
    def test_cache_is_saved_after_new_pipelines_once_compiling_stops(self):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder)
            runtime = prepare_host_sources(ROOT/'upstream/smm2recomp/recomp', out/'host')
            (out/'harness.c').write_text(HARNESS, encoding='utf-8')
            exe = out/'saver.exe'
            subprocess.run([*cflags(), '-O1', '-I' + str(runtime),
                            out/'harness.c', ROOT/'runtime/mk8/graphics/pipeline_saver.c', '-o', exe],
                           check=True, capture_output=True, env=compiler_env())
            result = subprocess.run([exe], capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)
            # Persist the initial build at 60 s; the 100 s build at 120 s (minimum interval).
            # The burst ends at 300 s and saves at 310 s. No new builds means no further writes.
            self.assertEqual(result.stdout.split(), ['60', '120', '310'])
            import os
            result = subprocess.run([exe], capture_output=True, text=True, timeout=60,
                                    env=dict(os.environ, FAIL_FIRST_SAVE='1'))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.split(), ['60', '120'])

    @unittest.skipUnless(DEFAULT_COMPILER.is_file(), 'Native compiler required')
    def test_textures_retired_on_a_game_thread_are_destroyed_by_the_translator(self):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder)
            (out/'retire.c').write_text(RETIRE, encoding='utf-8')
            exe = out/'retire.exe'
            subprocess.run([*cflags(), '-O1',
                            '-I' + str(ROOT/'runtime/mk8/graphics'), out/'retire.c', '-o', exe],
                           check=True, capture_output=True, env=compiler_env())
            result = subprocess.run([exe], capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)
            # 1 before the translator started + 20000 afterwards; none of these destroyed off the translator
            self.assertEqual(result.stdout.split(), ['20001', '0'])

    @unittest.skipUnless(DEFAULT_COMPILER.is_file(), 'Native compiler required')
    def test_amiibo_service_supports_virtual_reader_and_bin_files(self):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder)
            runtime = prepare_host_sources(ROOT/'upstream/smm2recomp/recomp', out/'host')
            (out/'amiibo.c').write_text(AMIIBO, encoding='utf-8')
            exe = out/'amiibo.exe'
            built = subprocess.run([*cflags(), '-O1', '-I' + str(runtime),
                                    '-I' + str(ROOT/'runtime/mk8/services'), out/'amiibo.c', '-o', exe],
                                   capture_output=True, text=True, env=compiler_env())
            self.assertEqual(built.returncode, 0, built.stderr[-3000:])
            result = subprocess.run([exe], cwd=out, capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)
            # state 0 then 1; 1 virtual device; TagFound (2); 1 activate signal; invalid handle -> DeviceNotFound (8073)
            self.assertEqual(result.stdout.split(), ['0', '1', '1', '2', '1', '8073'])


if __name__ == '__main__':
    unittest.main()

"""A performance report carries a frame time summary per course and per session (runtime/mk8/graphics/perf_summary.c)."""
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'toolchain'))
import perf_summary  # noqa: E402
from host import prepare_host_sources  # noqa: E402
from native import DEFAULT_COMPILER, cflags, compiler_env  # noqa: E402

DRIVER = r'''
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
extern _Atomic uint64_t mk8_perf_compiles;
void mk8_perf_frame(double gap_s, const char *level);
void mk8_perf_report(void);
void romfs_file_read_hook(const char *path);
const char *game_level_name(void);
int main(void) {
    mk8_perf_frame(0, game_level_name());                       // first present: no previous frame
    romfs_file_read_hook("Course/Gu_FirstCircuit/course_model.szs");
    romfs_file_read_hook("Course/Common/item.szs");               // shared folder: not a course
    if (strcmp(game_level_name(), "Gu_FirstCircuit")) return 1;
    mk8_perf_frame(0.400, game_level_name());                   // loading: course entry
    for (int i = 0; i < 1000; ++i) mk8_perf_frame(1.0 / 60, game_level_name());
    atomic_fetch_add(&mk8_perf_compiles, 1);
    mk8_perf_frame(0.150, game_level_name());                   // mid-race shader compile
    mk8_perf_frame(0.060, game_level_name());
    mk8_perf_frame(3.0, game_level_name());                     // minimized: a pause, outside the stats
    romfs_file_read_hook("romfs/Course/Gu_MarioCircuit/course.kcl");
    for (int i = 0; i < 600; ++i) mk8_perf_frame(1.0 / 30, game_level_name());
    mk8_perf_report();
    return 0;
}
'''


class PerfSummaryTests(unittest.TestCase):
    def test_prepared_runtime_feeds_and_reports_the_summary(self):
        with tempfile.TemporaryDirectory() as folder:
            runtime = prepare_host_sources(ROOT/'upstream/smm2recomp/recomp', Path(folder)/'host')
            device = (runtime/'nvn/vulkan/device.c').read_text(encoding='utf-8')
            execute = (runtime/'nvn/vulkan/exec.c').read_text(encoding='utf-8')
        self.assertIn(perf_summary.FRAME_NEW, device)
        self.assertIn(perf_summary.EXIT_NEW, device)
        self.assertEqual(execute.count(perf_summary.COMPILE_NEW), 3)

    @unittest.skipUnless(DEFAULT_COMPILER.is_file(), 'Native compiler required')
    def test_course_and_session_lines(self):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder)
            (out/'rt.h').write_text('#include <stdio.h>\n#define LOG(...) printf(__VA_ARGS__)\n', encoding='utf-8')
            (out/'driver.c').write_text(DRIVER, encoding='utf-8')
            exe = out/'perf.exe'
            subprocess.run([*cflags(), '-O1', '-I' + str(out),
                            str(ROOT/'runtime/mk8/graphics/perf_summary.c'), str(out/'driver.c'), '-o', str(exe)],
                           env=compiler_env(), check=True)
            lines = subprocess.run([str(exe)], capture_output=True, text=True, check=True, timeout=20).stdout.splitlines()
        first, second, session = lines
        self.assertTrue(first.startswith('[mk8:perf] course Gu_FirstCircuit: 1003 frames'), first)
        # the 400 ms load and the 150 ms compile are both over 100 ms, one at entry and one with a compile
        self.assertIn('over 100 ms 2 (1 with shader compiles, 1 at course entry)', first)
        self.assertIn('over 50 ms 3', first)
        self.assertIn('worst 400 ms; pauses over 2 s 1', first)
        # the 10 slowest of 1003 frames are the 3 long ones and 7 ordinary 60 fps ones; the 0.1% low is the worst
        # frame, read from the last histogram bucket (250 ms and over)
        self.assertIn('1% low 61 fps, 0.1% low 4 fps', first)
        self.assertTrue(second.startswith('[mk8:perf] course Gu_MarioCircuit: 600 frames, 30.'), second)
        # MK8 steps its world once per frame: 30 FPS is the game at half speed
        self.assertIn('fps average (game speed 50%)', second)
        self.assertIn('fps average (game speed 9', first)
        self.assertTrue(session.startswith('[mk8:perf] session: 1603 frames'), session)
        average = float(re.search(r'([\d.]+) fps average', session).group(1))
        self.assertTrue(40 < average < 50, session)

    def test_changed_boundaries_are_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            vulkan = Path(folder)/'nvn/vulkan'
            vulkan.mkdir(parents=True)
            for name in ('device.c', 'exec.c'):
                (vulkan/name).write_text('int x;\n', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'boundary changed'):
                perf_summary.prepare(Path(folder))


if __name__ == '__main__':
    unittest.main()

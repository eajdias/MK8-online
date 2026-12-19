"""Dynamic resolution decides on the median frame time, so single long frames do not change the scale."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'toolchain'))
import dynres_median  # noqa: E402
from host import prepare_host_sources  # noqa: E402
from native import DEFAULT_COMPILER, cflags, compiler_env  # noqa: E402

DRIVER = r'''
#include <assert.h>
#include <math.h>
/*MEDIAN*/
int main(void) {
    double w[30];
    for (int i = 0; i < 30; ++i) w[i] = 16.7;
    w[7] = 300;                                    // a course load or a shader compile
    assert(fabs(mk8_dyn_median(w, 30) - 16.7) < 1e-9);
    w[8] = 120; w[20] = 90;                        // three spikes in half a second: still the steady time
    assert(fabs(mk8_dyn_median(w, 30) - 16.7) < 1e-9);
    for (int i = 0; i < 30; ++i) w[i] = 25;        // a GPU slow on every frame: followed
    assert(mk8_dyn_median(w, 30) == 25);
    for (int i = 0; i < 30; ++i) w[i] = i < 16 ? 30 : 16;  // mostly slow
    assert(mk8_dyn_median(w, 30) == 30);
    double odd[3] = {40, 10, 20};
    assert(mk8_dyn_median(odd, 3) == 20);
    assert(mk8_dyn_median(odd, 0) == 16.7);
    return 0;
}
'''


class DynresMedianTests(unittest.TestCase):
    def test_prepared_runtime_uses_the_median(self):
        with tempfile.TemporaryDirectory() as folder:
            runtime = prepare_host_sources(ROOT/'upstream/smm2recomp/recomp', Path(folder)/'host')
            text = (runtime/'nvn/output_scale.c').read_text(encoding='utf-8')
        self.assertIn(dynres_median.RECORD_NEW, text)
        self.assertIn(dynres_median.DECIDE_NEW, text)
        self.assertNotIn('double avg_dt = g_dyn_dt_sum / g_dyn_n', text)

    @unittest.skipUnless(DEFAULT_COMPILER.is_file(), 'Native compiler required')
    def test_single_spikes_do_not_move_the_median(self):
        median = dynres_median.DECLARE_NEW.split(dynres_median.DECLARE)[0]
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder)
            (out/'median.c').write_text(DRIVER.replace('/*MEDIAN*/', median), encoding='utf-8')
            exe = out/'median.exe'
            subprocess.run([*cflags(), '-O1', '-UNDEBUG',
                            str(out/'median.c'), '-o', str(exe)], env=compiler_env(), check=True)
            subprocess.run([str(exe)], check=True, timeout=20)


if __name__ == '__main__':
    unittest.main()

"""The shader/pipeline build pool follows the cores the game can use (toolchain/build_priority.py)."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'toolchain'))
import build_priority  # noqa: E402
from host import prepare_host_sources  # noqa: E402
from native import DEFAULT_COMPILER, cflags, compiler_env  # noqa: E402, dep_include


class BuildPriorityTests(unittest.TestCase):
    def test_prepared_runtime_sizes_and_lowers_the_pool(self):
        with tempfile.TemporaryDirectory() as folder:
            runtime = prepare_host_sources(ROOT/'upstream/smm2recomp/recomp', Path(folder)/'host')
            buildsync = (runtime/'nvn/buildsync.c').read_text(encoding='utf-8')
            execute = (runtime/'nvn/vulkan/exec.c').read_text(encoding='utf-8')
        self.assertIn(build_priority.CORES, buildsync)
        self.assertIn(build_priority.WORKER_NEW, buildsync)
        self.assertIn(build_priority.POOL_NEW, execute)
        self.assertNotIn('int n = SDL_GetNumLogicalCPUCores() - 4;', execute)

    @unittest.skipUnless(os.name == 'nt' and DEFAULT_COMPILER.is_file(), 'Windows and the native compiler required')
    def test_usable_cores_follow_the_process_affinity(self):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder)
            source = ('#include <stdbool.h>\n#include <stdio.h>\n#include <stdlib.h>\n' + build_priority.CORES +
                      'int main(void) { printf("%d %d\\n", mk8_usable_cores(), mk8_build_priority_on()); return 0; }\n')
            (out/'cores.c').write_text(source, encoding='utf-8')
            exe = out/'cores.exe'
            subprocess.run([*cflags(), '-I'+str(dep_include()), '-O1', str(out/'cores.c'),
                            '-o', str(exe)], env=compiler_env(), check=True)
            whole = subprocess.run([str(exe)], capture_output=True, text=True, check=True).stdout.split()
            self.assertEqual(whole, [str(min(os.cpu_count(), 64)), '1'])
            # a process started on two logical CPUs counts two
            pinned = subprocess.run(['cmd', '/c', 'start', '/wait', '/b', '/affinity', '3', str(exe)],
                                    capture_output=True, text=True, check=True).stdout.split()
            self.assertEqual(pinned, ['2', '1'])
            off = subprocess.run([str(exe)], capture_output=True, text=True, check=True,
                                 env=dict(os.environ, MK8_BUILD_PRIORITY='0')).stdout.split()
            self.assertEqual(off[1], '0')

    def test_changed_boundaries_are_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            runtime = Path(folder)
            (runtime/'nvn/vulkan').mkdir(parents=True)
            (runtime/'nvn/buildsync.c').write_text('int x;\n', encoding='utf-8')
            (runtime/'nvn/vulkan/exec.c').write_text('int y;\n', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'boundary changed'):
                build_priority.prepare(runtime)


if __name__ == '__main__':
    unittest.main()

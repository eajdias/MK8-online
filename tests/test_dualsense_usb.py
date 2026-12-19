"Native RenHDrum ABI and four-channel rendering tests. No physical device or game files needed."
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'toolchain'))
from native import DEFAULT_COMPILER, cflags, compiler_env

C = r'''
#include "dualsense_usb.c"
#include <assert.h>

static int32_t broken(void *dsp, float *buffer, size_t count) {
    buffer[0] = 1;
    return -1;
}

int main(int argc, char **argv) {
    RenApi api = {0};
    WAVEFORMATEX fmt = {WAVE_FORMAT_IEEE_FLOAT, 4, 48000, 768000, 16, 32, 0};
    assert(quad_float(&fmt));
    fmt.nChannels = 2;
    assert(!quad_float(&fmt));
    fmt.nChannels = 4;
    fmt.nSamplesPerSec = 44100;
    assert(!quad_float(&fmt));
    if (argc == 1) {
        assert(!load_core(&api));
        assert(!mk8_ds_open(NULL));
        assert(!mk8_ds_open(""));
        Mk8DualSense *p = mk8_ds_open("nonexistent HID");
        float zero[8] = {0};
        assert(!mk8_ds_submit(p, zero, 25));
        mk8_ds_close(p);
        mk8_ds_shutdown();
        return 0;
    }
    assert(load_core(&api));
    Synth s = {0};
    float out[4*2048];
    Target t = {.bands={0.45f,160,0,320,0,160,0,320},.percent=100,.until=GetTickCount64()+5000};
    for (int side=0; side<2; ++side) {
        t.bands[0] = side ? 0 : .45f;
        t.bands[4] = side ? .45f : 0;
        ++t.reset;
        assert(synthesize(&api, &s, &t, out, 2048));
        double energy[4] = {0};
        for (int i=0; i<2048*4; ++i) energy[i%4] += out[i]*out[i];
        printf("grip %d: energy %.6f %.6f %.6f %.6f\n",side,energy[0],energy[1],energy[2],energy[3]);
        assert(!energy[0] && !energy[1] && energy[2+side] > .001 && energy[3-side] < .001);
        ++t.reset;
        t.percent = 5;
        assert(synthesize(&api, &s, &t, out, 2048));
        double reduced = 0;
        for (int i=0; i<2048*4; ++i) reduced += out[i]*out[i];
        assert(reduced > 0 && reduced < .01 * energy[2+side]);
        t.percent = 100;
    }
    t.until = 0;
    assert(synthesize(&api, &s, &t, out, 2048));
    for (int i=0; i<2048*4; ++i) assert(!out[i]);
    t.until = GetTickCount64()+5000;
    api.fill = broken;
    assert(!synthesize(&api, &s, &t, out, 2048));
    for (int i=0; i<2048*4; ++i) assert(!out[i]);
    silence(&api, &s);
    FreeLibrary(api.library);
    return 0;
}
'''

@unittest.skipUnless(os.name == 'nt' and DEFAULT_COMPILER.is_file(), 'Windows native compiler required')
class DualSenseUsbTests(unittest.TestCase):
    def test_device_format_and_optional_dsp(self):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder)
            (out/'probe.c').write_text(C, encoding='utf-8')
            exe = out/'probe.exe'
            subprocess.run([*cflags(), '-O1', '-UNDEBUG',
                            '-I'+str(ROOT/'runtime/mk8/services'), out/'probe.c', '-lole32', '-luuid',
                            '-lcfgmgr32', '-o', exe], env=compiler_env(), check=True, timeout=100)
            env = os.environ.copy()
            env.pop("MK8_RENHDRUM_DLL", None)
            subprocess.run([exe], check=True, timeout=10, env=env)
            # A present but incompatible library must not be used.
            (out/'old.c').write_text('__declspec(dllexport) unsigned renhdrum_version(void) { return 0x700; }')
            subprocess.run([*cflags(), '-shared',
                            out/'old.c', '-o', out/'renhdrum.dll'], env=compiler_env(), check=True, timeout=100)
            env["MK8_RENHDRUM_DLL"] = str(out/'renhdrum.dll')
            subprocess.run([exe], check=True, timeout=10, env=env)
            if dll := os.environ.get('MK8_TEST_RENHDRUM_DLL'):
                shutil.copyfile(dll, out/'renhdrum.dll')
                # Even a compatible sibling must not load without launcher approval.
                subprocess.run([exe], check=True, timeout=10, env={**env, "MK8_RENHDRUM_DLL": ""})
                subprocess.run([exe], check=True, timeout=10, env={**env, "MK8_RENHDRUM_DLL": "renhdrum.dll"})
                subprocess.run([exe, 'render'], check=True, timeout=10, env=env)

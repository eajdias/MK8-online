"""(#236) Course music off: pBGM streams are served with silent sample data; everything else is untouched."""
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "toolchain"))
from native import DEFAULT_COMPILER, cflags, compiler_env  # noqa: E402


def bfstm(codec=2, data=bytes(range(256)) * 8):
    """A minimal little-endian BFSTM: header, INFO (stream info codec), SEEK and DATA blocks."""
    info_off, seek_off = 0x40, 0x80
    data_off = 0xC0
    header = bytearray(data_off)
    header[0:4] = b"FSTM"
    header[4:6] = b"\xff\xfe"
    struct.pack_into("<H", header, 0x10, 3)
    for i, (kind, off, size) in enumerate(((0x4000, info_off, 0x40), (0x4001, seek_off, 0x40),
                                            (0x4002, data_off, 0x20 + len(data)))):
        struct.pack_into("<HxxII", header, 0x14 + 12 * i, kind, off, size)
    header[info_off:info_off + 4] = b"INFO"
    struct.pack_into("<HxxI", header, info_off + 8, 0x4100, 0x18)
    header[info_off + 8 + 0x18] = codec
    header[seek_off:seek_off + 4] = b"SEEK"
    block = b"DATA" + struct.pack("<I", 0x20 + len(data)) + b"\x5a" * 0x18
    return bytes(header) + block + data


HARNESS = r'''
#include <fcntl.h>
#ifdef _WIN32
#include <io.h>
#else
#include <unistd.h>
#endif
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "course_music.c"
static bool g_music = true;
bool mk8_course_music_enabled(void) { return g_music; }
void rt_log(const char *fmt, ...) { (void)fmt; }
#ifdef _WIN32
ssize_t pread(int fd, void *buf, size_t n, off_t off) {
    if (_lseeki64(fd, off, SEEK_SET) < 0) return -1;
    return _read(fd, buf, (unsigned)n);
}
#endif
// argv: file, rom path, music on (0/1), offset, length. Prints the served bytes as hex.
int main(int argc, char **argv) {
    if (argc != 6) return 2;
#ifdef _WIN32
    int fd = _open(argv[1], _O_RDONLY | _O_BINARY);
#else
    int fd = open(argv[1], O_RDONLY);
#endif
    if (fd < 0) return 3;
    g_music = atoi(argv[3]);
#ifdef _WIN32
    uint64_t size = (uint64_t)_lseeki64(fd, 0, SEEK_END);
#else
    uint64_t size = (uint64_t)lseek(fd, 0, SEEK_END);
#endif
    uint64_t off = strtoull(argv[4], NULL, 0), len = strtoull(argv[5], NULL, 0);
    uint8_t *buf = malloc(len);
    pread(fd, buf, len, off);
    static char path[512];
    snprintf(path, sizeof path, "%s", argv[2]);
    mk8_course_music_filter(path, fd, size, buf, off, len);
    mk8_course_music_filter(path, fd, size, buf, off, len);  // cached range
    for (uint64_t i = 0; i < len; i++) printf("%02x", buf[i]);
    return 0;
}
'''


@unittest.skipUnless(DEFAULT_COMPILER.is_file(), "Compilador nativo necessário")
class CourseMusicTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temporary.cleanup)
        cls.root = Path(cls.temporary.name)
        (cls.root / "rt.h").write_text("#pragma once\nvoid rt_log(const char *, ...);\n#define LOG(...) rt_log(__VA_ARGS__)\n")
        (cls.root / "platform.h").write_text("#pragma once\n#include <stdint.h>\n#include <sys/types.h>\n"
                                             "ssize_t pread(int fd, void *buf, size_t n, off_t off);\n")
        harness = cls.root / "harness.c"
        harness.write_text(HARNESS)
        cls.exe = cls.root / "music.exe"
        result = subprocess.run([*cflags(), "-O1", "-D_FILE_OFFSET_BITS=64",
                                 "-I" + str(cls.root), "-I" + str(ROOT / "runtime/mk8/support"), harness,
                                 "-o", cls.exe], capture_output=True, env=compiler_env())
        if result.returncode:
            raise RuntimeError(result.stderr.decode(errors="replace"))

    def served(self, payload, path, music, offset, length):
        file = self.root / f"stream-{offset}-{length}.bfstm"
        file.write_bytes(payload)
        result = subprocess.run([self.exe, file, path, str(int(music)), str(offset), str(length)],
                                capture_output=True, text=True, timeout=20, check=True)
        return bytes.fromhex(result.stdout)

    def test_course_stream_sample_data_is_silenced_and_headers_stay(self):
        payload = bfstm()
        course = "Audio/Resource/Stream/pBGM_Cnsw_01_N.bfstm"
        whole = self.served(payload, course, False, 0, len(payload))
        self.assertEqual(whole[:0xC8], payload[:0xC8])  # header, INFO, SEEK, DATA magic and size
        self.assertEqual(whole[0xC8:], bytes(len(payload) - 0xC8))
        # A streaming chunk inside the samples, and one straddling the DATA header.
        self.assertEqual(self.served(payload, course, False, 0x400, 0x100), bytes(0x100))
        self.assertEqual(self.served(payload, course, False, 0xC0, 0x10), payload[0xC0:0xC8] + bytes(8))

    def test_music_on_other_streams_and_other_codecs_are_untouched(self):
        payload = bfstm()
        for path, music in (("Audio/Resource/Stream/pBGM_Cnsw_01_N.bfstm", True),
                            ("Audio/Resource/Stream/BGM_MENU_WIFI.bfstm", False),
                            ("Audio/Resource/Stream/pBGM_Cnsw_01_N.bfwav", False)):
            self.assertEqual(self.served(payload, path, music, 0, len(payload)), payload, path)
        opus = bfstm(codec=4)
        self.assertEqual(self.served(opus, "Audio/Resource/Stream/pBGM_X.bfstm", False, 0, len(opus)), opus)
        broken = bytearray(bfstm())
        struct.pack_into("<I", broken, 0x14 + 24 + 8, 1 << 30)  # DATA past the end of the file
        self.assertEqual(self.served(bytes(broken), "Audio/Resource/Stream/pBGM_Y.bfstm", False, 0, len(broken)),
                         bytes(broken))

    def test_prepared_runtime_hooks_the_romfs_read_and_the_setting(self):
        from host import prepare_host_sources
        with tempfile.TemporaryDirectory() as temporary:
            runtime = prepare_host_sources(ROOT / "upstream/smm2recomp/recomp", Path(temporary) / "host")
            fs = (runtime / "services/fs.c").read_text(encoding="utf-8")
            self.assertEqual(fs.count("mk8_course_music_filter(f->path, f->fd, f->size"), 1)
            settings = (runtime / "settings.c").read_text(encoding="utf-8")
            for text in ('.course_music = true', '"course_music"', 'course_music = %d'):
                self.assertIn(text, settings)
            self.assertIn("bool course_music;", (runtime / "settings.h").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()

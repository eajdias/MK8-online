"""DLC com arquivos autorais: importação, hashes e comportamento IPC nativo."""
from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from zstandard import ZstdCompressor

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "toolchain"))
import dlc
import import_dlc
from native import DEFAULT_COMPILER, WINDOWS, cflags, compiler_env
from test_import_mk8 import package


def fixture_files(folder):
    folder.mkdir(parents=True)
    files = {"contents.dat": b"conteudo autoral".ljust(4096, b"!"), "version.txt": b"teste"}
    for name, payload in files.items():
        (folder / name).write_bytes(payload)
    return {name: (len(payload), hashlib.sha256(payload).hexdigest()) for name, payload in files.items()}


HARNESS = r'''
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <windows.h>
#undef IN
#undef OUT
#include "dlc.c"
const char *g_romfs_dir;
void rt_log(const char *fmt, ...) { (void)fmt; }
uint32_t kernel_new_handle(KObject *object) {
    if (object->type != KOBJ_EVENT) exit(8);
    free(object);
    return 0x123;
}
static IpcResp call(uint32_t cmd, uint32_t first, uint32_t second, void *buffer, uint64_t size, unsigned bytes) {
    uint32_t input[4] = {first, second, 0, 0};
    IpcReq req = {.cmd=cmd, .data=(uint8_t *)input, .data_size=bytes, .nb=1};
    req.b[0] = (IpcBuf){(uint64_t)(uintptr_t)buffer, size};
    IpcResp resp = {0};
    mk8_add_on_content(NULL, &req, &resp);
    return resp;
}
int main(int argc, char **argv) {
    if (argc != 2) return 2;
    g_romfs_dir = argv[1];
    uint32_t *out = VirtualAlloc((void *)(GUEST_LO + 0x100000), 4096, MEM_RESERVE|MEM_COMMIT, PAGE_READWRITE);
    if (!out) return 9;
    out[0] = out[1] = out[2] = 0xa5a5a5a5;
    IpcResp count = call(2,0,0,NULL,0,8);
    IpcResp list = call(3,0,1,out+1,4,16);
    IpcResp prepare = call(7,1,0,NULL,0,16);
    IpcResp missing = call(7,2,0,NULL,0,16);
    IpcResp short_buffer = call(3,0,1,out+1,3,16);
    IpcResp overflow = call(3,0,0xffffffff,out+1,4,16);
    IpcResp bad_address = call(3,0,1,(void *)UINT64_MAX,4,16);
    IpcResp short_input = call(3,0,1,out+1,4,4);
    IpcResp later = call(3,1,1,out+1,4,16);
    IpcResp event = call(8,0,0,NULL,0,0);
    IpcResp unknown = call(999,0,0,NULL,0,16);
    char path[16384];
    int storage = mk8_dlc_storage_path(0x0100152000023001ull,path,sizeof path);
    int system = mk8_dlc_storage_path(0x0100000000000802ull,path,sizeof path);
    int other = mk8_dlc_storage_path(0x0100152000023002ull,path,sizeof path);
    printf("%u %u %u %u %u %u %u %u %u %u %u %u %u %u %d %d %d %d %u\n",
        count.result,*(uint32_t *)count.data,list.result,*(uint32_t *)list.data,out[1],
        prepare.result,missing.result,short_buffer.result,overflow.result,bad_address.result,
        short_input.result,*(uint32_t *)later.data,out[0],out[2],storage,system,other,event.ncopy,unknown.result);
    VirtualFree(out,0,MEM_RELEASE);
    return 0;
}
'''


class DlcImportTests(unittest.TestCase):
    def test_files_and_manifest_reject_changes(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary) / "romfs"
            files = fixture_files(folder)
            with patch.object(import_dlc, "FILES", files):
                import_dlc.validate_files(folder)
                marker = import_dlc.manifest_bytes()
                self.assertEqual(len(marker), 112)
                self.assertEqual(import_dlc.MANIFEST.unpack(marker)[:5],
                                 (b"MK8DLC1\0", import_dlc.APPLICATION, import_dlc.TITLE, 65536, 1))
                (folder / "contents.dat").write_bytes(b"x" * 4096)
                with self.assertRaises(ValueError):
                    import_dlc.validate_files(folder)
                (folder / "extra").touch()
                with self.assertRaises(ValueError):
                    import_dlc.validate_files(folder)

    def test_import_publishes_verified_files_and_preserves_configuration(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            local = root / "local"
            data = local / "game-data/test"
            data.mkdir(parents=True)
            executable = local / "runtime.exe"
            executable.write_bytes(b"executavel autoral")
            records, inputs = {}, {}
            for name in ("main", "sdk", "subsdk0", "main.npdm"):
                path = local / name
                path.write_bytes(name.encode())
                records["npdm" if name == "main.npdm" else name] = import_dlc.file_record(path)
                inputs[name] = records["npdm" if name == "main.npdm" else name]["sha256"]
            candidate = {"schema": 2, "profile": "mk8d-smm2-experimental", "gameplay_verified": False,
                         "files": records, "executable": import_dlc.file_record(executable), "data_root": str(data)}
            (local / "candidate.json").write_text(json.dumps(candidate))
            (local / "generation.json").write_text(json.dumps({"identity": "a" * 64}))
            (local / "config.json").write_text('{"fixture":true}')
            (root / "fixture.keys").write_bytes(b"authored keys fixture")
            profile = root / "games/mk8d/profiles"
            profile.mkdir(parents=True)
            (profile / "4.0.1.json").write_text(json.dumps({"input_sha256": inputs}))
            authored = root / "authored"
            files = fixture_files(authored)
            header = b"H" * 0x4000
            body = b"NCA autoral" * 128
            contents = {"data.nca": header + body, "meta.cnmt.nca": b"CNMT autoral"}
            hashes = {name: (len(payload), hashlib.sha256(payload).hexdigest()) for name, payload in contents.items()}
            archive = {name.encode(): payload for name, payload in contents.items()}
            archive[b"0100152000023001.fixture.tik"] = b"ticket autoral"
            # A combined NSP can contain unrelated content and tickets. Only the verified DLC is staged.
            archive[b"unrelated.nca"] = b"outro conteudo autoral"
            archive[b"0100000000000000.fixture.tik"] = b"outro ticket autoral"
            package_path = root / "dlc.nsp"
            package_path.write_bytes(package(archive))
            calls = []

            def run(args, **kwargs):
                calls.append(args)
                if "--dlc" in args:
                    stage = Path(args[-1]).parent
                    self.assertEqual({p.name for p in stage.iterdir()}, set(contents) | {"content.tik"})
                    self.assertEqual((stage / "content.tik").read_bytes(), b"ticket autoral")
                    self.assertEqual((stage / "data.nca").read_bytes(), contents["data.nca"])
                    shutil.copytree(authored, Path(args[-1]) / "romfs")
                return subprocess.CompletedProcess(args, 0)

            with patch.multiple(import_dlc, ROOT=root, FILES=files, CONTENTS=hashes), \
                    patch.object(import_dlc, "require_space"), patch.object(import_dlc.subprocess, "run", side_effect=run):
                missing = dict(archive)
                del missing[b"meta.cnmt.nca"]
                missing[b"0" * 32 + b".ncz"] = bytes(import_dlc.HEADER + 16)
                missing[b"1" * 32 + b".cnmt.nca"] = b"metadados alternativos autorais"
                for i in range(31):
                    missing[f"f{i:031x}.nca".encode()] = b"conteudo adicional autoral"
                package_path.write_bytes(package(missing))
                log = io.StringIO()
                with redirect_stdout(log), self.assertRaisesRegex(ValueError, r"falta.*meta\.cnmt\.nca.*0100152000023001 v65536"):
                    import_dlc.install(package_path, root / "fixture.keys", local)
                self.assertIn("0" * 32 + ".ncz", log.getvalue())
                self.assertIn("1" * 32 + ".cnmt.nca", log.getvalue())
                self.assertIn("(+1 omitidos)", log.getvalue())
                self.assertNotIn(f"f{30:031x}.nca", log.getvalue())
                self.assertNotIn("unrelated.nca", log.getvalue())
                self.assertNotIn(".tik", log.getvalue())
                empty_keys = root / "empty.keys"
                empty_keys.touch()
                with self.assertRaisesRegex(ValueError, "prod.keys.*ausente ou vazio"):
                    import_dlc.install(package_path, empty_keys, local)
                ambiguous = dict(archive)
                ambiguous[b"0100152000023001.second.tik"] = b"ambiguous"
                package_path.write_bytes(package(ambiguous))
                with self.assertRaisesRegex(ValueError, "ticket"):
                    import_dlc.install(package_path, root / "fixture.keys", local)
                wrong_ticket = dict(archive)
                del wrong_ticket[b"0100152000023001.fixture.tik"]
                package_path.write_bytes(package(wrong_ticket))
                with self.assertRaisesRegex(ValueError, "ticket"):
                    import_dlc.install(package_path, root / "fixture.keys", local)
                archive[b"data.nca"] = b"x" * len(contents["data.nca"])
                package_path.write_bytes(package(archive))
                with self.assertRaises(ValueError):
                    import_dlc.install(package_path, root / "fixture.keys", local)
                self.assertEqual(calls, [])
                self.assertEqual(json.loads((local / "candidate.json").read_text()), candidate)
                self.assertFalse((data / "extracted/dlc").exists())
                archive[b"data.nca"] = contents["data.nca"]
                package_path.write_bytes(package(archive))
                with patch.object(import_dlc.subprocess, "run", return_value=subprocess.CompletedProcess([], 20)):
                    with self.assertRaises(ValueError):
                        import_dlc.install(package_path, root / "fixture.keys", local)
                self.assertEqual(json.loads((local / "candidate.json").read_text()), candidate)
                self.assertFalse((data / "extracted/dlc").exists())
                import_dlc.install(package_path, root / "fixture.keys", local)
                installed = json.loads((local / "candidate.json").read_text())
                self.assertEqual(json.loads((local / "dlc.json").read_text()), {"enabled": False})
                self.assertEqual(len(calls), 2)
                self.assertEqual((local / "config.json").read_text(), '{"fixture":true}')
                for key in ("dlc-manifest", "dlc-contents", "dlc-version"):
                    record = installed["files"][key]
                    self.assertEqual(import_dlc.sha(Path(record["path"])), record["sha256"])
                import_dlc.install(package_path, root / "fixture.keys", local)
                self.assertEqual(len(calls), 2)
                self.assertEqual(json.loads((local / "candidate.json").read_text())["identity"], installed["identity"])
                (local / "dlc.json").write_text('{"enabled":false}')
                before_reinstall = json.loads((local / "candidate.json").read_text())
                with patch.object(import_dlc.subprocess, "run", return_value=subprocess.CompletedProcess([], 20)):
                    with self.assertRaises(ValueError):
                        import_dlc.install(package_path, root / "fixture.keys", local, reinstall=True)
                self.assertEqual(json.loads((local / "candidate.json").read_text()), before_reinstall)
                self.assertEqual(list(local.glob("dlc-backup-*")), [])
                del archive[b"unrelated.nca"]
                del archive[b"0100000000000000.fixture.tik"]
                package_path.write_bytes(package(archive))
                import_dlc.install(package_path, root / "fixture.keys", local, reinstall=True)
                self.assertEqual(len(calls), 4)
                self.assertEqual(json.loads((local / "dlc.json").read_text()), {"enabled": False})
                self.assertEqual(json.loads((local / "candidate.json").read_text()), before_reinstall)
                self.assertEqual(len(list(local.glob("dlc-backup-*"))), 1)
                content_path = Path(installed["files"]["dlc-contents"]["path"])
                content_path.write_bytes(b"danificado")
                with patch.object(import_dlc.subprocess, "run", return_value=subprocess.CompletedProcess([], 20)):
                    with self.assertRaises(ValueError):
                        import_dlc.install(package_path, root / "fixture.keys", local)
                self.assertEqual(content_path.read_bytes(), b"danificado")
                self.assertEqual(json.loads((local / "candidate.json").read_text()), installed)
                with patch.object(import_dlc, "atomic_json", side_effect=PermissionError("locked candidate")):
                    with self.assertRaisesRegex(PermissionError, "locked candidate"):
                        import_dlc.install(package_path, root / "fixture.keys", local)
                self.assertEqual(content_path.read_bytes(), b"danificado")
                self.assertEqual(json.loads((local / "candidate.json").read_text()), installed)
                self.assertEqual(len(list(local.glob("dlc-backup-*"))), 1)
                section = struct.pack("<8sQQQQQ16s16s", b"NCZSECTN", 1, len(header), len(body), 1, 0,
                                      bytes(16), bytes(16))
                archive[b"data.ncz"] = header + section + ZstdCompressor().compress(body)
                package_path = root / "dlc.nsz"
                package_path.write_bytes(package(archive))
                with self.assertRaisesRegex(ValueError, r"duas variantes.*data\.nca.*0100152000023001 v65536"):
                    import_dlc.install(package_path, root / "fixture.keys", local)
                del archive[b"data.nca"]
                package_path.write_bytes(package(archive))
                import_dlc.install(package_path, root / "fixture.keys", local)
                self.assertEqual(content_path.read_bytes(), (authored / "contents.dat").read_bytes())
                backups = list(local.glob("dlc-backup-*"))
                self.assertEqual(len(backups), 2)
                self.assertEqual(list(local.glob("dlc-stage-*")), [])
                self.assertIn(b"danificado", [(backup / "0100152000023001/romfs/contents.dat").read_bytes() for backup in backups])
                installed["data_root"] = str(local / "../fora")
                (local / "candidate.json").write_text(json.dumps(installed))
                with self.assertRaises(ValueError):
                    import_dlc.install(package_path, root / "fixture.keys", local)
                self.assertFalse((root / "fora").exists())

    def test_repacked_package_is_staged_by_size_and_checked_by_romfs(self):
        # (#185 #225 #250 #251) Standard-crypto repacks rename the NCAs and drop the ticket.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            local = root / "local"
            data = local / "game-data/test"
            data.mkdir(parents=True)
            executable = local / "runtime.exe"
            executable.write_bytes(b"executavel autoral")
            records, inputs = {}, {}
            for name in ("main", "sdk", "subsdk0", "main.npdm"):
                path = local / name
                path.write_bytes(name.encode())
                records["npdm" if name == "main.npdm" else name] = import_dlc.file_record(path)
                inputs[name] = records["npdm" if name == "main.npdm" else name]["sha256"]
            candidate = {"schema": 2, "profile": "mk8d-smm2-experimental", "gameplay_verified": False,
                         "files": records, "executable": import_dlc.file_record(executable), "data_root": str(data)}
            (local / "candidate.json").write_text(json.dumps(candidate))
            (local / "generation.json").write_text(json.dumps({"identity": "a" * 64}))
            (root / "fixture.keys").write_bytes(b"authored keys fixture")
            profile = root / "games/mk8d/profiles"
            profile.mkdir(parents=True)
            (profile / "4.0.1.json").write_text(json.dumps({"input_sha256": inputs}))
            authored = root / "authored"
            files = fixture_files(authored)
            header = b"H" * 0x4000
            body = b"R" * 0x2000
            pinned = {"a" * 32 + ".nca": (len(header + body), "0" * 64), "b" * 32 + ".cnmt.nca": (3584, "0" * 64)}
            section = struct.pack("<8sQQQQQ16s16s", b"NCZSECTN", 1, len(header), len(body), 1, 0, bytes(16), bytes(16))
            archive = {("c" * 32 + ".ncz").encode(): header + section + ZstdCompressor().compress(body),
                       ("d" * 32 + ".cnmt.nca").encode(): b"M" * 3584,
                       ("e" * 32 + ".nca").encode(): b"jogo" * 100,
                       b"../" + b"f" * 32 + b".nca": b"M" * 3584,
                       b"0100152000022800000000000000000a.tik": b"ticket da atualizacao"}
            package_path = root / "dlc.nsz"
            staged = {}

            def run(args, **kwargs):
                if "--dlc" in args:
                    stage = Path(args[-1]).parent
                    staged.update({p.name: p.read_bytes() for p in stage.iterdir() if p.is_file()})
                    shutil.copytree(authored, Path(args[-1]) / "romfs")
                return subprocess.CompletedProcess(args, 0)

            with patch.multiple(import_dlc, ROOT=root, FILES=files, CONTENTS=pinned), \
                    patch.object(import_dlc, "require_space"), patch.object(import_dlc.subprocess, "run", side_effect=run):
                only_update = {b"e" * 32 + b".nca": b"jogo" * 100,
                               b"0100152000022800000000000000000a.tik": b"ticket da atualizacao"}
                package_path.write_bytes(package(only_update))
                with self.assertRaisesRegex(ValueError, r"0100152000022800 \(atualização\).*não o do jogo"):
                    import_dlc.install(package_path, root / "fixture.keys", local)
                self.assertEqual(staged, {})
                package_path.write_bytes(package(archive))
                log = io.StringIO()
                with redirect_stdout(log):
                    import_dlc.install(package_path, root / "fixture.keys", local)
                self.assertNotIn("entradas NCA/NCZ", log.getvalue())
                self.assertEqual(staged, {"c" * 32 + ".nca": header + body, "d" * 32 + ".cnmt.nca": b"M" * 3584})
                installed = json.loads((local / "candidate.json").read_text())
                self.assertIn("dlc-contents", installed["files"])
                with patch.object(import_dlc.subprocess, "run", return_value=subprocess.CompletedProcess([], 22)):
                    with self.assertRaisesRegex(ValueError, "v65536"):
                        import_dlc.install(package_path, root / "fixture.keys", local, reinstall=True)
                log = io.StringIO()
                with patch.object(import_dlc.subprocess, "run", return_value=subprocess.CompletedProcess([], 23)):
                    with redirect_stdout(log), self.assertRaisesRegex(ValueError, "não foi encontrado"):
                        import_dlc.install(package_path, root / "fixture.keys", local, reinstall=True)
                self.assertIn("c" * 32 + ".ncz", log.getvalue())
                self.assertNotIn(".tik", log.getvalue())

                # A two-entry repack can change the container sizes while preserving its RomFS.
                resized = {("c" * 32 + ".nca").encode(): header + body + b"padding",
                           ("d" * 32 + ".cnmt.nca").encode(): b"M" * 4096}
                package_path.write_bytes(package(resized))
                staged.clear()
                import_dlc.install(package_path, root / "fixture.keys", local, reinstall=True)
                self.assertEqual(staged, {name.decode(): data for name, data in resized.items()})
                before = (local / "candidate.json").read_bytes()
                for payload, detail in [
                    (b"unverified", "contents.dat tem 10 bytes. Esperado: 4096 bytes."),
                    (b"x" * 4096, "o SHA-256 de contents.dat não corresponde ao perfil."),
                ]:
                    with self.subTest(detail=detail):
                        (authored / "contents.dat").write_bytes(payload)
                        with self.assertRaises(ValueError) as error:
                            import_dlc.install(package_path, root / "fixture.keys", local, reinstall=True)
                        self.assertEqual(str(error.exception.__cause__), f"DLC: {detail}")
                        self.assertIn("v65536", str(error.exception))
                        self.assertEqual(before, (local / "candidate.json").read_bytes())
                        import_dlc.validate_installation(local / "dlc")

    def test_repack_with_other_sizes_goes_to_the_native_tool_by_header(self):
        # (#257) A BCP package whose cnmt and data NCAs have other sizes than the pinned ones.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            local = root / "local"
            data = local / "game-data/test"
            data.mkdir(parents=True)
            executable = local / "runtime.exe"
            executable.write_bytes(b"executavel autoral")
            records, inputs = {}, {}
            for name in ("main", "sdk", "subsdk0", "main.npdm"):
                path = local / name
                path.write_bytes(name.encode())
                records["npdm" if name == "main.npdm" else name] = import_dlc.file_record(path)
                inputs[name] = records["npdm" if name == "main.npdm" else name]["sha256"]
            candidate = {"schema": 2, "profile": "mk8d-smm2-experimental", "gameplay_verified": False,
                         "files": records, "executable": import_dlc.file_record(executable), "data_root": str(data)}
            (local / "candidate.json").write_text(json.dumps(candidate))
            (local / "generation.json").write_text(json.dumps({"identity": "a" * 64}))
            (root / "fixture.keys").write_bytes(b"authored keys fixture")
            profile = root / "games/mk8d/profiles"
            profile.mkdir(parents=True)
            (profile / "4.0.1.json").write_text(json.dumps({"input_sha256": inputs}))
            authored = root / "authored"
            files = fixture_files(authored)
            pinned = {"a" * 32 + ".nca": (114688, "0" * 64), "b" * 32 + ".cnmt.nca": (3584, "0" * 64)}
            archive = {("9" * 32 + ".nca").encode(): b"D" * 5000, ("7" * 32 + ".cnmt.nca").encode(): b"M" * 4096,
                       b"0100152000023001000000000000000a.tik": b"ticket autoral"}
            package_path = root / "dlc.nsp"
            package_path.write_bytes(package(archive))
            staged = {}

            def run(args, **kwargs):
                if "--dlc" in args:
                    stage = Path(args[-1]).parent
                    staged.update({p.name: p.read_bytes() for p in stage.iterdir() if p.is_file()})
                    shutil.copytree(authored, Path(args[-1]) / "romfs")
                return subprocess.CompletedProcess(args, 0, b"", b"")

            with patch.multiple(import_dlc, ROOT=root, FILES=files, CONTENTS=pinned), \
                    patch.object(import_dlc, "require_space"), patch.object(import_dlc.subprocess, "run", side_effect=run):
                log = io.StringIO()
                with redirect_stdout(log):
                    import_dlc.install(package_path, root / "fixture.keys", local)
                self.assertIn("identifica o conteúdo pelo cabeçalho", log.getvalue())
                self.assertIn("9" * 32 + ".nca (5000 bytes)", log.getvalue())
                self.assertEqual(staged, {"9" * 32 + ".nca": b"D" * 5000, "7" * 32 + ".cnmt.nca": b"M" * 4096,
                                          "content.tik": b"ticket autoral"})
                self.assertIn("dlc-contents", json.loads((local / "candidate.json").read_text())["files"])
                # Another edition: the tool's own diagnosis reaches the log.
                refused = subprocess.CompletedProcess([], 22, b"", b"DLC: metadata v131072, 1 contents\n")
                log = io.StringIO()
                with patch.object(import_dlc.subprocess, "run", return_value=refused), redirect_stdout(log), \
                        self.assertRaisesRegex(ValueError, "v65536"):
                    import_dlc.install(package_path, root / "fixture.keys", local, reinstall=True)
                self.assertIn("DLC (ferramenta): DLC: metadata v131072, 1 contents", log.getvalue())
                # Only the update's ticket: still the "select the DLC" error, nothing staged.
                staged.clear()
                package_path.write_bytes(package({("9" * 32 + ".nca").encode(): b"D" * 5000,
                                                  b"0100152000022800000000000000000a.tik": b"ticket da atualizacao"}))
                with redirect_stdout(io.StringIO()), self.assertRaisesRegex(ValueError, "não o do jogo"):
                    import_dlc.install(package_path, root / "fixture.keys", local, reinstall=True)
                self.assertEqual(staged, {})

                # A DLC ticket in an oversized member set gets the fresh-dump hint.
                too_many = {f"{i:032x}.nca".encode(): b"D" * 5000 for i in range(import_dlc.REPACK_LIMIT + 1)}
                too_many[b"0100152000023001000000000000000a.tik"] = b"ticket autoral"
                package_path.write_bytes(package(too_many))
                with redirect_stdout(io.StringIO()), self.assertRaisesRegex(ValueError, "Extraia uma nova cópia"):
                    import_dlc.install(package_path, root / "fixture.keys", local, reinstall=True)
                self.assertEqual(staged, {})

    def test_adaptation_rejects_upstream_drift(self):
        with tempfile.TemporaryDirectory() as temporary:
            runtime = Path(temporary)
            (runtime / "services").mkdir()
            (runtime / "services/misc.c").write_text("alterado")
            with self.assertRaises(ValueError):
                dlc.prepare(runtime)

    def test_adaptation_composes_with_mii_resource_mount(self):
        # toolchain/host.py adapts the same system-archive path for MiiModel resources first.
        base = ROOT / "upstream/smm2recomp/recomp/runtime/services"
        upstream_path = ('    char dir[64], why[256];\n'
                         '    snprintf(dir, sizeof dir, "sysdata/%016llx", (unsigned long long)data_id);')
        mii_path = '''    char dir[4096], why[256];
    const char *mii = data_id == 0x0100000000000802ull ? getenv("MK8_MII_RESOURCE_DIR") : NULL;
    int length = mii && *mii ? snprintf(dir, sizeof dir, "%s", mii)
        : snprintf(dir, sizeof dir, "sysdata/%016llx", (unsigned long long)data_id);
    if (length < 0 || (size_t)length >= sizeof dir) return NULL;'''
        with tempfile.TemporaryDirectory() as temporary:
            runtime = Path(temporary)
            (runtime / "services").mkdir()
            for name in ("misc.c", "fs.c"):
                (runtime / "services" / name).write_bytes((base / name).read_bytes())
            fs = runtime / "services/fs.c"
            text = fs.read_text(encoding="utf-8")
            self.assertEqual(text.count(upstream_path), 1)
            fs.write_text(text.replace(upstream_path, mii_path), encoding="utf-8")
            dlc.prepare(runtime)
            text = fs.read_text(encoding="utf-8")
            self.assertNotIn("char dir[64]", text)
            self.assertNotIn(mii_path, text)
            self.assertEqual(text.count('getenv("MK8_MII_RESOURCE_DIR")'), 1)
            self.assertEqual(text.count("mk8_dlc_storage_path(data_id, dlc_dir, sizeof dlc_dir)"), 1)
            # DLC titles first, then the Mii archive, then the default system data folder.
            order = [text.index(marker) for marker in ('dlc ? snprintf(dir, sizeof dir, "%s", dlc_dir)',
                                                       'mii && *mii ? snprintf', '"sysdata/%016llx"')]
            self.assertEqual(order, sorted(order))
            self.assertIn("(size_t)length >= sizeof dir) return NULL;", text)
            with self.assertRaises(ValueError):
                dlc.prepare(runtime)

    def test_dlc_survives_new_build_and_preserves_disabled_preference(self):
        with tempfile.TemporaryDirectory() as temporary:
            local = Path(temporary)
            old = local / "game-data/old"
            folder = old / "extracted/dlc/0100152000023001/romfs"
            files = fixture_files(folder)
            (local / "dlc.json").write_text('{"enabled":false}')
            with patch.object(import_dlc, "FILES", files):
                (folder.parent.parent / "installed.bin").write_bytes(import_dlc.manifest_bytes())
                candidate = {"data_root": str(old), "files": {}}
                (local / "candidate.json").write_text(json.dumps(candidate))
                new = {"data_root": str(local / "game-data/new"), "files": {}}
                import_dlc.attach(new, local)
                stable = local / "dlc"
                self.assertTrue((stable / "installed.bin").is_file())
                import_dlc.attach(candidate, local)
                self.assertEqual(candidate["files"], new["files"])
                self.assertEqual(json.loads((local / "dlc.json").read_text()), {"enabled": False})
                (stable / "0100152000023001/romfs/contents.dat").write_bytes(b"bad")
                with self.assertRaises(ValueError):
                    import_dlc.attach(new, local)


@unittest.skipUnless(DEFAULT_COMPILER.is_file(), "Compilador nativo necessário")
@unittest.skipUnless(WINDOWS, "Reserves guest memory with VirtualAlloc/VirtualFree")
class DlcRuntimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temporary.cleanup)
        cls.root = Path(cls.temporary.name)
        harness = cls.root / "harness.c"
        harness.write_text(HARNESS)
        cls.exe = cls.root / "dlc-test.exe"
        base = ROOT / "upstream/smm2recomp/recomp"
        result = subprocess.run([*cflags(), "-O1",
                                 '-DMBEDTLS_USER_CONFIG_FILE="mbedtls_user_config.h"',
                                 "-I" + str(base / "runtime"), "-I" + str(base / "runtime/net"),
                                 "-I" + str(base / "third_party/mbedtls/include"),
                                 "-I" + str(ROOT / "runtime/mk8/services"), harness,
                                 base / "third_party/mbedtls/library/sha256.c", base / "third_party/mbedtls/library/platform_util.c",
                                 "-o", cls.exe], capture_output=True, env=compiler_env())
        if result.returncode:
            raise RuntimeError(result.stderr.decode(errors="replace"))

    def check(self, mutate=None, installed=True, disabled=False, explicit_root=False):
        with tempfile.TemporaryDirectory() as temporary:
            extracted = Path(temporary) / "extracted"
            (extracted / "romfs").mkdir(parents=True)
            folder = extracted / "dlc/0100152000023001/romfs"
            if installed:
                files = fixture_files(folder)
                with patch.object(import_dlc, "FILES", files):
                    (folder.parent.parent / "installed.bin").write_bytes(import_dlc.manifest_bytes())
                if mutate:
                    mutate(folder)
            env = dict(os.environ)
            env.pop("MK8_DLC_ROOT", None)
            if disabled:
                env["MK8_DLC_ROOT"] = ""
            elif explicit_root:
                env["MK8_DLC_ROOT"] = str(folder.parent.parent)
            result = subprocess.run([self.exe, extracted / "romfs"], capture_output=True, text=True, timeout=20, env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            return list(map(int, result.stdout.split()))

    def test_no_dlc_reports_zero_and_cannot_prepare_or_mount(self):
        values = self.check(installed=False)
        self.assertEqual(values[:4], [0, 0, 0, 0])
        self.assertNotEqual(values[5], 0)
        self.assertEqual(values[14:18], [-1, 0, -1, 1])

    def test_disabled_dlc_keeps_files_but_cannot_list_prepare_or_mount(self):
        values = self.check(disabled=True)
        self.assertEqual(values[:4], [0, 0, 0, 0])
        self.assertNotEqual(values[5], 0)
        self.assertEqual(values[14:18], [-1, 0, -1, 1])

    def test_explicit_installation_root_still_requires_real_valid_files(self):
        values = self.check(explicit_root=True)
        self.assertEqual(values[:6], [0, 1, 0, 1, 1, 0])
        self.assertEqual(values[14], 1)
        values = self.check(lambda folder: (folder / "contents.dat").write_bytes(b""), explicit_root=True)
        self.assertNotEqual(values[0], 0)
        self.assertEqual(values[14], -1)

    def test_installed_dlc_lists_one_index_and_validates_buffers(self):
        values = self.check()
        self.assertEqual(values[:6], [0, 1, 0, 1, 1, 0])
        self.assertTrue(all(values[index] != 0 for index in range(6, 11)))
        self.assertEqual(values[11:18], [0, 0xa5a5a5a5, 0xa5a5a5a5, 1, 0, -1, 1])
        self.assertNotEqual(values[18], 0)

    def test_corruption_empty_files_and_truncated_manifest_are_rejected(self):
        for mutate in (lambda folder: (folder / "contents.dat").write_bytes(b""),
                       lambda folder: (folder / "contents.dat").write_bytes(b"x" * 4096),
                       lambda folder: (folder.parent.parent / "installed.bin").write_bytes(b"MK8DLC1\0")):
            with self.subTest(mutate=mutate):
                values = self.check(mutate)
                self.assertNotEqual(values[0], 0)
                self.assertEqual(values[14], -1)

    def test_manifest_identity_version_index_and_hashes_are_checked(self):
        for offset in (0, 8, 16, 24, 28, 32, 40, 48, 80):
            def mutate(folder):
                path = folder.parent.parent / "installed.bin"
                content = bytearray(path.read_bytes())
                content[offset] ^= 1
                path.write_bytes(content)
            with self.subTest(offset=offset):
                values = self.check(mutate)
                self.assertNotEqual(values[0], 0)
                self.assertEqual(values[14], -1)


if __name__ == "__main__":
    unittest.main()

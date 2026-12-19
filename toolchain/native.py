"""Compile generated AArch64 C to a resumable native object archive."""
import concurrent.futures
import hashlib
import json
import os
import platform
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
# The launcher shares one tool folder between its unpacked versions (no junction: WinError 448).
TOOLS = Path(os.environ.get('MK8_NATIVE_TOOLS') or ROOT / 'local/native-tools')
WINDOWS = os.name == 'nt'


def build_target(windows, machine):
    """The game code's host target: (target, flags, game ABI id, CPU level, extra Linux code-model flags).

    Linux builds the game code for the machine it runs on: x86-64, or AArch64 (#309). The generated C keeps the portable
    FP/SIMD lowering (profile "simd": "c") on both, so the same guest patches apply; only the host target changes.
    Windows stays x86-64 (Windows on ARM runs it under emulation).
    """
    if windows:
        return 'x86_64-windows-gnu', ['-target', 'x86_64-windows-gnu', '-mcpu=x86_64_v2'], 'dev', 'x86-64-v2', []
    arch = 'aarch64' if machine.lower() in ('aarch64', 'arm64') else 'x86_64'
    level = 'armv8-a' if arch == 'aarch64' else 'x86-64-v2'
    # The x86-64 game library is linked with the large code model. AArch64's default model already reaches +-4 GB
    # from PC-relative code, far more than the ~120 MB of game code, and clang refuses the large model with -fPIC there.
    model = ['-mcmodel=large'] if arch == 'x86_64' else []
    return arch + '-linux-gnu', ['--target=' + arch + '-linux-gnu', '-march=' + level], f'mk8-linux-{arch}-v1', level, model


TARGET, TARGET_FLAGS, GAME_ABI_ID, CPU_LEVEL, LINUX_CODE_MODEL = build_target(WINDOWS, platform.machine())
DEFAULT_COMPILER = (TOOLS / 'zig-x86_64-windows-0.17.0/zig.exe' if WINDOWS
                    else Path(shutil.which('clang') or 'clang'))


def cc(compiler=DEFAULT_COMPILER, cpp=False):
    if WINDOWS:
        return [compiler, 'c++' if cpp else 'cc']
    return [shutil.which('clang++') or 'clang++'] if cpp else [compiler]


def sdl3_flags():
    """SDL3 include and link flags for a native harness, on either host.

    The tests used to pass `-I DEPS/include` and `DEPS/lib/libSDL3.dll.a`, the MinGW import library that only exists on
    Windows. On Linux SDL3 is a system package, so pkg-config supplies the same flags.
    """
    if WINDOWS:
        deps = TOOLS / 'deps/packages/ucrt64'
        return ['-I' + str(deps / 'include'), str(deps / 'lib/libSDL3.dll.a')]
    import shlex
    import subprocess
    env = dict(os.environ)
    pkg = str(TOOLS / 'linux-sdk/lib/pkgconfig')
    if env.get('PKG_CONFIG_PATH'):
        pkg += os.pathsep + env['PKG_CONFIG_PATH']
    env['PKG_CONFIG_PATH'] = pkg
    return shlex.split(subprocess.check_output(['pkg-config', '--cflags', '--libs', 'sdl3'], text=True, env=env))


def shaderc_link():
    """The shaderc link arguments for a native harness, on either host.

    The tests passed DEPS/'lib/libshaderc_shared.dll.a', the MinGW import library that only exists on Windows. On
    Linux shaderc is a system package, so pkg-config supplies the same link flags.
    """
    if WINDOWS:
        return [str(TOOLS / 'deps/packages/ucrt64/lib/libshaderc_shared.dll.a')]
    import shlex
    import subprocess
    env = dict(os.environ)
    pkg = str(TOOLS / 'linux-sdk/lib/pkgconfig')
    if env.get('PKG_CONFIG_PATH'):
        pkg += os.pathsep + env['PKG_CONFIG_PATH']
    env['PKG_CONFIG_PATH'] = pkg
    return shlex.split(subprocess.check_output(['pkg-config', '--libs', 'shaderc'], text=True, env=env))


def dep_include():
    """The include directory of the pinned native dependencies (VulkanMemoryAllocator et al).

    The tests passed DEPS/'include', the MinGW ucrt64 tree, which only exists on Windows. On Linux the pinned
    dependencies are unpacked under TOOLS/'deps/linux/include'.
    """
    return TOOLS / 'deps/packages/ucrt64/include' if WINDOWS else TOOLS / 'deps/linux/include'


def cflags(cpp=False):
    """The compile flags for the host target, for native harnesses that are built and run here.

    The tests used to hardcode `zig cc -target x86_64-windows-gnu`, which only works on Windows where DEFAULT_COMPILER
    is the Zig multicall binary and its `cc` subcommand selects the C driver. On Linux DEFAULT_COMPILER is clang, which
    has no `cc` subcommand, so the same command line fails before it compiles anything. TARGET_FLAGS already carries the
    right target for the host, and the harness C uses no platform API, so no extra include or link flags are needed.
    """
    return [*cc(cpp=cpp), *TARGET_FLAGS]


def archiver(compiler=DEFAULT_COMPILER):
    """Zig is a multicall binary; the Linux build uses the system LLVM archiver."""
    return [str(Path(compiler).absolute()), 'ar'] if WINDOWS else [shutil.which('llvm-ar') or 'llvm-ar']


def write_archive(compiler, archive, objects):
    """Thin archive references follow the objects when their containing tree moves."""
    archive = Path(archive).absolute()
    names = []
    for obj in objects:
        try:
            name = os.path.relpath(Path(obj).absolute(), archive.parent)
        except ValueError:  # Objects on a different drive are explicitly non-portable.
            name = str(Path(obj).absolute())
        names.append('"' + name.replace('\\', '/') + '"')
    response = archive.parent / 'archive.rsp'
    response.write_text('\n'.join(names), encoding='utf-8')
    pending = archive.with_suffix(f'.{time.time_ns()}.pending.a')
    subprocess.run([*archiver(compiler), 'rcsT', pending.name, '@archive.rsp'],
                   cwd=archive.parent, check=True, env=compiler_env())
    pending.replace(archive)


def compiler_path(path):
    # Rust canonicalize supplies extended Windows paths; clang's -I does not accept that prefix.
    value = str(path)
    if value.startswith('\\\\?\\UNC\\'):
        value = '\\\\' + value[8:]
    elif value.startswith('\\\\?\\'):
        value = value[4:]
    return Path(value)


def digest(path):
    with Path(path).open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


DEFAULT_OBJECT_CACHE = TOOLS / 'objects'


def cache_key(key):
    """Content address of an object: unit source, runtime headers, compiler and flags, without the job path.

    The job-specific runtime include path (local/builds/<identity>/runtime/runtime) is the only absolute path in the
    flags; the headers behind it are already hashed by name and content in the environment identity.
    """
    flags = ['-I<runtime>' if flag.startswith('-I') else flag for flag in key['flags']]
    return hashlib.sha256(json.dumps({'source': key['source'], 'environment': key['environment'], 'flags': flags},
                                     sort_keys=True).encode()).hexdigest()


def _place(src, dst):
    """Atomically make dst a hard link to src (a copy where links are unavailable)."""
    pending = dst.with_name(dst.name + f'.{os.getpid()}.{threading.get_ident()}.link')
    pending.unlink(missing_ok=True)
    try:
        os.link(src, pending)
    except OSError:
        shutil.copyfile(src, pending)
    pending.replace(dst)


def cache_lookup(cache, address):
    """Path of a verified cached object, or None. A mismatching entry is ignored, never trusted."""
    obj, receipt = cache/address[:2]/(address + '.o'), cache/address[:2]/(address + '.json')
    if not (obj.is_file() and receipt.is_file()):
        return None
    try:
        record = json.loads(receipt.read_text(encoding='utf-8'))
        return obj if isinstance(record, dict) and record.get('sha256') == digest(obj) else None
    except (FileNotFoundError, ValueError):
        return None


def cache_store(cache, address, obj, sha256):
    folder = cache/address[:2]
    folder.mkdir(parents=True, exist_ok=True)
    _place(obj, folder/(address + '.o'))
    receipt = folder/(address + f'.{os.getpid()}.{threading.get_ident()}.pending')
    receipt.write_text(json.dumps({'sha256': sha256}), encoding='utf-8')
    receipt.replace(folder/(address + '.json'))


def seed_cache(builds, cache):
    """Register objects of earlier builds (receipt and hash verified) so a new build identity reuses them.

    Only the native object folders are read: <build>/native*/<module>/*.json and <build>/native*/*.json; junctions
    elsewhere in a build folder are never followed. Returns the number of objects added.
    """
    added = 0
    for folder in sorted(Path(builds).glob('*/native*')):
        if not folder.is_dir() or folder.is_symlink() or getattr(folder, 'is_junction', lambda: False)():
            continue
        for stamp in [*folder.glob('*.json'), *folder.glob('*/*.json')]:
            try:
                receipt = json.loads(stamp.read_text(encoding='utf-8'))
                key = receipt['input']
                address = cache_key(key)
            except (OSError, ValueError, KeyError, TypeError):
                continue
            obj = stamp.with_suffix('.o')
            # Existence is enough here (cheap on later runs); every use re-verifies the hash in cache_lookup.
            if (cache/address[:2]/(address + '.json')).is_file() or not obj.is_file() \
                    or digest(obj) != receipt.get('sha256'):
                continue
            cache_store(cache, address, obj, receipt['sha256'])
            added += 1
    return added


def linux_available_memory(meminfo='/proc/meminfo'):
    """MemAvailable in bytes, or None."""
    try:
        for line in Path(meminfo).read_text(encoding='ascii').splitlines():
            if line.startswith('MemAvailable:'):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def default_workers():
    env = os.environ.get('MK8_NATIVE_JOBS')
    if env:
        jobs = int(env)
        if not 1 <= jobs <= 16:
            raise ValueError('MK8_NATIVE_JOBS deve estar entre 1 e 16')
        return jobs
    logical = os.cpu_count() or 2
    if os.name != 'nt':
        # As on Windows: every thread but two, as far as the available memory allows (Linux used half the threads,
        # 4 compilers on a Steam Deck's 8). Without /proc/meminfo, the former half.
        available = linux_available_memory()
        if available is None:
            return max(1, min(8, logical // 2))
        return max(1, min(16, logical - 2, (available - 1024**3) // (320 * 1024**2)))
    import ctypes

    class MemoryStatus(ctypes.Structure):
        _fields_ = [('length', ctypes.c_uint32), ('load', ctypes.c_uint32),
                    ('total', ctypes.c_uint64), ('available', ctypes.c_uint64),
                    ('other', ctypes.c_uint64 * 5)]

    status = MemoryStatus()
    status.length = ctypes.sizeof(status)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return max(1, min(8, logical // 2))
    # Reserve 1 GiB for Windows and budget 320 MiB per compiler.
    budget = (status.available - 1024**3) // (320 * 1024**2)
    return max(1, min(16, logical - 2, budget))


def compiler_env():
    return {'ZIG_GLOBAL_CACHE_DIR': str(TOOLS/'cache'), **os.environ}


def compile_priority(source):
    size = source.stat().st_size
    if size < 128 * 1024 or source.stem.endswith('_table'):
        return 0, size
    # One large guest function can take much longer than a file of small functions.
    code = source.read_bytes()
    starts = [match.start() for match in re.finditer(rb'^void f_[^\n]*\{', code, re.M)] + [size]
    longest = max((end - start for start, end in zip(starts, starts[1:])), default=0)
    return (longest if longest >= 128 * 1024 else 0), size


def compile_modules(source, generated, output, modules, compiler=DEFAULT_COMPILER, optimization='-O0', workers=None,
                    cache=DEFAULT_OBJECT_CACHE):
    source, generated, output = map(compiler_path, (source, generated, output))
    if optimization not in ('-O0', '-O1', '-O2'):
        raise ValueError('Invalid native optimization level')
    if workers is None:
        workers = default_workers()
    if type(workers) is not int or not 1 <= workers <= 16:
        raise ValueError('Native compiler workers must be between 1 and 16')
    compiler = Path(compiler).resolve()
    from storage import require_space
    require_space(output)
    if not compiler.is_file():
        raise ValueError('Compilador nativo ausente: execute python scripts/setup-native.py')
    output.mkdir(parents=True, exist_ok=True)
    headers = {str(p.relative_to(source)): digest(p) for p in sorted((source/'runtime').rglob('*.h'))}
    identity = hashlib.sha256(json.dumps({'headers': headers, 'compiler': digest(compiler)}, sort_keys=True).encode()).hexdigest()
    flags = [*TARGET_FLAGS, *([] if WINDOWS else ['-fPIC', *LINUX_CODE_MODEL, '-DGAMELIB_ID="'+GAME_ABI_ID+'"']), optimization, '-fno-strict-aliasing',
             '-Wno-return-type', '-Wno-unused-label', '-D_FILE_OFFSET_BITS=64', '-I' + str(source/'runtime')]
    if optimization != '-O0':
        flags.append('-g0')
    entries = []
    for name in modules:
        files = sorted((generated/name).glob('*.c'))
        if not files or not (generated/name/(name+'_table.c')).is_file():
            raise ValueError(f'Módulo gerado incompleto: {name}')
        entries.extend((p, output/name/(p.stem+'.o')) for p in files)
    entries.append((source/'tools/gamelib_entry.c', output/'gamelib_entry.o'))
    if 'sdk' in modules:
        from sdk_exports import supplement
        extra = supplement(source, generated, output)
        if extra:
            code, table = extra
            entries = [(table if src == generated/'sdk/sdk_table.c' else src, obj) for src, obj in entries]
            entries.append((code, output/'sdk/sdk_assembly.o'))
    env = compiler_env()
    cache = Path(cache)
    # Builds live in <local>/builds/<identity>/<native folder>; earlier ones seed the shared cache.
    seeded = seed_cache(output.parent.parent, cache) if output.parent.parent.name == 'builds' else 0
    if seeded:
        print(f'Cache de objetos: {seeded} objetos de builds anteriores registrados.', flush=True)
    reused = []

    # Validate all bounded guest patches before scheduling the expensive compilation.
    from experimental import patch_friend_card, patch_no_mii_unit
    from yaz0_native import patch_unit as patch_yaz0_unit
    from cup_relocation import patch_unit as patch_cup_unit
    from ultrawide import patch_unit as patch_ultrawide_unit
    from ultrawide_hud import patch_unit as patch_ultrawide_hud_unit
    from settings_menu import patch_guest as patch_settings_guest
    from split_race_cadence import patch_unit as patch_split_race_unit
    from auto_lan import patch_guest as patch_lan_guest
    from infinity import patch_guest as patch_infinity_guest
    from eight_players import patch_unit as patch_eight_players_unit

    def patch_guest(pair):
        src, obj = pair
        original = src
        src = patch_ultrawide_unit(src, output)
        src = patch_ultrawide_hud_unit(src, output)
        src = patch_cup_unit(patch_yaz0_unit(patch_no_mii_unit(src, output), output), output)
        src = patch_split_race_unit(src, output, original)
        src = patch_settings_guest(src, original, output)
        src = patch_lan_guest(src, original, output)
        src = patch_friend_card(src, output, original)
        src = patch_infinity_guest(src, output, original)
        src = patch_eight_players_unit(src, original, output, generated)  # (last: hunks over the others)
        return src, obj

    entries = [patch_guest(pair) for pair in entries]

    def compile_one(pair):
        src, obj = pair
        obj.parent.mkdir(parents=True, exist_ok=True)
        stamp = obj.with_suffix('.json')
        key = {'source': digest(src), 'environment': identity, 'flags': flags}
        if obj.exists() and stamp.exists():
            try:
                receipt = json.loads(stamp.read_text(encoding='utf-8'))
                if isinstance(receipt, dict) and receipt.get('input') == key and receipt.get('sha256') == digest(obj):
                    return obj
            except (FileNotFoundError, ValueError):
                pass  # Interrupted metadata is not proof that an object can be reused.
        address = cache_key(key)
        cached = cache_lookup(cache, address)
        if cached:
            _place(cached, obj)
            record = {'input': key, 'sha256': digest(obj), 'cache': address}
            temp = stamp.with_suffix('.pending'); temp.write_text(json.dumps(record), encoding='utf-8'); temp.replace(stamp)
            reused.append(obj)
            return obj
        pending = obj.with_suffix('.pending.o')
        require_space(output)
        args = [*map(str, cc(compiler)), *flags, '-c', str(src), '-o', str(pending)]
        started = time.perf_counter()
        result = subprocess.run(args, capture_output=True, env=env)
        seconds = round(time.perf_counter() - started, 2)
        obj.with_suffix('.log').write_bytes(result.stdout+result.stderr)
        if result.returncode:
            raise ValueError(f'Compilação falhou: {src.name}\n' + result.stderr.decode('utf-8', 'replace')[-4000:])
        pending.replace(obj)
        record = {'input': key, 'sha256': digest(obj), 'seconds': seconds, 'cache': address}
        cache_store(cache, address, obj, record['sha256'])
        temp = stamp.with_suffix('.pending'); temp.write_text(json.dumps(record), encoding='utf-8'); temp.replace(stamp)
        return obj

    jobs = min(workers, os.cpu_count() or 1)
    # Keep the archive order stable while starting the larger units first.
    ordered = sorted(entries, key=lambda entry: compile_priority(entry[0]), reverse=True)
    print(f'Compilação nativa: {jobs} compiladores, {len(entries)} unidades.', flush=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as pool:
        for i, future in enumerate(concurrent.futures.as_completed(pool.submit(compile_one, entry) for entry in ordered), 1):
            future.result()
            print(f'Compilação nativa: {i}/{len(entries)} unidades', flush=True)
    objects = [obj for _, obj in entries]
    if reused:
        print(f'Cache de objetos: {len(reused)} de {len(entries)} unidades reaproveitadas sem recompilar.', flush=True)
    archive = output/'mk8d-game-code.a'
    # Thin archives reference cached objects instead of duplicating several GB of debug code.
    write_archive(compiler, archive, objects)
    receipt = {'state': 'native_objects', 'archive': str(archive), 'sha256': digest(archive),
               'object_files': [{'path': str(p), 'sha256': digest(p)} for p in objects],
               'target': TARGET, 'modules': list(modules), 'objects': len(objects), 'optimization': optimization, 'gameplay_verified': False,
               'remaining': ['link with native graphics and platform runtime', 'boot and race qualification']}
    (output/'native-receipt.json').write_text(json.dumps(receipt, indent=2), encoding='utf-8')
    return receipt

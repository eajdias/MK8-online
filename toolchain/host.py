"""Build the pinned runtime and link the private game library."""
import concurrent.futures
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys

from native import (CPU_LEVEL, DEFAULT_COMPILER, GAME_ABI_ID, LINUX_CODE_MODEL, ROOT, TARGET, TARGET_FLAGS, TOOLS, WINDOWS, cc,
                    compiler_env, compiler_path, default_workers, digest)

DEPS = TOOLS / 'deps/packages/ucrt64'
HOST_NAME = 'mk8drecomp.exe' if WINDOWS else 'mk8drecomp'
GAME_NAME = 'mk8dgame.dll' if WINDOWS else 'mk8dgame.so'
LINUX_SDK = TOOLS/'linux-sdk'
LINUX_PACKAGES = ['sdl3', 'vulkan', 'shaderc', 'libavformat', 'libavcodec', 'libavutil', 'libswscale']


def linux_pkg_config(*options):
    import shlex
    env = dict(os.environ)
    pkg_path = str(LINUX_SDK/'lib/pkgconfig')
    if env.get('PKG_CONFIG_PATH'):
        pkg_path += os.pathsep + env['PKG_CONFIG_PATH']
    env['PKG_CONFIG_PATH'] = pkg_path
    return shlex.split(subprocess.check_output(
        ['pkg-config', *options, *LINUX_PACKAGES], text=True, env=env))


def linux_libraries():
    libs = linux_pkg_config('--libs')
    if '-lshaderc' in libs and Path('/usr/lib/libshaderc_shared.so').is_file():
        libs[libs.index('-lshaderc')] = '-lshaderc_shared'
    return libs



def prepare_host_sources(source, output):
    # A gamepad layer toggle has no Alt key. Cancel it if keyboard navigation takes over (#368).
    imgui = (source/'third_party/imgui/imgui.cpp').read_text(encoding='utf-8')
    start = 'g.NavWindowingToggleLayer = start_windowing_with_gamepad ? true : false;'
    keyboard = '    if (g.NavWindowingToggleLayer && g.NavInputSource == ImGuiInputSource_Keyboard)'
    if imgui.count(start) != 1 or imgui.count(keyboard) != 1:
        raise ValueError('ImGui window navigation boundary changed')
    imgui = imgui.replace(start, start + '\n            g.NavWindowingToggleKey = ImGuiKey_None;')
    imgui = imgui.replace(keyboard, '''    if (g.NavInputSource == ImGuiInputSource_Keyboard && g.NavWindowingToggleKey == ImGuiKey_None)
        g.NavWindowingToggleLayer = false;
''' + keyboard)
    output.mkdir(parents=True, exist_ok=True)
    (output/'imgui.cpp').write_text(imgui, encoding='utf-8')
    runtime = output/'runtime'
    shutil.copytree(source/'runtime', runtime, dirs_exist_ok=True)
    from texture_copy import prepare as prepare_texture_copy
    prepare_texture_copy(runtime)
    from packed_color import prepare as prepare_packed_color
    from scene_scale import prepare as prepare_scene_scale
    prepare_packed_color(runtime)
    prepare_scene_scale(runtime)
    from eight_players import prepare as prepare_eight_players
    prepare_eight_players(runtime)
    for dependency in ('zstd', 'bcdec'):
        shutil.copytree(source/'third_party'/dependency, output/'third_party'/dependency, dirs_exist_ok=True)
    settings = runtime/'settings.c'
    text = settings.read_text(encoding='utf-8')
    old = '''    while (fgets(line, sizeof line, f)) {
        char key[64];
        char val[128];'''
    new = '''    while (fgets(line, sizeof line, f)) {
        // Windows startup sets binary file mode: accept both CRLF and LF INI files.
        line[strcspn(line, "\\r\\n")] = 0;
        char key[64];
        char val[128] = {0};'''
    if text.count(old) != 1:
        raise ValueError('Settings line parser changed upstream')
    settings.write_text(text.replace(old, new), encoding='utf-8')
    ipc = runtime/'ipc.h'
    text = ipc.read_text(encoding='utf-8')
    old = 'uint8_t data[0x200];'
    if text.count(old) != 1:
        raise ValueError('IPC response layout changed upstream')
    # Host-only structure: IPC serialization copies data explicitly, not this padding.
    ipc.write_text(text.replace(old, 'uint8_t data[0x200] __attribute__((aligned(8)));'), encoding='utf-8')
    language = runtime/'services/hid_set.c'
    text = language.read_text(encoding='utf-8')
    old = 'uint64_t *out = (uint64_t *)(uintptr_t)b->addr;'
    if text.count(old) != 1:
        raise ValueError('Language buffer implementation changed upstream')
    # The guest's output buffer may be only four-byte aligned; cpu.h defines u64u for this ABI.
    language.write_text(text.replace(old, 'u64u *out = (u64u *)(uintptr_t)b->addr;'), encoding='utf-8')
    objects = runtime/'nvn/objects.c'
    text = objects.read_text(encoding='utf-8')
    old = 'TB(uint64_t, 0x50) = A(1) ? *(uint64_t *)AP(1) : 0;'
    if text.count(old) != 1:
        raise ValueError('NVN packaged texture layout changed upstream')
    # Guest packaged layouts can start at a four-byte boundary.
    objects.write_text(text.replace(old, 'TB(uint64_t, 0x50) = A(1) ? *(u64u *)AP(1) : 0;'), encoding='utf-8')
    # Diagnostic flight recorder: establish whether queued render targets outlive their objects.
    # Diagnostic switches are read once (a GNU statement expression with its own static): getenv locks and scans
    # the environment, and these run per texture, per render target of every draw and per audio mix.
    text = objects.read_text(encoding='utf-8')
    for old, new in [
        ('    game_texture_init(t->addr, t->width, t->height, t->format);',
         '    if (({ static int mk8_on = -1; if (mk8_on < 0) mk8_on = getenv("MK8_TRACE_TEXTURES") != NULL; mk8_on; })) LOG("[mk8:tex-new] guest=%llx host=%p storage=%llx size=%ux%u format=%x lr=%llx\\n", A(0), (void *)t, t->addr, t->width, t->height, t->format, c->x[30]);\n    game_texture_init(t->addr, t->width, t->height, t->format);'),
        ('    if (t) { game_texture_final(t->addr); backend_texture_destroyed(t); free(t); }',
         '    if (({ static int mk8_on = -1; if (mk8_on < 0) mk8_on = getenv("MK8_TRACE_TEXTURES") != NULL; mk8_on; })) LOG("[mk8:tex-final] guest=%llx host=%p lr=%llx\\n", A(0), (void *)t, c->x[30]);\n    if (t) { game_texture_final(t->addr); backend_texture_destroyed(t); free(t); }')]:
        if text.count(old) != 1:
            raise ValueError('Texture lifetime diagnostic boundary changed')
        text = text.replace(old, new)
    objects.write_text(text, encoding='utf-8')
    execute = runtime/'nvn/vulkan/exec.c'
    text = execute.read_text(encoding='utf-8')
    old = '        VkFormat base = b ? b->format : vk_format(t->format);'
    if text.count(old) != 1:
        raise ValueError('Render-target layout diagnostic boundary changed')
    text = text.replace(old, '        if (({ static int mk8_on = -1; if (mk8_on < 0) mk8_on = getenv("MK8_TRACE_TEXTURES") != NULL; mk8_on; })) LOG("[mk8:rt-layout] slot=%d host=%p backend=%p\\n", i, (void *)t, (void *)b);\n'+old)
    execute.write_text(text, encoding='utf-8')
    audio = runtime/'services/audio.c'
    text = audio.read_text(encoding='utf-8')
    boundary = 'static void update_voice(Renderer *r, Voice *v, const uint8_t *p, uint8_t *out) {'
    gain = '    memcpy(&v->ds_addr, p + 72, 8);'
    if text.count(boundary) != 1 or text.count(gain) != 1:
        raise ValueError('Audio voice update changed upstream')
    star_music = (ROOT/'runtime/mk8/services/music_voice.inc').read_text(encoding='utf-8')
    text = text.replace(boundary, star_music+'\n'+boundary)
    text = text.replace(gain, gain+'''
    if (v->fmt == 6 && v->volume != 0.f && !mk8_course_music_enabled()) {
        uint64_t coefficient_bytes;
        memcpy(&coefficient_bytes, p + 80, sizeof coefficient_bytes);
        if (coefficient_bytes >= 32 && mk8_star_music_voice(v->ds_addr)) v->volume = 0.f;
    }''')
    old = 'case 1: OUT(uint64_t, 0) = 0x1000000; resp_size(resp, 8); break;  // GetWorkBufferSize: 16 MB'
    if text.count(old) != 1:
        raise ValueError('Audio work buffer implementation changed upstream')
    # This mixer allocates all renderer state on the host and never uses transfer memory.
    # Reserve one aligned page for the SDK transfer-memory handle, not a fictitious 16 MB DSP heap.
    audio.write_text(text.replace(old, 'case 1: OUT(uint64_t, 0) = 0x1000; resp_size(resp, 8); LOG("[audren] host mixer transfer buffer: 4096 bytes\\n"); break;'), encoding='utf-8')
    text = audio.read_text(encoding='utf-8')
    old = '''    oh[10] = 0x10;  // render info: elapsed frame count
    if (o + 0x10 <= out->size) *(uint64_t *)(op + o) = elapsed;
    o += 0x10;'''
    if text.count(old) != 1:
        raise ValueError('Audio elapsed frame layout changed upstream')
    text = text.replace(old, '''    // Elapsed-frame output was added in REV5; MK8 requests REV4.
    oh[10] = (r->revision >> 24) >= '5' ? 0x10 : 0;
    if (oh[10] && o + oh[10] <= out->size) memcpy(op + o, &elapsed, sizeof elapsed);
    o += oh[10];''')
    old = '    oh[15] = o;'
    if text.count(old) != 1:
        raise ValueError('Audio update layout changed upstream')
    audio.write_text(text.replace(old, old+'\n    if (r->elapsed_frames < 2) LOG("[audren:layout] revision=%08x out=%llu written=%u pools=%u voices=%u effects=%u sinks=%u perf=%u behavior=%u render=%u\\n", r->revision, out->size, o, oh[2], oh[3], oh[5], oh[7], oh[8], oh[1], oh[10]);'), encoding='utf-8')
    text = audio.read_text(encoding='utf-8')
    old = '    LOG("[audren] mix %d used %u vol %.3f bufs %u dest %d splitter %d:",'
    if text.count(old) != 1:
        raise ValueError('Audio mix logging changed upstream')
    audio.write_text(text.replace(old, '    if (r->elapsed_frames >= 2 && !({ static int mk8_on = -1; if (mk8_on < 0) mk8_on = getenv("LARECOMP_AUDIO_LOG") != NULL; mk8_on; })) return;\n'+old), encoding='utf-8')
    text = audio.read_text(encoding='utf-8')
    old = '        if (g_nswap) swap_voice_new(v);\n        v->prev_volume = v->volume;\n'
    if text.count(old) != 1:
        raise ValueError('Audio new-voice gain boundary changed upstream')
    # New voices start with zero previous volume; use the existing block ramp for their first samples.
    audio.write_text(text.replace(old, '        if (g_nswap) swap_voice_new(v);\n        v->prev_volume = 0.f;\n'), encoding='utf-8')
    dispatch = runtime/'dispatch.c'
    text = dispatch.read_text(encoding='utf-8')
    old = '    Cpu *c = kernel_current_cpu();'
    if text.count(old) != 1:
        raise ValueError('Fatal diagnostics changed upstream')
    dispatch.write_text(text.replace(old, old+'\n    extern void mk8_heap_diagnostic(Cpu *c);\n    mk8_heap_diagnostic(c);'), encoding='utf-8')
    fonts = runtime/'hle/pl.c'
    text = fonts.read_text(encoding='utf-8')
    symbol = '_ZN2nn2pl13GetSharedFontEPiPNS0_14SharedFontDataEiNS_8settings12LanguageCodeE'
    if symbol in text:
        raise ValueError('Shared font HLE now exists upstream; review MK8 adapter')
    # Segoe UI preserves dialog text proportions; Yu Gothic TTC failed the boot test.
    old = '"C:/Windows/Fonts/YuGothR.ttc",'
    if text.count(old) != 1:
        raise ValueError('Font fallback list changed upstream')
    text = text.replace(old, '"C:/Windows/Fonts/segoeui.ttf", "C:/Windows/Fonts/arial.ttf", '+old)
    old = r'    if (!fonts[0].addr) FATAL("no usable system font substitute\n");'
    dejavu_paths = re.findall(r'"/usr/share/fonts/[^"\n]+/DejaVuSans\.ttf"', text)
    if text.count(old) != 1 or len(dejavu_paths) != 3:
        raise ValueError('Linux font fallback changed upstream')
    text = text.replace(old, r'''#ifdef __linux__
    if (!fonts[0].addr) {
        static char found[1024];
        if (mk8_fontconfig_truetype(found, sizeof found)) load_one(found, &fonts[0]);
    }
    if (!fonts[0].addr) FATAL(
        "no usable system font substitute. Install DejaVu Sans in the environment that runs the game "
        "(fonts-dejavu-core on Ubuntu/Debian, ttf-dejavu on Arch, dejavu-sans-fonts on Fedora). "
        "Checked DejaVu paths %s, %s and %s.\n",
        ''' + ',\n        '.join(dejavu_paths) + ');\n#else\n' + old + '\n#endif')
    boundary = '    FILE *f = fopen(path, "rb");'
    if text.count(boundary) != 1:
        raise ValueError('Shared font file boundary changed upstream')
    text = text.replace(boundary, (ROOT/'runtime/mk8/services/font_path.inc').read_text(encoding='utf-8')+'\n'+boundary)
    # Issue #155: without DejaVu Sans at the fixed paths, Linux asks fontconfig for a TrueType font; the fatal
    # message then says what to install instead of only that nothing was found.
    loader = 'static void load_fonts(void) {'
    if text.count(loader) != 1:
        raise ValueError('System font fallback changed upstream')
    text = text.replace(loader, (ROOT/'runtime/mk8/services/font_fallback.inc').read_text(encoding='utf-8')+'\n'+loader)
    fonts.write_text(text+'\n'+(ROOT/'runtime/mk8/services/shared_font.inc').read_text(encoding='utf-8'), encoding='utf-8')
    touch = runtime/'hle/touch.c'
    text = touch.read_text(encoding='utf-8')
    symbol = '_ZN2nn3hid20GetTouchScreenStatesILm16EEEiPNS0_16TouchScreenStateIXT_EEEi'
    if symbol in text:
        raise ValueError('Plural touch HLE now exists upstream; review MK8 adapter')
    touch.write_text(text+'\n'+(ROOT/'runtime/mk8/services/touch_states.inc').read_text(encoding='utf-8'), encoding='utf-8')
    input_source = runtime/'hle/input.c'
    text = input_source.read_text(encoding='utf-8')
    old = 'static void host_test_frame(uint64_t frame) {'
    if text.count(old) != 1:
        raise ValueError('Diagnostic frame hook changed upstream')
    text = text.replace(old, (ROOT/'runtime/mk8/graphics/frame_capture.inc').read_text(encoding='utf-8')+'\n'+old+'\n    mk8_capture_frame(frame);')
    fill = 'static void fill_state(Cpu *c, uint8_t *s, uint32_t id, bool single) {'
    if text.count(fill) != 1:
        raise ValueError('Camera input routing boundary changed upstream')
    # The SDL thread owns controller handles. Publish each sideways assignment with its axes.
    refresh = 'static void recompute_pad(void) {'
    other = '    SDL_Gamepad *g = extra_pad[i];'
    if text.count(refresh) != 1 or text.count(other) != 1:
        raise ValueError('Camera controller assignment boundary changed upstream')
    text = text.replace(refresh, '''static _Atomic bool camera_sideways[1 + EXTRA_PADS];
static bool camera_is_half(SDL_Gamepad *device, SDL_Gamepad *partner) {
    if (!device || partner) return false;
    SDL_GamepadType type = SDL_GetGamepadType(device);
    Uint16 product = SDL_GetGamepadProduct(device);
    return type == SDL_GAMEPAD_TYPE_NINTENDO_SWITCH_JOYCON_LEFT ||
           type == SDL_GAMEPAD_TYPE_NINTENDO_SWITCH_JOYCON_RIGHT ||
           (SDL_GetGamepadVendor(device) == 0x057e && (product == 0x2006 || product == 0x2007));
}
bool mk8_camera_sideways(unsigned seat) {
    return seat < SDL_arraysize(camera_sideways) && atomic_load(&camera_sideways[seat]);
}
''' + refresh + '\n    camera_sideways[0] = camera_is_half(pad, mk8_partner[0]);')
    text = text.replace(other, other + '\n    camera_sideways[i+1] = camera_is_half(g, mk8_partner[i+1]);')
    text = text.replace(fill, '''extern void mk8_driver_eye_input(unsigned, int32_t *, int32_t *, bool);
extern bool mk8_camera_menu_move(unsigned, int, bool);
static void camera_input(unsigned seat, uint64_t *buttons, int32_t *rx, int32_t *ry, bool captured) {
    const uint64_t click = (1ull << BTN_LSTICK) | (1ull << BTN_RSTICK);
    bool sideways = mk8_camera_sideways(seat);
    int direction = abs(*rx) > 16000 && abs(*rx) > abs(*ry) ? (*rx > 0 ? 1 : -1) : 0;
    if (sideways) direction = (*buttons & click) != 0;
    if (mk8_camera_menu_move(seat, direction, captured)) {
        if (sideways) *buttons &= ~click;
        else *rx = 0;
    }
    mk8_driver_eye_input(seat, rx, ry, captured);
}
''' + fill)
    for indent in ('        ', '    '):
        boundary = '\n' + indent + 'if (lx < -16000) b |= 1ull << 16;'
        if text.count(boundary) != 1:
            raise ValueError('Camera input axes boundary changed upstream')
        text = text.replace(boundary, '\n' + indent +
            'camera_input(id, &b, &rx, &ry, menu || mk8_settings_page_active());' + boundary)
    event = 'void input_handle_event(const SDL_Event *e) {'
    if text.count(event) != 1:
        raise ValueError('First-person toggle event boundary changed upstream')
    text = text.replace(event, event + '''
    if (e->type == SDL_EVENT_KEY_DOWN && !e->key.repeat && e->key.scancode == SDL_SCANCODE_F8) {
        extern const char *mk8_switch_first_person(void);
        const char *mode = mk8_switch_first_person();
        if (mode) {
            extern void menu_notice(const char *, double);
            LOG("[camera] %s\\n", mode);
            menu_notice(mode, 2.5);
            return;
        }
    }''')
    input_source.write_text(text, encoding='utf-8')
    mii = runtime/'services/mii.c'
    text = mii.read_text(encoding='utf-8')
    old = 'static bool one_mii(void) { return net_backend() == NET_BACKEND_OCW; }'
    if text.count(old) != 1:
        raise ValueError('Mii database policy changed upstream')
    text = text.replace(old, (ROOT/'runtime/mk8/mii/local_mii.inc').read_text(encoding='utf-8')+'\nstatic bool one_mii(void) { return mk8_profile_charinfo(NULL) || net_backend() == NET_BACKEND_OCW; }')
    old = '            mii_default_charinfo(p, getenv("RECOMP_USER_NAME"));'
    if text.count(old) != 1:
        raise ValueError('Mii database Get implementation changed upstream')
    text = text.replace(old, '            if (!mk8_profile_charinfo(p)) mii_default_charinfo(p, getenv("RECOMP_USER_NAME"));\n            else LOG("[mk8:mii] persistent local profile returned by Get%u\\n", req->cmd);')
    old = 'static void database(Service *s, IpcReq *req, IpcResp *resp) {'
    if text.count(old) != 1:
        raise ValueError('Mii database diagnostic boundary changed upstream')
    text = text.replace(old, old+'\n    if (getenv("MK8_TRACE_MII")) LOG("[mk8:mii] cmd=%u local-profile=%d\\n", req->cmd, mk8_profile_charinfo(NULL));')
    old = 'OUT(uint32_t, 0) = one_mii();'
    if text.count(old) != 1:
        raise ValueError('Mii count boundary changed upstream')
    text = text.replace(old, 'OUT(uint32_t, 0) = mk8_mii_count(IN(uint32_t, 0), one_mii());')
    start = text.index('        int32_t n = 0;', text.index('    case 3: case 4:'))
    end = text.index('        OUT(int32_t, 0) = n;', start)
    text = text[:start]+'''        int32_t n = b ? mk8_mii_get((uint8_t *)(uintptr_t)b->addr, b->size, want, IN(uint32_t, 0), one_mii()) : 0;
        if (getenv("MK8_TRACE_MII")) LOG("[mk8:mii] Get%u sources=%u count=%d\\n", req->cmd, IN(uint32_t, 0), n);
'''+text[end:]
    old = '    case 0: case 1: case 20:'
    if text.count(old) != 1:
        raise ValueError('Mii IsUpdated boundary changed upstream')
    text = text.replace(old, '    case 0: OUT(uint8_t, 0) = mk8_mii_updated; mk8_mii_updated = false; resp_size(resp, 1); break;\n    case 1: case 20:')
    old = '    case 22: break;'
    if text.count(old) != 1:
        raise ValueError('Mii refresh/index boundary changed upstream')
    text = text.replace(old, '''    case 5: case 21: { // UpdateLatest / GetIndex for the local database entry.
        if (!req->data || req->data_size < (req->cmd == 5 ? 0x5c : 0x58)) {
            resp->result = 0x27e; break; // InvalidArgument
        }
        if (!mk8_charinfo_valid(req->data)) {
            resp->result = 0xc87e; break; // InvalidCharInfo
        }
        uint8_t current[0x58];
        bool found = mk8_mii_get(current, sizeof current, sizeof current, 1, one_mii()) == 1
            && !memcmp(current, req->data, 16);
        if (req->cmd == 21) {
            OUT(int32_t, 0) = found ? 0 : -1;
            resp_size(resp, 4);
            if (!found) resp->result = 0x87e; // NotFound
        } else if (!(IN(uint32_t, 0x58) & 1) || !found || current[0x2b] != req->data[0x2b]) {
            resp->result = 0x87e;
        } else {
            memcpy(resp->data, current, sizeof current);
            resp_size(resp, sizeof current);
            if (!memcmp(current, req->data, sizeof current)) resp->result = 0x67e; // NotUpdated
        }
        break;
    }
'''+old)
    mii.write_text(text+'\n'+(ROOT/'runtime/mk8/mii/mii_editor.inc').read_text(encoding='utf-8'), encoding='utf-8')
    from mii_applet import adapt as adapt_mii_applet
    fs = runtime/'services/fs.c'
    text = fs.read_text(encoding='utf-8')
    old = '    char dir[64], why[256];\n    snprintf(dir, sizeof dir, "sysdata/%016llx", (unsigned long long)data_id);'
    if text.count(old) != 1:
        raise ValueError('System archive path boundary changed')
    text = text.replace(old, '''    char dir[4096], why[256];
    const char *mii = data_id == 0x0100000000000802ull ? getenv("MK8_MII_RESOURCE_DIR") : NULL;
    int length = mii && *mii ? snprintf(dir, sizeof dir, "%s", mii)
        : snprintf(dir, sizeof dir, "sysdata/%016llx", (unsigned long long)data_id);
    if (length < 0 || (size_t)length >= sizeof dir) return NULL;''')
    fs.write_text(text, encoding='utf-8')
    am = runtime/'services/am.c'
    am.write_text(adapt_mii_applet(am.read_text(encoding='utf-8')), encoding='utf-8')
    from desired_language import prepare as prepare_desired_language
    prepare_desired_language(runtime)
    from manual_applet import prepare as prepare_manual_applet
    prepare_manual_applet(runtime)
    movie = runtime/'hle/movie.c'
    text = movie.read_text(encoding='utf-8')
    constructor = 'HLE_FUNC("_ZN5movie9ExtractorC1ENS_13ContainerTypeE", movie_extractor_ctor) {'
    slots = 'HostFn f[16] = {ex_dtor_l, ex_dtor_l, movie_log_slot, movie_log_slot, ex_get_track_count_l,'
    if text.count(constructor) != 1 or text.count(slots) != 1:
        raise ValueError('Movie extractor ABI changed upstream')
    text = text.replace(constructor, (ROOT/'runtime/mk8/services/movie_file_source.inc').read_text(encoding='utf-8')+'\n'+constructor)
    text = text.replace(slots, slots.replace('movie_log_slot, movie_log_slot', 'mk8_ex_set_file_source, movie_log_slot'))
    for old, trace in [
        ('    *(int32_t *)(uintptr_t)c->x[1] = e->fmt ? e->ntracks : 0;', '    if (getenv("MK8_TRACE_MOVIE")) LOG("[mk8:movie] tracks=%d\\n", e->fmt ? e->ntracks : 0);'),
        ('    AVCodecParameters *p = s->codecpar;', '    if (getenv("MK8_TRACE_MOVIE")) LOG("[mk8:movie] config track=%d type=%d codec=%d\\n", i, s->codecpar->codec_type, s->codecpar->codec_id);'),
        ('    const char *k = (const char *)(uintptr_t)c->x[1];', '    if (getenv("MK8_TRACE_MOVIE")) LOG("[mk8:movie] metadata key=%s\\n", k);'),
    ]:
        if old not in text:
            raise ValueError('Movie diagnostics boundary changed upstream')
        text = text.replace(old, old+'\n'+trace)
    for name in ('dec_stop', 'dec_signal'):
        pattern = rf'static void {name}\([^\n]+\) \{{\n.*?\n\}}'
        replacement = (ROOT/'runtime/mk8/services/movie_events.inc').read_text(encoding='utf-8') if name == 'dec_signal' else ''
        text, count = re.subn(pattern, lambda match: replacement, text, flags=re.S)
        if count != 1:
            raise ValueError(f'Movie event boundary changed: {name}')
    old = '    dec_signal(c, d, 0);  // input may be accepted again\n'
    if text.count(old) != 1:
        raise ValueError('Movie release boundary changed')
    text = text.replace(old, '')
    boundary = 'static void dec_release_output(Cpu *c) {'
    start = text.index(boundary)
    pos = text.index('    pthread_mutex_unlock(&d->lock);', start) + len('    pthread_mutex_unlock(&d->lock);')
    text = text[:pos]+'\n    dec_signal(c, d, 0);  // signal only after the input backpressure is relieved'+text[pos:]
    movie.write_text(text+'\n'+(ROOT/'runtime/mk8/services/movie_compat.inc').read_text(encoding='utf-8'), encoding='utf-8')
    translator = runtime/'nvn/maxwell/translate.c'
    text = translator.read_text(encoding='utf-8')
    boundary = 'static void emit_tld4(Ctx *c, uint64_t w) {'
    opcode = '    } else if (OPM(0xc800000000000000ull, 0xfc00000000000000ull)) {  // TLD4'
    if text.count(boundary) != 1 or text.count(opcode) != 1 or 'emit_tld4s' in text:
        raise ValueError('TLD4S translator boundary changed')
    text = text.replace(boundary, (ROOT/'runtime/mk8/graphics/maxwell_gather.inc').read_text(encoding='utf-8')+'\n'+boundary)
    text = text.replace(opcode, '    } else if (OPM(0xdf00000000000000ull, 0xffc0000000000000ull)) {  // TLD4S F32\n        mk8_emit_tld4s(c, w);\n'+opcode)
    # (Point lists without a shader-written size: toolchain/point_size.py writes the guest's fixed
    # size through a specialization constant, which covers the Linux point-size fix as well.)
    translator.write_text(text, encoding='utf-8')
    from maxwell_mip_query import prepare as prepare_maxwell_mip_query
    prepare_maxwell_mip_query(runtime)
    from interpolation import prepare as prepare_interpolation
    prepare_interpolation(runtime)
    from texture_size_hoist import prepare as prepare_texture_size_hoist
    prepare_texture_size_hoist(runtime)
    from vulkan_driver_log import prepare as prepare_vulkan_driver_log
    prepare_vulkan_driver_log(runtime)
    from castle_bloom import prepare as prepare_castle_bloom
    prepare_castle_bloom(runtime)
    from texture_lifetime import prepare as prepare_texture_lifetime
    prepare_texture_lifetime(runtime)
    from gpu_sync import prepare as prepare_gpu_sync
    prepare_gpu_sync(runtime)
    from skip_empty import prepare as prepare_skip_empty
    prepare_skip_empty(runtime)
    from lan import prepare as prepare_lan
    prepare_lan(runtime)
    from udp_icmp_reset import prepare as prepare_udp_icmp_reset
    prepare_udp_icmp_reset(runtime)
    from compute_flush import prepare as prepare_compute_flush
    prepare_compute_flush(runtime)
    from pending_box import prepare as prepare_pending_box

    prepare_pending_box(runtime)
    from predraw_profile import prepare as prepare_predraw_profile

    prepare_predraw_profile(runtime)
    from hot_paths import prepare as prepare_hot_paths
    prepare_hot_paths(runtime)
    from occlusion import prepare as prepare_occlusion
    prepare_occlusion(runtime)
    from shader_ahead import prepare as prepare_shader_ahead
    prepare_shader_ahead(runtime)
    from ahead_cached import prepare as prepare_ahead_cached

    prepare_ahead_cached(runtime)
    from texture_init import prepare as prepare_texture_init
    prepare_texture_init(runtime)
    from texture_pool import prepare as prepare_texture_pool
    prepare_texture_pool(runtime)
    from tex_dynamic import prepare as prepare_tex_dynamic
    prepare_tex_dynamic(runtime)
    from shadow_fallback import prepare as prepare_shadow_fallback
    prepare_shadow_fallback(runtime)
    from bc_render import prepare as prepare_bc_render
    prepare_bc_render(runtime)
    # The Vulkan translator already emits a tint uniform for floating-point RGB outputs.
    executor = runtime/'nvn/vulkan/exec.c'
    text = executor.read_text(encoding='utf-8')
    tint = '            bi[n] = ubo_span(copy_dedupe(DEDUPE_TINT, tint ? tint : zero, 32, 256), 32);'
    if text.count(tint) != 1:
        raise ValueError('Vulkan fragment tint upload boundary changed')
    mask = ROOT/'runtime/mk8/graphics/bloom_mask.h'
    executor.write_text(mask.read_text(encoding='utf-8') + '\n' + text.replace(tint,
        '            if (stage == 1) tint = mk8_bloom_tint(mk8_bloom_enabled(), g_cur_fs_hash, tint);\n' + tint), encoding='utf-8')
    from split_screen import prepare as prepare_split_screen
    prepare_split_screen(runtime)
    from online_notice import prepare as prepare_online_notice
    prepare_online_notice(runtime)
    from nextendo import prepare as prepare_nextendo
    prepare_nextendo(runtime)
    from infinity import prepare as prepare_infinity
    prepare_infinity(runtime)
    from movie_output import prepare as prepare_movie_output
    prepare_movie_output(runtime)
    from sampler_inline import prepare as prepare_sampler_inline
    prepare_sampler_inline(runtime)
    from submit_ring import prepare as prepare_submit_ring
    prepare_submit_ring(runtime)
    from shader_budget import prepare as prepare_shader_budget
    prepare_shader_budget(runtime)
    from shader_storage import prepare as prepare_shader_storage
    prepare_shader_storage(runtime)
    from fsr import prepare as prepare_fsr
    prepare_fsr(runtime)
    from async_submit import prepare as prepare_async_submit
    prepare_async_submit(runtime)
    from texture_release_thread import prepare as prepare_texture_release_thread
    prepare_texture_release_thread(runtime)
    from pool_release import prepare as prepare_pool_release
    prepare_pool_release(runtime)
    from descriptor_lifetime import prepare as prepare_descriptor_lifetime
    prepare_descriptor_lifetime(runtime)
    from pipeline_cache_save import prepare as prepare_pipeline_cache_save
    prepare_pipeline_cache_save(runtime)
    from point_size import prepare as prepare_point_size
    prepare_point_size(runtime)
    from pipeline_warm import prepare as prepare_pipeline_warm
    prepare_pipeline_warm(runtime)
    from descriptor_cache import prepare as prepare_descriptor_cache

    prepare_descriptor_cache(runtime)
    from descriptor_scan import prepare as prepare_descriptor_scan

    prepare_descriptor_scan(runtime)
    from prog_memo import prepare as prepare_prog_memo

    prepare_prog_memo(runtime)
    from shadow_skip import prepare as prepare_shadow_skip

    prepare_shadow_skip(runtime)
    from ipc_core_release import prepare as prepare_ipc_core_release
    prepare_ipc_core_release(runtime)
    from save_file_close import prepare as prepare_save_file_close
    prepare_save_file_close(runtime)
    from save_data import prepare as prepare_save_data
    prepare_save_data(runtime)
    from vram_trace import prepare as prepare_vram_trace
    prepare_vram_trace(runtime)
    from auto_lan import prepare as prepare_auto_lan
    prepare_auto_lan(runtime)
    from dlc import prepare as prepare_dlc
    prepare_dlc(runtime)
    from shared_vram import prepare as prepare_shared_vram
    prepare_shared_vram(runtime)
    from device_bda import prepare as prepare_device_bda  # (RADV global buffer list)
    prepare_device_bda(runtime)
    from present_mode import prepare as prepare_present_mode
    prepare_present_mode(runtime)
    from translation_cache import prepare as prepare_translation_cache
    prepare_translation_cache(runtime)
    from vertex_cache_age import prepare as prepare_vertex_cache_age
    prepare_vertex_cache_age(runtime)
    from texture_retire import prepare as prepare_texture_retire
    prepare_texture_retire(runtime)
    from list_graveyard import prepare as prepare_list_graveyard
    prepare_list_graveyard(runtime)
    from compact_commands import prepare as prepare_compact_commands
    prepare_compact_commands(runtime)
    from output_aspect import prepare as prepare_output_aspect
    prepare_output_aspect(runtime)
    from depth_bias import prepare as prepare_depth_bias
    prepare_depth_bias(runtime)
    from snapshot_memory import prepare as prepare_snapshot_memory
    prepare_snapshot_memory(runtime)
    from depth_clamp import prepare as prepare_depth_clamp
    prepare_depth_clamp(runtime)
    from pipeline_key_cache import prepare as prepare_pipeline_key_cache
    prepare_pipeline_key_cache(runtime)
    from pipe_memo import prepare as prepare_pipe_memo  # (after pipeline_key_cache: its LOOKUP anchor is the post-cache text)

    prepare_pipe_memo(runtime)
    # Local Vulkan-path experiments run after the upstream runtime patches above.
    # toolchain/view_batch.py (parallel attachment views, Linux branch) is not applied: it predates the
    # view-table and attachment changes of toolchain/shadow_fallback.py (#105) and bc_render.py (#104),
    # and its worker threads would also create the R32 shadow copies. It needs a port onto those first.
    from gmem_cap import prepare as prepare_gmem_cap
    prepare_gmem_cap(runtime)
    from gmem_map import prepare as prepare_gmem_map
    prepare_gmem_map(runtime)
    from vcache_above import prepare as prepare_vcache_above
    prepare_vcache_above(runtime)
    from vcache_staged import prepare as prepare_vcache_staged  # (after vcache_above: its guest_direct and vc_flush)
    prepare_vcache_staged(runtime)
    from gpuprof_idle import prepare as prepare_gpuprof_idle
    prepare_gpuprof_idle(runtime)
    from snapshot_precise import prepare as prepare_snapshot_precise  # (after texture_lifetime: its mk8_snap_sources)
    prepare_snapshot_precise(runtime)
    from submit_profile import prepare as prepare_submit_profile
    prepare_submit_profile(runtime)
    from acquire_bound import prepare as prepare_acquire_bound
    prepare_acquire_bound(runtime)
    from prefetch_nowait import prepare as prepare_prefetch_nowait
    prepare_prefetch_nowait(runtime)
    from controller_applet import prepare as prepare_controller_applet
    prepare_controller_applet(runtime)
    from controller_discovery import prepare as prepare_controller_discovery
    prepare_controller_discovery(runtime)
    from controller_rumble import prepare as prepare_controller_rumble
    prepare_controller_rumble(runtime)
    from controller_sensors import prepare as prepare_controller_sensors
    prepare_controller_sensors(runtime)
    from controller_motion import prepare as prepare_controller_motion
    prepare_controller_motion(runtime)
    from input_capture import prepare as prepare_input_capture

    prepare_input_capture(runtime)
    from texture_readback import prepare as prepare_texture_readback
    prepare_texture_readback(runtime)
    from entry_trace import prepare as prepare_entry_trace  # (read-only tracing for reverse engineering)
    prepare_entry_trace(runtime)
    # Runs last: it wraps the acquire/present calls that the WSI profiling patches above instrument.
    from fsr_fg import prepare as prepare_fsr_fg
    prepare_fsr_fg(runtime)
    from present_barrier import prepare as prepare_present_barrier

    prepare_present_barrier(runtime)
    from rgba_upload import prepare as prepare_rgba_upload

    prepare_rgba_upload(runtime)
    # DLSS SR/FG: enable the NGX instance/device extensions before vkCreateDevice. Inert
    # when MK8_DLSS and MK8_DLSS_FG are unset/0; runs before the DLSS-G low-latency step so
    # the FSR FG/MLFI extension list is already in place and is not reordered.
    from dlss import prepare as prepare_dlss
    prepare_dlss(runtime)
    # DLSS-G: low-latency device/swapchain gating and the final-image accessor. Gated on
    # MK8_DLSS_FG; it does not touch the FSR paths when the variable is unset.
    from dlss_fg import prepare as prepare_dlss_fg
    prepare_dlss_fg(runtime)
    # Mesa 27 initialises RADV's PS-epilog cache only for extended-dynamic-state-3 features;
    # enable one (no pipeline change here) so dynamic depth-test draws do not null-deref.
    from radv_epilog import prepare as prepare_radv_epilog
    prepare_radv_epilog(runtime)
    device = runtime/'nvn/vulkan/device.c'
    text = device.read_text(encoding='utf-8')
    boundary = '    VK_CHECK(vmaCreateAllocator(&ai, &g_vk.vma));'
    if text.count(boundary) != 1:
        raise ValueError('VMA allocator initialization boundary changed')
    # Smaller reservation steps for track transitions, without evicting GPU-owned contents.
    device.write_text(text.replace(boundary, '    ai.preferredLargeHeapBlockSize = 128ull << 20;\n' + boundary), encoding='utf-8')
    menu = runtime/'ui/menu.mm'
    text = menu.read_text(encoding='utf-8')
    boundary = '        tabs_body(scale, true, NULL);'
    if text.count(boundary) != 1:
        raise ValueError('Runtime room menu boundary changed')
    text = text.replace(boundary, '        mk8_draw_launcher_actions(mk8_menu_language());\n' + boundary)
    hub = runtime/'ui/mk8_hub.h'
    shutil.copyfile(ROOT/'runtime/mk8/ui/hub.h', hub)
    shutil.copyfile(ROOT/'runtime/mk8/ui/menu_language.h', hub.with_name('menu_language.h'))
    shutil.copyfile(ROOT/'runtime/mk8/ui/menu_play.h', hub.with_name('menu_play.h'))
    shutil.copyfile(ROOT/'runtime/mk8/ui/menu_nextendo.h', hub.with_name('menu_nextendo.h'))
    shutil.copyfile(ROOT/'runtime/mk8/ui/menu_amiibo.h', hub.with_name('menu_amiibo.h'))
    shutil.copyfile(ROOT/'runtime/mk8/ui/menu_launcher_actions.h', hub.with_name('menu_launcher_actions.h'))
    boundary = 'static bool g_drew;  // the last menu_render drew (menu_redraw draws it again)'
    if text.count(boundary) != 1:
        raise ValueError('MK8 hub declaration boundary changed')
    text = text.replace(boundary, '#include "mk8_hub.h"\n#include "menu_amiibo.h"\n' + boundary)
    cap = 'static bool capturing() { return g_open.load() || g_kbd.load() == 1; }'
    if text.count(cap) != 1:
        raise ValueError('MK8 menu capture boundary changed')
    text = text.replace(cap, 'static bool mk8_amiibo_popup_active(void);\nstatic void mk8_amiibo_open_popup(void);\nextern "C" bool mk8_nfp_is_searching(void);\nstatic bool capturing() { return g_open.load() || g_kbd.load() == 1 || mk8_amiibo_popup_active(); }')
    esc_toggle = '                                !g_open.load()))) {  // (AC_BACK: Android\'s Back)'
    if text.count(esc_toggle) != 1:
        raise ValueError('MK8 menu Esc toggle boundary changed')
    text = text.replace(esc_toggle, '                                !g_open.load() && !mk8_amiibo_popup_active()))) {')
    f2_hook = '    case SDL_EVENT_KEY_DOWN:\n'
    if text.count(f2_hook) != 1:
        raise ValueError('MK8 menu key hook boundary changed')
    text = text.replace(f2_hook, f2_hook + '        if (!e->key.repeat && e->key.scancode == SDL_SCANCODE_F2 && mk8_nfp_is_searching() && !g_open.load()) { mk8_amiibo_open_popup(); input_reset(); return true; }\n')
    idle_guard = '&& !touchpad_visible() && !notice_active()) {'
    if text.count(idle_guard) != 1:
        raise ValueError('MK8 amiibo idle render boundary changed')
    text = text.replace(idle_guard, '&& !touchpad_visible() && !notice_active()\n'
                        '        && !mk8_amiibo_popup_active() && !mk8_nfp_is_searching()) {')
    kbd_draw = '    if (kbd) keyboard_draw(io, scale);'
    if text.count(kbd_draw) != 1:
        raise ValueError('MK8 amiibo popup draw boundary changed')
    text = text.replace(kbd_draw, kbd_draw + '\n    if (!open && !kbd) mk8_amiibo_popup_draw(io, scale);')
    boundary = '    const uint8_t *ov_img = game_overlay_image(&ov_w, &ov_h, &ov_full, &ov_seq);'
    if text.count(boundary) != 1:
        raise ValueError('Nextendo startup notice boundary changed')
    text = text.replace(boundary, '    mk8_nextendo_start_notice();\n' + boundary)
    boundary = '    if (open) {\n        // dim the game behind the menu'
    if text.count(boundary) != 1:
        raise ValueError('MK8 hub render boundary changed')
    text = text.replace(boundary, '    if (open && mk8_hub_enabled()) mk8_hub_draw(scale);\n'
                        '    if (open && !mk8_hub_enabled()) {\n        // dim the game behind the menu')
    menu.write_text(text, encoding='utf-8')
    kernel = runtime/'kernel.c'
    text = kernel.read_text(encoding='utf-8')
    stack = '    pthread_attr_setstacksize(&attr, 256ull << 20);  // guest recursion runs on the host stack'
    if text.count(stack) != 1:
        raise ValueError('Guest host-stack boundary changed')
    # Winpthreads passes an explicit size as a commit request. The PE default reserves
    # 256 MiB and commits on demand instead, retaining room for recompiled recursion.
    if WINDOWS:
        text = text.replace(stack, '    // Use the executable default stack reserve; do not commit 256 MiB per thread.')
    map_copy = '    case 0x04:  // MapMemory(dst, src, size): src is inaccessible while mapped, so copying is equivalent\n'
    if text.count(map_copy) != 1:
        raise ValueError('MapMemory boundary changed')
    text = text.replace(map_copy, map_copy + '''        if (!x[2] || x[0] < GUEST_LO || x[0] >= GUEST_HI || x[2] > GUEST_HI - x[0] ||
            x[1] < GUEST_LO || x[1] >= GUEST_HI || x[2] > GUEST_HI - x[1] ||
            (x[0] < x[1] + x[2] && x[1] < x[0] + x[2])) {
            x[0] = R_INVALID_ADDRESS;
            break;
        }
        // Back the destination before memcpy crosses into an uncommitted Windows page.
        plat_commit(x[0], x[2]);
''')
    boundary = '            uint64_t waited = (plat_now_ns() - t0) / 1000000;'
    if text.count(boundary) != 1:
        raise ValueError('Kernel stall diagnostic boundary changed')
    text = text.replace(boundary, boundary+'''\n            if (waited >= 2000 && waited < 2300 && getenv("MK8_TRACE_STALL")) {
                extern void kernel_dump_threads(void);
                kernel_dump_threads();
            }''')
    kernel.write_text(text, encoding='utf-8')
    from core_preempt import prepare as prepare_core_preempt
    prepare_core_preempt(runtime)
    # Last of the renderer patches: their option reads included (toolchain/env_cache.py, #133).
    from env_cache import prepare as prepare_env_cache
    prepare_env_cache(runtime)
    if not WINDOWS:
        platform = runtime/'platform/linux.c'
        text = platform.read_text(encoding='utf-8')
        boundary = '    if (isatty(STDERR_FILENO)) return;'
        if text.count(boundary) != 1:
            raise ValueError('Linux logging boundary changed')
        platform.write_text(text.replace(boundary, boundary + '''
    // A launcher or a diagnostic capture already supplies its own log destination.
    struct stat log;
    if (fstat(STDERR_FILENO, &log) == 0 &&
        (S_ISREG(log.st_mode) || S_ISFIFO(log.st_mode) || S_ISSOCK(log.st_mode))) return;'''),
                            encoding='utf-8')
    if not WINDOWS:
        platform = runtime/'platform/linux.c'
        text = platform.read_text(encoding='utf-8')
        guest = '    if (p != (void *)(uintptr_t)lo) { munmap(p, hi - lo); return false; }  // (kernels before 4.17: just a hint)\n'
        if text.count(guest) != 1:
            raise ValueError('Guest memory reservation boundary changed')
        # The guest window is the hot address space: 4 KiB pages there pay a TLB miss on every draw.
        platform.write_text(text.replace(guest, guest + '    madvise(p, hi - lo, MADV_HUGEPAGE);\n'), encoding='utf-8')
    main = runtime/'main.c'
    text = main.read_text(encoding='utf-8')
    boundary = 'int main(int argc, char **argv) {'
    if text.count(boundary) != 1:
        raise ValueError('Runtime entry boundary changed')
    main.write_text(text.replace(boundary, boundary + '''
    if (argc == 3 && !strcmp(argv[1], "--check-game-library")) {
        char why[256];
        if (setenv("LARECOMP_GAME_LIB", argv[2], 1) != 0) return 1;
        if (!gamelib_load(NULL, why, sizeof why)) {
            fprintf(stderr, "Game library: %s\\n", why);
            return 1;
        }
        dispatch_init();
        return 0;
    }'''), encoding='utf-8')
    windows = runtime/'platform/windows.c'
    text = windows.read_text(encoding='utf-8')
    boundary = 'static LONG CALLBACK vectored_handler(EXCEPTION_POINTERS *ep) {\n    EXCEPTION_RECORD *er = ep->ExceptionRecord;\n'
    if text.count(boundary) != 1:
        raise ValueError('Windows exception handler boundary changed')
    notification = '''static bool mk8_thread_name_notification(const EXCEPTION_RECORD *er) {
    return er->ExceptionCode == 0x406D1388 && !(er->ExceptionFlags & EXCEPTION_NONCONTINUABLE) &&
           er->NumberParameters >= 2 && (DWORD)er->ExceptionInformation[0] == 0x1000;
}

'''
    resume = '    if (mk8_thread_name_notification(er)) return EXCEPTION_CONTINUE_EXECUTION;\n'
    text = text.replace(boundary, notification + boundary + resume)
    # SDL's legacy thread-name notification can also reach the top-level Windows crash filter.
    terminal = 'static LONG WINAPI unhandled_filter(EXCEPTION_POINTERS *ep) {\n    EXCEPTION_RECORD *er = ep->ExceptionRecord;\n'
    if text.count(terminal) != 1:
        raise ValueError('Windows crash filter boundary changed')
    text = text.replace(terminal, terminal + resume)
    windows.write_text(text, encoding='utf-8')
    from settings_menu import prepare as prepare_settings_menu
    prepare_settings_menu(runtime)
    from joycon_modes import prepare as prepare_joycon_modes
    prepare_joycon_modes(runtime)
    from mixed_gamepads import prepare as prepare_mixed_gamepads
    prepare_mixed_gamepads(runtime)
    from romfs_paths import prepare as prepare_romfs_paths
    prepare_romfs_paths(runtime)
    from course_music import prepare as prepare_course_music
    prepare_course_music(runtime)
    from castle_blur import prepare as prepare_castle_blur
    prepare_castle_blur(runtime)
    from diagnostic_capture import prepare as prepare_diagnostic_capture
    prepare_diagnostic_capture(runtime)
    from descriptor_sets import prepare as prepare_descriptor_sets
    prepare_descriptor_sets(runtime)
    from anisotropy import prepare as prepare_anisotropy  # (#311; after castle_blur.py's vk_sampler)
    prepare_anisotropy(runtime)
    from draw_packets import prepare as prepare_draw_packets
    prepare_draw_packets(runtime)
    from conditional_gpu import prepare as prepare_conditional_gpu
    prepare_conditional_gpu(runtime)
    from chunk_submit import prepare as prepare_chunk_submit  # (eight-player GPU overlap)
    prepare_chunk_submit(runtime)
    from prefetch_thread import prepare as prepare_prefetch_thread  # (eight-player scan alongside execution)
    prepare_prefetch_thread(runtime)
    from parallel_record import prepare as prepare_parallel_record  # (eight-player command recording threads)
    prepare_parallel_record(runtime)
    from occlusion_visible import prepare as prepare_occlusion_visible  # (eight-player pending conditions draw)
    prepare_occlusion_visible(runtime)
    from snapshot_slots import prepare as prepare_snapshot_slots  # (64 feedback snapshot images)
    prepare_snapshot_slots(runtime)
    from translator_memo import prepare as prepare_translator_memo  # (exact caches: pipeline key, shader hash)
    prepare_translator_memo(runtime)
    from leaf_lists import prepare as prepare_leaf_lists  # (submission fence scan skips called leaf lists)
    prepare_leaf_lists(runtime)
    from perf_summary import prepare as prepare_perf_summary
    prepare_perf_summary(runtime)
    from auto_resolution import prepare as prepare_auto_resolution
    prepare_auto_resolution(runtime)
    from dynres_median import prepare as prepare_dynres_median
    prepare_dynres_median(runtime)
    from build_priority import prepare as prepare_build_priority
    prepare_build_priority(runtime)
    from compute_gpu import prepare as prepare_compute_gpu  # (before the parallel-translation chain, which patches its text)
    prepare_compute_gpu(runtime)
    from script_players import prepare as prepare_script_players
    prepare_script_players(runtime)
    from game_wait_profile import prepare as prepare_game_wait_profile  # (MK8_GAME_WAITS=1)
    prepare_game_wait_profile(runtime)
    from cb_scan import prepare as prepare_cb_scan  # (MK8_CB_SCAN=1)
    prepare_cb_scan(runtime)
    from par_exec import prepare as prepare_par_exec  # (MK8_PAR_EXEC=K)
    prepare_par_exec(runtime)
    from oq_chunk_stats import prepare as prepare_oq_chunk_stats  # (MK8_OQ_CHUNK_STATS=1)
    prepare_oq_chunk_stats(runtime)
    from flush_causes import prepare as prepare_flush_causes  # (MK8_FLUSH_CAUSES=1)
    prepare_flush_causes(runtime)
    from par_exec_check import prepare as prepare_par_exec_check  # (MK8_PX_CHECK=1)
    prepare_par_exec_check(runtime)
    from px_hazards import prepare as prepare_px_hazards  # (MK8_PX_HAZARDS=1)
    prepare_px_hazards(runtime)
    from px_premark import prepare as prepare_px_premark  # (MK8_PX_PREMARK=1)
    prepare_px_premark(runtime)
    from px_occlusion import prepare as prepare_px_occlusion  # (occlusion and counters per parallel chunk)
    prepare_px_occlusion(runtime)
    from transient_threads import prepare as prepare_transient_threads  # (per-thread transient chunks)
    prepare_transient_threads(runtime)
    from thread_local_statics import prepare as prepare_thread_local_statics  # (draw-path scratch and caches per thread)
    prepare_thread_local_statics(runtime)
    from par_exec_run import prepare as prepare_par_exec_run  # (MK8_PX_RUN=1)
    prepare_par_exec_run(runtime)
    from px_thread_state import prepare as prepare_px_thread_state  # (per-thread chunk state, shared state guarded)
    prepare_px_thread_state(runtime)
    from texture_threads import prepare as prepare_texture_threads  # (last: guards the final entry points)
    prepare_texture_threads(runtime)
    from px_tex_fast import prepare as prepare_px_tex_fast  # (after texture_threads: lock-free repeat lookups)
    prepare_px_tex_fast(runtime)
    return runtime


def run(args, log, env):
    result = subprocess.run([str(a) for a in args], capture_output=True, env=env)
    log.write_bytes(result.stdout + result.stderr)
    if result.returncode:
        raise ValueError(f'{log.name}:\n' + result.stderr.decode('utf-8', 'replace')[-6000:])


def prepared_headers(runtime):
    # Prepared C/C++ units include both declarations and implementation fragments.
    return {'prepared/'+str(p.relative_to(runtime)): digest(p)
            for pattern in ('*.h', '*.inc') for p in runtime.rglob(pattern)}


def build_host(source, output, workers=None, game_library=None):
    source, output = map(compiler_path, (source, output))
    from storage import require_space
    require_space(output)
    output.mkdir(parents=True, exist_ok=True)
    runtime = prepare_host_sources(source, output)
    if WINDOWS:
        for header in ['SDL3/SDL.h', 'vulkan/vulkan.h', 'shaderc/shaderc.h', 'libavcodec/avcodec.h']:
            if not (DEPS/'include'/header).is_file():
                raise ValueError('Dependências do runtime ausentes: execute scripts/setup-runtime-deps.py')
    env = dict(compiler_env(), PYTHONUTF8='1')
    inc = output/'inc'; inc.mkdir(exist_ok=True)
    # The upstream Makefile replaces non-ASCII bytes in this legacy shader comment text.
    hlsl = (source/'third_party/smaa/SMAA.hlsl').read_bytes().decode('ascii', errors='replace').replace('\ufffd', '?')
    (inc/'smaa_hlsl.inc').write_text('\n'.join(json.dumps(line+'\n', ensure_ascii=True) for line in hlsl.splitlines()), encoding='utf-8')
    # The Vulkan shim maps the game's vulkan-1 imports onto the host loader; only the Windows build
    # links it (the Linux build resolves Vulkan directly and has no DEPS/ucrt64 headers).
    shim = None
    if WINDOWS:
        shim = output/'vk_shim.c'
        run([sys.executable, source/'tools/gen_vk_shim.py', DEPS/'include', source/'runtime/platform/vulkan-1.exports', shim], output/'vk-shim.log', env)
        patch_vk_shim(shim)
        # Export only the shared runtime ABI used by the generated game code.
        exported = ['rt_dispatch', 'rt_svc', 'rt_brk', 'rt_udf', 'rt_ticks', 'fnprof_hit', 'g_fnprof DATA', 'mk8_no_mii_renderer', 'mk8_infinity_friend_mii', 'mk8_setjmp_arm', 'mk8_yaz0_loop', 'mk8_cup_entry', 'mk8_cup_select', 'mk8_cup_select_gp', 'mk8_cup_by_course', 'mk8_cup_by_slot', 'mk8_course_folder', 'mk8_cups_built', 'mk8_cup_page_id', 'mk8_cup_page_turn', 'mk8_cup_owned', 'mk8_cup_label', 'mk8_stream_path', 'mk8_course_pictures', 'mk8_course_picture_places', 'mk8_course_picture', 'mk8_panel_record', 'mk8_panel_picture', 'mk8_course_picture_id']
        exports = output/'exports.def'
        exported.extend(['mk8_split_race_full_speed', 'mk8_frame_skip_cadence'])
        from eight_players import EXPORTS as eight_player_exports
        exported.extend(eight_player_exports)
        exported.extend(['mk8_ultrawide_camera', 'mk8_driver_camera_distance', 'mk8_first_person_pose', 'mk8_driver_eye_hide_shape', 'mk8_driver_eye_hide_draw', 'mk8_ultrawide_hud', 'mk8_settings_top_event',
                         'mk8_settings_navigation', 'mk8_settings_shared_build', 'mk8_settings_fader_build', 'mk8_settings_page_frame',
                         'mk8_guest_lan_start', 'mk8_guest_lan_hide_boot_logo', 'mk8_guest_lan_hold_boot'])
        exports.write_text('LIBRARY mk8drecomp.exe\nEXPORTS\n'+'\n'.join(exported)+'\n', encoding='utf-8')
        export_source = output/'mk8_exports.c'
        directives = ''.join(' -export:'+name.replace(' DATA', ',data') for name in exported)
        export_source.write_text('__asm__(".section .drectve\\n.ascii \\"'+directives+'\\"\\n.text\\n");\n', encoding='utf-8')
    malloc_sites = os.environ.get('MK8_MALLOC_SITES') == '1'
    common = [*TARGET_FLAGS, '-O3', '-fno-strict-aliasing', '-D_FILE_OFFSET_BITS=64',
              *(['-D_POSIX_THREAD_SAFE_FUNCTIONS', '-D_CRT_RAND_S', '-DWIN32_LEAN_AND_MEAN', '-DNOMINMAX', '-DMK8_DUALSENSE_USB']
                if WINDOWS else ['-Wno-format', '-pthread', '-DGAMELIB_ID="'+GAME_ABI_ID+'"', *linux_pkg_config('--cflags')]),
              '-DGAME_ID="mk8d"',
              # MK8_MALLOC_SITES=1: diagnostic build counting heap bytes by allocation site (malloc_sites.c, #206)
              *(['-DMK8_MALLOC_SITES=1'] if malloc_sites else []),
              # MK8_HOST_LINE_TABLES=1: line tables only (same code), so perf annotate and call graphs name source lines
              *(['-gline-tables-only'] if os.environ.get('MK8_HOST_LINE_TABLES') == '1' else []),
              '-DGAME_TITLE="Mario Kart 8 Deluxe - MK8-online"', '-DGAME_TITLE_ID=0x0100152000022000ull',
              '-DGAME_DISPLAY_VERSION="4.0.1"', '-DGAME_BUNDLE_ID="org.mk8online.mk8d"',
              '-DMBEDTLS_USER_CONFIG_FILE="mbedtls_user_config.h"',
              # Only __FILE__ text (assertion messages) changes: the code is the same, and a prebuilt runtime carries
              # no folder of the machine that built it.
              *('-ffile-prefix-map='+str(path)+'='+name for path, name in
                ((ROOT, 'mk8-online'), (DEPS, 'deps'), (source, 'runtime'), (output, 'host')))]
    dep_include = DEPS/'include' if WINDOWS else TOOLS/'deps/linux/include'
    for p in [runtime, runtime/'nvn', runtime/'net', dep_include,
              source/'third_party/mbedtls/include', source/'third_party/imgui', source/'third_party/imgui/backends',
              source/'third_party/smaa/Textures', inc, *([] if WINDOWS else [LINUX_SDK/'include'])]:
        common.append('-I'+str(p))
    sources = []
    for pattern in ['runtime/*.c', 'runtime/hle/*.c', 'runtime/services/*.c', 'runtime/nvn/*.c',
                    'runtime/nvn/maxwell/*.c', 'runtime/net/*.c', 'runtime/nvn/vulkan/*.c',
                    'runtime/nvn/vulkan/*.cpp', 'runtime/ui/*.mm', 'third_party/mbedtls/library/*.c', 'games/mk8d/*.c']:
        sources.extend(sorted(source.glob(pattern)))
    sources = [p for p in sources if p.name not in ('iosbuild.c', 'nextendo_ios.mm', 'launcher.mm', 'secure_store.c')]
    # Linux uses SDL directly and builds the portable Steam gamepad fallback.
    windows_only = set() if WINDOWS else {'steam_gamepads.c', 'steam_motion_windows.c'}
    sources.extend(sorted(p for p in (ROOT/'runtime/mk8').rglob('*.c') if p.name not in windows_only))
    sources.extend(sorted(p for p in (ROOT/'runtime/mk8').rglob('*.cpp') if p.name not in windows_only))
    if WINDOWS:
        sources += [source/'runtime/platform/windows.c', export_source, shim]
    else:
        sources = [p for p in sources if p.name != 'sampler.c']
        sources += [source/'runtime/platform/linux.c']
    sources.append(output/'imgui.cpp')
    sources += [source/'third_party/imgui'/name for name in ['imgui_draw.cpp', 'imgui_tables.cpp', 'imgui_widgets.cpp', 'backends/imgui_impl_sdl3.cpp', 'backends/imgui_impl_vulkan.cpp']]
    sources = [runtime/p.relative_to(source/'runtime') if p.is_relative_to(source/'runtime') else p for p in sources]
    headers = {str(p.relative_to(source)): digest(p) for folder in ['runtime', 'third_party', 'games/mk8d'] for p in (source/folder).rglob('*.h')}
    headers.update(prepared_headers(runtime))
    headers.update({str(p.relative_to(ROOT)): digest(p) for pattern in ('*.h', '*.hpp', '*.inc')
                    for p in (ROOT/'runtime/mk8').rglob(pattern)})  # (C++ and included sources too)
    # Linux uses the SDK/pkg-config headers, not the Windows ucrt64 tree, so record their versions and
    # the one header our overlay compiles against directly.
    dep_headers = ({str(p.relative_to(DEPS)): digest(p) for p in (DEPS/'include').rglob('*.h')}
                   if WINDOWS else {'pkg-config': linux_pkg_config('--modversion'),
                                    'vma': digest(dep_include/'vk_mem_alloc.h')})
    environment = hashlib.sha256(json.dumps({'headers': headers, 'deps': dep_headers, 'smaa': digest(inc/'smaa_hlsl.inc'), 'compiler': digest(DEFAULT_COMPILER), 'flags': common}, sort_keys=True).encode()).hexdigest()

    def relative_of(src):
        return Path('runtime')/src.relative_to(runtime) if src.is_relative_to(runtime) else src.relative_to(source) if src.is_relative_to(source) else Path(src.name)

    manifest = ROOT/'runtime/mk8/windows.manifest'
    resource = manifest.with_suffix('.rc')
    key = host_key({'headers': headers, 'deps': dep_headers, 'smaa': digest(inc/'smaa_hlsl.inc'),
                    'windows_manifest': digest(manifest), 'resource': digest(resource)},
                   common, sources, source, output) if WINDOWS else None
    prebuilt = use_prebuilt(key, output) if WINDOWS else None
    if prebuilt:
        copy_runtime_dlls(output)
        print('Runtime Windows pré-compilado do pacote: chave e hashes conferidos, sem recompilar.', flush=True)
        return prebuilt

    def compile_one(src):
        relative = relative_of(src)
        obj = output/'obj'/relative.with_suffix('.o'); obj.parent.mkdir(parents=True, exist_ok=True)
        stamp = obj.with_suffix('.json')
        key = {'environment': environment, 'source': digest(src)}
        if obj.exists() and stamp.exists():
            saved = json.loads(stamp.read_text(encoding='utf-8'))
            if saved.get('input') == key and saved.get('sha256') == digest(obj):
                return obj
        cpp = src.suffix in ('.mm', '.cpp')
        flags = ['-x', 'c++', '-std=c++17'] if cpp else []
        if malloc_sites and not cpp and src.name != 'malloc_sites.c':  # (diagnostic build, #206)
            flags.extend(['-include', str(ROOT/'runtime/mk8/support/malloc_sites.h')])
        if not WINDOWS and src.name == 'option_rows.mm':
            flags.extend(['-include', 'cstdint'])
        pending = obj.with_suffix('.pending.o')
        require_space(output)
        run([*cc(cpp=cpp), *common, *flags, '-c', src, '-o', pending], obj.with_suffix('.log'), env)
        pending.replace(obj)
        stamp.write_text(json.dumps({'input': key, 'sha256': digest(obj)}), encoding='utf-8')
        return obj

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers or default_workers()) as pool:
        objects = []
        for i, obj in enumerate(pool.map(compile_one, sources), 1):
            objects.append(obj)
            print(f'Runtime {TARGET}: {i}/{len(sources)} unidades', flush=True)
    rsp = output/'host.rsp'
    rsp.write_text('\n'.join('"'+str(p).replace('\\','/')+'"' for p in objects), encoding='utf-8')
    exe = output/HOST_NAME
    if not WINDOWS:
        pending = exe.with_suffix('.pending')
        run([*cc(cpp=True), *TARGET_FLAGS, '-fuse-ld=lld', '-rdynamic', '@'+str(rsp),
             '-o', pending, *linux_libraries(), '-Wl,-rpath,'+str(LINUX_SDK/'lib'), '-lpthread', '-ldl', '-lm',
             '-Wl,-z,stack-size=268435456'], output/'host-link.log', env)
        if game_library is not None:
            run([pending, '--check-game-library', game_library], output/'game-abi.log', env)
        pending.replace(exe)
        return exe
    run([DEFAULT_COMPILER, 'c++', '-target', 'x86_64-windows-gnu', '@'+str(rsp), resource,
         '-o', exe,
         '-L'+str(DEPS/'lib'), '-Wl,--stack,268435456', '-Wl,--export-all-symbols',
         *(DEPS/'lib'/('lib'+lib+'.dll.a') for lib in ['SDL3', 'avformat', 'avcodec', 'avutil', 'swscale', 'shaderc_shared']),
         *('-l'+lib for lib in ['winmm', 'cfgmgr32', 'ole32', 'oleaut32', 'shell32', 'comdlg32', 'uuid', 'ws2_32', 'bcrypt', 'advapi32'])], output/'host-link.log', env)
    run([DEFAULT_COMPILER, 'dlltool', '-m', 'i386:x86-64', '-d', exports, '-l', output/'mk8drecomp.dll.a'], output/'exports.log', env)
    copy_runtime_dlls(output)
    (output/'host-key.json').write_text(json.dumps({'key': key, 'files': {name: digest(output/name) for name in HOST_FILES}}, indent=2), encoding='utf-8')
    print('Executável do runtime ligado; gameplay ainda não verificado.', flush=True)
    return exe


HOST_FILES = ('mk8drecomp.exe', 'mk8drecomp.dll.a')
PREBUILT = ROOT/'prebuilt/host'


PREBUILT_FFMPEG = ROOT/'prebuilt/ffmpeg'
FFMPEG_PATTERNS = ['avcodec-*.dll', 'avformat-*.dll', 'avutil-*.dll', 'swscale-*.dll']


def ffmpeg_dlls():
    """The minimal FFmpeg from the setup (scripts/build-ffmpeg.py) when its manifest and every hash match, else the
    pinned MSYS2 build. Same version and file names either way; the runtime links the same import libraries."""
    manifest = PREBUILT_FFMPEG/'manifest.json'
    try:
        files = json.loads(manifest.read_text(encoding='utf-8'))['files'] if manifest.is_file() else {}
    except (OSError, ValueError, KeyError):
        files = {}
    names = {pattern: [name for name in files if Path(name).match(pattern)] for pattern in FFMPEG_PATTERNS}
    if files and all(len(found) == 1 for found in names.values()) and all(
            (PREBUILT_FFMPEG/name).is_file() and digest(PREBUILT_FFMPEG/name) == sha for name, sha in files.items()):
        return [PREBUILT_FFMPEG/found[0] for found in names.values()]
    return [dll for pattern in FFMPEG_PATTERNS for dll in sorted((DEPS/'bin').glob(pattern))]


def copy_runtime_dlls(output):
    ffmpeg = ffmpeg_dlls()
    if len(ffmpeg) != len(FFMPEG_PATTERNS):
        raise ValueError('FFmpeg ausente: execute de novo o passo Ferramentas (scripts/setup-runtime-deps.py)')
    for dll in [*(dll for pattern in ['SDL3.dll', 'libshaderc_shared.dll', 'vulkan-1.dll'] for dll in (DEPS/'bin').glob(pattern)),
                *ffmpeg]:
        target = output/dll.name
        if not target.is_file() or digest(target) != digest(dll):
            shutil.copy2(dll, target)


def patch_vk_shim(shim):
    """Issue #78: a vulkan-1.dll that another module (an overlay) loaded first answers the bare name, and the
    instance then belongs to a loader SDL does not use: SDL_Vulkan_CreateSurface finds no vkCreateWin32SurfaceKHR.
    The shim loads the library SDL is given (SDL_VULKAN_LIBRARY, set by the launcher) first."""
    text = shim.read_text(encoding='utf-8')
    boundary = '    if (!vk_shim_dll) vk_shim_dll = LoadLibraryA("vulkan-1.dll");\n'
    if text.count(boundary) != 1:
        raise ValueError('Vulkan loader shim boundary changed')
    shim.write_text(text.replace(boundary, '''    if (!vk_shim_dll) {
        static wchar_t path[32768];  // The loader SDL uses (SDL_VULKAN_LIBRARY, set by the launcher).
        DWORD n = GetEnvironmentVariableW(L"SDL_VULKAN_LIBRARY", path, 32768);
        if (n) {
            if (n < 32768) vk_shim_dll = LoadLibraryW(path);
            if (!vk_shim_dll) fprintf(stderr, "FATAL: Vulkan: could not load SDL_VULKAN_LIBRARY (Win32 %lu)\\n",
                                      n < 32768 ? GetLastError() : ERROR_INSUFFICIENT_BUFFER);
        } else {
            vk_shim_dll = LoadLibraryA("vulkan-1.dll");
        }
        if (vk_shim_dll && (n = GetModuleFileNameW(vk_shim_dll, path, 32768)) && n < 32768)
            fprintf(stderr, "[vk] loader %ls\\n", path);
    }
'''), encoding='utf-8')


def host_key(inputs, flags, sources, source, output):
    """What the runtime executable is made from, without the folders it was built in: the header, dependency and
    compiler hashes, the flags with their folders as names, every source by relative path and hash,
    and the link inputs."""
    def portable(text):
        for path, name in ((output, '<host>'), (source, '<runtime>'), (DEPS, '<deps>'), (ROOT, '<mk8-online>')):
            text = text.replace(str(path), name)
        return text
    libraries = {lib: digest(DEPS/'lib'/('lib'+lib+'.dll.a')) for lib in ['SDL3', 'avformat', 'avcodec', 'avutil', 'swscale', 'shaderc_shared']}
    return hashlib.sha256(json.dumps({'inputs': inputs, 'flags': [portable(f) for f in flags],
                                      'sources': {portable(str(src)): digest(src) for src in sources},
                                      'libraries': libraries, 'compiler': digest(DEFAULT_COMPILER)},
                                     sort_keys=True).encode()).hexdigest()


def use_prebuilt(key, output):
    """Copies the packaged runtime executable when it was built from exactly these inputs; otherwise None (compiled
    here, as before). MK8_HOST_FROM_SOURCE=1 always compiles (used to make the prebuilt one)."""
    manifest = PREBUILT/'manifest.json'
    if os.environ.get('MK8_HOST_FROM_SOURCE') == '1' or not manifest.is_file():
        return None
    try:
        recorded = json.loads(manifest.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if recorded.get('key') != key or sorted(recorded.get('files', {})) != sorted(HOST_FILES):
        return None
    for name, expected in recorded['files'].items():
        if not (PREBUILT/name).is_file() or digest(PREBUILT/name) != expected:
            return None
    for name in HOST_FILES:
        pending = output/(name+'.pending')
        shutil.copyfile(PREBUILT/name, pending)
        if digest(pending) != recorded['files'][name]:
            raise ValueError('Runtime pré-compilado alterado durante a cópia: '+name)
        os.replace(pending, output/name)
    (output/'host-key.json').write_text(json.dumps(recorded, indent=2), encoding='utf-8')
    return output/'mk8drecomp.exe'


def write_game_entry(output):
    entry = output/'mk8d-entry.c'
    text = ('''#include "gamelib.h"
#define DECLARE(name, base) extern __declspec(dllimport) const uint64_t name##_fn_addrs[], name##_fn_count; extern __declspec(dllimport) const GuestFn name##_fn_ptrs[];
RECOMP_MODULES(DECLARE)
#undef DECLARE
GAMELIB_EXPORT const GameLibTables *recomp_game_tables(void) {
    static GameLibModule modules[RECOMP_MODULE_COUNT];
    static const GameLibTables tables = {GAMELIB_ABI, GAMELIB_ID, RECOMP_MODULE_COUNT, modules};
    unsigned i = 0;
#define ASSIGN(name, base) modules[i++] = (GameLibModule){#name, base, name##_fn_addrs, name##_fn_ptrs, &name##_fn_count};
    RECOMP_MODULES(ASSIGN)
#undef ASSIGN
    return &tables;
}
''')
    entry.write_text(text if WINDOWS else text.replace('__declspec(dllimport) ', ''), encoding='utf-8')
    return entry



def prepare_dll_link(output):
    if not WINDOWS:
        return
    """Populate Zig's shared-library CRT cache while the guest objects are still compiling."""
    output.mkdir(parents=True, exist_ok=True)
    source = output/'probe.c'
    source.write_text('int mk8_link_probe(void) { return 0; }\n', encoding='utf-8')
    run([DEFAULT_COMPILER, 'cc', '-target', 'x86_64-windows-gnu', '-shared', '-s',
         '-o', output/'probe.dll', source], output/'probe.log', compiler_env())
    print('Ligação de DLL do Zig pronta.', flush=True)


def link_game(archive, output, source=None, modules=None):
    output = compiler_path(output)
    env = compiler_env()
    dll = output/GAME_NAME
    source = compiler_path(source)
    if not WINDOWS:
        return link_elf_game(archive, output, source, dll, env)
    objects = compiler_path(archive).parent
    from storage import GIB, require_space
    estimated_dll_bytes = sum(p.stat().st_size for module in modules for p in (objects/module).glob('*.o'))
    require_space(output, 4 * GIB + estimated_dll_bytes)
    diagnostics = output/'guest-diagnostics.o'
    run([DEFAULT_COMPILER, 'cc', '-target', 'x86_64-windows-gnu', '-fno-sanitize=all', '-c', ROOT/'runtime/mk8/support/ubsan_report.c', '-o', diagnostics], output/'guest-diagnostics.log', env)
    # A diagnostic MK8 image exceeds PE32+'s 2 GiB limit. Keep each original module in its own DLL.
    def link_module(module):
        if not module.isidentifier():
            raise ValueError('Invalid module name')
        name = 'mk8d-code-'+module
        symbols = [module+'_fn_addrs', module+'_fn_ptrs', module+'_fn_count']
        export_source = output/(name+'-exports.c')
        directives = ''.join(' -export:'+symbol+',data' for symbol in symbols)
        export_source.write_text('__asm__(".section .drectve\\n.ascii \\"'+directives+'\\"\\n.text\\n");\n', encoding='utf-8')
        export_obj = output/(name+'-exports.o')
        run([DEFAULT_COMPILER, 'cc', '-target', 'x86_64-windows-gnu', '-c', export_source, '-o', export_obj], output/(name+'-exports.log'), env)
        files = sorted((objects/module).glob('*.o'))
        if not files:
            raise ValueError('Missing native objects: '+module)
        extra_imports = []
        # main's code plus constant pools is still >2 GiB in -O0. Two mutually importing
        # code DLLs keep direct generated calls intact; the module DLL owns its tables.
        if module == 'main' and sum(p.stat().st_size for p in files) > 2_000_000_000:
            chunks = [p for p in files if p.stem != module+'_table']
            halves = [chunks[:len(chunks)//2], chunks[len(chunks)//2:]]
            parts = []
            for index, group in enumerate(halves):
                part = name+'-part'+str(index)
                exported = []
                for obj in group:
                    c = source.parent/'generated'/module/(obj.stem+'.c')
                    exported += re.findall(r'^void (f_[0-9a-f]+)\(Cpu \*c\) \{', c.read_text(encoding='utf-8'), re.M)
                if not exported or len(exported) > 65535:
                    raise ValueError('Invalid code export count: '+part)
                definition = output/(part+'.def')
                definition.write_text('LIBRARY '+part+'.dll\nEXPORTS\n'+'\n'.join(exported)+'\n', encoding='utf-8')
                library = output/(part+'.dll.a')
                run([DEFAULT_COMPILER, 'dlltool', '-m', 'i386:x86-64', '-d', definition, '-l', library], output/(part+'-import.log'), env)
                parts.append((part, group, exported, library))
            for part, group, exported, library in parts:
                directive_source = output/(part+'-exports.c')
                directives = ''.join(' -export:'+s for s in exported)
                directive_source.write_text('__asm__(".section .drectve\\n.ascii \\"'+directives+'\\"\\n.text\\n");\n', encoding='utf-8')
                directive_obj = output/(part+'-exports.o')
                run([DEFAULT_COMPILER, 'cc', '-target', 'x86_64-windows-gnu', '-c', directive_source, '-o', directive_obj], output/(part+'-exports.log'), env)
                part_rsp = output/(part+'.rsp')
                part_rsp.write_text('\n'.join('"'+str(p).replace('\\','/')+'"' for p in group), encoding='utf-8')
                print('Ligando '+part+'...', flush=True)
                run([DEFAULT_COMPILER, 'cc', '-target', 'x86_64-windows-gnu', '-shared', '-s', '-o', output/(part+'.dll'),
                     '@'+str(part_rsp), directive_obj, diagnostics, output/'mk8drecomp.dll.a',
                     *(other[3] for other in parts if other[0] != part)], output/(part+'-link.log'), env)
                extra_imports.append(library)
            files = [objects/module/(module+'_table.o')]
        rsp = output/(name+'.rsp')
        rsp.write_text('\n'.join('"'+str(p).replace('\\','/')+'"' for p in files), encoding='utf-8')
        print('Ligando módulo '+module+'...', flush=True)
        run([DEFAULT_COMPILER, 'cc', '-target', 'x86_64-windows-gnu', '-shared', '-s', '-o', output/(name+'.dll'),
             '@'+str(rsp), export_obj, diagnostics, output/'mk8drecomp.dll.a', *extra_imports], output/(name+'-link.log'), env)
        definition = output/(name+'.def')
        definition.write_text('LIBRARY '+name+'.dll\nEXPORTS\n'+'\n'.join(s+' DATA' for s in symbols)+'\n', encoding='utf-8')
        library = output/(name+'.dll.a')
        run([DEFAULT_COMPILER, 'dlltool', '-m', 'i386:x86-64', '-d', definition, '-l', library], output/(name+'-import.log'), env)
        return library

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(len(modules), default_workers())) as pool:
        imports = list(pool.map(link_module, modules))
    entry = write_game_entry(output)
    run([DEFAULT_COMPILER, 'cc', '-target', 'x86_64-windows-gnu', '-shared', '-s', '-I'+str(source/'runtime'),
         '-o', dll, entry, *imports], output/'game-link.log', env)
    (output/'mk8dgame.dll.id').write_text('dev x86-64-v2\n', encoding='utf-8')
    return dll


def link_elf_game(archive, output, source, library, env):
    from storage import require_space
    objects = compiler_path(archive).parent
    require_space(output, 4 * 1024**3 + sum(p.stat().st_size for p in objects.glob('*/*.o')))
    diagnostics = ROOT/'runtime/mk8/support/ubsan_report.c'
    pending = library.with_suffix('.pending.so')
    run([*cc(), *TARGET_FLAGS, '-fuse-ld=lld', '-fPIC', *LINUX_CODE_MODEL, '-shared',
         '-DGAMELIB_ID="'+GAME_ABI_ID+'"', '-I'+str(source/'runtime'),
         '-o', pending, diagnostics, '-Wl,--whole-archive', archive, '-Wl,--no-whole-archive'], output/'game-link.log', env)
    pending.replace(library)
    library.with_suffix('.so.id').write_text(GAME_ABI_ID+' '+CPU_LEVEL+'\n', encoding='utf-8')
    return library


if __name__ == '__main__':
    receipt = json.loads((ROOT/'local/generation.json').read_text(encoding='utf-8'))
    source = compiler_path(receipt['source'])
    build_host(source, source.parent/'host-debug')

"""Scripted players 3 and up for split-screen tests (LARECOMP_INPUT3 .. LARECOMP_INPUT8).

Upstream scripts player 1 (LARECOMP_INPUT) and player 2 (LARECOMP_INPUT2) only, so a three- or four-player race could
not be driven without real controllers. Each further variable takes the same "frame:BUTTON:frames,..." form as
LARECOMP_INPUT2 and is that player's controller (up to LARECOMP_INPUT8 where the runtime has seven extra
seats, EXTRA_PADS 7: the eight-player build): the player counts as connected while it is set, and its buttons and
stick join the ones of a controller in that seat. The parser is one function shared by players 2-4; player 2 keeps its
names (script2_*) for the code that reads them.
"""

DECLARED = '''static _Atomic uint64_t script2_buttons;
static _Atomic int32_t script2_lx, script2_ly;
static bool script2_on(void) {
    static int on = -1;
    if (on < 0) on = getenv("LARECOMP_INPUT2") != NULL;
    return on;
}
'''
SCRIPTED = '''// MK8 (toolchain/script_players.py): LARECOMP_INPUT2..4 are scripted players 2-4 (split-screen tests).
static _Atomic uint64_t script_extra_buttons[EXTRA_PADS];
static _Atomic int32_t script_extra_lx[EXTRA_PADS], script_extra_ly[EXTRA_PADS];
static const char *script_extra_env(int i) {
    static const char *const keys[] = {"LARECOMP_INPUT2", "LARECOMP_INPUT3", "LARECOMP_INPUT4", "LARECOMP_INPUT5",
                                       "LARECOMP_INPUT6", "LARECOMP_INPUT7", "LARECOMP_INPUT8"};
    return i >= 0 && i < EXTRA_PADS && i < (int)(sizeof keys / sizeof *keys) ? getenv(keys[i]) : NULL;
}
static bool script_extra_on(int i) {
    static int on[EXTRA_PADS];  // 0 unknown, 1 off, 2 on
    if (i < 0 || i >= EXTRA_PADS) return false;
    if (!on[i]) on[i] = script_extra_env(i) ? 2 : 1;
    return on[i] == 2;
}
static bool script2_on(void) { return script_extra_on(0); }
#define script2_buttons script_extra_buttons[0]
#define script2_lx script_extra_lx[0]
#define script2_ly script_extra_ly[0]
// Each scripted player's buttons and stick at this frame (names: the input script's button names, A..ZR..DOWN).
static void script_extra_poll(uint64_t frame, const char *const names[16]) {
    for (int p = 0; p < EXTRA_PADS; p++) {
        if (!script_extra_on(p)) continue;
        static char buf[16384];  // (as player 1's: a whole scripted cup is ~4 KB)
        uint64_t b = 0;
        int32_t x = 0, y = 0;
        snprintf(buf, sizeof buf, "%s", script_extra_env(p));
        char *save = NULL;
        for (char *tok = strtok_r(buf, ",", &save); tok; tok = strtok_r(NULL, ",", &save)) {
            unsigned long start = 0, len = 10;
            char name[32] = "";
            if (sscanf(tok, "%lu:%31[A-Z_0-9]:%lu", &start, name, &len) < 2 || frame < start || frame >= start + len) continue;
            if (!strcmp(name, "STICK_UP")) y = 32767;
            else if (!strcmp(name, "STICK_DOWN")) y = -32767;
            else if (!strcmp(name, "STICK_LEFT")) x = -32767;
            else if (!strcmp(name, "STICK_RIGHT")) x = 32767;
            for (int i = 0; i < 16; i++) if (!strcmp(name, names[i])) b |= 1ull << i;
        }
        script_extra_buttons[p] = b;
        script_extra_lx[p] = x;
        script_extra_ly[p] = y;
    }
}
'''
POLLED = '''    if (script2_on()) {  // (a scripted player 2: buttons and the four stick directions)
        static char buf2[4096];
        uint64_t b2 = 0;
        int32_t x2 = 0, y2 = 0;
        snprintf(buf2, sizeof buf2, "%s", getenv("LARECOMP_INPUT2"));
        char *save = NULL;
        for (char *tok = strtok_r(buf2, ",", &save); tok; tok = strtok_r(NULL, ",", &save)) {
            unsigned long start = 0, len = 10;
            char name[32] = "";
            if (sscanf(tok, "%lu:%31[A-Z_0-9]:%lu", &start, name, &len) < 2 || frame < start || frame >= start + len) continue;
            if (!strcmp(name, "STICK_UP")) y2 = 32767;
            else if (!strcmp(name, "STICK_DOWN")) y2 = -32767;
            else if (!strcmp(name, "STICK_LEFT")) x2 = -32767;
            else if (!strcmp(name, "STICK_RIGHT")) x2 = 32767;
            for (int i = 0; i < 16; i++) if (!strcmp(name, names[i])) b2 |= 1ull << i;
        }
        script2_buttons = b2, script2_lx = x2, script2_ly = y2;
    }
'''
POLL = '    script_extra_poll(frame, names);  // scripted players 2-4 (toolchain/script_players.py)\n'
REPLACEMENTS = (
    (DECLARED, SCRIPTED),
    (POLLED, POLL),
    ('(i == 0 && script2_on())', 'script_extra_on(i)'),
    ('(i==0 ? script2_buttons : 0)', 'script_extra_buttons[i]'),
    ('(i==0 ? script2_lx : 0)', 'script_extra_lx[i]'),
    ('(i==0 ? script2_ly : 0)', 'script_extra_ly[i]'),
    ('(i == 0 ? script2_buttons : 0)', 'script_extra_buttons[i]'),
    ('(i == 0 ? script2_lx : 0)', 'script_extra_lx[i]'),
    ('(i == 0 ? script2_ly : 0)', 'script_extra_ly[i]'),
)


def patch(text):
    if 'script_extra_poll' in text:
        return text
    for old, new in REPLACEMENTS:
        if text.count(old) != 1:
            raise ValueError('Scripted players boundary changed: ' + old.strip().splitlines()[0][:80])
        text = text.replace(old, new)
    return text


def prepare(runtime):
    path = runtime/'hle/input.c'
    text = path.read_text(encoding='utf-8')
    new = patch(text)
    if new != text:
        path.write_text(new, encoding='utf-8')

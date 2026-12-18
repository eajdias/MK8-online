#include "kernel.h"
#include "platform.h"
#include "settings.h"

static bool heap_object(uint64_t address, uint64_t size, uint64_t end) {
    return !(address & 7) && address >= HEAP_BASE && address < end && size <= end - address;
}

extern int mk8_eight_players(void);
extern int mk8_8p_trace(void);

static uint64_t race_rules(void) {
    uint64_t root = LD64(MAIN_BASE + 0x1358c70);
    if (root != MAIN_BASE + 0x133ebd0) return 0;
    uint64_t end = HEAP_BASE + kernel_heap_size();
    uint64_t node = LD64(root + 0x20);
    if (!heap_object(node, 0x10, end)) return 0;
    uint64_t scene = LD64(node + 8);
    if (!heap_object(scene, 0x188, end) || LD32(scene + 0x184) != 4) return 0;
    uint64_t context = LD64(root + 0x28);
    if (!heap_object(context, 0x248, end)) return 0;
    uint64_t config = LD64(context + 0x240);
    if (!heap_object(config, 0x18, end)) return 0;
    uint64_t rules = LD64(config + 0x10);
    if (!heap_object(rules, 0x1a0, end)) return 0;
    return rules;
}

// The number of race players, or 0 while the race scene is not loaded (menu). Parallel recording
// (toolchain/parallel_record.py) turns itself on for split-screen 3-4P and keeps watching this until it does.
int mk8_split_players(void) {
    uint64_t rules = race_rules();
    if (!rules) return 0;
    // Same two count fields as MK8's race-rules accessor at main+0x86f154.
    uint32_t players = LD32(rules + (LD32(rules + 8) == 4 ? 0x19c : 0x188));
    return players <= 8 ? (int)players : 0;
}

bool mk8_split_race_full_speed(void) {
    bool normal_full_rate = mk8_split_screen_60fps_enabled();
    bool eight_players = mk8_eight_players() != 0;
    // 3-8 players: every view at 60 only with the split-screen 60 FPS setting. Off, the game keeps its 30 FPS
    // cadence (5-8 players: views 1-4 and 5-8 alternate), which holds full game speed on slower machines.
    if (!normal_full_rate) return false;
    uint32_t players = (uint32_t)mk8_split_players();
    if (!players) return false;
    // 5-8 players follow the same preference as 3-4: the game's own cadence (each view at 30) unless split-screen
    // 60 fps is on. Full rate for 8 views cost the Steam Machine ~45 fps and 75% game speed.
    if (eight_players && normal_full_rate && players >= 5 && players <= 8) {
        if (mk8_8p_trace()) {
            static unsigned logged;
            unsigned bit = 1u << players;
            if (!(__atomic_fetch_or(&logged, bit, __ATOMIC_RELAXED) & bit))
                LOG("[mk8:8p] full-rate original-view cadence selected for %u players\n", players);
        }
        return true;
    }
    return normal_full_rate && (players == 3 || players == 4);
}

unsigned mk8_frame_skip_cadence(uint64_t scheduler, uint32_t views, unsigned interval) {
    // Called by the race renderer's scheduler on the game thread.
    static uint64_t previous, active_scheduler, probe_at;
    static unsigned late, active_interval;
    static uint32_t active_views;
    static bool reduced;
    if (!__atomic_load_n(&g_settings.frame_skipping, __ATOMIC_RELAXED) ||
        !views || views > 8 || (interval != 1 && interval != 2) || !race_rules()) {
        active_scheduler = 0;
        return 0;
    }

    const uint64_t now = plat_now_ns();
    const uint64_t elapsed = now - previous;
    previous = now;
    if (scheduler != active_scheduler || interval != active_interval || views != active_views ||
        elapsed > 100000000 || elapsed < 2000000) {
        active_scheduler = scheduler;
        active_interval = interval;
        active_views = views;
        late = 0;
        reduced = false;
        return 0;
    }

    if (reduced) {
        if (now < probe_at) return interval * 2;
        // Try the normal cadence again once reduced views have had time to clear the backlog.
        late = 0;
        reduced = false;
        return 0;
    }

    // Ignore a single missed frame and allow for a little jitter around 16.67 ms.
    if (elapsed > 18000000) ++late;
    else if (late) --late;
    if (late < 4) return 0;
    reduced = true;
    probe_at = now + 2000000000ull;
    return interval * 2;
}

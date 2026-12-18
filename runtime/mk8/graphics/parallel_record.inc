// MK8 (toolchain/parallel_record.py): eight-player races record their Vulkan commands on several threads.
//
// The translation thread used to resolve each draw and record it into the submission's command buffer itself; with
// eight views (~6,000 draws a frame) the driver calls were a large part of its ~32 ms frame. Now the submission's main
// command buffer is a placeholder (MK8R_FAKE): every vkCmd* call made on it (vk.h maps them to the mk8r_vkCmd*
// wrappers below) is copied into a byte stream instead. The stream is cut into segments at render-pass ends (once a
// segment holds MK8_RECORD_SEG draws, default 48); worker threads (MK8_RECORD_THREADS, default 3) replay each closed
// segment into a command buffer of its own, and the submission sends them in stream order. A pass never spans a
// cut, and the state shadow is forgotten at each cut (a command buffer starts with no state). An occlusion query
// open at a cut ends in the old segment and its count goes on in a new query in the next one: a report sums the
// query range before it, so the total is the same.
//
// Present (backend_present) records directly ("direct" segments, real command buffers recorded on this thread):
// the menu (ImGui) and frame generation get that command buffer and record into it themselves.
//
// MK8_PARALLEL_RECORD=1/0 forces it on/off; the default is on with MK8_EIGHT_PLAYERS. Off whenever DLSS / FSR (their
// libraries take command buffers) or GPU occlusion conditions (MK8_OCCL_GPU) are on.

#define MK8R_FAKE ((VkCommandBuffer)(uintptr_t)0x6d6b38724641ull)  // (never a real handle)
#define MK8R_W 8          // worker threads at most
#define MK8R_MAXSEG 96    // segments per submission
#define MK8R_BLK (256u << 10)
#define MK8R_MAXW 96      // writes per deferred descriptor set (MAX_BIND)

typedef struct Mk8rBlk { struct Mk8rBlk *next; uint32_t used; uint32_t pad; unsigned char data[]; } Mk8rBlk;
typedef struct { uint16_t op; uint16_t pad; uint32_t size; } Mk8rHdr;  // size: the whole record, 8-byte multiple
typedef struct {
    Mk8rBlk *first, *last;
    VkCommandBuffer cb;   // replayed (stream) or recorded (direct)
    int slot, ndraws;
    uint32_t ncmd;
    bool direct;
    _Atomic int done;
    uint64_t serial;      // (unique per opened segment: deferred descriptor sets name theirs)
} Mk8rSeg;

static int mk8r_state = -1, mk8r_workers, mk8r_seg_draws = 48;
static uint64_t mk8r_serial;
static bool mk8r_direct_mode;
static Mk8rSeg *mk8r_cur;
static Mk8rSeg mk8r_segs[SUBS][MK8R_MAXSEG];
static int mk8r_nseg[SUBS];
static VkCommandPool mk8r_pool[SUBS][MK8R_W + 1];  // (index mk8r_workers: this thread's)
static VkCommandBuffer mk8r_cbs[SUBS][MK8R_W + 1][MK8R_MAXSEG];
static int mk8r_ncb[SUBS][MK8R_W + 1], mk8r_used[SUBS][MK8R_W + 1];
// A pool used in a slot's previous submission, reset by its own thread before its next command buffer (the slot is
// reused once the GPU finished it; the segment hand-off orders the flag before the worker reads it).
static bool mk8r_pool_stale[SUBS][MK8R_W + 1];
static pthread_mutex_t mk8r_lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t mk8r_work_cond = PTHREAD_COND_INITIALIZER, mk8r_done_cond = PTHREAD_COND_INITIALIZER;
static Mk8rSeg *mk8r_queue[4096];
static unsigned mk8r_qhead, mk8r_qtail;
static pthread_mutex_t mk8r_blk_lock = PTHREAD_MUTEX_INITIALIZER;
static Mk8rBlk *mk8r_free_blks;
static uint64_t mk8r_stat_segs, mk8r_stat_cmds, mk8r_stat_wait_ns, mk8r_stat_helped, mk8r_stat_subs, mk8r_stat_t0;
static uint64_t mk8r_replay_ns[MK8R_W + 1];
static uint64_t mk8r_stat_deferred, mk8r_stat_made_here;  // (deferred descriptor sets, below)

static Mk8rBlk *mk8r_blk_new(void) {
    pthread_mutex_lock(&mk8r_blk_lock);
    Mk8rBlk *b = mk8r_free_blks;
    if (b) mk8r_free_blks = b->next;
    pthread_mutex_unlock(&mk8r_blk_lock);
    if (!b && !(b = malloc(sizeof(Mk8rBlk) + MK8R_BLK))) FATAL("[mk8] parallel record: out of memory\n");
    b->next = NULL;
    b->used = 0;
    return b;
}
static void mk8r_blk_free(Mk8rBlk *b) {
    if (!b) return;
    Mk8rBlk *last = b;
    while (last->next) last = last->next;
    pthread_mutex_lock(&mk8r_blk_lock);
    last->next = mk8r_free_blks;
    mk8r_free_blks = b;
    pthread_mutex_unlock(&mk8r_blk_lock);
}
// A record of the current stream segment: op MK8R_DATA records hold the arrays a command points to (skipped on replay).
static void *mk8r_alloc(uint16_t op, size_t size) {
    Mk8rSeg *g = mk8r_cur;
    size_t need = (sizeof(Mk8rHdr) + size + 7) & ~(size_t)7;
    if (need > MK8R_BLK) FATAL("[mk8] parallel record: command of %zu bytes\n", size);
    Mk8rBlk *b = g->last;
    if (!b || b->used + need > MK8R_BLK) {
        Mk8rBlk *n = mk8r_blk_new();
        if (b) b->next = n; else g->first = n;
        g->last = b = n;
    }
    Mk8rHdr *h = (Mk8rHdr *)(b->data + b->used);
    h->op = op;
    h->size = (uint32_t)need;
    b->used += (uint32_t)need;
    g->ncmd++;
    return h + 1;
}
static const void *mk8r_copy(const void *p, size_t size) {
    if (!p || !size) return NULL;
    void *d = mk8r_alloc(0, size);
    memcpy(d, p, size);
    return d;
}

// The command buffer a vkCmd call on cb goes to: NULL = into the stream (*cb unchanged), else call through.
static void mk8r_unbound(void);
static inline bool mk8r_streamed(VkCommandBuffer *cb) {
    if (*cb != MK8R_FAKE) return false;
    if (!mk8r_cur) mk8r_unbound();
    if (mk8r_cur->direct) { *cb = mk8r_cur->cb; return false; }
    return true;
}

static VkCommandBuffer mk8r_cb_from(int slot, int w) {
    if (!mk8r_pool[slot][w]) {
        VkCommandPoolCreateInfo pi = {.sType = VK_STRUCTURE_TYPE_COMMAND_POOL_CREATE_INFO, .queueFamilyIndex = g_vk.qfam};
        VK_CHECK(vkCreateCommandPool(g_vk.dev, &pi, NULL, &mk8r_pool[slot][w]));
    }
    if (mk8r_pool_stale[slot][w]) {
        VK_CHECK(vkResetCommandPool(g_vk.dev, mk8r_pool[slot][w], 0));
        mk8r_pool_stale[slot][w] = false;
    }
    int u = mk8r_used[slot][w];
    if (u >= MK8R_MAXSEG) FATAL("[mk8] parallel record: command buffers exhausted\n");
    if (u == mk8r_ncb[slot][w]) {
        VkCommandBufferAllocateInfo ai = {.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO, .commandPool = mk8r_pool[slot][w],
                                          .level = VK_COMMAND_BUFFER_LEVEL_PRIMARY, .commandBufferCount = 1};
        VK_CHECK(vkAllocateCommandBuffers(g_vk.dev, &ai, &mk8r_cbs[slot][w][u]));
        mk8r_ncb[slot][w]++;
    }
    mk8r_used[slot][w] = u + 1;
    VkCommandBuffer cb = mk8r_cbs[slot][w][u];
    VkCommandBufferBeginInfo bi = {.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO, .flags = VK_COMMAND_BUFFER_USAGE_ONE_TIME_SUBMIT_BIT};
    VK_CHECK(vkBeginCommandBuffer(cb, &bi));
    return cb;
}

static void mk8r_replay_stream(VkCommandBuffer cb, const Mk8rSeg *g, int w);  // (generated, below)
static void mk8r_replay(Mk8rSeg *g, int w) {
    uint64_t t0 = SDL_GetTicksNS();
    VkCommandBuffer cb = mk8r_cb_from(g->slot, w);
    mk8r_replay_stream(cb, g, w);
    VK_CHECK(vkEndCommandBuffer(cb));
    mk8r_blk_free(g->first);
    g->first = g->last = NULL;
    g->cb = cb;
    mk8r_replay_ns[w] += SDL_GetTicksNS() - t0;
    pthread_mutex_lock(&mk8r_lock);
    atomic_store(&g->done, 1);
    pthread_cond_broadcast(&mk8r_done_cond);
    pthread_mutex_unlock(&mk8r_lock);
}
static void *mk8r_worker(void *arg) {
    int w = (int)(intptr_t)arg;
    pthread_mutex_lock(&mk8r_lock);
    for (;;) {
        while (mk8r_qhead == mk8r_qtail) pthread_cond_wait(&mk8r_work_cond, &mk8r_lock);
        Mk8rSeg *g = mk8r_queue[mk8r_qhead++ % 4096];
        pthread_mutex_unlock(&mk8r_lock);
        mk8r_replay(g, w);
        pthread_mutex_lock(&mk8r_lock);
    }
    return NULL;
}

static int mk8r_flag(const char *name) {
    const char *v = getenv(name);
    return v && *v && strcmp(v, "0") != 0;
}
extern int mk8_split_players(void);  // (runtime/mk8/graphics/split_screen.c)
static bool mk8r_on(void) {
    if (mk8r_state >= 0) return mk8r_state;
    const char *v = getenv("MK8_PARALLEL_RECORD");
    int players = mk8r_flag("MK8_EIGHT_PLAYERS") ? 8 : mk8_split_players();
    bool want = v ? strcmp(v, "0") != 0 : players >= 3;
    const char *why = NULL;
    if (want && (mk8r_flag("MK8_DLSS") || mk8r_flag("MK8_DLSS_FG") || mk8r_flag("MK8_FSR4") || mk8r_flag("MK8_FSR_FG") ||
                 mk8r_flag("MK8_FSR4_CAPTURE")))
        want = false, why = " (DLSS / FSR on)";
    if (want && mk8_cr_enabled()) want = false, why = " (MK8_OCCL_GPU on)";
    if (!want && !v) {
        // Without an explicit value the player count decides, and it is only known once a race is loaded:
        // keep watching it (menu, 1-2 players) instead of deciding off for the whole session.
        static int logged = -1;
        if (players != logged) { logged = players; LOG("[mk8] parallel command recording: off (players %d)\n", players); }
        return false;
    }
    if (want) {
        const char *t = getenv("MK8_RECORD_THREADS"), *s = getenv("MK8_RECORD_SEG");
        mk8r_workers = t ? atoi(t) : 3;
        if (mk8r_workers < 1) mk8r_workers = 1;
        if (mk8r_workers > MK8R_W) mk8r_workers = MK8R_W;
        if (s && atoi(s) > 0) mk8r_seg_draws = atoi(s);
        for (int i = 0; i < mk8r_workers; i++) {
            pthread_t th;
            if (pthread_create(&th, NULL, mk8r_worker, (void *)(intptr_t)i) != 0) FATAL("[mk8] parallel record: no thread\n");
            pthread_detach(th);
        }
    }
    mk8r_state = want;
    if (want) LOG("[mk8] parallel command recording: on, %d threads, segments of %d draws\n", mk8r_workers, mk8r_seg_draws);
    else LOG("[mk8] parallel command recording: off%s\n", why ? why : "");
    return want;
}

static Mk8rSeg *mk8r_open(int slot, bool direct) {
    if (mk8r_nseg[slot] >= MK8R_MAXSEG) FATAL("[mk8] parallel record: segments exhausted\n");
    Mk8rSeg *g = &mk8r_segs[slot][mk8r_nseg[slot]++];
    g->first = g->last = NULL;
    g->cb = direct ? mk8r_cb_from(slot, mk8r_workers) : VK_NULL_HANDLE;
    g->slot = slot;
    g->ndraws = 0;
    g->ncmd = 0;
    g->direct = direct;
    g->serial = ++mk8r_serial;
    atomic_store(&g->done, 0);
    mk8r_cur = g;
    return g;
}
static void mk8r_close(Mk8rSeg *g) {
    if (g->direct) {
        VK_CHECK(vkEndCommandBuffer(g->cb));
        atomic_store(&g->done, 1);
        return;
    }
    mk8r_stat_segs++;
    mk8r_stat_cmds += g->ncmd;
    pthread_mutex_lock(&mk8r_lock);
    if (mk8r_qtail - mk8r_qhead >= 4096) FATAL("[mk8] parallel record: queue full\n");
    mk8r_queue[mk8r_qtail++ % 4096] = g;
    pthread_cond_signal(&mk8r_work_cond);
    pthread_mutex_unlock(&mk8r_lock);
}

// Ends the current segment, starts the next (direct: recorded on this thread).
static void mk8r_cut(bool direct) {
    Mk8rSeg *old = mk8r_cur;
    if (!old) return;
    int slot = old->slot;
    Mk8Oq *o = &mk8_oq[slot];
    pthread_mutex_lock(&cq_lock);
    bool reopen = o->active;
    if (o->active) { vkCmdEndQuery(MK8R_FAKE, o->pool, o->n - 1); o->active = false; }
    pthread_mutex_unlock(&cq_lock);
    mk8r_close(old);
    mk8r_open(slot, direct);
    ss_forget();  // (a new command buffer starts with no state)
    if (reopen) {
        pthread_mutex_lock(&cq_lock);
        if (o->n < MK8_OQ_MAX) {
            vkCmdBeginQuery(MK8R_FAKE, o->pool, o->n++, mk8_occlusion_flags);
            o->dirty = o->n;
            o->active = true;
        }
        pthread_mutex_unlock(&cq_lock);
    }
}

// vk_cmd: a submission's main command buffer begins.
static void mk8r_begin_main(Sub *s) {
    s->main = MK8R_FAKE;
    s->main_begun = true;
    pthread_mutex_lock(&seq_lock);
    mk8_seq_recorder = pthread_self();
    mk8_seq_recording = true;
    pthread_mutex_unlock(&seq_lock);
    mk8r_open(cur_sub, mk8r_direct_mode);
}
static VkCommandBuffer mk8r_main(Sub *s) { return mk8r_cur && mk8r_cur->direct ? mk8r_cur->cb : s->main; }
static void mk8r_unbound(void) {
    vk_cmd();
    if (!mk8r_cur) FATAL("[mk8] parallel record: a command after its submission ended\n");
}

// A render pass ended: cut there once the segment holds enough draws.
static void mk8r_pass_ended(void) {
    Mk8rSeg *g = mk8r_cur;
    if (!g || g->direct || g->ndraws < mk8r_seg_draws || mk8r_nseg[g->slot] >= MK8R_MAXSEG - 4) return;
    if (mk8_oq[g->slot].active && mk8_oq[g->slot].n >= MK8_OQ_MAX - 4) return;  // (query capacity: keep the open one)
    mk8r_cut(false);
}

// device.c backend_present: its commands are recorded directly.
void mk8r_direct(bool on) {
    if (mk8r_state <= 0) return;
    if (on) {
        vk_end_pass();
        mk8r_direct_mode = true;
        if (mk8r_cur && !mk8r_cur->direct) mk8r_cut(true);
    } else {
        mk8r_direct_mode = false;
        if (mk8r_cur && mk8r_cur->direct) mk8r_cut(false);
    }
}

// Submission thread (MK8_SUBMIT_THREAD, default on with parallel recording): a submission without semaphores is
// handed over once its last segment is closed; the thread waits for the replays and submits it, in order. Its
// number is taken now as before: waits on it are timeline waits, which may start before the submit. Submissions
// with semaphores (present) and device-idle waits first let every handed-over one reach the queue.
typedef struct { int slot, nup; VkCommandBufferSubmitInfo up; uint64_t seq; } Mk8rJob;
static Mk8rJob mk8r_jobs[64];
static unsigned mk8r_jhead, mk8r_jtail;
static uint64_t mk8r_submitted;  // (mk8r_lock) the last submission number given to the queue
static pthread_cond_t mk8r_job_cond = PTHREAD_COND_INITIALIZER;
static int mk8r_async = -1;
void vk_devlost_dump(void);
static uint64_t mk8r_stat_async;

static void mk8r_wait_segments(int slot) {
    for (int i = 0; i < mk8r_nseg[slot]; i++) {
        Mk8rSeg *g = &mk8r_segs[slot][i];
        if (atomic_load(&g->done)) continue;
        pthread_mutex_lock(&mk8r_lock);
        while (!atomic_load(&g->done)) pthread_cond_wait(&mk8r_done_cond, &mk8r_lock);
        pthread_mutex_unlock(&mk8r_lock);
    }
}
static void *mk8r_submitter(void *arg) {
    (void)arg;
    VkCommandBufferSubmitInfo cbs[2 + MK8R_MAXSEG];
    pthread_mutex_lock(&mk8r_lock);
    for (;;) {
        while (mk8r_jhead == mk8r_jtail) pthread_cond_wait(&mk8r_job_cond, &mk8r_lock);
        Mk8rJob j = mk8r_jobs[mk8r_jhead % 64];
        pthread_mutex_unlock(&mk8r_lock);
        mk8r_wait_segments(j.slot);
        int n = 0;
        if (j.nup) cbs[n++] = j.up;
        for (int i = 0; i < mk8r_nseg[j.slot]; i++)
            cbs[n++] = (VkCommandBufferSubmitInfo){.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_SUBMIT_INFO,
                                                   .commandBuffer = mk8r_segs[j.slot][i].cb};
        VkSemaphoreSubmitInfo sig = {.sType = VK_STRUCTURE_TYPE_SEMAPHORE_SUBMIT_INFO, .semaphore = g_vk.timeline,
                                     .value = j.seq, .stageMask = VK_PIPELINE_STAGE_2_ALL_COMMANDS_BIT};
        VkSubmitInfo2 si = {.sType = VK_STRUCTURE_TYPE_SUBMIT_INFO_2, .commandBufferInfoCount = (uint32_t)n,
                            .pCommandBufferInfos = cbs, .signalSemaphoreInfoCount = 1, .pSignalSemaphoreInfos = &sig};
        vk_queue_lock();
        VkResult sr = vkQueueSubmit2(g_vk.queue, 1, &si, VK_NULL_HANDLE);
        vk_queue_unlock();
        if (sr == VK_ERROR_DEVICE_LOST) vk_devlost_dump();
        VK_CHECK(sr);
        pthread_mutex_lock(&mk8r_lock);
        mk8r_jhead++;
        mk8r_submitted = j.seq;
        pthread_cond_broadcast(&mk8r_job_cond);
    }
    return NULL;
}
// Every handed-over submission is in the queue.
void mk8r_drain(void) {
    if (mk8r_async <= 0) return;
    pthread_mutex_lock(&mk8r_lock);
    while (mk8r_jhead != mk8r_jtail) pthread_cond_wait(&mk8r_job_cond, &mk8r_lock);
    pthread_mutex_unlock(&mk8r_lock);
}
// vk_submit_extra, a submission without semaphores: true = handed to the submission thread (cbs: the upload buffer).
static bool mk8r_submit_async(const VkCommandBufferSubmitInfo *cbs, int n) {
    if (mk8r_async < 0) {
        const char *v = getenv("MK8_SUBMIT_THREAD");
        mk8r_async = v ? strcmp(v, "0") != 0 : 1;
        pthread_t th;
        if (mk8r_async && pthread_create(&th, NULL, mk8r_submitter, NULL) != 0) mk8r_async = 0;
        else if (mk8r_async) pthread_detach(th);
        LOG("[mk8] submission thread: %s\n", mk8r_async ? "on" : "off");
    }
    if (!mk8r_async) return false;
    if (mk8r_cur) { mk8r_close(mk8r_cur); mk8r_cur = NULL; }
    Mk8rJob j = {.slot = cur_sub, .nup = n, .seq = submit_seq + 1};
    if (n) j.up = cbs[0];
    pthread_mutex_lock(&mk8r_lock);
    while (mk8r_jtail - mk8r_jhead >= 64) pthread_cond_wait(&mk8r_job_cond, &mk8r_lock);
    mk8r_jobs[mk8r_jtail++ % 64] = j;
    pthread_cond_broadcast(&mk8r_job_cond);
    pthread_mutex_unlock(&mk8r_lock);
    mk8r_stat_async++;
    return true;
}

// vk_submit_extra: the submission's command buffers, in order, after its last segment ended.
static int mk8r_finish(VkCommandBufferSubmitInfo *cbs, int n) {
    mk8r_drain();  // (submitted after every handed-over one)
    int slot = cur_sub;
    if (mk8r_cur) { mk8r_close(mk8r_cur); mk8r_cur = NULL; }
    uint64_t t0 = SDL_GetTicksNS();
    for (int i = 0; i < mk8r_nseg[slot]; i++) {
        Mk8rSeg *g = &mk8r_segs[slot][i];
        while (!atomic_load(&g->done)) {  // (replays what is still queued itself instead of waiting)
            pthread_mutex_lock(&mk8r_lock);
            Mk8rSeg *q = mk8r_qhead != mk8r_qtail ? mk8r_queue[mk8r_qhead++ % 4096] : NULL;
            if (!q && !atomic_load(&g->done)) pthread_cond_wait(&mk8r_done_cond, &mk8r_lock);
            pthread_mutex_unlock(&mk8r_lock);
            if (q) { mk8r_replay(q, mk8r_workers); mk8r_stat_helped++; }
        }
        cbs[n++] = (VkCommandBufferSubmitInfo){.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_SUBMIT_INFO, .commandBuffer = g->cb};
    }
    uint64_t t1 = SDL_GetTicksNS();
    mk8r_stat_wait_ns += t1 - t0;
    mk8r_stat_subs++;
    if (!mk8r_stat_t0) mk8r_stat_t0 = t1;
    if (t1 - mk8r_stat_t0 >= 2000000000ull) {
        double sec = (t1 - mk8r_stat_t0) / 1e9;
        uint64_t rep = 0;
        for (int w = 0; w <= mk8r_workers; w++) rep += mk8r_replay_ns[w];
        LOG("[mk8r] %.0f submissions/s, %.0f segments/s, %.0f commands/s, replay %.1f ms/s (this thread %.1f), "
            "present submit wait %.1f ms/s, %llu replayed here, %.0f submissions/s threaded, descriptor sets %.0f/s "
            "deferred, %llu made here\n",
            mk8r_stat_subs / sec, mk8r_stat_segs / sec, mk8r_stat_cmds / sec, rep / 1e6 / sec,
            mk8r_replay_ns[mk8r_workers] / 1e6 / sec, mk8r_stat_wait_ns / 1e6 / sec, (unsigned long long)mk8r_stat_helped,
            mk8r_stat_async / sec, mk8r_stat_deferred / sec, (unsigned long long)mk8r_stat_made_here);
        mk8r_stat_async = mk8r_stat_deferred = mk8r_stat_made_here = 0;
        mk8r_stat_subs = mk8r_stat_segs = mk8r_stat_cmds = mk8r_stat_wait_ns = mk8r_stat_helped = 0;
        for (int w = 0; w <= mk8r_workers; w++) mk8r_replay_ns[w] = 0;
        mk8r_stat_t0 = t1;
    }
    return n;
}

static void mk8r_sets_slot_reset(int slot);
// sub(): the slot's earlier submission is done; its command buffers can be recorded again.
static void mk8r_slot_reset(int slot) {
    if (mk8r_state <= 0) return;
    for (int w = 0; w <= mk8r_workers; w++)
        if (mk8r_pool[slot][w] && mk8r_used[slot][w]) {
            mk8r_pool_stale[slot][w] = true;  // (reset by the thread that records into it: mk8r_cb_from)
            mk8r_used[slot][w] = 0;
        }
    mk8r_nseg[slot] = 0;
    mk8r_sets_slot_reset(slot);
}

// The structures two commands point to, copied with what they point to (the runtime gives them no pNext).
static const VkRenderingInfo *mk8r_copy_rendering(const VkRenderingInfo *ri) {
    VkRenderingInfo *c = mk8r_alloc(0, sizeof *c);
    *c = *ri;
    bool chained = ri->pNext != NULL;
    for (uint32_t i = 0; i < ri->colorAttachmentCount; i++) chained |= ri->pColorAttachments[i].pNext != NULL;
    if (chained || (ri->pDepthAttachment && ri->pDepthAttachment->pNext) || (ri->pStencilAttachment && ri->pStencilAttachment->pNext))
        FATAL("[mk8] parallel record: rendering info with pNext\n");
    c->pColorAttachments = mk8r_copy(ri->pColorAttachments, ri->colorAttachmentCount * sizeof *ri->pColorAttachments);
    c->pDepthAttachment = mk8r_copy(ri->pDepthAttachment, sizeof *ri->pDepthAttachment);
    c->pStencilAttachment = ri->pStencilAttachment == ri->pDepthAttachment ? c->pDepthAttachment
                                                                            : mk8r_copy(ri->pStencilAttachment, sizeof *ri->pStencilAttachment);
    return c;
}
static const VkDependencyInfo *mk8r_copy_dependency(const VkDependencyInfo *d) {
    VkDependencyInfo *c = mk8r_alloc(0, sizeof *c);
    *c = *d;
    bool chained = d->pNext != NULL;
    for (uint32_t i = 0; i < d->memoryBarrierCount; i++) chained |= d->pMemoryBarriers[i].pNext != NULL;
    for (uint32_t i = 0; i < d->bufferMemoryBarrierCount; i++) chained |= d->pBufferMemoryBarriers[i].pNext != NULL;
    for (uint32_t i = 0; i < d->imageMemoryBarrierCount; i++) chained |= d->pImageMemoryBarriers[i].pNext != NULL;
    if (chained) FATAL("[mk8] parallel record: barrier with pNext\n");
    c->pMemoryBarriers = mk8r_copy(d->pMemoryBarriers, d->memoryBarrierCount * sizeof *d->pMemoryBarriers);
    c->pBufferMemoryBarriers = mk8r_copy(d->pBufferMemoryBarriers, d->bufferMemoryBarrierCount * sizeof *d->pBufferMemoryBarriers);
    c->pImageMemoryBarriers = mk8r_copy(d->pImageMemoryBarriers, d->imageMemoryBarrierCount * sizeof *d->pImageMemoryBarriers);
    return c;
}

// Deferred descriptor sets (MK8_DEFER_SETS=0 disables; on with parallel recording). stage_set used to allocate and
// write a new descriptor set for every draw on this thread (~12% of its time in an eight-player race, in the driver).
// In a stream segment it now keeps the writes (in memory of the submission slot, until the slot is reused) and returns
// the address of that record as a placeholder handle, with an MK8R_OP_SET command in the stream. The worker replaying
// the segment allocates the set from a descriptor pool of its own (per slot and worker, reset with the slot), writes it
// and binds it: binds name placeholders by position (mask), and the worker substitutes the set it made. A placeholder
// reaching a bind outside its segment (or outside the stream) gets a set made on this thread there and then, from the
// kept writes. Placeholders are recognised among the last 64 this thread made (a draw binds its sets right after
// making them); any other handle is a real one.
#define MK8R_OP_SET 200
#define MK8R_OP_BINDSETS 201
typedef struct { uint32_t binding, type; union { VkDescriptorImageInfo ii; VkDescriptorBufferInfo bi; }; } Mk8rWrite;
typedef struct { VkDescriptorSetLayout layout; uint64_t serial; VkDescriptorSet real; uint32_t n, pad; Mk8rWrite w[]; } Mk8rSet;
typedef struct { VkPipelineBindPoint bp; VkPipelineLayout layout; uint32_t first, count, ndyn, mask; const VkDescriptorSet *sets;
                 const uint32_t *dyn; } Mk8rBindSets;
static int mk8r_defer = -1;
static Mk8rBlk *mk8r_set_first[SUBS], *mk8r_set_last[SUBS];
static Mk8rSet *mk8r_vring[64];
static unsigned mk8r_vnext;
static VkDescriptorPool mk8r_dpool[SUBS][MK8R_W + 1][32];
static int mk8r_ndpool[SUBS][MK8R_W + 1], mk8r_curdpool[SUBS][MK8R_W + 1];

static bool mk8r_defer_sets(void) {
    if (mk8r_state <= 0) return false;
    if (mk8r_defer < 0) {
        const char *v = getenv("MK8_DEFER_SETS");
        mk8r_defer = v ? strcmp(v, "0") != 0 : 1;
        LOG("[mk8] descriptor sets made by the recording threads: %s\n", mk8r_defer ? "on" : "off");
    }
    return mk8r_defer && mk8r_cur && !mk8r_cur->direct;
}
static void *mk8r_set_mem(int slot, size_t size) {
    size = (size + 15) & ~(size_t)15;
    Mk8rBlk *b = mk8r_set_last[slot];
    if (!b || b->used + size > MK8R_BLK) {
        Mk8rBlk *n = mk8r_blk_new();
        if (b) b->next = n; else mk8r_set_first[slot] = n;
        mk8r_set_last[slot] = b = n;
    }
    void *p = b->data + b->used;
    b->used += (uint32_t)size;
    return p;
}
static void mk8r_set_write(VkDescriptorSet ds, const Mk8rSet *s) {
    VkWriteDescriptorSet w[MK8R_MAXW];
    for (uint32_t i = 0; i < s->n; i++) {
        const Mk8rWrite *x = &s->w[i];
        bool image = x->type == VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER || x->type == VK_DESCRIPTOR_TYPE_SAMPLED_IMAGE ||
                     x->type == VK_DESCRIPTOR_TYPE_SAMPLER || x->type == VK_DESCRIPTOR_TYPE_STORAGE_IMAGE;
        w[i] = (VkWriteDescriptorSet){.sType = VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET, .dstSet = ds, .dstBinding = x->binding,
                                      .descriptorCount = 1, .descriptorType = (VkDescriptorType)x->type,
                                      .pImageInfo = image ? &x->ii : NULL, .pBufferInfo = image ? NULL : &x->bi};
    }
    if (s->n) vkUpdateDescriptorSets(g_vk.dev, s->n, w, 0, NULL);
}
// stage_set, deferring: the writes kept, a placeholder returned (made here when no stream segment is open now).
static VkDescriptorSet mk8r_set_defer(VkDescriptorSetLayout layout, VkWriteDescriptorSet *w, int n) {
    if (!(mk8r_state > 0 && mk8r_cur && !mk8r_cur->direct) || n > MK8R_MAXW) {
        VkDescriptorSet ds = vk_alloc_set(layout);
        for (int i = 0; i < n; i++) w[i].dstSet = ds;
        if (n) vkUpdateDescriptorSets(g_vk.dev, (uint32_t)n, w, 0, NULL);
        return ds;
    }
    Mk8rSet *s = mk8r_set_mem(mk8r_cur->slot, sizeof *s + (size_t)n * sizeof s->w[0]);
    s->layout = layout;
    s->serial = mk8r_cur->serial;
    s->real = VK_NULL_HANDLE;
    s->n = (uint32_t)n;
    for (int i = 0; i < n; i++) {
        if (w[i].descriptorCount != 1) FATAL("[mk8] deferred descriptor set: %u descriptors in one write\n", w[i].descriptorCount);
        s->w[i].binding = w[i].dstBinding;
        s->w[i].type = (uint32_t)w[i].descriptorType;
        if (w[i].pImageInfo) s->w[i].ii = *w[i].pImageInfo;
        else if (w[i].pBufferInfo) s->w[i].bi = *w[i].pBufferInfo;
        else FATAL("[mk8] deferred descriptor set: a write without image or buffer\n");
    }
    *(Mk8rSet **)mk8r_alloc(MK8R_OP_SET, sizeof(Mk8rSet *)) = s;
    mk8r_vring[mk8r_vnext++ & 63] = s;
    mk8r_stat_deferred++;
    return (VkDescriptorSet)(uintptr_t)s;
}
static Mk8rSet *mk8r_placeholder(VkDescriptorSet ds) {
    if (!ds) return NULL;
    for (unsigned i = 0; i < 64; i++) {
        Mk8rSet *s = mk8r_vring[(mk8r_vnext - 1 - i) & 63];
        if (s && (VkDescriptorSet)(uintptr_t)s == ds) return s;
    }
    return NULL;
}
static VkDescriptorSet mk8r_set_here(const Mk8rSet *s) {  // (this thread, the current submission's pools)
    VkDescriptorSet ds = vk_alloc_set(s->layout);
    mk8r_set_write(ds, s);
    mk8r_stat_made_here++;
    return ds;
}
// Replay of MK8R_OP_SET on worker w.
static void mk8r_set_make(Mk8rSet *s, int slot, int w) {
    VkDescriptorSet ds = VK_NULL_HANDLE;
    for (;;) {
        int c = mk8r_curdpool[slot][w];
        if (c == mk8r_ndpool[slot][w]) {
            if (c == 32) FATAL("[mk8] deferred descriptor sets: pools exhausted\n");
            VkDescriptorPoolSize sizes[5] = {{VK_DESCRIPTOR_TYPE_UNIFORM_BUFFER, 8192}, {VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, 2048},
                                             {VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER, 8192},
                                             {VK_DESCRIPTOR_TYPE_SAMPLED_IMAGE, 256}, {VK_DESCRIPTOR_TYPE_SAMPLER, 256}};
            VkDescriptorPoolCreateInfo ci = {.sType = VK_STRUCTURE_TYPE_DESCRIPTOR_POOL_CREATE_INFO, .maxSets = 1024,
                                             .poolSizeCount = 5, .pPoolSizes = sizes};
            VK_CHECK(vkCreateDescriptorPool(g_vk.dev, &ci, NULL, &mk8r_dpool[slot][w][c]));
            mk8r_ndpool[slot][w] = c + 1;
        }
        VkDescriptorSetAllocateInfo ai = {.sType = VK_STRUCTURE_TYPE_DESCRIPTOR_SET_ALLOCATE_INFO,
                                          .descriptorPool = mk8r_dpool[slot][w][c], .descriptorSetCount = 1, .pSetLayouts = &s->layout};
        if (vkAllocateDescriptorSets(g_vk.dev, &ai, &ds) == VK_SUCCESS) break;
        mk8r_curdpool[slot][w] = c + 1;
    }
    mk8r_set_write(ds, s);
    s->real = ds;
}
static void mk8r_sets_slot_reset(int slot) {
    mk8r_blk_free(mk8r_set_first[slot]);
    mk8r_set_first[slot] = mk8r_set_last[slot] = NULL;
    for (int w = 0; w <= MK8R_W; w++) {
        for (int i = 0; i < mk8r_ndpool[slot][w] && i <= mk8r_curdpool[slot][w]; i++)
            VK_CHECK(vkResetDescriptorPool(g_vk.dev, mk8r_dpool[slot][w][i], 0));
        mk8r_curdpool[slot][w] = 0;
    }
}
// vkCmdBindDescriptorSets (vk.h maps it here, like the generated wrappers).
void mk8r_vkCmdBindDescriptorSets(VkCommandBuffer cb, VkPipelineBindPoint a0, VkPipelineLayout a1, uint32_t a2, uint32_t a3,
                                  const VkDescriptorSet *a4, uint32_t a5, const uint32_t *a6) {
    if (!mk8r_streamed(&cb)) {
        VkDescriptorSet here[32];
        const VkDescriptorSet *sets = a4;
        if (mk8r_vnext && a3 <= 32) {
            for (uint32_t i = 0; i < a3; i++) {
                Mk8rSet *s = mk8r_placeholder(a4[i]);
                here[i] = s ? mk8r_set_here(s) : a4[i];
            }
            sets = here;
        }
        (vkCmdBindDescriptorSets)(cb, a0, a1, a2, a3, sets, a5, a6);
        return;
    }
    Mk8rBindSets *r = mk8r_alloc(MK8R_OP_BINDSETS, sizeof *r);
    r->bp = a0; r->layout = a1; r->first = a2; r->count = a3; r->ndyn = a5; r->mask = 0;
    VkDescriptorSet *sets = (VkDescriptorSet *)mk8r_copy(a4, (size_t)a3 * sizeof *a4);
    r->sets = sets;
    r->dyn = mk8r_copy(a6, (size_t)a5 * sizeof *a6);
    for (uint32_t i = 0; i < a3 && mk8r_vnext; i++) {
        Mk8rSet *s = mk8r_placeholder(a4[i]);
        if (!s) continue;
        if (s->serial == mk8r_cur->serial && i < 32) r->mask |= 1u << i;  // (made by the worker replaying this segment)
        else sets[i] = mk8r_set_here(s);
    }
}
static void mk8r_replay_bindsets(VkCommandBuffer cb, const Mk8rBindSets *r) {
    VkDescriptorSet sets[32];
    const VkDescriptorSet *use = r->sets;
    if (r->mask) {
        if (r->count > 32) FATAL("[mk8] deferred descriptor sets: %u sets in one bind\n", r->count);
        for (uint32_t i = 0; i < r->count; i++)
            sets[i] = r->mask >> i & 1 ? ((const Mk8rSet *)(uintptr_t)r->sets[i])->real : r->sets[i];
        use = sets;
    }
    (vkCmdBindDescriptorSets)(cb, r->bp, r->layout, r->first, r->count, use, r->ndyn, r->dyn);
}

// @GENERATED@

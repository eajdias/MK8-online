"""Skip an empty submission instead of paying a vkQueueSubmit2 for it (opt-in: MK8_SKIP_EMPTY=1).

The consensus found 5,696 zero-draw/zero-pass submits in 5,594 frames (~28% of submit time). A submission is
skippable only when it carries no semaphores (the frame-end WSI one does), no upload command buffer (texture/vertex
copies), no profiling timestamp, and no draw, pass or dispatch has been recorded since the previous submission.
The command buffer is left open, so the next submit carries its bookkeeping (counter query resets, gp marks) in order.

Waiters can never park on a skipped number: skipping leaves submit_seq untouched, so every named fence is still
covered by a later real submit; and the skip broadcasts mk8_seq_cond with mk8_seq_recording cleared, so a SyncWait
parked on this empty slot falls through to a flush (whose own submit skips again and whose wait is a no-op).
Default off until boot probes + GP validate it: MK8_SKIP_EMPTY=1 enables.
"""

from pathlib import Path

GLOBALS_OLD = "static uint64_t stat_draws, stat_skipped, stat_passes, stat_dispatches, stat_wait_ns, stat_flushes, stat_feedback_copies;\n"
GLOBALS_NEW = (
    GLOBALS_OLD
    + "static uint64_t mk8_last_draws, mk8_last_passes, mk8_last_dispatches;  // MK8 (toolchain/skip_empty.py)\n"
)

SKIP_OLD = """    VkCommandBufferSubmitInfo cbs[2];
    int n = 0;
    vc_flush();
"""
SKIP_NEW = """    VkCommandBufferSubmitInfo cbs[2];
    int n = 0;
    vc_flush();
    if (!wait && !signal && !extra && !s->upload_begun &&  // (a merged profiling timestamp stays in the CB)
        stat_draws == mk8_last_draws && stat_passes == mk8_last_passes &&
        stat_dispatches == mk8_last_dispatches) {  // MK8 (toolchain/skip_empty.py)
        static int on = -1;
        if (on < 0) { const char *e = getenv("MK8_SKIP_EMPTY"); on = e && atoi(e) != 0; }
        if (on) {
            // Empty slot: keep it open for the next submit and wake any parked SyncWait (nothing to wait for;
            // its fall-through flush submits nothing and waits on the last real submit, a no-op when caught up).
            pthread_mutex_lock(&seq_lock);
            mk8_seq_recording = false;
            pthread_cond_broadcast(&mk8_seq_cond);
            pthread_mutex_unlock(&seq_lock);
            return;
        }
    }
"""

UPDATE_OLD = """    cur_sub = (cur_sub + 1) % SUBS;
    stat_flushes++;
"""
UPDATE_NEW = """    mk8_last_draws = stat_draws;  // MK8 (toolchain/skip_empty.py)
    mk8_last_passes = stat_passes;
    mk8_last_dispatches = stat_dispatches;
    cur_sub = (cur_sub + 1) % SUBS;
    stat_flushes++;
"""


def replace(text, old, new, what):
    if text.count(old) != 1:
        raise ValueError("skip empty boundary changed: " + what)
    return text.replace(old, new, 1)


def prepare(runtime: Path):
    ex = runtime / "nvn/vulkan/exec.c"
    text = ex.read_text(encoding="utf-8")
    if "mk8_last_dispatches" in text:
        return
    if "mk8_seq_recording" not in text:
        raise ValueError(
            "skip empty needs gpu_sync applied first: mk8_seq_recording missing"
        )
    text = replace(text, GLOBALS_OLD, GLOBALS_NEW, "stat counters")
    text = replace(text, SKIP_OLD, SKIP_NEW, "vk_submit_extra head")
    text = replace(text, UPDATE_OLD, UPDATE_NEW, "submit_seq advance")
    ex.write_text(text, encoding="utf-8")

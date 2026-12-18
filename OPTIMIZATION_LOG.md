# 4P optimization log

Machine: Arch Linux, i7-2600 (4C/8T), Radeon RX 580 2048SP (RADV/Mesa), 23 GiB RAM.
Tree: `fix-chore` (0.8.0) + local branch `perf/skip-empty` (skip_empty wiring, host `-O3`).

## Benchmark recipe (4P Gu_FirstCircuit)

```
P1=$(./local/python/bin/python scripts/input-capture.py local/race-grand-prix-wpvqi4_3/game.log)
HOLD=$(./local/python/bin/python -c "print(','.join(f'{s}:A:119' for s in range(1900,15500,120)))")
./local/python/bin/python scripts/test-race.py grand-prix --input "$P1" \
  --env LARECOMP_INPUT2="$HOLD" --env LARECOMP_INPUT3="$HOLD" --env LARECOMP_INPUT4="$HOLD" \
  --last-frame 16000 --timeout 1200 --cache-from local/race-grand-prix-3en3ghui/data/cache \
  --env MK8_COMPUTE_SUBMIT=0 --env MK8_OCCL_STALE=1 --env MK8_ASYNC_AHEAD=4 \
  --env MK8_PIPELINE_WARM=1 --env MANGOHUD=0 --env DISABLE_MANGOHUD=1 [extra flags]
```

- 4 players with no physical gamepad (`[hid] controller support (players 4..4): 4 player(s)`).
- Fixture ini `local/user-no-mii/mk8d.ini` temporarily set to `split_screen_60fps = 0` + `frame_skipping = 1`
  (backup and SHA-256 verified restore; original SHA-256 `05404250add8...`).
- Metric: `[mk8:perf] course Gu_FirstCircuit` average FPS / game speed / 1% low.

## Results (Gu_FirstCircuit)

| Config | FPS | Game speed | 1% low |
|---|---|---|---|
| baseline (no extra flags) | 56.1 | 93% | 38 |
| `MK8_PARALLEL_RECORD=1` (3 workers, default) | 59.1 | 98% | 47 |
| + `MK8_RECORD_THREADS=4` | 59.0 | 98% | 43 |
| + `MK8_PREFETCH_THREAD=1` | 57.0 | 95% | 31 |
| host `-O3` (was `-O2`), two runs | 59.3-59.5 | 99% | 49 |
| + `MK8_RECORD_SEG=96` | 59.4 | 99% | 49 |
| + `MK8_PIPE_NOWAIT=1` | 59.3 | 99% | 49 |
| + `MK8_GMEM_MB=2048` | 49.0 | 82% | 39 |
| + `MK8_ASYNC_AHEAD=8` | 59.4 | 99% | 49 |
| + `MK8_SUBMIT_THREAD=0` | 59.4 | 99% | 49 |
| host `-O3 -flto` | 59.2 | 99% | 49 |
| host `-O3` + PGO (`-fprofile-use`) | 59.1 | 99% | 49 |
| `MK8_SKIP_EMPTY=1` (on the `-O2` host) | 56.1 | 93% | 38 |
| `MK8_PAR_EXEC=4` + `MK8_PX_RUN=1` | crash (device lost) | - | - |

## Kept

- **`MK8_PARALLEL_RECORD=1`** (runtime/mk8/graphics/parallel_record.inc): records Vulkan commands on 3 worker
  threads plus a submission thread instead of the translation thread. The 4P profile was CPU-bound in the draw
  path (draw CPU 234 s vs GPU 58 s over the profiled session). +3 FPS, 1% low 38 -> 47.
- **Host compiled at `-O3`** (`toolchain/host.py`): small but consistent gain over `-O2` in two runs
  (59.3-59.5 vs 59.1 FPS, 1% low 49 vs 47). Portable: no ISA change.
- **THP for the guest window** (`madvise(MADV_HUGEPAGE)` after `plat_reserve_guest`): 59.5 and 59.6 FPS at
  100% game speed, 1% low 51 in two runs (59.3-59.5 FPS, 99%, 1% low 49 before). `smaps` shows
  `AnonHugePages` in use; the 12.8 GB window is the hot address space of the draw path.

## Rejected / no gain (do not retry without new evidence)

- **`MK8_SKIP_EMPTY=1`**: neutral (56.1 vs 56.1, identical flush counts). The 4P GP path has no empty
  submissions to skip: each submit either carries ~1900 draws or the frame-end WSI semaphores (`[submit]` profile).
- **`MK8_RECORD_THREADS=4`**: 59.0 FPS, 1% low 43. 3 workers + main + submit thread already saturate 4 cores.
- **`MK8_PREFETCH_THREAD=1`**: 57.0 FPS / 95%, 1% low 31. Competes for the same cores; worse.
- **`MK8_RECORD_SEG=96`**: 59.4 FPS, 1% low 49. Within noise of the default 48-draw segments.
- **`MK8_PIPE_NOWAIT=1`**: 59.3 FPS, 1% low 49; only the worst frame improved (173 ms vs 182-186 ms), average
  unchanged. Its documented failure mode (HUD over a black scene until the next launch) is not worth that.
- **`MK8_GMEM_MB=2048`**: 49.0 FPS / 82%, 1% low 39 - clear regression (the heap import took 640 ms vs 223 ms).
  Keep the 1024 MB default.
- **`MK8_ASYNC_AHEAD=8`**: 59.4 FPS / 99%, identical to 4. Keep 4 (less input latency for the same result).
- **`MK8_SUBMIT_THREAD=0`**: 59.4 FPS / 99%, identical to the default submit thread. Keep the default (on).
- **Host `-flto`**: 59.2 FPS / 99%, 1% low 49; the session was worse (58.9, 0.1% low 10, 47 frames
  over 33 ms vs 30-33). No gain, revert to plain `-O3`.
- **Host PGO** (`-fprofile-generate` session, `llvm-profdata merge`, `-fprofile-use`): 59.1 FPS / 99%,
  1% low 49, session 59.0 / 98% with a worse tail (0.1% low 9, 15 frames over 100 ms). The profile cost
  does not pay off at the vblank cap; the 1.75 MB profdata would also need a policy for distribution.
- **`MK8_RECORD_THREADS=2`**: 59.3 FPS / 99%, 1% low 49 - same as the default 3 on 4 cores.
- **`nice(10)` on the record workers and the submitter**: neutral in two runs (59.2 and 59.4 FPS, 1% low
  49 and 47); reverted.
- **`MK8_SHADER_WAIT_MS=2` + `MK8_SHADER_BURST_WAIT_MS=8`**: 59.3 FPS, 1% low 49, entry hitches unchanged.
- **`LARECOMP_VK_PRESENT=fifo_relaxed`**: invalid value (`relaxed` is the accepted one); it fell back to
  FIFO and the whole session stayed in the menu at 19.8 FPS / 33% (818 s). Discarded: the current mode
  is mailbox and `present ahead` measured 0 ms.
- **CPU affinity** (frame thread on CPU 0, record workers on CPUs 1-3): neutral in two runs (59.5 and
  59.6 FPS, 1% low 51 both), the same as THP alone; reverted.

## Diagnostics (2026-12-17, `MK8_GAME_WAITS=1 LARECOMP_LOG_PACE=1`, window 12000)

- Race window 3600-11996: p50 16.68, p95 18.82, p99 21.76, max 36.9 ms; >17.5 ms 1405, >20 ms 216,
  >25 ms 10, >33 ms 2.
- SyncWait ~229 ms per 2 s window, almost all attributed to GPU waits; translation waits 0 most windows;
  **present ahead 0 ms in every window**. With a 16.68 ms period and the GPU ~14% busy, that wait is
  vsync pacing, not a GPU bottleneck.
- pace busy: p50 16.68, p95 18.46, p99 21.58 - the lows are frames that overrun 16.67 ms by CPU jitter.
- **`MK8_PAR_EXEC=4` + `MK8_PX_RUN=1`**: `sr failed: -4` (VK_ERROR_DEVICE_LOST) at menu boot after 51 s
  (session `local/race-grand-prix-8j50m46y`). Same risk class as the parked G1 push descriptors. A conservative
  retry (K=2, `MK8_PX_GROUPS=1`) is possible but risks the GPU again.
- **`frame_skipping = 2`**: not a thing; the setting is boolean and only `"1"` enables it (`settings.c`).

## Open ideas

- Make parallel recording the default for split-screen 3-4P: `mk8r_on()` only enables it with
  `MK8_EIGHT_PLAYERS`. Needs a player-count probe and 2P/3P validation.
- Force a lower view cadence than the adaptive frame skipping (`interval * 2` always) to test the last ~1%.

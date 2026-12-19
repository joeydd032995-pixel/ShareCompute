# ShareCompute — project context


## Current objective: laptop + Android + native iPhone compute

The operator has a 4 GB laptop, an 8 GB Android phone, an 8 GB iPhone, and no owned
Mac. The active goal is **one model split across all three native compute workers**.
The earlier two-PC-only direction and the claim that no owned Mac prevents building
an iOS app are superseded. GitHub-hosted macOS builds the new standalone iOS worker;
Windows/Linux signing and sideloading remain an operator setup step.

The implementation uses a pinned llama.cpp CPU runtime, disjoint layer placement,
per-worker RPC buffer budgets, authenticated TLS reverse tunnels, and a bounded
subprocess that discards failed generations. Linux loopback computation and platform CI pass, and
**the physical-device runs recorded here passed**: on 2026-10-07 the operator's Windows laptop,
Android phone and iPhone produced a PASS report with baseline-identical tokens on a 0.5B model (F37,
`docs/evidence/physical-three-device/`); on 2026-10-08 a back-to-back pair exercised the phones'
weight cache (F39, `docs/evidence/physical-weight-cache/`); and on 2026-10-10 the same three devices
ran a **3B Q8_0 model that no single worker budget could hold** — 3,209 MiB pooled against a
2,048 MiB largest budget — twice, with tokens equal to the pinned reference (F43,
`docs/evidence/physical-3b-capacity/`); and on 2026-10-11 the same 3B test ran twice more on the
**F44 logging build**, the first physical runs whose reports name the commit every component was
built from — all five on one commit, `complete: true` — cutting wall clock 556.7 s to 165.6 s warm
and the phones' upload 98.7% (F45, `docs/evidence/physical-f45-logging/`). **Not every attempt has
passed:** a 3B attempt before those failed with an iPhone heartbeat timeout. No log of it was
captured, but PR #34 both introduced that model and moved the checksum upstream of the failure
check, and the operator replaced the kit and could not reproduce it (F42 addendum). **F45 measured
the mechanism on the same laptop:** the 3B checksum takes 25.7 s at 134 MiB/s against a 10 s
heartbeat limit, 2.6× over, reproduced twice — so the cause is no longer arithmetic, though the
original occurrence stays unobservable. Those are 16-token runs of one prompt. Nothing here claims a
single shared 20 GB address space, a model larger than the three devices together, or hardware
failure handling.
**Speed goal (2026-10-22):** the operator now wants **10-20 tokens/s**; the split runs at about 1.2-1.4 on the 3B Q8_0 model. [F52](findings.md) puts that out of reach for this model (a layer split of it tops out near 3-5 tok/s with no network, derived) and ranks the cheap levers in [`reports/ShareCompute speed improvement avenues.md`](reports/ShareCompute%20speed%20improvement%20avenues.md); [F53](findings.md) measured the quality cost of smaller and MoE models on CPU, and [F54](findings.md) added Coder 1.5B Q8_0 and Qwen2.5-3B Q4_K_M to the test kit for a physical run. **None of it has run on a device yet.**

See [the three-device setup and proof guide](docs/THREE-DEVICE-MODEL-SPLIT.md).
`Sources/ShareComputeCore` remains unchanged and dependency-free. Historical MLX and
simulation work below remains useful context, but does not meet this objective by itself.


Read this before doing anything. It exists so you do not have to re-derive facts that were
expensive to establish, and so you do not repeat mistakes this project has already made.

## What this is

Elastic ring membership for [infer-ring](Apps/InferRing/README.md), following the *Distributed
Heterogeneous Inference Framework* specification.

infer-ring is **N1k1tung's** open-source app — **theirs, not this project's** — shipped by them to
the App Store as `id6757767558`, and vendored into this repository under `Apps/InferRing/`. The
bundle identifiers are `com.n1k1tung.*` and the `DEVELOPMENT_TEAM` values in `project.pbxproj` are
theirs, so **nothing here can be signed or distributed by this project without its own Apple
Developer account and bundle IDs.** Do not infer from the App Store listing that such an account
exists — that mistake has already been made once. It pools RAM across iOS and macOS
devices to run models too large for one machine, using MLX pipeline/tensor parallelism over a
Bonjour-discovered LAN ring. The original failure this project attacks: **one node disappearing
wedged the entire ring indefinitely**, with no detection and no diagnostic.

## Current state

| Piece | Status |
|---|---|
| `ShareComputeCore` — epochs, leases, node state machine, stage planner, watchdog | merged, 67 tests passing |
| Apple adapter — drain-on-background, heartbeats, generation watchdog | compiles in macOS + iOS CI, **never run** |
| Xcode wiring of `ShareComputeCore` as a local package | builds in CI |
| Milestone 2 Stage 1 — MLX ring fails instead of hanging | patch compiles as part of MLX on Apple; harness passes; **never executed** |
| Milestone 2 Stage 2 — group teardown (`finalize()` across mlx, mlx-c, mlx-swift) | 4 patches, compile and **link** on Apple; harness passes; **never executed** |
| Milestone 2 Stage 3 — epoch re-formation in the app | code complete, compiles behind `MLX_HAS_FINALIZE`, **never run** |
| The five patches landed on the forks, project repointed | **both Xcode jobs green** — the patched MLX builds end to end |
| Portable path — llama.cpp RPC, **executed** on Linux | topology works; a dead peer aborts uncatchably in ~350 ms (F25); transport halves prompt processing on loopback (F27) |
| Phase 4.2 on the portable path — `ggml-org/llama.cpp#26724` | **built and executed against a matched control (F33)**: abort gone, 5/5 → 0/5. Not adopted yet; two gaps remain |
| Re-formation on the portable path | **executed and refuted (F35)** — a restarted peer gets zero connections from a surviving `llama-server`; the endpoint is dead for the process's life. `/health` still reports ok |
| Three-device native split: laptop + Android + iPhone over llama.cpp RPC and pinned TLS | **passed on the operator's physical devices (F37)**; Linux loopback (F36); CI builds and self-tests every platform |
| Test kit: Windows/Linux launcher, Android APK with foreground service, iOS app with QR | builds in CI; used for the F37 run. Join and disconnect failures now name their cause (PR #26) |
| Weight cache on the phones (`llama-cache.patch`: 1 MiB threshold, atomic writes, every hit hash-checked) | **executed on loopback (F38)**: warm runs send the phone workers ~26 MB instead of ~341 MB; a damaged file is rejected and resent, while a matched control without the check produced fluent wrong output. **Run on the physical phones (F39)**: a second run sent the phones 24.4 MiB instead of 325.0 MiB (−92.5%), every cached byte hit, none rejected, tokens equal to the baseline. The damaged-file path has not run on hardware |
| 3B capacity test (Qwen2.5-3B **Q8_0**; the Q4 file fits the Android budget alone, F40) | **passed on the operator's physical devices (F43)**, twice: 3,209.1 MiB pooled against a 2,048 MiB largest budget, every worker inside its own, tokens equal to the pinned reference. Allocations and cold byte counts are **byte-identical to the loopback rehearsal** (F40), and the cache cut the phones' upload 98.7% (2,582 MiB to 33 MiB) and wall time 71% (492 s to 141 s). About 1.2–1.4 tok/s; warm compute was not faster. **F45 narrowed the unexplained non-compute time** to transfer and cached-weight reading served to one phone at a time, but 20–32% of it is still unattributed (F46 located and partly explained it). `split_generation` now carries per-node `upload:*` and `cache:*` child spans (F47), which **ran on the physical devices and matched the phones' own logs (F48)**; the warm run's 140 s is 98 s of one-at-a-time loading, 21 s of it the laptop's own uncached weights, then 29 s of prefill before the laptop's first graph finishes, ahead of any phone. No laptop-alone comparison was attempted |
| Build provenance and run measurement on hardware (F44 code, F45 runs) | **passed on the operator's physical devices twice (F45)**, cold and warm. All five components — coordinator, probe, three workers — reported one commit, `complete: true`, so a physical run can finally name its build. `unaccounted_ms` 0.2% and 0.1% — which means the phases tile the run, **not** that the time inside the biggest phase is explained; 96.9 s cold and 32.1 s warm remain unattributed. It also measured what was previously inferred: the 3B checksum runs 2.6× over the 10 s heartbeat limit on this laptop, and the laptop's free RAM bottomed at **89.2 MiB of 3,973**. That floor tracks what a run allocates and its starting state, not its duration — the warm run consumed *more* (1,631 MiB vs 928) from a higher start. **New: the two phones are loaded strictly one after the other** (0.4 s and 0.0 s overlap), which is now the largest identified saving in the cold path — compute is only 5.5% of it. **F46 found the cause by reading the pinned source**: the loader walks one endpoint at a time through a blocking call, in endpoint-name order, so it is upstream structure and not fixable from the kit; the async upload already in ggml-rpc still blocks on each hash check of a cacheable weight, so the warm run would not gain everything from the obvious fix (how much it would gain is unknown). Nothing was run, and whether the phones' links are independent is unknown. F46 also located most of F45's unattributed time in the interval before the first phone commit, and about 54 s of that cold interval is plausibly the first 330 MB tensor's transfer at the iPhone's own 6.1 MB/s (the remaining ~40 s is unexplained; the phones' last cache records can trail the last commit by 2-10 s). **F47 (loopback, 4 cold runs and 1 warm): the nodes are uploaded to in endpoint-name order, not join order**, which supports F46's mechanism on a case the physical runs could not test. **F48 (physical, 2026-10-11) corrects F46: the laptop's own load is 21 s, not about 4 s**, because its weights go through the relay and its worker has no cache; it also found the 28.9 s prefill ends 29 s after the last weight with the laptop's first graph finishing, ahead of any phone (they are downstream); whether that is waiting or computing is not established, so F45's "compute" mixes steady-state decode with an unexplained prefill excess. The cold run has phone logs only; the operator did not save its laptop report |
| More than three devices, and tensor split over RPC (F49) | **loopback only, nothing on a device.** The native split runs with 4 to **15** RPC endpoints and tokens equal to the reference (16 aborts at `ggml-backend.cpp:1856`: the client's CPU backend takes one of 16 scheduler slots); 3B Q8_0 across six workers matched `reference-capacity.json`. The only native line that stops it is `probe.cpp:31` (`<= 3`); everything else fixed to three names is in `split_cluster.py`, the launcher and the two phone apps. **Tensor split** (`LLAMA_SPLIT_MODE_TENSOR`) runs over our RPC workers with equal tokens, but needs about 146 round trips per token per link against about 1, and is 2.1-2.8x slower on loopback (5.6-11x on a worker's emulated Wi-Fi link): RPC has no device-to-device path, so every exchange passes through the laptop. More devices add memory, not speed. The Android app reports 3,472 MiB visible. Nothing implemented; whether anything holds over Wi-Fi, through the relay, or across x86 and ARM is unknown |
| Parallel loading across RPC endpoints (F50) | **research only; nothing built or run.** No merged upstream change does it. PR #20062 (closed unmerged) replaces the serial context loop F46 found (`llama-model.cpp:1937`) with a thread per context and does not apply to the pin; PR #26291 (open) parallelizes client-side hashing and applies cleanly, covering 89% of the 3B model's RPC bytes. The Turboload fork (`luxemque/llama.cpp`, `parallel-rpc-loading`) is CUDA-centric, on RPC protocol 4.1 against our 7.0, needs a local model copy at the same path and has no integrity check visible. F46's "not fixable from the kit" holds for configuration only; a small carried patch could change it. Where the phones' 36 s phases go is unmeasured, so no candidate is ranked yet |
| Loading the endpoints at the same time (F51) | **built and run on loopback, not on a device.** `llama-parallel-load.patch` is the third carried patch: one loader thread per remote endpoint, on by default in the probe, off with `SC_PARALLEL_LOAD=0`. On the 3B model the full gate's split_generation went from about 49 s to about 34 s (-31%) with tokens equal to the pinned reference; a ThreadSanitizer build is clean and a negative control (a plain `size_done`) is caught. Inside the load, 68-78% was the laptop waiting on the workers (warm: each worker re-hashing its cache file on every hit, F38), 10-16% hashing on the laptop. CI builds it on Linux, Windows, Android and both iOS targets and runs `verify_parallel_load.py` on Linux and Windows (F51 addendum). Whether the phones' links overlap, and the gain on the physical devices, are unverified |
| Speed-up plan tested against the measurements (F52) | **research and arithmetic, nothing built or run on a device.** Per-token layer-split traffic is 92.7% F32 logits (0.608 MB) and 6.2% activations (about 8 KB a hop), so Q8_0 activation quantization saves about 3.5 ms where removing the logits return could save about 101 ms (backend sampling, in the pin, never run over RPC). The network explains only 29-41% of the loopback-to-physical gap, a **3B Q8_0 layer split tops out near 3-5 tok/s (derived)**, and the operator's 10-20 tok/s target needs a different, smaller model. Cheap unmeasured suspects: the phone builds log no ARM dotprod/i8mm and `native/split/CMakeLists.txt` forces x86 AVX off. Report: `reports/ShareCompute speed improvement avenues.md`; notes: `research_notes/ShareCompute speed improvement avenues/` |
| Quality of smaller and MoE models on CPU (F53) | **measured in a Linux container, not on a device** (`docs/evidence/f53-model-quality/`). 3B Q4_K_M is +3.8% perplexity against Q8_0; OLMoE matches the 3B on MMLU and HellaSwag but passes 29-33% of a 55-problem HumanEval subset against 58%; Coder 1.5B reaches 72.7% with a chat template. Small samples (about ±6.7 points on code), MMLU is zero-shot likelihood so only comparable between models. A `-march=native` build gave garbage from one file; use explicit instruction sets |
| Coder 1.5B Q8_0 and 3B Q4_K_M kit profiles (F54) | **loopback only, not on a device.** Two pinned profiles with Linux-recorded references; a three-worker loopback split of each passes with equal tokens (about 4 and 2.2 tok/s decode with no network). Neither is a capacity result. Built into the `ShareCompute-Windows` kit by CI (run 39830868791); `docs/evidence/f54-speed-model-profiles/` |
| Coder 1.5B Q8_0 on the physical devices (F55) | **passed on the operator's devices, twice** (`docs/evidence/physical-f55-coder/`): equal tokens, but decode only **1.5-1.6 tok/s**, 2.6-2.7x slower than its own loopback floor (3.9 s for 16 tokens) and only about 15-25% faster per token than the 3B, so shrinking the model does not reach 10-20 tok/s. First physical run with the phones loaded **at the same time** (189.5 s cold overlap); the saving from it is unmeasured. One prompt, 16 tokens, no repeat; the per-token cost is not split into causes |
| Backend sampling, AVX2 and per-node timing (F56) | **loopback only, nothing on a device.** The pinned backend sampler still returns the 0.608 MB logits row and adds a fetch; a probe-side sampler (`sc-drop-logits`) takes the last link to 0.000 MB a token with equal tokens (opt-in, `SC_BACKEND_SAMPLING=1`). An AVX2 build made every x86 stage about 2.8x faster with equal tokens; it is not shipped and the phones are ARM; the laptop's A9-9420e reports AVX2 (F57), so it would run there, gain unmeasured. `llama-timing.patch` (fourth carried patch) plus heartbeat and coordinator changes put per-node compute, per-token times and kernel RTT in `report.json` `node_timing`. `docs/evidence/f56-speed-levers-loopback/` |
| First physical CPU reports, and ARM dotprod/i8mm phone variants (F57, F58) | **reports from the devices; variants built, not installed.** Both Coder 1.5B runs PASS at about 1.5 tok/s. The laptop (A9-9420e) reports AVX2, FMA and F16C but the kit uses none; the Android phone reports dotprod and the iPhone dotprod plus i8mm, both built for plain NEON. CI's `android-arm` and `ios-arm` jobs build opt-in variants (`split-android-apk-dotprod`, `split-ios-ipa-i8mm`) and `check_split_arm_kernels.py` proves the instructions are in them and absent from the baseline. No variant has run on a phone, so speed and token equality are unknown. `docs/evidence/physical-f57-cpu-report/` |
| Backend sampling, AVX2 and per-node timing (F56) | **loopback only, nothing on a device.** The pinned backend sampler still returns the 0.608 MB logits row and adds a fetch; a probe-side sampler (`sc-drop-logits`) takes the last link to 0.000 MB a token with equal tokens (opt-in, `SC_BACKEND_SAMPLING=1`). An AVX2 build made every x86 stage about 2.8x faster with equal tokens; it is not shipped, the phones are ARM, and whether the operator's laptop has AVX2 is unknown. `llama-timing.patch` (fourth carried patch) plus heartbeat and coordinator changes put per-node compute, per-token times and kernel RTT in `report.json` `node_timing`. `docs/evidence/f56-speed-levers-loopback/` |
| All-device log bundle at the end of every run | **built; the laptop and iOS-simulator halves run in CI, nothing on a device.** After `report.json` is final, the coordinator asks each connected worker for its own log over a new solicited `logs` connection (pinned TLS, node token), then sends each one `split_cluster.bundle_logs`'s ZIP: report, events, laptop logs and `devices/<node>/`. Downloadable from the dashboard (**Download all logs**), Android (**Share all devices' logs**) and iPhone (**Share logs from all devices**). `verify_split_runtime.py` checks that all three loopback workers sent their logs and kept the bundle, and `verify_ios_simulator.py` checks the same for the real iOS app. The Android half is type-checked only. An app built before this does not answer, and its log is listed as missing |
| SADE: symmetry-aware placement and execution (F59) | **loopback only, nothing on a device, no production change.** The only symmetry that removes actual work, decode-step graph reuse (94% of the per-token upload), is already on upstream. Worker equivalence and fundamental domains reduce decisions only, and the real kit's worker symmetry group is trivial. Head-split tensor parallelism is slower (F49) and impossible three ways with 2 KV heads. The speed-up is asymmetric: placing layers by measured per-device speed cut a loopback token 10-15% with equal tokens (pre-registered, within 1.3-3.2%). It was derived to give about 1.6-2.6 tok/s on the devices before any device's per-layer cost existed; F60 has since measured them. Planner prototype `docs/evidence/f59-sade-loopback/tools/sade_plan.py`; report `reports/ShareCompute SADE feasibility.md` |
| First physical per-node timing and a re-plan from it (F60) | **two physical runs (cold, warm); the re-plan is derived, nothing re-planned has run.** 3B Q8_0, both `PASS` with identical tokens: 1.24 tok/s cold, 1.47 warm (median 809.6 / 680.8 ms a token). Per layer: laptop 61.5 / 49.2 ms, Android 7.8, iPhone 3.5-3.6. **The laptop's 7 layers are 51-53% of every token**, and its first graph is most of prefill (9.4 of 10.1 s cold, 5.1 of 8.6 s warm; cause not established). The phones repeat within 1.6%; the laptop was 20% slower cold, with 49.8 MiB free at worst. The remainder (network, relay, probe) is 152-194 ms. `decode_ms` ÷ 15 overstates a token, which biased F59's projection. The iPhone reported about 2,080 MB headroom; the Android phone was near its real memory limit. Re-planned: **5 / 17 / 14 → about 1.44-1.70 tok/s** within today's memory, **1 / 15 / 20 → about 2.1-2.5** with the iPhone's budget raised to 2,048 MiB. Running either needs a shares override at `scripts/split_cluster.py:790` (production change). `docs/evidence/physical-f60-calibration/` |
| The F60 speed plan in the kit (F61) | **built and run on loopback, not on a device.** `split_cluster.py --layers L A I` places exactly that many layers (output on the iPhone) from a mirror of llama.cpp's placement formula with a half-layer margin, and the proof gate fails a run whose layer log differs from the plan. The dashboard's **Layer split: Speed plan** (3B capacity model only) is laptop 1 / Android 15 / iPhone 20 with the iPhone's budget at 2,048 MiB; the iPhone app must be restarted and rescanned. Loopback: exact placement, tokens equal to the reference, allocations within 0.6 MiB of F60's model; the default is unchanged; a 36-layer plan on the 28-layer Coder model is refused. The predicted 2.1-2.5 tok/s is unmeasured. `docs/evidence/f61-layer-plan-loopback/` |
| Two-device mode: Android hosts, iPhone computes (no laptop) | **loopback only, nothing on a device.** `split_cluster.py --devices two` (in `init` and `loopback`; a coordinator reads it from `cluster.json`): the Android phone runs the coordinator, probe and its own worker under Termux; the iPhone app is the only remote worker. Two-worker loopback PASS on the 0.5B model and on Coder 1.5B against its pinned reference; a coordinator-mode run with a Linux stand-in iPhone is refused by the two-device gate as it should be. `split_cluster.py code` prints a pairing code/QR without the dashboard. The launcher hosts it too: under Android (`ANDROID_ROOT`) it defaults to two-phone mode, pairs only the iPhone from `pairing-two`, and was driven end to end in Chromium against a Linux stand-in iPhone (refused by the gate, as it should be). The phone apps are unchanged. Guide: `docs/TWO-PHONE-SPLIT.md` |
| ShareComputeCore membership adapters for Linux / Windows / Android | not built. The split runs without them, and its supervisor discards a failed generation instead of re-forming |

Milestone 2 is code-complete and building. The gap is no longer "uncompiled" — it is **"unrun"**:
no ring has ever formed, `finalize()` has never been called, and no patch has executed against a
real peer. That needs two Apple devices.

Working documents: `task_plan.md` (phases, decisions, errors), `findings.md` (research log, read
this one), `progress.md` (session log, test results).

## Load-bearing facts — do not re-derive these

Established by reading the pinned MLX sources. Full evidence with file and line references is in
`findings.md`.

1. **An MLX `DistributedGroup` could not be torn down or re-initialised.** The fork's `deinit` had
   its only free call commented out, and upstream `distributed::init` caches groups in a
   *function-local static*, returning the stale group on every later call and ignoring the rewritten
   hostfile. This is why membership is modelled as **epochs** rather than mutation — and epochs stay
   the model, because a group still cannot be *mutated*.

   `Patches/` now supplies the missing teardown (`finalize()` across all three repos), so
   destroy-and-rebuild is available to Stage 3. Two constraints come with it: `finalize()` returns
   `false` and changes nothing while any handle is still held, and the loaded model retains the
   group through its sharded layers (F14), so `ModelContext` must be released first.
2. **Every generated token is an all-ranks barrier.** `PipelineLastLayer` runs `allGather` on every
   forward pass. A lease cannot be attached to a rank sitting inside a per-token collective.
3. **An exception must never escape a dispatched MLX task.** `CommandEncoder::dispatch` hands the
   callable to `scheduler::enqueue`; there is no `try`/`catch` anywhere in that path, so an escaping
   exception unwinds a scheduler thread with no handler and calls `std::terminate()`. Failures are
   *recorded* and rethrown later from the caller's own thread.
4. **`std::future::wait()` silently discards an exception.** All ten consumption sites in
   `ring.cpp` used `wait()`. Setting exceptions on promises without also converting every site to
   `get()` produces silent data corruption instead of a hang — worse, because a hang is visible.
5. **`Cmlx` is a source SwiftPM target**, not a prebuilt binary, which is what makes patching MLX
   tractable at all.
6. **mlx-swift vendors its own copies of the mlx-c headers, and those are the only ones Swift
   sees.** The `Cmlx` module map exposes exactly one header, `Source/Cmlx/include/mlx.h`, whose
   include chain reaches `include/mlx/c/distributed_group.h` — a *copy* checked into mlx-swift, not
   the submodule's. Patching the mlx-c submodule compiles the definitions without declaring them.
   Any new C symbol therefore needs a matching declaration in **both** `include/` and
   `include-framework/` (the latter is excluded on Linux only, so it is live on Apple). This cost a
   full CI round to find — see F22.
7. **The app depends on forks**, not upstream, pinned in `project.pbxproj` (not `Package.resolved`):
   - `joeydd032995-pixel/mlx-swift` at branch `sharecompute/free-and-finalize` — **this project's
     patched fork**, carrying all five patches with the `mlx` and `mlx-c` submodules repointed at
     their patched branches. This is what makes `DistributedGroup.finalize()` exist at all.
   - `N1k1tung/mlx-swift-lm` at branch `ios-distrib-0.3.0`, unchanged. That ref is a **tag**, not a
     branch, and SwiftPM resolves it fine — do not "fix" it, and do not conclude it is missing from
     a `git ls-remote --heads` that filters tags out. This has now misled two separate reviews.

   `mlx-swift-lm` declares its own dependency on `ml-explore/mlx-swift`, so the project resolves two
   different URLs under the single SwiftPM identity `mlx-swift` and relies on the **root** pin
   winning. That predates this project (F16) — repointing the root only changed *which* fork wins,
   and CI confirms it resolves.
8. **The published Mac+iPhone benchmark comes from a link this project's target cannot use.**
   `Apps/InferRing/README.md` reports −12% token generation and **+11% prompt processing** — but two
   lines above the table it warns that "Wi-Fi and pre-TB5 over RDMA connections will result in sharp
   performance decline", and below it recommends a USB3.2 cable. An iPhone and a Windows PC have no
   such cable between them. Do not quote the −12%/+11% figures as though they apply to a Wi-Fi ring.
9. **On the portable path the transport halves prompt processing with no network at all.** F27:
   217.3 t/s local versus 112.5 t/s across loopback RPC, per-run bands non-overlapping. Opposite
   sign to MLX's +11%, so whatever makes MLX's prefill faster across devices is absent here. A
   second peer is free — the cost is the first hop, not the number of hops. PP is therefore the
   leading indicator for any cross-machine measurement. The TG column in that table is *not* a
   transport win; it is same-box scheduling, and per-token cost is merely below the measurement
   floor.
10. **Phase 4.2 mostly exists upstream — adopt, do not rewrite.** **ggml-org/llama.cpp#26724**,
    "rpc : do not abort the process when the remote server fails", open in draft since 2026-08-07.
    It matches F26 point for point: a sticky failed-endpoint latch (modelled on Metal's
    `has_error`), `GGML_STATUS_FAILED` in place of `GGML_ABORT`, propagating to
    `llama_decode() == -3`. Help land it, or carry it as a patch if it stalls — writing a parallel
    implementation means a **fourth fork**, the maintenance cost this project has least accounted
    for.

    **It is necessary but not sufficient here.** For `get_tensor` it zero-fills the destination and
    bounds damage to one decode, which is a clear win over an abort *for upstream* — but zeroed
    logits are corrupted output, and `task_plan.md:3-4` sets the milestone goal as "no corrupted
    output", while fact #4 above says silent corruption is worse than a visible hang. **T1 and T2
    are bounded single generations**, so a peer failing under zero-fill hands the harness a
    plausible tokens/sec number from a broken run — F27's failure mode, in the measurement the
    product decision rests on. So Phase 4.2 is *adopt `#26724`, then add a public failed-endpoint
    query and check it before consuming logits* — the other option F26 listed, now required.

    Full analysis, plus the "proof-of-concept" framing in `tools/rpc/README.md` and open issue
    ggml-org/llama.cpp#28487's 3+-endpoint deadlock, is in F32.

    **This has now been built and run against a matched control (F33), and the argument above
    survived contact with the evidence — sharpened, not weakened.** The abort is gone, 5/5 → 0/5,
    with detection ~2.9× faster. The zero-fill concern is no longer inferred: every run emits one
    corrupted token (`…is a vital part&`) sampled from the zeroed logits ~0.8 ms before
    `graph_compute` notices, always a low token id because equal logits leave top-k holding the
    lowest indices. Separately, **`llama-cli` exits 0** after a peer dies — pre-existing CLI
    behaviour, not the PR's — so a supervisor must read `llama_decode`'s return, never `$?`.

11. **Both execution paths foreclose re-formation with the same mechanism: a function-local static
    that is never invalidated.** MLX caches groups in `distributed::init` and returns the stale one
    forever (fact #1). llama.cpp caches registrations in `ggml_backend_rpc_add_server`'s `reg_map`,
    keyed by endpoint string — and `#26724` adds `get_failed_endpoints()`, an insert-only latch with
    no erase, no clear, and no public query (`rpc_endpoint_is_failed` is file-static; `ggml-rpc.h`
    exposes nothing). Once an endpoint fails it is dead for the life of the process.

    Two independent runtimes making the same mistake is worth more than either instance:
    **epochs-not-mutation is not an MLX workaround, it is the shape these runtimes force.** The
    `ShareComputeCore` model survives the platform pivot unchanged, and Phase 4.3 has the same two
    asks on both paths — a way to ask whether a peer is dead, and a way to forget that it was.
    Established by reading source plus the PR author's own test comment; **now also executed
    (F35)** — `llama-server` is the long-lived host `llama-cli` could not be. Kill a peer, restart
    it on the same address, and the surviving server never contacts it again: **zero** connections
    to a healthy peer listening on an address the client already knows, 3/3. Within one process a
    failed endpoint is finished, and re-planning around a lost node is unavailable.

    **Which** cache does it is *not* isolated — the client still writes to the stale socket it
    holds, so it is not short-circuiting before all network activity; latch, `reg_map` and dead
    buffers are all present and each alone would explain it. Do not attribute it to the latch
    specifically without a build that disables one.

## Architectural rules

**`Sources/ShareComputeCore/` imports nothing.** Not MLX, not UIKit, not SwiftNIO. Transport is
expressed as a protocol the host implements. This boundary is not stylistic — it is the reason both
MLX spike failures were contained without touching the core, and it is what keeps the
specification's later Linux and Windows adapters reachable without an FFI layer. **Do not add a
dependency to this target.**

**`MembershipService` performs no I/O and owns no timer.** The host reports heartbeat outcomes and
calls `tick(at:)`, so failure detection is a pure function of injected time and is testable without
sleeping or opening a socket.

**iOS keeps `canHostRequiredStage`,** despite specification §12.1 forbidding required stages on
mobile. Pooling an iPhone's RAM with a Mac's *is* the product — it is the README's headline
benchmark. The safety the specification wants comes instead from short OS-clamped leases and
mandatory drain-on-background.

> **This decision is now dormant and its premise has changed twice.** It was argued from
> iPhone-contributes-RAM-to-a-Mac; the plan then moved to iPhone-as-client, which inverts it; and
> the target is now two PCs with no Apple hardware at all. Nothing depends on it today. **Do not
> carry the rationale forward unexamined** — if iOS returns, re-derive it against whatever the
> product is then.

## Target configuration (superseded): two PCs, no Apple

> **Superseded by the current objective at the top of this file.** GitHub-hosted macOS builds the
> iOS app and SideStore installs it from Windows or Linux, so the no-Mac argument below no longer
> removes the iPhone. The iPhone has since run as a worker on real hardware (F37). The section is
> kept as history.

**The operator has no Mac.** That removes the iPhone from the near-term plan for a reason stronger
than the developer-account question: Xcode is macOS-only, so without a Mac there is **no way to
build for iOS at all**. The account question is moot until a Mac reappears.

The near-term ring is therefore **two x86 PCs on a LAN** — no signing, no store, no Apple anything —
running the portable llama.cpp RPC path, which T1 already proved works (F25) and F27 already
measured (F31 aside, that path needs no Metal).

**The MLX work stays in CI and is not deleted.** It is green, it costs only runner minutes, and it
remains valid for anyone with two Macs. F30's two-rank loopback ring keeps it honest. It is simply
no longer on the critical path — treat it as regression protection, not as work in progress.

Consequence for the roster (since acted on, see **Agent roster**): `windows-*` and `linux-*` roles
stop being gated by "no non-MLX execution path exists". llama.cpp RPC **is** that path, it builds natively on Windows
(`ggml-rpc` links `ws2_32`, and `transport.cpp` is full of `_WIN32`/winsock2), and upstream ships
prebuilt Windows binaries with `GGML_RPC=ON`.

## Why Linux, Windows and Android were blocked

> **No longer blocked, and the roles are un-gated.** Native llama.cpp workers now run on Windows,
> Linux, Android and iOS, and have computed together on physical devices (F36, F37). On 2026-10-07
> the owner chose to un-gate `linux-*`, `windows-*` and `android-*`. Their definitions now own the
> split's code (see **Agent roster**). The history below explains why the gate existed.

Not sequencing — capability. MLX is Apple-only, so until the specification's Phase 1a (portable
graph IR + wire protocol) and a non-MLX execution path exist, those nodes have no runtime to run.
Any agent asked to build one of those adapters should say so rather than produce code with nothing
to execute it.

> **Windows and Linux are no longer blocked on "no execution path exists".** llama.cpp RPC is that
> path: it runs (F25), its cost is measured (F27), it builds natively on Windows, and upstream ships
> prebuilt Windows binaries with `GGML_RPC=ON`. What is still missing for those adapters is Phase 3
> (the portable contract) and Phase 4 (making RPC survivable — F26), which is ordinary work rather
> than a capability gap.
>
> The gating in `.claude/agents/` was later removed, by the owner's decision, once all three
> platforms had computed in the split. Android was un-gated with them, because the physical run
> made the earlier "no device in the plan" reason false.

## Verification — what can actually be checked here

This container is **x86_64 Linux with no macOS, no Xcode, no Android SDK and no Windows.**

| Work | Verifiable here | How |
|---|---|---|
| `ShareComputeCore` | **yes** | `/opt/swift/usr/bin/swift test` (Swift 6.1.2) |
| MLX C++ patch compiles | **yes** | `g++ -fsyntax-only -std=c++17` with mlx-swift's vendored `json`/`fmt` headers. Proves the submodule TU compiles; says nothing about what mlx-swift *exposes* (F22) |
| New C symbols reachable from Swift | **yes** | a C file including `Source/Cmlx/include/mlx.h`, under `-Werror=implicit-function-declaration` — the flag is load-bearing, plain C passes on an implicit declaration |
| MLX failure semantics | **yes** | `Patches/mlx/tests/socket_thread_failure_test.cpp` against real `socketpair` |
| llama.cpp RPC behaviour and throughput | **yes — it actually runs** | `Spikes/llamacpp-rpc/run.sh` (topology, peer-kill) and `throughput.sh` (PP/TG/wall). Loopback only — a real link needs a second machine |
| An upstream llama.cpp PR's runtime behaviour | **yes** | build the PR *and its merge-base*, run `run.sh` against both with `BIN=`. Confirm the binaries differ first (`strings … \| grep -c`) — a control that is secretly the same build proves nothing (F33) |
| Whether a dead RPC peer can ever be re-attached | **yes** | `Spikes/llamacpp-rpc/latch.sh` — `llama-server` is long-lived, so it can be asked what `llama-cli` cannot. Read the **restarted peer's** accept count, not the HTTP status, and discount the harness's own `/dev/tcp` probes (F35) |
| Agent/skill files — *static* metadata | **yes** | `python3 scripts/validate-agents.py` — parses front matter and checks the mappings |
| Slash commands at **dispatch** | **no** | needs an interactive session: that a fork spawns the named agent, that `background: false` blocks, that a gated command spawns nothing, that `/verify` displaces the built-in |
| Swift syntax of Apple code | partial | `swiftc -parse` — syntax only. It passed the Apple adapter for this project's whole life while three real type errors sat in it (F18) |
| **SwiftPM manifests** — semantics, not just syntax | **yes** | `swift package dump-package` in the package directory. It *evaluates* `Package.swift`, so it catches what `-parse` cannot: argument-order rules, bad target paths, malformed products. Verified against a negative control — it reproduces the exact CI error. Run this for **any** `Package.swift` edit (F28) |
| Xcode project builds, patched MLX and all | **not here — but yes in CI** | `.github/workflows/` on a macOS runner. Both jobs green: the patched MLX compiles for `arm64-apple-macos` and iOS Simulator, and the new C symbols link |
| Actor isolation, runtime behaviour | **no** | needs Apple hardware |
| Three-device split: protocol, relay, proof gate, launcher | **yes** | `python3 scripts/test_split_cluster.py` and `python3 scripts/test_split_launcher.py` (needs `qrcode==8.2`). Real-model loopback: `scripts/verify_split_runtime.py` after `build_split_runtime.py` |
| Build provenance and run measurement (F44, confirmed on hardware by F45) | **yes** | the unit tests above, plus a real loopback run: `report.json` carries `build`, `model_checksum`, `phases`, `host_memory`, `loop_stalls`, and `events.jsonl` sits beside it. The mixed-build gate has an end-to-end negative control: put a `build-stamp.json` with a different commit at the repository root and the run reaches `FAIL` with the components named |
| A phone app's own log and its export button | **no here — but both have now run on hardware (F45)** | CI builds both apps; only the operator's devices can exercise the share sheet, and on 2026-10-11 both did. Exported logs are in `docs/evidence/physical-f45-logging/`. The apps' own pin/token scrubbing is confirmed there too. What a phone records is still not checkable *in this container* |
| Android Java type-check | partial | `javac -Xlint:all` against `android-35/android.jar` from `platform-35_r02.zip` plus ZXing 3.5.3. A type check only: the APK build (Gradle + NDK) is CI's `android` job |
| Windows | **not here, but yes in CI** | `desktop (windows-latest)` and `test-kit (windows-latest)` build and run the real split |
| Model quality and code tests on CPU (F53) | **yes, in a container** | `docs/evidence/f53-model-quality/tools/` (`run_eval.sh`, `humaneval_chat.py`, `summ.py`). Needs the pinned llama.cpp built with an explicit instruction set (not `-march=native`) and the GGUF files; HumanEval executes model-written code, so use a throwaway environment |
| SADE planner and its realization against llama.cpp's placement formula (F59) | **yes** | `python3 -I docs/evidence/f59-sade-loopback/tools/sade_plan.py` reproduces every recorded placement from its shares and must print `all_ok: true`; `physical_projection.py --summary` re-derives the device projection. Loopback placement runs: `tools/sade_run.sh` (README in that folder) |
| Physical laptop + Android + iPhone | **no** | the operator's devices. Recorded evidence: `docs/evidence/physical-three-device/` (0.5B, F37), `docs/evidence/physical-weight-cache/` (cache, F39), `docs/evidence/physical-3b-capacity/` (3B capacity, F43), `docs/evidence/physical-f45-logging/` (**the first runs that name their build**, cold and warm, F45), `docs/evidence/physical-f48-spans/` (**the first runs with per-node spans**; warm has a laptop report, cold has phone logs only, F48), `docs/evidence/physical-f60-calibration/` (**the first runs with per-node compute**, `node_timing`, cold and warm, F60). Loopback, not physical: `docs/evidence/f49-endpoints-and-tensor/` (4 to 15 endpoints, tensor split, F49) |
| Multi-**rank** ring | **yes — corrected, F30** | two processes, one machine, loopback hostfile. `size=2` on both ranks, confirmed on a headless CI runner. `Patches/mlx-swift/tests/ring-formation.sh` |
| Multi-**device** ring, real hardware | **no** | genuinely needs two machines — but that is a *product* requirement, not a testability one |

**Answered: "two devices" was really "two ranks" (F30).** A two-rank ring **forms on one machine**
over loopback — `size=2` on both ranks, on a headless CI runner. `ring::init` needs only
`MLX_HOSTFILE` and `MLX_RANK` (`ring.cpp:944`) and speaks plain TCP (`ring.cpp:441-454`); nothing on
that path is device-specific. The old claim conflated a *product* requirement — pooling RAM across
machines is only useful across machines — with a *testability* one, and that mistake is why
Milestone 2 was carried as "unrun" for its whole life.

`Patches/mlx-swift/tests/ring-formation.sh` and the `mlx-ring.yml` job hold the experiment.

**What is confirmed is formation only, and one gap will not close in CI (F31).** Under `swift build`
on a headless runner, *any* `MLXArray`, `Stream` or `Device` operation aborts with `Failed to load
the default metallib` — a SwiftPM-versus-Xcode difference, not a ring fault, and asking for the CPU
device does not avoid it. So `allGather` between ranks is **opt-in** behind `PROBE_COLLECTIVE=1` and
**remains unverified anywhere**: the per-token all-ranks barrier that every generated token depends
on has still never been executed by this project.

Formation and `finalize()` need no arrays and are reachable. Stage 1's fail-instead-of-hang path and
re-formation are untouched. **The reason those could not be tested in CI is gone; the tests
themselves are not written.**

**State what you verified and what you did not.** Silence about the unverified half is treated as a
defect here, not an omission.

The line has moved, so state it accurately rather than out of habit. The patched MLX now **compiles
and links** as part of the app under a real Apple toolchain, on both macOS and iOS — that claim is
CI-backed and no longer needs hedging. What is still true is that **nothing has been run**: no ring
has ever formed, `finalize()` has never been called, and no MLX patch has executed against a real
peer. Overstating that gap is now as wrong as understating it was.

## Working agreements

- **Stop at a false premise.** Both MLX spikes failed, and the value came from stopping at the gate
  rather than building on the assumption. If a brief rests on something untrue, report it.
- **Prefer the smallest verifiable increment.** Stage 1 shipped alone because it needed no API
  change anywhere else.
- **Do not edit `project.pbxproj` casually.** It is generated; a bad edit leaves a project that will
  not open. Validate structurally before and after.
- **Tests pin defects, not just fixes.** The MLX harness includes a case that mirrors the
  *unpatched* worker and asserts it hangs.

## Agent roster

Role definitions live in `.claude/agents/`. Routing, file ownership and escalation rules are in
`.claude/skills/orchestration/SKILL.md`. Read that before dispatching work to anyone.

Every role also has a slash command at `.claude/skills/<role>/SKILL.md` — `/mac-backend`,
`/tester`, one per agent file. Those are a **human** surface, not a second router: they carry
`disable-model-invocation: true`, so you cannot see them and routing stays one decision in
`orchestration`. All twenty roles fork their agent directly.

**No role is gated.** `linux-*`, `windows-*` and `android-*` were gated until the native split ran on
those platforms. They now own its code:

- `linux-*`: the native runtime, the coordinator, and operator-facing text.
- `windows-*`: the test kit, its dashboard, and the laptop's native worker.
- `android-*`: the Android app.
- `ios-*`: own ComputeWorker alongside Infer Ring.

A gated role, if one is ever needed again, answers inline and spawns nothing, because a mistyped
`agent:` silently resolves to `general-purpose`. Inline is the option that fails *visibly*, not one
that restricts tools. **A gate is instructional**, not a permission boundary: every role carries
`Bash`. See F19.

File ownership lives in `docs/AGENT-OWNERSHIP.md`, outside `.claude/skills/` so a forked role can
read its own contract without reading the router.

Three workflow commands are model-invocable, deliberately: `/verify` (the verification matrix),
`/patches` (the MLX patch set) and `/findings` (append to the research log correctly).

A skill body never restates role knowledge — the agent file is the definition, and a 40-line body
cap in the validator is what keeps that true.

```bash
python3 scripts/validate-agents.py   # 20 agents (0 gated), 24 skills (20 role, 3 workflow, 1 router)
```

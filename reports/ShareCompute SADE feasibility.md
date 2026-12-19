# Symmetry has already done its work upstream; the remaining speed comes from breaking it

The brief set one test: show that a symmetry reduces *actual* computation or coordination work, not merely the number of scheduling decisions.

**Only one symmetry in ShareCompute passes that test, and llama.cpp already exploits it.** Consecutive decode steps build the same graph. llama.cpp reuses that graph, and the RPC client then sends a 13-byte `GRAPH_RECOMPUTE` instead of the serialized graph.
- Turning reuse off (E1, loopback, tokens equal) puts back **94% of the per-token upload**: 0.42 MB a token on Coder 1.5B and 0.53 MB on the 3B.
- It also puts back about 2.2 ms of non-compute time per Coder token.
- Reuse is on by default. Nothing further is available from it.

Every other symmetry in the brief reduces decisions at best:
- **Equivalent worker classes (B) and fundamental domains (C).** On the operator's laptop, Android phone and iPhone, the worker symmetry group is **trivial**: no two devices share hardware, build or budget.
- **Equivariant local updates (A)** would save about 2 ms of a 655–908 ms step and need an RPC protocol fork.
- **Barrier removal (F)** would save about 1 ms. In batch-1 decode the "barriers" are true data dependencies.
- **Head-symmetric tensor partitioning (G)** was measured 2.1–11× *slower* (F49). It is also structurally impossible three ways, because every model in the kit has 2 KV heads.
- **Lyapunov-certified re-balancing (E)** certifies an iteration nobody needs: every re-plan costs a 34–98 s model reload.

**The speed-up that exists comes from exploiting asymmetry.** Layers are placed by each device's measured decode speed instead of by its memory budget. This was pre-registered and run on loopback, with one worker throttled to emulate the slow laptop and tokens bit-exact:
- **−14.6%** per Coder token;
- **−14.0%** per 3B token, under the real 768 / 2,048 / 1,536 MiB budgets;
- **−10.4% ± 3.3** in a four-round interleaved repeat.
- The linear cost model predicted every placement within 1.3–3.2%.

What *is* a symmetry here is that every repeating layer of the two Q8_0 models is byte- and type-identical. That is why one number per device predicts any placement. It makes the asymmetry cheap to exploit; it is not where the time goes.

> **Update (F60, 2026-12-18).** The calibration run this report ranks first has happened, cold and warm: two 3B runs with per-device compute (`docs/evidence/physical-f60-calibration/`). Per layer: laptop 61.5 ms cold and 49.2 warm, Android 7.8, iPhone 3.5-3.6. The laptop's 7 layers are over half of every token. Two things below are corrected by it. First, the physical steps this report used (`decode_ms` ÷ 15) overstate a token, so the 0.27-0.51 s remainder it implies is too high: the measured remainder is 152-194 ms. Second, the Android phone, not the iPhone, is the one near its real memory limit. Re-planned from measured costs: 5 / 17 / 14 → about 1.44-1.70 tok/s within today's memory; 1 / 15 / 20 → about 2.1-2.5 tok/s with the iPhone's budget raised. Neither has run. See F60.

**On the devices the gain is derived, not measured.** No physical report had recorded per-device compute when this was written.
- Constraining the unknown device speeds by the decode steps actually measured on hardware, capability placement would take Coder from **1.41–1.53 to about 1.6–2.6 tok/s** and the 3B from **1.10–1.31 to about 1.3–2.5 tok/s**.
- That is an order of magnitude short of the operator's 10–20 tok/s target.
- The one assumption under which both models' steps fit a common remainder leaves 0.27–0.51 s of every token outside compute. Symmetry cannot touch that remainder.
- The first action needs no code: one physical run on a kit built after F56, so that `report.json` carries `node_timing`.

**Grades used throughout**, as in [`ShareCompute speed improvement avenues.md`](ShareCompute%20speed%20improvement%20avenues.md):
- **V**: measured in this project, or read in the repository or the pinned llama.cpp source.
- **S**: secondhand.
- **D**: arithmetic on cited inputs.
- **U**: unverified.

**Where everything lives**
- Experiments and tools: [`docs/evidence/f59-sade-loopback/`](../docs/evidence/f59-sade-loopback/README.md).
- Concept-by-concept assessment and the four subsystem maps: [`research_notes/ShareCompute SADE/`](../research_notes/ShareCompute%20SADE/README.md).
- The finding: [F59](../findings.md).

**What was and was not run**
- No production file was modified.
- Nothing ran on a physical device.
- Every measured number below is from one 4-vCPU x86 Linux container, on one prompt, 16 or 32 greedy tokens.

## The overriding requirement, concept by concept

| Concept | What would make it apply here | Actual work it removes | Evidence | Verdict |
|---|---|---|---|---|
| **H** Reusable execution templates | Decode step t+1 builds the same graph as step t | **−94% per-token upload** (0.42 / 0.53 MB a token), about −2.2 ms; round trips unchanged | V (E1, loopback, bit-exact) | **Real, already upstream and on**; nothing further per token |
| **B** Equivalent worker classes | Workers with equal cost *and* equal constraints | None: on the real kit the group is trivial; on loopback the class only decided how to break ties | V | Decisions only; keep as a tie-break |
| **C** Fundamental domains | The objective *and* the feasible set are invariant under the group | None. Android's and the iPhone's budgets differ, so swapping them is not a symmetry of the feasible set. Pruning would lose plans | V/D | Reject |
| *(layer homogeneity)* | Identical layers, so cost depends on counts only | None by itself. It is what lets a 3-parameter model predict placements to within 1.3–3.2% | V (E3/E5) | **Enabler**, not a saving |
| **A** Equivariant local updates | Workers derive positions, mask and indices for step t+1 themselves | About 3.9 KB per link per token, no round trips: about 2 ms of a 655–908 ms step | D | Reject: protocol fork plus a new silent-corruption mode |
| **D** Local communication graphs | The communication graph follows the dataflow path, not the laptop star | Co-location (E2/E6) removes a link, a round trip per token, the laptop worker's 297–562 MiB buffer and its 299 MB per-run upload. Time on loopback: within noise | V (loopback) / U (devices) | **Real work removed, but by locality, not symmetry**; needs a proof-gate change |
| **F** Asynchronous execution | Remove barriers on the per-token path | About 1 ms: the only movable waits are the later stages' input writes | D | Reject: the remaining waits are true dependencies |
| **G** Symmetry-aware tensor partitioning | Split heads or columns so devices compute one layer at the same time | Negative: about 146 round trips per token per link instead of about 1, 2.1–11× slower (F49). 2 KV heads cannot be split three ways | V | Reject |
| **E** Lyapunov functions | Iterative local re-balancing converging to a balanced plan | None: plans are exact by exhaustive search in microseconds, and every re-plan costs a reload | V/D | Reject; use a gain threshold between runs |

The full assessment, with the files, assumptions, complexity and correctness risks of each concept and an attempted refutation of the global claim, is [`math_assessment.md`](../research_notes/ShareCompute%20SADE/math_assessment.md).

The brief's cautions, as applied here:
- **Interchangeability was never assumed. It was measured, and it fails in two places:**
  - Qwen2.5-0.5B Q4_K_M has two layer classes (10,883,840 and 9,717,248 B);
  - the two phones are not one class.
- **No claim is made about symmetric fixed points.**
- **Nothing averages over orbits.**

## Part 1: how the split actually works

| Question | Answer | Status |
|---|---|---|
| How is work distributed, and how are layers assigned? | **By memory budget.** `cfg['shares'] = budget_mib` in fixed order laptop, Android, iPhone (`split_cluster.py:32`, `:789-790`; the launcher fixes 768/2048/1536 at `split_launcher.py:166`). llama.cpp maps layer *il* to `upper_bound(cumulative shares, il/(n_layer+1))` (`llama-model.cpp:1599-1637`). Results: Coder 6/13/9 plus the output layer; 3B 7/17/12 plus the output layer. The token embedding stays on the probe's CPU, and the output layer plus a copy of the tied embedding go to the last endpoint | V, physical |
| Where does synchronization happen? | Once per stage per token. Each stage-to-stage copy is a **blocking GET** from worker *i* into a host buffer, then a SET to worker *i+1*, because RPC refuses copies between dispatchers (`ggml-backend.cpp:488-509`, `:1783-1791`; `ggml-rpc.cpp:778-797`). The sampler blocks on the last link's 0.608 MB logits | V |
| Where is data transferred? | Through the laptop only, in a star, and on the kit also through the single-threaded Python relay. That includes the laptop's own worker, which takes about 10 Python copies and 2 TLS operations per byte. Per token per link: about 10.6 KB up, 8.2 KB down; the last link returns 607,752 B of logits | V (F49 byte counters, code) |
| Which operations are sequential? | All decode compute. No two workers compute at the same time: token t+1 needs token t's sample, and stage *i+1* needs stage *i*'s activation. Pipeline parallelism (4 copies) is enabled but idle at batch 1 | V (code) |
| Which are independent? | The later stages' per-token inputs (positions, mask, KV indices), which wait anyway; prefill across ubatches of a prompt longer than 64 tokens (never sent by the kit); weight loading, already parallel since F51 | V/D |
| Where is scheduling centralized? | All of it is on the laptop: pairing, admission, endpoint order, shares, probe policy, the failure latch, the proof gate. Each worker decides only cache hits, its budget, its port and keep-awake. The RPC server executes whatever it is sent | V |
| Where are equivalent calculations repeated? | Positions, mask and KV indices are sent to all three workers every token. A 296-byte tensor descriptor travels with every command. A thread is created and joined per graph compute on every worker (`GGML_OPENMP` is forced off). The laptop's weights are re-uploaded every run (no cache on its worker). The graph itself is **not** repeated: reuse | V (code); time cost U |
| Where is coordination or allocation unnecessary? | The laptop worker as a separate process: it could compute inside the probe (E2). Its relay and TLS legs. The probe's three-endpoint cap (`probe.cpp:66`) is a choice, not a limit (F49 ran 15). A per-run 297–562 MiB laptop buffer that duplicates file-mapped weights | V/D |
| Implemented vs simulated vs unverified | **Executed on devices:** the native split, budget shares, the relay, the proof gate. **`ShareComputeCore`** (`StagePlanner`, epochs, leases) **is not linked into the split at all**. Its planner is memory-proportional with no compute or bandwidth field, and its `planRAMPool` returns nil without a Mac. **The Python pipeline and pool scripts are simulations** with fake compute and no recorded run. **`node_timing` has never run on a device** | V |

Sources: [`per_token_path.md`](../research_notes/ShareCompute%20SADE/per_token_path.md), [`coordinator_relay_apps.md`](../research_notes/ShareCompute%20SADE/coordinator_relay_apps.md), [`core_planner_simulations.md`](../research_notes/ShareCompute%20SADE/core_planner_simulations.md) and [`recorded_measurements.md`](../research_notes/ShareCompute%20SADE/recorded_measurements.md).

## What was measured (loopback, every run bit-exact in its tokens)

All 40 harness runs match the pinned reference. The five runs through the production coordinator are all `PASS`.

**Heterogeneity is emulated.** The "laptop" worker gets 1 thread on its own core; the "phones" share 2 threads on two other cores. That makes the laptop worker about 1.9× slower per layer.

| Experiment | Isolates | Result | Bit-exact? |
|---|---|---|---|
| **E1** graph reuse off vs on | Template reuse (H) | Upload per token per link 0.009 → 0.097–0.198 MB (Coder) and 0.011 → 0.113–0.258 MB (3B) with reuse off. Non-compute 4.3 vs 6.6 ms. Round trips and token time unchanged | yes (tokens) |
| **E2** laptop layers in the probe | Locality (D) | 3 → 2 links, 3 → 2 round trips per token. Median token 220.6 / 221.5 vs 225.3 / 222.8 ms (noise) | yes |
| **E3** capability vs budget vs inverse placement, Coder | Placement | 265.8 → **227.1 ms (−14.6%)**. Inverse 311.7 ms. Predictions −3.2% and −1.3% off | yes |
| **E5** capability under the real budgets, 3B | Placement plus memory | 536.4 → **461.1 ms (−14.0%)**. Σ worker decode compute 534 → 470 ms. Peaks 90 / 1,820 / 1,299 MiB, all within budget. Prediction −2.9% off | yes |
| **E6** 2×2 placement × locality, interleaved, 4 rounds | Each effect alone, then combined | Placement **−10.4% ± 3.3** (all 4 rounds negative). Locality +0.8% ± 1.4 (budget) and −3.4% ± 3.7 (capability). Combined −13.5% ± 3.8 | yes |
| **E4** relay TLS on vs off (production coordinator) | Coordinator overhead | TLS about 0.75 ms per token and 16–51% more upload time. Everything outside compute is 2–3% of a loopback token | yes (`PASS`) |

Locality's *time* effect is below loopback's noise, as pre-registered (−0.5 ms predicted). What it removes is a link, a round trip, a buffer and an upload.

The cost model, written down before the placement runs and checked by them:
- **Time:** T = Σᵢ nᵢcᵢ + c_head + o.
- **Memory:** allocᵢ = nᵢ·(m_layer + kv) + compute_bufferᵢ (+ head on the last node). This is byte-exact against the physical allocations, which are identical to loopback (F37, F43).

Full tables: [`docs/evidence/f59-sade-loopback/README.md`](../docs/evidence/f59-sade-loopback/README.md).

## Ranked opportunities

Tok/s is per-token decode on the devices. "Now" is 1.41–1.53 (Coder) and 1.10–1.31 (3B): `decode_ms` over 15 steps, F43–F57.

| Rank | Opportunity | Expected tok/s (devices) | Difficulty | Memory | Network | Numerical-divergence risk | Device compatibility | Confidence | When |
|---|---|---|---|---|---|---|---|---|---|
| 1 | **Physical calibration run** with `node_timing` (current kit, no code) | 0 (prerequisite: measures each device's per-layer cost and RTT for the first time) | trivial: one run of the `coder` profile | none | none | none | all | high that it resolves the 2× uncertainty below | **now** |
| 2 | **Capability placement**: shares from measured per-layer cost, budgets unchanged | Coder **1.6–2.6**; 3B **1.3–2.5** (derived; 1.7–2.1 and 1.5–2.2 under the common-remainder fit) | small: planner, shares override, validator (no probe, llama.cpp or core change) | the phones carry more: Android up to 1,820 MiB of 2,048 (3B), iPhone up to 1,456 of 1,536 | per-token bytes unchanged; per-run upload moves to the cached phones | **moderate**: layers move from x86 to ARM kernels; the token gate would catch a change | all three; re-calibrate per build (AVX2, dotprod and i8mm change c) | medium: loopback-validated model, device inputs unmeasured | after rank 1 |
| 3 | **Co-locate the laptop's layers in the probe** | unknown; loopback 0 ± 3% | medium: probe flag, endpoint list without the laptop, `validate_proof` accepting CPU-layer evidence | **−297 MiB (Coder) / −562 MiB (3B) of laptop anonymous memory**, which matters with a free-RAM floor of 52–219 MiB | −1 link, −1 round trip per token, −299 MB and −15.1 s of upload per run | none (same CPU, same kernels; E6 bit-exact) | laptop only | medium for the work removed, low for time | after rank 2 (with capability placement the laptop keeps one layer, so most of it is moot) |
| 4 | Persistent worker threadpool | below 1 ms per token (U) | small, worker only | negligible | none | none | all | low | measure on loopback first; speculative |
| 5 | Endpoint-order search (who holds the output layer) | +0 (Coder) to +13 ms (3B) on top of rank 2 | small | the head moves | moves 0.608 MB a token | moderate | all | low | reject now |
| 6 | Worker equivalence classes and fundamental domains (B, C) | 0 | — | — | — | — | — | high that it is 0 | reject as a lever |
| 7 | Direct device-to-device activation path (D.3) | 2 round trips per token: about 13 ms at emulated RTT, up to about 100 ms if the radio-wake hypothesis holds (U) | very high: peer-to-peer RPC, inbound phone sockets, a new pinning model | none | −2 relay passes per token | none | all | low | speculative; measure RTT first |
| 8 | Derived per-token inputs and descriptor elision (A, H) | about 2 ms | high: RPC protocol fork | none | −3.9 KB per link per token | none if derived correctly; silent corruption if not | all | medium for the size | reject |
| 9 | Early input writes (F) | about 1 ms | medium: scheduler change in llama.cpp | none | none | none | all | medium | reject |
| 10 | Tensor or head split (G) | **negative**: 2.1–11× slower (F49) | medium | — | about 146× the round trips | moderate | all | high | reject |
| 11 | Live re-balancing or migration (E) | negative below about 110–900 tokens per re-plan | high | — | a full reload per move | — | — | high | reject |

**Actionable now: rank 1 only.** It is an operator run of the current kit. Ranks 2 and 3 are small, specified code changes that should wait for rank 1's numbers. Ranks 4–11 are speculative or rejected.

None of the opportunities trades model intelligence for speed. Every arm keeps the same model, the same quantization and the same greedy tokens.

## Projection to the devices (derived, not measured)

[`tools/physical_projection.py`](../docs/evidence/f59-sade-loopback/tools/physical_projection.py) runs the planner over a grid of assumed device speeds. It keeps only the combinations the physical runs allow: the recorded decode step must leave at least 25 ms for everything that is not compute, which is the logits row alone at the relay's measured 27 MB/s. It also requires a 64 MiB memory margin per node.

**The laptop's per-layer cost is the largest unknown.** It is this container's cost times f, the laptop's slowdown on the one model it has run alone (0.5B Q4_K_M, 618.7–725.7 ms a step).
- Two loopback hosts give f = 3.7–4.6 and f = 7.5–9.2.
- They agree on the 0.5B but differ 2.1× on Q8_0. Which one the laptop resembles is unknown.
- The phones' cost is c_laptop / r, with r ≥ about 2 from F37's 0.5B split. The iPhone is taken as equal to the Android or twice as fast.

| | Coder 1.5B Q8_0 | Qwen2.5-3B Q8_0 |
|---|---|---|
| Measured step (`decode_ms`/15) | 655.1–706.9 ms (1.41–1.53 tok/s) | 763.9–908.1 ms (1.10–1.31 tok/s) |
| Combinations consistent with that model's steps | 32 of 40 | 18 of 40 |
| Consistent with **both** models' steps (the same devices ran both) | 18 of 40 (f = 9.2 is ruled out entirely, f = 7.5 needs r = 12) | same 18 |
| Capability plans chosen | 1 / 16 / 11, or 1 / 3 / 24 if the iPhone is 2× the Android | 1 / 23 / 12, or 1 / 21 / 14 |
| Saving per token (jointly consistent) | **87–274 ms** | **155–501 ms** |
| Projected tok/s (jointly consistent) | **1.61–2.62** | **1.33–2.46** |
| Only where one non-compute remainder fits both models (f 3.7–4.6, phones 8–12× faster than the laptop) | 114–168 ms → **1.69–2.05 tok/s** | 232–307 ms → **1.48–2.19 tok/s** |
| Implied non-compute remainder there | 0.27–0.51 s per token | same |

**How to read it**
- Capability placement gives the laptop one layer in every plausible case.
- Its value grows with how slow the laptop really is. That is precisely what the calibration run measures.
- In the region where one remainder explains both models, the laptop's stage is the only expensive compute, and a large non-compute remainder dominates: about 0.27–0.51 s of a 0.65–0.91 s step. That fits F52's finding that 0.3–0.6 s of the physical token is unattributed.
- Symmetry cannot remove that remainder. Capability placement does not touch it either.
- **The 10–20 tok/s target is not reachable by any lever in this report.**

**A caveat that cuts the other way.** The two-point comparison of the models (Coder → 3B doubles the bytes but adds only 57–253 ms a step) argues for small per-layer costs everywhere. The projection's lower ends allow for that, but the sessions differed in date, build and Wi-Fi.

## SADE architecture (proposed, not built)

A planning layer **beside** the coordinator, outside the membership core:

```
report.json (node_timing, workers, layers)  ──►  capability store  ──►  planner  ──►  shares + predicted plan
        ▲                                         (per device key)       │               │
        │                                                                 ▼               ▼
   physical run  ◄──  split_cluster.py (shares override, budgets unchanged)  ◄──  validator: planned vs actual
```

**1. Capability store.** One record per device key: platform, the `SC_CPU` hardware string, build commit, thread count and model quantization class.
- Per-layer decode cost c = `decode_compute_ms_per_graph` ÷ layers held, from non-last nodes.
- The head cost comes from the last node minus n × c, which needs one placement where that device is not last, or two placements.
- Plus `decode_rtt_ms`.
- Records age out when the build or thread count changes. The F58 dotprod/i8mm variants and an AVX2 laptop build each need their own record.

**2. Equivalence classes** are used only to seed an unmeasured node from a measured node with an identical key. They never span different hardware strings, and they never prune the search (C).

**3. Layer classes** are read from the GGUF tensor table (shapes and types):
- the Q8_0 models have one class;
- the 0.5B Q4_K_M has two;
- the cost model sums over classes.

**4. Planner.** [`tools/sade_plan.py`](../docs/evidence/f59-sade-loopback/tools/sade_plan.py), standard library only.
- **Search:** exhaustive contiguous splits with nᵢ ≥ 1 (the proof gate), allocᵢ + margin ≤ budgetᵢ, and optionally every endpoint order.
- **Objective:** Σ nᵢcᵢ + c_head + o. This is a **sum, not a makespan**, because decode stages never overlap.
- **Ties** are broken by the largest smallest headroom.
- **Scaling:** for N > 3, a DP over prefixes, O(N·L²) per order.

**5. Realization.** `shares_for()` places each split point half a slot below the boundary. `llama_assign()` re-runs llama.cpp's own float32 formula and asserts the planned counts.
- It reproduces all eight placements recorded so far.
- Every 3-way split of 24, 28 and 36 layers is realized exactly.
- A shifted-boundary negative control fails 1,284 of 1,292 cases.

**6. Validator.** After a run, compare the layer counts in the probe's log (`layer N assigned to device RPCk`, which `validate_proof` already parses) with the plan, and per-node compute and the step with the prediction.
- A count mismatch is a FAIL.
- A prediction error above 15% marks the calibration stale.

**7. Stability rule.** Plans change only between runs. A new plan is adopted only if its predicted gain exceeds the measured noise band (10–15% between sessions here) and amortizes a reload: break-even is about 110–900 tokens. There is no live migration.

**8. Boundary.**
- **No `ShareComputeCore` change.** The split does not link the core, `StagePlanner` has no compute or bandwidth field, and the core's gaps G1–G4 (`core_planner_simulations.md` §3) would be inherited.
- **No probe or llama.cpp change** for ranks 1–2.
- **No new runtime dependency.**
- **Budgets stay what they are.** They remain the memory caps the workers enforce natively. Only the shares change.

## Minimal implementation plan (not done in this research phase)

Each step is checkable in this container except step 6.

1. Move `sade_plan.py` to `scripts/`, with its self-test and negative control as unit tests: `python3 scripts/test_sade_plan.py`.
2. `split_cluster.py`: an optional `shares` override in the cluster config or the CLI, replacing `:790` only when it is present.
   - Validate it: three positive floats, and the plan's predicted counts.
   - Record `plan` (shares, predicted counts, predicted ms) in `report.json`.
   - Add the count validator to `validate_proof`'s caller.
   - Tests in `test_split_cluster.py`, including a negative control: a wrong-count plan must FAIL.
3. `scripts/sade_calibrate.py`: `report.json` → capability store (`node_timing`, layers, `SC_CPU`, build).
4. Launcher: show the plan, and make "use measured plan" opt-in. The default stays budget shares until a calibration exists.
5. Loopback: `verify_split_runtime.py` with an override must PASS with the planned counts, and E3 must reproduce through the production coordinator.
6. Devices: the benchmark below.

**Only if rank 3 is pursued:**
- a probe config key for `n_gpu_layers`;
- the coordinator not starting the laptop worker;
- `validate_proof` accepting `assigned to device CPU` lines as the laptop's evidence, with its compute taken from the probe's own timing.

That is a change to the proof gate's meaning, so it needs the owner's decision.

## Reproducible benchmark plan

**P0, calibration (no code).**
- Kit from current `main`, which reports `node_timing`. The `coder` profile, warm, run 3 times back to back.
- Phones plugged in, screens on, the same Wi-Fi, thermal state from the phones' logs.
- Read `node_timing.<node>.decode_compute_ms_per_graph` and `decode_rtt_ms`, `decode_token.median_token_ms`, `other_ms`, `workers.*.bytes_*`, `run_allocated_bytes`, `host_memory.min_available_bytes`, `phases` and tokens.
- Feed them to `sade_plan.py`, and **write the capability plan's prediction down before P1**.

**P1, placement A/B** (needs step 2 above).
- Arms: B (budget shares) and C (capability shares).
- Order **B C B C B C B C**, four rounds, warm. Loopback drifted 10–15% between sessions, and only interleaving separated the effects (E6).
- **Pre-registered decision:** C wins if the paired mean change is below −2 sd and every round is negative.
- Report per node: compute ms per graph, RTT, bytes, peak, allocation; also the laptop's free-memory floor and `other_ms`.
- **Bit-exact vs performance-only.** Every arm must PASS token equality against the pinned reference.
  - A C arm that FAILs on tokens with sane timings is the x86→ARM rounding case.
  - Report it separately, and do not count it as a speed result.

**P2, locality** (only if rank 3 is pursued): arms C vs C + co-location, interleaved the same way. Report the laptop's free RAM and upload time as well as token time.

**P3, model.** Repeat P0 and P1 on the 3B (`capacity` profile) to test the per-MiB scaling the projection assumes.

**Not measurable with the current reports**
- per-process CPU time;
- the relay's own share of the laptop's CPU.

Both would need an addition to the coordinator's sampler.

## Validity

**Assumptions**
- **Decode cost is linear in layers held**, with one constant per device and a separate head term. Checked on one x86 host with emulated heterogeneity, to within 1.3–3.2%. On ARM it is unverified.
- **Per-layer cost is equal across the Q8_0 layers.** Measured within ±1.5%. It is false for the 0.5B Q4_K_M.
- **o (everything else) does not depend on the placement.** The number of links and round trips is fixed for three endpoints, and activation size is placement-independent. Co-location breaks this assumption by design.
- **Memory follows the per-layer model at `n_ctx` 512.** It is byte-exact there. A longer context grows KV by 0.5 MiB per layer per 512 tokens.

**Correctness conditions**
- Contiguous coverage, at least one layer per endpoint, every allocation within its budget minus a margin.
- The realized counts equal the planned counts, checked before the run against the llama.cpp formula and after it against the log.
- Tokens equal to the pinned reference, so the existing gate is unchanged.
- **No correctness check is removed by ranks 1–2.** Rank 3 needs the proof gate to accept a new form of evidence. It does not drop a check.

**Complexity**
- Planner: C(L−1, N−1) × (N! with order search), about 600–4,000 evaluations for N = 3.
- DP for larger N: O(N·L²) per order.
- **No iteration count is claimed**, and none is independent of N or L.

**Failure modes, and how each shows up**

| Failure | How it shows up |
|---|---|
| Over budget | The worker refuses the buffer (budget patch): a visible FAIL |
| A phone killed under memory pressure (Android low-memory killer: up to 1,820 MiB on a 3,472 MiB-visible phone; iOS jetsam) | A heartbeat FAIL; unverified on hardware |
| A token mismatch after moving layers across ISAs | A gate FAIL, never silent |
| Stale calibration after a build change or thermal throttling | The predicted-vs-actual check flags it |
| A mis-formed equivalence class | A slower plan, never a wrong result |
| An endpoint dying mid-run | Unchanged from today: the generation is discarded (F35) |

**Hardware**
- Measured only on an x86-64 container: Xeon, 4 vCPU, with the kit's no-SIMD build and 1–2 threads per worker.
- The devices' CPUs and their 2-thread settings were never timed per node.
- Global optimality is **not** claimed: the plan is the best of those enumerated under a fitted model.

**Compatibility**
- Shares are floats the probe already accepts, at any positive value (`probe.cpp:72`, `:93`).
- Workers, apps and the RPC protocol are unchanged.
- A plan from one build is invalid for another.

**Measured vs projected**
- Every loopback number above is measured (V).
- Every device number is derived (D) from loopback costs, one laptop-alone baseline and the physical decode steps.

## Rejected approaches, and why

- **Treating layers, heads or workers as interchangeable without measurement.**
  - Layers: the 0.5B has two layer classes.
  - Heads: 2 KV heads cannot be split three ways.
  - Workers: the phones differ in budget, ISA features and bandwidth.
- **Fundamental-domain pruning.** The budgets break the symmetry of the feasible set (C).
- **Makespan balancing.** Batch-1 decode stages never overlap, so the objective is a sum. A makespan planner equalizes the wrong quantity. The same mistake was found in the speed-avenues report's re-balancer.
- **Orbit averaging.** No objective here is shown to be invariant under it, so averaging would only blur device-specific costs.
- **Tensor or head parallelism over RPC.** Measured slower (F49): every all-reduce goes through the laptop.
- **Live migration and Lyapunov re-balancing.** Within a process a dead or moved endpoint cannot be re-attached (F35), and a reload costs 34–98 s.
- **Putting the output layer on the laptop.** It costs about 4.4 laptop layer-times for at most 101 ms of logits. `sc-drop-logits` (F56) removes the same bytes for free.
- **Equivariant input derivation and descriptor elision on the workers.** About 2 ms per token, for a protocol fork and a new silent-corruption mode.
- **Putting SADE in `ShareComputeCore`.** It cannot reach the data plane. It would only reduce decisions, and it would change a contract the native split does not use.
- **A smaller model, more aggressive quantization or reduced intelligence as the speed lever.** Out of scope by the brief. Every arm here keeps the same model and tokens.

## Questions that only the physical devices can answer

1. Each device's per-layer decode cost and the head cost at 2 threads. This is the input to everything above (rank 1).
2. Whether that cost is linear in layers on ARM, and whether it holds over a longer run as the phones warm up (thermal).
3. Whether the Android phone tolerates 1,663–1,820 MiB (3B capability plans; 1,348 MiB today) against the low-memory killer, and the iPhone 1,426–1,456 MiB (1,299 MiB today) under jetsam.
4. Whether moving layers from the x86 laptop to the ARM phones keeps tokens equal to the x86-recorded reference.
5. The per-link Wi-Fi round trip and the phone-to-laptop rate the logits travel at. Both are unmeasured, and they fix o.
6. What the laptop's own relay hop and its 2-core contention between probe, worker and relay actually cost. This decides whether co-location (rank 3) saves time.
7. How the F58 dotprod and i8mm phone builds, and an AVX2 laptop build, change the costs. An AVX2 laptop (2.8× on loopback, F56) could reverse the plan's direction, so placement must be re-planned per build.
8. Whether the laptop's free-RAM floor (52–219 MiB) improves when its worker buffer disappears (rank 3).
9. Whether 2 threads is the right count on 8-core and 6-core phones with mixed big and little cores. Thread count is fixed in all three apps and was never varied.

## Map of affected files and functions

| File | Function or line | What SADE would touch | Rank |
|---|---|---|---|
| `scripts/split_cluster.py` | `run_coordinator` `:789-790` (`cfg['shares']`) | optional shares override, `plan` in `report.json` | 2 |
| `scripts/split_cluster.py` | `validate_proof` `:628-654` (`:633-635` RPC-layer regex) | planned-vs-actual count check; for rank 3, CPU-layer evidence | 2, 3 |
| `scripts/split_launcher.py` | `:164-171` (fixed budgets, coordinator args) | pass-through of a measured plan | 2 |
| `scripts/run_log.py` | `node_timing` `:326-397` | read only: the calibration source | 1, 2 |
| `native/split/probe.cpp` | `:66` (≤ 3 endpoints), `:90` (`n_gpu_layers`), `:93` (`tensor_split`) | none for rank 2; an `n_gpu_layers` config key for rank 3 (the research copy is `tools/sade-probe.diff`) | 3 |
| `.deps/llama-split/src/llama-model.cpp` | `:1599-1637` | none: re-implemented and checked in `sade_plan.llama_assign` | — |
| `.deps/llama-split/src/llama-context.cpp` | `:280-281`, `:1409` (graph reuse) | none: already on | — |
| `.deps/llama-split/ggml/src/ggml-rpc/ggml-rpc.cpp` | `:1064-1082` (`GRAPH_RECOMPUTE`), `:778-797` (no cross-dispatcher copy) | none (A, D.3 and H's remainders would need forks) | rejected |
| `native/split/CMakeLists.txt` | `:17-18` (`GGML_OPENMP` and SIMD forced off) | none here; per-build records in the capability store | 4, 7 |
| `Sources/ShareComputeCore/StagePlanner.swift` | `plan` | **none** | — |
| `Apps/AndroidWorker`, `Apps/ComputeWorker` | budget and thread literals | none | — |
| `docs/evidence/f59-sade-loopback/tools/` | `sade_plan.py`, `physical_projection.py`, `e*_predict.py`, `sade_run.sh`, `collect.py`, `sade_nodes.py` | the research prototype | — |

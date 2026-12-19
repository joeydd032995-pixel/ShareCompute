# Mathematical applicability: concepts A–H against ShareCompute's measured split

**The test applied throughout.** The brief requires that a symmetry must reduce *actual* computation or coordination work: bytes, round trips, device time, memory or copies. Reducing only the number of scheduling decisions does not count. Each concept below is held to that test, using the measurements in `docs/evidence/f59-sade-loopback/` (F59) and the recorded physical runs (F37–F57).

**Grades** follow `reports/ShareCompute speed improvement avenues.md`:
- **V**: measured in this project, or read in the repository or the pinned llama.cpp source.
- **S**: secondhand.
- **D**: arithmetic on cited inputs.
- **U**: unverified.

**The system being assessed** (V unless marked). One client process (`sc-split-probe`) drives three llama.cpp RPC workers in a star:
- **Endpoints, in a fixed order:** laptop = RPC0, Android = RPC1, iPhone = RPC2 (`scripts/split_cluster.py:32`, `:789`).
- **Placement:** each worker holds a contiguous run of layers, sized by memory budget (`:790`, `llama-model.cpp:1599-1637`).
  - The token embedding stays on the probe's CPU.
  - The output layer and a copy of the tied embedding sit on the last endpoint.
- **Batch-1 decode is one blocking round trip per link per token**, with no device-to-device path. The per-token time is approximately host + Σᵢ(RTTᵢ + Cᵢ) + 0.608 MB / BW_last + sample.
- **No two workers ever compute at the same time** during decode (per-token trace, `per_token_path.md` §6).

The objective that batch-1 decode actually minimises is therefore a **sum** over stages, not a makespan.

---

## A. Equivariant local updates

**What it would mean here.** Each worker derives its next-step state from its own previous state, by a rule that commutes with the symmetry. In this system that symmetry is the time shift t → t+1 of decode steps. The coordinator would then stop sending that state.

**Where it applies** (V, `per_token_path.md` §2 and §5)
- Four per-token inputs are recomputed on the host and sent separately to every worker on every token: `inp_pos` 318 B, `kq_mask` 826 B, `k_idxs` 322 B and `v_idxs` 322 B (1,788 B per link). Each is equivariant under the time shift: the position goes up by one, the mask gains one cell, and the indices go up by one.
- Every SET and GET also carries a 296-byte `rpc_tensor` descriptor that is identical from token to token under graph reuse: 7 × 296 ≈ 2.1 KB per link per token.

**Files and functions.** These are not ShareCompute code:
- `ggml/src/ggml-rpc/ggml-rpc.cpp`: `serialize_set_tensor` and the server's `set_tensor`;
- `ggml-backend.cpp:1665-1679` (user-input copy);
- `llama-graph.cpp:29-45` and `llama-kv-cache.cpp:1412-1428` (input construction).

**Assumptions**
- Each worker knows the token index and the KV-cache cell assignment.
- That holds for a single sequence with an append-only cache.
- It fails under KV shifting, sequence removal or multi-sequence batches.

**Heterogeneous devices.** Device type is irrelevant here: the rule is about time, not workers.

**Effect on actual work** (D)
- At most about 3.9 KB per link per token (1,788 B of inputs + about 2.1 KB of descriptors) and 4–6 fewer commands per link.
- **No round trip is saved.** These are one-way synchronous writes; the round trip is the activation GET.
- At the phones' measured 6.1 MB/s this is about 0.6 ms per link, so **about 2 ms of a 655–908 ms step**.

**Complexity.** A new RPC command plus server-side state. That is a fork-level change to `ggml-rpc`, protocol version 7.0 at the pin.

**Correctness risks**
- If a worker's derived position or mask drifts from the host's, attention is silently wrong.
- The current design is immune to that by construction.

**Things this does not claim**
- Nothing about fixed points.
- Layer-internal equivariances (permuting attention heads together with their Q/K/V/O weights) are exact functional symmetries, but exploiting them removes no work: they only relabel.

**Verdict: reject.** It saves about 0.3% of a token, at the price of a protocol fork and a new silent-corruption mode.

---

## B. Symmetry groups and equivalent worker classes

**What it would mean here.** The group G of worker permutations that leave both the cost and the constraints unchanged. Workers in one orbit are interchangeable.

**On the operator's kit G is trivial** (V)
- The three devices differ in CPU, ISA, build, memory and budget:
  - A9-9420e x86, no SIMD in the shipped build, 768 MiB budget;
  - moto g 5G (2024) with NEON and dotprod, 2,048 MiB;
  - iPhone17,5 with NEON, dotprod and i8mm, 1,536 MiB.
- Even Android and iPhone are not interchangeable:
  - their budgets differ;
  - their quoted DRAM bandwidth differs by 2–4× (S);
  - their builds report different hardware features (F57).

**Where a class did exist** (V, loopback only)
- In E3, E5 and E6 the two "fast" workers were made identical: 2 threads on the same two cores of one x86 host.
- With equal per-layer cost c, the decode time depends only on the class total, n_A + n_I.
- The split inside the class is decided by memory headroom alone (`tools/sade_plan.py`, tie-break).

**Effect on actual work: none.** It reduces decisions only:
- For N = 3 and L ≤ 36 the full search is about 600 contiguous splits per endpoint order. That is microseconds of Python.
- Collapsing equivalent workers removes at most a factor |G| ≤ 2 of that.

**What does carry weight is layer homogeneity, not worker symmetry** (V)
- Every repeating layer of Coder 1.5B Q8_0 and Qwen2.5-3B Q8_0 is byte- and type-identical: 47.434 and 78.119 MiB.
- Per-MiB compute is equal across them within ±1.5% on identical workers.
- So one number per device predicts any placement. The pre-registered model was within −1.3% to −3.2% in E3 and E5.

**This does not hold for every model** (V)
- Qwen2.5-0.5B Q4_K_M has two layer classes: 10,883,840 B and 9,717,248 B (`ffn_down` Q6_K vs Q4_K, `attn_v` Q8_0 vs Q5_0).
- Layer classes must therefore be read from the GGUF tensor table, never assumed.

**Heterogeneous devices.** Classes may only be formed from *measured* identity (same hardware string, build, threads and budget). Membership of a platform family is not enough.

**Correctness risks**
- Treating the two phones as one class changes the plan completely. In `tools/physical_projection.json`, an iPhone twice as fast moves the Coder plan from 1/16/11 to 1/3/24.
- A wrong class is a wrong plan. It is not a corrupt result: tokens are unaffected, only time.

**Verdict.** Keep it only as a tie-break and as a way to seed an unmeasured node from a measured twin. It is not a speed lever.

---

## C. Fundamental domains

**What it would mean here.** If G acts on the plan space and leaves the objective and the feasible set unchanged, it is enough to search one representative per orbit.

**Two candidate actions**

1. **Permuting identical layers** along the depth.
   - Valid for the Q8_0 models (B above): cost depends only on how many layers each device holds, not which ones.
   - Contiguity already gives that reduction. Placement is a composition of L, not an assignment.
   - The first layer (its input comes from the probe's CPU) and the output layer (always on the last endpoint) are not in the orbit and are modelled separately.
2. **Permuting equivalent workers.**
   - Valid only if the permutation also preserves the **constraints**.
   - Here it does not: Android's budget is 2,048 MiB and the iPhone's 1,536 MiB, so even with equal speeds the swap of their layer counts is not a symmetry of the feasible set.
   - Pruning to a fundamental domain would lose feasible and better plans.
   - `sade_plan.py` therefore enumerates every split and breaks ties by headroom. It does not prune.

**Effect on actual work: none.** Decisions only, and at N = 3 there is nothing worth pruning.

**Complexity.** Unpruned: C(L−1, N−1) × N! (with order search). For N > 3 the planner should switch to a dynamic programme over prefixes, O(N·L²) per order. That is still cheap at F49's 15-endpoint ceiling, though the probe caps endpoints at 3 (`probe.cpp:66`).

**Verdict: reject.** Correct reduction would have to be proved separately for every budget configuration. Not proving it is free.

---

## D. Local communication graphs

**The two graphs do not match** (V)
- The dataflow graph is a path: laptop → Android → iPhone → host.
- The communication graph is a star through the laptop. Every stage-to-stage hop is a blocking GET from worker i into a host buffer, then a SET to worker i+1 (`ggml-backend.cpp:488-509`, `:1783-1791`).
- RPC refuses copies between dispatchers (`ggml-rpc.cpp:778-797`).
- On the kit, every link, the laptop's own included, also passes through the Python relay.

**Three locality moves, with their measured or derived effect**

**1. Co-location: the laptop's layers inside the probe** (E2 and E6)
- Mechanism: `n_gpu_layers = n_layer + 1 − k` (`llama-model.cpp:1612-1620`).
- Measured (V, loopback):
  - one link and one round trip per token fewer;
  - no laptop-worker buffer (297.0 MiB Coder, 562.2 MiB 3B) and no laptop-worker weight upload;
  - tokens equal to the reference.
- **Time effect not distinguishable on loopback:**
  - +0.8% ± 1.4 at the budget placement;
  - −3.4% ± 3.7 at the capability placement (four interleaved rounds).
- On the physical laptop it would also remove:
  - the relay's double pass for the laptop's own traffic: about 10 Python copies and 2 TLS operations per byte (`coordinator_relay_apps.md` §1.2);
  - the per-run weight upload (F57 warm `upload:laptop`: 298,844,200 B in 15.1 s);
  - a separate 2-thread worker process competing with the probe and the relay for the laptop's **two** cores.
- None of these is measured on hardware (U).
- It is **not runnable through the production coordinator**, because `validate_proof` requires every node to own RPC layers (`split_cluster.py:633-635`).

**2. Choosing who holds the output layer** (endpoint order)
- The last endpoint returns the 0.608 MB logits row every token.
- Putting the laptop last moves those bytes onto loopback, but it also puts the head on the slowest CPU:
  - the head costs 4.40 (Coder) or 2.82 (3B) layer-times of that device (loopback calibration);
  - on the laptop that is about 114–140 ms or more per Coder token (D, laptop factor f = 3.7–4.6);
  - against 101 ms for the logits at 6.1 MB/s, or 22.5 ms at the relay's 27 MB/s.
- F56's `sc-drop-logits` removes the same bytes with no compute moved. Searching endpoint orders in `physical_projection.json` adds 0 ms (Coder) and 0–13 ms (3B).
- **Reject.**

**3. A direct device-to-device push**, so the chain needs one request and one response instead of three blocking round trips
- Saves 2 Wi-Fi round trips plus 2 relay passes of about 8 KB per token (D).
- At F49's emulated 5 ms per link that is about 13 ms (2%). If the Android radio's power-save wake is real (0–102 ms per phone, a hypothesis in the speed-avenues report), it could be about 100 ms (U).
- It needs:
  - a peer-to-peer RPC path, which neither the pin nor upstream has;
  - phones that accept inbound connections from each other;
  - a new pinning and authentication model (today the phones dial out to the laptop only).
- **Speculative.** Measure per-link RTT first.

**Heterogeneous devices.** All three moves are about which device is where, not about symmetry. The co-location gain is largest exactly where the laptop is the weakest node.

**Verdict.** Co-location is real work removal (memory, bytes, a link) with no time effect measurable on loopback. The physical time effect is unknown, and it costs a proof-gate change. The other two moves are rejected or speculative.

---

## E. Lyapunov functions

**What it would mean here.** A potential that decreases under local rebalancing moves, certifying that iterative re-balancing converges.

**Why it does not apply** (V)
- Nothing iterates during a run. The plan is fixed when the probe loads the model and lives for that process.
- Within a process a failed or replaced endpoint is dead for good (F35), so a re-plan means a new process and a full reload:
  - 3B warm load: about 98 s serial on the devices (F48);
  - 3B loopback with parallel loading: about 34 s (F51).
- An exhaustive search over about 600 plans is already exact under the cost model. A convergence proof would certify a computation that takes microseconds.

**What does matter is stability between runs**
- Calibrations are noisy: the host drifted 10–15% between sessions, and E6 needed interleaving.
- Re-planning on every new measurement could therefore oscillate, paying a reload each time.
- The right rule is the one `MembershipService` already uses for epochs: hysteresis and a dwell (`MembershipService.swift:9-14`). Re-plan only when the predicted gain exceeds the noise band and the reload amortises.
- Break-even is reload time ÷ saving per token: about 34–98 s ÷ 0.11–0.3 s ≈ **110–900 tokens** (D). The proof runs generate 16.
- This is a threshold rule, not a Lyapunov argument. No iteration count is claimed, and any iterative scheme's count would grow with N and L.

**Verdict: reject.** No work is removed. Use between-run planning with a gain threshold.

---

## F. Asynchronous execution without global barriers

**The barrier is a true data dependency.** In batch-1 autoregressive decode:
- token t+1's input is token t's sample;
- stage i+1 needs stage i's activation.

No barrier on the critical path is artificial except two small ones (V, `per_token_path.md` §6):
- **The per-token inputs of later stages wait for earlier stages.** RPC1's and RPC2's four inputs cannot be sent until RPC0's GET returns, although nothing in them depends on it.
  - Sending them early overlaps about 1.8 KB of synchronous writes per link with compute: about 1 ms per token (D).
- **A synchronisation before each stage-to-stage copy** (`ggml-backend.cpp:1786-1790`). With RPC's single stream it is necessary: the copy needs the data.

**Pipeline parallelism** (n_copies 4) is enabled but does nothing for batch-1 decode. It could overlap stages only across ubatches of a prompt longer than 64 tokens, which the kit never sends (D).

**Asynchrony across tokens means speculative decoding.** That changes what is computed, and the speed-avenues report assessed it.

**Verdict: reject.** About 1 ms per token.

---

## G. Symmetry-aware tensor partitioning

**What it would mean here.** Split each layer's matrices across devices along a symmetry: attention heads, or FFN columns. All devices then compute every layer at the same time. That is the only way to make decode stages concurrent.

**Measured** (V, F49)
- Tensor split over the same RPC workers gives equal tokens, but needs about **146 round trips per token per link** against about 1.
- It is **2.1–2.8× slower on loopback** and **5.6–11× slower** on an emulated Wi-Fi link.
- Every all-reduce passes through the laptop, because RPC has no device-to-device path.

**A structural bar on head symmetry** (V)
- All three models have **2 KV heads**: Qwen2.5-0.5B 14/2, Coder 1.5B 12/2, 3B 16/2.
- Two KV heads cannot be divided three ways without replicating K/V, so head-symmetric partitioning over three devices does not exist for these models.

**Critical path** (D)
- About 2 reductions per layer: 72 synchronisation points per 3B token.
- At even 5 ms per Wi-Fi exchange that is about 360 ms, more than the whole compute.

**Heterogeneous devices.** Equal partitions would make the slowest device the critical path every layer. Capability-weighted partitions break the symmetry the idea relies on.

**Verdict: reject.** It is measured slower, and a three-way head split is structurally impossible for these models.

---

## H. Reusable execution templates

**The one symmetry that demonstrably removes actual work, and it is already exploited upstream.**
- Consecutive decode steps build the same graph. That is time-translation invariance of the step graph; only input values change.
- llama.cpp reuses the graph (`llama-context.cpp:1409`), and the RPC client then sends a 13-byte `GRAPH_RECOMPUTE` instead of re-serialising the graph (`ggml-rpc.cpp:1064-1082`).

**Measured** (V, E1, loopback, bit-exact; turned off with `LLAMA_GRAPH_REUSE_DISABLE=1`)
- Upload per decode token falls 94%: 0.42 MB per token on Coder and 0.53 MB on the 3B.
- About 2.2 ms of non-compute time per token disappears on Coder.
- Round trips are unchanged.
- On the devices it is the same code and configuration, so it is inferred to be active. It is not instrumented there.

**Further template candidates**

| Candidate | Work removed | Size (D) | Cost | Status |
|---|---|---|---|---|
| Descriptor-free SET/GET by handle | about 2.1 KB per link per token, no round trips | about 1 ms per token | RPC protocol fork | reject |
| Persistent worker threadpool (`GGML_OPENMP` is forced off, so each graph compute creates and joins threads) | 1 thread create/join plus 2 buffer allocations per worker per token | microseconds to below 1 ms per token (U) | `sc-rpc-worker` change, no protocol change | cheap to measure on loopback; speculative |
| Weight-upload template across runs | the per-run upload | phones: done (F38/F39 cache). Laptop worker: uncached, 298,844,200 B and 15.1 s per F57 warm run | enable the cache for the laptop worker, or co-locate (D.1) | per-run, not per-token |
| Plan template across runs | none: the planner costs microseconds | 0 | — | decisions only |

**Verdict.** Already captured. What is left is small per token. The one sizeable remainder is per run: the laptop's 15 s weight upload, which is a locality item, not a symmetry item.

---

## The global claim, tested

**Claim.** Of the symmetries present, only the time-translation symmetry of decode steps (H) reduces actual work, and llama.cpp already exploits it. Worker and layer symmetries (B, C) reduce decisions only. The measured speed-up comes from **breaking** symmetry: placing layers by measured speed (capability placement).

**Attempted refutations**

1. **"Layer homogeneity is a symmetry, and it enabled the speed-up."**
   - It enabled the *model* that found the speed-up (B).
   - The work reduction itself (E5: Σ workers' decode compute 534 → 470 ms per token, tokens equal) comes from moving layers off a slower device. That exploits the devices' asymmetry.
   - With symmetric devices capability placement saves nothing: every placement then costs the same, and the experiment's inverse plan proves the model is not trivially flat.
   - The claim survives, with the qualification that homogeneity makes the asymmetry cheap to exploit.
2. **"Equivalence classes would matter at larger N."**
   - The probe caps N at 3, and the operator's kit has no two identical devices.
   - Even at N = 15 (F49) the unpruned search is cheap with a DP. Decisions only.
   - Survives.
3. **"Co-location (D) is a locality symmetry that removed work."**
   - It removed a link, a round trip, a buffer and an upload: real work.
   - But that comes from locality, not symmetry. It is not derived from any group action.
   - Survives as a separate, non-symmetry finding.
4. **"Graph reuse is the SADE result."**
   - It is the one symmetry result, and it is measured (E1).
   - It is upstream behaviour that is already on. Only a debug variable turns it off. It offers no further gain.
   - Survives.

**Not established**
- Whether any of this holds on the devices. No physical report has `node_timing`, so no device's per-layer cost has ever been measured.
- Whether capability placement keeps tokens equal when it moves layers from the x86 laptop to the ARM phones (rounding; F52). The current placements already compute most layers on ARM and match the x86-recorded reference, but a different split is a different computation.

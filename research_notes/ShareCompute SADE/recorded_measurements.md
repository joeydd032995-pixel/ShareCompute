> Read-only map written on 2026-12-18 for the SADE investigation, from source and recorded evidence. Nothing was built or run to produce it. Line references are into this repository and into the pinned llama.cpp checkout at `.deps/llama-split` (pin `4da6337`, with the four carried patches). The key references used by the report were re-checked against the source; the rest were not independently verified.

# Recorded measurements for a cost model of the split (read-only extraction, 2026-12-18)

**Legend.** (a) measured or executed. (b) implemented but never run there. (c) research or emulation only (secondhand or emulated). (d) my inference or arithmetic on recorded inputs.

**What I did.** I ran no build and no benchmark. I parsed the JSON with small `python3 -I` scripts and read the GGUF tensor tables of the three local model files (headers only).

**Source caveat.** `docs/evidence/f59-sade-loopback/` was written the same day; its rows are labelled "F59 (untracked)" because it was not yet committed when this map was written. It is now F59.

**Decode-step convention.** Every run generates 16 tokens from a 5-token prompt. The first token comes from the prefill logits, so `decode_ms` covers **15** `llama_decode` steps (`native/split/probe.cpp:121,133-148`; findings.md:3892-3896, F57). Below, "ms/step" is `decode_ms`/15. F43, F52 and F55 divided by 16, which flatters the rate by about 7%.

## 1. Physical-device runs

All runs are PASS, `physical-LAN`, and `matches_baseline: true`.

**Not recorded on any physical run:**
- No physical report has `node_timing`. Only the loopback reports in f56 and f59 do (`grep -l '"node_timing"'`).
- So per-node decode compute was never recorded, and no per-token median exists (no `token_ms`).
- Per-link RTT was never measured. "Wi-Fi round-trip time has never been measured" (findings.md:3604, F49).

**Same on every physical run:**
- Thread counts are 2 on every node:
  - laptop: `laptop-worker.log:1 threads=2`
  - Android: `worker-jni.cpp:11`
  - iPhone: `WorkerModel.swift:373`
  - probe: `n_threads=2` (`probe.cpp:105`)
- CPU features were first recorded in F57. They are in the device table at the end of this section.

| Run (evidence `report.json`) | Date (UTC) | Model | prefill_ms | decode_ms | ms/step | tok/s (15/dec; 16/dec) | Layers L / A / I (slots) | Bytes from worker per graph, L / A / I (whole-run ÷ 16) |
|---|---|---|---|---|---|---|---|---|
| F37 `physical-three-device/` | 2026-10-07 | 0.5B Q4_K_M | 1,942.4 | 5,489.0 | 365.9 | 2.73; 2.91 | 0-4 / 5-16 / 17-24 (5/12/8) | 4,553 / 4,553 / 607,823 |
| F39 cold `physical-weight-cache/cold` | 2026-10-08 | 0.5B | 780.4 | 5,211.7 | 347.4 | 2.88; 3.07 | same | 4,561 / 4,573 / 607,835 |
| F39 warm | 2026-10-08 | 0.5B | 739.9 | 4,913.5 | 327.6 | 3.05; 3.26 | same | same |
| Laptop alone, 0.5B (`baseline.log:1739` SC_RESULT), F37 / F39c / F39w | | 0.5B | 3,553.6 / 2,632.1 / 2,592.9 | 10,885.4 / 9,900.1 / 9,281.1 | 725.7 / 660.0 / 618.7 | 1.38-1.62 | all on the laptop | — |
| F43 cold `physical-3b-capacity/cold` | 2026-10-10 | 3B Q8_0 | 11,321.2 | 11,623.8 | 774.9 | 1.29; 1.38 | 0-6 / 7-23 / 24-36 (7/17/13) | 10,316 / 10,345 / 607,837 |
| F43 warm | 2026-10-10 | 3B Q8_0 | 12,419.3 | 13,621.4 | 908.1 | 1.10; 1.17 | same | same |
| F45 cold `physical-f45-logging/cold` (62e5b42) | 2026-10-11 | 3B Q8_0 | 15,301.3 | 12,230.0 | 815.3 | 1.23; 1.31 | same | same |
| F45 warm | 2026-10-11 | 3B Q8_0 | 14,012.7 | 12,993.8 | 866.3 | 1.15; 1.23 | same | same |
| F48 warm `physical-f48-spans/warm` (eec404d) | 2026-10-11 | 3B Q8_0 | **28,946.4** | 11,458.9 | 763.9 | 1.31; 1.40 | same | same |
| F55 cold `physical-f55-coder/cold` (06d7893) | 2026-10-26 | Coder 1.5B Q8_0 | 2,904.2 | 10,035.0 | 669.0 | 1.49; 1.59 | 0-5 / 6-18 / 19-28 (6/13/10) | 7,754 / 7,773 / 607,829 |
| F55 warm | 2026-10-26 | Coder | 2,314.5 | 10,603.3 | 706.9 | 1.41; 1.51 | same | same |
| F57 cold `physical-f57-cpu-report/cold` (936c69b) | 2026-11-19 | Coder | 2,398.8 | 9,826.1 | 655.1 | 1.53; 1.63 | same | same |
| F57 warm | 2026-11-19 | Coder | 3,299.6 | 10,122.1 | 674.8 | 1.48; 1.58 | same | same |

**Notes on the physical runs:**
- **Graph calls.** Each node made 16 graph calls (`workers.*.graph_calls`), one per node per token.
- **Return bytes are identical on loopback (a).** `bytes_from_worker` is byte-identical to the loopback runs:
  - Coder 124,058 / 124,373 / 9,725,258 (`f56.../report-coder.json`).
  - 3B 165,063 / 165,513 / 9,725,393 (`capacity-loopback/pooled-report.json`).
- **Return bytes are deterministic and independent of the network (d).** The iPhone figure is one F32 logits row (607,744 B) plus framing (findings.md:3899).
- **Prefill vs decode step (d).** Prefill ÷ step is:
  - 3.3-4.9 for Coder (F57 quotes 3.7-4.9 for its own pair: findings.md:3898)
  - 2.3-5.3 for 0.5B
  - 13.7-18.8 for 3B, and **37.9** in F48
  - F48's ≥25 s prefill excess is unattributed (findings.md:3445-3449).
- **Measured link and transfer rates:**
  - Phone weight stream: 5.68 MB/s aggregate (findings.md:3019), 6.09 MB/s iPhone and 6.18 MB/s Android sequential (findings.md:3247).
  - Phones loading at the same time: 3.2 + 3.6 = 6.8 MB/s (findings.md:3792).
  - Relay to the laptop's own worker: 27.1 MB/s (findings.md:3408).
  - The phone-to-laptop uplink, which carries the logits, was never measured.

**Device facts:**

| Device | Hardware | `compiled=` | `hardware=` |
|---|---|---|---|
| Laptop | AMD A9-9420e, 2 cores, 3,973 MiB; `host_memory.total_bytes` 4,166,377,472 | none | avx, avx2, fma, f16c, bmi2 |
| Android | moto g 5G 2024, Android 15; `total_mib` 3,472 (`android-log.jsonl`) | neon | dotprod |
| iPhone | iPhone17,5, iOS 26.3.1; `device_ram_mb` 7,718 (`iphone-events.jsonl:1`) | neon | dotprod, i8mm |

- CPU features are from findings.md:3879-3881, `cold/laptop-worker.log:2` and the phones' `native_cpu` line 1.
- Android SoC per secondary sources (c): Snapdragon 4 Gen 1, 2×A78 at 2.0 GHz + 6×A55, about 17 GB/s (`phone_accelerators_thermal.md:14`).
- iPhone (c): A18-class, 60 GB/s theoretical (`phone_accelerators_thermal.md:72`).
- The laptop's minimum free RAM was 52.6-219 MiB in the F45-F57 runs (`host_memory.min_available_bytes`). F37 had about 1.2 GB free (F40 text).

## 2. Loopback runs

**Worker threads.** 2 per worker everywhere:
- coordinator: `scripts/split_cluster.py:387`
- F49/F56 harness: `runp.sh:17`
- F59 harness: `sade_run.sh:20`. E3 and E5 used `WTHREADS=1,2,2` with taskset pinning (F59 README:82-90).

**Hosts.** 4-core Xeon at 2.10 GHz (F27; F56 README: AVX2 and AVX-512 present), but the builds use `compiled=none` (`native/split/CMakeLists.txt:17-19` forces SIMD off).

**Host speed varies about 2.2× for identical flags.** Coder Σ worker compute is 485-508 ms on the F56 host and 215-252 ms on the F59 host. Checksum rates: F56 693-758 MiB/s, F54 1,048, F59 738-1,061.

| Run | Model | decode_ms → ms/step, or median `token_ms` | Per-node decode ms/graph, L / A / I | other ms (share) | Per link per token, c2s / s2c (MB) |
|---|---|---|---|---|---|
| F27 (findings.md:1408-1414), llama-cli, 128 tokens | 0.5B Q4_K_M | PP / TG t/s: local 217.3 / 24.9; 1 peer 112.5 / 27.6; 2 peers 117.7 / 27.4 | — | — | — |
| F36 `three-device-split/success.json`, 24 tokens | 0.5B | 3,766.4 → 163.8 per step (÷23); prefill 568.0 | — | — | — |
| F40 `capacity-loopback/pooled-report.json` | 3B Q8_0 | 7,027.0 → 468.5; prefill 1,038.6; wall 31.1 s | — | — | — |
| F49 `tensor/f_layer05` / `f_tensor05` | 0.5B, layer / tensor | 3,071.4 / 8,649.3 (window 0.19 / 0.57 s per token) | — | — | layer: 0.006 / 0.004, last link 0.608; tensor: 19.99 / 13.94 / 8.44 c2s |
| F49 `f_layer3b` / `f_tensor3b` | 3B, layer / tensor | 8,044.8 / 16,430.7 (window 0.47 / 1.07 s) | — | — | see section 3 |
| F49 emulated link [worker, not re-run] (c) | 3B | layer 0.55-0.62 s/token; tensor 6.4-6.6 s; prefill 8.65 vs 1.24 s (findings.md:3579) | — | — | — |
| F54 `report-coder-loopback.json` | Coder | 3,912.7 → 260.8; prefill 517.7 | — | — | — |
| F54 `report-qwen3b-q4-loopback.json` | 3B Q4_K_M | 7,112.4 → 474.2; prefill 1,174.2 | — | — | — |
| F56 base 1-3 (`avx2-ab/base-*`) | Coder | median 510.5 / 493.3 / 502.1 | 87.4-90.2 / 189.9-196.7 / 206.5-210.1 | 7.9-15.3 (1.6-3.0%) | — |
| F56 AVX2 1-3 | Coder | median 177.4 / 179.1 / 184.6 | 31.2-33.9 / 65.4-73.2 / 69.7-77.8 | −0.3 to 11.1 | — |
| F56 `node-timing/report-coder.json` | Coder | median 525.2 | 91.95 / 199.65 / 216.5 | 17.05 (3.2%) | — |
| F56 `report-proof-gate.json`, 24 tokens | 0.5B | median 172.5 | 26.27 / 61.64 / 76.96 | 7.68 (4.5%) | — |
| F56 backend sampling (`backend-sampling/*/decode-window.txt`) | Coder | window 0.47-0.49 s | — | — | last link s2c: cpu 0.608, keep 0.608 (3.8 turns), drop **0.000** (1.9 turns) |
| F59 (untracked) `coordinator/base-coder-1` | Coder | median 230.1 | 40.83 / 89.02 / 93.49 | 6.73 (2.9%) | — |
| F59 E4, TLS r1 / r2 and plain r1 / r2 | Coder | 221.4 / 257.5 and 220.5 / 241.6 | 39.5-47.3 / 84.7-99.8 / 90.4-105.9 | 4.95-6.09 | — |
| F59 E1, reuse on (4 runs) / off (2 runs) | Coder | 220.9-228.2 / 221.6-229.3 | 39.6-41.2 / 85.7-88.6 / 89.9-93.7 | 3.3-6.8 | on: 0.009 ×3 / 0.006, last 0.608. off: 0.097 / 0.198 / 0.143 c2s |
| F59 E1b, reuse on / off | 3B Q8_0 | 439.2 / 436.6 | 76.5 / 184.4 / 171.6 and 76.0 / 182.8 / 170.1 | 6.7 / 7.6 | on: 0.011 ×3 / 0.008, last 0.608. off: 0.113 / 0.258 / 0.189 |
| F59 E2, laptop layers inside the probe | Coder | 220.6, 221.5 (control 225.3, 222.8) | A 85.6-86.1, I 90.9 | 44 (in-process layers) | 2 links instead of 3 |
| F59 E3, emulated 1-thread laptop | Coder | budget 265.4 / 266.2; capability 224.9 / 229.3; inverse 311.4 / 311.9 | budget: 78.3-80.7 / 88-94 / 93-95 | — | unchanged |
| F59 E5, emulated | 3B | budget 532.6 / 540.2; capability 466.3 / 455.9 | budget: 151-157 / 200-203 / 177-180 | — | unchanged |

**Load-phase measurements (a, loopback 3B, F51, findings.md:3677-3693):**
- Warm load about 28 s: hashing 4.4 s (16%), hash-check round trip 22.0 s (78%), sending 1.2 s.
- Cold load about 45 s: 4.4 s, 29.6 s (68%), 9.7 s.
- `split_generation`: serial 50.1 / 48.0 s; parallel 34.3 / 33.1 s.
- Relay TLS throughput: 140-146 MiB/s.

**Loopback RTT is not a link measurement (a).** The kernel RTT medians are 0.13-9.9 ms on the laptop tunnel and 0.015-0.61 ms on the phones' tunnels (`node_timing.*.decode_rtt_ms`). F56 attributes the 7 ms median to delayed ACKs and scheduling, "not a ping".

**Derived per-MiB decode compute (d, from the measured per-graph times ÷ the weight MiB each node holds):**

| Host, build | Rate (ms per MiB) |
|---|---|
| F59 host, Q8_0, 2 threads | Coder 0.137-0.141; 3B 0.136-0.140 |
| F56 host, Q8_0 | 0.307-0.326 |
| F56 host, AVX2 | 0.105-0.119 |
| F56 host, 0.5B mixed-quant layers | 0.518-0.529 |
| F56 host, 0.5B iPhone slot (includes Q8_0 output) | 0.375 |
| F59 emulated 1-thread worker | 0.275-0.290 |

- **Equivalence holds on identical hardware.** Per-MiB cost is equal across the three workers, and the output layer costs the same per MiB, within ±1.5%.
- **Quant type matters.** On the F56 host the mixed layers cost 1.6-1.7× more per MiB than Q8_0.
- **Loopback decode is almost all compute (a).** Non-compute ("other") is 1.6-6.2% of a token.

## 3. Per-token traffic decomposition, layer split, 3 workers

| Term | Value | Evidence | Cat |
|---|---|---|---|
| Logits return, last link only | 151,936 × 4 = **607,744 B**; physical counter 607,823-607,837 B/graph in every physical report; identical for 0.5B, Coder and 3B (same vocabulary) | findings.md:3573; :3899; `workers.iphone.bytes_from_worker` | a |
| Activation per hop (F32 n_embd) | 3,584 / 6,144 / 8,192 B (0.5B / Coder / 3B); proxy s2c 0.004 / 0.006 / 0.008 MB on non-final links | F49 `f_layer05`, `f_layer3b`; F59 runs | a (size); format F32 inferred (findings.md:3574) |
| Crossings per token | 5 activation transfers through the laptop star plus the logits; 40,960 B of activations on 3B | findings.md:3728 | d (F52) |
| Client to worker per link | 0.011 / 0.011 / 0.010 MB (3B); 0.009 (Coder); 0.006 (0.5B) | findings.md:3567; F59 runs | a |
| Command overhead with graph reuse on (`RPC_CMD_GRAPH_RECOMPUTE`) | c2s minus activation ≈ **2.4-2.9 KB** per link per token (proxy resolution 1 KB) | mechanism: `ggml-rpc.cpp:1064-1082`, `llama-context.cpp:1409` (F59 README:49-51) | d |
| Serialized graph with reuse off | c2s +0.088-0.247 MB per link per token, about **13.4-14.7 KB per placement slot** (proportional to layers held) | F59 `e1-reuse0-*`, `e1b-3b-reuse0` | a (untracked) + d |
| Round trips | 2.0 / 1.9 / 1.9 direction switches = about 1 exchange per link per token | findings.md:3569-3571 | a |
| Tensor split | c2s 42.4 / 28.9 / 16.2 MB; s2c 1.28 / 0.87 / 0.80 MB; 289 / 145 / 145 switches; 73 all-reduces and 292 copies per token [worker] | findings.md:3567-3571 | a |
| Pinned backend sampler | still 0.608 MB, plus a second fetch (3.8 turns) | findings.md:3806-3816 | a (loopback) |
| `sc-drop-logits` | 0.000 MB (1,418 B per run instead of 9,725,258), tokens equal | findings.md:3806-3816 | a loopback; b on device |
| Co-location (E2) | removes 1 link and 1 round trip per token; about 0.5 ms on loopback | F59 README:65-80 | a (untracked) |
| TLS | about 0.75 ms per token on loopback | F59 README:120 | a |
| Time at 48 Mbit/s (6 MB/s) | logits 101.3 ms, activations 4.7 ms; Q8_0 activations save 3.45 ms, F16 2.35 ms; RTT 11 ms assumed (1 + 5 + 5 emulation); modelled total about 118 ms | findings.md:3728-3729; report:31-33 | d |
| Logits at the relay's 27 MB/s | 22.5 ms | report:31 | d |

## 4. Model architecture

From `split.log` `print_info` lines and the GGUF tables read this session.

| Model | File B | Layers | n_embd | n_ff | heads / kv | Vocab | Per-layer bytes | Output / embedding |
|---|---|---|---|---|---|---|---|---|
| Qwen2.5-0.5B Q4_K_M (6.16 BPW) | 491,400,032 | 24 | 896 | 4,864 | 14 / 2 | 151,936 | **Not uniform:** 12 layers of 10,883,840 B (attn_v Q8_0, ffn_down Q6_K: layers 0,1,3,6-10,13,16,19,21) and 12 of 9,717,248 B (attn_v Q5_0, ffn_down Q4_K); other weights Q5_0 | output Q8_0 144,643,072 B (137.94 MiB, about 14 layers); token_embd Q5_0 89.26 MiB |
| Coder-1.5B Q8_0 | 1,894,532,160 | 28 | 1,536 | 8,960 | 12 / 2 | 151,936 | **All 28 identical:** 49,737,728 B (47.434 MiB), all Q8_0 | output Q8_0 247,959,552 B (236.47 MiB = 4.99 layers); token_embd the same size, on the probe |
| Qwen2.5-3B Q8_0 | 3,616,088,480 | 36 | 2,048 | 11,008 | 16 / 2 | 151,936 | **All 36 identical:** 81,913,856 B (78.119 MiB), all Q8_0 | output 330,612,736 B (315.30 MiB = 4.04 layers); token_embd the same |
| Qwen2.5-3B Q4_K_M | 2,104,932,768 | 36 | — | — | — | — | **Not recorded** (the file is not on this disk) | F54 run-allocated 328 / 757 / 831 MiB for 7 / 17 / 13 slots |

**Node byte loads (a, `load_tensors` buffer sizes):**

| Model | Laptop | Android | iPhone (includes output) | Probe (`CPU_Mapped`, embedding) |
|---|---|---|---|---|
| 3B Q8_0 | 546.83 | 1,328.03 | 1,252.73 | 315.30 |
| Coder | 284.60 | 616.64 | 663.38 | 236.47 |
| 0.5B | 49.67 | 118.99 | 205.04 | 89.26 |

All values are MiB.

**Buffer sizes on the last node (a):**
- Compute buffer: 39.2-39.9 MiB on the last node against 5.4-11.8 MiB elsewhere.
- KV cache: about 0.5 MiB per layer at `n_ctx` 512.
- Graph: 822 / 958 / 1,230 nodes, 4 splits.

**3B Q4_K_M layer mix (d).** The pinned recipe (`src/llama-quant.cpp:434-436,556-557,612-617`) would give Q6_K `attn_v` and `ffn_down` in 18 of 36 layers. But the 0.5B file's Q6_K pattern does **not** match that recipe: for n=24 the recipe gives layers 0,1,2,5,8,11,14,17,20-23. So the 3B Q4_K_M layer mix must be read from its file before modelling.

## 5. F52 ceiling, F55 gap, and what is unattributed

**F52 ceiling, about 3-5 tok/s (d, findings.md:3730).**
- Inputs:
  - Phone DRAM floors from soft figures (c):
    - iPhone 1.36 GB at 25-40 GB/s (CPU) or 20-33 GB/s (GPU): 0.03-0.07 s.
    - Android 1.41 GB at 17 GB/s × 50-70%: 0.12-0.17 s.
    - Source: `phone_accelerators_thermal.md:76`.
  - Zero network.
  - An "instant laptop" (its 546.8 MiB stage costed at 0).
  - A sum of stage times, not the maximum.
- **The stated inputs actually give 1/(0.15 to 0.24 s) = 4.2-6.7 tok/s, not 3-5 (d).**
- The floors assume the stages are bandwidth-bound. F56's AVX2 result (2.6-2.8× with the same bytes) shows the shipped no-SIMD x86 build is compute-bound. The phone builds also lack dotprod and i8mm (F57). So the floors are lower bounds (d).
- Measured anchor: 3B on loopback is 2.1-2.3 tok/s (468.5 ms/step from F40; 437-439 ms median from F59).

**F52 gap attribution (d, findings.md:3729; report:33).**
- Physical 0.73 / 0.85 s against loopback 0.44 s (both ÷16): gaps of 287 / 412 ms. The modelled 118 ms explains 41% / 29%.
- Per step: gaps of 306 / 440 ms, so 39% / 27%.
- Removing all network gives at most +16-19%.
- 0.3-0.6 s per token is unmeasured: laptop stage, relay, phone compute above floor, radio wake (report:41).

**F55, 2.6-2.7× (a, findings.md:3790).**
- 10,035-10,603 ms against F54's 3,912.7 ms. Per step 669-707 against 260.8 ms, about +0.41-0.45 s per step.
- **The floor depends on the host (d).** The same flags on the F56 host gave 7,817-7,918 ms, which makes the ratio 1.27-1.36×. On the F59 host (3,558-4,204 ms) it is 2.4-3.0×.
- Halving the weights bought 15-25% (findings.md:3790).

**Two-point fit, Q8_0 only (d).**
- Each node's bytes roughly double from Coder to 3B (×1.89-2.15).
- Mean per step: Coder 676.5 ms, 3B 825.7 ms. So the size-dependent compute is about 149 ms for Coder, and the size-independent remainder is about 0.53 s per step.
- **The 0.5B contradicts a constant remainder.** It runs at 328-366 ms per step with the same 0.608 MB logits, so the remainder varies by session, build or laptop memory. The 0.5B runs had about 1.2 GB free; the Coder and 3B runs had 53-219 MiB.

**Unattributed in the record:**
- F55's per-token split into network, relay, phone compute and logits (findings.md:3798).
- Which device is slowest (findings.md:3907).
- F48's 29 s prefill: waiting or computing (findings.md:3445-3449).
- F57's prefill of 3.7-4.9 steps (findings.md:3898).

## 6. Per-device compute speed

**No physical per-device or per-layer compute time has ever been recorded.** F57 (findings.md:3907) and the F59 README ("What this does not show") both say so.

| Comparison | Ratio | Basis | Cat |
|---|---|---|---|
| Laptop alone vs loopback Xeon, 0.5B whole model (2 threads) | 618.7-725.7 vs 163.8-172.5 ms/step: **3.6-4.4× slower**; 1.66-1.94 ms/MiB | `baseline.log:1739`; `success.json`; f56 proof-gate | d (cross-host, includes sampling) |
| Phones vs laptop, 0.5B split | Laptop slice pro rata 82-97 ms, leaving phones plus network ≤ 245-284 ms for 324 MiB: phones **≥ 2.2-2.3× faster per byte** (lower bound) | F37/F39 reports | d |
| Laptop's share of a Coder step | If 3.6-4.4× carries over to Q8_0: 315-405 ms of 655-707 (47-62%) | F56 laptop 87-92 ms × ratio | d (stacked assumptions) |
| iPhone vs Android at DRAM floors | iPhone about 2.1-4.7× faster per byte | `phone_accelerators_thermal.md:14,72,76` | c |
| Cache-hit load (flash read + hash, not matmul) | 3B warm: iPhone 37.3 vs Android 36.5 MB/s; Coder warm: 72.2 vs 27.6 MB/s | findings.md:3411; :3900 | a |
| Laptop SHA-256 vs container | 134-150 vs 695-1,061 MiB/s; the container alone varied 29× with load (F44) | `model_checksum.mib_per_s` | a |
| Laptop relay vs container relay | 27.1 MB/s vs 140-146 MiB/s | findings.md:3408, :3693 | a |
| Emulated slow / fast worker | 1.89× (Coder), 1.81× (3B), from 1 vs 2 threads | F59 README:101 | a (emulation) |
| x86 AVX2 vs shipped build | 2.6-2.8× per stage | findings.md:3820-3824 | a (loopback; not run on the laptop) |

## Takeaways for SADE (d)

1. **Equivalence and templates are already exploited at the pin.**
   - Q8_0 layers are byte- and type-identical.
   - Per-byte cost is equal across identical workers.
   - Graph reuse already removes the per-layer template bytes (about 14.5 KB per slot) and leaves about 1 round trip per link per token.
2. **The dominant byte term is the vocabulary-bound logits row.** It is identical for every model.
3. **The physical remainder is about 0.3-0.6 s per token.** It is large, varies between sessions, and has never been timed per node. A physical run with `node_timing` is the prerequisite for any cost-model claim about the devices.

**Files:** `/home/user/ShareCompute/findings.md`, `/home/user/ShareCompute/docs/evidence/` (`physical-*`, `f49-*`, `f54-*`, `f56-*`, `capacity-loopback`, `three-device-split`, `f59-sade-loopback` — untracked), `/home/user/ShareCompute/reports/ShareCompute speed improvement avenues.md`, `/home/user/ShareCompute/research_notes/ShareCompute speed improvement avenues/phone_accelerators_thermal.md`.

**Scratch parsers:** two small read-only `python3 -I` scripts (a report summariser and a GGUF tensor-table reader), not kept.
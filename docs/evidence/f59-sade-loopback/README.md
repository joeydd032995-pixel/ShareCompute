# F59 evidence — SADE loopback experiments (2026-12-18)

Loopback only. **Nothing here ran on a physical device.** Every run was on one x86-64 Linux container
(4 cores, 16 GB), the pinned runtime `4da6337767f973e2b4d0797e5b323d77d8565e4a` with the four carried
patches, built by `scripts/build_split_runtime.py` (default flags: no AVX2) from ShareCompute `309d78b`.
Models: `models/split-coder.gguf` (Qwen2.5-Coder-1.5B Q8_0) and `models/split-capacity.gguf`
(Qwen2.5-3B Q8_0), both checksum-verified by `scripts/download_split_model.py`.

The question these runs answer is the SADE brief's overriding requirement: does a symmetry idea reduce
**actual** computation or coordination work (bytes, round trips, device time), not only the number of
scheduling decisions? The report is `reports/ShareCompute SADE feasibility.md`; the finding is F59.

## What is here

| Path | What |
|---|---|
| `runs/*.json` | one summary per harness run (`tools/collect.py`): config, layer placement read from the probe's own log, token check against the pinned reference, per-token times, per-worker decode compute (`tools/sade_nodes.py`), per-link bytes and direction switches per decode token (F49's `analyze_decode_window.py`) and whole-run proxy counters |
| `coordinator/*.report.json` | `report.json` from the production coordinator (`scripts/split_cluster.py loopback`, relay and TLS included): the unmodified baseline and E4 |
| `tools/sade_run.sh` | F49's `runp.sh` plus three switches: `EXTRA_CFG` (JSON merged into the probe config), `WTHREADS` (per-worker thread count) and `WCPUS`/`PROBE_CPUS` (`taskset` pinning). Unset, it runs what `runp.sh` runs |
| `tools/sade-probe.diff` | a research-only copy of `native/split/probe.cpp` that reads `n_gpu_layers` and `threads` from its config. Used only for E2 and its control. Production code is unchanged |
| `tools/sade_nodes.py` | per-worker decode ms per graph from the workers' own `SC_STATS` (`compute_ns`, `graph_calls`; llama-timing.patch) |
| `tools/e3_predict.py`, `tools/e5_predict.py`, `tools/e6_predict.py` and their `*_prediction.json` | the cost model and the plan search, **written and run before** the placement runs they predict |
| `tools/sade_plan.py` | the planner prototype (standard library only, nothing in the kit imports it): cost and memory model, exhaustive contiguous-split search with an optional endpoint-order search and memory margin, and the step that turns a plan into `tensor_split` shares, re-checked against a float32 re-implementation of llama.cpp's placement formula. `python3 -I tools/sade_plan.py` reproduces all eight recorded placements from their shares, checks that every 3-way split of 24, 28 and 36 layers is realised exactly, and re-derives E5's pre-registered plan. A negative control (split points at `(c+0.5)/total` instead of `(c-0.5)/total`) fails 1,284 of the 1,292 cases, so the check can fail |
| `tools/physical_projection.py`, `tools/physical_projection.json` | what capability placement could be worth on the operator's devices, **derived, not measured**: the planner run over a grid of assumed device speeds (laptop factor f = 3.7 and 4.6, phone ratio r = 2, 3, 5, iPhone equal to or twice the Android, memory margin 0 or 64 MiB), each saving subtracted from the recorded physical decode steps. `--summary` prints one line a scenario |
| `runs/local-calibration.json` | the 0.5B and Coder models run whole inside the probe (no workers), 2 threads on two cores, three times each: the same-host denominator for the laptop speed factor in the report (F37's laptop-alone 0.5B decode against this) |

Reproduce a run (from the repository root, after building and downloading the models):

```bash
export SCRATCH=/some/scratch F49_TOOLS=$PWD/docs/evidence/f49-endpoints-and-tensor/tools REPO=$PWD
T=docs/evidence/f59-sade-loopback/tools
# E3 capability placement under the emulated slow laptop:
PROBE=$PWD/build/desktop/bin/sc-split-probe PROBE_CPUS=0 WTHREADS=1,2,2 WCPUS="1;2-3;2-3" \
  bash $T/sade_run.sh e3-cap-r1 $PWD/models/split-coder.gguf layer 3 0.03,0.47,0.50 768,2048,1536 32 0 0
python3 -I $T/collect.py $SCRATCH/tp/out/e3-cap-r1 3 native/split/reference-coder.json
```

The harness speaks to the workers through F49's counting proxies, **not** through the coordinator's relay and
TLS, so its "non-compute" column is smaller than a production run's (E4 measures the difference).

## Token equality

All 40 harness runs match the pinned reference (`reference-coder.json` or `reference-capacity.json`) on the
16 tokens it holds; the 32-token runs of one model also agree with one another on all 32. All five coordinator
runs are `PASS` with `matches_baseline: true`. Every experiment below is therefore **bit-exact in its tokens**;
none of them changes what is computed, only where, how it is described on the wire, or which process does it.

## Results

### E1 — reusing the decode step's graph (the "reusable execution template")

Consecutive decode steps build the same graph, so llama.cpp reuses it (`src/llama-context.cpp:1409`) and the RPC
client then sends `RPC_CMD_GRAPH_RECOMPUTE` (a device number) instead of the serialized graph
(`ggml/src/ggml-rpc/ggml-rpc.cpp:1064-1082`). It is **on by default**; `LLAMA_GRAPH_REUSE_DISABLE=1` turns it off.

| Model, per decode token | upload, links 1/2/3 (MB) | non-compute, ms | median token, ms |
|---|---|---|---|
| Coder 1.5B, reuse on (4 runs incl. E2 control) | 0.009 / 0.009 / 0.009 | 3.99, 5.05, 3.31, 5.02 | 220.9, 228.2, 225.3, 222.8 |
| Coder 1.5B, reuse off (2 runs) | 0.097 / 0.198 / 0.143 | 6.82, 6.30 | 229.3, 221.6 |
| 3B Q8_0, reuse on | 0.011 / 0.011 / 0.011 | 6.67 | 439.2 |
| 3B Q8_0, reuse off | 0.113 / 0.258 / 0.189 | 7.62 | 436.6 |

Reuse removes 94% of the upload bytes (0.42 MB a token on Coder, 0.53 MB on the 3B) and about 2.2 ms of
non-compute time on Coder (means 4.34 vs 6.56 ms; two to four runs, so treat it as an estimate). Round trips are
unchanged: one request/response pair per link per token either way. Token time is not distinguishable on
loopback. Download is unchanged and dominated by the 0.608 MB logits row on the last link (F52, F56).

### E2 — the co-located node's layers in the probe itself (locality)

`n_gpu_layers = n_layer + 1 - k` keeps layers `0..k-1` on the probe's own CPU backend
(`src/llama-model.cpp:1612-1620`). With k = 6 the placement is identical to the baseline's (CPU 0-5,
RPC 6-18, RPC 19-28 incl. output), so compute is the same work.

| Coder 1.5B | links | round trips/token | median token, ms |
|---|---|---|---|
| control: same research probe, 3 RPC workers | 3 | 3 | 225.3, 222.8 |
| laptop layers in-process, 2 RPC workers | 2 | 2 | 220.6, 221.5 |

One link and one round trip per token fewer, and no upload or worker buffer for the co-located node's weights
(they stay in the probe's memory-mapped model file). On loopback the saved hop is worth about 0.5 ms, inside
the noise. Side effect: llama.cpp's pipeline parallelism (prefill only) switches off when
`n_gpu_layers <= n_layer` (`src/llama-context.cpp:429-434`). **Not runnable through the production coordinator as
is:** `validate_proof` requires every node to own RPC layers (`scripts/split_cluster.py:632-639`).

### E3 and E5 — placing layers by measured speed instead of by memory budget

Heterogeneity is **emulated**: the "laptop" worker gets 1 thread pinned to core 1, the "android" and "iphone"
workers 2 threads on cores 2-3 (a layer split computes one stage at a time, so they never compete), the probe
core 0. The cost model, pre-registered in `tools/e*_predict.py` from one calibration run, is

T(n) = Σᵢ nᵢ·cᵢ + c_head + o

with cᵢ the per-layer decode cost of node i, c_head the output layer and o the non-compute remainder. The two
fast workers are treated as one equivalence class (the same cᵢ).

| Run | placement (laptop / android / iphone) | predicted ms | measured ms (median token) | error |
|---|---|---|---|---|
| E3 Coder, budget (current rule) | 6 / 13 / 9 + head | 265.8 (calibration) | 265.4, 266.2 | — |
| E3 Coder, capability | 1 / 14 / 13 + head | 234.6 | 224.9, 229.3 | −3.2% |
| E3 Coder, inverse (deliberately bad) | 14 / 7 / 7 + head | 315.7 | 311.4, 311.9 | −1.3% |
| E5 3B, budget (current rule) | 7 / 17 / 12 + head | 532.6 (calibration) | 532.6, 540.2 | — |
| E5 3B, capability under the real budgets | 1 / 23 / 12 + head | 474.7 | 466.3, 455.9 | −2.9% |

Calibrated costs: Coder c_slow 13.24, c_fast 7.01, c_head 30.85 ms; 3B c_slow 21.62, c_fast 11.96,
c_head 33.70 ms (a 1.8-1.9x emulated speed ratio). E5's plan was found by exhaustive search over the
integer placements that fit 768 / 2,048 / 1,536 MiB; its predicted peaks were 79 / 1,824 / 1,299 MiB and the
measured peaks 90 / 1,820 / 1,299 MiB (the laptop's fixed buffers, about 10 MiB, are outside the per-layer
model). The capability plan cut the 3B token time by 14.0% and the sum of the workers' decode compute from
534 to 470 ms a token (means of two runs): **less device time, the same arithmetic, the same tokens.**

Noise: E5's capability run 1 shows a sum of mean per-graph compute 20 ms above its median token time
(`e5-cap-r1.json`), so single per-node figures carry about ±5%.

### E6 — placement and locality together, each effect isolated (the 2×2)

The same emulation as E3 (laptop 1 thread on core 1; phones 2 threads on cores 2-3), Coder 1.5B, 32 tokens. The
two "local" arms compute the laptop's layers inside the research probe (`n_gpu_layers` 23 or 28, `threads` 1,
probe pinned to core 1, the resources E3 gave the laptop worker); the two "rpc" arms are E3's configuration on the
production probe. Prediction, written first: `tools/e6_predict.py` / `e6_prediction.json` (placement about −31 ms,
locality about −0.5 ms). The four arms were run interleaved, four rounds (`runs/e6f-*`), because the host drifted:
the budget arm took 265 ms in E3's session and 272-299 ms in this one.

| Arm (laptop / android / iphone) | median token, ms (4 rounds) | mean | paired change against budget-rpc, mean ± sd |
|---|---|---|---|
| budget, rpc (6 / 13 / 9 + head) | 294.5, 299.4, 272.1, 284.3 | 287.6 | — |
| capability, rpc (1 / 14 / 13 + head) | 270.6, 268.5, 250.1, 241.6 | 257.7 | −10.4% ± 3.3 (all four rounds negative) |
| budget, local (6 in the probe / 13 / 9 + head) | 293.8, 305.9, 277.0, 282.3 | 289.7 | +0.8% ± 1.4 |
| capability, local (1 in the probe / 14 / 13 + head) | 258.0, 246.6, 248.1, 241.3 | 248.5 | −13.5% ± 3.8 |

Placement is the effect: −10.4% here, −14.6% in E3's session, against a predicted −11.7%. Locality changes the
token time by +0.8% at the budget placement and −3.4% ± 3.7 at the capability placement (two rounds about 0, two
−5% and −8%); neither is distinguishable from the host's noise, as predicted. What locality removes is not time
on loopback but a link, a round trip a token, the laptop worker's 297 MiB buffer and its weight upload. A first,
non-interleaved pair of each local arm (`runs/e6-bl-*`, `e6-cl-*`: 275.1, 278.7 and 256.2, 252.4 ms) ran 4-9% above
the absolute prediction, and so did that session's phone workers on identical work, which is why the block above
was interleaved. All 20 E6 runs match the reference prefix.

### E4 — the coordinator's relay and TLS (production coordinator, `scripts/split_cluster.py loopback`)

| Coder 1.5B, 16 tokens | median token, ms | workers' compute, ms | other, ms | upload spans laptop / android / iphone, s |
|---|---|---|---|---|
| relay + TLS (default), run 1 | 221.4 | 215.3 | 6.09 | 2.14 / 3.95 / 3.74 |
| relay + TLS (default), run 2 | 257.5 | 251.9 | 5.62 | 2.24 / 4.26 / 4.16 |
| relay, no TLS (`--plain-local` all three), run 1 | 220.5 | 215.3 | 5.26 | 1.42 / 2.73 / 2.83 |
| relay, no TLS (`--plain-local` all three), run 2 | 241.6 | 236.7 | 4.95 | 1.93 / 3.65 / 3.45 |

TLS costs about 0.75 ms a token and 16-51% more upload time on loopback. Everything that is not worker compute
is 2-3% of a loopback token. Run 2 of each pair is 10-15% slower in compute; the two pairs were interleaved, so
the TLS comparison is within pairs.

## What this does not show

- **No physical device.** The phones' per-layer costs have never been measured (the F55/F57 reports predate
  `node_timing`; their worker logs carry no `compute_ns`), so the physical gain of capability placement is a
  projection, given in the report as a function of the unknown speed ratios.
- **Emulated heterogeneity** is a thread and core restriction on one x86 CPU, not an ARM phone. It tests the
  cost model's form (linear in layers, one constant per node, equivalent nodes interchangeable) and the
  planner, not the devices.
- **One prompt**, greedy, 16 or 32 tokens, as in every earlier finding.
- E1's time effect and E2's hop saving are below loopback's noise; their physical value is derived in the
  report from the measured byte counts and recorded link rates, not measured.

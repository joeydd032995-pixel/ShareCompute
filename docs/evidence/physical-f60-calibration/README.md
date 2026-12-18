# F60 — first physical per-node timing: a cold 3B Q8_0 run on the operator's devices

The operator ran the kit on the laptop, the Android phone and the iPhone on 2026-12-18 (run `20261218-153238-719d`,
16 tokens of the pinned 3B Q8_0 capacity model, cold: no weight cache on either phone). It is the first physical
report with `node_timing`, so it is the calibration run [F59](../../../findings.md) ranked first: the per-device
per-layer cost the SADE planner needs and no earlier physical run recorded.

`cold/` is the all-device log bundle exactly as the dashboard's **Download all logs** produced it, masked (below).
`tools/replan.py` re-derives every number here from it and re-runs the F59 planner; `tools/replan.json` is its output.

```bash
python3 -I docs/evidence/physical-f60-calibration/tools/replan.py
```

## The run

`report.json`: `"status": "PASS"`, `"physical_devices": true`, `"matches_baseline": true` against
`"baseline_source": "pinned-reference"`, model sha256 `6dcc2269…` (`native/split/reference-capacity.json`). All five
components on one commit, `309d78b`, `"complete": true`, `"mismatch": false`. Layers 0-6 on the laptop, 7-23 on the
Android phone, 24-35 plus the output head on the iPhone: the 7 / 17 / 12 + head placement F59 derived from the budgets.
Both phones' own logs arrived (`contents.json`). Thermal: Android `NONE`, iPhone `nominal`, throughout.

## Measured

| | laptop | Android | iPhone |
|---|---|---|---|
| decode compute per graph (`node_timing`, mean of 15) | **430.36 ms** | 132.67 ms | 52.83 ms |
| layers held | 7 | 17 | 12 + head |
| per layer (head = 2.82 layers, F59 loopback) | **61.48 ms** | 7.80 ms | 3.57 ms |
| prefill graph (run compute − 15 decode graphs) | **9,405 ms** | 479 ms | 232 ms |
| prefill graph ÷ decode graph | **21.9×** | 3.6× | 4.4× |
| decode RTT median | 0.24 ms | 36.8 ms | 27.7 ms |
| allocated | 562.2 MiB | 1,348.3 MiB | 1,298.6 MiB |

- **A token is 809.6 ms (median of 15; 1.24 tok/s).** Workers compute 615.9 ms of it (76%) and the remainder,
  network, relay, TLS and the probe's own work, is 193.7 ms (24%). **The laptop's 7 layers alone are 430 ms, 53% of
  the token**, on 19% of the layers. Per layer the laptop is 7.9× the Android phone and 17× the iPhone.
- **The laptop's per-graph compute** from its own `SC_STATS` counters: decode median 407.0 ms, range 385.7-715.1 ms
  (the 715 ms is the last graph); the first graph, the 5-token prefill, **9,405.5 ms**. Prefill on the run's clock
  was 10,117 ms, so the laptop's first graph is 93% of it. Both phones run their prefill graph at about 4× a decode
  graph; the laptop at 22×. Why is not established: its build has no SIMD (`SC_CPU compiled=none
  hardware=avx,avx2,fma,f16c,bmi2`), and its free memory bottomed at **49.8 MiB of 3,973** (`host_memory`), lower than
  F45's 89.2; this run separates neither.
- **`decode_ms` ÷ 15 is not the per-token cost.** It is 985.1 ms here against a median of 809.6 and a mean of 823.6,
  because `decode_ms` starts before the first `llama_sampler_sample` after prefill (`native/split/probe.cpp:124-152`),
  and that sample absorbs the asynchronous remainder of the prefill. F59's physical projection used `decode_ms ÷ 15`
  as its measured step (763.9-908.1 ms for the earlier 3B runs), so its anchors, and the remainders it implied from
  them, were biased upward by an amount the earlier reports cannot show.
- **Memory headroom on the phones.** The iPhone reported `headroom_mb` **2,087** while holding 1,298.6 MiB, so its
  binding limit here is the kit's 1,536 MiB budget, not the phone. The Android phone reports 3,472 MiB in total;
  its available memory was last logged at 494 MiB, when its RSS was 1,087 MiB; RSS peaked at 1,412 MiB; the
  low-memory threshold it reports is 144 MiB. Available memory is logged only when it changes, so its value at the
  peak is not recorded. RSS grew 738 MiB between the two in-run readings while available memory fell only 269 MiB, so
  Android was reclaiming memory elsewhere; how much more it would have reclaimed is unknown.
- Model checksum 39.2 s at 88 MiB/s (F45: 134 MiB/s). Cold upload spans overlap (the parallel loader): laptop
  103.6 s, iPhone 296.5 s, Android 422.4 s; `split_generation` 460.6 s.

## Derived: what the planner does with these costs

Inputs: the per-layer costs above, the measured 193.7 ms remainder held fixed, the F59 memory model (within 0.1 MiB of
all three allocations of this run), every node keeping 64 MiB under its limit, at least one layer per node (the
proof gate), endpoint order fixed. The predicted saving is subtracted from the measured 809.6 ms step.

| Limits | Plan (laptop / Android / iPhone) | Predicted token | tok/s | Memory change |
|---|---|---|---|---|
| today's budgets 768 / 2,048 / 1,536 | **1 / 21 / 14** | 479-499 ms | **2.0-2.1** | Android **+315 MiB** above this run |
| today's budgets, Android held at this run's 17 layers | **5 / 17 / 14** | 693-700 ms | **1.43-1.44** | iPhone +157 MiB, laptop −157 MiB |
| Android held, iPhone budget 2,048 | **1 / 15 / 20** | 452-474 ms | **2.1-2.2** | iPhone +629 MiB, Android −157, laptop −472 |

The ranges cover the head costing 2.82 or 4.04 layers (it barely matters: the iPhone's per-layer cost is the smallest
term) and the laptop's mean or median graph. Shares for each are in `replan.json`.

Against F59's sweep: the measured point is f = 5.14 (laptop ÷ F59 host per layer), r = 7.88 (laptop ÷ Android),
iPhone 2.19× the Android. That is inside F59's full feasible range (3B 1.33-2.46 tok/s) but outside the narrower
regime its joint check singled out (f 3.7-4.6, r 8-12); the remainder F59 implied there, 0.27-0.51 s, is above the
193.7 ms measured, consistent with the `decode_ms` bias above.

## Not verified

- **No re-plan has run on a device.** The sum model held to within 1.3-3.2% on loopback (F59 E3, E5); on the devices
  it has been fitted, not tested: the 809.6 ms step is reproduced by construction, because the remainder is defined
  from it.
- Whether the Android phone can hold 21 layers (+315 MiB), and whether the iPhone can hold 1,928 MiB without Jetsam:
  its reported headroom says yes, nothing has tried it.
- Whether per-layer cost is the same at other layer counts (cache effects, the phones' thermal state over a longer
  run) and in a warm run.
- Why the laptop's prefill graph costs 22× its decode graph.
- One cold run of one prompt, 15 decode graphs.

## Running a plan needs a kit change

The probe already accepts `shares` (`native/split/probe.cpp:63`, `:93`), but the coordinator sets them to the
budgets (`scripts/split_cluster.py:790`) and the launcher fixes the budgets at 768 / 2,048 / 1,536
(`scripts/split_launcher.py:166`). A shares override separate from the budgets, with a check that the realized layer
counts are the planned ones, is F59's implementation step (f). The 5 / 17 / 14 plan needs only that; 1 / 15 / 20 also
needs the iPhone's budget raised.

## Masking

`docs/evidence/**` is never edited after commit except for masking. Replaced here: the three LAN addresses by
`<laptop-lan>`, `<android-lan>` and `<iphone-lan>` (`127.0.0.1` is left as it is: it is the laptop's own loopback
worker), and the Windows account name in the model path by `<user>`, 11 lines in all. Pin and token fields were
already `redacted` by the apps; `"pin":"matched"` records that pinning succeeded. Session ids are per-run random
identifiers, not credentials. Nothing else was edited.

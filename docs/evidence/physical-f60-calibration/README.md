# F60 — first physical per-node timing: a cold and a warm 3B Q8_0 run on the operator's devices

The operator ran the kit on the laptop, the Android phone and the iPhone on 2026-12-18, twice, back to back:

- `cold/`: run `20261218-153238-719d`, no weight cache on either phone;
- `warm/`: run `20261218-154340-a94d`, both phones serving every cacheable weight from cache.

Both runs generated 16 tokens of the pinned 3B Q8_0 capacity model. They are the first physical reports with
`node_timing`, so they are the calibration run [F59](../../../findings.md) ranked first: the per-device per-layer cost
the SADE planner needs, which no earlier physical run recorded.

Each folder is the all-device log bundle exactly as the dashboard's **Download all logs** produced it, masked (below).
`tools/replan.py` re-derives every number here from them and re-runs the F59 planner; `tools/replan.json` is its
output.

```bash
python3 -I docs/evidence/physical-f60-calibration/tools/replan.py
```

## The runs

Both `report.json` files read:

- `"status": "PASS"`, `"physical_devices": true`;
- `"matches_baseline": true` against `"baseline_source": "pinned-reference"`, model sha256 `6dcc2269…`
  (`native/split/reference-capacity.json`); the two runs' token ids are identical;
- all five components on one commit, `309d78b`, with `"complete": true` and `"mismatch": false`.

Layers 0-6 ran on the laptop, 7-23 on the Android phone, and 24-35 plus the output head on the iPhone. That is the
7 / 17 / 12 + head placement F59 derived from the budgets. Both phones' own logs arrived in both bundles. Thermal was
Android `NONE` and iPhone `nominal` throughout.

Warm cache (`workers.*.cache`): the Android phone hit 1,373,143,040 B and the iPhone 1,299,890,176 B, none rejected,
and the phones were sent 20.2 MB and 14.4 MB instead of 1,393 MB and 1,314 MB. `split_generation` took 141.9 s warm
against 460.6 s cold. The laptop's own worker has no cache and received 573.9 MB through the relay both times
(103.6 s cold, 59.7 s warm).

## Measured

| | laptop cold | laptop warm | Android cold | Android warm | iPhone cold | iPhone warm |
|---|---|---|---|---|---|---|
| decode compute per graph (`node_timing`, mean of 15) | **430.36 ms** | **344.24 ms** | 132.67 | 132.16 | 52.83 | 52.00 |
| layers held | 7 | 7 | 17 | 17 | 12 + head | 12 + head |
| per layer (head = 2.82 layers, F59 loopback) | **61.48 ms** | **49.18 ms** | 7.80 | 7.77 | 3.57 | 3.51 |
| prefill graph (run compute − 15 decode graphs) | **9,405 ms** | **5,118 ms** | 479 | 886 | 232 | 201 |
| prefill graph ÷ decode graph | 21.9× | 14.9× | 3.6× | 6.7× | 4.4× | 3.9× |
| decode RTT median | 0.24 ms | 0.26 ms | 36.8 | 19.7 | 27.7 | 14.3 |

| | cold | warm |
|---|---|---|
| token, median of 15 | 809.6 ms (1.24 tok/s) | 680.8 ms (1.47 tok/s) |
| worker compute in it | 615.9 ms (76%) | 528.4 ms (78%) |
| remainder: network, relay, TLS, the probe | 193.7 ms | 152.4 ms |
| the laptop's 7 layers' share of a token | **53%** | **51%** |
| `decode_ms` ÷ 15 | 985.1 ms | 730.5 ms |
| laptop available memory at start / lowest | 1,373.6 / **49.8 MiB** | 2,138.4 / 245.9 MiB |
| model checksum on the laptop | 88.0 MiB/s | 127.9 MiB/s |

- **The phones are stable; the laptop is not.**
  - Each phone's decode compute differs by under 1.6% between the runs.
  - The laptop's is 20% lower warm. It also checksummed 45% faster and started with 765 MiB more free memory.
  - Memory pressure or other load on the laptop during the cold run fits all three; neither run separates them.
  - The laptop's 7 layers (19% of the model) are over half of every token in both runs. Per layer it is 6.3-7.9× the
    Android phone and 14-17× the iPhone.
- **The laptop's first graph, the 5-token prefill, dominates prefill.**
  - It took 9,405.5 ms cold and 5,118.5 ms warm, against prefills of 10,117 and 8,640 ms on the run's clock.
  - That is 14.9-21.9× its own decode graph; the phones run theirs at 3.6-6.7×.
  - Why is not established. Its build has no SIMD (`SC_CPU compiled=none hardware=avx,avx2,fma,f16c,bmi2`), and its
    cold free memory bottomed at 49.8 MiB of 3,973 MiB (F45: 89.2).
  - The Android prefill graph was 1.85× slower warm than cold (886 vs 479 ms). This is also not explained.
- **`decode_ms` ÷ 15 is not the per-token cost.**
  - It is 985.1 ms cold and 730.5 ms warm, against medians of 809.6 and 680.8 ms.
  - The reason: `decode_ms` starts before the first `llama_sampler_sample` after prefill
    (`native/split/probe.cpp:124-152`), and that sample absorbs the asynchronous remainder of the prefill.
  - F59's physical projection used `decode_ms ÷ 15` as its measured step (763.9-908.1 ms for the earlier 3B runs).
    Its anchors, and the remainders it implied from them, were biased upward, by an amount that varies with prefill
    (here 175 and 50 ms a token).
- **Memory headroom on the phones.**
  - The iPhone reported `headroom_mb` 2,087 (cold) and 2,081 (warm) while holding 1,298.6 MiB. Its binding limit here
    is the kit's 1,536 MiB budget, not the phone.
  - The Android phone reports 3,472 MiB in total and a low-memory threshold of 144 MiB.
  - Its lowest logged available memory was 494 MiB at an RSS of 1,087 MiB (cold) and 479 MiB at 928 MiB (warm). RSS
    then peaked at 1,412 and 1,400 MiB.
  - Available memory is logged only when it changes, so its value at the peak is not recorded.
  - Between the cold run's two in-run readings, RSS grew 738 MiB while available memory fell only 269 MiB. Android
    was reclaiming memory elsewhere; how much more it could have reclaimed is unknown.

## Derived: what the planner does with these costs

The inputs to the planner:

- each run's per-layer costs above;
- that run's measured remainder, held fixed;
- the F59 memory model, within 0.1 MiB of all three allocations in both runs;
- every node keeping 64 MiB under its limit;
- at least one layer per node (the proof gate), with the endpoint order fixed.

The predicted saving is subtracted from the run's measured median step.

| Limits | Plan (laptop / Android / iPhone) | cold: token, tok/s | warm: token, tok/s | Memory change |
|---|---|---|---|---|
| today's budgets 768 / 2,048 / 1,536 | 1 / 21 / 14 | 479-499 ms, 2.0-2.1 | 423-429 ms, 2.33-2.36 | Android **+315 MiB** above these runs |
| today's budgets, Android held at 17 layers | **5 / 17 / 14** | 693-700 ms, **1.43-1.44** | 589-591 ms, **1.69-1.70** | iPhone +157 MiB, laptop −157 MiB |
| Android held, iPhone budget 2,048 | **1 / 15 / 20** | 452-474 ms, **2.1-2.2** | 396-404 ms, **2.48-2.52** | iPhone +629, Android −157, laptop −472 MiB |

- The two runs give the same plans. The gain over each run's own step is about +16% for 5 / 17 / 14 and +69-80% for
  1 / 15 / 20.
- The ranges cover two assumptions, which barely move the result:
  - the head costing 2.82 or 4.04 layers (the iPhone's per-layer cost is the smallest term);
  - the laptop's mean or median graph.
- Shares for each plan are in `replan.json`.

Compared with F59's sweep, the cold point is:

- f = 5.14 (laptop ÷ F59 host per layer), r = 7.88 (laptop ÷ Android), iPhone 2.19× the Android;
- warm: f = 4.11, r = 6.33.

Both are inside F59's full feasible range (3B 1.33-2.46 tok/s), and neither is in the narrower regime its joint check
singled out (f 3.7-4.6 with r 8-12). F59 implied a remainder of 0.27-0.51 s there; the measured 152-194 ms is below
that, consistent with the `decode_ms` bias above.

## Not verified

- **No re-plan has run on a device.**
  - Each run's step is reproduced by construction, because the remainder is defined from it.
  - The sum model held to within 1.3-3.2% on loopback (F59 E3, E5). On the devices it has been fitted, not tested.
- Whether the Android phone can hold 21 layers (+315 MiB).
- Whether the iPhone can hold 1,928 MiB without Jetsam. Its reported headroom says yes; nothing has tried it.
- Whether per-layer cost is the same at other layer counts, or over a longer run that may throttle.
- What makes the laptop 20% slower in one run than the other.
- Why the laptop's prefill graph costs 15-22× its decode graph.
- Why the Android's prefill graph was slower warm.
- Two runs of one prompt, 15 decode graphs each.

## Running a plan needs a kit change

The probe already accepts `shares` (`native/split/probe.cpp:63`, `:93`). But the coordinator sets them to the budgets
(`scripts/split_cluster.py:790`), and the launcher fixes the budgets at 768 / 2,048 / 1,536
(`scripts/split_launcher.py:166`).

The fix is F59's implementation step (f): a shares override separate from the budgets, with a check that the
realized layer counts are the planned ones. The 5 / 17 / 14 plan needs only that; 1 / 15 / 20 also needs the iPhone's
budget raised.

## Masking

`docs/evidence/**` is never edited after commit except for masking. Replaced here, 11 lines in `cold/` and 15 in
`warm/`:

- the three LAN addresses, by `<laptop-lan>`, `<android-lan>` and `<iphone-lan>` (`127.0.0.1` is left as it is: it is
  the laptop's own loopback worker);
- the Windows account name in the model path, by `<user>`.

Pin and token fields were already `redacted` by the apps; `"pin":"matched"` records that pinning succeeded. Session
ids are per-run random identifiers, not credentials. The Android and iPhone logs span the apps' whole sessions, so
`warm/devices/` also contains the cold run's events. Nothing else was edited.

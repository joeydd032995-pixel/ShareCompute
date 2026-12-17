# Loopback evidence for F56: backend sampling, AVX2 on x86, and per-node timing

**Linux x86-64 container, 4 cores (Intel Xeon @ 2.10 GHz with AVX2, FMA, F16C, BMI2, AVX-512), loopback
only.** No Wi-Fi and no phone. All three "workers" are x86 processes on this host, sharing its four cores
(three workers at two threads each plus the probe). Nothing here ran on a physical device. Model: Qwen2.5-Coder
1.5B Q8_0 (`scripts/download_split_model.py --profile coder`), layers 6 / 13 / 10, prompt "The capital of
France is", 16 tokens, greedy. Built from ShareCompute `f8049be` plus the uncommitted changes of the pull
request that added this directory (the reports say `f8049be`, and the build was dirty).

## `backend-sampling/`: speed experiment E3

`tools/runp.sh` from `../f49-endpoints-and-tensor/` with the repository probe, through its counting proxies
with no added delay (`runp.sh NAME MODEL layer 3 768,2048,1536 768,2048,1536 16`):

| Arm | Environment | Last link, worker to laptop | Turns/token on the last link | Tokens |
|---|---|---|---|---|
| `cpu` | `SC_BACKEND_SAMPLING=0` | 0.608 MB/token | 1.9 | equal to `reference-coder.json` |
| `keep` | `SC_BACKEND_SAMPLING=1 SC_KEEP_LOGITS=1` (the pinned behaviour) | 0.608 MB/token | 3.8 | equal |
| `drop` | `SC_BACKEND_SAMPLING=1` (probe adds `sc-drop-logits`) | 0.000 MB/token | 1.9 | equal |

`decode-window.txt` is `analyze_decode_window.py` over the run (13 steps; it skips the first two). Links 1 and
2 are unchanged in every arm. `proxyN.json` are whole-run totals, loading included: link 3's `s2c` is
9,725,258 bytes (`cpu`), 9,725,450 (`keep`) and 1,418 (`drop`). The arms ran
with the probe as it was before its per-token timing was changed to `token_ms`; the sampler code is the same.
Decode times on loopback (7.7, 7.9, 7.7 s) are inside the run-to-run noise and say nothing about the saving on
Wi-Fi.

## `avx2-ab/`: speed experiment E4, x86 half

`split_cluster.py loopback --reference native/split/reference-coder.json --tokens 16`, alternating
`build/base` (the shipping flags) and `build/avx2` (`build_split_runtime.py --x86-avx2`), three runs each.
`worker-cpu.txt` holds each worker's `SC_CPU` line (`compiled=none` against `compiled=avx,avx2,fma,f16c,bmi2`).

| Build | decode_ms | median token ms | laptop / android / iphone ms per decode graph |
|---|---|---|---|
| base 1-3 | 7,918 / 7,817 / 7,837 | 510 / 493 / 502 | 87-90 / 190-197 / 207-210 |
| avx2 1-3 | 2,776 / 2,855 / 3,088 | 177 / 179 / 185 | 31-34 / 65-73 / 70-78 |

Every run is `PASS` against the pinned reference tokens.

## `node-timing/`: speed experiment E1 instrumentation

`report-coder.json` is one base loopback run; `report-proof-gate.json` is the `success` case of
`scripts/verify_split_runtime.py` (0.5B model, 24 tokens). Read `node_timing` and `generation.token_ms`.

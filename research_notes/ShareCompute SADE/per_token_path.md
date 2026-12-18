> Read-only map written on 2026-12-18 for the SADE investigation, from source and recorded evidence. Nothing was built or run to produce it. Line references are into this repository and into the pinned llama.cpp checkout at `.deps/llama-split` (pin `4da6337`, with the four carried patches). The key references used by the report were re-checked against the source; the rest were not independently verified.

# Per-decode-token trace: the three-worker layer split (pinned llama.cpp 4da6337 plus the four ShareCompute patches)

Paths are relative to `/home/user/ShareCompute/.deps/llama-split/` unless they start with `native/`, `scripts/` or `docs/`, which are under `/home/user/ShareCompute/`.

**Labels**
- **(a)** implemented and executed: seen in a recorded run, either the physical logs or the F49 loopback byte counters.
- **(b)** implemented, but no recorded run exercises it.
- **(c)** simulation or research only.
- **(d)** my inference from code or arithmetic.

**How this was done.** Reads and greps only. Nothing was edited, built or run.

## 0. The configuration everything below depends on

**Probe** (`native/split/probe.cpp`)
- `:62-66`: up to 3 endpoints, with shares taken from the config.
- `:71-78`: the device list is the 3 RPC devices plus `nullptr`. The CPU is not in the list.
- `:89-94`: `n_gpu_layers=999`, `LLAMA_SPLIT_MODE_LAYER`, `tensor_split=shares`, `use_extra_bufts=false`.
- `:103-105`: `n_ctx 512`, `n_batch 256`, `n_ubatch 64`, 2 threads.
- `:121`: one `llama_decode` for the whole prompt.
- `:133-150`: a loop of `llama_sampler_sample` then `llama_decode(llama_batch_get_one(&tok,1))`.

**Coordinator** (`scripts/split_cluster.py`)
- `:32`: `NODES=('laptop','android','iphone')`.
- `:77`: budgets 768/2048/1536.
- `:789-790`: endpoints and shares are passed in NODES order. So RPC0 is the laptop's worker, RPC1 is Android and RPC2 is the iPhone (a).

**Model** (`docs/evidence/physical-f45-logging/warm/split.log`) (a)
- 3B Q8_0: n_embd 2048, n_layer 36, n_head_kv 2, n_vocab 151936.
- Flash attention enabled.
- The prompt is 5 tokens and 16 tokens are generated.

## 1. Layer placement, tok_embd, output, KV cache

**Split boundaries** (`src/llama-model.cpp:1579-1610`): `splits` is the prefix sums of tensor_split, normalized: [768, 2816, 4352] / 4352 = [0.1765, 0.6471, 1.0].
- `:1612-1613`: `i_gpu_start = max(37-999, 0) = 0`. `act_gpu_layers = min(999, n_layer+1) = 37`; the +1 is the output layer.
- `:1620`: a layer's device is `upper_bound(splits, il/37)`.

| Device | Layers | Extra | Weights (physical log) | KV (0.5 MiB/layer, F16, ctx 512, 2 kv heads × 128) |
|---|---|---|---|---|
| CPU (probe, laptop) | none | `tok_embd` | CPU_Mapped 315.30 MiB | none |
| RPC0 laptop worker | 0-6 (7 layers) | none | 546.83 MiB | 3.50 MiB |
| RPC1 Android | 7-23 (17 layers) | none | 1328.03 MiB | 8.50 MiB |
| RPC2 iPhone | 24-35 (12 layers) | `output_norm`, `output` (lm_head), index 36 | 1252.73 MiB | 6.00 MiB |

All of the table is (a): the physical f45 warm `split.log` shows these per-device layer counts and sizes. The arithmetic above reproduces them exactly.

**tok_embd on the CPU** (a)
- `dev_input` is always the CPU (`llama-model.cpp:1628`), and TOKEN_EMBD is `LLM_TENSOR_LAYER_INPUT` (`src/llama-arch.cpp:722`), routed at `src/llama-model-loader.cpp:1217-1219`.
- So the embedding GET_ROWS runs on the probe's CPU.
- `op_offload` is on by default (`llama-context.cpp:3744`), but it cannot move that op. RPC's `offload_op` is NULL (`ggml-rpc.cpp:2384`), and `ggml_backend_dev_offload_op` returns false when it is NULL (`ggml-backend.cpp:644-651`).

**Output on the last device** (a): `dev_output = get_layer_buft_list(n_layer_all)` (`llama-model.cpp:1637`), and OUTPUT and OUTPUT_NORM are LAYER_OUTPUT (`llama-arch.cpp:727,733`). The tied embedding is duplicated into RPC2's buffer, which is why RPC2 holds 12 layers plus about 315 MiB.

**KV cache**: each layer's K and V live on `model.dev_layer(il)` (`src/llama-kv-cache.cpp:216-223`) (a, by the physical KV sizes).

**The graph** (a): physical log: `nodes = 1230, splits = 4, sched copies = 4`. The four splits are CPU, RPC0, RPC1, RPC2.
- `llama-context.cpp:2600-2622` forces each layer's `norm` node onto that layer's device, so a stage boundary falls at the layer input.
- For Coder 1.5B (28 layers, `physical-f57-cpu-report/warm/split.log`) the same formula gives 6/13/9 plus the output, with 958 nodes and 4 splits (a).

## 2. RPC commands per decode token

**Wire formats**, from `ggml-rpc.cpp`:
- Every command is a 1-byte cmd, an 8-byte length, then the payload, sent as 3 `send_data` calls (`ggml-rpc.cpp:335-347`, `transport.cpp:539-559`) under TCP_NODELAY (`transport.cpp:692-709`). Flush is a no-op for TCP (`transport.cpp:645-652`).
- A response is an 8-byte size plus data (`ggml-rpc.cpp:351-366`).
- `rpc_tensor` is 296 B (`:42-58`).
- **SET_TENSOR** (patched): 1+8+296+**1 cache flag**+8 offset+data (`:746-767`). The hash path only applies to WEIGHTS buffers over 1 MiB (`:742-744`, `:91`), so per-token activations never take it.
- **GET_TENSOR**: request 1+8+296+8+8 = 321 B, response 8+size (`:769-776`).
- **GRAPH_RECOMPUTE**: 1+8+4 = 13 B.
- **GRAPH_COMPUTE**: 9+12+8·n_nodes+296·n_tensors (`:1016-1062`).

**Steady-state decode token** (tokens 2 to 16). This is the order the main thread issues in `ggml_backend_sched_compute_splits` (`ggml-backend.cpp:1646-1846`):

1. **CPU split.** `set_inputs` runs on the host. The CPU computes get_rows(tok_embd, token).
2. **RPC0 split, inputs.**
   - The embd row comes from the CPU split (not a user input). RPC has no `cpy_tensor_async` (`ggml-rpc.cpp:1103`), so the code at `ggml-backend.cpp:1783-1791` synchronizes and then calls `ggml_backend_tensor_copy`. Because the source is host memory, that becomes `ggml_backend_tensor_set` → buffer `set_tensor` → `dispatcher->send()` → **SET_TENSOR 8,506 B**.
   - The user inputs (INPUT flag) are copied immediately after an event wait: **SET inp_pos 318, kq_mask 826** (F16 [256×1], `llama-graph.cpp:29-45`), **k_idxs 322, v_idxs 322** (I64[1], `llama-kv-cache.cpp:1412-1428`).
3. **RPC0 compute.** **GRAPH_RECOMPUTE 13 B** via `send_async` (`ggml-rpc.cpp:1064-1075`). `event_record` queues a local RPC_CMD_NONE marker that puts nothing on the wire (`:1085-1088`, `:526-558`, `:589`).
4. **RPC1 split, inputs.** The activation sits in RPC0's buffer. `tensor_copy` falls to RPC `cpy_tensor`, which fails because it only works within one dispatcher (`ggml-rpc.cpp:778-797`). So it takes the fallback at `ggml-backend.cpp:488-509`: malloc, then **GET_TENSOR to RPC0** (321 B out, **8,200 B back**). This blocks the main thread through RPC0's compute, because the server handles commands serially and computes inside its loop (`ggml-rpc.cpp:1942-2208`, `:1904-1919`). Then **SET_TENSOR 8,506 to RPC1**, plus the same four user inputs (1,788 B).
5. **RPC1 compute.** **GRAPH_RECOMPUTE 13** (async).
6. **RPC2 split, inputs.** GET from RPC1 (321 out, 8,200 back, blocking), SET 8,506 to RPC2, the four user inputs, plus **out_ids 318**. out_ids is only on RPC2, because its get_rows sits in the last layer (`src/models/qwen2.cpp:106-108`).
7. **RPC2 compute.** **GRAPH_RECOMPUTE 13** (async).
8. **Logits.** Back in `llama-context.cpp:1934-1946`, `ggml_backend_tensor_get_async(backend_res, t_logits, 1×151936×4)` becomes a GET_TENSOR sent with `send_async` (`ggml-rpc.cpp:1001-1009`): 321 out, **607,752 back**. The sampler's `llama_get_logits_ith` calls `synchronize()` (`llama-context.cpp:3958-3959`), and that blocks until the logits arrive.

**Per-link totals** (a, F49 loopback proxy counters in `docs/evidence/f49-endpoints-and-tensor/tensor/f_layer3b/proxy{1,2,3}.json`, same revision, shares and model)
- Link 1 per token: c2s **10,628**, s2c **8,200**. The 435.750 → 435.857 sample delta is exactly 10,628.
- Link 2: the same.
- Link 3: c2s **10,946** (1,314,128,862 − 1,314,117,916), s2c 607,752.
- The decomposition 8,506+318+826+322+322+13+321 = 10,628 (+318 = 10,946) is (d), but it is exact to the byte.
- **One round trip per link per token** (F49 measured about 2 turns per link).

**Inter-stage activations** go stage → host → stage: a blocking GET from server A into a malloc'd host buffer, then a SET to server B. They never go server to server. On the physical kit every RPC link, including the laptop's own worker (F48), runs through the laptop's asyncio relay, which copies 64 KiB reads with a write and drain each (`scripts/split_cluster.py:138-141`). So the Android → iPhone hop crosses the laptop twice (d).

**Batching: none** (d, from code).
- Each tensor is its own command with its own 9-byte header and 296-byte descriptor.
- The same user inputs go separately to every server.
- That makes 7 commands, about 21 `send()` calls, per link per token (8 commands and about 24 calls on link 3).

**First decode token** (a, F49 bytes): GRAPH_COMPUTE replaces the 13-byte RECOMPUTE.
- Sizes: **102,861 / 247,661 / 177,669 B**, about 528 KB in total.
- These decompose exactly (d) to 238 nodes/341 tensors, 578/821 and 413/589. 1,229 RPC nodes plus 1 CPU node gives the logged 1,230.
- On loopback, decode 0 at 0.301 s was not distinguishable from decodes 1 and 2 (0.317 s and 0.293 s).

**Prefill** (5 tokens, a single ubatch): the same full GRAPH_COMPUTE, with 5-token SETs (activation 41,274 B). Before it come about a dozen small synchronous exchanges, 39,279 B c2s and 256 B s2c on links 1 and 2. I attribute them to GET_ALLOC_SIZE cache misses (`ggml-rpc.cpp:872-955`), but that is (d) and **not exact**.

## 3. Graph reuse

**The mechanism**
- `process_ubatch` (`llama-context.cpp:1395-1468`) asks `gf_res_prev[n_outputs>0]` (`:2422-2428`) whether it `can_reuse`.
- If it can, it skips `build_graph`, `sched_reset`, `split_graph` and `gallocr` and increments `n_reused` (`:1419`).
- The split uids therefore stay as they were. uids come from a global atomic, `ggml_graph_next_uid` (`ggml.c:57-65`). `split_graph` gives each split a fresh uid every time it runs (`ggml-backend.cpp:1085`, `:1587`). New graphs and `ggml_graph_view`s get uid 0 (`ggml.c:7510`, `:7538`).
- The RPC device compares against `rpc_dev_ctx->last_graph_uid`, which is per **device** (`ggml-rpc.cpp:242-248`, `:1070`), and sends RECOMPUTE.
- On the server, `graph_recompute` runs `ggml_backend_graph_compute` on the stored graph. There is one stored graph per device (`ggml-rpc.cpp:1205-1223`, `:1904-1919`).

**Status in recorded runs**
- (a) on loopback: the 13-byte command fits the byte counts.
- On the physical runs it is (d): same code and same configuration, but they record no per-command bytes, `report.json` has no `node_timing`, and the probe prints no "graphs reused" line (`llama-context.cpp:4396` is never reached in the evidence).

**When reuse fails**
- **Ubatch shape changes**: `n_tokens`, `n_seq_tokens`, `n_seqs`, `n_outputs` (`llama-graph.h:818-860`). This is why the first decode token (5 → 1) fails (a).
- **Sampler set or outputs change**: `llama-graph.h:818-860` (b, in this kit).
- **An input's `can_reuse` fails** (`llama-graph.cpp:1406-1440`). The kq_mask shape is [n_kv, n_tokens], and n_kv is padded to 256 (`llama-kv-cache.cpp:1250-1263`, `:2829-2836`). Crossing 256 used cells fails it once. That never happens in a 5+16-token run (b). out_ids depends on n_outputs (`llama-graph.cpp:226-231`).
- **Reserve and reset**: `sched_reserve` and `graph_reserve` reset the previous results (`llama-context.cpp:637-641`, `:2497-2505`), for example on a LoRA or cvec change (b).
- **`cb_eval` set**: graph views have uid 0, so RPC never reuses them (b).
- **Two splits on one device** (d, not this configuration): `last_graph_uid` would alternate and the single stored graph would be overwritten.
- **Server side**: `free_buffer` clears the stored graphs (`ggml-rpc.cpp:1342-1358`). A RECOMPUTE after that makes `graph_recompute` return false, and the server **drops the connection** (`:2178-2186`) (b).

**Environment variables** (none of these are set in the evidence)
- `LLAMA_GRAPH_REUSE_DISABLE=1` (`llama-context.cpp:280-286`).
- `LLAMA_GRAPH_RESULT_DEBUG` (`llama-graph.cpp:1314`).
- `GGML_SCHED_DEBUG` and `GGML_SCHED_DEBUG_REALLOC` (`ggml-backend.cpp:1861`, `:1868`).
- `GGML_RPC_DEBUG` (`ggml-rpc.cpp:28`).

**What RECOMPUTE saves per token** (d, cost unmeasured)
- About 0.53 MB c2s.
- On the client, `serialize_graph`: a DFS with an `unordered_set`, about 1,750 `serialize_tensor` calls, and `new[]`/memcpy (`ggml-rpc.cpp:1016-1062`).
- On the server: the receive vector, the `tensor_ptrs` and `tensor_map` hash maps, about 1,750 `create_node`/`deserialize_tensor` calls (buffer lookup plus bounds checks), and the graph build (`:1773-1902`, `:1417-1464`).

**What it still pays per token per server** (d)
- `ggml_graph_plan` (`ggml-cpu/ggml-cpu.cpp:170-191`).
- A **disposable threadpool**. GGML_OPENMP is forced OFF (`native/split/CMakeLists.txt:17-18`), so each graph compute creates and joins n_threads−1 pthreads (`ggml-cpu.c:3308-3376`, `:3395-3402`, `:2735-2763`).
- The compute itself.

## 4. Pipeline parallelism (n_copies)

**Enabled, with n_copies 4** (a)
- The physical log prints "pipeline parallelism enabled" and "sched copies = 4".
- The conditions are at `llama-context.cpp:429-456`: more than one device, n_gpu_layers greater than n_layer, LAYER mode, offload_kqv, no tensor overrides, and every non-CPU device reporting async and events. RPC reports both as true (`ggml-rpc.cpp:2301-2320`).
- Then `ggml_backend_sched_new(..., pipeline_parallel, ...)` (`:643`), with `n_copies = parallel ? 4 : 1` (`ggml-backend.cpp:1872`).

**It does not help batch-1 decode** (d, from code)
- Each token needs the previous token's sample, so there is nothing to overlap.
- Under reuse, `cur_copy` only advances in `alloc_graph` (`ggml-backend.cpp:1992-2009`), which is skipped. And `llama-context.cpp:1415-1417` calls `ggml_backend_sched_synchronize` before every reused ubatch.
- RPC has no `cpy_tensor_async`, so every stage-to-stage copy is a blocking GET on the main thread.
- RPC events complete on local dispatch, not on remote completion, and `event_wait` is a no-op (`ggml-rpc.cpp:1085-1094`).

**Prefill**: a 5-token prompt is one ubatch (n_ubatch 64), so there is no overlap. A prompt longer than 64 tokens could at most overlap RPC2 on ubatch k with RPC0 and RPC1 on ubatch k+1 (d, never run).

**Cost**: four copies of the input tensors in the compute buffers.

## 5. Per-token work that repeats identically

| Work | Per token | Cached upstream? |
|---|---|---|
| Graph build, split and alloc on the client | about 0 after token 1 | **yes**, graph reuse (a, loopback) |
| Graph serialize and deserialize | 13 B instead of about 528 KB | **yes**, stored_graphs and last_graph_uid (a, loopback) |
| GET_ALLOC_SIZE | not per token | **yes**, static cache (`ggml-rpc.cpp:872-955`) |
| The 296 B `rpc_tensor` descriptor in every SET and GET (same buffer and address under reuse) | 7 × 296 ≈ 2.1 KB of the 10.6 KB c2s per link | no (d) |
| inp_pos, kq_mask, k_idxs, v_idxs: same contents sent to all 3 servers | 1,788 B × 3 | no (d). The mask changes by one cell per token |
| The host malloc/free staging buffer per inter-stage copy, plus the serialize `new[]`/memcpy of each SET | 2 copies a token | no (d, `ggml-backend.cpp:488-509`) |
| The server's per-command `deserialize_tensor` and the response vector allocation and copy in `get_tensor` | about 7 per server | no (d, `ggml-rpc.cpp:1697-1730`) |
| `ggml_graph_plan` and pthread create/join per graph, on 3 servers plus the probe's CPU split | 4 | no (d) |
| The F32 logits row 0.608 MB, used only for sampling | 1 | no by default. F56's `sc-drop-logits` (opt-in, `SC_BACKEND_SAMPLING=1`, `probe.cpp:29-51`, `:110-117`) takes it to 0.000 MB (a, loopback only) |

## 6. Main thread versus per-endpoint dispatcher threads

**Dispatcher threads**
- There is one thread and one queue per endpoint (`ggml-rpc.cpp:571-580`, `:611-627`).
- `send()` blocks on a future until the command is written and, if a reply is expected, until the reply has been read (`:480-510`).
- `send_async` returns immediately. `synchronize` and `event_record` queue RPC_CMD_NONE markers and wait only on the local queue (`:526-558`).

**Serial on the main thread** (d, from code)
- In order: reuse check, `sched_synchronize`, host `set_inputs`, CPU get_rows.
- RPC0: 5 synchronous SETs, then RECOMPUTE async, then a **blocking GET** costing RTT0 + C0.
- RPC1: 5 synchronous SETs, then RECOMPUTE, then a **blocking GET** costing RTT1 + C1.
- RPC2: 6 synchronous SETs, then RECOMPUTE, then an async logits GET.
- `llama_decode` returns. The sampler's `synchronize` then blocks for RTT2 + C2 plus 0.608 MB over link 3, then the CPU sampling runs.
- The scheduler copies with buffer-level `tensor_set` (synchronous), not RPC's `set_tensor_async` (`ggml-rpc.cpp:978-1000`). It also cannot send RPC1's or RPC2's per-token inputs until RPC0's GET returns, though nothing in those inputs depends on that GET.

**Overlap**
- Only socket writes and the logits read run on the dispatcher threads.
- **No two workers ever compute at the same time during decode.**
- Per-token time ≈ host + Σᵢ(RTTᵢ + Cᵢ) + 0.608 MB/BW₂ + sample, with every RTT inflated by the relay (d).

## Final table: per-token per-link commands, bytes, sync?

Steady-state decode token on 3B Q8_0: n_embd 2048, FA on, n_kv 256, graph reused. Coder 1.5B: the activation SET is 6,458 B and the GET reply is 6,152 B. The logits are the same size (assuming the same 151936 vocab).

| Link | Command (order) | c2s B | s2c B | Sync on main thread? |
|---|---|---|---|---|
| 1 (RPC0 laptop worker) | SET embd row | 8,506 | 0 | yes, until local write |
| 1 | SET inp_pos / kq_mask / k_idxs / v_idxs | 318 / 826 / 322 / 322 | 0 | yes, until local write, each |
| 1 | GRAPH_RECOMPUTE | 13 | 0 | no (async) |
| 1 | GET_TENSOR activation | 321 | 8,200 | **yes, waits for remote compute: 1 RT** |
| **1 total** | 7 commands | **10,628** | **8,200** | 1 RT |
| 2 (RPC1 Android) | same 7 commands, issued only after link 1's GET returns | **10,628** | **8,200** | 1 RT, blocking |
| 3 (RPC2 iPhone) | SET embd 8,506; 4 inputs 1,788; **SET out_ids 318**; RECOMPUTE 13 (async) | 10,625 | 0 | SETs yes, RECOMPUTE no |
| 3 | GET_TENSOR logits | 321 | **607,752** | issued async, **waited on in the sampler** |
| **3 total** | 8 commands | **10,946** | **607,752** | 1 RT |
| any, token 1 only | GRAPH_COMPUTE instead of RECOMPUTE | 102,861 / 247,661 / 177,669 | 0 | async |

**Verified**
- The code paths above, by reading the pinned, patched checkout.
- The byte counts, against F49's loopback proxy counters (same revision, shares and model).
- Placement, pipeline parallelism, copies, splits and nodes, against the physical f45 and f57 logs.

**Not verified**
- Nothing was run or built.
- The physical runs record no per-command bytes or node timing.
- The prefill GET_ALLOC_SIZE attribution is inferred, not exact.
- The time cost of serialization, staging copies, threadpool create/join and relay hops is unmeasured.
- The reuse-failure cases marked (b) have not been exercised.

> Read-only map written on 2026-12-18 for the SADE investigation, from source and recorded evidence. Nothing was built or run to produce it. Line references are into this repository and into the pinned llama.cpp checkout at `.deps/llama-split` (pin `4da6337`, with the four carried patches). The key references used by the report were re-checked against the source; the rest were not independently verified.

# SADE map: coordinator, relay and worker apps (read-only)

Status labels used on every claim:
- **(a)** implemented and executed. Where it ran is stated: physical, loopback or CI.
- **(b)** implemented but never run.
- **(c)** simulation or research only.
- **(d)** my inference from reading code.

How this was done: I edited nothing and built nothing. I used only grep, sed and cat, plus three trivial read-only commands: `python3 -I` to print JSON fields from evidence reports, one `socket.getaddrinfo` call, and `git merge-base`. Paths into llama.cpp are relative to `/home/user/ShareCompute/.deps/llama-split` (pin `4da6337`, with the four patches applied). CPython paths refer to `/usr/local/lib/python3.13/asyncio`; the kit freezes Python 3.12 (`.github/workflows/three-device-split.yml:27`), which uses the same post-3.11 `sslproto` design.

---

## 1. Topology of the data path

### 1.1 Reverse-tunnel setup (a, physical since F37)

- **Relay listener.** The relay is one TLS listener on `0.0.0.0:port`, using a self-signed P-256 certificate pinned by SHA-256 (`scripts/split_cluster.py:77-104`, `178-184`).
- **Control connection.** Every worker dials out and sends a `control` hello.
  - Laptop: `split_cluster.py:402-407`.
  - iOS: `Apps/ComputeWorker/Sources/WorkerModel.swift:536-555`.
  - Android: `Apps/AndroidWorker/app/src/main/java/com/sharecompute/worker/WorkerSession.java:98-101`.
  - The relay checks node, token (HMAC compare), duplicate, runtime and budget (`split_cluster.py:216-226`). It then opens a **per-node plaintext listener on 127.0.0.1:ephemeral**, which becomes that node's RPC endpoint (`232-234`).
- **Probe endpoints.** The probe is given `cfg['endpoints']` in `NODES` order: laptop, android, iphone (`split_cluster.py:32`, `789`). The probe accepts only `127.0.0.1:` endpoints (`native/split/probe.cpp:72`).
- **One probe connect, one new tunnel.** Each TCP connect from the probe to an endpoint triggers `Relay.forward`:
  1. It creates a `uuid4` channel and sends `{'op':'open'}` on that node's control connection, waiting up to 10 s (`split_cluster.py:278-283`). There is a limit of 4 channels per node (`280`).
  2. The worker opens a **new TLS connection** and sends a `data` hello naming the channel. Laptop: `346-347`; iOS: `WorkerModel.swift:666-688`; Android: `WorkerSession.java:120-128`.
  3. The relay resolves the pending future (`split_cluster.py:249-257`). `bridge()` then splices the probe socket to the worker's data socket (`287`, `138-150`).
  4. The worker splices its data socket to its own native RPC port on 127.0.0.1.

**Measured on hardware (a): 8 tunnels per phone per run.** In the F57 session logs, 16 channels were opened per phone across 2 runs. Per run, 7 were short (30-200 ms, 42-3,302 B), then one long tunnel carried the whole run. On the iPhone cold run that long tunnel carried 696,140,798 B to the phone and 9,724,850 B back over 227 s.
- Evidence: `docs/evidence/physical-f57-cpu-report/phones/iphone-events.jsonl` (`channel_closed`) and `android-log.jsonl` (`tunnel_end`).
- The iPhone's 7 short tunnels span about 3.2 s (02:43:40.5 to 02:43:43.7).
- Cause (d): `get_dispatcher` caches each connection only through a `weak_ptr` (`ggml/src/ggml-rpc/ggml-rpc.cpp:611-627`). So each short query, such as the device count at `2447-2449`, opens a connection and drops it, paying a control message plus a Wi-Fi TCP and TLS handshake each time.
- This is a per-run cost, not a per-token one.

### 1.2 Path per node, per byte

| Node | Path | Python bridges | TLS operations on the laptop CPU, per byte per direction | Loopback TCP traversals |
|---|---|---|---|---|
| Android, iPhone | probe → per-node 127.0.0.1 listener (plaintext) → `bridge` → TLS over Wi-Fi → phone app splice (phone decrypts) → 127.0.0.1 native RPC | 1 | 1 (the phone does 1 more) | 1 on the laptop, 1 on the phone |
| **Laptop, default (all physical runs)** | probe → per-node listener → relay `bridge` → TLS server socket → 127.0.0.1 TLS → in-process `Worker.tunnel` (decrypts) → `bridge` → 127.0.0.1 `sc-rpc-worker` | **2, on the same thread** | **2 (encrypt and decrypt)** | 3 |
| Laptop with `--plain-local laptop` (F51) | same, but through `relay.local_server` without TLS | 2 | 0 | 3 |

- **The laptop's own worker goes through the Python relay and TLS: yes (a, physical).**
  - Its pairing is rewritten to host 127.0.0.1 and the TLS `relay.port` (`split_cluster.py:722`).
  - `local_port` is set only for nodes in `plain_nodes` (`723`); `Worker.tunnel` picks TLS or plaintext from that (`341-344`).
  - The launcher's arguments carry no `plain_local` (`scripts/split_launcher.py:164-171`), so `getattr(...) or []` leaves it empty (`split_cluster.py:661`).
- **What `plain_local` changes.** It removes the two TLS operations only. Both Python bridges and all three loopback traversals remain. The plain listener accepts data channels only, not control (`186-193`, `223`).
  - Measured on loopback (a): about 5% faster loading (34.5/34.8 s to 33.1/32.5 s). Removing TLS for every worker, as an upper bound, gave about 22% (`findings.md:3693`).
  - Never used on a device (b). The only callers are the CLI flag (`split_cluster.py:895`) and unit tests (`scripts/test_split_cluster.py:665`, `774`); neither the launcher nor CI uses it.
- **Relay throughput (a).**
  - Container: about 140-146 MiB/s of TLS on one asyncio thread, regardless of stream count (`findings.md:3693`).
  - Operator's laptop: 27 MB/s to its own local worker (`findings.md:3466`, `3498`). TLS, copying and the worker's own work were not separated.
  - F55: the two phones loading concurrently got 6.8 MB/s together, consistent with one shared bottleneck (`findings.md:3792`).

**User-space copies per byte per relay pass (d, from the stdlib).**

Plaintext in, TLS out (probe toward a phone), about 5 copies and 1 encryption:
1. `sock.recv` produces a bytes object (`selector_events.py:1011`).
2. `StreamReader.feed_data` extends its buffer (`streams.py:499`).
3. `read()` copies with `bytes(memoryview(...))` and then runs `del buf[:n]` (`streams.py:733-734`).
4. `SSLObject.write` encrypts into the outgoing BIO (`sslproto.py:706`).
5. `_outgoing.read()` copies out again (`sslproto.py:720`), then `send`.

TLS in, plaintext out, about 5 copies and 1 decryption: `recv_into` the SSL buffer and BIO write (`sslproto.py:429-439`), `SSLObject.read` decrypts (`785`), then the buffer extend and `bytes()` copies.

So each byte to or from the laptop's own worker costs about **10 Python copies and 2 crypto operations on one thread**, about 6 copies with `plain_local`.

Copies outside the relay:
- **Probe, each inter-stage hop:** `malloc` a temporary, `GET` into it, `SET`, `free` (`ggml/src/ggml-backend.cpp:503-507`). `serialize_set_tensor` does a zeroing `new[]()` plus `memcpy` (`ggml-rpc.cpp:727-735`).
- **Native server:** a fresh `std::vector` for every `SET_TENSOR` (`ggml-rpc.cpp:2107`). Every `GET_TENSOR` builds a response with `resize(size, 0)` plus a copy (`2145`, `1726-1727`).
- **Android:** a 64 KiB `byte[]` loop with `write` and `flush` per chunk (`WorkerSession.java:177`, `130-131`).
- **iOS:** receives up to 65,536 B into `Data`, and awaits `.contentProcessed` before reading the next chunk, so it is stop-and-wait per chunk (`WorkerModel.swift:177-194`, `689-697`).

**TCP_NODELAY on every socket on the data path.** All are covered; the project itself sets it only on the phones.

| Socket | NODELAY | Evidence |
|---|---|---|
| probe → per-node listener, probe end | set | `ggml/src/ggml-rpc/transport.cpp:747` |
| per-node listener, accepted end | asyncio default | `selector_events.py:948`, `proactor_events.py:641` (Windows default loop) |
| relay TLS server, accepted control and data sockets | asyncio default | same lines |
| in-process `Worker` `open_connection` calls | asyncio default | `split_cluster.py:342`, `348`, `156` |
| Android TLS socket | `setTcpNoDelay(true)` | `WorkerSession.java:84` |
| Android loopback socket | `setTcpNoDelay(true)` | `WorkerSession.java:127` |
| iOS, both streams | `tcp.noDelay = true` | `WorkerModel.swift:106` |
| native RPC accept | set | `transport.cpp:708` |

- On the Python side, NODELAY is never set explicitly and no test asserts it.
- The asyncio default applies only when `sock.proto == IPPROTO_TCP` (`base_events.py:191-196`). `getaddrinfo` returns proto 6 here for both 127.0.0.1 and 0.0.0.0 (checked); the Windows kit was not checked.

**Small-message amplification (d, unmeasured).** Each RPC command is 3 `send()` calls: a 1-byte command, an 8-byte size and the payload (`ggml-rpc.cpp:335-347`). Each server reply is 2 (`284-291`). With NODELAY these can leave as separate segments. The relay turns every `read()` into its own write, so each becomes its own TLS record (`split_cluster.py:139-142`).

**Flow control (d).** The TLS-side readers use `limit=16384` (`split_cluster.py:181-182`, `157`, `342`), so reading pauses whenever more than 32 KiB is buffered (`streams.py:502-506`). The per-node probe listener uses the 64 KiB default (`split_cluster.py:232`, `streams.py:23`). The 0.608 MB logits row therefore crosses the relay in at least about 19 pause and resume cycles per token.

### 1.3 One decode token, layer split (d from code; corroborated by c)

F57 warm run, Coder 1.5B: laptop holds layers 0-5, Android 6-18, iPhone 19-28, where 28 is the output layer. Source: `report.json` `workers.layers`.

1. **Probe CPU.** It computes the embedding; the input layer always stays on the CPU (`src/llama-model.cpp:1625-1627`).
2. **Laptop stage (RPC0).** The embedding goes host to device by `SET` (`ggml-backend.cpp:495-496`). The user inputs `pos` and `mask` are set per split (`1665-1679`). Then `GRAPH_RECOMPUTE` is sent asynchronously (`ggml-rpc.cpp:1070-1081`).
3. **Android stage (RPC1).** The scheduler synchronizes and takes the slow copy: a **blocking GET from the laptop worker**, then a `SET` to Android (`ggml-backend.cpp:1785-1791`, `499-507`). RPC refuses a direct copy between different dispatchers (`ggml-rpc.cpp:777-785`).
4. **iPhone stage (RPC2).** A **blocking GET from Android** over Wi-Fi, then a `SET` to the iPhone.
5. **Logits.** A **blocking GET of 0.608 MB from the iPhone.**

The result is 3 serial blocking round trips per token, 2 of them over Wi-Fi, all hub-and-spoke through the laptop, with no worker-to-worker path.

Hardware byte counts agree (a, F57 warm `report.json`): bytes from iphone 9,725,258 B over 16 tokens, which is 0.608 MB per token. Laptop returned 124,058 B and Android 124,373 B. Decode took 10,122 ms for 15 steps, about **675 ms per token**.

Research (c): `research_notes/ShareCompute speed improvement avenues/rpc_traffic_reduction.md:10,25` says about one blocking exchange per link and about 11 KB up per link. It infers from byte counts that `GRAPH_RECOMPUTE` reuse is active, but no instrumentation confirms it.

**Symmetry already exploited upstream.** When a split graph's uid repeats, the client sends a tiny `GRAPH_RECOMPUTE` instead of re-serializing the graph (`ggml-rpc.cpp:1066-1082`, `1904-1919`). The graph is reused across decode tokens (`src/llama-context.cpp:1409-1420`). Split uids are regenerated only when a split is rebuilt (`ggml-backend.cpp:1585-1588`). This is template reuse; it is (a) implicitly, as code on every run's path, but its activity is only inferred from byte counts.

---

## 2. How layer shares are decided

- **Shares are the memory budgets.** `cfg['shares'] = [budget_mib per node]` in `NODES` order (`split_cluster.py:790`).
  - Budgets come from pairing: `init_cluster` (`77`, `98-100`) and the launcher's fixed `[768, 2048, 1536]` (`split_launcher.py:166`).
  - The probe passes them as `tensor_split` (`probe.cpp:63`, `93`).
  - llama.cpp normalizes them cumulatively and gives layer `il` to the first device whose cumulative share exceeds `il/(n_layer+1)` (`src/llama-model.cpp:1599-1622`). The output layer is index `n_layer`, so it always lands on the **last endpoint**, the iPhone (`1637`).
  - Result (a, physical): laptop 6 layers, Android 13, iPhone 10 including the output layer. The laptop, a different CPU class, gets the fewest layers purely because its memory budget is smallest.
- **No capability or throughput input exists anywhere.**
  - The hello carries runtime, platform, budget and build only (`split_cluster.py:403-406`, `WorkerModel.swift:552-555`, `WorkerSession.java:100`).
  - CPU features are only logged (`native/split/worker-main.cpp:15`, `Apps/ComputeWorker/Sources/EventLog.swift:395`, `EventLog.java:186-188`).
  - Thread counts are fixed literals (section 5).
- **Least-invasive plug-in points.**
  1. Replace `split_cluster.py:789-790` with one `plan(order, shares)` function fed by the budgets plus the previous run's `node_timing`, using `decode_compute_ms_per_graph` divided by that node's layer count. The probe accepts any positive float shares and any order of 127.0.0.1 endpoints (`probe.cpp:66`, `72`).
     - **Locality lever:** endpoint order alone decides who holds the output layer and so who returns 0.608 MB per token. Putting the laptop last moves that traffic to loopback.
     - Memory risk: the laptop's budget is 768 MiB and F45 recorded a free-RAM floor of 89.2 MiB.
  2. `validate_proof` ties RPC index to `NODES` position (`split_cluster.py:632-633`), so it must follow any new order.
  3. Capability can travel as optional hello fields, the same way `build` was added (`236-241`); the relay ignores fields it does not know.
- **Constraints any plan must respect.**
  - At most 3 endpoints (`probe.cpp:66`).
  - Every node gets at least 1 layer (`split_cluster.py:635`).
  - Budgets are enforced natively (`native/split/worker.cpp:92`).
  - A phone's budget is fixed for the life of its process (`WorkerModel.swift:363-366`, `NativeHost.java:14-18`).

---

## 3. Heartbeats, sampling and `observe_*` loops

Everything below runs on the **same single asyncio loop** as every relay bridge (`split_launcher.py:180`, `split_cluster.py:903`) unless noted.

| Activity | Period | Work done | Code |
|---|---|---|---|
| 2 phone heartbeats received | 0.5 s each | TLS decrypt, `json.loads`, 10 int checks | `split_cluster.py:242-248`; iOS `WorkerModel.swift:590`; Android `WorkerSession.java:104-109` |
| Laptop worker heartbeat | 0.5 s | `dumps` and TLS encrypt as client, then decrypt and parse at the relay, **both ends on this loop** | `split_cluster.py:408-409` |
| Native `SC_STATS` lines | 0.25 s | `readline`, `json.loads`, and a log write plus flush on the loop | `worker-main.cpp:17-26`; `split_cluster.py:389-392` |
| `watch_loop` | 0.5 s | trivial | `195-205` |
| `sample()` | 0.1 s | held max, `observe_nodes`, `observe_timing` with **`getsockopt(TCP_INFO)` or ctypes `WSAIoctl` per open tunnel socket** (up to 12) | `794-807`, `45-71`; `run_log.py:284-303` |
| `watch_memory` | 2 s | runs in `to_thread`, off the loop | `692-706` |
| Probe pipe | per line | 2 `SC_T` lines per token | `525-529`; `probe.cpp:137`, `147` |
| Dashboard `/status` | 1 s | an HTTP thread rereads the whole `active.log`, holding the GIL | `split_launcher.py:111-120`, `227-228` |
| iOS heartbeat and control | 0.5 s | on `@MainActor` with UI updates | `WorkerModel.swift:229`, `576-626` |
| iOS tunnel copy | continuous | task-group children, not main-actor (d) | `689-697` |
| Android heartbeat and service tick | 0.5 s and 2 s | separate threads from the tunnel threads | `WorkerSession.java:23`, `130`; `WorkerService.java:38`, `184-192` |

**Can these add per-token latency?** Yes in principle (d): any callback running when a bridge read is ready delays that hop by its own duration.

- Measured bound, loopback only (a): F56 `base-1` has a median token of 510.5 ms, of which workers' compute is 495.2 ms. The remaining `other_ms` is 15.3 ms (3.0%), covering relay, TLS, probe and all samplers together (`docs/evidence/f56-speed-levers-loopback/avx2-ab/base-1/report.json`).
- Physical: unmeasured.
  - No physical report contains `node_timing`. The F57 kit commit `936c69b` does not include `NodeTiming` (introduced in `f2ac2d8`); confirmed with `git merge-base`.
  - The stall detector flags only gaps over 2 s (`split_cluster.py:200`), so millisecond-scale interference is invisible.

---

## 4. Central decisions versus worker-local decisions

**Central, all in the coordinator or the probe:**
- **Pairing:** certificate, pin, token, budget and host (`split_cluster.py:77-104`; `split_launcher.py:155-162`).
- **Admission:** token, duplicate, runtime and budget checks (`split_cluster.py:216-226`). Only solicited data channels are accepted (`249-257`), and there is a 4-channel cap (`280`).
- **Endpoint creation** (`232-234`).
- **A barrier on all three joining** (`731-737`).
- **Build provenance** (`739`, `605-626`).
- **Model checksum and reference choice** (`750-777`).
- **Placement:** order and shares (`789-790`, followed by `llama-model.cpp:1599-1637`).
- **Probe policy:** parallel loading on by default (`probe.cpp:81-88`), backend sampling opt-in (`110-117`), 2 threads (`105`), context 512 / batch 256 / micro-batch 64 (`104`).
- **Laptop worker threads and cache:** 2 threads, cache off (`split_cluster.py:387`, `724-725`).
- **Failure:** the first fault latches (`173-176`, `260-266`, `289`, `728-730`), the probe is killed and the whole generation is discarded (`532-538`). There is no re-formation.
- **Fault injection** (`781-788`).
- **Proof gate** (`628-654`): equal tokens, disjoint layers parsed from the log, `graph_calls`, `peak` and bidirectional relay bytes above 0, and for physical runs platform, simulator, loopback and distinct-LAN checks.
- **Capacity verdict** (`589-599`) and **log collection** (`470-523`).

**Local to each worker:**
- Weight-cache hit, miss or reject, with a hash check on every hit (native cache patch; cache directories at `WorkerModel.swift:262-263` and `WeightCache.java:42`).
- Enforcing the budget it was given (`worker.cpp:92`).
- Choosing its native port (`WorkerModel.swift:371`, `NativeHost.java:22`, `split_cluster.py:381`).
- Its own 4-channel cap (`WorkerSession.java:24`, `114`; `WorkerModel.swift:606`; `split_cluster.py:420`).
- Pin verification (client side).
- Keep-awake: idle timer on iOS, wake lock and Wi-Fi lock on Android (`WorkerService.java:124-139`).
- Tearing itself down on error.

The RPC server makes no scheduling decision; it executes whatever the probe sends. It serves **one client at a time** with a listen backlog of 1 (`ggml-rpc.cpp:2265-2276`, `transport.cpp:736`).

---

## 5. Worker side on the phones

- **Threads are a hard-coded 2 everywhere, never derived from core count.**
  - iOS: `let threads: Int32 = 2` (`WorkerModel.swift:373`, `379`).
  - Android: the JNI call passes 2 (`app/src/main/cpp/worker-jni.cpp:11`), mirrored in the log line (`NativeHost.java:25-26`).
  - Laptop: `'2'` (`split_cluster.py:387`); probe also 2 (`probe.cpp:105`).
  - `sc_worker_run` accepts 1-16 (`worker.cpp:91`) and passes it to `ggml_backend_set_n_threads` (`ggml-rpc.cpp:2236-2241`).
  - A grep of the apps, `native/split` and the coordinator finds no `availableProcessors`, `activeProcessorCount` or `hardware_concurrency`.
  - The laptop is a 2-core A9-9420e (`docs/evidence/physical-f57-cpu-report/README.md:6`). During the laptop stage it runs probe (2) + worker (2) + the Python relay; oversubscription is plausible (d).
  - Phone core counts are not recorded anywhere. From outside knowledge (d), the moto g 5G (2024) has 8 cores and the iPhone17,5 has 6, so each phone uses 2.
- **Budget:** set at pairing (iPhone 1,536 MiB, Android 2,048 MiB), passed as `sc_rpc_set_budget` and fixed for the life of the process (`WorkerModel.swift:363-366`, `370-382`; `NativeHost.java:13-27`).
- **Cache:** iOS `Caches/rpc-weights`; Android `cacheDir/rpc-weights`. The laptop has none, so its weights are re-sent through two TLS legs every run: 298,844,200 B and 15.1 s for `upload:laptop` in the F57 warm run (a).
- **Per-run and per-token allocations (d):**
  - **Disposable threadpool per graph compute.** The RPC server never installs a threadpool, so every graph compute allocates two aligned buffers, creates 1 thread, joins it and frees everything (`ggml/src/ggml-cpu/ggml-cpu.c:3395-3403`, `3314`, `3334`, `3363`, `3455-3457`). That is once per worker per token. The work buffer, by contrast, is reused (`ggml-cpu.cpp:175-183`).
  - A new `rpc_server` object per client connection, so 8 per run per phone (`ggml-rpc.cpp:1944`).
  - Per-command vectors (`2107`, `2145`). On the iPhone that means allocating, zeroing and copying 0.608 MB per token for the logits.
  - Android: a JSON object and a JNI `NewLongArray` per heartbeat (`worker-jni.cpp:17`). iOS: a new `Data` object per received chunk.

---

## 6. Existing timing and telemetry a predicted-vs-actual validator could consume

- **`report.json` `node_timing`** (`run_log.py:326-397`; computed at `split_cluster.py:826-831`). Per node:
  - `compute_reported`, `run_graphs`, `run_compute_ms`;
  - `decode_graphs`, **`decode_compute_ms_per_graph`** (a mean from heartbeat deltas, `378`);
  - **`decode_rtt_ms`** and `load_rtt_ms`: n, min, median, p90 and max of the kernel's smoothed RTT on the relay-side socket of that node's tunnel, sampled every 0.1 s (`380-382`, `284-303`; returns `None` on macOS).
  - Globally: `token_ms` spread and `decode_token` with `median_token_ms`, `workers_compute_ms`, `other_ms` and `other_share`, which assumes one graph per node per token (`384-396`).
  - Sources: `compute_ns` from a timer around `ggml_backend_graph_compute` (`ggml-rpc.cpp:138-140`, `1897`, `1915`), heartbeat stats, and `SC_T` markers.
  - Status: (a) on loopback (F56); **(b) on hardware**, never in any physical report.
- **Probe:** per-token `token_ms`, `prefill_ms`, `decode_ms`, `wall_ms` and the `SC_T` wall-clock markers (`probe.cpp:119-157`; `run_log.py:312-324`).
- **Phases timeline** with `upload:*` and `cache:*` child spans (`run_log.py:132-276`), per-node `bytes_to_worker` and `bytes_from_worker`, cache deltas, `run_allocated_bytes`, capacity, `loop_stalls` (only over 2 s), host-memory floor, checksum rate, and `events.jsonl`.
- **Phone logs:** `channel_closed`/`tunnel_end` byte counts and durations, `heartbeat_late`/`heartbeat_send_slow` over 2 s, telemetry every 10 s.
- **Gaps for a validator:**
  - No per-hop, per-token timestamps (when each blocking GET was issued and when it returned).
  - No relay queueing or TLS time.
  - No per-token bytes per node; counters are cumulative and sampled.
  - Compute time is only a mean, never a per-graph distribution.
  - `decode_rtt` is a smoothed kernel estimate, not a per-message measurement.

---

## Coordination costs on the per-token critical path that a locality-aware design could remove

1. **Hub-and-spoke relaying between stages.** Each hop is a blocking GET from worker *i* plus a SET to worker *i+1*, both through the laptop. That is 2 Wi-Fi round trips, 1 loopback round trip and 2 one-way Wi-Fi SETs per token (`ggml-backend.cpp:1785-1791`, `499-507`; `ggml-rpc.cpp:769-785`). Removing it needs a peer-to-peer push, which RPC at the pin does not have.
2. **Logits return from the last device:** 0.608 MB per token over Wi-Fi, TLS and the relay (F57: 9,725,258 B for 16 tokens). Two ways to remove it:
   - make the laptop the last endpoint (`split_cluster.py:789`);
   - or use the opt-in `sc-drop-logits` sampler (`probe.cpp:22-51`, `106-117`), which has run on loopback only.
3. **The laptop's own stage is relayed twice:** 2 Python bridges, about 10 copies and 2 TLS operations per byte (`split_cluster.py:341-349`, `722-723`; `split_launcher.py:164-171`). Two fixes:
   - `plain_local`, which removes only the TLS;
   - or point the probe straight at the native worker's 127.0.0.1 port. That requires moving the gate's `min(rec['bytes']) > 0` check (`split_cluster.py:637`) to the worker's own counters.
4. **The single-thread Python relay on every phone hop:** about 5 copies and 1 crypto operation per byte, measured at 27 MB/s on the operator's laptop. At that rate (d), the logits pass alone would cost about 22 ms per token.
5. **Replicated per-token inputs:** `pos` and `mask` are SET separately to every worker on every token (`ggml-backend.cpp:1665-1679`), even though each worker could derive them locally. Removing this needs a protocol change.
6. **Mandatory synchronization before each slow copy** (`ggml-backend.cpp:1786-1790`). With RPC's single stream (`event_wait` does nothing), there is no overlap between one hop's SET and the previous stage's compute.
7. **Fragmented small messages:** 3 `send()` calls per command (`ggml-rpc.cpp:335-347`) under NODELAY on every socket, and the relay emits one TLS record per read (`split_cluster.py:139-142`). Unmeasured.
8. **Same-loop telemetry:** a 0.1 s sampler with a `getsockopt` per socket, 4 Hz `SC_STATS` parsing with file writes, and three heartbeat streams, one of them TLS at both ends (`split_cluster.py:242-248`, `389-392`, `408-409`, `794-807`). Bounded at 15.3 ms per token for all non-compute overhead on loopback; unmeasured on hardware.
9. **Per-token allocations:** a thread create and join plus threadpool buffers on each worker (`ggml-cpu.c:3397-3403`, `3455-3457`); response vectors zeroed before every GET (`ggml-rpc.cpp:2145`, `1726-1727`); zeroing `new[]()` plus `memcpy` per SET (`727-735`); `malloc`/`free` of each hop's temporary (`ggml-backend.cpp:503-507`). Likely microseconds against roughly 100-200 ms of compute (d).
10. **Fixed 2-thread workers regardless of core count** (`WorkerModel.swift:373`, `worker-jni.cpp:11`, `split_cluster.py:387`, `probe.cpp:105`), with likely oversubscription on the 2-core laptop. This is a compute cost, not a coordination one; listed because placement interacts with it.

Not per-token, but per run: 7 short setup tunnels per phone (about 3.2 s on the iPhone) caused by `weak_ptr` caching of dispatchers (`ggml-rpc.cpp:611-627`), and the laptop's uncached weights re-sent through two TLS legs every run (`split_cluster.py:724-725`).

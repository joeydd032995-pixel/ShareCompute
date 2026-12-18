# One model, three native compute workers

**Simplified setup:** use the standalone laptop test kit and QR-paired phone apps. See [Test kit quickstart](TEST-KIT-QUICKSTART.md). The build instructions below are for development.

Target hardware: a **4 GB laptop**, **8 GB Android phone**, and **8 GB iPhone**.
The iPhone executes assigned model layers using native C++ inside a Swift app.
An owned Mac is not required: GitHub Actions builds the app on a hosted macOS runner.

This is a bounded proof, not a production inference service. Start with the pinned
Qwen2.5-0.5B-Instruct Q4_K_M model (491,400,032 bytes), a 512-token context, and 24
generated tokens. The small model makes installation, transport, and numerical
verification possible before increasing memory use. It does not demonstrate a model
larger than any single device's capacity. The capacity test below does, and has passed on the
operator's own three devices (F43, `evidence/physical-3b-capacity/`).

## What combining RAM means here

The three operating systems do not expose a shared 20 GB address space. Instead,
llama.cpp assigns different layers of one model to workers. Each worker stores its
assigned weights and runs its part of the inference graph; the runtime transfers
intermediate tensors between them. OS memory, runtime overhead, shared tensors, and
communication buffers reduce usable capacity. Wi-Fi adds latency and may make this
slower than local inference. Capacity and speed are separate measurements.

| Device | Role | Default RPC buffer budget |
|---|---|---:|
| Laptop | Coordinator, GGUF file, tokenizer, shared tensors, native layer worker | 768 MiB |
| Android | Native CPU layer worker under Termux | 2,048 MiB |
| iPhone | Native CPU layer worker in the foreground | 1,536 MiB |

These are limits on allocated **RPC buffers**, not whole-process RSS limits or promises
of available memory. The OS can still terminate an app. They include tracked weight,
KV, and compute buffers; code, graph metadata, TLS, and the laptop's non-RPC allocations
are additional. Model sizes and layer counts do not produce perfectly balanced bytes.

All binaries use llama.cpp revision
`4da6337767f973e2b4d0797e5b323d77d8565e4a` with four repository patches, applied in order by
`scripts/build_split_runtime.py`: `native/split/llama-budget.patch` (buffer budgets and counters),
`native/split/llama-cache.patch` (the weight cache below) and `native/split/llama-parallel-load.patch`
(the endpoints' weights load at the same time instead of one after the other; `SC_PARALLEL_LOAD=0` turns it off,
and `scripts/verify_parallel_load.py` checks it), and `native/split/llama-timing.patch` (each worker's time inside graph
computation, reported as `compute_ns` and summarised in `report.json` `node_timing`, F56).
CPU-only execution avoids dependence on incompatible device GPU runtimes.

## Weight cache

Each phone keeps the weights it receives in its app cache directory (Android `cacheDir/rpc-weights`,
iOS `Library/Caches/rpc-weights`). On the next run with the same model, the laptop asks before
sending each weight tensor over 1 MiB, and the phone loads it from storage instead. The phone checks
every cached file against its hash before using it; a damaged or partial file is deleted and sent
again, never computed with (F38). On loopback a warm run sent the Android worker 16 MB instead of
125 MB, and the iPhone worker 9 MB instead of 215 MB.

On the operator's physical Android phone and iPhone the second of two back-to-back runs sent them
24.4 MiB instead of 325.0 MiB (−92.5%) and took 18.4 s instead of 69.6 s. Every cached byte was a
hit and none was rejected (F39, `evidence/physical-weight-cache/`). The Wi-Fi saving there is a measured
byte count. Survival across an app kill or reboot, and the damaged-file case on a phone, have not
been observed.

Desktop workers started by `split_cluster.py` use a cache only with `--cache-dir DIR`, which gives
each worker `DIR/<node>`. The laptop's own worker leaves it off by default: its shard travels over
loopback, so caching it saves nothing. `report.json` records each worker's cache hits, stores and
rejections for the run under `workers.<node>.cache`.

## Capacity test

The 0.5B model fits on every worker, so it proves splitting and not pooling. The capacity profile
is Qwen2.5-3B-Instruct at **Q8_0** (3,616,088,480 bytes, pinned in `scripts/download_split_model.py`).
The Q4_K_M file of the same model was the first choice and is not enough: one worker holds it in
1,890 MiB, inside the Android budget (F40).

| One worker needs for the whole Q8_0 model | 3,183 MiB |
|---|---:|
| Largest single budget (Android) | 2,048 MiB |
| The three budgets together | 4,352 MiB |

On Linux loopback the three budgets pooled and ran it: allocations during the run 562 / 1,348 /
1,299 MiB (laptop / Android / iPhone), tokens equal to the reference
(`evidence/capacity-loopback/`). **On 2026-10-10 the same test passed twice on the operator's own
laptop, Android phone and iPhone**, with those three numbers identical to the byte, 3,209.1 MiB
pooled against the 2,048 MiB largest budget, and tokens equal to the reference
(`evidence/physical-3b-capacity/`). Expect roughly 1.2–1.4 tokens/s: the first run took 8.2 minutes
end to end, and the second, with the phones' weight caches warm, 2.4 minutes.

- **Reference, not baseline.** The laptop never runs this model unsplit. The coordinator takes
  `--reference native/split/reference-capacity.json`, tokens recorded from the same runtime on a Linux
  PC, and `report.json` says `"baseline_source": "pinned-reference"`.
- **What the claim is.** `report.json` has a `capacity` block. When what the workers held during the run
  (`run_allocated_bytes`, not their lifetime peaks) adds up to more than the largest budget it says so and replaces the "small-model" note. This is a
  statement about worker budgets, not about physical memory limits.
- **Limits.** The generation is allowed an hour, since the first upload sends about 2,580 MiB to the
  phones. The laptop's real memory use is about 570 MiB for its worker and 391 MiB for the probe.
- **Reproduce on loopback:** `python3 scripts/download_split_model.py --profile capacity`, then
  `python3 scripts/verify_capacity.py --bin-dir build/desktop/bin --model models/split-capacity.gguf --out split-runs/capacity`.

## Speed-comparison models

Two more pinned profiles exist to compare **speed**, not capacity: `coder` (Qwen2.5-Coder-1.5B-Instruct Q8_0, 1.9 GB) and
`qwen3b-q4` (Qwen2.5-3B-Instruct Q4_K_M, 2.1 GB). Each fits the Android budget alone, so neither is claimed as a capacity result
(`exceeds_largest_worker_budget` is false); the split still places layers across all three devices by the usual budgets. Each is
checked against tokens recorded from a single-process run on Linux (`native/split/reference-coder.json`,
`reference-qwen3b-q4.json`). On a Linux loopback rehearsal both passed with equal tokens and decode took 3.9 s (Coder) and
7.1 s (3B Q4_K_M) for 16 tokens with no network (`evidence/f54-speed-model-profiles/`, F54). **They have not run on the physical
devices.** Reproduce with `python3 scripts/download_split_model.py --profile coder` (or `qwen3b-q4`) and `split_cluster.py loopback --reference`.
Their quality against the 3B Q8_0 model is in F53 (`evidence/f53-model-quality/`).

## Speed plan for the 3B model (laptop 1 / Android 15 / iPhone 20)

By default each device gets a share of the layers in proportion to its memory budget. For the 3B capacity model
that puts 7 layers on the laptop, which F60 measured as over half of every token. The laptop is 6-8 times slower
per layer than the Android phone and 14-17 times slower than the iPhone.

The dashboard's **Layer split** list offers one other choice, for the 3B capacity model only: **Speed plan**.
- The laptop keeps 1 layer, the Android phone takes 15, and the iPhone takes 20 plus the output layer.
- The iPhone's budget rises from 1,536 to 2,048 MiB, because it needs about 1,928 MiB.
- F60 predicts about 2.1-2.5 tokens/s. **That has not been measured on the devices.** On loopback the plan places exactly those
  layers, with tokens equal to the reference, so it is still a capacity run (F61, `evidence/f61-layer-plan-loopback/`).

Before the first run with it:

1. Choose **3B capacity test**, then **Speed plan**, then press **Start test**.
2. On the iPhone, close the app completely and reopen it. It keeps its old budget until it restarts.
3. Scan the iPhone's new QR code. The old pairing is refused. The Android phone's pairing is unchanged.

Switching back to **By memory budget** returns the iPhone to 1,536 MiB, so the same restart and scan are needed then.
From the command line, the same plan is `split_cluster.py init --budgets 768 2048 2048` and then
`split_cluster.py coordinator … --layers 1 15 20`. The gate fails a run whose layers land anywhere else.

## Get the builds

1. Check out `main`.
2. Easiest: take the four files from the [latest release](https://github.com/joeydd032995-pixel/ShareCompute/releases/latest) and skip the rest of this step. Otherwise open the [Actions run](https://github.com/joeydd032995-pixel/ShareCompute/actions/runs/38026778633)
   for commit `c7fb789` and download the matching
   [Windows](https://github.com/joeydd032995-pixel/ShareCompute/actions/runs/38026778633/artifacts/11660254154),
   [Linux](https://github.com/joeydd032995-pixel/ShareCompute/actions/runs/38026778633/artifacts/11661396530),
   [Android ARM64](https://github.com/joeydd032995-pixel/ShareCompute/actions/runs/38026778633/artifacts/11660756347), and
   [iPhone IPA](https://github.com/joeydd032995-pixel/ShareCompute/actions/runs/38026778633/artifacts/11660432499)
   artifacts as appropriate. Builds older than September 29 lack QR pairing, and
   builds older than October 4 lack the readable join errors and the Android
   foreground service. These CI artifacts expire; use a later successful run of
   the same workflow after they expire.
3. Desktop artifacts contain `sc-rpc-worker` and `sc-split-probe` (`.exe` on Windows).
   Extract these into `build/desktop/bin/` in your checkout. On Linux run
   `chmod +x build/desktop/bin/sc-*` after extracting.
4. The Android ARM64 artifact contains the same native executables. Android 9+ and
   a 64-bit ARM device are required by this build. Only the worker is needed there.
5. The iOS artifact contains `ShareCompute-unsigned.ipa`. **It must be signed before
   a physical iPhone can install it.** The simulator artifact is evidence, not an
   installable phone app. The app requires iOS 16+.

The Windows and Linux artifacts target x86-64; the CPU build uses a conservative
instruction set, including SSE4.2. A Chromebook requires a working Linux environment.
If your laptop is ARM-based, build natively for that platform instead of using x86-64
artifacts. Windows compilation requires Visual Studio C++ Build Tools, but running
the artifact does not require installing the compiler.

### Install the iPhone app without owning a Mac

Use your Windows or Linux laptop to bootstrap SideStore following its maintained
[prerequisites](https://docs.sidestore.io/docs/installation/prerequisites) and
[installation instructions](https://docs.sidestore.io/docs/installation/install).
They cover iloader, the USB connection, Apple Account sign-in, device trust,
Developer Mode, and the LocalDevVPN setup.

Save `ShareCompute-unsigned.ipa` in the iPhone's Files app, then use SideStore's
local IPA import in **My Apps** to sign and install it with your own account.
Keep signing credentials in the signing tool; this repository and its CI do not need
your Apple password, certificate, or provisioning profile. Free-account apps need
periodic refresh; SideStore's [FAQ](https://docs.sidestore.io/docs/faq) documents
the app limits. This CPU worker needs no JIT activation or special increased-memory
entitlement. The signing/install procedure still needs verification on your phone.

GitHub's [standard hosted runners](https://docs.github.com/en/actions/reference/runners/github-hosted-runners)
include macOS and are free for public repositories. This build route uses a cloud
Mac only during compilation; inference uses your three devices.

## Prepare the laptop

Install Python 3.11+ and, for the coordinator's certificate generation, cryptography.
On Linux, use `python3` wherever your installation does not provide `python`:

```sh
python -m pip install cryptography==46.0.0
python scripts/download_split_model.py
python scripts/split_cluster.py init --host 192.168.1.20
```

Replace `192.168.1.20` with your laptop's LAN address. All devices must be on a network
that permits peer connections. Allow inbound TCP 9443 on the laptop's private-network
firewall. No router port forwarding is needed. Keep the laptop awake.

`init` creates `.sc-pairing/cluster.json`, a TLS key/certificate, and separate
`laptop.json`, `android.json`, `iphone.json` pairing files. Transfer only `android.json`
to Android and only `iphone.json` to the iPhone's Files app, using a trusted channel.
These files contain credentials. Do not commit, share publicly, or include them in logs.
Each worker pins the laptop's certificate **before sending its credential**. The laptop
requires the per-worker token on both control and data connections. Pairing certificates
are created for 30 days; regenerate the directory and re-pair when rotating credentials.

To use smaller budgets, initialize a new directory with
`--budgets 512 1024 768` (laptop, Android, iPhone). Do not equate installed RAM with
available worker RAM. Changing an iPhone's budget requires restarting its app.

## Prepare Android

Use [Termux](https://termux.dev/) from its official distribution instructions.
Keep its session active and disable battery optimization for that session if Android
stops it. No full-model download is needed on either phone.

```sh
pkg install python git
git clone https://github.com/joeydd032995-pixel/ShareCompute.git
cd ShareCompute
mkdir -p build/android/bin
```

Copy the Android artifact's `sc-rpc-worker` to `build/android/bin/` under Termux's
private home, and copy its pairing file to `android.json` there. Do not execute the
binary from shared Downloads storage. Then:

```sh
chmod +x build/android/bin/sc-rpc-worker
python scripts/split_cluster.py worker --pair android.json --binary build/android/bin/sc-rpc-worker
```

Start the laptop coordinator first (below). If you prefer compiling on the phone,
install `clang cmake ninja` with `pkg`, then run
`python scripts/build_split_runtime.py --platform android --jobs 2`.
The runtime version is checked before joining. The Android worker uses Python's
standard TLS library and does not need the cryptography package.

## Run the physical proof

On the laptop, start the coordinator. On Windows PowerShell use this single line:

```powershell
python scripts/split_cluster.py coordinator --worker-binary build/desktop/bin/sc-rpc-worker.exe --probe-binary build/desktop/bin/sc-split-probe.exe --model models/split-proof.gguf --tokens 16 --out split-runs/physical-1
```

On Linux use:

```sh
python3 scripts/split_cluster.py coordinator --worker-binary build/desktop/bin/sc-rpc-worker --probe-binary build/desktop/bin/sc-split-probe --model models/split-proof.gguf --tokens 16 --out split-runs/physical-1
```

Start Android's worker command. Alternatively, install the Android APK and paste the contents of
`android.json` under its pairing-code field. On the iPhone open **ShareCompute Worker**, expand
**Paste code or import file**, import `iphone.json`, tap **Connect**, and allow local-network access. Keep the app in the
foreground. All three must join within 180 seconds; use `--join-timeout 600` if setup
needs longer. Use a new `--out` directory for each run.

The laptop runs a local baseline and then the split generation. The final
`report.json` passes only when it has all of:

- Nonempty, disjoint native layer assignments on the three RPC devices.
- Positive native graph-execution counts and tracked buffer allocations on each worker.
- Bidirectional traffic through every authenticated worker tunnel.
- A successful bounded generation with exactly the same greedy token IDs as the baseline.
- For physical mode, an Android worker and a nonsimulator iOS worker at distinct,
  nonloopback addresses. These platform flags are reported by trusted workers, not
  cryptographic hardware attestation.

CPU floating-point differences across architectures can change greedy choices in a
near tie. The Linux x86-64 and macOS ARM baselines matched for the first 19 tokens of
this fixture and differed at token 20. The physical commands use a 16-token fixture
for that reason. A mixed-CPU run can still differ sooner; the strict gate will fail
rather than quietly relax numerical validation. A 16-token PASS proves the bounded
three-worker execution, not numerical identity for every possible prompt or length.
Preserve `report.json`, `events.jsonl` and `*.log` for diagnosis; do not publish the pairing
directory. The dashboard's download includes all of them.
Model-generated fixture text is not a factual answer or a model quality evaluation.

Backgrounding the iPhone disconnects it. A lost worker, allocation refusal, bad token,
wrong runtime, stalled heartbeat, timeout, or failed native decode fails the run.
No partial generation is accepted. Restart the coordinator and reconnect the workers
for another run; this proof does not claim live failover or in-process recovery.

## Getting the logs from all three devices

At the end of every run, pass or fail, the laptop asks each phone that is still connected for its own
log, then sends each phone one ZIP holding the report, the laptop's logs and **every** device's log.
So you can save the whole run from whichever device is to hand:

| Device | Where |
|---|---|
| Laptop | **Download all logs** in the dashboard's step 3 |
| Android | **Share all devices' logs**, under Export log |
| iPhone | **Share logs from all devices**, above the Event log section. The ZIP is also in the Files app under On My iPhone › ShareCompute Worker › logs |

It is the same ZIP everywhere. Each device's own log is under `devices/<node>/`, and `contents.json`
says which devices answered. A phone that disconnected before the end, or that runs an app built
before this feature, is listed there with the reason and its log is missing. Use **Export log** or
**Share event log** on that phone as before. The exchange runs after `report.json` is final, so it
can never change a result. The laptop waits at most 30 s for the phones' logs, then up to 60 s for each phone to save the ZIP.
The phones keep only the newest ZIP. The ZIP carries no pairing code, token or key.

## What a run measures

Three physical runs could not say which build produced them, and F42's failure cannot be explained
because no log of it was ever captured. Every run now records the following, and records it **even
when the run fails** — a failed run's measurements are the diagnostic.

| In `report.json` | What it answers |
|---|---|
| `build.coordinator`, `build.probe`, `build.workers`, `build.app_builds` | Which commit each component was built from. `unknown` where a component cannot say. The probe is listed because it runs **both** the baseline and the split, so a probe from another commit makes the two token streams the proof compares incomparable. |
| `build.mismatch`, `build.commits` | Whether two components disagree. A run with mixed builds executes and keeps its timings, but **cannot be a PASS**: it is not comparable evidence. |
| `build.unknown` | Components that reported no commit. That is missing provenance, not a contradiction, so it does not fail the run — it warns. |
| `model_checksum.seconds`, `.mib_per_s` | How long checksumming the model took, and how fast. |
| `model_checksum.exceeded_heartbeat_limit` | Whether that checksum outlasted the 10 s heartbeat limit. Harmless now, because the checksum runs off the event loop, but `true` means this machine was slow enough that a kit older than PR #36 would have dropped every device here (F41). |
| `phases` | Every phase with its start and duration, plus `unaccounted_ms` — the share of the wall clock no phase claims. F43 could not say where 115 of 141 seconds went; this is the number that says. |
| `phases[].parent`, `upload:<node>`, `cache:<node>` | Inside `split_generation`, one child per node whose counters moved: when the bulk of its upload (`upload:*`, bytes the relay forwarded toward the worker, `to_worker`) and of its cache activity (`cache:*`, the worker's own `hit` and `stored` bytes) happened. Children are detail inside their parent and are left out of `measured_ms`. The window runs from 1% to 99% of the node's eventual total, because the relay's byte counter also counts the handshake and per-token traffic, so its first and last change span the whole connection. `resolution_ms` is the longest gap between samples (about 0.1 s unless the event loop stalled), and either edge is that uncertain. `upload:*` counts what the relay's socket to the worker accepted, which can run ahead of what the worker received. For a warm run the upload total is small enough that compute traffic is a large share of it, so read `cache:*` instead. Each child also carries `resolution_ms`, `first_step` and `first_step_share`. The cache counters advance only after a whole tensor has been hashed, read and installed, and arrive as heartbeat snapshots every 250-500 ms, so `cache:*` is stamped with snapshot arrival times and its `resolution_ms` is the heartbeat gap, not the 0.1 s poll. When `first_step_share` is large, `began` is when the first unit *finished*, and the work on it happened earlier for an unknown time (a share of 1.0 is a zero-length span). A child is `ok: false` when the run failed before sampling finished, and its window is then relative to a partial total. A snapshot that arrives after the probe returned is clamped to the probe's return; the sampler runs through `settle_counters` so the last heartbeat is included. The events log carries each child's `began_ts` and `ended_ts`, since the line itself is written later. |
| `host_memory.at_start`, `.min_available_bytes` | Laptop memory headroom, sampled throughout. F43 recorded none. |
| `loop_stalls` | Every time the coordinator's event loop stopped running, with its length. An alternative cause of a dropped heartbeat (F42), now distinguishable from a quiet phone. |

`events.jsonl` beside the report is one JSON object per line, flushed as it happens, so a run that is
killed still leaves its history. Each line has `at_ms`, `ts` and `ev`; joins carry each worker's
build, platform, peer and budget.

**Use `ts`, not `at_ms`, to compare the three logs.** Each device's `at_ms` counts from when *its
own* log began, and the phone apps start long before a run does, so their elapsed values have
unrelated origins — lining the logs up on `at_ms` puts events in the wrong order. `ts` is UTC and is
the same field on every device: the laptop and iPhone both call it `ts`, and Android writes the
identical value as `wall`. "Which device saw the failure first" is the question F42 could not answer,
and `ts` is what answers it.

Two limits worth knowing. A logging failure never fails a run: if the disk fills or goes read-only
the file sink is dropped, `events.jsonl` stops there, and the run and `report.json` continue — the
timeline is still in the report. And the mixed-build gate compares commits only, so it does not
notice a component built from a *modified* checkout; `build.coordinator.dirty` records that for the
laptop, but a worker binary carries only the bare commit it was branched from. That can only arise
when building from source — a packaged kit and the CI-built phone apps are never in that state.

Both phone apps keep their own log and can export it, so a phone that appears to go silent can be
asked what it saw. The quickstart has the buttons.

A checksum rate is a property of the machine at that moment, not of its hardware: on a loaded host
this project measured 11 MiB/s for a file the same host hashed at 320 MiB/s when idle. Read
`exceeded_heartbeat_limit` rather than comparing rates between runs.

## Build and verify from source

```sh
python scripts/build_split_runtime.py --jobs 2
python scripts/test_split_cluster.py -v
python scripts/verify_split_runtime.py --bin-dir build/desktop/bin --model models/split-proof.gguf --out split-runs/check
```

The matrix uses three native processes on one host: successful generation, worker
death **after observed computation**, and allocation refusal at 64 MiB per worker.
It deliberately labels these as loopback results. CI additionally builds Android,
Windows, and iOS and runs the actual Swift/native app in the iOS Simulator as the third
worker. All five jobs passed on the validated run. In the simulator report, all three
workers held distinct layers, each completed 24 native graphs, and the generated
tokens matched the local ARM baseline. Simulator success still does not prove
physical iPhone memory or LAN behavior.

The native RPC listener binds only to loopback on each device. TLS reverse tunnels
carry its bytes across the LAN; raw RPC is never opened to the network. This protects
against unpaired network clients. Upstream RPC remains experimental and assumes a
trusted client: the paired laptop can supply native graph instructions and must be
trusted. This is not a hostile multi-tenant compute sandbox.

Local execution evidence is under [evidence/three-device-split](evidence/three-device-split/).
A physical PASS from an actual laptop, Android phone and iPhone is recorded in
[evidence/physical-three-device](evidence/physical-three-device/) (F37).

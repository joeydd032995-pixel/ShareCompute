# Findings

Research log. Anything discovered goes here immediately, before it is lost.

---

## F1 — MLX `DistributedGroup` is static and never torn down

`Apps/InferRing/Ring/Manager.swift` writes a hostfile mapping rank → address, sets `MLX_RANK`,
and calls `DistributedGroup.initialize(strict: true)`. A grep across all 43 Swift sources shows
`DistributedGroup` appears only as a type annotation and in that single `initialize` call. There
is **no** `finalize`, teardown, or release anywhere.

**Consequence:** membership cannot be mutated. Topology changes have to be modelled as epochs —
destroy the group, re-plan, rebuild.

---

## F2 — Every generated token is an all-ranks barrier

`Apps/InferRing/Ring/AutoParallel.swift`:
- `PipelineFirstLayer.callAsFunction` → `group.recvLike(x, source: r-1)` for all ranks but 0.
- `PipelineLastLayer.callAsFunction` → `group.send(...)` then **`group.allGather(output)`**, on
  every forward pass.

**Consequence:** a lease cannot be attached to a rank that is inside a per-token collective. An
elastic node either belongs to the current epoch's group or it hosts no pipeline stage at all.

---

## F3 — There is no failure detection today

- `DataClient.ping()` is defined (`Apps/InferRing/InferRing/Services/DataClient.swift`) and
  called from **nowhere** in the codebase.
- `RingCoordinator.processElectionMessage` calls `bonjourClient?.stopSearching()` immediately
  after `mlxManager.initMLX(...)` succeeds — the app stops observing topology at exactly the
  moment inference begins.
- The only liveness signal is Bonjour add/remove, and it is switched off.

---

## F4 — Zero iOS lifecycle handling

Grep across all sources finds no `scenePhase`, no `willResignActive`, no
`UIApplicationDidEnterBackground`. `Infer-Ring-Info.plist` declares **no `UIBackgroundModes`**.
The only nod to staying alive is `UIApplication.shared.isIdleTimerDisabled = true` set during
load and generation.

**Consequence:** backgrounding the iOS app kills its sockets with no notice to any peer. This is
the single most common real-world failure and it currently deadlocks the whole ring.

---

## F5 — Three defects in shard assignment

`Apps/InferRing/InferRing/Services/ModelManager.swift`, `assignShardMetadata` /
`checkIfCanLoad`:

1. **Remainder concentration.** `nLayers * deviceMemory / totalMemory` is integer division, so
   every device truncates; `endLayer: rank < size-1 ? … : nLayers` then dumps all accumulated
   remainder on the final rank.
2. **nil-profile inconsistency.** `assignShardMetadata` substitutes `1GB` for a device with no
   `hardwareProfile`, but `RingCoordinator.usableRAM` `compactMap`s nil profiles away entirely.
   The device contributes to the numerator but not the denominator, so boundaries can exceed
   `nLayers` and are then silently clamped by `safeStart`/`safeEnd` in `pipelineAutoParallel`,
   producing an empty or truncated shard with no error surfaced. `requestMissingProfiles()`
   fetches profiles best-effort, so one failed HTTP call triggers this.
3. **Aggregate-only feasibility.** `checkIfCanLoad` compares model size against the *sum* of
   `usableRAM`. A plan that fits in aggregate but assigns some device more than its own RAM
   passes and then OOMs at load.

---

## F6 — Unused fault-injection hooks already exist

`Apps/InferRing/Ring/Models/Shards.swift` declares `ShardMetadata.immediateException: Bool` and
`ShardMetadata.shouldTimeout: Double?`. Both are encoded/decoded and travel inside
`ModelLoadRequest`, but grep shows **no reads anywhere** — they are dead scaffolding.

**Consequence:** the chaos-testing hooks the spec asks for in §3b are already plumbed end to end.
Wiring them up is cheap.

---

## F7 — The control plane is unauthenticated

`DataServer.FileServerHandler` serves `/elect`, `/loadModel`, `/startGeneration`, `/resetChat`,
`/getHardwareProfile`, `/download`, and the OpenAI-compatible routes over plain HTTP with no
authentication. Any LAN device advertising a Bonjour name prefixed `InferRing` is accepted as a
peer.

Separately, `ModelManager.streamResponseChunks` broadcasts `GenerationRequest` — which carries
the **full conversation history** — to every peer in cleartext.

**Consequence for this milestone:** adding `/epoch` and `/lease/revoke` unauthenticated would
hand any LAN device a one-request ring-teardown primitive that does not exist today. A shared
ring secret is therefore in scope for M1. `swift-crypto` 4.2.0 is already a resolved dependency
(via async-http-client), so no new package is needed.

---

## F8 — Environment limits on verification

This container is **x86_64 Linux (Ubuntu 24.04)**. It has no macOS, no Xcode, and no Apple
Silicon, so:

- `ShareComputeCore` **can** be built and tested here (Swift 6.1.2 toolchain installed to
  `/opt/swift`; the package intentionally has no external dependencies).
- The Xcode project, anything importing MLX/UIKit, and both spikes **cannot** run here. They
  require a Mac.

---

## F9 — The app depends on **forks** of MLX, not upstream

`Apps/InferRing/Infer Ring.xcodeproj/project.pbxproj` pins:

- `https://github.com/N1k1tung/mlx-swift` branch `ios-distrib-0.3.0`
- `https://github.com/N1k1tung/mlx-swift-lm` branch `ios-distrib-0.3.0`

Neither appears in `Package.resolved` (Xcode stores branch-pinned remote packages in the pbxproj).
The fork pins upstream `ml-explore/mlx` at submodule commit `38ad257088fb2193ad47e527cf6534a689f30943`.

This matters for both spikes: they must be answered against *these* sources, not upstream MLX.
It also means patching MLX is already within the project's idiom — a fork is being maintained.

---

## Spike A — Can an MLX `DistributedGroup` be re-initialized in-process?

**Status: ANSWERED — NO. Determined by source inspection; no hardware needed.**

Two independent blockers, either of which is fatal on its own.

**1. There is no way to free a group.** `mlx-swift` fork,
`Source/MLX/DistributedGroup.swift:15-17`:

```swift
deinit { // this requires slight update for cmlx which I rather avoid, commented out for now
//        mlx_distributed_group_free(group)
}
```

The only free call is commented out, with the fork author noting it needs a cmlx change they
chose not to make. `grep` over `mlx/distributed/distributed.h` and `distributed_impl.h` finds no
`finalize`, `shutdown`, `destroy`, `reset` or `cleanup` entry point at all.

**2. Even if it could be freed, re-initialising returns the stale group.** Upstream
`mlx/distributed/distributed.cpp:141-148`:

```cpp
Group init(bool strict, const std::string& bk) {
  static std::unordered_map<std::string, std::shared_ptr<detail::GroupImpl>> backends;

  // Already initialized so return the group.
  if (auto g = backends.find(bk); g != backends.end()) {
    return Group(g->second);
  }
  ...
```

`backends` is a **function-local static**, cached for the lifetime of the process. The second and
every subsequent `mlx_distributed_init` short-circuits and hands back the first group — with the
original world size and the original hostfile. `MLX_HOSTFILE` and `MLX_RANK`, which
`Ring/Manager.swift` rewrites per ring formation, are read only on the first call.

**Consequence: `MLXManager.teardown()` as planned cannot be written.** Tearing down and
re-initialising the group in-process is not a hard problem here, it is an unavailable operation.
The approved plan gated on this and said to stop and re-plan — see "Re-plan" below.

---

## Spike B — Can a survivor escape a blocked collective?

**Status: ANSWERED — NO. Determined by source inspection; no hardware needed.**

`mlx/distributed/ring/ring.cpp`. Each socket has a worker thread draining queues of `SocketTask`,
each of which carries a `std::promise<void>` that the collective awaits.

Promises are fulfilled on the success path only (`ring.cpp:208-217`):

```cpp
if (delete_recv) { recvs_.front().promise.set_value(); recvs_.pop_front(); ... }
if (delete_send) { sends_.front().promise.set_value(); sends_.pop_front(); ... }
```

The failure path (`ring.cpp:260-262`) abandons them:

```cpp
if (error_count >= 10) {
  log_info(true, "Too many send/recv errors. Aborting...");
  return;
}
```

The worker returns, leaving the outstanding tasks — and their unfulfilled promises — sitting in
`recvs_`/`sends_`. The promises are not destroyed, so `future::get()` does not even receive
`broken_promise`. It waits forever. No C++ exception is thrown, so nothing propagates to Swift and
the existing `MLX.withError` wrapper in `Manager.swift:35` has nothing to catch.

There is a second, probably more common variant: `error_count` is incremented only when
`errno != EAGAIN` (`ring.cpp:241`, `:256`), and an orderly close returning `r == 0` is not
distinguished from "no data yet". A peer that is suspended rather than reset may therefore never
push the counter to 10 at all — the loop spins indefinitely instead. Both variants end the same
way: **the survivor hangs permanently.**

Sockets are also explicitly non-blocking with no `SO_RCVTIMEO`/`SO_SNDTIMEO`
(`ring.cpp:133`, `:140`), so there is no timeout to lean on.

**Consequence:** a Swift-level watchdog can *detect* the hang but cannot clear it. The blocked
thread is unrecoverable inside the process.

---

## Re-plan (both spikes failed)

What survives untouched: **`ShareComputeCore`**. It deliberately imports neither MLX nor UIKit, so
none of the above invalidates it. That boundary is the reason the failure is contained.

What changes: an epoch cannot be *enacted* by re-initialising in-process. Three options, in
preference order:

1. **Patch the MLX fork** — the only route that works on iOS. Needs (a) `mlx_distributed_group_free`
   exposed through mlx-c, which is precisely the "slight update for cmlx" the fork author deferred;
   (b) a `distributed::reset()` in `distributed.cpp` that clears the `backends` static and tears
   down ring sockets; and (c) fulfilling abandoned promises with an exception on the abort path in
   `ring.cpp` so survivors fail instead of hanging. (c) alone would make hard-failure recovery
   possible and is the smallest high-value change.
2. **Process restart** — relaunch with a new hostfile. Viable on macOS, impossible on iOS, so it
   cannot deliver the milestone's headline scenario.
3. **Ship detection without re-formation** — no MLX changes at all. Drain-on-background plus
   heartbeats cannot re-form the ring, but they convert *today's silent permanent hang* into a
   detected, reported failure with a clear "ring lost" state. Strictly better than current
   behaviour and independently shippable.

Option 3 is the honest immediate deliverable; option 1 is what actually completes the milestone.

---

## F10 — An exception may not escape a dispatched MLX task

`mlx/backend/cpu/encoder.h`, `CommandEncoder::dispatch` binds the callable and hands it to
`scheduler::enqueue`. There is **no `try`/`catch` in that path**; the only one in `scheduler.h` is
inside `~Scheduler()`. An exception thrown from a collective's execution path therefore unwinds a
scheduler thread with no handler and calls `std::terminate()`.

**Consequence:** the intuitive fix for Spike B — "make `ring.cpp` throw" — converts a hang into a
hard crash of a shipping App Store app. Failures must be *recorded* on the scheduler thread and
rethrown from the graph-building layer, which runs on the caller's own thread.

Note three throws are **already** reachable from inside those lambdas today (unsupported send/recv
neighbours, and an `all_reduce` too small to split), so this crash is latent in upstream MLX.

---

## F11 — `wait()` silently discards the failure

All ten future consumption sites in `ring.cpp` call `f.wait()`, never `f.get()`.
`std::future::wait()` returns **normally** on a promise carrying an exception — the state is ready,
and nothing is thrown.

**Consequence:** setting exceptions on the promises without also converting every `wait()` to
`get()` would replace the hang with *silent data corruption* — execution continuing over
incomplete buffers. That is strictly worse than the current behaviour, because a hang is at least
visible. The two changes are only safe together.

---

## F12 — `Cmlx` is a source target

`Package.swift` in the mlx-swift fork declares `Target.target(name: "Cmlx", path: "Source/Cmlx", …)`,
compiling the vendored `mlx` and `mlx-c` submodule sources directly through SwiftPM — no binary
framework, no CMake step. Patching MLX means editing submodule sources and rebuilding normally,
which is what makes milestone 2 tractable at all.

---

## F13 — `ios-distrib-0.3.0` is a tag, and the project asks for it as a branch

Confirming which sources Stage 2 had to be written against turned up a discrepancy in the pin
recorded in F9.

`project.pbxproj` declares both mlx-swift packages with `kind = branch`:

```text
repositoryURL = "https://github.com/N1k1tung/mlx-swift";
requirement = { branch = "ios-distrib-0.3.0"; kind = branch; };
```

On the remote, `ios-distrib-0.3.0` exists **only as a tag**, at `c53d302197489acbb6b3a81dc1635d0aae75b163`.
The branches are `ane`, `ios-distrib`, `main` and `update` — there is no branch of that name. This
also explains F9's aside that neither package appears in `Package.resolved`.

The good news is that the pins Stage 1 and Stage 2 were written against are **confirmed correct**:
tag `ios-distrib-0.3.0` is exactly the tree whose submodules are `mlx@38ad2570` and `mlx-c@0726ca9`.

The consequence is for **Stage 3**, not for the patches. Repointing the project at the forks means
writing that reference by hand, and it cannot be copied as-is: a `kind = branch` requirement naming
a tag is what is there now. Use `kind = revision` with the commit, or a real branch on the fork.

Not verified: whether Xcode currently resolves this, fails, or silently falls back — that needs
macOS. It is recorded because Stage 3 has to write this reference, not because the app is known
broken today.

---

## F14 — The loaded model holds the ring, which constrains Stage 3's teardown order

Restoring mlx-swift's commented-out `deinit` (Stage 2) meant auditing whether anything in the app
relies on a C `Group` outliving its Swift wrapper — the leak has been the behaviour for the life of
the fork, so such a call site would become a use-after-free.

**No such call site exists.** Every holder retains the Swift wrapper class, not the raw
`mlx_distributed_group`:

| Holder | What it holds |
|---|---|
| `Ring/Manager.swift` — `MLXManager.group` | `DistributedGroup?` |
| `Ring/AutoParallel.swift` — `AllToShardedLinear`, `ShardedToAllLinear` | `public let group: DistributedGroup` |
| `Ring/TensorParallel.swift` — sharded MoE layers | `public let group: DistributedGroup` |

ARC therefore guarantees the wrapper outlives every user, and freeing in `deinit` is safe.

**But the same audit found the real constraint on Stage 3.** `MLXManager.loadModel` passes the group
into `tensorAutoParallel` / `pipelineAutoParallel`, which store it on the sharded layers, giving:

```text
ModelManager → ModelContext → model → sharded layers → DistributedGroup → C handle → shared_ptr<GroupImpl>
```

So `MLXManager.teardown()` **cannot** be `group = nil; DistributedGroup.finalize()`. Whenever a
sharded model is loaded — the normal state of the app — the layers still hold the group,
`finalize()` returns `false`, and by design changes nothing. **The loaded `ModelContext` must be
released before finalize.**

This is a sequencing requirement, not a defect: Stage 2's check-before-clear is what makes the
mistake visible rather than silent. Without the `bool`, this would have presented as a ring that
re-formed with stale membership and no error anywhere.

Not verified: this is a reading of the Swift sources, not a run. Whether releasing `ModelContext`
actually drops every layer reference — MLX modules can retain children in ways not obvious from the
declaration site — has to be checked on hardware.

---

## F15 — llama.cpp RPC as the portable execution engine: the only realistic candidate, and further from ready than it first looks

Read against `ggml-org/llama.cpp` at `9afff1b`. The question was whether its RPC backend could replace
MLX as the execution layer, since MLX is Apple-only and the specification targets five OSes.

### What it supplies

| Capability | Evidence |
|---|---|
| Multi-machine distribution | `llama-cli --rpc host:port,host:port` — "one or several instances", `tools/rpc/README.md` |
| Heterogeneous backends in one cluster — *unnegotiated* | README topology shows CUDA hosts and a Metal host together. But `ggml_backend_rpc_device_supports_op` (`ggml-rpc.cpp:1904-1909`) is `//TODO: call the remote backend and cache the results` and **returns `true` for every op** — see gap 6 |
| Portable *by construction* to all five | `transport.cpp:4-13` splits `winsock2` / `sys/socket`; llama.cpp's general CI covers iOS (`CMAKE_SYSTEM_NAME=iOS`), Android NDK arm64, macOS arm64+Intel, Windows, Linux. **Not the same as an RPC build** — see below |
| Memory-proportional splitting | "distributes model weights and the KV cache ... in proportion to each device's available memory" |
| Protocol version negotiation | `RPC_PROTO_MAJOR/MINOR/PATCH`, HELLO handshake. `ggml-rpc.cpp:347` rejects a *differing major* or a server minor *newer than* the client; patch is never compared and an older server minor is accepted. Asymmetric, but MLX has no equivalent at all |
| Non-owning connection cache | `ggml-rpc.cpp:357-367` — function-local static map of **`weak_ptr`**, mutex-guarded |

That last row needs care, because the cache design and the runtime behaviour do not agree.

The *socket* cache is the same shape as MLX's group cache but holds `weak_ptr` rather than
`shared_ptr`, so an entry expires once the last owner drops it. Structurally that is what
`Patches/mlx/0002` had to add to MLX.

**But MLX's defect does occur here — one level up.** `ggml_backend_rpc_add_server`
(`ggml-rpc.cpp:2013-2053`) keeps its endpoint registrations in a function-local static
`std::unordered_map<std::string, ggml_backend_reg_t> reg_map`, returns the existing entry on a
repeat call (`:2018-2020`), and **offers no removal path**. That is precisely the shape of
`distributed::init` that this project spent Stage 2 fixing: an owning, process-lifetime,
function-local static cache that nothing can clear.

The consequence is specific to epoch re-formation, which is the whole reason this assessment exists.
If a peer leaves and rejoins — restarted, or exposing a different set of devices — the socket may
reconnect, but `add_server` hands back the **stale registration and its enumerated devices**. A
llama.cpp path therefore needs its own `finalize()`-equivalent, for the same reason and with the
same shape as `Patches/mlx/0002`.

**And even the socket cache does not buy a reconnect in practice.** `ggml_backend_rpc_buffer_context` holds a
`std::shared_ptr<socket_t>` (`ggml-rpc.cpp:232-236`), and every buffer operation calls through
`ctx->sock` and then `RPC_STATUS_ASSERT` — e.g. `ggml_backend_rpc_buffer_set_tensor` at
`ggml-rpc.cpp:486-496`. So while a model is loaded the buffers pin the socket, and an I/O failure
**aborts the process before any replacement could be created**. A new socket appears only if every
strong owner releases the failed one *and* a later `get_socket()` runs. This is not transparent
reconnect and it is not health-aware; it is a cache that would permit reconnect if something else
were handling the failure.

### The gaps — which are precisely this project's subject matter

1. **A departing peer aborts the whole process.** `RPC_STATUS_ASSERT` is
   `if (!(x)) GGML_ABORT(...)` (`ggml-rpc.cpp:30`), used at **19 sites**. `ggml_abort` runs the
   optional callback and then calls `abort()` **unconditionally** (`ggml/src/ggml.c:252-272`) — so it
   cannot be intercepted and turned into a recoverable error.
2. **A silently-dead peer hangs — on both directions.** `recv_data` (`transport.cpp:482-502`) and
   `send_data` (`transport.cpp:462-480`) are both blocking loops, and **neither `SO_RCVTIMEO` nor
   `SO_SNDTIMEO` appears anywhere in `ggml/src/ggml-rpc/`**; the only options set are `TCP_NODELAY`
   and `SO_REUSEADDR` (`transport.cpp:578`, `:584`). A suspended iPhone or a pulled cable produces
   no FIN, so a receive blocks forever — and so does a **send**, once the kernel socket buffer
   fills. The send path matters in its own right because model load and tensor upload push large
   volumes, so it is the likelier place to wedge during a join.

   This project already knows the send and receive routes fail differently: the Stage 1 harness
   tests them separately for exactly that reason (`Patches/mlx/README.md`, 0001 verification). Any
   llama.cpp-side fix needs bounded waits on **both**.
3. **No membership management of any kind.** No heartbeats, no leases, no failure detection, no
   re-planning. `ggml_backend_rpc_add_server()` exists; there is **no** `remove_server`.
4. **No authentication.** No auth/token/TLS anywhere in the RPC sources, and upstream says so:
   *"the functionality is fragile and insecure. Never run the RPC server on an open network or in a
   sensitive environment!"* Upstream self-describes RPC as "proof-of-concept development stage".
5. **A hard 16-device ceiling, from two places — and not the one the header advertises.**
   `GGML_RPC_MAX_SERVERS 16` in the public header is **never referenced** anywhere in the tree and
   enforces nothing. The real limits are elsewhere and they bite:
   - `llama_max_devices()` returns 16 (`src/llama.cpp:85-87`), bounding `--tensor-split` parsing
     (`common/arg.cpp:2737`, `:2803`) and sizing the fitting config (`common/common.h:473`);
   - the scheduler asserts `GGML_ASSERT(n_backends <= GGML_SCHED_MAX_BACKENDS)`
     (`ggml-backend.cpp:1788`, macro at `:753` = 16). `GGML_ASSERT` aborts, so this is a **hard
     ceiling, not a soft cap**.

   The ceiling counts **devices, not servers**, so a node exposing several accelerators consumes
   several slots. A ring of 16+ heterogeneous nodes is not a tuning exercise; it aborts.
6. **Heterogeneous placement is asserted, never negotiated.**
   `ggml_backend_rpc_device_supports_op` (`ggml-rpc.cpp:1904-1909`) is a stub —
   `//TODO: call the remote backend and cache the results` — that returns `true` unconditionally.
   The local scheduler therefore believes every remote device can run every op. In a genuinely
   heterogeneous ring (an iPhone's Metal beside a Windows CPU or a CUDA box) an op the remote
   backend cannot execute is still assigned to it, failing or aborting at run time rather than
   being planned around. This is the single biggest hole under the "heterogeneous" headline.

### Why this is still the right direction

Failure modes 1 and 2 are the *same two* this project already characterised and fixed in MLX, and the
split is instructive:

| | MLX before | MLX after Stages 1–2 | llama.cpp RPC today |
|---|---|---|---|
| Orderly peer close | hang (`r == 0` misread as stale `errno`) | catchable error | **process `abort()`** |
| Silent peer death | hang | catchable error | **hang** (blocking recv, no timeout) |
| Teardown / rebuild | impossible | `finalize()` | **the same defect**: `add_server`'s `reg_map` is an owning static with no removal path |
| Membership, leases, re-planning | none | `ShareComputeCore` | **none** |
| Authentication | none (F7) | none (F7) | none, and documented as unsafe |

llama.cpp got right the two things MLX got structurally wrong — `n == 0` is correctly treated as
peer-closed (`transport.cpp:497`), and the connection cache is non-owning — and then throws the
advantage away by converting that correct detection into a process abort. Detecting the failure
accurately and then calling `abort()` is not better than MLX's post-Stage-1 behaviour; it is worse,
because a caller can catch an exception and cannot catch an `abort()`.

**The complementarity is the point.** llama.cpp RPC supplies portable execution and a wire protocol,
which is exactly what `ShareComputeCore` cannot supply and MLX cannot make portable.
`ShareComputeCore` supplies epochs, leases, failure detection and stage planning, which is exactly
what llama.cpp RPC lacks. Neither is redundant with the other.

The MLX patches do **not** transfer — different codebase, different failure mechanics. The *approach*
does: record the failure, return it rather than aborting, give the caller a bounded wait.

### Net assessment, after two rounds of review

This finding was corrected twice under review, both times in the same direction: **every revision
made llama.cpp RPC look further from ready.** The first draft called the connection cache a solved
teardown story; the second found buffers pin the socket so the abort fires first; the third found
`add_server`'s `reg_map` reproduces the MLX static-cache defect outright. That trend is itself worth
recording — the parts that look finished from the README are the parts that have not been read yet.

What has *not* moved is the reason to care. Nothing else supplies portable execution plus a wire
protocol across all five target OSes, and the gaps are without exception the kind of work this
project has already done once. Adopting it means signing up for, at minimum:

1. bounded waits on **both** socket directions (gap 2);
2. an error-returning path in place of 19 `GGML_ABORT` sites (gap 1);
3. a `finalize()`-equivalent for `reg_map` (teardown, above);
4. real `supports_op` negotiation before heterogeneous placement can be trusted (gap 6);
5. membership, leases and failure detection — which is `ShareComputeCore`, already built;
6. authentication, which neither project has (F7).

Items 1–4 are upstream patches of roughly Stage 1/Stage 2 size and character. That is a real cost
and it should be priced in before committing, but it is a **known** cost against a working
cross-platform engine, which is not true of any alternative examined.

### Not verified

Nothing here was built or run. This is a source reading at one commit.

**The portability claim is the weakest link and should not be leaned on.** llama.cpp's *general* CI
builds for all five OSes, but that is not an RPC build. The only RPC-specific job is
`ubuntu-24-rpc`, it runs on Ubuntu arm64 alone, and it is marked `continue-on-error: true`
(`build-rpc.yml:37-38`) — so RPC is not gating upstream CI on any platform, and `GGML_RPC=ON` for
iOS, Android and Windows is unproven rather than merely untested-here.

Also unproven: whether an iOS app may run an `rpc-server` at all given no background execution (this
project's own F4 and §12.1 constraints); real throughput over Wi-Fi; and whether `--tensor-split`
carries the apportionment defects `StagePlanner` fixed (F5).

---

## F16 — First real Xcode build: F13 resolved, and two new facts

CI on macOS finally compiled this project (PR #7). Three results, all from the
`Build for iOS Simulator` job log at commit `31f914d`.

### F13 is answered: the branch-named-tag resolves cleanly

F13 recorded that `project.pbxproj` declares `kind = branch, branch = "ios-distrib-0.3.0"`
for a name that exists only as a **tag**, and flagged as unverified "whether Xcode currently
resolves this, fails, or silently falls back."

It resolves, without complaint, to exactly the commit the patches were written against:

```text
Checking out ios-distrib-0.3.0 (c53d302) of package 'mlx-swift'
  mlx-swift:    https://github.com/N1k1tung/mlx-swift    @ ios-distrib-0.3.0 (c53d302)
  mlx-swift-lm: https://github.com/N1k1tung/mlx-swift-lm @ ios-distrib-0.3.0 (e2b659f)
```

**So this is not a defect and Stage 3 does not need to fix it.** Repointing at the forks
should keep the same form rather than "correcting" it to `kind = revision`. F13's
consequence is withdrawn; its factual half — that the name is a tag — stands, and `c53d302`
is confirmed as what actually gets built.

### New: two packages claim the identity `mlx-swift`

```text
Conflicting identity for mlx-swift: dependency 'github.com/ml-explore/mlx-swift' and
dependency 'github.com/n1k1tung/mlx-swift' both point to the same package identity
'mlx-swift'. This will be escalated to an error in future versions of SwiftPM.
```

Something in the graph — most likely `mlx-swift-lm` or `swift-transformers` — depends on
**upstream** `ml-explore/mlx-swift` while the app pins the `N1k1tung` fork. SwiftPM currently
picks one and warns. Upstream says plainly that this becomes an **error** in a future SwiftPM.

This is a real time bomb under the fork strategy, and it is *not* caused by anything in this
project: it exists in the vendored app as shipped. It matters for `Patches/` because when it
does become an error, the build stops until the graph is de-duplicated — and every patch here
assumes the `N1k1tung` fork is what gets built. Not yet investigated: which dependency pulls
in upstream, and whether a `.package(name:)` override or a fork of the intermediate package is
the cheaper fix.

### `ShareComputeCore`'s Xcode wiring works

`README.md` warned that the `XCLocalSwiftPackageReference` with `relativePath = "../.."` might
be rejected because the package root is an *ancestor* of the `.xcodeproj`, and gave a fallback
procedure, noting it "could not be verified here — no macOS."

The build log shows `Linking ShareComputeCore.o`, and `xcodebuild -list` reports a
`ShareComputeCore` scheme alongside `Infer Ring` and `Ring`. **The reference resolves and the
target builds.** The fallback is not needed.

### The build failure: `fmt/src/format.cc`, cause not yet known

Both Xcode jobs died in the same place, and the first diagnosis was **wrong**:

| Job | Config | Arch | Result |
|---|---|---|---|
| iOS Simulator | Release | **x86_64** | `format.o` failed |
| macOS | Debug | **arm64** | `format.o` failed |

Seeing only the iOS log, this looked architectural — a generic simulator destination builds
every slice including x86_64, and MLX is Apple-Silicon-only. The macOS job then failed on
**arm64**, on the same file, in a different build configuration. So it is neither
architecture- nor configuration-specific, and `ARCHS=arm64` is **not** the fix.

`ARCHS=arm64` is kept anyway on its own merits — this app requires Apple Silicon, so an x86_64
slice is work with no consumer — but it should not be mistaken for a repair.

The actual cause is still unknown, because `xcpretty` swallowed every diagnostic: the failure
reported *which* compile command failed and never *why*. Both jobs now tee the raw log and grep
it for `error:` with context on failure, which is what should produce the answer. Standing
hypothesis, untested: `macos-latest` tracks a current Xcode, and the pinned mlx-swift vendors an
`fmt` old enough to disagree with that toolchain — the Metal sources in the same build already
warn `constexpr if is a C++17 extension`, which hints at a standard-level mismatch somewhere in
this vendored tree.

The lesson that does hold: **a CI whose purpose is to surface compile errors must not pipe them
through a prettifier that drops them.** One filtered log produced one confident wrong diagnosis.

### Still not established

Whether the Apple-side Swift **type-checks**. The failure above is in a vendored C++
dependency, reached before any of this project's Swift was compiled. `RingHealthMonitor`,
the `@MainActor` boundaries, and the drain path remain uncompiled.

---

## F17 — The pinned mlx-swift does not compile with current Xcode

This is a **project-level blocker, not a CI artifact**. It will hit anyone building infer-ring
today, on a real Mac as much as on a runner.

### The error

```text
fmt/include/fmt/format-inl.h:1389:33: error: call to consteval function
'fmt::basic_format_string<char, int>::basic_format_string<FMT_COMPILE_STRING, 0>'
is not a constant expression
 1389 |       out = fmt::format_to(out, FMT_STRING("p{}"),
5 errors generated.
```

Both Xcode jobs die here, on `arm64` and `x86_64`, in Debug and Release alike — it is neither
architecture- nor configuration-specific (correcting the first diagnosis in F16).

### The two halves

| | |
|---|---|
| Vendored `fmt` | **10.2.1** (`FMT_VERSION 100201`, January 2024), in `mlx-swift/Source/Cmlx/fmt` |
| Runner toolchain | **Xcode 26.6**, SDK `iPhoneSimulator26.5`, from the compile command line |

Newer clang tightened how `consteval` propagates through immediate-escalating functions, and
fmt 10.2.1 predates the fix. `FMT_STRING(...)` builds a compile-string type whose `consteval`
constructor is no longer accepted as a constant expression.

### Why the chosen workaround is legitimate rather than a hack

`FMT_CONSTEVAL` is defined behind `#ifndef` (`fmt/core.h:224`), and fmt itself defines it **empty**
for toolchains where consteval misbehaves — its own comment says *"consteval is broken in MSVC
before VS2019 16.10 and Apple clang before 14."* A no-consteval build is therefore a **supported
fmt configuration**, not a workaround invented here. Xcode 26.6 is simply another toolchain in
that category for this fmt version. The cost is losing compile-time format-string validation
inside MLX's own logging.

Both Xcode jobs now pass `OTHER_CPLUSPLUSFLAGS="-DFMT_CONSTEVAL="`. `OTHER_CPLUSPLUSFLAGS` rather
than `GCC_PREPROCESSOR_DEFINITIONS` deliberately: mlx-swift's `Package.swift` declares
`.define("MLX_VERSION", …)` and `.define("MLX_ENABLE_NAX", "1")` for `Cmlx`, which land in
`GCC_PREPROCESSOR_DEFINITIONS`, so overriding *that* from the command line would clobber them.

### The durable fix belongs in the fork

A CI build setting fixes CI. It does nothing for a developer opening the project in Xcode, who
hits the identical error. The real repair is in `joeydd032995-pixel/mlx-swift`, and it is exactly
the idiom `Patches/` already uses — a `Patches/mlx-swift/0002-…` alongside the existing `0001`.
Two candidates, neither yet attempted:

- **Define `FMT_CONSTEVAL` empty in `Package.swift`'s `cxxSettings`** — one line, matches what fmt
  already does for older Apple clang, and keeps fmt 10.2.1.
- **Bump vendored fmt to 11.x** — fixes it properly, but is a larger vendored-source change and
  MLX may use fmt 10 APIs.

### Consequences beyond the build

- **Any Stage 3 work needs a toolchain decision.** "Build it on a Mac" is not sufficient
  instruction while this stands; the Mac needs either an older Xcode or the fork patched.
- This is the **second** upstream-toolchain problem in the same vendored tree, after the
  conflicting `mlx-swift` package identity in F16. Both are latent in the app as shipped, and both
  are arguments for the fork strategy rather than against it.

### Not verified

That `-DFMT_CONSTEVAL=` actually clears the build — it is applied but not yet observed passing.
Whether anything downstream depends on fmt's compile-time checking is also unchecked; nothing in
this project calls fmt directly.

---

## F18 — First type-check of the Apple adapter: three real defects

The `FMT_CONSTEVAL` workaround (F17) cleared `fmt`, the build went the whole way through MLX, and
**for the first time this project's own Swift reached a compiler**:

```text
CompileSwift normal arm64 (in target 'Infer Ring' from project 'Infer Ring')
```

It found three defects, all in code written by this project, none of which `swiftc -parse` could
ever have caught. The session-long caveat — *"passes `swiftc -parse`, which is syntax only"* — was
not a formality; it was hiding exactly this.

| File | Error | Cause |
|---|---|---|
| `Screens/RingManagement/RingManagementView.swift:17` | `'let' binding pattern cannot appear in an expression` | missing `import ShareComputeCore` |
| `Services/ModelManager.swift:271` | same | missing `import ShareComputeCore` |
| `Services/RingHealthMonitor.swift:168` | `ambiguous use of 'init(name:priority:operation:)'` | bare `Task { }` |

### The misleading diagnostic

Both `let` errors point at column 31 — the `let` *inside* `if case .lost(let reason) = …` — and the
pattern syntax is correct. The real cause is that `RingHealth` lives in `ShareComputeCore`, which
neither file imports. Both reach its cases through leading-dot syntax (`.lost(…)`) without ever
naming the type, so a search for the type name finds nothing: **the defect is invisible to grep for
`RingHealth`.** Only two files of the seven touching ring health were missing the import, and both
happened to be the two that never spell the type out.

### A second defect at the same site, not reported

`ModelManager.swift:271` had `if case .lost(let reason) = health` where
`health` is `RingHealth?` — `MainActor.run { self?.ringHealthMonitor?.refreshHealth() }` yields an
optional through the chaining. A bare pattern does not match an optional; it needs `.lost(let
reason)?`. The compiler never said so because the missing import failed first. Fixed pre-emptively
rather than waiting for a second round.

### The `Task` ambiguity is real, not cascading

`RingHealthMonitor.swift` *does* import `ShareComputeCore`, so this one stands alone. Swift 6.2 added
`Task.init(name:priority:operation:)` beside `init(priority:operation:)`; every leading parameter of
both has a default, so a bare `Task { }` with only a trailing closure does not select one. Fixed with
explicit generic arguments — `Task<Void, Never> { … }` — since `announceLocalDrain()` is `async` and
non-throwing.

This is the concurrency-boundary code `findings.md` and every agent definition flagged as the
least-verified thing in the repository. The first compiler contact found a defect in it.

### Round two: two fixed, one replaced by a fix-induced error

The next build confirmed both missing-import errors gone and the optional-pattern fix holding.
One error remained, and it was **caused by the previous fix**:

```text
RingHealthMonitor.swift:167:23: error: conflicting arguments to generic parameter 'T'
('Void' vs. 'Task<Void, Never>')
```

`MainActor.assumeIsolated` is generic over its closure's result. Writing `Task<Void, Never> { … }`
as the closure's single expression makes it an implicit *return*, so `T` inferred as
`Task<Void, Never>` where the notification handler wants `Void`. The original bare `Task { }` had
the same shape; the ambiguity error simply fired first and masked it.

Fixed with `_ = Task<Void, Never> { … }`, which makes the body a statement. The discard is also
correct on its own terms: the drain is deliberately fire-and-forget, because awaiting a peer during
`willResignActive` risks suspension having told nobody.

Worth recording as a pattern rather than a one-off: **one compile round can only reveal the errors
that come first.** Three rounds so far have each uncovered a defect the previous round hid — the
architecture error masked the fmt error, fmt masked the imports, and the import fix let a
fix-induced generic-inference error surface. Budget several rounds, not one.

### Not verified

That this is the last of them. The compiler still stops early, and `RingCoordinator`, `DataServer`
and `InferringApp` all touch ring health without having been reached.

---

## F19 — The gated roles are not read-only, and inline dispatch does not restrict tools either

PR #8 justified answering the nine gated commands (`/linux-*`, `/windows-*`, `/android-*`) inline
rather than forking, with this rationale, repeated in **13 places**:

> The nine gated roles are read-only by construction, and that toolset *is* the gate.

Both halves are false.

**They are not read-only.** Every gated definition lists `Bash`:

```text
.claude/agents/linux-backend.md:4     tools: Read, Grep, Glob, Bash, TaskCreate, TaskUpdate
.claude/agents/linux-designer.md:4    tools: Read, Grep, Glob, Bash
.claude/agents/windows-designer.md:4  tools: Read, Grep, Glob, Bash
…all nine, same shape
```

`Bash` writes files. "No `Write`, no `Edit`" narrows the write surface; it does not close it.

**And the toolset never applies anyway.** A gated command runs **inline** — the body executes in the
caller's context, with the caller's tools. The gated agent is never spawned, so its `tools:` list is
not consulted on this path at all. The rationale appealed to a restriction that the chosen mechanism
does not invoke, to justify choosing that mechanism.

The design survives; the reason changes. Inline is not the safe option, it is the **visible** one: it
fails where an operator can see it, whereas forking on a *wrong* name lands on `general-purpose`
(which has `Write`) with no error anywhere.

The two dispatch paths have genuinely different properties, and conflating them is what produced the
original error:

| Path | Is the definition's `tools:` consulted? | What restrains it |
|---|---|---|
| `/linux-backend` — **inline** | **no.** The agent is never spawned; the body runs with the caller's tools | the instruction alone |
| `Agent(subagent_type: "linux-backend")` — **forked** | **yes** — no `Write`, no `Edit` | a real narrowing, but `Bash` still writes, so it is partial |

So the absent `Write`/`Edit` is defence in depth **on the forked path only**. On the inline path it
contributes nothing at all — there is no second layer there, and calling it one would repeat the
same mistake in weaker language. The gate that covers both paths is instructional: the definitions
state the block and refuse the work.

Surfaced by CodeRabbit on PR #8, though filed as "use `allowed-tools` to enforce it", which would
have made things worse: `allowed-tools` pre-approves tools for an invocation, it does not deny
others, so a read-only-looking list would have read as enforcement while enforcing nothing.

**Verified:** `grep -m1 '^tools:' .claude/agents/{linux,windows,android}-*.md` — nine files, all
carrying `Bash`. The `agentType === "general-purpose") ?? m[0]` fallback was read out of the shipped
CLI bundle at `/opt/claude-code/bin/claude`.

**Not verified:** no slash command has ever been typed in this repository. That a fork spawns the
named agent, that a gated command spawns nothing, that `background: false` blocks rather than
detaching, and that inline bodies really do inherit the caller's toolset are all read from the bundle
and from documentation, never observed at dispatch. Confirming them needs an interactive session.

**Consequence:** the claim is withdrawn from all 13 sites. Gated roles keep `Bash` — a blocked role
still needs to explore the repository to answer the platform questions it exists for.

Scope the conclusion to what the evidence supports. **The gate is not a permission boundary**: it is
instructional on the forked path and instructional-only on the inline one. That is narrower than
"nothing in the roster restricts anything" — a forked role's `tools:` list *is* consulted and does
narrow it, which is why `senior-architect` alone holds `Skill` and why the read-only roles cannot
`Edit`. What that narrowing does not do is stop a determined `Bash` call, so it should never be
described as preventing writes.

`scripts/validate-agents.py` pins the mechanical half it *can* check: that `agent:` resolves to a
real definition, and that gated skills never fork.

---

## F20 — Stage 3's adapter could not compile against the dependency the app actually resolves

Stage 3 (PR #9) wrote `MLXManager.teardown()` around `DistributedGroup.finalize()`. Both Xcode jobs
failed on the same line:

```text
Apps/InferRing/Ring/Manager.swift:58:32: error: type 'DistributedGroup' has no member 'finalize'
```

`finalize()` is added by `Patches/mlx-swift/0001-free-group-and-expose-finalize.patch`. The app does
not build against a patched MLX:

```text
Apps/InferRing/Infer Ring.xcodeproj/project.pbxproj:680  repositoryURL = ".../N1k1tung/mlx-swift"
Apps/InferRing/Infer Ring.xcodeproj/project.pbxproj:682  branch = "ios-distrib-0.3.0"
```

and `Patches/README.md:21-22` says the three forks "are where these patches are **meant** to land" —
they had not landed. So the symbol existed in a patch file and nowhere a compiler could reach.

**The patches being kept as files rather than applied is deliberate** (`Patches/README.md`: a patch
that fails to apply tells you upstream moved, whereas a fork silently diverges). That decision is
still right. What it also means, and what went unnoticed, is that **no code in this repository may
call a patched API until the forks are patched and the project repointed** — a constraint that had
never bitten, because until Stage 3 nothing had tried.

### Why nothing local caught it

`swiftc -parse` resolves no imports, so it cannot know whether a member exists — the same gap F18
recorded, reached from the other side. F18 was three type errors hidden behind a missing import;
this is a type error hidden behind an unbuilt dependency. Both are invisible to every check that
runs in this container, and both surfaced on the first real compile.

Worth noting the pattern rather than just the instance: this project has now been wrong twice in the
same way, and both times the wrongness lived in the gap between "syntax-checks here" and "compiles
there". The macOS CI job is the only thing that closes it.

**Verified:** the CI failure above, at commit `4dbff7d`, on both `Build for iOS Simulator` and
`Build and analyse the Infer Ring scheme`. The `project.pbxproj` lines were read directly. One call
site, confirmed by `grep -rn finalize Apps/InferRing/` — every other occurrence is prose.

**Not verified:** whether the three forks currently exist in a state the patches apply to. They have
not been attached to a session or inspected; `Patches/README.md`'s claim that they exist is the only
evidence, and it is the same sentence that says the patches have not landed.

**Consequence:** the call is gated behind `#if MLX_HAS_FINALIZE`, with `MLXManager.canReform` so
callers ask before attempting and `RingWatchdog.reformationUnavailable` so an absent capability does
not consume the retry budget. Against stock MLX the app degrades to exactly Milestone 1, which is
what stock MLX can actually do. Landing the patches on the forks and repointing `project.pbxproj`
moves from "Phase 2, later" to **Phase 2's first item**, because every remaining MLX claim depends
on it.

---

## F21 — iOS can host a llama.cpp RPC server in principle, and F15 understated upstream's RPC coverage

The Phase 5 gate, answered ahead of Phases 4–5 so a failure would re-plan them rather than surface
last. Read against `ggml-org/llama.cpp` at `d86c7d6`; F15 read `9afff1b`, and upstream has moved.

### The enabling fact

`ggml_backend_rpc_start_server` is a **public library API**, not merely the `rpc-server` binary:

```text
ggml/include/ggml-rpc.h:27  GGML_BACKEND_API void ggml_backend_rpc_start_server(
                                const char * endpoint, const char * cache_dir,
                                size_t n_threads, size_t n_devices, ggml_backend_dev_t * devices);
```

This is what makes iOS hosting conceivable at all. iOS forbids shipping a *separate executable*, so
a standalone `rpc-server` process is out — but linking the server into the app and calling it on a
background thread is ordinary. The constraint was never "iOS cannot serve", it was "iOS cannot spawn
a second binary", and this API sidesteps that.

Nothing in the RPC sources is iOS-hostile in the usual ways: `grep -rnE '\bfork\(|posix_spawn|daemon\(|execv'`
over `ggml/src/ggml-rpc/` returns **nothing**. The server does not fork per connection, which would
have been fatal — iOS kills forked children.

### F15 was wrong about upstream CI, in llama.cpp's favour

F15 said: *"The only RPC-specific job is `ubuntu-24-rpc` … so RPC is not gating upstream CI on any
platform."* At `d86c7d6` that is **false**. `-DGGML_RPC=ON` appears in:

| Workflow | Platform | Gating? |
|---|---|---|
| `build-apple.yml:65` | macOS arm64 | yes |
| `build-apple.yml:102` | macOS x64 | yes |
| `build-android.yml:148` | Android arm64-v8a | yes |
| `build-cpu.yml`, `build-cuda-windows.yml` | Windows (llvm, CUDA) | yes |
| `build-ibm.yml:80` | s390x etc. | yes |
| `build-rpc.yml` — `ubuntu-24-rpc` | Ubuntu arm64 | **no** — still `continue-on-error: true` |

So F15's *specific* claim about `build-rpc.yml` survives, and its *general* conclusion does not:
RPC is built and gating on four of this project's five target platforms. The portability caveat F15
called "the weakest link and should not be leaned on" is considerably stronger than recorded.

### Except on the one platform Phase 5 needs

The iOS job (`build-apple.yml:112`, `macos-latest-ios-xcode`) sets `-DCMAKE_SYSTEM_NAME=iOS` but
**does not pass `-DGGML_RPC=ON`** — it builds with tools, server, tests and examples all off. So iOS
is the single target platform where an RPC build is genuinely unproven upstream, and it is the one
this project chose for its first ring.

Nothing suggests it *cannot* build. `GGML_RPC` is a ggml backend rather than a tool, so the iOS
job's `LLAMA_BUILD_TOOLS=OFF` does not exclude it, and `ggml/src/CMakeLists.txt` gates `GGML_RPC` on
no platform condition at all. It simply has not been switched on there.

**Verified:** the header signature, the absent `fork`/`exec`/`daemon`, and every workflow line
above, read at `d86c7d6`.

**Not verified:** that `GGML_RPC=ON` actually *compiles* for iOS — this container has no Xcode or
iOS SDK, so only a macOS runner can answer it. Also unproven: throughput over Wi-Fi, and behaviour
under Jetsam. And the app suspends when backgrounded (F4 — no `UIBackgroundModes`), so a hosted
server dies with it; that is a product constraint rather than a build one, and Milestone 1's
drain-on-background already models exactly that departure.

**Consequence: Phase 5 is not resting on a false premise, but its iOS half is unproven at build
time.** The gate does not fail, so Phases 4–5 stand as planned. What it adds is one cheap CI job —
build ggml for iOS with `GGML_RPC=ON` on a macOS runner — which should land before any iOS node work
begins, on the same logic that made both MLX spikes worth running first.

### F15's technical claims re-verified at `d86c7d6`

Since F15's *CI* claim went stale, its load-bearing ones were re-read at the same commit rather than
trusted. **All four still hold**, so Phase 4's scope is confirmed rather than reduced:

| F15 claim | At `d86c7d6` |
|---|---|
| 19 `RPC_STATUS_ASSERT` sites, each a `GGML_ABORT` | still 19 |
| `ggml_abort` cannot be intercepted | holds — a `g_abort_callback` runs first, then `abort()` unconditionally |
| no `SO_RCVTIMEO` / `SO_SNDTIMEO` in `ggml/src/ggml-rpc/` | still absent |
| `add_server`'s `reg_map` is an owning static, no removal path | `ggml-rpc.cpp:2014`, and no `remove_server` in the header |
| 16-device ceiling | `GGML_SCHED_MAX_BACKENDS` 16 (`ggml-backend.cpp:753`), `llama_max_devices()` 16 (`src/llama.cpp:85`) |

One near-miss worth recording, because it is the third instance of the same failure mode. The first
pass checked `ggml_abort` with `grep -A6` and concluded the unconditional `abort()` was **gone** — it
is simply further down than six lines, past the callback block added since F15. Reading the whole
function showed F15 was right all along, and had already described the callback-then-abort ordering
exactly.

A too-narrow window produced a confident wrong answer, which is what one filtered `xcodebuild` log
did earlier in this project and what `swiftc -parse` did twice (F18, F20). The correction is the
same each time: widen to the whole unit before believing a negative result, especially a convenient
one — "upstream already fixed it" would have quietly removed Phase 4.2 from the plan.

---

## F22 — mlx-swift vendors its own copies of the mlx-c headers, so patching the submodule declares nothing

Found by the first CI run that resolved the patched fork (PR #11). Both Xcode jobs failed with two
errors and no others:

```text
SourcePackages/checkouts/mlx-swift/Source/MLX/DistributedGroup.swift:22:9:
    error: cannot find 'mlx_distributed_group_free' in scope
SourcePackages/checkouts/mlx-swift/Source/MLX/DistributedGroup.swift:69:9:
    error: cannot find 'mlx_distributed_finalize' in scope
```

Both are the symbols `Patches/mlx-c/0001` exports, called from `Patches/mlx-swift/0001`.

### Why the submodule patch was not enough

mlx-swift does not compile against the mlx-c submodule's headers. It keeps **its own copies**:

```text
Source/Cmlx/include/mlx/c/distributed_group.h          991 bytes, a regular file, not a symlink
Source/Cmlx/include-framework/mlx-c-distributed_group.h  996 bytes, same but flat-named
Source/Cmlx/mlx-c/mlx/c/distributed_group.h            the submodule -- patched, and unread
```

The `Cmlx` module map exposes exactly one header:

```text
Source/Cmlx/include/module.modulemap:  module Cmlx { header "mlx.h" }
Source/Cmlx/include/mlx.h           -> "mlx/c/linalg.h" -> "mlx/c/distributed_group.h"   (the copy)
```

So Swift's entire view of the C API comes from `include/`. `mlx-c/mlx/c/distributed_group.cpp` *is*
compiled from the submodule, so the **definitions** were present and would have linked — only the
**declarations** were missing. The two copies are otherwise byte-identical to the submodule header,
differing only in `include-framework`'s `#include <Cmlx/mlx-c-stream.h>`.

`include-framework` is excluded from the SwiftPM target on Linux only (`Package.swift:7-11`), so on
Apple platforms it is part of the target. Both copies are patched, to avoid leaving a divergent one
as the next trap.

### Why every earlier check passed

This is the sharp part, and it generalises beyond this bug.

- `g++ -fsyntax-only` on `mlx-c/mlx/c/distributed_group.cpp` compiles the **submodule** header
  directly. It proves the definitions exist. It says nothing about what mlx-swift exposes.
- The negative control in `Patches/README.md` step 2 tests mlx-c against an unpatched *mlx* header.
  Correct, and orthogonal.
- `swiftc -parse` resolves no imports (F18).
- Verifying the fork resolves — full clone, `fsck`, submodule checkout, patched symbols present —
  confirmed the submodule header had them. It checked the wrong file.

Every layer tested a real thing, and the union still had a hole exactly where two file trees are
supposed to mirror each other and one is silently authoritative. **A vendored copy of a dependency's
header is a fork of that dependency**, whatever the directory is called.

### The check that closes it

`Patches/README.md` verification step 6: a C translation unit that reaches both symbols through
`mlx.h`, exactly as Swift does, compiled with `-Werror=implicit-function-declaration`. It passes
with `0002` and fails without. The `-Werror=` is load-bearing — plain C accepts both as implicit
declarations and *passes*, reproducing the same false green in the harness that the harness exists
to prevent.

### What this does not undermine

The macOS job got much further than any before it. `Cmlx` builds before `MLX`, and the log shows
Swift `MLX` compilation well underway, so the patched MLX C++ — `ring.cpp`, `distributed.cpp` and
`distributed_group.cpp`, all four patches' C and C++ — **compiled for arm64-apple under a real Apple
toolchain**, for the first time in this project's life. SwiftPM also resolved the patched fork past
the `mlx-swift` identity conflict F16 recorded, which had been the other candidate failure. The
remaining defect is two missing declarations, not the patch set.

Still unrun: nothing here has executed. Linking, runtime behaviour and a real ring remain untested.

---

## F23 — A single machine cannot exercise the memoisation that Stage 2 exists to defeat

Established while scoping Phase 2.2's Swift lifecycle test, by reading the patched sources at fork
`6c15a2e`. It changes what that test can honestly assert, so it is worth recording before the test
is written rather than after it passes for the wrong reason.

### `ring::init` needs two environment variables, or it declines

```text
mlx/distributed/ring/ring.cpp:  const char* hostfile = std::getenv("MLX_HOSTFILE");
                                const char* rank_str = std::getenv("MLX_RANK");
                                if (!hostfile || !rank_str) { ... return nullptr; }
```

`strict=false` returns `nullptr` rather than throwing. A CI runner has neither variable set, so ring
declines, and mpi and jaccl decline too.

### The no-backend path does not cache under `"any"` — and that is the whole problem

`distributed::init` ends:

```cpp
if (group == nullptr) {
  group = std::make_shared<detail::EmptyGroup>();
} else {
  cache.insert({"any", group});      // only on the real-backend path
}
cache.insert({std::move(bk_), group});
```

With `bk == "any"` and every backend declining, `bk_` has been reassigned down the chain and ends as
`"jaccl"`. So the `EmptyGroup` is cached under `"jaccl"` only. A second `init(false, "any")` misses
the cache — `find("any")` was never populated — walks the chain again and builds a **fresh
`EmptyGroup`**.

**Consequence: on a bare runner, "a re-`init()` returns a genuinely new group" is true whether or not
`finalize()` was ever called.** That assertion is the one which pins the defect this whole milestone
exists to fix, and on a single machine it would pass vacuously. Writing it there would produce a
green check that proves nothing — the precise failure mode this project has already been caught by
three times (F18, F20, F22).

### A one-rank ring is not a workaround

Setting `MLX_HOSTFILE` to a single-entry file and `MLX_RANK=0` does not give a real backend:

```text
mlx/distributed/ring/ring.cpp:441   int connect_to = (rank_ + 1) % size_;   // (0+1) % 1 == 0
```

Rank 0's peer is itself, and `rank_ < connect_to` is false, so it takes the else branch and calls
`make_connections` **before** `accept_connections` creates the listener. It connects to an address
nothing is listening on. It fails rather than hangs — `TCPSocket::connect` is bounded at
`CONN_ATTEMPTS = 5` with `CONN_WAIT = 1000` ms — so the cost is a ~5 s stall and a throw, not a
wedged runner. But it is not a ring.

A real ring on one machine needs **two processes** on `127.0.0.1` at different ports, with
`MLX_RANK` 0 and 1. That is constructible, and it is what a genuine single-host test of the
memoisation would require.

### What a single-process test can therefore honestly assert

- Both C symbols **link** — although the macOS build already proves this, so a test adds little.
- ARC calls `mlx_distributed_group_free` when the last `DistributedGroup` reference drops.
- `finalize()` returns `false` while a handle is held and `true` once every one is released. This
  works against the cached `EmptyGroup` and is a real test of the use-count check that review missed
  and the C++ harness caught.

What it **cannot** assert without a second process is the memoisation defeat itself. That belongs on
the hardware list with the rest, not in a single-runner test dressed up as covering it.

### Not verified

This is a reading of the sources, not a run. Nothing here has been executed on Apple hardware, and
the claim that two local processes *would* form a ring is inference from the connect/accept ordering
— plausible, and untested.

---

## F24 — F17's fmt workaround is confirmed, and now needed in a third place

Two things F17 left open are now settled, and a third has emerged. Evidence is the
`DistributedGroup lifecycle on macOS` job at `88494c1`, plus the two Xcode jobs' history since
`143665d`.

### F17's untested workaround is verified

F17 recorded, under *Not verified*: "That `-DFMT_CONSTEVAL=` actually clears the build — it is
applied but not yet observed passing." It has now passed on both Xcode jobs across many runs,
including the green end-to-end build of the patched MLX. **The workaround works.**

### The diagnosis reproduces exactly, under a different build system

The new SwiftPM job carried no such flag, and failed with F17's error verbatim:

```text
fmt/include/fmt/format-inl.h:1389:33: error: call to consteval function
'fmt::basic_format_string<char, int>::basic_format_string<FMT_COMPILE_STRING, 0>'
is not a constant expression
 1389 |       out = fmt::format_to(out, FMT_STRING("p{}"),
5 errors generated.
```

Same file, same line, same five errors. So it is not an Xcode-specific quirk: it is the vendored
fmt against a current clang, whatever drives the compiler.

**SwiftPM spells the flag differently.** `swift test -Xcxx -DFMT_CONSTEVAL=`, against the Xcode
jobs' `OTHER_CPLUSPLUSFLAGS="-DFMT_CONSTEVAL="`. Anyone adding a fourth consumer needs to know that
the setting does not carry across build systems by name.

### Incidentally: the patched files compile before fmt fails

The failing log reaches `[207/218] Compiling distributed_group.cpp` and
`[208/218] Compiling distributed.cpp` before dying in `format.cc`. The Stage 1 and Stage 2 sources
are not implicated — useful to know, because "the MLX build failed" invites the assumption that the
patches did it.

### The new fact: three consumers now carry the same flag

`ios.yml`, `objective-c-xcode.yml` and now `mlx-lifecycle.yml`, each with its own spelling of the
same define — **and a developer opening the project in Xcode carries none of them and hits the
error**. That is exactly the situation F17 predicted when it said a CI build setting fixes CI and
nothing else.

F17's recommended durable fix therefore stands, and is now better justified than when written:
define `FMT_CONSTEVAL` empty in the fork's `Package.swift` `cxxSettings` for `Cmlx`, as
`Patches/mlx-swift/0003`, then delete the flag from all three jobs. One line, in the one place every
consumer already resolves.

It is **not** done here. Doing it means another push to the fork and a full CI cycle, and folding
it into the PR that introduces the lifecycle test would mix two unrelated changes — and leave an
unlanded patch file sitting in `Patches/`, which is the state that produced F20.

### Not verified

That `0003` would work. Nothing has tried defining `FMT_CONSTEVAL` through `cxxSettings` rather than
on the command line, and `Package.swift` already sets `MLX_VERSION` and `MLX_ENABLE_NAX` for `Cmlx`
— F17 notes that clobbering those was the reason the Xcode jobs use `OTHER_CPLUSPLUSFLAGS` rather
than `GCC_PREPROCESSOR_DEFINITIONS`. A `cxxSettings` `.define` appends rather than replaces, so this
should be safe, but "should be" is not a build.

---

## F25 — llama.cpp RPC works, and dies uncatchably: the first execution-layer result this project has *run*

T1, run in this container against llama.cpp `9d57ce4`. Every execution-layer claim before this one
was a reading of source or a harness *mirroring* code that could not be compiled here, because MLX is
Apple-only. llama.cpp builds and runs on x86_64 Linux, so this drives the real binaries.
Harness: `Spikes/llamacpp-rpc/run.sh`.

### The topology is real

Two `ggml-rpc-server` processes, one `llama-cli` client, Qwen2.5-0.5B-Instruct Q4_K_M:

```text
- RPC0 : 127.0.0.1:50300 (16075 MiB free)
- RPC1 : 127.0.0.1:50301 (16075 MiB free)
     26 assigned to device RPC0
     24 assigned to device RPC1
```

Layers genuinely split across two processes, generation completes, exit 0. This is the first
positive capability result on the portable path, and it is what makes Phases 4–5 worth doing at all.

### Killing a peer aborts the client in ~350 ms

Reproducible 3/3, killed once real output was flowing:

| run | outcome | detect → death |
|---|---|---|
| 1 | ABORT (SIGABRT) | 365 ms |
| 2 | ABORT (SIGABRT) | 361 ms |
| 3 | ABORT (SIGABRT) | 349 ms |

```text
ggml-rpc.cpp:509: Remote RPC server crashed or returned malformed response
E send failed (bytes_sent=0, size_to_send=8)
```

`:509` and `:519` both appear, depending on whether `set_tensor` or `get_tensor` was in flight. Both
reach the same one-line macro:

```c
ggml-rpc.cpp:30:  #define RPC_STATUS_ASSERT(x) if (!(x)) GGML_ABORT("Remote RPC server crashed or returned malformed response")
```

**18 call sites across 16 functions** at this commit. F15 said 19; the count has drifted by one, so
use this number rather than restating F15's.

### This corrects F15's emphasis, and reorders Phase 4

F15 predicted a **hang**, reasoning from the absence of `SO_RCVTIMEO`/`SO_SNDTIMEO`. That absence is
confirmed — still **zero occurrences** in `ggml/src/ggml-rpc/` at HEAD — but it is not what fires
first on a hard peer kill. The *send* path notices immediately (`bytes_sent=0` on a dead socket) and
aborts long before any receive could block.

So the primary failure mode is **abort, not hang**, and that is worse for this project:

- A hang is survivable by a supervisor: something outside can notice and restart.
- `abort()` **cannot be caught**. No exception, no error return, no chance to re-form. The process is
  gone, taking every other node's session state with it.

Detection is not the problem — llama.cpp detects a dead peer promptly and correctly. What it does
next is unrecoverable by construction. **Phase 4.2 (error return in place of `GGML_ABORT`) therefore
comes before Phase 4.1 (bounded waits)**, reversing the order F15 set. Bounded waits still matter,
for the cases this test does not cover.

Note the symmetry with MLX: Stage 1 there turned a hang into a thrown error. Here the equivalent work
turns an abort into a returned error. Same destination, opposite starting point.

### Two false readings caught before they became results

Both are recorded because each produced a *confident wrong answer* first, and the second is the more
dangerous kind — it fails green.

- **`llama-cli` defaults to conversation mode.** Without `-st` and closed stdin it generates
  correctly, then waits at a `>` prompt. The bounded run times out and looks exactly like a hang.
  Case A was initially read as "RPC hangs" when it had worked perfectly.
- **A small model finishes before the kill lands.** stories15M reaches EOS in about a second, so the
  peer was killed after the run was already over and the harness reported "clean exit" — a pass that
  tested nothing. Fixed with `--ignore-eos`, a larger model, and waiting for real output before
  killing; the script now reports "window too short, not a result" rather than a verdict.

### Also confirmed at HEAD

- Upstream's only RPC CI job is still `continue-on-error: true` and runs `ctest -L main` — it never
  starts two processes, so nothing upstream exercises what this measured. F15's characterisation
  stands.
- The server target is **`ggml-rpc-server`** under `tools/rpc/`, not `rpc-server` under
  `examples/rpc/` as F15 and F21 have it. Renamed and moved since those were written.

### Not established

Both peers are on loopback, so there is no real network hop — no latency, no MTU, no firewall, and
crucially no *silent* connection loss. The abort is observed only for a hard `SIGKILL`; a graceful
departure and a network that drops without closing the socket are different paths, and they are
exactly where the missing socket timeouts would bite instead. Nothing here touches iOS, and nothing
re-forms after the abort because there is no surviving process to re-form from.

## F26 — Phase 4.2 cannot be done as planned: most abort sites have no error channel

Read at llama.cpp `9d57ce4`, `ggml/src/ggml-backend-impl.h` and `ggml/src/ggml-rpc/ggml-rpc.cpp`.
This corrects the *shape* of the plan's Phase 4.2, not just its arithmetic. F25 already corrected the
count from 19 to 18; the larger problem is that "replace the aborts with error returns" is not
available for most of them.

### 13 of the 18 sites have no status return; 12 genuinely need the flag

> **Corrected.** This section first said "10", which matches neither the table below nor the
> arithmetic — 5 + 7 + 6 = 18, so 13 lack a status return. Caught in review on PR #14. The
> correction *understated* the scope of Phase 4.2, so it mattered. One of the 13 (`alloc_buffer`)
> does have a usable channel — see the note after the tables — leaving 12 that need the sticky flag.

**Can return one today — 5 sites, genuinely easy:**

| Line | Function | Returns |
|---|---|---|
| 345 | `negotiate_hello` | `bool` |
| 468 | `ggml_backend_rpc_buffer_init_tensor` | `enum ggml_status` |
| 538 | `ggml_backend_rpc_buffer_cpy_tensor` | `bool` |
| 732, 739 | `ggml_backend_rpc_graph_compute` | `enum ggml_status` |

**Declared `void` by the ggml backend vtable — 7 sites:**

| Line | Function | vtable declaration |
|---|---|---|
| 394 | `..._buffer_free_buffer` | `void (*free_buffer)` — impl.h:43 |
| 483 | `..._buffer_memset_tensor` | `void (*memset_tensor)` — impl.h:49 |
| 496, 509 | `..._buffer_set_tensor` | `void (*set_tensor)` — impl.h:50 |
| 519 | `..._buffer_get_tensor` | `void (*get_tensor)` — impl.h:51 |
| 548 | `..._buffer_clear` | `void (*clear)` — impl.h:59 |
| 823 | `get_device_memory` | feeds `void (*get_memory)` — impl.h:168 |

**Return a type with no failure value — 6 sites:** `..._buffer_get_base` (`void *`, impl.h:45),
`..._buffer_type_alloc_buffer` (`ggml_backend_buffer_t`, where NULL is already a legitimate
non-error), `get_alignment` / `get_max_size` / `..._buffer_type_get_alloc_size` (`size_t`),
`ggml_backend_rpc_get_device_count` (`uint32_t`).

**The site F25 measured 3/3 — `ggml-rpc.cpp:509` — is one of the `void` ones.** So the plan's
version of 4.2 would not have addressed the failure that actually fires.

**One of the six sentinel sites is not as bad as the rest.** `..._buffer_type_alloc_buffer` returns
`ggml_backend_buffer_t`, and NULL is a genuine failure signal that ggml's allocator already checks —
`ggml_backend_buft_alloc_buffer` (`ggml-backend.cpp:38`) passes it straight through to callers that
test it. So that site can report failure today without any new machinery. The other five cannot:
`get_base` returns `void *` that callers do not check, `get_alignment` / `get_max_size` /
`get_alloc_size` return `size_t` with no reserved value, and `get_device_count` returns `uint32_t`
where 0 already means "no devices".

**Final arithmetic: 5 already return a status, 1 more can signal via NULL, and 12 need the sticky
flag.**

These signatures belong to `ggml_backend_buffer_i` and `ggml_backend_i`, implemented by CPU, CUDA,
Metal, Vulkan, SYCL and every other backend. Turning `void set_tensor` into `bool set_tensor` is a
change to all of ggml, not an RPC-local patch.

### The design that works is this project's own precedent

Load-bearing fact #3 already says it: an exception must never escape a dispatched MLX task, so
failures are *recorded* and rethrown later from a thread that can carry them. Same structure here:

1. A sticky per-connection failure flag — natural home is `socket_t`, which both
   `ggml_backend_rpc_buffer_context` and `ggml_backend_rpc_context` already reach.
2. The `void` and sentinel sites set it, log, and return. They never `abort()`.
3. `ggml_backend_rpc_graph_compute` converts it: it returns `enum ggml_status` and runs every token.
   The flag must be checked **at entry**, not only after its own sends, so a peer that died during
   `set_tensor` fails the graph *before* it computes on stale data.

Detection latency: at most one token boundary.

### The open risk, which mirrors load-bearing fact #4

`get_tensor` (line 519) is the dangerous one. On failure the caller's `data` buffer is left untouched
or partly written and the caller reads it anyway. If no `graph_compute` follows, the flag is never
converted and the failure is **silent** — corruption in place of a visible abort. That is exactly the
shape of fact #4, where `std::future::wait()` discarding an exception produced silent corruption
"instead of a hang — worse, because a hang is visible."

So the patch is not safe on its own. It needs either a public query
(`ggml_backend_rpc_connection_failed(...)`) that the host's token loop checks, or a deterministic
zero-fill on failure. **Undecided — do not write the patch until it is**, and pin it with a test
mirroring the *unpatched* silent-corruption path, per the rule that tests pin defects and not just
fixes.

### Consequence

4.2 stays ahead of 4.1 — F25's reordering holds, because abort is still worse than hang. But 4.2 is
now "record-and-convert behind a sticky flag", not "replace 18 aborts with error returns", and it
carries a prerequisite decision that did not exist in the plan.

### The propagation path is confirmed — the design's load-bearing assumption holds

This was written as an open risk and then checked, because the whole design rests on it. A failing
`graph_compute` does reach the host as an ordinary error return, with no abort anywhere on the path:

| Step | File and line | Behaviour |
|---|---|---|
| RPC backend returns non-`SUCCESS` | `ggml-rpc.cpp:720` | the conversion point this design proposes |
| Scheduler propagates | `ggml-backend.cpp:1732` and `:1754` | `if (ec != GGML_STATUS_SUCCESS) { return ec; }` — both the plain and `callback_eval` paths |
| llama.cpp logs and returns | `llama-context.cpp:2490–2496` | `LLAMA_LOG_ERROR(...)`, `return status` |
| `process_ubatch` gives up cleanly | `llama-context.cpp:1385–1390` | `ret = status; return nullptr;` |
| `llama_decode` maps it | `llama-context.cpp:1471` (and `:1844` for encode) | `case GGML_STATUS_FAILED: return -3;` |

So a peer that dies mid-generation would surface to the host application as `llama_decode() == -3` —
catchable, recoverable, and exactly what `GGML_ABORT` denies today. **Phase 4.2 is viable**, and the
conversion point is the right one.

### Not established

Nothing here was compiled or run — this is a reading of source. The sticky flag has not been
implemented, so while the *propagation* path is now verified by reading it end to end, the claim that
recording at the `void` sites and checking at `graph_compute` entry is *sufficient* remains reasoned
rather than measured. The `get_tensor` silent-corruption risk above is untouched by this: it escapes
precisely by never reaching `graph_compute` at all, so a verified propagation path does not close it.

## F27 — The RPC transport halves prompt processing before any network is involved

First throughput measurement on the portable path, run in this container.
Harness: `Spikes/llamacpp-rpc/throughput.sh`. Qwen2.5-0.5B-Instruct Q4_K_M, 128 generated tokens,
3 repeats, median reported, on a 4-core Xeon @ 2.10GHz with **no GPU**.

### Why this was measured now

`Apps/InferRing/README.md` reports Mac + iPhone at **−12% token generation and +11% prompt
processing** — cross-device pooling that is genuinely good. But the same README warns that "Wi-Fi and
pre-TB5 over RDMA connections will result in sharp performance decline" and recommends a USB3.2
cable. An iPhone and a Windows PC have no such cable between them, so the near-term target is the
configuration upstream warns against, and it had never been measured on any link at any speed.

### Result

> **Corrected — the first published table's two-peer row measured one peer.** The second
> `ggml-rpc-server` failed to bind (`Failed to create server socket`) and *stayed alive*, so a PID
> check saw a healthy process while llama.cpp silently registered a single device and put all 50
> tensors on it. The harness then reported it as a two-peer result. Numbers below are the re-run with
> a verified `2/2` split; the correction and its cause are written up at the end of this finding.

| configuration | PP t/s | TG t/s | wall ms | peers |
|---|---|---|---|---|
| local, no RPC | **217.3** | 24.9 | 6239 | — |
| 1 peer, loopback | 112.5 | 27.6 | 7148 | 1/1 |
| 2 peers, loopback | 117.7 | 27.4 | 7453 | **2/2** (26 + 24 layers) |

Per-run spread from the original run, which is what makes the deltas trustworthy rather than a
median artifact (the `local` and `1 peer` rows were always genuine; only the two-peer row was not):

```text
local     PP 205.9 / 202.6 / 200.1     TG 25.1 / 24.5 / 24.6
1 peer    PP 107.1 / 115.4 / 109.9     TG 28.0 / 26.8 / 27.5
2 peers   PP 113.7 / 111.4 / 104.6     TG 27.3 / 27.7 / 26.6
```

The PP bands do not overlap and neither do the TG bands, so both effects are real.

**Three conclusions.**

1. **Prompt processing halves (−46%) on loopback**, with no network at all. That is pure transport
   and serialisation cost, and it is the metric where the MLX path *gained* 11%. Opposite sign,
   which matters: whatever makes MLX's prefill faster across devices is absent here.
2. **A second peer is free.** 1 peer and 2 peers are indistinguishable on every metric. Per-peer
   overhead is negligible; the cost is the first hop.
3. **Wall clock rises ~30%**, which is model upload to the server — the part a slow link punishes
   hardest and which the t/s figures deliberately exclude.

### The TG number is an artifact, and must not be read as a transport win

Token generation is *higher* under RPC (26.6–28.0 vs 24.5–25.1). This is not evidence that adding a
network hop makes generation faster. Both processes share one 4-core box: with `-ngl 99` all 25
layers move to the RPC device, so the server's threadpool does the matmuls while the client thread
blocks on the socket, instead of one 4-thread process doing compute, sampling and tokenisation
together. Verified the offload is genuine rather than silently falling back to local compute —
`50 assigned to device RPC0`, `offloaded 25/25 layers to GPU`, and 1918 lines of server-side work.

The honest reading is that on loopback the per-token transport cost is **below this host's
measurement floor**, not that it is negative.

### Not established

Loopback is not a network: no MTU, no contention, no radio, no latency. CPU-only, 4 cores, a 0.5B
model — the absolute numbers transfer to nothing. What transfers is the *shape*: PP is the
transport-sensitive metric and is therefore the leading indicator for T2, and per-peer scaling is
cheap. No Wi-Fi, no cross-machine hop, and no iOS has been measured.

### Three defects in this harness, each of which produced a believable wrong number

All three are the same species — **a check that passes while measuring the wrong thing** — and they
were found in sequence, each by fixing the one before it. Two came out of code review on PR #14.

**1. No `-v`, so nothing proved the RPC devices were used.** The first run's logs carried no
`assigned to device RPC0` lines at all, so a silent fallback to local compute would have been
indistinguishable from a good result. Fixed by making `-v` permanent and counting offloaded tensors.

**2. A failed repetition scored as zero and was folded into the median.** `run_one` returned
`pp=tg=0` on a non-zero exit and `measure` averaged it in; with `REPEATS=2` a single failure would
have halved the reported throughput while looking entirely plausible. Now any failed repetition
invalidates the whole row.

Testing that fix produced a **worse** finding than the one it fixed: with an unreachable endpoint,
`llama-cli` **does not fail at all**. It exits 0, computes locally, and reports 199 t/s — a number
indistinguishable from success. The dangerous case was never the non-zero exit; it was the zero one.

**3. A tensor total cannot tell a split ring from a single node — and this one had already
corrupted a published result.** With two endpoints and one dead, every tensor lands on the survivor
and the total still reads 50. The harness now counts *distinct* RPC devices and requires one per
endpoint (`2/2`), which is what exposed the two-peer row as a one-peer measurement.

The root cause was `sleep 2` and a PID check. `ggml-rpc-server` prints `Failed to create server
socket` and **keeps running**, so the process exists, the PID is valid, and only the absence of a
listener gives it away. Ports were also fixed constants, so a socket still in `TIME_WAIT` from an
earlier run was enough to cause it. `serve` now derives ports from the PID and polls `/dev/tcp`
until the port genuinely accepts a connection, aborting the run if it never does.

**What the correction changes, and what it does not.** The re-run with a verified `2/2` split gives
PP 117.7 against 112.5 for one peer, so *"a second peer is free" survives as a conclusion* — but it
was **not supported by evidence when first published**, and that distinction is the point. The
`−46% PP` result is unaffected: the `local` and `1 peer` rows were always genuine, and the corrected
run reproduces the gap (217.3 → 112.5).

## F28 — SwiftPM manifests are semantically checkable on Linux, and `-parse` is not enough

Cost one CI cycle to learn, on `5047ff6`. Both macOS jobs failed in **17 seconds** — far too fast to
be an MLX build — with:

```text
Package.swift:32:5: error: argument 'products' must precede argument 'dependencies'
```

Adding an executable product to `Patches/mlx-swift/tests/Package.swift` placed `products:` after
`dependencies:`. SwiftPM enforces the argument order of the `Package` initializer.

### Why the local check passed

`swiftc -parse Package.swift` returned 0, because **the file is perfectly valid Swift either way**.
Argument order in that initializer is a *semantic* rule enforced by `PackageDescription`, and
`-parse` never gets that far. This is F18's shape exactly — a check that runs, passes, and tests
something other than what was assumed.

It also broke *two* jobs, not one. `mlx-lifecycle.yml` runs `swift test` and `mlx-ring.yml` runs
`swift build`, both in that directory, so a bad manifest takes out everything downstream of it.

### The check that does work, and it runs here

```bash
cd Patches/mlx-swift/tests && swift package dump-package
```

`dump-package` *evaluates* the manifest rather than parsing it — it compiles `Package.swift` against
`PackageDescription` and runs it — so it catches argument-order rules, bad target paths and
malformed products. It needs no dependency resolution and **no macOS**: it works on this Linux
container against a manifest whose platform is `.macOS(.v14)` and whose dependency is MLX.

**Verified with a negative control**, which is the only reason this is worth recording. Rewriting a
copy of the fixed manifest back into the broken order and running `dump-package` on Linux reproduces
the CI error verbatim, `argument 'products' must precede argument 'dependencies'`, at the same
diagnostic. So the check genuinely discriminates rather than passing on everything.

Added to the verification matrix. **Run it for any `Package.swift` edit** — the root package, this
one, or any future package. It is seconds, and it is the difference between finding this here and
finding it fifteen minutes into a macOS job.

### Not established

`dump-package` validates the manifest, not the code. It says nothing about whether the targets
compile, whether `import MLX` resolves, or whether the probe's API usage is correct — all of which
still need a real Apple toolchain. It would not have caught F18's three type errors, F20, or F22.
It closes exactly one gap: manifest semantics.

## F29 — macOS has no `timeout(1)`, and a harness that cannot say "inconclusive" will lie

Second CI cycle on the ring experiment, `e7a7efa`. `RingFormationProbe` **compiled and linked** —
`Build of product 'RingFormationProbe' complete! (97.91s)` — so the Swift API usage against MLX is
correct, which was the risk flagged as most likely. Then:

```text
ring-formation.sh: line 69: timeout: command not found
  rank 0: exit 127
  rank 1: exit 127
RESULT: no loopback ring. CLAUDE.md's claim stands as written
```

### Two separate defects, and the second is much worse

**1. `timeout(1)` is GNU coreutils and macOS does not ship it.** Available only as `gtimeout`, and
only if someone installed coreutils. Every other harness in this repository uses `timeout` and is
correct to — `Spikes/llamacpp-rpc/*` runs on Linux only. This was the first bounded harness written
for a *macOS* runner, and the assumption came along for the ride.

Replaced with a plain-bash watchdog: one background `sleep`, a marker file, `kill -9`, and
normalisation of the resulting 137 back to 124 so `HANG` reads the same as it would under
`timeout(1)`.

**2. The harness reported a confident false negative.** Exit 127 — *the command does not exist* —
was folded into "no loopback ring", and the script printed that CLAUDE.md's claim stands. **Nothing
had been tested.** The experiment could not run and the harness announced the status quo confirmed.

That is the worst variant of this project's recurring failure, because it is biased toward *not*
disturbing an existing belief. F18, F20, F22, F23 and F27 were all checks that passed while testing
the wrong thing; this one would have closed an open question in the direction of the assumption.

The fix is a **three-way** verdict, not two:

| outcome | meaning |
|---|---|
| every rank `0` | the ring formed |
| any rank `10`–`13`, or `124` | the ranks ran and the ring did not form — **a result** |
| any rank `14`, `127`, or anything else | **INCONCLUSIVE — draw no conclusion at all** |

`124` counts as a result deliberately: a rank that started, tried to reach its peer and blocked has
said something real, and it is the precise failure this project exists to kill. `134`/`139` stay
inconclusive, because a crash is more likely a defect in the probe than a statement about rings.

### The launcher is now testable without MLX

The root cause of shipping it broken was that it could only be exercised by a macOS CI run: the
script builds MLX before it does anything else. A `PROBE_BIN` override skips the build, so the
launcher's own logic runs against a stub anywhere.

Verified on Linux across four stubs — exit 0, exit 10, a missing command, and a process that blocks
forever — and all four verdicts are correct, including the watchdog firing and the 137 → 124
normalisation. That is a real negative control for the harness itself, which is what was missing.

### Not established

**The experiment still has no answer.** Two CI cycles have been spent on the harness — a manifest
argument order (F28) and this — and the ring has never been attempted. Whether two ranks form a
loopback ring remains exactly as open as before, and the probe compiling is the only thing gained.

## F30 — A two-rank MLX ring forms on one machine. "Needs two devices" was wrong.

Third CI cycle on `d301561`, and the question this project has deferred since session one is
answered. Both ranks, on one headless GitHub Actions macOS runner, over loopback:

```text
--- rank 0 ---                          --- rank 1 ---
[ring] Rank 0 accepting                 [ring] Rank 1 connecting to 0
[ring] Rank 0 connecting to 1           [ring] Rank 1 accepting
[rank 0] group formed: size=2 rank=0    [rank 1] group formed: size=2 rank=1
```

Hostfile `[["127.0.0.1:51430"],["127.0.0.1:51431"]]`, `MLX_RANK` 0 and 1, two processes of
`RingFormationProbe`. **`size=2` on both.** Not an `EmptyGroup` — `ring::init` accepted the hostfile,
`RingGroup` was constructed, and the two ranks completed the accept/connect handshake against each
other.

### What this corrects

`CLAUDE.md` has said since the first session that a multi-device ring "needs two or more real
devices", and every milestone since has been reported unrun on that basis. **It needs two or more
*ranks*.** Nothing in `ring::init` is device-specific: it wants `MLX_HOSTFILE` and `MLX_RANK`
(`ring.cpp:944`) and speaks plain TCP (`ring.cpp:441-454`). The claim conflated a *product*
requirement — pooling RAM across machines is only useful across machines — with a *testability*
one, and the second does not follow.

The cost of that conflation was large: it is the stated reason Milestone 2 has been carried as
"code-complete but unrun" for its entire life, and the reason a cloud Mac looked necessary.

Note what was *not* wrong. F23's conclusion was correct for the test it described — a single
*process* with no hostfile genuinely cannot exercise the memoisation, and the `tests/README.md`
already named the fix precisely: *"a real single-host test needs two processes on `127.0.0.1` at
different ports."* That was right, and unbuilt. This finding is the building of it, not a correction
of the reasoning.

### What is confirmed, and what is not

**Confirmed: ring formation.** Two ranks, real `RingGroup`, correct size and rank on each.

**Not yet confirmed: anything that moves data.** The run died immediately after, at the first
`MLXArray` evaluation:

```text
MLX error: Failed to load the default metallib. library not found
  at .../mlx-c/mlx/c/array.cpp:232
```

That is a headless-runner problem, not a ring problem — the runner has no usable Metal device and
MLX cannot load its default shader library. The probe now calls
`Device.setDefault(device: Device(.cpu))` before touching any array; nothing here needs a GPU, since
the ring backend's collectives run on a CPU stream and the payload is one `Int32` per rank.

So `allGather` and `finalize()`-against-a-real-ring remain **unverified**. Until they run, this
finding covers formation only.

### The three-way verdict earned its keep immediately

The harness classified the crash as **INCONCLUSIVE** and printed "draw NO conclusion" — correctly,
because a metallib failure says nothing about rings. Had F29's fix not landed one cycle earlier,
the two-outcome version would have reported *"no loopback ring, CLAUDE.md's claim stands"* while the
log directly above it read `group formed: size=2`. The harness would have contradicted its own
evidence, in the direction of the existing belief.

### Not established

Formation on **loopback**, on one machine, with no model loaded and no data exchanged. This says
nothing about two *physical* devices, about network latency, about Stage 1's fail-instead-of-hang
path, or about whether re-formation works. It removes the reason those things could not be tested
in CI; it does not test them.

## F31 — `swift build` gives no Metal shader library, so MLX arrays cannot run in this CI

Two cycles spent on this, both after F30's ring had already formed. Recording it so nobody spends a
third.

Under `swift build` on a headless `macos-latest` runner, **any** MLXArray, Stream or Device
operation aborts the process:

```text
MLX error: Failed to load the default metallib. library not found (x4)
  at .../mlx-c/mlx/c/array.cpp:232      # first attempt, at the MLXArray
  at .../mlx-c/mlx/c/stream.cpp:106     # second attempt, at Device.setDefault
```

`mlx/backend/metal/device.cpp:148-185` tries five locations — colocated `mlx.metallib`,
`Resources/mlx`, a SwiftPM bundle named `mlx-swift_Cmlx`, `Resources/default`, and
`default_mtllib_path` — and reports all five failing. There is no `.metallib` anywhere in the
mlx-swift checkout and no build plugin that produces one; the shaders are `.metal` sources under
`Source/Cmlx/mlx-generated/metal`, and `tools/fix-metal-includes.sh` is a manual preparation step.
The Xcode jobs build the app fine, so this is a **SwiftPM-versus-Xcode difference**, not a broken
fork.

### Choosing the CPU device does not avoid it

`Device.setDefault(device: Device(.cpu))` was the obvious fix and made things **strictly worse**: it
moved the abort earlier, from the array step to `stream.cpp:106`, i.e. *before* the ring formed —
destroying the `group formed: size=2` evidence the previous run had produced. Metal initialisation
is not avoided by asking for a CPU stream.

### What is and is not reachable

| Operation | Under `swift build` on CI |
|---|---|
| `DistributedGroup.initialize` / ring formation | **works** — F30 proved it |
| `group.size`, `group.rank` | **works** |
| `DistributedGroup.finalize()` | expected to work — no array involved |
| Anything constructing an `MLXArray`, `Stream` or `Device` | **aborts** |

So `allGather` is now **opt-in** behind `PROBE_COLLECTIVE=1`, and the probe says explicitly which
mode it ran in — `OK` versus `OK (collective SKIPPED)`. An unqualified "OK" that had quietly skipped
the strongest assertion would overstate the result, which is the exact habit this project exists to
break.

This is also why the existing lifecycle test passes: it calls only `initialize` and `finalize` and
never touches an array. That was luck, not design.

### Not established

Why the SwiftPM resource bundle is not found, and whether it could be made to work — copying the
bundle beside the executable, or building the probe under `xcodebuild` instead, are both untried.
Neither was worth a third cycle when the question being investigated is ring formation, which
already has its answer. **`allGather` between ranks therefore remains unverified anywhere**, and the
per-token barrier that every generated token depends on has still never been executed by this
project.

## F32 — Most of Phase 4.2 exists upstream, corroborating F26 — but it is not sufficient here

Searched llama.cpp's issues and PRs before writing any of Phase 4.2. The work has been done by
someone else, is open, and reached the same design from the same constraints.

**ggml-org/llama.cpp#26724 — "rpc : do not abort the process when the remote server fails"**,
opened 2026-08-07 by `erwinzhang7`, still open in draft awaiting review from the code owner.

### It matches F26's design point for point

| F26 concluded | `#26724` does |
|---|---|
| sticky per-connection failure flag, not exceptions | a "failed" endpoint latch, modelled on the Metal backend's `has_error` |
| convert at a site that returns `enum ggml_status` | returns `GGML_STATUS_FAILED` in place of `GGML_ABORT` |
| propagation reaches `llama_decode() == -3` | states exactly that: "llama_decode converts it to -3, and the server returns HTTP 500" |
| `get_tensor` returns `void` and cannot report | same problem identified, same wording |

The propagation chain F26 verified by reading — `ggml-backend.cpp:1732/1754` → `llama-context.cpp`
`:2490` → `:1385` → `:1471` → `return -3` — is independently confirmed by the PR author. Two
readings arriving at the same chain is much stronger than one.

### It decides the question F26 deliberately left open

F26 recorded the `get_tensor` silent-corruption risk and listed two candidate fixes without choosing:
a public connection-failed query, or a deterministic zero-fill. **The PR picks zero-fill**, and
argues the bound: the destination is zeroed and the endpoint marked, so the damage is "at most one
decode returning zeroed output before the next one fails cleanly" — which holds only because the
flag is checked at entry to the next `graph_compute`, exactly as F26 required.

That is a real answer to the open decision, with a stated bound rather than a hand-wave.

**But it does not meet this project's bar, and calling it "defensible" was too soft.** Corrected
after review on ShareCompute PR #15. Two of this repository's own statements rule it out as a *complete* Phase
4.2:

- `task_plan.md:3-4` states the milestone goal as "the ring detects it, re-plans, and keeps working,
  **with no corrupted output** and no deadlock". Zeroed logits are corrupted output.
- Load-bearing fact #4 says silent corruption is **worse than a hang**, "because a hang is visible".
  Zero-fill converts an uncatchable abort into exactly that silent case for any caller that does not
  decode again.

And this project would be a direct victim, not a bystander. **T1 and T2 run bounded single
generations.** A peer failing mid-run under zero-fill hands the harness a complete-looking result and
a plausible tokens/sec number from a broken run — the same shape as F27's false readings, in the very
measurement the product decision rests on.

So the correct reading is narrower than "Phase 4.2 is superseded":

- **For upstream, zero-fill is a clear improvement.** An abort takes the process down; a zeroed
  decode that fails cleanly on the next one is recoverable. ggml-org/llama.cpp#26724 deserves to land.
- **For ShareCompute it is necessary but not sufficient.** The host must be able to ask whether an
  endpoint has failed *before* consuming logits. That is the other option F26 listed — a public
  `ggml_backend_rpc_connection_failed(...)`-style query — and it is now **required rather than
  optional**.

Phase 4.2 therefore becomes *adopt ggml-org/llama.cpp#26724, then add the query and check it in the host's token loop*
— materially smaller than writing the whole thing, but not zero.

### Consequence: do not write Phase 4.2 from scratch

Three options, in preference order:

1. **Help land ggml-org/llama.cpp#26724.** It is in draft, needs two approvals, and has one acknowledged defect — the
   reviewer noted the server reports `/health` as ok while non-operational, and the author offered
   three fixes without picking one. *[Corrected by **F34**: the author did pick — "I suggest 1,
   fallback 2" — and option 1 exports the failed-endpoint query this project needs. Also: the
   "reviewer" is `Kononnable`, a community member, not the maintainer.]* What a stalled PR needs is evidence and testing, and **this
   project has exactly that**: T1's peer-kill harness reproduces the abort 3/3 at ~350 ms with the
   `:509`/`:519` split recorded (F25). That is directly usable review material.
2. **Carry it as a patch** in `Patches/` if it stalls, rather than writing a parallel implementation.
3. Write our own only if it is rejected on design grounds — which, given it matches F26, would also
   invalidate F26.

Either way this removes the largest piece of speculative work from the plan and **avoids a fourth
fork**, which is the recurring maintenance cost this project has least accounted for.

### Also found: two facts about the RPC backend's standing

**`tools/rpc/README.md` states the backend is in "proof-of-concept development stage"** and that
"the functionality is fragile and insecure. Never run the RPC server on an open network or in a
sensitive environment!" F15 recorded the security half; the *proof-of-concept* framing is new and
matters for how much weight the portable path can carry.

**Open issue ggml-org/llama.cpp#28487 (2026-09-06): "RPC deadlocks with 3+ endpoints; 2 works reliably."** A hang, not
a crash — one dispatcher thread blocked in `recv_data()`, main thread in `rpc_dispatcher::send()`,
all sockets ESTABLISHED with empty queues, servers alive and logging nothing. **CPU backend
specifically**; reportedly fine on CUDA/HIP with four endpoints. Unconfirmed, no maintainer response.

Two consequences. T2 uses **two** endpoints, which the report explicitly says works reliably — so it
does not threaten the immediate measurement. But it is a documented ceiling on the portable path at
exactly the scale this project's headline promises, and it is the *hang* F15 originally predicted,
surfacing somewhere neither F25 nor F26 looked.

### Not established

Read from GitHub, not run. ggml-org/llama.cpp#26724 has not been checked out, built, or tested here, and its behaviour
against T1's peer-kill harness is unverified — that test is the obvious next step and has not been
done. ggml-org/llama.cpp#28487 is an unconfirmed report by a third party and has not been reproduced. Whether the code
owner will accept ggml-org/llama.cpp#26724's approach at all is unknown; there is no maintainer response on it yet.

## F33 — ggml-org/llama.cpp#26724 removes the abort. Executed. It also emits one corrupted token, 5/5.

F32 read the PR on GitHub and ended with "has not been checked out, built, or tested here, and its
behaviour against T1's peer-kill harness is unverified". That is now done. This is a **controlled
comparison**, not a "does the PR work" check: F25 measured the abort at `9d57ce4`, and the PR is
based on something much newer, so the PR's own merge-base is the only control that lets any change
be attributed to the PR rather than to four weeks of unrelated upstream churn.

| | commit | build |
|---|---|---|
| control | `9ba73fd1f` — merge-base of `pr26724` and `master` | `/home/user/bin-base` |
| subject | `a911a9bf4` — `refs/pull/26724/head` | `/home/user/bin-pr` |

Same machine, same model (Qwen2.5-0.5B-Instruct Q4_K_M), same harness, `REPEATS=5`. The two builds
were confirmed distinct before running: the new message string appears 3× in the PR's
`libggml-rpc.so` and 0× in the control's.

### The headline: the uncatchable abort is gone

| | aborts | clean exits | detection latency | last message |
|---|---|---|---|---|
| control `9ba73fd1f` | **5/5** | 0 | 402–417 ms | `ggml-rpc.cpp:519: Remote RPC server crashed or returned malformed response` |
| `pr26724` | **0/5** | 5/5 | **124–159 ms** | `[ggml_backend_rpc_buffer_get_tensor] RPC server … crashed or returned a malformed response - the device is now unusable` |

Every run killed a peer genuinely mid-generation (27–62 bytes of generated text past the prompt
echo) with both peers verified in use (26 + 24 layers, 2 distinct RPC devices). No invalid runs.

F25's finding is reproduced exactly on the newer base — the abort was not incidentally fixed by
other upstream work — and the PR eliminates it. **Detection is also ~2.9× faster**, which is a real
secondary benefit: the failure is noticed at the `get_tensor` that touches the dead socket rather
than after the assert path unwinds.

The full propagation chain F26 verified *by reading* has now **executed**:

```
[ggml_backend_rpc_buffer_get_tensor] … the device is now unusable
graph_compute: ggml_backend_sched_graph_compute_async failed with error -1
process_ubatch: failed to compute graph, compute status: -1
llama_decode: failed to decode, ret = -3
srv decode: Compute error. → HTTP 500 → "Error: Compute error."
```

This is the first time this project has run an execution-layer failure path end to end rather than
mirroring it.

### The new result: zero-fill emits exactly one corrupted token, and it reaches the output

F32 argued against zero-fill from this repository's own documents (`task_plan.md:3-4`, load-bearing
fact #4). That argument is now **measured**, and it is more concrete than the argument was.

Every PR run ends with one anomalous punctuation token appended to an otherwise coherent sentence:

| run | generated text, tail | final token |
|---|---|---|
| 1 | `…is a vital part` **&** | `5 '&'` |
| 2 | `…that covers the` **-** | `12 '-'` |
| 3 | `The Ocean: A Vast and Intricate Realm` / `The` **+** | `10 '+'` |
| 4 | `…referred to as the "sea", is an` **+** | `10 '+'` |
| 5 | `…a vast expanse of water that envelops the` **\*** | `9 '*'` |

5/5, and the signature is unambiguous: the preceding tokens are ordinary vocabulary ids (949 ` part`,
279 ` the`, 785 `The`, 458 ` an`), the final one is always a **single-digit-or-low id** — which is
what sampling from an all-zero logit vector produces, since equal logits leave the top-k filter
holding the lowest indices, and those are punctuation in Qwen's BPE vocabulary. The control never
produces one: it aborts before a corrupted token can be sampled.

The timeline pins the mechanism to the millisecond (run 1, `/tmp/t1-pr/b1.log`):

```
3.579.509  E [ggml_backend_rpc_buffer_get_tensor] RPC server 127.0.0.1:27172 crashed … now unusable
3.580.306  D slot process_toke: n_decoded = 14 … next token: 5 '&'     ← 0.8 ms later
3.597.800  E graph_compute: ggml_backend_sched_graph_compute_async failed with error -1
```

**There is an ~18 ms window between the zero-fill and the failure surfacing, and a token is sampled
and emitted inside it.** The PR's own comment at that site reads:

```c
// ggml_backend_tensor_get() returns void, so there is no way to report this to the
// caller here - zero the destination so that partial or stale data is never used
```

The zeroed data *is* used — by the sampler, one token later, before `graph_compute` gets a chance to
check the latch. The bound the PR states ("at most one decode returning zeroed output before the
next one fails cleanly") is accurate; what was not established until now is that the zeroed decode
is **user-visible output**, not an internal value discarded on the way to the error.

This is not an argument for rejecting the PR. It is strictly better than an abort, and the corruption
is bounded and immediately followed by a hard error. It is an argument that **ShareCompute cannot
consume tokens without checking `llama_decode`'s return**, which F32 already concluded and this
turns from a design preference into a reproducible test case.

### llama-cli exits 0 — and that is not the PR's doing

The exit status after a peer dies mid-generation is **0**, 5/5. A supervisor checking `$?` sees
success; the only evidence of failure is text on stderr and a truncated answer ending in a stray `&`.

Attribution was checked rather than assumed, because it would be easy to blame the PR for this.
Running the **control** build against an unreachable endpoint:

```
BASE build, unreachable peer -> exit code: 0
0 'assigned to device RPC' lines   (silent fallback to CPU)
```

So exit-0-on-RPC-failure is pre-existing `llama-cli` behaviour, unchanged by the PR. `show_error()`
in `tools/cli/cli-ui.h:236` prints and returns; `run()` still returns 0. The ggml and llama layers
report the failure correctly — `llama_decode` returns `-3` — and the CLI discards that on the way
out. Any ShareCompute supervisor must read the API return, never the process exit code. This also
corroborates the earlier `throughput.sh` observation that an unreachable peer yields a plausible
t/s number from a run with zero offload.

### Re-formation is foreclosed, and by the same mechanism MLX used

The PR's failed-endpoint latch is **insert-only**. Verified by reading every mutation of the set in
`pr26724`'s `ggml-rpc.cpp`: one `insert` at line 47, no `erase`, no `clear` (the `buffers.erase` at
1067 is the unrelated server-side buffer map). The PR's own test file states it outright:

> Each scenario needs its own proxy, so its own endpoint string: a failed endpoint is latched in a
> process-wide set that is never cleared.

And there is **no public way to ask**: `rpc_endpoint_is_failed` is file-static, and `ggml-rpc.h`
exposes nothing about failure state — the whole public surface is `init`, `is_rpc`, `buffer_type`,
`get_device_memory`, `start_server`, `reg`, `add_server`. So a host can neither query the latch nor
release it. Once an endpoint string has failed, it is unusable for the life of the process.

That is exactly load-bearing fact #1, in a different runtime:

| | cache | consequence |
|---|---|---|
| MLX | `distributed::init` holds groups in a **function-local static**, returns the stale group and ignores the rewritten hostfile | a group cannot be re-initialised |
| llama.cpp RPC | `ggml_backend_rpc_add_server` holds `reg_map` in a **function-local static**, keyed by endpoint string | a registration cannot be replaced |
| ggml-org/llama.cpp#26724 | `get_failed_endpoints()` holds the latch in a **function-local static**, insert-only | a failure cannot be cleared |

`reg_map` was checked against the control and **predates the PR** — it is upstream's existing design,
not something ggml-org/llama.cpp#26724 introduced. The PR adds a second never-invalidated function-local static on
top of the first.

**Both execution paths this project has examined independently foreclose re-formation, by the same
mechanism.** That is worth more than either instance: it means epochs-not-mutation is not an MLX
workaround, it is the shape these runtimes force, and the ShareCompute core's model survives the
platform pivot unchanged. It also means Phase 4.3 has the same two asks on both paths — a way to ask
whether a peer is dead, and a way to forget that it was.

### The harness was wrong twice, and both would have produced false results

The comparison above is only trustworthy because `run.sh` was hardened first. Two defects were found
by running it, not by reading it:

1. **Ports sat inside the ephemeral range.** `PORT_BASE` was derived from the PID into 50000–59000,
   and this host's `ip_local_port_range` is **32768–60999**. `llama-cli`'s own outbound RPC
   connections can therefore transiently occupy the port a later server tries to bind, and one run in
   three died with `Failed to create server socket`. An *intermittent* bind failure is the worst
   possible shape: it silently yields a one-peer run, which is precisely the false result F27 exists
   to prevent. Ports now sit below `ip_local_port_range`, and `serve()` retries on a fresh port.

2. **`serve()`'s `exit 1` was swallowed by a subshell.** It was called as `PA=$(serve …)`, so the
   guard's `exit` killed only the command substitution and the script sailed on with an empty PID —
   the check fired, printed, and changed nothing. It now sets `SERVE_PID`/`SERVE_PORT` globals.
   **`throughput.sh` had the identical shape** at its three call sites and the same ephemeral-range
   port base; both were fixed there too.

`run.sh` also gained what F27 taught: distinct-device counting on every run rather than case A only,
a `genlen()` that counts only text *after* the echoed prompt (llama-cli writes ~1300 bytes of
spinner, banner and command list to stdout before generating, so any raw size threshold fires during
model load and kills the peer mid-upload — a different code path than the one the case exists to
probe), separate stdout/stderr capture, a diagnostic regex matching **both** message forms, and a
summary line reporting aborts/hangs/errors/invalid so a mixed result cannot be read as uniform.

The old harness would have reported the PR as a pass. It would have been right by luck.

### Not established

- **No cross-machine hop.** Both peers are loopback. T2 still needs the second PC.
- **Re-formation after failure was not executed.** The never-cleared latch is established by reading
  the source and by the PR author's own test comment, not by running a host that tries to re-attach.
  `llama-cli` exits, so it cannot demonstrate a process-lifetime latch; that needs a long-lived host,
  which does not exist yet.
- **Only a hard `kill -9` was tested**, as in F25. A graceful peer shutdown and a silently dropped
  network are different cases, and are where the missing `SO_RCVTIMEO`/`SO_SNDTIMEO` would bite.
- **The PR's own `tests/test-rpc.cpp` was not run**, only read. It ships 453 lines with a TCP proxy
  and a kill switch, and explicitly excludes the server-side `GGML_ASSERT` removal in
  `rpc_server::graph_compute()` because the CPU backend has no failing-compute path.
- **Nothing was posted upstream.** The before/after above is exactly what a stalled PR needs, but
  publishing to someone else's repository has not been done and needs a decision.

### Side result: F27's absolute throughput numbers do not reproduce across sessions

`throughput.sh` was re-run after the `serve()` rewrite, as a regression check on a script whose
output is a published table. It passes — 2/2 peers verified, no bind failures — but the absolutes
have moved a long way:

| configuration | F27, at `9d57ce4` | this run, at `9ba73fd1f` |
|---|---|---|
| local, no RPC | 217.3 PP / 24.9 TG | **133.0** PP / **37.5** TG |
| 1 peer, loopback | 112.5 PP / 27.6 TG | 72.5 PP / 20.4 TG |
| 2 peers, loopback | 117.7 PP / 27.4 TG | 72.6 PP / 21.4 TG |

Same container class (4-core Xeon @ 2.80 GHz, no GPU), same model, same flags, no stray processes,
box idle. The cause was **not** isolated — it is some mix of four weeks of upstream change and
session-to-session variance on shared infrastructure (this container reports a load average near 1.0
while genuinely idle, which suggests host-level noise it cannot see).

**The conclusions survive; the numbers do not.** Prompt processing still roughly halves under RPC
(−45% here versus −48% in F27), and a second peer is still free (72.5 → 72.6, as 112.5 → 117.7). Both
F27 findings were about *ratios within one session*, and both hold.

The consequence is a rule for T2, and it is the useful part: **never compare a cross-machine number
against a published absolute from another session.** A 40% swing is available from the environment
alone, which is far larger than the effect T2 is trying to measure. `throughput.sh` already does the
right thing by emitting the `local, no RPC` control row in every run — that row, not F27's table, is
the denominator for the operator's two-PC result.

## F34 — The `#26724` author already chose a fix, and option 1 exports what Phase 4.2 needs

Correction to F32 and a material update to Phase 4.2's residual scope.

**F32 said the author "offered three fixes without picking one". That is wrong** — they picked.
`erwinzhang7`, 2026-08-08, replying to `Kononnable` (both community members; neither is a code
owner, and no code-owner review is recorded — see the CODEOWNERS note at the end of this finding):

> Yeah, you're right wrt the health check and it's a defect this PR introduces. […] **I suggest 1,
> fallback 2.** Either way the "after: /health still ok" row in my description is wrong.

The three options, and what each means *for this project*:

| | the author's option | consequence here |
|---|---|---|
| **1** (their preference) | Fix health reporting. *"The state already exists (`rpc_endpoint_is_failed` in ggml-rpc.cpp) it's just static. Needs a **small exported query** and a check so a failed endpoint reports 503."* | **Closes Phase 4.2 residual item #1 as a side effect.** |
| **2** (their fallback) | Land the server half now, hold the client half until health reporting ships with it | acceptable, but the abort survives until the client half lands |
| **3** | Keep fail-fast on the client side; server half plus a clean exit instead of an abort | **actively bad here — the client keeps aborting**, which is F25, the defect that makes the portable path unusable |

**Option 1 is the outcome ShareCompute should want, and it is the author's own preference.** The
"small exported query" is verbatim the thing F32 identified as required and F33 confirmed missing —
a public way to ask whether an endpoint has failed, before consuming logits. It is being proposed
for an unrelated reason (health reporting must not claim ok while non-operational), which is the
strongest kind of alignment: nobody has to be persuaded of our use case for it to land.

**It does not close residual item #2.** A query is not a reset. The latch stays insert-only, so
re-formation remains foreclosed and load-bearing fact #11 stands unchanged.

### The author independently confirms fact #11

> a coordinator with a dead endpoint has invalid buffers and can't recover, so surviving only helps
> if it serves other models that don't use that endpoint and it must not claim to be healthy.

That is the person who wrote the code stating the re-formation problem in their own words, arrived
at independently. F33 established it by reading the source; this is corroboration from the author.

### Where F33's evidence actually bites

The author's condition list for the client half being worth keeping has two entries: it must serve
other models, and it must not claim to be healthy. **F33 adds a third they do not have:** it must
not emit the token it already sampled from the zeroed logits. That condition is specific to the
client half — precisely the half option 2 defers and option 3 reverts — and it is the one piece of
this exchange that could not have been reached by reading the diff.

So the project's stake is concrete rather than academic: **option 3 would reinstate the uncatchable
abort**, and the F33 measurement is the argument against treating fail-fast as the safe default,
because it shows what the client half actually does instead.

### Who actually gates this PR — not who it looks like

GitHub shows *"requested a review from `ggerganov` as a code owner"*, which reads as though the
project lead is the gate on the RPC design. He is not. The literal CODEOWNERS lines:

```
/ggml/src/ggml-rpc/    @ggml-org/ggml-rpc
/tools/rpc/            @ggml-org/ggml-rpc
/tests/                @ggerganov
```

The PR touches `ggml-rpc.cpp` and `transport.cpp` — owned by the **team** `@ggml-org/ggml-rpc` — and
also adds `tests/test-rpc.cpp` and `tests/CMakeLists.txt`, which is what pulled in `@ggerganov`.
**His review request is triggered by the test files, not the backend change.** The substantive
review belongs to the RPC team.

This matters for reading the stall: "waiting on `ggerganov`" understates it, because the design
question — whether option 1, 2 or 3 is right — sits with the team that owns the backend.

**`rgerganov` does not appear in CODEOWNERS at all.** He wrote the RPC backend originally and is the
obvious candidate for `@ggml-org/ggml-rpc`, but CODEOWNERS does not list team membership and it was
not confirmed from any other source. Do not assert it. An earlier automated summary claimed he
appeared "via the team", which was inference presented as a reading — the kind of false-green this
project keeps cataloguing, arriving this time through a summarising tool rather than a test.

### Not established

The author's comment is a **proposal, not a merged change** — nobody has responded to it in the month
since. Nothing here says option 1 will land, or that the exported query will have a shape this
project can use. Whether the approach is accepted at all remains the open question F32 flagged and
F33 did not answer. Comment attribution and the participant list were read from the PR page and
CODEOWNERS was read from `raw.githubusercontent.com`, both via a summarising fetch rather than the
API; the CODEOWNERS lines above were re-fetched with a verbatim-only prompt after the first summary
proved unreliable.

## F35 — Re-formation is impossible, executed. And `/health` lies, measured.

F33 closed with re-formation as its largest unverified claim: the never-cleared latch was
established *by reading* `ggml-org/llama.cpp#26724` and by the author's own test comment, but not by
running anything, "because demonstrating a process-lifetime latch needs a long-lived host and
`llama-cli` exits."

`llama-server` is that host. `Spikes/llamacpp-rpc/latch.sh` now runs the experiment.

### Method

Two `ggml-rpc-server` peers on loopback, one `llama-server` with `--rpc A,B -ngl 99`, 2 distinct RPC
devices asserted before anything else. Then: ask, kill peer B, ask, **restart peer B on the same
address**, ask. Built from `a911a9bf4` (`pull/26724/head`) — against the unpatched base the
experiment cannot run at all, because the kill aborts the whole process and leaves no survivor to
interrogate. That asymmetry is itself the PR's value.

| step | HTTP | `/health` |
|---|---|---|
| baseline, both peers alive | **200** | ok |
| after peer B killed | **500** `Compute error.` | **ok** |
| after peer B restarted on the same address | **500** `Compute error.` | **ok** |

**`llama-server` survived the entire run.** That is the PR working as intended in a long-lived host
rather than a CLI — the first time this project has seen that.

### The measurement is the restarted peer's log, not the request

"The request still fails" proves nothing on its own: the latch, `add_server`'s `reg_map`, and the
dead buffers are all present simultaneously, and each alone would produce a 500. So the experiment
counts what the **restarted** peer receives. `ggml-rpc-server` logs `Accepted client connection` on
every connect.

**Zero connections from `llama-server` to the restarted peer.** A healthy peer, listening on the
exact address the client already knows, is invisible to it. Reproduced 3/3.

That is the fact re-formation depends on, and it is now measured rather than read: **within one
process, a failed endpoint is finished. Restarting the worker changes nothing.** Recovery requires
restarting the host process, which for ShareCompute means the whole point — re-planning around a
lost node and carrying on — is unavailable on the portable path as it stands.

### What this does *not* establish, and the correction that produced it

**The mechanism is not isolated, and the first verdict wording claimed it was.** The script
originally concluded the client "short-circuited before touching the socket, which is the latch and
not the dead buffers". The server log refutes that: request 3 (task 28) emits six
`send failed (bytes_sent=0, size_to_send=1)` lines before `graph_compute` reports `-1`. The client
*does* still write — to the **stale socket it already holds** — it simply never re-resolves the
endpoint or opens a new connection. So the honest claim is "no reconnection", not "the latch
short-circuits". Separating latch from `reg_map` from buffers needs a build with one disabled, and
was not done.

Request boundaries were checked rather than assumed: task 25 is the post-kill request and task 28
the post-restart one, so the `send failed` lines genuinely belong to request 3 and not to a
straggler from request 2.

### `/health` reports ok while the server cannot serve — reproduced

Every completion after the kill returns 500, and `/health` returns `{"status":"ok"}` throughout.

This is not a new discovery — `Kononnable` raised it on the PR on 2026-08-08 ("the server would
return a healthy status while being nonoperational") and `erwinzhang7` accepted it immediately:
*"it's a defect this PR introduces … Either way the 'after: /health still ok' row in my description
is wrong."* What did not exist until now is a **reproduction**, and this is one.

It also sharpens F34's option analysis. The author's preferred option 1 fixes `/health` by exporting
the latch query — *"the state already exists … it's just static. Needs a small exported query and a
check so a failed endpoint reports 503."* That single change would fix the defect measured here
**and** hand this project residual item #1. The two asks are the same ask.

### The harness contaminated its own discriminator, and said so

First run reported "2 accepted connections" and therefore correctly refused to conclude anything.
Both were the harness's own `listening()` probes — `/dev/tcp` opens a real TCP connection, which
`ggml-rpc-server` logs as an accept like any other. Each appeared as `Accepted client connection`
followed instantly by `Client connection closed`, with no HELLO and no commands between, which is
what a bare connect-and-close looks like. The count is now taken as a **delta** measured after all
probing finishes, and the run prints both the total and the discount so the subtraction is visible.

Worth recording for the same reason as F27, F28 and F33's two harness bugs: the instrument produced
a number that *looked* like an answer to the question asked and was an answer to a different one.
The only reason it did not become a published false negative is that the verdict had a third branch
for "cannot separate these" instead of a binary yes/no.

### Not established

- **Which cache is responsible** — see above. Three candidates, none excluded.
- **Whether a fresh `llama-server` process recovers.** Not tested; the interesting case is recovery
  *without* a restart, and a restart obviously works because nothing persists across it.
- **Graceful peer shutdown** is still untested, as in F25 and F33 — only `kill -9`.
- **Loopback only.** A real network partition, where the socket neither closes nor delivers, is a
  different failure and is where the absent `SO_RCVTIMEO`/`SO_SNDTIMEO` would bite.
- **One model, one topology** (Qwen2.5-0.5B, 2 peers, `-ngl 99`). Whether a partially-local split
  degrades instead of failing outright was not tested.

## F36 — One real model executes across three native CPU workers over pinned TLS

Date: 2026-09-28. Implementation: `native/split`, `scripts/split_cluster.py`, and
`Apps/ComputeWorker`. Runtime: llama.cpp `4da6337767f973e2b4d0797e5b323d77d8565e4a`
with the checked-in RPC buffer-budget and native graph-counter patch.

The operator clarified the target as a 4 GB laptop, an 8 GB Android phone, and an
8 GB iPhone, with no owned Mac. This supersedes the two-PC-only direction. GitHub
hosted macOS can build the standalone iOS app; Windows/Linux signing and sideloading
are separate operator steps. PR #24's independent-backend gateway did not meet the
model-splitting requirement and was closed in favor of #25.

Executed on Linux with actual Qwen2.5-0.5B Q4_K_M weights and three native workers:
24 generated tokens exactly match the local baseline, with disjoint layer placement
0–4 / 5–16 / 17–24, positive allocations, bidirectional tunnel traffic, and 24 completed
native graphs on each worker. The matrix also kills a worker only after native graph
execution is observed and confirms the generation fails; a 64 MiB budget test refuses
allocation and fails model loading. Evidence and reproduction commands are in
`docs/evidence/three-device-split/`.

The supervisor uses a fresh bounded inference process. This contains the upstream
abort behavior and stale endpoint state; it does not claim in-process re-formation.
The paired laptop is trusted. Raw RPC is loopback-only and the LAN path uses pinned
TLS with unique worker credentials, not an exposed experimental RPC listener.

This proves multi-process model splitting, not yet physical three-device execution,
and not the ability to fit a model larger than a single device. Android/iOS build and
native iOS simulator execution are separate CI gates. The final acceptance report
must come from the operator's actual laptop, Android, and iPhone.

## F37 — The split passes on the operator's physical laptop, Android phone and iPhone

Date reported: 2026-10-07. Evidence: `docs/evidence/physical-three-device/`, with phone LAN
addresses and the Windows user name masked and nothing else changed.

The standalone kit ran on the operator's Windows laptop (AMD A9-9420e, 4 GB), an 8 GB Android
phone, and an 8 GB iPhone sideloaded through SideStore, all on one home Wi-Fi network. The
coordinator's `report.json` reads `"status": "PASS"`, `"physical_devices": true` and
`"scope": "physical-LAN"`. Every condition the F36 gate (`validate_proof` in
`scripts/split_cluster.py`) checks in physical mode held:

- **Placement:** disjoint layers, laptop 0–4, Android 5–16, iPhone 17–24 (`split.log`,
  `load_tensors: layer N assigned to device RPCk`).
- **Native compute and allocation:** 16 graph calls and non-zero peak RPC buffers on each worker.
- **Traffic:** non-zero bytes in both directions through every authenticated tunnel.
- **Platform reports:** `android` and `ios` workers, neither flagged as a simulator, at distinct
  non-loopback LAN addresses.
- **Tokens:** the 16 greedy token IDs are identical to the laptop-only baseline. The mixed-CPU
  near-tie risk named in the guide did not occur on this prompt.

The peak RPC buffers, 59,005,184 / 133,527,296 / 257,146,368 bytes, equal the F36 Linux loopback
run to the byte. Placement and allocation for this model are deterministic across x86-64 Windows,
ARM Android and ARM iOS.

Timing from this one run, laptop alone versus split:
- **Prefill:** 3,554 ms versus 1,942 ms.
- **Decode, 16 tokens:** 10,885 ms versus 5,489 ms.
- **Wall time:** 15,611 ms versus 66,352 ms. The split's wall time is dominated by uploading
  324 MiB of weights to the phones over Wi-Fi: 118.99 MiB to Android and 205.04 MiB to the
  iPhone. The laptop's 49.67 MiB shard stays on loopback. The `model buffer size` lines in
  `split.log` label every worker `RPC0`; map them by port to the `using device RPCn` lines.

**Verified:** this session read the uploaded `report.json`, `coordinator.log`, `split.log`,
`baseline.log` and `laptop-worker.log`. It checked the placement lines and the single
`SC_RESULT` line in each probe log against the report. After masking, `grep -rhoE
'192\.168\.[0-9.]+|anton' docs/evidence/physical-three-device` returns nothing.

**Not verified:**
- **Provenance:** none of this was run by this session. The files are operator uploads.
- **Identity:** platform and simulator flags are worker reports, not attestation.
- **Build:** the kit's commit is not recorded in the report. The runtime revision `4da6337…`
  matches every build since F36.
- **Android background survival:** the report does not say whether the phone was locked, so the
  PR #28 foreground service is not shown to work.
- **Scope:** one prompt, 16 tokens, one run, a 0.5B model. This does not show a model larger than
  any single device. No hardware failure path was exercised: worker death and allocation refusal
  remain loopback-only.
- **Speed:** the faster split decode is a single sample on a weak laptop CPU, not a benchmark.

**Consequence:** the physical-device acceptance gate for the current objective is met. The open
questions are no longer whether native split inference works across the three platforms. They
are capacity (a model too large for one device), repeatability across prompts and longer
generations, failure handling on real hardware, and Wi-Fi transport cost, which is now the dominant
term in wall time.

## F38 — llama.cpp's RPC weight cache works on the split once patched, and unpatched it silently corrupts output from a damaged file

llama.cpp at the pinned `4da6337…` already has a weight cache. Before sending a weight tensor,
the client asks the worker whether it holds a file named by the data's FNV-1a hash
(`ggml-rpc.cpp:716-718`, `rpc_use_hash_cache`, and `:721-736`). The worker answers from
`cache_dir/<hash>` (`:1503-1546`, `set_tensor_hash`). Our worker passed `cache_dir = nullptr`
(`native/split/worker.cpp`, before this change), so every answer was "no" and every run uploaded
every weight.

Three properties of the shipped cache made it unfit for phones as it stands:

1. **The 10 MiB threshold (`:87`) skips almost everything the phones hold.** Measured on the proof
   model by reading its GGUF tensor table:

   | Smallest tensor cached | Android: cacheable of its share | iPhone: cacheable of its share |
   |---|---|---|
   | 10 MiB (upstream) | 0 of 119.0 MiB | 137.9 of 205.0 MiB (only `output.weight`) |
   | 1 MiB | 104.1 of 119.0 MiB (36 files) | 196.5 of 205.0 MiB (22 files) |

   The largest per-layer tensor in this model is 3.4 MiB. The iPhone figure confirms
   `output.weight` sits on the iPhone: 67.1 + 137.9 = 205.0 MiB, matching F37.
2. **A hit is never checked.** `get_cached_file` (`:1483-1501`) reads whatever is under the name.
   `set_tensor_hash` loads it, using the file's own length as the size, and answers "yes". The
   client then sends nothing (`:731-733`).
3. **Writes are not atomic.** `set_tensor` writes straight to the final name (`:1469-1477`). A
   worker killed mid-write leaves a partial file that point 2 will later serve. iOS and Android
   kill backgrounded apps as a matter of course.

`native/split/llama-cache.patch` (applied after `llama-budget.patch`) addresses all three:

- It lowers the threshold to 1 MiB. This is a client-side constant, and the protocol is unchanged.
- It writes `<hash>.partial` and renames it into place.
- It verifies every file before touching tensor memory. Each file must fit inside its tensor, not
  merely its buffer: an over-long file would otherwise spill into the next tensor, which the
  client's resend never repairs. The file must also hash correctly. It is hashed in 1 MiB chunks, so
  a phone never holds a second copy of a large tensor, and only then read into place. A file that
  fails is deleted, counted and answered as a miss, so the client resends it.
- It exports hit, stored and rejected counters, which flow through `SC_STATS`, both phone apps'
  telemetry and `report.json` (per worker, as a delta for the run).

**Executed on loopback.** `scripts/verify_split_runtime.py` (cache scenarios), with all three
workers given a cache directory and 16 tokens per run:

| Run | Result |
|---|---|
| Cold | PASS; every worker stored files, none hit |
| Warm | PASS, tokens equal to baseline. Bytes to each worker: laptop 52,440,460 → 6,845,478; Android 125,378,346 → 16,175,106 (−87%); iPhone 215,447,670 → 9,443,194 (−96%) |
| Damaged | Three Android files damaged: a byte flipped, a file cut to half, 1 MiB of junk appended. PASS, with Android `cache_rejected = 3` and all re-stored. The worker log names each cause: two "contents do not match the hash", one "larger than its tensor" |
| Healed | PASS, zero rejected, zero stored |

**Matched control, the defect pinned.** I built the same tree with only the two hash comparisons
replaced by `false`, which reproduces upstream's unchecked read. The binaries differ (`cmp`). Both
builds were run on byte-identical copies of a cache, damaged identically (same two files, same
offsets):

- **Control:** **FAIL — "Split greedy tokens differ from the local baseline".** Baseline: " Paris.
  It is the largest city in Europe and the second largest in the world". Control: " Paris. It is
  the capital of the country of France. It is the capital". **Fluent, plausible and wrong.** Only
  the baseline comparison caught it, and a normal run has no baseline.
- **Patched:** PASS, 2 rejected, 102,041,856 bytes served from cache.

**Verified:**
- Upstream source at `4da6337…`, fetched from raw.githubusercontent.com, read at the lines cited.
- Tensor sizes read with the `gguf` Python reader from `models/split-proof.gguf` (sha256
  `74a4da8c…`).
- `python3 scripts/verify_split_runtime.py --bin-dir build/desktop/bin --model
  models/split-proof.gguf --out split-runs/cache-test`: all seven `VERIFIED` lines, 2 m 36 s.
- The control as described above.
- `build_split_runtime.py` applying both patches from a clean tree, from a tree with only the budget
  patch, and on an already-patched tree, and refusing a tree with foreign changes.
- `test_split_cluster.py`: 15 tests.
- Android Java type-checked with `javac` against `android-35`, including a negative control.
- The JNI bridge syntax-checked with `g++ -fsyntax-only` against the host JDK's `jni.h`.

**Not verified:**
- **Physical devices.** Every number above is loopback on one x86-64 machine. The Wi-Fi saving on
  the operator's phones is inferred from these byte counts, not measured.
- **iOS.** The Swift changes have not been compiled in this session (no Swift toolchain, no Xcode);
  CI's `ios` and `ios-simulator` jobs are the first compile. The iOS Caches purge and Android
  cache-clearing behaviour are OS policy, read from documentation, not observed.
- **Windows.** File semantics (delete-while-open, rename over an existing file) are covered only by
  CI's `desktop (windows-latest)` job running the same scenarios.
- **Kill mid-write.** Not reproduced directly. The damaged-file run simulates its result, a truncated
  file, rather than killing a worker during `ofstream::write`.
- **The over-long-file corruption itself is not pinned.** The first version of the patch read a hit
  into place before checking it. A review found that an appended file could overwrite the next
  tensor. Re-running that build with three recently written files extended still passed, because
  this loader uploads tensors in memory order and later uploads overwrite the spill. The defect
  depends on load order and has no visible symptom with this model. The test now covers the
  rejection, and the code no longer writes before verifying.
- **A file rewritten between the verify pass and the read pass.** It would be loaded unverified.
  Only this worker writes that directory, and it serves one request at a time.
- **Collisions.** FNV-1a 64 is not collision-resistant. An accidental collision across a few hundred
  tensors is negligible; a deliberate one requires write access to the app's private cache
  directory.
- **Disk growth.** Files are content-addressed and never evicted. A different model adds files
  alongside the old ones until the user clears them or the OS purges the cache.

**Consequence:** caching makes repeat runs cheap. On loopback the phones' upload fell from 341 MB
to 26 MB. That makes the 3B capacity test practical to iterate on: the first run still uploads in
full, later attempts mostly do not. It also adds a third instance of a rule this project keeps
re-learning (facts #4 and #10): **an optimisation that skips work on a "yes" must verify the yes**.
An unchecked skip turns a damaged file into wrong output, and here the wrong output was fluent
English.


## F39 — The weight cache works on the operator's physical Android phone and iPhone: 92.5% less data over Wi-Fi on the second run, identical output

F38 built the cache and ran it on loopback, and listed "physical devices" first among what it had not
verified. The operator then ran the test kit twice in a row on the same laptop, Android phone and
iPhone as F37, keeping the phone apps' caches between the runs. Both reports and logs are in
`docs/evidence/physical-weight-cache/{cold,warm}/`, masked as F37's were.

| | Cold | Warm |
|---|---:|---:|
| Bytes to Android | 125,378,346 | 16,175,106 (−87.1%) |
| Bytes to iPhone | 215,447,670 | 9,443,194 (−95.6%) |
| Both phones | 325.0 MiB | 24.4 MiB (−92.5%) |
| Android cache | 109,191,936 stored | 109,191,936 hit |
| iPhone cache | 205,997,568 stored | 205,997,568 hit |
| Rejected by the hash check | 0 | 0 |
| Split wall time | 69,577 ms | 18,409 ms (−73.5%) |

Both runs: `PASS`, `physical_devices: true`, layers 0–4 / 5–16 / 17–24, buffer peaks 59,005,184 /
133,527,296 / 257,146,368 bytes (identical to each other and to F37), 16 graph calls per worker,
and 16 token IDs equal to the laptop-only baseline.

**What the numbers establish:**

- **The cache path works on both phone platforms, on real hardware.** The Android native worker and
  the iOS native worker each stored files on the first run and served them on the second. Each
  phone's warm `cache_hit_bytes` equals its cold `cache_stored_bytes` exactly, so nothing it stored was
  missed.
- **The hit path is correct, as far as one run shows.** The hash check ran on every hit, nothing was
  rejected, and the output is token-identical to the baseline. F38's control showed what an unchecked
  hit does to output; this run is the checked path producing the right one.
- **F38's prediction held to the byte.** The tensor table said 1 MiB makes 104.1 MiB of Android's
  share and 196.5 MiB of the iPhone's cacheable (F38, first table). The phones served 104.1 MiB and
  196.5 MiB.
- **The post-hit traffic is network-independent.** Warm bytes to Android and iPhone, 16,175,106 and
  9,443,194, are the same two numbers F38 measured on Linux loopback. What is still sent after a hit
  is the small tensors under 1 MiB, the graph traffic and the protocol, which depend on the model and
  the placement and not on the link.
- **The cache moves upload time and nothing else.** Prefill and decode differ by 5.2% and 5.7%
  between the runs; the wall time fell by 51.2 s.

**Not a claim of speedup over the laptop.** In the warm pass the laptop-only baseline took 12,982 ms
and the split took 18,409 ms. The split's compute phase was about half the laptop's (5.65 s against
11.87 s), as in F37, but a 0.5B model fits on the 4 GB laptop and splitting it does not win on wall
time. The 5.4 s by which the split exceeds the laptop is not decomposed.

**Verified:**
- Both `report.json` files parse, and every figure above was computed from them with Python, not
  copied by eye.
- The five files of each pass were scanned for the user name and LAN addresses before and after
  masking: none remain. The masked files differ from the originals only on the lines that held them.
- The laptop's worker log shows `local cache : n/a` and zero cache counters in both runs, as designed
  (`docs/THREE-DEVICE-MODEL-SPLIT.md`, Weight cache).

**Not verified:**
- **The damaged-file path on hardware.** Nothing was rejected, so the case that matters most for the
  cache's safety (F38's control) has run on loopback only. Making it happen on a phone means
  corrupting a file in an app's private storage, which neither platform offers without developer
  tooling.
- **Persistence.** The reports do not say whether either app was closed, killed, locked or left idle
  between the runs, or for how long. Survival across an app kill, a reboot, or the OS purging cache
  storage is unobserved. Android may clear `cacheDir` and iOS may purge `Library/Caches` when storage
  is low; both are documentation, not observation.
- **Which build.** The reports do not record the kit's commit. The cache fields prove it includes
  PR #31, and the runtime revision is `4da6337…`.
- **Phone storage.** About 301 MiB is now cached across the two phones. Neither phone's free space
  was recorded, and the cache is never evicted until the operator clears it.
- **One pair of runs.** The wall-time change is two samples over home Wi-Fi with no record of other
  traffic. The byte counts are the reliable result; the −73.5% is indicative.
- **Anything larger than the 0.5B proof model.** The cache's value at 3B depends on how many tensors
  clear the 1 MiB threshold, which is a property of that model, not something this run measured.

**Consequence:** the 3B capacity test can now be iterated without re-uploading the model each
attempt. The first attempt on a new model still uploads everything, and for a model that does not
fit on the laptop that first upload will be the slow part, so it is worth running it once with the
operator watching for storage use on both phones.


## F40 — The planned 3B Q4 test cannot show pooling, because one phone holds it; the same model at Q8_0 can

`task_plan.md` item 1 called for "a 3B Q4 model of about 1.9 GB" as "the first test of the actual
reason for pooling". That premise did not survive measurement. The whole model was given to a
single worker (`sc-rpc-worker`, then `sc-split-probe` with one endpoint) at each real budget:

| Whole model on one worker with a budget of | Qwen2.5-3B Q4_K_M (2,104,932,768 B) | Qwen2.5-3B Q8_0 (3,616,088,480 B) |
|---|---|---|
| 768 MiB (laptop) | refused | refused |
| 1536 MiB (iPhone) | refused | refused |
| **2048 MiB (Android)** | **runs, peak 1,982,240,768 B (1,890 MiB)** | refused |
| 3072 MiB | not run (runs at 2048) | refused |
| 4096 MiB | runs | runs, peak 3,337,814,016 B (3,183 MiB) |

Q4_K_M fits the Android phone's budget alone, with 158 MiB spare, so running it across three
devices proves the split works and nothing about needing it. Q8_0 needs 3,183 MiB, more than every
budget, and the three budgets together are 4,352 MiB. Both files are Qwen's own, pinned to Hugging
Face commit `7dabda4d…`. The peaks are lower than the files because `token_embd.weight` (the input
embedding, 166.9 MiB at Q4_K_M and 315.3 MiB at Q8_0) stays in the laptop-side client and is never sent to a worker.

**The test is therefore Q8_0 of the same 3B model.** It is still "the 3B test"; only the
quantisation changed. It costs a larger download (3.4 GB) and a longer first upload (2,582 MiB to the
phones, about 8.5 minutes at the roughly 5 MiB/s that F39's cold run implies, an estimate and not a measurement).

**Loopback result** (`docs/evidence/capacity-loopback/`, `scripts/verify_capacity.py`): the pool
ran it. Layers 7 / 17 / 13 (the iPhone's 13 include `output.weight`), peak allocations 562 / 1,348 /
1,299 MiB against budgets 768 / 2048 / 1536, combined 3,209 MiB. Tokens equal the single-process
reference, text " Paris. The capital of Spain is Madrid. The capital of Italy is Rome." Two
negative controls (the Q4 file, and the 0.5B model) make the script fail, as intended.

**What changed in the code:**
- `download_split_model.py` has two pinned profiles, `proof` (unchanged) and `capacity`.
- The coordinator takes `--reference FILE`: tokens pinned from a larger machine
  (`native/split/reference-capacity.json`, checked against this runtime revision, model checksum,
  prompt and token count) replace the unsplit local baseline. A mismatch says "pinned reference",
  not "local baseline". Without the flag nothing changes.
- Every report now has `baseline_source` and a `capacity` block (`combined_peak_bytes`,
  `largest_worker_budget_bytes`, `exceeds_largest_worker_budget`). Only when the combined
  allocations exceed the largest budget does `capacity_note` stop saying "does not prove a model
  larger than any one device fits", and then it says what the claim is: a budget result.
- The launcher's dashboard has a model choice. Capacity uses its own file (`model-capacity.gguf`, so
  it never evicts the 469 MiB model), a one-hour generation limit instead of five minutes (the
  first upload alone is longer than five), and checks free disk space before downloading.

**A decision recorded rather than taken for the operator: no laptop-alone attempt.** The plan said
"with a laptop-only run expected to fail". The unsplit baseline is a memory-mapped load, and
Windows will page a 3.4 GB mapping through about 1.2 GB of free RAM instead of refusing it, so the
outcome could be a very slow success or a machine that stops responding. The run would also need
to happen before the split, with the phones already connected. The capacity claim is therefore
made from worker budgets, which this project controls, and the report says so.

**Memory, measured because the laptop has 4 GB.** Peak real (anonymous) memory per process: laptop
worker 570 MiB, iPhone-role worker 1,278 MiB, Android-role worker 1,352 MiB, and the laptop-side
probe 391 MiB plus 3,455 MiB of mapped model file, which the OS can drop and re-read. On the physical
laptop that is about 570 + 391 MiB plus the launcher and Windows, against roughly 1.2 GB free in F37's
worker log.

**Verified:**
- Single-worker refusals and the Q4/Q8 table above, by `verify_capacity.py` and an earlier ad-hoc
  copy of the same method.
- The pooled split, five times, all equal to the reference. The launcher itself, run headless with
  the capacity choice and two Linux workers standing in for the phones, loaded the pinned reference,
  ran the whole generation with tokens equal to it, and then was rejected by the physical-proof gate
  ("Physical proof requires Android and native iOS workers"), which is that gate working.
- `test_split_cluster.py` (22 tests) and `test_split_launcher.py` (13), with negative controls on
  the reference and capacity checks. One of the new tests fails if the shipped reference stops
  matching the pinned runtime revision.

**Not verified:**
- **Everything physical.** Wi-Fi upload time, the 1-hour limit being enough, the iPhone's memory
  limit with a 1,299 MiB share, Android's low-memory killer, thermal throttling over a longer run,
  and the Windows laptop with about 1.2 GB free.
- **Cross-architecture token identity.** The reference was made on x86-64 Linux. F37 showed the 0.5B
  model's tokens agree across x86-64 Windows, ARM Android and ARM iOS; a model six times larger can
  differ legitimately, and the strict gate would then report FAIL for a numerically benign reason.
- **The launcher's capacity path on Windows.** Linux only here; CI runs the unit tests on Windows.
- **The new dashboard markup** was served and its choice offered (the page contained the option), but
  no browser rendered it.
- **Apps.** No phone code changed. The installed apps work as they are, but nothing in them was
  re-tested with the 3B model, including how the weight cache behaves at 2.5 GB of files.
- **Disk.** The phones will keep about 2.5 GB of cached 3B weights until the operator clears them,
  on top of the 0.5B cache from F39.

**Consequence:** the physical run can now fail in a way that means something. A PASS shows three
physical devices computing a model that no single worker budget could hold, with tokens equal to a
reference made elsewhere. A FAIL with `Split greedy tokens differ from the pinned reference` is
ambiguous between a real fault and benign numerical drift, and the logs of both runs would be
needed to tell which.

### F40 addendum — corrections after review of PR #34

Three review findings were checked against the code and all three held.

- **The `capacity` block counted lifetime peaks, which phones carry between runs.** F40 above names
  `combined_peak_bytes`, built from each worker's `peak_bytes`. A phone's native worker lives as long
  as its app, and `sc_rpc_peak()` is a high-water mark for that whole life, so a 0.5B run made after a
  3B run, without closing the apps, would have summed the phones' old 1,348 and 1,299 MiB with the
  laptop's fresh 59 MiB and labelled the small model a capacity result. The block now holds
  `combined_run_allocated_bytes`, built from `run_allocated_bytes`: the most each worker's live
  `allocated_bytes` reached, sampled from its telemetry every 100 ms while the split generation ran.
  Both phone apps already send `allocated_bytes`, so no app changed. The loopback figures are
  unchanged (562.2 / 1,348.3 / 1,298.6 MiB, combined 3,209.1 MiB), and the 0.5B model reproduces F37's
  peaks exactly (59,005,184 / 133,527,296 / 257,146,368 bytes) while still being reported as not a
  capacity result. A new unit test fails on the old behaviour. **Not verified:** the stale-peak case on real
  phones, because it needs a 3B run followed by a quick run on the same open apps.
- **`verify_capacity.py` did not read the worker's output while the probe ran.** The worker writes four
  stats lines a second and logs to the same pipe, which fills in under two minutes. A slow machine would
  then stall the worker and the probe, and the control could record an intermediate peak. The output is
  now drained on a thread. The runs here finish in 10 to 20 seconds, so the fault was reachable on a
  slower runner and was not seen here.
- **The quickstart pointed the capacity instructions at a kit that cannot do them.** Build `7ba06cc` has no
  model choice. The quickstart now says so and tells the reader to take a kit from a `main` build after #34.


## F41 — Checksumming the 3B model on the coordinator's own loop drops every connected device

F40's code computed the model checksum right after all three devices joined, to compare it with the
pinned reference. Before #34 the checksum ran after the generation, so the move to before it was new.
It ran on the asyncio loop that reads each device's heartbeat with a 10 second limit
(`receive(reader)`, `timeout=10`). While the loop is blocked, no heartbeat is read, and when it
resumes the overdue timeout wins over the data that arrived meanwhile.

**Reproduced.** The real coordinator on Linux loopback, with the 0.5B model and a checksum slowed to
15 seconds (`hashlib.file_digest` wrapped to sleep first): `FAIL`, `laptop control disconnected:
TimeoutError`. The same run with the checksum off the loop: `PASS`, tokens equal to the baseline.

**Why F40 missed it.** Every loopback run in F40 checksummed 3.4 GB in about 3 seconds on a fast CPU
with hardware SHA, so the loop was never blocked long enough. The 4 GB laptop is a 2-core AMD A9-9420e
with no hardware SHA; its checksum time for 3.4 GB was **not measured**, and a figure above 10 seconds
needs only about 340 MB/s of throughput to avoid, so I expect it to fail. The 0.5B model (469 MiB)
is shorter but not safe on slow storage: it fails if the laptop reads it slower than about 47 MB/s.

**Effect.** A capacity run from a build of #34 would have lost all three devices a moment after the
last one joined, reported as `<node> control disconnected: TimeoutError`. The iPhone app shows this as
"The laptop closed the connection."

**Fix.** `file_sha256` runs the checksum on a worker thread (`asyncio.to_thread`); `hashlib` releases the
interpreter lock for large reads, so the loop keeps serving heartbeats. A unit test ticks the loop while a
0.6 s checksum runs and fails on the old behaviour (negative control run).

**Not verified:** the checksum time on the real laptop, and that this was the cause of any failure the
operator saw. It is a defect that would have stopped the run; it does not explain a device that never
connects, because it happens only after all three have joined.

### F41 addendum — the threaded checksum must stop when the run is stopped

Review of #36 found that moving the checksum to `asyncio.to_thread` left it uncancellable. Cancelling the
await (the operator pressing Stop, or Close) does not stop the thread, and `asyncio.run()` waits for its
default executor before returning, so the launcher would stay busy for the rest of a multi-gigabyte
checksum, on the order of the tens of seconds F41 expects on the 4 GB laptop. The checksum now reads in 8 MiB
chunks and checks a `threading.Event` between them, which `file_sha256` sets when it is cancelled. Two tests
cover it, one with a negative control (the flag never set) that fails; the real coordinator with a
15 second checksum still passes and records the right digest. **Not verified:** Stop during a real
3.4 GB checksum on the laptop.

## F42 — A missed heartbeat said only `TimeoutError`, and could not say whose fault it was

**Report.** The operator ran the 3B capacity test and saw `Test failed: iPhone control disconnected: TimeOutError`
(after F41's report about the iPhone not connecting at all).

**What the message means.** The iPhone had connected and joined. The laptop then read nothing from its control
channel for 10 seconds (`receive` wraps every read in `asyncio.wait_for(..., 10)`), and the relay failed the run. The
text came from the generic branch, `str(e) or type(e).__name__`, so the operator got an exception class name.

**Two causes with opposite fixes produce the same text.**
1. The phone went quiet: screen locked, app backgrounded, Wi-Fi dropped.
2. The laptop stopped running: the event loop is single-threaded, and an overdue 10 s timeout wins over bytes that
   already arrived. F41 was one such cause (a checksum blocking the loop). Memory pressure on a 4 GB machine
   with about 1.2 GB free would do the same, and nothing in this repository measures that.

**Change.** The relay now runs a loop-lag monitor (0.5 s ticks; a tick more than 2 s late prints `Laptop stalled for N s`
and is remembered for 30 s). A timed-out control read is reported by `describe_silence`: if the loop itself stalled for
more than 3 s the message blames the laptop and says to close other programs; otherwise it says the phone sent no heartbeat
for 10 s while the laptop was responding and to keep the app on screen, unlocked, on the same Wi-Fi.
`RECEIVE_LIMIT` is a module constant so tests can shorten it. Three tests cover the two messages and the two relay
paths (a silent phone; the whole process blocked for 4 s).

**Not verified:** that either message matches the operator's failure. The cause of their report is **unknown**: no log
has been seen. The stall threshold (3 s) and the 30 s memory are judgement calls, not measurements. The
monitor itself runs on the loop, so a stall that ends before the next tick can only be inferred from `last_tick`.

### F42 addendum — the timeout is most likely F41's checksum, on circumstantial but quantitative grounds

F42 recorded the cause of the operator's `iPhone control disconnected: TimeOutError` as **unknown**, because no
log of it was ever captured. That stays true, but three things now narrow it enough that "unknown" understates
the record.

**1. #34 is what made the defect able to fail a run at all, and the failure falls in the window it opened.**
Before #34 the coordinator checksummed the model at `scripts/split_cluster.py:393` — *after* the last
`relay.failure.is_set()` check at `:389`, immediately before `report['status'] = 'PASS'`. A blocked loop
there could not fail a run however long it stalled, because the failure check had already passed. #34
(`73b22c3`, 2026-10-08) moved the checksum to `:397`, before generation and upstream of the failure check
at `:416`, and in the same commit introduced the 3.4 GB capacity model. The threaded fix landed 2026-10-10
(`11288d1`, #36). The operator's failure sits in that two-day window.

**2. The size arithmetic explains why that window was dangerous — but no run has ever confirmed the small
case.** The 10 s read limit is exceeded when the checksum runs slower than:

| Model | Bytes | Throughput needed to finish inside 10 s |
|---|---:|---:|
| 0.5B proof | 491,400,032 | 46.9 MiB/s |
| 3B capacity | 3,616,088,480 | 344.9 MiB/s |

A laptop between those figures clears the 0.5B file and not the 3.4 GB one, which is 7.36× larger.
**This is arithmetic, not an observation.** An earlier draft of this addendum cited F37 and F39 as the
small-model control — "same code, only the size changed". That was wrong, and review of PR #40 caught it:
those runs predate #34, so their checksum ran where it could not fail anything. Their PASS reports say
nothing about whether a 0.5B checksum finishes inside 10 s on this laptop. Two things changed in #34, the
file size and the checksum's position, and no experiment separates them.

(F41 quoted these same two numbers as "about 340 MB/s" and "about 47 MB/s" — those are MiB/s values
labelled MB/s. The arithmetic was right; the unit was not. Do not re-derive a contradiction from it.)

**3. The operator replaced the kit, then the same test passed twice — chronology, not a controlled
comparison.** Asked directly, they confirmed the kit was replaced between the failing attempt and the two
passing 3B runs of F43, and report the failure is not reproducible. An earlier draft called this "a
controlled before-and-after on one variable"; it is not. The replacement kit at `c7fb789` carries **both**
#36 and #37, the reports identify neither build, and nothing recorded the laptop's memory state in either
run. It is useful circumstantial evidence and no more.

**Verified:** the two checksum positions, quoted above from `git show 73b22c3^:scripts/split_cluster.py`
and `git show 73b22c3:scripts/split_cluster.py`; the landing dates from `git log`; the two file sizes from
`PROFILES` in `scripts/download_split_model.py`; `RECEIVE_LIMIT = 10` in `scripts/split_cluster.py`; the
passing reports in `docs/evidence/physical-3b-capacity/`. The kit replacement is the operator's own
report, not something this project observed.

**Not verified, and this is why "proven" is the wrong word:**
- **No log of the failure exists.** The mechanism is inferred from dates, code positions and sizes, never
  seen.
- **The checksum was never timed on that laptop**, at either model size. The band above is arithmetic;
  whether an A9-9420e without SHA extensions falls inside it is unmeasured, and the 0.5B case has no
  confirming run either.
- **Which build each run used rests on the operator's report,** because the reports carry no commit.
- **Memory pressure produces the identical message** (F42 is the fix for exactly that ambiguity) and
  cannot be excluded for that single run.

**Consequence:** treat F41's checksum as the probable cause and stop carrying the timeout as an open
mystery, while leaving the alternative standing. F42's diagnostics remain worth their code because they
make the *next* occurrence self-diagnosing: a kit built from `c7fb789` or later names the laptop or the
phone in the error text. Note what such a future run can and cannot do — review of PR #40 caught this too.
A later laptop stall would establish that this machine *also* has a memory-pressure failure mode; it could
not reach back and re-diagnose a logless run from 2026-10-10, because separate runs may fail for separate
reasons. Nothing now obtainable can settle the original occurrence. That is the cost of having no log, and
it is the reason F42's diagnostics exist.

## F43 — A model no single worker budget could hold ran across the laptop, the Android phone and the iPhone, twice, with tokens equal to the pinned reference

The operator ran the 3B capacity test (Qwen2.5-3B-Instruct **Q8_0**, 3,448.6 MiB, sha256
`6dcc2269…ba1`) twice in a row on their Windows laptop, Android phone and iPhone on one home Wi-Fi
network. **Both runs `PASS`**, both with `"physical_devices": true`, `"scope": "physical-LAN"`,
`"matches_baseline": true` against the pinned reference, and `"exceeds_largest_worker_budget":
true`. This is the first time this project has run a model larger than any one worker budget on
physical hardware; F40 had prepared it on Linux loopback only.

**The capacity claim.** laptop 562.2 MiB held (budget 768, layers 0–6), android 1,348.3 MiB
(2048, layers 7–23), iphone 1,298.6 MiB (1536, layers 24–36, plus `output.weight`). Combined
**3,209.1 MiB against a largest single budget of 2,048 MiB** — 1,161 MiB more than any one worker
could have held, while each stayed inside its own budget with 206/700/237 MiB spare. 16 graph calls
each, no refusals. The per-run `run_allocated_bytes` is what is quoted, not `peak_bytes`, because a
phone worker outlives a run (F40 addendum); here the two happen to be equal.

**The allocations are byte-identical to the loopback run.** 589,458,432 / 1,413,839,872 /
1,361,664,000 bytes held, the same layer split, the same cold `bytes_to_worker`, and the same
combined 3,364,962,304 as `docs/evidence/capacity-loopback/pooled-report.json`. Layer placement and
buffer sizing are deterministic across x86-64 Windows, ARM Android and ARM iOS — so a loopback dry
run predicts the physical placement exactly, which makes loopback a usable rehearsal for a
capacity claim.

**The weight cache holds at 3B scale.** The phones received 2,582.2 MiB cold and **32.97 MiB warm,
−98.7%**, with each phone's warm `cache_hit_bytes` equal to its cold `cache_stored_bytes` to the
byte (android 1,373,143,040; iphone 1,299,890,176) and **zero** rejections. Wall time fell from
492.2 s to 141.0 s (−71.3%). F39 saw −92.5% on the 0.5B model, so the cache removes a larger share
of a larger model's transfer — but **not** because the residual traffic is constant: the phones'
warm bytes grew from 25,618,300 (F39) to 34,567,513 here, **+34.9%**. What changed the ratio is that
the cacheable weights grew **8.5×** over the same step (315,207,716 to 2,673,079,060 bytes, measured
as cold minus warm) while the residual grew only 1.35×. Expect the cached fraction to keep improving
with model size, and the per-run floor to keep rising slowly with it.

**Compute did not improve, and most of the wall clock is not compute.** Cold prefill 11,321 ms /
decode 11,624 ms; warm 12,419 / 13,621 — warm compute is 13% *slower*, consistent with F38/F39's
claim that the cache removes upload time and nothing else. About 1.2–1.4 tokens/s. Even warm, 115 s
of the 141 s wall is outside prefill and decode. Against loopback (prefill 1,039 ms, decode
7,027 ms, wall 31.1 s) prefill is 10.9× slower on real devices and decode 1.7×, which is the same
direction as F27's finding that the transport, not the number of hops, is the cost.

**Verified:** `docs/evidence/physical-3b-capacity/{cold,warm}/report.json` (status, budgets,
`run_allocated_bytes`, `cache` deltas, `capacity`, token ids); byte-equality against
`docs/evidence/capacity-loopback/pooled-report.json` checked field by field in Python;
`cold/split.log:1149-1152` for the model buffer sizes
(`CPU_Mapped` 315.30 MiB, RPC0 546.83 / 1252.73 / 1328.03 MiB) and `:2519-2522` for the compute
buffers matching expectation; `cold/coordinator.log:1-3` for the three joins. The operator's
devices — not this container, which has no Windows, Android or iOS.

**Not verified:**
- **Which kit build produced these runs.** The reports record no commit. The `cache` fields prove
  PR #31 is present; nothing narrows it further. Neither `coordinator.log` contains a
  `Laptop stalled` line, but that line prints only on a stall, so these logs cannot say whether the
  kit carries PR #37's loop-lag monitor.
- **That F41's checksum fix explains the earlier `iPhone control disconnected: TimeoutError`.**
  Neither run disconnected. A passing run cannot diagnose a failed one, and no log of the failure
  was ever seen, so **the cause of that report remains unknown**.
- **That the laptop could not load the model alone.** This is a *worker budget* result, which is
  this project's own limit. No laptop-alone attempt was made, and a memory-mapped 3.4 GB model may
  still run on a 4 GB machine, slowly.
- **Laptop memory headroom during the run,** the iPhone's Jetsam margin, Android's low-memory
  killer, and thermal behaviour. None is recorded.
- **Where the 115 s of non-compute warm wall time went.** The reports have no phase breakdown;
  phone-side hash-checking of 2.6 GB of cached weights, the laptop's uncached 547 MiB loopback
  transfer and model load are all candidates and none is measured.
- **The cache damage-detection path on hardware** (0 rejections twice now; loopback only, F38), and
  **cache persistence** beyond two back-to-back runs.
- **Coverage:** one prompt, 5 prompt tokens, 16 generated tokens, one cold/warm pair, single-sample
  timings, Wi-Fi conditions unrecorded. Platform flags are worker reports, not hardware attestation.

**Consequence:** the current objective at the top of `CLAUDE.md` — one model split across laptop,
Android and iPhone — is met on physical hardware **for a model that fits no single worker budget**,
not merely for a 0.5B model that did (F37). The state table's "Not run on physical devices" for the
3B test is now false and is corrected. Loopback is established as a faithful rehearsal for
placement and byte counts, so future capacity work can be prepared there and confirmed with one
physical pair of runs. What remains unproven about the split is unchanged by this: no hardware
failure handling, no re-formation (F35), no laptop-alone comparison, and the supervisor still
discards a failed generation rather than re-planning.

## F44 — Every component now stamps its build and every run measures itself, so the next failure is diagnosable

F42's cause cannot be settled because no log of the failure was ever captured, and F39, F42 and F43 all
record the same gap: `report.json` named no commit, so nobody could say which build produced a run.
F43 could not account for 115 of a 141 second run, and recorded no memory headroom on a 4 GB laptop.
This change instruments all of that. **It closes measurement gaps; it does not fix a defect, and it
proves nothing new about the split itself.**

**Build provenance.** `scripts/build_stamp.py` resolves a commit from, in order: a `build-stamp.json`
written at build time, `git rev-parse` in a checkout, else the literal `unknown`. `SC_BUILD_COMMIT`
and `GITHUB_SHA` override, and a value that is not 40 hex characters is rejected rather than trusted.
The native `sc-worker-core` library carries `SC_BUILD_COMMIT` as a compile definition, exposed as
`sc_worker_build()` — **one hook that stamps all three workers**, because the laptop, Android and iOS
all link that library. The control hello gained `build` (the native commit) and `app_build` (the
surrounding app or kit). `report.json` records each, and the coordinator prints each worker's build on
join.

**Mixed builds cannot become evidence.** When two components name different known commits,
`validate_proof` refuses the PASS, naming which component ran what. The run still executes and keeps
its measurements, because the timings of a mismatched run are still worth having; it simply cannot be
cited. A component that reports *no* commit is recorded as unknown and warned about, but does not fail
the run: that is missing provenance rather than a contradiction, and it is the state every run before
this one was in. The owner chose "refuse PASS" over "reject at the handshake".

**Measurement.** `scripts/run_log.py` adds a phase timeline, a flushed `events.jsonl`, and host memory
sampling. Reports gained `phases` (with `unaccounted_ms` — the share of the wall clock no phase
claims, which is the number F43 lacked), `model_checksum` (bytes, seconds, MiB/s), `host_memory`,
`loop_stalls`, and `event_log`. All of it is attached **even to a failed run**, because a failed run's
timings are the diagnostic. Both phone apps gained their own bounded log with an export button, so a
phone that appears to go silent can be asked what it saw.

**`model_checksum.exceeded_heartbeat_limit` is the useful one.** It says whether this run's checksum
outlasted the 10 s heartbeat limit — harmless now that the checksum runs off the event loop, but
`true` means the machine was slow enough that a pre-#36 kit would have dropped every device (F41).
F42's addendum could only reason about this arithmetically; the operator's own runs will now answer it.

**A checksum rate is a property of the moment, not the hardware.** Measured here: the same 469 MiB
file on the same container took **42.1 s (11.1 MiB/s)** during a loopback run with two other agents
loading the CPU, and **1.45 s (322 MiB/s)** when idle — a 29× spread with no hardware change. So
`exceeded_heartbeat_limit` is the field to read; comparing rates between runs says more about machine
load than about machines. This also sharpens F42: a *loaded* laptop can exceed the limit even on the
small model, which the addendum's arithmetic treated as the safe case.

**Verified:** `scripts/test_split_cluster.py` 46 tests (17 new, covering stamp resolution order, a
damaged stamp, CI override rejection of a non-commit, `compare`'s split of mismatch from unknown, the
mixed-build gate with a matching-builds control, span timing through an exception, `unaccounted_ms`,
and that an unwritable or unserialisable event cannot raise); `test_split_launcher.py` 13.
`build_split_runtime.py --jobs 4` compiled the stamped native runtime, and the built binary answers
`--build` with the commit while `--version` is unchanged byte for byte (the coordinator compares that
one exactly). Real three-worker loopback runs produced populated `build`, `phases`, `model_checksum`,
`host_memory`, `loop_stalls` and an 18-line `events.jsonl`; `verify_split_runtime.py` passed end to
end. **End-to-end negative control for the gate:** a `build-stamp.json` with a different commit at the
repository root made a real run warn, finish, keep its measurements, and reach
`FAIL — Components were built from different commits`, naming all four components. Android: `javac
--release 11` against `android-35/android.jar` plus ZXing, exit 0, with a negative control (a wrong-arity
call in the method added) failing as it should.

**Not verified:**
- **The iOS Swift has never been compiled.** This container has no Swift toolchain at all — `/opt/swift`
  does not exist, so not even `swiftc -parse` ran, and F18 records that parsing passed this project's
  Apple code for its whole life while three real type errors sat in it. The iOS files were checked
  only by a tree-sitter grammar parse. **CI's `ios` and `ios-simulator` jobs are the first real test**,
  and the least certain parts are `os_proc_available_memory`, the `ShareLink`/`FileRepresentation`
  signatures, and whether `project.yml`'s new post-build stamp script runs where intended.
- **No APK was built.** Gradle and the NDK are absent here, so `buildConfigField`, `buildFeatures`,
  the manifest's `${applicationId}` placeholder and the JNI link to `sc_worker_build` are untested.
- **Nothing ran on a phone.** Neither export button, neither share sheet, no file rotation, no thermal
  or memory callback, and no `LogProvider` URI grant has been exercised on a device.
- **`project.yml` declares `SWIFT_VERSION: 5.0`**, so the brief's Swift 6 isolation premise was wrong:
  a Swift 6 isolation error would not be caught by CI either. The iOS isolation argument is reasoning,
  not a check.
- **Windows and macOS host memory are unread.** Only the Linux `/proc/meminfo` path has executed; the
  `GlobalMemoryStatusEx` and `sysctl`/`vm_stat` paths are written but unrun, and the operator's laptop
  is the Windows one.
- **No physical run.** Nothing here has produced a report from the operator's devices.

**Consequence:** the question "which build was that?" is answerable from now on, and mixed-build
results cannot quietly enter the record. The next heartbeat failure should be explainable from three
files instead of none. What this does *not* do is make any past run diagnosable: F42 stays unsettleable,
and that remains the argument for having built this.

### F44 addendum — CI closed the iOS gap, and review found a hole in the gate itself

Two parts: what CI proved about the half of F44 this container could not check, and five defects
Codex raised on PR #41, all of which were real.

**The iOS gap is closed.** F44 said the iOS Swift had never been compiled anywhere — no Swift
toolchain exists here, so not even `swiftc -parse` ran. CI's `ios` and `ios-simulator` jobs both
build it, and both pass. `ios-simulator` goes further: it runs a real split with the native iPhone
app as a worker, with the new event log and the mixed-build gate active, and PASSes. So
`os_proc_available_memory`, the `ShareLink`/`FileRepresentation` signatures and the `project.yml`
post-build stamp phase all hold, and the stamp phase demonstrably runs rather than silently
no-opping — the job log prints `SCBuildCommit=cc5560f75b5ada77f8486b5512721542b6d17924`. The Android
APK builds, and `desktop (windows-latest)` executes the Windows `host_memory` branch that was
previously unrun, both directly and through four `verify_split_runtime.py` runs. All seven jobs green.

A detail worth recording because it could have looked like a defect: in CI the resolved commit is
GitHub's *merge* commit, not the PR head, because `resolve` prefers `GITHUB_SHA`. That is consistent
across components — `actions/checkout` leaves `git rev-parse HEAD` at the same merge commit, so
`read`'s git fallback agrees with `resolve`'s environment variable — so the gate does not fire in CI.
A disagreement there would have been a false mismatch on every pull request.

**The gate had a hole in the one component that produces the evidence.** `sc-split-probe` executes
both the baseline and the split, so its build decides whether the two token streams the proof
compares are comparable at all — and it was the only executable left out of `build_summary`. It did
not even answer `--build`. This is worth more than the fix: the gate was assembled from the
components that *report* a build (coordinator, worker hellos) rather than from the components that
*determine the result*, and the probe is invisible in that framing because it never joins the relay.
`--build` now exists on the probe (`--version` deliberately untouched, since `check_binary` compares
it byte for byte) and the probe is compared with everything else.

**A run that failed while workers were still joining lost its provenance** — which is precisely
F42's scenario, the one this work exists to make diagnosable. `report['build']` was assigned after
the all-workers-joined wait, under a comment of mine claiming a later failure would still say which
builds ran; a failure *during* the wait skipped it. The report initializer seeds a stub
`{'coordinator', 'note'}`, so the key was present but held `probe: None`, `workers: None`,
`commits: {}` — no verdict, and a `KeyError` for anything reading `build['mismatch']`. The summary is
now recomputed in the `finally` block from whichever workers have joined. **The lesson is about
where a comment's claim is checked:** the comment was true of the line's intent and false of its
position, and nothing tested the path it described.

**The event log could fail the run it exists to diagnose.** `EventLog.event` wrote and flushed
without a guard, while the module docstring promised that nothing there may fail a run. These calls
sit inside the coordinator's coroutines and its cleanup path, so a full, read-only or detached disk
would have raised through `Relay.accept` and again from the handler, preventing cleanup and
`report.json` itself. The sink is dropped on the first error, `write_error` records why, and the
in-memory records continue, so the report keeps the timeline.

**Three logs could not be ordered against each other.** The phones carry a UTC field (`ts` on iOS,
`wall` on Android) specifically so they can be lined up; the coordinator wrote only `at_ms`, elapsed
from the start of its own log. The phone processes start long before a run, so their elapsed values
have unrelated origins, and "which device saw the failure first" — F42's question — was still
unanswerable with all three logs in hand. Coordinator records now carry `ts`, formatted from a single
clock reading so two `now()` calls cannot straddle a millisecond boundary.

A fifth finding, that `build_stamp.py` and `run_log.py` matched none of the split workflow's path
filters, had already been fixed in `b943c20`: `split_cluster.py` imports both, so a change to either
would have merged without any of the seven jobs running.

**Verified:** `test_split_cluster.py` 52 tests (6 new: a mismatched probe refused and named, a probe
that cannot name its build recorded not failed, the probe build reported, a mid-run disk error
recorded rather than raised with the sink dropped and records intact, an unopenable sink degrading to
memory, and the UTC format); `test_split_launcher.py` 13. The rebuilt probe answers `--build` with
the commit while `--version` is unchanged byte for byte. A real loopback split reached `status: PASS`
with coordinator, probe and all three workers agreeing (`complete: true`) and `ts` on every event
line. `verify_split_runtime.py` passed end to end, exit 0; all seven of its reports carry the probe
stamp with `complete: true`, **including its two deliberate failures** (`worker-death`,
`memory-refusal`), which is independent confirmation that the failure path keeps provenance.
**Negative controls:** a 3 s `--join-timeout` with nothing connected produced a FAIL report carrying
the probe, the coordinator and the one worker that joined, plus phases, host memory and the event
log; removing only the `finally` recomputation reduced the same run to the empty stub above.

**Not verified:**
- **Nothing in this addendum ran on a phone.** Neither export button, neither share sheet, no file
  rotation, no thermal or memory callback, no `LogProvider` URI grant. The `ts`/`wall` correlation is
  therefore reasoned from the field definitions, not demonstrated across three real device logs.
- **The probe's place in the gate is proven only where all components share a commit.** CI builds the
  iOS worker and the desktop probe in two separate `build_split_runtime.py` invocations; both resolve
  through `GITHUB_SHA`, so they agree, but a build arrangement that staged them differently would now
  fail runs that previously passed. That is the intended behaviour and also a new way to break a run.
- **The gate still compares commits only, not tree state.** A worker binary carries the bare commit
  through `-DSC_BUILD_COMMIT`, so one built from a modified checkout reports the clean commit it was
  branched from. `build.coordinator.dirty` records this for the laptop only. It cannot arise for the
  operator — a packaged kit reads a file stamp and the phone apps are CI-built — and widening the
  gate to treat dirtiness as a mismatch would fail every build-from-source loopback run, so it is
  recorded rather than enforced.

**A provenance query is a subprocess, and a subprocess has a deadline budget.** Putting
`binary_build(probe)` in the coordinator's startup span failed `ios (ios-simulator)` with
`Coordinator did not start`. `verify_ios_simulator.py` allows 30 s for the coordinator to write
`pairing-ready`; each binary query is a subprocess with a 10 s timeout, and the two `check_binary`
calls already in that span can consume 20 s of it on a loaded macOS runner — the earlier flake on
this same job *was* a `--version` query timing out at 10 s. A third query put the worst case exactly
at the deadline, on a run where `xcrun simctl install` alone took 2 m 6 s. The query now runs after
`pairing-ready`, where the deadline no longer applies, and nothing needs the value until the report
is written. Attribution is circumstantial rather than proven — the job passed before the change,
failed once after it, and the intervening run was cancelled — but the placement is wrong on its own
terms, so the fix stands regardless of which run would have failed anyway. **The general shape: code
added for *observability* still competes for the same budgets as the thing it observes.** This is the
second time in this change that was the defect — the first was the memory sampler on the event loop.

## F45 — The logging build ran on the three physical devices twice and passed; it confirmed provenance and the F42 mechanism, and found that the two phones are loaded strictly one after the other

Two back-to-back runs of the 3B capacity test on the operator's laptop, Android phone and iPhone on
2026-10-11, with the F44 logging build installed fresh from CI. Both **PASS**, `physical-LAN`, tokens
equal to the pinned reference, pooled `run_allocated_bytes` **3,364,962,304 (3,209.1 MiB)** against a
2,048 MiB largest budget — **byte-identical to F43 in both runs**, so that figure is now reproduced
three times across two sessions. Evidence in `docs/evidence/physical-f45-logging/`.

**1. Provenance works on hardware. Every earlier physical run is provenance-blind for good.** All
five components — coordinator (from `GITHUB_SHA`), probe, and the three workers, plus `app_build` for
each phone — report `62e5b42e0b7bcd2d3642b8dde41352d8991be4c0`, with `mismatch: false`,
`complete: true`, `unknown: []`. The single compile-time hook into `sc-worker-core` reaches all three
platforms as intended (F44), and the two-level split (native `build` versus wrapper `app_build`) is
populated on both phones. The laptop's per-worker cache counters equal the phones' own exported
totals exactly (Android 1,373,143,040 B, iPhone 1,299,890,176 B) — but **that is a consistency check
on the reporting path, not independent corroboration.** `Relay.accept` fills `record['stats']`
straight from each phone's heartbeat (`scripts/split_cluster.py:202-204`), and the heartbeat and the
phone's own exported log both read the same native counters (`sc_worker_cache_*`, declared at
`native/split/worker.h:11-13`; the Android heartbeat packs them at `WorkerSession.java:97`). Exact
agreement proves the value survived two serialisations of one source. It says nothing further about
the cache activity underneath, which remains worker self-reporting.

**2. F42's mechanism is now measured on the operator's own laptop, not inferred.** `model_checksum`
took **25.735 s at 134.0 MiB/s** (cold) and **25.578 s at 134.8 MiB/s** (warm), both with
`exceeded_heartbeat_limit: true` against the 10 s `RECEIVE_LIMIT`. The F42 addendum could only
calculate that 344.9 MiB/s would be needed to stay inside the limit; the machine actually sustains
134 MiB/s, so the 3B checksum takes **2.6× the limit**, reproduced twice 11 minutes apart to within
0.6%. Before #36 moved the checksum off the event loop, and after #34 moved it upstream of the
failure check, that is precisely a run that drops every device with `TimeoutError`. `loop_stalls`
was `count: 0` in both runs, so nothing else blocked the loop. This does not retroactively observe
the October failure — no log of it exists and none ever will — but the mechanism is no longer
arithmetic.

**3. F43's unexplained time is accounted for: it is transfer, not compute.** `unaccounted_ms` was
**859 ms (0.2%)** cold and **140 ms (0.1%)** warm, against F43's 115 unexplained seconds out of 141.
Cold, `split_generation` was 504.1 s of which prefill + decode was **27.5 s (5.5%)**; the remaining
476.6 s moved 2,582.2 MiB to the phones at **5.68 MB/s (~45 Mbit/s)**. Warm, the same compute took
27.0 s — **the cache buys transfer time and not compute**, as F43 also observed — while total wall
clock fell 556.7 s → 165.6 s (−70.3%) and bytes to the phones fell 2,582.2 → 33.0 MiB (−98.7%), with
2,549.2 MiB of hits and **zero rejections**.

**4. The two phones are loaded strictly sequentially, and this is the finding with consequences.**
The phones' cache windows do not overlap, in either run:

| | iPhone window | Android window | overlap |
|---|---|---|---:|
| cold | 06:12:00.708 → 06:14:39.768 (159 s) | 06:14:39.381 → 06:18:19.986 (221 s) | **0.4 s** |
| warm | 06:22:05.618 → 06:22:32.202 (27 s) | 06:22:32.182 → 06:23:12.433 (40 s) | **0.0 s** |

One phone finishes and the next begins, with the handoff landing inside half a second, across two
runs whose durations differ by more than 5×. In the warm run the iPhone read 1,240 MiB at
~47 MiB/s and then Android 1,309 MiB at ~32 MiB/s. The order was iPhone-then-Android, which is
**join order and not layer order** (Android holds layers 7–23, the iPhone 24–36), so what determines
it is not established.

**These windows account for most of the non-compute time but not all of it, and the remainder is
still unidentified.** Warm, `split_generation` was 126.0 s with 27.0 s of compute, leaving 99.0 s,
of which the two windows are 66.9 s — **32.1 s (32% of the non-compute time) is unaccounted for**.
Cold, 476.6 s of non-compute against 379.7 s of windows leaves **96.9 s (20%)**. `unaccounted_ms`
does not cover this: it measures wall clock no *top-level phase* claims, and `split_generation` is a
single phase with no internal breakdown, so a 0.1% `unaccounted_ms` says the phases tile the run and
says nothing about how the time inside the biggest phase divides. Local model loading, graph setup
and the residual upload are candidates, and none of them is measured. **So F43's gap is narrowed,
not closed.**

**5. Memory headroom is the live risk, and the driver is what the run allocates, not how long it
lasts.** The laptop's minimum free RAM was **89.2 MiB of 3,973 MiB** on the cold run and 208.8 MiB
on the warm one, from 277 and 83 samples. An earlier draft of this finding read that pressure as
scaling with run duration. **The data refutes that, and says the opposite:** the warm run consumed
**1,631.5 MiB** (1,840.3 → 208.8) against the cold run's **928.1 MiB** (1,017.3 → 89.2), so the
run 3.4× shorter consumed 1.8× more. The cold run only ended lower because it started 823 MiB
lower. Android behaved the same way — 799 → 282 MiB cold and 1,171 → 637 MiB warm, drops of 517 and
534 MiB, with near-identical peak RSS — which is the signature of a fixed allocation, not of
duration. Android's log also opens with `prior_exit: LOW_MEMORY`, but that record predates both
runs and explains neither. The iPhone logged one `memory_warning` while still holding 2,071 MB of
headroom, which looks system-wide rather than this app being squeezed. Nothing failed. **What this
supports is that an 89.2 MiB floor is close on a 4 GB laptop and that the starting state decides how
close; it does not support "a cold run is inherently riskier", which would need a controlled
comparison this pair does not provide.**

**6. Cross-device log correlation works, and the per-device offset is persistent — though what
causes it is not pinned down.** The laptop sends its join ack before it logs the join
(`scripts/split_cluster.py:192` then `:196`), and the gap between a phone's `join_accepted` and the
laptop's `join` is:

| | laptop ahead of iPhone | laptop ahead of Android |
|---|---:|---:|
| cold | 828 ms | 555 ms |
| warm | 826 ms | 548 ms |

Stable to 2–7 ms across runs 11 minutes apart. The offsets survive an out-of-sample test: derived
from the join handshake and applied to the teardown nine minutes later, they move the two phones
from **354 ms** of disagreement about when the laptop closed the run to **81 ms** (+966 ms and
+1,047 ms after the laptop ended the phase). An offset that corrects a different, later event is
measuring something persistent per device rather than a property of the join moment.

**It is not a rigorous bound on clock skew, and an earlier draft of this finding over-claimed that.**
`await send(...)` only writes and drains the socket; it does not mark when the phone received the
bytes, and the laptop's log line follows on its own schedule after an `await`. The inequality that
actually holds is `skew > laptop_send − phone_receive`, and only `laptop_log` is observed, so the
828 ms figure is a bound only insofar as the gap between sending and logging is small — which is
likely from the two cheap statements in between, but was not measured. A persistent per-device
processing or latency bias would produce the same numbers. Clock offset remains much the more
plausible reading, because 0.8 s of one-way latency on a home LAN is not credible, but **separating
the two needs a round-trip clock-sync measurement, and nothing in the kit performs one.**

The operational conclusion does not depend on which it is, and holds either way: **`ts`/`wall`
answers "which device saw it first" only after anchoring on a shared event, and raw cross-device
comparison is wrong by up to 0.83 s** — irrelevant to a 10 s heartbeat, fatal to sub-second
ordering.

**Verified:** `docs/evidence/physical-f45-logging/{cold,warm}/report.json` — `status`, `build`
(`mismatch`/`complete`/`unknown`), `capacity`, `model_checksum`, `phases`, `host_memory`,
`loop_stalls`, per-worker `run_allocated_bytes`/`peak_bytes`/`bytes_to_worker`/`cache`/`layers`, and
`generation.token_ids` against `baseline_source: pinned-reference`. Layer placement read from the
reports: laptop 0–6, android 7–23, iphone 24–36, contiguous, disjoint, union 0–36. Clock offsets and
cache windows computed from the `ts` fields of `{cold,warm}/events.jsonl` and the `ts`/`wall` fields
of `{cold,warm}/iphone-log.jsonl` and `{cold,warm}/android-log.json`. Ack-before-log ordering read at
`scripts/split_cluster.py:192,196`. The APK and IPA installed were checked before the runs: the
commit appears in the APK's `classes3.dex` and `lib/arm64-v8a/libsc-android.so`, in the IPA's binary
and its `Info.plist` `SCBuildCommit`, and in the kit's `_internal/build-stamp.json`
(`source: GITHUB_SHA`) and both `.exe` files.

**Not verified:**
- **The damaged-cache rejection path still has not run on hardware.** `cache_rejected` was 0 in both
  runs, which is the healthy case. F38 exercised rejection on loopback only; the hardware path
  remains untested, as it was after F39.
- **Why the phones are served sequentially is not established.** The non-overlap is observed, not
  explained. The plausible cause is that llama.cpp's RPC client pushes tensors to one endpoint at a
  time from a single thread, in which case parallelising it is an upstream change with the
  fourth-fork cost F32 warned about — but no code was read to confirm that, and no experiment
  separates it from a coordinator-side ordering. The potential prize, if it is parallelisable, is the
  serial 380 s cold window falling toward ~221 s and the 67 s warm window toward ~40 s.
- **Most of the non-compute time is attributed, 20–32% of it is not.** 96.9 s cold and 32.1 s warm
  sit inside `split_generation` with nothing measuring them. Local model loading, graph setup and
  the residual upload are untested candidates. Closing this needs spans *inside* `split_generation`,
  which the current `Timeline` does not provide.
- **The offsets are not shown to be clock skew rather than a persistent per-device latency bias.**
  No round-trip measurement was taken, and the 828 ms figure is a bound only if the laptop's log
  follows its `send` closely, which was not measured.
- **Neither run establishes why the laptop's floor differed.** The two runs started 823 MiB apart,
  so the 89.2 MiB minimum is not attributable to run length, cache state or anything else without a
  controlled comparison from a matched starting state.
- **The clock offsets were measured, not corrected anywhere in the code.** Nothing in the kit records
  or applies them; a reader must derive the offset from the join handshake by hand. The two anchors
  per run are also both laptop-to-phone, so phone-to-phone skew is inferred by subtraction.
- **One prompt, 16 tokens, one model, one Wi-Fi network, two runs.** Throughput figures are a
  property of this network and these devices on this morning. Nothing here measures a different
  prompt length, a sustained generation, or a second network.
- **No failure was induced.** Both runs passed, so the diagnostics were exercised on the healthy
  path. The failure paths they exist for — a heartbeat timeout, a dropped worker, a full disk
  stopping the event log — remain unobserved on hardware.

**Consequence:** the F44 instrumentation is confirmed end to end on real devices, so from now on a
physical run that cannot name its build is a kit problem rather than a missing feature, and the
`<unknown>` state in a report means someone is running a stale app. Three things change what to work
on next. The sequential phone loading is now the largest identified saving in the cold path and the
first thing to investigate, ahead of any compute optimisation, because compute is 5.5% of a cold run.
The laptop's 89.2 MiB floor makes memory headroom a release concern for the 4 GB machine — on what
a run allocates, not on how long it takes, and how close it comes depends on the starting state, so
the useful next measurement is a matched-start comparison rather than more cold-versus-warm pairs.
And any future cross-device diagnosis must anchor on a shared event before comparing timestamps —
`ts` alone is not sufficient, which refines rather than withdraws what F44 claimed for it.

**One instrumentation gap follows directly.** `Timeline` times only top-level phases, so
`split_generation` — 91% of the cold run — is a single opaque span, and 20–32% of the non-compute
time inside it cannot be attributed from the laptop's side at all. Spans within that phase, or a
per-endpoint upload counter sampled over time, are what would close F43 rather than narrow it. Until
then a low `unaccounted_ms` should be read as "the phases tile the run", never as "the time is
explained".

## F46 — The phones load one after the other because the loader walks one endpoint at a time through a blocking call, in endpoint-name order; the async upload already in ggml-rpc still blocks on each hash check

F45 observed that the two phones are loaded strictly sequentially and recorded the cause as not
established. This reads the weight-upload path at the pinned llama.cpp revision `4da6337` to find it.
**Source only: nothing was built or run for this finding.** Every `file:line` below is against the
pinned file (`git show 4da6337:<path>`), **not** the patched working tree: our two patches add about
125 lines to `ggml-rpc.cpp`, so working-tree numbers differ. Neither patch contains a `send` or
`send_async` line (`grep -cE "^[-+].*(dispatcher->send|send_async)"` returns 0 for both), so the call
sites below are upstream's.

**1. The serialisation is in the caller, not the transport.** An earlier in-session guess, repeated
in F45, was that "the RPC client pushes tensors to one endpoint at a time from a single thread". The
transport is not single-threaded: every endpoint has its own dispatcher, a thread plus a queue,
created per endpoint (`ggml-rpc.cpp:445` thread member, `:554` started, `:585` `get_dispatcher`).
What serialises is how it is called. `rpc_dispatcher::send` enqueues and then waits on a future
(`:453`, `:475`); `send_async` enqueues and returns (`:465`, `:487`); `synchronize()` drains the queue
with a sentinel message (`:527`). The loader is one thread in one loop: `load_all_data`
(`llama-model-loader.cpp:1493`) iterates every tensor (`:1625`) and, under mmap, calls
`ggml_backend_tensor_set` (`:1670`), which for RPC is the buffer-interface `set_tensor`
(`ggml-rpc.cpp:786` → `ggml_backend_rpc_buffer_set_tensor`, `:720`). That function blocks on
the data send (`:740`), and for a cacheable weight it first blocks on the hash check with a
response (`:730`). Cacheable means larger than `HASH_THRESHOLD` (`rpc_use_hash_cache`, `:717`),
which `llama-cache.patch` lowers from 10 MiB to 1 MiB (`llama-cache.patch:23-26`), so tensors at or
below 1 MiB take the data send only and never the hash round trip. Either way each tensor waits for
its endpoint's acknowledgement before the next begins, and the three idle dispatcher threads take
turns.

**2. The async upload exists, is wired, and does not help as written.** `set_tensor_async`
(`ggml-rpc.cpp:952`, wired at `:1073`, with `.synchronize` at `:1078`) sends the data with
`send_async` (`:973`). For a cacheable weight (above the 1 MiB threshold) its hash check still uses the
blocking `send` (`:963`), directly under upstream's own `// TODO: make this async` (`:962`), so even
the async entry point blocks once per cacheable tensor on the hash round trip. Tensors at or below
the threshold skip that branch and go straight to `send_async` (`:973`): for those the async entry
point really does not block. The payload is safe to hand off: `serialize_set_tensor` copies it
(`memcpy`, `:708`). The loader cannot reach the async path in any case. Its own async uploader is
refused under mmap (`llama-model-loader.cpp:1527`, `if (use_mmap || check_tensors) return nullptr`),
and both runs logged `load_mode = mmap` (`split.log:263` in `cold/` and `warm/`). Separately, RPC
declares `.host_buffer = false` (`ggml-rpc.cpp:2193`) and `get_host_buffer_type = NULL` (`:2258`),
which fails the capability test at `llama-model-loader.cpp:1554`, and that path stages through
`bufs.at(0)` (`:1532`), one device's buffer, so it was not built for fanning out to several peers.

**3. The order between phones is a string sort on the endpoint, which explains F45's "join order, not
layer order".** Under mmap the loader does not re-sort (`llama-model-loader.cpp:1614-1615` and
`llama-model.cpp:1929-1935` are both gated on `!use_mmap`). It loads one ggml context per buffer type
(`llama-model-loader.cpp:1122`) in the order of `ctx_map`, a `std::map` whose comparator is
`strcmp(ggml_backend_buft_name(lhs), ggml_backend_buft_name(rhs))`
(`llama-model-loader.h:156-165`), loaded at `llama-model.cpp:1937`. An RPC buffer type is named
`"RPC" + device + "[" + endpoint + "]"` (`ggml-rpc.cpp:1092`); `device` is the per-endpoint device
index, 0 for each of our one-device workers, so the sort falls through to the endpoint string, which
here is `127.0.0.1:<ephemeral port>` of the laptop-side tunnel. The host CPU buffer type sorts before every `RPC0[...]` name ('C' < 'R'), so
the 315.30 MiB `CPU_Mapped` buffer in the same logs (`split.log:2297`) is the first context in
`ctx_map`, ahead of the laptop's. Under mmap its tensors are bound to mapped addresses rather than
copied (the branch records `mmap_used` ranges, `llama-model-loader.cpp:1666-1668`; I did not trace
the whole branch), so I expect it to be cheap, but that is not measured. In both runs the ports
ascend in join order (cold 61587 laptop, 61605 iPhone, 61614 Android; warm 62347, 62357, 62365), the
lexicographic order among the RPC contexts is laptop, iPhone, Android, and that is the observed
order: the laptop's RPC context, then the iPhone window, then the Android window. The iPhone joined before Android
both times (`events.jsonl`).

**4. F45's unattributed time is accounted for to within 3 s, by the interval before the first phone
commit.** F45 left 96.9 s (cold) and 32.1 s (warm) of the non-compute time inside `split_generation`
unattributed. Adding the interval from the iPhone's data channel opening to its first cache commit
closes both:

| | split_generation | = compute | + front interval | + iPhone window | + Android window | + remainder |
|---|---:|---:|---:|---:|---:|---:|
| cold | 504.1 s | 27.5 | 93.8 | 159.1 | 220.6 | 3.1 (0.6%) |
| warm | 126.0 s | 27.0 | 30.6 | 26.6 | 40.3 | 1.5 (1.2%) |

Each term is a duration inside one device's own log, so the 0.83 s clock offsets (F45) do not enter.

**The window endpoints are observations, not commit times.** The phones do not timestamp individual
commits: iOS `noteCache` coalesces changes into one line per 5 s (`WorkerModel.swift:263`,
`:437-452`) and Android `WeightCache.observe` writes at most every 10 s (`WeightCache.java:27-40`).
Start points are not delayed (iOS `lastCacheLine` starts at `.distantPast`; Android `reportedAt` is
set when the session begins), so a first record is within a heartbeat of the first commit. A last
record can follow the last commit: the previous record bounds it at 5.4 s (iPhone, cold) and 5.3 s
(warm), and 10.0 s / 10.1 s for Android's last two records, tightened by Android's own native
samples to 2.0 s (cold: the stored total was still below its final value at 06:18:17.98, final at the
06:18:19.99 record) and 6.0 s (warm: still below at 06:23:06.41, final at the 06:23:12.43 record).
That lag is as large as or larger than the 3.1 s and 1.5 s remainders, so the remainders are **not**
a precision claim and the windows' lengths carry the same slack. What the table does show is that
the run's non-compute time lies between the iPhone's data channel opening and Android's last cache
record, with no large interval outside them.

**What the front interval contains is not measured, but part of it is pinned down.** Its end is the
first iPhone record, 330,612,736 B in the cold run, and a file is committed only after it has been
received whole. That size is exactly a Q8_0 [151,936 x 2,048] tensor (151,936 x 2,048 x 34/32), the
shape of Qwen2.5-3B's token embedding (the `CPU_Mapped` buffer above is the same 315.30 MiB); I did
not check tensor names. Receiving it is therefore inside the front interval. At the iPhone's rate
over the rest of the window, 6.09 MB/s (969,277,440 B over 159.1 s), that is about 54 s of the
93.8 s, **if** the first file moved at the later rate. **The 8.2 MB/s I first wrote for the iPhone
counted that first file's bytes against a window that starts after it arrived**; the like-for-like
rates are 6.09 MB/s (iPhone) and 6.18 MB/s (Android, 1,364,230,144 B over 220.6 s), so the two
phones ran at nearly the same speed. The laptop's own 546.83 MiB context is a much weaker candidate
than I first wrote: at the 134 MiB/s the checksum reads the same file (F45) it is about 4 s,
which is arithmetic with a different access pattern and not a measurement. That leaves roughly 40 s
of the cold front interval unexplained. The laptop's cache counters were zero in both runs, so
nothing in the cache shortens that segment. This is an additive fit across four logs. It is the
reason F45's "20-32% unattributed" should now read "located, partly explained". The warm front
interval (30.6 s) was not decomposed.

**5. What overlapping the phones could save is bounded far more loosely than first stated.** In
session this was put at about 159 s cold and 27 s warm, the smaller phone window in each run. Those
are upper bounds that assume the two phones' paths are independent, and three things cap them. (a)
No run has had two phones transferring at once, so whether the laptop's single Wi-Fi link shares or
adds bandwidth is unknown; sequentially the phones ran at 6.18 MB/s (Android) and 6.09 MB/s (iPhone).
(b) The loader's per-tensor read of the mmapped file and its `fnv_hash` stay on one thread however
the sends are dispatched. (c) For the cacheable weights (above 1 MiB; 85 files on Android, `warm/android-log.json` line 168) a
warm hit sends no data and its cost is the blocking hash round trip (`:730`, `:963`), which
switching to `set_tensor_async` does not remove. Tensors at or below 1 MiB, which are most of what
the warm phones still received (about 33 MiB), would stop blocking, and async dispatch could overlap
serialising and hashing with sends, so the warm gain from async alone is **not zero**; how much of
the warm cost is hash round trips and how much is sub-threshold sends was not measured. Making the
hash check itself non-blocking needs a continuation (the response decides whether to send data) and
is the change upstream marked TODO. **The "right" fix described in session, async upload plus a
per-endpoint `synchronize`, would therefore not by itself remove the per-cacheable-tensor round
trip, and the warm gain it would deliver is unknown.**

**Verified:** `git -C .deps/llama-split show 4da6337:<path> | grep -n` for every `file:line` above
(`ggml-rpc.cpp`, `llama-model-loader.cpp`, `llama-model-loader.h`, `llama-model.cpp`); the two patch
files for the absence of any `send`/`send_async` change; `docs/evidence/physical-f45-logging/
{cold,warm}/split.log` for `load_mode = mmap` (`:263`) and for the buffer-type names and
`model buffer size` lines (546.83 / 1252.73 / 1328.03 MiB identify laptop / iPhone / Android; the
names are `RPC0[127.0.0.1:<port>]`); `{cold,warm}/events.jsonl` for join order; the phones' logs for
the channel-open, first-commit and last-commit timestamps in the table.

**Not verified:**
- **Nothing was run.** No experiment loads two phones concurrently, so every saving above is an
  estimate from reading and from two sequential runs.
- **Whether the links are independent** (one laptop NIC and access point), and what concurrent
  transfer would sum to. This is the single most decisive unknown for the cold path.
- **What the front interval is made of.** The laptop's own load time is unmeasured, and its cost on
  a 4 GB machine with 89.2 MiB free at the floor (F45) may be disk or page-cache bound; that is a
  guess, not a finding.
- **The port-order mechanism is a fit on two runs.** It predicts that joining Android first flips the
  order, and that a wrap of the ephemeral range or ports of different digit counts would too. Neither
  was tested, and how Windows hands out ephemeral ports was not checked.
- **Safety of an async loader.** I did not verify that no caller relies on `ggml_backend_tensor_set`
  being synchronous. The mapping-lifetime concern is covered for the data itself, since
  `serialize_set_tensor` copies the payload, but not for anything else a queued send might reference.
- **The iPhone's cacheable-file count** is not recorded (Android's is 85, `warm/android-log.json`
  line 168), so no per-tensor time is given for the iPhone.
- **Our own patches' behaviour at these call sites** was checked by the absence of changed `send`
  lines and by the `HASH_THRESHOLD` change (`llama-cache.patch:23-26`), not by reading the patched
  `set_tensor` paths line by line.
- **Whether the first iPhone record is one file.** The size matches one tensor exactly and later
  records are 24-52 MB, but the log does not name files, so "one 330 MB tensor" is an inference.
- **The 54 s and 4 s figures** are rate arithmetic (the iPhone's later rate; the checksum's disk
  rate), not measurements of the first transfer or of the laptop's load.

**Consequence:** the sequential loading is upstream structure, not something the coordinator does, so
it cannot be fixed from the kit. The primitives for overlap already exist in `ggml-rpc` and are
unused by the loader, which makes this an upstream contribution rather than a private patch, but it
is a larger change than "call the async function": both the data send and the hash check must stop
blocking, and under mmap the loader needs its own path. The next measurement worth making is cheap
and decides whether to try: push to both phones at once, outside llama.cpp, and see whether their
rates add. Independently, F45's blind spot is now concrete. A phase marker at the first phone commit
would have produced the table in item 4 without reconstructing it by hand from four logs, and the
coordinator can derive it from the workers' heartbeat cache counters. That also fixes the slack
above: the relay sees counters every 0.25-0.5 s, where the phones' own lines are coalesced to 5-10 s.

## F47 — On loopback the nodes are uploaded to in endpoint-name order, not join order, in 4 of 4 cold runs and one warm run; F46's ordering mechanism survived a case the physical runs could not test

F46 explained the sequential loading from source and predicted the order from a `strcmp` on
`"RPC0[127.0.0.1:<port>]"`. The physical runs could not test it: their ports ascended with join order
(F46 part 3), so name order and join order gave the same answer. This change adds child spans to
`split_generation` (`upload:<node>`, `cache:<node>`, from the relay's byte counters and the workers'
cache counters sampled every 0.1 s), and loopback is the place where the two orders can come apart,
because the kernel hands out ephemeral ports at random.

Five real-model loopback runs on the 16-token proof model (`models/split-proof.gguf`, runtime rebuilt
at the same commit so the mixed-build gate passed), each PASS, joins always `laptop, android,
iphone`:

| run | endpoints sorted by string | observed order of the upload windows |
|---|---|---|
| 1 | iphone, android, laptop | iphone, android, laptop |
| 2 | iphone, laptop, android | iphone, laptop, android |
| 3 | iphone, laptop, android | iphone, laptop, android |
| 4 (cold cache) | laptop, iphone, android | laptop, iphone, android |
| 5 (warm cache) | iphone, laptop, android | iphone, laptop, android |

Three different orders appear and none is the join order, so the order follows the endpoint string and
not the join sequence, the probe's device index (laptop is `RPC0`, android `RPC1`, iphone `RPC2` in
every run) or buffer size. In runs 1-4 the windows do not overlap (pairwise overlap 0, 0 and 0.1 ms computed for runs 1-3; run 4 read off its start and end times),
which is F45's "strictly one after the other" reproduced on loopback with the new spans. Run 5 is a
warm run whose upload windows are mostly compute traffic (see below), so I count it as agreeing but
do not lean on it.

**What changed in the instrumentation because of running it.** The first version took a node's upload
window as its counter's first to last change. On loopback all three nodes "began" in the same sample
and "ended" with the run: the relay counter also counts the handshake and the small per-token traffic,
so first and last change span the connection's life. The window is now 1% to 99% of the node's
eventual total. A test pins this (`test_the_window_is_the_bulk_of_the_transfer_not_the_connections_life`)
and fails when the thresholds are set to 0% and 100%.

**Verified:** `python3 scripts/test_split_cluster.py` (66 tests); negative controls: summing children
into `measured_ms` fails two tests, reading `bytes[1]` instead of `bytes[0]` fails the mapping test, and
a 0%/100% window fails the bulk-window test. Five loopback runs as tabled, `report.json` and
`events.jsonl` in each; the order was read from `report.json` span start times against the endpoints
in `split.log`. `cache:*` spans appeared in the cold and warm cache runs with the expected `stored` and
`hit` bytes (laptop / iphone / android: 45.6 / 206.0 / 109.2 MB stored cold, the same bytes as hits warm),
and after the review round below each span's totals equal the report's per-worker cache delta exactly.
On the proof model the warm `cache:*` spans are nearly all one step (`first_step_share` 0.97-1.0, zero-length
for two of three nodes): the counter jumps whole tensors between heartbeats, so a small model's warm cache
span says when the work *finished* and little else. A 3B warm run advances over many heartbeats (F45 logged six
cache lines per phone), where the span is informative.

**Review round (Codex, five P2s, all correct).** The cache counters advance only after a whole tensor is hashed,
read and installed (`llama-cache.patch`, `sc_cache_hit.fetch_add(size)` after the read), so the first sample
over 1% is a completion; spans now carry `first_step` and `first_step_share`. The sampler was cancelled before
`settle_counters`, so the last heartbeat could miss the cache spans; it now runs through the settle and a
report arriving after the probe returned is clamped to the probe's return. Children were written with
`ok: true` even when the run failed mid-transfer; they are `ok: false` then. Event lines were stamped when
written, not when observed; they now carry `began_ts` and `ended_ts`. And `resolution_ms` for cache was the
100 ms poll rather than the 250-500 ms heartbeat; cache is now sampled on new snapshots and stamped with
their arrival.

**Not verified:**
- **Five runs, three orders.** Three nodes have six possible orders and three of them appeared. That
  is strong against "join order" and "device index", but it is five draws of a port allocator, not a
  proof that the comparator is the cause. The F46 prediction that joining Android first
  flips the physical order is still untested.
- **Loopback is not the physical link.** It says which node goes when, not how fast: the loopback
  windows are 0.2-2.8 s, and nothing here bears on whether the phones' Wi-Fi links are independent.
- **The 3B model was not run.** The proof model's windows are short against the 0.1 s sampling.
- **Physical runs have not used the spans.** On a phone the relay's counter runs ahead of the worker
  (it counts what the socket accepted), so `upload:*` edges lead the phones' own cache lines.
- **The failure path was run once on the previous commit** (`--kill-worker android`: children `ok: false`, report
  written), not again after the review round's restructure, which only moved when the children are added.
- **A warm run's `upload:*` window is not the weights.** The total is small and compute traffic is a
  large share of it; `cache:*` is the span to read.

**Consequence:** the next physical run will report, for the first time, when each node's upload began
and ended inside `split_generation`, from the coordinator's own clock and at 0.1 s instead of the
phones' 5-10 s coalesced lines. That should answer what is left of F46's ~40 s unexplained front
interval, and give the first like-for-like per-node rate without reconstructing it from four logs.


## F48 — The spans ran on the physical devices and agree with the phones' own logs; the warm run's 140 s is 98 s of one-at-a-time loading, 21 s of it the laptop's own uncached weights, then 42 s in which no phone computes for the first 29; F46's estimate of the laptop's load was wrong by five times

The first physical runs on the F47 build (`docs/evidence/physical-f48-spans/`): two back-to-back runs of
the 3B capacity test. Run 2's report shows all five components on `eec404d`; for run 1 only the two phone apps
report it (in their own logs), and the laptop's side is the same kit but has no report to show it. **Run 1 (cold) has no laptop report** — the operator did
not save it — so the cold numbers below come from the two phones' logs only and are marked as such. Run 2
(warm) is complete and has the new spans. Everything is one run of one prompt per condition.

**1. The warm run, from the report.** `split_generation` is 139,985 ms. The segments tile it exactly
(sum 139,985 ms), times from the start of `split_generation`:

| from | to | what | length |
|---|---:|---|---:|
| 0.00 s | 4.66 s | probe starts, before the first bulk bytes | 4.66 s |
| 4.66 s | 25.81 s | **the laptop's own weights**, 573.9 MB through the relay to its local worker (27.1 MB/s) | 21.16 s |
| 25.81 s | 60.69 s | the iPhone loads 1,299,890,176 B from its cache (to the `cache:iphone` end) | 34.88 s |
| 60.69 s | 98.27 s | the Android loads 1,373,143,040 B from its cache (to the `cache:android` end) | 37.58 s |
| 98.27 s | 139.99 s | prefill 28.95 s, decode 11.46 s, 1.31 s other | 41.72 s |

Loading is 98.3 s (70%) and prefill plus decode 40.4 s (29%). The gaps between windows are 3.0 s (laptop end
to the iPhone's first completed tensor) and 0.6 s. The laptop upload and the two cache windows do not overlap. The order is laptop,
iPhone, Android, which is also the join order and the ascending order of the ports (55700, 55714, 55721), so
this run cannot separate F46's endpoint-name mechanism from join order; F47's loopback runs are what do.
Over each phone's whole phase (from the previous node's end) the iPhone loaded at 37.3 MB/s and the Android at
36.5 MB/s, both from their cached files on local flash, not from Wi-Fi: the phones received only 14.4 MB and
20.2 MB in this run. (An earlier draft divided the bytes by the `cache:*` span alone, 40.8 and 37.1 MB/s; that
overstates the iPhone because its span starts only when its first 335 MB step had already completed. Timing
only the bytes after the first step gives 30.3 MB/s for the iPhone and 36.5 for the Android.)

**2. The spans agree with the phones' own logs.** `cache:iphone` is 31,875 ms; the iPhone's first to last
cache-hit record is 31,879 ms. Against the coordinator's `began_ts` and `ended_ts` the phone's records are
0.875 s and 0.871 s later, a constant, consistent with the 0.83 s laptop-ahead offset F45 measured for this
phone. The Android's coarser (10 s) records are 1.4 s and 4.5 s later than the coordinator's edges, inside
their own coalescing. The laptop worker's allocated bytes step up at `SC_STATS` lines 530-532, which is
the compute-buffer allocation when loading ends; at the nominal cadence that is within about 0.4 s of
`cache:android`'s end. The spans' own `resolution_ms` is 1.6-2.0 s, not 0.1 s: the sampler's longest gap,
once 1.6 s on this loaded laptop, while `loop_stalls` stayed at 0.

**3. The first graph finishes 29 s after the last weight, and the phones are downstream of it.** The laptop
worker's `graph_calls` first becomes 1 at line 639, about 127.5 s into `split_generation`, 29 s after loading
ended at 98.3 s. That counter increments when a graph **finishes**, not when it starts
(`llama-budget.patch`: `sc_calls.fetch_add(1)` after `ggml_backend_graph_compute` returns), and the phones'
counters work the same way, so zero on a phone does not by itself mean idle: during a phone's first graph it
reads 0 until that graph is done. What does bound the phones is the pipeline order. The laptop holds layers 0-6
(`split.log`: `layer 0..6 assigned to device RPC0`, the laptop's 768 MiB budget), the phones hold layers 7 and up, and the
phones' inputs are the laptop's outputs, so no phone can start its first graph before the laptop's first graph
has finished. The phones' samples are consistent with that: the Android reads 0 at 14:45:11.2 (11 at 14:45:21.2) and
the iPhone's count is still its run-1 total of 16 at 14:45:09.0 (27 at 14:45:19.3), against the last weight
landing at 14:44:42.6 on the laptop clock. So the 28.9 s `prefill_ms` is **almost all before any phone's first
graph can have started**, and it is one of two things this data cannot tell apart: the probe not yet having
sent the first graph to the laptop, or the laptop's own first graph running that long (for example paging).
Once graphs are running, a decode step takes 0.77 s across all three devices (16 calls in 11.5 s). A 5-token
prefill at that per-token rate would be about 4 s, so at least 25 s of the 28.9 s is above the steady-state rate;
whether that excess is waiting or slow computing is **not** established. That prefill is twice F45's (14.0 s warm,
15.3 s cold) and F43's (12.4 s, 11.3 s). The cold run's own tail agrees with the smaller figure: from the
Android's last cache record to its tunnel closing is 24.6 s, at most 30.6 s with the 10 s coalescing, and decode
is about 12 s, so the cold prefill was about 12-18 s.

**4. The cold run, from the phone logs only.** The iPhone's data channel opened at 14:32:01.9 and its first
stored tensor was recorded at 14:33:31.8: **90.0 s**, against 24.9 s for the same interval in the warm run.
The extra 65.1 s is the time the cold run took beyond the warm run before its first tensor was recorded, which
includes the first 330,612,736 B tensor crossing Wi-Fi and being written to the cache; it is **not** a Wi-Fi rate,
because the warm interval it is subtracted from ends in a different operation (a read, a hash and a second read
of the cached file, `llama-cache.patch`). After it the iPhone stored the remaining 969,277,440 B over 170.0 s
(5.70 MB/s), then the Android stored 1,364,230,144 B over 220.7 s (6.18 MB/s), with 1.8-2.1 s between them;
those are store rates, receive plus cache write, not network throughput. Whole-run lengths agree with F45: the iPhone channel was open
505.3 s, F45's `split_generation` 504.1 s.

**5. What this does to F45 and F46.**
- **F46's weak-candidate call on the laptop's load was wrong.** F46 put the laptop's 546.83 MiB context at "about
  4 s" from the checksum's disk rate and called it a much weaker candidate than the first iPhone tensor. It is
  **21.2 s**, because the laptop's weights are not read from disk into its worker: they go through the same
  TLS relay as the phones' (27 MB/s), and the laptop worker runs with `cache=off` (banner in
  `laptop-worker.log`; its cache counters are 0), so all 573.9 MB are re-sent every run.
- The cold front interval F46 left as "~54 s the first tensor, ~40 s unexplained" is now about 25 s (the
  warm-run equivalent: probe start plus the laptop's load) and about 65 s more (receiving and caching the first
  tensor, which F46 put at about 54 s from a rate later in the window; the 11 s difference is not resolved,
  because the cold and warm endpoints are different operations).
- **F45's "compute" mixes two things.** F45 counts prefill plus decode as compute (27.5 s cold, 5.5% of the
  cold path). Decode, 16 tokens at about 0.77 s, is steady-state compute. The prefill's excess over that rate
  (about 8-14 s cold, 25 s or more in this warm run) is time before any phone can have started, of a kind this
  data cannot name; it is not shown to be compute and not shown to be waiting.

**Verified:** `docs/evidence/physical-f48-spans/warm/report.json` (phases, children, `generation`, `build`,
`workers`), `events.jsonl` (the `began_ts` / `ended_ts` of each child), both phones' logs (cache records,
`channel_open` / `channel_closed`, `tunnel_end`, native and telemetry samples), `laptop-worker.log` (the
`SC_STATS` lines and the `cache=off` banner), `split.log` (KV and layer sizes, `sched_reserve`),
`native/split/llama-budget.patch` (where `graph_calls` increments); every figure above was recomputed
from those files with `python3 -I`, and the segment table sums to `split_generation`. The report and all 789 JSON
log lines parse.

**Not verified:**
- **Run 1 has no laptop report.** The cold figures rest on the phones' coalesced logs (5 s on the iPhone, 10 s on
  the Android), their clocks, and the F45 clock offsets; the cold prefill range is a bracket, not a
  measurement.
- **Whether the prefill gap is waiting or computing, why it exists, and why it doubled.** The first graph
  finishing 29 s after loading is measured; whether the probe sat idle for that time or the laptop's first
  graph ran that long is not, because `graph_calls` counts completions and nothing here is stamped at graph
  start. Why it exists is not either. The leading candidate is paging on a 4 GB laptop that read the whole 3.6 GB
  model to hash it while holding a 547 MiB worker buffer (minimum free RAM 197 MiB), but nothing here
  tests it. It is one run against F43's and F45's single runs of 11-15 s.
- **The `SC_STATS` times are inferred.** The lines have no timestamps; I assumed an even cadence from the line
  count (691 lines over the run) anchored on the laptop's join time, so lines 530-532 and 639 are good to
  about a second.
- **Whether the laptop's slow load is the relay or something else.** 27 MB/s is the relay's measured
  throughput to a local worker on this laptop; I did not separate TLS cost, the Python relay's copying,
  and the worker's own set-tensor from it.
- **Whether concurrency would help.** Still no run has had the two phones loading at once. Their warm loads
  are on separate flash and almost no network, which is why overlapping them would not contend for Wi-Fi,
  but that is inference.
- **The endpoint-name ordering is still unseparated physically**, as above.
- **Single runs.** One cold and one warm run; no variance is known.

**Consequence:** the warm path now has a measured list of what costs time, in order: the phones'
cached loads (34.9 s and 37.6 s, sequential only because of the loader, F46), the prefill before the first graph finishes (29 s,
unexplained, and not shown to be waiting rather than computing), the laptop's own weights (21 s, avoidable by caching them or skipping the relay), and
decode (about 12 s). Three things follow. (1) The laptop's weights are the cheapest saving still on the table, worth up to 21 s a run, cold
and warm, and how it is done changes how much: a cache hit would still pay hashing (the phones' hits run at
about 36-37 MB/s over their whole phase, which would be about 15-16 s for 574 MB), while handing the worker the file directly would cost
about a disk read (about 4 s at the checksum's rate), both unmeasured. (2) The prefill needs its own instrument before anyone optimises it, and it needs a graph-**start** stamp, which
no counter here provides: timestamps on the `SC_STATS` lines plus a "graph started" mark in the worker
would say whether the 29 s is the probe not yet sending or the laptop's graph running, and the probe's
per-phase timing would say what it is doing. (3) The case for the upstream
non-blocking hash check (F46) is stronger than it was: the two phones' warm loads are 72.5 s of the run,
on independent flash, and overlapping them would save up to the smaller, 34.9 s, less whatever of the laptop's own hashing of the
same bytes cannot overlap.

## F49 — On loopback the split runs unchanged with 4 to 15 RPC endpoints and tokens equal to the reference (16 aborts); tensor split also runs with equal tokens but needs about 146 round trips a token per link instead of 1 and is 2.1-2.8x slower with no network at all; neither has run on a physical device

The operator asked three things before more device work: how to connect more than three devices (two of one kind), why the split shares layers and not compute, and what tensor parallelism over RPC would take. Six
read-only workers (`linux-backend` twice, `linux-developer`, `windows-backend`, `android-backend`, `ios-backend`) audited the code and ran loopback experiments in scratch directories; nothing in the repository was changed.
Their results were not all recorded as the workers reported them. This finding says, for each claim, whether **[re-run]** I repeated it myself on a clean container, **[worker]** a worker measured it and I did not
repeat it, or **[read]** it is a reading of source. Raw files, the scratch probes as diffs against `native/split/probe.cpp`, the harnesses and the analysis script are in
`docs/evidence/f49-endpoints-and-tensor/`. Everything here is Linux x86-64 loopback on a 4-core container with no Wi-Fi, no TLS relay and no phone.

**1. The native split is not limited to three endpoints; the limit is 15.**
- **[read]** The only native line that stops it is `native/split/probe.cpp:31`, `endpoints.size() <= 3`. Nothing else in `native/split/` is keyed to a count or a node name; the budget and cache counters are
  process-global, one worker per process.
- **[re-run]** With that limit raised to 16 in a scratch copy of the probe (`tools/probe-f49.diff`, built by `tools/build_probes.sh`; it also pads `shares`, see section 2) and the unmodified `sc-rpc-worker` and `models/split-proof.gguf`, 4, 6 and 15 workers each produced the 16
  tokens of the single-process reference, and every endpoint received layers (25 placement slots: 24 layers and the output slot). 16 workers aborted at
  `ggml/src/ggml-backend.cpp:1856`, `GGML_ASSERT(n_backends <= GGML_SCHED_MAX_BACKENDS)` (`GGML_SCHED_MAX_BACKENDS` is 16 at `:764`). The client's own CPU backend takes one of the 16 slots, so the ceiling is **15 RPC
  endpoints**. `GGML_RPC_MAX_SERVERS 16` in `ggml-rpc.h` is not the binding limit.
- **[worker]** 5, 8 and 12 workers also matched; a 57-token prompt with 96 generated tokens matched at 3, 4, 5 and 6; a 212-token prompt matched at 6; 12 back-to-back 6-worker runs all exited 0 with equal tokens.
- **[re-run]** Qwen2.5-3B Q8_0 across **six** workers (budgets 768/2048/1536/768/2048/1536) gave tokens equal to `native/split/reference-capacity.json`. Placement slots per endpoint were
  4/8/7/3/9/6 (the last includes the output slot). Peak RPC allocations were 326.3, 640.8, 562.2, 247.7, 719.4 and 748.2 MiB, each inside its budget, and every worker made 16 graph calls. Wall time was 32.6 s with the model file already
  in the page cache. The worker's first run took 295 s, mostly the cold read of the file, and had the same tokens, placement and peaks (its last `SC_STATS` line showed 15 graph calls on the final worker, which did not recur).
- **Harness lesson, repeated.** Piping the harness through `head` killed it before its cleanup and leaked worker processes. The worker found this, and my first re-run hit it too: later runs silently reused earlier
  workers, because the readiness check accepts whatever is listening on the port. The numbers above are from clean re-runs with no pipe and zero workers before and after. After review the harnesses refuse to start when a
  port is already taken and fail when a worker dies at start (`tools/run_n.sh`, `tools/runp.sh`). The first runs, made with the first probe and the first proxy, are kept in `unpadded_first_runs/` and agree with these.
- **Upstream issue ggml-org/llama.cpp#28487** (F32: RPC deadlock with 3+ endpoints on the CPU backend) could not be read; the container gets HTTP 403 for that repository. No run above hung, and the pinned source
  shows the structure the issue describes (one dispatcher thread and queue per endpoint, blocking sends, a blocking hash-checked `set_tensor`) without showing a deadlock. This does **not** refute the report:
  these runs were short, on a 4-core machine, probe straight to worker, no relay, no network.

**2. What else is fixed to three nodes (all outside `native/split`) [read, spot-checked by me].**
`scripts/split_cluster.py:32` (`NODES`), `:85` (`zip(NODES, budgets)`, which silently truncates), `:494` and `:499` (the proof gate indexes `workers['android']` and `workers['iphone']`), `:574`
(`len(relay.nodes) < 3`), `:629-630` (probe endpoint and share order), `:693` and `:703` (`--budgets nargs=3`), `:704` (`--kill-worker choices`); `scripts/split_launcher.py:200` and `:229` (two fixed phone
panels) and no `cache_dir` anywhere in it, which is why the laptop's own worker runs uncached (F48); `Apps/AndroidWorker/.../WorkerSession.java:44` and `:78` (the literal `"android"`);
`Apps/ComputeWorker/Sources/WorkerModel.swift:294` and `:336` (the literal `"iphone"`). The pairing payload already carries `node`, `token` and `budget_mib`, each phone already has its own QR, and
`run_log.py` and `build_stamp.py` take node names as data, so the wire protocol is not the blocker. The phone apps take the budget from the payload; only the node name is hard-coded. The node name on the
iOS app also acts as a wrong-QR guard, which a generalisation has to replace.
One latent defect, **[read]** with a control **[re-run]**: when `params.tensor_split` is set, `llama_model` copies `llama_max_devices()` floats from it (`src/llama-model.cpp:1278`, 16 at `src/llama.cpp:86`), and
the repository probe, like the first scratch probes, passes a vector of only N floats: a read past its end. I ran no sanitizer. The scratch probe pads `shares` to 16 with zeros (`pad_shares`, default true; `false`
reproduces the repository probe) and I ran both: at three workers on 0.5B, tokens equal and peak allocations byte-identical either way (59,005,184 / 133,527,296 / 257,146,368 B, F37's figures); 3B tensor mode, padded
versus unpadded, equal tokens, 1.03 against 1.10 s a token, per-token bytes within 1%. So it was benign in every case run, but it is undefined behaviour, and `probe.cpp` itself is unchanged here.

**3. Tensor split runs over our RPC workers, within our budgets, with equal tokens.**
- **[re-run]** `LLAMA_SPLIT_MODE_TENSOR` with flash attention forced (`tools/probe-f49.diff`), three `sc-rpc-worker` processes, shares and budgets 768/2048/1536. Tokens equal the reference for 0.5B and for 3B
  Q8_0. Whole-decode time per token (16 tokens), layer versus tensor: **0.5B 0.19 s versus 0.54 s (2.8x); 3B 0.50 s versus 1.03 s (2.1x)**. Over a steady 13-step window the 3B figures were 0.47 s and 1.07 s (the first, unpadded pair of runs gave 0.20/0.53 and 0.48/1.02).
  The worker reported about 2.0 s for tensor against F43's 0.44 s for layer (4.5x), on a box shared with other agents' processes; mine are a same-session pair on a quiet container. Single runs; ratios are noisy.
- **[re-run, counting proxy, 3B, steady decode window, per token]**

  | | layer split | tensor split |
  |---|---|---|
  | client to worker, link 1 / 2 / 3 | 0.011 / 0.011 / 0.010 MB | **42.4 / 28.9 / 16.2 MB** |
  | worker to client, link 1 / 2 / 3 | 0.008 / 0.008 / **0.608** MB | 1.28 / 0.87 / 0.80 MB |
  | direction switches per connection (a round trip is two) | 2.0 / 1.9 / 1.9 | **289 / 145 / 145** |

  So layer split costs about one blocking exchange per link per token; tensor split about 145, 73 and 73. The worker counted **73 all-reduces per token** on 3B (36 layers x 2 plus one) and 292 cross-device
  copies **[worker, `GGML_META_DEBUG`]**. The resolution is the proxy's 0.1 s sampling. After review the proxy counts direction switches per TCP connection; the first version kept one last-direction for all connections together. In the decode window the two counts are identical (289, 145 and 145 either way), so only one connection carries decode traffic, and over a whole run they differ by about the number of connections. The first, all-connections numbers (290/146/146) are in `unpadded_first_runs/`.
- **The logits dominate layer split's traffic.** 0.608 MB per token on the last link is 151,936 x 4 B: the output layer sits on the **last** endpoint and returns F32 logits every token. The activation
  copies are about 8 KB (2048 x 4 B), consistent with F32 at hidden width 2048 (inferred from size, not read from the wire format). Earlier writing that called per-token transfer "16 KiB" left the logits out.
- **Why it is slow [read].** `ggml_backend_rpc_buffer_cpy_tensor` returns false when source and destination are on different servers (`ggml-rpc.cpp:775-777`), so `ggml_backend_tensor_copy` does a get to the
  host and a set (`ggml-backend.cpp:499-509`); `ggml_backend_rpc_get_proc_address` returns only `add_server` and `start_server` (`ggml-rpc.cpp:2405-2412`), so the meta backend has no RPC all-reduce and uses its
  generic fallback. In our star topology a copy between two phones is phone, relay, probe, relay, phone. That the ~85 MB per token beyond the activations is RPC graph descriptors is **inferred** from the byte
  accounting and the code, not instrumented.
- **[worker] Emulated link.** A scratch proxy with 0.5 ms one-way and 216 Mbit/s to the laptop and 2.5 ms and 48 Mbit/s to each phone (F45/F48 rates): layer decode 0.55-0.62 s a token (whole loop 1.06-1.17 s
  against 0.77 s physical, so the emulation is pessimistic by about 1.5x), **tensor 6.4-6.6 s a token, 5.6-11x slower**; prefill 8.65 s against 1.24 s. The proxy is symmetric, with no TLS framing, loss or jitter,
  and the tensor runs produced a correct 4-token prefix, not 16. I did not repeat this.
- **[worker] Other tensor-mode measurements.** Peaks 654.6/1464.5/1140.6 MiB (3,259.7 total, against F43's 3,209.1), nothing refused; every device carries a full 37.6 MiB compute buffer, so the laptop's grows from 11.8;
  the weight cache is only partly effective (3,495 MB sent cold, 1,279 MB warm, -63%, against -98.7% for layer split) because row-split pieces fall under the 1 MiB hash threshold; attention follows the shares
  only to a granularity of one KV head (3B has 2 KV heads, so one device idles per layer). Qwen2 is not excluded by `llm_arch_supports_sm_tensor`.
- **[worker, secondhand] Upstream master** reportedly adds an RPC all-reduce that works for exactly 2 ranks and needs servers to reach each other directly. Neither holds for us. Read from raw.githubusercontent
  by the worker; not built or tested.

**4. A lever that is not tensor mode [worker].** The probe is single-sequence. A scratch batched probe (timing only, repeated last prompt token, not generation quality) on the same emulated link and layer
split gave 0.95, 2.3 and 2.4 tokens/s aggregate at 1, 8 and 32 sequences. It raises throughput only when several independent generations are wanted and does not shorten one answer. The ceiling is the
608 KB of logits per sequence over the last worker's link.

**5. The Android phone reports 3,472 MiB, not 8 GB [re-run, parsed from the four committed Android logs].** `total_mib` is 3,472 in every `mem` row of `physical-f45-logging` and `physical-f48-spans` (device
`motorola moto g 5G - 2024`, Android 15). `avail_mib` at app and session start ranged 968-1,398 MiB. During the 3B runs it fell to 282 MiB (F45) and 439 MiB (F48) with resident size peaking at 1,173 and 1,050 MiB;
`low` was never set. The 2,048 MiB budget is 59% of the visible figure. Installed RAM is not established (the figure excludes memory the OS reserves; I did not look up the model's variants), so "8 GB Android
phone" in `CLAUDE.md` is the operator's statement, not a measurement. The Android code passes the literal `2` as every phone worker's compute-thread count (`worker-jni.cpp:11`; logged as `threads: 2` in `native_listener_start`), and the phone's core count is not recorded.

**Verified:**
- **[re-run]** The 4/6/15-endpoint matches, the 16-endpoint abort and its assert line, the 3B six-worker run (tokens, placement, peaks), tensor mode's equal tokens at 0.5B and 3B, the layer/tensor
  decode times on loopback, the per-token bytes and direction switches (`python3 -I docs/evidence/f49-endpoints-and-tensor/tools/analyze_decode_window.py <run dir>` reproduces the table), and the Android memory figures.
- **[read]** `ggml-backend.cpp:763-764,1856`; `ggml-rpc.cpp:775-777,2405-2412`; `ggml-backend.cpp:499-509`; `llama-model.cpp:1276-1279`; the hard-coded names in section 2.

**Not verified:**
- **Anything on a physical device or a real network.** No device has run more than three endpoints or tensor mode. Wi-Fi round-trip time has never been measured in this project; per-node compute time
  has never been measured either, which is what decides whether per-token time is compute or network.
- **Through the relay.** The endpoint runs bypassed the TLS relay and `split_cluster.py`; the relay's four-channel limit, `validate_proof` and the launcher were not exercised for N other than 3.
- **Mixed architectures.** Token equality across x86 and ARM devices at N above 3 is untested; F37 and F40 already flag near-tie drift as a risk.
- **Workers that receive no layers** (more endpoints than placement slots, or a tiny share). Derived from the placement code, not run.
- **Everything marked [worker]**, including the whole emulated-link comparison, the tensor-mode cache and allocation figures, the batched-sequence scaling and the upstream-master claim. The 4.5x loopback ratio the worker
  reported is not reproduced by my re-runs (2.1-2.8x); both are single runs on a shared container.
- Issue #28487 itself; any sanitizer run on the `tensor_split` read; any Metal, CUDA or Vulkan build.

**Consequence:** more devices add **memory, not speed** in this design: a token still passes through every stage in turn, and each extra stage adds a round trip, a hop through the laptop and a failure point.
Capacity scales as far as the budgets of the extra devices go, and 15 endpoints is the ceiling at this pin. **Tensor split is closed here as a measured negative on this topology**: it works and matches, and
costs two orders of magnitude more round trips because the RPC backend has no device-to-device path; only a change to RPC (not a configuration) could alter that. For several devices of one kind, the
native change is small (raise the cap to 15 and pad `shares` to 16) and the work is in the coordinator, launcher and the two phone apps, **Python first** per `docs/AGENT-OWNERSHIP.md`. Decisions the operator
has made for that design: remote PCs take ids `laptop-2`, `laptop-3` and so on and the coordinator's own worker stays `laptop`, with a `managed` flag in the roster telling them apart; a roster may omit the
coordinator's own worker; no abort-on-mixed-build option; an optional per-device layer weight that defaults to the memory budget and is not an automatic policy, because no per-device speed measurement exists to
choose it from. Phone budgets cannot be sized from device RAM today: the apps log it locally and the coordinator never receives it. Nothing here is implemented.

## F50 — No merged upstream change parallelizes loading across RPC endpoints; the closest candidates are a closed PR (#20062) that replaces the serial context loop F46 found and an open one (#26291) that parallelizes hashing, and the fast fork (Turboload) is CUDA-centric, on an older protocol and unchecked; none has run here, and where the phones' 36 s phases go is still unknown

The operator asked whether patches of a "Turboload" kind, parallel RPC loading, exist upstream or in forks, and later supplied the project. Method and its limits are in
`docs/evidence/f50-parallel-rpc-loading/README.md`: pages were read through a fetch tool that returns a small model's summary (**[fetched]**, secondhand); two PR diffs were downloaded and read by me
(**[read]**); source of the pinned tree was read or measured here (**[verified here]**). The container cannot read `github.com/ggml-org` or `raw.githubusercontent.com`. Searches are US-only.

**1. Upstream, as of 2026-10-15 [fetched].**

| Item | State | What it does |
|---|---|---|
| PR #20062, "parallel model loading across GPU contexts" | closed unmerged by its author on 2026-07-24 after maintainer feedback (`std::thread` portability, untestable flag combinations, nobody to maintain it) | `-pl/--parallel-load N` / `LLAMA_ARG_PARALLEL_LOAD`: one thread per backend context |
| PR #26291, "rpc: parallelize cached tensor hashing during model load" | open since 2026-07-29, ready since 08-08, rebased 09-19/20; no maintainer review visible | opt-in worker pool (`GGML_RPC_LOAD_THREADS`) that hashes large mmap-backed tensors concurrently; `set_tensor` transactions stay serialized; no protocol change. Authors report 1.5-2x on many-core hosts and 48% off a 318 GiB load |
| Issue #25890, "model load serializes read + hash + dispatch on one host core" | closed "not planned" by the stale bot on 09-13; a request to reopen on 09-20 has no reply | the report that led to #26291; also says the server-side cache walk stays on one core |
| Issue #16434, parallel loading across rpc-servers | closed by the stale bot 2025-11-19, nothing implemented | notes parallelism cannot help uncached loads, which are network-bound |
| Issue #10095, local model copy | closed 2025-03-28 as done by the `-c` hash cache (#12496) | the origin of the cache we already carry |
| PR #18626, "rpc: implement event and async backend APIs" | merged 2026-08-26 | one `rpc_dispatcher` thread per endpoint; no-reply commands |

**2. Turboload [fetched; the code itself mostly not seen].** `luxemque/turboload.llama.cpp` is an archive (README, `PARALLEL_RPC_LOADING.md`, `benchmarks/`); the code is six commits on the branch `parallel-rpc-loading` of `luxemque/llama.cpp` (five on
2026-04-24, one on 07-30; the commits list the author and Claude as contributors; the author says there will be no upstream PR; MIT).
- **Mechanism:** a new `RPC_CMD_SET_TENSOR_FROM_FILE` makes the worker `pread` its own copy of the GGUF (path and offsets from the head); a worker read pool of width 8 with an ack-sender thread; a head-side read pool; async dispatch with a receiver thread per endpoint; a mutex around `ggml_backend_tensor_set`; CUDA pinned staging (`cudaHostAlloc`) on the rpc-server. Six optional env vars.
- **Requirements:** patched rpc-servers (an old worker closes the socket on the unknown opcode), the model at the **same absolute path on every node**, `--no-mmap`, same build everywhere.
- **Result (the author's, one data point, no run count, no tests described):** 318 GB Kimi-K2.6 Q2 across three NVIDIA GB10 workers on 200 GbE with local NVMe, cold load 701 s to 66 s. The write-up's own table puts **pinned staging alone at 701 s to about 114 s**, and that part needs CUDA workers.
- **Base:** its header reads RPC protocol 4.1.0 and `GGML_OP_COUNT == 96`; ours is 7.0.0 and 101. The visible part of its `ggml-rpc.cpp` has its own `rpc_load_pipeline` and no `rpc_dispatcher`, so it appears to predate #18626 (merged 2026-08-26); its own base commit is not stated. About +1,650/-46 lines, in five files by the write-up and six by the compare page, mostly `ggml-rpc.cpp`.
- **Correctness, from the visible client code:** the response to a from-file read carries `result` and `bytes_read` and no hash; the async path counts bytes before any reply arrives and does not check short reads; the sender and the receiver share one socket on the stated assumption that no sync RPC is concurrent. A `LLAMA_RPC_MODEL_ROOT` path guard exists but is optional. The server side was not seen.

**3. What I checked on our pin (`4da6337`).**
- **[verified here]** None of `parallel_load`, `GGML_RPC_LOAD_THREADS` or `SET_TENSOR_FROM_FILE` exists in the pinned `src/`, `ggml/` or `common/`. The pin has the dispatcher (`ggml-rpc.cpp:422`, in the pin with our patches applied) and protocol 7.0.0 (`ggml-rpc.h:9-11`), and the loader still walks the contexts serially (`src/llama-model.cpp:1937-1938`, one `load_all_data` per context): this is F46's serial walk.
- **[read]** #20062's change is exactly that loop, replaced by `std::async` per context bounded by `LLAMA_ARG_PARALLEL_LOAD`, with the progress callback dropped on the parallel path and, in that version, parallel by default when there is more than one context. It touches five files and **does not apply** to the pin (`apply_check.txt`: `common/common.h`, `src/llama-model-loader.{cpp,h}`); a port would need the `load_tensors` hunk, a mutex around the mmap bookkeeping and an atomic progress counter.
- **[read, verified here]** #26291's diff is 8,272 bytes in two files (`src/llama-model-loader.cpp`, `tools/rpc/README.md`) and **applies cleanly** to the patched pin. It skips tensors at or below 10 MiB; our `llama-cache.patch` sets the hash threshold to 1 MiB. Measured on `models/split-capacity.gguf` (`tensor_size_bands.out`): of 3,127.6 MiB of weights excluding `token_embd` (315.3 MiB, kept on the host), **89.0% of bytes are in 109 tensors above 10 MiB, 9.8% in 72 tensors between 1 and 10 MiB, 1.3% below 1 MiB**. So the pool would cover 89% of the bytes the RPC endpoints receive; the rest keeps the serial path, which is correct. (My earlier estimate of 11% from the model's dimensions was close but not the measurement.)

**4. What each would do for us [reasoning; nothing measured].**
- **#20062-style (overlap the endpoints):** the warm run's iPhone and Android phases are 34.9 s and 37.6 s one after the other (F48), on separate flash, so overlap could save up to the smaller. The cold path is bounded by each phone's Wi-Fi at about 6 MB/s; overlap helps only if the two links are independent (unknown, F46) and the Python relay, a single thread at 27 MB/s to a local worker, keeps up.
- **#26291 (parallel hashing):** helps only as far as hashing is a large share of the 98 s, which is unmeasured, and the laptop has two cores shared with the relay and its worker.
- **Turboload's worker-side reads:** our hash cache is the equivalent and verifies every hit (F38). What differs is that in a warm run the laptop still reads and hashes every tensor before asking the phone. A saved per-tensor hash list on the laptop could skip that; this is **my idea, not Turboload's, and untested**. Its same-absolute-path rule does not fit phone app sandboxes, it has no integrity check, and `--no-mmap` is risky on a laptop whose free RAM bottomed at 89.2 MiB (F45; my inference).
- **CUDA staging and the pread pools** target hardware we do not use or limits we have not shown.
- **prima.cpp** (ICLR 2026) takes the other route: each device loads its own layers from a local file and prefetches in a ring, with no weight upload. It is a different system, not a patch.

**Verified:**
- **[verified here]** the pin's missing code, the dispatcher, the protocol version, the serial loop lines; the `git apply --check` results (`apply_check.txt`); the tensor size bands.
- **[read]** both PR diffs, in full for #26291 and in its main hunks for #20062.

**Not verified:**
- **Anything about the Turboload code beyond the first part of one file**, and every number in its write-up; I built and ran none of these patches, here or on a device.
- **Where the phones' 34.9 s and 37.6 s go**: hashing on the laptop, the phone's read and verify, the tunnel round trips, or the relay. Without that, no candidate can be ranked. The page summaries may also be wrong; I did not reread the issue threads beyond them.
- Whether concurrent `tensor_set` calls to different endpoints are safe with our two carried patches; whether the phones' links are independent.

**Consequence:** F46 called the loader "upstream structure and not fixable from the kit". That is true of configuration, but a small patch can change it: we already carry two, and #20062's `load_tensors` hunk is the right size. No merged upstream change does it, so it would be a third carried patch needing a port. Before porting anything, **measure inside the loader**. The planned instrumentation change (graph-start stamp, `SC_STATS` timestamps) should also record the laptop's hash time, the time of each tensor set, and each endpoint's busy intervals. The rule it sets: hashing a large share points to #26291; endpoint phases dominating with independent links points to a #20062-style port; neither points to the phones' own read and verify, which none of these touches. Nothing here is implemented.


## F51 — On loopback the 3B load is serial and 68-78% of it is the laptop waiting on the workers, not hashing; loading the endpoints at the same time cuts the full gate's split_generation by about 31% with equal tokens, and the change is now a third carried patch that ThreadSanitizer finds clean

F50 ended with a rule: measure inside the loader before porting anything. This finding is that measurement, the patch it pointed to, and its checks. Everything ran on this container (x86_64 Linux, 4 cores shared by every process) on loopback, with three workers at the real budgets (768, 2048, 1536 MiB), the phones' two with a hash cache, and the 3B Q8_0 model. Evidence is in `docs/evidence/f51-parallel-load/`.

**1. Where the load goes [measured].** A timer around the three steps of `ggml_backend_rpc_buffer_set_tensor` (the hash on the laptop, the hash-check round trip, the full send; `set-tensor-timing.diff`, applied only to a scratch build):

| | load wall | hashing on the laptop | hash-check round trip (the laptop waiting on the worker) | sending |
|---|---|---|---|---|
| warm | about 28 s | 4.4 s (16%) | 22.0 s (78%) | 1.2 s |
| cold | about 45 s | 4.4 s (10%) | 29.6 s (68%) | 9.7 s |

The per-call times sum to the load wall time within 5% in both, so the load is serial end to end, which is F46's mechanism seen from inside. Warm, the round trip is each worker reading its cached file and re-hashing it before replying (F38's check); cold, it is the wait behind earlier no-reply uploads queued on that endpoint's dispatcher (`ggml-rpc.cpp:469-518`: a `send` that expects a reply waits for everything queued before it). So #26291 (parallel client hashing) is bounded by about 4 s here, and F50's other candidate, overlapping the endpoints, is the one that applies.

**2. The change.** One thread per remote context in `llama_model_base::load_tensors`, with these guards, each from reading `load_all_data` (`src/llama-model-loader.cpp:1493-1790`): only when tensors come from the mmap (the file path shares one seek and read position); host-buffer contexts load first and serially (they update `mmaps_used` and the mlock state); `size_done` is atomic and the final unmap runs once (`unmapped.exchange(true)`); the progress callback is called by one thread at a time through a mutex wrapper with a shared cancel flag. The last guard exists because llama.cpp installs its own dot-printing callback whenever none is set (`src/llama.cpp:412-426`), so "no callback" is never true; my first version assumed it was, and `verify_parallel_load.py` failed on its marker line, which is how I found out. Each endpoint has its own dispatcher thread and queue, so `send` is safe from several threads even for one endpoint. Off with `SC_PARALLEL_LOAD=0`; `sc-split-probe` turns it on by default (`parallel_load` in its config, or an `SC_PARALLEL_LOAD` already in the environment, wins). It is `native/split/llama-parallel-load.patch`, third in `PATCHES`.

**3. What it does [measured, loopback].**

| Run (3B, 16 tokens, full coordinator gate, `PASS` against `pinned-reference` every time, text identical, no loop stalls) | split_generation |
|---|---|
| `SC_PARALLEL_LOAD=0` | 50.1 s, 48.0 s |
| default (parallel) | 34.3 s, 33.1 s |

About 31% less. The experiment version before the patch measured 47.6 s serial and 31.6 s parallel in the same gate, and 25-33 s against 12 s warm and 33-46 s against 17.5 s cold when the probe alone is timed. The three uploads, which started 6 to 19 s after one another, now start within a second of each other. The gain is below the 41-52% ceiling because three workers and the relay share four cores.

**4. The relay [measured; PR #48].** A single asyncio thread did TLS at about 140-146 MiB/s however many streams there were (a threaded bridge was not better with three), which matches F46's 27 MB/s on the slower laptop. Letting only the laptop's own worker skip TLS (`--plain-local laptop`, opt-in) gained about 5% (34.5/34.8 s to 33.1/32.5 s); skipping it for every worker, an upper bound only, gained about 22% (27.4/26.3 s).

**5. Checks on the patch.**
- `scripts/verify_parallel_load.py` runs the same three-worker split with the switch off and on and requires equal tokens and the log line `loading 3 remote contexts in parallel` only in the parallel run. It passes on the proof model with the normal build and with a ThreadSanitizer build of the same sources (no race report; a race would exit 66).
- Negative control: with `size_done` made a plain `size_t` in the ThreadSanitizer tree, the same run reports `data race` at `llama-model-loader.cpp:1750` and exits 66. The tool can see this class of race here, and the patch's atomic is what removes it.
- The three patches apply in order to a clean checkout of the pin and give the tree that was built.

**Verified:**
- `python3 scripts/verify_parallel_load.py --bin-dir /tmp/claude-0/sc-build/bin --model models/split-proof.gguf`: `VERIFIED parallel loading gives the same tokens as serial loading, and the switch is live`; the same with `--bin-dir /tmp/claude-0/sc-tsan/bin` under `TSAN_OPTIONS="halt_on_error=0 exitcode=66"`.
- The four gate reports in `docs/evidence/f51-parallel-load/gate-reports/` (`ser-1`, `ser-2`, `def-1`, `def-2`), each `PASS`, each with every component on one commit.
- `python3 scripts/test_split_cluster.py` 79 tests and `python3 scripts/test_split_launcher.py` 13 tests pass; `python3 scripts/validate-agents.py` passes.

**Not verified:**
- **Nothing ran on a physical device**, and the phones' own 35-38 s warm phases (F48) are not visible from loopback. Whether the two phones' Wi-Fi links are independent decides the cold gain on hardware and is still unknown (F46). Estimate only, no run behind it: F48's warm load was 98 s, made of 34.9 s (iPhone), 37.6 s (Android) and 21 s (laptop) one after the other; with independent links the load would approach the longest of them, about 38 s, a saving near 55 s of 140.
- **Android, iOS and Windows builds of the patch.** It is plain C++ (`std::async`, `std::mutex`, `getenv`; `_putenv_s` on Windows in the probe) and CI builds each, but only the Linux build has run here.
- **ThreadSanitizer saw the probe process on the 0.5B model only.** The 3B model under ThreadSanitizer and the workers' own processes were not examined (the patch does not change the worker). Other callers of `load_all_data` (`llama-cli`, `llama-server`) were not run.
- **Timings are two to four runs per condition on a machine whose cold runs varied (an earlier uninstrumented cold load took 70.9 s against 48.2 s instrumented, cause unknown).** The 31% is a rough figure. Hash-check round trips on the phones were not timed.
- **The worker's re-hash of every cache hit (F38)** is still 78% of the warm load on loopback and is untouched; parallel loading hides it behind the other endpoints but does not shorten the slowest one.

**Consequence:** Loading the endpoints at the same time is now part of the runtime and on by default in the probe, so F46's "not fixable from the kit" is settled the other way: a third carried patch fixes it. It adds a patch to carry across every pin bump (it touches `llama-model.cpp` and the loader), and `SC_PARALLEL_LOAD=0` is the switch back. The next costs, in order of what loopback shows: the slowest single endpoint (warm, the worker re-hashing its cache file on every hit), and then the relay (PR #48). The physical gain should be measured on the next device run before it is quoted: report `SC_PARALLEL_LOAD=0` against default on the same cache state.


### F51 addendum — CI built the patch on Linux, Windows, Android and both iOS targets, and ran `verify_parallel_load.py` on Linux and Windows; the physical gain is still unmeasured

On the pushed commit `1839960` (PR #48) all 14 checks passed. What that adds to F51's **Not verified** list, and what it leaves:

- **Now verified [CI logs, job 117259316762 and 117259316836]:** `desktop (ubuntu-24.04)` and `desktop (windows-latest)` each built the three patches and ran `python scripts/verify_parallel_load.py` on the 0.5B proof model, ending `VERIFIED parallel loading gives the same tokens as serial loading, and the switch is live` with the same eight token ids as here (Linux: serial 2.0 s, parallel 1.8 s; Windows: parallel 3.9 s). So `_putenv_s` in the probe and the `std::async` loader change compile and behave on MSVC. `android`, `ios (ios)` and `ios (ios-simulator)` built the patched runtime; the simulator job also runs the split.
- **Still not verified:** every other item in F51's list stands. In particular nothing ran on a physical device, whether the phones' links overlap is unknown, ThreadSanitizer saw only the probe on the 0.5B model, and the CI timings (about 2 s loads of a 0.5B model on a shared runner) say nothing about the 3B model's gain.

**Consequence:** the "builds on other platforms" caveat in F51 and in `CLAUDE.md` is closed; the physical measurement (`SC_PARALLEL_LOAD=0` against default on the same cache state) is the remaining step before the gain is quoted for the operator's devices.

## F52 — The speed-up plan's headline levers do not match F49's byte counts: logits are 92.7% of per-token traffic and activations 6.2%, so activation quantization saves about 3.5 ms where removing the logits return could save about 101 ms, and 10-20 tok/s is out of reach for the 3B Q8_0 split

A supplied plan ranked speculative decoding, expert parallelism, activation quantization over RPC and telemetry-driven re-balancing as the way to speed the split up. Seven research notes (`research_notes/ShareCompute speed improvement avenues/`) and a synthesis (`reports/ShareCompute speed improvement avenues.md`) tested it against F43-F51. What held up and what did not:

- **Bytes per token [F49, derived].** Layer split moves about 8,192 B per activation crossing (40,960 B over the five crossings) and 607,744 B of F32 logits (151,936 x 4) on the last link, 656 KB in total. At 48 Mbit/s that is 101.3 ms of logits against 4.7 ms of activations. Q8_0 on a 2048-wide F32 vector is 2,176 B and saves 3.45 ms; F16 saves 2.35 ms.
- **The network is not most of the time [derived].** Physical decode is 0.73 s (cold) and 0.85 s (warm) a token (F43); loopback is 0.44 s. The modelled network cost, about 118 ms with the F49 emulation's 11 ms of round trips (an assumption, never measured), explains 29-41% of that gap, and removing every network byte would give at most about +19%.
- **A ceiling for this model [derived].** Single-stream decode reads every weight once a token, one device after another. The phone floors in the research (iPhone stage 0.03-0.07 s, Android stage 0.12-0.17 s, from soft bandwidth figures) alone put the 3B Q8_0 split at about 3-5 tok/s with zero network and an instant laptop. 10-20 tok/s needs far fewer bytes read per token, which means a different model.
- **Single user decode wants the sum of stage times, not the maximum.** The plan's makespan objective is a throughput objective. A live re-balance also costs a full reload (F35, F48: about 100-140 s), so it cannot pay back on short runs.
- **Speculative decoding's quoted numbers are narrow.** The 3.4x figure is a 27B model on an M3 Ultra GPU (llama.cpp PR #29869). A 0.5B draft on this laptop costs about 0.65 s a token and cannot beat the 3B target except at acceptance of about 0.9 or more (best case about 1.05-1.07x). Draftless n-gram speculation is the only plausible form and gains little on short factual prompts.
- **Expert-parallel placement adds no capacity** over layer split and adds 16-48 synchronous exchanges a token; a small-active MoE through the existing layer split is the only MoE variant worth a test.
- **Two cheap suspects the plan did not name.** CI run 38992359364 logged `HAVE_DOTPROD`, `HAVE_MATMUL_INT8`, `HAVE_FP16_VECTOR_ARITHMETIC`, `HAVE_SVE` and `HAVE_SME` as failed for both the Android and iOS device builds, and `native/split/CMakeLists.txt:17-19` forces `GGML_NATIVE`, `GGML_AVX`, `GGML_AVX2`, `GGML_AVX512`, `GGML_FMA`, `GGML_F16C` and `GGML_BMI2` off on every platform. Backend sampling (llama.cpp PR #17004, merged 2026-01-04, in the pin) would remove the logits return, but nobody has run it over RPC.

**Verified:** `grep -n 'logits dominate' findings.md` (the F49 section) for the byte counts; `sed -n 10,25p native/split/CMakeLists.txt` for the flags; the arithmetic in `research_notes/ShareCompute speed improvement avenues/rpc_traffic_reduction.md`, rechecked while writing the report. Report and notes are in the repository.

**Not verified:** nothing ran on a device and nothing here was built from the plan. The CI log lines were read by a research agent, not re-read here. Per-node compute time, Wi-Fi round-trip time and the phones' upload rate have never been measured, so the 118 ms, the ceiling and every projected gain are derived. Backend sampling over RPC has never run. The effect of the compile flags on speed is unmeasured and the flags may be a deliberate portability choice. Most web sources came through a summarizing fetch tool and are secondhand; the notes mark which.

**Consequence:** the ranking in the report replaces the plan's: measure per-node compute time and Wi-Fi round trips first; run backend sampling through the F49 counting proxy on loopback; A/B the compile flags; drop activation quantization, expert-parallel placement, draft-model speculation on the laptop and live re-balancing. To reach 10-20 tok/s the model has to change (F53). The report is `reports/ShareCompute speed improvement avenues.md`; its follow-up section lists what was measured afterwards.

## F53 — On CPU, 3B Q4_K_M loses about 4% perplexity to Q8_0, OLMoE matches the 3B on MMLU and HellaSwag but passes 29-33% of a 55-problem HumanEval subset against 58%, and Coder 1.5B reaches 72.7% with a chat template; one build produced garbage from one file

Seven models were measured against Qwen2.5-3B-Instruct Q8_0 on a 4-core x86-64 Linux container with the pinned llama.cpp (`docs/evidence/f53-model-quality/`):

| Model | Wikitext bits/byte | Same top token as 3B Q8_0 | MMLU % | HellaSwag % | HumanEval raw | HumanEval chat template |
|---|---|---|---|---|---|---|
| Qwen2.5-3B Q8_0 | 0.740 | - | 39.7 | 73.5 | 32/55 | 24/26 so far; run lost |
| Qwen2.5-3B Q4_K_M | 0.752 | 90.1% | 40.7 | 72.0 | not run | not run |
| Qwen2.5-1.5B Q4_K_M | 0.796 | 73.8% | 37.3 | not finished | not run | not run |
| Coder-1.5B Q4_K_M | 0.907 | 67.2% | 32.3 | 54.0 | 29/55 | 40/55 |
| Coder-1.5B Q8_0 | 0.896 | 68.3% | not valid | 55.0 | 32/55 | 40/55 |
| OLMoE-1B-7B Q4_K_M | 0.813 | - | 41.3 | 81.0 | 18/55 | 16/55 |
| Granite 3.1 3B-A800M Q4_K_M | 0.826 | - | 36.0 | 73.5 | 0/55 (artifact) | 24/55 |

- **Quantization alone is cheap:** 3B Q8_0 to Q4_K_M raises perplexity 8.564 to 8.887 (+3.8%), mean KL divergence 0.0379, with MMLU and HellaSwag inside the noise.
- **OLMoE is a general-knowledge peer and a poor coder.** It is level with or ahead of the 3B on MMLU and HellaSwag here, which contradicts the guess of about 10 MMLU points lower that had been made from memory, but it passes 16-18 of 55 code problems against 32 for the 3B. The matched first-26-problem chat comparison is 3B 24, Coder Q4_K_M 22, Coder Q8_0 21, Granite 13, OLMoE 12.
- **Coder 1.5B is level with the 3B on code within the noise** (72.7% with the chat template, near its published HumanEval score) while reading about a third of the bytes (1.1 GB against 3.3 GB), and far behind on MMLU and HellaSwag.
- **Prompt format matters.** Raw completion scored Granite 0/55 because it starts a new function after the docstring and the stop sequence cut it off; the chat template gave 24/55 and lifted the Coder from 52.7% to 72.7%.
- **A `-march=native` build gave garbage.** Coder Q8_0 emitted `????` from the first token. Its checksum matches Hugging Face's, its tensor types and metadata look normal, and builds with no AVX, explicit AVX2 and explicit AVX512+VNNI all generate correct code (`return a + b`) from the same file; the native build later aborted with "Illegal instruction" on a different host after the container was recycled.

**Verified:** `python3 -I docs/evidence/f53-model-quality/tools/summ.py docs/evidence/f53-model-quality/results` regenerates the perplexity, KL, MMLU and HellaSwag columns; the HumanEval counts are in `results/*.humaneval.json`; `sha256sum` of the Coder Q8_0 and 3B Q4_K_M files equals Hugging Face's `lfs.oid` (507de590... and 626b4a66...); the portable, AVX2 and AVX512+VNNI builds each generated the correct completion and the native build exited 132.

**Not verified:** none of this ran on the laptop or phones, and generation speeds varied with the host and are not comparable across runs. The samples are small: about ±2.8 points on MMLU, ±3 on HellaSwag, ±6.7 on HumanEval (n = 55), so differences under that are not real. The MMLU number is zero-shot likelihood scoring and sits far below published values; use it only between models. ARC-Challenge produced no valid result. The 3B Q8_0 chat HumanEval was cut off at problem 26, and the Q4_K_M 3B code test, the 1.5B HellaSwag and OLMoE Q3_K_M were not run. The 3B Q8_0 reference (including the saved logits behind every KL divergence), the Coder Q4_K_M numbers, the Coder Q8_0 perplexity and HellaSwag and the raw code runs of the 3B Q8_0 and Coder Q4_K_M came from the earlier native build, on a host where it generated sane output; the rest used the AVX512+VNNI build, and the two builds were not compared on the same file apart from the Coder Q8_0 check. The instruction path that broke the native build was not isolated. Reasoning and instruction following were not measured.

**Consequence:** if the speed goal drives a model change, Coder 1.5B (Q4_K_M or Q8_0) is the candidate for code and OLMoE for general knowledge, and Q4_K_M costs little against Q8_0. Evaluation builds must use explicit instruction sets, not `-march=native`, because the container's host changes. Instruct models need the chat template for code tests.

## F54 — The kit now offers Coder 1.5B Q8_0 and Qwen2.5-3B Q4_K_M, and a three-worker loopback split of each passes against a Linux-recorded reference; neither has run on a physical device

`scripts/download_split_model.py` has two new pinned profiles, `coder` (Qwen2.5-Coder-1.5B-Instruct Q8_0, Hugging Face commit `f86cb2c1fa58255f8052cc32aeede1b7482d4361`, 1,894,532,160 B) and `qwen3b-q4` (Qwen2.5-3B-Instruct Q4_K_M, commit `7dabda4d13d513e3e842b20f0d435c732f172cbe`, 2,104,932,768 B). Each profile now names its own `reference` file (`native/split/reference-coder.json`, `reference-qwen3b-q4.json`, tokens from a single-process `sc-split-probe` run on Linux x86-64 on 2026-10-22), the dashboard dropdown carries per-option help text, and `build_split_kit.py` bundles both references. On loopback with budgets 768 / 2048 / 1536 MiB both passed with `baseline_source: pinned-reference` and 16 equal tokens: Coder 6 / 13 / 10 layers (297 / 633 / 707 MiB), 3B Q4_K_M 7 / 17 / 13 layers (328 / 757 / 831 MiB). Neither is a capacity result (`exceeds_largest_worker_budget` false), as the reports say. `decode_ms` was 3,912.7 for the Coder (about 4 tok/s) and 7,112.4 for the 3B Q4_K_M (about 2.2 tok/s), with no network.

**Verified:** `python3 scripts/test_split_cluster.py` ran 80 tests OK and `python3 scripts/test_split_launcher.py` 14 OK; `python3 scripts/split_cluster.py loopback ... --reference native/split/reference-coder.json` (and the 3B one) exited 0 with `"status": "PASS"` (reports in `docs/evidence/f54-speed-model-profiles/`); CI run 39830868791 on commit `ecaae8c` succeeded and produced the `ShareCompute-Windows` kit.

**Not verified:** nothing ran on a physical device. Whether ARM phone CPUs reproduce the Linux-recorded Q4_K_M tokens is unknown (F37's 0.5B Q4_K_M run did on hardware, but a different model); a physical FAIL on tokens would still keep the timings. The loopback decode is a floor, not the physical speed. The upload size to the phones (about 1.8-2 GB cold) is from file sizes, not a run.

**Consequence:** the operator can pick either model in the dashboard and read `generation.decode_ms` from `report.json`. Their loopback floor is already about 2-4 tok/s before any network, so neither can reach 10-20 tok/s in the three-device split (F52).

## F55 — On the physical devices the Coder 1.5B Q8_0 split passes with equal tokens but decodes at only about 1.5-1.6 tok/s, 2.6-2.7x slower than its own loopback floor, and the two phones now load at the same time

Two back-to-back runs of the `coder` profile (F54) on the operator's laptop, Android phone and iPhone, kit commit `06d7893`, all five components on that one commit (`docs/evidence/physical-f55-coder/`). Both PASS against `native/split/reference-coder.json` with 16 equal tokens (" Paris. Paris is the largest city in France and is the cultural, economic,"). Layers 6 / 13 / 10, run-allocated 297 / 633 / 707 MiB of 768 / 2048 / 1536, `exceeds_largest_worker_budget` false (not a capacity result).

| | cold | warm |
|---|---|---|
| wall (`generation.wall_ms`) | 223.9 s | 63.4 s |
| prefill (5 tokens) | 2.9 s | 2.3 s |
| decode (16 tokens) | 10.04 s (1.59 tok/s) | 10.60 s (1.51 tok/s) |
| bytes sent to Android / iPhone | 647.3 / 696.1 MB | 11.8 / 118.1 MB |
| total run | 252.8 s | 85.9 s |

- **Decode is not faster warm, and the loopback floor was 3.9 s.** F54's loopback rehearsal decoded the same 16 tokens in 3,912.7 ms; the devices took 10.0-10.6 s, so the network and the phone CPUs add about 6.1-6.7 s, roughly 0.4 s a token. The 3B Q8_0 decoded at 0.73-0.85 s a token (F43), so halving the weights bought about 15-25%. Decode on this split is not weight-bound; what bounds it was not measured here. F52 predicted this shape (per-token logits return, per-hop latency), and this run neither confirms nor excludes that mechanism.
- **The phones loaded concurrently, for the first time on hardware.** Cold `upload:android` ran 31.8-231.5 s and `upload:iphone` 42.0-235.0 s: 189.5 s of overlap in about 193 s. Warm: 25.5-74.7 s and 30.9-69.8 s, the iPhone's whole 38.9 s inside Android's window. F45 saw the phones loaded strictly one after the other (0.4 s and 0.0 s overlap); the build here carries `llama-parallel-load.patch` (F51, on by default in the probe).
- **Concurrent did not mean twice as fast on the cold path.** Android took 3.2 MB/s and the iPhone 3.6 MB/s, 6.8 MB/s together, against the 6.1 MB/s F46 estimated for the iPhone alone. That is consistent with one shared bottleneck (the laptop's relay, its uplink or the router), not shown to be one.
- **The laptop's own load was 21.0 s cold and 21.9 s warm**, matching F48's 21 s (its weights go through the relay and its worker has no cache). The warm phone phases still took 39-49 s for 12-118 MB sent, so the cached-weight path, not transfer, dominates there; where inside it is unattributed.
- **The checksum ran over the heartbeat limit and the run passed.** `model_checksum` took 13.2 s and 12.0 s against the 10 s limit (`exceeded_heartbeat_limit: true`, 137 and 150 MiB/s); since F41 it runs off the event loop. The laptop's free RAM bottomed at 192 MiB cold and 202 MiB warm of 3,973.

**Verified:** read from `docs/evidence/physical-f55-coder/{cold,warm}/report.json`: `status`, `matches_baseline`, `generation.{prefill_ms,decode_ms,wall_ms,token_ids}`, `workers.*`, `build`, `model_checksum`, `host_memory`, and the `upload:*` and `cache:*` spans in `phases` (start `at_ms` plus `duration_ms` for the overlap arithmetic). The floor is `docs/evidence/f54-speed-model-profiles/report-coder-loopback.json`. The apps' own logs in `phones/` show the same cache hit and stored totals (635,461,632 B).

**Not verified:** one prompt, 16 tokens, one pair of runs, one Wi-Fi network; no repeat to give a spread. No A/B of parallel loading against `SC_PARALLEL_LOAD=0` on hardware, so the gain from it is unmeasured: the overlap is shown, the saving is not. The per-token cost was not split into network, relay, phone compute or logits return; no per-node compute timing, Wi-Fi RTT or uplink was measured. The shared-bottleneck reading of the 6.8 MB/s is an inference. Backend sampling over RPC and the ARM/x86 compile-flag questions from F52 were not exercised. The 3B Q4_K_M profile has not run on a device.

**Consequence:** 10-20 tok/s is not reachable by shrinking the model alone: the 1.5B model is only about 15-25% faster than the 3B on the same devices, and the added 0.4 s a token over loopback is the number to attack. The next cheap measurements are the ones F52 ranked: per-node compute timing and Wi-Fi RTT, then backend sampling over RPC, then the phone compile flags. A cold-path saving beyond what concurrency gave needs the shared bottleneck found first.

## F56 — On loopback, the pinned backend sampler still returns the full logits row, a 30-line sampler in the probe removes it with equal tokens, AVX2 makes every x86 stage about 2.8× faster with equal tokens, and per-node compute time is now in `report.json`

Three of F52's ranked experiments, all in a 4-core Linux x86-64 container over loopback, Qwen2.5-Coder 1.5B Q8_0
split 6 / 13 / 10 layers, 16 greedy tokens of the project prompt. Evidence: `docs/evidence/f56-speed-levers-loopback/`.

**1. Backend sampling (E3): the pinned code does not remove the logits return; it adds a fetch.** Through the F49
counting proxies, the last link carried 0.608 MB a token back with CPU sampling (1.9 turns a token) and the same
0.608 MB with `SC_BACKEND_SAMPLING=1`, at 3.8 turns a token. The cause, read in the pinned source: the greedy
backend sampler sets only `data->sampled` (`src/llama-sampler.cpp:1076-1090`), and `build_sampling` starts every
sampler with `data.logits` set to the row's logits view and, if it is still set afterwards, registers it as an
output (`src/llama-graph.cpp:3836-3869`); `copy_tensor_async_rows` then fetches it to the host
(`src/llama-context.cpp:2034`) next to the 4-byte token (`:2033`). So each token cost the whole row plus one more
round trip. `native/split/probe.cpp` now appends a stateless sampler after greedy (`sc-drop-logits`, public
`llama_sampler_i` interface, no llama.cpp patch) whose `backend_apply` clears `data->logits`. With it the last
link carried **0.000 MB a token** (1,418 bytes for the whole run, against 9,725,258) at 1.9 turns, and the 16
tokens equal `native/split/reference-coder.json`. `SC_KEEP_LOGITS=1` restores the pinned behaviour as a control.
Backend sampling stays opt-in (`backend_sampling` in the probe config or `SC_BACKEND_SAMPLING=1`).

**2. Compile flags (E4, x86 half): AVX2 is about 2.6-2.8× faster and the tokens did not change.** Three
alternating runs each of the shipping build (`compiled=none`) and `build_split_runtime.py --x86-avx2`
(`compiled=avx,avx2,fma,f16c,bmi2`), all `PASS` against the pinned reference: decode 7.82-7.92 s against
2.78-3.09 s, median token 493-510 ms against 177-185 ms, per decode graph laptop 87-90 → 31-34 ms, android
190-197 → 65-73 ms, iphone 207-210 → 70-78 ms. E4's go criterion was "≥ ~15% faster, tokens equal, cpuid
confirms"; on this host all three hold.

**3. Per-node timing (E1 instrumentation) is built and reported.** A fourth carried patch,
`native/split/llama-timing.patch`, accumulates the nanoseconds a worker spends inside `ggml_backend_graph_compute`
(`sc_rpc_compute_ns`). The laptop worker reports it as `compute_ns` in `SC_STATS`, and both phone apps add it to
their heartbeat (optional on the wire, so an older app still joins and is reported `compute_reported: false`). The
probe prints `SC_T` wall-clock markers and a per-token `token_ms` (decode call through the sampled token:
`llama_decode` returns before the graph has run, so timing the call alone measured about nothing and put the
wait in the sampler). The coordinator samples each tunnel's kernel smoothed RTT (`TCP_INFO` on Linux,
`SIO_TCP_INFO` on Windows) and writes `report.json` `node_timing`: per node `run_graphs`, `run_compute_ms`,
`decode_compute_ms_per_graph` (exact over the heartbeat window that excludes the prefill graph, because both
counters arrive in one snapshot), `decode_rtt_ms` and `load_rtt_ms`; and `decode_token`: median token, summed
worker compute, and the remainder. On loopback the remainder is 3%: 525 ms a token, 508 ms of it compute; each node
ran 16 graphs for 16 tokens (one prefill, 15 decode), the one-graph-per-node-per-token shape the summary assumes.
Per layer the iPhone slot is the most expensive (about 21 ms against 15), consistent with it holding the output
layer.

**Verified:** `runp.sh` arms `cpu`, `keep`, `drop` and `analyze_decode_window.py` (files in the evidence
directory); the source lines above, read in `.deps/llama-split` at the pin; six `split_cluster.py loopback
--reference native/split/reference-coder.json` runs; `python3 scripts/test_split_cluster.py` (90 tests, including
new `NodeTimingTests` and `HeartbeatComputeTests`); `python3 scripts/test_split_launcher.py` (14); and the whole
`scripts/verify_split_runtime.py` gate on the new build (success, worker death, memory refusal and the four cache
cases), plus its new `verify_timing` check run against that gate's success report.

**Not verified:** nothing ran on a device or over Wi-Fi, so **no speed gain on the phones or the laptop is
shown.** The backend-sampling saving is bytes and turns only; on loopback the decode times (7.7, 7.9, 7.7 s) are
inside the noise, and F52's ~101 ms a token remains a derivation. The AVX2 result is from a Xeon where all three
"devices" are x86. The phones are ARM and gain nothing from it, so the 2.8× applies at most to the laptop's own
stage, which is 6 of 28 layers. Whether the operator's laptop has AVX2 is unknown: the physical runs predate the
`SC_CPU` line, and a build with AVX2 on a CPU without it dies with an illegal instruction. One prompt and 16 tokens
were checked for token equality, and a longer run could diverge. Token equality under backend sampling was checked
for greedy only. The ARM half of E4 (`--arm-arch`) was not built. The Android and iOS heartbeat changes were not
compiled here (no Android SDK, and this container has no Swift toolchain); CI builds both. The Windows
`SIO_TCP_INFO` path is untested until CI's Windows job runs the gate. On loopback the laptop tunnel's kernel RTT
median was 7 ms in one run, delayed ACKs and scheduling rather than distance, so `decode_rtt_ms` is an upper-bound
estimate of the link, not a ping.

**Consequence:** two cheap levers are now ready for a physical A/B, and the next physical run will say where a
token's time goes. Backend sampling needs the probe-side sampler: enabling the pinned one alone would have cost
an extra round trip per token for nothing. An AVX2 laptop worker should be shipped only behind a runtime CPU check
(the worker already reports `hardware=`), never as the only binary. The first question for the next physical run
is `node_timing.decode_token.other_ms` against the phones' `decode_compute_ms_per_graph`: F55's 0.4 s a token over
loopback is either in there or in the phones' compute.

**Addendum (F57):** the laptop's AVX2 is no longer unknown. F57's physical CPU report, filed on a branch that reached main after this finding, shows the operator's AMD A9-9420e reporting `avx, avx2, fma, f16c, bmi2` while the shipped kit is built with none of them, so the AVX2 build measured here would run on that laptop. How much faster it is there is unmeasured, and it still belongs behind the runtime CPU check above.

## F57 — The first CPU reports from the physical devices show both phones' native runtimes built for plain NEON while their CPUs report dotprod (Android) and dotprod plus i8mm (iPhone), and the laptop's A9-9420e reports AVX2; the Coder 1.5B split passes twice at about 1.5 tok/s

Two back-to-back runs of the `coder` profile (F54) on the operator's laptop (AMD A9-9420e, 2 cores, 3,973 MiB), Android phone (moto g 5G 2024) and iPhone (iPhone17,5), kit commit `936c69b` (the merge of PR #54, the first build that prints a CPU report), all five components on that one commit, `complete: true` (`docs/evidence/physical-f57-cpu-report/`). Both PASS against `native/split/reference-coder.json` with the same 16 tokens as F55 (" Paris. Paris is the largest city in France and is the cultural, economic,"), `matches_baseline: true`, 0 cache rejections. Layers 6 / 13 / 10 (0-5 laptop, 6-18 Android, 19-28 iPhone with the output layer).

**What each device says it can run, against what its build was compiled for:**

| device | `compiled=` (ggml's compile-time flags) | `hardware=` (the CPU, asked at run time) |
|---|---|---|
| laptop, A9-9420e | none | avx, avx2, fma, f16c, bmi2 |
| Android, moto g 5G 2024 | neon | dotprod |
| iPhone17,5 | neon | dotprod, i8mm |

- **Neither phone's runtime uses an instruction its CPU has.** Both are built with no `-march`, which is what the pinned ggml does when `GGML_CPU_ARM_ARCH` is unset and `GGML_NATIVE` is off (`ggml/src/ggml-cpu/CMakeLists.txt`, the `if (GGML_CPU_ARM_ARCH)` branch). Q8_0 is the format with a dotprod path and an i8mm path in ggml's ARM kernels (from memory of the source; the kernels were not read for this finding).
- **The laptop can run AVX2 builds.** All four hardware bits for an AVX2 build are present. The report says nothing about how fast Excavator runs them.
- **PR #54's three untested detection paths all returned sane values on hardware**: the Windows `cpuid` + `XGETBV` path, Android's `AT_HWCAP`/`AT_HWCAP2` bits, and Apple's `sysctlbyname`. "Sane" means the values match what these chips are known to have; no bit was checked against a second source.

| | cold | warm |
|---|---|---|
| wall (`generation.wall_ms`) | 231.4 s | 41.9 s |
| prefill (5 tokens, one pass) | 2.40 s | 3.30 s |
| decode (`decode_ms`) | 9.83 s | 10.12 s |
| decode per step (`decode_ms` / 15) | 655 ms | 675 ms |
| 16 / `decode_ms` (F55's convention) | 1.63 tok/s | 1.58 tok/s |
| bytes sent to Android / iPhone | 647.3 / 696.1 MB | 11.8 / 8.2 MB |
| total run | 275.3 s | 75.8 s |

- **`decode_ms` covers 15 decode steps, not 16.** The first token comes from the prefill's logits; the loop samples 16 tokens but calls `llama_decode` only for the first 15 (`native/split/probe.cpp:88-99`). So 16 / `decode_ms` (F55's figure, 1.59 and 1.51 there) flatters the rate by about 7%; per step it is 655-675 ms, 1.5 tok/s. The two ways of counting agree with F55 to within what one pair of runs can show.
- **Prefill costs 3.7-4.9 decode steps for 5 tokens in one pass.** If per-exchange latency dominated, one pass over 5 tokens should cost about one step, not about five. That leans toward the stages' compute rather than the round trips, but a first pass also pays one-off costs (graph reservation, first touch of weights), so this does not establish it.
- **The iPhone returns 97.5% of what the workers send back**: 9,725,258 of 9,973,689 bytes, over 16 graph calls, 607,829 bytes each. That is one F32 logits row of the 151,936-token vocabulary (607,744 bytes) plus framing, from the device holding the output layer. It confirms F52's traffic split on hardware; its cost in time was not measured.
- **The cache cut the wall time 81.9%** (231.4 s to 41.9 s) and the bytes sent 98.2% to Android and 98.8% to the iPhone, every cached byte a hit (635,461,632 and 687,894,528 B). On the warm run Android's cache phase took 23.0 s against the iPhone's 9.5 s for similar byte counts, 27.6 against 72.2 MB/s; why was not measured.
- **The laptop's free RAM reached 52.6 MiB cold and 105.6 MiB warm** of 3,973 (F45 saw 89.2). Whether it paged was not measured.
- **The 12.8 s checksum runs after the workers have joined**, and the wait for the operator to pair the phones before it was 29.4 s cold and 19.6 s warm (`phases`: `await_workers`, `model_checksum`). Nothing in the logs shows the checksum needs to wait for them.
- **Both phones log `control_failed` after a PASS**: "The laptop closed the connection. Check the laptop dashboard for the test result." (`phones/iphone-events.jsonl:116,184`, `phones/android-log.jsonl:103,171`). It is the normal end of a run, but the label reads as an error.

**Verified:** read from `docs/evidence/physical-f57-cpu-report/`: `cold|warm/report.json` (`status`, `matches_baseline`, `build`, `generation.*`, `workers.*.{layers,bytes_to_worker,bytes_from_worker,cache}`, `phases`, `host_memory`, `model_checksum`); `cold/laptop-worker.log:2` for the laptop's `SC_CPU` line; `phones/android-log.jsonl:1` and `phones/iphone-events.jsonl:1` for the phones' `native_cpu`; `cold/split.log` and `warm/split.log` for the layer assignment and the `SC_RESULT` that matches each report's `decode_ms`. Arithmetic: wall and byte reductions, per-step times, the 97.5% share and the per-graph byte count were computed from those fields. `probe.cpp:88-99` read from `main`. The existing 80 tests were not affected (no code changed by this finding).

**Not verified:** one prompt, 16 tokens, one cold and one warm run, one Wi-Fi network, no repeat for a spread. No per-stage timing, so which device is slowest is unknown. `compiled=` is a compile-time macro and `hardware=` comes from the operating system, not from measuring instruction throughput. No dotprod, i8mm or AVX2 build has run on a device, so nothing here says how much they would gain, or whether tokens would stay equal (F52: kernel changes alter rounding, and the kit's PASS compares against a reference recorded on Linux x86). `events.jsonl` was not supplied. The unsigned `.ipa` was not opened. The evidence copies have LAN addresses and the Windows account name replaced (see its README); the originals were not edited otherwise.

**Consequence:** the phones are the place to look first. They hold 23 of the 29 layers and their builds use none of the kernels their CPUs offer, which is the cheapest unmeasured suspect F52 named. Next: build opt-in ARM variants (`armv8.2-a+dotprod` for the Android phone, `armv8.6-a+i8mm+dotprod` for the iPhone) with a CI check that the instructions are in the binary, then A/B them on these devices; the kit's token gate may fail a variant on rounding alone, so read `generation` in a failed report before calling it broken. The laptop's AVX2 build is worth one A/B, with threads 1 versus 2. Per-stage timing (F52's E1) is still needed to say which device bounds the token time.


## F58 — The Android NDK compiler and Apple's compiler both honour the ARM arch flag and put the dotprod and i8mm kernels into the CPU backend; the baseline has none, and the Android variant has no i8mm

CI run 44450905094 on `51706cb` (PR #55), jobs `android-arm` and `ios-arm`, each building the pinned runtime twice (a baseline with no arch, then `armv8.2-a+dotprod` for Android and `armv8.6-a+i8mm+dotprod` for the iPhone) and running `scripts/check_split_arm_kernels.py` over `build/<platform>/lib/libggml-cpu.a`. Instruction counts in the disassembly:

| build | `sdot` (dotprod) | `smmla` (i8mm) |
|---|---|---|
| Android baseline (NDK clang) | 0 | 0 |
| Android `armv8.2-a+dotprod` | 995 | 0 |
| iOS baseline (Apple clang) | 0 | 0 |
| iOS `armv8.6-a+i8mm+dotprod` | 1,117 | 284 |

- **The flag reaches both compilers.** Apple's compiler honours `-march=armv8.6-a+i8mm+dotprod` next to CMake's `-arch arm64`, which was the open question when the job was written.
- **The Android variant has no `smmla`**, so it contains nothing the moto g 5G's CPU (dotprod, no i8mm, F57) cannot run. The checker fails a variant that has an instruction nobody asked for; it did not fire.
- **The check discriminates.** Both baselines have zero of each instruction, so the counts are caused by the flag and not by hand-written assembly already in the library. The same five decisions were first exercised against aarch64 GCC cross-builds in this container (baseline 0/0; dotprod 1,020/0; i8mm 996/284), and under `qemu-user` the worker's `SC_CPU` line read `compiled=neon`, `neon,dotprod` and `neon,dotprod,i8mm` for the three builds, with `hardware=none` on a CPU without dotprod and `dotprod,i8mm,sve` on one with everything.
- **Both variants were packaged**: `split-android-apk-dotprod` (1,368,916 B) and `split-ios-ipa-i8mm` (550,623 B) are artifacts of that run. The kit and the release do not use them.

**Verified:** the `baseline:` and `variant:` lines and the `ok` from the two jobs' logs (`gh api .../actions/jobs/135314301904/logs` and `.../135314301973/logs`, filtered to those lines); both jobs and every other check on `51706cb` concluded `success` (`release` skipped by design). The GCC and `qemu-user` results are from this container, with the aarch64 cross-compiler and `qemu-user` installed here for the purpose.

**Not verified:** nothing here says how fast either variant runs. No variant has been installed on a device. Whether `sdot`/`smmla` in the library means the Q8_0 matrix kernels use them on the path this model takes was not checked; the count says the instructions exist, not that they are hot. Whether tokens stay equal is unknown (F52: rounding), and the kit's token gate compares against a reference recorded on Linux x86. The variants crash on a CPU without the feature, so they are for the operator's two phones only. The counts come from a debug-free Release build disassembled whole, so they include every kernel in the archive.

**Consequence:** the ARM A/B is ready to run. Install `split-android-apk-dotprod` and `split-ios-ipa-i8mm` over the current apps, run the same `coder` profile twice (cold then warm, as in F55 and F57), and compare `generation.decode_ms` and `prefill_ms` with F57's 9.83 s / 2.40 s cold and 10.12 s / 3.30 s warm. Each phone's log line `native_cpu` should now read `compiled=neon,dotprod ...` on Android and `compiled=neon,dotprod,i8mm ...` on the iPhone; if it still reads `compiled=neon` the wrong app is installed. If the report says FAIL, read `generation` first: a token mismatch with sane timings is the rounding caveat, not a broken build.

## F59 — Of the symmetries in the split, only decode-step graph reuse removes actual work, and it is already on upstream; the measurable speed-up comes from breaking symmetry: placing layers by measured speed cut a loopback token by 10-15% with equal tokens, and on the devices it is derived to reach at most about 1.6-2.6 tok/s

This tests the SADE (symmetry-aware distributed execution) brief: does a symmetry reduce **actual** work (bytes, round trips, device time, memory), not just the number of scheduling decisions? Everything ran on loopback in this container: 40 harness runs and 5 production-coordinator runs, every one with tokens equal to the pinned reference. Raw data and tools: `docs/evidence/f59-sade-loopback/`. Report: `reports/ShareCompute SADE feasibility.md`. The A–H assessment and subsystem maps: `research_notes/ShareCompute SADE/`.

**Template reuse is the one symmetry that removes actual work** (E1, Coder 1.5B and 3B Q8_0)
- Consecutive decode steps build the same graph. llama.cpp reuses it (`.deps/llama-split/src/llama-context.cpp:1409`), and the RPC client sends `RPC_CMD_GRAPH_RECOMPUTE` instead of the serialized graph (`ggml/src/ggml-rpc/ggml-rpc.cpp:1074`).
- With `LLAMA_GRAPH_REUSE_DISABLE=1` (`llama-context.cpp:280`) the upload per token per link rises:
  - Coder: from 0.009 MB to 0.097 / 0.198 / 0.143 MB;
  - 3B: from 0.011 MB to 0.113 / 0.258 / 0.189 MB.
- So reuse saves 94% of the upload, 0.42 and 0.53 MB a token, and about 2.2 ms of non-compute time on Coder (4.34 vs 6.56 ms). Round trips and token time are unchanged.
- It is on by default, so there is no further gain to take.

**Worker symmetry gives nothing on the real kit**
- The worker permutation group of the operator's kit is trivial. The laptop (x86, no SIMD build, 768 MiB), Android (NEON+dotprod, 2,048 MiB) and iPhone (NEON+dotprod+i8mm, 1,536 MiB) differ in hardware, build and budget.
- Fundamental-domain pruning would be **wrong** even for two equally fast phones: their budgets differ, so swapping them is not a symmetry of the feasible set.
- Equivariant input derivation (about 3.9 KB per link per token, about 2 ms, no round trip), barrier removal (about 1 ms) and Lyapunov re-balancing (every re-plan is a 34-98 s reload) each remove little or no work.
- Head-symmetric tensor partitioning is measured slower (F49). It is also structurally impossible three ways: all three kit models have 2 KV heads (14/2, 12/2, 16/2).

**Layer homogeneity is what the speed-up rests on**
- Every repeating layer of the two Q8_0 models is byte- and type-identical (49,737,728 and 81,913,856 B, from the GGUF tables).
- That made a three-parameter model, T = Σ nᵢcᵢ + c_head + o, accurate enough to be pre-registered.
- The 0.5B Q4_K_M is **not** homogeneous: it has two layer classes of 10,883,840 and 9,717,248 B.

**The speed-up exploits asymmetry**
- Set-up: the "laptop" worker gets 1 thread on its own core and the "phones" 2 threads; a layer split computes one stage at a time.
- Each prediction was written before the run (`tools/e3_predict.py`, `e5_predict.py`, `e6_predict.py`):

| Run | Placement | Token time | Prediction error |
|---|---|---|---|
| E3, Coder | budget → capability | 265.8 → 227.1 ms (−14.6%) | −3.2% |
| E3, Coder | inverse | 311.7 ms | −1.3% |
| E5, 3B under the real budgets | budget 7/17/12+head → capability 1/23/12+head | 536.4 → 461.1 ms (−14.0%) | −2.9% |

- In E5 the sum of the workers' decode compute fell from 534 to 470 ms a token. Peaks were 90 / 1,820 / 1,299 MiB, all within budget.
- E6 ran placement × locality, four interleaved rounds, because host speed drifted 10-15% between sessions:
  - capability placement −10.4% ± 3.3, negative in all four rounds;
  - the laptop's layers computed inside the probe (a research copy of the probe, `tools/sade-probe.diff`): +0.8% ± 1.4 at the budget placement and −3.4% ± 3.7 at the capability placement;
  - both together −13.5% ± 3.8.
- Locality removes a link, a round trip a token, the laptop worker's buffer (297.0 MiB Coder, 562.2 MiB 3B) and its per-run upload: 298,844,200 B in 15.1 s in F57 warm (`docs/evidence/physical-f57-cpu-report/warm/report.json`, `phases` `upload:laptop`). On loopback it removes no measurable time.
- **E4 (relay):** TLS costs about 0.75 ms a token, and everything outside worker compute is 2-3% of a loopback token.

**The planner prototype and the physical projection**
- `tools/sade_plan.py` (standard library only) searches contiguous splits under the budgets.
- It realizes a plan as `tensor_split` shares and re-checks it against a float32 re-implementation of `llama-model.cpp:1599-1637`.
- It reproduces all eight recorded placements, realizes every 3-way split of 24, 28 and 36 layers exactly, and re-derives E5's plan.
- A shifted-boundary negative control fails 1,284 of 1,292 cases.
- `tools/physical_projection.py` derives what capability placement would be worth on the devices:
  - the laptop's per-layer cost is set to f times this host's, with f = 3.7-4.6 or 7.5-9.2. The two loopback hosts disagree 2.1× on Q8_0 but not on the 0.5B the laptop ran alone;
  - the phones are taken 2-12× faster than the laptop;
  - every combination must leave at least 25 ms of each recorded physical step outside compute.
- 18 of 40 combinations fit both models' steps:
  - Coder: 1.41-1.53 → 1.61-2.62 tok/s;
  - 3B: 1.10-1.31 → 1.33-2.46 tok/s.
- The only combinations where one non-compute remainder fits both models put that remainder at 0.27-0.51 s a token, and give 1.69-2.05 (Coder) and 1.48-2.19 tok/s (3B).
- Capability placement leaves the laptop one layer in every case.

**Verified:**
- The runs and their summaries: `docs/evidence/f59-sade-loopback/runs/*.json`, with token checks against `native/split/reference-coder.json` and `reference-capacity.json`.
- `coordinator/*.report.json`, all `PASS`.
- `python3 -I docs/evidence/f59-sade-loopback/tools/sade_plan.py` → `all_ok: true`.
- `python3 -I docs/evidence/f59-sade-loopback/tools/physical_projection.py --summary`.
- Source read: `scripts/split_cluster.py:32`, `:628-654`, `:789-790`; `scripts/split_launcher.py:166`; `native/split/probe.cpp:66`, `:72`, `:90`, `:93`, `:104`; `native/split/CMakeLists.txt:17-18`; `.deps/llama-split/src/llama-model.cpp:1599-1637`; `llama-context.cpp:280-281`, `:1409`; `ggml-rpc.cpp:1074`, `:2178`.
- `ShareComputeCore` is not used by the native split: a grep for its types over `native/`, `scripts/split_*.py` and both worker apps finds nothing (`research_notes/ShareCompute SADE/core_planner_simulations.md` §4).

**Not verified:**
- **Nothing ran on a physical device.**
- The heterogeneity was a thread and core restriction on one x86 Xeon, not an ARM phone.
- No device's per-layer cost has ever been measured, because no physical report has `node_timing`. The device projection is therefore derived (D), and its inputs disagree with each other by 2×.
- Whether moving layers from the x86 laptop to the ARM phones keeps tokens equal is unknown (F52 rounding).
- Whether Android tolerates up to 1,820 MiB (3B plan) under its low-memory killer is unknown.
- What co-location saves on the 2-core laptop, where probe, worker and relay contend, is unknown.
- One prompt, greedy, 16 or 32 tokens.
- The map spot-check workflow was stopped before it reported; the report's own `file:line` claims were re-checked by hand.

**Consequence:**
- SADE's symmetry ideas are not a route to speed here, and none of them goes into `ShareComputeCore`.
- What is worth doing is **capability placement**: shares from measured per-layer cost, budgets unchanged. The minimal change is a shares override at `split_cluster.py:790`, a planned-vs-actual count check beside `validate_proof`, and the planner from `tools/sade_plan.py`. No probe, llama.cpp or core change.
- It should wait for one physical calibration run on a kit with `node_timing` (no code), which decides the laptop factor the projection cannot.
- Even the projection's best case is about 2.6 tok/s against the 10-20 target. The 0.27-0.51 s non-compute remainder that the consistent region implies is larger than anything placement can save, and it is not a symmetry question.

## F60 — The first physical per-node timing (a cold and a warm 3B run): the laptop's 7 layers are over half of every token (49-61 ms a layer, 6-8× the Android phone, 14-17× the iPhone); re-planned from it, the split is projected at about 1.44-1.70 tok/s within today's memory and 2.1-2.5 with more of the model on the iPhone; the laptop's own first graph is most of prefill

The operator ran the 3B Q8_0 capacity model twice, back to back, on the laptop, Android phone and iPhone (2026-12-18, 16 tokens each):
- cold: run `20261218-153238-719d`;
- warm: run `20261218-154340-a94d`, with every cacheable weight served from the phones' cache.

They are the first physical reports with `node_timing`: the calibration F59 ranked first. Evidence: `docs/evidence/physical-f60-calibration/` (`cold/`, `warm/`: the masked all-device bundles; `tools/replan.py` re-derives everything below).

**The runs**
- Both `PASS`, `physical_devices: true`, `matches_baseline: true` against the pinned reference, with identical token ids.
- All five components on commit `309d78b`, `complete: true`. Both phones' logs arrived both times.
- Placement 7 / 17 / 12 + head, as F59 derived from the budgets. Thermal `NONE` (Android) and `nominal` (iPhone) throughout.
- Warm, the cache served 1,373 MB (Android) and 1,300 MB (iPhone), none rejected. The phones were sent 20.2 and 14.4 MB instead of 1,393 and 1,314 MB.
- `split_generation` took 141.9 s warm against 460.6 s cold. The laptop's worker has no cache and took 573.9 MB through the relay both times.

**Where a token goes**

| | laptop cold / warm | Android cold / warm | iPhone cold / warm |
|---|---|---|---|
| decode compute per graph | **430.4 / 344.2 ms** | 132.7 / 132.2 ms | 52.8 / 52.0 ms |
| per layer (head = 2.82 layers) | **61.5 / 49.2 ms** | 7.80 / 7.77 ms | 3.57 / 3.51 ms |
| prefill graph | **9,405 / 5,118 ms** | 479 / 886 ms | 232 / 201 ms |
| decode RTT, median | 0.24 / 0.26 ms | 36.8 / 19.7 ms | 27.7 / 14.3 ms |

- **Token cost.** Median 809.6 ms cold (1.24 tok/s) and 680.8 ms warm (1.47 tok/s). Worker compute is 76-78% of it; the remainder (network, relay, TLS, the probe itself) is 193.7 and 152.4 ms.
- **The laptop's 7 layers (19% of the model) are 53% and 51% of the token.**
- **The phones repeat within 1.6% between runs; the laptop does not.** It was 20% faster warm. In the warm run it also checksummed 45% faster (128 vs 88 MiB/s) and started with 765 MiB more free memory. Its lowest free memory was 49.8 MiB cold and 245.9 MiB warm, of 3,973. Load or memory pressure on the laptop fits all three; nothing here separates them.
- **The laptop's first graph, the 5-token prefill, is 9.4 s of a 10.1 s prefill (cold) and 5.1 s of 8.6 s (warm).** That is 15-22× its decode graph; the phones run theirs at 3.6-6.7×.
  - **This answers F48's open question, for these runs.** F48 found prefill ended with the laptop's first graph finishing, ahead of any phone, and could not say whether that was waiting or computing; its runs had no per-node compute. Here it is computing: the laptop worker's own compute counter covers it.
  - Why it costs that much is **not** established. Its build has no SIMD (`SC_CPU compiled=none hardware=avx,avx2,fma,f16c,bmi2`), and its memory was under pressure.
  - The Android's prefill graph was also 1.85× slower warm than cold, which is not explained either.

**`decode_ms` ÷ 15 is not a token's cost**
- It gives 985.1 ms cold and 730.5 ms warm, against medians of 809.6 and 680.8 ms.
- The cause: `decode_ms` starts before the first `llama_sampler_sample` after prefill (`native/split/probe.cpp:124-152`), and that sample absorbs the asynchronous rest of the prefill. The bias, 175 and 50 ms a token here, varies with prefill.
- **Correction to F59.** F59's projection took `decode_ms` ÷ 15 as the measured physical step (3B 763.9-908.1 ms), so its anchors and the non-compute remainders implied from them were biased upward.
- F59's closing claim, that the "0.27-0.51 s" remainder exceeds anything placement can save, does not hold: the measured remainder is 152-194 ms, and the re-plans below save 90-358 ms.

**Memory**
- **iPhone:** reported `headroom_mb` 2,087 (cold) and 2,081 (warm) while holding 1,298.6 MiB. The kit's 1,536 MiB budget, not the phone, is its limit.
- **Android:**
  - It reports 3,472 MiB total and a 144 MiB low-memory threshold.
  - Its lowest logged available memory was 494 MiB at an RSS of 1,087 MiB (cold) and 479 MiB at 928 MiB (warm). RSS then peaked at 1,412 and 1,400 MiB.
  - Available memory is logged only on change, so the value at the peak is not recorded. Android was reclaiming memory elsewhere: between the cold run's two readings, RSS rose 738 MiB while available memory fell only 269 MiB.
- **Correction to F59.** This reverses F59's memory picture. The Android phone, which has the larger budget, is the one near its real limit; the iPhone has room its budget does not let it use.

**Re-plan (derived from each run's measured costs; nothing has run)**
- Model: F59's T = Σnᵢcᵢ + c_head + o, with each run's measured remainder held fixed and the F59 memory model (within 0.1 MiB of every allocation here).
- Constraints: a 64 MiB margin per node, at least one layer per node, and a fixed endpoint order.
- Ranges cover the head costing 2.82 or 4.04 layers, and the laptop's mean or median graph.

| Limits | Plan (L / A / I) | cold | warm | Memory change |
|---|---|---|---|---|
| today's budgets | 1 / 21 / 14 | 479-499 ms, 2.0-2.1 tok/s | 423-429 ms, 2.33-2.36 tok/s | Android +315 MiB beyond these runs |
| today's budgets, Android held at 17 layers | **5 / 17 / 14** | 693-700 ms, **1.43-1.44** | 589-591 ms, **1.69-1.70** | iPhone +157, laptop −157 MiB |
| Android held, iPhone budget 2,048 | **1 / 15 / 20** | 452-474 ms, **2.1-2.2** | 396-404 ms, **2.48-2.52** | iPhone +629, Android −157, laptop −472 MiB |

- Both runs pick the same plans. Against each run's own step, 5 / 17 / 14 gains about +16% and 1 / 15 / 20 gains +69-80%.
- Against F59's sweep, the measured points are f = 5.14 and r = 7.88 (cold), and f = 4.11 and r = 6.33 (warm), with the iPhone 2.2× the Android in both.
- Both lie inside F59's full 3B range (1.33-2.46 tok/s). Neither lies in the narrower regime its joint check singled out (f 3.7-4.6 with r 8-12).

**Verified:**
- Both `report.json` files: `node_timing`, `workers`, `phases`, `host_memory`.
- Both `laptop-worker.log` `SC_STATS` series, and the phones' own logs (session-scoped: they span the apps' whole lives).
- `python3 -I docs/evidence/physical-f60-calibration/tools/replan.py`.
- Source read: `native/split/probe.cpp:63`, `:93`, `:124-152`; `scripts/split_cluster.py:790`, `:883`; `scripts/split_launcher.py:166`; `Apps/AndroidWorker/.../WorkerService.java:199` (`new_graphs` is the change in `graph_calls` per sample, not a graph rebuild).

**Not verified:**
- **No re-plan has run on a device.** Each run's step is reproduced by construction, because the remainder is defined from it. The sum model has only been tested on loopback (F59 E3, E5: within 1.3-3.2%).
- Whether the Android phone tolerates 21 layers.
- Whether the iPhone holds 1,928 MiB without Jetsam.
- Whether per-layer cost is the same at other layer counts or over a longer run.
- Whether tokens stay equal when layers move from x86 to ARM.
- What makes the laptop 20% slower in one run.
- Why its prefill graph is 15-22× its decode graph.
- Two runs, one prompt, 15 decode graphs each.

**Consequence:**
- **What the re-plan gives:**
  - The F59 lever is confirmed as the largest available: the laptop stage is half of every token, cold or warm.
  - The lowest-risk test is **5 / 17 / 14**. It grows only the iPhone, by 157 MiB, which its measured headroom covers. It checks the model's prediction (589-591 ms warm) on hardware.
  - The fastest plan within measured memory is **1 / 15 / 20** (about 2.5 tok/s warm). It needs the iPhone's budget raised as well.
  - Both plans also take memory off the 4 GB laptop: 157 or 472 MiB. Both should shorten prefill, which is mostly the laptop's graph.
- **What running them needs:**
  - A shares override separate from the budgets at `split_cluster.py:790`, plus a planned-vs-realized layer-count check. That is F59 step (f), a production change.
  - The probe already accepts any shares.
- **What it does not reach:** 10-20 tok/s is still out of reach. At 1 / 15 / 20 warm, the 152 ms remainder would be about 38% of the token. Its largest known part is the 0.608 MB logits row from the last node (F52, F56). That makes the probe-side sampler (`SC_BACKEND_SAMPLING=1`, loopback only) the next candidate.

## F61 — The F60 1 / 15 / 20 plan is now a kit option for the 3B model, and on loopback it places exactly 1 / 15 / 20 with tokens equal to the reference and allocations within 0.6 MiB of F60's memory model; a plan that does not fit the model is refused instead of passing under another split

**What was built** (commit `339158b`, production code):

- **`--layers L A I`** on the coordinator (`scripts/split_cluster.py:960`). It places exactly that many repeating layers on laptop, Android and iPhone. The output layer goes to the iPhone, as llama.cpp always places it on the last endpoint. Without the option, layers are divided by memory budget as before.
- **`placed_layers`** (`split_cluster.py:599`) mirrors the pinned placement formula (`.deps/llama-split/src/llama-model.cpp:1602-1624` at `4da6337`): float32 running sums normalised into split points, then `std::upper_bound` of `il/(n_layer+1)`. From budgets 768 / 2048 / 1536 on 36 layers it gives laptop 0-6, Android 7-23 and iPhone 24-36, which is what both F60 physical reports recorded. The output layer is logged as `layer 36`, so it appears in the iPhone's list (F60's iPhone "13 layers" are 12 plus the output).
- **`layer_plan`** (`split_cluster.py:616`) sets each split point half a layer inside its boundary and checks the result against `placed_layers` before use. The margin is needed. Proportional shares with no margin misplace **192 of the 946** three-way plans of a 36- or 28-layer model, because float rounding lands on a boundary. With the margin, all 946 are placed exactly (`LayerPlanTests`).
- **The proof gate** (`validate_proof`, `split_cluster.py:699`) now compares the run's own layer log with the plan and names both placements if they differ. Every report records its `placement`, a failed one included.
- **The kit** (`scripts/split_launcher.py:36`) offers one plan, for the 3B capacity model only: laptop 1 / Android 15 / iPhone 20, with the iPhone's budget raised from 1,536 to 2,048 MiB.
  - `prepare_pairing` (`:159`) keeps the token and pin, so only the phone whose budget changed must scan again. The dashboard says so until that phone has joined (`:141`).
  - A join with a stale budget is refused with both numbers and what to do (`split_cluster.py:232`), not "Runtime or memory budget mismatch".
- **No phone app changes.** Both apps take the budget from the QR pairing and accept 64-4,096 MiB (`WorkerModel.swift:325`, `WorkerSession.java:59`). Both keep their native listener's budget until the app restarts (`WorkerModel.swift:363-365`, `NativeHost.java:15-17`), which is why the operator must restart the iPhone app.

**Run on loopback** (`docs/evidence/f61-layer-plan-loopback/`, runtime rebuilt from `339158b`, `build.complete: true`):

| Run | Placement | Allocated, MiB (laptop / Android / iPhone) | Result |
|---|---|---|---|
| 3B, `--layers 1 15 20`, budgets 768 / 2048 / 2048 | 0 / 1-15 / 16-36 | 89.9 / 1,191.1 / 1,927.5 | PASS, tokens equal to `reference-capacity.json` |
| 3B, kit default | 0-6 / 7-23 / 24-36 | 562.2 / 1,348.3 / 1,298.6 | PASS; combined 3,364,962,304 B, the same as F60 |
| Coder 1.5B (28 layers), `--layers 1 15 20` | 0 / 1-12 / 13-28 | — | FAIL, by the placement check |

- F60's memory model predicted 90.5 / 1,191.2 / 1,927.6 MiB for the plan. The measured allocations are within 0.6 MiB.
- The plan still exceeds the largest budget, 2,048 MiB (3,364,438,016 B combined), so it remains a capacity run.
- The Coder run is the negative control. Its tokens matched the Coder reference, so without the new check it would have been a PASS under a placement nobody asked for.

**Verified:**
- `python3 scripts/test_split_cluster.py -v` gives 100 tests, OK. That includes 8 in `LayerPlanTests`, among them the exhaustive 946-plan case and the F60 placement reproduction.
- `python3 scripts/test_split_launcher.py -v` gives 21 tests, OK, 14 before this change.
- `python3 scripts/validate-agents.py` passes.
- The three loopback runs above.
- The dashboard in headless Chromium: the plan is selectable only with the 3B model, the choice resets to the default when another model is picked, and the iPhone notice appears.

**Not verified:**
- **Nothing has run on a device.** The predicted 2.1-2.5 tok/s is F60's derivation, made from two runs on one prompt. Loopback cannot test it: the median token was 419.9 ms with the plan and 420.3 ms without, as expected when all three nodes share one CPU.
- Whether the iPhone holds 1,928 MiB without Jetsam. F60 saw about 2,080 MB headroom at 1,299 MiB.
- Whether the Android phone, now at 1,191 MiB, is safer than at 1,348 MiB.
- Whether tokens stay equal on the devices when 6 layers move from the x86 laptop to the ARM phones. Loopback is x86 throughout.
- That the iPhone app shows a clear message when the laptop refuses its stale pairing. The refusal text is printed in the coordinator log. What the app displays is unchanged and was not checked.
- The Windows kit build. CI builds it; this container cannot.

**Consequence:**
- The next physical step is one 3B run with **Layer split: Speed plan** on the dashboard. Close and reopen the iPhone app first, then scan its new QR code.
- Its `node_timing` tests F60's model directly: the laptop stage should fall from about 344-430 ms to one layer, and the iPhone stage should rise to 20 layers plus the output.
- If tokens differ, that is the x86-to-ARM question, not the plan. The gate has already shown the layers are where the plan put them.
- 5 / 17 / 14 was not added (the operator chose 1 / 15 / 20 only). With `--layers` it is one option away, and `layer_plan` already realises it exactly.

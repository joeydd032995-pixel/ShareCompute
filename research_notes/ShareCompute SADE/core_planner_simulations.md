> Read-only map written on 2026-12-18 for the SADE investigation, from source and recorded evidence. Nothing was built or run to produce it. Line references are into this repository and into the pinned llama.cpp checkout at `.deps/llama-split` (pin `4da6337`, with the four carried patches). The key references used by the report were re-checked against the source; the rest were not independently verified.

# SADE mapping: ShareComputeCore, its tests and the Python simulations

All of this comes from reading source with grep and sed. Nothing was built or run, and no file was edited. Classification labels: **(a)** implemented and executed, **(b)** implemented but never run, **(c)** simulation or research only, **(d)** my inference.

**Headline:** ShareComputeCore, including `StagePlanner`, is **not used at all** by the native llama.cpp split that ran on the operator's devices. Even the Infer Ring app does not call `StagePlanner`. Outside tests, the only caller is `CrossPlatformPool.planRAMPool`.

---

## 1. StagePlanner (`Sources/ShareComputeCore/StagePlanner.swift`)

**Inputs**
- `ModelPlacementSpec` (`:4-34`): `layerCount`, `totalWeightBytes` and `perNodeOverheadBytes`.
  - `bytesPerLayer` is `ceil(total/layerCount)` (`:26-29`).
  - `bytesFor(layers) = layers*bytesPerLayer + overhead` (`:31-33`).
- `[PlannedMember]` (`:43-60`): a profile, a `NodeState` and an optional `Lease`.
- `Epoch`, `now`, and `estimatedStageDuration` (`:184-190`).
- `EligibilityPolicy` (`:62-81`).

**Algorithm**
1. **Eligibility filter** (`eligibleMembers`, `:155-182`). A node passes only if all of these hold:
   - its state allows a required stage (`:161`);
   - it declared consent (`:162`);
   - its trust is at least `.trustedCore` (`:163`);
   - it is not under power duress (`:165-167`);
   - its lease can host `.decodeAuthoritative` for `estimatedStageDuration` (`:169-176`). That check is strict: `estimatedDuration < remaining` (`Lease.swift:71`).
   - Survivors are then sorted by `NodeID` string (`:180-181`). Rank order is lexicographic NodeID, not anything about topology or bandwidth.
2. **Rejections:**
   - no eligible node (`:196`);
   - more nodes than layers (`:197-202`);
   - aggregate capacity below the weight size (`:204-211`), where capacity per node is `max(0, usable - overhead)` (`:57-59`).
3. **Hamilton (largest-remainder) apportionment of layers, weighted by spare memory** (`apportion`, `:267-318`):
   - take floors, then hand out the leftover by largest fraction, ties broken by index (`:295-305`);
   - if every weight is zero, spread layers evenly (`:275-281`);
   - afterwards, move one layer from the largest holder to each node that got zero (`:308-315`).
4. **Contiguous assignment in rank order** (`:218-243`), with a per-node check that `bytesFor(layers) <= usableBytes` (`:224-231`).
5. A `precondition` that coverage is exact (`:246`). The plan is stamped with the epoch passed in (`:248-253`).

**Complexity.** With n eligible nodes:
- filter O(n), plus O(n log n) for the sort (`:181`);
- apportion is O(n log n) for the fraction sort (`:299`), plus O(n·z) for the starvation loop, so O(n²) worst case;
- `assignment(for:)` is a linear search (`:104-106`);
- the cost does not depend on the number of layers, which only appears in arithmetic.

Even at the 15-endpoint ceiling F49 records, the planning cost is negligible (d).

**What it reads from `CapabilityProfile`:**
- `memory.usableBytes` as both weight and feasibility limit (`:57-59`, `:204`, `:225`);
- `declaresCanHostRequiredStage`, `trust`, and `power.isUnderDuress`;
- connectivity and background link only indirectly:
  - connectivity sets the initial `NodeState` (`NodeState.swift:137-144`);
  - the background link caps the lease length (`CapabilityProfile.swift:197-203`, applied at `MembershipService.swift:270`).

**What it never reads:** `runtimeBackends`, `reclaimModel`, `totalBytes`, `dialectVersion`, `Lease.stabilityScore`, and platform.

- `stabilityScore` is documented as "feeding placement preference" (`Lease.swift:30-31`), but grep shows it is only written, never read, in the planner.
- **No compute-throughput, bandwidth or latency field exists** anywhere in `CapabilityProfile` (`:152-167`; the deliberately omitted fields are listed at `:146-151`).

**Homogeneous layer cost: yes.** Every layer costs the same `bytesPerLayer`. Embeddings, the output head and KV cache are folded into a flat per-node overhead charged to every node. The plan places only `.decodeAuthoritative` (`:172`), so prefill and decode are never placed separately.

**Contiguous partition: yes.** One contiguous range per rank, ranks in NodeID order, full coverage, at least one layer each (`:99`, `:246`, `:308-315`). It is a memory-proportional contiguous partition. It is not compute-aware and not communication-aware.

---

## 2. CapabilityProfile, CrossPlatformPool, PlatformKind

**Capability classes in `CapabilityProfile.swift`:**

| Class | Values | Lines |
|---|---|---|
| `ConnectivityClass` | coreDesktop, elasticMobile, opportunisticMobile | `:23-30` |
| `BackgroundLinkModel` | desktopUnrestricted, androidForegroundService, iosSuspended | `:33-37` |
| Lease cap from background link | 300 s, 120 s, 30 s | `:197-203` |
| `MemoryReclaimModel` | 4 cases | `:40-49` |
| `RuntimeBackend` | 8 cases | `:51-60` |
| `TrustLevel` | 0 to 2 | `:62-70` |
| `StageType` | 5 cases; prefill, decodeAuthoritative and kvStore are "required" | `:73-90` |
| `PowerProfile` duress | thermal at least `.serious`, or battery below 20% when unplugged | `:124-128` |

`PlatformKind` (`PlatformKind.swift:9-30`) has windows, macos, ios and android. There is **no `linux`**, and `allRequired` is all four (`:20`).

**`CrossPlatformPool`** (`CrossPlatformPool.swift:37`):
- wraps `MembershipService` and `StagePlanner` with platform-to-node side maps (`:43-44`);
- enforces **one seat per platform**: a second node of the same platform drains the first (`:91-92`, `:100-104`);
- `planRAMPool` (`:211-253`):
  - returns nil unless all four platforms are present (`:216`);
  - calls `tick` itself, so planning has a membership side effect (`:220`);
  - returns nil if the epoch change was deferred by the dwell time (`:222-228`);
  - returns nil unless every platform received a shard (`:245-248`).
- `SimulatedPlatformPeer` (`:257-333`) holds stock profiles: Windows 16 GB, macOS 32 GB, iOS 6 GB, Android 8 GB.
- Transport errors are swallowed with `try?` (`:121-122`, `:154`, `:171`, `:194`).

**Worker equivalence classes: none.**
- Nodes are distinct by `NodeID`.
- Identical-capacity nodes get **different** layer counts, deterministically, through the index tie-break (`StagePlanner.swift:299-301`). The test comment at `StagePlannerTests.swift:52-55` says so explicitly.
- `ConnectivityClass` is the nearest thing to a class, and it only drives the state and lease.
- The one-seat-per-platform rule is the opposite of interchangeable workers: two Android phones cannot both join.

**(d)** For the operator's real kit (laptop, Android, iPhone, no Mac), `planRAMPool` always returns nil because macOS is in `allRequired`.

---

## 3. MembershipService, Epoch, Lease, NodeState, RingWatchdog

**Epoch** (`Epoch.swift:11-30`) is a UInt64 that only increases (`next()`, `:21-23`).

**Where the epoch changes.** Only in `MembershipService.tick(at:)` (`MembershipService.swift:241-255`), and only when the set of planning node IDs differs from the last epoch's set and the dwell time has passed. The dwell defaults to 5 s (`:20`) and exists because "every epoch change costs a model reload" (`:13-14`). On a change, leases are reissued against the new epoch (`:248`, `:287-297`). Otherwise `epochChangeDeferred` is emitted (`:250-253`).

**What makes a node leave the planning set:**
- Eviction after 3 consecutive missed heartbeats (`:19`, `:226-231`); the heartbeat interval defaults to 2 s (`:18`).
- Lease expiry (`:233-238`). A lease is `min(60 s, OS cap)` (`:270`) and is renewed on each successful heartbeat (`:164-172`).
- A drain. A draining node is moved to suspended at the very **next tick** (`:217-222`), so a drain gives zero time for anything else to happen.

**NodeState** (`NodeState.swift`):
- `canHostRequiredStage` is true only for `activeCore` and `activeElastic` (`:25-32`).
- `participatesInPlanning` also includes `opportunistic` (`:35-42`).
- Transitions are at `:71-125`. Backgrounding always goes to draining (`:87-90`). A returning node comes back as opportunistic (`:83`).

**RingWatchdog** (`RingWatchdog.swift`) has three phases: running, reforming and terminal (`:118-122`). It knows nothing about epochs.
- A stall alone never counts as loss (`:109-111`, `:279-283`).
- A loss is confirmed only after 2 s with no further progress (`:266-276`), and that starts re-formation.
- Re-formation is bounded at 30 s and 3 attempts (`:79-89`, `:215-226`, `:256-259`).
- `beginGeneration` refuses new work while reforming or terminal (`:288-301`).

**When a plan could be (re)selected:**
1. On `epochChanged`.
2. While the watchdog is reforming: the Infer Ring app replans at `RingCoordinator.swift:225-247`, then `ModelManager.reloadAfterReformation`.
3. Between generations, at `beginGeneration`.
4. Never inside a generation: every token is an all-ranks barrier (CLAUDE.md fact 2).

On the native split, the plan is fixed when the probe loads the model (`probe.cpp:89-95`) and lives for that probe process. Each run is one bounded subprocess producing exactly one generation (`split_cluster.py:525-544`, `:776`, `:811`).

**Invariants any new planner must respect:**

| # | Invariant | Where |
|---|---|---|
| I1 | Full, contiguous, exactly-once coverage, sorted by rank | `StagePlanner.swift:99`, `:246` |
| I2 | At least one layer per rank | `:197-202`, `:308-315` |
| I3 | Per-node and aggregate memory feasibility | `:204-211`, `:224-231` |
| I4 | Deterministic and order-independent, so every node derives the same ranks | `:180-181`, `:295-296`; test `StagePlannerTests.swift:344-370` |
| I5 | Eligibility rules, including the strict lease-headroom check | `:155-182`; `Lease.swift:64-72` |
| I6 | Plans and leases are scoped to an epoch; never plan new membership under the old epoch | `MembershipService.swift:285-297`; `CrossPlatformPool.swift:222-228` |
| I7 | Anti-flap: dwell time and 3-miss hysteresis | `MembershipService.swift:9-14` |
| I8 | Watchdog bounds; stall is not loss | `RingWatchdog.swift` as above |

**Gaps a new planner would inherit — all (d):**
- **G1. The plan can change within one epoch.** Power duress (`NodeState.swift:101`), a duress profile refresh (`MembershipService.swift:136-143`), or lost lease headroom each remove a node from `StagePlanner` eligibility without changing the planning set. So no epoch bump happens, and two `plan()` calls can return different world sizes stamped with the same epoch. No test covers this.
- **G2.** `Lease.canHost` never checks `lease.epoch` (`Lease.swift:64-72`). Only the reissue on epoch change guards against a stale-epoch lease.
- **G3.** A node whose usable memory is at or below the overhead gets weight 0. The starvation fix-up forces it one layer, and the per-node check then fails the whole plan rather than excluding that node (`:57-59`, `:308-315`, `:225-231`).
- **G4.** The iOS lease is at most 30 s and the headroom check is strict. A stage estimate covering a whole generation (the 3B runs took 140-556 s per CLAUDE.md F43/F45) can therefore never be placed on the iPhone. "Stage duration" would have to mean per token or per lease window.

---

## 4. Does the native split use ShareComputeCore? No.

- A grep for `ShareComputeCore`, `StagePlanner`, `ShardPlan`, `CapabilityProfile`, `MembershipService`, `RingWatchdog` and `CrossPlatformPool` over `native/`, `scripts/split_*.py`, `Apps/AndroidWorker` and `Apps/ComputeWorker` returns **zero hits**.
- The iOS worker's `project.yml` builds only `Sources/` plus `RuntimeRevision.swift` and links `-lsc-worker-core -lggml…` (`Apps/ComputeWorker/project.yml:9-20`). Its `epoch = UUID()` (`WorkerModel.swift:270`) is a private session token, unrelated to the core.
- The `three-device-split.yml` workflow does not reference the core.

**What actually places layers (a, executed on the devices):**
- `split_cluster.py:32` fixes the order `NODES=('laptop','android','iphone')`.
- `:789-790` sets `shares = budget_mib` per node.
- `probe.cpp:66` caps endpoints at 3; `:90-93` uses layer split mode with `tensor_split = shares`.
- Inside llama.cpp (`.deps/llama-split/src/llama-model.cpp:1602-1620`, `:1630-1637`), layer *il* goes to the device found by `upper_bound` over cumulative share fractions at `il/(n_layer+1)`. The input layer stays on the client CPU and the output head takes one slot. This is also memory-proportional and contiguous, but it is **not** Hamilton apportionment, it does not subtract overhead, and it has no per-node check. The per-worker budget is enforced at the worker instead (`llama-budget.patch:32-56`; `worker.cpp:91-92`).
- The native split has no epochs and no leases; it drops a session after 10 s without a heartbeat (`split_cluster.py:113-114`).

**Who uses the core:**
- `StagePlanner.plan` is called only by `CrossPlatformPool.swift:236` and by the tests.
- `planRAMPool` is called only by the tests and by `Sources/FourPlatformDemo/main.swift:103`.
- **Infer Ring** imports the core but uses only `MembershipService`, `RingWatchdog` and `CapabilityProfile` (`RingHealthMonitor.swift:55-67`, `:166-197`, `:266-290`). It never reads `.epoch`, `epochChanged` or `planningMembers`.
- Infer Ring's shard assignment is still the old F5 algorithm (`ModelManager.swift:626-652`): truncating division at `:639`, a 1 GB fallback at `:638`, and the leftover dumped on the last rank at `:646`. **This contradicts** the doc comments at `ModelManager.swift:83-88` and `RingCoordinator.swift:244-245`, which say it already carries `StagePlanner`'s fixes.

---

## 5. The Python scripts are simulations

| Script set | What is real | What is fake |
|---|---|---|
| `four_platform_pool_*` | UDP multicast discovery on 239.255.77.77:37777 and a multi-process TCP join on loopback (`four_platform_pool_lib.py:1-30`) | Stock RAM profiles (`:17`), no runtime, no heartbeats or leases |
| `inference_pipeline_*` | A TCP activation ring frontend → workers → frontend (`inference_pipeline_peer.py:321-323`) | Compute: `sleep(min(0.05, 0.0005·layers))` plus a SHA-256 fold (`inference_pipeline_lib.py:358-368`) |
| `portable_dual_topology_*`, stub backend | Same pattern with two seats, ios and windows (`portable_dual_topology_lib.py:42-58`) | Same fake compute (`:385-395`) |
| `portable_dual_topology_*`, llamacpp-rpc backend | A real llama.cpp run on one host: one `ggml-rpc-server` with `-ngl 99` (`portable_dual_topology_rpc.py:300-315`, `:403-420`) | **The Python plan is accepted and then ignored** (`portable_dual_topology_peer.py:201-215`); no layer split is passed to llama.cpp |

Details:
- **Four-platform pool:** each hub process draws one random epoch (`four_platform_pool_hub.py:45`) and plans 48 layers over 24 GB at `:183-185`. The plan is a **Python mirror** of `StagePlanner`, not `StagePlanner` itself (`four_platform_pool_lib.py:59-107`). It differs: weights are floored at 1 (`:97`) and `plan_shards` has no per-node check.
- **Inference pipeline:**
  - Each hop carries 4,096 B of activation plus a 28 B header, a 2 B length and a 12 B epoch string, about 4,138 B in total (`:52-55`, `:288-302`).
  - The frontend waits for token t's result before sending t+1 (`inference_pipeline_peer.py:256-300`). The next input does not depend on that result (`:263`), so neither the autoregressive dependency nor cross-token pipelining is modeled.
  - Every device gets the same per-layer cost, so compute heterogeneity is absent.
  - Rank 0 is forced to be the frontend (`inference_pipeline_lib.py:196-200`). Aggregate and per-shard RAM checks are at `:202-226`.
- **Execution evidence:** none of these scripts appears in any CI workflow, and the repository holds no recorded output or evidence for them. The docs mark their own pieces "Real" (`docs/INFERENCE-PIPELINE-SIM.md:11-22`; `docs/PORTABLE-DUAL-TOPOLOGY-SIM.md:13-25`).
- **The Swift `FourPlatformDemo`** is built by CI's `swift build` but never run in CI, and uses an epoch dwell of 0 (`main.swift:46`).
- **The simulations' topology differs from the runtime's:** they pass activations directly between workers, while llama.cpp RPC routes everything through the laptop (F49).

---

## 6. What a SADE subsystem may read, and must not change

**Safe read-only inputs:**
- `MembershipService.planningMembers` (`:101-106`), `.epoch` (`:94`) and the `MembershipEvent` stream (`:37-46`);
- `CapabilityProfile` fields, `ShardPlan` and `RingHealth`.

**Must not change:**
- The core imports only Foundation (all 12 files) — no new dependency.
- `MembershipService` does no I/O and owns no timer (`:61-66`). Transport stays injected (`RingTransport.swift:21-27`).
- Plans must stay deterministic and order-independent (I4). Any equivalence-class canonicalisation must be a pure function that every node computes identically.
- I1 to I8 above.

**Where real savings would have to live (d):**
- The core never touches the data plane: "Model weights and token streams stay on the runtime adapters" (`RingTransport.swift:5-6`).
- Its control traffic is small: one heartbeat per peer every 2 s and epoch changes at least 5 s apart.
- The cost per token is in the logits (0.608 MB a token) and about 8 KB of activations per hop (F52). The cost of re-planning is the model reload, about 98 s of one-at-a-time loading (F48). These figures are from CLAUDE.md and I did not re-verify them.
- So SADE inside ShareComputeCore could only reduce scheduling decisions, which is not the goal. Any real reduction in bytes, round trips, copies or syncs has to go in `native/split` (`probe.cpp`, the llama patches, `split_cluster.py`), and the core is not even linked there today.
- The `CapabilityProfile` fields a compute-aware planner would need (throughput, bandwidth, per-layer cost) do not exist and would have to be added.

---

## Classification table

| Component | Class | Evidence |
|---|---|---|
| Core types plus about 80 XCTest methods (12+16+14+21+17 by grep; CLAUDE.md says 67) | (a) in CI on Linux; not run by me | `.github/workflows/core.yml:41-44` |
| `StagePlanner` inside any app or runtime | not used | §4 grep |
| `CrossPlatformPool`, `SimulatedPlatformPeer` | (a) tests, (c) simulated peers | `FourPlatformPoolTests.swift` |
| `FourPlatformDemo` (Swift) | (b) built in CI, never run | `core.yml`, `main.swift` |
| Infer Ring `RingHealthMonitor` (membership and watchdog) | (b) compiles in Apple CI, never run | CLAUDE.md; `RingHealthMonitor.swift:55-67` |
| Infer Ring shard assignment | (b), the F5-defective algorithm | `ModelManager.swift:626-652` |
| Python `four_platform_pool` | (c) real loopback sockets, simulated runtimes, no recorded run | `four_platform_pool_lib.py:1-30` |
| Python `inference_pipeline` and `portable` stub | (c) real TCP ring of fake 4 KB activations, fake compute | `inference_pipeline_lib.py:358-368` |
| `portable` llamacpp-rpc backend | real one-host llama.cpp, plan ignored; no recorded run | `portable_dual_topology_peer.py:201-215` |
| Native split layer placement | (a) on physical devices: budget-proportional `tensor_split` in llama.cpp | `split_cluster.py:789-790`; `probe.cpp:90-93`; `llama-model.cpp:1602-1637` |
| Gaps G1-G4, and §6's "where savings would live" | (d) | code reading |

**Other doc-versus-code mismatches:**
- `docs/FOUR-PLATFORM-CONNECT.md:103` says apportionment is "Real (StagePlanner)". That is true only for the Swift demo; the Python demo uses a mirror.
- There is no `linux` in `PlatformKind`, so the core cannot represent a Linux laptop.

**Not verified:** no test, demo or simulation was run. The test count is from grep; the per-run timings and byte counts are quoted from CLAUDE.md.

Files referenced, all under `/home/user/ShareCompute/`: `Sources/ShareComputeCore/*.swift`, `Tests/ShareComputeCoreTests/*.swift`, `Apps/InferRing/InferRing/Services/{ModelManager,RingCoordinator,RingHealthMonitor}.swift`, `Apps/ComputeWorker/project.yml`, `native/split/probe.cpp`, `scripts/split_cluster.py`, `.deps/llama-split/src/llama-model.cpp`, and `scripts/{four_platform_pool,inference_pipeline,portable_dual_topology}_*.py`.
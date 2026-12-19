# Progress log

## Session 1 — 2026-08-07

### Environment
- Container is **x86_64 Linux (Ubuntu 24.04)**. No macOS, no Xcode, no Apple Silicon.
- No Swift toolchain present at start → installed **Swift 6.1.2** to `/opt/swift`.
- Consequence: `ShareComputeCore` is fully buildable and testable here; the Xcode project and
  anything importing MLX or UIKit is not.

### Done
1. Vendored `infer-ring-main` → `Apps/InferRing/` (unmodified).
2. SPM workspace with a dependency-free `ShareComputeCore` target.
3. Planning files per `planning-with-files`.
4. `CapabilityProfile`, `Lease`, `Epoch`, `NodeState` + `NodeStateMachine`, `RingClock`.
5. `StagePlanner` replacing `ModelManager.assignShardMetadata`.
6. `MembershipService` — epochs, leases, heartbeat hysteresis, anti-flap dwell.
7. **Spikes A and B — both answered from source, both failed.** See `findings.md`.

### Test results

`/opt/swift/usr/bin/swift test` — **46 tests, 0 failures.**

| Suite | Tests |
|---|---|
| `NodeStateMachineTests` | 14 |
| `StagePlannerTests` | 17 |
| `MembershipServiceTests` | 15 |

Includes two 500-iteration property tests over apportionment (exact coverage; no node exceeding
the ceiling of its proportional entitlement).

### Notable events

**A test caught a design flaw in my own algorithm.** The first `apportion` implementation granted
every node one layer up front and divided the remainder by weight. On a 30 GB / 6 GB ring over 36
layers that yielded 29/7 instead of 30/6 — systematically pushing layers *toward* the
memory-constrained device, a milder form of the very defect being fixed. Corrected to apportion
the full total by weight first, applying the minimum-one-layer rule afterwards by taking from the
largest holder.

**Both spikes failed, and the plan's gate fired.** Rather than run them on hardware I do not have,
I read the pinned sources: the `N1k1tung/mlx-swift` fork at `ios-distrib-0.3.0` and upstream
`ml-explore/mlx` at the pinned submodule commit `38ad257`. The answers were unambiguous at source
level — no group-free API and a process-lifetime static cache in `distributed::init` (Spike A);
abandoned promises with no exception on the ring backend's abort path (Spike B).

Phase 5 (adapter wiring) was **not** started as a result. The approved plan gated on Spike A and
said to stop and re-plan if it failed.

### Errors encountered

| Error | Attempt | Resolution |
|---|---|---|
| `swift: command not found` | 1 | Installed Swift 6.1.2 for Ubuntu 24.04 |
| SPM: "target has overlapping sources" | 1 | Test target directory did not exist yet; created `Tests/ShareComputeCoreTests/` |
| `XCTAssertEqual(_:_:accuracy:)` rejects optionals | 1 | Made the tests `throws` and used `try XCTUnwrap` |
| Apportionment biased toward the smallest node | 1 | Reordered: apportion by weight first, apply the min-one-layer floor afterwards |
| `git sparse-checkout init -q` — unknown switch | 1 | Dropped `-q`; the subcommand does not accept it |
| MLX not in `Package.resolved` | 1 | Xcode stores branch-pinned remote packages in `project.pbxproj`; found the forks there |

---

## Session 2 — option 3: detection without re-formation

Direction chosen after the spikes failed: report the failure, do not attempt to repair the ring.

### Done
1. `main` created as an orphan baseline holding the vendored infer-ring app, so the PR diff shows
   only new work. Feature branch rebuilt on top of it, tree verified byte-identical before pushing.
   PR #1 opened.
2. `RingWatchdog` in the core — **12 tests**. Total now **58, 0 failures**.
3. Adapter wiring: `RingHealthMonitor`, `/drain` endpoint and client call, heartbeats via the
   previously-unused `/ping`, discovery kept alive past MLX init, generation abandonment, fail-fast
   on new requests, `RingLostBanner`.

### Test results

`/opt/swift/usr/bin/swift test` — **58 tests, 0 failures.**

| Suite | Tests |
|---|---|
| `NodeStateMachineTests` | 14 |
| `StagePlannerTests` | 17 |
| `MembershipServiceTests` | 15 |
| `RingWatchdogTests` | 12 |

Adapter files pass `swiftc -parse` (syntax only). **Not type-checked, not built** — no macOS, no
Xcode, no MLX here.

### Notable events

**A test caught a second design flaw of mine.** `RingWatchdog.isTerminal` only flipped inside
`evaluate(at:)`, so `beginGeneration` could admit a request into an already-dead ring — precisely
the hang the type exists to prevent. Fixed by having `beginGeneration` confirm any overdue loss
first.

**Chose not to add a shared ring secret.** The plan called for one to protect membership-mutating
endpoints. The only such endpoint in option 3 is `/drain`, and a secret would need a key-exchange
UX that is a product decision, not mine. Restricting `/drain` to self-announcements — verified
against the connection's remote address — closes the specific hole being opened, with no new
dependency and no new UX. Broader control-plane auth stays open.

**Did not edit `project.pbxproj`.** Adding the local package by hand-editing a generated project
file that cannot be opened or built here risks leaving the app unbuildable. Documented as a manual
Xcode step instead.

### Errors encountered (session 2)

| Error | Attempt | Resolution |
|---|---|---|
| Edit to `RingCoordinator` failed — string not found | 1 | Assumed 20-space indentation; actual was 16. Re-read via grep with context and matched exactly |
| `grep: No such file or directory` on a path that existed | 1 | Bash cwd had reset between calls; used an absolute path |
| `RingWatchdog.isTerminal` stale unless `evaluate` was called | 1 | `beginGeneration` now confirms overdue loss before answering |

### Next

See "Next actions" in `task_plan.md`.

---

## Session 3 — milestone 2, stage 1

### Done
1. `main` made the default branch (by the user), which restored CodeRabbit auto-review.
2. `project.pbxproj` wired to `ShareComputeCore` as a local package — the manual step deferred in
   session 2, done once the file contents were available.
3. **Stage 1 MLX patch**: `Patches/mlx/0001-ring-fail-instead-of-hang.patch` plus a standalone
   verification harness.

### Verification

- `g++ -fsyntax-only -std=c++17` over the patched `ring.cpp` and `ops.cpp` — clean. (MLX's own
  headers compile on Linux with the `json`/`fmt` headers vendored in mlx-swift, which was an
  unexpected and very useful discovery: it means the patch can be compile-checked here.)
- `Patches/mlx/tests/socket_thread_failure_test.cpp` — **16 checks, all passing**, against real
  `socketpair` sockets, including closing the peer end to drive the `r == 0` path directly. Every
  wait is bounded so a regression is reported rather than reproduced as a hang.
- `ShareComputeCore` — still 58 tests, 0 failures.

### Notable events

**The planned approach was wrong and the research caught it.** The plan said "make `ring.cpp`'s
abort path throw". Reading `mlx/backend/cpu/encoder.h` showed `CommandEncoder::dispatch` has no
`try`/`catch` and hands tasks to `scheduler::enqueue` — so that change would have converted a hang
into `std::terminate()` on a shipping App Store app. Separately, all ten future sites use `wait()`,
which discards exceptions, so fixing the promises alone would have produced silent corruption.
Both were found before writing code, not after.

**The harness pins the bug, not just the fix.** Its final case mirrors the *unpatched* worker and
asserts that it hangs. Without that, the suite would prove the new code works but not that the old
code was broken.

**Did not fork the upstream repos.** Creating repositories under the user's GitHub account is their
decision, so Stage 1 is held as an appliable patch file with instructions.

### Errors encountered (session 3)

| Error | Attempt | Resolution |
|---|---|---|
| `Edit` refused: "File has not been read yet" on the mlx sources | 1 | Read the target ranges first; the tool requires it even for files outside the project |
| `git sparse-checkout set mlx/scheduler.h` — "not a directory" | 1 | sparse-checkout takes directories; widened to the parent instead |

---

## Session 4 — Milestone 2 Stage 2: the group becomes rebuildable

### What was built

Three coupled patches, one per repository in the build chain:

| Patch | Change |
|---|---|
| `Patches/mlx/0002-distributed-finalize.patch` | `init`'s function-local static moves behind a `backends()` accessor; new `bool finalize()` |
| `Patches/mlx-c/0001-export-group-free-and-finalize.patch` | Public `mlx_distributed_group_free` (private inline helper already existed) + `mlx_distributed_finalize` |
| `Patches/mlx-swift/0001-free-group-and-expose-finalize.patch` | `deinit` restored; `static func finalize() -> Bool` |

Plus `Patches/README.md` as the entry point for the whole chain, per-repo READMEs, and
`Patches/mlx/tests/group_finalize_test.cpp`.

### Test results

| Check | Result |
|---|---|
| `ShareComputeCore` | 58 tests, 0 failures |
| `tests/socket_thread_failure_test.cpp` (Stage 1) | 16 checks, all pass |
| `tests/group_finalize_test.cpp` (Stage 2) | 27 checks, all pass |
| `g++ -fsyntax-only` — `distributed.cpp`, `ring.cpp`, `ops.cpp`, `distributed_group.cpp` | all clean, from pristine checkouts with patches applied in order |
| `swiftc -parse` — `DistributedGroup.swift` | clean (**syntax only** — does not resolve `import Cmlx`) |
| `git apply --check` — all four patches against pristine pinned checkouts | all apply |

### Notable events

**The test corrected the design, not review.** The first `finalize()` cleared the cache and then
reported via `weak_ptr::expired()`. Writing the case for "what happens on a failed teardown" showed
the result was worse than the bug being fixed: the old group leaves the cache but keeps running its
socket threads, so the next `init()` builds a *second* live ring in the same process. Rewritten to
check every impl's use count **before** clearing, so a failed `finalize()` is inert. The doc comments
had already been written asserting the wrong consequence.

**A negative control, not just a green compile.** The mlx-c half was compiled against the *unpatched*
MLX header as well as the patched one. It fails with `'finalize' is not a member of
'mlx::core::distributed'`, which is what makes the passing compile evidence that the two halves agree
on the symbol rather than two changes that merely look consistent.

**Bumping the mlx-c submodule was considered and rejected.** Upstream HEAD does export
`mlx_distributed_group_free`, but it redesigned the whole distributed API to out-param plus `int`
status, so every mlx-swift call site would change against an MLX version the app has never built
against — and `mlx_distributed_finalize` still would not exist. A ten-line patch at the known-good
pin is smaller and more verifiable.

**Two findings recorded.** F13: `ios-distrib-0.3.0` is a **tag**, and `project.pbxproj` asks for it
as a branch — which matters when Stage 3 repoints at the forks. The submodule pins Stage 1 and 2 were
written against are confirmed correct. F14: the loaded model retains the ring through the sharded
layers, so Stage 3's `teardown()` must release `ModelContext` before calling `finalize()`.

### What is still unverified

Unchanged from session 3, and it is the larger half. None of the four patches has been built as part
of MLX, linked, run on Apple hardware, or exercised against a real multi-device ring. Specifically
for Stage 2: nothing here shows that `~RingGroup()` and `~SocketThread()` complete promptly and
without deadlock against real sockets whose peer has already left — the harness stub has a trivial
destructor. That is the first thing to check on hardware.

### Errors encountered (session 4)

| Error | Attempt | Resolution |
|---|---|---|
| `Edit` refused: "File has not been read yet" on `distributed.cpp` | 1 | Read the file first — same lesson as session 3, on a file re-opened after a context break |
| Assumed the pinned mlx-c already exported `mlx_distributed_group_free` | 1 | The attached clone was at HEAD, not the pin. Fetched `0726ca9` and diffed: only the *private* helper existed there |
| Documented `finalize()`'s failure mode wrongly in three places | 1 | The test disproved it before commit; implementation changed and comments rewritten |

### Review round 1 (CodeRabbit, PR #3)

Ten actionable comments. One was a real defect in the patch; the rest were documentation.

**The cache was not thread-safe — valid, and worse than reported.** `finalize()`'s `clear()` racing
`init()`'s `find`/`insert` is undefined behaviour, but the sharper problem is that the
check-then-clear was not *atomic*: a concurrent `init()` could hand out a `Group` in the window
between the use-count check and the clear, so `finalize()` would destroy an impl the caller had just
taken a reference to — the exact case the check exists to prevent. Upstream's `find`/`insert` were
already unsynchronised; `finalize()` made it consequential.

Fixed with one mutex covering both functions, held across group construction in `init()` (so two
threads cannot each build a ring) and across the destructor joins in `finalize()`. The join-under-
lock is safe only because the ring's socket workers never re-enter `distributed.cpp`; that is now a
comment in the patch, because a future change could break it.

Verified rather than asserted: a new bounded concurrency case (4 × `init` against 2 × `finalize`,
200 ms, asserting at most one live group) is **TSan-clean**, and deleting the two `lock_guard` lines
makes the same case report **43 data races**. Harness now 31 checks.

The mutex protects the cache, not the caller's handles — a `Group` copied on another thread still
moves a use count without touching the cache. The header says so rather than implying the lock makes
`finalize()` fully thread-safe.

**Documentation fixes.** The `Patches/README.md` apply block was genuinely broken: successive
`cd`s nested, so mlx-c would have been cloned inside mlx. Rewritten with sibling clones in subshells
and *executed end to end* to confirm, along with the compile and negative-control commands, which
were placeholders (`<file>`, `...`) rather than runnable. mlx-swift now checks out the immutable
commit with the tag verified against it first, since a tag can move. Also documented `finalize()`'s
release-then-check ordering in `Patches/README.md` and `task_plan.md` (release *every* handle —
`ModelContext` and `MLXManager.group` — then check the `bool`); corrected a stale "15 checks" in the
session 3 entry to 16; removed a superseded "remains impossible" line in `task_plan.md`; labelled
three unlabelled fenced blocks.

**Not taken: a Swift lifecycle regression test.** Asked for an XCTest asserting ARC calls
`mlx_distributed_group_free`, that both C symbols link, and that release → `finalize()` → re-init
yields a new group. It is the right test and it cannot run here — no macOS, no Xcode, and the Swift
half has never been type-checked. Committing an unrunnable test file would assert coverage this
container cannot back. It is instead written up as a required hardware test in `task_plan.md`.

## Session 5 — Stage 3, and the patches reach a build

Milestone 2's last stage, plus the step that had been sitting in `task_plan.md`'s next-actions since
Stage 2: getting the patches somewhere the app can actually resolve them.

### Stage 3 — epoch re-formation

`RingWatchdog` no longer ends at `.lost`. `RingHealth` gained `.reforming(RingLossReason, since:)`,
`.lost` gained a `RingFailureCause?`, and the host reports outcomes back through
`reformationSucceeded/Failed/Unavailable(at:)`. Failure detection stays a pure function of injected
time — the watchdog still owns no timer and performs no I/O.

The adapter follows F14's required order: release `ModelContext`, release `MLXManager.group`,
`finalize()`, check the `Bool`, re-`init()` **only on `true`**. `ModelManager` gained
`releaseModelForReformation()` and `reloadAfterReformation()`, which re-plans through the existing
`assignShardMetadata` rather than constructing shard metadata itself.

Core tests 58 → 67, green on Linux.

### The gate — F20

Both Xcode jobs failed on `Manager.swift:58: type 'DistributedGroup' has no member 'finalize'`.
The patches had never been applied to anything the build resolves: `project.pbxproj` pointed at
unpatched `N1k1tung/mlx-swift`, and `Patches/README.md` said the forks were where the patches were
"meant to land". Stage 3 had been written against an API that existed only as a patch file, and
`swiftc -parse` could not have caught it — it resolves no imports.

Fixed by gating on `MLX_HAS_FINALIZE`, with `RingError.finalizeUnavailable` distinct from
`handlesOutlivedTeardown` (one means the operation does not exist in this build, the other means a
handle survived — different diagnoses) and a terminal `reformationUnavailable`, since retrying
cannot conjure a missing symbol. On unpatched MLX the app degrades to exactly Milestone 1, which is
all unpatched MLX can do.

A second CI round caught `RingManagementView.swift` — the `.lost` arity change. Services had been
audited, views had not.

### The forks

`Patches/land-on-forks.sh` applies all four patches in dependency order (mlx before mlx-c, because
the mlx-c patch calls `mlx::core::distributed::finalize()`), repoints mlx-swift's two submodules —
both the gitlink and `.gitmodules`, since the patched commits exist only in the forks — and refuses
to overwrite an existing remote branch. Run with `--push`:

| Fork | Branch | Tip |
|---|---|---|
| `mlx` | `sharecompute/stage1-2` | `18e53a6f9b88` |
| `mlx-c` | `sharecompute/export-finalize` | `55a61ffbe301` |
| `mlx-swift` | `sharecompute/free-and-finalize` | `01b72119cc77` |

`project.pbxproj` then repointed at the mlx-swift branch with `MLX_HAS_FINALIZE` defined at project
level for both Debug and Release. Setting it in CI alone would have left local Xcode builds
compiling the `#else` while CI compiled the `#if` — a divergence worse than the gate it replaces.
Three lines changed; brace and paren counts and `objectVersion` verified identical against a
pre-edit baseline.

### Verified this session

- `swift test` — 67 core tests green on Linux.
- The four patched translation units compile (`g++ -fsyntax-only -std=c++17`) **from the tree
  SwiftPM checks out**, not from a local patch application, with the negative control still firing.
- The fork chain resolves the way SwiftPM resolves it: full clone of the mlx-swift branch (422
  commits, `c53d302` as parent, `fsck` clean), then `git submodule update --init` checking out both
  fork tips. Full clone rather than shallow on purpose — `land-on-forks.sh` pushes a `--depth=1`
  fetch into a fork whose network is `ml-explore/mlx-swift`, so a truncated base history would pass
  a shallow fetch and fail only later inside SwiftPM. It did not.
- `DistributedGroup.finalize()` in the resolved tree is `public static func finalize() -> Bool`,
  matching the call at `Manager.swift:58`.

### Not verified

**The macOS jobs for the repoint had not finished when this was written.** Nothing in this
repository can establish either half of what they test: that SwiftPM resolves the patched fork past
the `mlx-swift` identity conflict F16 recorded, and that a patched MLX compiles under a real Apple
toolchain. `g++ -fsyntax-only` on Linux is not `clang` targeting arm64-apple.

Beyond that, unchanged and still the larger half: no ring has ever formed, no re-formation has been
observed, and none of the four patches has been *run*. Re-formation needs two Apple devices.

### Errors encountered (session 5)

| Error | Attempt | Resolution |
|---|---|---|
| Stage 3 written against `DistributedGroup.finalize()`, which no build had | 1 | Gated behind `MLX_HAS_FINALIZE`; recorded as F20. The root fix was landing the patches |
| `.lost` arity change missed in `RingManagementView.swift` | 2 | Audited services but not views; fixed and swept the whole app for both cases |
| `RingHealthMonitor` used `Ring` symbols without `import Ring` | 1 | Found by auditing imports against symbol usage — F18's exact failure mode |
| Fabricated a `ShardMetadata` initialiser that does not exist | 1 | Checked the real signature instead of trusting `swiftc -parse`; moved the reload into `ModelManager`, which owns the planning |
| `reformRing` marked `@MainActor` on a nonisolated class | 1 | Would force cross-domain access to a non-`Sendable` `ModelManager`; attribute removed |
| `git checkout -- .claude/skills/` destroyed uncommitted work | 1 | Harmless only because the files were untracked. Reapplied, and switched to per-file backups |
| Concluded from a `grep -A6` window that upstream had removed `ggml_abort`'s `abort()` | 1 | Read the whole function: the `abort()` sits past a callback block. F15 stands, and Phase 4.2 would have been deleted on the strength of a six-line window |
| Nearly agreed that `ios-distrib-0.3.0` does not exist, on `git ls-remote --heads` returning empty | 1 | It is a **tag**. Same trap as F13, twice in one session — `--heads` filters tags out |

## Session 6 — the patched MLX builds

Short session, one result: **all five patches compile as part of MLX under a real Apple toolchain,
and the new C symbols link.** That retires a caveat this project has carried since Stage 1.

### Two CI rounds

**Round one** (fork at `01b7211`) failed with two errors and no others:

```
DistributedGroup.swift:22:9: cannot find 'mlx_distributed_group_free' in scope
DistributedGroup.swift:69:9: cannot find 'mlx_distributed_finalize' in scope
```

It settled two open questions on the way down, both worth separating from the failure. SwiftPM
**resolved** the patched fork — the `mlx-swift` package-identity conflict F16 recorded did not bite,
so the recorded fallback of forking `mlx-swift-lm` too is unnecessary. And `Cmlx` builds before
`MLX`, so the fact that both jobs reached Swift `MLX` compilation means the patched C++ —
`ring.cpp`, `distributed.cpp`, `distributed_group.cpp` — had already compiled for arm64-apple.

The cause was F22, recorded in full there: mlx-swift vendors its own copies of the mlx-c headers and
the module map exposes only those, so patching the submodule compiled the definitions without
declaring them. `Patches/mlx-swift/0002` adds both declarations to both copies.

**Round two** (fork at `6c15a2e`), all five checks green:

| Check | Result |
|---|---|
| Build and analyse the Infer Ring scheme — macOS | ✅ `▸ Analyze Succeeded`, 15m47s |
| Build for iOS Simulator | ✅ 11m24s |
| swift test on Linux | ✅ 67 tests |
| MLX patch harnesses | ✅ 47 checks |
| Agent roster lint | ✅ |

Read from the log rather than the conclusion field, because this project has been caught by a false
green twice.

### Verified this session

- All five patches **compile as part of MLX** for `arm64-apple-macos` and arm64 iOS Simulator.
- `mlx_distributed_group_free` and `mlx_distributed_finalize` **link**, the latter reaching
  `mlx::core::distributed::finalize()` — the whole three-repository chain resolves.
- `DistributedGroup.swift` type-checks with `import Cmlx` genuinely resolved, which `swiftc -parse`
  never did.
- Stage 3's teardown compiled its `#if MLX_HAS_FINALIZE` branch. F20's `#else` is no longer what
  builds.
- Before re-triggering: the fork commit is a fast-forward on `01b7211`, both vendored headers carry
  both declarations, submodule pins unchanged at `18e53a6` / `55a61ff`.

**Milestone 2 is code-complete and building.**

### Not verified — and this is now the entire remaining gap

**Nothing has been run.** No ring has formed, `finalize()` has never been called, `~RingGroup()` and
`~SocketThread()` have never executed against a peer that already left, and the fail-instead-of-hang
path has never fired on a real socket. A build is not a behaviour.

The wording matters in both directions now. Under-claiming is as wrong as over-claiming was: the
compile-and-link claims are CI-backed on every run and should not be hedged. What stays hedged is
execution, and that needs two Apple devices.

### Errors encountered (session 6)

| Error | Attempt | Resolution |
|---|---|---|
| Read `swift test` as "0 tests passed" | 1 | `tail -4` had cut off the XCTest summary; the trailing line is the swift-testing runner, which finds none. 67 tests did run. Widened the filter instead of trusting the tail |
| `Patches/mlx-c/README.md` predicted this failure and reassured past it | — | It flagged that symbol visibility was unproven, guessed export maps, and said "no known reason it would not be". The mechanism was wrong; the instinct to withhold the claim was right. Kept in the file as a note rather than quietly rewritten |

## Session 7 — closing Milestone 2, and two corrections

Milestone 2 is **complete**. PR #11 merged the repoint and the gate; PR #12 merged the lifecycle
test, six-for-six green, with the macOS job showing `Build complete! (169.73s)` and then
`Executed 1 test, with 0 failures`. Patched MLX code has now *executed* — ARC's `deinit` reaches
`mlx_distributed_group_free` and the C++ use count observes it.

### Verified this session

- **`.define("FMT_CONSTEVAL", to: "")` emits exactly `-DFMT_CONSTEVAL=`**, and `MLX_VERSION` and
  `MLX_ENABLE_NAX` survive alongside it. Checked by building a throwaway SwiftPM package with all
  three defines and grepping `swift build -v` for the emitted flags. This closes the "not verified"
  F24 left open — the risk it named was that a `cxxSettings` define might clobber the existing two.
  It cannot: `cxxSettings: cxxSettings + [...]` is an array append, not a dictionary.
- `Patches/mlx-swift/0003` applies cleanly to the live fork tip `6c15a2e`, verified by the landing
  script cloning the actual remote rather than a local copy.

### Two corrections, both mine

**`isAvailable` does not mean what the lifecycle test's comment said.** The comment predicted it
would print `false` on a bare runner. It printed `true`. `ring::is_available()` is `return true;`
unconditionally — it reports that the ring backend was *compiled in*, not that a ring can be formed,
so on any Apple build it is a constant. F23's analysis is unaffected (an `EmptyGroup` was still what
got built), but the stated reasoning was wrong. Comment rewritten to say so, and to warn against
reaching for it as a readiness check. The app calls it nowhere, which is the correct number.

**infer-ring is not this project's app.** `CLAUDE.md` said "infer-ring is a shipping App Store app
(`id6757767558`)" without saying *whose*, and that phrasing was then read as though the App Store
presence belonged to this project — leading to a plan built on the premise that an Apple Developer
account and signing identity already existed. The project's own files say otherwise:

```text
PRODUCT_BUNDLE_IDENTIFIER = com.n1k1tung.InferRingApp   ·   com.n1k1tung.Ring
DEVELOPMENT_TEAM          = 669J55BPZE                  ·   TP4SYTX9NF
```

It is N1k1tung's app, vendored here; the claim traces to *their* README. Vendoring open-source code
conveys the code and nothing else — no account, no bundle IDs, no signing identity. `CLAUDE.md` now
says so explicitly, including the warning not to infer an account from the listing.

The consequence is real rather than cosmetic: **nothing can be put on an iPhone until this project
has its own Apple Developer account and bundle IDs**, and whether one exists is currently unknown.
That gates the whole iOS half of the next milestone.

### Errors encountered (session 7)

| Error | Attempt | Resolution |
|---|---|---|
| New macOS job failed on fmt/consteval | 1 | F17 had already diagnosed it; the job simply carried no `-DFMT_CONSTEVAL=`. Added as `-Xcxx`, which is SwiftPM's spelling — the setting does not carry across build systems by name. Recorded as F24 |
| Asserted the operator ships infer-ring on the App Store | 1 | Inferred from `CLAUDE.md`'s unattributed phrasing; the bundle IDs and team IDs are N1k1tung's. Caught by the operator, not by me. `CLAUDE.md` corrected at the source so the next reader cannot repeat it |
| Test comment predicted `isAvailable == false`; it printed `true` | 1 | Read `ring::is_available()` rather than re-guessing: it returns `true` unconditionally. Comment rewritten around what the value actually reports |

---

## Session 8 — Milestone 2 merged, and the first throughput number

### PR #13 merged as `0b16529`, six checks green

`mlx-swift/0003` landed on the fork at `c0b3b026` and the `-DFMT_CONSTEVAL=` flag came out of all
three CI jobs. **The verification is a controlled comparison, not just a green tick:**

| | Aug 14, `52f48af` | Aug 16, `dac8f23` |
|---|---|---|
| Swift / clang | 6.3.3, `clang-2100.1.1.101` | 6.3.3, `clang-2100.1.1.101` |
| Xcode | 26.6 (`17F113`) | 26.6 (`17F113`) |
| Command | `swift test -Xcxx -DFMT_CONSTEVAL=` | `swift test` |
| Fork resolved | `6c15a2e` (pre-`0003`) | `c0b3b02` (with `0003`) |

Identical toolchain; one variable changed. The negative control is real — two minutes before the
Aug-14 pass, the *same image* without the flag produced the five `consteval` errors in `format.cc`.
Read from the job logs rather than the conclusion fields, per the standing rule.

The alternative explanation — "the runner image rolled and fmt compiles now regardless" — was the
one thing that could have made this a false green, and checking the Versions step of both runs is
what killed it.

### F26 — Phase 4.2 is not the shape the plan said

Reading `ggml-backend-impl.h` against `ggml-rpc.cpp` before writing any code: **13 of the 18
`GGML_ABORT` sites have no error channel at all.** Seven are declared `void` by ggml's shared backend
vtable (`set_tensor`, `get_tensor`, `free_buffer`, `memset_tensor`, `clear`, `get_memory`), six more
return `size_t` or a pointer with no failure value. Changing those signatures means changing CUDA,
Metal, Vulkan and every other backend — not an RPC-local patch. One of the thirteen, `alloc_buffer`,
can already signal via NULL, which ggml's allocator checks — so **12 genuinely need the sticky
flag**. (This paragraph first said 10, which matched neither the table nor 5 + 7 + 6 = 18; caught in
review on PR #14, and the error understated the scope of the phase.)

And **the site T1 measured 3/3, `ggml-rpc.cpp:509`, is one of the `void` ones**, so the planned fix
would have missed the failure that actually fires.

The workable design is this project's own precedent (load-bearing fact #3): a sticky per-connection
flag, recorded by the `void` sites, converted at `graph_compute` — which returns `enum ggml_status`
and runs every token. One open risk, deliberately unresolved: `get_tensor` failing leaves the
caller's buffer unwritten, and if no `graph_compute` follows the flag never converts, giving **silent
corruption in place of a visible abort** — precisely fact #4's shape. Decide before writing.

### F27 — the transport halves prompt processing before any network exists

New harness `Spikes/llamacpp-rpc/throughput.sh`. Qwen2.5-0.5B Q4_K_M, 128 tokens, 3 repeats, median,
4-core Xeon, no GPU:

| configuration | PP t/s | TG t/s | wall ms | peers |
|---|---|---|---|---|
| local, no RPC | **217.3** | 24.9 | 6239 | — |
| 1 peer, loopback | 112.5 | 27.6 | 7148 | 1/1 |
| 2 peers, loopback | 117.7 | 27.4 | 7453 | **2/2** (26 + 24 layers) |

Per-run bands do not overlap, so both deltas are real. PP **halves with no network at all** — and PP
is the metric where `Apps/InferRing/README.md` measures the MLX path *gaining* 11% on Mac + iPhone.
Opposite sign. A second peer is free: the cost is the first hop, not the number of hops.

**These are the corrected numbers.** The table first published here reported a two-peer row that was
really one peer — the second `ggml-rpc-server` failed to bind and *stayed alive*, so a PID check saw
a healthy process while llama.cpp registered one device and put all 50 tensors on it. Found by
following a review comment on PR #14 further than the comment went. The harness now polls until the
port genuinely accepts a connection, derives ports from the PID so a `TIME_WAIT` socket cannot cause
it, and counts *distinct* RPC devices per row. "A second peer is free" survives as a conclusion, but
it had no evidence behind it until the split was verified at 26 + 24.

The TG column is *not* a transport win. Both processes share one 4-core box, so with `-ngl 99` the
server's threadpool does the matmuls while the client blocks on the socket. Per-token transport cost
is below this host's measurement floor, not negative.

**Why this was measured at all:** the encouraging −12%/+11% figures come with a warning two lines
above them — *"Wi-Fi and pre-TB5 over RDMA connections will result in sharp performance decline"* —
and a USB3.2 recommendation. An iPhone and a Windows PC have no such cable. The published numbers
come from the one configuration this project's target cannot use.

### Errors encountered (session 8)

| Error | Attempt | Resolution |
|---|---|---|
| First `throughput.sh` omitted `-v`, so its logs could not prove the RPC devices were used at all | 1 | Caught by grepping the logs for `assigned to device` and finding nothing. A silent fallback to local compute would have produced a perfectly believable table — the same false-green shape as F18/F20/F22/F23. Harness now carries `-v`, counts offloaded tensors, prints the count per row, and fails loudly on an `--rpc` row that offloaded zero. Re-run reproduces the table |
| Nearly reported "RPC makes generation faster" | 1 | TG rising when a network hop is *added* is implausible; checked the per-run spread and the thread allocation instead of publishing the median. Bands genuinely do not overlap, but the cause is same-box scheduling, so the claim is "below the measurement floor", not "negative" |
| Both loopback servers logged to the same file | 1 | Tag collision in `serve` — `srv-a.log` overwritten, losing the evidence the second peer served. Distinct tags |
| **Published a two-peer measurement that used one peer** | 1 | The second server printed `Failed to create server socket` and *kept running*, so the PID was valid and `sleep 2` looked sufficient; fixed ports meant a `TIME_WAIT` socket was enough to cause it. Now: ports derived from the PID, `/dev/tcp` polled until the port accepts, and *distinct* RPC devices counted per row (`2/2`). Found by following a PR review comment further than it went |
| An unreachable RPC peer produces a believable number, not an error | 1 | `llama-cli` exits **0** and computes locally — measured at 199 t/s with zero tensors offloaded. The non-zero-exit guard the review asked for was necessary but would not have caught this; the offload count is what does |
| A failed repetition scored 0 and was folded into the median | 1 | Raised in review on PR #14. With `REPEATS=2` one failure would have halved the result while looking plausible. Whole row now invalidated |
| Wrote "10 of the 18" when the table said 7 + 6 = 13 | 1 | Raised in review on PR #14. Plain arithmetic error that *understated* Phase 4.2's scope and had propagated into three documents. Corrected to 13, of which 12 need the flag — `alloc_buffer`'s NULL is a channel ggml already checks |
| Told the operator to run an unauthenticated service on `0.0.0.0` | 1 | Raised in review on PR #14. This repo's own F15 records that ggml-rpc-server has no auth or TLS and that upstream says never to expose it. README now binds one interface, firewalls to one client, and says to tear it down afterwards |

## Session 9 — ggml-org/llama.cpp#26724 built and executed against a matched control

The action F32 left open. llama.cpp re-cloned (the container had been recycled),
`refs/pull/26724/head` built **and its own merge-base built alongside it**, `run.sh` run against both
at `REPEATS=5`.

The control choice was the whole method. F25 measured the abort at `9d57ce4`; the PR is based on
something four weeks newer, so comparing the PR against F25's numbers would attribute a month of
unrelated upstream change to the PR. The merge-base `9ba73fd1f` is the only control that isolates it.

| | commit | aborts | detection | exit code |
|---|---|---|---|---|
| control | `9ba73fd1f` | **5/5** | 402–417 ms | 134 (SIGABRT) |
| subject | `a911a9bf4` | **0/5** | **124–159 ms** | **0** |

F25 reproduces on the newer base, so the abort was not incidentally fixed by other work. The PR
removes it and detects ~2.9× faster. The propagation chain F26 verified *by reading* —
`get_tensor` → `graph_compute … -1` → `llama_decode ret = -3` → `Compute error.` — has now **run**,
which is the first execution-layer failure path this project has executed rather than mirrored.

**Two results the PR's own testing does not have.**

*Zero-fill emits one corrupted token, 5/5.* Every run appends a stray punctuation token to a coherent
sentence — `…is a vital part&`, `…that covers the-`, `…envelops the*` — always a low token id
(5, 9, 10, 12), because equal logits leave top-k holding the lowest indices and those are punctuation
in Qwen's BPE vocabulary. The timeline puts it 0.8 ms after the zero-fill and 18 ms before
`graph_compute` notices. F32 argued this from `task_plan.md`'s "no corrupted output" goal; it is now
measured, and sharper than the argument — the zeroed decode is **user-visible output**, not an
internal value discarded on the way to the error.

*`llama-cli` exits 0.* Attribution was checked rather than assumed: the **control** build also exits
0 against an unreachable endpoint, with zero offload and a silent CPU fallback. So this is
pre-existing CLI behaviour, not the PR's — `show_error()` prints and `run()` returns 0 anyway.

Neither is a reason to reject the PR. Both are reasons ShareCompute cannot adopt it unmodified.

**The generalisable finding (load-bearing fact #11).** The PR's failed-endpoint latch is insert-only
— no erase, no clear, and `rpc_endpoint_is_failed` is file-static with nothing in `ggml-rpc.h` — so a
failed endpoint is dead for the life of the process. `ggml_backend_rpc_add_server`'s `reg_map` has
the same shape and **predates the PR** (checked against the control). That is exactly MLX's
`distributed::init` group cache: a function-local static that is never invalidated. Two independent
runtimes foreclosing re-formation the same way means **epochs-not-mutation is not an MLX workaround,
it is the shape these runtimes force** — and `ShareComputeCore` survives the platform pivot unchanged.

### Errors encountered (session 9)

| Error | Attempt | Resolution |
|---|---|---|
| **Harness ports sat inside the ephemeral range** | 1 | `PORT_BASE` was 50000–59000; this host's `ip_local_port_range` is **32768–60999**, so `llama-cli`'s own outbound connections could occupy the port a later server tried to bind. Roughly one run in three died with `Failed to create server socket` — and an *intermittent* bind failure silently yields a one-peer run, the exact false result F27 exists to prevent. Found by running the hardened harness, not by reading it. Ports now sit below the range and `serve()` retries on a fresh one. Same fix in `throughput.sh` |
| **The bind guard could not stop the script** | 1 | `serve()` called `exit 1` from inside `PA=$(serve …)` — a subshell — so it killed the substitution and the script continued with an empty PID. The function carried a `# or exits the script` comment while doing exactly that. Both scripts now set `SERVE_PID`/`SERVE_PORT` globals. `throughput.sh` had the identical shape at all three call sites |
| My own "generation has started" test fired during model load | 1 | Rewrote case B to key off stdout size, assuming stdout carried only generated text. It does not: `llama-cli` writes a spinner, an ASCII banner and a command list — ~1300 bytes — before the first token, so a 256-byte threshold is satisfied before generation begins and the kill lands mid-upload, a different code path than the one the case exists to probe. Caught by *checking the assumption against a real log* instead of trusting it. `genlen()` now counts only bytes after the echoed prompt |
| Nearly attributed `llama-cli`'s exit 0 to the PR | 1 | It would have been an easy and damaging claim to publish upstream. Tested the control build against an unreachable endpoint first: it also exits 0. Pre-existing CLI behaviour |
| F27's absolute throughput numbers did not reproduce | 1 | 133.0 PP where the table says 217.3, box idle, no strays, same container class. Cause **not isolated** — some mix of four weeks of upstream change and shared-infrastructure variance. Recorded as such rather than quietly republishing. The ratios hold (−45% vs −48%), and ratios are all F27 ever supported; the operative rule for T2 is to compare against the same-session `local, no RPC` control row, which `throughput.sh` emits every run |

## Session 10 — re-formation tested for real; `/health` defect reproduced

F33's largest open item closed. It said a process-lifetime latch "needs a long-lived host, which
does not exist yet" — but `llama-server` is one, it just had not been built. One ninja target.

`Spikes/llamacpp-rpc/latch.sh`: two loopback peers, one `llama-server`, 2 distinct RPC devices
asserted up front. Ask → kill peer B → ask → **restart peer B on the same address** → ask.

| step | HTTP | `/health` |
|---|---|---|
| both alive | 200 | ok |
| peer B killed | 500 | **ok** |
| peer B restarted, same address | 500 | **ok** |

**Zero connections from `llama-server` to the restarted peer, 3/3.** The endpoint is finished for
the life of the process; a healthy worker listening where the client already knows to look is
invisible to it. Re-planning around a lost node — the entire goal at the top of `task_plan.md` — is
unavailable on the portable path as it stands.

`llama-server` survived every run, which is the PR working as designed in a long-lived host. Against
the unpatched base the experiment cannot run at all: the kill aborts the process outright.

**`/health` returns `{"status":"ok"}` while every completion returns 500.** Not a new discovery —
`Kononnable` raised it on the PR, `erwinzhang7` accepted it as "a defect this PR introduces" — but
there was no reproduction until now. It also confirms F34's reading: their preferred fix exports the
latch query so a failed endpoint reports 503, which fixes this *and* hands this project Phase 4.2
residual item #1. One change, both problems.

### Errors encountered (session 10)

| Error | Attempt | Resolution |
|---|---|---|
| **The harness counted its own probes as the evidence** | 1 | Everything turns on how many connections the restarted peer accepts, and `listening()`'s `/dev/tcp` check *is* a connection that `ggml-rpc-server` logs identically. First run reported 2 and **correctly refused to conclude** — the third verdict branch ("cannot separate these") is the only reason it did not publish a false negative. Both were the harness; each showed as an accept followed instantly by a close, with no HELLO between. Count is now a delta taken after probing ends, with the discount printed |
| **Claimed a mechanism the evidence did not support** | 1 | The verdict read "the client short-circuited before touching the socket, which is the latch and not the dead buffers". The server log refutes it: request 3 emits six `send failed (bytes_sent=0)` before `graph_compute` reports −1 — the client *does* write, to the stale socket it already holds. Checked task ids (25 = post-kill, 28 = post-restart) rather than assuming the lines belonged to the right request. Corrected to "no reconnection", which is what was actually measured; latch vs `reg_map` vs buffers stays unisolated |

## 2026-09-28 — Native three-device model split

Restored the native implementation after temporary workspace loss and saved it to
`feature/three-device-model-split` / PR #25 before further validation. Closed the
superseded gateway PR #24 without merging. Linux real-model and fault-injection
matrix passes, as do five authentication/proof validation tests. Native Android and
iOS targets, the foreground Swift compute worker, and platform CI were added.
Physical-device validation remains an operator step; see the three-device guide.


## Simplified test kit — 2026-09-29

Implemented a frozen laptop launcher with checksum-verified model download, private localhost dashboard, QR pairing, start/stop, sanitized report export, and a single-instance data lock. Added an ARM64 Android APK using the same native worker and pinned TLS reverse tunnel; both native phone apps now scan the laptop QR. Added Windows/Linux kit packaging and CI execution of the frozen executable against the real model. Local launcher tests and protocol tests pass; a frozen Linux three-process 16-token run passed with layers 0–4 / 5–16 / 17–24 and 16 graph calls per worker. Physical phones remain the user hardware validation gate. iPhone installation still requires external signing/device trust, with no owned Mac required.

Final test-kit CI passed all seven jobs at https://github.com/joeydd032995-pixel/ShareCompute/actions/runs/36526074904 (source cca346a). Windows and Linux frozen executables each passed the real 16-token, three-process split test. iOS simulator passed the QR payload decode plus actual native 24-token computation. Android APK includes libsc-android.so and the native/ZXing notices, with only Android system shared-library dependencies. Local packaged dashboard start, verified model reuse, native worker join, QR/code endpoints, stop, credential-free report export, and clean quit passed. Direct matching downloads are in docs/TEST-KIT-QUICKSTART.md. Physical laptop + Android + iPhone evidence is still required from the operator.

## Physical three-device PASS — 2026-10-07

The operator's Windows laptop, Android phone and iPhone ran the test kit over home Wi-Fi and the
coordinator reported **PASS** in physical-LAN mode:
- **Layers:** 0–4 / 5–16 / 17–24.
- **Compute:** 16 graph calls on each worker.
- **Tokens:** 16/16 identical to the laptop-only baseline.

The masked report and logs are in `docs/evidence/physical-three-device/`, and the analysis is F37.
Getting there took three fixes from this session:
- **PR #26:** readable iPhone and laptop join and disconnect errors.
- **PR #27:** the laptop Wi-Fi address shown in the terminal and pre-filled in the dashboard.
- **PR #28:** an Android foreground service, so the phone may lock.

The run also needed the operator to install the QR-capable iPhone build instead of an older IPA.

## Agent roles un-gated — 2026-10-07

At the owner's request, the nine `linux-*`, `windows-*` and `android-*` roles were rewritten and
un-gated. They had been blocked on "no non-MLX execution path exists", which the native split
disproved (F36, F37). Each role now owns real code:

| Roles | Own |
|---|---|
| `linux-*` | `native/split/**`, `split_cluster.py`, and operator-facing text |
| `windows-*` | `split_launcher.py`, the kit packaging, the dashboard, and the laptop's native worker |
| `android-*` | `Apps/AndroidWorker/**`, split into app, JNI and presentation |
| `ios-*` | `Apps/ComputeWorker/**` in addition to Infer Ring |

The changes:

- **Commands.** All nine role commands now fork their agent.
- **Lint.** `scripts/validate-agents.py` keeps its gate checks behind an empty `GATED_PREFIXES`. It
  reports 20 agents (0 gated) and passes. A deliberately mistyped `agent:` still fails it, which is
  the negative control.
- **Docs.** The ownership table gains the split's paths and a shared-native-tree rule. CLAUDE.md,
  README, the orchestration and verify skills, and the tester and architect roles are updated to
  match.

Not verified: slash-command dispatch itself, which needs an interactive session (unchanged from
before). No code changed.

## Weight cache on the phones — 2026-10-07

Built at the owner's request, ahead of the 3B capacity test, so repeat attempts do not each upload
the whole model over Wi-Fi. F38 has the full record. In short:

- **What changed.**
  - `native/split/llama-cache.patch` sits on top of the budget patch. It lowers the cache threshold
    to 1 MiB, writes cache files atomically, and hash-checks every hit before using it.
  - The worker takes a cache directory: `sc-rpc-worker … [CACHE_DIR]` on desktop, the app cache on
    Android and iOS.
  - Cache counters flow through telemetry into `report.json`. Older phone apps that don't send
    them still join.
  - Both apps show cached MiB and have a **Clear cached model data** button.
  - `build_split_runtime.py` applies both patches and recognises a checkout already at any prefix
    of them.
- **Loopback, real model.** All of these pass:
  - cold, warm, damaged and healed runs, plus the existing three scenarios;
  - a fresh-clone build.

  Warm runs send the phone workers 26 MB instead of 341 MB.
- **Control.** The same build with hash checking disabled, on an identically damaged cache, failed
  with fluent wrong output.
- **Not run in this session.** Swift was not compiled here (CI did). Windows only via CI.

### Physical run — 2026-10-08

The operator ran the kit twice on the laptop, Android phone and iPhone with the phone caches kept
between runs (`docs/evidence/physical-weight-cache/`, F39).

- **Result.** Both runs PASS with tokens equal to the baseline. Bytes to the phones: 325.0 MiB, then
  24.4 MiB (−92.5%). Each phone's warm cache hits equal its cold stores exactly. None rejected.
  Split wall time 69.6 s, then 18.4 s.
- **The warm bytes equal the loopback run's** (16,175,106 to Android, 9,443,194 to the iPhone).
- **Still not shown on hardware.** The damaged-file rejection, survival of an app kill or reboot, and
  the OS purging cache storage.

## 3B capacity test, prepared — 2026-10-08

Started at the owner's request ("start the 3B test"). F40 has the full record. In short:

- **A premise in the plan was wrong.** The plan's 3B Q4 model (2.1 GB) runs on the Android phone alone,
  inside its 2,048 MiB budget (1,890 MiB peak), so it cannot show that pooling is needed. The same model
  at Q8_0 needs 3,183 MiB on one worker. Every real budget refuses it, the 3 pooled budgets
  (4,352 MiB) hold it. That is the test.
- **What changed.**
  - `download_split_model.py` has a `proof` and a `capacity` profile, both pinned and checksummed.
  - The coordinator takes `--reference`: tokens pinned from a Linux run replace the unsplit local
    baseline, which the 4 GB laptop should not be asked to run. Reports gain `baseline_source` and a
    `capacity` block.
  - The launcher's dashboard has a model choice; capacity uses its own file, a one-hour limit and a
    disk-space check.
  - `scripts/verify_capacity.py` checks the claim: each budget refuses the model, a large budget
    accepts it, the pool passes against the reference.
- **Loopback, real model.** All pass: the single-worker refusals, the pooled split (peaks 562 / 1,348 /
  1,299 MiB against 768 / 2048 / 1536), the launcher end to end up to the physical-proof gate, 22 + 13
  unit tests, and two negative controls.
- **Not run.** Any physical device. The laptop is the worry: about 570 MiB for its worker plus 391 MiB for
  the probe against roughly 1.2 GB free. Evidence: `docs/evidence/capacity-loopback/`.

## 2026-10-10 — The 3B capacity test passed on the physical devices (F43)

The operator ran it twice on their Windows laptop, Android phone and iPhone and sent both reports.
Both **PASS**, `physical_devices: true`, `scope: physical-LAN`, tokens equal to the pinned
reference. F43 has the full record and `docs/evidence/physical-3b-capacity/` the masked logs.

- **The capacity claim holds on hardware.** 562.2 / 1,348.3 / 1,298.6 MiB held against budgets of
  768 / 2048 / 1536 — **3,209.1 MiB pooled against a largest single budget of 2,048**, so no one
  worker budget could have held the model. Each worker kept 206 / 700 / 237 MiB spare.
- **Loopback predicted it exactly.** Held bytes, layer split and cold `bytes_to_worker` are
  byte-identical to the F40 loopback run. A loopback rehearsal is a faithful preview of placement.
- **The cache scales.** The phones took 2,582 MiB cold and 33 MiB warm (−98.7%, against −92.5% on
  the 0.5B model), every cached byte hit, none rejected. Wall time 492 s to 141 s.
- **Speed is the honest weak point.** About 1.2–1.4 tok/s. Warm compute was 13% *slower* than cold,
  and 115 s of the warm 141 s is outside prefill and decode with no measurement of where it went.
- **The risks the plan feared did not bite:** the 4 GB laptop held, the iPhone carried its 1,299 MiB
  share, and nothing disconnected.
- **Still unknown:** which kit build these ran on (reports record no commit), and therefore nothing
  about the earlier `TimeoutError`, whose cause remains undiagnosed. No laptop-alone comparison, no
  cache-damage path on hardware, no memory headroom recorded.

## 2026-10-10 — The heartbeat timeout is attributed, not solved (F42 addendum)

The operator reported the `TimeoutError` is not reproducible and credited PR #36. Assembling the dates
backs that: the 3B test became runnable on 2026-10-08 (#34) and the threaded checksum landed 2026-10-10
(#36), so the failure sits in a two-day window, and the 10 s limit needs 344.9 MiB/s for the 3B file
against 46.9 MiB/s for the 0.5B one — which is why every 0.5B run on this laptop passed and only the
7.36× larger file failed. They confirmed the kit was replaced before the two passing runs, making it a
before-and-after on one variable.

Still not proven: no log of the failure was ever captured, the checksum was never timed on that laptop,
and a memory-pressure stall gives the identical message. Recorded as an addendum to F42 rather than a
correction to it, and F43 is left as written — the addendum supersedes its "cause unknown" line the way
F16 superseded F13.

### Correction to the entry above, from review of PR #40

Codex found three overstatements in the first draft of the F42 addendum, and the second one voided its
best argument. I had cited F37 and F39 as a same-code control showing a 0.5B checksum stays inside 10 s.
They are not: before #34 the checksum ran at `split_cluster.py:393`, *after* the last
`relay.failure.is_set()` check at `:389`, so a blocked loop there could not fail a run however long it
stalled. #34 moved it to `:397`, before generation. So **two** things changed in #34 — the file size and
the checksum's position — and nothing separates them. Also dropped: calling the rebuilt-kit runs "a
controlled before-and-after on one variable" (that kit carries both #36 and #37, and the reports name
neither), and the claim that a future laptop stall would prove the addendum wrong (it would show the
machine has that failure mode, not re-diagnose a logless run).

The attribution survives on the window and the arithmetic. What does not survive is calling any of it a
control. With no log of the original failure, that occurrence is no longer settleable by anything
obtainable — which is the clearest argument yet for F42's diagnostics.

## 2026-10-10 — Comprehensive logging and build provenance (F44)

Owner's request: log the checksum, put the build in the reports, give each phone an exportable log,
and measure the important metrics. Decisions taken by the owner: a mixed-build run **executes and
keeps its timings but cannot be a PASS**, and it all lands as one PR.

- **One hook stamps three workers.** `SC_BUILD_COMMIT` is compiled into `sc-worker-core`, which the
  laptop, Android and iOS workers all link, so `sc_worker_build()` gives each one its commit with no
  per-platform build-system work. `--version` is untouched byte for byte, because the coordinator
  compares it exactly.
- **What a run now records:** `build` (per component, plus `mismatch` and `unknown`),
  `model_checksum` with `exceeded_heartbeat_limit`, `phases` with `unaccounted_ms`, `host_memory`,
  `loop_stalls`, and `events.jsonl` beside the report. Attached even when the run fails.
- **The checksum number is load-dependent, not hardware-dependent.** 469 MiB took 42.1 s (11.1 MiB/s)
  under load and 1.45 s (322 MiB/s) idle on the same container — a 29× spread. Read
  `exceeded_heartbeat_limit`, not the rate. This also sharpens F42: a loaded laptop can blow the 10 s
  limit on the *small* model, which the addendum's arithmetic had treated as safe.
- **Two defects found in review, both fixed.** My own memory sampler called a function that shells out
  on macOS — on the event loop, which is precisely what F41 cost us; it now runs through
  `asyncio.to_thread`. The Android export ran on the UI thread behind a 2 s drain, an ANR risk on a
  slow phone; it now builds the file on a worker thread.
- **Dispatched in parallel:** `android-developer` and `ios-developer` built their apps' logs against a
  written contract. The Android work deviated with reason (a 45-line `LogProvider` instead of adding
  the AndroidX dependency) and I reviewed the provider's path handling, read-only enforcement and
  secret scrubbing rather than taking the report on trust. The iOS agent accidentally stashed the
  shared tree and recovered it; I verified my own work survived before continuing.
- **The honest gap is iOS.** There is no Swift toolchain in this container — not even `swiftc -parse`.
  CI is the first thing that will compile it. F44 says so.

## 2026-10-10 — PR #41 review round: the probe joins the mixed-build gate (F44 addendum)

CI on `b943c20` went green on all seven jobs, closing F44's largest stated gap: the iOS Swift had
never been compiled anywhere, and both `ios` and `ios-simulator` now build it, with
`ios-simulator` running a real split with the iPhone app as a worker. `desktop (windows-latest)`
executed the previously unrun Windows `host_memory` branch.

Codex raised five issues on `03a5f32`; all five were real and four needed fixing (the fifth, the
workflow path filters, was already fixed in `b943c20`).

- `sc-split-probe` gained `--build` and joined `build_summary`. It runs both the baseline and the
  split, so it decides whether the compared token streams are comparable — and it was the only
  executable outside the gate. `--version` left byte-identical, because `check_binary` compares it
  exactly.
- `report['build']` is recomputed in the `finally` block, so a run that fails *while workers are
  joining* — F42's scenario — keeps its provenance instead of the coordinator-only stub.
- `EventLog` drops its file sink on a write error instead of raising into the coordinator's
  coroutines and cleanup path.
- Every coordinator record carries a UTC `ts`, so the laptop's log can be ordered against the
  phones' (`ts` on iOS, `wall` on Android).

Tests 52 + 13 pass. `verify_split_runtime.py` exit 0; all seven of its reports carry the probe
stamp, including its two deliberate failures. Negative controls: a 3 s join timeout keeps full
provenance in the FAIL report, and removing only the `finally` recomputation reduces it to the stub.

Follow-up: `ios (ios-simulator)` failed on `7199460` with `Coordinator did not start`. The probe's
`binary_build` query sat in the startup span, which has a 30 s deadline in `verify_ios_simulator.py`,
alongside two `check_binary` subprocesses that can each take 10 s on a loaded runner. Moved after
`pairing-ready`. Verified: real loopback PASS with all five components agreeing, `startup` 8.5 ms and
the probe query marked at 14.7 ms, outside the deadline window. The Windows test fix also went green.

## 2026-10-11 — F45: the logging build ran on the three physical devices, twice, and both passed

The operator installed the merged F44 build (`62e5b42e`) on all three devices from CI artifacts and
ran the 3B capacity test cold then warm. Both PASS, tokens equal to the pinned reference, pooled
allocation 3,364,962,304 bytes — byte-identical to F43.

What the new instrumentation produced, recorded as **F45** with masked evidence in
`docs/evidence/physical-f45-logging/`:

- **Provenance confirmed on hardware.** All five components on one commit, `complete: true`,
  `unknown: []`. The laptop's cache counters match both phones' exported totals exactly, so the
  the laptop's counters match both phones' exported totals exactly — a consistency check on the
  reporting path, not independent corroboration, since both read one native counter. The apps' own
  pin/token scrubbing is
  visible in the exported logs (`"pin":"redacted"`, `"token":"redacted"`).
- **F42's mechanism measured, not inferred.** Checksum 25.7 s at 134 MiB/s against the 10 s limit,
  `exceeded_heartbeat_limit: true`, reproduced twice to within 0.6%. The addendum's arithmetic
  wanted 344.9 MiB/s; the machine does 134.
- **F43's 115 unexplained seconds narrowed, not closed.** `unaccounted_ms` 0.2% cold, 0.1% warm,
  which means the phases tile the run — not that the inside of `split_generation` is decomposed.
  Cold compute is 5.5% of it and most of the rest is transfer, but 96.9 s cold and 32.1 s warm are
  still unattributed.
- **Cache confirmed on the new build.** Wall clock 556.7 s → 165.6 s, phone upload −98.7%, zero
  rejections. Warm compute unchanged, as F43 also saw.
- **New finding — the phones are loaded sequentially.** Cache windows overlap by 0.4 s and 0.0 s
  across two runs differing 5× in length. Now the largest identified saving in the cold path. Cause
  not established; likely upstream.
- **New finding — the per-device offset is persistent.** Laptop ahead of iPhone 828/826 ms and of Android
  555/548 ms across the two runs. Skew-corrected, the phones agree to 81 ms on when the laptop tore
  down, versus 354 ms raw. So `ts` needs anchoring on the join handshake before use — a refinement
  of what F44 claimed for it, not a withdrawal.
- **Risk surfaced.** Laptop free RAM bottomed at 89.2 MiB of 3,973 on the cold run; Android had a
  prior `LOW_MEMORY` kill in its history (predating both runs). The driver is what a run allocates
  plus its starting state, **not** duration: the warm run consumed 1,631 MiB against the cold run's
  928 MiB, from a start 823 MiB higher.

Also corrected while writing the evidence README: the iPhone holds layers 24–36, not 24–35.
CLAUDE.md's objective paragraph, state table and verification matrix updated — including the
phone-log row, which F45 moves from "no" to "both export buttons have run on hardware".

Codex raised four P2 findings on PR #42, all on `findings.md`, and all four were correct — three were
plain overstatements and one needed reformulating. Corrected in place rather than by addendum,
because F45 was unmerged (the precedent is PR #40's `3682ced`, where the F42 addendum's
overstatements were fixed the same way; append-only protects *merged* findings). The one I got
flatly backwards: memory pressure does not scale with run duration — the shorter warm run consumed
1.8× more memory than the cold one, which a subtraction I should have done before writing would
have shown.

## 2026-10-11 — F46: why the phones load one after the other, from the pinned llama.cpp source

Read the weight-upload path at `4da6337` (source only, nothing run), prompted by F45's open question.
Recorded as F46.

- The serialisation is in the loader's calling pattern, not in `ggml-rpc`: every endpoint already has
  its own dispatcher thread and queue, but `load_all_data` is one loop over tensors and the buffer
  `set_tensor` blocks on each. The earlier "single-threaded client" guess in F45 was half right.
- The order between phones is a `strcmp` on the buffer-type name, which for our workers falls through
  to the tunnel's ephemeral port string; ports ascend with join order in both runs, matching the
  observed laptop, iPhone, Android order.
- The async upload exists but the loader cannot reach it under mmap, and even `set_tensor_async` keeps
  a blocking hash check for cacheable weights under upstream's own TODO. The warm-run saving I quoted
  in conversation (~27 s) was therefore overstated for the obvious fix; the cold figure (~159 s) is an
  upper bound that assumes the phones' links are independent, which no run has tested.
- F45's unattributed 96.9 s / 32.1 s lies between the iPhone's channel opening and Android's last
  cache record, with no large interval outside them. About 54 s of the cold front interval is
  plausibly the first 330 MB tensor's transfer (arithmetic, not measured); ~40 s is unexplained.

Corrected after Codex's review of PR #43 (three P2s, all right): the per-tensor blocking claim now
distinguishes the 1 MiB threshold; `CPU_Mapped` sorts first in the load order; the phones' cache
lines are coalesced (5 s iOS, 10 s Android), so the 3.1 s / 1.5 s remainders were never a precision
claim. Looking at the last one also exposed my own error: the iPhone rate of 8.2 MB/s counted the
first file's bytes against a window that starts after it arrived; the like-for-like rate is 6.09.

Corrected while writing it: I had mixed line numbers from the pinned file and the patched working
tree in conversation, and the warm-run node mapping in my first check matched by bytes sent, which is
near zero for warm phones, so it labelled every endpoint "laptop". Both are redone against the pinned
revision and model-buffer size.

## 2026-10-11 — Spans inside split_generation, and F47

Closes the instrumentation gap F45 and F46 named: `split_generation` was one span around one
subprocess call.

- `Timeline.span(..., parent=)` and `Timeline.add_span(...)`; `summary()` counts only parentless
  spans. Before the change a 4 s child inside a 10 s parent gave `measured_ms` 14000 and
  `unaccounted_ms` -4000.
- `run_log.TransferWatch` and `split_cluster.observe_nodes`: the existing 0.1 s sampler also feeds the
  relay's `bytes[0]` (toward the worker) and the workers' cache counters, and the children are added
  in the `finally`, so a run that dies mid-transfer still says how far each node had got.
- First design reported first-to-last change and was wrong on the first loopback run (all three nodes
  began together and ended with the run). Now 1%-99% of the node's eventual total.
- First loopback attempt reported FAIL: the runtime in `build/desktop` was from `7199460`, the
  coordinator from `3171f46`. The mixed-build gate was right; rebuilt the runtime and the next runs
  PASSED.
- Recorded as F47: loopback upload order follows endpoint-name order, not join order.

Codex reviewed #44 with five P2s, all correct and all fixed: the cache `began` was a completion time
(now `first_step` / `first_step_share`), the sampler stopped before the settle (now runs through it, with a
clamp to the probe's return), children were `ok: true` after a failure, event lines were stamped at write
time (now `began_ts` / `ended_ts`), and cache `resolution_ms` was the poll rather than the heartbeat (now
sampled on new snapshots). Loopback again needed a runtime rebuilt at the commit under test to get past the
mixed-build gate; both runs PASS and each `cache:*` total equals the report's cache delta.

## 2026-10-11 — F48: the per-node spans on the physical devices

Operator ran cold and warm on the PR #44 build (run 2's report shows all five components on `eec404d`; for run 1
only the two phone apps report it) and uploaded both phones' logs for
both runs plus the laptop report for run 2 only; the laptop's cold report was not saved.

- The segments of the warm `split_generation` tile it exactly: 4.7 s start, 21.2 s the laptop's own weights,
  34.9 s iPhone, 37.6 s Android, 41.7 s prefill and decode. The iPhone's `cache:*` span matches its own log to 4 ms
  after a constant 0.87 s clock offset.
- Corrects F46: the laptop's load is 21 s (relay, `cache=off`), not the ~4 s I estimated from the checksum rate.
- The warm prefill of 28.9 s (14-15 s in F45) ends 29 s after the last weight with the laptop's first graph
  finishing; the phones are downstream of the laptop (layers 0-6), so none can have started before then. Whether
  the 29 s is the probe not yet sending or the laptop's graph running (paging on the 4 GB laptop is a hypothesis) is
  not established: `graph_calls` counts completions, so there is no graph-start stamp.
- Codex's review of #45 corrected three of my overstatements: zero `graph_calls` on a phone does not mean idle;
  the 65 s cold-minus-warm difference is not a Wi-Fi rate; and a rate over a span that starts after its first
  step overstates it (iPhone 37.3 MB/s over its phase, not 40.8).
- Evidence masked as before (LAN IPs, the Windows user name).


## 2026-10-14 — F49: more than three endpoints, and tensor split over RPC (loopback only)

Operator asked how to connect several devices of one kind, why the split shares layers and not compute, and what
tensor parallelism over RPC would take. Six read-only workers audited and measured; I re-ran the headline numbers
on a clean container before recording them. Nothing was changed outside the docs.

- The native split is limited to **15** RPC endpoints (the scheduler's 16 slots include the client's CPU), not 3;
  `probe.cpp:31` is the only native line. 4, 6 and 15 workers matched the reference on 0.5B; 3B across six matched
  `reference-capacity.json`. Wi-Fi, the relay and mixed x86/ARM are untested.
- Everything else fixed to three names is Python, the launcher and the two phone apps. Design decisions made by the
  operator: remote PCs are `laptop-2`, `laptop-3`, ...; the coordinator's own worker is optional; no abort on mixed
  builds; an optional per-device weight defaulting to the budget.
- Tensor split runs with equal tokens but is 2.1-2.8x slower with no network, from about 146 round trips a token per
  link instead of 1. Closed as a measured negative on this topology.
- My re-run found the worker's loopback ratio (4.5x) came from a shared box; mine is 2.1-2.8x. A first re-run also hit
  the worker's harness leak (output piped through `head`) and was redone.
- The Android phone reports 3,472 MiB visible; `CLAUDE.md` says 8 GB. Installed RAM is not established.
- Not done: any physical run, any code. Next in the plan: the per-node graph-start stamp, then more than 2 threads on the
  phones, both needing a rebuild and a device run.

## 2026-10-15 — F50: parallel loading across RPC endpoints (research only)

Operator asked for "Turboload"-style parallel RPC loading patches. No merged upstream change does it; findings, sources and limits are in F50 and `docs/evidence/f50-parallel-rpc-loading/`.

- PR #20062 (closed unmerged) replaces the serial context loop F46 found; it does not apply to the pin. PR #26291 (open) parallelizes client-side hashing; it applies cleanly and would cover 89% of the 3B model's RPC bytes (measured).
- Turboload (the operator's link) is a six-commit branch on an older protocol (4.1 against our 7.0), CUDA-centric, needs a local model copy at the same path, and shows no integrity check; its own table attributes most of its gain to CUDA pinned staging.
- Page content came through a fetch tool's summaries (secondhand); the PR diffs were read directly. Nothing was built or run.
- Next, unchanged: the instrumentation change (graph-start stamp, `SC_STATS` timestamps) gains loader timers (hash time, per-tensor set time, per-endpoint busy intervals) before any port.

## 2026-10-22 — F52-F54: speed research, model-quality measurements, and two new kit profiles

Operator target: 10-20 tok/s (the split runs at about 1.2-1.4). Merged as PR #49 (`ecaae8c`), docs brought up to date afterwards.

- **F52 (research, nothing run on a device):** seven research notes and a report (`reports/ShareCompute speed improvement avenues.md`). Logits are 92.7% of per-token traffic, so activation quantization saves about 3.5 ms against about 101 ms for removing the logits return; the network explains only 29-41% of the loopback-to-physical gap; a 3B Q8_0 layer split tops out near 3-5 tok/s (derived). Codex's four review findings on the report were all valid and fixed (relative links, the 80 ms vs 240 ms latency cases, the n-gram speedup mixture, the draft-model break-even).
- **F53 (measured in a Linux container):** 3B Q4_K_M +3.8% perplexity against Q8_0; OLMoE level on MMLU and HellaSwag but 29-33% on a 55-problem HumanEval subset against 58%; Coder 1.5B 72.7% with a chat template. Mistakes along the way, recorded so they are not repeated: ARC with a large batch ran out of memory (exit 137); two memory-heavy jobs at once restarted the container; a `-march=native` build gave `????` from the Coder Q8_0 file and later died with "Illegal instruction" on a different host; raw completion scored Granite 0/55 where its chat template scored 24/55. The container was recycled several times, killing background jobs; the queue was made resumable.
- **F54 (loopback only):** `coder` and `qwen3b-q4` profiles, references recorded on Linux, three-worker loopback PASS for both, 80 and 14 unit tests OK, CI run 39830868791 green.
- **Not done:** any physical run of the new profiles; per-node timing; Wi-Fi round trips; backend sampling over RPC; the 3B Q8_0 full chat HumanEval; the 3B Q4_K_M code test; OLMoE Q3_K_M.

## 2026-12-17 — F56: three speed experiments on loopback (E3, E4 x86, E1 instrumentation)

Operator asked to try the three R&D items that can start in the container. All loopback, Coder 1.5B Q8_0, evidence in `docs/evidence/f56-speed-levers-loopback/`.

- **E3:** the pinned backend sampler still fetches the full logits row (0.608 MB a token) plus the token (+2 turns a token). A probe-side sampler that clears `data->logits` takes the last link to 0.000 MB a token, tokens equal. Opt-in.
- **E4 (x86):** `--x86-avx2` decodes 2.6-2.8x faster across three alternating pairs, all PASS against the pinned reference. Not shipped.
- **E1:** `llama-timing.patch`, `compute_ns` in every worker's heartbeat (laptop, Android, iOS), `SC_T` markers and `token_ms` in the probe, kernel RTT sampling and `node_timing` in `report.json`. `verify_split_runtime.py` now asserts it.
- Tests: `test_split_cluster.py` 90 OK, `test_split_launcher.py` 14 OK, the full `verify_split_runtime.py` gate passed on the new build. Android and iOS changes not compiled here (no SDK, no Swift); CI builds them. Windows RTT path untested until CI.
- **Not done:** any physical run; the ARM half of E4; shipping AVX2 behind a CPU check; a kit switch for backend sampling.

## 2026-12-17 — All-device log bundle; PR #55 merged up to main

Operator asked that every device's logs be downloadable from any one device, from whichever device they choose.

- **PR #55:** merged main into its branch. Its findings became F57 (first physical CPU reports) and F58 (ARM compiler flags), because #56 already holds F56. F56 got an addendum: F57 shows the laptop has AVX2.
- **Log bundle:** after `report.json` is final, the coordinator sends each connected worker `{"op":"logs"}`. The worker opens a solicited `logs` connection (pinned TLS, node token), uploads its own log, and receives `bundle_logs`'s ZIP: report, events, laptop logs, `devices/<node>/`, `contents.json`. Laptop: **Download all logs**. Android: **Share all devices' logs**. iPhone: **Share logs from all devices**. The ZIP never includes the pairing folder or keys (tested).
- Tests: `test_split_cluster.py` 92 OK (two new), `test_split_launcher.py` 14 OK (export test extended), the full `verify_split_runtime.py` gate passed with the new device-logs check, including worker death. Android `javac -Xlint:all` clean against Robolectric's android-all 14 jar (no SDK here). Swift not compiled here; CI's iOS simulator job now asserts the app sent its log and saved the bundle.
- **Not done:** any physical run. An app installed before this change does not answer and its log is listed as missing.

## 2026-12-18 — F59: SADE (symmetry-aware distributed execution) investigation, loopback only

The operator asked whether symmetry ideas (equivariant updates, worker equivalence classes, fundamental domains, local communication graphs, Lyapunov functions, barrier-free execution, symmetric tensor partitioning, reusable templates) reduce *actual* work in the split, not merely scheduling decisions. No production file was changed.

- **Mapped** the per-token path, the coordinator and relay, `ShareComputeCore` and the simulations, and every recorded measurement (`research_notes/ShareCompute SADE/`). The native split does not use `ShareComputeCore` at all.
- **Ran on loopback** (`docs/evidence/f59-sade-loopback/`): 40 harness runs and 5 production-coordinator runs, all with tokens equal to the pinned reference.
  - E1 graph reuse: −94% upload a token, already on.
  - E2 the laptop's layers inside the probe: one link fewer, time within noise.
  - E3/E5 capability placement, pre-registered: −14.6% Coder, −14.0% 3B under the real budgets.
  - E6 a 2×2 interleaved over four rounds: placement −10.4% ± 3.3, locality within noise.
  - E4 relay TLS: about 0.75 ms a token.
- **Built** `tools/sade_plan.py`, a planner that searches splits under the budgets, realizes them as `tensor_split` shares and checks them against llama.cpp's own formula. Its self-test and negative control pass. Also built `tools/physical_projection.py`, the derived device projection.
- **Wrote** `reports/ShareCompute SADE feasibility.md` (all nine deliverables) and finding F59.
- **Not done:** any physical run, any production change. An automated map spot-check was stopped before it reported, after the operator asked to stop using multi-agent workflows; the report's own references were checked by hand.

## 2026-12-18 — F60: first physical per-node timing (cold and warm 3B runs), re-plan from it

The operator sent the all-device log bundles of a cold and a warm 3B Q8_0 run. Both were `PASS` with identical tokens, one commit (`309d78b`) on all five components, and both phones' logs present. They are the first physical reports with `node_timing`, the calibration F59 ranked first.

- **Measured:**
  - Per layer: laptop 61.5 ms cold and 49.2 warm, Android 7.8, iPhone 3.5-3.6. The laptop's stage is 51-53% of a token (809.6 ms cold, 680.8 warm).
  - The phones repeat within 1.6%; the laptop was 20% slower cold.
  - The laptop's first graph is most of prefill (9.4 s cold, 5.1 s warm).
  - `decode_ms` ÷ 15 overstates a token, which biased F59's projection.
  - The iPhone reported about 2,080 MB headroom; the Android phone was near its real memory limit.
  - Warm, the cache served every cacheable weight on both phones, none rejected.
- **Derived** (`docs/evidence/physical-f60-calibration/tools/replan.py`): the same plans from both runs. 5 / 17 / 14 → about 1.44-1.70 tok/s within today's memory; 1 / 15 / 20 → about 2.1-2.5 tok/s with the iPhone's budget raised.
- **Recorded:**
  - Both bundles, masked (LAN addresses, Windows account name), in `cold/` and `warm/`.
  - Finding F60.
  - An update note in the F59 report.
  - A `CLAUDE.md` status row.
- **Not done:** any re-planned run; the shares override (production change).
- **Found in passing:** `docs/evidence/physical-f55-coder/` still has the Windows account name in four committed files (`cold/` and `warm/` `events.jsonl` and `split.log`), unmasked. It was left as it is, pending the operator.

## 2026-12-18 — F61: the 1 / 15 / 20 speed plan, built and run on loopback

The operator approved the production change for 1 / 15 / 20 only ("Just 1/15/20").

- **Built** (commit `339158b`):
  - `split_cluster.py --layers L A I`, from a float32 mirror of llama.cpp's placement formula with a half-layer margin.
  - A placement check in `validate_proof`, and a `placement` block on every report.
  - A clearer refusal when a phone joins with a stale budget.
  - In the launcher, a **Layer split** choice. Its **Speed plan** (3B capacity model only) raises the iPhone's budget to 2,048 MiB, keeps the token and pin, and tells the operator to restart the iPhone app and rescan.
  - The phone apps are unchanged.
- **Tests:**
  - `test_split_cluster.py`: 100 OK. That includes 8 new tests: the F60 placement reproduction, all 946 three-way plans of 36 and 28 layers, and the gate in both directions.
  - `test_split_launcher.py`: 21 OK, 7 new.
  - `validate-agents.py` passes.
  - The dashboard was checked in headless Chromium.
  - Without the margin, proportional shares misplace 192 of the 946 plans.
- **Loopback** (runtime rebuilt from `339158b`, `docs/evidence/f61-layer-plan-loopback/`):
  - The plan PASSes with 0 / 1-15 / 16-36, allocations 89.9 / 1,191.1 / 1,927.5 MiB, and tokens equal to the reference.
  - The default PASSes unchanged, with the same combined bytes as F60.
  - The 36-layer plan on the 28-layer Coder model FAILs at the new check, although its tokens matched.
  - Median token time is the same both ways on one CPU (419.9 vs 420.3 ms), so speed is untested.
- **Recorded:** finding F61, a `CLAUDE.md` row, the operator guide's "Speed plan" section, and `task_plan.md` (f).
- **Not done:** any physical run; 5 / 17 / 14 in the kit; the F55 account-name masking (still waiting for the operator).
## 2026-12-17 — Two-device mode: Android phone hosts, iPhone 16e computes

Operator asked whether the split can run on the two phones alone. The laptop had three jobs (coordinator, probe, own worker). Of the two phones, only Android can take them: iOS gives an app no subprocesses, no Python and no long-lived server.

- `split_cluster.py`: `TOPOLOGIES` (`three`, `two`); `init --devices two`, `loopback --devices two`; a coordinator reads the layout from `cluster.json` (a config with no `devices` key is three-device). Budgets count against the layout (defaults 2048/1536 for two). The two-device physical gate accepts the Android host's own worker on loopback and requires an iOS, non-simulator, non-loopback iPhone. New `code` subcommand prints a node's `sc1.` pairing code (and a QR if `qrcode` is installed), optionally rewriting the host address.
- Tests: `test_split_cluster.py` 101 OK (9 new; a mutation removing the iPhone-loopback check is caught), `test_split_launcher.py` 14 OK. Real runs on a fresh desktop build: two-worker loopback PASS on the 0.5B model (android 15 layers, iphone 10) and on Coder 1.5B against `reference-coder.json` (17/12); three-worker loopback still PASS; coordinator mode with `ANDROID_ROOT` set and a Linux stand-in iPhone computed and was refused by the gate ("requires an Android host and a native iOS worker"), both on one build commit.
- **Not done:** anything in Termux or on the phones; the launcher has no two-device option; "laptop" wording in diagnostics is unchanged. Guide: `docs/TWO-PHONE-SPLIT.md`.

### Same day — the launcher hosts two-phone mode

- `split_launcher.py`: `--devices`, defaulting to `two` under Android (`ANDROID_ROOT`) and `three` elsewhere. A two-phone kit pairs into `pairing-two`, refuses a pairing for the other layout, shows only the iPhone's QR, passes the two-device budgets, and words the page and messages for "this phone". From a source checkout it uses `build/android/bin` (or `build/desktop/bin`), and opens the dashboard with `termux-open-url` when present.
- Found while driving it in Chromium: an unescaped apostrophe in the two-phone page text broke the page's whole script. Fixed; a new test runs `node --check` on the page script (it fails on the broken version, and is skipped where node is absent).
- Tests: `test_split_launcher.py` 23 OK (9 new; a mutation removing the layout check is caught). Real runs: launcher self-test in two-phone mode PASS (android 15, iphone 10 layers); the dashboard driven in Chromium at 412 px wide with `ANDROID_ROOT` set: Start, the iPhone pairing code read off the page, a Linux stand-in worker joined, and the run ended "Test failed: Two-device physical proof requires an Android host and a native iOS worker", as it should. The first self-test attempt failed the mixed-build gate because the binaries predated the commit; rebuilt.
- **Not done:** anything on a phone or in Termux.

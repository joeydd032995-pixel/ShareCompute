# Research notes: SADE (symmetry-aware distributed execution)

These are the working notes behind [`reports/ShareCompute SADE feasibility.md`](../../reports/ShareCompute%20SADE%20feasibility.md) and finding F59. The experiments and tools they rely on are in [`docs/evidence/f59-sade-loopback/`](../../docs/evidence/f59-sade-loopback/).

| File | What it is |
|---|---|
| `math_assessment.md` | Concepts A–H, each held to the brief's test that a symmetry must reduce actual work, not only decisions. Ends with an attempt to refute the global claim. |
| `per_token_path.md` | One decode token through the three-worker layer split: every RPC command, its bytes, and what blocks. Byte counts checked against F49's proxy counters. |
| `coordinator_relay_apps.md` | The laptop's relay and tunnels, how shares are chosen today, what is decided centrally and what each worker decides, and the coordination costs a locality-aware design could remove. |
| `core_planner_simulations.md` | `ShareComputeCore`'s `StagePlanner`, membership, leases and epochs, plus the Python simulations. The native split does not use the core at all. |
| `recorded_measurements.md` | Every recorded number a cost model can use: physical and loopback runs, model architecture, traffic, and per-device speed comparisons. |

The four maps were written by reading only: nothing was built or run to produce them. The references the report depends on were re-checked against the source. The rest of the maps' line references were not independently re-checked. A planned automated spot-check was stopped before it reported, so it adds nothing to that.

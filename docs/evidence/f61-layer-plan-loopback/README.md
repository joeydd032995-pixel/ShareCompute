# F61 — the F60 layer plan, run on loopback

Three loopback runs of the production coordinator (`scripts/split_cluster.py loopback`) at commit
`339158b`, with the desktop runtime rebuilt from that commit. All five components report that one
commit (`build.complete: true`). Container: x86_64 Linux, 4 cores, 16 GB. **Loopback only**: the three
"devices" are three processes on one CPU, so these runs test placement, memory and tokens, not speed.

| Folder | Model | Options | Result |
|---|---|---|---|
| `plan/` | 3B Q8_0 (`split-capacity.gguf`, 36 layers) | `--budgets 768 2048 2048 --layers 1 15 20` | **PASS**, tokens equal to `reference-capacity.json` |
| `default/` | 3B Q8_0 | none (budgets 768 / 2048 / 1536, the kit default) | **PASS**, tokens equal to the reference |
| `wrong-model/` | Coder 1.5B Q8_0 (`split-coder.gguf`, 28 layers) | `--budgets 768 2048 2048 --layers 1 15 20` | **FAIL** by design: the placement check |

Each folder holds `report.json`, the probe's `split.log` (the `layer N assigned to device RPCk`
lines the proof gate reads) and the coordinator's console output. The pairing files, the per-worker
logs and the log bundles were left out; the pairing holds each node's token.

## What the runs show

| | laptop | android | iphone | combined |
|---|---|---|---|---|
| `plan/` layers | 0 | 1-15 | 16-36 (36 = output) | |
| `plan/` allocated, MiB | 89.9 | 1,191.1 | 1,927.5 | 3,364,438,016 B |
| F60 memory model, MiB | 90.5 | 1,191.2 | 1,927.6 | |
| `default/` layers | 0-6 | 7-23 | 24-36 | |
| `default/` allocated, MiB | 562.2 | 1,348.3 | 1,298.6 | 3,364,962,304 B |

- The plan's allocations are within 0.6 MiB of what F60's memory model predicted, and inside every
  budget. The largest is 2,048 MiB, so the capacity claim still holds (`exceeds_largest_worker_budget`).
- The default run's placement and allocations are the same as both F60 physical runs, byte for byte
  in the combined total, so the default path is unchanged.
- Median token time is the same both ways on loopback (419.9 and 420.3 ms), as expected when every node
  has the same speed. The plan's predicted gain on the devices (about 2.1-2.5 tok/s) depends on the
  devices' different speeds and is **not** tested here.
- `wrong-model/` is a negative control. Its tokens matched the Coder reference, so without the new check
  this run would have passed under a different split. Instead it fails with: *"The model placed its
  layers laptop 0, android 1-12, iphone 13-28, not the planned laptop 0, android 1-15, iphone 16-36. The
  plan assumes a 36-layer model."*

## Reproduce

```bash
python3 scripts/build_split_runtime.py --jobs 4
python3 scripts/split_cluster.py loopback --worker-binary build/desktop/bin/sc-rpc-worker \
  --probe-binary build/desktop/bin/sc-split-probe --model models/split-capacity.gguf --out <dir> \
  --tokens 16 --reference native/split/reference-capacity.json --budgets 768 2048 2048 --layers 1 15 20 --timeout 1800
```

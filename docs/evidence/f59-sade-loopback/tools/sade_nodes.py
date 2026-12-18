"""Per-worker decode compute from a SADE/F49 harness run (no coordinator needed).

usage: python3 -I sade_nodes.py RUN_DIR N_WORKERS
Each workerN.log holds SC_STATS lines (every 250 ms) with cumulative graph_calls and compute_ns
(llama-timing.patch). The decode cost per graph is the compute added after the worker's first graph
(the prefill) divided by the graphs added after it: compute_ns is added when a graph finishes, so a
snapshot is consistent with its own graph_calls. Prints per-worker decode ms/graph, and the probe's
median token time with the remainder (token minus the sum of the workers' decode compute).
"""
import json, re, sys
D, N = sys.argv[1], int(sys.argv[2])
probe = json.loads(open(D + '/probe.out').read().split('SC_RESULT ', 1)[1])
tm = sorted(probe['token_ms']); med = tm[len(tm) // 2]
total = 0.0; out = {}
for i in range(1, N + 1):
    rows = [json.loads(l[9:]) for l in open(f'{D}/worker{i}.log') if l.startswith('SC_STATS ')]
    # The first snapshot taken after the worker's first graph (the prefill); every later graph is a decode
    # graph. Usually graph_calls == 1, but a 250 ms snapshot can miss that state when the prefill is quick.
    after = [r for r in rows if r['graph_calls'] >= 1]
    last = rows[-1]
    if not after or after[0]['graph_calls'] >= last['graph_calls']:
        out[f'w{i}'] = None; continue
    a = [r for r in after if r['graph_calls'] == after[0]['graph_calls']][-1]
    per = (last['compute_ns'] - a['compute_ns']) / (last['graph_calls'] - a['graph_calls']) / 1e6
    out[f'w{i}'] = {'decode_ms_per_graph': round(per, 2), 'decode_graphs': last['graph_calls'] - a['graph_calls'],
                    'compute_ms_at_anchor': round(a['compute_ns'] / 1e6, 1), 'anchor_graphs': a['graph_calls'], 'peak_mib': round(last['peak_bytes'] / 1048576, 1)}
    total += per
print(json.dumps({'median_token_ms': round(med, 2), 'workers': out, 'sum_worker_decode_ms': round(total, 2),
                  'remainder_ms': round(med - total, 2), 'token_ids_hash': hash(tuple(probe['token_ids']))}))

"""SADE planner prototype (research only; nothing in the kit imports it). Standard library only.

What it does, for one batch-1 decode through a layer split:
  1. Cost model, pre-registered and checked on loopback in E3/E5/E6:
         T(plan) = sum_i n_i * c_i + c_head(last node) + o
     n_i layers on node i (contiguous, in endpoint order), c_i that node's decode cost per layer, the output layer
     on the last endpoint (llama.cpp always puts it there), o everything that is not worker compute.
  2. Memory model, from the recorded allocations (byte-identical on loopback and on the devices, F37/F43):
         alloc_i = n_i * (m_layer + kv_layer) + compute_buffer_i (+ head_mib on the last node)
  3. Search: every contiguous integer split with n_i >= 1 (the proof gate) and alloc_i <= budget_i, optionally over
     endpoint orders (the order decides who holds the output layer). Exhaustive: O(L^(N-1)) splits per order, which
     is about 600 for N = 3 and L = 36. For larger N use a dynamic programme; nothing here claims optimality beyond
     "best under this cost model among the plans enumerated".
     Ties (equal predicted T, e.g. two nodes with the same c_i) are broken by the largest smallest memory headroom.
     That tie is where the equivalence-class symmetry lives: it removes decisions, not work.
  4. Realisation: shares (tensor_split) that make llama.cpp's own formula (src/llama-model.cpp:1599-1637, float32
     cumulative split points, upper_bound at il/(n_layer+1)) produce exactly the planned counts, re-checked here by
     re-running that formula in float32.

Run as a script for the self-test: it reproduces every placement recorded so far from its shares.
"""
import itertools, json, struct, sys
from bisect import bisect_right

def f32(x): return struct.unpack('f', struct.pack('f', x))[0]

def llama_assign(shares, n_layer, n_gpu_layers=None):
    """Device index (or 'CPU') for layers 0..n_layer (n_layer = output), as llama-model.cpp:1599-1637 computes it."""
    n_gpu_layers = n_layer + 1 if n_gpu_layers is None else n_gpu_layers
    splits, s = [], f32(0.0)
    for v in shares: s = f32(s + f32(v)); splits.append(s)
    splits = [f32(x / s) for x in splits]
    i_gpu_start = max(n_layer + 1 - n_gpu_layers, 0); act = min(n_gpu_layers, n_layer + 1)
    out = []
    for il in range(n_layer + 1):
        if il < i_gpu_start or il - i_gpu_start >= act: out.append('CPU'); continue
        out.append(bisect_right(splits, f32(f32(il - i_gpu_start) / act)))  # std::upper_bound
    return out

def counts(assign, n_devices):
    return [sum(1 for d in assign if d == k) for k in range(n_devices)]

def shares_for(slot_counts):
    """Shares whose cumulative split points sit half a slot below each boundary; slot_counts include the output slot."""
    total = sum(slot_counts); cum = 0; points = []
    for n in slot_counts: cum += n; points.append((cum - 0.5) / total)
    points[-1] = 1.0
    return [round(b - a, 6) for a, b in zip([0.0] + points[:-1], points)]

def plan(model, nodes, search_orders=False, margin_mib=0.0):
    """model: n_layer, m_layer_mib, kv_layer_mib, head_mib, head_cost_layers (c_head / c_i on the same node), o_ms.
    nodes: list of dicts name, budget_mib, c_ms (per layer), cb_mib (compute buffer when not last), cb_last_mib.
    margin_mib: headroom every node must keep below its budget. The memory model reproduces the recorded allocations
    exactly, but only at the recorded context length; a plan with a few MiB of headroom fails visibly (the worker
    refuses the buffer) if anything allocates more. The default 0 reproduces the pre-registered E3/E5 plans."""
    L = model['n_layer']; best = None
    orders = itertools.permutations(nodes) if search_orders else [nodes]
    for order in orders:
        N = len(order)
        for cut in itertools.combinations(range(1, L), N - 1):
            n = [b - a for a, b in zip((0,) + cut, cut + (L,))]
            alloc, ok = [], True
            for i, (node, k) in enumerate(zip(order, n)):
                last = i == N - 1
                a = k * (model['m_layer_mib'] + model['kv_layer_mib']) + (node['cb_last_mib'] if last else node['cb_mib']) + (model['head_mib'] if last else 0)
                alloc.append(a); ok = ok and a + margin_mib <= node['budget_mib']
            if not ok: continue
            T = sum(k * node['c_ms'] for node, k in zip(order, n)) + model['head_cost_layers'] * order[-1]['c_ms'] + model['o_ms']
            slack = min(node['budget_mib'] - a for node, a in zip(order, alloc))
            key = (round(T, 6), -slack)
            if best is None or key < best['key']:
                best = {'key': key, 'order': [x['name'] for x in order], 'layers': n, 'predicted_ms': round(T, 2),
                        'alloc_mib': [round(a, 1) for a in alloc], 'min_headroom_mib': round(slack, 1)}
    if best is None: return None
    slots = best['layers'][:-1] + [best['layers'][-1] + 1]
    best['shares'] = shares_for(slots)
    got = counts(llama_assign(best['shares'], L), len(slots))
    if got != slots: raise AssertionError(f'shares {best["shares"]} realise {got}, not {slots}')
    best.pop('key'); return best

def predict(model, nodes, layers):
    return sum(k * n['c_ms'] for n, k in zip(nodes, layers)) + model['head_cost_layers'] * nodes[-1]['c_ms'] + model['o_ms']

# Models: per-layer and head MiB from the GGUF tables and physical split.log (map_evidence section 4); buffers from the
# physical allocations: Coder 297.0 / 632.6 / 707.1 MiB, 3B 562.2 / 1348.3 / 1298.6 MiB (identical on loopback).
CODER = {'n_layer': 28, 'm_layer_mib': 47.434, 'kv_layer_mib': 0.5, 'head_mib': 236.47}
Q3B = {'n_layer': 36, 'm_layer_mib': 78.119, 'kv_layer_mib': 0.5, 'head_mib': 315.30}
CB = {'coder': (9.5, 39.2), '3b': (11.9, 39.9)}

def self_test():
    checks = [  # (shares, n_layer, n_gpu_layers, expected slot counts incl. output, where recorded)
        ([768, 2048, 1536], 28, None, [6, 13, 10], 'physical F55/F57 Coder 6/13/10'),
        ([768, 2048, 1536], 36, None, [7, 17, 13], 'physical F43-F48 3B 7/17/13'),
        ([768, 2048, 1536], 24, None, [5, 12, 8], 'physical F37 0.5B 5/12/8'),
        ([0.03, 0.47, 0.50], 28, None, [1, 14, 14], 'E3 capability 1/14/13+head'),
        ([0.46, 0.24, 0.30], 28, None, [14, 7, 8], 'E3 inverse 14/7/7+head'),
        ([0.02, 0.615, 0.365], 36, None, [1, 23, 13], 'E5 capability 1/23/12+head'),
        ([0.55, 0.45], 28, 23, [13, 10], 'E2/E6 budget-local: CPU 0-5, then 13 / 9+head'),
        ([0.5, 0.5], 28, 28, [14, 14], 'E6 capability-local: CPU 0, then 14 / 13+head'),
    ]
    out = []
    for shares, L, ngl, want, where in checks:
        a = llama_assign(shares, L, ngl); got = counts(a, len(shares))
        out.append({'case': where, 'expected': want, 'got': got, 'cpu_layers': a.count('CPU'), 'ok': got == want})
    # the realisation step must reproduce any plan exactly
    for L in (24, 28, 36):
        for cut in itertools.combinations(range(1, L + 1), 2):
            slots = [cut[0], cut[1] - cut[0], L + 1 - cut[1]]
            if counts(llama_assign(shares_for(slots), L), 3) != slots: out.append({'case': f'realise {slots} L={L}', 'ok': False})
    return out

if __name__ == '__main__':
    res = self_test()
    print(json.dumps({'all_ok': all(r['ok'] for r in res), 'cases': [r for r in res if 'expected' in r or not r['ok']]}, indent=1))
    # Reproduce E5's pre-registered plan with this general planner (phones one emulated class).
    e5 = {**Q3B, 'm_layer_mib': 79.3, 'kv_layer_mib': 0.0, 'head_mib': 346.9 - 0.0, 'head_cost_layers': 33.70 / 11.96, 'o_ms': 0.75}
    nodes = [{'name': 'laptop', 'budget_mib': 768, 'c_ms': 21.62, 'cb_mib': 0, 'cb_last_mib': 0},
             {'name': 'android', 'budget_mib': 2048, 'c_ms': 11.96, 'cb_mib': 0, 'cb_last_mib': 0},
             {'name': 'iphone', 'budget_mib': 1536, 'c_ms': 11.96, 'cb_mib': 0, 'cb_last_mib': 0}]
    print(json.dumps({'e5_replanned': plan(e5, nodes)}, indent=1))
    sys.exit(0 if all(r['ok'] for r in res) else 1)

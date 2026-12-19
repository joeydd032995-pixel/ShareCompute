"""What capability placement could be worth on the operator's devices: a DERIVED projection, not a measurement.

No device's per-layer decode cost has been measured (no physical report has node_timing), so the inputs below are
assumptions, the result is given as a function of them, and the one physical number that IS measured, the decode
step, is used to throw out combinations that cannot be true.

  c_L  laptop per-layer cost = f * c_host, c_host being the F59 host's per-layer cost at 2 threads (Coder 7.01 ms,
       3B 11.96 ms). f is the laptop's slowdown on the only model it ran alone, the 0.5B Q4_K_M (F37/F39: 618.7-725.7
       ms a step). Two anchors disagree by 2x because the two loopback hosts disagree on Q8_0 but not on the 0.5B:
         F59 host: 0.5B 156.4-167.6 ms a step (runs/local-calibration.json), so f = 3.7-4.6;
         F56 host: 0.5B 172.5 ms a token but Coder 14.6-15.3 ms a layer (2.1x the F59 host), so f = 7.5-9.2.
       Which host's Q8_0 speed the laptop resembles is unknown, so all four values are swept.
  c_A, c_I  phone per-layer costs = c_L / r, r swept 2-12 (the F37 0.5B split bounds r >= about 2); the iPhone is
       either equal to the Android or twice as fast (its DRAM is quoted 2-4x faster; secondary source).
  head  on the last device, costing head_cost_layers of its per-layer cost (loopback: Coder 4.40, 3B 2.82).
  o    the non-compute remainder, implied by the measured step: o = S - sum(n_i c_i) - head. A combination whose
       implied o is below 25 ms for every measured step (the logits row alone at the relay's 27 MB/s is 22.5 ms) is
       infeasible and dropped from the ranges.
  margin  every node keeps 64 MiB under its budget (a judgement, not derived; the memory model is exact only at
       the recorded context). Budgets are the kit's 768 / 2,048 / 1,536 MiB.
Measured steps (decode_ms / 15): Coder 655.1-706.9 ms (F55, F57), 3B 763.9-908.1 ms (F43-F48).
"""
import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from sade_plan import plan, predict, CODER, Q3B, CB

MODELS = {'coder': (CODER, 7.01, 4.40, (6, 13, 9), (655.1, 706.9)), '3b': (Q3B, 11.96, 2.82, (7, 17, 12), (763.9, 908.1))}
O_MIN, MARGIN = 25.0, 64.0
out = {'assumptions': __doc__.strip().splitlines(), 'scenarios': [], 'ranges': {}}
for name, (model, c_host, head_layers, current, steps) in MODELS.items():
    cb, cbl = CB[name]
    for f in (3.7, 4.6, 7.5, 9.2):
        for r in (2, 3, 5, 8, 12):
            for iphone_x in (1, 2):
                cL = f * c_host; cA = cL / r; cI = cA / iphone_x
                m = {**model, 'head_cost_layers': head_layers, 'o_ms': 0.0}
                nodes = [{'name': 'laptop', 'budget_mib': 768, 'c_ms': cL, 'cb_mib': cb, 'cb_last_mib': cbl},
                         {'name': 'android', 'budget_mib': 2048, 'c_ms': cA, 'cb_mib': cb, 'cb_last_mib': cbl},
                         {'name': 'iphone', 'budget_mib': 1536, 'c_ms': cI, 'cb_mib': cb, 'cb_last_mib': cbl}]
                compute_now = predict(m, nodes, current)
                implied_o = [round(s - compute_now, 1) for s in steps]
                ok_steps = [s for s, o in zip(steps, implied_o) if o >= O_MIN]
                for orders in (False, True):
                    p = plan(m, nodes, search_orders=orders, margin_mib=MARGIN)
                    saving = compute_now - p['predicted_ms']
                    out['scenarios'].append({
                        'model': name, 'f': f, 'r_android': r, 'iphone_vs_android': iphone_x, 'order_searched': orders,
                        'feasible': bool(ok_steps), 'implied_o_ms': implied_o,
                        'c_ms': {'laptop': round(cL, 1), 'android': round(cA, 1), 'iphone': round(cI, 1)},
                        'compute_now_ms': round(compute_now, 1), 'laptop_stage_now_ms': round(current[0] * cL, 1),
                        'plan': dict(zip(p['order'], p['layers'])), 'alloc_mib': dict(zip(p['order'], p['alloc_mib'])),
                        'min_headroom_mib': p['min_headroom_mib'], 'shares': p['shares'], 'saving_ms': round(saving, 1),
                        'tok_s_now': [round(1000 / s, 2) for s in reversed(ok_steps)],
                        'tok_s_projected': [round(1000 / (s - saving), 2) for s in reversed(ok_steps)]})
    rows = [x for x in out['scenarios'] if x['model'] == name]
    fixed = [x for x in rows if not x['order_searched']]; free = [x for x in rows if x['order_searched']]
    fs = [x for x in fixed if x['feasible']]
    out['ranges'][name] = {
        'feasible_scenarios': f'{len(fs)} of {len(fixed)}',
        'infeasible': sorted({f"f={x['f']} r={x['r_android']} iPhone x{x['iphone_vs_android']}" for x in fixed if not x['feasible']}),
        'saving_ms': [min(x['saving_ms'] for x in fs), max(x['saving_ms'] for x in fs)],
        'tok_s_now': [min(min(x['tok_s_now']) for x in fs), max(max(x['tok_s_now']) for x in fs)],
        'tok_s_projected': [min(min(x['tok_s_projected']) for x in fs), max(max(x['tok_s_projected']) for x in fs)],
        'extra_from_order_search_ms': [round(min(b['saving_ms'] - a['saving_ms'] for a, b in zip(fixed, free) if a['feasible']), 1),
                                       round(max(b['saving_ms'] - a['saving_ms'] for a, b in zip(fixed, free) if a['feasible']), 1)],
        'plans': sorted({json.dumps(x['plan']) for x in fs})}
# The same devices ran both models, so a speed assumption must fit BOTH models' steps; and if the non-compute remainder
# is mostly network and relay (the logits row is the same size for both), one o should fit both. Sessions, builds and
# Wi-Fi differed between the Coder (F55/F57) and 3B (F43-F48) runs, so this is a hint, not a measurement.
key = lambda x: (x['f'], x['r_android'], x['iphone_vs_android'])
C = {key(x): x for x in out['scenarios'] if x['model'] == 'coder' and not x['order_searched']}
B = {key(x): x for x in out['scenarios'] if x['model'] == '3b' and not x['order_searched']}
joint = []
for k in C:
    c, b = C[k], B[k]
    if not (c['feasible'] and b['feasible']): continue
    common = max(c['implied_o_ms'][0], b['implied_o_ms'][0]) <= min(c['implied_o_ms'][1], b['implied_o_ms'][1])
    joint.append({'f': k[0], 'r_android': k[1], 'iphone_vs_android': k[2], 'one_remainder_fits_both': common,
                  'implied_o_ms': {'coder': c['implied_o_ms'], '3b': b['implied_o_ms']},
                  'saving_ms': {'coder': c['saving_ms'], '3b': b['saving_ms']},
                  'tok_s_projected': {'coder': c['tok_s_projected'], '3b': b['tok_s_projected']}})
out['ranges']['both_models_feasible'] = joint
cj = [j for j in joint if j['one_remainder_fits_both']]
out['ranges']['one_remainder_fits_both'] = {
    'scenarios': [f"f={j['f']} r={j['r_android']} iPhone x{j['iphone_vs_android']}" for j in cj],
    'implied_o_ms': [min(min(j['implied_o_ms']['coder'][0], j['implied_o_ms']['3b'][0]) for j in cj),
                     max(max(j['implied_o_ms']['coder'][1], j['implied_o_ms']['3b'][1]) for j in cj)],
    'saving_ms_coder': [min(j['saving_ms']['coder'] for j in cj), max(j['saving_ms']['coder'] for j in cj)],
    'saving_ms_3b': [min(j['saving_ms']['3b'] for j in cj), max(j['saving_ms']['3b'] for j in cj)],
    'tok_s_coder': [min(min(j['tok_s_projected']['coder']) for j in cj), max(max(j['tok_s_projected']['coder']) for j in cj)],
    'tok_s_3b': [min(min(j['tok_s_projected']['3b']) for j in cj), max(max(j['tok_s_projected']['3b']) for j in cj)]}
if '--summary' in sys.argv:
    for x in out['scenarios']:
        if x['order_searched']: continue
        print(f"{x['model']:5} f={x['f']:<4} r={x['r_android']:<2} iPhone x{x['iphone_vs_android']} "
              f"{'ok' if x['feasible'] else 'NO'} implied o {x['implied_o_ms']} laptop {x['laptop_stage_now_ms']} ms: "
              f"plan {x['plan']} headroom {x['min_headroom_mib']} saves {x['saving_ms']} ms {x['tok_s_now']} -> {x['tok_s_projected']}")
    print(json.dumps({k: v for k, v in out['ranges'].items() if k != 'both_models_feasible'}, indent=1))
else:
    json.dump(out, sys.stdout, indent=1)

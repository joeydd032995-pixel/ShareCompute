"""SADE E5 (3B Q8_0, real budgets 768/2048/1536 MiB) plan and prediction, written before the E5 placement runs.

Calibration: e5-budget-r1 (laptop 7, android 17, iphone 12 + head; laptop emulated slow, phones one class).
Plan search: minimise T(n) = n_L c_slow + (n_A + n_I) c_fast + c_head + o subject to
  n_L >= 1 (the proof gate wants every node to hold a layer), n_L + n_A + n_I = 36,
  peak_i = n_i * m_layer (+ head_and_buffers on the last node) <= budget_i.
Within the phone class every split of n_A + n_I has the same predicted compute, so the class total is the only
compute decision; the remaining freedom is resolved by maximising the smallest memory headroom.
"""
import json
c_slow = 151.37 / 7; c_fast = 203.31 / 17; c_head = 177.21 - 12 * c_fast; o = 532.64 - (151.37 + 203.31 + 177.21)
m_layer = 1348.3 / 17; head_mem = 1298.6 - 12 * m_layer
budget = {'laptop': 768, 'android': 2048, 'iphone': 1536}
best = None
for nL in range(1, 37):
    for nA in range(0, 37 - nL):
        nI = 36 - nL - nA
        peak = {'laptop': nL * m_layer, 'android': nA * m_layer, 'iphone': nI * m_layer + head_mem}
        if any(peak[k] > budget[k] for k in budget): continue
        T = nL * c_slow + (nA + nI) * c_fast + c_head + o
        slack = min(budget[k] - peak[k] for k in budget)
        key = (round(T, 6), -slack)
        if best is None or key < best[0]: best = (key, (nL, nA, nI), T, peak, slack)
_, plan, T, peak, slack = best
print(json.dumps({'c_slow_ms_per_layer': round(c_slow, 2), 'c_fast_ms_per_layer': round(c_fast, 2), 'c_head_ms': round(c_head, 2),
                  'o_ms': round(o, 2), 'm_layer_mib': round(m_layer, 1), 'head_and_buffers_mib': round(head_mem, 1),
                  'budget_plan_predicted_ms': round(7 * c_slow + 29 * c_fast + c_head + o, 1),
                  'capability_plan': plan, 'capability_predicted_ms': round(T, 1),
                  'capability_predicted_peak_mib': {k: round(v, 1) for k, v in peak.items()}, 'min_headroom_mib': round(slack, 1)}, indent=1))

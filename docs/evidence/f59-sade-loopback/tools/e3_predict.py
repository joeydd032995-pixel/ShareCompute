"""SADE E3 cost model, written before the E3 placement runs (pre-registered prediction).

Batch-1 decode through a layer split is one sequential chain, so a token costs
    T(n) = sum_i n_i * c_i + c_head + o
with n_i the layers on node i, c_i its per-layer decode cost, c_head the output layer on the last node
and o everything that is not worker compute (hops, relay, probe). Calibration comes from e3-budget-r1/r2
(laptop 6, android 13, iphone 9 + head; laptop emulated slow: 1 thread on 1 core).
Equivalence-class assumption under test: android and iphone are the same emulated device class
(2 threads, cores 2-3), so iphone's per-layer cost is taken to be android's, and the head is the rest.
"""
import json
w1 = (78.27 + 80.66) / 2; w2 = (88.24 + 93.91) / 2; w3 = (92.94 + 94.87) / 2; tok = (265.41 + 266.18) / 2
c_slow = w1 / 6; c_fast = w2 / 13; c_head = w3 - 9 * c_fast; o = tok - (w1 + w2 + w3)
def T(n): return n[0] * c_slow + (n[1] + n[2]) * c_fast + c_head + o
plans = {'budget (6/13/9+head)': (6, 13, 9), 'capability (1/14/13+head)': (1, 14, 13), 'inverse (14/7/7+head)': (14, 7, 7)}
print(json.dumps({'c_slow_ms_per_layer': round(c_slow, 2), 'c_fast_ms_per_layer': round(c_fast, 2), 'c_head_ms': round(c_head, 2),
                  'o_ms': round(o, 2), 'predicted_token_ms': {k: round(T(v), 1) for k, v in plans.items()}}, indent=1))

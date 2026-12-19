"""SADE E6 prediction, written before the E6 runs (pre-registered): the 2x2 of placement (budget, capability) and
locality (laptop layers on its own RPC worker, or computed inside the probe) under E3's emulation.

E6 reuses E3's calibration (tools/e3_prediction.json, from e3-budget-r1/r2). The local arms run the laptop's layers
on the probe's own CPU backend with 1 thread on core 1, the same resources E3 gave the laptop worker, so the model
assumes the same per-layer cost c_slow there. The only term locality changes on loopback is o: one link and one
round trip a token fewer. E2 measured that hop at about 0.5 ms with no emulation, so o_local = o - 0.5 (an
assumption, inside the noise either way). The prediction is therefore that locality changes the token time by
about 0.5 ms and placement by about 31 ms, i.e. that the two effects are separable and placement dominates.
"""
import json
cal = json.load(open(__file__.replace('e6_predict.py', 'e3_prediction.json')))
c_slow, c_fast, c_head, o = cal['c_slow_ms_per_layer'], cal['c_fast_ms_per_layer'], cal['c_head_ms'], cal['o_ms']
def T(n, local): return n[0] * c_slow + (n[1] + n[2]) * c_fast + c_head + (o - 0.5 if local else o)
arms = {'budget, rpc (e3-budget)': ((6, 13, 9), False), 'capability, rpc (e3-cap)': ((1, 14, 13), False),
        'budget, local (e6-bl)': ((6, 13, 9), True), 'capability, local (e6-cl)': ((1, 14, 13), True)}
print(json.dumps({'calibration': cal, 'predicted_token_ms': {k: round(T(*v), 1) for k, v in arms.items()}}, indent=1))

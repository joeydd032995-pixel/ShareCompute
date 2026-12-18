"""Summarise one SADE harness run directory into a small JSON (what docs/evidence/f59-sade-loopback/runs holds).

usage: python3 -I collect.py RUN_DIR N_WORKERS REFERENCE_JSON > summary.json
Token check: the run's token ids must start with the pinned reference's (runs generate 16 or 32 tokens; the
references hold 16), or equal the run's whole sequence when the run is shorter.
"""
import json, re, subprocess, sys, os
D, N, ref_path = sys.argv[1], int(sys.argv[2]), sys.argv[3]
here = os.path.dirname(os.path.abspath(__file__))
probe = json.loads(open(D + '/probe.out').read().split('SC_RESULT ', 1)[1])
ref = json.load(open(ref_path))['token_ids']
k = min(len(ref), len(probe['token_ids']))
err = open(D + '/probe.err').read()
layers = {}
for m in re.finditer(r'layer\s+(\d+) assigned to device (\w+)', err): layers.setdefault(m.group(2), []).append(int(m.group(1)))
nodes = json.loads(subprocess.check_output([sys.executable, '-I', here + '/sade_nodes.py', D, str(N)]))
proxies = {f'link{i}': json.load(open(f'{D}/proxy{i}.json')) for i in range(1, N + 1) if os.path.exists(f'{D}/proxy{i}.json')}
window = subprocess.run([sys.executable, '-I', os.path.join(os.environ['F49_TOOLS'], 'analyze_decode_window.py'), D, str(N)],
                        capture_output=True, text=True).stdout.strip().splitlines()
print(json.dumps({'run': os.path.basename(D.rstrip('/')), 'config': json.load(open(D + '/cfg.json')),
                  'graph_reuse_disabled': 'graph reuse disabled' in err, 'pipeline_parallel': 'pipeline parallelism enabled' in err,
                  'layers_by_device': {d: [min(v), max(v), len(v)] for d, v in layers.items()},
                  'tokens_generated': len(probe['token_ids']), 'matches_reference_prefix': probe['token_ids'][:k] == ref[:k], 'compared_tokens': k,
                  'prefill_ms': round(probe['prefill_ms'], 1), 'decode_ms': round(probe['decode_ms'], 1), 'wall_ms': round(probe['wall_ms'], 1),
                  'token_ms': [round(x, 2) for x in probe['token_ms']], 'nodes': nodes, 'decode_window_per_token': window,
                  'proxies_whole_run': {k2: {x: v[x] for x in ('c2s', 's2c', 'turns', 'conns')} for k2, v in proxies.items()}}, indent=1))

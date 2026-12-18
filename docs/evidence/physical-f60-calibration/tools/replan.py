"""F60: re-plan the 3B Q8_0 split from the first physical node_timing (the cold and warm runs in ../cold/, ../warm/).

Reads only files in this evidence folder and the F59 planner; changes nothing. Everything it prints is either read
straight from a run or derived from it by the F59 cost model, and is labelled which.

Cost model (F59): token = sum(n_i * c_i) + head * c_last + o. It is a sum, not a makespan, because the probe walks
the endpoints one at a time and no two workers compute at once. o is the measured remainder (network, relay, TLS,
the probe's own graph and sampling) and is held fixed: placement does not change it to first order.

Per-layer costs come from node_timing.decode_compute_ms_per_graph divided by the layers each node held. The last
node also runs the output head, whose cost in layers is not measurable from one run; 2.82 (F59 loopback) and 4.04
(its weight bytes relative to a layer) are both tried. The laptop's mean per graph is also compared with its median,
read from the per-graph SC_STATS deltas in laptop-worker.log.

Run:  python3 -I docs/evidence/physical-f60-calibration/tools/replan.py   (writes replan.json beside this file)
"""
import glob, json, os, statistics, sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..', '..', 'f59-sade-loopback', 'tools'))
from sade_plan import plan, predict, Q3B, CB  # noqa: E402

ORDER = ['laptop', 'android', 'iphone']
CB_3B, CBL_3B = CB['3b']
MARGIN = 64.0
TOL = 1.0  # MiB: the planner's memory model puts 17 layers at 1,348.4 MiB, the run allocated 1,348.3


def analyse(run_dir):
    r = json.load(open(os.path.join(run_dir, 'report.json')))
    nt, workers, gen = r['node_timing'], r['workers'], r['generation']
    n_layers = {k: len(workers[k]['layers']) for k in ORDER}
    n_layers['iphone'] -= 1  # its last slot is the output head (36 repeating layers: 7 + 17 + 12)
    assert sum(n_layers.values()) == 36, n_layers
    graph_ms = {k: nt['nodes'][k]['decode_compute_ms_per_graph'] for k in ORDER}
    o_ms = nt['decode_token']['other_ms']
    median_step = nt['decode_token']['median_token_ms']

    # Laptop per-graph compute from its own cumulative counters.
    stats = [json.loads(l[9:]) for l in open(os.path.join(run_dir, 'laptop-worker.log')) if l.startswith('SC_STATS ')]
    first = {}
    for s in stats:
        first.setdefault(s['graph_calls'], s['compute_ns'])
    calls = sorted(first)
    per_graph = [(first[b] - first[a]) / 1e6 for a, b in zip(calls, calls[1:])]
    laptop_prefill_ms, laptop_decode = per_graph[0], per_graph[1:]

    # Prefill graph per node = whole-run compute minus the decode graphs.
    prefill_graph_ms = {k: round(nt['nodes'][k]['run_compute_ms'] - nt['nodes'][k]['decode_graphs'] * graph_ms[k], 1)
                        for k in ORDER}

    # Android memory, from the phone's own log, this run's session only (the log spans the app's whole life, and
    # avail is logged only when it changes).
    alog = glob.glob(os.path.join(run_dir, 'devices', 'android', '*.jsonl'))[0]
    amem = [json.loads(l) for l in open(alog) if l.strip()]
    start = max(i for i, e in enumerate(amem) if e.get('ev') == 'mem' and e.get('when') == 'session-start')
    session = amem[start:]
    android_peak_rss = max(e['rss_mib'] for e in session if e.get('ev') == 'native')
    in_run = [e for e in session if e.get('ev') == 'mem' and e.get('when') == 'changed' and e['rss_mib'] > 300]
    lowest = min(in_run, key=lambda e: e['avail_mib'])

    # iPhone headroom at its peak allocation, from its own telemetry.
    ilog = glob.glob(os.path.join(run_dir, 'devices', 'iphone', '*.txt'))[0]
    tel = []
    for l in open(ilog):
        try:
            e = json.loads(l)
        except ValueError:
            continue
        if e.get('ev') == 'telemetry':
            tel.append(e)
    peak_alloc = max(e['allocated_bytes'] for e in tel)
    iphone_headroom = min(e['headroom_mb'] for e in tel if e['allocated_bytes'] == peak_alloc)

    alloc_now = {k: workers[k]['run_allocated_bytes'] / 2**20 for k in ORDER}
    constraint_sets = {
        'kit budgets (768/2048/1536)': {'laptop': 768, 'android': 2048, 'iphone': 1536},
        "kit budgets, Android held at this run's allocation": {'laptop': 768, 'android': alloc_now['android'] + MARGIN + TOL, 'iphone': 1536},
        'Android held, iPhone budget raised to 2048': {'laptop': 768, 'android': alloc_now['android'] + MARGIN + TOL, 'iphone': 2048},
    }
    out = {'source': '%s/report.json (run %s), laptop-worker.log, both phones\' logs'
                     % (os.path.basename(run_dir), json.load(open(os.path.join(run_dir, 'contents.json')))['run']),
           'measured': {
               'decode_compute_ms_per_graph': graph_ms, 'layers_held': n_layers, 'other_ms': o_ms,
               'median_token_ms': median_step, 'tok_s_median': round(1000 / median_step, 3),
               'decode_ms_over_15': round(gen['decode_ms'] / 15, 1),
               'mean_token_ms': round(statistics.mean(gen['token_ms']), 1),
               'laptop_per_graph_ms': {'prefill': round(laptop_prefill_ms, 1), 'decode_median': round(statistics.median(laptop_decode), 1),
                                       'decode_min': round(min(laptop_decode), 1), 'decode_max': round(max(laptop_decode), 1)},
               'prefill_graph_ms': prefill_graph_ms, 'prefill_ms': gen['prefill_ms'],
               'prefill_over_decode_graph': {k: round(prefill_graph_ms[k] / graph_ms[k], 1) for k in ORDER},
               'decode_rtt_median_ms': {k: nt['nodes'][k]['decode_rtt_ms']['median'] for k in ORDER},
               'alloc_mib': {k: round(v, 1) for k, v in alloc_now.items()},
               'laptop_available_at_start_mib': round(r['host_memory']['at_start']['available_bytes'] / 2**20, 1),
               'laptop_min_available_mib': round(r['host_memory']['min_available_bytes'] / 2**20, 1),
               'checksum_mib_per_s': r['model_checksum']['mib_per_s'],
               'split_generation_ms': next(p['duration_ms'] for p in r['phases']['phases'] if p['name'] == 'split_generation'),
               'bytes_to_worker': {k: workers[k]['bytes_to_worker'] for k in ORDER},
               'android': {'total_mib': session[0].get('total_mib'), 'low_threshold_mib': session[0].get('threshold_mib'),
                           'peak_rss_mib': android_peak_rss, 'lowest_avail_logged_mib': lowest['avail_mib'],
                           'rss_at_that_reading_mib': lowest['rss_mib']},
               'iphone_headroom_mb_at_peak_alloc': iphone_headroom},
           'plans': []}

    for head in (2.82, 4.04):
        c = {'laptop': graph_ms['laptop'] / n_layers['laptop'], 'android': graph_ms['android'] / n_layers['android'],
             'iphone': graph_ms['iphone'] / (n_layers['iphone'] + head)}
        for laptop_stat in ('mean', 'median'):
            cc = dict(c)
            if laptop_stat == 'median':
                cc['laptop'] = statistics.median(laptop_decode) / n_layers['laptop']
            m = {**Q3B, 'head_cost_layers': head, 'o_ms': o_ms}
            for cname, budgets in constraint_sets.items():
                nodes = [{'name': k, 'budget_mib': budgets[k], 'c_ms': cc[k], 'cb_mib': CB_3B, 'cb_last_mib': CBL_3B} for k in ORDER]
                now = predict(m, nodes, tuple(n_layers[k] for k in ORDER))
                p = plan(m, nodes, search_orders=False, margin_mib=MARGIN)
                # 'now' reproduces the measured step only when the laptop uses its mean (o was defined from the mean),
                # so the projection subtracts the predicted saving from the measured median step.
                out['plans'].append({
                    'head_cost_layers': head, 'laptop_cost_from': laptop_stat, 'constraints': cname,
                    'c_ms_per_layer': {k: round(v, 3) for k, v in cc.items()},
                    'predicted_now_ms': round(now, 1), 'plan': dict(zip(p['order'], p['layers'])),
                    'alloc_mib': dict(zip(p['order'], p['alloc_mib'])), 'min_headroom_mib': p['min_headroom_mib'],
                    'shares': p['shares'], 'predicted_ms': round(p['predicted_ms'], 1),
                    'saving_ms': round(now - p['predicted_ms'], 1),
                    'tok_s': round(1000 / p['predicted_ms'], 2),
                    'projected_token_ms': round(median_step - (now - p['predicted_ms']), 1),
                    'tok_s_from_measured_step': round(1000 / (median_step - (now - p['predicted_ms'])), 2)})
    return out


runs = {}
for name in ('cold', 'warm'):
    d = os.path.join(HERE, '..', name)
    if os.path.isdir(d):
        runs[name] = analyse(d)
json.dump(runs, open(os.path.join(HERE, 'replan.json'), 'w'), indent=1)
for name, out in runs.items():
    ms = out['measured']
    print(f'== {name}:', json.dumps({k: ms[k] for k in ('decode_compute_ms_per_graph', 'other_ms', 'median_token_ms', 'decode_ms_over_15',
                                                         'prefill_graph_ms', 'laptop_per_graph_ms', 'laptop_min_available_mib',
                                                         'android', 'iphone_headroom_mb_at_peak_alloc')}))
    for p in out['plans']:
        print(f"  head={p['head_cost_layers']} laptop={p['laptop_cost_from']:<6} {p['constraints']:<52} "
              f"plan={p['plan']} save={p['saving_ms']:>6} ms -> {p['projected_token_ms']} ms, {p['tok_s_from_measured_step']} tok/s "
              f"(alloc {p['alloc_mib']}, headroom {p['min_headroom_mib']})")

#!/usr/bin/env python3
"""Real-model pass, post-compute worker death, insufficient-buffer-budget and weight-cache tests."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

def main():
    p=argparse.ArgumentParser(); p.add_argument('--bin-dir', type=Path, required=True)
    p.add_argument('--model', type=Path, required=True); p.add_argument('--out', type=Path, required=True); a=p.parse_args()
    suffix = '.exe' if os.name == 'nt' else ''
    base = [sys.executable, str(Path(__file__).with_name('split_cluster.py')), 'loopback',
            '--worker-binary', str(a.bin_dir / ('sc-rpc-worker' + suffix)),
            '--probe-binary', str(a.bin_dir / ('sc-split-probe' + suffix)), '--model', str(a.model)]
    for name, args, expected in [('success', ['--tokens','24'], 0),
                                 ('worker-death', ['--tokens','128','--kill-worker','android'], 1),
                                 ('memory-refusal', ['--tokens','8','--budgets','64','64','64'], 1)]:
        out = a.out / name
        result = subprocess.run(base + ['--out', str(out)] + args, timeout=720)
        report = json.loads((out/'report.json').read_text())
        assert result.returncode == expected, (name, result.returncode)
        assert report['status'] == ('PASS' if expected == 0 else 'FAIL'), report
        assert not report['physical_devices']
        if name == 'success': verify_timing(report); verify_device_logs(report, out)
        # A worker that died mid-run cannot send its log; the others still must, and the run still reports.
        if name == 'worker-death': assert 'device_logs' in report and sum(e['received'] for e in report['device_logs'].values()) >= 1, report.get('device_logs')
        if name == 'worker-death': assert report.get('fault_trigger', {}).get('graph_calls_before_kill', 0) > 0, report
        if name == 'memory-refusal':
            logs = '\n'.join(p.read_text(encoding='utf-8') for p in out.glob('*-worker.log'))
            assert 'buffer budget exceeded' in logs, logs[-2000:]
        print(f'VERIFIED {name}', flush=True)
    verify_cache(base, a.out)

def verify_timing(report):
    """Per-node compute (llama-timing.patch) and the kernel RTT of each tunnel, read on this OS (E1)."""
    timing = report['node_timing']
    assert len(report['generation']['token_ms']) == len(report['generation']['token_ids']) - 1, report['generation']
    for node, entry in timing['nodes'].items():
        assert entry['compute_reported'] and entry['run_graphs'] > 0, (node, entry)
        assert entry['decode_graphs'] > 0 and entry['decode_compute_ms_per_graph'] > 0, (node, entry)
        rtt = entry['decode_rtt_ms']
        assert rtt and rtt['n'] > 0 and 0 <= rtt['min'] <= rtt['max'] < 1000, (node, rtt)
    assert timing['decode_token']['median_token_ms'] > 0, timing
    print('VERIFIED node-timing ' + ', '.join(f"{n} {e['decode_compute_ms_per_graph']} ms/graph rtt {e['decode_rtt_ms']['median']} ms"
                                             for n, e in timing['nodes'].items()), flush=True)

def verify_device_logs(report, out):
    """The end-of-run log exchange: every worker sent its log and kept the bundle of all of them."""
    import zipfile
    logs = report['device_logs']
    assert set(logs) == {'laptop', 'android', 'iphone'} and all(e['received'] and e['bytes'] > 0 for e in logs.values()), logs
    for node in logs:
        with zipfile.ZipFile(out / f'{node}-all-logs.zip') as z:
            names = set(z.namelist())
            assert {'report.json', 'events.jsonl', 'split.log', 'contents.json'} <= names, (node, names)
            assert {f'devices/{n}/{n}-worker.log' for n in logs} <= names, (node, names)
            assert json.loads(z.read('report.json'))['status'] == 'PASS', node
            assert not any(n.startswith('pairing') or n.endswith(('.pem', '.json')) and n not in ('report.json', 'contents.json')
                           for n in names), (node, names)
    print('VERIFIED device-logs every worker sent its log and saved the bundle of all three', flush=True)

def run_split(base, out, *args):
    result = subprocess.run(base + ['--out', str(out), '--tokens', '16', *args], timeout=720)
    report = json.loads((out / 'report.json').read_text())
    assert result.returncode == 0 and report['status'] == 'PASS', report
    return report['workers']

def verify_cache(base, root):
    """Every run must still match the laptop-only baseline; that is what proves a hit loaded the right bytes."""
    cache = root / 'cache'
    cold = run_split(base, root / 'cache-cold', '--cache-dir', str(cache))
    for node, w in cold.items():
        assert w['cache']['cache_stored_bytes'] > 0 and w['cache']['cache_hit_bytes'] == 0, (node, w)
    print('VERIFIED cache-cold', flush=True)

    warm = run_split(base, root / 'cache-warm', '--cache-dir', str(cache))
    for node, w in warm.items():
        assert w['cache']['cache_hit_bytes'] > 0 and w['cache']['cache_rejected'] == 0, (node, w)
        # Weights dominate the upload; a warm worker should receive well under half of a cold one.
        assert w['bytes_to_worker'] < cold[node]['bytes_to_worker'] / 2, (node, w['bytes_to_worker'], cold[node]['bytes_to_worker'])
    print('VERIFIED cache-warm ' + ', '.join(f"{n} {cold[n]['bytes_to_worker']}->{w['bytes_to_worker']} bytes"
                                            for n, w in warm.items()), flush=True)

    # A flipped byte and a file cut short, as a phone killed mid-write could leave, plus a file
    # with junk appended, which must not spill into the next tensor. All three must be rejected
    # and re-sent; none may reach the model.
    files = sorted((f for f in (cache / 'android').iterdir() if f.is_file()), key=lambda f: f.stat().st_size, reverse=True)
    flipped, truncated, extended = files[0], files[1], files[2]
    data = bytearray(flipped.read_bytes()); data[len(data) // 2] ^= 0xFF; flipped.write_bytes(data)
    with truncated.open('r+b') as f: f.truncate(truncated.stat().st_size // 2)
    with extended.open('ab') as f: f.write(b'\xff' * (1 << 20))
    damaged = run_split(base, root / 'cache-damaged', '--cache-dir', str(cache))
    assert damaged['android']['cache']['cache_rejected'] == 3, damaged['android']
    assert damaged['android']['cache']['cache_stored_bytes'] > 0, damaged['android']
    assert all(damaged[n]['cache']['cache_rejected'] == 0 for n in ('laptop', 'iphone')), damaged
    print('VERIFIED cache-damaged', flush=True)

    healed = run_split(base, root / 'cache-healed', '--cache-dir', str(cache))
    assert all(w['cache']['cache_rejected'] == 0 and w['cache']['cache_stored_bytes'] == 0 for w in healed.values()), healed
    print('VERIFIED cache-healed', flush=True)

if __name__ == '__main__': main()

#!/usr/bin/env python3
"""Execute the actual iOS app against two native desktop workers on a Mac CI runner."""
import argparse
import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import time

def run(*args, timeout=180):
    print(' '.join(args), flush=True)
    return subprocess.run(args, check=True, timeout=timeout)

def boot(udid, booted, attempts=2):
    """Boot the simulator, erasing it and trying again if it never finishes booting.

    Hosted macOS runners sometimes hang a first boot in a system migration (CoreLocationMigrator
    was seen on PR #28, and the main-branch run for PR #31 timed out the same way). Nothing of
    ours has run at that point, and a factory-reset device boots cleanly.
    """
    for attempt in range(1, attempts + 1):
        try:
            if not booted: run('xcrun','simctl','boot',udid)
            run('xcrun','simctl','bootstatus',udid,'-b', timeout=300)
            return
        except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as e:
            if attempt == attempts: raise
            print(f'Simulator boot attempt {attempt} failed ({type(e).__name__}); erasing and retrying', flush=True)
            subprocess.run(['xcrun','simctl','shutdown',udid], check=False, timeout=120)
            run('xcrun','simctl','erase',udid, timeout=300)
            booted = False
def main():
    p=argparse.ArgumentParser(); p.add_argument('--app', type=Path, required=True)
    p.add_argument('--bin-dir', type=Path, required=True); p.add_argument('--model', type=Path, required=True)
    p.add_argument('--out', type=Path, required=True); a=p.parse_args()
    devices = json.loads(subprocess.check_output(['xcrun','simctl','list','devices','available','--json']))
    phone = next(d for group in devices['devices'].values() for d in group if 'iPhone' in d['name'] and d.get('isAvailable'))
    udid = phone['udid']
    boot(udid, phone['state'] == 'Booted')
    run('xcrun','simctl','install',udid,str(a.app.resolve()))
    command = [sys.executable,str(Path(__file__).with_name('split_cluster.py')),'simulator',
               '--worker-binary',str(a.bin_dir/'sc-rpc-worker'),'--probe-binary',str(a.bin_dir/'sc-split-probe'),
               '--model',str(a.model),'--out',str(a.out),'--join-timeout','420','--timeout','300']
    # The coordinator's output goes to a file, copied into the job log at the end: its last line says
    # which devices acknowledged saving the bundle of all logs. The file sits beside --out, because the
    # coordinator refuses an output folder that already exists.
    console_path = a.out.with_name(a.out.name + '-coordinator.log')
    console_path.parent.mkdir(parents=True, exist_ok=True)
    coordinator_log = console_path.open('wb')
    proc = subprocess.Popen(command, stdout=coordinator_log, stderr=subprocess.STDOUT)
    try:
        # 30 s was the worst case of the coordinator's own startup (two 10 s binary queries) with
        # no margin, and the run for 926e050 missed it on a runner whose `simctl install` alone
        # took about 90 s. Startup is only waiting on a file here, so a long deadline costs nothing.
        deadline = time.monotonic() + 120
        while not (a.out/'pairing-ready').exists():
            if proc.poll() is not None or time.monotonic() > deadline: raise RuntimeError('Coordinator did not start')
            time.sleep(.1)
        pair = (a.out/'pairing/iphone.json').read_bytes()
        # Exercise exactly the QR payload decoder used on physical phones.
        code = b'sc1.' + base64.urlsafe_b64encode(pair).rstrip(b'=')
        env = dict(os.environ, SIMCTL_CHILD_SC_PAIRING_B64=base64.b64encode(code).decode())
        with (a.out/'ios-app.log').open('wb') as log:
            app = subprocess.Popen(['xcrun','simctl','launch','--console','--terminate-running-process',udid,
                                    'com.sharecompute.compute-worker'], env=env, stdout=log, stderr=subprocess.STDOUT)
            try:
                if proc.wait(timeout=900) != 0: raise RuntimeError('Native iOS simulator split failed')
                report = json.loads((a.out/'report.json').read_text())
                assert report['status'] == 'PASS' and not report['physical_devices']
                assert report['workers']['iphone']['platform'] == 'ios' and report['workers']['iphone']['simulator']
                # The end-of-run log exchange, run by the real iOS app: it sent its log and kept the bundle of all.
                sent = report['device_logs']['iphone']
                assert sent['received'] and sent['bytes'] > 0 and (a.out / sent['file']).stat().st_size == sent['bytes'], sent
                # The iPhone acknowledges the bundle only after writing it to disk, and the coordinator
                # prints who acknowledged. The app's own "saved" console line is not a usable signal:
                # its stdout is a file here, so print() is block-buffered and may never be flushed.
                console = console_path.read_text(errors='replace')
                assert 'iphone saved it' in console, 'The iOS app did not acknowledge saving the log bundle'
            finally:
                if app.poll() is None: app.terminate(); app.wait(timeout=10)
    finally:
        if proc.poll() is None: proc.terminate(); proc.wait(timeout=10)
        coordinator_log.close()
        sys.stdout.write(console_path.read_text(errors='replace')); sys.stdout.flush()
        subprocess.run(['xcrun','simctl','terminate',udid,'com.sharecompute.compute-worker'], check=False)

if __name__ == '__main__': main()

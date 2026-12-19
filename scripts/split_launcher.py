#!/usr/bin/env python3
"""Self-contained ShareCompute test launcher. No user Python installation required."""
import argparse
import asyncio
import base64
import contextlib
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import ipaddress
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
import urllib.request
import webbrowser
import qrcode
import qrcode.image.svg
import build_stamp
import split_cluster as cluster
import download_split_model as model

BUNDLE = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parents[1]))

def default_devices():
    """Which layout this launcher hosts. It runs on the host: on Android (Termux) that is the two-phone
    layout, where this phone also computes; anywhere else it is the laptop of the three-device layout."""
    return 'two' if os.environ.get('ANDROID_ROOT') else 'three'

# What the operator calls the machine this launcher runs on, and which devices they pair by QR.
HOST_NAME = {'three': 'laptop', 'two': 'this phone'}
SCANNED = {'three': ('android', 'iphone'), 'two': ('iphone',)}

# How the model's layers are divided between the devices. 'budgets' is how every run before F60 was placed: each
# device's share of the layers is its memory budget, the layout's defaults. 'f60' is F60's re-plan for the 3B capacity
# model, made from the per-layer times the devices reported (docs/evidence/physical-f60-calibration/): the laptop,
# slowest per layer, keeps one layer and the iPhone, fastest, takes twenty plus the output layer. That needs about
# 1,928 MiB on the iPhone, so the plan raises its budget from 1,536 to 2,048 MiB. Its speed is predicted (about
# 2.1-2.5 tokens/s), not measured, and it exists for the three-device layout only.
PLACEMENTS = {
    'budgets': {'budgets': None, 'layers': None, 'profiles': None, 'devices': None},
    'f60': {'budgets': [768, 2048, 2048], 'layers': [1, 15, 20], 'profiles': ('capacity',), 'devices': ('three',)},
}
PHONE_NAMES = {'android': 'Android', 'iphone': 'iPhone'}

def budget_notice(changed, host_name='laptop'):
    """What the operator must do on each phone whose pairing budget just changed, or '' if none did."""
    if not changed: return ''
    parts = [f"The {PHONE_NAMES[n]} memory budget is now {new:,} MiB (it was {old:,} MiB). Close the {PHONE_NAMES[n]} "
             f"app completely, reopen it, then scan its new QR code: the app keeps its old budget until it restarts, "
             f"and the {host_name} refuses the old pairing." for n, old, new in changed]
    return ' '.join(parts)

def default_data_dir():
    base = Path(os.environ.get('LOCALAPPDATA', Path.home() / '.local/share'))
    return base / 'ShareCompute'

# The active route is normally the Wi-Fi the phones share. Among the rest, home Wi-Fi is usually
# 192.168/16, and 172.16/12 is where Hyper-V, WSL and Docker put adapters phones cannot reach.
# A subnet alone cannot identify a VPN, so a VPN holding a private route is not demoted; the
# alternatives are always shown instead.
LAN_RANGES = [ipaddress.ip_network(n) for n in ('192.168.0.0/16', '10.0.0.0/8', '172.16.0.0/12')]

def rank_addresses(route, candidates):
    """Private LAN IPv4 addresses, the likeliest Wi-Fi address first."""
    usable = []
    for text in [route, *candidates]:
        try: address = ipaddress.ip_address(text)
        except ValueError: continue
        if address.version == 4 and any(address in n for n in LAN_RANGES) and text not in usable: usable.append(text)
    return sorted(usable, key=lambda x: (x != route, next(i for i, n in enumerate(LAN_RANGES) if ipaddress.ip_address(x) in n)))

def lan_addresses():
    route = ''
    # UDP connect selects a route; it sends no packet to this address.
    with contextlib.suppress(OSError), socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect(('1.1.1.1', 80)); route = s.getsockname()[0]
    candidates = []
    with contextlib.suppress(OSError):
        candidates += [info[4][0] for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)]
    return rank_addresses(route, candidates)

def startup_banner(hosts, url, devices='three'):
    lines = ['ShareCompute is running. Keep this window open until the test finishes.', '',
             f'This kit was built from ShareCompute {build_stamp.describe(cluster.KIT_BUILD)}.'
             ' Quote that if you report a result.', '']
    two = devices == 'two'
    label = 'This phone\'s Wi-Fi address' if two else 'Laptop Wi-Fi address'
    if two: lines += ['Two-phone mode: this Android phone hosts and computes; the iPhone app is the other worker.',
                      'Open the dashboard below in this phone\'s browser.', '']
    if hosts:
        lines.append(f'{label}: {hosts[0]}')
        if len(hosts) > 1: lines.append(f'  Other addresses on this {"phone" if two else "laptop"}: {", ".join(hosts[1:])}')
        lines.append('  Use the address on the same Wi-Fi as the iPhone (not a VPN or virtual adapter).' if two else
                     '  Use the address on the same Wi-Fi as both phones (not a VPN or virtual adapter).')
    else:
        lines.append(f'{label}: not detected. Connect to Wi-Fi, then type its IPv4 address in the dashboard.')
    return '\n'.join(lines + ['', f'Dashboard: {url}'])

def pairing_code(pair):
    return 'sc1.' + base64.urlsafe_b64encode(json.dumps(pair, separators=(',', ':')).encode()).decode().rstrip('=')

@contextlib.contextmanager
def instance_lock(directory):
    directory.mkdir(parents=True, exist_ok=True)
    with (directory/'launcher.lock').open('a+b') as handle:
        handle.seek(0); handle.write(b'0'); handle.flush(); handle.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            raise RuntimeError('ShareCompute is already open. Use its browser tab or close the other launcher first.') from e
        try: yield
        finally:
            if os.name == 'nt':
                handle.seek(0); msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else: fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

class TestKit:
    def __init__(self, directory, binaries=None, devices=None):
        self.directory = directory.resolve(); self.directory.mkdir(parents=True, exist_ok=True)
        self.devices = devices or default_devices()
        if self.devices not in cluster.TOPOLOGIES: raise ValueError(f'Unknown device layout: {self.devices}')
        self.nodes = cluster.TOPOLOGIES[self.devices]; self.host_name = HOST_NAME[self.devices]
        # The packaged kit carries bin/. Run from a source checkout (as under Termux), use what
        # build_split_runtime.py built for this platform.
        if binaries is None and not (BUNDLE / 'bin').exists():
            binaries = BUNDLE / 'build' / ('android' if self.devices == 'two' else 'desktop') / 'bin'
        self.binaries = binaries or BUNDLE / 'bin'
        # One pairing folder per layout: a two-device pairing has no laptop, and the coordinator
        # refuses a config whose nodes do not match its layout.
        self.pair_dir = self.directory / ('pairing' if self.devices == 'three' else 'pairing-two'); self.profile = 'proof'; self.model_path = self.directory / model.PROFILES['proof']['file']
        self.placement = 'budgets'; self.changed = []  # phones whose budget this run's pairing changed
        self.lock = threading.RLock(); self.loop = None; self.task = None; self.thread = None
        self.current_out = None; self.preparing = False
        hosts = lan_addresses()
        self.state = {'phase': 'setup', 'message': f'Check {"this phone" if self.devices == "two" else "your laptop"}\'s Wi-Fi address, then press Start.',
                      'host': hosts[0] if hosts else '', 'hosts': hosts,
                      'devices': self.devices, 'nodes': list(self.nodes), 'phones': list(SCANNED[self.devices]),
                      'progress': 0, 'active': False, 'workers': [], 'report': None}
        if (self.pair_dir / 'cluster.json').exists():
            old = json.loads((self.pair_dir / 'cluster.json').read_text())
            # Prefer the current route over yesterday's DHCP address.
            self.state['host'] = self.state['host'] or old['host']

    def snapshot(self):
        with self.lock:
            state = dict(self.state)
            log_path = self.directory/'active.log' if state['active'] else (self.current_out/'coordinator.log' if self.current_out else None)
            if self.current_out and log_path and log_path.exists():
                log = log_path.read_text(encoding='utf-8', errors='replace')
                state['workers'] = [n for n in self.nodes if f'Joined {n}:' in log]
                if state['phase'] == 'running':
                    if len(state['workers']) == len(self.nodes):
                        state['message'] = 'Computing on both phones…' if self.devices == 'two' else 'Computing on all three devices…'
                    else:
                        state['message'] = ('Scan the QR code in the iPhone app. Keep it open, and keep this phone awake.' if self.devices == 'two'
                                            else 'Scan the QR codes in the phone apps. Keep both apps open.')
            # Only for a phone that has not joined since its budget changed: once it has, there is nothing left to do.
            state['notice'] = budget_notice([c for c in self.changed if c[0] not in state['workers']], self.host_name)
            return state

    def start(self, host, profile='proof', placement='budgets'):
        if profile not in model.PROFILES: raise ValueError('Unknown model choice.')
        if placement not in PLACEMENTS: raise ValueError('Unknown layer split.')
        chosen = PLACEMENTS[placement]
        if chosen['devices'] and self.devices not in chosen['devices']:
            raise ValueError('That layer split is planned for the laptop, Android and iPhone together only.')
        if chosen['profiles'] and profile not in chosen['profiles']:
            raise ValueError('That layer split is planned for the 3B capacity model only.')
        address = ipaddress.ip_address(host)
        if address.version != 4 or address.is_loopback or address.is_unspecified or address.is_multicast:
            raise ValueError(f'Choose the {self.host_name} IPv4 address used by your Wi-Fi network.')
        with self.lock:
            if self.state['active']: raise ValueError('A test is already active.')
            self.state.update(host=host, active=True, phase='preparing', message='Preparing model and pairing…', report=None, progress=0, workers=[])
            self.current_out = None; self.preparing = True
            self.profile = profile; self.model_path = self.directory / model.PROFILES[profile]['file']
            self.placement = placement; self.changed = []
            self.thread = threading.Thread(target=self.prepare_and_run, args=(host,), daemon=True); self.thread.start()

    def prepare_pairing(self, host, budgets):
        """Make or update the pairing for this run's address and budgets; remember which phones must scan again."""
        if not self.pair_dir.exists(): cluster.init_cluster(self.pair_dir, host, budgets=budgets, devices=self.devices)
        config = json.loads((self.pair_dir / 'cluster.json').read_text())
        if config['runtime'] != cluster.REV: raise RuntimeError('Pairing uses an older runtime. Remove the pairing folder and scan again.')
        if cluster.topology(config)[0] != self.devices: raise RuntimeError(f'The pairing folder {self.pair_dir} is not for this device layout. Remove it and scan again.')
        config['host'] = host
        # The budget belongs to the layer split, so a pairing made for the other split is brought into line here.
        # Keeping the token and pin means only a phone whose budget changed has to scan again.
        changed = []
        for node, budget in zip(self.nodes, budgets):
            pair = config['nodes'][node]
            if pair['budget_mib'] != budget:
                if node in SCANNED[self.devices]: changed.append((node, pair['budget_mib'], budget))
                pair['budget_mib'] = budget
        for node, pair in config['nodes'].items():
            pair['host'] = host
            (self.pair_dir / f'{node}.json').write_text(json.dumps(pair), encoding='utf-8')
        (self.pair_dir / 'cluster.json').write_text(json.dumps(config), encoding='utf-8')
        with self.lock: self.changed = changed
        return changed

    def prepare_and_run(self, host):
        try:
            suffix = '.exe' if os.name == 'nt' else ''
            for name in ('sc-rpc-worker', 'sc-split-probe'): cluster.check_binary(self.binaries / (name+suffix))
            chosen = model.PROFILES[self.profile]; total_mib = round(chosen['bytes'] / 1048576)
            if not self.model_path.exists() or model.digest(self.model_path) != chosen['sha256']:
                partial = self.directory / 'model.partial'; partial.unlink(missing_ok=True)
                free = shutil.disk_usage(self.directory).free
                if free < chosen['bytes'] + (256 << 20):
                    raise RuntimeError(f"The {chosen['label']} needs {total_mib + 256} MiB of free disk space; this drive has {free >> 20} MiB.")
                digest = hashlib.sha256(); received = 0
                with urllib.request.urlopen(chosen['url'], timeout=60) as response, partial.open('xb') as f:
                    while chunk := response.read(1024*1024):
                        if not self.preparing: raise InterruptedError('Stopped')
                        f.write(chunk); digest.update(chunk); received += len(chunk)
                        with self.lock:
                            self.state.update(progress=min(100, int(received * 100 / chosen['bytes'])),
                                              message=f"Downloading the {chosen['label']} once: {received//1048576} / {total_mib} MiB")
                if digest.hexdigest() != chosen['sha256']: raise RuntimeError('Model checksum mismatch; start again to retry.')
                partial.replace(self.model_path)
            if not self.preparing: raise InterruptedError('Stopped')
            placement = PLACEMENTS[self.placement]
            budgets = list(placement['budgets'] or cluster.DEFAULT_BUDGETS[self.devices])
            self.prepare_pairing(host, budgets)
            self.current_out = self.directory / 'runs' / (time.strftime('%Y%m%d-%H%M%S') + '-' + secrets.token_hex(2))
            args = SimpleNamespace(mode='coordinator', config=self.pair_dir/'cluster.json', model=self.model_path,
                worker_binary=self.binaries/('sc-rpc-worker'+suffix), probe_binary=self.binaries/('sc-split-probe'+suffix),
                out=self.current_out, tokens=16, prompt=cluster.PROMPT, budgets=budgets, layers=placement['layers'],
                join_timeout=900, timeout=chosen['probe_timeout'], kill_worker=None,
                # The live terminal log, so the bundle sent to the phones carries it as coordinator.log.
                console_log=self.directory / 'active.log',
                # A model too big for the laptop alone is compared with tokens pinned from a larger machine.
                reference=BUNDLE/'native/split'/chosen['reference'] if chosen['reference'] else None)
            async def run():
                self.loop = asyncio.get_running_loop(); self.task = asyncio.current_task()
                if not self.preparing: raise asyncio.CancelledError()
                with self.lock: self.state.update(phase='running', progress=100)
                return await cluster.run_coordinator(args)
            self.current_out.parent.mkdir(parents=True, exist_ok=True)
            # Keep the coordinator's terminal output private; expose only a short status.
            log_path = self.directory / 'active.log'
            with log_path.open('w', encoding='utf-8', buffering=1) as log, contextlib.redirect_stdout(log): asyncio.run(run())
            report = json.loads((self.current_out/'report.json').read_text())
            with self.lock:
                self.state.update(phase='done', report=report, message=('PASS — both phones computed their assigned layers.' if self.devices == 'two' else 'PASS — all three devices computed their assigned layers.') if report['status']=='PASS' else 'Test failed: '+report.get('error','See report.'))
        except (asyncio.CancelledError, InterruptedError):
            with self.lock: self.state.update(phase='stopped', message='Stopped. Press Start when you are ready.')
        except Exception as e:
            with self.lock: self.state.update(phase='error', message=str(e))
        finally:
            with self.lock:
                if self.current_out and self.current_out.exists() and (self.directory/'active.log').exists():
                    (self.current_out/'coordinator.log').write_bytes((self.directory/'active.log').read_bytes())
                self.state['active'] = False; self.loop = None; self.task = None; self.preparing = False

    def stop(self):
        self.preparing = False
        with self.lock:
            if self.loop and self.task:
                with contextlib.suppress(RuntimeError): self.loop.call_soon_threadsafe(self.task.cancel)

    def pair(self, node):
        if node not in SCANNED[self.devices]: raise ValueError('Unknown phone')
        with self.lock:
            if self.state['phase'] != 'running': raise ValueError('Start the test before scanning.')
            return json.loads((self.pair_dir/f'{node}.json').read_text())

    def report_zip(self):
        with self.lock:
            if self.state['active'] or not self.current_out or not self.current_out.exists(): raise ValueError('Finish or stop the test first.')
            # The same bundle each phone received: the laptop's logs plus every device's own (split_cluster.bundle_logs).
            # events.jsonl is in it too; without it a failure is unexplainable (F44).
            report = self.state.get('report') or {}
            return cluster.bundle_logs(self.current_out, device_logs=report.get('device_logs'))

PAGE = '''<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>ShareCompute</title><style>body{font:17px system-ui;background:#f2f5fa;color:#182635;max-width:900px;margin:40px auto;padding:20px}h1{font-size:36px}section{background:white;border-radius:16px;padding:24px;margin:20px 0;box-shadow:0 4px 20px #1231}button,a.action{font:inherit;padding:12px 22px;background:#175ddc;color:white;border:0;border-radius:8px;cursor:pointer;text-decoration:none;display:inline-block;margin:6px}input{font:inherit;padding:10px;max-width:220px}small{display:block;color:#536578;margin:12px 0}.phones{display:flex;gap:24px;flex-wrap:wrap}.phone{flex:1;min-width:240px}img{width:100%;max-width:320px}#message{font-weight:600}#notice{font-weight:600;color:#8a4b00}#notice:empty{display:none}progress{width:100%}button:disabled{opacity:.4}summary{cursor:pointer}textarea{width:95%;height:80px}</style>
<h1>ShareCompute</h1><p id="tagline">One model. Your laptop and both phones.</p>
<section><h2 id="step1">1. Start on this laptop</h2><p id="same-wifi">Keep all three devices on the same Wi-Fi.</p><label><span id="host-label">Laptop Wi-Fi address</span> <input id="host" aria-label="Laptop Wi-Fi address" list="hosts" placeholder="e.g. 192.168.1.20" autocomplete="off"></label><datalist id="hosts"></datalist><small id="host-help"></small>
<p><label>Model <select id="profile" aria-label="Model" onchange="document.getElementById('profile-help').textContent=this.selectedOptions[0].dataset.help;placementHelp()"><option value="proof" data-help="469 MiB download. Quick check that every device computes.">Quick test (469 MiB)</option><option value="capacity" data-help="3.4 GB download. The first run sends about 2,580 MiB to the phones over Wi-Fi and can take 10 minutes or more; later runs reuse what the phones kept. No single device here can hold this model.">3B capacity test (3.4 GB)</option><option value="coder" data-help="1.9 GB download. Speed and tokens for Qwen2.5-Coder 1.5B Instruct at Q8_0. One phone could hold it alone, so this is not a capacity test. The first run sends about 1.8 GB to the phones.">Coder 1.5B Q8_0 (1.9 GB)</option><option value="qwen3b-q4" data-help="2.1 GB download. Speed and tokens for Qwen2.5-3B Instruct at Q4_K_M. One phone could hold it alone, so this is not a capacity test. The first run sends about 2 GB to the phones.">3B Q4_K_M (2.1 GB)</option></select></label> <small id="profile-help">469 MiB download. Quick check that every device computes.</small></p>
<p id="placement-row"><label>Layer split <select id="placement" aria-label="Layer split" onchange="placementHelp()"><option value="budgets" data-help="Each device gets a share of the layers in proportion to its memory budget, as in every earlier run.">By memory budget</option><option value="f60" data-help="3B capacity model only. Laptop 1 layer, Android 15, iPhone 20 plus the output layer, planned from the speeds the devices measured (F60). Predicted about 2.1-2.5 tokens/s, not yet measured. Raises the iPhone's memory budget to 2,048 MiB, so the iPhone app must be restarted and its QR code scanned again." disabled>Speed plan: laptop 1 / Android 15 / iPhone 20</option></select></label> <small id="placement-help">Each device gets a share of the layers in proportion to its memory budget, as in every earlier run.</small></p>
<button id="start" onclick="action('start',{host:document.getElementById('host').value,profile:document.getElementById('profile').value,placement:document.getElementById('placement').value})">Start test</button><button id="stop" onclick="action('stop',{})">Stop</button>
<p id="message"></p><p id="notice" role="alert"></p><progress id="progress" max="100" value="0"></progress><small>The chosen model downloads once. If Windows asks, allow ShareCompute on your private network.</small></section>
<section><h2>2. Connect the phone apps</h2><p id="connect-help">Install the matching apps from the <a href="phones">phone downloads</a>. On each phone tap <b>Scan laptop QR</b>. Keep the apps open until the test ends.</p>
<div class="phones"><div class="phone" id="android-card"><h3>Android</h3><p id="android-state">Waiting</p><img id="android-qr" alt="Android pairing QR"><details><summary>Copy pairing code instead</summary><textarea id="android-code" readonly></textarea></details></div>
<div class="phone" id="iphone-card"><h3>iPhone</h3><p id="iphone-state">Waiting</p><img id="iphone-qr" alt="iPhone pairing QR"><details><summary>Copy pairing code instead</summary><textarea id="iphone-code" readonly></textarea></details></div></div>
<small>The iPhone IPA needs signing and Developer Mode before first use. The <a href="https://docs.sidestore.io/docs/installation/prerequisites" target="_blank" rel="noopener">SideStore setup</a> works from Windows or Linux; no owned Mac is required.</small></section>
<section><h2>3. Save the result</h2><p id="pass-help">A PASS requires native computation on all three physical devices and matching output for this 16-token test.</p><a class="action" href="report.zip">Download all logs</a><small id="logs-help">One ZIP with the report, this laptop's logs and both phones' logs. Each phone app also receives the same ZIP at the end of the test, so you can save it from whichever device is nearest: <b>Share all devices' logs</b> on Android, <b>Share logs from all devices</b> on iPhone.</small><button onclick="action('quit',{})">Close launcher</button><small>All project data stays in <span id="data"></span>. No global Python packages or compiler setup.</small></section>
<script>let shown=false;
const TWO={'tagline':'One model. This Android phone and your iPhone.','step1':'1. Start on this phone','same-wifi':'Keep both phones on the same Wi-Fi. This phone hosts the test and computes too.','host-label':'This phone\\'s Wi-Fi address','pass-help':'A PASS requires native computation on both physical phones and matching output for this 16-token test.','logs-help':'One ZIP with the report, this phone\\'s logs and the iPhone\\'s log. The iPhone app also receives the same ZIP at the end of the test: Share logs from all devices.'};
function layout(s){if(s.devices!=='two')return;for(let id in TWO)document.getElementById(id).textContent=TWO[id];document.getElementById('connect-help').innerHTML='Install the iPhone app from the <a href="phones">phone downloads</a>. On the iPhone tap <b>Scan laptop QR</b> and scan the code below: in this mode it pairs with this phone. Keep the iPhone app open until the test ends. The ShareCompute Android app is not used; close it so this phone has the memory.';document.getElementById('android-card').hidden=true;document.getElementById('placement-row').hidden=true}
function placementHelp(){let p=document.getElementById('placement'),plan=p.querySelector('[value=f60]');plan.disabled=document.getElementById('profile').value!=='capacity';if(plan.disabled&&p.value==='f60')p.value='budgets';document.getElementById('placement-help').textContent=p.selectedOptions[0].dataset.help}
async function action(name,data){try{let r=await fetch(name,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});let j=await r.json();if(!r.ok)alert(j.error);if(name==='quit')document.body.innerHTML='<h1>ShareCompute closed</h1><p>You can close this tab.</p>';}catch(e){alert(e.message)}}
async function poll(){try{let r=await fetch('status');let s=await r.json();if(!shown){layout(s);document.getElementById('host').value=s.host;let list=document.getElementById('hosts');for(let h of s.hosts){let o=document.createElement('option');o.value=h;list.appendChild(o)}document.getElementById('host-help').textContent=s.hosts.length>1?'Detected automatically. If a phone cannot connect, clear the box to pick another: '+s.hosts.slice(1).join(', '):s.hosts.length?'Detected automatically.':'Not detected. Type the IPv4 address of this '+(s.devices==='two'?'phone':'laptop')+' on your Wi-Fi.';shown=true}document.getElementById('message').textContent=s.message;document.getElementById('data').textContent=s.data;document.getElementById('progress').value=s.progress;document.getElementById('start').disabled=s.active;document.getElementById('host').disabled=s.active;document.getElementById('profile').disabled=s.active;document.getElementById('placement').disabled=s.active;document.getElementById('notice').textContent=s.notice||'';document.getElementById('stop').disabled=!s.active;
for(let n of s.phones){document.getElementById(n+'-state').textContent=s.workers.includes(n)?'Connected':'Waiting';let img=document.getElementById(n+'-qr');if(s.phase==='running'&&!img.getAttribute('src')){img.src='qr/'+n;let p=await fetch('pair/'+n);if(p.ok)document.getElementById(n+'-code').value=(await p.json()).code;}if(s.phase!=='running'){img.removeAttribute('src');document.getElementById(n+'-code').value=''}}}catch(e){}setTimeout(poll,1000)}poll();</script>'''

def make_handler(kit, secret):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_): pass
        def route(self):
            expected=f'127.0.0.1:{self.server.server_port}'
            if self.headers.get('Host') != expected or not self.path.startswith('/'+secret+'/'): raise ValueError('Invalid launcher session')
            return self.path[len(secret)+2:]
        def reply(self, data, mime='application/json', status=200):
            if not isinstance(data, bytes): data=json.dumps(data).encode()
            self.send_response(status); self.send_header('Content-Type',mime); self.send_header('Content-Length',str(len(data)))
            self.send_header('Cache-Control','no-store'); self.send_header('X-Content-Type-Options','nosniff'); self.send_header('Referrer-Policy','no-referrer'); self.end_headers(); self.wfile.write(data)
        def do_GET(self):
            try:
                route=self.route()
                if route=='': return self.reply(PAGE.encode(),'text/html; charset=utf-8')
                if route=='status': return self.reply(dict(kit.snapshot(),data=str(kit.directory)))
                if route.startswith('pair/'): return self.reply({'code':pairing_code(kit.pair(route[5:]))})
                if route.startswith('qr/'):
                    code=pairing_code(kit.pair(route[3:])); out=io.BytesIO()
                    qrcode.make(code,image_factory=qrcode.image.svg.SvgPathImage,box_size=6,border=4).save(out)
                    return self.reply(out.getvalue(),'image/svg+xml')
                if route=='report.zip': return self.reply(kit.report_zip(),'application/zip')
                if route=='phones':
                    links=json.loads((BUNDLE/'phone-downloads.json').read_text())
                    import html
                    body='<h1>Install the phone apps once</h1><p>Open these matching GitHub downloads on each phone. Sign in to GitHub if asked.</p>'
                    for n,u in links.items(): body+=f'<p><a href="{html.escape(u,quote=True)}">{html.escape(n)}</a></p>'
                    body+='<p>Android: extract the ZIP and install the APK. iPhone: extract the IPA, then sign and install it with SideStore.</p><p><a href="./">Back to test</a></p>'
                    return self.reply(body.encode(),'text/html; charset=utf-8')
                raise ValueError('Unknown page')
            except Exception as e: self.reply({'error':str(e)},status=400)
        def do_POST(self):
            try:
                route=self.route(); origin=self.headers.get('Origin')
                if origin != f'http://127.0.0.1:{self.server.server_port}': raise ValueError('Invalid request origin')
                length=int(self.headers.get('Content-Length','0'))
                if not 0 < length <= 4096: raise ValueError('Invalid request size')
                data=json.loads(self.rfile.read(length))
                if route=='start': kit.start(data['host'], data.get('profile', 'proof'), data.get('placement', 'budgets'))
                elif route in ('stop','quit'):
                    kit.stop()
                    if route=='quit': threading.Thread(target=self.server.shutdown,daemon=True).start()
                else: raise ValueError('Unknown action')
                self.reply({'ok':True})
            except Exception as e: self.reply({'error':str(e)},status=400)
    return Handler

def main():
    p=argparse.ArgumentParser(); p.add_argument('--data-dir',type=Path,default=default_data_dir())
    p.add_argument('--bin-dir',type=Path); p.add_argument('--self-test-model',type=Path); p.add_argument('--no-browser',action='store_true')
    p.add_argument('--devices',choices=sorted(cluster.TOPOLOGIES),default=None,
                   help='three: this machine is the laptop. two: this Android phone hosts and the iPhone computes. Default: two under Android, otherwise three.')
    a=p.parse_args(); devices=a.devices or default_devices()
    if a.self_test_model:
        suffix='.exe' if os.name=='nt' else ''; bins=a.bin_dir or TestKit(a.data_dir,None,devices).binaries
        args=SimpleNamespace(mode='loopback',out=a.data_dir/'self-test',model=a.self_test_model,
             worker_binary=bins/('sc-rpc-worker'+suffix),probe_binary=bins/('sc-split-probe'+suffix),
             tokens=16,prompt=cluster.PROMPT,budgets=list(cluster.DEFAULT_BUDGETS[devices]),devices=devices,join_timeout=60,timeout=300,kill_worker=None)
        raise SystemExit(asyncio.run(cluster.run_coordinator(args)))
    with instance_lock(a.data_dir):
        kit=TestKit(a.data_dir,a.bin_dir,devices); secret=secrets.token_urlsafe(24)
        server=ThreadingHTTPServer(('127.0.0.1',0),make_handler(kit,secret))
        url=f'http://127.0.0.1:{server.server_port}/{secret}/'
        print(startup_banner(kit.state['hosts'],url,devices),flush=True)
        if not a.no_browser:
            # Termux has no browser for the webbrowser module to find; its own opener hands the URL to Android.
            if shutil.which('termux-open-url'): subprocess.run(['termux-open-url',url],check=False)
            else: webbrowser.open(url)
        try: server.serve_forever()
        except KeyboardInterrupt: pass
        finally:
            kit.stop(); server.server_close()
            if kit.thread: kit.thread.join(timeout=15)

if __name__=='__main__': main()

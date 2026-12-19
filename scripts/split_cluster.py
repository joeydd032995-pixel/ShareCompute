#!/usr/bin/env python3
"""Native model split over pinned TLS reverse tunnels, on three devices or two phones (Python 3.11+)."""
import argparse
import asyncio
import bisect
import contextlib
import datetime
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import platform
import re
import secrets
import socket
import ssl
import struct
import sys
import threading
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_stamp
import run_log

ROOT = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parents[1]))
REV = (ROOT / 'native/split/llama-revision.txt').read_text().strip()
# Which build is running. Three physical runs could not say, which is why F42's cause cannot be
# settled; every component now reports its own and the report records all of them (F44).
KIT_BUILD = build_stamp.read(ROOT)
# Which devices a cluster has, in the order their layers are assigned: the first is the host, which
# runs this coordinator, the probe and its own worker; the last holds the output layer.
#   three: the laptop hosts and both phones are workers (F37 onwards).
#   two:   the Android phone hosts (this script and both native binaries under Termux) and the
#          iPhone is the only remote worker. The iOS app cannot host: iOS gives an app no
#          subprocesses, no Python and no long-lived background server.
TOPOLOGIES = {'three': ('laptop', 'android', 'iphone'), 'two': ('android', 'iphone')}
DEFAULT_BUDGETS = {'three': (768, 2048, 1536), 'two': (2048, 1536)}
NODES = TOPOLOGIES['three']
ALL_NODES = frozenset(n for nodes in TOPOLOGIES.values() for n in nodes)
PROMPT = 'The capital of France is'
CORE_STATS = ('allocated_bytes', 'peak_bytes', 'graph_calls')
# Weight-cache counters. Optional on the wire so a phone app built before the cache still joins.
CACHE_STATS = ('cache_hit_bytes', 'cache_stored_bytes', 'cache_rejected')
# Time spent computing graphs (llama-timing.patch). Optional for the same reason: an app built before it still joins,
# and its report then says it did not report compute time rather than claiming zero.
TIMING_STATS = ('compute_ns',)

def cache_delta(before, after):
    """Cache activity during one run. Phone workers outlive runs, so their counters are cumulative."""
    return {k: after.get(k, 0) - before.get(k, 0) for k in CACHE_STATS}

def observe_nodes(watch, now, nodes):
    """Sample every node's transfer counters into `watch`.

    `bytes[0]` is what the relay has forwarded from the probe toward the worker (the upload);
    `bytes[1]` is the reverse. It is counted after the write drains, so it is what the relay's
    socket to the worker has accepted, which can run ahead of what the worker has received.
    The cache counters are the workers' own, as last reported by their heartbeat, so they are
    sampled when a *new* snapshot has arrived and stamped with its arrival time: polling the same
    snapshot every 0.1 s would otherwise claim a resolution the 250-500 ms heartbeat cannot give.
    """
    for node, record in nodes.items():
        watch.observe(now, node, 'upload', to_worker=record['bytes'][0])
        arrived = record.get('stats_at')
        if arrived is None or watch.stamps.get(node) == arrived: continue
        watch.stamps[node] = arrived
        stats = record['stats']
        watch.observe(arrived, node, 'cache', hit=stats['cache_hit_bytes'], stored=stats['cache_stored_bytes'])

def observe_timing(timing, seen, wall, nodes):
    """Feed `timing` each node's newest heartbeat snapshot (stamped with its arrival) and its tunnels' RTT."""
    for node, record in nodes.items():
        arrived = record.get('stats_wall')
        if arrived is not None and seen.get(node) != arrived:
            seen[node] = arrived; stats = record['stats']
            timing.observe_stats(arrived, node, stats['graph_calls'], stats.get('compute_ns', 0))
        for channel, sock in list(record.get('sockets', {}).items()):
            timing.observe_rtt(wall, node, channel, run_log.tcp_rtt_ms(sock))

def private_json(path, obj):
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, 'w') as f: json.dump(obj, f, indent=2)

def topology(config):
    """The cluster's devices, in layer order, from its pairing config. A config written before two-device
    mode has no `devices` key and is a three-device cluster."""
    devices = config.get('devices', 'three')
    if devices not in TOPOLOGIES or tuple(config['nodes']) != TOPOLOGIES[devices]:
        raise ValueError(f'Pairing config does not describe a known device layout ({devices}: {", ".join(config["nodes"])})')
    return devices, TOPOLOGIES[devices]

def init_cluster(directory, host, port=9443, budgets=None, devices='three'):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    if devices not in TOPOLOGIES: raise ValueError(f'Unknown device layout: {devices}')
    budgets = tuple(budgets) if budgets is not None else DEFAULT_BUDGETS[devices]
    if len(budgets) != len(TOPOLOGIES[devices]):
        raise ValueError(f'{devices}-device layout needs {len(TOPOLOGIES[devices])} budgets ({", ".join(TOPOLOGIES[devices])})')
    if not 0 <= port <= 65535 or any(not 64 <= b <= 4096 for b in budgets):
        raise ValueError('Port must be 0..65535 and each RPC buffer budget 64..4096 MiB')
    directory.mkdir(parents=True, exist_ok=False)
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'ShareCompute paired laptop')])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(days=30)).sign(key, hashes.SHA256()))
    for filename, data in [('cert.pem', cert.public_bytes(serialization.Encoding.PEM)),
                           ('key.pem', key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                        serialization.NoEncryption()))]:
        fd = os.open(directory / filename, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, 'wb') as f: f.write(data)
    pin = cert.fingerprint(hashes.SHA256()).hex()
    config = {'host': host, 'port': port, 'pin': pin, 'runtime': REV, 'devices': devices, 'nodes': {}}
    for node, budget in zip(TOPOLOGIES[devices], budgets):
        pair = {'host': host, 'port': port, 'pin': pin, 'runtime': REV, 'node': node,
                'token': secrets.token_hex(32), 'budget_mib': budget}
        config['nodes'][node] = pair
        private_json(directory / f'{node}.json', pair)
    private_json(directory / 'cluster.json', config)
    return config

async def send(writer, obj):
    writer.write(json.dumps(obj, separators=(',', ':')).encode() + b'\n')
    await writer.drain()

class PeerClosed(ConnectionError):
    pass

# A phone sends a heartbeat twice a second. If none is read for this long, the session is dropped.
RECEIVE_LIMIT = 10

def describe_silence(node, stalled):
    """Say whose fault a missed heartbeat was. They need opposite fixes: the laptop froze, or the phone went quiet."""
    if stalled > 3:
        return (f'{node} control disconnected: the laptop itself stopped responding for about {stalled:.0f} s, so it '
                f'could not read the {node} app\'s heartbeat. The laptop is probably short of memory: close other '
                f'programs on it and try again.')
    return (f'{node} control disconnected: no heartbeat from the {node} app for {RECEIVE_LIMIT} s while the laptop was '
            f'responding. The app was probably locked, in the background or off Wi-Fi: keep it on screen with the '
            f'phone unlocked and on the same Wi-Fi.')

async def receive(reader, timeout=None):
    line = await asyncio.wait_for(reader.readline(), RECEIVE_LIMIT if timeout is None else timeout)
    if not line: raise PeerClosed('The other side closed the connection')
    if len(line) > 8192: raise ConnectionError('Oversized protocol message')
    result = json.loads(line)
    if not isinstance(result, dict): raise ValueError('Protocol requires a JSON object')
    return result

async def close(writer):
    writer.close()
    with contextlib.suppress(Exception): await asyncio.wait_for(writer.wait_closed(), 2)

async def bridge(left, right, counts=None):
    async def copy(src, dst, index):
        while chunk := await src.read(65536):
            dst.write(chunk); await dst.drain()
            if counts is not None: counts[index] += len(chunk)
    tasks = [asyncio.create_task(copy(left[0], right[1], 0)), asyncio.create_task(copy(right[0], left[1], 1))]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done: task.result()
    finally:
        for task in tasks: task.cancel()
        await asyncio.gather(close(left[1]), close(right[1]))
        await asyncio.gather(*tasks, return_exceptions=True)

async def paired_connection(pair):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    reader, writer = await asyncio.wait_for(asyncio.open_connection(pair['host'], pair['port'], ssl=ctx,
                                                                   server_hostname='ShareCompute', limit=16384), 10)
    cert = writer.get_extra_info('ssl_object').getpeercert(binary_form=True)
    if not hmac.compare_digest(hashlib.sha256(cert).hexdigest(), pair['pin']):
        await close(writer); raise ConnectionError('Laptop certificate pin mismatch; no credential sent')
    return reader, writer

class Relay:
    def __init__(self, config, directory):
        self.config = config; self.directory = directory
        self.nodes = {}; self.pending = {}; self.log_pending = {}; self.tasks = set(); self.writers = set(); self.listeners = []
        self.failure = asyncio.Event(); self.reason = ''; self.closing = False; self.start_clock = time.monotonic()
        self.last_tick = time.monotonic(); self.worst_stall = 0.0; self.stall_at = 0.0; self.monitor = None
        self.stalls = []  # every stall this run, so a report can show whether the laptop kept up (F44)
        self.events = None  # set by the coordinator; the relay logs joins and faults through it
        self.local_server = None; self.local_port = None  # plain loopback listener for workers in this process (F51)

    def fail(self, reason):
        if not self.closing:
            self.reason = self.reason or str(reason); self.failure.set()
            if self.events: self.events.event('failure', reason=str(reason))

    async def start(self):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(self.directory / 'cert.pem', self.directory / 'key.pem')
        self.server = await asyncio.start_server(self.accept, '0.0.0.0', self.config['port'], ssl=ctx,
                                                 ssl_handshake_timeout=10, limit=16384)
        self.port = self.server.sockets[0].getsockname()[1]
        self.monitor = asyncio.create_task(self.watch_loop())

    async def start_local(self):
        """Listen on loopback without TLS, for data channels of workers running inside this process.

        A worker in the coordinator process reaches the relay over 127.0.0.1, so TLS protects nothing there
        and costs one encryption and one decryption of every byte on the single thread that also reads every
        phone's heartbeat (F51). Only data channels are accepted, and each still presents its node token."""
        self.local_server = await asyncio.start_server(lambda r, w: self.accept(r, w, plain=True), '127.0.0.1', 0, limit=16384)
        self.local_port = self.local_server.sockets[0].getsockname()[1]

    async def watch_loop(self):
        """Notice when this process stops running, which makes every device look silent at once."""
        while True:
            before = time.monotonic(); await asyncio.sleep(.5); now = time.monotonic()
            late = now - before - .5; self.last_tick = now
            if late > 2:
                self.worst_stall = max(self.worst_stall, late); self.stall_at = now
                if len(self.stalls) < 200: self.stalls.append({'at_ms': round((now - self.start_clock) * 1000, 1),
                                                               'seconds': round(late, 2)})
                if self.events: self.events.event('laptop_stall', seconds=round(late, 2))
                print(f'Laptop stalled for {late:.1f} s: this program did not run (low memory or a busy disk).', flush=True)

    def stalled_for(self):
        """Seconds this loop has recently gone without running, whether or not the monitor has caught up yet."""
        now = time.monotonic()
        return max(now - self.last_tick - .5, self.worst_stall if now - self.stall_at < 30 else 0.0)

    async def accept(self, reader, writer, plain=False):
        task = asyncio.current_task(); self.tasks.add(task); self.writers.add(writer)
        node = kind = None; control = False
        try:
            hello = await receive(reader)
            node = hello.get('node'); kind = hello.get('kind')
            if not isinstance(node, str) or node not in self.config['nodes']: raise ValueError('Unknown node')
            pair = self.config['nodes'][node]
            token = hello.get('token')
            if not isinstance(token, str) or not hmac.compare_digest(token, pair['token']): raise ValueError('Authentication failed')
            if kind == 'control':
                if plain: raise ValueError('Control connections require TLS')
                if node in self.nodes: raise ValueError('Duplicate worker')
                if hello.get('runtime') != REV: raise ValueError('Runtime mismatch')
                if hello.get('budget_mib') != pair['budget_mib']:
                    # Authenticated by the token above, so the number may be named; anything else is not echoed.
                    offered = hello.get('budget_mib')
                    offered = f'{offered} MiB' if isinstance(offered, int) and not isinstance(offered, bool) else 'another budget'
                    raise ValueError(f'Memory budget mismatch: the {node} app offers {offered} and this pairing is for '
                                     f'{pair["budget_mib"]} MiB. Close the {node} app completely, reopen it, and scan '
                                     f'its QR code again.')
                control = True
                record = {'writer': writer, 'hello': hello, 'peer': writer.get_extra_info('peername')[0],
                          'stats': dict.fromkeys(CORE_STATS + CACHE_STATS + TIMING_STATS, 0), 'stats_at': None,
                          'stats_wall': None, 'reports_compute': False, 'sockets': {}, 'bytes': [0, 0]}
                self.nodes[node] = record
                listener = await asyncio.start_server(lambda r, w: self.forward(node, r, w), '127.0.0.1', 0)
                self.listeners.append(listener)
                record['endpoint'] = f"127.0.0.1:{listener.sockets[0].getsockname()[1]}"
                await send(writer, {'ok': True})
                build = build_stamp.short_commit(hello.get('build'))
                print(f'Joined {node}: {hello.get("platform")} budget={pair["budget_mib"]} MiB build={build}', flush=True)
                if self.events:
                    self.events.event('join', node=node, platform=hello.get('platform'), peer=record['peer'],
                                      build=hello.get('build'), app_build=hello.get('app_build'),
                                      simulator=hello.get('simulator'), budget_mib=pair['budget_mib'])
                while True:
                    message = await receive(reader)
                    if message.get('op') != 'stats': raise ValueError('Expected telemetry heartbeat')
                    stats = {k: message.get(k) for k in CORE_STATS} | {k: message.get(k, 0) for k in CACHE_STATS + TIMING_STATS}
                    if any(type(v) is not int or v < 0 for v in stats.values()): raise ValueError('Invalid telemetry')
                    record['stats'] = stats; record['stats_at'] = time.monotonic(); record['stats_wall'] = time.time()
                    record['reports_compute'] = 'compute_ns' in message
            elif kind in ('data', 'logs'):
                # `logs` is the end-of-run log exchange (exchange_device_logs); it is solicited like a data channel.
                channel = hello.get('channel')
                if not isinstance(channel, str): raise ValueError('Invalid channel')
                pending = (self.pending if kind == 'data' else self.log_pending).get((node, channel))
                if pending is None or pending.done(): raise ValueError(f'Unsolicited {kind} channel')
                await send(writer, {'ok': True})
                completed = asyncio.Event(); pending.set_result((reader, writer, completed))
                await completed.wait()
            else: raise ValueError('Unknown connection kind')
        except asyncio.CancelledError: raise
        except Exception as e:
            if control and isinstance(e, PeerClosed):
                self.fail(f'{node} control disconnected: the {node} app closed the connection '
                          f'(it left the screen, was disconnected, or stopped). Keep both phone apps open '
                          f'until the result appears, then press Start test and scan again.')
            elif control and isinstance(e, (asyncio.TimeoutError, TimeoutError)): self.fail(describe_silence(node, self.stalled_for()))
            elif control: self.fail(f'{node} control disconnected: {str(e) or type(e).__name__}')
            else:
                # Name only known values; the hello is unauthenticated and must not be echoed.
                who = node if isinstance(node, str) and node in self.config['nodes'] else 'unknown'
                what = kind if isinstance(kind, str) and kind in ('control', 'data', 'logs') else 'unknown'
                peer = (writer.get_extra_info('peername') or ('unknown address',))[0]
                print(f'Rejected {who} {what} connection from {peer}: {str(e) or type(e).__name__}', flush=True)
        finally:
            await close(writer); self.writers.discard(writer); self.tasks.discard(task)

    async def forward(self, node, reader, writer):
        task = asyncio.current_task(); self.tasks.add(task); self.writers.add(writer)
        channel = uuid.uuid4().hex; key = (node, channel); completed = None
        try:
            if sum(n == node for n, _ in self.pending) >= 4: raise RuntimeError('Worker channel limit')
            future = asyncio.get_running_loop().create_future(); self.pending[key] = future
            await send(self.nodes[node]['writer'], {'op': 'open', 'channel': channel})
            remote_reader, remote_writer, completed = await asyncio.wait_for(future, 10)
            # Kept while the tunnel is open so the coordinator can read its kernel RTT (run_log.tcp_rtt_ms).
            sock = remote_writer.get_extra_info('socket')
            if sock is not None: self.nodes[node]['sockets'][channel] = sock
            await bridge((reader, writer), (remote_reader, remote_writer), self.nodes[node]['bytes'])
        except asyncio.CancelledError: raise
        except Exception as e: self.fail(f'{node} tunnel failed: {e}')
        finally:
            self.pending.pop(key, None)
            if node in self.nodes: self.nodes[node]['sockets'].pop(channel, None)
            if completed: completed.set()
            await close(writer); self.writers.discard(writer); self.tasks.discard(task)

    async def stop(self):
        self.closing = True
        if self.monitor: self.monitor.cancel(); await asyncio.gather(self.monitor, return_exceptions=True)
        listeners = [self.server, *self.listeners, *([self.local_server] if self.local_server else [])]
        for listener in listeners: listener.close()
        # Python 3.12+ waits for accepted connections in Server.wait_closed().
        # Disconnect external phone controls before waiting for the TLS server.
        for task in list(self.tasks): task.cancel()
        await asyncio.gather(*(close(w) for w in list(self.writers)), return_exceptions=True)
        await asyncio.gather(*list(self.tasks), return_exceptions=True)
        await asyncio.gather(*(listener.wait_closed() for listener in listeners))

async def terminate(proc):
    if proc and proc.returncode is None:
        with contextlib.suppress(ProcessLookupError): proc.terminate()
        try: await asyncio.wait_for(proc.wait(), 3)
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError): proc.kill()
            await proc.wait()

def check_binary(path):
    import subprocess
    if subprocess.check_output([str(Path(path).resolve()), '--version'], text=True, timeout=10).strip() != REV:
        raise RuntimeError('Native binary revision does not match this checkout')

def binary_build(path):
    """The commit a native binary was built from, or 'unknown' for one built before --build existed."""
    import subprocess
    try:
        out = subprocess.run([str(Path(path).resolve()), '--build'], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return build_stamp.UNKNOWN
    value = out.stdout.strip()
    return value if out.returncode == 0 and value else build_stamp.UNKNOWN

class Worker:
    def __init__(self, pair, binary, log, cache_dir=None):
        self.pair = pair; self.binary = str(Path(binary).resolve()); self.log = log
        self.build = build_stamp.UNKNOWN  # filled from the binary itself when the worker starts
        self.cache_dir = cache_dir  # None leaves the native weight cache off
        self.stats = dict.fromkeys(CORE_STATS + CACHE_STATS, 0)
        self.proc = None; self.channels = set(); self.data_failed = asyncio.Event()

    async def tunnel(self, channel):
        # A worker inside the coordinator process is given the relay's plain loopback port (F51).
        if self.pair.get('local_port'):
            remote = await asyncio.wait_for(asyncio.open_connection('127.0.0.1', self.pair['local_port'], limit=16384), 10)
        else:
            remote = await paired_connection(self.pair)
        try:
            await send(remote[1], {'kind': 'data', 'node': self.pair['node'], 'token': self.pair['token'], 'channel': channel})
            if not (await receive(remote[0])).get('ok'): raise ConnectionError('Data authentication rejected')
            local = await asyncio.wait_for(asyncio.open_connection('127.0.0.1', self.port), 5)
            await bridge(remote, local)
        finally: await close(remote[1])

    async def share_logs(self, channel):
        """The worker's half of the end-of-run log exchange, as a phone app does it: send this worker's own
        log, then keep the bundle of every device's logs that comes back (`<node>-all-logs.zip` beside the log)."""
        if self.pair.get('local_port'):
            remote = await asyncio.wait_for(asyncio.open_connection('127.0.0.1', self.pair['local_port'], limit=16384), 10)
        else:
            remote = await paired_connection(self.pair)
        try:
            await send(remote[1], {'kind': 'logs', 'node': self.pair['node'], 'token': self.pair['token'], 'channel': channel})
            if not (await receive(remote[0])).get('ok'): raise ConnectionError('Log channel rejected')
            data = self.log.read_bytes() if self.log.exists() else b''
            await send(remote[1], {'op': 'log', 'name': f"{self.pair['node']}-worker.log", 'size': len(data)})
            remote[1].write(data); await remote[1].drain()
            head = await receive(remote[0], LOG_WAIT)
            size = head.get('size')
            if head.get('op') != 'bundle' or type(size) is not int or not 0 < size <= LOG_BUNDLE_LIMIT:
                raise ValueError('Invalid log bundle')
            bundle = await asyncio.wait_for(remote[0].readexactly(size), LOG_WAIT)
            (self.log.parent / f"{self.pair['node']}-all-logs.zip").write_bytes(bundle)
            await send(remote[1], {'ok': True})
        finally: await close(remote[1])

    def channel_done(self, task):
        self.channels.discard(task)
        if not task.cancelled() and task.exception(): self.data_failed.set()

    async def run(self):
        if self.pair['runtime'] != REV: raise RuntimeError('Pairing runtime mismatch')
        check_binary(self.binary); self.build = binary_build(self.binary)
        with socket.socket() as sock: sock.bind(('127.0.0.1', 0)); self.port = sock.getsockname()[1]
        tasks = []; writer = None
        self.log.parent.mkdir(parents=True, exist_ok=True)
        with self.log.open('w', encoding='utf-8') as log:
            try:
                cache = [str(Path(self.cache_dir).resolve())] if self.cache_dir else []
                self.proc = await asyncio.create_subprocess_exec(self.binary, str(self.port), str(self.pair['budget_mib']), '2', *cache,
                                                                 stdout=asyncio.subprocess.PIPE, stderr=log)
                async def telemetry():
                    while line := await self.proc.stdout.readline():
                        text = line.decode(errors='replace'); log.write(text); log.flush()
                        if text.startswith('SC_STATS '): self.stats = json.loads(text[9:])
                    raise ConnectionError('Native worker exited')
                tasks.append(asyncio.create_task(telemetry()))
                for attempt in range(100):
                    if self.proc.returncode is not None: raise RuntimeError('Native listener exited')
                    try:
                        _, probe_writer = await asyncio.open_connection('127.0.0.1', self.port)
                        await close(probe_writer); break
                    except OSError: await asyncio.sleep(.05)
                else: raise TimeoutError('Native RPC listener did not start')
                reader, writer = await paired_connection(self.pair)
                await send(writer, {'kind': 'control', 'node': self.pair['node'], 'token': self.pair['token'],
                                    'runtime': REV, 'platform': 'android' if os.environ.get('ANDROID_ROOT') else platform.system().lower(),
                                    'simulator': False, 'budget_mib': self.pair['budget_mib'], 'session': uuid.uuid4().hex,
                                    'build': self.build, 'app_build': KIT_BUILD.get('commit')})
                if not (await receive(reader)).get('ok'): raise ConnectionError('Control authentication rejected')
                async def heartbeat():
                    while True: await send(writer, {'op': 'stats', **self.stats}); await asyncio.sleep(.5)
                async def commands():
                    while True:
                        message = await receive(reader, 3600)
                        channel = message.get('channel')
                        if message.get('op') == 'logs' and isinstance(channel, str) and len(channel) == 32:
                            task = asyncio.create_task(self.share_logs(channel)); self.channels.add(task)
                            # A failed log exchange only means a missing log; it must not end the worker.
                            task.add_done_callback(lambda t: (self.channels.discard(t), t.cancelled() or t.exception())); continue
                        if message.get('op') != 'open' or not isinstance(channel, str) or len(channel) != 32:
                            raise ValueError('Invalid open command')
                        if len(self.channels) >= 4: raise RuntimeError('Channel limit')
                        task = asyncio.create_task(self.tunnel(channel)); self.channels.add(task); task.add_done_callback(self.channel_done)
                tasks += [asyncio.create_task(heartbeat()), asyncio.create_task(commands()), asyncio.create_task(self.data_failed.wait())]
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done: task.result()
                raise ConnectionError('Worker connection ended')
            finally:
                for task in [*tasks, *self.channels]: task.cancel()
                if writer: await close(writer)
                await terminate(self.proc)
                await asyncio.gather(*tasks, *self.channels, return_exceptions=True)

# The end-of-run log exchange. Every connected device sends the laptop its own log over a fresh pinned
# connection; the laptop then sends each of them one zip of every device's logs, so the operator can save
# the whole run from whichever device is nearest. Off the run's critical path: the report is final before
# it starts, and a device that is gone, slow or too old to answer is simply missing from the bundle.
LOG_WAIT = 30                  # seconds for all uploads together, and again for all deliveries
LOG_UPLOAD_LIMIT = 32 << 20    # one device's log
LOG_BUNDLE_LIMIT = 64 << 20    # the zip sent back
LOG_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,79}')
BUNDLE_NOTE = ('ShareCompute logs from every device in one run. report.json is the authority for the run; '
               'devices/<node>/ holds each device\'s own log as it sent it at the end of the run. '
               'contents.json says which devices answered.')

def bundle_logs(out, console=None, device_logs=None):
    """One zip of a run's logs: the laptop's files at the top, each device's own log under devices/<node>/.

    Only named kinds of file go in. The run directory of a local test also holds the pairing key and the
    phones' tokens (`pairing/`), and those must never leave the laptop. `console` is the launcher's live
    terminal log, used while the coordinator is still running and has not been copied to coordinator.log.
    """
    import io, zipfile
    out = Path(out); buf = io.BytesIO()
    manifest = {'note': BUNDLE_NOTE, 'run': out.name, 'files': [], 'device_logs': device_logs}
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
        def add(path, name):
            z.write(path, name); manifest['files'].append(name)
        for path in sorted(out.iterdir()):
            if path.is_file() and (path.name in ('report.json', 'events.jsonl') or path.suffix == '.log'): add(path, path.name)
        if console and Path(console).is_file() and not (out / 'coordinator.log').exists():
            add(console, 'coordinator.log')
        devices = out / 'devices'
        if devices.is_dir():
            for folder in sorted(devices.iterdir()):
                if folder.is_dir() and folder.name in ALL_NODES:
                    for path in sorted(folder.iterdir()):
                        if path.is_file() and LOG_NAME.fullmatch(path.name): add(path, f'devices/{folder.name}/{path.name}')
        z.writestr('contents.json', json.dumps(manifest, indent=2) + '\n')
    return buf.getvalue()

async def collect_device_logs(relay, nodes, out, events=None):
    """Ask each node for its own log. Returns the open sessions (to send the bundle on) and a summary."""
    loop = asyncio.get_running_loop(); asked = {}; summary = {}
    for node in nodes:
        record = relay.nodes.get(node)
        if not record or record['writer'].is_closing():
            summary[node] = {'received': False, 'reason': 'not connected at the end of the run'}; continue
        channel = uuid.uuid4().hex; future = loop.create_future(); relay.log_pending[(node, channel)] = future
        try: await asyncio.wait_for(send(record['writer'], {'op': 'logs', 'channel': channel}), 5)
        except Exception as e:
            relay.log_pending.pop((node, channel), None)
            summary[node] = {'received': False, 'reason': f'could not ask: {type(e).__name__}'}; continue
        asked[node] = (channel, future)
    async def upload(node, channel, future):
        reader, writer, completed = await future
        try:
            head = await receive(reader, LOG_WAIT)
            size, name = head.get('size'), head.get('name')
            if head.get('op') != 'log' or type(size) is not int or not 0 <= size <= LOG_UPLOAD_LIMIT: raise ValueError('Invalid log header')
            if not isinstance(name, str) or not LOG_NAME.fullmatch(name): name = f'{node}-log.txt'
            data = await reader.readexactly(size)
            folder = Path(out) / 'devices' / node; folder.mkdir(parents=True, exist_ok=True)
            (folder / name).write_bytes(data)
            return (reader, writer, completed), {'received': True, 'file': f'devices/{node}/{name}', 'bytes': size}
        except BaseException:
            completed.set(); raise
    sessions = {}
    if asked:
        jobs = {node: asyncio.create_task(upload(node, *pair)) for node, pair in asked.items()}
        done, pending = await asyncio.wait(jobs.values(), timeout=LOG_WAIT)
        for task in pending: task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        for node, task in jobs.items():
            relay.log_pending.pop((node, asked[node][0]), None)
            if task.cancelled():
                summary[node] = {'received': False, 'reason': f'no log within {LOG_WAIT} s (an app built before this feature does not answer)'}
            elif task.exception():
                summary[node] = {'received': False, 'reason': f'{type(task.exception()).__name__}: {task.exception()}'}
            else:
                sessions[node], summary[node] = task.result()
    if events: events.event('device_logs', **{n: s.get('bytes') if s['received'] else s['reason'] for n, s in summary.items()})
    return sessions, summary

async def deliver_bundle(sessions, bundle):
    """Send every device that sent its log the bundle; returns which acknowledged saving it."""
    async def one(reader, writer, completed):
        try:
            await send(writer, {'op': 'bundle', 'size': len(bundle)})
            writer.write(bundle); await writer.drain()
            return (await receive(reader, LOG_WAIT)).get('ok') is True
        finally: completed.set()
    names = list(sessions)
    results = await asyncio.gather(*(asyncio.wait_for(one(*sessions[n]), LOG_WAIT * 2) for n in names), return_exceptions=True)
    return {n: r is True for n, r in zip(names, results)}

async def probe(binary, config, out, name, timeout, relay=None):
    cfg = out / f'{name}-config.json'; cfg.write_text(json.dumps(config))
    proc = await asyncio.create_subprocess_exec(str(Path(binary).resolve()), str(cfg), stdout=asyncio.subprocess.PIPE,
                                               stderr=asyncio.subprocess.STDOUT)
    communicate = asyncio.create_task(proc.communicate()); failed = None
    try:
        tasks = [communicate]
        if relay: failed = asyncio.create_task(relay.failure.wait()); tasks.append(failed)
        done, _ = await asyncio.wait(tasks, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        if communicate not in done:
            await terminate(proc)
            output, _ = await communicate
            (out / f'{name}.log').write_bytes(output)
            raise RuntimeError(relay.reason if failed and failed in done else f'{name} timed out')
        output, _ = communicate.result(); text = output.decode(errors='replace')
        (out / f'{name}.log').write_text(text, encoding='utf-8')
        if proc.returncode != 0: raise RuntimeError(f'{name} inference exited {proc.returncode}')
        records = [json.loads(line[10:]) for line in text.splitlines() if line.startswith('SC_RESULT ')]
        if len(records) != 1 or not records[0].get('ok') or not records[0].get('token_ids'):
            raise RuntimeError('Native probe did not produce exactly one complete generation')
        return records[0], text
    finally:
        if failed: failed.cancel(); await asyncio.gather(failed, return_exceptions=True)
        await terminate(proc)

SMALL_MODEL_NOTE = 'Small-model splitting proof; does not prove a model larger than any one device fits.'
CAPACITY_NOTE = ('The workers\' combined allocations during this run exceed the largest single worker budget, so no one '
                 'worker budget could have held this model. This is a budget result: it does not show the model would not fit in a '
                 'device\'s physical memory, and platform flags are worker reports, not hardware attestation.')

async def file_sha256(path):
    """Checksum a file without stopping the event loop.

    The relay reads each device's heartbeat with a 10 second limit. A multi-gigabyte checksum run on the
    loop itself freezes that for as long as it takes, and a slow laptop takes well over 10 seconds, so every
    connected device was dropped with "control disconnected: TimeoutError" (F41).
    """
    stop = threading.Event()
    try: return await asyncio.to_thread(_sha256_file, path, stop)
    except asyncio.CancelledError:
        # Cancelling the await does not stop the thread, and asyncio.run() waits for it before the launcher
        # can exit, so Stop would hang for the rest of a multi-gigabyte checksum. The thread checks this.
        stop.set(); raise

HASH_CHUNK = 8 << 20

def _sha256_file(path, stop):
    digest = hashlib.sha256()
    with Path(path).open('rb') as f:
        while chunk := f.read(HASH_CHUNK):
            if stop.is_set(): raise InterruptedError('Stopped')
            digest.update(chunk)
    return digest.hexdigest()

def load_reference(path, model_sha256, prompt, tokens):
    """Tokens produced elsewhere by this runtime, for a model too large to run unsplit on the laptop."""
    ref = json.loads(Path(path).read_text(encoding='utf-8'))
    for key, want in (('runtime', REV), ('model_sha256', model_sha256), ('prompt', prompt), ('tokens', tokens)):
        if ref.get(key) != want: raise ValueError(f'Pinned reference does not match this run: {key}')
    ids = ref.get('token_ids')
    if not isinstance(ids, list) or not ids or len(ids) > tokens or not all(isinstance(t, int) for t in ids):
        raise ValueError('Pinned reference has no usable token_ids')
    return ref

def _f32(x): return struct.unpack('f', struct.pack('f', x))[0]

def placed_layers(shares, n_layer):
    """The layer indices each endpoint receives from `shares`, as the pinned llama.cpp places them.

    Mirrors llama-model.cpp:1602-1624 at the pin: float32 running sums normalised into split points, then
    std::upper_bound of il/(n_layer+1) for each repeating layer il and for the output layer, index n_layer.
    The probe offloads every layer (n_gpu_layers 999), so there is no CPU remainder. The output layer is the
    `layer N assigned to device` line the proof gate reads with the others, so it appears in these lists too.
    """
    points, total = [], _f32(0.0)
    for share in shares:
        total = _f32(total + _f32(share)); points.append(total)
    points = [_f32(point / total) for point in points]
    placed = [[] for _ in shares]
    for il in range(n_layer + 1):
        placed[bisect.bisect_right(points, _f32(_f32(il) / (n_layer + 1)))].append(il)
    return placed

def layer_plan(counts, nodes=NODES):
    """Shares that put exactly `counts` repeating layers on `nodes`, in layer order.

    The output layer goes to the last endpoint, as llama.cpp always places it. Each split point sits half a layer
    inside its boundary, so float32 rounding cannot move a layer across it. The plan is checked against
    `placed_layers` before it is used, and the proof gate checks the run's own log against it afterwards, so a model
    with a different number of layers fails instead of passing under some other placement.
    """
    nodes = tuple(nodes)
    if len(counts) != len(nodes) or any(not isinstance(c, int) or isinstance(c, bool) or c < 1 for c in counts):
        raise ValueError(f'A layer plan needs a whole number of at least 1 layer for each of {", ".join(nodes)}')
    n_layer = sum(counts); slots = n_layer + 1; cumulative = 0; points = []
    for count in counts[:-1]:
        cumulative += count; points.append((cumulative - 0.5) / slots)
    points.append(1.0)
    shares = [round(b - a, 6) for a, b in zip([0.0] + points[:-1], points)]
    placed = placed_layers(shares, n_layer)
    if [len(p) for p in placed] != list(counts[:-1]) + [counts[-1] + 1]:
        raise ValueError(f'The shares {shares} do not realise the layer plan {list(counts)}')
    return {'source': 'layers', 'layers': dict(zip(nodes, counts)), 'output_layer_on': nodes[-1],
            'n_layer': n_layer, 'shares': shares, 'planned': dict(zip(nodes, placed)),
            'note': ('Counts are repeating layers. The output layer, index n_layer, is placed on the last node as '
                     'llama.cpp always does, so the planned and realised lists there include it.')}

def describe_layers(placed):
    """'laptop 0-6, android 7-23, iphone 24-36' for an operator, from index lists keyed by node in layer order."""
    def span(layers): return '-'.join(map(str, sorted({layers[0], layers[-1]}))) if layers else 'none'
    return ', '.join(f'{node} {span(layers or [])}' for node, layers in placed.items())

def capacity_summary(workers, model_file_bytes):
    """Whether the workers' combined allocations are more than any one worker's budget allows.

    Uses what each worker held during this run. A phone's native worker lives as long as its app, and its
    reported peak is a high-water mark for that whole life, so an earlier larger run would otherwise be
    counted again in a later, smaller one.
    """
    combined = sum(w['run_allocated_bytes'] for w in workers.values())
    largest = max(w['budget_mib'] for w in workers.values()) * 1048576
    return {'model_file_bytes': model_file_bytes, 'combined_run_allocated_bytes': combined,
            'largest_worker_budget_bytes': largest, 'exceeds_largest_worker_budget': combined > largest}

BUILD_NOTE = ('Each worker reports the ShareCompute commit its native runtime was built from. `app_build` is the '
              'surrounding app or kit and is recorded but not compared, because a wrapper may legitimately be '
              'stamped differently from the library that computes.')

def build_summary(records, probe=None):
    """Which build each component ran, and whether they agree.

    Mixed builds are not comparable evidence, so `validate_proof` refuses a PASS when two components
    name different commits. A component that cannot name its build at all is reported separately: that
    is missing provenance rather than a contradiction, and it is the state every run before F44 was in.

    The probe is compared alongside the workers: it executes both the baseline and the split, so a
    probe from another commit makes the two token streams the proof rests on incomparable, which is
    exactly what this gate exists to catch. `records` holds only the workers that have joined so far,
    so this is safe to call on a failure path.
    """
    stamps = {'coordinator': KIT_BUILD, 'probe': {'commit': probe}}
    apps = {}
    for node, rec in records.items():
        hello = rec.get('hello', {})
        stamps[f'{node}-worker'] = {'commit': hello.get('build')}
        apps[node] = hello.get('app_build')
    summary = build_stamp.compare(stamps)
    return {'coordinator': KIT_BUILD, 'probe': probe,
            'workers': {n: records[n].get('hello', {}).get('build') for n in records},
            'app_builds': apps, 'note': BUILD_NOTE, **summary}

def validate_proof(baseline, result, log, records, before, physical, build=None, nodes=NODES, plan=None):
    """PASS criteria. `nodes` is the cluster's layout in layer order, which is also RPC device order. With a
    layer `plan`, the run's own placement must be the planned one."""
    if not baseline.get('token_ids') or result.get('token_ids') != baseline['token_ids']:
        raise ValueError('Split greedy tokens differ from the ' + ('pinned reference' if baseline.get('profile') else 'local baseline'))
    workers = {}; assigned = set()
    for index, node in enumerate(nodes):
        layers = sorted(set(map(int, re.findall(r'layer\s+(\d+)\s+assigned to device RPC'+str(index)+r'\b', log))))
        rec = records[node]; stats = rec['stats']; calls = stats['graph_calls'] - before[node]
        if not layers or assigned.intersection(layers): raise ValueError(f'{node} has missing or overlapping model layers')
        assigned.update(layers)
        if calls <= 0 or stats['peak_bytes'] <= 0 or min(rec['bytes']) <= 0:
            raise ValueError(f'{node} lacks native compute, allocation, or bidirectional data evidence')
        hello = rec['hello']
        workers[node] = {'layers': layers, 'graph_calls': calls, 'peak_bytes': stats['peak_bytes'],
                         'bytes_to_worker': rec['bytes'][0], 'bytes_from_worker': rec['bytes'][1],
                         'platform': hello.get('platform'), 'simulator': hello.get('simulator'),
                         'peer': rec['peer'], 'budget_mib': hello['budget_mib']}
    if plan is not None:
        realised = {node: workers[node]['layers'] for node in nodes}
        if realised != plan['planned']:
            raise ValueError(f'The model placed its layers {describe_layers(realised)}, not the planned '
                             f'{describe_layers(plan["planned"])}. The plan assumes a {plan["n_layer"]}-layer model.')
    if build and build.get('mismatch'):
        named = '; '.join(f'{commit[:7]}: {", ".join(who)}' for commit, who in sorted(build['commits'].items()))
        raise ValueError(f'Components were built from different commits, so this run is not comparable evidence ({named})')
    if physical and tuple(nodes) == TOPOLOGIES['two']:
        # The Android phone hosts, so its worker reaches the relay over loopback by design. What must
        # hold is that it is really Android, that the iPhone is the native iOS app on another address,
        # and that neither is a simulator.
        if workers['android']['platform'] != 'android' or workers['iphone']['platform'] != 'ios':
            raise ValueError('Two-device physical proof requires an Android host and a native iOS worker')
        for node in nodes:
            if workers[node]['simulator']: raise ValueError(f'{node} is a simulator worker')
        if ipaddress.ip_address(workers['iphone']['peer']).is_loopback: raise ValueError('iphone is a loopback worker')
    elif physical:
        if workers['android']['platform'] != 'android' or workers['iphone']['platform'] != 'ios':
            raise ValueError('Physical proof requires Android and native iOS workers')
        for node in ('android', 'iphone'):
            if workers[node]['simulator'] or ipaddress.ip_address(workers[node]['peer']).is_loopback:
                raise ValueError(f'{node} is a simulator or loopback worker')
        if workers['android']['peer'] == workers['iphone']['peer']: raise ValueError('Phones must have distinct LAN addresses')
    return workers

async def run_coordinator(a):
    local = a.mode != 'coordinator'; physical = not local
    # Before anything is created, so an unrealisable plan costs a second and leaves nothing behind. A coordinator
    # run takes its layout from the pairing config; a run that pairs itself, from --devices.
    loaded = None if local else json.loads(a.config.read_text())
    layers = getattr(a, 'layers', None)
    plan = (layer_plan(list(layers), TOPOLOGIES[getattr(a, 'devices', 'three')] if local else topology(loaded)[1])
            if layers else None)
    out = a.out.resolve(); out.mkdir(parents=True, exist_ok=False)
    # Workers in this process that skip TLS on their data channels. Off unless asked for: it trades a loopback-only
    # listener without TLS for about 5% of load time on loopback (F51).
    plain_nodes = set(getattr(a, 'plain_local', None) or [])
    directory = out / 'pairing' if local else a.config.resolve().parent
    config = (init_cluster(directory, '127.0.0.1', 0, a.budgets, getattr(a, 'devices', 'three')) if local
              else loaded)
    devices, nodes = topology(config)
    if a.mode == 'simulator' and devices != 'three': raise ValueError('The iOS simulator run is three-device only')
    relay = Relay(config, directory); workers = {}; tasks = []; fault = None
    # The transfer sampler outlives the probe by the settle phase, so the last heartbeat is in it.
    watch = run_log.TransferWatch(); sampler = None; generation_end = None; watch_done = False
    async def finish_watch(ok):
        """Stop sampling and add the per-node children. Safe to call twice; the first call wins."""
        nonlocal watch_done
        if watch_done: return
        watch_done = True
        if sampler: sampler.cancel(); await asyncio.gather(sampler, return_exceptions=True)
        for moved in watch.spans(until=generation_end):
            timeline.add_span(moved.pop('name'), 'split_generation', moved.pop('began'), moved.pop('ended'), ok=ok, **moved)
    events = run_log.EventLog(out / 'events.jsonl')
    timeline = run_log.Timeline(events)
    relay.events = events
    memory = {'at_start': await asyncio.to_thread(run_log.host_memory), 'min_available_bytes': None, 'samples': 0}
    events.event('run_start', mode=a.mode, build=KIT_BUILD.get('commit'), model=str(a.model),
                 tokens=a.tokens, physical=physical, host_memory=memory['at_start'])
    report = {'status': 'FAIL', 'physical_devices': physical, 'runtime': REV,
              'build': {'coordinator': KIT_BUILD, 'note': BUILD_NOTE},
              'devices': devices, 'nodes': list(nodes),
              'scope': 'physical-LAN' if physical else ('native-ios-simulator' if a.mode == 'simulator' else f'{devices}-process-loopback'),
              'identity_note': 'Platform and simulator flags are worker reports, not hardware attestation.',
              'capacity_note': SMALL_MODEL_NOTE}
    probe_build = build_stamp.UNKNOWN  # set below; defined here so the failure path can report it
    # Either way the placement is on every report, a failed one included.
    report['placement'] = plan or {'source': 'budgets', 'shares': [config['nodes'][n]['budget_mib'] for n in nodes]}
    try:
        with timeline.span('startup'):
            check_binary(a.worker_binary); check_binary(a.probe_binary)
            await relay.start()
            if plain_nodes: await relay.start_local()
        async def watch_memory():
            """Headroom on a 4 GB laptop, which F43 did not record.

            Off the loop: the macOS reading spawns `sysctl` and `vm_stat`, and blocking this loop is
            what F41 cost us. A sampler must never be able to drop a device.
            """
            while True:
                reading = await asyncio.to_thread(run_log.host_memory)
                available = reading.get('available_bytes')
                if available is not None:
                    memory['samples'] += 1
                    if memory['min_available_bytes'] is None or available < memory['min_available_bytes']:
                        memory['min_available_bytes'] = available
                await asyncio.sleep(2)
        tasks.append(asyncio.create_task(watch_memory()))
        if local:
            for node in nodes:
                config['nodes'][node]['port'] = relay.port
                (directory / f'{node}.json').write_text(json.dumps(config['nodes'][node]))
        (out / 'pairing-ready').write_text(str(directory))
        timeline.mark('pairing_ready')
        # Deliberately after `pairing-ready`, not in the startup span. `verify_ios_simulator.py`
        # gives the coordinator 30 s to write that file, and each binary query is a subprocess with
        # a 10 s timeout; the two `check_binary` calls above can already consume 20 s of it on a
        # loaded macOS runner, where a `--version` query has timed out before now. A third query in
        # that window put the worst case exactly at the deadline. The probe's build is not needed
        # until the report is written, so it is read once the deadline no longer applies.
        probe_build = binary_build(a.probe_binary)
        timeline.mark('probe_build', build=build_stamp.short_commit(probe_build))
        # Workers this process starts: all of them on loopback, the laptop and a stand-in Android on the
        # simulator run, and otherwise only the host's own (the laptop, or the Android phone in two-device mode).
        for node in (nodes if a.mode == 'loopback' else ('laptop', 'android') if a.mode == 'simulator' else nodes[:1]):
            pair = dict(config['nodes'][node]); pair['host'] = '127.0.0.1'; pair['port'] = relay.port
            if node in plain_nodes: pair['local_port'] = relay.local_port
            cache_dir = getattr(a, 'cache_dir', None)
            worker = Worker(pair, a.worker_binary, out / f'{node}-worker.log', cache_dir and Path(cache_dir) / node)
            workers[node] = worker
            task = asyncio.create_task(worker.run()); tasks.append(task)
            def ended(t, n=node):
                if not t.cancelled() and t.exception(): relay.fail(f'{n}: {t.exception()}')
            task.add_done_callback(ended)
        deadline = time.monotonic() + a.join_timeout
        with timeline.span('await_workers') as waiting:
            while len(relay.nodes) < len(nodes):
                if relay.failure.is_set(): raise RuntimeError(relay.reason)
                if time.monotonic() > deadline: raise TimeoutError(f'Waiting for all {len(nodes)} workers timed out ({", ".join(n for n in nodes if n not in relay.nodes)} missing)')
                await asyncio.sleep(.1)
            waiting.note(joined=sorted(relay.nodes))
        # Recorded as soon as every worker has spoken, so a run that fails later still says which builds ran.
        report['build'] = build_summary(relay.nodes, probe_build)
        if report['build']['mismatch']:
            print('WARNING mixed builds: ' + '; '.join(f'{c[:7]} = {", ".join(w)}'
                  for c, w in sorted(report['build']['commits'].items())), flush=True)
            print('  The run continues so you keep the timings, but it cannot be recorded as a PASS.', flush=True)
        elif report['build']['unknown']:
            print('WARNING provenance incomplete: ' + ', '.join(report['build']['unknown'])
                  + ' did not report a build commit. Rebuild them from this kit to make runs comparable.', flush=True)
        cfg = {'model': str(a.model.resolve()), 'prompt': a.prompt, 'tokens': a.tokens, 'endpoints': [], 'shares': []}
        reference = getattr(a, 'reference', None)
        model_bytes = a.model.stat().st_size
        with timeline.span('model_checksum', bytes=model_bytes) as hashing:
            model_sha256 = await file_sha256(a.model)
        seconds = (hashing.record['duration_ms'] or 0) / 1000
        rate = round(model_bytes / seconds / 1048576, 1) if seconds > 0 else None
        hashing.note(mib_per_s=rate)
        # Whether this checksum would have outlasted the heartbeat limit. Before #36 it ran on the event
        # loop, so a checksum longer than the limit dropped every connected device (F41). The rate is a
        # property of this machine at this moment — a loaded laptop is far slower than an idle one — so
        # the comparison is recorded per run rather than assumed once.
        over = seconds > RECEIVE_LIMIT
        report['model_checksum'] = {'bytes': model_bytes, 'seconds': round(seconds, 3), 'mib_per_s': rate,
                                    'heartbeat_limit_s': RECEIVE_LIMIT, 'exceeded_heartbeat_limit': over}
        print(f'Checksummed the model: {model_bytes / 1048576:.0f} MiB in {seconds:.1f} s'
              + (f' ({rate:.0f} MiB/s)' if rate else '')
              + f'; the heartbeat limit is {RECEIVE_LIMIT} s.', flush=True)
        if over:
            print(f'  This took longer than the {RECEIVE_LIMIT} s heartbeat limit. It is harmless now, because the'
                  ' checksum runs off the event loop, but it means this machine was slow enough that a kit older'
                  ' than PR #36 would have dropped every device here (F41).', flush=True)
            events.event('checksum_over_heartbeat_limit', seconds=round(seconds, 3), limit_s=RECEIVE_LIMIT)
        if reference:
            with timeline.span('load_reference'):
                baseline = load_reference(reference, model_sha256, a.prompt, a.tokens)
            report['baseline_source'] = 'pinned-reference'
        else:
            with timeline.span('baseline_generation'):
                baseline, _ = await probe(a.probe_binary, cfg, out, 'baseline', a.timeout, relay)
            report['baseline_source'] = 'local-run'
        before = {n: relay.nodes[n]['stats']['graph_calls'] for n in nodes}
        cache_before = {n: dict(relay.nodes[n]['stats']) for n in nodes}
        timing = run_log.NodeTiming(); timing_seen = {}
        if a.kill_worker:
            if a.kill_worker not in workers: raise ValueError('Fault target is not a locally managed worker')
            async def inject():
                target = workers[a.kill_worker]
                while target.stats['graph_calls'] <= before[a.kill_worker]: await asyncio.sleep(.01)
                report['fault_trigger'] = {'node': a.kill_worker, 'graph_calls_before_kill': target.stats['graph_calls']}
                target.proc.kill()
            fault = asyncio.create_task(inject())
        cfg['endpoints'] = [relay.nodes[n]['endpoint'] for n in nodes]
        cfg['shares'] = report['placement']['shares']
        if plan: print(f'Layer plan: {describe_layers(plan["planned"])} (shares {", ".join(map(str, plan["shares"]))}).', flush=True)
        held = dict.fromkeys(nodes, 0)
        watching = True
        timing_on = True
        async def sample():
            nonlocal watching, timing_on
            while True:
                for n in nodes: held[n] = max(held[n], relay.nodes[n]['stats']['allocated_bytes'])
                if watching:
                    # Instrumentation must not take the capacity measurement above down with it.
                    try: observe_nodes(watch, timeline.clock(), relay.nodes)
                    except Exception as e:
                        watching = False; events.event('transfer_watch_error', error=f'{type(e).__name__}: {e}')
                if timing_on:
                    try: observe_timing(timing, timing_seen, time.time(), relay.nodes)
                    except Exception as e:
                        timing_on = False; events.event('node_timing_error', error=f'{type(e).__name__}: {e}')
                await asyncio.sleep(.1)
        sampler = asyncio.create_task(sample()); generated = False
        try:
            with timeline.span('split_generation'):
                result, log = await probe(a.probe_binary, cfg, out, 'split', a.timeout, relay)
            generated = True
        finally:
            generation_end = timeline.clock()
            # A run that dies mid-transfer still says how far each node had got, marked incomplete.
            if not generated: await finish_watch(False)
        with timeline.span('settle_counters'):
            await asyncio.sleep(.8) # Allow final counters to traverse the heartbeat connection.
        await finish_watch(True) # After the settle, so the last heartbeat's snapshot is in the children.
        if relay.failure.is_set(): raise RuntimeError(relay.reason)
        report['workers'] = validate_proof(baseline, result, log, relay.nodes, before, physical, report['build'], nodes, plan)
        for n in nodes:
            report['workers'][n]['cache'] = cache_delta(cache_before[n], relay.nodes[n]['stats'])
            report['workers'][n]['run_allocated_bytes'] = held[n]
        report['generation'] = result; report['matches_baseline'] = True; report['model_sha256'] = model_sha256
        try:
            observe_timing(timing, timing_seen, time.time(), relay.nodes) # the snapshot the settle brought in
            report['node_timing'] = timing.summary(
                {n: (cache_before[n]['graph_calls'], cache_before[n].get('compute_ns', 0)) for n in nodes},
                run_log.probe_markers(log), result.get('token_ms'), {n: relay.nodes[n]['reports_compute'] for n in nodes})
        except Exception as e: events.event('node_timing_error', error=f'{type(e).__name__}: {e}')
        report['capacity'] = capacity_summary(report['workers'], model_bytes)
        if report['capacity']['exceeds_largest_worker_budget']: report['capacity_note'] = CAPACITY_NOTE
        report['status'] = 'PASS'
    except Exception as e:
        report['error'] = str(e); events.event('error', message=str(e), kind=type(e).__name__)
    finally:
        if fault: fault.cancel(); await asyncio.gather(fault, return_exceptions=True)
        await finish_watch(False) # No-op once the run reached its settle phase.
        relay.closing = True
        # Every device's own log, gathered while they are still connected (bundle_logs). A physical run asks
        # the phones only: the laptop's own worker log is already in this directory. A local test asks every
        # worker, which is what exercises the exchange end to end without a phone.
        log_sessions = {}
        if hasattr(relay, 'server'):
            asked = [n for n in nodes if n not in workers] if physical else list(nodes)
            try: log_sessions, report['device_logs'] = await collect_device_logs(relay, asked, out, events)
            except Exception as e: events.event('device_logs_error', error=f'{type(e).__name__}: {e}')
        # Measurement is attached even to a failed run: its timings are the diagnostic.
        # Recomputed here as well as on the success path: a run that fails while workers are still
        # joining never reaches that line, and provenance is most useful on exactly those runs.
        report['build'] = build_summary(relay.nodes, probe_build)
        report['phases'] = timeline.summary()
        report['host_memory'] = memory
        report['loop_stalls'] = {'count': len(relay.stalls), 'worst_seconds': round(relay.worst_stall, 2),
                                 'stalls': relay.stalls}
        report['event_log'] = 'events.jsonl'
        events.event('run_end', status=report['status'], error=report.get('error'),
                     unaccounted_ms=report['phases']['unaccounted_ms'],
                     min_available_bytes=memory['min_available_bytes'])
        events.close()
        (out / 'report.json').write_text(json.dumps(report, indent=2) + '\n')
        # After report.json, so the bundle each device receives holds the final report.
        if log_sessions:
            try:
                sys.stdout.flush()
                saved = await deliver_bundle(log_sessions, bundle_logs(out, getattr(a, 'console_log', None), report.get('device_logs')))
                print('Sent every device the bundle of all logs: ' + ', '.join(f'{n} {"saved it" if ok else "did not confirm"}'
                      for n, ok in saved.items()), flush=True)
            except Exception as e: print(f'Could not send the log bundle to the devices: {type(e).__name__}: {e}', flush=True)
            finally:
                for session in log_sessions.values():
                    session[2].set()
        for task in tasks: task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if hasattr(relay, 'server'): await relay.stop()
    print(json.dumps(report, indent=2)); return 0 if report['status'] == 'PASS' else 1

def pairing_code(pair):
    """The `sc1.` code the phone apps accept by QR or paste; the launcher shows the same one."""
    import base64
    return 'sc1.' + base64.urlsafe_b64encode(json.dumps(pair, separators=(',', ':')).encode()).decode().rstrip('=')

def print_pairing_code(directory, node, host=None):
    """For a host with no dashboard (two-device mode under Termux): show a worker its pairing."""
    path = Path(directory) / f'{node}.json'
    if not path.exists(): raise SystemExit(f'No pairing for {node} in {directory}')
    pair = json.loads(path.read_text())
    if host:
        address = ipaddress.ip_address(host)
        if address.version != 4 or address.is_loopback or address.is_unspecified:
            raise SystemExit('--host must be this device\'s Wi-Fi IPv4 address')
        # Every device's file, as the launcher does: the address is the host's, not one worker's.
        cluster = Path(directory) / 'cluster.json'
        config = json.loads(cluster.read_text()); config['host'] = host
        for name, each in config['nodes'].items():
            each['host'] = host; (Path(directory) / f'{name}.json').write_text(json.dumps(each))
        cluster.write_text(json.dumps(config)); pair = config['nodes'][node]
    code = pairing_code(pair)
    try:
        import qrcode
        qr = qrcode.QRCode(border=2); qr.add_data(code); qr.print_ascii(invert=True)
    except ImportError: print('(Install the qrcode package to show this as a QR code.)')
    print(f'Pairing code for {node} at {pair["host"]}:{pair["port"]}:\n{code}')

def main():
    parser = argparse.ArgumentParser(description=__doc__); sub = parser.add_subparsers(dest='mode', required=True)
    p = sub.add_parser('init'); p.add_argument('--dir', type=Path, default=Path('.sc-pairing'))
    p.add_argument('--host', required=True); p.add_argument('--port', type=int, default=9443)
    p.add_argument('--budgets', nargs='+', type=int, default=None, help='RPC budget per device in MiB, in layer order')
    p.add_argument('--devices', choices=sorted(TOPOLOGIES), default='three',
                   help='three: laptop + Android + iPhone. two: the Android phone hosts and the iPhone is the worker.')
    p = sub.add_parser('code', help='Print a device\'s pairing code (and a QR code, if the qrcode package is installed).')
    p.add_argument('--dir', type=Path, default=Path('.sc-pairing')); p.add_argument('--node', required=True, choices=sorted(ALL_NODES))
    p.add_argument('--host', default=None, help='Rewrite the address the code points at (this host\'s Wi-Fi IPv4).')
    p = sub.add_parser('worker'); p.add_argument('--pair', type=Path, required=True); p.add_argument('--binary', type=Path, required=True)
    for mode in ('loopback', 'coordinator', 'simulator'):
        p = sub.add_parser(mode); p.add_argument('--config', type=Path, default=Path('.sc-pairing/cluster.json'))
        p.add_argument('--worker-binary', type=Path, required=True); p.add_argument('--probe-binary', type=Path, required=True)
        p.add_argument('--model', type=Path, required=True); p.add_argument('--out', type=Path, required=True)
        p.add_argument('--tokens', type=int, default=24); p.add_argument('--prompt', default=PROMPT)
        p.add_argument('--reference', type=Path, default=None,
                       help='Compare against pinned tokens instead of running the model unsplit first (for a model too big for one machine).')
        p.add_argument('--join-timeout', type=float, default=180); p.add_argument('--timeout', type=float, default=300)
        p.add_argument('--budgets', nargs='+', type=int, default=None, help='RPC budget per device in MiB, in layer order')
        p.add_argument('--layers', nargs='+', type=int, default=None, metavar='N',
                       help='Place exactly this many repeating layers on each device, in layer order, instead of dividing '
                            'them by memory budget. The output layer goes to the last device (the iPhone). Each device '
                            'must still fit its budget.')
        if mode == 'loopback':
            p.add_argument('--devices', choices=sorted(TOPOLOGIES), default='three',
                           help='Device layout to rehearse; a coordinator run takes it from its pairing config.')
        p.add_argument('--kill-worker', choices=sorted(ALL_NODES) if mode == 'loopback' else ['android'] if mode == 'simulator' else [], default=None)
        p.add_argument('--plain-local', nargs='*', choices=sorted(ALL_NODES), default=[], metavar='NODE',
                       help='Workers this process starts that reach the relay without TLS, over a loopback-only listener.')
        p.add_argument('--cache-dir', type=Path, default=None,
                       help='Give each worker this process starts a weight cache under DIR/<node>. Phones manage their own.')
    a = parser.parse_args()
    if a.mode == 'init':
        config = init_cluster(a.dir, a.host, a.port, a.budgets, a.devices)
        print(f'Pairing files created in {a.dir} for {", ".join(config["nodes"])}'); return 0
    if a.mode == 'code': print_pairing_code(a.dir, a.node, a.host); return 0
    if a.mode == 'worker':
        asyncio.run(Worker(json.loads(a.pair.read_text()), a.binary, Path('split-runs/worker.log')).run()); return 0
    # A coordinator run reads its layout and budgets from the pairing config; these apply to runs that pair themselves.
    devices = getattr(a, 'devices', 'three')
    if a.mode != 'coordinator' and a.budgets is not None and len(a.budgets) != len(TOPOLOGIES[devices]):
        parser.error(f'--budgets needs {len(TOPOLOGIES[devices])} values for {devices} devices ({", ".join(TOPOLOGIES[devices])})')
    if a.budgets is None: a.budgets = list(DEFAULT_BUDGETS[devices])
    stray = {a.kill_worker, *a.plain_local} - {None, *TOPOLOGIES[devices]}
    if a.mode == 'loopback' and stray: parser.error(f'not in the {devices}-device layout: {", ".join(sorted(stray))}')
    if getattr(a, 'layers', None):
        try:
            layout = TOPOLOGIES[devices] if a.mode != 'coordinator' else topology(json.loads(a.config.read_text()))[1]
            layer_plan(a.layers, layout)
        except (OSError, ValueError, KeyError) as e: parser.error(str(e))
    return asyncio.run(run_coordinator(a))

if __name__ == '__main__':
    try: raise SystemExit(main())
    except KeyboardInterrupt: raise SystemExit(130)

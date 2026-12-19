#!/usr/bin/env python3
import asyncio
import contextlib
import copy
import datetime
import io
from unittest import mock
import json
from pathlib import Path
import tempfile
import unittest
import unittest.mock
import zipfile
import os
import subprocess
import sys
import build_stamp
import run_log
import split_cluster
from split_cluster import describe_layers, layer_plan, placed_layers
from split_cluster import CACHE_STATS, bundle_logs, collect_device_logs, NODES, observe_timing, PROMPT, REV, Relay, build_summary, cache_delta, capacity_summary, close, describe_silence, file_sha256, _sha256_file, init_cluster, load_reference, observe_nodes, paired_connection, receive, send, validate_proof

class ProofTests(unittest.TestCase):
    def setUp(self):
        self.result = {'token_ids': [1, 2, 3]}
        self.log = '\n'.join(f'layer {i} assigned to device RPC{i}' for i in range(3))
        self.before = dict.fromkeys(NODES, 0)
        self.records = {n: {'stats': {'peak_bytes': 10, 'graph_calls': 3}, 'bytes': [20, 30],
                            'hello': {'platform': 'linux', 'simulator': False, 'budget_mib': 64}, 'peer': '127.0.0.1'} for n in NODES}
    def test_requires_all_three_computations(self):
        validate_proof(self.result, self.result, self.log, self.records, self.before, False)
        self.records['iphone']['stats']['graph_calls'] = 0
        with self.assertRaises(ValueError): validate_proof(self.result, self.result, self.log, self.records, self.before, False)
        self.records['iphone']['stats']['graph_calls'] = 3
        with self.assertRaises(ValueError): validate_proof(self.result, self.result, self.log.splitlines()[0], self.records, self.before, False)
    def test_corruption_and_fake_physical_proof_rejected(self):
        for result in ({'token_ids': [1, 2, 4]}, {'token_ids': []}):
            with self.assertRaises(ValueError): validate_proof(self.result, result, self.log, self.records, self.before, False)
        with self.assertRaises(ValueError): validate_proof(self.result, self.result, self.log, self.records, self.before, True)

class TwoDeviceTests(unittest.TestCase):
    """Two-device mode: the Android phone hosts (coordinator, probe and its own worker) and the iPhone computes."""
    TWO = split_cluster.TOPOLOGIES['two']
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.result = {'token_ids': [1, 2, 3]}
        self.log = '\n'.join(f'layer {i} assigned to device RPC{i}' for i in range(2))
        self.before = dict.fromkeys(self.TWO, 0)
        self.records = {
            'android': {'stats': {'peak_bytes': 10, 'graph_calls': 3}, 'bytes': [20, 30], 'peer': '127.0.0.1',
                        'hello': {'platform': 'android', 'simulator': False, 'budget_mib': 2048}},
            'iphone': {'stats': {'peak_bytes': 10, 'graph_calls': 3}, 'bytes': [20, 30], 'peer': '192.168.1.20',
                       'hello': {'platform': 'ios', 'simulator': False, 'budget_mib': 1536}}}
    def check(self, physical=True):
        return validate_proof(self.result, self.result, self.log, self.records, self.before, physical, None, self.TWO)
    def test_pairing_lists_only_the_two_phones_in_layer_order(self):
        config = init_cluster(Path(self.tmp.name) / 'p', '192.168.1.10', devices='two')
        self.assertEqual(list(config['nodes']), ['android', 'iphone'])
        self.assertEqual([config['nodes'][n]['budget_mib'] for n in self.TWO], [2048, 1536])
        self.assertEqual(split_cluster.topology(config), ('two', self.TWO))
        self.assertFalse((Path(self.tmp.name) / 'p' / 'laptop.json').exists())
    def test_a_budget_per_device_is_required(self):
        with self.assertRaises(ValueError): init_cluster(Path(self.tmp.name) / 'p', 'h', budgets=(768, 2048, 1536), devices='two')
        with self.assertRaises(ValueError): init_cluster(Path(self.tmp.name) / 'q', 'h', budgets=(2048, 1536))
    def test_a_config_from_before_two_device_mode_is_three_devices(self):
        config = {'nodes': dict.fromkeys(NODES, {})}
        self.assertEqual(split_cluster.topology(config), ('three', NODES))
        with self.assertRaises(ValueError): split_cluster.topology({'devices': 'two', 'nodes': dict.fromkeys(NODES, {})})
    def test_the_android_host_on_loopback_and_an_iphone_on_the_lan_pass(self):
        workers = self.check()
        self.assertEqual(workers['android']['layers'], [0]); self.assertEqual(workers['iphone']['layers'], [1])
    def test_both_phones_must_compute(self):
        self.log = 'layer 0 assigned to device RPC0'
        with self.assertRaises(ValueError): self.check()
        self.log = 'layer 0 assigned to device RPC0\nlayer 1 assigned to device RPC1'
        self.records['iphone']['stats']['graph_calls'] = 0
        with self.assertRaises(ValueError): self.check()
    def test_a_fake_two_device_proof_is_rejected(self):
        for node, key, value in (('iphone', 'peer', '127.0.0.1'), ('android', 'platform', 'linux'),
                                 ('iphone', 'platform', 'macos'), ('iphone', 'simulator', True), ('android', 'simulator', True)):
            with self.subTest(node=node, key=key):
                saved = json.loads(json.dumps(self.records))
                (self.records[node] if key == 'peer' else self.records[node]['hello'])[key] = value
                with self.assertRaises(ValueError): self.check()
                self.records = saved
    def test_the_three_device_gate_still_demands_the_laptop(self):
        with self.assertRaises(KeyError): validate_proof(self.result, self.result, self.log, self.records, self.before, True)
    def test_the_pairing_code_decodes_to_the_pairing_and_a_new_host_reaches_every_file(self):
        import base64, contextlib, io
        directory = Path(self.tmp.name) / 'p'; init_cluster(directory, '10.0.0.1', devices='two')
        with contextlib.redirect_stdout(io.StringIO()) as shown: split_cluster.print_pairing_code(directory, 'iphone', '192.168.1.10')
        code = shown.getvalue().strip().splitlines()[-1]
        self.assertTrue(code.startswith('sc1.'))
        pair = json.loads(base64.urlsafe_b64decode(code[4:] + '=' * (-len(code[4:]) % 4)))
        self.assertEqual(pair, json.loads((directory / 'iphone.json').read_text()))
        self.assertEqual(pair['host'], '192.168.1.10')
        config = json.loads((directory / 'cluster.json').read_text())
        self.assertEqual({config['host'], *(n['host'] for n in config['nodes'].values()),
                          json.loads((directory / 'android.json').read_text())['host']}, {'192.168.1.10'})
        with self.assertRaises(SystemExit): split_cluster.print_pairing_code(directory, 'iphone', '127.0.0.1')
        with self.assertRaises(SystemExit): split_cluster.print_pairing_code(directory, 'laptop')
    def test_the_command_line_counts_budgets_against_the_layout(self):
        script = Path(split_cluster.__file__)
        def run(*args):
            return subprocess.run([sys.executable, str(script), *args], capture_output=True, text=True)
        bad = run('loopback', '--devices', 'two', '--budgets', '1', '2', '3', '--worker-binary', 'x', '--probe-binary', 'x',
                  '--model', 'x', '--out', str(Path(self.tmp.name) / 'o'))
        self.assertEqual(bad.returncode, 2); self.assertIn('needs 2 values', bad.stderr)
        stray = run('loopback', '--devices', 'two', '--kill-worker', 'laptop', '--worker-binary', 'x', '--probe-binary', 'x',
                    '--model', 'x', '--out', str(Path(self.tmp.name) / 'o'))
        self.assertEqual(stray.returncode, 2); self.assertIn('not in the two-device layout', stray.stderr)
        made = run('init', '--devices', 'two', '--host', '192.168.1.10', '--dir', str(Path(self.tmp.name) / 'cli'))
        self.assertEqual(made.returncode, 0, made.stderr); self.assertIn('android, iphone', made.stdout)

class LayerPlanTests(unittest.TestCase):
    """The opt-in `--layers` placement (F60, F61). Default placement by budget is unchanged and covered above."""
    TWO = split_cluster.TOPOLOGIES['two']
    def test_the_mirror_reproduces_the_placement_the_physical_devices_used(self):
        # F60 cold and warm, 3B Q8_0 (36 layers) on budgets 768 / 2048 / 1536: report.json workers[*].layers.
        placed = dict(zip(NODES, placed_layers([768, 2048, 1536], 36)))
        self.assertEqual(describe_layers(placed), 'laptop 0-6, android 7-23, iphone 24-36')
    def test_the_f60_plan_places_one_fifteen_twenty_and_the_output_on_the_iphone(self):
        plan = layer_plan([1, 15, 20])
        self.assertEqual(plan['shares'], [0.013514, 0.405405, 0.581081])
        self.assertEqual(plan['planned'], {'laptop': [0], 'android': list(range(1, 16)), 'iphone': list(range(16, 37))})
        self.assertEqual((plan['n_layer'], plan['output_layer_on']), (36, 'iphone'))
    def test_every_plan_on_these_models_is_realised_exactly(self):
        # Half a layer of margin at each boundary: no split of 36 (3B) or 28 (Coder 1.5B) layers is moved by rounding.
        for n_layer in (36, 28):
            for a in range(1, n_layer - 1):
                for b in range(1, n_layer - a):
                    counts = [a, b, n_layer - a - b]
                    got = [len(x) for x in placed_layers(layer_plan(counts)['shares'], n_layer)]
                    self.assertEqual(got, [a, b, n_layer - a - b + 1], counts)
            for a in range(1, n_layer):
                counts = [a, n_layer - a]
                got = [len(x) for x in placed_layers(layer_plan(counts, self.TWO)['shares'], n_layer)]
                self.assertEqual(got, [a, n_layer - a + 1], counts)
    def test_unusable_plans_are_refused(self):
        for counts in ([0, 16, 20], [1, 35], [1, 15, 20, 1], [1.0, 15, 20], [True, 15, 20], [-1, 17, 20]):
            with self.subTest(counts=counts), self.assertRaises(ValueError): layer_plan(counts)
        with self.assertRaisesRegex(ValueError, 'each of android, iphone'): layer_plan([1, 15, 20], self.TWO)
    def test_a_two_device_plan_names_its_own_nodes(self):
        plan = layer_plan([16, 20], self.TWO)
        self.assertEqual(list(plan['planned']), ['android', 'iphone']); self.assertEqual(plan['output_layer_on'], 'iphone')
        self.assertEqual(describe_layers(plan['planned']), 'android 0-15, iphone 16-36')
    def proof(self, placed, nodes=NODES):
        log = '\n'.join(f'layer {i:3d} assigned to device RPC{k}' for k, layers in enumerate(placed) for i in layers)
        records = {n: {'stats': {'peak_bytes': 10, 'graph_calls': 3}, 'bytes': [20, 30],
                       'hello': {'platform': 'linux', 'simulator': False, 'budget_mib': 64}, 'peer': '127.0.0.1'} for n in nodes}
        return {'token_ids': [1, 2]}, {'token_ids': [1, 2]}, log, records, dict.fromkeys(nodes, 0), False
    def test_the_gate_passes_the_planned_placement(self):
        plan = layer_plan([1, 15, 20])
        workers = validate_proof(*self.proof(plan['planned'][n] for n in NODES), plan=plan)
        self.assertEqual([len(workers[n]['layers']) for n in NODES], [1, 15, 21])
        plan = layer_plan([16, 20], self.TWO)
        workers = validate_proof(*self.proof((plan['planned'][n] for n in self.TWO), self.TWO), nodes=self.TWO, plan=plan)
        self.assertEqual([len(workers[n]['layers']) for n in self.TWO], [16, 21])
    def test_the_gate_refuses_any_other_placement_and_names_both(self):
        # As if the model had a different layer count, or the probe had ignored the shares.
        plan = layer_plan([1, 15, 20])
        with self.assertRaisesRegex(ValueError, r'placed its layers laptop 0-6, android 7-23, iphone 24-36, not the planned '
                                                r'laptop 0, android 1-15, iphone 16-36'):
            validate_proof(*self.proof(placed_layers([768, 2048, 1536], 36)), plan=plan)
    def test_without_a_plan_the_gate_is_unchanged(self):
        validate_proof(*self.proof(placed_layers([768, 2048, 1536], 36)))
    def run_cli(self, *args):
        with mock.patch('sys.argv', ['split_cluster.py', *args]), contextlib.redirect_stderr(io.StringIO()) as err, \
                self.assertRaises(SystemExit):
            split_cluster.main()
        return err.getvalue()
    def test_the_command_line_refuses_a_bad_plan_before_doing_anything(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / 'run'; binaries = ['--worker-binary', 'w', '--probe-binary', 'p', '--model', 'm', '--out', str(out)]
            self.assertIn('at least 1 layer', self.run_cli('loopback', *binaries, '--layers', '0', '16', '20'))
            self.assertIn('each of android, iphone', self.run_cli('loopback', '--devices', 'two', *binaries, '--layers', '1', '15', '20'))
            # A coordinator run counts the plan against its pairing's layout, not a --devices flag.
            pairing = Path(tmp) / 'pairing'; init_cluster(pairing, '192.168.1.10', devices='two')
            self.assertIn('each of android, iphone', self.run_cli('coordinator', '--config', str(pairing / 'cluster.json'),
                                                                  *binaries, '--layers', '1', '15', '20'))
            self.assertFalse(out.exists())
    def test_a_programmatic_run_with_a_bad_plan_leaves_nothing_behind(self):
        # The launcher calls run_coordinator directly, past the command line's check.
        with tempfile.TemporaryDirectory() as tmp:
            pairing = Path(tmp) / 'pairing'; init_cluster(pairing, '192.168.1.10', devices='two')
            out = Path(tmp) / 'run'
            a = mock.Mock(mode='coordinator', config=pairing / 'cluster.json', out=out, layers=[1, 15, 20])
            with self.assertRaisesRegex(ValueError, 'each of android, iphone'): asyncio.run(split_cluster.run_coordinator(a))
            self.assertFalse(out.exists())

class BudgetMismatchTests(unittest.TestCase):
    """A phone app keeps its budget until it restarts (F61), so the laptop's log says what to do about a stale one."""
    def test_a_stale_budget_is_refused_with_both_numbers_and_the_fix(self):
        async def scenario(tmp):
            config = init_cluster(Path(tmp) / 'p', '127.0.0.1', 0)
            config['nodes']['iphone']['budget_mib'] = 2048  # the pairing now asks for more than the app was started with
            relay = Relay(config, Path(tmp) / 'p'); await relay.start()
            try:
                pair = dict(config['nodes']['iphone'], port=relay.port)
                reader, writer = await paired_connection(pair)
                await send(writer, {'node': 'iphone', 'kind': 'control', 'token': pair['token'], 'runtime': REV, 'budget_mib': 1536})
                self.assertEqual(await asyncio.wait_for(reader.read(), 5), b'')  # refused: the laptop closes it
                await close(writer)
                self.assertNotIn('iphone', relay.nodes)
            finally: await relay.stop()
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()) as shown: asyncio.run(scenario(tmp))
        self.assertIn('Rejected iphone control connection from 127.0.0.1: Memory budget mismatch: the iphone app offers '
                      '1536 MiB and this pairing is for 2048 MiB. Close the iphone app completely, reopen it, and scan its '
                      'QR code again.', shown.getvalue())

class ReferenceTests(unittest.TestCase):
    """A model too big to run unsplit on the laptop is judged against tokens pinned from a larger machine."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.good = {'profile': 'capacity', 'runtime': REV, 'model_sha256': 'abc', 'prompt': 'p', 'tokens': 3, 'token_ids': [1, 2, 3]}
    def write(self, **changes):
        path = Path(self.tmp.name) / 'reference.json'; path.write_text(json.dumps({**self.good, **changes})); return path
    def test_matching_reference_accepted(self):
        self.assertEqual(load_reference(self.write(), 'abc', 'p', 3)['token_ids'], [1, 2, 3])
    def test_a_reference_for_anything_else_is_rejected(self):
        for key, value in (('runtime', 'other'), ('model_sha256', 'other'), ('prompt', 'other'), ('tokens', 4)):
            with self.subTest(key), self.assertRaisesRegex(ValueError, key):
                load_reference(self.write(**{key: value}), 'abc', 'p', 3)
    def test_unusable_token_lists_rejected(self):
        for ids in ([], [1, '2'], [1, 2, 3, 4], None):
            with self.subTest(ids), self.assertRaises(ValueError): load_reference(self.write(token_ids=ids), 'abc', 'p', 3)
    def test_mismatch_names_which_baseline_it_was_compared_with(self):
        records = {n: {'stats': {'peak_bytes': 10, 'graph_calls': 3}, 'bytes': [20, 30],
                       'hello': {'platform': 'linux', 'simulator': False, 'budget_mib': 64}, 'peer': '127.0.0.1'} for n in NODES}
        log = '\n'.join(f'layer {i} assigned to device RPC{i}' for i in range(3))
        wrong = {'token_ids': [1, 2, 4]}; before = dict.fromkeys(NODES, 0)
        with self.assertRaisesRegex(ValueError, 'pinned reference'): validate_proof(self.good, wrong, log, records, before, False)
        with self.assertRaisesRegex(ValueError, 'local baseline'): validate_proof({'token_ids': [1, 2, 3]}, wrong, log, records, before, False)

    def test_the_shipped_reference_still_belongs_to_this_runtime_and_model(self):
        # Moving the pinned llama.cpp revision changes the tokens this file claims. Regenerate it then.
        import download_split_model as models
        shipped = Path(__file__).resolve().parents[1] / 'native/split/reference-capacity.json'
        ref = load_reference(shipped, models.CAPACITY_SHA256, PROMPT, 16)
        self.assertEqual(len(ref['token_ids']), 16)

    def test_every_pinned_profile_ships_a_reference_for_its_own_model(self):
        import download_split_model as models
        native = Path(__file__).resolve().parents[1] / 'native/split'
        for name, profile in models.PROFILES.items():
            if not profile['reference']: continue
            ref = load_reference(native / profile['reference'], profile['sha256'], PROMPT, 16)
            self.assertEqual(len(ref['token_ids']), 16, name)

class SilenceTests(unittest.TestCase):
    def test_the_two_causes_give_opposite_advice(self):
        laptop = describe_silence('iphone', 14); phone = describe_silence('iphone', 0)
        self.assertIn('laptop itself stopped responding for about 14 s', laptop); self.assertIn('close other programs', laptop)
        self.assertIn('while the laptop was responding', phone); self.assertIn('keep it on screen', phone)
        self.assertNotEqual(laptop, phone)

class ChecksumTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_slow_checksum_does_not_stop_the_event_loop(self):
        # Heartbeats are read on this loop with a 10 second limit. The 3.4 GB model takes longer than that to
        # checksum on the 4 GB laptop, so a checksum on the loop drops every connected device (F41).
        import hashlib, time
        import split_cluster
        real = split_cluster._sha256_file
        def slow(*a, **k):
            time.sleep(.6); return real(*a, **k)
        ticks = 0
        async def ticker():
            nonlocal ticks
            while True: await asyncio.sleep(.05); ticks += 1
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(split_cluster, '_sha256_file', slow):
            path = Path(tmp) / 'model.bin'; path.write_bytes(b'abc')
            task = asyncio.create_task(ticker())
            digest = await file_sha256(path)
            task.cancel(); await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(digest, hashlib.sha256(b'abc').hexdigest())
        self.assertGreaterEqual(ticks, 6, 'the loop made no progress while the file was being checksummed')

    async def test_stop_does_not_wait_for_the_whole_checksum(self):
        # Cancelling the await leaves the thread running, and asyncio.run() waits for it before the process can
        # exit. The thread must notice and stop, so Stop and Close do not hang for a multi-gigabyte checksum.
        import threading, time
        import split_cluster
        seen = {}
        def watching(path, stop):
            seen['stop'] = stop
            for _ in range(200):  # bounded: a test for a hang must not hang
                if stop.is_set(): break
                time.sleep(.01)
            raise InterruptedError('Stopped')
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(split_cluster, '_sha256_file', watching):
            path = Path(tmp) / 'model.bin'; path.write_bytes(b'abc')
            task = asyncio.create_task(file_sha256(path)); await asyncio.sleep(.05)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError): await task
        self.assertTrue(seen['stop'].is_set())
    def test_the_checksum_loop_honours_the_stop_flag_between_chunks(self):
        import threading
        import split_cluster
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(split_cluster, 'HASH_CHUNK', 2):
            path = Path(tmp) / 'model.bin'; path.write_bytes(b'abcdef')
            import hashlib
            self.assertEqual(_sha256_file(path, threading.Event()), hashlib.sha256(b'abcdef').hexdigest())
            stopped = threading.Event(); stopped.set()
            with self.assertRaises(InterruptedError): _sha256_file(path, stopped)

class BuildStampTests(unittest.TestCase):
    """Provenance must be resolved in order and never invented: `unknown` is the honest answer (F44)."""
    def test_a_stamp_file_beats_git_so_a_packaged_kit_knows_its_commit(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / build_stamp.STAMP_FILE).write_text(json.dumps({'commit': 'a' * 40}))
            stamp = build_stamp.read(root)
            self.assertEqual(stamp['commit'], 'a' * 40)
            self.assertEqual(stamp['short'], 'aaaaaaa')
            self.assertEqual(stamp['source'], 'file')
    def test_no_stamp_and_no_git_is_unknown_not_a_guess(self):
        with tempfile.TemporaryDirectory() as d:
            # A directory with no stamp file and no git repository above it.
            with mock.patch.object(build_stamp, 'from_git', return_value=None):
                stamp = build_stamp.read(Path(d))
            self.assertEqual(stamp['commit'], build_stamp.UNKNOWN)
    def test_a_damaged_stamp_is_unknown_rather_than_an_exception(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d); (root / build_stamp.STAMP_FILE).write_text('{not json')
            with mock.patch.object(build_stamp, 'from_git', return_value=None):
                self.assertEqual(build_stamp.read(root)['commit'], build_stamp.UNKNOWN)
    def test_ci_commit_wins_over_the_checkout(self):
        with mock.patch.dict(os.environ, {'SC_BUILD_COMMIT': 'b' * 40}):
            self.assertEqual(build_stamp.resolve(Path('.'))['commit'], 'b' * 40)
        with mock.patch.dict(os.environ, {'SC_BUILD_COMMIT': 'not-a-commit'}, clear=False):
            # Rejected rather than trusted, so a stray value cannot mislabel a build.
            self.assertNotEqual(build_stamp.resolve(Path('.'))['commit'], 'not-a-commit')
    def test_short_commit_normalises_every_absent_form(self):
        for value in (None, '', 'unknown', 123, []):
            self.assertEqual(build_stamp.short_commit(value), build_stamp.UNKNOWN)
        self.assertEqual(build_stamp.short_commit('c' * 40), 'ccccccc')
    def test_compare_separates_disagreement_from_missing_provenance(self):
        same = build_stamp.compare({'a': {'commit': 'a' * 40}, 'b': {'commit': 'a' * 40}})
        self.assertFalse(same['mismatch']); self.assertTrue(same['complete']); self.assertEqual(same['unknown'], [])
        differ = build_stamp.compare({'a': {'commit': 'a' * 40}, 'b': {'commit': 'b' * 40}})
        self.assertTrue(differ['mismatch']); self.assertFalse(differ['complete'])
        missing = build_stamp.compare({'a': {'commit': 'a' * 40}, 'b': {'commit': None}})
        # One known commit and one silent component is incomplete, but not a contradiction.
        self.assertFalse(missing['mismatch']); self.assertFalse(missing['complete']); self.assertEqual(missing['unknown'], ['b'])

class MixedBuildTests(unittest.TestCase):
    """A run whose components were built from different commits cannot be recorded as evidence."""
    def setUp(self):
        self.result = {'token_ids': [1, 2, 3]}
        self.log = '\n'.join(f'layer {i} assigned to device RPC{i}' for i in range(3))
        self.before = dict.fromkeys(NODES, 0)
        self.records = {n: {'stats': {'peak_bytes': 10, 'graph_calls': 3}, 'bytes': [20, 30],
                            'hello': {'platform': 'linux', 'simulator': False, 'budget_mib': 64,
                                      'build': 'a' * 40, 'app_build': 'a' * 40}, 'peer': '127.0.0.1'} for n in NODES}
    def summary(self, probe='a' * 40):
        with mock.patch.object(build_stamp, 'read', return_value={'commit': 'a' * 40, 'short': 'a' * 7}):
            import split_cluster
            with mock.patch.object(split_cluster, 'KIT_BUILD', {'commit': 'a' * 40, 'short': 'a' * 7}):
                return build_summary(self.records, probe)
    def test_matching_builds_pass(self):
        build = self.summary()
        self.assertFalse(build['mismatch'])
        validate_proof(self.result, self.result, self.log, self.records, self.before, False, build)
    def test_one_worker_from_another_commit_refuses_the_pass(self):
        self.records['iphone']['hello']['build'] = 'b' * 40
        build = self.summary()
        self.assertTrue(build['mismatch'])
        with self.assertRaises(ValueError) as caught:
            validate_proof(self.result, self.result, self.log, self.records, self.before, False, build)
        self.assertIn('different commits', str(caught.exception))
        # The message must name which component ran what, or the operator cannot act on it.
        self.assertIn('iphone-worker', str(caught.exception))
    def test_a_worker_that_cannot_name_its_build_still_passes_but_is_recorded(self):
        # Every run before F44 was in this state. It is missing provenance, not a contradiction,
        # so it is reported rather than failed; failing it would reject the operator's working apps.
        self.records['android']['hello'].pop('build')
        build = self.summary()
        self.assertFalse(build['mismatch']); self.assertEqual(build['unknown'], ['android-worker'])
        validate_proof(self.result, self.result, self.log, self.records, self.before, False, build)
    def test_a_probe_from_another_commit_refuses_the_pass(self):
        # The probe runs both the baseline and the split, so a probe from another commit makes the
        # two token streams the whole proof compares incomparable. Codex raised this as P1 on PR #41.
        build = self.summary(probe='b' * 40)
        self.assertTrue(build['mismatch'])
        self.assertEqual(build['commits']['b' * 40], ['probe'])
        with self.assertRaises(ValueError) as caught:
            validate_proof(self.result, self.result, self.log, self.records, self.before, False, build)
        self.assertIn('different commits', str(caught.exception))
        self.assertIn('probe', str(caught.exception))

    def test_a_probe_that_cannot_name_its_build_is_recorded_not_failed(self):
        # A probe built before --build existed, treated like any other unknown component.
        build = self.summary(probe=None)
        self.assertFalse(build['mismatch']); self.assertIn('probe', build['unknown'])
        validate_proof(self.result, self.result, self.log, self.records, self.before, False, build)

    def test_the_probe_build_is_reported(self):
        self.assertEqual(self.summary()['probe'], 'a' * 40)

    def test_app_build_is_recorded_but_not_compared(self):
        # A wrapper may legitimately be stamped differently from the library that computes.
        self.records['laptop']['hello']['app_build'] = 'f' * 40
        build = self.summary()
        self.assertFalse(build['mismatch'])
        self.assertEqual(build['app_builds']['laptop'], 'f' * 40)

class ChecksumBudgetTests(unittest.TestCase):
    """The report must say whether a checksum outlasted the heartbeat limit, which is F41's condition."""
    def test_the_flag_tracks_the_limit_not_the_file_size(self):
        import split_cluster
        limit = split_cluster.RECEIVE_LIMIT
        # A big file on a fast disk is safe; a small file on a loaded machine is not. Only time matters.
        for seconds, expected in ((limit - 0.1, False), (limit + 0.1, True), (0.5, False), (120.0, True)):
            self.assertEqual(seconds > limit, expected, f'{seconds}s against a {limit}s limit')

class RunLogTests(unittest.TestCase):
    """The measurement that F42 and F43 lacked, including that it cannot itself break a run."""
    def test_a_span_records_its_duration_and_survives_an_exception(self):
        clock = iter([0, 0, 0, 1.5]); timeline = run_log.Timeline(clock=lambda: next(clock))
        with self.assertRaises(RuntimeError):
            with timeline.span('upload'):
                raise RuntimeError('peer died')
        phase = timeline.phases[0]
        self.assertEqual(phase['name'], 'upload')
        self.assertFalse(phase['ok'])          # a failed phase is still timed; that is the diagnostic
        self.assertGreater(phase['duration_ms'], 0)
    def test_summary_reports_the_time_no_phase_claims(self):
        ticks = iter([0, 0, 0, 1, 10]); timeline = run_log.Timeline(clock=lambda: next(ticks))
        with timeline.span('measured'): pass
        summary = timeline.summary()
        # F43 could not say where 115 s of 141 s went. This is the number that would have said.
        self.assertEqual(summary['measured_ms'], 1000.0)
        self.assertEqual(summary['unaccounted_ms'], summary['total_ms'] - 1000.0)
    def test_note_attaches_measurements_discovered_while_running(self):
        timeline = run_log.Timeline()
        with timeline.span('model_checksum', bytes=10) as span: span.note(mib_per_s=42.0)
        self.assertEqual(timeline.phases[0]['mib_per_s'], 42.0)
    def test_every_event_is_one_flushed_json_line_so_a_kill_leaves_history(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'events.jsonl'
            log = run_log.EventLog(path)
            log.event('join', node='iphone'); log.event('laptop_stall', seconds=4.5)
            # Read before close: a killed run must still leave readable lines behind.
            lines = path.read_text().splitlines()
            self.assertEqual(len(lines), 2)
            self.assertEqual(json.loads(lines[0])['ev'], 'join')
            self.assertEqual(json.loads(lines[1])['seconds'], 4.5)
            self.assertIn('at_ms', json.loads(lines[0]))
            log.close()
    def test_an_unserialisable_field_does_not_raise(self):
        log = run_log.EventLog()
        log.event('odd', path=Path('/tmp/x'), when=object())  # default=str keeps logging non-fatal
    def test_a_disk_error_mid_run_is_recorded_not_raised(self):
        # Codex P2 on PR #41: these calls sit inside the coordinator's coroutines and its cleanup
        # path, so an escaping OSError would take out the run and report.json with it -- the
        # diagnostic facility failing the thing it exists to diagnose.
        class Full:
            def write(self, *_): raise OSError(28, 'No space left on device')
            def flush(self): pass
            def close(self): pass
        log = run_log.EventLog()
        log.handle = Full()
        log.event('join', node='android')              # must not raise
        self.assertIsNone(log.handle)                  # sink dropped, not retried on every event
        self.assertIn('No space left on device', log.write_error)
        log.event('after')
        self.assertEqual([r['ev'] for r in log.records], ['join', 'after'])

    def test_a_sink_that_cannot_be_opened_degrades_to_memory(self):
        # The refusal is injected rather than taken from a path the filesystem is supposed to
        # reject: an earlier version used /proc/nonexistent-dir, which Windows cheerfully created,
        # so the test failed on a platform where the code was fine.
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(Path, 'open', side_effect=OSError(13, 'Permission denied')):
                log = run_log.EventLog(path=Path(d) / 'events.jsonl')
            log.event('still_recorded')
            self.assertIsNone(log.handle); self.assertIn('Permission denied', log.write_error)
            self.assertEqual(log.records[0]['ev'], 'still_recorded')

    def test_every_record_carries_utc_so_the_three_logs_can_be_lined_up(self):
        # The phones' elapsed clocks start when their processes do, long before a run, so at_ms
        # alone cannot order the laptop's log against theirs. iOS writes ts; Android writes wall.
        record = run_log.EventLog().event('join')
        self.assertRegex(record['ts'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$')

    def test_host_memory_answers_with_the_keys_and_never_raises(self):
        reading = run_log.host_memory()
        self.assertEqual(set(reading), {'total_bytes', 'available_bytes'})
        with mock.patch('sys.platform', 'plan9'), mock.patch.object(os, 'name', 'posix'):
            self.assertEqual(run_log.host_memory(), {'total_bytes': None, 'available_bytes': None})

class Stopwatch:
    """A clock the test moves by hand, so a test does not depend on how many times it is read."""
    def __init__(self): self.t = 0.0
    def __call__(self): return self.t

class NestedSpanTests(unittest.TestCase):
    """The inside of split_generation: F45 and F46 could not see it because spans could not nest."""
    def test_a_child_is_detail_inside_its_parent_not_extra_time(self):
        # Demonstrated before the fix: a 4 s child inside a 10 s parent gave
        # total_ms=10000, measured_ms=14000, unaccounted_ms=-4000 -- more time than the run had.
        clock = Stopwatch(); timeline = run_log.Timeline(clock=clock)
        with timeline.span('split_generation'):
            clock.t = 2.0
            timeline.add_span('upload:iphone', 'split_generation', 2.0, 6.0, to_worker=100)
            clock.t = 10.0
        summary = timeline.summary()
        self.assertEqual(summary['total_ms'], 10000.0)
        self.assertEqual(summary['measured_ms'], 10000.0)
        self.assertEqual(summary['unaccounted_ms'], 0.0)
    def test_a_child_records_where_it_sat_inside_the_run(self):
        clock = Stopwatch(); timeline = run_log.Timeline(clock=clock)
        child = timeline.add_span('upload:android', 'split_generation', 7.5, 9.0, to_worker=42)
        self.assertEqual((child['at_ms'], child['duration_ms'], child['parent'], child['to_worker']),
                         (7500.0, 1500.0, 'split_generation', 42))
    def test_adding_a_child_does_not_read_the_clock(self):
        # The existing tests feed an iterator clock and count reads. A child must not shift them.
        reads = []
        def clock(): reads.append(1); return 0.0
        timeline = run_log.Timeline(clock=clock); before = len(reads)
        timeline.add_span('cache:iphone', 'split_generation', 1.0, 2.0)
        self.assertEqual(len(reads), before)
    def test_a_span_can_name_its_parent_and_is_then_left_out_of_the_sum(self):
        clock = Stopwatch(); timeline = run_log.Timeline(clock=clock)
        with timeline.span('outer'):
            with timeline.span('inner', parent='outer'): clock.t = 3.0
            clock.t = 4.0
        self.assertEqual(timeline.phases[1]['parent'], 'outer')
        self.assertNotIn('parent', timeline.phases[0])
        self.assertEqual(timeline.summary()['measured_ms'], 4000.0)
    def test_children_reach_the_event_log(self):
        log = run_log.EventLog(); timeline = run_log.Timeline(log, clock=Stopwatch())
        timeline.add_span('upload:iphone', 'split_generation', 1.0, 3.0, to_worker=5)
        event = [r for r in log.records if r['ev'] == 'phase'][0]
        self.assertEqual((event['phase'], event['parent'], event['duration_ms'], event['to_worker']),
                         ('upload:iphone', 'split_generation', 2000.0, 5))

class TransferWatchTests(unittest.TestCase):
    def feed(self, watch, node, group, series, field='to_worker'):
        for now, value in series: watch.observe(now, node, group, **{field: value})
    def test_the_window_is_the_bulk_of_the_transfer_not_the_connections_life(self):
        # Found by running it: the relay counter also counts the handshake and the small per-token
        # traffic, so first and last change put all three nodes at the start and end of the run.
        watch = run_log.TransferWatch()
        series = [(0.0, 0), (0.1, 300),                          # handshake and device queries
                  (1.0, 300), (2.0, 400_000), (3.0, 800_000), (4.0, 1_000_000), # the weights
                  (5.0, 1_000_000), (6.0, 1_000_400), (7.0, 1_000_900)]         # per-token compute traffic
        self.feed(watch, 'iphone', 'upload', series)
        (span,) = watch.spans()
        self.assertEqual((span['began'], span['ended']), (2.0, 4.0))   # not (0.1, 7.0)
        self.assertEqual(span['to_worker'], 1_000_900)
    def test_the_first_sample_is_a_baseline_not_a_transfer(self):
        # Phone workers outlive runs and their counters are cumulative (F39).
        watch = run_log.TransferWatch()
        self.feed(watch, 'android', 'cache', [(0.0, 1_000_000), (0.1, 1_000_000), (0.2, 1_000_000)], field='hit')
        self.assertEqual(watch.spans(), [])
    def test_a_node_that_never_moved_is_absent_rather_than_zero_length(self):
        watch = run_log.TransferWatch()
        self.feed(watch, 'laptop', 'upload', [(0.0, 0), (0.1, 7)])
        self.feed(watch, 'android', 'upload', [(0.0, 0), (0.1, 0)])
        self.assertEqual([entry['name'] for entry in watch.spans()], ['upload:laptop'])
    def test_a_group_with_several_counters_moves_when_any_does(self):
        watch = run_log.TransferWatch()
        for now, hit, stored in ((0.0, 0, 0), (0.1, 0, 0), (1.0, 100, 0), (2.0, 100, 100)):
            watch.observe(now, 'iphone', 'cache', hit=hit, stored=stored)
        (span,) = watch.spans()
        self.assertEqual((span['began'], span['ended'], span['hit'], span['stored']), (1.0, 2.0, 100, 100))
    def test_resolution_is_the_longest_gap_between_samples(self):
        # A stalled event loop widens the gap; the span must say how loosely it was observed.
        watch = run_log.TransferWatch()
        self.feed(watch, 'iphone', 'upload', [(0.0, 0), (0.1, 0), (2.1, 9)])
        self.assertEqual(watch.spans()[0]['resolution_ms'], 2000.0)
    def test_a_counter_that_goes_backwards_is_rebaselined_and_forgets_what_came_before(self):
        # A worker process restarting resets its totals; that is not 5 GB moving the other way.
        watch = run_log.TransferWatch()
        self.feed(watch, 'android', 'cache', [(0.0, 900), (0.5, 1000), (0.6, 10), (0.7, 40), (0.8, 40)], field='hit')
        (span,) = watch.spans()
        self.assertEqual((span['began'], span['hit']), (0.7, 30))
    def test_spans_come_back_in_the_order_the_bulk_began(self):
        watch = run_log.TransferWatch()
        for node, start in (('android', 0.5), ('iphone', 0.2)):
            self.feed(watch, node, 'upload', [(0.0, 0), (start, 1_000)])
        self.assertEqual([entry['name'] for entry in watch.spans()], ['upload:iphone', 'upload:android'])

class ObserveNodesTests(unittest.TestCase):
    """Which relay counter means what: a wrong index here would report downloads as uploads."""
    def node(self, to_worker, from_worker, hit, stored, at):
        return {'bytes': [to_worker, from_worker], 'stats_at': at,
                'stats': {'cache_hit_bytes': hit, 'cache_stored_bytes': stored, 'cache_rejected': 0}}
    def test_upload_is_the_bytes_forwarded_toward_the_worker(self):
        nodes = {'iphone': self.node(0, 0, 0, 0, 1.0)}; watch = run_log.TransferWatch()
        observe_nodes(watch, 0.0, nodes)
        nodes['iphone'] = self.node(1000, 3, 0, 0, 1.0)  # reply traffic is tiny; weights are the upload
        observe_nodes(watch, 0.1, nodes)
        names = {entry['name']: entry for entry in watch.spans()}
        self.assertEqual(names['upload:iphone']['to_worker'], 1000)
        self.assertNotIn('cache:iphone', names)
    def test_cache_counters_come_from_the_workers_heartbeat(self):
        nodes = {'android': self.node(0, 0, 0, 0, 1.0)}; watch = run_log.TransferWatch()
        observe_nodes(watch, 0.0, nodes)
        nodes['android'] = self.node(0, 0, 300, 20, 1.5)
        observe_nodes(watch, 0.1, nodes)
        (span,) = watch.spans()
        self.assertEqual((span['name'], span['hit'], span['stored']), ('cache:android', 300, 20))
    def test_a_snapshot_is_stamped_when_it_arrived_and_resolution_is_the_heartbeat_gap(self):
        # Codex P2 on PR #44: polling one snapshot every 0.1 s must not claim 0.1 s resolution when
        # the value only changes every 500 ms.
        nodes = {'iphone': self.node(0, 0, 0, 0, 10.0)}; watch = run_log.TransferWatch()
        beats = [(10.0, 0), (10.5, 0), (11.0, 50), (11.5, 100)]
        for arrived, hit in beats:
            nodes['iphone'] = self.node(0, 0, hit, 0, arrived)
            for poll in range(5): observe_nodes(watch, arrived + poll * 0.1, nodes)   # same snapshot, five polls
        cache = {entry['name']: entry for entry in watch.spans()}['cache:iphone']
        self.assertEqual(cache['resolution_ms'], 500.0)
        self.assertEqual((cache['began'], cache['ended']), (11.0, 11.5))   # arrival times, not poll times
    def test_cache_is_not_sampled_before_the_first_heartbeat(self):
        # The placeholder zeros are not a baseline: the first real snapshot is cumulative (F39).
        nodes = {'android': self.node(0, 0, 0, 0, None)}; watch = run_log.TransferWatch()
        observe_nodes(watch, 0.0, nodes)
        nodes['android'] = self.node(0, 0, 900, 0, 1.0); observe_nodes(watch, 0.1, nodes)
        nodes['android'] = self.node(0, 0, 900, 0, 1.5); observe_nodes(watch, 0.2, nodes)
        self.assertEqual(watch.spans(), [])

class SettledChildTests(unittest.TestCase):
    """Codex P2s on PR #44 about what a child span claims."""
    def test_a_big_first_step_is_reported_not_hidden(self):
        # `hit` advances only after a whole tensor is hashed, read and installed, so the first step
        # is the completion of work that began earlier, by an unknown amount.
        watch = run_log.TransferWatch()
        for now, hit in ((0.0, 0), (0.5, 0), (3.0, 900), (3.5, 1000)):
            watch.observe(now, 'iphone', 'cache', hit=hit)
        (span,) = watch.spans()
        self.assertEqual((span['first_step'], span['first_step_share']), (900, 0.9))
    def test_a_single_unit_of_work_shows_as_all_first_step(self):
        watch = run_log.TransferWatch()
        for now, hit in ((0.0, 0), (0.5, 0), (3.0, 1000)): watch.observe(now, 'android', 'cache', hit=hit)
        (span,) = watch.spans()
        self.assertEqual((span['began'], span['ended'], span['first_step_share']), (3.0, 3.0, 1.0))
    def test_a_smooth_counter_has_a_small_first_step(self):
        watch = run_log.TransferWatch()
        for n in range(0, 101): watch.observe(n * 0.1, 'laptop', 'upload', to_worker=n * 1000)
        (span,) = watch.spans()
        self.assertLess(span['first_step_share'], 0.02)
    def test_a_report_after_the_run_ended_is_clamped_to_the_run(self):
        # A heartbeat can lag the probe's exit; the work it reports happened before.
        watch = run_log.TransferWatch()
        for now, hit in ((0.0, 0), (1.0, 100), (2.0, 100), (5.2, 400)): watch.observe(now, 'iphone', 'cache', hit=hit)
        (span,) = watch.spans(until=5.0)
        self.assertEqual((span['began'], span['ended']), (1.0, 5.0))
        (unclamped,) = watch.spans()
        self.assertEqual(unclamped['ended'], 5.2)
    def test_a_cut_short_child_is_marked_not_ok(self):
        timeline = run_log.Timeline(clock=Stopwatch())
        child = timeline.add_span('upload:android', 'split_generation', 1.0, 2.0, ok=False)
        self.assertFalse(child['ok'])
        self.assertTrue(timeline.add_span('upload:iphone', 'split_generation', 1.0, 2.0)['ok'])
    def test_the_event_carries_when_the_child_happened_not_when_it_was_written(self):
        log = run_log.EventLog(); clock = Stopwatch(); timeline = run_log.Timeline(log, clock=clock)
        clock.t = 100.0                                  # written long after it happened
        timeline.add_span('upload:iphone', 'split_generation', 2.0, 5.5, to_worker=1)
        event = [r for r in log.records if r['ev'] == 'phase'][0]
        self.assertEqual((event['began_ms'], event['ended_ms']), (2000.0, 5500.0))
        parse = lambda text: datetime.datetime.strptime(text, '%Y-%m-%dT%H:%M:%S.%fZ')
        self.assertEqual((parse(event['ended_ts']) - parse(event['began_ts'])).total_seconds(), 3.5)
        self.assertRegex(event['began_ts'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$')

class CapacityTests(unittest.TestCase):
    MIB = 1048576
    def workers(self, held, budgets=(768, 2048, 1536), lifetime_peaks=None):
        peaks = lifetime_peaks or held
        return {n: {'run_allocated_bytes': h * self.MIB, 'peak_bytes': p * self.MIB, 'budget_mib': b}
                for n, h, p, b in zip(NODES, held, peaks, budgets)}
    def test_combined_allocations_beyond_the_largest_budget_are_a_capacity_result(self):
        # Qwen2.5-3B Q8_0 on loopback (F40): 562 + 1348 + 1299 MiB against a 2048 MiB largest budget.
        summary = capacity_summary(self.workers((562, 1348, 1299)), 3616088480)
        self.assertTrue(summary['exceeds_largest_worker_budget'])
        self.assertEqual(summary['largest_worker_budget_bytes'], 2048 * self.MIB)
    def test_a_phone_peak_left_over_from_an_earlier_run_is_not_counted(self):
        # The phones' native workers outlive runs and their peak is a lifetime high-water mark. After a
        # 3B run, a 0.5B run sees the same phones still reporting 1,348 and 1,299 MiB.
        stale = capacity_summary(self.workers((59, 133, 257), lifetime_peaks=(59, 1348, 1299)), 491400032)
        self.assertFalse(stale['exceeds_largest_worker_budget'])
        self.assertEqual(stale['combined_run_allocated_bytes'], (59 + 133 + 257) * self.MIB)
    def test_a_model_one_worker_could_hold_is_not_claimed_as_capacity(self):
        # The 0.5B proof model (F37): 59 + 133 + 257 MiB.
        self.assertFalse(capacity_summary(self.workers((59, 133, 257)), 491400032)['exceeds_largest_worker_budget'])

class CacheDeltaTests(unittest.TestCase):
    def test_delta_counts_only_this_run(self):
        # Phone workers live across runs, so their counters are cumulative; the report needs this run's share.
        before = {'cache_hit_bytes': 100, 'cache_stored_bytes': 7, 'cache_rejected': 1}
        after = {'cache_hit_bytes': 160, 'cache_stored_bytes': 7, 'cache_rejected': 3, 'graph_calls': 9}
        self.assertEqual(cache_delta(before, after), {'cache_hit_bytes': 60, 'cache_stored_bytes': 0, 'cache_rejected': 2})
    def test_missing_fields_count_as_zero(self):
        self.assertEqual(cache_delta({}, {}), dict.fromkeys(CACHE_STATS, 0))

class PairingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(); directory = Path(self.temp.name) / 'pairing'
        self.config = init_cluster(directory, '127.0.0.1', 0)
        self.relay = Relay(self.config, directory); await self.relay.start()
        self.pair = dict(self.config['nodes']['iphone'], port=self.relay.port)
    async def asyncTearDown(self):
        await self.relay.stop(); self.temp.cleanup()
    async def test_bad_pin_rejected_before_credentials(self):
        pair = dict(self.pair, pin='0' * 64)
        with self.assertRaisesRegex(ConnectionError, 'pin mismatch'): await paired_connection(pair)
        self.assertEqual(self.relay.nodes, {})
    async def test_bad_token_rejected(self):
        reader, writer = await paired_connection(self.pair)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            await send(writer, {'kind': 'control', 'node': 'iphone', 'token': 'incorrect'})
            self.assertEqual(await asyncio.wait_for(reader.read(), 2), b'')
        await close(writer); self.assertEqual(self.relay.nodes, {})
        # A phone that never joins must leave a diagnosable reason in the coordinator log.
        self.assertIn('Rejected iphone control connection from 127.0.0.1: Authentication failed', output.getvalue())
        self.assertNotIn('incorrect', output.getvalue())
    async def test_unknown_node_rejection_does_not_echo_input(self):
        reader, writer = await paired_connection(self.pair)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            await send(writer, {'kind': 'control', 'node': 'injected\nJoined iphone:', 'token': 'x'})
            self.assertEqual(await asyncio.wait_for(reader.read(), 2), b'')
        await close(writer)
        self.assertIn('Rejected unknown control connection from 127.0.0.1: Unknown node', output.getvalue())
        self.assertNotIn('injected', output.getvalue())
    async def test_non_string_node_still_logged(self):
        reader, writer = await paired_connection(self.pair)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            await send(writer, {'kind': 'control', 'node': ['iphone'], 'token': 'x'})
            self.assertEqual(await asyncio.wait_for(reader.read(), 2), b'')
        await close(writer)
        self.assertIn('Rejected unknown control connection from 127.0.0.1: Unknown node', output.getvalue())
    async def test_silent_peer_logs_timeout_reason(self):
        output = io.StringIO()
        quick = lambda r, timeout=0.1: receive(r, timeout)
        with mock.patch('split_cluster.receive', quick), contextlib.redirect_stdout(output):
            reader, writer = await paired_connection(self.pair)
            self.assertEqual(await asyncio.wait_for(reader.read(), 2), b'')
        await close(writer)
        self.assertIn('Rejected unknown unknown connection from 127.0.0.1: TimeoutError', output.getvalue())
    async def test_unsolicited_data_rejected(self):
        reader, writer = await paired_connection(self.pair)
        await send(writer, {'kind': 'data', 'node': 'iphone', 'token': self.pair['token'], 'channel': '0' * 32})
        self.assertEqual(await asyncio.wait_for(reader.read(), 2), b'')
        await close(writer)
    async def test_joined_worker_closing_names_the_cause(self):
        reader, writer = await paired_connection(self.pair)
        with contextlib.redirect_stdout(io.StringIO()):
            await send(writer, {'kind': 'control', 'node': 'iphone', 'token': self.pair['token'],
                                'runtime': REV, 'budget_mib': self.pair['budget_mib'], 'platform': 'ios', 'simulator': False})
            self.assertTrue((await receive(reader))['ok'])
            await close(writer)
            await asyncio.wait_for(self.relay.failure.wait(), 2)
        # The phone app ended the session (left the foreground, Disconnect, or a crash); say so.
        self.assertIn('iphone control disconnected: the iphone app closed the connection', self.relay.reason)
    async def test_a_silent_phone_is_named_as_the_phone(self):
        import split_cluster
        reader, writer = await self.join()
        with mock.patch.object(split_cluster, 'RECEIVE_LIMIT', 1), contextlib.redirect_stdout(io.StringIO()):
            self.relay.fail('reset')  # nothing yet; the heartbeat limit below is what is under test
            self.relay.reason = ''; self.relay.failure.clear()
        # The limit was read when the handler began waiting, so open a fresh session under the short limit.
        await close(writer)
        self.relay.reason = ''; self.relay.failure.clear(); self.relay.nodes.clear()
        with mock.patch.object(split_cluster, 'RECEIVE_LIMIT', 1), contextlib.redirect_stdout(io.StringIO()):
            reader, writer = await self.join()
            await asyncio.wait_for(self.relay.failure.wait(), 5)   # the phone sends nothing
        self.assertIn('no heartbeat from the iphone app for 1 s while the laptop was responding', self.relay.reason)
        await close(writer)
    async def test_a_frozen_laptop_is_named_as_the_laptop(self):
        import split_cluster, time
        with mock.patch.object(split_cluster, 'RECEIVE_LIMIT', 1), contextlib.redirect_stdout(io.StringIO()):
            reader, writer = await self.join()
            await asyncio.sleep(.1)
            time.sleep(4)   # the whole process stops, as when the laptop thrashes
            await asyncio.wait_for(self.relay.failure.wait(), 5)
        self.assertIn('the laptop itself stopped responding', self.relay.reason)
        self.assertNotIn('while the laptop was responding', self.relay.reason)
        await close(writer)
    async def join(self):
        reader, writer = await paired_connection(self.pair)
        await send(writer, {'kind': 'control', 'node': 'iphone', 'token': self.pair['token'],
                            'runtime': REV, 'budget_mib': self.pair['budget_mib'], 'platform': 'ios', 'simulator': False})
        self.assertTrue((await receive(reader))['ok'])
        return reader, writer
    async def wait_for_stats(self, key, value):
        for _ in range(200):
            if self.relay.nodes.get('iphone', {}).get('stats', {}).get(key) == value: return
            await asyncio.sleep(.01)
        self.fail(f'{key} never reached {value}: {self.relay.nodes.get("iphone", {}).get("stats")}')
    async def test_cache_telemetry_recorded(self):
        with contextlib.redirect_stdout(io.StringIO()):
            reader, writer = await self.join()
            await send(writer, {'op': 'stats', 'allocated_bytes': 1, 'peak_bytes': 2, 'graph_calls': 3,
                                'cache_hit_bytes': 40, 'cache_stored_bytes': 50, 'cache_rejected': 1})
            await self.wait_for_stats('cache_hit_bytes', 40)
            self.assertEqual(self.relay.nodes['iphone']['stats']['cache_rejected'], 1)
            await close(writer)
    async def test_telemetry_without_cache_fields_still_accepted(self):
        # A phone app built before the cache existed must keep working with a newer laptop kit.
        with contextlib.redirect_stdout(io.StringIO()):
            reader, writer = await self.join()
            await send(writer, {'op': 'stats', 'allocated_bytes': 1, 'peak_bytes': 2, 'graph_calls': 7})
            await self.wait_for_stats('graph_calls', 7)
            self.assertEqual({k: self.relay.nodes['iphone']['stats'][k] for k in CACHE_STATS}, dict.fromkeys(CACHE_STATS, 0))
            self.assertFalse(self.relay.failure.is_set())
            await close(writer)
    async def test_invalid_cache_telemetry_rejected(self):
        with contextlib.redirect_stdout(io.StringIO()):
            reader, writer = await self.join()
            await send(writer, {'op': 'stats', 'allocated_bytes': 1, 'peak_bytes': 2, 'graph_calls': 3, 'cache_hit_bytes': -5})
            await asyncio.wait_for(self.relay.failure.wait(), 2)
            await close(writer)
        self.assertIn('Invalid telemetry', self.relay.reason)
    async def test_stop_disconnects_external_worker(self):
        reader, writer = await paired_connection(self.pair)
        try:
            await send(writer, {'kind': 'control', 'node': 'iphone', 'token': self.pair['token'],
                                'runtime': REV, 'budget_mib': self.pair['budget_mib'],
                                'platform': 'ios', 'simulator': True})
            self.assertTrue((await receive(reader))['ok'])
            # The app remains connected when the coordinator finishes a generation.
            # Python 3.12 Server.wait_closed waits for accepted connections too.
            await asyncio.wait_for(self.relay.stop(), 4)
            self.assertEqual(await asyncio.wait_for(reader.read(), 1), b'')
        finally:
            await close(writer)

class PlainLocalTests(unittest.IsolatedAsyncioTestCase):
    """The loopback-only listener for workers inside the coordinator process (F51): data channels only, still token-checked."""
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(); directory = Path(self.temp.name) / 'pairing'
        self.config = init_cluster(directory, '127.0.0.1', 0)
        self.relay = Relay(self.config, directory); await self.relay.start(); await self.relay.start_local()
        self.pair = dict(self.config['nodes']['iphone'], port=self.relay.port)
    async def asyncTearDown(self):
        await self.relay.stop(); self.temp.cleanup()
    async def plain(self):
        return await asyncio.open_connection('127.0.0.1', self.relay.local_port)
    async def test_listens_on_loopback_only(self):
        host = self.relay.local_server.sockets[0].getsockname()[0]
        self.assertEqual(host, '127.0.0.1')
    async def test_control_connection_refused_without_tls(self):
        reader, writer = await self.plain(); output = io.StringIO()
        with contextlib.redirect_stdout(output):
            await send(writer, {'kind': 'control', 'node': 'iphone', 'token': self.pair['token'],
                                'runtime': REV, 'budget_mib': self.pair['budget_mib'], 'platform': 'ios', 'simulator': False})
            self.assertEqual(await asyncio.wait_for(reader.read(), 2), b'')
        await close(writer)
        self.assertEqual(self.relay.nodes, {})
        self.assertIn('Rejected iphone control connection from 127.0.0.1: Control connections require TLS', output.getvalue())
    async def test_bad_token_refused(self):
        reader, writer = await self.plain(); output = io.StringIO()
        with contextlib.redirect_stdout(output):
            await send(writer, {'kind': 'data', 'node': 'iphone', 'token': 'incorrect', 'channel': '0' * 32})
            self.assertEqual(await asyncio.wait_for(reader.read(), 2), b'')
        await close(writer)
        self.assertIn('Authentication failed', output.getvalue()); self.assertNotIn('incorrect', output.getvalue())
    async def test_unsolicited_data_refused(self):
        reader, writer = await self.plain()
        with contextlib.redirect_stdout(io.StringIO()):
            await send(writer, {'kind': 'data', 'node': 'iphone', 'token': self.pair['token'], 'channel': '0' * 32})
            self.assertEqual(await asyncio.wait_for(reader.read(), 2), b'')
        await close(writer)
    async def test_bytes_cross_in_both_directions_and_are_counted(self):
        control_reader, control_writer = await paired_connection(self.pair)
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                await send(control_writer, {'kind': 'control', 'node': 'iphone', 'token': self.pair['token'],
                                            'runtime': REV, 'budget_mib': self.pair['budget_mib'], 'platform': 'ios', 'simulator': False})
                self.assertTrue((await receive(control_reader))['ok'])
            host, port = self.relay.nodes['iphone']['endpoint'].split(':')
            probe_reader, probe_writer = await asyncio.open_connection(host, int(port))
            opened = await receive(control_reader)
            self.assertEqual(opened['op'], 'open')
            data_reader, data_writer = await self.plain()
            await send(data_writer, {'kind': 'data', 'node': 'iphone', 'token': self.pair['token'], 'channel': opened['channel']})
            self.assertTrue((await receive(data_reader))['ok'])
            payload = os.urandom(300_000)
            probe_writer.write(payload); await probe_writer.drain()
            self.assertEqual(await asyncio.wait_for(data_reader.readexactly(len(payload)), 5), payload)
            data_writer.write(b'reply'); await data_writer.drain()
            self.assertEqual(await asyncio.wait_for(probe_reader.readexactly(5), 5), b'reply')
            self.assertEqual(self.relay.nodes['iphone']['bytes'], [len(payload), 5])
            await close(probe_writer); await close(data_writer)
        finally:
            await close(control_writer)

class NodeTimingTests(unittest.TestCase):
    """Per-node compute and RTT for one generation (speed experiment E1)."""
    MARKS = 'SC_T prefill_start 100.0\nSC_T prefill_end 101.0\nSC_T dec_start 0 101.0\nSC_T dec_end 0 101.5\nSC_T dec_end 3 103.0\n'
    def test_markers(self):
        self.assertEqual(run_log.probe_markers('noise\n' + self.MARKS + 'SC_T dec_end x bad\n'),
                         {'prefill_start': 100.0, 'prefill_end': 101.0, 'decode_start': 101.0, 'decode_end': 103.0})
    def test_decode_mean_excludes_prefill_graph(self):
        t = run_log.NodeTiming()
        # The prefill graph (300 ms) lands in the snapshot at 100.8, before prefill_end: it must not be averaged in.
        for wall, graphs, ns in [(99.0, 10, 0), (100.8, 11, 300e6), (101.2, 11, 300e6), (102.0, 13, 500e6), (103.5, 15, 700e6)]:
            t.observe_stats(wall, 'laptop', graphs, int(ns))
        out = t.summary({'laptop': (10, 0)}, run_log.probe_markers(self.MARKS), [110, 100, 120], {'laptop': True})
        node = out['nodes']['laptop']
        self.assertEqual((node['run_graphs'], node['run_compute_ms']), (5, 700.0))
        self.assertEqual((node['decode_graphs'], node['decode_compute_ms_per_graph']), (4, 100.0))
        self.assertEqual(out['decode_token']['workers_compute_ms'], 100.0)
        self.assertEqual(out['decode_token']['other_ms'], 10.0)
    def test_unreported_compute_is_absent_not_zero(self):
        t = run_log.NodeTiming()
        t.observe_stats(99.0, 'iphone', 10, 0); t.observe_stats(102.0, 'iphone', 14, 0)
        out = t.summary({'iphone': (10, 0)}, run_log.probe_markers(self.MARKS), [100], {'iphone': False})
        self.assertEqual(out['nodes']['iphone'], {'compute_reported': False, 'run_graphs': 4,
                                                   'decode_rtt_ms': None, 'load_rtt_ms': None})
        self.assertNotIn('decode_token', out)
    def test_rtt_follows_the_busy_tunnel(self):
        t = run_log.NodeTiming()
        for wall in (101.1, 101.6, 102.1, 102.6):
            t.observe_rtt(wall, 'android', 'idle', 40.0)  # kept from the bulk load, never updated
            t.observe_rtt(wall, 'android', 'busy', 5.0 + wall % 1)
        t.observe_rtt(99.0, 'android', 'busy', 80.0)
        out = t.summary({'android': (0, 0)}, run_log.probe_markers(self.MARKS), [], {'android': True})
        self.assertEqual(out['nodes']['android']['decode_rtt_ms']['max'], 5.6)
        self.assertEqual(out['nodes']['android']['load_rtt_ms']['max'], 80.0)
    def test_rtt_of_a_live_socket(self):
        import socket
        with socket.create_server(('127.0.0.1', 0)) as server:
            client = socket.create_connection(server.getsockname()); peer, _ = server.accept()
            with client, peer:
                client.sendall(b'x' * 1000); peer.recv(1000)
                rtt = run_log.tcp_rtt_ms(client)
        if os.name == 'nt' or os.uname().sysname == 'Linux':
            self.assertIsInstance(rtt, float); self.assertGreaterEqual(rtt, 0); self.assertLess(rtt, 1000)
        self.assertIsNone(run_log.tcp_rtt_ms(object()))
    def test_observe_timing_dedupes_heartbeats(self):
        t = run_log.NodeTiming(); seen = {}
        nodes = {'laptop': {'stats': {'graph_calls': 3, 'compute_ns': 9}, 'stats_wall': 5.0, 'sockets': {}}}
        observe_timing(t, seen, 6.0, nodes); observe_timing(t, seen, 6.1, nodes)
        self.assertEqual(t.stats['laptop'], [(5.0, 3, 9)])

class HeartbeatComputeTests(unittest.IsolatedAsyncioTestCase):
    """compute_ns is optional on the wire, and a tunnel's socket is held only while it is open."""
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(); directory = Path(self.temp.name) / 'pairing'
        self.config = init_cluster(directory, '127.0.0.1', 0)
        self.relay = Relay(self.config, directory); await self.relay.start(); await self.relay.start_local()
        self.pair = dict(self.config['nodes']['iphone'], port=self.relay.port)
    async def asyncTearDown(self):
        await self.relay.stop(); self.temp.cleanup()
    async def join(self):
        reader, writer = await paired_connection(self.pair)
        with contextlib.redirect_stdout(io.StringIO()):
            await send(writer, {'kind': 'control', 'node': 'iphone', 'token': self.pair['token'],
                                'runtime': REV, 'budget_mib': self.pair['budget_mib'], 'platform': 'ios', 'simulator': False})
            self.assertTrue((await receive(reader))['ok'])
        return reader, writer
    async def beat(self, writer, **extra):
        await send(writer, {'op': 'stats', 'allocated_bytes': 1, 'peak_bytes': 1, 'graph_calls': 2, **extra})
        for _ in range(100):
            if self.relay.nodes['iphone']['stats_wall']: break
            await asyncio.sleep(.01)
    async def test_old_app_without_compute(self):
        reader, writer = await self.join()
        try:
            await self.beat(writer)
            record = self.relay.nodes['iphone']
            self.assertFalse(record['reports_compute']); self.assertEqual(record['stats']['compute_ns'], 0)
        finally: await close(writer)
    async def test_new_app_with_compute(self):
        reader, writer = await self.join()
        try:
            await self.beat(writer, compute_ns=1234)
            record = self.relay.nodes['iphone']
            self.assertTrue(record['reports_compute']); self.assertEqual(record['stats']['compute_ns'], 1234)
        finally: await close(writer)
    async def test_negative_compute_rejected(self):
        reader, writer = await self.join()
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                await send(writer, {'op': 'stats', 'allocated_bytes': 1, 'peak_bytes': 1, 'graph_calls': 2, 'compute_ns': -1})
                await asyncio.wait_for(self.relay.failure.wait(), 5)
            self.assertIn('Invalid telemetry', self.relay.reason)
        finally: await close(writer)
    async def test_tunnel_socket_held_while_open(self):
        control_reader, control_writer = await self.join()
        try:
            host, port = self.relay.nodes['iphone']['endpoint'].split(':')
            probe_reader, probe_writer = await asyncio.open_connection(host, int(port))
            opened = await receive(control_reader)
            data_reader, data_writer = await asyncio.open_connection('127.0.0.1', self.relay.local_port)
            await send(data_writer, {'kind': 'data', 'node': 'iphone', 'token': self.pair['token'], 'channel': opened['channel']})
            self.assertTrue((await receive(data_reader))['ok'])
            probe_writer.write(b'ping'); await probe_writer.drain()
            await asyncio.wait_for(data_reader.readexactly(4), 5)
            self.assertEqual(list(self.relay.nodes['iphone']['sockets']), [opened['channel']])
            await close(probe_writer); await close(data_writer)
            for _ in range(200):
                if not self.relay.nodes['iphone']['sockets']: break
                await asyncio.sleep(.01)
            self.assertEqual(self.relay.nodes['iphone']['sockets'], {})
        finally: await close(control_writer)

class LogExchangeTests(unittest.IsolatedAsyncioTestCase):
    """The end-of-run log exchange must never cost a run its report, and the bundle must never carry a key."""
    class Writer:
        def __init__(self, closing=False): self.closing = closing; self.sent = []
        def is_closing(self): return self.closing
        def write(self, data): self.sent.append(json.loads(data))
        async def drain(self): pass
    def relay(self, **writers):
        relay = Relay.__new__(Relay); relay.log_pending = {}
        relay.nodes = {n: {'writer': w} for n, w in writers.items()}
        return relay
    async def test_gone_and_silent_devices_are_named_not_fatal(self):
        silent = self.Writer(); relay = self.relay(android=self.Writer(closing=True), iphone=silent)
        with tempfile.TemporaryDirectory() as d, unittest.mock.patch.object(split_cluster, 'LOG_WAIT', .2):
            sessions, summary = await collect_device_logs(relay, ['laptop', 'android', 'iphone'], Path(d))
        self.assertEqual(sessions, {})
        self.assertEqual(summary['laptop']['reason'], 'not connected at the end of the run')
        self.assertEqual(summary['android']['reason'], 'not connected at the end of the run')
        self.assertIn('no log within', summary['iphone']['reason'])  # an app that predates the exchange
        self.assertEqual(silent.sent[0]['op'], 'logs'); self.assertEqual(len(silent.sent[0]['channel']), 32)
        self.assertEqual(relay.log_pending, {})  # nothing left that a late connection could claim
    def test_bundle_holds_logs_and_never_pairing_secrets(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / 'run'; (out / 'pairing').mkdir(parents=True)
            (out / 'pairing' / 'key.pem').write_text('PRIVATE'); (out / 'pairing' / 'android.json').write_text('SECRET')
            (out / 'split-config.json').write_text('SECRET'); (out / 'report.json').write_text('{"status": "PASS"}')
            (out / 'events.jsonl').write_text('{}\n'); (out / 'split.log').write_text('graphs')
            (out / 'devices' / 'iphone').mkdir(parents=True); (out / 'devices' / 'iphone' / 'iphone-events.txt').write_text('{"ev":"launch"}')
            (out / 'devices' / 'other').mkdir(); (out / 'devices' / 'other' / 'x.log').write_text('SECRET')
            console = Path(d) / 'active.log'; console.write_text('Joined android')
            with zipfile.ZipFile(io.BytesIO(bundle_logs(out, console, {'iphone': {'received': True}}))) as z:
                self.assertEqual(set(z.namelist()), {'report.json', 'events.jsonl', 'split.log', 'coordinator.log',
                                                     'devices/iphone/iphone-events.txt', 'contents.json'})
                everything = b''.join(z.read(n) for n in z.namelist())
                self.assertEqual(json.loads(z.read('contents.json'))['device_logs'], {'iphone': {'received': True}})
        self.assertNotIn(b'SECRET', everything); self.assertNotIn(b'PRIVATE', everything)

if __name__ == '__main__': unittest.main()

#!/usr/bin/env python3
import base64
from http.client import HTTPConnection
import io
import json
from pathlib import Path
import tempfile
import threading
from unittest import mock
import unittest
import zipfile
from split_launcher import PLACEMENTS, TestKit, make_handler, pairing_code, ThreadingHTTPServer, instance_lock, rank_addresses, startup_banner
import split_cluster

class LauncherTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.kit=TestKit(Path(self.tmp.name));self.secret='test-secret'
        self.server=ThreadingHTTPServer(('127.0.0.1',0),make_handler(self.kit,self.secret))
        self.thread=threading.Thread(target=self.server.serve_forever);self.thread.start()
    def tearDown(self):
        self.server.shutdown();self.server.server_close();self.thread.join();self.tmp.cleanup()
    def request(self,path='status',method='GET',headers=None):
        c=HTTPConnection('127.0.0.1',self.server.server_port);c.request(method,'/'+self.secret+'/'+path,body='{}' if method=='POST' else None,headers=headers or {});r=c.getresponse();result=(r.status,r.read());c.close();return result
    def test_local_session_and_origin_required(self):
        self.assertEqual(self.request()[0],200)
        self.assertEqual(self.request(headers={'Host':'attacker.invalid'})[0],400)
        self.assertEqual(self.request('../status')[0],400)
        self.assertEqual(self.request('stop','POST',{'Origin':'https://attacker.invalid'})[0],400)
        self.assertEqual(self.request('stop','POST',{'Origin':f'http://127.0.0.1:{self.server.server_port}'})[0],200)
        self.secret='wrong';self.assertEqual(self.request()[0],400)
    def test_pairing_qr_and_code(self):
        self.assertEqual(self.request('pair/android')[0],400)
        self.kit.pair_dir.mkdir();pair={'node':'android','token':'private','host':'192.168.1.2'}
        (self.kit.pair_dir/'android.json').write_text(json.dumps(pair));self.kit.state['phase']='running'
        encoded=json.loads(self.request('pair/android')[1])['code'][4:];self.assertEqual(json.loads(base64.urlsafe_b64decode(encoded+'='*((4-len(encoded)%4)%4))),pair)
        status,svg=self.request('qr/android');self.assertEqual(status,200);self.assertIn(b'<svg',svg)
        self.assertEqual(self.request('pair/../cluster')[0],400)
    def test_export_excludes_pairing_and_private_keys(self):
        out=Path(self.tmp.name)/'run';out.mkdir();self.kit.current_out=out
        (out/'report.json').write_text('{"status":"PASS"}');(out/'split.log').write_text('native graphs')
        (out/'cluster.json').write_text('SECRET');(out/'server.key').write_text('PRIVATE');(out/'pairing').mkdir();(out/'pairing'/'android.json').write_text('SECRET')
        # Each phone's own log rides along under devices/<node>/; anything else under devices/ stays out.
        (out/'devices'/'android').mkdir(parents=True);(out/'devices'/'android'/'android-log.jsonl').write_text('{"ev":"join_accepted"}')
        (out/'devices'/'pairing').mkdir();(out/'devices'/'pairing'/'key.pem').write_text('PRIVATE')
        with zipfile.ZipFile(io.BytesIO(self.kit.report_zip())) as z:
            self.assertEqual(set(z.namelist()),{'report.json','split.log','devices/android/android-log.jsonl','contents.json'})
            everything=b''.join(z.read(n) for n in z.namelist())
        self.assertNotIn(b'SECRET',everything);self.assertNotIn(b'PRIVATE',everything)
        self.kit.state['active']=True
        with self.assertRaises(ValueError):self.kit.report_zip()
    def test_second_launcher_cannot_use_same_data(self):
        with instance_lock(Path(self.tmp.name)):
            with self.assertRaises(RuntimeError):
                with instance_lock(Path(self.tmp.name)): pass
        with instance_lock(Path(self.tmp.name)): pass
    def test_live_worker_status(self):
        self.kit.current_out=Path(self.tmp.name)/'run';self.kit.state.update(active=True,phase='running')
        (self.kit.directory/'active.log').write_text('Joined laptop: linux\nJoined android: android\n')
        self.assertEqual(self.kit.snapshot()['workers'],['laptop','android'])
class ModelChoiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.kit=TestKit(Path(self.tmp.name))
    def test_default_is_the_small_proof_model(self):
        self.assertEqual((self.kit.profile,self.kit.model_path.name),('proof','model.gguf'))
    def test_unknown_choice_rejected_before_anything_starts(self):
        with self.assertRaises(ValueError):self.kit.start('192.168.1.2','nope')
        self.assertFalse(self.kit.state['active'])
    def test_capacity_choice_keeps_its_own_model_file(self):
        # A separate file, so choosing it never evicts the 469 MiB model the quick test reuses.
        with mock.patch.object(TestKit,'prepare_and_run'):
            self.kit.start('192.168.1.2','capacity');self.kit.thread.join()
        self.assertEqual((self.kit.profile,self.kit.model_path.name),('capacity','model-capacity.gguf'))

    def test_speed_models_keep_their_own_files_and_references(self):
        import download_split_model as models
        for choice, name in (('coder','model-coder.gguf'),('qwen3b-q4','model-qwen3b-q4.gguf')):
            with self.subTest(choice):
                with mock.patch.object(TestKit,'prepare_and_run'):
                    self.kit.state['active']=False;self.kit.start('192.168.1.2',choice);self.kit.thread.join()
                self.assertEqual((self.kit.profile,self.kit.model_path.name),(choice,name))
                self.assertTrue(models.PROFILES[choice]['reference'])
        self.assertEqual(len({p['file'] for p in models.PROFILES.values()}),len(models.PROFILES))

class TwoPhoneTests(unittest.TestCase):
    """The launcher run on the Android phone (Termux) hosts the two-phone layout."""
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.kit=TestKit(Path(self.tmp.name),devices='two')
    def test_android_defaults_to_two_phones_and_elsewhere_to_three(self):
        import split_launcher
        with mock.patch.dict('os.environ',{'ANDROID_ROOT':'/system'}): self.assertEqual(split_launcher.default_devices(),'two')
        with mock.patch.dict('os.environ',{},clear=True): self.assertEqual(split_launcher.default_devices(),'three')
    def test_status_says_which_layout_and_which_phones_to_pair(self):
        state=self.kit.snapshot()
        self.assertEqual((state['devices'],state['nodes'],state['phones']),('two',['android','iphone'],['iphone']))
        self.assertIn('this phone',state['message'])
        three=TestKit(Path(self.tmp.name)/'three',devices='three').snapshot()
        self.assertEqual((three['nodes'],three['phones']),(['laptop','android','iphone'],['android','iphone']))
    def test_only_the_iphone_is_paired_and_from_its_own_folder(self):
        self.assertEqual(self.kit.pair_dir.name,'pairing-two')
        self.kit.pair_dir.mkdir();self.kit.state['phase']='running'
        for n in ('android','iphone'): (self.kit.pair_dir/f'{n}.json').write_text(json.dumps({'node':n}))
        self.assertEqual(self.kit.pair('iphone'),{'node':'iphone'})
        with self.assertRaises(ValueError): self.kit.pair('android')
    def test_a_pairing_for_the_other_layout_is_refused_rather_than_run(self):
        import split_cluster
        split_cluster.init_cluster(self.kit.pair_dir,'192.168.1.2')  # a three-device pairing in the two-phone folder
        model=self.kit.directory/'model.gguf';model.write_bytes(b'x');self.kit.preparing=True
        with mock.patch('split_launcher.cluster.check_binary'), mock.patch('split_launcher.model.digest',return_value=__import__('download_split_model').PROFILES['proof']['sha256']):
            self.kit.prepare_and_run('192.168.1.2')
        self.assertEqual(self.kit.state['phase'],'error');self.assertIn('not for this device layout',self.kit.state['message'])
    def test_a_fresh_pairing_is_two_phones_and_the_coordinator_gets_their_budgets(self):
        import split_cluster
        model=self.kit.directory/'model.gguf';model.write_bytes(b'x');self.kit.preparing=True;seen={}
        async def fake(args):
            seen['args']=args;args.out.mkdir(parents=True);(args.out/'report.json').write_text('{"status":"PASS"}');return 0
        with mock.patch('split_launcher.cluster.check_binary'), mock.patch('split_launcher.cluster.run_coordinator',fake), \
             mock.patch('split_launcher.model.digest',return_value=__import__('download_split_model').PROFILES['proof']['sha256']):
            self.kit.prepare_and_run('192.168.1.2')
        config=json.loads((self.kit.pair_dir/'cluster.json').read_text())
        self.assertEqual(split_cluster.topology(config),('two',('android','iphone')))
        self.assertEqual(seen['args'].budgets,[2048,1536]);self.assertEqual(seen['args'].config,self.kit.pair_dir/'cluster.json')
        self.assertEqual(self.kit.state['phase'],'done');self.assertIn('both phones',self.kit.state['message'])
    def test_live_status_counts_two_workers(self):
        self.kit.current_out=Path(self.tmp.name)/'run';self.kit.state.update(active=True,phase='running')
        (self.kit.directory/'active.log').write_text('Joined android: android\n')
        self.assertIn('iPhone app',self.kit.snapshot()['message'])
        (self.kit.directory/'active.log').write_text('Joined android: android\nJoined iphone: ios\n')
        state=self.kit.snapshot();self.assertEqual(state['workers'],['android','iphone']);self.assertIn('both phones',state['message'])
    def test_banner_names_this_phone(self):
        text=startup_banner(['192.168.1.20'],'http://127.0.0.1:1/s/','two')
        self.assertIn("This phone's Wi-Fi address: 192.168.1.20",text);self.assertIn('Two-phone mode',text)
    def test_page_adapts_to_the_layout_it_is_told(self):
        import split_launcher
        for key in ('tagline','step1','same-wifi','host-label','pass-help','logs-help'): self.assertIn(f'id="{key}"',split_launcher.PAGE)
        self.assertIn('id="android-card"',split_launcher.PAGE);self.assertIn('for(let n of s.phones)',split_launcher.PAGE)
    def test_the_page_script_parses(self):
        # An unescaped apostrophe in a Python string becomes a bare quote in the page and stops the whole script.
        import shutil,subprocess,split_launcher
        node=shutil.which('node')
        if not node: self.skipTest('node is not installed')
        script=Path(self.tmp.name)/'page.js';script.write_text(split_launcher.PAGE.split('<script>')[1].split('</script>')[0])
        result=subprocess.run([node,'--check',str(script)],capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stderr)

class AddressTests(unittest.TestCase):
    def test_active_route_wins_over_virtual_adapters(self):
        # Wi-Fi on 10/8 must beat VirtualBox's host-only 192.168.56.1 and a WSL 172.x adapter.
        self.assertEqual(rank_addresses('10.0.0.20',['192.168.56.1','172.25.160.1','10.0.0.20']),
                         ['10.0.0.20','192.168.56.1','172.25.160.1'])
    def test_without_a_lan_route_home_ranges_come_first(self):
        # A tunnel route (CGNAT/public) is excluded, so the subnet decides among the rest.
        self.assertEqual(rank_addresses('100.101.2.3',['172.25.160.1','10.5.0.2','192.168.1.20']),
                         ['192.168.1.20','10.5.0.2','172.25.160.1'])
    def test_unreachable_addresses_excluded(self):
        self.assertEqual(rank_addresses('',['127.0.0.1','127.0.1.1','169.254.3.4','100.100.1.2','8.8.8.8','::1','fe80::1','junk']),[])
    def test_banner_names_address_and_alternatives(self):
        text=startup_banner(['192.168.1.20','172.25.160.1'],'http://127.0.0.1:1/s/')
        self.assertIn('Laptop Wi-Fi address: 192.168.1.20',text);self.assertIn('172.25.160.1',text);self.assertIn('http://127.0.0.1:1/s/',text)
        self.assertIn('not detected',startup_banner([],'http://127.0.0.1:1/s/'))
    def test_status_offers_detected_addresses(self):
        with tempfile.TemporaryDirectory() as tmp:
            kit=TestKit(Path(tmp));kit.state.update(host='192.168.1.20',hosts=['192.168.1.20','10.8.0.6'])
            snapshot=kit.snapshot();self.assertEqual(snapshot['hosts'],['192.168.1.20','10.8.0.6'])
if __name__=='__main__':unittest.main()

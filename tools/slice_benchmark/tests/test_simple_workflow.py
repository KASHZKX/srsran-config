import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch, Mock
from contextlib import nullcontext

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from slice_benchmark.report import analyze_probe, compare_policies, write_report
from slice_benchmark.workflow import receiver_capacity, calibrate, prepare_iperf, require_iperf_preparation
from slice_benchmark.radio import Radio, fresh_id
from slice_benchmark.console import build_matrix
from slice_benchmark.lifecycle import Run, identity


def interval(rate, sender, start):
    return {'sum': {'start': start, 'end': start+1, 'sender': sender,
                    'bits_per_second': rate * 1e6, 'omitted': False}}


class Capacity(unittest.TestCase):
    def test_uses_receiver_in_each_direction_and_excludes_edges(self):
        sender = {'intervals': [interval(999, True, i) for i in range(60)]}
        remote = {'intervals': [interval(10 if 5 <= i < 55 else 100, False, i) for i in range(60)]}
        sender['server_output_json'] = remote
        ul = receiver_capacity(sender, 'ul')
        self.assertEqual(ul['mbps'], 10)
        self.assertEqual(ul['interval_samples'], 50)
        dl = receiver_capacity({'intervals': [interval(20, False, i) for i in range(60)]}, 'dl')
        self.assertEqual(dl['mbps'], 20)
        self.assertEqual(dl['source'], 'client_receiver')

    def test_missing_receiver_sender_only_and_failed_test_are_rejected(self):
        for source in ({}, {'error': 'unreachable'}, {'server_output_json': {'intervals': [interval(50, True, i) for i in range(60)]}}):
            with self.subTest(source=source):
                with self.assertRaises(ValueError):
                    receiver_capacity(source, 'ul')

    def test_failed_calibration_preserves_previous_capacity_and_always_finishes(self):
        class FakeRun:
            def __init__(self,root,name,role):
                self.directory=Path(root)/name/role
                self.directory.mkdir(parents=True)
                self.name=name
            def lock(self): return nullcontext(self)
            def spawn(self,name,argv,output):
                output.write_text(json.dumps({'error':'receiver unreachable'}))
                return SimpleNamespace(poll=lambda:0,returncode=0)
        with tempfile.TemporaryDirectory() as tmp:
            control=Path(tmp)/'control'; control.mkdir()
            previous=control/'calibration.json'
            previous.write_text('{"prior":"preserve"}')
            with patch('slice_benchmark.workflow.require_host'), \
                 patch('slice_benchmark.workflow.os.geteuid',return_value=0), \
                 patch('slice_benchmark.workflow.require_ready_radio',return_value={'policy':'A'}), \
                 patch('slice_benchmark.workflow.require_iperf_preparation',return_value={}), \
                 patch('slice_benchmark.workflow.Run',FakeRun), \
                 patch('slice_benchmark.workflow.setup'), patch('slice_benchmark.workflow.start_services'), \
                 patch('slice_benchmark.workflow.finish',return_value=Path(tmp)/'raw.tar.gz') as finish, \
                 patch('builtins.print'):
                with self.assertRaisesRegex(ValueError,'receiver unreachable'):
                    calibrate(tmp,Path(tmp)/'runtime',{'camera_dn':'192.168.56.115','iperf_port':5201},control)
                finish.assert_called_once()
            self.assertEqual(previous.read_text(),'{"prior":"preserve"}')
            self.assertEqual(len(list((Path(tmp)/'runtime').glob('*/ran/failure.json'))),1)


class Reports(unittest.TestCase):
    def rows(self):
        return [dict(event='started', metric='udp_rtt'),
            dict(event='sent', seq=0, phase='measure', schedule_lag_ms=1),
            dict(event='sent', seq=1, phase='measure', schedule_lag_ms=1),
            dict(event='sample', seq=0, phase='measure', outcome='reply', rtt_ms=20),
            dict(event='sample', seq=1, phase='measure', outcome='timeout', deadline_ms=5000),
            dict(event='sample', seq=2, phase='measure', outcome='unsent_schedule'),
            dict(event='finished', scheduled=3)]

    def test_failure_and_unsent_denominators_are_visible(self):
        result = analyze_probe(self.rows(), [10, 50])
        measure = result['phases']['measure']
        self.assertEqual(result['status'], 'complete_with_failures')
        self.assertEqual(measure['sent'], 2)
        self.assertEqual(measure['scheduled'], 3)
        self.assertEqual(measure['thresholds'][0]['per_sent'], 1)
        self.assertEqual(measure['thresholds'][1]['per_sent'], .5)
        self.assertAlmostEqual(measure['unfinished_per_scheduled'], 2/3)

    def test_missing_finished_and_duplicate_samples_are_incomplete(self):
        self.assertEqual(analyze_probe(self.rows()[:-1], [50])['status'], 'incomplete')
        rows = self.rows()
        rows.insert(-1, rows[3].copy())
        self.assertEqual(analyze_probe(rows, [50])['status'], 'incomplete')

    def test_report_reads_archive_without_modifying_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp)/'input.tar.gz'
            manifest = {'run': 'example-run', 'stage':1, 'policy':'A', 'direction':'ul', 'offered_mbps':0,
                        'configuration':{'thresholds_ms':[10,50]}}
            with tarfile.open(source, 'w:gz') as archive:
                for name, value in [('manifest.json', json.dumps(manifest)),
                                    ('probe-embb.jsonl', '\n'.join(map(json.dumps,self.rows())))]:
                    data=value.encode()
                    info=tarfile.TarInfo('example-run/ran/'+name)
                    info.size=len(data)
                    archive.addfile(info,io.BytesIO(data))
            before=source.read_bytes()
            with patch('builtins.print'):
                result=write_report([source],Path(tmp)/'report')
            self.assertEqual(source.read_bytes(),before)
            self.assertFalse(result['reports'][0]['one_way_validated'])
            self.assertIn('失敗樣本另列',(Path(tmp)/'report/report.html').read_text())

    def test_comparison_uses_rounds_and_requires_five(self):
        reports=[]
        for policy, rate in [('A',100),('B',80),('C',90),('D',60)]:
            for repeat in range(1,6):
                probe=analyze_probe([dict(event='started'),dict(event='sent',seq=0,phase='measure',schedule_lag_ms=0),
                    dict(event='sample',seq=0,phase='measure',outcome='reply',rtt_ms=rate),dict(event='finished',scheduled=1)], [50])
                reports.append({'manifest':{'stage':1,'policy':policy,'direction':'ul','offered_mbps':10,
                    'experiment_context':{'matrix':'same','repeat':repeat,'configuration_signature':'fixed'}},'probes':{'urllc':probe},'load_delivery':None})
        result=compare_policies(reports)[0]
        ba=next(r for r in result['contrasts'] if r['label']=='B−A')
        self.assertEqual(ba['paired_blocks'],5)
        self.assertEqual(ba['estimate_ms'],-20)
        self.assertEqual(ba['ci95_ms'],[-20,-20])
        legacy=json.loads(json.dumps(reports))
        for row in legacy: row['manifest'].pop('experiment_context')
        self.assertTrue(all(r['ci95_ms'] is None for r in compare_policies(legacy)[0]['contrasts']))
        short=compare_policies([r for r in reports if r['manifest']['experiment_context']['repeat']==1])[0]
        self.assertTrue(all(r['ci95_ms'] is None for r in short['contrasts']))
        # A different matrix must never be paired with the original repeat ids.
        reports[-1]['manifest']['experiment_context']['matrix']='other'
        self.assertTrue(all(r['paired_blocks'] in (None,4) for r in compare_policies(reports)[0]['contrasts'] if 'D' in r['rounds']))


class Management(unittest.TestCase):
    def test_fresh_ids_and_randomized_complete_blocks(self):
        self.assertNotEqual(fresh_id('trial-A'),fresh_id('trial-A'))
        plan=build_matrix(5,17)
        self.assertEqual(plan,build_matrix(5,17))
        self.assertEqual(len(plan),120)
        self.assertEqual({r['factor'] for r in plan},{0,0.25,0.5})
        for repeat in range(1,6):
            block=[r for r in plan if r['repeat']==repeat]
            self.assertEqual(len({(r['policy'],r['direction'],r['factor']) for r in block}),24)

    def test_unmanaged_radio_is_never_signalled_or_replaced(self):
        with tempfile.TemporaryDirectory() as tmp:
            radio=Radio(tmp,tmp,tmp,{})
            processes=[{'argv':[name]} for name in ('ocucp','ocuup','odu','srsue','srsue')]
            processes.append({'argv':['python3','/tmp/multi_ue_scenario.py']})
            with patch('slice_benchmark.radio.radio_processes',return_value=processes), \
                 patch('slice_benchmark.radio.active_du',return_value={'policy':'A'}), \
                 patch.object(radio,'start') as start, patch('slice_benchmark.radio.os.killpg') as kill:
                with self.assertRaisesRegex(ValueError,'未由本入口'):
                    radio.restart('B')
                start.assert_not_called()
                kill.assert_not_called()

    def test_owned_process_stop_and_open_stdin(self):
        with tempfile.TemporaryDirectory() as tmp:
            run=Run(tmp,'owned-test','ran')
            child=run.spawn('gnu',[sys.executable,'-c','import sys; sys.stdin.read()'],Path(tmp)/'gnu.console',stdin=subprocess.PIPE)
            self.assertIsNone(child.poll())
            self.assertIsNotNone(identity(child.pid))
            run.stop()
            child.stdin.close()
            child.wait(timeout=1)
            self.assertFalse(run.state['processes'])

    def test_radio_start_order_and_stop_ue_before_gnu(self):
        import yaml
        calls=[]
        stops=[]
        class Child:
            def __init__(self): self.stdin=io.BytesIO()
            def poll(self): return None
            def wait(self,timeout=None): return 0
        class FakeRun:
            def __init__(self,root,name,role):
                self.directory=Path(root)/name/role
                self.directory.mkdir(parents=True)
                self.state={'processes':{}}
            def save(self): pass
            def spawn(self,name,argv,output,**options):
                calls.append((name,argv,options))
                self.state['processes'][name]={'pid':len(calls),'start':'owned'}
                return Child()
            def stop(self,names=None):
                for name in names or list(self.state['processes']):
                    if name in self.state['processes']:
                        stops.append(name)
                        self.state['processes'].pop(name)
            def cleanup(self): self.stop()
        with tempfile.TemporaryDirectory() as tmp:
            repo=Path(tmp)/'repo'
            policy=repo/'benchmark/policies/B'
            policy.mkdir(parents=True)
            (policy/'du_zmq.yml').write_text(yaml.safe_dump({'cell_cfg':{'slicing':[
                {'sst':1,'sd':66051,'sched_cfg':{'min_prb_policy_ratio':0,'max_prb_policy_ratio':100,'priority':10}},
                {'sst':2,'sd':1122867,'sched_cfg':{'min_prb_policy_ratio':0,'max_prb_policy_ratio':100,'priority':200}}]}}))
            control=Path(tmp)/'control'; control.mkdir()
            owner=SimpleNamespace(pw_uid=1000,pw_gid=1000,pw_dir=str(repo),pw_name='ubuntu')
            with patch('slice_benchmark.radio.os.geteuid',return_value=0), \
                 patch('slice_benchmark.radio.os.chown'), \
                 patch('slice_benchmark.radio.os.getgrouplist',return_value=[1000]), \
                 patch('slice_benchmark.radio.pwd.getpwnam',return_value=owner), \
                 patch('slice_benchmark.radio.Run',FakeRun), \
                 patch('slice_benchmark.radio.radio_processes',return_value=[]), \
                 patch('slice_benchmark.radio.check_pdu',return_value={'embb':'10.60.0.1','urllc':'10.60.128.1'}), \
                 patch('slice_benchmark.radio.active_du',return_value={'policy':'B'}), \
                 patch('slice_benchmark.radio.time.sleep'), patch('builtins.print'):
                radio=Radio(repo,Path(tmp)/'runtime',control,{})
                radio.start('B')
                self.assertEqual([r[0] for r in calls],['cp','up','du','ue','ue2','gnu'])
                self.assertTrue(all('SUDO=' in r[1] for r in calls))
                self.assertTrue(any(x.startswith('CONFIG_DIR=') and '/B' in x for x in calls[2][1]))
                self.assertEqual(next(r[2]['user'] for r in calls if r[0]=='gnu'),1000)
                self.assertTrue(all('user' not in r[2] for r in calls if r[0]!='gnu'))
                radio.stop()
                self.assertEqual(stops,['ue2','ue','gnu','du','up','cp'])


class ManualWorkflow(unittest.TestCase):
    def test_preparation_has_no_traffic_and_expires_on_radio_or_ip_change(self):
        import copy
        du={'policy':'A','pid':123,'process_start':'start-1',
            'pdu':{'embb':'10.60.0.1','urllc':'10.60.128.1'}}
        cfg={'camera_dn':'192.168.56.115','iperf_port':5201}
        with tempfile.TemporaryDirectory() as tmp, \
             patch('slice_benchmark.workflow.require_host'), \
             patch('slice_benchmark.workflow.os.geteuid',return_value=0), \
             patch('slice_benchmark.workflow.shutil.which',return_value='/usr/bin/tool'), \
             patch('slice_benchmark.workflow.require_ready_radio',return_value=du), \
             patch('slice_benchmark.workflow.calibration_signature',return_value='fixed'), \
             patch('slice_benchmark.workflow.Run') as process_run, patch('builtins.print'):
            record=prepare_iperf(tmp,cfg,tmp)
            process_run.assert_not_called()
            self.assertFalse(record['traffic_started'])
            self.assertEqual(record['server_readiness'],'not_probed')
            self.assertEqual(require_iperf_preparation(tmp,tmp,cfg,du),record)
            for field,value in [('pid',124),('process_start','start-2'),('pdu',{'embb':'10.60.0.2','urllc':'10.60.128.1'})]:
                changed=copy.deepcopy(du); changed[field]=value
                with self.assertRaisesRegex(ValueError,'重新選 2'):
                    require_iperf_preparation(tmp,tmp,cfg,changed)

    def test_menu_only_restarts_radio_on_explicit_option_one(self):
        import importlib
        module=importlib.import_module('slice_benchmark.console')
        for action in ('1','2','3','4','5'):
            with self.subTest(action=action), tempfile.TemporaryDirectory() as tmp, \
                 patch.object(module,'require_host'), patch.object(module.os,'geteuid',return_value=0), \
                 patch.object(module,'control_directory',return_value=Path(tmp)), \
                 patch.object(module,'Radio') as radio_class, \
                 patch.object(module,'active_du',return_value={'policy':'A'}), \
                 patch.object(module,'require_ready_radio',return_value={}), \
                 patch.object(module,'require_iperf_preparation'), \
                 patch.object(module,'load_calibration',side_effect=ValueError('not calibrated')), \
                 patch.object(module,'prepare_iperf') as prepare, patch.object(module,'calibrate') as calibration, \
                 patch.object(module,'run_trial') as measurement, patch.object(module,'matrix_plan') as matrix, \
                 patch('builtins.input',side_effect=([action,'A','0'] if action=='1' else [action,'','0'] if action=='5' else [action,'0'])), \
                 patch('builtins.print'):
                module.console(tmp,tmp,{'repetitions':5})
                radio=radio_class.return_value
                self.assertEqual(radio.restart.call_count,1 if action=='1' else 0)
                self.assertEqual(prepare.call_count,1 if action=='2' else 0)
                self.assertEqual(calibration.call_count,1 if action=='3' else 0)
                self.assertEqual(measurement.call_count,1 if action=='4' else 0)
                self.assertEqual(matrix.call_count,1 if action=='5' else 0)
                radio.start.assert_not_called()

    def test_matrix_creation_only_writes_plan_and_fixes_absolute_load(self):
        import importlib
        module=importlib.import_module('slice_benchmark.console')
        with tempfile.TemporaryDirectory() as tmp, patch.object(module,'require_ready_radio',return_value={}), \
             patch.object(module,'load_calibration',return_value={'run':'cal-1','signature':'fixed','capacity_ul_mbps':10,'capacity_dl_mbps':20}), \
             patch.object(module,'trial') as measurement, patch.object(module,'Radio') as radio, patch('builtins.print'):
            path=module.matrix_plan(tmp,{'repetitions':5},tmp,17)
            plan=json.loads(path.read_text())
            self.assertEqual(len(plan['conditions']),120)
            self.assertEqual({r['factor'] for r in plan['conditions']},{0,0.25,0.5})
            self.assertFalse(plan['completed'])
            for row in plan['conditions']:
                self.assertEqual(row['offered_mbps'],row['factor']*(10 if row['direction']=='ul' else 20))
            measurement.assert_not_called()
            radio.assert_not_called()
            # Existing plans must not silently continue the previous factor design.
            plan['conditions'][0]['factor']=1.2
            path.write_text(json.dumps(plan))
            with patch('builtins.input',return_value='2'):
                with self.assertRaisesRegex(ValueError,'舊倍率'):
                    module.run_trial(tmp,tmp,{},tmp,'A')
            measurement.assert_not_called()

    def test_incomplete_radio_fails_before_calibration_or_measurement(self):
        from slice_benchmark.workflow import trial
        with tempfile.TemporaryDirectory() as tmp, patch('slice_benchmark.workflow.require_host'), \
             patch('slice_benchmark.workflow.os.geteuid',return_value=0), \
             patch('slice_benchmark.workflow.require_ready_radio',side_effect=ValueError('RAN not ready')), \
             patch('slice_benchmark.workflow.Run') as run:
            for function,args in [(calibrate,(tmp,tmp,{},tmp)),(trial,(tmp,tmp,{},tmp,'B','ul',0))]:
                with self.assertRaisesRegex(ValueError,'RAN not ready'):
                    function(*args)
            run.assert_not_called()

    def test_startup_diagnostics_reports_only_registration_pdu_flags(self):
        with tempfile.TemporaryDirectory() as tmp, patch('builtins.print'):
            logs=Path(tmp)/'logs'; logs.mkdir()
            (logs/'ue.log').write_text('Handling Registration Accept\nSending PDU Session Establishment Request\nsecret-key-do-not-copy')
            (logs/'cu_cp.log').write_text('UE did not request a PDU session after 20 seconds')
            radio=Radio(tmp,tmp,tmp,{})
            radio.run=SimpleNamespace(directory=Path(tmp))
            radio.save_startup_diagnostics(tmp)
            diagnostic=(Path(tmp)/'startup-diagnostics.json').read_text()
            data=json.loads(diagnostic)
            self.assertTrue(data['ue1']['registration_accepted'])
            self.assertTrue(data['ue1']['pdu_requested'])
            self.assertFalse(data['ue1']['pdu_accepted'])
            self.assertTrue(data['cu_cp_pdu_timeout'])
            self.assertNotIn('secret-key',diagnostic)


if __name__=='__main__':
    unittest.main()

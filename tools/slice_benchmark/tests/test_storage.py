import configparser
from contextlib import ExitStack, redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import shutil
import socket
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from slice_benchmark.cli import parser
from slice_benchmark.common import Log, sha256
from slice_benchmark.config import load
from slice_benchmark.lifecycle import Run, start_services
from slice_benchmark.radio import active_du, invariant_hash
from slice_benchmark.storage import quiet_radio_configs, source_config
from slice_benchmark.workflow import trial, calibrate, serve


class Storage(unittest.TestCase):
    def test_debug_before_or_after_command_and_default_off(self):
        for command in (['radio','B'], ['trial','B','ul','0.25'], ['batch','B','ul','5'],
                        ['calibrate'], ['serve'], ['observe']):
            self.assertFalse(parser().parse_args(command).debug)
            self.assertTrue(parser().parse_args(['--debug',*command]).debug)
            self.assertTrue(parser().parse_args([*command,'--debug']).debug)

    def exercise_trial(self, debug=False, failure=None, report_error=False, missing_send=False, batch=False):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            root=Path(tmp)
            cfg=load(None)
            control=root/'control';control.mkdir()
            original=root/'old-radio';original.mkdir();(original/'old.log').write_text('keep')
            stack.enter_context(patch('slice_benchmark.workflow.require_host'))
            # Only the entry-point privilege check is mocked; real Run ownership checks remain active.
            stack.enter_context(patch('slice_benchmark.workflow.require_ready_radio',return_value={
                'policy':'B','path':root/'du.yml'}))
            stack.enter_context(patch('slice_benchmark.workflow.require_iperf_preparation',return_value={}))
            stack.enter_context(patch('slice_benchmark.workflow.calibration_signature',return_value='unchanged'))
            stack.enter_context(patch('slice_benchmark.workflow._readable_export'))
            stack.enter_context(patch('slice_benchmark.workflow.readable_report'))
            stack.enter_context(patch('slice_benchmark.workflow.setup'))
            stack.enter_context(patch('slice_benchmark.workflow.start_services'))
            stack.enter_context(patch('slice_benchmark.workflow.snapshot',return_value={}))
            # Run uses the real uid; this is sufficient for exercising the privileged workflow in tests.
            import slice_benchmark.workflow as workflow
            real_new=workflow.new_run
            def make_run(*args):
                with patch('os.geteuid',return_value=os.getuid()):
                    return real_new(*args)
            stack.enter_context(patch('slice_benchmark.workflow.new_run',side_effect=make_run))
            def condition(args,cfg,run):
                manifest={'run':run.name,'policy':'B','direction':'ul','offered_mbps':0,'stage':1,
                          'configuration':cfg}
                (run.directory/'manifest.json').write_text(json.dumps(manifest))
                for name in ('embb','urllc'):
                    rows=[{'event':'started'}, {'event':'sent','seq':0,'phase':'measure','schedule_lag_ms':0},
                          {'event':'sample','seq':0,'phase':'measure','outcome':'reply','rtt_ms':20},
                          {'event':'sent','seq':1,'phase':'measure','schedule_lag_ms':0},
                          {'event':'sample','seq':1,'phase':'measure','outcome':'timeout','deadline_ms':5000},
                          {'event':'finished','scheduled':2}]
                    if missing_send:
                        rows=[{'event':'started'}, {'event':'sample','seq':0,'phase':'measure','outcome':'unsent_schedule'},
                              {'event':'finished','scheduled':1}]
                    (run.directory/('probe-'+name+'.jsonl')).write_text('\n'.join(map(json.dumps,rows)))
                if failure:raise failure
            stack.enter_context(patch('slice_benchmark.cli.condition',side_effect=condition))
            if report_error:
                stack.enter_context(patch('slice_benchmark.workflow.write_experiment_probes',side_effect=ValueError('invalid raw data')))
            # Keep platform ownership and cleanup real while bypassing only workflow's root check.
            stack.enter_context(patch('slice_benchmark.workflow.os.geteuid',return_value=0))
            real_discard=workflow.discard
            def discard(run):
                with patch('os.geteuid',return_value=os.getuid()):real_discard(run)
            stack.enter_context(patch('slice_benchmark.workflow.discard',side_effect=discard))
            screen=io.StringIO()
            with redirect_stdout(screen):
                if failure:
                    with self.assertRaises(type(failure)):
                        trial(root,root,cfg,control,'B','ul',0,debug=debug)
                elif missing_send:
                    with self.assertRaisesRegex(ValueError,'量測無效'):
                        trial(root,root,cfg,control,'B','ul',0,debug=debug,strict_report=True)
                else:
                    trial(root,root,cfg,control,'B','ul',0,debug=debug,
                          report_output=control/'batch-report' if batch else None)
            reports=[control/'batch-report'] if batch else list((root/'exports').glob('trial-*-report'))
            summary=json.loads((control/'last-result.json').read_text())
            if failure or report_error:self.assertEqual(summary['status'],'failed')
            if missing_send:
                self.assertEqual(summary['status'],'invalid')
            if report_error:
                self.assertFalse(reports)
            else:
                self.assertEqual(len(reports),1)
                names={'rtt-embb.csv','rtt-urllc.csv'}
                if debug:names.add('summary.json')
                if not (failure or missing_send or batch):names.add('summary.csv')
                self.assertEqual({p.name for p in reports[0].iterdir()},names)
                if not missing_send:
                    self.assertEqual((reports[0]/'rtt-embb.csv').read_text().splitlines(),
                                     ['seq,rtt_ms,urllc_overlap','0,20,0','1,non,0'])
                if 'summary.csv' in names:
                    self.assertIn('平均報告',screen.getvalue())
                    self.assertEqual(screen.getvalue().count('檔案位置'),1)
            if not debug:
                self.assertFalse(list(root.rglob('*.tar.gz')))
                self.assertFalse(list(root.glob('trial-*')))
                self.assertFalse(list(root.rglob('probe-*.jsonl')))
                if batch or report_error:
                    self.assertFalse((root/'exports').exists())
                else:
                    self.assertEqual({p.name for p in (root/'exports').iterdir()},{reports[0].name})
            else:
                archives=list((root/'exports').glob('*.tar.gz'));self.assertEqual(len(archives),1)
                with tarfile.open(archives[0]) as archive:
                    self.assertTrue(any(m.name.endswith('probe-embb.jsonl') for m in archive))
                self.assertTrue(list(root.glob('trial-*')))
            self.assertEqual((original/'old.log').read_text(),'keep')
            if debug and not report_error:
                from slice_benchmark.report import analyze
                detailed=json.loads((reports[0]/'summary.json').read_text())
                self.assertEqual(analyze([reports[0]])['reports'],detailed['reports'])
                self.assertEqual(analyze([reports[0]/'summary.json'])['reports'],detailed['reports'])
            if reports and (reports[0]/'summary.csv').exists():
                return (reports[0]/'summary.csv').read_text()

    def test_default_reports_match_debug_and_raw_data_is_removed(self):
        normal=self.exercise_trial()
        debug=self.exercise_trial(debug=True)
        self.assertEqual(normal,debug)

    def test_batch_intermediate_report_stays_out_of_exports(self):
        self.exercise_trial(batch=True)

    def test_failed_and_interrupted_trials_keep_summary_but_not_raw_data(self):
        for failure in (RuntimeError('iperf stopped'),KeyboardInterrupt()):
            with self.subTest(failure=type(failure).__name__):self.exercise_trial(failure=failure)

    def test_strict_trial_flags_missed_sends_only_after_saving_reports_and_cleans_raw(self):
        self.exercise_trial(missing_send=True)

    def test_report_failure_still_saves_error_summary_and_removes_raw_data(self):
        self.exercise_trial(report_error=True)

    def test_server_without_debug_launches_only_services_and_uses_devnull(self):
        cfg=load(None)
        with tempfile.TemporaryDirectory() as tmp:
            run=Run(tmp,'server-test','server')
            run.state.update(prepared=True,stage=1,debug=False)
            with patch.object(run,'spawn') as spawn:
                start_services(run,cfg,1,json_iperf=True)
            self.assertEqual([c.args[0] for c in spawn.call_args_list],['echo-embb','echo-urllc','iperf-server'])
            self.assertTrue(all(c.args[2]==os.devnull for c in spawn.call_args_list))
            self.assertTrue(all(os.devnull in c.args[1] for c in spawn.call_args_list[:2]))
            self.assertIn('-J',spawn.call_args_list[-1].args[1])
            for _ in range(2):
                log=Log(os.devnull);log.write('echo');log.close()

    def test_default_calibration_keeps_capacity_and_cleans_success_and_failure(self):
        from types import SimpleNamespace
        import slice_benchmark.workflow as workflow
        for fail in (False,True):
            with self.subTest(fail=fail),tempfile.TemporaryDirectory() as tmp,ExitStack() as stack:
                root=Path(tmp);control=root/'control';control.mkdir()
                previous=control/'calibration.json';previous.write_text('{"old":"preserve"}')
                real_new,real_discard=workflow.new_run,workflow.discard
                def make_run(*args):
                    with patch('os.geteuid',return_value=os.getuid()):return real_new(*args)
                def discard(run):
                    with patch('os.geteuid',return_value=os.getuid()):real_discard(run)
                def spawn(run,name,argv,output):
                    if fail:data={'error':'receiver unreachable'}
                    else:
                        receiver={'intervals':[{'sum':{'sender':False,'start':i,'end':i+1,
                            'bits_per_second':1000000}} for i in range(60)]}
                        data={**receiver,'server_output_json':receiver}
                    output.write_text(json.dumps(data))
                    return SimpleNamespace(poll=lambda:0,returncode=0)
                stack.enter_context(patch('slice_benchmark.workflow.require_host'))
                stack.enter_context(patch('slice_benchmark.workflow.require_ready_radio',return_value={'sha256':'source'}))
                stack.enter_context(patch('slice_benchmark.workflow.require_iperf_preparation',return_value={}))
                stack.enter_context(patch('slice_benchmark.workflow.calibration_signature',return_value='same'))
                stack.enter_context(patch('slice_benchmark.workflow.setup'))
                stack.enter_context(patch('slice_benchmark.workflow.start_services'))
                stack.enter_context(patch('slice_benchmark.workflow.new_run',side_effect=make_run))
                stack.enter_context(patch('slice_benchmark.workflow.discard',side_effect=discard))
                stack.enter_context(patch.object(Run,'spawn',spawn))
                stack.enter_context(patch('slice_benchmark.workflow.os.geteuid',return_value=0))
                with redirect_stdout(io.StringIO()):
                    if fail:
                        with self.assertRaisesRegex(ValueError,'receiver unreachable'):
                            calibrate(root,root,load(None),control)
                        self.assertEqual(previous.read_text(),'{"old":"preserve"}')
                    else:
                        result=calibrate(root,root,load(None),control)
                        self.assertEqual(result['capacity_ul_mbps'],1)
                        self.assertEqual(json.loads(previous.read_text())['capacity_dl_mbps'],1)
                self.assertFalse(list(root.rglob('*.tar.gz')))
                self.assertFalse(list(root.rglob('tcp-*.json')))

    def test_observe_without_debug_does_not_create_a_session(self):
        with tempfile.TemporaryDirectory() as tmp,patch('slice_benchmark.workflow.socket.gethostname',return_value='core'), \
             patch('slice_benchmark.workflow.os.geteuid',return_value=1000),redirect_stdout(io.StringIO()):
            serve(tmp,tmp,{},observer=True)
            self.assertFalse(list(Path(tmp).iterdir()))

    @unittest.skipUnless(shutil.which('iperf3'), 'iperf3 is not installed')
    def test_iperf_server_devnull_still_returns_receiver_json(self):
        # Loopback only: verify calibration works even with no Server log file.
        with socket.socket() as listener:
            listener.bind(('127.0.0.1',0));port=listener.getsockname()[1]
        with tempfile.TemporaryDirectory() as tmp:
            server=subprocess.Popen(['iperf3','-s','-1','-B','127.0.0.1','-p',str(port),'-J'],
                                    stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,cwd=tmp)
            try:
                # Wait for LISTEN without consuming the server's single test connection.
                import time
                for _ in range(100):
                    rows=Path('/proc/net/tcp').read_text().splitlines()[1:]
                    if any(row.split()[1].endswith(f':{port:04X}') and row.split()[3]=='0A' for row in rows):break
                    if server.poll() is not None:self.fail('loopback iperf server exited before LISTEN')
                    time.sleep(.02)
                client=subprocess.run(['iperf3','-c','127.0.0.1','-p',str(port),'-t','1',
                                       '-u','-b','20K','-J','--get-server-output'],
                                      capture_output=True,text=True,timeout=10,cwd=tmp)
                self.assertEqual(client.returncode,0,client.stdout+client.stderr)
                data=json.loads(client.stdout)
                self.assertNotIn('error',data)
                self.assertTrue(data['server_output_json']['intervals'])
                self.assertGreater(data['server_output_json']['end']['sum_received']['bytes'],0)
                server.wait(timeout=5)
                self.assertFalse(list(Path(tmp).iterdir()))
            finally:
                if server.poll() is None:server.terminate();server.wait(timeout=5)


class RadioConfigs(unittest.TestCase):
    def fixture(self,root):
        import yaml
        repo=root/'repo';base=repo/'multi-ue';base.mkdir(parents=True)
        policy=repo/'benchmark/policies/B';policy.mkdir(parents=True)
        cfg={'log':{'filename':'logs/radio.log','all_level':'info'},
             'pcap':{'mac_enable':True,'mac_filename':'pcaps/mac.pcap'},
             'metrics':{'autostart_stdout_metrics':True,'enable_log':True,'enable_verbose':True},
             'cell_cfg':{'channel_bandwidth_MHz':20,'slicing':[
                 {'sst':1,'sd':66051,'sched_cfg':{'min_prb_policy_ratio':0,'max_prb_policy_ratio':100,'priority':10}},
                 {'sst':2,'sd':1122867,'sched_cfg':{'min_prb_policy_ratio':0,'max_prb_policy_ratio':100,'priority':200}}]}}
        for name in ('cu_cp.yml','cu_up.yml'):(base/name).write_text(yaml.safe_dump(cfg))
        (policy/'du_zmq.yml').write_text(yaml.safe_dump(cfg))
        for name in ('ue.conf','ue2.conf'):
            (base/name).write_text('[rf]\nsrate=23.04e6\n[rat.nr]\nssb_nr_arfcn=367450\n[log]\nfilename=logs/ue.log\nall_level=warning\nnas_level=info\n[pcap]\nenable=nas\nnas_filename=pcaps/nas.pcap\n')
        (base/'multi_ue_scenario.grc').write_text('flowgraph')
        return repo,policy/'du_zmq.yml',cfg

    def test_quiet_configs_disable_capture_and_preserve_radio_and_capacity_identity(self):
        import yaml
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);repo,source,original=self.fixture(root)
            before={str(p):sha256(p) for p in repo.rglob('*') if p.is_file()}
            out=quiet_radio_configs(repo,root/'config','B',load()['policies']['B'])
            effective=out/'du_zmq.yml'
            got=yaml.safe_load(effective.read_text())
            self.assertEqual(got['cell_cfg'],original['cell_cfg'])
            self.assertEqual(got['log']['filename'],os.devnull)
            self.assertFalse(got['pcap']['mac_enable'])
            self.assertFalse(got['metrics']['autostart_stdout_metrics'])
            for name in ('ue.conf','ue2.conf'):
                cfg=configparser.ConfigParser();cfg.read(out/name)
                self.assertEqual(cfg['pcap']['enable'],'none')
                self.assertEqual(cfg['log']['filename'],os.devnull)
                self.assertEqual(cfg['rat.nr']['ssb_nr_arfcn'],'367450')
            self.assertEqual(source_config(effective),source)
            with patch('slice_benchmark.radio.radio_processes',return_value=[{
                'pid':123,'argv':['odu','-c',str(effective)]}]),patch('slice_benchmark.radio.identity',return_value='pid-start'):
                du=active_du()
            self.assertEqual(du['invariant_sha256'],invariant_hash(source))
            self.assertEqual(du['sha256'],sha256(effective))
            self.assertEqual(du['policy'],'B')
            self.assertEqual(before,{str(p):sha256(p) for p in repo.rglob('*') if p.is_file()})
            effective.write_text(effective.read_text()+'# modified\n')
            with self.assertRaises(ValueError):source_config(effective)

    def test_custom_policy_values_are_applied_to_the_staged_du(self):
        import yaml
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            repo,source,original=self.fixture(root)
            cfg=load()
            cfg['policies']['B']['urllc']['priority']=120
            out=quiet_radio_configs(repo,root/'config','B',cfg['policies']['B'])
            effective=out/'du_zmq.yml'
            staged=yaml.safe_load(effective.read_text())['cell_cfg']['slicing']
            self.assertEqual(staged[1]['sched_cfg']['priority'],120)
            self.assertEqual(yaml.safe_load(source.read_text()),original)
            with patch('slice_benchmark.radio.radio_processes',return_value=[{
                    'pid':123,'argv':['odu','-c',str(effective)]}]), \
                 patch('slice_benchmark.radio.identity',return_value='pid-start'):
                self.assertEqual(active_du(cfg)['policy'],'B')
                with self.assertRaisesRegex(ValueError,'experiment.json'):
                    active_du(load())

    def test_default_radio_uses_quiet_configs_devnull_and_removes_only_its_runtime(self):
        from types import SimpleNamespace
        from slice_benchmark.radio import Radio
        from slice_benchmark.storage import discard as real_discard
        with tempfile.TemporaryDirectory() as tmp,ExitStack() as stack:
            root=Path(tmp);repo,source,cfg=self.fixture(root)
            runtime=root/'runtime';runtime.mkdir()
            control=root/'control';control.mkdir()
            owner=SimpleNamespace(pw_uid=os.getuid(),pw_gid=os.getgid(),pw_dir=str(root),pw_name='ubuntu')
            calls=[]
            def make_run(*args):
                with patch('os.geteuid',return_value=os.getuid()):return Run(*args)
            def discard(run):
                with patch('os.geteuid',return_value=os.getuid()):real_discard(run)
            def spawn(run,name,argv,output,**options):
                calls.append((name,argv,output))
                return SimpleNamespace(stdin=io.BytesIO(),poll=lambda:None,wait=lambda timeout:0)
            stack.enter_context(patch('slice_benchmark.radio.os.geteuid',return_value=0))
            stack.enter_context(patch('slice_benchmark.radio.pwd.getpwnam',return_value=owner))
            stack.enter_context(patch('slice_benchmark.radio.os.chown'))
            stack.enter_context(patch('slice_benchmark.radio.Run',side_effect=make_run))
            stack.enter_context(patch('slice_benchmark.radio.discard',side_effect=discard))
            stack.enter_context(patch.object(Run,'spawn',spawn))
            stack.enter_context(patch('slice_benchmark.radio.radio_processes',return_value=[]))
            stack.enter_context(patch('slice_benchmark.radio.check_pdu',return_value={'embb':'10.60.0.1','urllc':'10.60.128.1'}))
            stack.enter_context(patch('slice_benchmark.radio.active_du',return_value={'policy':'B'}))
            stack.enter_context(patch('slice_benchmark.radio.time.sleep'))
            with redirect_stdout(io.StringIO()):
                manager=Radio(repo,runtime,control,load())
                manager.start('B')
                self.assertEqual([x[0] for x in calls],['cp','up','du','gnu','ue','ue2'])
                self.assertTrue(all(x[2]==os.devnull for x in calls))
                self.assertFalse(list(runtime.glob('radio-*')))
                self.assertFalse((runtime/'radio').exists())
                self.assertTrue(all(any(v.startswith('CONFIG_DIR=') for v in x[1]) for x in calls))
                manager.stop()
            self.assertFalse(list((runtime/'.runtime').iterdir()))
            self.assertFalse(list((control/'work').rglob('state.json')))


if __name__=='__main__':unittest.main()

import importlib
import io
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from slice_benchmark.batch import run_batch
from slice_benchmark.config import load, trial_factors

BATCH_THRESHOLDS = load()['batch_thresholds_ms']
from slice_benchmark.report import analyze_probe, average_columns, average_line, average_values, text_report, write_report


class Batch(unittest.TestCase):
    def test_default_cooldown_and_batch_only_excludes_zero(self):
        self.assertEqual(load()['cooldown_s'],30)
        self.assertEqual(load(Path(__file__).parents[1]/'configs/experiment.json')['cooldown_s'],30)
        self.assertEqual(load()['batch_factors'],[.05,.10,.15,.20,.25])
        self.assertIn(0,trial_factors(load()))  # Standalone trial 0 remains supported.

    def exercise(self, failure=None, radio_change=False, missing_calibration=False, debug=True, fail_at=2, cfg=None, urllc=None):
        cfg = load() if cfg is None else cfg
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);control=root/'control';control.mkdir()
            calls=[]
            def measure(repo,root,cfg,control,policy,direction,factor,**options):
                calls.append((factor,options))
                # No round may be published before its final trial has returned.
                for table in (Path(root)/'exports').glob('batch-*/*C.txt'):
                    self.assertEqual(len(table.read_text().splitlines()), 1+(len(calls)-1)//len(cfg['batch_factors']))
                if failure and len(calls)==fail_at:
                    if callable(failure):failure()
                    else:raise failure
                name='unit-'+str(len(calls))
                archive=Path(root)/'exports'/(name+'-ran.tar.gz')
                if options['debug']:
                    archive.write_bytes(b'archive')
                report=Path(options['report_output']);report.mkdir(parents=True,exist_ok=True)
                for slice_name in ('embb', 'urllc'):
                    (report/f'rtt-{slice_name}.csv').write_text('seq,rtt_ms,urllc_overlap\n0,20,0\n')
                result=CompactReport().result(cfg['batch_thresholds_ms'])
                measurement=result['reports'][0]
                measurement.update(run=name,valid_for_comparison=True,
                    load_delivery={'received_mbps':factor,'lost_percent':2.5} if factor else None)
                measurement['manifest']['offered_mbps']=factor
                if options['urllc_load']:
                    measurement['urllc_load_delivery']={'received_mbps':.2,'lost_percent':1}
                result['status']='complete'
                if options['debug']:
                    (report/'summary.json').write_text(json.dumps(result))
                return report,measurement,average_values(measurement,bool(options['urllc_load']))
            identity_calls=[]
            def ready(*args):
                identity_calls.append(1)
                return {'pid':2 if radio_change and len(identity_calls)>2 else 1,'process_start':'original'}
            stream=io.StringIO()
            before_term=signal.getsignal(signal.SIGTERM)
            with patch('slice_benchmark.batch.require_host'),patch('slice_benchmark.batch.os.geteuid',return_value=0), \
                 patch('slice_benchmark.batch.require_ready_radio',side_effect=ready), \
                 patch('slice_benchmark.batch.require_iperf_preparation'), \
                 patch('slice_benchmark.batch.load_calibration',side_effect=ValueError('no calibration') if missing_calibration else None,
                       return_value={'run':'cal-original'}), \
                 patch('slice_benchmark.batch._readable_export'),patch('slice_benchmark.batch.trial',side_effect=measure), \
                 patch('sys.stdout',stream):
                ok=run_batch(tmp,tmp,cfg,control,'A','ul',debug=debug,urllc_load=urllc)
            self.assertEqual(signal.getsignal(signal.SIGTERM),before_term)
            records=[json.loads(p.read_text()) for p in (root/'exports').glob('batch-*/summary.json')] if (root/'exports').exists() else []
            summaries=[p.read_text() for p in sorted((root/'exports').glob('batch-*/*C.txt'),
                        key=lambda p:float(p.stem[:-1]))] if (root/'exports').exists() else []
            if not debug:
                self.assertFalse(records)
                self.assertFalse(list(root.rglob('*.tar.gz')))
                for batch in (root/'exports').glob('batch-*'):
                    self.assertTrue(all((rd/'rtt-embb.csv').is_file() and (rd/'rtt-urllc.csv').is_file()
                                        for rd in batch.glob('round-*')))
                    self.assertFalse(list(batch.rglob('summary.json')))
                self.assertFalse(list((root/'exports').glob('trial-*')))
                self.assertFalse(list(control.glob('batch-report-*')))
                if (control/'batch-progress.json').exists():
                    records=[json.loads((control/'batch-progress.json').read_text())]
            return ok,calls,records,stream.getvalue(),summaries

    def test_three_rounds_are_fifteen_ordered_trials_with_fresh_context(self):
        ok,calls,records,output,summaries=self.exercise()
        self.assertTrue(ok)
        self.assertEqual(records[0]['factors'],[.05,.10,.15,.20,.25])
        self.assertEqual([x[0] for x in calls],[.05,.10,.15,.20,.25]*3)
        self.assertEqual([x[1]['context']['repeat'] for x in calls],[1]*5+[2]*5+[3]*5)
        self.assertTrue(all(x[1]['strict_report'] for x in calls))
        self.assertEqual(records[0]['status'],'complete')
        self.assertEqual(len(records[0]['completed']),15)
        self.assertEqual(records[0]['written_rounds'],3)
        self.assertEqual(len(summaries),5)
        self.assertTrue(all(len(text.splitlines())==4 for text in summaries))
        for text in summaries:
            self.assertEqual(text.splitlines()[0],','.join(average_columns(False)))
            for row in text.splitlines()[1:]:
                self.assertEqual(len(row.split(',')),8)
                for cell in row.split(','):float(cell)
        self.assertNotIn('實驗中斷，錯誤',output)
        self.assertEqual(output.count('平均報告\n'),1)
        self.assertNotIn('已寫入',output)

    def test_custom_order_and_rounds_keep_fixed_summary_columns(self):
        cfg = dict(load(), batch_factors=[.2, 0, .08], batch_thresholds_ms=[125], batch_rounds=2)
        ok,calls,records,_,summaries=self.exercise(cfg=cfg)
        self.assertTrue(ok)
        self.assertEqual([call[0] for call in calls],[.2,0,.08]*2)
        self.assertEqual(records[0]['rounds'],2)
        self.assertEqual(records[0]['configuration']['batch_thresholds_ms'],[125])
        self.assertTrue(all(text.splitlines()[0]==','.join(average_columns(False)) for text in summaries))

    def test_default_retains_five_tables_and_per_condition_rtt(self):
        ok,calls,records,output,summaries=self.exercise(debug=False)
        self.assertTrue(ok)
        self.assertEqual(len(calls),15)
        self.assertTrue(all(not x[1]['debug'] for x in calls))
        self.assertEqual(records[0]['status'],'complete')
        self.assertTrue(all('archive' not in r for r in records[0]['completed']))
        self.assertTrue(all(len(text.splitlines())==4 for text in summaries))
        self.assertTrue(all('NaN' not in text for text in summaries))

    def test_dual_background_adds_only_two_receiver_columns(self):
        cfg = dict(load(), batch_factors=[0], batch_rounds=1)
        flow = {'bitrate_bps': 200000, 'start_s': 15, 'duration_s': 15}
        ok,_,_,_,summaries=self.exercise(cfg=cfg,debug=False,urllc=flow)
        self.assertTrue(ok)
        header,row=summaries[0].splitlines()
        self.assertEqual(header.split(','),average_columns(True))
        self.assertEqual(row.split(',')[-4:],['NaN','NaN','0.2','1'])

    def test_error_stops_remaining_conditions_and_preserves_completed_trial(self):
        ok,calls,records,output,summaries=self.exercise(RuntimeError('iperf failed'))
        self.assertFalse(ok);self.assertEqual(len(calls),2)
        self.assertEqual(records[0]['status'],'failed')
        self.assertEqual(len(records[0]['completed']),1)
        self.assertEqual(records[0]['error'],'iperf failed')
        self.assertEqual(output.splitlines().count('實驗中斷，錯誤'),1)
        self.assertEqual(records[0]['written_rounds'],0)
        self.assertTrue(all(len(text.splitlines())==1 for text in summaries))

    def test_failure_in_second_round_keeps_only_first_complete_round(self):
        ok,calls,records,output,summaries=self.exercise(RuntimeError('failed'),fail_at=8,debug=False)
        self.assertFalse(ok)
        self.assertEqual(records[0]['written_rounds'],1)
        self.assertTrue(all(len(text.splitlines())==2 for text in summaries))

    def test_ctrl_c_stops_batch_instead_of_continuing(self):
        ok,calls,records,output,_=self.exercise(KeyboardInterrupt())
        self.assertFalse(ok);self.assertEqual(len(calls),2)
        self.assertEqual(records[0]['status'],'interrupted')
        self.assertEqual(output.splitlines().count('實驗中斷，錯誤'),1)

    def test_radio_restart_is_detected_before_next_trial(self):
        ok,calls,records,output,_=self.exercise(radio_change=True)
        self.assertFalse(ok);self.assertEqual(len(calls),1)
        self.assertEqual(records[0]['status'],'failed')
        self.assertIn('RAN 已重啟',records[0]['error'])

    def test_sigterm_stops_batch_and_restores_handler(self):
        ok,calls,records,output,_=self.exercise(lambda:os.kill(os.getpid(),signal.SIGTERM))
        self.assertFalse(ok);self.assertEqual(len(calls),2)
        self.assertEqual(records[0]['status'],'interrupted')
        self.assertEqual(output.splitlines().count('實驗中斷，錯誤'),1)

    def test_missing_calibration_fails_before_first_load_trial(self):
        ok,calls,records,output,_=self.exercise(missing_calibration=True)
        self.assertFalse(ok);self.assertFalse(calls)
        self.assertEqual(output.splitlines().count('實驗中斷，錯誤'),1)


class CompactReport(unittest.TestCase):
    def result(self,thresholds=(10,20,50,1000)):
        rows=[{'event':'started'},{'event':'sent','seq':0,'phase':'measure','schedule_lag_ms':0},
              {'event':'sent','seq':1,'phase':'measure','schedule_lag_ms':0},
              {'event':'sample','seq':0,'phase':'measure','outcome':'reply','rtt_ms':20},
              {'event':'sample','seq':1,'phase':'measure','outcome':'timeout','deadline_ms':5000},
              {'event':'finished','scheduled':2}]
        probe=analyze_probe(rows,thresholds)
        return {'reports':[{'run':'unit-A','manifest':{'policy':'A','direction':'ul','offered_mbps':0},
                            'probes':{'embb':probe,'urllc':probe}}]}

    def test_numeric_batch_metrics_use_receiver_and_sent_denominators(self):
        report=self.result()['reports'][0]
        report['load_delivery']={'received_mbps':.41871689,'lost_percent':2.5}
        report['manifest']['offered_mbps']=.42
        values=average_values(report,False)
        self.assertEqual(list(values),average_columns(False))
        self.assertEqual(list(values.values()),[20,20,20,20,20,20,.41871689,2.5])
        report['load_delivery']=None
        with self.assertRaisesRegex(ValueError,'接收端'):average_values(report,False)
        report['manifest']['offered_mbps']=0
        zero=average_line(average_values(report,False))
        self.assertTrue(zero.endswith(',NaN,NaN\n'))
        self.assertNotIn('%',zero)

    def test_timeout_counts_in_thresholds_but_not_successful_rtt(self):
        result=self.result();p=result['reports'][0]['probes']['embb']['phases']['measure']
        self.assertEqual(p['successful_rtt_ms']['n'],1)
        self.assertEqual(p['successful_rtt_ms']['p50'],20)
        self.assertEqual([x['per_sent'] for x in p['thresholds']],[1,.5,.5,.5])
        text=text_report(result)
        self.assertEqual(len(text.splitlines()),5)
        self.assertTrue(text.startswith('unit-A | 政策 A | UL | 負載 0 Mbps'))
        self.assertIn('embb: 1/2；RTT p50=20.00 ms，p95=20.00 ms，max=20.00 ms',text)
        self.assertIn('1000ms: 50.0%',text)

    def test_no_html_is_created_and_stale_html_is_removed(self):
        with tempfile.TemporaryDirectory() as tmp,patch('slice_benchmark.report.analyze',return_value=self.result()),patch('builtins.print'):
            out=Path(tmp);(out/'report.html').write_text('old html')
            write_report([],out)
            self.assertFalse((out/'report.html').exists())
            self.assertTrue((out/'report.txt').exists())
            self.assertTrue((out/'summary.json').exists())

    def test_percentages_round_to_one_decimal_as_requested(self):
        from slice_benchmark.report import _rate
        self.assertEqual(_rate(1/3000),'0.0%')
        self.assertEqual(_rate(2/3000),'0.1%')
        self.assertEqual(_rate(0),'0.0%')

    def test_readable_export_does_not_require_html(self):
        from slice_benchmark.workflow import readable_report
        with tempfile.TemporaryDirectory() as tmp,patch('slice_benchmark.workflow.os.geteuid',return_value=0),patch('slice_benchmark.workflow._readable_export'):
            p=Path(tmp)
            for name in ('report.txt','summary.json'):(p/name).write_text('x')
            readable_report(p,p)


class EarlyFailure(unittest.TestCase):
    def check(self,code):
        from slice_benchmark.cli import condition
        with tempfile.TemporaryDirectory() as tmp:
            directory=Path(tmp)
            state={'prepared':True,'stage':2,'processes':{}}
            def spawn(name,argv,output):
                state['processes'][name]={'pid':123,'start':'start'}
                return SimpleNamespace(poll=lambda:code)
            stop=[]
            run=SimpleNamespace(name='unit-run',role='server',state=state,directory=directory,spawn=spawn,stop=lambda names:stop.append(names))
            args=SimpleNamespace(stage=2,du_config=None,policy='A',seconds=300,warmup=30,bitrate_mbps=0,
                                 direction='ul',camera_profile='off',status_url='http://example/status')
            cfg=dict(load(), duration_s=300, warmup_s=30, cooldown_s=30, probe_hz=10,
                     request_timeout_s=5, max_pending=64)
            with patch('slice_benchmark.cli.time.sleep') as sleep:
                with self.assertRaises(RuntimeError):condition(args,cfg,run)
                sleep.assert_not_called()
            self.assertTrue(stop)

    def test_nonzero_exit_stops_without_waiting_for_300_seconds(self):self.check(1)
    def test_zero_exit_without_finished_record_is_also_a_failure(self):self.check(0)


if __name__=='__main__':unittest.main()

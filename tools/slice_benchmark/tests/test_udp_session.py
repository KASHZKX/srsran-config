import argparse
import asyncio
from contextlib import ExitStack
import io
import json
import os
from pathlib import Path
import socket
import shutil
import subprocess
import signal
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from slice_benchmark import probe
from slice_benchmark.common import atomic_json, read_rows
from slice_benchmark.report import analyze_probe, compare_policies
from slice_benchmark.udp_session import background_coverage, reconcile


def capture_rows(order,late=()):
    token='ff'*16
    tx=[dict(event='started',run='offline-test',slice='embb',token=token,worker_pid=1,
             start_mono_ns=0,rate_hz=100,duration_s=.03,warmup_s=0,cooldown_s=0,timeout_s=5,payload_bytes=150)]
    for seq in range(3):
        tx.append(dict(event='sent',seq=seq,phase='measure',send_wall_ns=seq+1,
                       send_mono_ns=seq*10000000,scheduled_mono_ns=seq*10000000,schedule_lag_ms=0))
    tx.append(dict(event='finished',scheduled=3))
    rx=[dict(event='started',token=token,worker_pid=2)]
    for seq in order:
        rx.append(dict(event='received',token=token,seq=seq,t1_wall_ns=seq+1,
            receive_mono_ns=seq*10000000+(5000000000 if seq in late else 20000000),
            receive_wall_ns=seq+1+20000000,t2_wall_ns=2,t3_wall_ns=102,processing_ns=100))
    rx.append(dict(event='finished'))
    return tx,rx


class Offline(unittest.TestCase):
    def test_sigint_process_group_saves_partial_capture_and_reaps_workers(self):
        from slice_benchmark.lifecycle import tool_command,identity
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp);output=p/'interrupted.jsonl'
            child=subprocess.Popen(tool_command('udp','--run','sigint-test','--slice','embb',
                '--bind','127.0.0.1','--host','127.0.0.1','--port',22100,'--output',output,
                '--seconds',60,'--warmup',0,'--cooldown',0),start_new_session=True,
                stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            try:
                until=time.monotonic()+8
                while not output.with_suffix('.ready.json').exists():
                    self.assertLess(time.monotonic(),until)
                    self.assertIsNone(child.poll());time.sleep(.02)
                ready=json.loads(output.with_suffix('.ready.json').read_text())
                os.killpg(child.pid,signal.SIGINT)
                child.wait(timeout=8)
                self.assertIsNone(identity(ready['sender_pid']))
                self.assertIsNone(identity(ready['receiver_pid']))
                rows=list(read_rows(output))
                self.assertFalse(rows[0]['capture_complete'])
                self.assertEqual(rows[-1]['event'],'incomplete')
            finally:
                if child.poll() is None:os.killpg(child.pid,signal.SIGKILL);child.wait(timeout=3)

    def test_manifest_expected_count_is_enforced_even_when_sender_completed_its_own_schedule(self):
        import copy
        from slice_benchmark.report import analyze
        tx,rx=capture_rows([0,1,2]);tx[-1]['cooldown_mono_ns']=30000000
        rows=reconcile(tx,rx)
        other=copy.deepcopy(rows);other[0].update(worker_pid=3,receiver_pid=4)
        manifest=dict(run='offline-test',stage=1,policy='A',direction='ul',offered_mbps=0,
            probe_design='decoupled-v1',start_mono_ns=0,cooldown_mono_ns=30000000,
            expected_measure_packets=3,probe_profile=dict(design='decoupled-v1',rate_hz=100,
                payload_bytes=150,duration_s=.03,warmup_s=0,cooldown_s=0,timeout_s=5))
        files={('offline-test','ran','probe-embb.jsonl'):'\n'.join(map(json.dumps,rows)).encode(),
               ('offline-test','ran','probe-urllc.jsonl'):'\n'.join(map(json.dumps,other)).encode()}
        def analyze_one():
            files['offline-test','ran','manifest.json']=json.dumps(manifest).encode()
            with patch('slice_benchmark.report._load_files',return_value=files):
                return analyze(['not-a-summary'])['reports'][0]
        self.assertTrue(analyze_one()['valid_for_comparison'])
        manifest['expected_measure_packets']=6000
        invalid=analyze_one()
        self.assertFalse(invalid['valid_for_comparison'])
        self.assertIn('actual probe profile differs from the requested experiment',invalid['invalid_reasons'])

    def test_missing_sends_are_invalid_but_network_timeouts_are_valid(self):
        tx,rx=capture_rows([])
        result=analyze_probe(reconcile(tx,rx),[10,1000])
        self.assertTrue(result['quality']['valid'])
        self.assertEqual(result['phases']['measure']['timeout'],3)
        tx[2]=dict(event='sample',seq=1,phase='measure',outcome='unsent_schedule')
        result=analyze_probe(reconcile(tx,rx),[10,1000])
        self.assertFalse(result['quality']['valid'])
        self.assertEqual(result['phases']['measure']['sent'],2)
        self.assertEqual(result['phases']['measure']['scheduled'],3)

    def test_processing_and_adjusted_rtt_are_secondary_metrics(self):
        tx,rx=capture_rows([0,1,2])
        result=analyze_probe(reconcile(tx,rx),[10,50])['phases']['measure']
        self.assertEqual(result['successful_rtt_ms']['p50'],20)
        self.assertAlmostEqual(result['reflector_processing_ms']['p50'],.0001)
        self.assertAlmostEqual(result['adjusted_rtt_ms']['p50'],19.9999)

    def test_wrong_token_and_timestamp_do_not_complete_a_request(self):
        tx,rx=capture_rows([0,1,2])
        rx[1]['token']='bad'
        rx[2]['t1_wall_ns']=999
        result=analyze_probe(reconcile(tx,rx),[50])
        self.assertEqual(result['phases']['measure']['reply'],1)
        self.assertEqual(result['total']['invalid_reply'],2)
        rx[0]['token']='bad'
        with self.assertRaises(ValueError):reconcile(tx,rx)

    def test_invalid_runs_are_excluded_from_policy_comparison(self):
        self.assertEqual(compare_policies([{'valid_for_comparison':False}]),[])

    def test_different_probe_designs_and_rates_do_not_mix_in_policy_comparison(self):
        import copy
        tx,rx=capture_rows([0,1,2])
        probe_result=analyze_probe(reconcile(tx,rx),[50])
        reports=[dict(run=name,manifest=dict(stage=1,policy=name,direction='ul',offered_mbps=0,
                    probe_profile=dict(design='decoupled-v1',rate_hz=100)),
                    probes={'embb':probe_result}) for name in ('A','B')]
        self.assertEqual(len(compare_policies(reports)),1)
        changed=copy.deepcopy(reports)
        changed[1]['manifest']['probe_profile']['rate_hz']=10
        self.assertEqual(compare_policies(changed),[])
        del changed[1]['manifest']['probe_profile']
        self.assertEqual(compare_policies(changed),[])

    def test_background_requires_full_measured_window(self):
        now_wall,now_mono=time.time_ns(),time.monotonic_ns()
        offset=now_wall-now_mono
        data={'start':{'timestamp':{'timesecs':int(now_wall/1e9)}},'intervals':[{'sum':{'end':74}}]}
        anchor=dict(wall_ns=now_wall,mono_ns=now_mono)
        self.assertTrue(background_coverage(data,anchor,now_mono+12_000_000_000,now_mono+72_000_000_000)['valid'])
        self.assertFalse(background_coverage(data,anchor,now_mono,now_mono+72_000_000_000)['valid'])
        self.assertFalse(background_coverage({},anchor,now_mono,now_mono+1)['valid'])


class Processes(unittest.IsolatedAsyncioTestCase):
    async def test_cooldown_only_receives_delayed_main_replies(self):
        class Delayed(asyncio.DatagramProtocol):
            def connection_made(self,transport):self.transport=transport;self.sent=[]
            def datagram_received(self,data,peer):
                self.sent.append(time.monotonic_ns())
                response,token,seq,t1,*_=probe.unpack(data)
                asyncio.get_running_loop().call_later(.25,self.transport.sendto,
                    probe.packet(token,seq,t1,time.time_ns(),time.time_ns(),0,True),peer)
        transport,reflector=await asyncio.get_running_loop().create_datagram_endpoint(Delayed,local_addr=('127.0.0.1',0))
        try:
            with tempfile.TemporaryDirectory() as tmp:
                output=Path(tmp)/'receive-only.jsonl'
                args=argparse.Namespace(run='receive-only-test',slice='embb',output=str(output),
                    rate=100,seconds=.15,warmup=0,cooldown=.5,timeout=.5,bind='127.0.0.1',host='127.0.0.1',
                    port=transport.get_extra_info('sockname')[1])
                began=time.monotonic()
                await probe.udp(args)
                elapsed=time.monotonic()-began
                rows=list(read_rows(output));sent=[r for r in rows if r['event']=='sent']
                replies=[r for r in rows if r.get('outcome')=='reply']
                self.assertGreater(len(replies),0)
                self.assertTrue(all(r['phase']=='measure' for r in sent+replies))
                self.assertEqual(len(sent),len(reflector.sent))
                self.assertLessEqual(len(sent),15)
                self.assertEqual(rows[-1]['scheduled'],15)
                self.assertTrue(all(r['send_mono_ns']<rows[0]['start_mono_ns']+150000000 for r in sent))
                self.assertEqual(analyze_probe(rows,[1000])['phases']['cooldown']['scheduled'],0)
                self.assertGreaterEqual(elapsed,.65)
        finally:transport.close()

    async def test_no_replies_do_not_throttle_sender_and_two_workers_are_distinct(self):
        transport,_=await asyncio.get_running_loop().create_datagram_endpoint(
            asyncio.DatagramProtocol,local_addr=('127.0.0.1',0))
        try:
            with tempfile.TemporaryDirectory() as tmp:
                args=argparse.Namespace(run='blackhole-test',slice='embb',output=str(Path(tmp)/'probe.jsonl'),
                    rate=100,seconds=2,warmup=0,cooldown=0,timeout=3,
                    bind='127.0.0.1',host='127.0.0.1',port=transport.get_extra_info('sockname')[1])
                await probe.udp(args)
                rows=list(read_rows(args.output))
                start=rows[0]
                self.assertNotEqual(start['worker_pid'],start['receiver_pid'])
                self.assertNotEqual(start['worker_pid'],os.getpid())
                sends=[r for r in rows if r['event']=='sent']
                self.assertGreater(len(sends),64)
                self.assertEqual(sum(r.get('outcome')=='timeout' for r in rows),len(sends))
                self.assertFalse(any(r.get('outcome')=='unsent_capacity' for r in rows))
        finally:transport.close()

    async def test_cancelled_session_reaps_both_workers(self):
        from slice_benchmark.lifecycle import identity
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp);output=p/'probe.jsonl'
            args=argparse.Namespace(run='cancel-test',slice='embb',output=str(output),rate=100,
                seconds=60,warmup=0,cooldown=10,timeout=5,bind='127.0.0.1',host='127.0.0.1',
                port=22100,start_file=str(p/'not-started.json'))
            task=asyncio.create_task(probe.udp(args))
            try:
                until=time.monotonic()+10
                while not output.with_suffix('.ready.json').exists():
                    self.assertLess(time.monotonic(),until)
                    await asyncio.sleep(.02)
                ready=json.loads(output.with_suffix('.ready.json').read_text())
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):await task
                self.assertIsNone(identity(ready['sender_pid']))
                self.assertIsNone(identity(ready['receiver_pid']))
                rows=list(read_rows(output))
                self.assertFalse(rows[0]['capture_complete'])
                self.assertEqual(rows[-1]['event'],'incomplete')
            finally:
                if not task.done():task.cancel()
                await asyncio.gather(task,return_exceptions=True)

    async def test_both_ue_sessions_wait_for_the_same_start_gate(self):
        transport,_=await asyncio.get_running_loop().create_datagram_endpoint(
            lambda:probe.Echo(type('NullLog',(),{'write':lambda *args,**kw:None})()),local_addr=('127.0.0.1',0))
        try:
            with tempfile.TemporaryDirectory() as tmp:
                p=Path(tmp);gate=p/'start.json';tasks=[]
                for name in ('embb','urllc'):
                    args=argparse.Namespace(run='shared-start-test',slice=name,output=str(p/(name+'.jsonl')),
                        rate=100,seconds=.15,warmup=0,cooldown=.03,timeout=.1,
                        bind='127.0.0.1',host='127.0.0.1',port=transport.get_extra_info('sockname')[1],start_file=str(gate))
                    args.keep_raw = name=='urllc'
                    tasks.append(asyncio.create_task(probe.udp(args)))
                try:
                    until=time.monotonic()+10
                    while not all((p/(name+'.ready.json')).exists() for name in ('embb','urllc')):
                        self.assertLess(time.monotonic(),until)
                        await asyncio.sleep(.02)
                    start=time.monotonic_ns()+200000000
                    atomic_json(gate,dict(run='shared-start-test',start_mono_ns=start,cooldown_mono_ns=start+150000000))
                    for name in ('embb','urllc'):
                        self.assertFalse((p/(name+'.tx.jsonl')).exists())
                        self.assertFalse((p/(name+'.rx.jsonl')).exists())
                    await asyncio.gather(*tasks)
                    for name in ('embb','urllc'):
                        rows=list(read_rows(p/(name+'.jsonl')))
                        self.assertEqual((p/(name+'.tx.jsonl')).exists(),name=='urllc')
                        self.assertEqual((p/(name+'.rx.jsonl')).exists(),name=='urllc')
                        self.assertEqual(rows[0]['start_mono_ns'],start)
                        self.assertEqual(rows[0]['expected_measure'],15)
                        self.assertFalse(any(r.get('phase') in ('warmup','cooldown') for r in rows))
                        self.assertTrue(any(r.get('outcome')=='reply' for r in rows))
                finally:
                    for task in tasks:
                        if not task.done():task.cancel()
                    await asyncio.gather(*tasks,return_exceptions=True)
        finally:transport.close()

    async def test_cancellation_after_sending_keeps_partial_counts_not_premature_timeouts(self):
        transport,_=await asyncio.get_running_loop().create_datagram_endpoint(
            asyncio.DatagramProtocol,local_addr=('127.0.0.1',0))
        try:
            with tempfile.TemporaryDirectory() as tmp:
                output=Path(tmp)/'partial.jsonl'
                args=argparse.Namespace(run='partial-test',slice='embb',output=str(output),
                    rate=100,seconds=60,warmup=0,cooldown=0,timeout=5,bind='127.0.0.1',host='127.0.0.1',
                    port=transport.get_extra_info('sockname')[1])
                task=asyncio.create_task(probe.udp(args))
                try:
                    until=time.monotonic()+5
                    while not output.with_suffix('.ready.json').exists():
                        self.assertLess(time.monotonic(),until);await asyncio.sleep(.01)
                    await asyncio.sleep(.25)
                    self.assertFalse(output.with_suffix('.tx.jsonl').exists())
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):await task
                    rows=list(read_rows(output))
                    self.assertTrue(any(r['event']=='sent' for r in rows))
                    self.assertFalse(any(r.get('outcome')=='timeout' for r in rows))
                    self.assertTrue(any(r.get('outcome')=='unfinished' for r in rows))
                    self.assertFalse(analyze_probe(rows,[10])['quality']['valid'])
                finally:
                    if not task.done():task.cancel()
                    await asyncio.gather(task,return_exceptions=True)
        finally:transport.close()


@unittest.skipUnless(shutil.which('iperf3'), 'iperf3 is not installed')
class ThreeFlows(unittest.TestCase):
    def test_real_iperf_and_two_probes_share_windows_and_quiet_cooldown(self):
        self.exercise('ul')

    def test_reverse_background_keeps_probes_and_full_coverage(self):
        self.exercise('dl')

    def exercise(self,direction):
        import yaml
        from slice_benchmark.cli import condition
        from slice_benchmark.config import load
        from slice_benchmark.lifecycle import Run,tool_command
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)
            with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as s:
                s.bind(('127.0.0.1',0));echo_port=s.getsockname()[1]
            with socket.socket() as s:
                s.bind(('127.0.0.1',0));iperf_port=s.getsockname()[1]
            cfg=load()
            policy=p/'du.yml'
            policy.write_text(yaml.safe_dump({'cell_cfg':{'slicing':[
                {'sched_cfg':cfg['policies']['A'][name]}
                for name in ('embb','urllc')]}}))
            cmdline=p/'cmdline';cmdline.write_bytes(b'/test/odu\0-c\0'+str(policy).encode()+b'\0')
            cfg.update(probe_payload_bytes=192, embb_iperf_payload_bytes=1000, camera_dn='127.0.0.1',mec='127.0.0.1',echo_port=echo_port,
                iperf_port=iperf_port,duration_s=.16,warmup_s=0,cooldown_s=.2,request_timeout_s=.1)
            services=[subprocess.Popen(tool_command('echo','--bind','127.0.0.1','--port',echo_port,
                        '--output',os.devnull,'--seconds',20,'--payload-bytes',192),stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL),
                      subprocess.Popen(['iperf3','-s','-1','-B','127.0.0.1','-p',str(iperf_port),'-J'],
                        stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)]
            try:
                until=time.monotonic()+5
                while True:
                    udp=Path('/proc/net/udp').read_text().splitlines()[1:]
                    tcp=Path('/proc/net/tcp').read_text().splitlines()[1:]
                    if (any(r.split()[1].endswith(f':{echo_port:04X}') for r in udp)
                        and any(r.split()[1].endswith(f':{iperf_port:04X}') and r.split()[3]=='0A' for r in tcp)):break
                    self.assertLess(time.monotonic(),until)
                    time.sleep(.01)
                run=Run(p,'three-flow-test','ran');run.state.update(prepared=True,stage=1)
                args=argparse.Namespace(stage=1,du_config=str(policy),policy='A',seconds=None,warmup=None,
                                       bitrate_mbps=.02,direction=direction,status_url=None,camera_profile='off')
                real_spawn=run.spawn
                def spawn(name,argv,output):
                    self.assertEqual(argv[:3],['ip','netns','exec'])
                    return real_spawn(name,argv[4:],output)
                with patch.object(run,'spawn',side_effect=spawn),patch('slice_benchmark.lifecycle.pdu',return_value='127.0.0.1'), \
                     patch('slice_benchmark.cli.Path.glob',return_value=[cmdline]):
                    condition(args,cfg,run)
                returned=time.monotonic_ns()
                manifest=json.loads((run.directory/'manifest.json').read_text())
                self.assertTrue(manifest['background_coverage']['valid'])
                self.assertEqual(manifest['probe_profile']['payload_bytes'], 192)
                self.assertEqual(json.loads((run.directory/'iperf-client.json').read_text())
                                 ['start']['test_start']['blksize'], 1000)
                self.assertGreaterEqual(manifest['cooldown_mono_ns'],manifest['start_mono_ns']+160000000)
                self.assertGreaterEqual(returned,manifest['cooldown_mono_ns']+200000000)
                ports=[]
                for name in ('embb','urllc'):
                    rows=list(read_rows(run.directory/f'probe-{name}.jsonl'))
                    self.assertEqual(rows[0]['start_mono_ns'],manifest['start_mono_ns'])
                    self.assertEqual(rows[0]['expected_measure'],4)
                    self.assertEqual(rows[0]['payload_bytes'],192)
                    self.assertNotEqual(rows[0]['worker_pid'],rows[0]['receiver_pid'])
                    self.assertTrue(any(r.get('outcome')=='reply' for r in rows))
                    ports.append(rows[0]['local_address'][1])
                self.assertNotEqual(ports[0],ports[1])
                self.assertFalse(run.state['processes'])
            finally:
                for service in services:
                    if service.poll() is None:service.terminate()
                    service.wait(timeout=5)


if __name__=='__main__':unittest.main()

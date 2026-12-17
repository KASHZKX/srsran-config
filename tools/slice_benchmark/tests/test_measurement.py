import argparse
import asyncio
import importlib.util
import json
from pathlib import Path
import socket
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from slice_benchmark import probe
from slice_benchmark.common import read_rows
from slice_benchmark.config import load
from slice_benchmark.lifecycle import Run, identity
from slice_benchmark.policies import generate


class MemoryLog:
    def __init__(self):
        self.rows = []
    def write(self, event, **fields):
        self.rows.append(dict(event=event, **fields))


class Measurement(unittest.IsolatedAsyncioTestCase):
    async def test_udp_roundtrip_and_exact_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = MemoryLog()
            transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
                lambda: probe.Echo(log), local_addr=('127.0.0.1', 0))
            port = transport.get_extra_info('sockname')[1]
            args = argparse.Namespace(run='loopback-test', output=str(Path(tmp)/'udp.jsonl'),
                    timeout=1, max_pending=64, bind='127.0.0.1', host='127.0.0.1', port=port,
                    slice='urllc', rate=20, seconds=.25, warmup=0)
            try:
                await probe.udp(args)
            finally:
                transport.close()
            rows = list(read_rows(args.output))
            replies = [r for r in rows if r.get('outcome') == 'reply']
            sent = [r for r in rows if r['event'] == 'sent']
            unsent = [r for r in rows if r.get('outcome', '').startswith('unsent_')]
            timed_out = [r for r in rows if r.get('outcome') == 'timeout']
            self.assertEqual(len(sent) + len(unsent), 5)
            self.assertEqual(len(replies) + len(timed_out), len(sent))
            self.assertGreater(len(replies), 0)
            self.assertTrue(all(r['rtt_ms'] >= r['remote_processing_ms'] for r in replies))
            self.assertEqual(len(probe.packet(b'x'*16, 0, 123)), 150)
            self.assertTrue(all(r['bytes'] == 150 for r in log.rows if 'bytes' in r))

    async def test_reordering_duplicate_timeout_and_late(self):
        from slice_benchmark.tests.test_udp_session import capture_rows
        from slice_benchmark.udp_session import reconcile
        tx, rx = capture_rows([1,0,1,2], late={2})
        rows = reconcile(tx,rx)
        self.assertEqual([r['seq'] for r in rows if r.get('outcome')=='reply'],[0,1])
        self.assertEqual(sum(r['event']=='duplicate_or_unknown' for r in rows),1)
        self.assertEqual(sum(r['event']=='reordered' for r in rows),1)
        self.assertEqual(sum(r.get('outcome')=='timeout' for r in rows),1)
        self.assertEqual(sum(r['event']=='late' for r in rows),1)

    async def test_fixed_schedule_records_missed_slots_without_burst(self):
        log, sent = MemoryLog(), []
        def send(seq, due, phase):
            sent.append(seq)
            if seq == 0:
                time.sleep(.08)
        count = await probe.schedule(send, log, .15, 0, 50)
        missed = [r for r in log.rows if r.get('outcome') == 'unsent_schedule']
        self.assertGreater(len(missed), 0)
        self.assertEqual(len(missed) + len(sent), count)

    async def test_remote_clock_step_keeps_rtt_and_absolute_deadline_rejects_late(self):
        from slice_benchmark.tests.test_udp_session import capture_rows
        from slice_benchmark.udp_session import reconcile
        tx, rx = capture_rows([0,1],late={1})
        rx[1]['t3_wall_ns']=-1000000
        rows=reconcile(tx,rx)
        reply=next(r for r in rows if r.get('outcome')=='reply')
        self.assertTrue(reply['clock_jump_suspected'])
        self.assertEqual(reply['rtt_ms'],20)
        self.assertEqual(sum(r.get('outcome')=='timeout' for r in rows),2)
        self.assertEqual(sum(r['event']=='late' for r in rows),1)

    async def test_http_timeout_does_not_serialize_schedule(self):
        handlers = set()
        async def respond(reader, writer):
            task = asyncio.current_task()
            handlers.add(task)
            try:
                await reader.readuntil(b'\r\n\r\n')
                await asyncio.sleep(.15)
                writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: 16\r\n\r\n{"success":true}')
                await writer.drain()
            except (OSError, asyncio.IncompleteReadError):
                pass
            finally:
                writer.close()
                handlers.discard(task)
        with tempfile.TemporaryDirectory() as tmp:
            server = await asyncio.start_server(respond, '127.0.0.1', 0)
            port = server.sockets[0].getsockname()[1]
            args = argparse.Namespace(run='http-test', output=str(Path(tmp)/'http.jsonl'),
                    url=f'http://127.0.0.1:{port}/status', rate=50, seconds=.12, warmup=0,
                    timeout=.04, max_pending=64, bind=None)
            async with server:
                # Exercise HTTP concurrency independently of host scheduling jitter.
                # Fixed-period missed-slot accounting is covered separately above.
                async def concurrent_schedule(send, log, *schedule_args):
                    send(0, time.monotonic_ns(), 'measure')
                    send(1, time.monotonic_ns(), 'measure')
                    return 2
                with patch.object(probe, 'schedule', concurrent_schedule):
                    await probe.http(args)
            await asyncio.gather(*list(handlers), return_exceptions=True)
            rows = list(read_rows(args.output))
            self.assertEqual(sum(r['event'] == 'sent' for r in rows), 2)
            self.assertEqual(sum(r.get('outcome') == 'timeout' for r in rows), 2)


class Ownership(unittest.TestCase):
    def test_cleanup_does_not_signal_recycled_pid(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Run(tmp, 'test-run', 'user')
            run.state['processes']['old'] = dict(pid=123, start='old')
            with patch('slice_benchmark.lifecycle.identity', return_value='different'), \
                 patch('slice_benchmark.lifecycle.os.killpg') as kill:
                run.cleanup()
                run.cleanup()
                kill.assert_not_called()
            self.assertEqual(run.state['processes'], {})

    def test_policy_factors_and_other_config_are_fixed(self):
        import yaml
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)/'base.yml'
            source = dict(cell_cfg=dict(channel_bandwidth_MHz=10, slicing=[
                dict(sst=1, sd=66051, sched_cfg={}), dict(sst=2, sd=1122867, sched_cfg={})]),
                ru_sdr=dict(srate=11.52), log=dict(filename='logs/du.log'))
            base.write_text(yaml.safe_dump(source))
            output = Path(tmp)/'policies'
            generate(base, output)
            normalized = []
            for name, expected in load()['policies'].items():
                cfg = yaml.safe_load((output/name/'du_zmq.yml').read_text())
                if expected['embb'] is None:
                    # Single slice: the whole slicing section is removed, nothing else changes.
                    self.assertNotIn('slicing', cfg['cell_cfg'])
                else:
                    for slice_cfg, key in zip(cfg['cell_cfg'].pop('slicing'), ('embb','urllc')):
                        self.assertEqual(slice_cfg.pop('sched_cfg'), expected[key])
                normalized.append(cfg)
            self.assertTrue(all(cfg == normalized[0] for cfg in normalized))
            self.assertEqual(base.read_text(), (output/'original-du_zmq.yml').read_text())


if __name__ == '__main__':
    unittest.main()

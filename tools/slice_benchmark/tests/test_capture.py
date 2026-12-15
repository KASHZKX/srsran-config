import asyncio
import json
import multiprocessing as mp
import os
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from slice_benchmark.capture import Capture, SENT, RECEIVED, ROW
from slice_benchmark.udp_session import sender, receiver, reconcile
from slice_benchmark.probe import packet


class MemoryCapture(unittest.TestCase):
    def test_fixed_capacity_drops_records_without_waiting_or_growing(self):
        ctx=mp.get_context('fork');capture=Capture(ctx,2)
        try:
            size=len(capture.data)
            for seq in range(5):capture.append(SENT,seq,mono=seq,operation_ns=7)
            self.assertEqual(capture.count.value,2)
            self.assertEqual(capture.overflow.value,3)
            self.assertEqual(len(capture.data),size)
            rows=list(capture.rows())
            self.assertEqual(rows[0][10],7)
            self.assertGreaterEqual(rows[0][11],0)
        finally:capture.close()

    def test_sender_and_receiver_hot_paths_do_not_open_files_or_serialize_json(self):
        ctx=mp.get_context('fork');tx=Capture(ctx,10);rx=Capture(ctx,10)
        go,cool,ready=(ctx.Event() for _ in range(3));go.set();cool.set()
        start,cooling,stop=(ctx.Value('q',0) for _ in range(3))
        token=b'x'*16
        class Socket:
            def send(self,data):self.sent=data;return len(data)
            def recv(self,size):
                stop.value=time.monotonic_ns()-1
                return packet(token,0,1,2,3,1,True)
            def close(self):pass
        sock=Socket()
        async def schedule(send,log,*args,**kwargs):
            for seq in range(3):send(seq,time.monotonic_ns(),'measure')
            return 3
        options=dict(run='memory-test',slice='embb',rate=100,seconds=.03,warmup=0,cooldown=0,timeout=5,payload_bytes=150)
        try:
            with patch('builtins.open',side_effect=AssertionError('file write during capture')), \
                 patch('pathlib.Path.open',side_effect=AssertionError('file write during capture')), \
                 patch('json.dumps',side_effect=AssertionError('JSON during capture')), \
                 patch('slice_benchmark.probe.schedule',schedule):
                sender(sock,options,token,start,go,cooling,cool,ready,tx)
                with patch('slice_benchmark.udp_session.select.select',return_value=([sock],[],[])):
                    receiver(sock,token,stop,ready,rx)
            self.assertEqual(sum(r[0]==SENT for r in tx.rows()),3)
            self.assertEqual(sum(r[0]==RECEIVED for r in rx.rows()),1)
            self.assertEqual(tx.stage.value,5)
            self.assertEqual(rx.stage.value,2)
        finally:tx.close();rx.close()

    def test_partial_reconciliation_keeps_expired_and_unfinished_separate(self):
        from slice_benchmark.tests.test_udp_session import capture_rows
        tx,rx=capture_rows([])
        tx=tx[:-1];rx=rx[:-1]
        # Only seq0 has actually reached its deadline when collection is stopped.
        rows=reconcile(tx,rx,allow_incomplete=True,cutoff_ns=5_000_000_000)
        self.assertEqual(sum(r.get('outcome')=='timeout' for r in rows),1)
        self.assertEqual(sum(r.get('outcome')=='unfinished' for r in rows),2)
        self.assertEqual(rows[-1]['event'],'incomplete')
        self.assertFalse(rows[0]['capture_complete'])


if __name__=='__main__':unittest.main()

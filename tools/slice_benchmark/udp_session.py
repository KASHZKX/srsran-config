"""Independent UDP TX/RX workers; sequence matching happens only after capture."""
import asyncio
import hashlib
import json
import math
import multiprocessing as mp
import os
from pathlib import Path
import select
import signal
import socket
import time

from .common import atomic_json, run_id


def worker_signals():
    # Do not inherit asyncio.run's parent-task SIGINT callback across fork.
    if mp.current_process().name != 'MainProcess':
        signal.signal(signal.SIGINT,signal.SIG_DFL)
        signal.signal(signal.SIGTERM,signal.SIG_DFL)


def background_coverage(data, anchor, measure_start, measure_end):
    """Conservative coverage using iperf's whole-second test timestamp and intervals."""
    now_wall, now_mono = time.time_ns(), time.monotonic_ns()
    offsets = (anchor['wall_ns']-anchor['mono_ns'], now_wall-now_mono)
    try:
        stamp = data['start']['timestamp']['timesecs']
        end = max(i['sum']['end'] for i in data['intervals'])
        earliest = int(stamp*1e9)-max(offsets)-1_000_000
        latest = int((stamp+1)*1e9)-min(offsets)+1_000_000
        covered = (math.isfinite(end) and end>0 and abs(offsets[1]-offsets[0])<1e9
                   and latest<=measure_start and earliest+round(end*1e9)>=measure_end)
        return dict(valid=bool(covered), earliest_start_mono_ns=earliest,
                    latest_start_mono_ns=latest, duration_s=end,
                    measure_start_mono_ns=measure_start, measure_end_mono_ns=measure_end,
                    method='iperf test timestamp bounded to one second; paired local clocks')
    except (KeyError,TypeError,ValueError,OverflowError):
        return dict(valid=False, reason='missing or invalid iperf test start/intervals')


def sender(sock, options, token, start, go, cooling, cool_go, ready, capture):
    worker_signals()
    from .capture import PHASES, SENT, SKIPPED, SEND_ERROR, MAIN_DONE, TX_DONE
    from .probe import packet, schedule
    payload_bytes = options['payload_bytes']
    period_ns = 1e9 / options['rate']
    capture.stage.value = 1
    ready.set()
    go.wait()
    capture.stage.value = 2

    class Misses:
        def write(self, event, **fields):
            capture.append(SKIPPED, fields['seq'], PHASES[fields['phase']],
                           mono=time.monotonic_ns(), scheduled=fields['scheduled_mono_ns'])

    def send(seq, scheduled, phase):
        wall, mono = time.time_ns(), time.monotonic_ns()
        if mono - scheduled >= period_ns:
            capture.append(SKIPPED, seq, PHASES[phase], mono=mono, scheduled=scheduled)
            return
        data = packet(token, seq, wall, payload_bytes=payload_bytes)
        before_send = time.monotonic_ns()
        try:
            sock.send(data)
        except OSError as exc:
            capture.append(SEND_ERROR, seq, PHASES[phase], wall, mono, scheduled,
                           operation_ns=time.monotonic_ns()-before_send, error_code=exc.errno or 0)
            return
        capture.append(SENT, seq, PHASES[phase], wall, mono, scheduled,
                       operation_ns=time.monotonic_ns()-before_send)

    count = asyncio.run(schedule(send, Misses(), options['seconds'], options['warmup'],
                                 options['rate'], start_ns=start.value))
    capture.append(MAIN_DONE, mono=time.monotonic_ns(), extra=count)
    capture.append(TX_DONE, mono=time.monotonic_ns(), extra=count)
    capture.stage.value = 5
    sock.close()


def receiver(sock, token, stop, ready, capture, payload_bytes=None):
    worker_signals()
    from .probe import DEFAULT_PAYLOAD_BYTES, unpack
    if payload_bytes is None:
        payload_bytes = DEFAULT_PAYLOAD_BYTES
    from .capture import RECEIVED, INVALID, SOCKET_ERROR, RX_DONE
    capture.stage.value = 1
    ready.set()
    while not stop.value or time.monotonic_ns() < stop.value:
        if not select.select([sock], [], [], .02)[0]:
            continue
        before = time.monotonic_ns()
        try:
            data = sock.recv(65536)
            wall, mono = time.time_ns(), time.monotonic_ns()
        except BlockingIOError:
            continue
        except OSError as exc:
            capture.append(SOCKET_ERROR, mono=time.monotonic_ns(), error_code=exc.errno or 0)
            continue
        try:
            response, received_token, seq, t1, t2, t3, processing = unpack(data, payload_bytes)
            if not response or received_token != token or processing < 0 or seq >= 2**63:
                raise ValueError('invalid reply')
            capture.append(RECEIVED, seq, wall=wall, mono=mono, t1=t1, t2=t2, t3=t3,
                           processing=processing, operation_ns=mono-before)
        except ValueError:
            capture.append(INVALID, mono=mono, error_code=1)
    capture.append(RX_DONE, mono=time.monotonic_ns())
    capture.stage.value = 2
    sock.close()


def capture_rows(tx, rx, options, token, start, cooling, workers, local_address, destination):
    """Convert fixed records after both writers have stopped, never during sending."""
    from .capture import SENT, SKIPPED, SEND_ERROR, MAIN_DONE, TX_DONE, RECEIVED, INVALID, SOCKET_ERROR, RX_DONE
    phases = ('warmup', 'measure', 'cooldown')
    tx_rows = [dict(event='started', run=options['run'], slice=options['slice'], token=token.hex(),
        worker_pid=workers[0].pid, start_mono_ns=start, rate_hz=options['rate'],
        duration_s=options['seconds'], warmup_s=options['warmup'], cooldown_s=options['cooldown'],
        timeout_s=options['timeout'], payload_bytes=options['payload_bytes'], cooldown_mode='receive-only', local_address=local_address,
        destination=destination, capture_mode='fixed-memory-v1', capture_overflow=tx.overflow.value)]
    rx_rows = [dict(event='started', token=token.hex(), worker_pid=workers[1].pid,
                   capture_overflow=rx.overflow.value)]
    for record in tx.rows():
        kind,seq,phase,wall,mono,scheduled,t1,t2,t3,processing,op,append,err,extra = record
        common = dict(seq=seq,phase=phases[phase],mono_ns=mono,
                      scheduled_mono_ns=scheduled,record_write_ns=append)
        if kind==SENT:
            tx_rows.append(dict(event='sent',send_wall_ns=wall,send_mono_ns=mono,
                                schedule_lag_ms=(mono-scheduled)/1e6,send_call_ns=op,**common))
        elif kind in (SKIPPED,SEND_ERROR):
            tx_rows.append(dict(event='sample',outcome='unsent_schedule' if kind==SKIPPED else 'unsent_send_error',
                                error_code=err,send_call_ns=op,**common))
        elif kind==MAIN_DONE:
            tx_rows.append(dict(event='measure_finished',scheduled=extra,mono_ns=mono))
        elif kind==TX_DONE:
            tx_rows.append(dict(event='finished',scheduled=extra,mono_ns=mono,cooldown_mono_ns=cooling))
    for record in rx.rows():
        kind,seq,phase,wall,mono,scheduled,t1,t2,t3,processing,op,append,err,extra = record
        if kind==RECEIVED:
            rx_rows.append(dict(event='received',token=token.hex(),seq=seq,receive_wall_ns=wall,
                receive_mono_ns=mono,t1_wall_ns=t1,t2_wall_ns=t2,t3_wall_ns=t3,processing_ns=processing,
                recv_call_ns=op,record_write_ns=append))
        elif kind==RX_DONE:
            rx_rows.append(dict(event='finished',mono_ns=mono))
        else:
            rx_rows.append(dict(event='invalid_reply' if kind==INVALID else 'socket_error',error_code=err,mono_ns=mono))
    return tx_rows,rx_rows


def reconcile(tx_rows, rx_rows, allow_incomplete=False, cutoff_ns=None, force_incomplete=False):
    """Build the existing report input without coupling reception to transmission."""
    starts = [r for r in tx_rows if r['event'] == 'started']
    finishes = [r for r in tx_rows if r['event'] == 'finished']
    rx_starts = [r for r in rx_rows if r['event'] == 'started']
    if len(starts) != 1 or len(rx_starts) != 1:
        raise ValueError('TX/RX worker records are incomplete')
    incomplete = (force_incomplete or len(finishes)!=1 or not any(r['event']=='finished' for r in rx_rows)
                  or starts[0].get('capture_overflow',0)>0 or rx_starts[0].get('capture_overflow',0)>0)
    if incomplete and not allow_incomplete:
        raise ValueError('TX/RX worker records are incomplete')
    start = starts[0]
    if start['token'] != rx_starts[0]['token']:
        raise ValueError('TX/RX session mismatch')
    sends = {r['seq']: r for r in tx_rows if r['event'] == 'sent'}
    if len(sends) != sum(r['event']=='sent' for r in tx_rows):
        raise ValueError('duplicate transmit sequence')
    rows = [dict(start, metric='udp_rtt', decoupled=True,
                 capture_complete=not incomplete,
                 capture_overflow=start.get('capture_overflow',0)+rx_starts[0].get('capture_overflow',0),
                 receiver_pid=rx_starts[0]['worker_pid'],
                 expected_measure=sum(start['warmup_s'] <= i/start['rate_hz'] < start['warmup_s']+start['duration_s']
                                      for i in range(math.ceil((start['warmup_s']+start['duration_s'])*start['rate_hz']))))]
    rows.extend(r for r in tx_rows if r['event'] in ('sent','sample'))
    replies, highest = {}, -1
    for r in rx_rows:
        if r['event'] != 'received':
            if r['event'] in ('socket_error','invalid_reply'):
                rows.append(r)
            continue
        seq = r['seq']
        sent = sends.get(seq)
        if sent is None:
            rows.append(dict(event='duplicate_or_unknown', seq=seq))
            continue
        elapsed = r['receive_mono_ns']-sent['send_mono_ns']
        if r.get('token') != start['token'] or r['t1_wall_ns'] != sent['send_wall_ns'] or elapsed < 0 or r['processing_ns'] < 0:
            rows.append(dict(event='invalid_reply', seq=seq))
        elif elapsed >= start['timeout_s']*1e9:
            rows.append(dict(event='late', seq=seq))
        elif seq in replies:
            rows.append(dict(event='duplicate_or_unknown', seq=seq, duplicate=True))
        else:
            processing = r['processing_ns']
            replies[seq] = dict(event='sample', seq=seq, phase=sent['phase'], outcome='reply',
                rtt_ms=elapsed/1e6, remote_processing_ms=processing/1e6,
                adjusted_rtt_ms=(elapsed-processing)/1e6,
                recv_call_ns=r.get('recv_call_ns'), rx_record_write_ns=r.get('record_write_ns'),
                t1_wall_ns=r['t1_wall_ns'], t2_wall_ns=r['t2_wall_ns'],
                t3_wall_ns=r['t3_wall_ns'], t4_wall_ns=r['receive_wall_ns'],
                clock_jump_suspected=(abs((r['receive_wall_ns']-r['t1_wall_ns'])-elapsed)>1_000_000
                                      or abs((r['t3_wall_ns']-r['t2_wall_ns'])-processing)>1_000_000))
            if seq < highest:
                rows.append(dict(event='reordered', seq=seq))
            highest = max(highest, seq)
    for seq, sent in sends.items():
        expired = cutoff_ns is None or cutoff_ns-sent['send_mono_ns']>=start['timeout_s']*1e9
        rows.append(replies.get(seq, dict(event='sample', seq=seq, phase=sent['phase'],
                    outcome='timeout' if expired else 'unfinished', deadline_ms=start['timeout_s']*1000)))
    if incomplete:
        rows.append(dict(event='incomplete',reason='capture interrupted or fixed buffer overflow',
                         receiver_pid=rx_starts[0]['worker_pid']))
    else:
        rows.append(dict(finishes[0], receiver_pid=rx_starts[0]['worker_pid']))
    return rows


async def run(args):
    from .probe import DEFAULT_PAYLOAD_BYTES, validate_payload
    payload_bytes = getattr(args, 'payload_bytes', DEFAULT_PAYLOAD_BYTES)
    validate_payload(payload_bytes)
    options = dict(run=run_id(args.run), slice=args.slice, rate=args.rate, seconds=args.seconds,
                   warmup=args.warmup, cooldown=getattr(args,'cooldown',0), timeout=args.timeout, payload_bytes=payload_bytes)
    if options['warmup'] != 0:
        raise ValueError('UDP正式探測已取消暖機；請移除非零 --warmup 設定')
    output = Path(args.output)
    tx_path, rx_path = output.with_suffix('.tx.jsonl'), output.with_suffix('.rx.jsonl')
    token = hashlib.sha256((args.run+':'+args.slice).encode()).digest()[:16]
    # This Linux-only coordinator is single-threaded. Fork shares imported code
    # pages and avoids four simultaneous cold Python imports on the RAN VM.
    ctx = mp.get_context('fork')
    from .capture import Capture, ROW
    planned = math.ceil((options['warmup']+options['seconds'])*options['rate'])
    tx_capacity, rx_capacity = planned+16, 2*planned+64
    if (tx_capacity+rx_capacity)*ROW.size > 32*1024*1024:
        raise ValueError('UDP capture exceeds 32 MiB per flow; shorten duration or lower rate')
    tx, rx = Capture(ctx,tx_capacity), Capture(ctx,rx_capacity)
    go, cool_go, tx_ready, rx_ready = (ctx.Event() for _ in range(4))
    start, cooling, stop = (ctx.Value('q',0) for _ in range(3))
    sock = socket.socket(socket.AF_INET,socket.SOCK_DGRAM)
    sock.bind((args.bind,0));sock.connect((args.host,args.port));sock.setblocking(False)
    workers = [ctx.Process(target=sender,args=(sock,options,token,start,go,cooling,cool_go,tx_ready,tx)),
               ctx.Process(target=receiver,args=(sock,token,stop,rx_ready,rx,payload_bytes))]
    start_file = getattr(args,'start_file',None)
    deadline = time.monotonic()+30
    complete = False
    cutoff = None
    try:
        for worker in workers:
            worker.start()
        while not (tx_ready.is_set() and rx_ready.is_set()):
            if any(w.exitcode is not None for w in workers) or time.monotonic()>deadline:
                raise RuntimeError('UDP TX/RX workers failed to become ready')
            await asyncio.sleep(.01)
        atomic_json(output.with_suffix('.ready.json'), dict(run=args.run,slice=args.slice,
                    token=token.hex(),local_address=list(sock.getsockname()),
                    sender_pid=workers[0].pid,receiver_pid=workers[1].pid))
        while True:
            if start_file and Path(start_file).exists():
                gate=json.loads(Path(start_file).read_text())
                if gate['run']!=args.run:
                    raise ValueError('wrong start-gate session')
                start.value=gate['start_mono_ns']
                break
            if not start_file:
                start.value=time.monotonic_ns()+100_000_000
                break
            if time.monotonic()>deadline:
                raise RuntimeError('common start gate timed out')
            await asyncio.sleep(.01)
        go.set()
        deadline=start.value/1e9+args.warmup+args.seconds+options['cooldown']+args.timeout+30
        while any(w.exitcode is None for w in workers):
            if any(w.exitcode not in (None,0) for w in workers):
                raise RuntimeError('UDP TX/RX worker exited unexpectedly')
            if not cool_go.is_set():
                gate=json.loads(Path(start_file).read_text()) if start_file else {}
                cool=gate.get('cooldown_mono_ns') if start_file else start.value+round((args.warmup+args.seconds)*1e9)
                if cool is not None:
                    cooling.value=cool
                    stop.value=cool+round(max(options['cooldown'],args.timeout)*1e9)
                    cool_go.set()
            if time.monotonic()>deadline:
                raise RuntimeError('UDP worker completion timed out')
            await asyncio.sleep(.02)
        if any(w.exitcode!=0 for w in workers) or tx.stage.value!=5 or rx.stage.value!=2:
            raise RuntimeError('UDP TX/RX worker did not complete capture')
        complete = True
    finally:
        cutoff = time.monotonic_ns()
        local_address, destination = list(sock.getsockname()), list(sock.getpeername())
        for worker in workers:
            if worker.pid is not None:
                if worker.is_alive():worker.terminate()
                worker.join(2)
                if worker.is_alive():worker.kill();worker.join(2)
        sock.close()
        try:
            tx_rows, rx_rows = capture_rows(tx,rx,options,token,start.value,cooling.value,workers,local_address,destination)
            # Raw diagnostics are serialized only after capture, when requested.
            if getattr(args,'keep_raw',False):
                for path,records in ((tx_path,tx_rows),(rx_path,rx_rows)):
                    with path.open('x') as stream:
                        for row in records:stream.write(json.dumps(row,separators=(',',':'))+'\n')
            rows = reconcile(tx_rows,rx_rows,allow_incomplete=True,cutoff_ns=cutoff,force_incomplete=not complete)
            with output.open('x') as stream:
                for row in rows:stream.write(json.dumps(row,separators=(',',':'))+'\n')
        finally:
            tx.close();rx.close()

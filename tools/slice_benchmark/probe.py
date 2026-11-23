"""Open-loop application measurements. No ROS or third-party modules required."""

import asyncio
import hashlib
import ipaddress
import json
import math
import struct
import time
from urllib.parse import urlsplit

from .common import Log, positive, run_id

# Entire UDP application payload is exactly 128 bytes in both directions.
HEADER = struct.Struct('!4sB3x16sQqqqq')
SIZE = 128
MAGIC = b'SBM1'


def packet(token, seq, t1, t2=0, t3=0, processing=0, response=False):
    return HEADER.pack(MAGIC, int(response), token, seq, t1, t2, t3, processing).ljust(SIZE, b'\0')


def unpack(data):
    if len(data) != SIZE:
        raise ValueError('wrong probe length')
    values = HEADER.unpack_from(data)
    if values[0] != MAGIC or values[1] not in (0, 1):
        raise ValueError('wrong probe version or kind')
    return values[1:]


class Echo(asyncio.DatagramProtocol):
    def __init__(self, log):
        self.log = log

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, peer):
        t2, m2 = time.time_ns(), time.monotonic_ns()
        try:
            response, token, seq, t1, *_ = unpack(data)
            if response:
                return
            t3, m3 = time.time_ns(), time.monotonic_ns()
            self.transport.sendto(packet(token, seq, t1, t2, t3, m3 - m2, True), peer)
            self.log.write('echo', token=token.hex(), seq=seq, peer=list(peer),
                           receive_wall_ns=t2, send_wall_ns=t3, processing_ns=m3 - m2)
        except (ValueError, struct.error):
            self.log.write('invalid_datagram', peer=list(peer), bytes=len(data))


async def echo(bind, port, output, seconds=None):
    log = Log(output)
    transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
        lambda: Echo(log), local_addr=(bind, port))
    log.write('started', protocol='udp_echo', bind=bind, port=port, payload_bytes=SIZE)
    try:
        await asyncio.sleep(seconds) if seconds else await asyncio.Future()
    finally:
        transport.close()
        log.write('stopped')
        log.close()


class Client(asyncio.DatagramProtocol):
    def __init__(self, log, token, timeout, max_pending):
        self.log, self.token = log, token
        self.timeout, self.max_pending = timeout, max_pending
        self.pending, self.finished = {}, {}

    def connection_made(self, transport):
        self.transport = transport

    def send(self, seq, scheduled_ns, phase):
        if len(self.pending) >= self.max_pending:
            self.log.write('sample', seq=seq, phase=phase, outcome='unsent_capacity',
                           scheduled_mono_ns=scheduled_ns)
            return
        wall, mono = time.time_ns(), time.monotonic_ns()
        timer = asyncio.get_running_loop().call_later(self.timeout, self.expire, seq)
        self.pending[seq] = (wall, mono, phase, scheduled_ns, timer)
        self.transport.sendto(packet(self.token, seq, wall))
        self.log.write('sent', seq=seq, phase=phase, send_wall_ns=wall,
                       send_mono_ns=mono, scheduled_mono_ns=scheduled_ns,
                       schedule_lag_ms=(mono - scheduled_ns) / 1e6)

    def expire(self, seq):
        record = self.pending.pop(seq, None)
        if record:
            self.finished[seq] = 'timeout'
            self.log.write('sample', seq=seq, phase=record[2], outcome='timeout',
                           deadline_ms=self.timeout * 1000)

    def datagram_received(self, data, peer):
        wall, mono = time.time_ns(), time.monotonic_ns()
        try:
            response, token, seq, t1, t2, t3, processing = unpack(data)
            if not response or token != self.token:
                raise ValueError('wrong session/direction')
            record = self.pending.get(seq)
            if record is None:
                self.log.write('late' if self.finished.get(seq) == 'timeout' else 'duplicate_or_unknown',
                               seq=seq, peer=list(peer))
                return
            if t1 != record[0] or processing < 0:
                raise ValueError('invalid timestamps')
            # Check the absolute deadline even when the event loop's timeout
            # callback has been delayed by VM scheduling.
            if mono - record[1] >= self.timeout * 1e9:
                self.expire(seq)
                self.log.write('late', seq=seq, peer=list(peer))
                return
            self.pending.pop(seq)
            record[4].cancel()
            rtt = mono - record[1]
            self.finished[seq] = 'reply'
            self.log.write('sample', seq=seq, phase=record[2], outcome='reply',
                           rtt_ms=rtt / 1e6, remote_processing_ms=processing / 1e6,
                           adjusted_rtt_ms=(rtt - processing) / 1e6,
                           t1_wall_ns=t1, t2_wall_ns=t2, t3_wall_ns=t3, t4_wall_ns=wall,
                           forward_uncorrected_ms=(t2 - t1) / 1e6,
                           reverse_uncorrected_ms=(wall - t3) / 1e6,
                           clock_jump_suspected=(abs((wall - t1) - rtt) > 1_000_000
                                                 or abs((t3 - t2) - processing) > 1_000_000
                                                 or t3 < t2))
        except (ValueError, struct.error):
            self.log.write('invalid_reply', peer=list(peer))

    def error_received(self, error):
        # UDP ICMP errors cannot reliably be attributed to one sequence number.
        self.log.write('socket_error', detail=str(error))


async def schedule(send, log, duration, warmup, rate, cooldown=0):
    positive(duration)
    positive(rate)
    if warmup < 0 or not math.isfinite(warmup):
        raise ValueError('warmup must be finite and nonnegative')
    if cooldown < 0 or not math.isfinite(cooldown):
        raise ValueError('cooldown must be finite and nonnegative')
    period = 1 / rate
    start = time.monotonic()
    count = math.ceil((warmup + duration + cooldown) * rate)
    def phase_for(seq):
        return 'warmup' if seq * period < warmup else (
            'measure' if seq * period < warmup + duration else 'cooldown')
    seq = 0
    while seq < count:
        due = start + seq * period
        await asyncio.sleep(max(0, due - time.monotonic()))
        # Never emit a catch-up burst or quietly reduce offered frequency.
        now = time.monotonic()
        skipped = min(int(max(0, now - due) / period), count - seq)
        for missed in range(seq, seq + skipped):
            phase = phase_for(missed)
            log.write('sample', seq=missed, phase=phase, outcome='unsent_schedule',
                      scheduled_mono_ns=round((start + missed * period) * 1e9))
        seq += skipped
        if seq >= count:
            break
        phase = phase_for(seq)
        send(seq, round((start + seq * period) * 1e9), phase)
        seq += 1
    return count


async def udp(args):
    token = hashlib.sha256(run_id(args.run).encode()).digest()[:16]
    log = Log(args.output)
    transport, client = await asyncio.get_running_loop().create_datagram_endpoint(
        lambda: Client(log, token, args.timeout, args.max_pending),
        local_addr=(args.bind, 0), remote_addr=(args.host, args.port))
    log.write('started', run=args.run, metric='udp_rtt', slice=args.slice,
               rate_hz=args.rate, timeout_s=args.timeout, duration_s=args.seconds,
               warmup_s=args.warmup, payload_bytes=SIZE, destination=[args.host, args.port],
               clock_note='OWD values are unvalidated until paired clock logs pass the report gate')
    try:
        count = await schedule(client.send, log, args.seconds, args.warmup, args.rate, getattr(args, 'cooldown', 0))
        await asyncio.sleep(args.timeout + .1)
        log.write('finished', scheduled=count)
    finally:
        for record in client.pending.values():
            record[4].cancel()
        transport.close()
        log.close()


async def read_body(reader, headers):
    if headers.get('transfer-encoding', '').lower() == 'chunked':
        body = bytearray()
        while True:
            size = int((await reader.readline()).split(b';')[0], 16)
            if size == 0:
                break
            if len(body) + size > 1024 * 1024:
                raise ValueError('HTTP body too large')
            body.extend(await reader.readexactly(size))
            if await reader.readexactly(2) != b'\r\n':
                raise ValueError('invalid chunk')
        return bytes(body)
    size = int(headers.get('content-length', '-1'))
    if not 0 <= size <= 1024 * 1024:
        raise ValueError('missing/invalid content length')
    return await reader.readexactly(size)


async def http(args):
    parsed = urlsplit(args.url)
    if (parsed.scheme != 'http' or not parsed.hostname or parsed.username or parsed.fragment
            or any(c in args.url for c in '\r\n')):
        raise ValueError('use an explicit http://host:port/path URL without credentials/fragment')
    log = Log(args.output)
    tasks = set()
    last_state = [None, None]
    path = parsed.path or '/'
    if parsed.query:
        path += '?' + parsed.query
    log.write('started', run=run_id(args.run), metric='http_response', slice='urllc',
               url=args.url, rate_hz=args.rate, timeout_s=args.timeout,
               duration_s=args.seconds, warmup_s=args.warmup, connection_mode='new TCP per request')

    async def request(seq, scheduled, phase):
        began, wall = time.monotonic_ns(), time.time_ns()
        writer = None
        log.write('sent', seq=seq, phase=phase, send_wall_ns=wall, send_mono_ns=began,
                   scheduled_mono_ns=scheduled, schedule_lag_ms=(began - scheduled) / 1e6)
        try:
            async with asyncio.timeout(args.timeout):
                reader, writer = await asyncio.open_connection(
                    parsed.hostname, parsed.port or 80,
                    local_addr=(args.bind, 0) if args.bind else None)
                writer.write((f'GET {path} HTTP/1.1\r\nHost: {parsed.netloc}\r\n'
                              f'X-RMF-Trace-ID: {args.run}-{seq}\r\nConnection: close\r\n\r\n').encode('ascii'))
                await writer.drain()
                raw = await reader.readuntil(b'\r\n\r\n')
                lines = raw.decode('iso-8859-1').split('\r\n')
                status = int(lines[0].split()[1])
                headers = dict(line.split(':', 1) for line in lines[1:] if ':' in line)
                headers = {key.lower(): value.strip() for key, value in headers.items()}
                body = json.loads(await read_body(reader, headers))
                if status != 200 or body.get('success') is not True:
                    raise ValueError(f'HTTP/application failure: status={status}, success={body.get("success")}')
                ended = time.monotonic_ns()
                if ended - began >= args.timeout * 1e9:
                    raise TimeoutError('absolute request deadline elapsed')
                log.write('sample', seq=seq, phase=phase, outcome='reply',
                           rtt_ms=(ended - began) / 1e6, status=status,
                           server_processing_ms=headers.get('x-rmf-processing-ms'))
                data = body.get('data', {})
                # The current API does not expose a raw source sequence/time.
                # A changed snapshot is observable; an identical snapshot cannot prove freshness.
                fingerprint = json.dumps(data, sort_keys=True, separators=(',', ':'))
                if fingerprint != last_state[0]:
                    log.write('state_change', seq=seq, phase=phase,
                               gap_ms=(ended - last_state[1]) / 1e6 if last_state[1] else None,
                               freshness='changed snapshot; identical stationary states are ambiguous')
                    last_state[:] = [fingerprint, ended]
        except TimeoutError:
            log.write('sample', seq=seq, phase=phase, outcome='timeout', deadline_ms=args.timeout * 1000)
        except (OSError, ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError) as exc:
            log.write('sample', seq=seq, phase=phase, outcome='error', detail=str(exc),
                       elapsed_ms=(time.monotonic_ns() - began) / 1e6)
        finally:
            if writer:
                writer.close()

    def send(seq, scheduled, phase):
        if len(tasks) >= args.max_pending:
            log.write('sample', seq=seq, phase=phase, outcome='unsent_capacity', scheduled_mono_ns=scheduled)
            return
        task = asyncio.create_task(request(seq, scheduled, phase))
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    try:
        count = await schedule(send, log, args.seconds, args.warmup, args.rate, getattr(args, 'cooldown', 0))
        if tasks:
            await asyncio.gather(*list(tasks))
        log.write('finished', scheduled=count)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*list(tasks), return_exceptions=True)
        log.close()

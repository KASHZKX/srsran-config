"""Preallocated anonymous shared memory: no file writes in the UDP hot path."""
import mmap
import struct
import time

ROW = struct.Struct('<B7x13q')
SENT, SKIPPED, SEND_ERROR, MAIN_DONE, TX_DONE = range(1, 6)
RECEIVED, INVALID, SOCKET_ERROR, RX_DONE = range(6, 10)
PHASES = {'warmup': 0, 'measure': 1, 'cooldown': 2}


class Capture:
    """One writer; the coordinator reads records only after joining the worker."""
    def __init__(self, ctx, capacity):
        self.capacity = capacity
        self.data = mmap.mmap(-1, capacity * ROW.size)
        # Touch all pages before ready/start, instead of faulting them in per packet.
        chunk = b'\0' * 65536
        for offset in range(0, capacity * ROW.size, len(chunk)):
            size = min(len(chunk), capacity * ROW.size-offset)
            self.data[offset:offset+size] = chunk[:size]
        self.count = ctx.RawValue('Q', 0)
        self.overflow = ctx.RawValue('Q', 0)
        self.stage = ctx.RawValue('i', 0)

    def append(self, kind, seq=-1, phase=0, wall=0, mono=0, scheduled=0,
               t1=0, t2=0, t3=0, processing=0, operation_ns=0, error_code=0, extra=0):
        index = self.count.value
        if index >= self.capacity:
            self.overflow.value += 1
            return
        before = time.monotonic_ns()
        offset = index * ROW.size
        ROW.pack_into(self.data, offset, kind, seq, phase, wall, mono, scheduled,
                      t1, t2, t3, processing, operation_ns, 0, error_code, extra)
        struct.pack_into('<q', self.data, offset+88, time.monotonic_ns()-before)
        self.count.value = index+1

    def rows(self):
        for index in range(self.count.value):
            yield ROW.unpack_from(self.data, index * ROW.size)

    def close(self):
        self.data.close()

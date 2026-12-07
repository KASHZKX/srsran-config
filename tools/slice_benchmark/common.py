"""Shared formats and deliberately explicit experiment defaults."""

import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import time

POLICIES = {
    'A': {'embb': [0, 100, 10], 'urllc': [0, 100, 10]},
    'B': {'embb': [0, 100, 10], 'urllc': [0, 100, 200]},
    'C': {'embb': [0, 50, 10], 'urllc': [0, 100, 10]},
    'D': {'embb': [0, 50, 10], 'urllc': [0, 100, 200]},
}
THRESHOLDS_MS = [10, 20, 50, 100, 200, 500, 1000]
LOAD_FACTORS = (0.0, 0.05, 0.10, 0.15, 0.20, 0.25)
ROLES = ('server', 'ran', 'user', 'core', 'edge')


def run_id(value):
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{2,63}', value):
        raise ValueError('run id: 3–64 letters, digits, underscores or hyphens')
    return value


def positive(value):
    result = float(value)
    if not math.isfinite(result) or result <= 0:
        raise ValueError('expected a finite positive number')
    return result


def command(argv, check=True, timeout=15, **kwargs):
    result = subprocess.run(list(map(str, argv)), capture_output=True, text=True,
                            timeout=timeout, **kwargs)
    if check and result.returncode:
        raise RuntimeError(f'{argv!r}: {result.stderr.strip() or result.stdout.strip()}')
    return result


def atomic_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f'.{os.getpid()}.tmp')
    with temporary.open('w') as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class Log:
    def __init__(self, path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.stream = path.open('w' if str(path) == os.devnull else 'x', buffering=1)

    def write(self, event, **fields):
        row = dict(event=event, wall_ns=time.time_ns(), mono_ns=time.monotonic_ns(), **fields)
        self.stream.write(json.dumps(row, separators=(',', ':'), allow_nan=False) + '\n')
        return row

    def close(self):
        self.stream.close()


def read_rows(path):
    with Path(path).open() as stream:
        for number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                yield json.loads(line)
            except ValueError as exc:
                raise ValueError(f'{path}:{number}: invalid JSON; preserve and reconcile this log') from exc

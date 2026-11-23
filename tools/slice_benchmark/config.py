"""One portable, versioned configuration shared by every VM."""

import ipaddress
import json
import math
from pathlib import Path
import re

DEFAULTS = {
    'version': 1,
    'mec': '192.168.56.112', 'camera_dn': '192.168.56.115',
    'edge': '192.168.56.114', 'camera_upf': '192.168.56.99',
    'embb_pool': '10.60.0.0/17', 'urllc_pool': '10.60.128.0/17',
    'echo_port': 22100, 'iperf_port': 5201,
    'kubectl': ['microk8s', 'kubectl'], 'namespace': 'free5gc',
    'upf1_pod': '', 'upf1_n6_interface': '',
    'ssh': {'server': 'server', 'ran': 'ran', 'core': 'core', 'user': 'user'},
    'duration_s': 300, 'warmup_s': 30, 'cooldown_s': 30, 'repetitions': 5,
    'probe_hz': 10, 'request_timeout_s': 5, 'max_pending': 64,
    'thresholds_ms': [10, 20, 50, 100, 200, 500, 1000],
    'clock_pair_limit_ms': 1,
    'capacity_ul_mbps': None, 'capacity_dl_mbps': None,
    'camera_profiles': [],
}


def load(path=None):
    cfg = json.loads(json.dumps(DEFAULTS))
    if path:
        try:
            supplied = json.loads(Path(path).read_text(encoding='utf-8-sig'))
        except json.JSONDecodeError as exc:
            raise ValueError(f'invalid JSON in {path} at line {exc.lineno}, column {exc.colno}: '
                             f'{exc.msg}; expected a JSON object starting with {{') from exc
        if not isinstance(supplied, dict):
            raise ValueError(f'{path}: configuration must be a JSON object')
        unknown = set(supplied) - set(cfg)
        if unknown:
            raise ValueError(f'unknown config keys: {sorted(unknown)}')
        cfg.update(supplied)
    if cfg['version'] != 1:
        raise ValueError('unsupported configuration version')
    for key in ('mec', 'camera_dn', 'edge', 'camera_upf'):
        cfg[key] = str(ipaddress.IPv4Address(cfg[key]))
    for key in ('embb_pool', 'urllc_pool'):
        cfg[key] = str(ipaddress.IPv4Network(cfg[key]))
    for key in ('echo_port', 'iperf_port'):
        if type(cfg[key]) is not int or not 1024 <= cfg[key] <= 65535:
            raise ValueError(f'invalid {key}')
    if cfg['echo_port'] == cfg['iperf_port'] or any(cfg[k] in (22011, 22012, 5600) for k in ('echo_port', 'iperf_port')):
        raise ValueError('benchmark ports must be distinct and must not occupy application ports')
    for key in ('upf1_pod', 'upf1_n6_interface', 'namespace'):
        if cfg[key] and not re.fullmatch(r'[A-Za-z0-9_.:-]+', cfg[key]):
            raise ValueError(f'invalid {key}')
    if not isinstance(cfg['kubectl'], list) or not cfg['kubectl'] or any(not isinstance(x, str) for x in cfg['kubectl']):
        raise ValueError('kubectl must be an argv list')
    for key in ('duration_s', 'probe_hz', 'request_timeout_s', 'clock_pair_limit_ms'):
        if not isinstance(cfg[key], (int, float)) or not math.isfinite(cfg[key]) or cfg[key] <= 0:
            raise ValueError(f'{key} must be finite and positive')
    for key in ('warmup_s', 'cooldown_s'):
        if not isinstance(cfg[key], (int, float)) or not math.isfinite(cfg[key]) or cfg[key] < 0:
            raise ValueError(f'{key} must be finite and nonnegative')
    for key in ('max_pending', 'repetitions'):
        if type(cfg[key]) is not int or cfg[key] <= 0:
            raise ValueError(f'{key} must be a positive integer')
    return cfg

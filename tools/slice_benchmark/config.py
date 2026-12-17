"""One portable, versioned configuration shared by every VM."""

import ipaddress
import json
import math
from pathlib import Path
import re

from .common import POLICIES, SINGLE_SLICE_POLICIES

DEFAULT_PATH = Path(__file__).parent / 'configs/experiment.json'
PRB_KEYS = ('min_prb_policy_ratio', 'max_prb_policy_ratio', 'priority')


def read_config(path):
    try:
        supplied = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    except json.JSONDecodeError as exc:
        raise ValueError(f'invalid JSON in {path} at line {exc.lineno}, column {exc.colno}: '
                         f'{exc.msg}; expected a JSON object starting with {{') from exc
    if not isinstance(supplied, dict):
        raise ValueError(f'{path}: configuration must be a JSON object')
    return supplied


def finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def load(path=None):
    cfg = read_config(DEFAULT_PATH)
    if path and Path(path).resolve() != DEFAULT_PATH.resolve():
        supplied = read_config(path)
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
    port_keys = ('echo_port', 'iperf_port', 'urllc_iperf_port')
    for key in port_keys:
        if type(cfg[key]) is not int or not 1024 <= cfg[key] <= 65535:
            raise ValueError(f'invalid {key}')
    ports = {cfg[key] for key in port_keys}
    if len(ports) != len(port_keys) or ports.intersection((22011, 22012, 5600)):
        raise ValueError('benchmark ports must be distinct and must not occupy application ports')
    for key in ('upf1_pod', 'upf1_n6_interface', 'namespace'):
        if cfg[key] and not re.fullmatch(r'[A-Za-z0-9_.:-]+', cfg[key]):
            raise ValueError(f'invalid {key}')
    if not isinstance(cfg['kubectl'], list) or not cfg['kubectl'] or any(not isinstance(x, str) for x in cfg['kubectl']):
        raise ValueError('kubectl must be an argv list')
    for key in ('duration_s', 'probe_hz', 'request_timeout_s', 'clock_pair_limit_ms',
                'urllc_bitrate_kbps', 'urllc_overlap_threshold_ms'):
        if not finite(cfg[key]) or cfg[key] <= 0:
            raise ValueError(f'{key} must be finite and positive')
    for key in ('warmup_s', 'cooldown_s', 'urllc_start_s', 'calibration_trim_s', 'manual_run_bitrate_mbps',
                'embb_iperf_lead_s', 'embb_iperf_tail_s'):
        if not finite(cfg[key]) or cfg[key] < 0:
            raise ValueError(f'{key} must be finite and nonnegative')
    for key in ('max_pending', 'repetitions', 'batch_rounds', 'urllc_duration_s',
                'calibration_duration_s', 'calibration_repetitions'):
        if type(cfg[key]) is not int or cfg[key] <= 0:
            raise ValueError(f'{key} must be a positive integer')
    for key, minimum in (('probe_payload_bytes', 64), ('embb_iperf_payload_bytes', 16),
                         ('urllc_iperf_payload_bytes', 16)):
        if type(cfg[key]) is not int or not minimum <= cfg[key] <= 65507:
            raise ValueError(f'{key} must be an integer in {minimum}..65507')
    if not finite(cfg['iperf_interval_s']) or not 0.1 <= cfg['iperf_interval_s'] <= 60:
        raise ValueError('iperf_interval_s must be in 0.1..60')
    if cfg['calibration_duration_s'] - 2 * cfg['calibration_trim_s'] < 5 * cfg['iperf_interval_s']:
        raise ValueError('calibration stable window must cover at least five iperf intervals')
    for key in ('thresholds_ms', 'batch_thresholds_ms', 'batch_factors'):
        values = cfg[key]
        if not isinstance(values, list) or not values or any(not finite(x) for x in values):
            raise ValueError(f'{key} must be a nonempty list of finite numbers')
        if (len({f'{value:g}' for value in values}) != len(values)
                or any(x < 0 or (x == 0 and key != 'batch_factors') for x in values)):
            raise ValueError(f'{key} must contain distinct, valid values')
    for key in ('capacity_ul_mbps', 'capacity_dl_mbps'):
        if cfg[key] is not None and (not finite(cfg[key]) or cfg[key] <= 0):
            raise ValueError(f'{key} must be null or finite and positive')
    if (cfg['capacity_ul_mbps'] is None) != (cfg['capacity_dl_mbps'] is None):
        raise ValueError('set both capacity_ul_mbps and capacity_dl_mbps, or leave both null')
    policies = cfg['policies']
    if not isinstance(policies, dict) or set(policies) != set(POLICIES):
        raise ValueError(f'policies must define {", ".join(POLICIES)}')
    for name, policy in policies.items():
        if not isinstance(policy, dict) or set(policy) != {'embb', 'urllc'}:
            raise ValueError(f'policies.{name} must define embb and urllc')
        if name in SINGLE_SLICE_POLICIES:
            if any(values is not None for values in policy.values()):
                raise ValueError(f'policies.{name} is single-slice: embb and urllc must be null')
            continue
        for slice_name, values in policy.items():
            if not isinstance(values, dict) or set(values) != set(PRB_KEYS):
                raise ValueError(f'policies.{name}.{slice_name} must define {PRB_KEYS}')
            minimum, maximum, priority = (values[key] for key in PRB_KEYS)
            if (not all(type(value) is int for value in (minimum, maximum, priority))
                    or not 0 <= minimum <= maximum <= 100 or not 0 <= priority <= 254):
                raise ValueError(f'invalid min/max PRB or priority in policies.{name}.{slice_name}')
    return cfg


def trial_factors(cfg):
    return tuple(dict.fromkeys((0, *cfg['batch_factors'])))

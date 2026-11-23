"""Local observations; missing capabilities are recorded, never invented."""
import asyncio
import csv
import json
import math
from pathlib import Path
import shutil
import time

from .common import Log, command


def capture(argv, timeout=5):
    try:
        p = command(argv, check=False, timeout=timeout)
        return dict(argv=argv, returncode=p.returncode, stdout=p.stdout, stderr=p.stderr)
    except (OSError, TimeoutError, __import__('subprocess').TimeoutExpired) as exc:
        return dict(argv=argv, error=str(exc))


def parse_tracking(raw):
    result = {'valid': False, 'raw': raw, 'tracking_parser_version': 2}
    if raw.get('returncode') != 0:
        result['reason'] = 'chronyc tracking failed or is unavailable'
        return result
    try:
        rows = list(csv.reader(raw['stdout'].splitlines()))
        if len(rows) != 1 or len(rows[0]) != 14:
            raise ValueError('expected one 14-field chronyc tracking CSV record')
        fields = [field.strip() for field in rows[0]]
        # CSV includes BOTH reference ID and reference IP/name before stratum.
        # refid,address,stratum,reftime,system,last,rms,freq,residual,skew,
        # rootdelay,rootdispersion,update,leap.
        stratum = int(fields[2])
        reference_time, offset, delay, dispersion = map(float,
            (fields[3], fields[4], fields[10], fields[11]))
        if not all(math.isfinite(x) for x in (reference_time, offset, delay, dispersion)):
            raise ValueError('non-finite chronyc tracking value')
        if dispersion < 0:
            raise ValueError('negative root dispersion')
        result.update(reference_id=fields[0], reference_address=fields[1],
                      stratum=stratum, reference_time_unix_s=reference_time,
                      leap_status=fields[13], system_offset_s=offset, root_delay_s=delay,
                      root_dispersion_s=dispersion,
                      error_bound_ms=1000 * (abs(offset) + abs(delay) / 2 + dispersion))
        result['valid'] = (fields[13] == 'Normal' and 0 < stratum < 16
                           and fields[0].upper() not in ('00000000', '7F7F0101'))
        result['reason'] = 'synchronized' if result['valid'] else 'not synchronized to an external source with normal leap status'
    except (KeyError, TypeError, ValueError, csv.Error) as exc:
        result['reason'] = 'cannot parse chronyc tracking: ' + str(exc)
    return result


def tracking():
    return parse_tracking(capture(['chronyc', '-c', 'tracking']))


def snapshot(role, cfg):
    commands = [['uname', '-a'], ['ip', '-j', '-4', 'addr'], ['ip', '-j', '-4', 'route'],
                ['ip', '-j', '-4', 'rule'], ['ip', 'netns', 'list'], ['ss', '-lntup'],
                ['timedatectl', 'show'], ['chronyc', 'sources', '-v'],
                ['chronyc', 'sourcestats', '-v'], ['nft', 'list', 'ruleset'],
                ['ps', '-eo', 'pid,ppid,comm,args'], ['lscpu']]
    if role == 'ran':
        for ns in ('ue1', 'ue2'):
            commands += [['ip', '-n', ns, '-j', '-4', 'addr'],
                         ['ip', '-n', ns, '-j', '-4', 'route'],
                         ['ip', 'netns', 'exec', ns, 'nft', 'list', 'ruleset']]
    if role == 'core':
        commands += [[*cfg['kubectl'], 'get', 'pods', '-A', '-o', 'wide'],
                     [*cfg['kubectl'], '-n', cfg['namespace'], 'get', 'configmap', '-o', 'yaml']]
        if cfg.get('upf1_pod'):
            prefix = [*cfg['kubectl'], '-n', cfg['namespace'], 'exec', cfg['upf1_pod'], '--']
            commands += [[*prefix, 'ip', '-s', 'link'], [*prefix, 'iptables-save', '-c']]
    return {'wall_ns': time.time_ns(), 'role': role, 'clock': tracking(),
            'commands': [capture(c) for c in commands]}


async def monitor(output, seconds=None, role=None, cfg=None):
    log = Log(output)
    started, due = time.monotonic(), time.monotonic()
    previous = None
    iteration = 0
    try:
        while seconds is None or time.monotonic() - started < seconds:
            wall, mono = time.time_ns(), time.monotonic_ns()
            fields = {}
            for name in ('stat', 'meminfo', 'loadavg', 'net/dev', 'pressure/cpu', 'pressure/io'):
                path = Path('/proc') / name
                try:
                    fields[name] = path.read_text()
                except OSError as exc:
                    fields[name] = {'error': str(exc)}
            step = (wall - previous[0]) - (mono - previous[1]) if previous else 0
            clock = await asyncio.to_thread(tracking)
            counters = []
            if role == 'ran':
                counters = await asyncio.gather(*[asyncio.to_thread(capture,
                    ['ip', '-n', ns, '-s', '-j', 'link', 'show', 'tun_srsue']) for ns in ('ue1', 'ue2')])
            elif role == 'core' and cfg and cfg.get('upf1_pod') and iteration % 5 == 0:
                counters = [await asyncio.to_thread(capture, [*cfg['kubectl'], '-n', cfg['namespace'],
                    'exec', cfg['upf1_pod'], '--', 'ip', '-s', 'link'])]
            log.write('resource', observed_wall_ns=wall, observed_mono_ns=mono,
                      clock_step_suspected=abs(step) > 1_000_000,
                      wall_minus_mono_change_ns=step, clock=clock, proc=fields,
                      counters=counters, observer_lag_ms=max(0, time.monotonic() - due) * 1000)
            previous = (wall, mono)
            iteration += 1
            due += 1
            await asyncio.sleep(max(0, due - time.monotonic()))
    finally:
        log.close()


def doctor(role, cfg, stage):
    checks = []
    def check(name, ok, detail, required=True):
        checks.append(dict(name=name, status='pass' if ok else ('blocked' if required else 'warning'),
                           detail=detail))
    for executable in ('python3', 'ip', 'ss', 'nft', 'chronyc', 'tcpdump', 'pidstat'):
        check(executable, bool(shutil.which(executable)), shutil.which(executable), required=executable != 'chronyc')
    if role in ('server', 'ran'):
        check('iperf3', bool(shutil.which('iperf3')), shutil.which('iperf3'))
    clock = tracking()
    check('clock_sync', clock['valid'], clock, required=False)
    bound = clock.get('error_bound_ms') if clock['valid'] else None
    within_local_budget = bound is not None and bound <= cfg['clock_pair_limit_ms']
    check('one_way_clock_budget', within_local_budget, {
        'local_error_bound_ms': bound, 'pair_limit_ms': cfg['clock_pair_limit_ms'],
        'assessment': ('local bound fits, but the peer bound and clock-step checks are still required'
                       if within_local_budget else
                       'single-way conclusions disabled: local bound alone exceeds the pair budget or synchronization is unavailable'),
        'affects_monotonic_rtt': False,
    }, required=False)
    if role == 'ran':
        from .lifecycle import pdu
        for ns, pool, dest in (('ue1', cfg['embb_pool'], cfg['camera_dn']),
                               ('ue2', cfg['urllc_pool'], cfg['mec'])):
            try:
                address = pdu(ns, pool)
                route = capture(['ip', '-n', ns, '-j', '-4', 'route', 'get', dest, 'from', address])
                rows = json.loads(route.get('stdout', '[]'))
                check(ns, bool(rows) and rows[0].get('dev') == 'tun_srsue', route)
            except (RuntimeError, ValueError, OSError) as exc:
                check(ns, False, str(exc))
    if role == 'server':
        data = capture(['ip', '-j', '-4', 'addr'])
        rows = json.loads(data.get('stdout', '[]'))
        pairs = {(r['ifname'], a.get('local')) for r in rows for a in r.get('addr_info', [])}
        for interface, address in (('enp0s8', cfg['mec']), ('enp0s9', cfg['camera_dn'])):
            check(interface, (interface, address) in pairs, address)
        for proto, port in (('udp', cfg['echo_port']), ('tcp', cfg['iperf_port'])):
            result = capture(['ss', '-H', '-ln' + ('u' if proto == 'udp' else 't'), f'sport = :{port}'])
            check(f'free_{proto}_{port}', not result.get('stdout', '').strip(), result)
    if role == 'core':
        data = capture([*cfg['kubectl'], '-n', cfg['namespace'], 'get', 'pods', '-o', 'json'])
        try:
            pods = json.loads(data['stdout'])['items']
            check('core_workloads', bool(pods), [p['metadata']['name'] for p in pods])
            for key in ('amf', 'smf', 'upf1', 'ulcl1', 'ulcl2'):
                selected = [p for p in pods if key + '-' in p['metadata']['name']]
                ready = len(selected) == 1 and any(c['type'] == 'Ready' and c['status'] == 'True'
                            for c in selected[0].get('status', {}).get('conditions', []))
                check(key, ready, [p['metadata']['name'] for p in selected])
        except (ValueError, KeyError):
            check('core_workloads', False, data)
    if stage == 2:
        check('ros_overlay', Path('/home/ubuntu/rmf_ws/install/setup.bash').exists()
              if role in ('user', 'server') else True, 'source the existing ROS Kilted workspace')
        if role in ('user', 'ran'):
            state = Path('/run/rmf-ran-link') / f'{role}.json'
            check('application_split_link', state.exists(), str(state))
    return {'role': role, 'stage': stage, 'ready': not any(c['status'] == 'blocked' for c in checks),
            'checks': checks, 'note': 'Ready permits monotonic RTT testing only. Clock sync alone does not certify one-way delay; paired error bounds and clock-step checks are required. Doctor cannot certify a TUN/N6 packet path; capture validation is required.'}

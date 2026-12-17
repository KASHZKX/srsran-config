"""Manual per-VM operation; no command changes routes, firewall or clock settings."""
import argparse
import asyncio
import json
import math
import os
from pathlib import Path
import random
import signal
import sys
import tarfile
import time

from .common import POLICIES, ROLES, atomic_json, command, positive, run_id, sha256
from .config import PRB_KEYS, load, trial_factors
from .background import URLLC_FILE, receiver_delivery, urllc_command, urllc_options, urllc_timing


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='command', required=True)
    p.add_argument('--config')
    p.add_argument('--root', default='/home/ubuntu/slice-benchmark')
    p.add_argument('--debug', action='store_true', help='保留原始資料、Radio 日誌、PCAP 與 tar；預設只保留報告')
    sub.add_parser('config-init').add_argument('--output', required=True)
    d = sub.add_parser('doctor')
    d.add_argument('--role', choices=ROLES, required=True)
    d.add_argument('--stage', type=int, choices=(1, 2), default=1)
    d.add_argument('--output')
    q = sub.add_parser('policies')
    q.add_argument('--base', required=True)
    q.add_argument('--output', required=True)
    for name in ('setup', 'start', 'stop', 'status', 'cleanup', 'collect', 'run'):
        q = sub.add_parser(name)
        q.add_argument('--run', type=run_id, required=True)
        q.add_argument('--role', choices=ROLES, required=True)
        if name in ('setup', 'start', 'run'):
            q.add_argument('--stage', type=int, choices=(1, 2), required=True)
        if name == 'collect':
            q.add_argument('--output', required=True)
            q.add_argument('--include', action='append', default=[])
        if name == 'run':
            q.add_argument('--policy', choices=POLICIES, required=True)
            q.add_argument('--du-config', help='required on ran for stage 1; server stores the RAN hash separately')
            q.add_argument('--direction', choices=('ul', 'dl'), default='ul')
        if name == 'run':
            q.add_argument('--bitrate-mbps', type=float)
            q.add_argument('--status-url')
            q.add_argument('--camera-profile', default='off')
            q.add_argument('--seconds', type=float)
            q.add_argument('--warmup', type=float)
    for name in ('udp', 'http'):
        q = sub.add_parser(name)
        q.add_argument('--run', type=run_id, required=True)
        q.add_argument('--bind', default='0.0.0.0' if name == 'udp' else None)
        q.add_argument('--output', required=True)
        q.add_argument('--seconds', type=positive)
        q.add_argument('--warmup', type=float)
        q.add_argument('--cooldown', type=float)
        q.add_argument('--rate', type=positive)
        q.add_argument('--timeout', type=positive)
        if name == 'udp':
            q.add_argument('--start-file', help=argparse.SUPPRESS)
            q.add_argument('--keep-raw', action='store_true', help=argparse.SUPPRESS)
            q.add_argument('--host', required=True)
            q.add_argument('--port', type=int)
            q.add_argument('--payload-bytes', type=int, help=argparse.SUPPRESS)
            q.add_argument('--slice', choices=('embb', 'urllc'), required=True)
        else:
            q.add_argument('--max-pending', type=int)
            q.add_argument('--url', required=True)
    q = sub.add_parser('echo')
    q.add_argument('--bind', required=True)
    q.add_argument('--port', type=int)
    q.add_argument('--payload-bytes', type=int, help=argparse.SUPPRESS)
    q.add_argument('--output', required=True)
    q.add_argument('--seconds', type=positive)
    q = sub.add_parser('monitor')
    q.add_argument('--output', required=True)
    q.add_argument('--seconds', type=positive)
    q.add_argument('--role', choices=ROLES)
    q = sub.add_parser('matrix')
    q.add_argument('--stage', choices=(1, 2), type=int, required=True)
    q.add_argument('--seed', type=int, required=True)
    q.add_argument('--output', required=True)
    q = sub.add_parser('serve', help='Server：啟動探測回音與 iperf，Ctrl+C 自動清理')
    q.add_argument('mode', nargs='?', choices=('no-urllc', 'urllc'), default='no-urllc',
                   help='預設 no-urllc；urllc 同時提供兩個切片的 iperf')
    sub.add_parser('observe', help='Core/User：連續觀測，Ctrl+C 自動收集清理')
    q = sub.add_parser('radio', aliases=['radio-start'], help='背景啟動RAN六元件')
    q.add_argument('policy', nargs='?', choices=POLICIES, default='A')
    sub.add_parser('radio-stop', help='停止本工具管理的RAN')
    sub.add_parser('radio-status', help='查看RAN管理狀態')
    q = sub.add_parser('trial', help='單輪量測，例如 trial A ul 0.25',
                       usage='%(prog)s [政策] [ul|dl] [倍率] [--urllc] [--debug]')
    q.add_argument('policy', nargs='?', choices=POLICIES, default='A')
    q.add_argument('direction', nargs='?', choices=('ul','dl'), default='ul')
    q.add_argument('factor', nargs='?', type=float, default=0)
    q.add_argument('--seconds', type=positive, help=argparse.SUPPRESS)
    q.add_argument('--warmup', type=float, help=argparse.SUPPRESS)
    sub.add_parser('prepare', aliases=['prepare-iperf'], help='RAN：只檢查本機與記錄 UE IP，不產生 iperf 流量')
    sub.add_parser('calibrate', help='RAN：依設定檔校準政策 A 的 UL/DL 容量')
    q = sub.add_parser('batch', help='依設定檔對同一政策做多輪量測',
                       usage='%(prog)s [政策] [ul|dl] [--urllc] [--debug]')
    q.add_argument('policy_pos', nargs='?', choices=POLICIES)
    q.add_argument('direction_pos', nargs='?', choices=('ul','dl'))
    q.add_argument('rounds_pos', nargs='?', type=int, help=argparse.SUPPRESS)
    q.add_argument('--policy', choices=POLICIES)
    q.add_argument('--direction', choices=('ul','dl'))
    q.add_argument('--rounds', type=int, help=argparse.SUPPRESS)
    q.add_argument('--seconds', type=positive, help=argparse.SUPPRESS)
    q.add_argument('--warmup', type=float, help=argparse.SUPPRESS)
    q = sub.add_parser('report', help='讀取 summary.json、報告目錄或既有封存檔，輸出中文分析')
    q.add_argument('--archive', nargs='+', required=True)
    q.add_argument('--output')
    q.add_argument('--rtt-csv', action='store_true', help='從原始封存檔匯出正式量測區間的逐封包 RTT')
    for name in ('serve', 'observe', 'radio', 'trial', 'calibrate', 'batch'):
        sub.choices[name].add_argument('--debug', action='store_true', default=argparse.SUPPRESS,
                                      help='保留此命令的原始診斷資料與 tar')
    for name in ('trial', 'batch'):
        q = sub.choices[name]
        q.add_argument('--urllc', nargs='?', const=True, metavar='RATE',
                       help='依 experiment.json 加入 URLLC UDP 背景流量；舊 RATE 只核對設定值')
        q.add_argument('--urllc-start', type=float, help=argparse.SUPPRESS)
        q.add_argument('--urllc-seconds', type=int, help=argparse.SUPPRESS)
    return p


def condition(args, cfg, run):
    from .lifecycle import pdu, tool_command, identity
    import yaml
    if not run.state['prepared'] or run.state['stage'] != args.stage:
        raise ValueError('setup this role and stage first')
    if run.role != ('ran' if args.stage == 1 else 'server'):
        raise ValueError('stage 1 run is on ran; stage 2 run is on server')
    policy_path = Path(args.du_config).resolve(strict=True) if args.du_config else None
    if policy_path:
        policy_cfg = yaml.safe_load(policy_path.read_text())
        got = [s['sched_cfg'] for s in policy_cfg['cell_cfg'].get('slicing') or []] or [None, None]
        want = [cfg['policies'][args.policy][s] for s in ('embb', 'urllc')]
        if got != want:
            raise ValueError('--du-config does not match --policy')
    # Capture the running DU command line; a file alone does not prove active policy.
    if args.stage == 1:
        if policy_path is None:
            raise ValueError('stage 1 requires --du-config for active DU validation')
        processes = []
        for entry in Path('/proc').glob('[0-9]*/cmdline'):
            try:
                argv = [s.decode() for s in entry.read_bytes().split(b'\0') if s]
                if argv and Path(argv[0]).name in ('odu', 'srsdu'):
                    processes.append(argv)
            except (OSError, UnicodeError):
                pass
        if len(processes) != 1 or '-c' not in processes[0]:
            raise ValueError('cannot verify one running DU; start the complete radio stack first')
        active = Path(processes[0][processes[0].index('-c') + 1])
        if not active.is_absolute() or sha256(active) != sha256(policy_path):
            raise ValueError('running DU configuration differs; restart all six radio components for this policy')
    duration = args.seconds if args.seconds is not None else cfg['duration_s']
    warmup = args.warmup if args.warmup is not None else cfg['warmup_s']
    urllc_load = getattr(args, 'urllc_load', None)
    positive(duration)
    if args.stage == 1 and warmup != 0:
        raise ValueError('UDP正式探測已取消暖機；warmup_s 必須為0')
    if not math.isfinite(warmup) or warmup < 0:
        raise ValueError('warmup must be finite and nonnegative')
    if not math.isfinite(args.bitrate_mbps) or args.bitrate_mbps < 0:
        raise ValueError('bitrate must be finite and nonnegative')
    manifest = dict(run=run.name, stage=args.stage, policy=args.policy,
                    policy_values={kind: None if settings is None else [settings[key] for key in PRB_KEYS]
                                   for kind, settings in cfg['policies'][args.policy].items()}, configuration=cfg,
                    du_config=str(policy_path) if policy_path else None,
                    du_sha256=sha256(policy_path) if policy_path else None,
                    duration_s=duration, warmup_s=warmup, cooldown_s=cfg['cooldown_s'],
                    direction=args.direction, offered_mbps=args.bitrate_mbps,
                    camera_profile=args.camera_profile, wall_ns=time.time_ns(),
                    path_validated=False, single_way_validated=False)
    if getattr(args, 'experiment_context', None) is not None:
        manifest['experiment_context'] = args.experiment_context
    if urllc_load:
        manifest['urllc_background'] = urllc_load
    target = run.directory / 'manifest.json'
    if target.exists():
        raise ValueError('this run already contains a condition; choose a fresh run id')
    atomic_json(target, manifest)
    started = []
    children = {}
    urllc_due = None
    background_files = {'background': 'iperf-client.json', 'background-urllc': URLLC_FILE}

    def background_error(name):
        try:
            return json.loads((run.directory / background_files[name]).read_text()).get('error') or ''
        except (OSError, ValueError):
            return ''

    try:
        if args.stage == 1:
            gate_path = run.directory / 'probe-start.json'
            ue_addresses = {}
            for ns, name, dest, pool in (('ue1', 'embb', cfg['camera_dn'], cfg['embb_pool']),
                                        ('ue2', 'urllc', cfg['mec'], cfg['urllc_pool'])):
                source = pdu(ns, pool)
                ue_addresses[name] = source
                children['probe-' + name] = run.spawn('probe-' + name, ['ip', 'netns', 'exec', ns,
                          *tool_command('udp', '--run', run.name, '--slice', name,
                            '--host', dest, '--bind', source, '--port', cfg['echo_port'],
                            '--seconds', duration, '--warmup', warmup, '--cooldown', cfg['cooldown_s'],
                            '--rate', cfg['probe_hz'],
                            '--timeout', cfg['request_timeout_s'], '--payload-bytes', cfg['probe_payload_bytes'], '--start-file', gate_path,
                            *(['--keep-raw'] if run.state.get('debug',False) else []),
                            '--output', run.directory / f'probe-{name}.jsonl')],
                          run.directory / f'probe-{name}.console')
                started.append('probe-' + name)
            ready_deadline = time.monotonic() + 30
            while not all((run.directory / f'probe-{name}.ready.json').exists() for name in ('embb','urllc')):
                if any(child.poll() is not None for child in children.values()) or time.monotonic() > ready_deadline:
                    raise RuntimeError('兩個 UE 的獨立 TX/RX 尚未就緒')
                time.sleep(.01)
            anchors = dict(wall_ns=time.time_ns(), mono_ns=time.monotonic_ns())
            if args.bitrate_mbps:
                argv = ['ip', 'netns', 'exec', 'ue1', 'iperf3', '-c', cfg['camera_dn'],
                        '-p', cfg['iperf_port'], '-u', '-b', f'{args.bitrate_mbps}M',
                        '-l', cfg['embb_iperf_payload_bytes'],
                        '-t', str(math.ceil(warmup + duration + cfg['embb_iperf_lead_s'] + cfg['embb_iperf_tail_s'])),
                        '-i', cfg['iperf_interval_s'], '-J', '--get-server-output']
                if args.direction == 'dl':
                    argv.append('-R')
                children['background'] = run.spawn('background', argv, run.directory / 'iperf-client.json')
                started.append('background')
            common_start = time.monotonic_ns() + round(cfg['embb_iperf_lead_s'] * 1e9)
            measure_end = common_start + round((warmup + duration) * 1e9)
            gate = dict(run=run.name, start_mono_ns=common_start)
            if urllc_load:
                urllc_due = common_start + round(urllc_load['start_s'] * 1e9)
            elif not args.bitrate_mbps:
                gate['cooldown_mono_ns'] = measure_end
            atomic_json(gate_path, gate)
            manifest.update(probe_design='decoupled-v3', start_mono_ns=common_start,
                            cooldown_mono_ns=gate.get('cooldown_mono_ns'),
                            expected_measure_packets=math.ceil((warmup+duration)*cfg['probe_hz'])-math.ceil(warmup*cfg['probe_hz']))
            manifest['probe_profile'] = dict(design='decoupled-v3', cooldown_mode='receive-only', capture_mode='fixed-memory-v1', payload_bytes=cfg['probe_payload_bytes'],
                rate_hz=cfg['probe_hz'], duration_s=duration, warmup_s=warmup,
                cooldown_s=cfg['cooldown_s'], timeout_s=cfg['request_timeout_s'])
            atomic_json(target, manifest)
        else:
            if not args.status_url:
                raise ValueError('stage 2 requires the actual UE2 --status-url')
            children['http-probe'] = run.spawn('http-probe', tool_command('http', '--run', run.name, '--url', args.status_url,
                      '--seconds', duration, '--warmup', warmup, '--cooldown', cfg['cooldown_s'],
                      '--rate', cfg['probe_hz'],
                      '--timeout', cfg['request_timeout_s'], '--max-pending', cfg['max_pending'],
                      '--output', run.directory / 'http-status.jsonl'), run.directory / 'http-status.console')
            started.append('http-probe')
        def validate(name):
            if name.startswith('probe-') or name == 'http-probe':
                from .common import read_rows
                filename = 'http-status.jsonl' if name == 'http-probe' else name + '.jsonl'
                if not (run.directory / filename).is_file():
                    raise RuntimeError(f'{name} did not create a measurement file')
                rows = list(read_rows(run.directory / filename))
                if not rows or rows[-1].get('event') != 'finished':
                    raise RuntimeError(f'{name} did not write a completed measurement')
            elif name in background_files:
                result = json.loads((run.directory / background_files[name]).read_text())
                if result.get('error'):
                    raise RuntimeError(f'{name}: {result["error"]}')
                if name == 'background':
                    from .udp_session import background_coverage
                    manifest['background_coverage'] = background_coverage(
                        result, anchors, common_start + round(warmup * 1e9), measure_end)
                else:
                    delivery = receiver_delivery(result)
                    if not delivery or delivery['lost_percent'] is None:
                        raise RuntimeError('缺少 URLLC iperf 接收端統計')
                    manifest['urllc_timing'] = urllc_timing(
                        result, anchors, urllc_requested, urllc_launched, common_start, measure_end,
                        urllc_load['duration_s'])
                atomic_json(target, manifest)

        checked = set()
        until = time.monotonic() + warmup + duration + cfg['cooldown_s'] + cfg['request_timeout_s'] + (25 if args.stage == 1 else 1)
        while time.monotonic() < until:
            for name, child in children.items():
                if name in checked:
                    continue
                code = child.poll()
                if code is not None:
                    if code != 0:
                        detail = background_error(name) if name in background_files else ''
                        raise RuntimeError(f'{name} exited ({code}); measurement stopped' + (': ' + str(detail) if detail else ''))
                    validate(name)
                    checked.add(name)
            if urllc_due is not None and time.monotonic_ns() >= urllc_due:
                urllc_requested = urllc_due
                name = 'background-urllc'
                argv = urllc_command(cfg, args.direction, urllc_load, ue_addresses['urllc'])
                started.append(name)
                urllc_launched = time.monotonic_ns()
                try:
                    children[name] = run.spawn(name, argv, run.directory / URLLC_FILE)
                except RuntimeError as exc:
                    detail = background_error(name)
                    raise RuntimeError(f'URLLC iperf 啟動失敗；確認 Server 已執行 serve urllc：{detail or exc}') from exc
                urllc_due = None
            if (args.stage == 1 and 'cooldown_mono_ns' not in gate and urllc_due is None
                    and not (background_files.keys() & (children.keys() - checked))):
                # Begin the receive-only cooldown after both background clients exit.
                gate['cooldown_mono_ns'] = max(measure_end, time.monotonic_ns() + 100_000_000)
                atomic_json(gate_path, gate)
                manifest['cooldown_mono_ns'] = gate['cooldown_mono_ns']
                atomic_json(target, manifest)
            for name, record in run.state['processes'].items():
                if name not in started and not (record['start'] and identity(record['pid']) == record['start']):
                    raise RuntimeError(f'{name} stopped unexpectedly')
            if urllc_due is None and len(checked) == len(started):
                break
            pause = .2 if urllc_due is None else min(.2, max(0, (urllc_due - time.monotonic_ns()) / 1e9))
            time.sleep(pause)
        pending = set(started) - checked
        if urllc_due is not None:
            pending.add('background-urllc')
        if pending:
            raise RuntimeError('measurement processes exceeded their absolute deadline; pending=' + ','.join(sorted(pending)))
    except BaseException as exc:
        # Small failure metadata survives even when default raw-data cleanup runs.
        def process_info(pid):
            if pid is None:
                return {}
            info = {'pid':pid}
            try:
                info['state'] = Path(f'/proc/{pid}/status').read_text().split('State:',1)[1].splitlines()[0].strip()
                info['wait_channel'] = Path(f'/proc/{pid}/wchan').read_text().strip()
            except (OSError,IndexError):
                info['state'] = 'exited'
            return info
        diagnostics = {'error':str(exc), 'mono_ns':time.monotonic_ns(),
                       'children':{name:dict(process_info(getattr(child,'pid',None)),returncode=child.poll())
                                   for name,child in children.items()}}
        gate = run.directory / 'probe-start.json'
        if gate.exists():
            diagnostics['phase_gate'] = json.loads(gate.read_text())
        for name in ('embb','urllc'):
            ready = run.directory / f'probe-{name}.ready.json'
            if ready.exists():
                data = json.loads(ready.read_text())
                diagnostics[name] = {key:process_info(data[key]) for key in ('sender_pid','receiver_pid')}
        atomic_json(run.directory / 'failure-diagnostics.json', diagnostics)
        raise
    finally:
        run.stop(started)


def main():
    command_parser = parser()
    args = command_parser.parse_args()
    try:
        if args.command == 'report':
            from .report import write_report
            write_report(args.archive, args.output or (str(args.archive[0]) + '-report'), rtt_csv=args.rtt_csv)
            return
        cfg = load(args.config)
        urllc_load = None
        if args.command in ('trial', 'batch', 'run'):
            overrides = [(args.seconds, 'duration_s'), (args.warmup, 'warmup_s')]
            if args.command == 'batch':
                args.policy = args.policy or args.policy_pos or 'A'
                args.direction = args.direction or args.direction_pos or 'ul'
                overrides.extend((value, 'batch_rounds') for value in (args.rounds, args.rounds_pos))
            if args.command == 'run':
                overrides.append((args.bitrate_mbps, 'manual_run_bitrate_mbps'))
            for value, key in overrides:
                if value is not None and value != cfg[key]:
                    command_parser.error(f'請在 experiment.json 設定 {key}，命令列不可覆蓋')
            if args.command == 'run':
                args.bitrate_mbps = cfg['manual_run_bitrate_mbps']
        if args.command in ('trial', 'batch'):
            urllc_load = urllc_options(cfg, args.urllc, args.urllc_start, args.urllc_seconds)
        if args.command in ('serve', 'observe', 'radio', 'radio-start', 'radio-stop', 'radio-status', 'trial', 'prepare', 'prepare-iperf', 'calibrate', 'batch'):
            from .workflow import serve, calibrate, control_directory, prepare_iperf
            repo = Path(__file__).resolve().parents[2]
            if args.command in ('serve', 'observe'):
                serve(repo, args.root, cfg, observer=args.command == 'observe', debug=args.debug,
                      urllc=getattr(args, 'mode', None) == 'urllc')
            elif args.command in ('radio', 'radio-start', 'radio-stop', 'radio-status'):
                from .radio_control import radio_start, radio_stop, radio_status
                control = control_directory(args.root)
                if args.command in ('radio', 'radio-start'):
                    radio_start(repo, args.root, cfg, control, args.policy, debug=args.debug)
                elif args.command == 'radio-stop':
                    radio_stop(repo, args.root, cfg, control)
                else:
                    radio_status(control)
            elif args.command == 'trial':
                from .workflow import trial
                trial(repo, args.root, cfg, control_directory(args.root), args.policy,
                      args.direction, args.factor, strict_report=True, debug=args.debug,
                      urllc_load=urllc_load)
            elif args.command == 'batch':
                from .batch import run_batch
                if not run_batch(repo, args.root, cfg, control_directory(args.root), args.policy,
                                 args.direction, debug=args.debug,
                                 urllc_load=urllc_load):
                    raise SystemExit(1)
            elif args.command in ('prepare', 'prepare-iperf'):
                prepare_iperf(repo, cfg, control_directory(args.root))
            else:
                calibrate(repo, args.root, cfg, control_directory(args.root), debug=args.debug)
            return
        if args.command == 'config-init':
            if Path(args.output).exists():
                raise ValueError('configuration already exists; edit it explicitly')
            atomic_json(args.output, cfg)
        elif args.command == 'policies':
            from .policies import generate
            print(json.dumps(generate(args.base, args.output, cfg), indent=2))
        elif args.command == 'doctor':
            from .observe import doctor
            result = doctor(args.role, cfg, args.stage)
            if args.output:
                atomic_json(args.output, result)
            print(json.dumps(result, indent=2))
            if not result['ready']:
                raise SystemExit(2)
        elif args.command in ('udp', 'http', 'echo', 'monitor'):
            from . import probe, observe
            if args.command in ('udp', 'http'):
                for arg, key in (('seconds', 'duration_s'), ('warmup', 'warmup_s'),
                                 ('cooldown', 'cooldown_s'), ('rate', 'probe_hz'), ('timeout', 'request_timeout_s')):
                    if getattr(args, arg) is None:
                        setattr(args, arg, cfg[key])
                if args.command == 'udp':
                    args.port = cfg['echo_port'] if args.port is None else args.port
                    args.payload_bytes = cfg['probe_payload_bytes'] if args.payload_bytes is None else args.payload_bytes
                    args.keep_raw = args.keep_raw or args.debug
                if args.command == 'http':
                    args.max_pending = cfg['max_pending'] if args.max_pending is None else args.max_pending
                    if args.max_pending <= 0:
                        raise ValueError('max-pending must be positive')
                coro = getattr(probe, args.command)(args)
            elif args.command == 'echo':
                port = cfg['echo_port'] if args.port is None else args.port
                payload_bytes = cfg['probe_payload_bytes'] if args.payload_bytes is None else args.payload_bytes
                coro = probe.echo(args.bind, port, args.output, args.seconds, payload_bytes)
            else:
                coro = observe.monitor(args.output, args.seconds, args.role, cfg)
            asyncio.run(coro)
        elif args.command == 'matrix':
            rng = random.Random(args.seed)
            rows = []
            for repeat in range(1, cfg['repetitions'] + 1):
                conditions = []
                if args.stage == 1:
                    for direction in ('ul', 'dl'):
                        capacity = cfg[f'capacity_{direction}_mbps']
                        if capacity is None:
                            raise ValueError('calibrate A UL/DL and set both capacities first')
                        positive(capacity)
                        for fraction in trial_factors(cfg):
                            for policy in POLICIES:
                                conditions.append(dict(policy=policy, direction=direction,
                                                       fraction=fraction, offered_mbps=capacity * fraction))
                else:
                    if len(cfg['camera_profiles']) != 3:
                        raise ValueError('lock three calibrated nonzero camera_profiles first')
                    for profile in ['off', *cfg['camera_profiles']]:
                        for policy in POLICIES:
                            conditions.append(dict(policy=policy, camera_profile=profile))
                rng.shuffle(conditions)
                rows += [dict(repeat=repeat, stage=args.stage, seed=args.seed, **c) for c in conditions]
            atomic_json(args.output, {'seed': args.seed, 'configuration': cfg, 'conditions': rows,
                        'execution': 'manual; fully restart radio and verify paths at each policy change'})
        else:
            from .lifecycle import Run, setup, start_services, identity
            from .observe import snapshot
            run = Run(args.root, args.run, args.role)
            with run.lock():
                if args.command == 'setup':
                    setup(run, cfg, args.stage)
                elif args.command == 'status':
                    print(json.dumps(dict(run.state, live={k: bool(v['start']) and identity(v['pid']) == v['start']
                          for k, v in run.state['processes'].items()}), indent=2))
                elif args.command == 'collect':
                    if any(v['start'] and identity(v['pid']) == v['start'] for v in run.state['processes'].values()):
                        raise ValueError('stop this role before collecting its stable local files')
                    atomic_json(run.directory / 'after.json', snapshot(run.role, run.state.get('configuration', cfg)))
                    if Path(args.output).exists():
                        raise ValueError('archive already exists')
                    with tarfile.open(args.output, 'x:gz') as archive:
                        archive.add(run.directory, arcname=f'{run.name}/{run.role}')
                        for i, source in enumerate(args.include):
                            path = Path(source).resolve(strict=True)
                            archive.add(path, arcname=f'{run.name}/{run.role}/included/{i}-{path.name}')
                elif args.command in ('start', 'run'):
                    if cfg != run.state.get('configuration'):
                        raise ValueError('configuration differs from setup snapshot')
                    if args.command == 'start':
                        start_services(run, cfg, args.stage)
                    else:
                        condition(args, cfg, run)
                elif args.command in ('stop', 'cleanup'):
                    run.cleanup() if args.command == 'cleanup' else run.stop()
                else:
                    raise ValueError('TCP calibration is manual: see RUNBOOK.zh-TW.md; no hidden process launch')
    except KeyboardInterrupt:
        if args.command == 'batch':
            print('實驗中斷，錯誤', flush=True)
            raise SystemExit(1)
    except (ValueError, RuntimeError, OSError) as exc:
        print('實驗中斷，錯誤' if args.command == 'batch' else f'slice-benchmark: {exc}', file=sys.stderr)
        raise SystemExit(1)

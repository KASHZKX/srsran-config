"""Short per-VM commands with fresh IDs and automatic result preservation."""
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import pwd
import random
import shutil
import socket
import statistics
import tarfile
import time

from .common import atomic_json, sha256
from .config import load, trial_factors
from .background import URLLC_FILE, receiver_table
from .lifecycle import Run, identity, setup, start_services
from .observe import snapshot
from .radio import fresh_id, require_host, require_ready_radio
from .report import (average_columns, average_line, average_values, measurement_settings,
                     show_averages, write_experiment_probes)
from .storage import discard

CALIBRATION_KEYS = ('calibration_duration_s', 'calibration_repetitions', 'calibration_trim_s', 'iperf_interval_s')

def control_directory(root):
    path = Path(root).resolve() / ('.control-' + str(os.geteuid()))
    if path.is_symlink():
        raise ValueError('control directory must not be a symlink')
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.stat().st_uid != os.geteuid():
        raise ValueError('control directory owner mismatch')
    return path


def _readable_export(path, repo):
    if os.geteuid() == 0:
        owner = pwd.getpwnam(os.environ.get('SUDO_USER') or Path(repo).owner())
        if owner.pw_uid:
            os.chown(path, owner.pw_uid, owner.pw_gid)


def readable_report(directory, repo):
    if os.geteuid() == 0:
        directory = Path(directory)
        directory.chmod(0o755)
        _readable_export(directory, repo)
        for file in directory.iterdir():
            if file.is_file():
                file.chmod(0o644)
                _readable_export(file, repo)


def retain_iperf(run, directory, direction):
    # Keep original receiver interval values in iperf's text column layout.
    for name, filename in (('embb', 'iperf-client.json'), ('urllc', URLLC_FILE)):
        try:
            data = json.loads((run.directory / filename).read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            continue
        lines = receiver_table(data, direction)
        if lines:
            directory.mkdir(parents=True, exist_ok=True)
            (directory / f'iperf-{name}.txt').write_text('\n'.join(lines) + '\n', encoding='utf-8')


def new_run(root, name, role, debug=False):
    runtime = Path(root) if debug else control_directory(root) / 'work'
    run = Run(runtime, name, role)
    run.state.update(debug=debug, temporary=not debug, result_root=str(Path(root).resolve()))
    run.save()
    return run


def finish(run, cfg, repo, announce=True):
    with run.lock():
        run.stop()
        if run.state.get('debug', True):
            atomic_json(run.directory / 'after.json', snapshot(run.role, cfg))
        run.cleanup()
        if not run.state.get('debug', True):
            return run.directory
        exports = Path(run.state.get('result_root', run.directory.parents[1])) / 'exports'
        if not exports.exists():
            exports.mkdir(mode=0o755)
            exports.chmod(0o755)
        archive = exports / f'{run.name}-{run.role}.tar.gz'
        with tarfile.open(archive, 'x:gz') as tar:
            tar.add(run.directory, arcname=f'{run.name}/{run.role}')
        _readable_export(archive, repo)
    if announce:
        print(f'已停止、清理並保存原始資料：{archive}', flush=True)
    return archive


def _alive(run):
    return {name: bool(rec['start']) and identity(rec['pid']) == rec['start']
            for name, rec in run.state['processes'].items()}


def serve(repo, root, cfg, observer=False, debug=False, urllc=False):
    role = socket.gethostname().split('.')[0]
    if observer:
        if role not in ('core', 'user'):
            raise ValueError('observe 請在 Core 或 User VM 執行；Server 使用 serve')
    else:
        require_host('server')
    if os.geteuid() == 0:
        raise ValueError('Server/Core/User 觀測入口以 ubuntu 執行即可，不需 sudo')
    if observer and not debug:
        print('預設不記錄觀測資料；需要資源與時鐘診斷時使用 observe --debug。', flush=True)
        return
    cfg = json.loads(json.dumps(cfg))
    if role == 'core':
        from .common import command
        pods = json.loads(command([*cfg['kubectl'], '-n', cfg['namespace'], 'get', 'pods', '-l', 'nf=upf1', '-o', 'json']).stdout)['items']
        ready = [p for p in pods if any(c['type'] == 'Ready' and c['status'] == 'True'
                  for c in p.get('status', {}).get('conditions', []))]
        if len(ready) != 1:
            raise ValueError('Core 需要唯一 Ready 的 UPF1 pod')
        cfg['upf1_pod'] = ready[0]['metadata']['name']
        cfg['upf1_n6_interface'] = cfg['upf1_n6_interface'] or 'n6cam'
    if role == 'server':
        from .observe import capture
        ports = [('u', cfg['echo_port']), ('t', cfg['iperf_port'])]
        if urllc:
            ports.extend([('t', cfg['urllc_iperf_port']), ('u', cfg['urllc_iperf_port'])])
        for kind, port in ports:
            result = capture(['ss', '-H', '-ln' + kind, f'sport = :{port}'])
            if result.get('returncode') != 0 or result.get('stdout', '').strip():
                raise ValueError(f'測試埠 {port} 已占用或無法檢查；請回到既有 serve 終端，或停止舊輪自有程序')
    control = control_directory(root)
    with (control / ('service-' + role + '.lock')).open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError('此 VM 已有簡化入口在執行，請沿用原終端') from exc
        run = new_run(root, fresh_id('service-' + role), role, debug)
        try:
            with run.lock():
                setup(run, cfg, 1)
                start_services(run, cfg, 1, json_iperf=role == 'server', urllc=urllc)
            print(f'{role} 已就緒。此終端保持開啟；整批實驗結束時按 Ctrl+C 自動收集與清理。', flush=True)
            if role == 'server':
                endpoint = f'；URLLC {cfg["mec"]}:{cfg["urllc_iperf_port"]}' if urllc else ''
                print(f'iperf：eMBB {cfg["camera_dn"]}:{cfg["iperf_port"]}{endpoint}', flush=True)
            if debug:
                print(f'連續觀測 session：{run.name}\n每輪 RAN 有獨立 run ID；echo 依 run token、資源紀錄依時間區間對應。', flush=True)
            else:
                print('精簡模式：提供 echo／iperf 服務，不保留 Server 原始資料。', flush=True)
            while True:
                live = _alive(run)
                if not live or not all(live.values()):
                    raise RuntimeError('服務提早停止：' + str(live))
                time.sleep(.5)
        except KeyboardInterrupt:
            print('\n結束服務。', flush=True)
        finally:
            finish(run, cfg, repo)
            discard(run)


def receiver_capacity(data, direction, cfg=None):
    cfg = load() if cfg is None else cfg
    duration = cfg['calibration_duration_s']
    trim = cfg['calibration_trim_s']
    if data.get('error'):
        raise ValueError('iperf3: ' + str(data['error']))
    receiver = data.get('server_output_json') if direction == 'ul' else data
    if not isinstance(receiver, dict):
        raise ValueError('缺少接收端 JSON；請在 Server 使用新的 serve 入口（含 iperf3 -J）')
    if receiver.get('error'):
        raise ValueError('接收端 iperf3: ' + str(receiver['error']))
    values = []
    for interval in receiver.get('intervals', []):
        row = interval.get('sum', {})
        if row.get('sender') is not False or row.get('omitted', False):
            continue
        if row.get('start', -1) < trim - 1e-6 or row.get('end', math.inf) > duration - trim + 1e-6:
            continue
        rate = row.get('bits_per_second', 0) / 1e6
        if math.isfinite(rate) and rate >= 0:
            values.append(rate)
    if len(values) < max(5, (duration - 2 * trim) // (2 * cfg['iperf_interval_s'])):
        raise ValueError('接收端穩定區間不足，不能鎖定容量；保留原始檔供檢查')
    capacity = statistics.median(values)
    if capacity <= 0:
        raise ValueError('接收端容量為零，請先檢查服務與路徑')
    return {'mbps': capacity, 'interval_samples': len(values), 'stable_start_s': trim,
            'stable_end_s': duration - trim, 'source': 'server_receiver' if direction == 'ul' else 'client_receiver'}


def calibration_signature(repo, cfg, du):
    fixed = {k: cfg[k] for k in ('mec', 'camera_dn', 'embb_pool', 'urllc_pool', 'echo_port', 'iperf_port')}
    fixed['radio_invariant_sha256'] = du['invariant_sha256']
    fixed['base_files'] = {name: sha256(Path(repo) / 'multi-ue' / name)
                          for name in ('cu_cp.yml', 'cu_up.yml', 'ue.conf', 'ue2.conf', 'multi_ue_scenario.grc')}
    return hashlib.sha256(json.dumps(fixed, sort_keys=True).encode()).hexdigest()


def load_calibration(control, repo=None, cfg=None, du=None):
    if cfg is not None and cfg['capacity_ul_mbps'] is not None:
        return {'run': 'experiment.json', 'policy': 'A',
                'signature': calibration_signature(repo, cfg, du) if repo is not None else None,
                'capacity_ul_mbps': cfg['capacity_ul_mbps'], 'capacity_dl_mbps': cfg['capacity_dl_mbps']}
    file = Path(control) / 'calibration.json'
    if not file.exists():
        raise ValueError('尚未校準容量；先執行 prepare 準備，再執行 calibrate 開始 A 的 UL/DL 容量校準')
    result = json.loads(file.read_text())
    if repo is not None and result['signature'] != calibration_signature(repo, cfg, du):
        raise ValueError('無線／UE／路徑配置與校準時不同，請回政策 A 重新校準')
    if cfg is not None and 'parameters' in result:
        parameters = {key: cfg[key] for key in CALIBRATION_KEYS}
        if result['parameters'] != parameters or result.get('policy_settings') != cfg['policies']['A']:
            raise ValueError('容量校準參數或政策 A 已變更，請回政策 A 重新校準')
    return result


def _preparation_identity(repo, cfg, du):
    return {'configuration_signature': calibration_signature(repo, cfg, du),
            'du_pid': du['pid'], 'du_process_start': du['process_start'], 'pdu': du['pdu']}


def prepare_iperf(repo, cfg, control):
    require_host('ran')
    if os.geteuid() != 0:
        raise ValueError('RAN 準備步驟請由操作者以 sudo 執行')
    missing = [name for name in ('ip', 'iperf3') if not shutil.which(name)]
    if missing:
        raise ValueError('缺少工具：' + ', '.join(missing))
    du = require_ready_radio(cfg)
    record = {'id': fresh_id('prepare'), 'policy': du['policy'],
              **_preparation_identity(repo, cfg, du),
              'server': cfg['camera_dn'], 'iperf_port': cfg['iperf_port'],
              'server_readiness': 'not_probed', 'traffic_started': False}
    atomic_json(Path(control) / 'preparations' / (record['id'] + '.json'), record)
    atomic_json(Path(control) / 'iperf-preparation.json', record)
    print(f'本機 iperf 準備完成：政策 {du["policy"]}；UE1={du["pdu"]["embb"]}；UE2={du["pdu"]["urllc"]}', flush=True)
    print(f'Server 端點 {cfg["camera_dn"]}:{cfg["iperf_port"]} 請另以 serve 保持服務。此步未啟動 iperf client，也未探測 Server 可達性。', flush=True)
    print('需要測量時，再由你執行 calibrate 開始容量校準，或執行 trial 或 batch 開始單輪。', flush=True)
    return record


def require_iperf_preparation(control, repo, cfg, du):
    file = Path(control) / 'iperf-preparation.json'
    if not file.exists():
        raise ValueError('尚未準備 iperf；先執行 prepare。本步不會自動啟動 RAN 或 iperf')
    record = json.loads(file.read_text())
    identity = _preparation_identity(repo, cfg, du)
    if any(record.get(key) != value for key, value in identity.items()):
        raise ValueError('RAN／PDU／配置已變更；請重新執行 prepare 準備 iperf，再決定是否開始測量')
    return record


def calibrate(repo, root, cfg, control, debug=False):
    require_host('ran')
    if os.geteuid() != 0:
        raise ValueError('容量校準請由操作者以 sudo 執行')
    du = require_ready_radio(cfg, 'A')
    preparation = require_iperf_preparation(control, repo, cfg, du)
    run = new_run(root, fresh_id('cal-A'), 'ran', debug)
    records = []
    success = False
    try:
        with run.lock():
            setup(run, cfg, 1)
            start_services(run, cfg, 1)
            duration = cfg['calibration_duration_s']
            repeats = cfg['calibration_repetitions']
            trim = cfg['calibration_trim_s']
            for direction in ('ul', 'dl'):
                for repeat in range(1, repeats + 1):
                    name = f'tcp-{direction}-{repeat}'
                    print(f'容量校準 {direction.upper()} {repeat}/{repeats}：{duration} 秒；接收端穩定區間 {trim:g}–{duration-trim:g} 秒 …', flush=True)
                    argv = ['ip', 'netns', 'exec', 'ue1', 'iperf3', '-c', cfg['camera_dn'],
                            '-p', str(cfg['iperf_port']), '-t', str(duration), '-i', str(cfg['iperf_interval_s']), '-J', '--get-server-output']
                    if direction == 'dl':
                        argv.append('-R')
                    output = run.directory / (name + '.json')
                    process = run.spawn(name, argv, output)
                    deadline = time.monotonic() + duration + 20
                    while process.poll() is None and time.monotonic() < deadline:
                        time.sleep(.2)
                    if process.poll() is None:
                        raise RuntimeError('iperf3 等待逾時；本輪資料保留')
                    data = json.loads(output.read_text())
                    if process.returncode:
                        raise RuntimeError('iperf3 失敗：' + str(data.get('error', process.returncode)))
                    parsed = receiver_capacity(data, direction, cfg)
                    record = dict(direction=direction, repeat=repeat, **parsed)
                    records.append(record)
                    atomic_json(run.directory / 'calibration-progress.json', records)
                    run.stop([name])
                    print(f'  接收端穩定速率：{parsed["mbps"]:.3f} Mbps', flush=True)
            result = {'run': run.name, 'policy': 'A', 'signature': calibration_signature(repo, cfg, du),
                'preparation': preparation,
                'capacity_ul_mbps': statistics.median(r['mbps'] for r in records if r['direction'] == 'ul'),
                'capacity_dl_mbps': statistics.median(r['mbps'] for r in records if r['direction'] == 'dl'),
                'method': 'median of TCP run medians from receiver intervals',
                'parameters': {key: cfg[key] for key in CALIBRATION_KEYS},
                'policy_settings': cfg['policies']['A'],
                'records': records, 'du_sha256': du['sha256']}
            atomic_json(run.directory / 'calibration.json', result)
            atomic_json(Path(control) / 'calibration.json', result)
            success = True
            print(f'\n校準完成：UL C={result["capacity_ul_mbps"]:.3f} Mbps；DL C={result["capacity_dl_mbps"]:.3f} Mbps。', flush=True)
            print(f'容量基準：{Path(control) / "calibration.json"}', flush=True)
            print('下一步：由你執行 trial 或 batch 做單輪。換政策時由你重啟 Core／RAN；四政策沿用此組容量。', flush=True)
            return result
    except BaseException as exc:
        atomic_json(run.directory / 'failure.json', {'error': str(exc), 'interrupted': isinstance(exc, KeyboardInterrupt)})
        raise
    finally:
        archive = finish(run, cfg, repo)
        record = {'kind': 'calibration', 'status': 'complete' if success else 'failed',
                  'run': run.name, 'debug': debug, 'calibration': str(Path(control) / 'calibration.json')}
        if debug:
            record['archive'] = str(archive)
        if (run.directory / 'failure.json').exists():
            record.update(json.loads((run.directory / 'failure.json').read_text()))
        atomic_json(Path(control) / 'last-result.json', record)
        discard(run)


def trial(repo, root, cfg, control, policy, direction, factor,
          context=None, strict_report=False, debug=False, report_output=None, urllc_load=None):
    from argparse import Namespace
    from .cli import condition
    require_host('ran')
    if os.geteuid() != 0:
        raise ValueError('單輪量測請由操作者以 sudo 執行')
    du = require_ready_radio(cfg, policy)
    preparation = require_iperf_preparation(control, repo, cfg, du)
    if factor not in trial_factors(cfg):
        raise ValueError('負載選 ' + '、'.join(f'{value:g}' for value in trial_factors(cfg)))
    calibration = load_calibration(control, repo, cfg, du) if factor else None
    bitrate = factor * calibration[f'capacity_{direction}_mbps'] if factor else 0
    name = fresh_id(f'trial-{policy}-{direction}-{str(factor).replace(".","p")}')
    run = new_run(root, name, 'ran', debug)
    report = values = None
    measurement_finished = False
    failure = None
    try:
        with run.lock():
            setup(run, cfg, 1)
            start_services(run, cfg, 1)
            atomic_json(run.directory / 'load-selection.json', {'factor': factor, 'offered_mbps': bitrate,
                        'calibration': calibration, 'preparation': preparation, 'radio_config': str(du['path'])})
            args = Namespace(stage=1, policy=policy, du_config=str(du['path']), direction=direction,
                bitrate_mbps=bitrate, status_url=None, camera_profile='off', seconds=None, warmup=None,
                urllc_load=urllc_load,
                experiment_context={'configuration_signature': calibration_signature(repo, cfg, du),
                    **(context or {})})
            condition(args, cfg, run)
            measurement_finished = True
    except BaseException as exc:
        failure = {'error': str(exc), 'error_type': type(exc).__name__,
                   'interrupted': isinstance(exc, KeyboardInterrupt)}
        diagnostics = run.directory / 'failure-diagnostics.json'
        if diagnostics.exists():
            failure['diagnostics'] = json.loads(diagnostics.read_text())
        atomic_json(run.directory / 'failure.json', failure)
        raise
    finally:
        report_dir = Path(report_output) if report_output is not None else Path(root) / 'exports' / (run.name + '-report')
        result = None
        record = {'kind': 'trial', 'report': str(report_dir), 'run': run.name, 'debug': debug,
                  'status': 'failed'}
        try:
            archive = finish(run, cfg, repo, announce=False)
            if debug:
                record['archive'] = str(archive)
            retain_iperf(run, report_dir, direction)
            result = write_experiment_probes(archive, report_dir)
            report = result['reports'][0]
            if measurement_finished:
                if not report['valid_for_comparison'] or not {'embb', 'urllc'} <= report['probes'].keys():
                    record['status'] = 'invalid'
                    reasons = '、'.join(report['invalid_reasons']) or '缺少切片探測紀錄'
                    raise ValueError(f'本輪量測無效。{reasons}')
                values = average_values(report, bool(urllc_load))
                if report_output is None:
                    columns = ','.join(average_columns(bool(urllc_load)))
                    (report_dir / 'summary.csv').write_text(columns + '\n' + average_line(values), encoding='utf-8')
                    print(f'{name}｜政策 {policy}｜{direction.upper()}｜eMBB 背景 {factor:g}C（{bitrate:.6g} Mbps）', flush=True)
                    print(measurement_settings(cfg, urllc_load), flush=True)
                    print('平均報告', flush=True)
                    show_averages(values)
                    print(f'檔案位置 {report_dir}', flush=True)
                    if debug:
                        print(f'診斷封存 {archive}', flush=True)
                record['status'] = 'complete'
        except (ValueError, OSError) as exc:
            if not failure:
                failure = {'error': str(exc)}
            if strict_report and measurement_finished:
                raise ValueError(f'{exc} 檔案位置 {report_dir}') from exc
        finally:
            try:
                if failure:
                    record.update(failure)
                if debug and report_dir.is_dir():
                    details = dict(result or {}, **record)
                    atomic_json(report_dir / 'summary.json', details)
                if report_dir.is_dir():
                    readable_report(report_dir, repo)
                    if record['status'] != 'complete' and report_output is None and not measurement_finished:
                        print(f'檔案位置 {report_dir}', flush=True)
                atomic_json(Path(control) / 'last-result.json', record)
            finally:
                discard(run)
    return report_dir, report, values

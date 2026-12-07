"""Sweep one policy from 0.05 to 0.25C in 0.05 steps; stop on operational errors."""
import fcntl
import json
import math
import os
from pathlib import Path
import shutil
import signal
import threading
from tempfile import TemporaryDirectory

from .common import LOAD_FACTORS, POLICIES, atomic_json
from .radio import fresh_id, require_host, require_ready_radio
from .workflow import (load_calibration, require_iperf_preparation, trial,
                       _readable_export)

BATCH_FACTORS = tuple(factor for factor in LOAD_FACTORS if factor > 0)
BATCH_THRESHOLDS = (50, 100, 200, 500, 1000)


def batch_columns(thresholds, urllc=False):
    columns = (['urllc_rtt_p50_ms', 'urllc_rtt_p95_ms', 'urllc_rtt_p99_ms']
               + [f'urllc_exceed_{t:g}ms_pct' for t in thresholds]
               + ['embb_receiver_throughput_mbps',
                  'embb_receiver_loss_pct', 'embb_rtt_p50_ms', 'embb_rtt_p95_ms', 'embb_rtt_p99_ms'])
    if urllc:
        columns += ['urllc_offered_kbps', 'urllc_start_s', 'urllc_duration_s',
                    'urllc_receiver_throughput_mbps', 'urllc_receiver_loss_pct',
                    'urllc_overlap_rtt_p95_ms', 'urllc_overlap_exceed_100ms_pct', 'embb_overlap_rtt_p95_ms']
    return columns


def batch_row(report, factor, thresholds, urllc_load=None):
    urllc = report['probes']['urllc']['phases']['measure']
    embb = report['probes']['embb']['phases']['measure']
    exceedance = {x['threshold_ms']: x['per_sent'] for x in urllc['thresholds']}
    load = report.get('load_delivery') if factor else None
    if factor and (not load or load.get('received_mbps') is None or load.get('lost_percent') is None):
        raise ValueError('缺少背景流量接收端吞吐量或丟包率，停止批次')
    values = [urllc['successful_rtt_ms'][q] for q in ('p50', 'p95', 'p99')]
    values += [100 * exceedance[t] if exceedance[t] is not None else None for t in thresholds]
    values += [load['received_mbps'] if load else None, load['lost_percent'] if load else None]
    values += [embb['successful_rtt_ms'][q] for q in ('p50', 'p95', 'p99')]
    if urllc_load:
        delivery = report['urllc_load_delivery']
        overlap = report['urllc_overlap']
        urllc_exceed = next(r['per_sent'] for r in overlap['urllc']['thresholds'] if r['threshold_ms'] == 100)
        values += [urllc_load['bitrate_bps'] / 1000, urllc_load['start_s'], urllc_load['duration_s'],
                   delivery['received_mbps'], delivery['lost_percent'],
                   overlap['urllc']['successful_rtt_ms']['p95'],
                   100 * urllc_exceed if urllc_exceed is not None else None,
                   overlap['embb']['successful_rtt_ms']['p95']]
    return values


def numeric_row(values):
    return ','.join('NaN' if value is None or not math.isfinite(value)
                    else format(value, '.6f').rstrip('0').rstrip('.') for value in values) + '\n'


def run_batch(repo, root, cfg, control, policy, direction, rounds, seconds=None, warmup=None,
              debug=False, urllc_load=None):
    record = None
    progress = None
    lock = None
    prior_term = None
    try:
        require_host('ran')
        if os.geteuid() != 0:
            raise ValueError('批次量測請由操作者以 sudo 執行')
        if policy not in POLICIES or direction not in ('ul', 'dl') or type(rounds) is not int or rounds < 1:
            raise ValueError('政策、方向或輪數不合法')
        cfg = dict(cfg, thresholds_ms=list(BATCH_THRESHOLDS))
        lock = (Path(control) / 'batch.lock').open('a')
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        du = require_ready_radio(cfg, policy)
        require_iperf_preparation(control, repo, cfg, du)
        calibration = load_calibration(control, repo, cfg, du)
        expected_radio = (du['pid'], du['process_start'])
        name = fresh_id(f'batch-{policy}-{direction}')
        exports = Path(root) / 'exports'
        exports.mkdir(parents=True, exist_ok=True, mode=0o755)
        output = exports / name
        output.mkdir(mode=0o755)
        _readable_export(output, repo)
        if urllc_load:
            rtt_dir = output / 'rtt'
            rtt_dir.mkdir(mode=0o755)
            _readable_export(rtt_dir, repo)
        thresholds = BATCH_THRESHOLDS
        header = ','.join(batch_columns(thresholds, urllc=bool(urllc_load))) + '\n'
        tables = {factor: output / f'{factor:g}C.txt' for factor in BATCH_FACTORS}
        for table in tables.values():
            with table.open('x', encoding='utf-8') as stream:
                stream.write(header)
            _readable_export(table, repo)
        progress = output / 'summary.json' if debug else Path(control) / 'batch-progress.json'
        record = {'batch': name, 'policy': policy, 'direction': direction, 'rounds': rounds,
                  'factors': list(BATCH_FACTORS), 'calibration_run': calibration['run'],
                  'status': 'running', 'completed': [], 'debug': debug,
                  'output': str(output), 'written_rounds': 0}
        if debug:
            record['reports'] = []
        if urllc_load:
            record['urllc_background'] = urllc_load

        def save():
            atomic_json(progress, record)
            _readable_export(progress, repo)
            atomic_json(Path(control) / 'last-result.json',
                        {'kind': 'batch', 'batch': name, 'report': str(output), 'status': record['status']})

        def interrupt(signum, frame):
            raise KeyboardInterrupt('signal ' + str(signum))

        if threading.current_thread() is threading.main_thread():
            prior_term = signal.signal(signal.SIGTERM, interrupt)
        save()
        for repeat in range(1, rounds + 1):
            rows = {}
            for factor in BATCH_FACTORS:
                current = require_ready_radio(cfg, policy)
                if (current['pid'], current['process_start']) != expected_radio:
                    raise ValueError('RAN 已重啟，批次停止')
                if load_calibration(control, repo, cfg, current)['run'] != calibration['run']:
                    raise ValueError('校準紀錄已改變，批次停止')
                record['current'] = {'repeat': repeat, 'factor': factor}
                save()
                print(f'\n批次 {repeat}/{rounds}｜政策 {policy}｜{direction.upper()}｜{factor:g}C', flush=True)
                # Trial returns only after both receivers finish the quiet cooldown.
                with TemporaryDirectory(prefix='batch-report-', dir=control) as temporary:
                    destination = output / 'debug' / f'{repeat}-{factor:g}C' if debug else Path(temporary)
                    report_dir = trial(repo, root, cfg, control, policy, direction, factor,
                        seconds=seconds, warmup=warmup, strict_report=True, debug=debug, urllc_load=urllc_load,
                        report_output=destination,
                        context={'batch': name, 'repeat': repeat, 'factor': factor})
                    result = json.loads((report_dir / 'summary.json').read_text())
                    report = result['reports'][0]
                    if result.get('status') != 'complete' or not report['valid_for_comparison']:
                        raise ValueError('本輪量測無效，停止批次')
                    rows[factor] = numeric_row(batch_row(report, factor, thresholds, urllc_load))
                    completed = {'repeat': repeat, 'factor': factor, 'run': report['run'],
                                 'report': str(tables[factor]), 'values': rows[factor].strip()}
                    if urllc_load:
                        rtt_file = rtt_dir / f'round-{repeat}-{factor:g}C.csv'
                        shutil.copyfile(report_dir / 'rtt.csv', rtt_file)
                        _readable_export(rtt_file, repo)
                        completed['rtt_csv'] = str(rtt_file)
                    if debug:
                        record['reports'].append(report)
                        completed['summary'] = str(report_dir / 'summary.json')
                record['completed'].append(completed)
                save()
            # Write a round only after the final 0.25C cooldown has completed.
            for factor, table in tables.items():
                with table.open('a', encoding='utf-8') as stream:
                    stream.write(rows[factor])
                    stream.flush()
                    os.fsync(stream.fileno())
            record['written_rounds'] = repeat
            save()
            print(f'第 {repeat} 輪已寫入：{output}', flush=True)
        record['status'] = 'complete'
        record.pop('current', None)
        save()
        print(f'\n批次完成：{len(record["completed"])} 次量測\n報告位置：{output}', flush=True)
        return True
    except (Exception, KeyboardInterrupt) as exc:
        if record is not None:
            record.update(status='interrupted' if isinstance(exc, KeyboardInterrupt) else 'failed',
                          error=str(exc), error_type=type(exc).__name__)
            try:
                save()
            except OSError:
                pass
        print('實驗中斷，錯誤', flush=True)
        return False
    finally:
        if prior_term is not None:
            signal.signal(signal.SIGTERM, prior_term)
        if lock is not None:
            lock.close()

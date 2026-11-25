"""Run one policy at 0, 0.25 and 0.5C, stopping the batch on operational errors."""
import fcntl
import json
import os
from pathlib import Path
import signal
import threading

from .common import LOAD_FACTORS, POLICIES, atomic_json
from .radio import fresh_id, require_host, require_ready_radio
from .workflow import (load_calibration, require_iperf_preparation, trial,
                       _readable_export)


def run_batch(repo, root, cfg, control, policy, direction, rounds, seconds=None, warmup=None):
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
        lock = (Path(control) / 'batch.lock').open('a')
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        du = require_ready_radio(cfg, policy)
        require_iperf_preparation(control, repo, cfg, du)
        calibration = load_calibration(control, repo, cfg, du)
        expected_radio = (du['pid'], du['process_start'])
        name = fresh_id(f'batch-{policy}-{direction}')
        exports = Path(root) / 'exports'
        exports.mkdir(parents=True, exist_ok=True, mode=0o755)
        progress = exports / (name + '.json')
        summary = exports / (name + '.txt')
        record = {'batch': name, 'policy': policy, 'direction': direction, 'rounds': rounds,
                  'factors': list(LOAD_FACTORS), 'calibration_run': calibration['run'],
                  'status': 'running', 'completed': [], 'summary': str(summary)}

        def save():
            atomic_json(progress, record)
            _readable_export(progress, repo)

        def interrupt(signum, frame):
            raise KeyboardInterrupt('signal ' + str(signum))

        if threading.current_thread() is threading.main_thread():
            prior_term = signal.signal(signal.SIGTERM, interrupt)
        save()
        reports = []
        for repeat in range(1, rounds + 1):
            for factor in LOAD_FACTORS:
                current = require_ready_radio(cfg, policy)
                if (current['pid'], current['process_start']) != expected_radio:
                    raise ValueError('RAN 已重啟，批次停止')
                if load_calibration(control, repo, cfg, current)['run'] != calibration['run']:
                    raise ValueError('校準紀錄已改變，批次停止')
                record['current'] = {'repeat': repeat, 'factor': factor}
                save()
                print(f'\n批次 {repeat}/{rounds}｜政策 {policy}｜{direction.upper()}｜{factor:g}C', flush=True)
                archive = trial(repo, root, cfg, control, policy, direction, factor,
                    seconds=seconds, warmup=warmup, strict_report=True,
                    context={'batch': name, 'repeat': repeat, 'factor': factor})
                report = archive.parent / (archive.name.removesuffix('-ran.tar.gz') + '-report') / 'report.txt'
                reports.append(report.read_text())
                summary.write_text('\n\n'.join(t.rstrip() for t in reports) + '\n', encoding='utf-8')
                _readable_export(summary, repo)
                record['completed'].append({'repeat': repeat, 'factor': factor,
                                            'archive': str(archive), 'report': str(report)})
                save()
        record['status'] = 'complete'
        record.pop('current', None)
        save()
        print(f'\n批次完成：{len(record["completed"])} 次量測\n批次報告：{summary}', flush=True)
        return True
    except (Exception, KeyboardInterrupt) as exc:
        if record is not None:
            record.update(status='interrupted' if isinstance(exc, KeyboardInterrupt) else 'failed',
                          error=str(exc), error_type=type(exc).__name__)
            try:
                atomic_json(progress, record)
                _readable_export(progress, repo)
            except OSError:
                pass
        print('實驗中斷，錯誤', flush=True)
        return False
    finally:
        if prior_term is not None:
            signal.signal(signal.SIGTERM, prior_term)
        if lock is not None:
            lock.close()

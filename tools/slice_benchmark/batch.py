"""Sweep configured load factors for one policy; stop on operational errors."""
import fcntl
import os
from pathlib import Path
import signal
import threading

from .common import POLICIES, atomic_json
from .radio import fresh_id, require_host, require_ready_radio
from .report import average_columns, average_line, measurement_settings, show_averages
from .workflow import (load_calibration, require_iperf_preparation, trial,
                       _readable_export)


def run_batch(repo, root, cfg, control, policy, direction,
              debug=False, urllc_load=None):
    record = None
    progress = None
    lock = None
    prior_term = None
    try:
        require_host('ran')
        if os.geteuid() != 0:
            raise ValueError('批次量測請由操作者以 sudo 執行')
        rounds = cfg['batch_rounds']
        if policy not in POLICIES or direction not in ('ul', 'dl') or type(rounds) is not int or rounds < 1:
            raise ValueError('政策、方向或輪數不合法')
        factors = cfg['batch_factors']
        lock = (Path(control) / 'batch.lock').open('a')
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        du = require_ready_radio(cfg, policy)
        require_iperf_preparation(control, repo, cfg, du)
        calibration = load_calibration(control, repo, cfg, du) if any(factors) else None
        expected_radio = (du['pid'], du['process_start'])
        name = fresh_id(f'batch-{policy}-{direction}')
        exports = Path(root) / 'exports'
        exports.mkdir(parents=True, exist_ok=True, mode=0o755)
        output = exports / name
        output.mkdir(mode=0o755)
        _readable_export(output, repo)
        header = ','.join(average_columns(bool(urllc_load))) + '\n'
        tables = {factor: output / f'{factor:g}C.txt' for factor in factors}
        for table in tables.values():
            with table.open('x', encoding='utf-8') as stream:
                stream.write(header)
            _readable_export(table, repo)
        progress = output / 'summary.json' if debug else Path(control) / 'batch-progress.json'
        record = {'batch': name, 'policy': policy, 'direction': direction, 'rounds': rounds,
                  'factors': list(factors), 'calibration_run': calibration['run'] if calibration else None,
                  'configuration': cfg,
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
            for factor in factors:
                current = require_ready_radio(cfg, policy)
                if (current['pid'], current['process_start']) != expected_radio:
                    raise ValueError('RAN 已重啟，批次停止')
                if calibration and load_calibration(control, repo, cfg, current)['run'] != calibration['run']:
                    raise ValueError('校準紀錄已改變，批次停止')
                record['current'] = {'repeat': repeat, 'factor': factor}
                save()
                destination = output / f'round-{repeat}-{factor:g}C'
                report_dir, report, values = trial(repo, root, cfg, control, policy, direction, factor,
                    strict_report=True, debug=debug, urllc_load=urllc_load, report_output=destination,
                    context={'batch': name, 'repeat': repeat, 'factor': factor})
                rows[factor] = average_line(values)
                completed = {'repeat': repeat, 'factor': factor, 'run': report['run'],
                             'report': str(tables[factor]), 'files': str(report_dir),
                             'values': rows[factor].strip(), 'metrics': values,
                             'offered_mbps': report['manifest']['offered_mbps']}
                if debug:
                    record['reports'].append(report)
                    completed['summary'] = str(report_dir / 'summary.json')
                record['completed'].append(completed)
                save()
            # Write a round only after the final condition's cooldown has completed.
            for factor, table in tables.items():
                with table.open('a', encoding='utf-8') as stream:
                    stream.write(rows[factor])
                    stream.flush()
                    os.fsync(stream.fileno())
            record['written_rounds'] = repeat
            save()
        record['status'] = 'complete'
        record.pop('current', None)
        save()
        print(f'政策 {policy}｜{direction.upper()}｜{rounds} 輪｜{len(record["completed"])} 次量測', flush=True)
        print(measurement_settings(cfg, urllc_load), flush=True)
        print('平均報告', flush=True)
        for item in record['completed']:
            print(f'第 {item["repeat"]} 輪｜eMBB 背景 {item["factor"]:g}C（{item["offered_mbps"]:.6g} Mbps）', flush=True)
            show_averages(item['metrics'])
        print(f'檔案位置 {output}', flush=True)
        print('  每個倍率的平均報告在對應 C.txt，探測和 iperf 資料在各 round-* 目錄。', flush=True)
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

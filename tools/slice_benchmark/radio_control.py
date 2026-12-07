"""Explicit radio commands; an owned background supervisor keeps GNU stdin open."""
import json
import os
from pathlib import Path
import select
import signal
import time

from .common import atomic_json
from .lifecycle import identity
from .radio import Radio, require_host


def require_operator():
    require_host('ran')
    if os.geteuid() != 0:
        raise ValueError('radio 命令請由操作者以 sudo 執行')


def manager_record(control):
    path = Path(control) / 'radio-supervisor.json'
    if path.is_symlink():
        raise ValueError('supervisor record must not be a symlink')
    if not path.exists():
        return {}
    if path.stat().st_uid != os.geteuid():
        raise ValueError('supervisor record owner mismatch')
    return json.loads(path.read_text())


def manager_alive(record):
    return bool(record.get('start')) and identity(record['pid']) == record['start']


def radio_start(repo, root, cfg, control, policy, debug=False):
    require_operator()
    prior = manager_record(control)
    if manager_alive(prior):
        raise ValueError('RAN 已有管理程序；先執行 radio-stop，再選擇政策啟動')
    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(read_fd)
        os.setsid()
        log = Path(control) / 'radio-supervisor.log' if debug else Path(os.devnull)
        fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        os.dup2(fd, 1); os.dup2(fd, 2); os.close(fd)
        null = os.open(os.devnull, os.O_RDONLY); os.dup2(null, 0); os.close(null)
        manager = Radio(repo, root, control, cfg, debug=debug)
        record = {'pid': os.getpid(), 'start': identity(os.getpid()), 'policy': policy,
                  'phase': 'starting', 'debug': debug, 'log': str(log) if debug else None}
        state_file = Path(control) / 'radio-supervisor.json'
        notified = False
        acquired = False
        def notify(data):
            nonlocal notified
            if not notified:
                os.write(write_fd, (json.dumps(data) + '\n').encode())
                os.close(write_fd); notified = True
        def stop(signum, frame):
            raise KeyboardInterrupt()
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        try:
            manager.acquire()
            acquired = True
            atomic_json(state_file, record)
            manager.restart(policy)
            record.update(phase='ready', run=manager.run.name, pdu=manager.run.state.get('pdu', {}))
            atomic_json(state_file, record)
            notify({'ok': True, **record})
            while True:
                for name, child in manager.children.items():
                    if child.poll() is not None:
                        raise RuntimeError(name + ' exited unexpectedly')
                time.sleep(.25)
        except KeyboardInterrupt:
            record['phase'] = 'stopped'
            notify({'ok': False, 'error': 'RAN 啟動已中斷'})
        except BaseException as exc:
            record.update(phase='failed', error=str(exc))
            notify({'ok': False, 'error': str(exc), 'log': str(log)})
        finally:
            try:
                manager.close()
            except BaseException as exc:
                record.update(phase='failed', error=str(exc))
            if acquired:
                atomic_json(state_file, record)
            os._exit(0)
    os.close(write_fd)
    try:
        if not select.select([read_fd], [], [], 120)[0]:
            raise RuntimeError('RAN 啟動等待逾時；請執行 radio-status／radio-stop')
        with os.fdopen(read_fd) as stream:
            result = json.loads(stream.readline())
        read_fd = None
        if not result['ok']:
            raise RuntimeError(result.get('error', 'RAN 啟動失敗'))
        print(f'RAN 政策 {policy} 已就緒，背景管理程序 PID={pid}；UE IP={result["pdu"]}', flush=True)
        print('先執行 prepare，再執行 calibrate、trial 或 batch；結束時執行 radio-stop。', flush=True)
        print('debug：保留 Radio 日誌與 PCAP。' if debug else '精簡模式：不保留 Radio 日誌與 PCAP。', flush=True)
    except KeyboardInterrupt:
        record = manager_record(control)
        if record.get('pid') == pid and manager_alive(record):
            os.kill(pid, signal.SIGTERM)
        raise
    finally:
        if read_fd is not None:
            os.close(read_fd)


def radio_stop(repo, root, cfg, control):
    require_operator()
    record = manager_record(control)
    if manager_alive(record):
        os.kill(record['pid'], signal.SIGTERM)
        until = time.monotonic() + 45
        while time.monotonic() < until:
            if not manager_alive(record):
                final = manager_record(control)
                if final.get('phase') == 'failed':
                    raise RuntimeError(final.get('error', 'RAN 停止失敗'))
                print('RAN 已停止。', flush=True)
                return
            time.sleep(.2)
        raise RuntimeError('RAN 停止逾時；程序紀錄保留供檢查')
    manager = Radio(repo, root, control, cfg)
    try:
        manager.acquire()
        manager.stop()
    finally:
        manager.close()
    print('自有 RAN 程序已停止。', flush=True)


def radio_status(control):
    require_operator()
    record = manager_record(control)
    print(json.dumps({**record, 'supervisor_alive': manager_alive(record)}, ensure_ascii=False, indent=2), flush=True)

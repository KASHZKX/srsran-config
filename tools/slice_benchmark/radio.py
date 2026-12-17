"""Own the six existing Make targets. No new routing or firewall commands."""
import fcntl
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import pwd
import shutil
import socket
import subprocess
import time
import uuid

from .common import POLICIES, atomic_json, command, sha256
from .config import load
from .lifecycle import Run, identity, pdu
from .storage import discard, quiet_radio_configs, source_config, write_du


def fresh_id(prefix):
    return prefix + '-' + time.strftime('%Y%m%dT%H%M%SZ', time.gmtime()) + '-' + uuid.uuid4().hex[:8]


def require_host(expected):
    actual = socket.gethostname().split('.')[0]
    if actual != expected:
        raise ValueError(f'此命令請在 {expected} VM 執行；目前主機為 {actual}')


def check_policy_config(path, policy):
    import yaml
    from .policies import is_single_slice
    cfg = yaml.safe_load(Path(path).read_text())
    if is_single_slice(policy):
        if 'slicing' in cfg['cell_cfg']:
            raise ValueError('單一切片政策的 DU 不應有 cell_cfg.slicing，請重啟 RAN')
        return
    slices = cfg['cell_cfg'].get('slicing') or []
    if [(s['sst'], s['sd']) for s in slices] != [(1, 66051), (2, 1122867)]:
        raise ValueError('DU 的 UE／slice 對應不符本實驗')
    if [s['sched_cfg'] for s in slices] != [policy['embb'], policy['urllc']]:
        raise ValueError('執行中的 DU 政策和 experiment.json 不符，請重啟 RAN')


def invariant_hash(path):
    import yaml
    cfg = yaml.safe_load(Path(path).read_text())
    # Drop the whole slicing section so single- and dual-slice DUs share one invariant
    # when everything except slicing is identical.
    cfg['cell_cfg'].pop('slicing', None)
    return hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()


def radio_processes():
    records = []
    for file in Path('/proc').glob('[0-9]*/cmdline'):
        try:
            argv = [s.decode() for s in file.read_bytes().split(b'\0') if s]
            if argv and (Path(argv[0]).name in ('ocucp', 'ocuup', 'odu', 'srsue') or
                         any(Path(arg).name == 'multi_ue_scenario.py' for arg in argv[1:])):
                records.append({'pid': int(file.parent.name), 'argv': argv})
        except (OSError, UnicodeError):
            continue
    return records


def active_du(cfg=None):
    selected = [r for r in radio_processes() if Path(r['argv'][0]).name == 'odu']
    if len(selected) != 1 or '-c' not in selected[0]['argv']:
        raise ValueError('需要唯一的運作中 DU；先啟動或切換政策')
    record = selected[0]
    path = Path(record['argv'][record['argv'].index('-c') + 1])
    if not path.is_absolute():
        path = (Path(f'/proc/{record["pid"]}/cwd').resolve() / path).resolve()
    source = source_config(path)
    name = source.parent.name
    if name not in POLICIES:
        raise ValueError('需要 A/B/C/D 政策的 DU 配置；請使用 radio 啟動')
    check_policy_config(path, (load() if cfg is None else cfg)['policies'][name])
    return {'path': path, 'policy': name, 'sha256': sha256(path),
            'invariant_sha256': invariant_hash(source), 'pid': record['pid'],
            'process_start': identity(record['pid'])}


def require_ready_radio(cfg, policy=None):
    records = radio_processes()
    counts = Counter('gnu' if any(Path(arg).name == 'multi_ue_scenario.py' for arg in r['argv'][1:])
                     else Path(r['argv'][0]).name for r in records)
    if counts != {'ocucp': 1, 'ocuup': 1, 'odu': 1, 'srsue': 2, 'gnu': 1}:
        raise ValueError('RAN 六個元件尚未完整就緒；請先由你執行 radio A 啟動 RAN')
    current = active_du(cfg)
    if policy is not None and current['policy'] != policy:
        raise ValueError(f'目前政策為 {current["policy"]}，本步要求 {policy}；請先由你重啟 Core／RAN 並選擇正確政策')
    current['pdu'] = check_pdu(cfg)
    return current


def check_pdu(cfg):
    result = {}
    for ns, kind, pool, dest in (('ue1', 'embb', cfg['embb_pool'], cfg['camera_dn']),
                                ('ue2', 'urllc', cfg['urllc_pool'], cfg['mec'])):
        address = pdu(ns, pool)
        rows = json.loads(command(['ip', '-n', ns, '-j', '-4', 'route', 'get', dest, 'from', address]).stdout)
        if not rows or rows[0].get('dev') != 'tun_srsue':
            raise ValueError(f'{ns} 路徑未通過 TUN')
        result[kind] = address
    return result


class Radio:
    ORDER = ('cp', 'up', 'du', 'gnu', 'ue', 'ue2')
    # Keep the RF graph alive while UE shutdown/deregistration is attempted.
    STOP_ORDER = ('ue2', 'ue', 'gnu', 'du', 'up', 'cp')

    def __init__(self, repo, root, control, cfg, debug=False):
        self.repo, self.root, self.control, self.cfg = Path(repo), Path(root), Path(control), cfg
        self.debug = debug
        self.run = None
        self.children = {}
        self.lock = None

    def acquire(self):
        self.lock = (self.control / 'radio.lock').open('a')
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError('另一個 RAN 命令正在管理 radio；請回到原終端') from exc
        pointer = self.control / 'radio.json'
        if pointer.exists():
            prior = json.loads(pointer.read_text())
            prior_root = Path(prior.get('root', self.root))
            if (prior_root / prior['run'] / 'ran/state.json').exists():
                old = Run(prior_root, prior['run'], 'ran')
            else:
                return
            if old.state.get('radio_manager') and old.state.get('processes'):
                self.run = old
                print('已讀取上次入口的程序紀錄；由你執行 radio-stop 後再 radio A 重啟。不會自動重啟。', flush=True)

    def restart(self, policy):
        if self.run is not None:
            self.stop()
        if radio_processes():
            raise ValueError('仍有未由本入口建立的手動 RAN 程序；請先在舊終端結束它們，再執行 radio A')
        return self.start(policy)

    def start(self, policy):
        import yaml
        if os.geteuid() != 0:
            raise ValueError('RAN 命令請由操作者使用 sudo 執行')
        if radio_processes():
            raise ValueError('仍有舊 radio 程序；未啟動第二份')
        config = self.repo / 'benchmark/policies' / policy / 'du_zmq.yml'
        settings = self.cfg['policies'][policy]
        owner = pwd.getpwnam(os.environ.get('SUDO_USER') or self.repo.owner())
        if owner.pw_uid == 0:
            raise ValueError('需要原始一般使用者執行 GNU Radio；請使用 sudo 從 ubuntu 啟動')
        name = fresh_id('radio-' + policy)
        data_parent = self.root / ('radio' if self.debug else '.runtime')
        if not data_parent.exists():
            data_parent.mkdir(parents=True, mode=0o755)
            data_parent.chmod(0o755)
        data = data_parent / name
        data.mkdir(mode=0o755)
        data.chmod(0o755)
        os.chown(data, owner.pw_uid, owner.pw_gid)
        runtime_root = self.root if self.debug else self.control / 'work'
        self.run = Run(runtime_root, name, 'ran')
        self.run.state.update(radio_manager=True, policy=policy, data_directory=str(data),
                              debug=self.debug, temporary=not self.debug)
        self.run.save()
        atomic_json(self.control / 'radio.json', {'run': name, 'root': str(runtime_root)})
        try:
            config_dir = data / 'config'
            if self.debug:
                config_dir.mkdir()
                write_du(config, config_dir / 'du_zmq.yml', yaml.safe_load(config.read_text()), settings)
            else:
                quiet_radio_configs(self.repo, config_dir, policy, settings)
            self.run.state['du_sha256'] = sha256(config_dir / 'du_zmq.yml')
            self.run.save()
            for target in self.ORDER:
                argv = ['make', '-C', str(self.repo / 'multi-ue'), target, 'SUDO=', 'RUN_DIR=' + str(data)]
                if not self.debug or target == 'du':
                    argv.append('CONFIG_DIR=' + str(config_dir))
                env = dict(os.environ)
                options = {}
                if target == 'gnu':
                    env.update(HOME=owner.pw_dir, USER=owner.pw_name, LOGNAME=owner.pw_name)
                    options.update(user=owner.pw_uid, group=owner.pw_gid,
                                   extra_groups=os.getgrouplist(owner.pw_name, owner.pw_gid))
                print(f'啟動 {target} …', flush=True)
                output = self.run.directory / (target + '.console') if self.debug else os.devnull
                self.children[target] = self.run.spawn(target, argv, output,
                    env=env, stdin=subprocess.PIPE, **options)
                if target in ('cp', 'up', 'du', 'gnu'):
                    time.sleep(.3)
            deadline = time.monotonic() + 100
            last_error = ''
            while time.monotonic() < deadline:
                for name, process in self.children.items():
                    if process.poll() is not None:
                        hint = str(self.run.directory / (name + '.console')) if self.debug else '使用 radio --debug 重現以取得日誌'
                        raise RuntimeError(f'{name} 提早結束；{hint}')
                try:
                    addresses = check_pdu(self.cfg)
                    self.run.state['pdu'] = addresses
                    self.run.save()
                    print(f'政策 {policy} 就緒：UE1={addresses["embb"]}，UE2={addresses["urllc"]}', flush=True)
                    return active_du(self.cfg)
                except (RuntimeError, ValueError) as exc:
                    last_error = str(exc)
                time.sleep(1)
            raise RuntimeError('雙 UE 等待逾時：' + last_error)
        except BaseException:
            if self.debug:
                self.save_startup_diagnostics(data)
            self.stop()
            raise

    def save_startup_diagnostics(self, data):
        status = {}
        for name, filename in (('ue1', 'ue.log'), ('ue2', 'ue2.log')):
            path = Path(data) / 'logs' / filename
            text = path.read_text(errors='replace') if path.exists() else ''
            status[name] = {'registration_accepted': 'Handling Registration Accept' in text,
                'pdu_requested': 'Sending PDU Session Establishment Request' in text,
                'pdu_accepted': 'PDU Session Establishment Accept' in text,
                'log': str(path)}
        cp = Path(data) / 'logs/cu_cp.log'
        text = cp.read_text(errors='replace') if cp.exists() else ''
        status['cu_cp_pdu_timeout'] = 'UE did not request a PDU session after' in text
        status['hint'] = '註冊成功但 PDU 未建立時，請在 Core 檢查 AMF/SMF；本入口不會重啟 Core 或自動重試 RAN。'
        if self.run is not None:
            atomic_json(self.run.directory / 'startup-diagnostics.json', status)
            print(f'啟動診斷：{self.run.directory / "startup-diagnostics.json"}\n{status["hint"]}', flush=True)

    def stop(self):
        if self.run is None:
            return
        for name in self.STOP_ORDER:
            self.run.stop([name])
        for process in self.children.values():
            if process.stdin:
                process.stdin.close()
            try:
                process.wait(timeout=.5)
            except subprocess.TimeoutExpired:
                pass
        self.children.clear()
        self.run.cleanup()
        if self.run.state.get('temporary'):
            data = Path(self.run.state['data_directory'])
            if data.is_symlink() or data.resolve().parent != (self.root / '.runtime').resolve():
                raise ValueError('unexpected temporary radio data path; retained')
            shutil.rmtree(data)
            discard(self.run)
            print('本政策六個程序已停止，暫存資料已清除。', flush=True)
        else:
            print(f'本政策六個程序已停止，日誌保留：{self.run.state.get("data_directory", self.run.directory)}', flush=True)
        self.run = None

    def close(self):
        try:
            self.stop()
        finally:
            if self.lock is not None:
                self.lock.close()

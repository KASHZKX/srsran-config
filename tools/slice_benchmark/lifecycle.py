"""Run-owned processes only. Network configuration is checked, never changed."""
from contextlib import contextmanager
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

from .common import ROLES, atomic_json, command, run_id


def identity(pid):
    try:
        fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
        return fields[19] if fields[0] != 'Z' else None
    except (FileNotFoundError, ProcessLookupError):
        return None


class Run:
    def __init__(self, root, name, role):
        self.name, self.role = run_id(name), role
        if role not in ROLES:
            raise ValueError('unknown role')
        self.directory = Path(root).resolve() / self.name / role
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.directory.stat().st_uid != os.geteuid():
            raise ValueError('runtime directory belongs to another user; invoke as its original owner')
        self.path = self.directory / 'state.json'
        self.state = json.loads(self.path.read_text()) if self.path.exists() else {
            'version': 2, 'run': name, 'role': role, 'processes': {}, 'prepared': False}
        if self.state.get('run') != name or self.state.get('role') != role:
            raise ValueError('runtime identity mismatch')
        if self.state.get('undo'):
            raise ValueError('legacy network journal found: reconcile its recorded commands manually first')

    @contextmanager
    def lock(self):
        with (self.directory / 'lock').open('a') as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield self

    def save(self):
        atomic_json(self.path, self.state)

    def spawn(self, name, argv, output, env=None, stdin=None, user=None, group=None, extra_groups=None):
        old = self.state['processes'].get(name)
        if old and old['start'] and identity(old['pid']) == old['start']:
            raise ValueError(f'{name} already running (pid {old["pid"]})')
        output = Path(output)
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open('wb' if str(output) == os.devnull else 'xb') as stream:
            process = subprocess.Popen(list(map(str, argv)), stdout=stream, stderr=subprocess.STDOUT,
                                       start_new_session=True, env=env, stdin=stdin,
                                       user=user, group=group, extra_groups=extra_groups)
        self.state['processes'][name] = {'pid': process.pid, 'start': identity(process.pid),
                                        'argv': list(map(str, argv)), 'output': str(output)}
        self.save()
        time.sleep(.15)
        if process.poll() is not None:
            raise RuntimeError(f'{name} exited ({process.returncode}); inspect {output}')
        return process

    def stop(self, names=None):
        for name, record in list(self.state['processes'].items()):
            if names and name not in names:
                continue
            pid, expected = record['pid'], record['start']
            if expected and identity(pid) == expected:
                for sig, delay in ((signal.SIGINT, 3), (signal.SIGTERM, 2)):
                    try:
                        os.killpg(pid, sig)
                    except ProcessLookupError:
                        break
                    end = time.monotonic() + delay
                    while identity(pid) == expected and time.monotonic() < end:
                        time.sleep(.05)
                    if identity(pid) != expected:
                        break
                if identity(pid) == expected:
                    raise RuntimeError(f'{name} did not stop; retained pid {pid} for manual inspection')
            del self.state['processes'][name]
            self.save()

    def cleanup(self):
        self.stop()
        self.state['prepared'] = False
        self.save()


def pdu(namespace, pool):
    rows = json.loads(command(['ip', '-n', namespace, '-j', '-4', 'addr', 'show',
                              'dev', 'tun_srsue']).stdout)
    addresses = [a['local'] for row in rows for a in row.get('addr_info', [])
                 if ipaddress.ip_address(a['local']) in ipaddress.ip_network(pool)]
    if len(addresses) != 1:
        raise ValueError(f'{namespace}/tun_srsue needs one live address in {pool}')
    return addresses[0]


def setup(run, cfg, stage):
    from .observe import snapshot
    if run.state['prepared'] or run.state['processes']:
        raise ValueError('run already prepared; use a new run id or cleanup first')
    run.state.update(configuration=cfg, stage=stage, network_mutation=False)
    if run.state.get('debug', True):
        atomic_json(run.directory / 'before.json', snapshot(run.role, cfg))
    if run.role == 'ran':
        run.state['pdu'] = {'embb': pdu('ue1', cfg['embb_pool']),
                            'urllc': pdu('ue2', cfg['urllc_pool'])}
        for ns, name, destination in (('ue1', 'embb', cfg['camera_dn']),
                                       ('ue2', 'urllc', cfg['mec'])):
            route = json.loads(command(['ip', '-n', ns, '-j', '-4', 'route', 'get', destination,
                                         'from', run.state['pdu'][name]]).stdout)
            if not route or route[0].get('dev') != 'tun_srsue':
                raise ValueError(f'{ns}: route would bypass the UE TUN')
    if run.role == 'core':
        pod, iface = cfg.get('upf1_pod'), cfg.get('upf1_n6_interface')
        if not pod or not iface:
            raise ValueError('set the actual ready upf1_pod and N6 interface in configuration first')
        prefix = [*cfg['kubectl'], '-n', cfg['namespace'], 'exec', pod, '--']
        rows = json.loads(command([*prefix, 'ip', '-j', '-4', 'addr', 'show', 'dev', iface]).stdout)
        if not any(a.get('local') == cfg['camera_upf'] for r in rows for a in r.get('addr_info', [])):
            raise ValueError('UPF1 N6 source address mismatch')
        rules = command([*prefix, 'iptables-save']).stdout
        (run.directory / 'upf1-iptables-before.txt').write_text(rules)
    run.state['prepared'] = True
    run.save()


def tool_command(*args):
    return [sys.executable, str(Path(__file__).resolve().parents[1] / 'slice-benchmark'), *map(str, args)]


def start_services(run, cfg, stage, json_iperf=False, urllc=False):
    if not run.state['prepared'] or run.state['stage'] != stage:
        raise ValueError('setup this role and stage first')
    output = run.directory
    debug = run.state.get('debug', True)
    try:
        if run.role == 'server' and stage == 1:
            for name, address in (('embb', cfg['camera_dn']), ('urllc', cfg['mec'])):
                run.spawn('echo-' + name, tool_command('echo', '--bind', address,
                          '--port', cfg['echo_port'], '--payload-bytes', cfg['probe_payload_bytes'], '--output', output / f'echo-{name}.jsonl' if debug else os.devnull),
                          output / f'echo-{name}.console' if debug else os.devnull)
            servers = [('iperf-server', cfg['camera_dn'], cfg['iperf_port'])]
            if urllc:
                servers.append(('iperf-server-urllc', cfg['mec'], cfg['urllc_iperf_port']))
            for name, address, port in servers:
                argv = ['iperf3', '-s', '-B', address, '-p', str(port), '-i', str(cfg['iperf_interval_s']), '--forceflush']
                if json_iperf:
                    argv.append('-J')
                run.spawn(name, argv, output / f'{name}.console' if debug else os.devnull)
        if not debug:
            run.save()
            return
        atomic_json(output / 'configuration.json', cfg)
        monitor_argv = [sys.executable, str(Path(__file__).resolve().parents[1] / 'slice-benchmark'),
                        '--config', str(output / 'configuration.json'), 'monitor', '--role', run.role,
                        '--output', str(output / 'monitor.jsonl')]
        run.spawn('monitor', monitor_argv,
                  output / 'monitor.console')
        run.spawn('pidstat', ['pidstat', '-h', '-u', '-r', '-d', '-w', '-p', 'ALL', '1'],
                  output / 'pidstat.log')
    except BaseException:
        run.stop()
        raise
    run.save()

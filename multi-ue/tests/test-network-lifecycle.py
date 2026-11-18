"""Exercise namespace isolation, routing, and launcher shutdown without sudo."""
import os
import pathlib
import re
import signal
import subprocess
import tempfile
import time
import unittest

BASE = pathlib.Path(__file__).resolve().parent.parent


class LauncherTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='multi-ue-test-')
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        self.processes = []
        self.addCleanup(self.stop_processes)
        launcher = (BASE / 'run-ue.sh').read_text()
        launcher = launcher.replace('[[ $EUID == 0 ]]', 'true')
        launcher = launcher.replace('/run/lock/', self.tmp.name + '/')
        launcher = launcher.replace('/run/srsran-', self.tmp.name + '/srsran-')
        (self.root / 'run.sh').write_text(launcher)
        for ns in ('ue1', 'ue2'):
            (self.root / (ns + '.conf')).write_text(
                '[gw]\nnetns=' + ns + '\nip_devname=tun_srsue\n')
        (self.root / 'ip').write_text('''#!/usr/bin/env bash
echo "ip $*" >>"$TEST_ROOT/events"
if [[ $1 == netns && $2 == list ]]; then
  for item in "$TEST_ROOT"/ns-*; do
    [[ ! -f $item ]] || echo "${item##*/ns-}"
  done
elif [[ $1 == netns && $2 == add ]]; then
  touch "$TEST_ROOT/ns-$3"
elif [[ $1 == -n ]]; then
  ns=$2
  if [[ $* == *"addr show"* ]]; then
    [[ -f $TEST_ROOT/tun-$ns ]] || exit 1
    address=10.60.0.1
    [[ $ns != ue2 ]] || address=10.60.128.1
    echo "3: tun_srsue inet $address/32 scope global tun_srsue"
  elif [[ $* == *"link show"* ]]; then
    [[ -f $TEST_ROOT/tun-$ns ]]
  elif [[ $* == *"route replace"* ]]; then
    [[ $TEST_MODE != routefail ]] || exit 2
    shift 3
    printf '%s\\n' "$*" >"$TEST_ROOT/route-$ns"
  fi
fi
''')
        (self.root / 'fake-ue').write_text('''#!/usr/bin/env bash
ns=$(python3 - "$1" <<'PY'
import configparser, sys
c = configparser.ConfigParser(); c.read(sys.argv[1]); print(c['gw']['netns'])
PY
)
echo $$ >"$TEST_ROOT/pid-$ns"
cleanup() { rm -f "$TEST_ROOT/tun-$ns"; }
trap cleanup EXIT
trap 'exit 0' INT TERM
[[ $TEST_MODE == no-pdu ]] || touch "$TEST_ROOT/tun-$ns"
if [[ $TEST_MODE == ready ]]; then sleep 2.5; exit 0; fi
while true; do sleep 0.1; done
''')
        for name in ('ip', 'fake-ue'):
            (self.root / name).chmod(0o755)

    def start(self, ns, mode='ready', timeout=2):
        env = dict(os.environ, PATH=self.tmp.name + ':' + os.environ['PATH'],
                   TEST_ROOT=self.tmp.name, TEST_MODE=mode)
        process = subprocess.Popen(
            ['bash', str(self.root / 'run.sh'), str(self.root / 'fake-ue'),
             str(self.root / (ns + '.conf')), str(timeout)],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.processes.append(process)
        return process

    def finish(self, process):
        stdout, stderr = process.communicate(timeout=12)
        return process.returncode, stdout, stderr

    def wait_file(self, name):
        deadline = time.monotonic() + 5
        while not (self.root / name).exists():
            if time.monotonic() >= deadline:
                self.fail('Missing ' + name)
            time.sleep(0.05)

    def stop_processes(self):
        for process in self.processes:
            if process.poll() is None:
                process.terminate()
                try:
                    process.communicate(timeout=8)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.communicate(timeout=2)
        for path in self.root.glob('pid-*'):
            try:
                os.kill(int(path.read_text()), signal.SIGTERM)
            except ProcessLookupError:
                pass

    def test_two_namespaces_get_independent_main_defaults(self):
        one = self.start('ue1')
        two = self.start('ue2')
        for process in (one, two):
            code, stdout, stderr = self.finish(process)
            self.assertEqual(code, 0, (stdout, stderr))
            self.assertIn('UE network ready', stdout)
        events = (self.root / 'events').read_text()
        for ns, address in (('ue1', '10.60.0.1'), ('ue2', '10.60.128.1')):
            self.assertIn('ip netns add ' + ns, events)
            self.assertIn('ip -n ' + ns + ' link set lo up', events)
            self.assertEqual((self.root / ('route-' + ns)).read_text().strip(),
                             'route replace default dev tun_srsue src ' + address)
        self.assertNotIn('table 100', events)

    def test_replaces_self_gateway_without_touching_other_namespace(self):
        (self.root / 'ns-ue1').touch()
        (self.root / 'route-ue1').write_text('default via 10.60.0.1 dev tun_srsue')
        (self.root / 'route-ue2').write_text('other UE route')
        code, stdout, stderr = self.finish(self.start('ue1'))
        self.assertEqual(code, 0, (stdout, stderr))
        self.assertNotIn('via', (self.root / 'route-ue1').read_text())
        self.assertEqual((self.root / 'route-ue2').read_text(), 'other UE route')

    def test_existing_tun_is_protected(self):
        (self.root / 'ns-ue1').touch()
        (self.root / 'tun-ue1').touch()
        code, _, stderr = self.finish(self.start('ue1'))
        self.assertNotEqual(code, 0)
        self.assertIn('already exists', stderr)
        self.assertFalse((self.root / 'pid-ue1').exists())

    def test_duplicate_launcher_is_rejected(self):
        first = self.start('ue1', mode='hold')
        self.wait_file('tun-ue1')
        code, _, stderr = self.finish(self.start('ue1'))
        self.assertNotEqual(code, 0)
        self.assertIn('already managed', stderr)
        self.assertIsNone(first.poll())

    def test_missing_pdu_stops_the_child_and_reports_failure(self):
        code, _, stderr = self.finish(self.start('ue1', mode='no-pdu', timeout=1))
        self.assertNotEqual(code, 0)
        self.assertIn('No PDU IPv4', stderr)
        with self.assertRaises(ProcessLookupError):
            os.kill(int((self.root / 'pid-ue1').read_text()), 0)

    def test_route_failure_stops_the_child_and_reports_failure(self):
        code, _, stderr = self.finish(self.start('ue2', mode='routefail'))
        self.assertNotEqual(code, 0)
        self.assertIn('Route setup failed', stderr)
        with self.assertRaises(ProcessLookupError):
            os.kill(int((self.root / 'pid-ue2').read_text()), 0)

    def test_stopping_launcher_stops_only_its_ue(self):
        one = self.start('ue1', mode='hold')
        two = self.start('ue2', mode='hold')
        self.wait_file('route-ue1')
        self.wait_file('route-ue2')
        one.terminate()
        self.finish(one)
        with self.assertRaises(ProcessLookupError):
            os.kill(int((self.root / 'pid-ue1').read_text()), 0)
        self.assertIsNone(two.poll())
        os.kill(int((self.root / 'pid-ue2').read_text()), 0)

    def test_makefile_exposes_requested_targets(self):
        makefile = (BASE / 'Makefile').read_text()
        targets = set(re.findall(r'^([a-z][a-z0-9_-]*):', makefile, re.MULTILINE))
        self.assertEqual(targets, {'cp', 'up', 'du', 'ue', 'ue2', 'gnu', 'ue-ping'})
        self.assertNotIn('CORE_RESET', makefile)
        self.assertNotIn('ssh ', makefile)


if __name__ == '__main__':
    unittest.main(verbosity=2)

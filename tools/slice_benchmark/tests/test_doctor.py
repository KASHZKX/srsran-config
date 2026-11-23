import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from slice_benchmark.config import load
from slice_benchmark.observe import doctor, parse_tracking

# Actual VM output: reference ID AND source IP occupy the first two columns.
USER = 'C0A83870,192.168.56.112,4,1795424797.339215929,0.000026410,-0.000032223,0.000036706,-545.447,-0.003,0.504,0.203740567,0.002502094,64.8,Normal\n'
SERVER = 'B97DBE3A,185.125.190.58,3,1795424496.597425669,0.000282583,0.000057708,0.000392622,-545.642,0.008,0.641,0.203530654,0.002781656,517.4,Normal\n'


def captured(stdout=USER, returncode=0):
    return {'returncode': returncode, 'stdout': stdout, 'stderr': ''}


class Clock(unittest.TestCase):
    def test_actual_14_column_output_parses_correct_fields(self):
        user = parse_tracking(captured())
        self.assertTrue(user['valid'])
        self.assertEqual(user['reference_address'], '192.168.56.112')
        self.assertEqual(user['stratum'], 4)
        self.assertEqual(user['leap_status'], 'Normal')
        self.assertAlmostEqual(user['system_offset_s'], .000026410)
        self.assertAlmostEqual(user['root_delay_s'], .203740567)
        self.assertAlmostEqual(user['root_dispersion_s'], .002502094)
        self.assertAlmostEqual(user['error_bound_ms'], 104.3987875)

    def test_synchronized_does_not_mean_one_way_budget_passes(self):
        with patch('slice_benchmark.observe.tracking', return_value=parse_tracking(captured())), \
             patch('slice_benchmark.observe.shutil.which', return_value='/usr/bin/tool'):
            result = doctor('user', load(), 1)
        checks = {row['name']: row for row in result['checks']}
        self.assertEqual(checks['clock_sync']['status'], 'pass')
        self.assertEqual(checks['one_way_clock_budget']['status'], 'warning')
        self.assertTrue(result['ready'])
        self.assertFalse(checks['one_way_clock_budget']['detail']['affects_monotonic_rtt'])
        pair = parse_tracking(captured())['error_bound_ms'] + parse_tracking(captured(SERVER))['error_bound_ms']
        self.assertGreater(pair, 200)

    def test_unsynchronized_local_mode_command_failure_and_malformed_fail_closed(self):
        fields = USER.strip().split(',')
        unsynced = fields.copy()
        unsynced[13] = 'Not synchronised'
        local = fields.copy()
        local[0] = '7F7F0101'
        nan = fields.copy()
        nan[10] = 'nan'
        for raw in (captured('', 1), {'error': 'chronyc missing'}, captured(''),
                    captured(','.join(unsynced)), captured(','.join(local)), captured(','.join(nan)),
                    captured(','.join(fields[1:]))):
            with self.subTest(raw=raw):
                result = parse_tracking(raw)
                self.assertFalse(result['valid'])
                self.assertTrue(result['reason'])
                json.dumps(result, allow_nan=False)


class Configuration(unittest.TestCase):
    def test_leading_backslash_reports_filename_and_location(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'experiment.json'
            path.write_text('\\{"version":1}', encoding='utf8')
            with self.assertRaisesRegex(ValueError, r'experiment.json at line 1, column 1'):
                load(path)

    def test_bom_is_allowed_but_non_object_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'experiment.json'
            path.write_text('{"probe_hz":12}', encoding='utf-8-sig')
            self.assertEqual(load(path)['probe_hz'], 12)
            path.write_text('[]', encoding='utf8')
            with self.assertRaisesRegex(ValueError, 'JSON object'):
                load(path)


if __name__ == '__main__':
    unittest.main()

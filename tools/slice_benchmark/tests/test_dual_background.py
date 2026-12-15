"""Regression checks for the optional URLLC background and overlap reporting."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from slice_benchmark.background import receiver_table, urllc_options, urllc_timing
from slice_benchmark.config import load
from slice_benchmark.report import overlap_probe, rtt_rows
from slice_benchmark.workflow import retain_iperf

NS = 1_000_000_000
RECEIVER = {'start': 0, 'end': 1, 'bytes': 12500, 'bits_per_second': 100000,
            'jitter_ms': 0.125, 'lost_packets': 2, 'packets': 20, 'lost_percent': 10,
            'sender': False}


def interval(row):
    return {'streams': [{'socket': 5}], 'sum': row}


class DualBackground(unittest.TestCase):
    def test_urllc_options_keep_single_background_default(self):
        cfg = dict(load(), urllc_bitrate_kbps=209.611, urllc_start_s=15, urllc_duration_s=30)
        self.assertIsNone(urllc_options(cfg, None))
        self.assertEqual(urllc_options(cfg, True),
                         {'bitrate_bps': 209611, 'start_s': 15, 'duration_s': 30})
        with self.assertRaisesRegex(ValueError, 'urllc_bitrate_kbps'):
            urllc_options(cfg, '100K')
        with self.assertRaises(ValueError):
            urllc_options(cfg, None, 20)
        with self.assertRaises(ValueError):
            urllc_options(dict(cfg, urllc_start_s=55), True)

    def test_iperf_time_uncertainty_and_measurement_boundary(self):
        anchor = {'wall_ns': 1000 * NS, 'mono_ns': 100 * NS}
        data = {'start': {'timestamp': {'timesecs': 1015}}, 'end': {'sum_sent': {'seconds': 15}}}
        with patch('slice_benchmark.background.time.time_ns', return_value=1030 * NS), \
             patch('slice_benchmark.background.time.monotonic_ns', return_value=130 * NS):
            result = urllc_timing(data, anchor, 115 * NS, 115 * NS, 100 * NS, 160 * NS, 15)
            self.assertGreater(result['overlap_start_mono_ns'], 115 * NS)
            self.assertEqual(result['overlap_end_mono_ns'], 130 * NS)
            with self.assertRaisesRegex(ValueError, '超出正式量測'):
                urllc_timing(data, anchor, 115 * NS, 115 * NS, 100 * NS, 129 * NS, 15)

    def test_overlap_selects_by_send_time_and_counts_timeouts(self):
        rows = []
        for seq, at in enumerate((1, 2, 3, 4)):
            rows.append({'event': 'sent', 'phase': 'measure', 'seq': seq, 'send_mono_ns': at * NS})
            rows.append({'event': 'sample', 'seq': seq, 'outcome': 'reply', 'rtt_ms': 150 + seq})
        rows[5] = {'event': 'sample', 'seq': 2, 'outcome': 'timeout', 'deadline_ms': 5000}
        result = overlap_probe(rows, {'overlap_start_mono_ns': 2 * NS, 'overlap_end_mono_ns': 4 * NS}, [100])
        self.assertEqual((result['sent'], result['reply'], result['timeout']), (2, 1, 1))
        self.assertEqual(result['successful_rtt_ms']['p95'], 151)
        self.assertEqual(result['thresholds'][0]['per_sent'], 1)

    def test_rtt_series_preserves_whole_measurement_and_gaps(self):
        origin = 100 * NS
        manifest = {'run': 'trial-b', 'policy': 'B', 'start_mono_ns': origin,
                    'urllc_timing': {'overlap_start_mono_ns': origin + 15 * NS,
                                     'overlap_end_mono_ns': origin + 30 * NS}}
        rows = []
        for seq, second in ((0, 0), (500, 20), (1499, 59.96)):
            now = origin + round(second * NS)
            rows.append({'event': 'sent', 'phase': 'measure', 'seq': seq,
                         'send_mono_ns': now + 100, 'scheduled_mono_ns': now})
            rows.append({'event': 'sample', 'phase': 'measure', 'seq': seq,
                         'outcome': 'timeout' if seq == 500 else 'reply', 'rtt_ms': 50})
        rows.extend([{'event': 'sample', 'phase': 'measure', 'seq': 501, 'outcome': 'unsent_schedule',
                      'scheduled_mono_ns': origin + 20_040_000_000},
                     {'event': 'sent', 'phase': 'cooldown', 'seq': 1500, 'send_mono_ns': origin + 60 * NS}])
        csv_rows = list(rtt_rows(manifest, 'embb', rows))
        self.assertEqual([r[3] for r in csv_rows], [0, 500, 501, 1499])
        self.assertEqual([r[4] for r in csv_rows], ['0.000000000', '20.000000000',
                                                    '20.040000000', '59.960000000'])
        self.assertEqual([r[6:] for r in csv_rows], [['50.000000', 'reply', 0], [None, 'timeout', 1],
                                                     [None, 'unsent_schedule', None], ['50.000000', 'reply', 0]])

    def test_iperf_text_exports_use_only_native_ul_receiver_columns(self):
        with TemporaryDirectory() as temp:
            base = Path(temp)
            raw = base / 'raw'
            raw.mkdir()
            output = base / 'report' / 'iperf'
            sender = {**RECEIVER, 'sender': True, 'bits_per_second': 900000}
            data = {'intervals': [interval(sender)], 'end': {'sum_received': RECEIVER},
                    'server_output_json': {'intervals': [interval(RECEIVER)]}}
            for name in ('iperf-client.json', 'iperf-urllc-client.json'):
                (raw / name).write_text(json.dumps(data))
            retain_iperf(SimpleNamespace(directory=raw, name='trial-test'), output, 'ul')
            self.assertEqual({file.name for file in output.iterdir()}, {'iperf-embb.txt', 'iperf-urllc.txt'})
            for name in ('embb', 'urllc'):
                table = (output / f'iperf-{name}.txt').read_text(encoding='utf-8')
                self.assertEqual(table.splitlines()[0].split(),
                                 '[ ID] Interval Transfer Bitrate Jitter Lost/Total Datagrams'.split())
                self.assertIn('100.00 Kbits/sec', table)
                self.assertIn('2/20 (10.00%)', table)
                self.assertNotIn('900.00 Kbits/sec', table)
                self.assertTrue(table.strip().endswith('receiver'))

    def test_iperf_text_uses_local_dl_receiver_even_if_server_output_is_present(self):
        server = {**RECEIVER, 'bits_per_second': 900000}
        data = {'intervals': [interval({**RECEIVER, 'omitted': True}), interval(RECEIVER)],
                'server_output_json': {'intervals': [interval(server)]}, 'error': 'control socket closed'}
        table = '\n'.join(receiver_table(data, 'dl'))
        self.assertFalse(table.endswith('receiver'))
        self.assertEqual(table.count('100.00 Kbits/sec'), 1)
        self.assertNotIn('900.00 Kbits/sec', table)

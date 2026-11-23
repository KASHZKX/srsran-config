import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


class Trace(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = Path(__file__).resolve().parents[3] / 'rmf_demos_fleet_adapter' / 'rmf_demos_fleet_adapter' / 'benchmark_trace.py'
        if not path.exists():
            raise unittest.SkipTest('application tracing tests run in rmf_demos repositories')
        spec = importlib.util.spec_from_file_location('benchmark_trace', path)
        cls.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.module)

    def test_disabled_is_exact_pass_through(self):
        called = []
        sentinel = object()
        def request(*args, **kwargs):
            called.append((args, kwargs))
            return sentinel
        with patch.dict(os.environ, {}, clear=True):
            self.assertIs(self.module.request(request, 'http://example/status', timeout=5), sentinel)
        self.assertEqual(called, [(('http://example/status',), {'timeout': 5})])

    def test_failure_preserves_exception_and_duplicate_state_is_not_new(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'RMF_BENCHMARK_TRACE_DIR': tmp}):
            error = RuntimeError('original')
            def fail(*a, **k): raise error
            with self.assertRaises(RuntimeError) as caught:
                self.module.request(fail, 'http://example/navigate')
            self.assertIs(caught.exception, error)
            self.module.update('ws_received', '/state', 'test', b'same')
            self.module.update('ws_received', '/state', 'test', b'same')
            rows = [json.loads(line) for p in Path(tmp).glob('*.jsonl') for line in p.read_text().splitlines()]
            self.assertEqual(rows[0]['outcome'], 'error')
            self.assertTrue(rows[1]['distinct_payload'])
            self.assertFalse(rows[2]['distinct_payload'])


if __name__ == '__main__':
    unittest.main()

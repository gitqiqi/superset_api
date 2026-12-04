import os
import tempfile
import unittest
from unittest.mock import patch
import sync_runtime as runtime

class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = patch.dict(os.environ, {'SYNC_STATE_DIR': self.tmp.name, 'SYNC_MAX_ATTEMPTS': '3', 'SYNC_RETRY_SECONDS': '0'})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_retry_then_success(self):
        calls = []
        def work(payload):
            calls.append(1)
            if len(calls) < 2:
                raise OSError('sensitive message')
            return {'results': [{'action': 'unchanged'}]}
        result = runtime.execute(work, {'dry_run': True})
        row = runtime.status()[0]
        self.assertEqual(row['id'], result['run_id'])
        self.assertEqual(row['status'], 'success')
        self.assertEqual(row['attempts'], 2)

    def test_failure_persisted_without_raw_message(self):
        def fail(payload):
            raise ValueError('secret-value')
        with self.assertRaises(RuntimeError):
            runtime.execute(fail, {})
        row = runtime.status()[0]
        self.assertEqual(row['status'], 'failed')
        self.assertEqual(row['attempts'], 1)
        self.assertNotIn('secret-value', str(row))

    def test_interrupted_run_recovered_and_lock_rejects_overlap(self):
        with runtime.db() as c:
            c.execute("INSERT INTO runs VALUES ('old',0,NULL,'running',1,1,NULL)")
        def work(payload):
            with self.assertRaises(RuntimeError):
                runtime.execute(lambda _: {}, {})
            return {'results': []}
        runtime.execute(work, {})
        self.assertEqual(next(x for x in runtime.status() if x['id']=='old')['status'], 'interrupted')

    def test_blocked_run_not_reported_success(self):
        runtime.execute(lambda _: {'blocked': 1, 'results': []}, {})
        self.assertEqual(runtime.status()[0]['status'], 'blocked')

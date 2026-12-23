"""Task metrics on temporary databases."""
from pathlib import Path
import sys
import tempfile
import unittest
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
from contract_store import Store
from contracts import ContractError
import task_metrics as tm


def uid():
    return str(uuid.uuid4())


class TaskMetricsTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = Store(root / 'state.sqlite')
        self.task = uid()

    def rec(self, task=None, **kw):
        attempt = kw.pop('attempt_id', uid())
        args = dict(latency_ms=100, outcome='success', tokens=10, model='m', request_id=uid())
        args.update(kw)
        return tm.record(self.store, task or self.task, attempt, **args)

    def test_record_ok(self):
        r = self.rec()
        self.assertFalse(r['replay'])

    def test_idempotent_replay(self):
        att, req = uid(), uid()
        a = tm.record(self.store, self.task, att, latency_ms=5, outcome='success', tokens=1,
                      model='m', request_id=req)
        b = tm.record(self.store, self.task, att, latency_ms=5, outcome='success', tokens=1,
                      model='m', request_id=req)
        self.assertTrue(b['replay'])
        self.assertEqual(a['created_at'], b['created_at'])
        self.assertEqual(tm.summary(self.store)[self.task]['attempts'], 1)

    def test_request_id_conflict(self):
        att, req = uid(), uid()
        tm.record(self.store, self.task, att, latency_ms=5, outcome='success', tokens=1,
                  model='m', request_id=req)
        with self.assertRaises(ContractError):
            tm.record(self.store, self.task, att, latency_ms=6, outcome='success', tokens=1,
                      model='m', request_id=req)

    def test_rejects_bool(self):
        for field in ('latency_ms', 'tokens', 'cost_micro_usd'):
            with self.assertRaises(ContractError):
                self.rec(**{field: True})

    def test_rejects_negative(self):
        for field in ('latency_ms', 'tokens', 'cost_micro_usd'):
            with self.assertRaises(ContractError):
                self.rec(**{field: -1})

    def test_rejects_float_and_str(self):
        with self.assertRaises(ContractError):
            self.rec(latency_ms=1.5)
        with self.assertRaises(ContractError):
            self.rec(tokens='3')

    def test_rejects_bad_outcome(self):
        for bad in ('ok', '', None, 1):
            with self.assertRaises(ContractError):
                self.rec(outcome=bad)

    def test_accepts_all_outcomes(self):
        for o in tm.OUTCOMES:
            self.rec(outcome=o)
        self.assertEqual(tm.summary(self.store)[self.task]['attempts'], 4)

    def test_rejects_empty_text(self):
        with self.assertRaises(ContractError):
            self.rec(model='')
        with self.assertRaises(ContractError):
            self.rec(request_id='')
        with self.assertRaises(ContractError):
            tm.record(self.store, '', uid(), latency_ms=1, outcome='success', tokens=1,
                      model='m', request_id=uid())

    def test_invalid_leaves_no_row(self):
        with self.assertRaises(ContractError):
            self.rec(latency_ms=-1)
        self.assertEqual(tm.summary(self.store), {})

    def test_summary_totals(self):
        for lat, tok, cost in ((100, 10, 5), (200, 20, 7), (300, 30, 0)):
            self.rec(latency_ms=lat, tokens=tok, cost_micro_usd=cost)
        s = tm.summary(self.store, self.task)[self.task]
        self.assertEqual((s['attempts'], s['latency_total_ms'], s['tokens'], s['cost_micro_usd']),
                         (3, 600, 60, 12))
        self.assertEqual(s['latency_avg_ms'], 200)

    def test_failure_rate(self):
        for o in ('success', 'failed', 'timeout', 'refused'):
            self.rec(outcome=o)
        s = tm.summary(self.store)[self.task]
        self.assertEqual(s['failures'], 3)
        self.assertEqual(s['failure_rate'], 0.75)

    def test_p95(self):
        for lat in range(1, 101):
            self.rec(latency_ms=lat)
        self.assertEqual(tm.summary(self.store)[self.task]['latency_p95_ms'], 95)

    def test_p95_single(self):
        self.rec(latency_ms=42)
        self.assertEqual(tm.summary(self.store)[self.task]['latency_p95_ms'], 42)

    def test_summary_per_task_and_filter(self):
        other = uid()
        self.rec()
        self.rec(task=other, outcome='failed')
        everything = tm.summary(self.store)
        self.assertEqual(set(everything), {self.task, other})
        self.assertEqual(set(tm.summary(self.store, other)), {other})
        self.assertEqual(tm.summary(self.store, uid()), {})

    def test_summary_empty(self):
        self.assertEqual(tm.summary(self.store), {})

    def test_summary_rejects_bad_task_id(self):
        with self.assertRaises(ContractError):
            tm.summary(self.store, '')

    def test_no_caller_clock(self):
        with self.assertRaises(TypeError):
            self.rec(now='2020-01-01T00:00:00Z')

    def test_persists_across_store_instances(self):
        self.rec()
        again = Store(self.store.path)
        self.assertEqual(tm.summary(again)[self.task]['attempts'], 1)


if __name__ == '__main__':
    unittest.main()

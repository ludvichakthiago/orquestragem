"""Quality gate decisions on temporary SQLite databases."""
from pathlib import Path
import sys
import tempfile
import unittest
import uuid

from test_contracts import task, envelope
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
from contract_store import Store, encode
from contracts import ContractError
import attempt_dispatch as dispatch
import attempt_leases
import quality_gate as gate
import gate_signing
import task_admission

DIGEST = {'algorithm': 'sha256', 'value': 'a' * 64}
NEW = {'algorithm': 'sha256', 'value': 'b' * 64}
EXECUTOR = {'agent': 'codex', 'model': 'gpt'}



def _isolate_key(case):
    import gate_signing
    import os
    from unittest import mock
    tmp = Path(case.enterContext(tempfile.TemporaryDirectory()))
    case.enterContext(mock.patch.dict(os.environ, {'ORQUESTRAGEM_GATE_KEY': str(tmp / 'gate.key')}))
    gate_signing.reset_cache()
    case.addCleanup(gate_signing.reset_cache)

class GateTests(unittest.TestCase):
    def setUp(self):
        _isolate_key(self)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = Store(self.root / 's.sqlite')
        self.project = str(uuid.uuid4())
        self.clock = 0

    def build(self, kind='implementation', kinds=('test',), max_attempts=3, used=0, ids=('c1',)):
        value = task()
        value.update(project_id=self.project, state='draft', dependencies=[], kind=kind,
                     delivery_decision='not_applicable' if kind == 'analysis' else 'pending',
                     acceptance_criteria=[{'id': i, 'description': 'ok', 'required_evidence_kinds': list(kinds)}
                                          for i in ids],
                     retry_budget={'max_attempts': max_attempts, 'used_attempts': used})
        self.store.insert('Task', value)
        self.store.transition('Task', value['id'], 'ready', 1)
        task_admission.admit(self.store, self.project, value['id'], expected_revision=2,
                             request_id=str(uuid.uuid4()))
        self.task = value['id']
        opened = dispatch.open_attempt(self.store, self.project, self.task, executor=EXECUTOR,
                                       request_id=str(uuid.uuid4()), input_digest=DIGEST,
                                       expected_task_revision=self.store.get(self.task)['revision'])
        self.attempt = opened['attempt']['id']
        dispatch.confirm_dispatch(self.store, self.attempt, expected_revision=1, provider_refs={'s': '1'})
        token = attempt_leases.claim(self.store, self.attempt)['fencing_token']
        dispatch.report(self.store, self.attempt, token)
        self.deliver(DIGEST)
        out = dict(envelope(), project_id=self.project, task_id=self.task, attempt_id=self.attempt,
                   kind='check_output', location='out/log.txt', digest=NEW, author_id='runner')
        self.store.insert('Artifact', out)
        self.output = out['id']

    def deliver(self, digest, author='author-1'):
        self.clock += 1
        art = dict(envelope(), project_id=self.project, task_id=self.task, attempt_id=self.attempt,
                   kind='deliverable', location='out/x.zip', digest=digest, author_id=author,
                   created_at='2026-12-21T18:%02d:00Z' % self.clock)
        self.store.insert('Artifact', art)
        self.art = art
        return art

    def evidence(self, kind, result, digest=None, reviewer=None, raw=False, criteria=('c1',), untrusted=False,
                 unsigned=False):
        self.clock += 1
        ts = '2026-12-21T19:%02d:00Z' % self.clock
        ev = dict(envelope(), project_id=self.project, task_id=self.task, attempt_id=self.attempt,
                  artifact_refs=[{'id': self.art['id'], 'digest': digest or self.art['digest']}],
                  criterion_ids=list(criteria), kind=kind, validator={'id': 'v', 'version': '1'},
                  result=result, checked_at=ts, created_at=ts, output_ref=self.output)
        if untrusted:  # free-form evidence: structurally valid, but not produced by the engine
            pass
        elif kind in ('test', 'build', 'security'):
            ev.update(validator={'id': 'gate_checks.run_check', 'version': '1'}, command=['run', 'x'],
                      exit_code=0 if result == 'pass' else 1)
        else:
            ev['validator'] = {'id': 'gate_checks.record_review', 'version': '1'}
        if reviewer:
            ev['reviewer_id'] = reviewer
        if not (untrusted or unsigned):
            ev = gate_signing.attach(ev)
        if raw:  # bypass the insert-time self-review check to prove the gate defends itself
            with self.store.transaction() as conn:
                conn.execute('INSERT INTO contract_objects VALUES(?,?,?,?,?)',
                             (ev['id'], 'Evidence', self.project, None, encode(ev)))
        else:
            self.store.insert('Evidence', ev)
        return ev

    def ev(self):
        return gate.evaluate(self.store, self.project, self.task)

    def _validating(self):
        task = self.store.get(self.task)
        return self.store.transition('Task', self.task, 'validating', task['revision'], reason='t')

    def test_unsigned_evidence_ignored(self):
        self.build()
        self.evidence('test', 'pass', unsigned=True)
        self.evidence('review', 'pass', reviewer='rev-1', unsigned=True)
        out = self.ev()
        self.assertEqual(out['decision'], 'wait')
        self.assertEqual(len(out['untrusted']), 2)

    def test_result_changed_after_signing_ignored(self):
        self.build()
        ev = self.evidence('test', 'fail')
        forged = dict(ev, result='pass')
        with self.store.transaction() as conn:
            conn.execute('UPDATE contract_objects SET data=? WHERE id=?', (encode(forged), ev['id']))
        self.assertEqual(self.ev()['untrusted'], [ev['id']])

    def test_other_key_signature_ignored(self):
        self.build()
        self.evidence('test', 'pass', unsigned=True)
        ev = self.evidence('review', 'pass', reviewer='rev-1', unsigned=True)
        other = gate_signing.load_key(self.root / 'other.key')
        forged = gate_signing.attach(ev, other)
        with self.store.transaction() as conn:
            conn.execute('UPDATE contract_objects SET data=? WHERE id=?', (encode(forged), ev['id']))
        self.assertIn(ev['id'], self.ev()['untrusted'])

    def test_store_accept_refuses_forged_pass(self):
        self.build()
        self.evidence('test', 'pass', unsigned=True)
        self.evidence('review', 'pass', reviewer='rev-1')
        task = self._validating()
        with self.assertRaises(ContractError):
            self.store.accept('Task', self.task, 'completed', task['revision'],
                              basis={'gate': 'quality_gate', 'version': 1, 'evidence_ids': [], 'subject_id': self.art['id']})
        self.assertEqual(self.store.get(self.task)['state'], 'validating')

    def test_happy_path_accepts_and_records_acceptance(self):
        self.build()
        t = self.evidence('test', 'pass')
        r = self.evidence('review', 'pass', reviewer='rev-1')
        self.assertEqual(self.ev()['decision'], 'accept')
        out = gate.apply(self.store, self.project, self.task)
        self.assertEqual((out['decision'], out['task_state']), ('accept', 'completed'))
        self.assertEqual(self.store.get(self.attempt)['state'], 'validated')
        basis = self.store.acceptances(self.task)[0]['basis']
        self.assertEqual(basis['subject_id'], self.art['id'])
        self.assertEqual(set(basis['evidence_ids']), {t['id'], r['id']})
        self.assertEqual(self.store.acceptances(self.attempt)[0]['basis']['gate'], 'quality_gate')

    def test_author_review_rejected(self):
        self.build()
        self.evidence('test', 'pass')
        bad = self.evidence('review', 'pass', reviewer='author-1', raw=True)
        v = self.ev()
        self.assertEqual((v['decision'], v['rejected_reviews']), ('wait', [bad['id']]))

    def test_executor_review_rejected(self):
        self.build()
        self.evidence('test', 'pass')
        bad = self.evidence('review', 'pass', reviewer='codex')
        v = self.ev()
        self.assertEqual((v['decision'], v['rejected_reviews']), ('wait', [bad['id']]))
        self.assertIn({'criterion_id': None, 'kind': 'review'}, v['missing'])

    def test_inconclusive_never_satisfies(self):
        self.build(kind='analysis', kinds=('report',))
        self.evidence('report', 'inconclusive')
        self.assertEqual(self.ev()['decision'], 'wait')
        out = gate.apply(self.store, self.project, self.task)
        self.assertNotEqual(out['task_state'], 'completed')
        self.assertEqual(self.store.acceptances(self.task), [])

    def test_fail_triggers_repair(self):
        self.build()
        self.evidence('test', 'fail')
        out = gate.apply(self.store, self.project, self.task)
        self.assertEqual((out['decision'], out['task_state']), ('repair', 'ready'))
        self.assertEqual(self.store.get(self.attempt)['state'], 'failed')
        self.assertEqual(self.store.get(self.task)['state'], 'ready')

    def test_fail_with_exhausted_budget_escalates(self):
        self.build(max_attempts=1)
        self.evidence('test', 'fail')
        out = gate.apply(self.store, self.project, self.task)
        self.assertEqual((out['decision'], out['task_state']), ('escalate', 'blocked'))
        self.assertIn('decisao humana', self.store.get(self.task)['blocked_reason'])

    def test_stale_evidence_after_new_deliverable(self):
        self.build()
        old_t = self.evidence('test', 'pass')
        self.evidence('review', 'pass', reviewer='rev-1')
        self.assertEqual(self.ev()['decision'], 'accept')
        self.deliver(NEW)
        v = self.ev()
        self.assertEqual(v['decision'], 'wait')
        self.assertIn(old_t['id'], v['stale'])
        self.assertEqual(v['subject_id'], self.art['id'])

    def test_newer_pass_supersedes_fail(self):
        self.build()
        self.evidence('test', 'fail')
        self.evidence('test', 'pass')
        self.evidence('review', 'pass', reviewer='rev-1')
        self.assertEqual(self.ev()['decision'], 'accept')

    def test_analysis_ignores_unrequired_test_fail(self):
        self.build(kind='analysis', kinds=('report',))
        self.evidence('report', 'pass', reviewer='rev-1')
        self.evidence('review', 'pass', reviewer='rev-1')
        self.evidence('test', 'fail', criteria=())
        self.assertEqual(gate.apply(self.store, self.project, self.task)['task_state'], 'completed')

    def test_every_task_kind_needs_an_independent_review(self):
        self.build(kind='analysis', kinds=('report',))
        self.evidence('report', 'pass', reviewer='rev-1')
        self.assertEqual(self.ev()['decision'], 'wait')  # attested, but nobody reviewed the work

    def test_free_form_evidence_is_ignored(self):
        self.build()
        t = self.evidence('test', 'pass', untrusted=True)
        self.evidence('review', 'pass', reviewer='rev-1')
        v = self.ev()
        self.assertEqual((v['decision'], v['untrusted']), ('wait', [t['id']]))

    def test_review_must_cover_every_criterion(self):
        self.build(ids=('c1', 'c2'))
        self.evidence('test', 'pass', criteria=('c1', 'c2'))
        self.evidence('review', 'pass', reviewer='rev-1', criteria=('c1',))  # skipped c2
        self.assertEqual(self.ev()['decision'], 'wait')
        self.evidence('review', 'pass', reviewer='rev-1', criteria=())  # explicit overall review
        self.assertEqual(self.ev()['decision'], 'accept')

    def test_review_identity_ignores_case_and_spacing(self):
        self.build()
        self.evidence('test', 'pass')
        for who in (' AUTHOR-1 ', 'Codex'):
            bad = self.evidence('review', 'pass', reviewer=who, raw=True)
            self.assertIn(bad['id'], self.ev()['rejected_reviews'])
        self.assertEqual(self.ev()['decision'], 'wait')

    def test_newest_review_decides_and_caller_clock_is_ignored(self):
        self.build()
        self.evidence('test', 'pass')
        self.evidence('review', 'pass', reviewer='rev-1')
        late = self.evidence('review', 'fail', reviewer='rev-2')
        late['checked_at'] = '2000-01-01T00:00:00Z'  # server created_at orders evidence, not checked_at
        self.assertEqual(self.ev()['decision'], 'repair')

    def test_implementation_blocked_by_unrequired_fail(self):
        self.build(kinds=('report',))
        self.evidence('report', 'pass', reviewer='rev-1')
        self.evidence('review', 'pass', reviewer='rev-1')
        self.assertEqual(self.ev()['decision'], 'accept')
        self.evidence('test', 'fail')
        v = self.ev()
        self.assertEqual(v['decision'], 'repair')
        self.assertEqual(v['failed'][0]['kind'], 'test')

    def test_implementation_requires_review(self):
        self.build()
        self.evidence('test', 'pass')
        self.assertEqual(self.ev()['decision'], 'wait')

    def test_apply_idempotent_and_evaluate_read_only(self):
        self.build()
        self.evidence('test', 'pass')
        self.evidence('review', 'pass', reviewer='rev-1')
        before = self.store.catalog()
        self.ev()
        self.assertEqual(self.store.catalog(), before)
        first = gate.apply(self.store, self.project, self.task)
        after = self.store.catalog()
        again = gate.apply(self.store, self.project, self.task)
        self.assertFalse(first['replay'])
        self.assertEqual((again['decision'], again['replay']), ('accept', True))
        self.assertEqual(self.store.catalog(), after)
        self.assertEqual(len(self.store.acceptances(self.task)), 1)

    def test_not_ready_without_subject_or_attempt(self):
        self.build()
        with self.store.transaction() as conn:
            conn.execute("DELETE FROM contract_objects WHERE kind='Artifact'")
        self.assertEqual(self.ev()['decision'], 'not_ready')
        self.assertEqual(gate.apply(self.store, self.project, self.task)['task_state'], 'running')

    def test_wait_moves_running_to_validating_only(self):
        self.build()
        out = gate.apply(self.store, self.project, self.task)
        self.assertEqual((out['decision'], out['task_state']), ('wait', 'validating'))
        self.assertEqual(self.store.get(self.attempt)['state'], 'reported')

    def test_unknown_task_refused(self):
        self.build()
        with self.assertRaises(ContractError):
            gate.evaluate(self.store, self.project, str(uuid.uuid4()))


if __name__ == '__main__':
    unittest.main()

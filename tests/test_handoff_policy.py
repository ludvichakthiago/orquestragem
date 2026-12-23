"""Handoff policy: quota heuristic, cooldowns, evaluate and idempotent handoff (temp databases)."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import unittest
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_attempt_dispatch as _base
from test_attempt_dispatch import AGENT_A, AGENT_B, CONTEXT, DIGEST
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
import attempt_dispatch as dispatch
import attempt_leases as leases
import checkpoints
import handoff_policy as policy

AGENT_C = {'agent': 'claude', 'model': 'sonnet'}
NOW = datetime.now(timezone.utc)


def stamp(moment):
    return moment.isoformat().replace('+00:00', 'Z')


class HeuristicTests(unittest.TestCase):
    def test_positives(self):
        for text in ('Error 429: Too Many Requests', 'You have exceeded your quota for this model',
                     'rate limit reached, please retry', 'Usage limit reached. Try again in 3 hours',
                     'insufficient_credits', 'You are out of credits', 'RESOURCE_EXHAUSTED',
                     'Limite de uso atingido, tente novamente em 2 horas',
                     'Sua cota esgotada para hoje', 'Voce excedeu o limite de requisicoes',
                     'usage limit hit; resets in 5 hours'):
            self.assertTrue(policy.looks_like_quota(text), text)

    def test_false_positives(self):
        for text in ('', None, 42, 'def quota(user): return user.quota_bytes', 'quota = 10',
                     'the rate of change limit is tested', 'build finished in 429 ms',
                     'line 4290: ok', 'try again later', 'Added tests for quota calculation',
                     'Atualizei o limite do gráfico'):
            self.assertFalse(policy.looks_like_quota(text), text)


class PolicyTests(_base.DispatchTests):
    def stale(self, ident):
        aid, token = self.live(ident)
        return aid, token, NOW + timedelta(hours=1)

    def count(self):
        return len(self.store.catalog())

    def test_cooldown_expires_and_never_shortens(self):
        policy.mark_exhausted(self.store, AGENT_A, stamp(NOW + timedelta(minutes=10)), 'cota')
        self.assertFalse(policy.is_available(self.store, AGENT_A, NOW))
        self.assertTrue(policy.is_available(self.store, AGENT_B, NOW))
        self.assertTrue(policy.is_available(self.store, AGENT_A, NOW + timedelta(minutes=11)))
        policy.mark_exhausted(self.store, AGENT_A, stamp(NOW + timedelta(minutes=1)), 'cota')
        self.assertFalse(policy.is_available(self.store, AGENT_A, NOW + timedelta(minutes=5)))

    def test_chain_skips_exhausted(self):
        policy.mark_exhausted(self.store, AGENT_A, stamp(NOW + timedelta(hours=1)), 'cota')
        self.assertEqual(policy.next_executor(self.store, [AGENT_A, AGENT_B, AGENT_C], NOW), AGENT_B)
        policy.mark_exhausted(self.store, AGENT_B, stamp(NOW + timedelta(hours=1)), 'cota')
        policy.mark_exhausted(self.store, AGENT_C, stamp(NOW + timedelta(hours=1)), 'cota')
        self.assertIsNone(policy.next_executor(self.store, [AGENT_A, AGENT_B, AGENT_C], NOW))

    def test_none_when_healthy_or_unclaimed_text(self):
        ident = self.running_task()
        self.assertEqual(policy.evaluate(self.store, self.project, ident, now=NOW)['action'], 'none')
        self.live(ident)
        self.assertEqual(policy.evaluate(self.store, self.project, ident, now=NOW,
                                         signal_text='all good')['action'], 'none')

    def test_quota_signal_replaces_and_marks_exhausted(self):
        ident = self.running_task()
        self.live(ident)
        verdict = policy.evaluate(self.store, self.project, ident, now=NOW,
                                  signal_text='Usage limit reached. Try again in 3 hours')
        self.assertEqual(verdict['action'], 'replace')
        self.assertFalse(policy.is_available(self.store, AGENT_A, NOW))

    def test_expired_lease_without_effects_replaces(self):
        ident = self.running_task()
        self.stale(ident)
        self.assertEqual(policy.evaluate(self.store, self.project, ident, now=NOW + timedelta(hours=1))
                         ['action'], 'replace')

    def test_expired_lease_with_pending_effect_reconciles_and_changes_nothing(self):
        ident = self.running_task()
        aid, token, later = self.stale(ident)
        dispatch.begin_effect(self.store, aid, token, str(uuid.uuid4()), 'push', {})
        before = self.store.catalog()
        result = policy.handoff_if_needed(self.store, self.project, ident, chain=[AGENT_A, AGENT_B],
                                          request_id=str(uuid.uuid4()), input_digest=DIGEST,
                                          now=later, fallback_context=CONTEXT)
        self.assertEqual((result['action'], result['attempt']), ('reconcile', None))
        self.assertEqual(self.store.catalog(), before)

    def test_full_handoff_preserves_checkpoint_and_cancels_old(self):
        ident = self.running_task()
        aid, _ = self.live(ident)
        checkpoints.save(self.store, aid, CONTEXT, expected_revision=self.store.get(aid)['revision'])
        request = str(uuid.uuid4())
        args = dict(chain=[AGENT_A, AGENT_B, AGENT_C], request_id=request, input_digest=DIGEST,
                    now=NOW, signal_text='429 Too Many Requests: rate limit exceeded')
        result = policy.handoff_if_needed(self.store, self.project, ident, **args)
        self.assertEqual(result['action'], 'replace')
        new = result['attempt']
        self.assertEqual((new['executor'], new['number']), (AGENT_B, 2))
        self.assertEqual(self.store.get(aid)['state'], 'cancelled')
        self.assertEqual(checkpoints.load(self.store, new['id']), CONTEXT)
        # replay: same attempt, no extra budget, even though the signal is gone
        again = policy.handoff_if_needed(self.store, self.project, ident, **dict(args, signal_text=None))
        self.assertEqual(again['attempt']['id'], new['id'])
        self.assertEqual(self.store.get(ident)['retry_budget']['used_attempts'], 2)

    def test_no_available_executor_escalates_and_keeps_catalog(self):
        ident = self.running_task()
        self.live(ident)
        policy.mark_exhausted(self.store, AGENT_B, stamp(NOW + timedelta(hours=2)), 'cota')
        before = self.store.catalog()
        result = policy.handoff_if_needed(self.store, self.project, ident, chain=[AGENT_A, AGENT_B],
                                          request_id=str(uuid.uuid4()), input_digest=DIGEST, now=NOW,
                                          signal_text='quota exceeded', fallback_context=CONTEXT)
        self.assertEqual((result['action'], result['attempt']), ('escalate', None))
        self.assertEqual(self.store.catalog(), before)

    def test_budget_exhausted_escalates(self):
        ident = self.running_task(max_attempts=1)
        self.live(ident)
        before = self.store.catalog()
        result = policy.handoff_if_needed(self.store, self.project, ident, chain=[AGENT_A, AGENT_B],
                                          request_id=str(uuid.uuid4()), input_digest=DIGEST, now=NOW,
                                          signal_text='rate limit exceeded', fallback_context=CONTEXT)
        self.assertEqual(result['action'], 'escalate')
        self.assertEqual(self.store.catalog(), before)
        self.assertEqual(self.store.get(ident)['retry_budget']['used_attempts'], 1)




# keep the inherited dispatch tests out of this module's run
for _name in [n for n in vars(_base.DispatchTests) if n.startswith('test_')]:
    setattr(PolicyTests, _name, None)


if __name__ == '__main__':
    unittest.main()

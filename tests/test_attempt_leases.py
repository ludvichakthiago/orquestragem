"""Lease safety on temporary databases; no provider calls or live tasks."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import tempfile
import unittest
import uuid
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
import contract_runtime as runtime
from contract_store import Store
import attempt_leases as leases


class LeaseTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / 'state.sqlite'
        self.store = Store(self.path)
        self.task = uuid.uuid4().hex
        self.aid = str(uuid.uuid5(uuid.UUID(self.task), 'attempt-1'))
        self.now = datetime(2026, 12, 21, tzinfo=timezone.utc)
        with self.store.transaction() as conn:
            runtime.begin(self.store, conn, self.task, self.root, 'synthetic lease fixture')
            runtime.advance(self.store, conn, self.task, 'dispatched')
            runtime.receipt(self.store, conn, self.task, str(uuid.uuid4()))
            runtime.advance(self.store, conn, self.task, 'running')

    def test_claim_survives_reopen_and_renew_preserves_token(self):
        claimed = leases.claim(self.store, self.aid, now=self.now, ttl=30)
        self.assertGreater(claimed['fencing_token'], 0)
        self.assertEqual(Store(self.path).get(self.aid), claimed)
        renewed = leases.renew(Store(self.path), self.aid, claimed['fencing_token'],
                               now=self.now + timedelta(seconds=5), ttl=30)
        self.assertEqual(renewed['fencing_token'], claimed['fencing_token'])
        self.assertEqual(datetime.fromisoformat(renewed['lease_expires_at'].replace('Z', '+00:00')),
                         self.now + timedelta(seconds=35))

    def test_stale_token_and_expired_renewal_never_mutate(self):
        claimed = leases.claim(self.store, self.aid, now=self.now, ttl=30)
        before = self.store.catalog()
        for token, instant in [(claimed['fencing_token'] + 1, self.now),
                               (claimed['fencing_token'], self.now + timedelta(seconds=30)),
                               (claimed['fencing_token'], self.now - timedelta(seconds=1))]:
            with self.subTest(token=token, instant=instant):
                with self.assertRaises(Exception):
                    leases.renew(self.store, self.aid, token, now=instant)
                self.assertEqual(self.store.catalog(), before)

    def test_expiry_is_read_only_and_does_not_release_or_retry(self):
        leases.claim(self.store, self.aid, now=self.now, ttl=30)
        before = self.store.catalog()
        self.assertNotIn(self.aid, leases.expired(self.store, now=self.now + timedelta(seconds=29)))
        self.assertIn(self.aid, leases.expired(self.store, now=self.now + timedelta(seconds=30)))
        self.assertEqual(self.store.catalog(), before)
        self.assertEqual(self.store.get(self.aid)['state'], 'running')
        with self.store.transaction() as conn:
            with self.assertRaises(ValueError):
                runtime.begin(self.store, conn, uuid.uuid4().hex, self.root, 'must not retry')

    def test_second_claim_even_after_expiry_is_rejected(self):
        leases.claim(self.store, self.aid, now=self.now, ttl=30)
        before = self.store.catalog()
        for instant in (self.now, self.now + timedelta(seconds=31)):
            with self.assertRaises(Exception):
                leases.claim(self.store, self.aid, now=instant)
            self.assertEqual(self.store.catalog(), before)

    def test_caller_rollback_removes_claim(self):
        before = self.store.catalog()
        with self.assertRaises(RuntimeError):
            with self.store.transaction() as conn:
                leases.claim(self.store, self.aid, now=self.now, conn=conn)
                raise RuntimeError('synthetic crash')
        self.assertEqual(self.store.catalog(), before)

    def test_invalid_ttl_and_naive_clock_are_rejected(self):
        before = self.store.catalog()
        for ttl in (0, -1, True, 3601, float('nan'), float('inf')):
            with self.subTest(ttl=ttl):
                with self.assertRaises(Exception):
                    leases.claim(self.store, self.aid, now=self.now, ttl=ttl)
                self.assertEqual(self.store.catalog(), before)
        with self.assertRaises(Exception):
            leases.claim(self.store, self.aid, now=self.now.replace(tzinfo=None))
        self.assertEqual(self.store.catalog(), before)


if __name__ == '__main__':
    unittest.main()

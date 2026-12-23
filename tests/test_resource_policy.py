"""Resource policy reservations on temporary databases."""
from pathlib import Path
import sys
import tempfile
import threading
import unittest
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
from contract_store import Store
from contracts import ContractError
import resource_policy as rp


def uid():
    return str(uuid.uuid4())


class ResourcePolicyTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / 'state.sqlite'
        self.store = Store(self.path)
        self.project = uid()

    def res(self, model, tokens=1000, attempt=None, request=None, limits=None):
        return rp.reserve(self.store, self.project, attempt or uid(), request or uid(),
                          model=model, tokens=tokens, limits=limits)

    def test_reserve_ok(self):
        r = self.res('qwen3.5:9b')
        self.assertEqual((r['vram_mb'], r['ram_mb'], r['status']), (7800, 2500, 'active'))
        u = rp.usage(self.store)
        self.assertEqual(u['vram_used_mb'], 7800)
        self.assertEqual(u['vram_free_mb'], 22528 - 7800)
        self.assertEqual(u['ram_free_mb'], 28672 - 2500)
        self.assertEqual(u['tokens_reserved'], 1000)

    def test_replay_idempotent(self):
        a, req = uid(), uid()
        first = self.res('qwen3.5:9b', attempt=a, request=req)
        again = self.res('qwen3.5:9b', attempt=a, request=req)
        self.assertTrue(again['replay'])
        self.assertEqual(again['created_at'], first['created_at'])
        self.assertEqual(len(rp.usage(self.store)['active']), 1)

    def test_conflicting_request_id(self):
        a, req = uid(), uid()
        self.res('qwen3.5:9b', attempt=a, request=req)
        with self.assertRaises(ContractError):
            self.res('qwen3.5:4b', attempt=a, request=req)

    def test_one_per_attempt(self):
        a = uid()
        self.res('qwen3.5:4b', attempt=a)
        with self.assertRaises(ContractError):
            self.res('qwen3.5:4b', attempt=a)

    def test_exceeds_vram_and_tokens(self):
        self.res('qwen2.5-coder:14b')
        self.res('gemma4:12b')
        with self.assertRaisesRegex(ContractError, 'VRAM'):
            self.res('qwen3.5:9b')
        with self.assertRaisesRegex(ContractError, 'per-task'):
            self.res('qwen3.5:4b', tokens=200001)

    def test_heavy_exclusive_both_ways(self):
        local = uid()
        self.res('qwen3.5:4b', attempt=local)
        with self.assertRaisesRegex(ContractError, 'heavy'):
            self.res('qwen3.8:27b')
        rp.release(self.store, local)
        heavy = uid()
        self.res('qwen3.8:27b', attempt=heavy)
        with self.assertRaises(ContractError):
            self.res('qwen3.5:4b')
        self.res('cloud-model')

    def test_external_uses_no_vram(self):
        r = self.res('gpt-remote')
        self.assertEqual((r['vram_mb'], r['ram_mb']), (0, 500))
        self.res('qwen3.8:27b')

    def test_release_frees_and_is_idempotent(self):
        a = uid()
        self.res('qwen3.8:27b', attempt=a)
        with self.assertRaises(ContractError):
            self.res('qwen3.5:9b')
        self.assertEqual(rp.release(self.store, a), 1)
        self.assertEqual(rp.release(self.store, a), 0)
        self.assertEqual(rp.usage(self.store)['active'], [])
        self.res('qwen3.5:9b')

    def test_concurrent_last_slot_single_winner(self):
        limits = {'vram_mb': 9000, 'vram_reserve_mb': 0}
        results = []

        def run():
            try:
                self.res('qwen3.5:9b', limits=limits)
                results.append('ok')
            except ContractError:
                results.append('refused')

        threads = [threading.Thread(target=run) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(results), ['ok', 'refused'])

    def test_charge_tokens_warn_and_limit(self):
        a = uid()
        self.res('qwen3.5:4b', tokens=1000, attempt=a)
        self.assertFalse(rp.charge_tokens(self.store, a, 700)['warn'])
        self.assertTrue(rp.charge_tokens(self.store, a, 100)['warn'])
        with self.assertRaises(ContractError):
            rp.charge_tokens(self.store, a, 201)
        self.assertEqual(rp.charge_tokens(self.store, a, 100)['tokens_used'], 900)
        rp.release(self.store, a)
        with self.assertRaises(ContractError):
            rp.charge_tokens(self.store, a, 1)

    def test_persists_after_reopen(self):
        a = uid()
        self.res('qwen3.5:9b', attempt=a)
        rp.charge_tokens(self.store, a, 50)
        reopened = Store(self.path)
        u = rp.usage(reopened)
        self.assertEqual(u['vram_used_mb'], 7800)
        self.assertEqual(u['active'][0]['tokens_used'], 50)


if __name__ == '__main__':
    unittest.main()

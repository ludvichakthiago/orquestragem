import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'dashboard'))
import router  # noqa: E402


def usage(vram=0, ram=0, active=()):
    return {'vram_used_mb': vram, 'ram_used_mb': ram, 'active': [{'model': m} for m in active]}


def req(c='medium', **kw):
    d = {'complexity': c}
    d.update(kw)
    return d


class RouterTests(unittest.TestCase):
    def test_cheapest_for_low_analysis(self):
        r = router.route('analysis', req('low'), usage=usage())
        self.assertEqual(r['model'], 'qwen3.5:4b')
        self.assertFalse(r['external'])

    def test_medium_analysis_skips_4b(self):
        self.assertEqual(router.route('analysis', req('medium'), usage=usage())['model'],
                         'qwen3.5:9b')

    def test_high_analysis_uses_coder(self):
        self.assertEqual(router.route('analysis', req('high'), usage=usage())['model'],
                         'qwen2.5-coder:14b')

    def test_maintenance_low(self):
        self.assertEqual(router.route('maintenance', req('low'), usage=usage())['model'],
                         'qwen3.5:4b')

    def test_implementation_medium_not_heavy(self):
        r = router.route('implementation', req('medium'), usage=usage())
        self.assertEqual(r['model'], 'qwen2.5-coder:14b')
        self.assertNotIn('qwen3.8:27b', r['fallbacks'])

    def test_heavy_only_implementation_high(self):
        r = router.route('implementation', req('high'), usage=usage())
        self.assertEqual(r['model'], 'qwen3.8:27b')

    def test_heavy_never_for_analysis(self):
        r = router.route('analysis', req('high'), usage=usage())
        self.assertNotIn('qwen3.8:27b', [r['model']] + r['fallbacks'])

    def test_heavy_needs_exclusive_gpu(self):
        r = router.route('implementation', req('high'), usage=usage(4200, 2000, ['qwen3.5:4b']))
        self.assertEqual(r['decision'], 'wait')

    def test_local_waits_while_heavy_active(self):
        r = router.route('analysis', req('low'), usage=usage(21000, 4000, ['qwen3.8:27b']))
        self.assertEqual(r['decision'], 'wait')

    def test_vram_limit_respected(self):
        # usable 22528; 14b needs 10500 -> 13000 used does not fit
        r = router.route('analysis', req('high'), usage=usage(13000, 3000, ['gemma4:12b']))
        self.assertEqual(r['decision'], 'wait')

    def test_fallbacks_ordered_and_fit(self):
        r = router.route('analysis', req('low'), usage=usage())
        self.assertEqual(r['fallbacks'], ['qwen3.5:9b', 'gemma4:12b', 'qwen2.5-coder:14b'])

    def test_external_hidden_by_default(self):
        r = router.route('analysis', req('low'), usage=usage(), budget_left_tokens=1000)
        self.assertNotIn(router.EXTERNAL, r['fallbacks'])
        w = router.route('implementation', req('high'), usage=usage(4200, 2000, ['qwen3.5:4b']),
                         budget_left_tokens=1000)
        self.assertEqual(w['decision'], 'wait')

    def test_external_needs_budget(self):
        for b in (None, 0):
            r = router.route('analysis', req('low'), usage=usage(), external_authorized=True,
                             budget_left_tokens=b)
            self.assertNotIn(router.EXTERNAL, r['fallbacks'])

    def test_external_fallback_when_authorized(self):
        r = router.route('analysis', req('low'), usage=usage(), external_authorized=True,
                         budget_left_tokens=500)
        self.assertEqual(r['fallbacks'][-1], router.EXTERNAL)
        self.assertFalse(r['external'])

    def test_external_when_nothing_fits(self):
        r = router.route('implementation', req('high'), usage=usage(4200, 2000, ['qwen3.5:4b']),
                         external_authorized=True, budget_left_tokens=500)
        self.assertTrue(r['external'])

    def test_invalid_inputs(self):
        u = usage()
        bad = [
            lambda: router.route('nope', req(), usage=u),
            lambda: router.route(1, req(), usage=u),
            lambda: router.route('analysis', 'x', usage=u),
            lambda: router.route('analysis', req('extreme'), usage=u),
            lambda: router.route('analysis', req(tokens=True), usage=u),
            lambda: router.route('analysis', req(), usage={'vram_used_mb': True, 'ram_used_mb': 0}),
            lambda: router.route('analysis', req(), usage=u, external_authorized=1),
            lambda: router.route('analysis', req(), usage=u, budget_left_tokens=True),
            lambda: router.route('analysis', req(), usage=u, budget_left_tokens=-1),
            lambda: router.route('analysis', req(), usage=u, limits={'vram_mb': True}),
        ]
        for fn in bad:
            with self.assertRaises(ValueError):
                fn()

    def test_deterministic_and_no_mutation(self):
        u = usage(4200, 2000, ['qwen3.5:4b'])
        before = repr(u)
        a = router.route('analysis', req('medium'), usage=u)
        b = router.route('analysis', req('medium'), usage=u)
        self.assertEqual(a, b)
        self.assertEqual(before, repr(u))

    def test_custom_limits(self):
        r = router.route('analysis', req('low'), usage=usage(),
                         limits={'vram_mb': 6000, 'vram_reserve_mb': 1000})
        self.assertEqual(r['model'], 'qwen3.5:4b')
        self.assertEqual(r['fallbacks'], [])

    def test_external_refused_when_tokens_exceed_budget(self):
        busy = {'vram_used_mb': 10**6, 'ram_used_mb': 0}
        result = router.route('implementation', {'complexity': 'high', 'tokens': 10**9}, usage=busy,
                              external_authorized=True, budget_left_tokens=5)
        self.assertNotEqual(result.get('model'), 'external')


    def test_role_none_matches_legacy_route(self):
        for kind in router.CAPABILITIES:
            for level in ('low', 'medium', 'high'):
                self.assertEqual(router.route(kind, req(level), usage=usage()),
                                 router.route(kind, req(level), usage=usage(), role=None))

    def test_role_never_returns_forbidden_family(self):
        import roles
        for role in roles.ROLES:
            for author in roles.FAMILIES + (None,):
                for auth, left in ((False, None), (True, 1000)):
                    r = router.route('implementation', req('high', mechanical=True), usage=usage(),
                                     role=role, author_family=author, external_authorized=auth,
                                     budget_left_tokens=left)
                    if 'decision' in r:
                        continue
                    self.assertNotIn(r['family'], roles.PROFILES[role]['forbidden'])
                    self.assertIn(r['family'], roles.AVAILABLE_FAMILIES)

    def test_gestor_respects_heavy_exclusivity(self):
        r = router.route('analysis', req('low'), usage=usage(4200, 2000, ['qwen3.5:4b']), role='gestor')
        self.assertEqual(r['decision'], 'wait')


if __name__ == '__main__':
    unittest.main()

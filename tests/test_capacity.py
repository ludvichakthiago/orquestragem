import os, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'dashboard'))
import capacity as c

def use(*rows):
    act = [{'model': m, 'vram_mb': v, 'ram_mb': r} for m, v, r in rows]
    return {'active': act, 'vram_used_mb': sum(a['vram_mb'] for a in act),
            'ram_used_mb': sum(a['ram_mb'] for a in act)}

M = {'vram_used_mb': 0, 'ram_used_mb': 4000}
E = use()

class T(unittest.TestCase):
    def test_admit_small(self):
        r = c.admit_load(M, E, 'qwen3.5:4b')
        self.assertTrue(r['admit']); self.assertEqual(r['reason'], 'ok')
    def test_free_values(self):
        r = c.admit_load(M, E, 'qwen3.5:4b', margin_mb=0)
        self.assertEqual(r['free_vram_mb'], 22528); self.assertEqual(r['free_ram_mb'], 28672 - 4000)
    def test_game_uses_vram(self):
        r = c.admit_load({'vram_used_mb': 16000, 'ram_used_mb': 0}, E, 'qwen3.5:9b')
        self.assertFalse(r['admit']); self.assertEqual(r['reason'], 'insufficient_vram')
    def test_ram_insufficient(self):
        r = c.admit_load({'vram_used_mb': 0, 'ram_used_mb': 27000}, E, 'qwen3.5:4b')
        self.assertEqual(r['reason'], 'insufficient_ram')
    def test_reservations_count(self):
        r = c.admit_load(M, use(('qwen3.5:9b', 7800, 2500)), 'qwen3.5:9b')
        self.assertTrue(r['admit'])
        r = c.admit_load(M, use(('gemma4:12b', 9500, 3000), ('qwen3.5:9b', 7800, 2500)), 'qwen3.5:9b')
        self.assertFalse(r['admit'])
    def test_none_measure(self):
        r = c.admit_load(None, E, 'qwen3.5:4b')
        self.assertFalse(r['admit']); self.assertEqual(r['reason'], 'measurement_unavailable')
    def test_missing_key(self):
        self.assertFalse(c.admit_load({'vram_used_mb': 1}, E, 'qwen3.5:4b')['admit'])
    def test_none_value(self):
        self.assertFalse(c.admit_load({'vram_used_mb': None, 'ram_used_mb': 1}, E, 'x')['admit'])
    def test_not_dict_measure(self):
        self.assertFalse(c.admit_load('x', E, 'qwen3.5:4b')['admit'])
    def test_heavy_blocked_by_vram_model(self):
        r = c.admit_load(M, use(('qwen3.5:4b', 4200, 2000)), 'qwen3.8:27b', margin_mb=0,
                         limits={'vram_mb': 40000})
        self.assertEqual(r['reason'], 'heavy_overlap')
    def test_vram_model_blocked_by_heavy(self):
        r = c.admit_load(M, use(('qwen3.8:27b', 21000, 4000)), 'qwen3.5:4b',
                         limits={'vram_mb': 40000})
        self.assertEqual(r['reason'], 'heavy_overlap')
    def test_external_model_ok_with_heavy(self):
        r = c.admit_load(M, use(('qwen3.8:27b', 21000, 4000)), 'cloud:x')
        self.assertTrue(r['admit'])
    def test_bool_float_negative(self):
        for bad in (True, 1.5, -1):
            with self.assertRaises(ValueError):
                c.admit_load({'vram_used_mb': bad, 'ram_used_mb': 0}, E, 'qwen3.5:4b')
            with self.assertRaises(ValueError):
                c.admit_load(M, E, 'qwen3.5:4b', margin_mb=bad)
    def test_bad_usage(self):
        with self.assertRaises(ValueError):
            c.admit_load(M, use(('qwen3.5:4b', -1, 0)), 'qwen3.5:4b')
        with self.assertRaises(ValueError):
            c.admit_load(M, None, 'qwen3.5:4b')
    def test_bad_model_limits(self):
        with self.assertRaises(ValueError): c.admit_load(M, E, '')
        with self.assertRaises(ValueError): c.admit_load(M, E, 'a', limits={'vram_mb': 1.5})
    def test_overlap_empty(self):
        self.assertEqual(c.overlap_report(E), [])
        self.assertEqual(c.overlap_report(use(('qwen3.5:4b', 4200, 1), ('gemma4:12b', 9500, 1))), [])
    def test_overlap_heavy(self):
        rep = c.overlap_report(use(('qwen3.8:27b', 21000, 1), ('qwen3.5:4b', 4200, 1)))
        self.assertEqual(rep[0]['kind'], 'heavy_overlap'); self.assertEqual(rep[0]['other'], 'qwen3.5:4b')
    def test_overlap_two_heavy(self):
        rep = c.overlap_report(use(('qwen3.8:27b', 100, 1), ('qwen3.8:27b', 100, 1)))
        self.assertTrue(any(r['kind'] == 'heavy_overlap' for r in rep))
    def test_over_usable(self):
        rep = c.overlap_report(use(('gemma4:12b', 20000, 1), ('qwen3.5:9b', 7800, 1)))
        self.assertEqual(rep[-1]['kind'], 'vram_over_usable')
    def test_overlap_bad(self):
        with self.assertRaises(ValueError): c.overlap_report(use(('a', True, 0)))

CODER = 'qwen2.5-coder:14b'
GESTOR = 'qwen3.8:27b'


class MeasuredLimits(unittest.TestCase):
    """Regression (live E2E, 2026-12-24): a fixed ram_mb=32768 on a 40869 MB machine gave ~1.4 GB free
    when ~14.6 GB were available, and the WSL VM counted the coder's RAM twice."""
    LIVE = {'vram_used_mb': 1500, 'ram_used_mb': 26200, 'vram_total_mb': 24564, 'ram_total_mb': 40869}

    def test_fixed_policy_alone_reproduces_the_bug(self):
        old = dict(self.LIVE); del old['vram_total_mb'], old['ram_total_mb']
        r = c.admit_load(old, E, CODER)
        self.assertEqual(r['free_ram_mb'], 32768 - 4096 - 26200 - 1024)  # ~1.4 GB, the reported bug
        self.assertEqual(r['reason'], 'insufficient_ram')

    def test_measured_total_is_the_ceiling_with_safety_margin(self):
        r = c.admit_load(self.LIVE, E, CODER)
        self.assertTrue(r['admit'], r)
        self.assertEqual(r['free_ram_mb'], 40869 - 4096 - 26200 - 1024)
        self.assertEqual(r['free_vram_mb'], 24564 - 2048 - 1500 - 1024)

    def test_policy_still_caps_factory_reservations_when_lower(self):
        r = c.admit_load(self.LIVE, use(('qwen3.5:4b', 0, 2000)), CODER, limits={'ram_mb': 8000})
        self.assertEqual(r['free_ram_mb'], 8000 - 4096 - 2000)
        self.assertEqual(r['reason'], 'insufficient_ram')

    def test_never_above_the_real_machine(self):
        small = dict(self.LIVE, vram_total_mb=12000, vram_used_mb=0)
        r = c.admit_load(small, E, CODER)
        self.assertEqual(r['free_vram_mb'], 12000 - 2048 - 1024)
        self.assertEqual(r['reason'], 'insufficient_vram')

    def test_wsl_vm_is_not_external_for_wsl_models(self):
        vm = {'cap_mb': 12288, 'vm_used_mb': 12000, 'available_mb': 7000}
        busy = dict(self.LIVE, ram_used_mb=38000)  # Windows view: VM at its cap inflates "external"
        self.assertEqual(c.admit_load(busy, E, CODER)['reason'], 'insufficient_ram')
        r = c.admit_load(busy, E, CODER, wsl=vm)
        self.assertTrue(r['admit'], r)
        self.assertEqual(r['free_ram_mb'], 40869 - 4096 - (38000 - 12000) - 1024)
        self.assertEqual((r['free_wsl_ram_mb'], r['wsl_source']), (7000 - 1024, 'MemAvailable'))

    def test_wsl_need_is_checked_against_the_vm(self):
        r = c.admit_load(self.LIVE, E, CODER, wsl={'cap_mb': 12288, 'vm_used_mb': 11000, 'available_mb': 2500})
        self.assertEqual(r['reason'], 'insufficient_wsl_ram')
        r = c.admit_load(self.LIVE, E, CODER, wsl={'cap_mb': 12288, 'vm_used_mb': 4000, 'available_mb': None})
        self.assertEqual((r['admit'], r['wsl_source']), (True, 'cap-vmmem'))
        r = c.admit_load(self.LIVE, E, CODER, wsl={'cap_mb': None, 'vm_used_mb': 4000, 'available_mb': None})
        self.assertEqual(r['reason'], 'wsl_measurement_unavailable')

    def test_reclaimable_idle_models_free_vram(self):
        idle = dict(self.LIVE, vram_used_mb=20000)  # an idle gemma4 still in VRAM
        self.assertEqual(c.admit_load(idle, E, CODER)['reason'], 'insufficient_vram')
        r = c.admit_load(idle, E, CODER, reclaimable={'vram_mb': 9500, 'ram_mb': 0})
        self.assertTrue(r['admit'], r)

    def test_bad_reclaimable_or_wsl(self):
        with self.assertRaises(ValueError):
            c.admit_load(self.LIVE, E, CODER, reclaimable={'vram_mb': -1})
        with self.assertRaises(ValueError):
            c.admit_load(self.LIVE, E, CODER, wsl='12GB')

    def test_num_ctx_adds_kv_cache_to_the_coder(self):
        # 3090 com o gestor 27b carregado fora da fabrica: 8192 cabe, 16384 e 32768 nao
        busy = dict(self.LIVE, vram_used_mb=24564 - 2048 - 1024 - 11000)  # sobram exatamente 11000 MB
        base = c.admit_load(busy, E, CODER)
        self.assertTrue(base['admit'], base)  # 11000 >= 10500
        self.assertEqual(c.admit_load(busy, E, CODER, num_ctx=8192), base)  # identico ao de antes
        self.assertEqual(c.admit_load(busy, E, CODER, num_ctx=16384)['reason'], 'insufficient_vram')  # 12036
        self.assertEqual(c.admit_load(busy, E, CODER, num_ctx=32768)['reason'], 'insufficient_vram')  # 15108
        self.assertTrue(c.admit_load(self.LIVE, E, CODER, num_ctx=32768)['admit'])  # GPU livre: cabe
        for bad in (0, -5, 1.5, '16384', True):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                c.admit_load(busy, E, CODER, num_ctx=bad)


class Reclaimable(unittest.TestCase):
    NOW = 1_800_000_000.0

    def ps(self, name, vram_mb, ram_mb=0, expires='2027-01-15T08:05:00.1234567-03:00'):
        return {'name': name, 'size': (vram_mb + ram_mb) * 1048576, 'size_vram': vram_mb * 1048576,
                'expires_at': expires}

    def test_only_idle_foreign_models_with_finite_keep_alive(self):
        from datetime import datetime, timezone
        soon = datetime.fromtimestamp(self.NOW + 300, timezone.utc).isoformat().replace('+00:00', 'Z')
        models = [self.ps('gemma4:12b', 9500, 500, soon),
                  self.ps(GESTOR, 21000, 0, soon),                       # the gestor: never reclaimable
                  self.ps('qwen3.5:4b', 4200, 0, soon),                  # held by an active attempt
                  self.ps('pinned:7b', 5000, 0, '2318-01-01T00:00:00Z'),  # keep_alive=-1
                  self.ps('broken', 1000, 0, 'never')]
        r = c.reclaimable(models, use(('qwen3.5:4b', 4200, 2000)), protected=(GESTOR,), now=self.NOW)
        self.assertEqual(r, {'vram_mb': 9500, 'ram_mb': 500, 'models': ['gemma4:12b']})

    def test_nanosecond_timestamps_parse(self):
        self.assertIsNotNone(c._expires('2026-12-24T10:00:00.123456789-03:00'))
        self.assertIsNone(c._expires('2026-12-24T10:00:00'))  # naive: unknown zone, not trusted

    def test_empty(self):
        self.assertEqual(c.reclaimable(None, E)['vram_mb'], 0)


if __name__ == '__main__':
    unittest.main()

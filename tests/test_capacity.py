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

if __name__ == '__main__':
    unittest.main()

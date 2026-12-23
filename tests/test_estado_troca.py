import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import unittest

# Ajusta a importação para funcionar no contexto de teste
class TestClassifyState(unittest.TestCase):
    
    def test_finish_without_start_and_equal_timestamps(self):
        from scripts.estado_troca import classify_state
        self.assertEqual(classify_state(None, 5, []), "reloading")
        self.assertEqual(classify_state(5, 5, []), "reloading")
        self.assertEqual(classify_state(5, 5, ["gemma4:12b-worker-local"]), "ready")

    def test_idle(self):
        """Teste: ambos None → idle"""
        from scripts.estado_troca import classify_state
        self.assertEqual(classify_state(None, None, []), "idle")

    def test_running_started_none_finished_none(self):
        """Teste: started='2023-10-01T12:00:00', finished=None → running"""
        from scripts.estado_troca import classify_state
        self.assertEqual(classify_state("2023-10-01T12:00:00", None, []), "running")

    def test_running_started_after_finished(self):
        """Teste: started='2023-10-01T12:00:00', finished anterior → running"""
        from scripts.estado_troca import classify_state
        self.assertEqual(classify_state("2023-10-01T12:00:00", "2023-10-01T11:00:00", []), "running")

    def test_reloading_finished_after_started_without_gemma(self):
        """Teste: finished >= started e sem gemma4:12b-worker-local → reloading"""
        from scripts.estado_troca import classify_state
        self.assertEqual(classify_state("2023-10-01T11:00:00", "2023-10-01T12:00:00", []), "reloading")
        self.assertEqual(classify_state("2023-10-01T11:00:00", "2023-10-01T12:00:00", ["other-worker"]), "reloading")

    def test_ready_with_gemma(self):
        """Teste: finished existe e gemma4:12b-worker-local está em loaded → ready"""
        from scripts.estado_troca import classify_state
        self.assertEqual(classify_state("2023-10-01T11:00:00", "2023-10-01T12:00:00", ["gemma4:12b-worker-local"]), "ready")

    def test_ready_started_none_finished_with_gemma(self):
        """Teste: started=None, finished existe e gemma carregado → ready (término válido)"""
        from scripts.estado_troca import classify_state
        self.assertEqual(classify_state(None, "2023-10-01T12:00:00", ["gemma4:12b-worker-local"]), "ready")


if __name__ == '__main__':
    unittest.main()

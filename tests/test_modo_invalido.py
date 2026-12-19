"""Testes para validar rejeição de modos inválidos em controle.control."""
import sys
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard"))
import controle as panel


class TestModoInvalido(TestCase):
    """Testes focados na rejeição de modos inexistentes."""

    def setUp(self):
        import tempfile
        import gc
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.addCleanup(gc.collect)
        self.root, self.state = self.temp / "app", self.temp / "state"
        (self.root / ".git").mkdir(parents=True)
        self.book = self.state / "local.sqlite"
        self.enterContext(patch.multiple(panel, ROOT=self.root, STATE=self.state,
                                        BOOK=self.book, LOCAL={}, PENDING=set()))
        self.enterContext(patch.object(panel.subprocess, "run", side_effect=AssertionError("process")))
        self.enterContext(patch.object(panel.http.client, "HTTPConnection", side_effect=AssertionError("HTTP")))
        # Mock de set_mode: retorna True apenas para modos válidos
        def set_mode_side_effect(mode):
            return mode in ('manager', 'both', 'demand')
        self.set_mode_mock = patch.object(panel.metricas, "set_mode", side_effect=set_mode_side_effect)
        self.metrics_mock = patch.object(panel.metricas, "collect", return_value={"mode": "manager"})
        for pm in [self.set_mode_mock, self.metrics_mock]:
            self.enterContext(pm)
        self.ollama_mock = self.enterContext(patch.object(panel, "ollama"))
        self.git_mock = self.enterContext(patch.object(panel, "git", return_value=""))
        self.orca_mock = self.enterContext(patch.object(panel, "orca"))

    def test_rejeita_modos_inexistentes_com_valueerror(self):
        """Verifica que controle.control rejeita com ValueError para modos inexistentes."""
        # Modos inválidos devem levantar ValueError
        for invalid_mode in [None, "", "invalid", "manager_extra", "both_plus", 123, ["mode"]]:
            with self.assertRaises(ValueError) as ctx:
                panel.control({"action": "mode", "mode": invalid_mode})
            # O erro deve ser do tipo ValueError
            self.assertIsInstance(ctx.exception, ValueError)

    def test_set_mode_nao_e_chamado_para_modos_invalidos(self):
        """Verifica que metricas.set_mode NÃO é chamado para modos inexistentes."""
        for invalid_mode in [None, "", "invalid", "unknown_mode"]:
            with self.assertRaises(ValueError):
                panel.control({"action": "mode", "mode": invalid_mode})
            # Verifica que set_mode nunca foi chamado
            panel.metricas.set_mode.assert_not_called()


if __name__ == "__main__":
    unittest.main()

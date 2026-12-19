"""Testes de estrutura de caminhos do projeto."""
from pathlib import Path

import unittest


class TestCaminhos(unittest.TestCase):
    """Validação da estrutura de arquivos e caminhos estáticos."""

    BASE = Path(__file__).resolve().parents[1]
    DASHBOARD = BASE / "dashboard.html"
    PAINEL_LOCAL = BASE / "dashboard" / "painel_local.py"
    GITHUB_LOGIN = BASE / "dashboard" / "github_login.py"
    CMD_INICIAR = BASE / "iniciar-painel.cmd"
    CMD_DASHBOARD = BASE / "dashboard" / "iniciar-painel.cmd"
    SCRIPTS_OLLAMA = BASE / "scripts" / "ollama_direto.py"
    HERMES_VRAM = BASE / "assets" / "scripts" / "hermes-vram.ps1"

    def test_dashboard_exists(self):
        """O dashboard.html deve existir."""
        self.assertTrue(self.DASHBOARD.is_file(), f"{self.DASHBOARD} não existe")

    def test_painel_local_exists(self):
        """O painel_local.py deve existir na pasta dashboard/."""
        self.assertTrue(self.PAINEL_LOCAL.is_file(), f"{self.PAINEL_LOCAL} não existe")

    def test_github_login_exists(self):
        """O github_login.py deve existir na pasta dashboard/."""
        self.assertTrue(self.GITHUB_LOGIN.is_file(), f"{self.GITHUB_LOGIN} não existe")

    def test_iniciar_painel_cmd_exists(self):
        """O iniciar-painel.cmd deve existir no root."""
        self.assertTrue(self.CMD_INICIAR.is_file(), f"{self.CMD_INICIAR} não existe")

    def test_dashboard_iniciar_painel_cmd_exists(self):
        """O dashboard/iniciar-painel.cmd deve existir na pasta dashboard/."""
        self.assertTrue(self.CMD_DASHBOARD.is_file(), f"{self.CMD_DASHBOARD} não existe")

    def test_ollama_direto_exists(self):
        """O scripts/ollama_direto.py deve existir."""
        self.assertTrue(self.SCRIPTS_OLLAMA.is_file(), f"{self.SCRIPTS_OLLAMA} não existe")

    def test_hermes_vram_exists(self):
        """O assets/scripts/hermes-vram.ps1 deve existir."""
        self.assertTrue(self.HERMES_VRAM.is_file(), f"{self.HERMES_VRAM} não existe")

    def test_dashboard_has_id_vram_arc(self):
        """O dashboard.html deve conter id=vramArc no SVG do gráfico de VRAM."""
        content = self.DASHBOARD.read_text(encoding="utf-8")
        self.assertIn('id="vramArc"', content, "Faltando id=vramArc em dashboard.html")

    def test_dashboard_has_id_auth_btn(self):
        """O dashboard.html deve conter id=authBtn no botão de login."""
        content = self.DASHBOARD.read_text(encoding="utf-8")
        self.assertIn('id="authBtn"', content, "Faltando id=authBtn em dashboard.html")

    def test_painel_local_uses_github_login(self):
        """O painel_local.py deve importar github_login."""
        content = self.PAINEL_LOCAL.read_text(encoding="utf-8")
        self.assertIn("from github_login import", content, "Faltando import de github_login em painel_local.py")

    def test_painel_local_declares_host_port(self):
        """O painel_local.py deve declarar HOST e PORT."""
        content = self.PAINEL_LOCAL.read_text(encoding="utf-8")
        self.assertIn('HOST,', content, "Faltando declaração de HOST em painel_local.py")
        self.assertIn("PORT =", content, "Faltando definição de PORT em painel_local.py")

    def test_github_login_declares_status(self):
        """O github_login.py deve exportar get_login_status e handle_login."""
        content = self.GITHUB_LOGIN.read_text(encoding="utf-8")
        self.assertIn("def get_login_status", content, "Faltando get_login_status em github_login.py")
        self.assertIn("def handle_login", content, "Faltando handle_login em github_login.py")

    def test_ollama_direto_declares_parser(self):
        """O scripts/ollama_direto.py deve definir Parser com argparse."""
        content = self.SCRIPTS_OLLAMA.read_text(encoding="utf-8")
        self.assertIn("class Parser(argparse.ArgumentParser)", content, "Faltando Parser em ollama_direto.py")


if __name__ == "__main__":
    # Executa apenas os tests de caminhos
    unittest.main()

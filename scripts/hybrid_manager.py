"""Entrada compatível para o gestor local. Um plano nunca autoriza cota."""
from contextlib import closing
from pathlib import Path
import json
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gestor


class HybridInferenceManager:
    def check_ollama_installed(self):
        try:
            return any(m["name"] == gestor.GEMMA for m in gestor.ollama("tags")["models"])
        except (OSError, RuntimeError, ValueError, KeyError):
            return False

    def check_codex_credits(self):
        return None, "Confira a leitura da aba Uso e a autorização para a tarefa."

    def decide_agent(self, task_plan):
        with closing(gestor.connect()) as db:
            result = gestor.run(db, task=task_plan, plan=True)
        return ("OLLAMA_LOCAL" if result.get("ok") else "REVIEW_REQUIRED",
                json.dumps(result.get("plan",result),ensure_ascii=False))


if __name__ == "__main__":
    if len(sys.argv)==1:
        sys.argv.append("--status")
    try:
        result = gestor.main()
    except Exception:
        result = {"ok":False,"error":"invalid_input_or_local_failure"}
    print(json.dumps(result))
    sys.exit(0 if result.get("ok") else 1)

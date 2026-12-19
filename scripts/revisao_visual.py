"""Render local inline HTML offline in Edge, then ask the local model to review it."""
import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import ollama_direto as bridge


def capture(html):
    node = shutil.which("node")
    if not node:
        raise bridge.BridgeError("node_unavailable")
    env = {k: v for k, v in os.environ.items()
           if k.upper() in {"PATH", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "TEMP", "TMP",
                            "USERPROFILE", "LOCALAPPDATA", "APPDATA", "PROGRAMFILES",
                            "PROGRAMFILES(X86)", "PROGRAMW6432", "COMSPEC", "PATHEXT"}}
    try:
        proc = subprocess.run([node, str(HERE / "revisao_visual.cjs")], cwd=HERE,
                              input=html, capture_output=True, timeout=45, env=env,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        raise bridge.BridgeError("render_timeout") from None
    if proc.returncode or len(proc.stdout) > 10_000_000:
        raise bridge.BridgeError("edge_or_playwright_unavailable")
    views = json.loads(proc.stdout)
    if [(v["width"], v["height"]) for v in views] != [(1440, 900), (390, 844)]:
        raise bridge.BridgeError("missing_views")
    shots = [base64.b64decode(v.pop("jpeg"), validate=True) for v in views]
    if not all(s.startswith(b"\xff\xd8") for s in shots):
        raise bridge.BridgeError("capture_failed")
    return shots, views


def describe_view(view, *, mobile):
    label = "Celular" if mobile else "Desktop"
    evidence = view.get("evidence", {})
    nav = evidence.get("navigation")
    pieces = [f"{label} {view.get('width', '?')}×{view.get('height', '?')}"]
    if nav:
        rect = ", ".join(map(str, nav["bounds_xywh"]))
        pieces.append(f"navegação {nav['orientation']} no {nav['position']} (x,y,l,a em px = {rect})")
        if nav["labels"]:
            pieces.append("abas visíveis: " + ", ".join(nav["labels"]))
    if evidence.get("headings"):
        pieces.append("títulos: " + ", ".join(evidence["headings"]))
    if evidence.get("controls"):
        pieces.append("controles: " + ", ".join(evidence["controls"]))
    return "; ".join(pieces) + "."


def main():
    parser = bridge.Parser(allow_abbrev=False)
    parser.add_argument("--html", required=True)
    parser.add_argument("--reference", action="append", default=[])
    parser.add_argument("--question", default="")
    args = parser.parse_args()
    if len(args.reference) > 1 or len(args.question) > 1200 or bridge.SECRET.search(args.question):
        raise ValueError
    html = bridge.read_local(args.html, bridge.ROOTS, {".html", ".htm"}, 2**20)
    source = html.decode("utf-8-sig")
    if "\0" in source or bridge.SECRET.search(source):
        raise ValueError
    images = [bridge.read_image(filename) for filename in args.reference]
    shots, views = capture(html)
    images.extend(shots)
    start = 2 if args.reference else 1
    facts = [describe_view(view, mobile=i == 1) for i, view in enumerate(views)]
    prompt = (
        ("Imagem 1 = REFERÊNCIA estética, mesmo que contenha várias telas. É uma fonte separada. "
         "Nenhum controle ou texto da imagem 1 pertence automaticamente às capturas reais.\n"
         if args.reference else "Sem referência externa, avalie apenas as capturas reais.\n")
        + "\n".join(f"Imagem {i} = CAPTURA REAL. {fact}" for i, fact in enumerate(facts, start))
        + "\nSão fatos medidos pelo navegador com dados simulados. Use as posições medidas literalmente. "
          "Não invente rótulos, botões, menus ou funcionalidades. Não avalie telas fora do recorte, "
          "autenticação nem animações. Não deduza o aspecto de uma imagem pelas outras. "
          "Se estiver em dúvida, indique a limitação. " + ("Critério adicional: " + args.question if args.question else "")
        + "\nResponda em até 100 palavras. "
        + ("Primeira linha: apenas o estilo da REFERÊNCIA. " if args.reference else "")
        + "Depois, uma sugestão estética viável para o Desktop e uma para o Celular, "
          "preservando as funções atuais e citando só elementos comprovados acima. Não liste novos controles."
    )
    result = bridge.generate(prompt, images)
    result["response"] = ("Medições do navegador em modo simulado\n" + "\n".join(facts)
                          + "\n\nSugestões do modelo, sujeitas a revisão\n" + result["response"])
    passed = all(view["layout_pass"] for view in views)
    result.update(views=views, layout_pass=passed, has_reference=bool(args.reference),
                  mode="offline_inline_simulated_data")
    result["receipt"].update(kind="visual_review", html_sha256=hashlib.sha256(html).hexdigest(),
                             layout_pass=passed, has_reference=bool(args.reference))
    bridge.receipt_store(result["receipt"]["id"], result["receipt"])
    return result


if __name__ == "__main__":
    bridge.cli(main)

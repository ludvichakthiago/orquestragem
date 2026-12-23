"""Publicacao somente de arquivos autorizados no clone publico (sem push).

Uso:
  python -I scripts/publicar.py plan  --src REPO --dest CLONE --commit SHA --expected-remote URL
  python -I scripts/publicar.py apply --src REPO --dest CLONE --commit SHA --expected-remote URL \
      --message MSG --confirm-allowlist-digest SHA256

A allowlist e um JSON do dono, fora do repo: {"allow": [globs], "deny": [globs],
"scan_exceptions": [{"path", "sha256", "kinds": [...]}]}. Uma excecao do scan de
segredos so vale para o blob com esse sha256 e tipos de achado contidos em kinds.
`exceptions-propose` apenas imprime sugestoes; nunca grava.
Nunca executa push; apenas imprime o comando sugerido.
"""
import argparse
import fnmatch
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath

ENV_ALLOWLIST = "ORQUESTRAGEM_PUBLISH_ALLOWLIST"
ALWAYS_DENY = [
    ".env*", "*.sqlite", "*.db", "*.key", "*.token", "*.agenttrace", "*.pem",
    "tokens/", "worktrees/", "backups/", ".serena/", ".git", ".git/",
]
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".ico")
RESERVED = {"con", "prn", "aux", "nul"} | {"com%d" % i for i in range(1, 10)} | \
    {"lpt%d" % i for i in range(1, 10)}
DEFAULT_AUTHOR = ("Orquestragem Publisher", "publisher@users.noreply.invalid")
SECRET_PATTERNS = [
    ("github_token", re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}")),
    ("github_pat", re.compile(r"github_pat_[A-Za-z0-9_]{20,}")),
    ("sk_key", re.compile(r"sk-[A-Za-z0-9_-]{20,}")),
    ("aws_key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("slack_token", re.compile(r"xox[bp]-[A-Za-z0-9-]{10,}")),
    ("google_key", re.compile(r"AIza[0-9A-Za-z_-]{30,}")),
    ("jwt", re.compile(r"eyJ[A-Za-z0-9_-]+\.eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*")),
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("assignment", re.compile(
        r"(?i)(password|secret|token)\s*[=:]\s*[\"']?[^\s\"']{12,}")),
]


class PublishError(Exception):
    pass


def default_allowlist_path():
    env = os.environ.get(ENV_ALLOWLIST)
    if env:
        return Path(env)
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(base) / "hermes" / "state" / "orquestragem" / "publish-allowlist.json"


def load_allowlist(path=None):
    path = Path(path) if path else default_allowlist_path()
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise PublishError("allowlist ilegivel: %s (%s)" % (path, exc))
    try:
        data = json.loads(raw.decode("utf-8"))
        allow = [str(x) for x in data.get("allow", [])]
        deny = [str(x) for x in data.get("deny", [])]
    except (ValueError, AttributeError, UnicodeDecodeError) as exc:
        raise PublishError("allowlist invalida: %s" % exc)
    exc = _parse_exceptions(data.get("scan_exceptions", []))
    return {"allow": allow, "deny": deny, "scan_exceptions": exc,
            "digest": hashlib.sha256(raw).hexdigest(), "path": str(path)}


def _norm(part):
    return part.rstrip(". ").casefold()


def _key(rel):
    return "/".join(_norm(p) for p in rel.split("/"))


def _parse_exceptions(raw):
    if not isinstance(raw, list):
        raise PublishError("scan_exceptions invalido: deve ser lista")
    out = {}
    for e in raw:
        if not isinstance(e, dict) or set(e) != {"path", "sha256", "kinds"}:
            raise PublishError("scan_exceptions invalido: use path, sha256, kinds")
        path, sha, kinds = e["path"], e["sha256"], e["kinds"]
        if not isinstance(path, str) or not path or "\\" in path or path.startswith("/") \
                or ".." in path.split("/") or "" in path.split("/"):
            raise PublishError("scan_exceptions: path invalido: %r" % (path,))
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", sha):
            raise PublishError("scan_exceptions: sha256 invalido: %s" % path)
        if not isinstance(kinds, list) or not kinds or \
                not all(isinstance(k, str) and k for k in kinds):
            raise PublishError("scan_exceptions: kinds invalido: %s" % path)
        k = _key(path)
        if k in out:
            raise PublishError("scan_exceptions: duplicada: %s" % path)
        out[k] = {"path": path, "sha256": sha.lower(), "kinds": sorted(set(kinds))}
    return out


def _glob_parts(pp, parts):
    """Glob por segmentos: '*' nao cruza '/', '**' casa zero ou mais diretorios."""
    if not pp:
        return not parts
    if pp[0] == "**":
        return any(_glob_parts(pp[1:], parts[i:]) for i in range(len(parts) + 1))
    if not parts:
        return False
    return fnmatch.fnmatchcase(parts[0], pp[0]) and _glob_parts(pp[1:], parts[1:])


def _match(pattern, rel, kind="deny"):
    """deny: sem '/' casa qualquer componente; allow: sem '/' casa so arquivo na raiz."""
    parts = [_norm(p) for p in rel.split("/")]
    is_dir = pattern.endswith("/")
    pat = pattern.rstrip("/").casefold()
    if not pat:
        return False
    segs = pat.split("/")
    if kind == "deny":
        if len(segs) == 1:
            return any(fnmatch.fnmatchcase(p, pat)
                       for p in (parts[:-1] if is_dir else parts))
        return _glob_parts(segs + (["*", "**"] if is_dir else ["**"]), parts)
    if len(segs) == 1 and not is_dir:
        return len(parts) == 1 and fnmatch.fnmatchcase(parts[0], pat)
    return _glob_parts(segs + (["*", "**"] if is_dir else []), parts)


def classify(rel, mode, allowlist):
    """Retorna None se permitido, ou o motivo da recusa."""
    if mode == "120000":
        return "link simbolico"
    if mode == "160000":
        return "submodulo"
    if "\\" in rel or rel.startswith("/") or re.match(r"^[A-Za-z]:", rel):
        return "caminho absoluto ou invalido"
    if any(ord(c) < 32 or ord(c) == 127 for c in rel):
        return "caractere de controle"
    raw = rel.split("/")
    if ".." in raw:
        return "fora da raiz (..)"
    for part in raw:
        if part in ("", "."):
            return "componente vazio ou '.'"
        if ":" in part:
            return "':' no nome (stream alternativo)"
        if part != part.rstrip(". "):
            return "ponto ou espaco no fim do nome"
        if re.search(r"~\d", part):
            return "nome curto 8.3"
        if part.split(".")[0].rstrip(" ").casefold() in RESERVED:
            return "nome reservado do Windows"
    for pat in ALWAYS_DENY + allowlist["deny"]:
        if _match(pat, rel, "deny"):
            return "proibido por padrao: " + pat
    for pat in allowlist["allow"]:
        if _match(pat, rel, "allow"):
            return None
    return "nao consta na allowlist"


def scan_secrets(data, path=""):
    """Lista de achados; vazio = limpo. Binario/nao-UTF-8 conta como achado."""
    if path.casefold().endswith(IMAGE_EXTS):
        return []
    found = set()
    texts = []
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            texts.append(data.decode("utf-16"))
        except UnicodeDecodeError:
            found.add("utf16_invalido")
    try:
        texts.append(data.decode("utf-8"))
    except UnicodeDecodeError:
        found.add("nao_utf8")
        texts.append(data.decode("utf-8", "replace"))
    if b"\0" in data:
        found.add("byte_nul")
        for enc in ("utf-16-le", "utf-16-be"):
            texts.append(data.decode(enc, "replace"))
    if path.casefold().endswith(".pem"):
        found.add("arquivo_pem")
    for t in texts:
        found.update(name for name, rx in SECRET_PATTERNS if rx.search(t))
    return sorted(found)


def _git(repo, *args, check=True, opts=(), env=None):
    p = subprocess.run(["git", "-C", str(repo), *opts, *args], capture_output=True, env=env)
    if check and p.returncode != 0:
        raise PublishError("git %s falhou: %s" % (args[0], p.stderr.decode("utf-8", "replace").strip()))
    return p.stdout


def _blob(src, sha):
    return _git(src, "cat-file", "blob", sha)


def resolve_commit(src, rev):
    rev = str(rev)
    out = _git(src, "rev-parse", "--verify", "--end-of-options", rev + "^{commit}").decode().strip()
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", out):
        raise PublishError("commit invalido: %r" % rev)
    return out


def plan(src_repo, dest_clone, commit, allowlist):
    commit = resolve_commit(src_repo, commit)
    out = _git(src_repo, "ls-tree", "-r", "-z", commit)
    allowed, refused, secrets, changes = [], [], [], []
    exc = allowlist.get("scan_exceptions", {})
    tree, used, unused = set(), [], {}
    for entry in out.split(b"\0"):
        if not entry:
            continue
        meta, _, name = entry.partition(b"\t")
        mode, typ, sha = meta.decode().split()
        rel = name.decode("utf-8", "surrogateescape")
        tree.add(_key(rel))
        reason = classify(rel, mode, allowlist)
        if reason:
            refused.append({"path": rel, "reason": reason})
            continue
        data = _blob(src_repo, sha)
        found = scan_secrets(data, rel)
        e = exc.get(_key(rel))
        if e:
            digest = hashlib.sha256(data).hexdigest()
            if digest != e["sha256"]:
                unused[_key(rel)] = {"path": rel, "reason": "hash diferente"}
            elif not set(found) <= set(e["kinds"]):
                unused[_key(rel)] = {"path": rel, "reason": "kind novo: " + ",".join(
                    sorted(set(found) - set(e["kinds"])))}
            elif found:
                used.append({"path": rel, "sha256": digest, "kinds": found})
                found = []
            else:
                unused[_key(rel)] = {"path": rel, "reason": "sem achados"}
        if found:
            secrets.append({"path": rel, "kinds": found})
        allowed.append({"path": rel, "blob": sha})
        target = Path(dest_clone) / rel
        if not target.is_file() or target.read_bytes() != data:
            changes.append(rel)
    missing = sorted(e["path"] for k, e in exc.items() if k not in tree)
    if missing:
        raise PublishError("scan_exceptions sem arquivo no commit: %s" % ", ".join(missing))
    return {"commit": commit, "exceptions_used": used,
            "exceptions_unused": sorted(unused.values(), key=lambda u: u["path"]),
            "allowed": [a["path"] for a in allowed],
            "_blobs": {a["path"]: a["blob"] for a in allowed},
            "refused": refused, "changes": changes, "secrets": secrets,
            "blocked": bool(secrets), "allowlist_digest": allowlist["digest"]}


def propose_exceptions(src_repo, dest_clone, commit, allowlist):
    """Sugere excecoes para os arquivos hoje sinalizados. Nao grava nada."""
    p = plan(src_repo, dest_clone, commit, dict(allowlist, scan_exceptions={}))
    return [{"path": s["path"],
             "sha256": hashlib.sha256(_blob(src_repo, p["_blobs"][s["path"]])).hexdigest(),
             "kinds": s["kinds"]} for s in p["secrets"]]


def _check_remotes(dest, expected, opts):
    if not expected:
        raise PublishError("remote esperado ausente")
    get = lambda *a: _git(dest, *a, check=False, opts=opts).decode().strip()
    remote = get("remote", "get-url", "origin")
    if remote != expected:
        raise PublishError("remote inesperado: %r" % remote)
    push = get("remote", "get-url", "--push", "origin")
    if push != expected:
        raise PublishError("push url inesperada: %r" % push)
    for line in get("config", "--get-regexp", r"^remote\..*\.pushurl$").splitlines():
        _, _, val = line.partition(" ")
        if val != expected:
            raise PublishError("remote com pushurl diferente: %r" % line)


def apply(src_repo, dest_clone, commit, allowlist, message, expected_remote, confirm_digest,
          confirm_commit=None, author=None):
    if confirm_digest != allowlist["digest"]:
        raise PublishError("digest da allowlist nao confere; rode plan e confirme")
    commit = resolve_commit(src_repo, commit)
    if confirm_commit != commit:
        raise PublishError("--confirm-commit deve ser o SHA completo %s" % commit)
    dest = Path(dest_clone)
    if not (dest / ".git").exists():
        raise PublishError("destino nao e um clone git")
    name, email = author or DEFAULT_AUTHOR
    env = dict(os.environ, GIT_AUTHOR_NAME=name, GIT_AUTHOR_EMAIL=email,
               GIT_COMMITTER_NAME=name, GIT_COMMITTER_EMAIL=email)
    with tempfile.TemporaryDirectory() as hooks:
        opts = ["--literal-pathspecs", "-c", "core.hooksPath=" + hooks,
                "-c", "core.fsmonitor=false", "-c", "commit.gpgsign=false",
                "-c", "tag.gpgsign=false"]
        _check_remotes(dest, expected_remote, opts)
        branch = _git(dest, "symbolic-ref", "--short", "HEAD", check=False,
                      opts=opts).decode().strip()
        if not branch:
            raise PublishError("HEAD destacado no clone; abra um branch")
        if _git(dest, "status", "--porcelain", opts=opts, env=env).strip():
            raise PublishError("clone com alteracoes locais nao commitadas")
        p = plan(src_repo, dest, commit, allowlist)
        if p["blocked"]:
            raise PublishError("segredos detectados; publicacao bloqueada: %s"
                               % json.dumps(p["secrets"]))
        root = dest.resolve()
        for rel in p["changes"]:
            target = (dest / rel).resolve()
            if root not in target.parents:
                raise PublishError("destino fora do clone: " + rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(_blob(src_repo, p["_blobs"][rel]))
        if not p["changes"]:
            return {"committed": False, "files": [], "commit": commit}
        _git(dest, "add", "--", *p["changes"], opts=opts, env=env)
        _git(dest, "commit", "--no-verify", "--no-gpg-sign", "-m", message, opts=opts, env=env)
    return {"committed": True, "files": p["changes"], "commit": commit,
            "suggested_push": "git -C %s push %s HEAD:refs/heads/%s  (somente apos confirmacao do dono)"
            % (dest, expected_remote, branch)}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("plan", "apply", "exceptions-propose"):
        s = sub.add_parser(name)
        s.add_argument("--src", default=".")
        s.add_argument("--dest", default="C:/Projects/orquestragem-publico")
        s.add_argument("--commit", default="HEAD")
        s.add_argument("--allowlist")
        s.add_argument("--expected-remote", default="")
        if name == "apply":
            s.add_argument("--message", required=True)
            s.add_argument("--confirm-allowlist-digest", required=True)
            s.add_argument("--confirm-commit", required=True)
            s.add_argument("--author-name", default=DEFAULT_AUTHOR[0])
            s.add_argument("--author-email", default=DEFAULT_AUTHOR[1])
    a = ap.parse_args(argv)
    try:
        al = load_allowlist(a.allowlist)
        if a.cmd == "plan":
            p = plan(a.src, a.dest, a.commit, al)
            p.pop("_blobs")
            p["allowlist"] = {"path": al["path"], "allow": al["allow"], "deny": al["deny"],
                              "scan_exceptions": list(al["scan_exceptions"].values())}
            print(json.dumps(p, indent=2, ensure_ascii=False))
            return 2 if p["blocked"] else 0
        if a.cmd == "exceptions-propose":
            print(json.dumps({"scan_exceptions": propose_exceptions(a.src, a.dest, a.commit, al)},
                             indent=2, ensure_ascii=False))
            return 0
        r = apply(a.src, a.dest, a.commit, al, a.message, a.expected_remote,
                  a.confirm_allowlist_digest, a.confirm_commit,
                  (a.author_name, a.author_email))
        print(json.dumps(r, indent=2, ensure_ascii=False))
        return 0
    except PublishError as exc:
        print("ERRO: %s" % exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

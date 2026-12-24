"""Painel local. Execute python -I -B painel_local.py [--abrir]."""

import http.client
import csv
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import socket
import threading
import urllib.parse
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from time import monotonic
import webbrowser


class ExclusiveHTTPServer(ThreadingHTTPServer):
    """Windows must not let a second panel share an already bound address."""
    allow_reuse_address = os.name != 'nt'

    def server_bind(self):
        if os.name == 'nt':
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
from github_login import get_login_status, handle_login
import controle
import contract_runtime
import fabrica_status
import painel_acoes
import peer_identity
import auto_dispatch
import saude
from contracts import ContractError

HOST, PORT = "127.0.0.1", 8765
ADDRESS = f"{HOST}:{PORT}"
ORIGIN = f"http://{ADDRESS}"
REPO = "ludvichakthiago/orquestragem"
GH = shutil.which("gh")
ORCA = os.environ.get("ORCA_CLI_COMMAND") or shutil.which("orca")
if not ORCA and os.environ.get("LOCALAPPDATA"):
    bundled = Path(os.environ["LOCALAPPDATA"]) / "Programs/orca/resources/bin/orca.exe"
    if bundled.is_file():
        ORCA = str(bundled)
NVIDIA = shutil.which("nvidia-smi")
WORKERS = ThreadPoolExecutor(max_workers=6)
AGENT_ID = re.compile(r"[A-Za-z0-9._ -]{1,64}")
BEARER = re.compile(r"Bearer ([A-Za-z0-9_-]{16,256})")


def peer_check_enabled():
    """ORQUESTRAGEM_PEER_CHECK=1 turns on the caller identity check (default off: nothing changes)."""
    return os.environ.get("ORQUESTRAGEM_PEER_CHECK") == "1"


# Remote read-only mode (docs/painel-remoto-tailscale.md). `tailscale serve` proxies the tailnet HTTPS
# name to 127.0.0.1:8765 keeping Host. A remote Host never becomes the owner: no cookie, no POST.
REMOTE_FILE = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "hermes/state/orquestragem/painel-remoto.json"
HOSTNAME = re.compile(r"(?=.{4,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?")
TAILNET_LOGIN = re.compile(r"[^\s,;]{1,254}")
# Serve removes client copies of these and fills them for tailnet users (none for tagged devices).
TAILSCALE_HEADERS = ("Tailscale-User-Login", "Tailscale-User-Name", "Tailscale-User-Profile-Pic",
                     "Tailscale-App-Capabilities")
FORWARD_HEADERS = ("X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "Forwarded")
REMOTE_PAGES = ("/", "/dashboard.html")
REMOTE_READS = ("/api/health", "/api/status", "/api/overview", "/api/fabrica", "/api/fabrica/tarefa")


def remote_config():
    """(allowed hosts, required tailnet login or None). Env wins over the file; invalid = empty."""
    hosts, login = os.environ.get("ORQUESTRAGEM_REMOTE_HOSTS"), os.environ.get("ORQUESTRAGEM_REMOTE_LOGIN")
    if hosts is None:
        try:
            data = json.loads(REMOTE_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        data = data if isinstance(data, dict) else {}
        hosts = data.get("hosts") if isinstance(data.get("hosts"), list) else []
        if login is None and isinstance(data.get("owner_login"), str):
            login = data["owner_login"]
    else:
        hosts = hosts.split(",")
    allowed = frozenset(h.strip().casefold() for h in hosts
                        if isinstance(h, str) and HOSTNAME.fullmatch(h.strip().casefold())
                        and not h.strip().casefold().endswith("localhost"))
    login = login.strip() if isinstance(login, str) and TAILNET_LOGIN.fullmatch(login.strip()) else None
    return allowed, login



def command(program, *args):
    """Never forward stderr, environment, or raw command output to the client."""
    if not program:
        return ""
    try:
        result = subprocess.run(
            [program, *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=6, encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            env={**os.environ, "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1",
                 "GH_HOST": "github.com", "GH_PAGER": "cat"},
        )
        return result.stdout.strip() if result.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""



def github():
    login = command(GH, "api", "user", "--jq", ".login")
    if not re.fullmatch(r"[a-zA-Z0-9-]{1,39}", login):
        return {"login": None, "repo": None, "permission": None}
    try:
        info = json.loads(command(GH, "repo", "view", REPO,
                                 "--json", "nameWithOwner,viewerPermission"))
        permission = info.get("viewerPermission")
        if info.get("nameWithOwner") == REPO and permission in {
                "READ", "TRIAGE", "WRITE", "MAINTAIN", "ADMIN"}:
            return {"login": login, "repo": REPO, "permission": permission}
    except (ValueError, AttributeError):
        pass
    return {"login": login, "repo": None, "permission": None}



def ollama():
    conn = http.client.HTTPConnection(HOST, 11434, timeout=2)
    try:
        conn.request("GET", "/api/ps")
        response = conn.getresponse()
        if response.status == 200:
            models = []
            for model in json.loads(response.read(1024 * 1024))["models"]:
                name = model["name"]
                if not re.fullmatch(r"[a-zA-Z0-9_.:/-]{1,128}", name):
                    continue
                models.append({"name": name,
                               "vramMB": round(int(model["size_vram"]) / 1048576),
                               "context": int(model.get("context_length") or 0)})
            return {"online": True, "models": models}
    except (OSError, http.client.HTTPException, KeyError, ValueError, TypeError):
        pass
    finally:
        conn.close()
    return {"online": False, "models": []}



MONITOR_MODELS = ("qwen3.5:9b-hermes-fast", "qwen2.5-coder:14b", "gemma4:12b-worker-local",
                  "qwen3.5:4b-worker-local")
# One CIM query per cycle answers every process question: the VRAM monitor, the Hermes gateway
# (python ... hermes_cli.main gateway run, or hermes.exe gateway run) and hermes.exe itself.
# Never call `hermes gateway status`: it is slow (~5 s) and tries to restart gateways.
PROCESS_QUERY = (
    "$p=@(Get-CimInstance Win32_Process -Filter \"Name='powershell.exe' OR Name='python.exe' "
    "OR Name='pythonw.exe' OR Name='hermes.exe'\");"
    "$v=@($p|Where-Object{$_.Name -eq 'powershell.exe' -and $_.ProcessId -ne $PID -and "
    "$_.CommandLine -match 'hermes-vram\\.ps1'}).Count;"
    "$g=@($p|Where-Object{$_.CommandLine -match 'gateway\\s+run' -and ($_.Name -eq 'hermes.exe' -or "
    "$_.CommandLine -match 'hermes_cli\\.main')}).Count;"
    "$h=@($p|Where-Object{$_.Name -eq 'hermes.exe'}).Count;"
    "\"$v $g $h\"")


def processes():
    """Counts of VRAM monitor, gateway and hermes.exe processes; None when CIM is unavailable."""
    try:
        raw = subprocess.check_output(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", PROCESS_QUERY],
            stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).decode("ascii", "ignore").split()
        vram, gateway, exe = (int(part) for part in raw)
        return {"vram": vram, "gateway": gateway, "hermesExe": exe}
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def startup_task():
    """Scheduled task state plus the installed Coder bridge files (both change rarely)."""
    result = {"task": "unknown", "coderBridge": False}
    try:
        raw = subprocess.check_output(
            ["schtasks.exe", "/Query", "/TN", "HermesOrcaVRAM", "/FO", "CSV", "/NH"],
            stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        row = next(csv.reader([raw.decode("utf-8-sig", "replace")]))
        if len(row) >= 3:
            state = row[2].strip().casefold()
            result["task"] = "ready" if state in {"ready", "pronto"} else (
                "running" if state in {"running", "em execução"} else "unknown")
    except (OSError, subprocess.SubprocessError, ValueError, StopIteration):
        pass
    local = Path(os.environ.get("LOCALAPPDATA", ""))
    installed = local / "hermes/skills/devops/orca-gestor/scripts/programador.py"
    gateway_source = local / "hermes/hermes-agent/gateway/run_turn_runner.py"
    try:
        route_applied = gateway_source.is_file() and "Orca: the 32K Coder is a worker" in gateway_source.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        route_applied = False
    result["coderBridge"] = installed.is_file() and route_applied
    return result


def compose_monitor(task, procs, models, memory):
    """Monitor card from already collected probes; no subprocess here."""
    result = {"task": task.get("task", "unknown"), "running": False, "model": None,
              "gateway": "unknown", "coderBridge": False, "coderReady": False, "coderFreeMB": None,
              "source": "Windows task scheduler + Ollama loopback"}
    if procs is not None:
        result["running"] = procs["vram"] == 1
        result["gateway"] = "running" if procs["gateway"] > 0 else "stopped"
    result["task"] = "running" if result["running"] else result["task"]
    if models.get("online"):
        names = {m.get("name") for m in models.get("models", []) if isinstance(m, dict)}
        result["model"] = next((name for name in MONITOR_MODELS if name in names), None)
        if memory:
            result["coderFreeMB"] = max(0, memory["totalMB"] - memory["usedMB"])
            result["coderReady"] = "qwen2.5-coder:14b" in names or result["coderFreeMB"] >= 11100
        result["coderBridge"] = bool(task.get("coderBridge"))
    return result


def monitor_status():
    """Startup task, managed model and gateway state without exposing process data."""
    return compose_monitor(startup_task(), processes(), ollama(), gpu())



def gpu():
    output = command(NVIDIA, "--query-gpu=memory.used,memory.total,name",
                     "--format=csv,noheader,nounits")
    try:
        raw_used, raw_total, name = output.splitlines()[0].split(",", 2)
        used, total = int(raw_used), int(raw_total)
        if 0 <= used <= total and total:
            return {"usedMB": used, "totalMB": total,
                    "name": name.strip().removeprefix("NVIDIA GeForce ")[:50]}
    except (IndexError, ValueError):
        pass
    return None



def orca():
    output = command(ORCA, "agent", "list", "--environment", "local", "--json")
    # agent list includes messages and titles. Return only known providers and states.
    names = {"codex", "claude", "hermes", "copilot", "github-copilot", "opencode",
             "opencode2", "antigravity", "gemini", "cursor"}
    states = {"working", "queued", "waiting", "blocked", "failed", "done", "idle", "error"}
    agents = {}
    try:
        rows = json.loads(output)["result"]["agents"]
        for row in sorted(rows, key=lambda item: item.get("updatedAt") or 0, reverse=True):
            name, state = row.get("agent"), row.get("state")
            if name in names and (name not in agents or state == "working"):
                agents[name] = state if state in states else "unknown"
        return {"online": True, "agents": [
            {"name": name, "state": state} for name, state in agents.items()
        ]}
    except (ValueError, KeyError, TypeError, AttributeError):
        return {"online": False, "agents": []}



def hermes(procs=None):
    """Online when hermes.exe runs or the gateway runs as python ... hermes_cli.main gateway run."""
    procs = processes() if procs is None else procs
    return {"online": bool(procs) and (procs["hermesExe"] > 0 or procs["gateway"] > 0)}


class Snapshot:
    """Stale-while-revalidate cache: each probe has its own TTL and refreshes in the background.

    A request never waits for a refresh, except the very first reading of a probe and a GitHub
    re-read after the login flow changed. "ages" tells the client how old each reading is (s).
    """
    PROBES = {"github": (github, 60), "ollama": (ollama, 5), "gpu": (gpu, 5), "orca": (orca, 30),
              "processes": (processes, 20), "task": (startup_task, 60)}

    def __init__(self, probes=None):
        self.lock = threading.Lock()
        self.probes = dict(probes or self.PROBES)
        self.values = {}     # name -> (stamp, value)
        self.running = {}    # name -> Future
        self.last_flow = None

    def _run(self, name):
        try:
            value = self.probes[name][0]()
        except Exception:
            value = None
        with self.lock:
            self.values[name] = (monotonic(), value)
            self.running.pop(name, None)
        return value

    def refresh(self, wait=()):
        """Start every stale probe in the background; block only on names in `wait`."""
        with self.lock:
            now, waiting = monotonic(), []
            for name, (_, ttl) in self.probes.items():
                stamp = self.values.get(name, (None,))[0]
                fresh = stamp is not None and now - stamp < ttl
                if not fresh and name not in self.running:
                    self.running[name] = WORKERS.submit(self._run, name)
                if name in self.running and (stamp is None or name in wait):
                    waiting.append(self.running[name])
        for future in waiting:
            future.result()

    def read(self):
        flow = get_login_status()
        wait = ()
        with self.lock:
            if flow.get("state") != self.last_flow and flow.get("state") != "pending":
                self.values.pop("github", None)
                wait = ("github",)
            self.last_flow = flow.get("state")
        self.refresh(wait)
        with self.lock:
            now = monotonic()
            got = {name: value for name, (_, value) in self.values.items()}
            ages = {name: round(now - stamp, 1) for name, (stamp, _) in self.values.items()}
        models = got.get("ollama") or {"online": False, "models": []}
        memory = got.get("gpu")
        procs = got.get("processes")
        return {"github": got.get("github") or {"login": None, "repo": None, "permission": None},
                "ollama": models, "gpu": memory,
                "orca": got.get("orca") or {"online": False, "agents": []},
                "hermes": hermes(procs) if procs is not None else {"online": False},
                "monitor_status": compose_monitor(got.get("task") or {}, procs, models, memory),
                "ages": ages, "loginFlow": get_login_status()}


SNAPSHOT = Snapshot()



class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "default-src 'none'; "
                         "script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                         "img-src 'self' data:; connect-src 'self'; "
                         "frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        super().end_headers()

    def respond(self, body, content_type, status, extra=()):
        self.send_response(status)
        for name, value in extra:
            self.send_header(name, value)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, payload, status=200):
        self.respond(json.dumps(payload).encode(), "application/json; charset=utf-8", status)

    def send_fabrica(self):
        """Read-only factory snapshot; the project is resolved server-side from a known name."""
        query = urllib.parse.parse_qs(self.path.partition("?")[2])
        name = (query.get("project") or [ROOT.name])[0]
        try:
            folder = controle.projects().get(name)
            if not folder:
                return self.send_json({"error": "Projeto inválido."}, 400)
            project_id = str(uuid.uuid5(uuid.NAMESPACE_URL, str(folder.resolve()).casefold()))
            self.send_json(fabrica_status.snapshot(contract_runtime.store(controle.BOOK), project_id))
        except Exception:
            self.send_json({"error": "Fábrica indisponível."}, 503)

    def send_fabrica_task(self):
        """Read-only task detail (gate reasons, evidence, attempts); same local guard as /api/fabrica."""
        query = urllib.parse.parse_qs(self.path.partition("?")[2])
        try:
            self.send_json(painel_acoes.detail((query.get("project") or [ROOT.name])[0],
                                               (query.get("task") or [""])[0]))
        except ContractError:
            self.send_json({"error": "Fábrica indisponível."}, 503)
        except ValueError as exc:
            self.send_json({"error": str(exc) if str(exc) in ("Projeto inválido.", "Tarefa inválida.")
                            else "Dados inválidos."}, 400)
        except Exception:
            self.send_json({"error": "Fábrica indisponível."}, 503)

    def owner_action(self):
        """Owner-only writes: local guard + X-Painel + JSON, then Windows Hello (painel_acoes)."""
        if (not self.local_request(post=True) or self.headers.get_all("X-Painel") != ["1"]
                or "Transfer-Encoding" in self.headers or len(self.headers.get_all("Content-Length", [])) != 1
                or self.headers.get_content_type() != "application/json"):
            return self.send_json({"error": "Origem ou cabeçalho inválido."}, 403)
        try:
            self.connection.settimeout(190)  # the Windows Hello prompt waits for the owner
            n = int(self.headers["Content-Length"])
            if not 0 < n <= 2000:
                return self.send_json({"error": "Tamanho não permitido."}, 413)
            payload = self.rfile.read(n)
            if len(payload) != n:
                raise ValueError()
            token = painel_acoes.session_token(self.headers.get_all("Cookie", []))
            if token is None:
                return self.send_json({"error": painel_acoes.MESSAGES["session"]}, 403)
            return self.send_json(painel_acoes.post(self.path, json.loads(payload), token))
        except ContractError as exc:
            return self.send_json({"error": "motor: " + str(exc)[:300]}, 409)
        except ValueError as exc:
            msg = str(exc) if type(exc) is ValueError and str(exc).startswith(
                ("Projeto ", "Tarefa ", "Operação ", "Aguarde", "Confirmação ", "Windows Hello", "Muitos ", "Dados ", "Sessão ")) else "Dados inválidos."
            return self.send_json({"error": msg}, 400)
        except Exception:
            return self.send_json({"error": "Fábrica indisponível."}, 503)

    def principal(self):
        """'owner' when the peer process runs under the panel's Windows account, else 'other'.

        One TCP connection has one peer, so the answer is cached per connection. Fail closed."""
        if getattr(self, "_principal", None) is None:
            try:
                self._principal = "owner" if peer_identity.is_owner(self.connection) else "other"
            except Exception:
                self._principal = "other"
        return self._principal

    def agent_credentials(self):
        """(agent_id, token) from X-Orq-Agente + Authorization: Bearer; False if malformed; None if absent."""
        names, auth = self.headers.get_all("X-Orq-Agente", []), self.headers.get_all("Authorization", [])
        if not names and not auth:
            return None
        match = BEARER.fullmatch(auth[0]) if len(auth) == 1 else None
        if len(names) != 1 or not AGENT_ID.fullmatch(names[0]) or not match:
            return False
        return names[0], match.group(1)

    def agent_action(self, credentials):
        """Remote agent API: only /api/control, authenticated by the registry, matrix in controle."""
        if (not credentials or self.path != "/api/control" or not self.local_request(post=True)
                or self.headers.get_all("X-Painel") != ["1"] or "Transfer-Encoding" in self.headers
                or len(self.headers.get_all("Content-Length", [])) != 1
                or self.headers.get_content_type() != "application/json"):
            return self.send_json({"error": "forbidden"}, 403)
        try:
            self.connection.settimeout(190)
            n = int(self.headers["Content-Length"])
            if not 0 < n <= 18000:
                return self.send_json({"error": "Tamanho não permitido."}, 413)
            payload = self.rfile.read(n)
            if len(payload) != n:
                raise ValueError()
            req = json.loads(payload)
            if not isinstance(req, dict):
                raise ValueError()
            return self.send_json(controle.agent_control(req, *credentials))
        except controle.AgentRefused as exc:
            return self.send_json({"error": str(exc)}, 403)
        except ContractError as exc:
            return self.send_json({"error": "motor: " + str(exc)[:300]}, 400)
        except ValueError as exc:
            msg = str(exc) if type(exc) is ValueError and str(exc).startswith(
                ("Projeto ", "Tarefa ", "Tentativa ", "Campo ", "Operação ", "Aguarde ", "Já há ")) else "Dados inválidos."
            return self.send_json({"error": msg}, 400)
        except Exception:
            return self.send_json({"error": "Serviço local indisponível."}, 503)

    def local_request(self, post=False):
        origins = self.headers.get_all("Origin", [])
        return (self.headers.get_all("Host") == [ADDRESS]
                and (origins == [ORIGIN] or (not post and not origins))
                and self.headers.get("Sec-Fetch-Site") in (None, "none", "same-origin"))

    def remote_kind(self):
        """None: not remote, the local rules apply unchanged. 'deny': remote or proxied but not allowed.
        'read': allowed remote host, read-only. Never returns anything that grants owner rights."""
        identity = any(name in self.headers for name in TAILSCALE_HEADERS)
        hosts_seen = self.headers.get_all("Host", [])
        if hosts_seen == [ADDRESS] and not identity:
            # With remote mode on, a proxied request claiming the local Host is not the owner either.
            if any(name in self.headers for name in FORWARD_HEADERS) and remote_config()[0]:
                return "deny"
            return None
        if identity and not hosts_seen:
            return "deny"
        allowed, login = remote_config()
        host = hosts_seen[0].casefold().removesuffix(":443") if len(hosts_seen) == 1 else ""
        if host not in allowed:
            # Unknown Host without Tailscale headers: the local guard refuses it as before.
            return "deny" if identity else None
        users = self.headers.get_all("Tailscale-User-Login", [])
        origins = self.headers.get_all("Origin", [])
        if ((login and (len(users) != 1 or users[0].casefold() != login.casefold()))
                or origins not in ([], ["https://" + host])
                or self.headers.get("Sec-Fetch-Site") not in (None, "none", "same-origin")):
            return "deny"
        if peer_check_enabled():
            try:
                if not peer_identity.is_tailscaled(self.connection):
                    return "deny"
            except Exception:
                return "deny"
        return "read"

    def remote_get(self):
        """Read-only view for an allowed remote host: page without session cookie and read endpoints."""
        path = self.path.split("?", 1)[0]
        if self.path in REMOTE_PAGES:
            page = (ROOT / "dashboard.html").read_bytes().replace(b"<html ", b'<html data-remoto="1" ', 1)
            return self.respond(page, "text/html; charset=utf-8", 200)
        if path not in REMOTE_READS:
            return self.send_json({"error": "Somente leitura (remoto)."}, 403 if path.startswith("/api/") else 404)
        if path == "/api/health":
            return self.send_json(saude.snapshot())
        if path == "/api/status":
            try:
                status = SNAPSHOT.read()
            except Exception:
                return self.send_json({"error": "Status indisponível."}, 503)
            # The GitHub device flow (code, link) belongs to the PC; the remote view never sees it.
            return self.send_json(dict(status, loginFlow={}, remote=True))
        if path == "/api/overview":
            try:
                full = controle.overview()
                return self.send_json({key: full.get(key) for key in ("metrics", "usage", "projects", "installed")})
            except Exception:
                return self.send_json({"error": "Serviço local indisponível."}, 503)
        if path == "/api/fabrica":
            return self.send_fabrica()
        return self.send_fabrica_task()

    def do_GET(self):
        kind = self.remote_kind()
        if kind == "deny":
            return self.send_json({"error": "forbidden"}, 403)
        if kind == "read":
            return self.remote_get()
        if peer_check_enabled() and self.principal() != "owner":
            # Another account or unknown peer: health only. No page, no session cookie, no status.
            if self.path == "/api/health" and self.local_request():
                return self.send_json(saude.snapshot())
            return self.send_json({"error": "forbidden"}, 403)
        navigation = (self.path in ("/", "/dashboard.html")
                      and self.headers.get_all("Host") == [ADDRESS]
                      and self.headers.get("Sec-Fetch-Mode") == "navigate"
                      and self.headers.get("Sec-Fetch-Dest") == "document")
        if not self.local_request() and not navigation:
            self.send_json({"error": "forbidden"}, 403)
        elif self.path in ("/", "/dashboard.html"):
            # A document navigation opens a page session for owner decisions (painel_acoes).
            extra = []
            if navigation:
                current = painel_acoes.session_token(self.headers.get_all("Cookie", []))
                token, new = painel_acoes.PROOF.mint(None if current is painel_acoes.DUPLICATE else current)
                extra.append(("Set-Cookie", painel_acoes.legacy_cookie_clear()))
                if new:
                    extra.append(("Set-Cookie", painel_acoes.cookie_header(token)))
            self.respond((ROOT / "dashboard.html").read_bytes(), "text/html; charset=utf-8", 200, extra)
        elif self.path == "/api/health":
            self.send_json(saude.snapshot())
        elif self.path == "/api/status":
            try:
                self.send_json(SNAPSHOT.read())
            except Exception:
                self.send_json({"error": "Status indisponível."}, 503)
        elif self.path.split("?", 1)[0] == "/api/fabrica":
            self.send_fabrica()
        elif self.path.split("?", 1)[0] == "/api/fabrica/tarefa":
            self.send_fabrica_task()
        else:
            self.send_json({"error": "not_found"}, 404)

    def do_POST(self):
        if self.remote_kind() is not None:
            # Remote is read-only: no owner action, control, vision, login or agent API.
            return self.send_json({"error": "Somente leitura (remoto)."}, 403)
        if peer_check_enabled():
            credentials = self.agent_credentials()
            if credentials is not None or self.principal() != "owner":
                return self.agent_action(credentials)
        if self.path in painel_acoes.POST_PATHS:
            return self.owner_action()
        if self.path in ("/api/control", "/api/vision"):
            if (not self.local_request(post=True) or self.headers.get_all("X-Painel") != ["1"]
                    or "Transfer-Encoding" in self.headers or len(self.headers.get_all("Content-Length", [])) != 1):
                return self.send_json({"error":"Origem ou cabeçalho inválido."},403)
            image = self.path == "/api/vision"
            try:
                self.connection.settimeout(190)
                n = int(self.headers["Content-Length"])
                if not 0 < n <= (12582912 if image else 18000):
                    return self.send_json({"error":"Tamanho não permitido."},413)
                payload=self.rfile.read(n)
                if len(payload)!=n:
                    raise ValueError()
                if image:
                    if self.headers.get_content_type() not in ("image/jpeg","image/png","image/webp"):
                        raise ValueError()
                    return self.send_json(controle.vision(payload))
                if self.headers.get_content_type() != "application/json":
                    raise ValueError()
                req=json.loads(payload)
                if not isinstance(req,dict):
                    raise ValueError()
                if req.get("action") == "overview":
                    return self.send_json(controle.overview())
                return self.send_json(controle.control(req))
            except ContractError as exc:
                # Engine refusals are fixed technical texts; agents need them to decide (retry, repair, escalate).
                return self.send_json({"error":"motor: "+str(exc)[:300]},400)
            except ValueError as exc:
                msg=str(exc) if type(exc) is ValueError and str(exc).startswith(("Projeto ", "Arquivo ", "Conteúdo ", "Mensagem ", "Aguarde ", "Imagem ", "Perfil ", "Altere ", "Configuração ", "Outra imagem", "Já há ", "Comando local", "Operação ", "Ollama ")) else "Dados inválidos."
                return self.send_json({"error":msg},400)
            except Exception:
                return self.send_json({"error":"Serviço local indisponível. Confira o Orca, Git e Ollama."},503)

        if (not self.local_request(post=True)
                or self.headers.get_all("X-Painel") != ["1"]
                or self.headers.get_all("Content-Length", ["0"]) != ["0"]
                or "Transfer-Encoding" in self.headers):
            self.send_json({"error": "forbidden"}, 403)
        elif self.path == "/api/github/login":
            handle_login(self)
        else:
            self.send_json({"error": "not_found"}, 404)


def already_running():
    conn = http.client.HTTPConnection(HOST, PORT, timeout=2)
    try:
        conn.request("GET", "/")
        res = conn.getresponse()
        expected = (ROOT / "dashboard.html").read_bytes()
        return res.status == 200 and res.read(len(expected) + 1) == expected
    except (OSError, http.client.HTTPException):
        return False
    finally:
        conn.close()


if __name__ == "__main__":
    if "--abrir" in sys.argv and already_running():
        webbrowser.open(ORIGIN + "/")
        sys.exit(0)
    try:
        with ExclusiveHTTPServer((HOST, PORT), Handler) as server:
            metricas = controle.metricas
            metricas._cpu()
            WORKERS.submit(SNAPSHOT.refresh)  # warm the probes before the first poll
            auto_dispatch.start_sweeper()  # varredor do despacho automatico da dependente liberada
            print(f"Painel em {ORIGIN}/  |  Ctrl+C encerra o servidor.", flush=True)
            if "--abrir" in sys.argv:
                webbrowser.open(ORIGIN + "/")
            server.serve_forever()
    except KeyboardInterrupt:
        pass

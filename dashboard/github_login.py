"""GitHub CLI device login for the loopback-only Orquestragem server."""

import atexit
import os
import re
import shutil
import subprocess
import threading


_lock = threading.Lock()
_status = {"state": "idle", "code": None, "message": None}
_active = None
_code_line = re.compile(r"\bone-time code:\s*([A-Z0-9]{4}-[A-Z0-9]{4})\s*$")


def get_login_status():
    with _lock:
        return _status.copy()


def _stop(process):
    if process.poll() is None:
        try:
            process.kill()
        except OSError:
            pass


@atexit.register
def _shutdown():
    with _lock:
        if _active is not None:
            _stop(_active)


def _login():
    global _active
    process = timer = None
    outcome = "error"
    message = "Não foi possível iniciar o GitHub CLI. Verifique a instalação de gh."
    try:
        gh = shutil.which("gh")
        if not gh:
            return
        env = os.environ.copy()
        if env.get("GH_TOKEN") or env.get("GITHUB_TOKEN"):
            message = "Uma credencial de ambiente controla o GitHub CLI. O login web não pode substituí-la."
            return
        env.update(NO_COLOR="1", GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1")
        env.pop("GH_DEBUG", None)
        process = subprocess.Popen(
            [gh, "auth", "login", "--hostname", "github.com", "--web",
             "--clipboard=false", "--skip-ssh-key"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        with _lock:
            _active = process
        timer = threading.Timer(900, _stop, args=(process,))
        timer.daemon = True
        timer.start()
        message = "Autorização não concluída ou expirada. Verifique a conexão e tente novamente."
        # Only the device *user* code may leave the process, never the CLI output.
        with process.stdout as lines:
            for line in lines:
                found = _code_line.search(line)
                if found:
                    with _lock:
                        _status.update(code=found.group(1), message="Confirme o código em github.com/login/device.")
        if process.wait() == 0:
            outcome = "success"
            message = "Login do GitHub CLI concluído."
    except (OSError, subprocess.SubprocessError, RuntimeError):
        pass
    finally:
        if timer is not None:
            timer.cancel()
        if process is not None:
            _stop(process)
        with _lock:
            _active = None
            _status.update(state=outcome, code=None, message=message)


def handle_login(handler):
    """Called only after the server verifies method, path, host, origin and CSRF header."""
    with _lock:
        if _status["state"] == "pending":
            status = 409
        else:
            _status.update(state="pending", code=None, message="Solicitando código ao GitHub…")
            try:
                threading.Thread(target=_login, daemon=True).start()
                status = 202
            except RuntimeError:
                _status.update(state="error", message="Não foi possível iniciar o login.")
                status = 503
        payload = _status.copy()
    handler.send_json(payload, status=status)

"""Local telemetry. No model loads, WSL launches, account IDs or network calls."""
import configparser
import csv
import ctypes
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading


def _under(variable, suffix):
    root = os.environ.get(variable)
    return Path(root) / suffix if root else None


_POLICY = _under("LOCALAPPDATA", "hermes/tools/gestor-vram/preload.json")
_USAGE = _under("APPDATA", "orca/orca-usage-readings.json")
_WSL_CONFIG = Path.home() / ".wslconfig"
_MODES = ("manager", "both", "demand")
_PROVIDERS = {"codex", "copilot", "claude", "antigravity", "gemini", "opencode"}
_KINDS = {"chat", "completions", "session", "weekly"}
_cpu_lock = threading.Lock()
_last_times = None


def _json_file(path, limit):
    if path:
        try:
            with path.open("rb") as file:
                raw = file.read(limit + 1)
            if len(raw) <= limit:
                value = json.loads(raw.decode("utf-8-sig"))
                if isinstance(value, dict):
                    return value
        except (OSError, ValueError, RecursionError):
            pass
    return {}


def _mode():
    if not _POLICY or not _POLICY.with_name("hermes-vram.ps1").is_file():
        return None
    if not _POLICY.exists():
        return "manager"
    value = _json_file(_POLICY, 4096).get("mode")
    return value if value in _MODES else None


def set_mode(mode):
    """Atomic change of the installed monitor's policy. No direct Ollama calls."""
    if mode not in _MODES or not _POLICY or not _POLICY.with_name("hermes-vram.ps1").is_file():
        return False
    temp = None
    try:
        with tempfile.NamedTemporaryFile("w", dir=_POLICY.parent, delete=False, encoding="ascii") as file:
            temp = Path(file.name)
            json.dump({"mode": mode}, file)
        os.replace(temp, _POLICY)
        return True
    except OSError:
        if temp:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass
        return False


def _quotas():
    # The second field is the provider. Every other part may identify an account.
    # Never copy key names or other properties into a dashboard response.
    series = _json_file(_USAGE, 8 * 1024 * 1024).get("series")
    if not isinstance(series, dict):
        return []
    result = []
    for key, group in series.items():
        fields = key.split("|")
        if len(fields) != 4 or fields[1] not in _PROVIDERS or not isinstance(group, dict):
            continue
        window, points = group.get("windowMinutes"), group.get("points")
        if type(window) is not int or not 0 < window <= 525600 or not isinstance(points, list):
            continue
        for point in reversed(points):
            if not isinstance(point, list) or len(point) != 3:
                continue
            at, percent, reset = point
            if type(at) is not int or not 0 < at < 10**10:
                continue
            if type(percent) not in (int, float) or not 0 <= percent <= 100:
                continue
            if reset is not None and (type(reset) is not int or not 0 <= reset < 10**10):
                continue
            kind = fields[3].lower()
            result.append(dict(provider=fields[1], kind=kind if kind in _KINDS else None,
                               window=window, percent=percent, at=at, reset=reset))
            break
    return sorted(result, key=lambda row: (-row["at"], row["provider"], row["window"]))


def _run(executable, *args):
    program = shutil.which(executable)
    if not program:
        return ""
    try:
        return subprocess.check_output(
            [program, *args], timeout=2, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
        ).decode("ascii", errors="ignore").strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _gpu():
    raw = _run("nvidia-smi", "--query-gpu=utilization.gpu", "--format=csv,noheader,nounits")
    first = raw.partition("\n")[0].strip()
    return int(first) if re.fullmatch(r"\d{1,3}", first) and int(first) <= 100 else None


def _wsl():
    """Windows working set of vmmemWSL relative to the configured WSL2 cap."""
    cfg = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=("#", ";"))
    try:
        cfg.read(_WSL_CONFIG, encoding="utf-8-sig")
        cap = re.fullmatch(r"(\d{1,7})\s*(MB|GB)", cfg.get("wsl2", "memory"), re.I)
    except (configparser.Error, OSError, ValueError):
        return None
    if not cap or not int(cap[1]):
        return None
    total = int(cap[1]) * (1024 if cap[2].upper() == "GB" else 1)
    # Query Windows only. Launching the distro just to read /proc would keep it alive.
    output = _run("tasklist", "/FI", "IMAGENAME eq vmmemWSL", "/FO", "CSV", "/NH")
    for row in csv.reader(output.splitlines()):
        if len(row) == 5 and row[0].lower() == "vmmemwsl":
            kib = re.fullmatch(r"([0-9., ]+)\s*K(?:B)?", row[4], re.I)
            if kib:
                digits = re.sub(r"\D", "", kib[1])
                if 0 < len(digits) <= 15:
                    return {"usedMB": round(int(digits) / 1024), "totalMB": total}
    return None


class _Memory(ctypes.Structure):
    _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32),
                ("total", ctypes.c_uint64), ("available", ctypes.c_uint64),
                ("unused", ctypes.c_uint64 * 5)]


def _ram():
    if os.name != "nt":
        return None
    memory = _Memory()
    memory.length = ctypes.sizeof(memory)
    if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(memory)):
        return {"usedMB": round((memory.total - memory.available) / 1048576),
                "totalMB": round(memory.total / 1048576)}
    return None


def _cpu():
    global _last_times
    if os.name != "nt":
        return None
    with _cpu_lock:
        idle, kernel, user = (ctypes.c_uint64() for _ in range(3))
        if not ctypes.windll.kernel32.GetSystemTimes(
                ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
            return None
        # Windows kernel time already includes idle. The first poll primes the delta.
        before = _last_times
        _last_times = (idle.value, kernel.value + user.value)
        if not before or _last_times[1] <= before[1]:
            return None
        elapsed = _last_times[1] - before[1]
        return round(max(0, min(100, 100 * (1 - (idle.value - before[0]) / elapsed))), 1)


def collect():
    return {"cpu": _cpu(), "ram": _ram(), "wsl": _wsl(), "gpu": _gpu(),
            "quotas": _quotas(), "mode": _mode()}

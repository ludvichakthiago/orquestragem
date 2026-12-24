"""Host measurement (GPU via nvidia-smi, RAM via GlobalMemoryStatusEx).

The collector takes no limits or measurements from callers; `run` exists only for tests.
Any failure yields None, never invented zeros.
"""
import ctypes
import os
import shutil
import subprocess
import time

_KNOWN = (r"C:\Windows\System32\nvidia-smi.exe",
          r"C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe")
_ARGS = ["--query-gpu=memory.used,memory.total", "--format=csv,noheader,nounits"]
_TIMEOUT = 5


class _Memory(ctypes.Structure):
    _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32),
                ("total", ctypes.c_uint64), ("available", ctypes.c_uint64),
                ("unused", ctypes.c_uint64 * 5)]


def _exe():
    found = shutil.which("nvidia-smi")
    if found:
        return found
    for path in _KNOWN:
        if os.path.isfile(path):
            return path
    return None


def _default_run(cmd, timeout):
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "PATH", "PROGRAMDATA", "PROGRAMFILES", "SYSTEMDRIVE", "TEMP", "TMP") if k in os.environ}
    done = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                          shell=False, env=env)
    return done.stdout if done.returncode == 0 else None


def _int(text):
    text = text.strip()
    return int(text) if text.isascii() and text.isdigit() else None


def _gpu(run):
    exe = _exe() if run is None else "nvidia-smi"
    if not exe:
        return None
    try:
        out = (run or _default_run)([exe] + _ARGS, _TIMEOUT)
    except Exception:
        return None
    if not isinstance(out, str):
        return None
    lines = [ln for ln in out.splitlines() if ln.strip()]
    if len(lines) < 1:
        return None
    used = total = 0
    for ln in lines:  # several GPUs: sum
        parts = ln.split(",")
        if len(parts) != 2:
            return None
        u, t = _int(parts[0]), _int(parts[1])
        if u is None or t is None or t <= 0 or u > t:
            return None
        used += u
        total += t
    return used, total


def _ram():
    if os.name != "nt":
        return None
    try:
        memory = _Memory()
        memory.length = ctypes.sizeof(memory)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(memory)):
            return None
        total = memory.total // 1048576
        used = (memory.total - memory.available) // 1048576
    except Exception:
        return None
    return (used, total) if total > 0 and 0 <= used <= total else None


def measure(run=None):
    gpu = _gpu(run)
    ram = _ram()
    if gpu is None or ram is None:
        return None
    return {"vram_used_mb": gpu[0], "vram_total_mb": gpu[1],
            "ram_used_mb": ram[0], "ram_total_mb": ram[1],
            "source": "nvidia-smi+GlobalMemoryStatusEx", "measured_at": time.time()}


def _num(value, label):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{label} must be a non-negative integer")
    return value


def external_usage(measured, reservations_usage):
    """Measured host usage minus factory reservations => usage outside the factory."""
    if not isinstance(measured, dict) or not isinstance(reservations_usage, dict):
        raise ValueError("measured and reservations_usage must be dicts")
    m_v = _num(measured.get("vram_used_mb"), "measured.vram_used_mb")
    m_r = _num(measured.get("ram_used_mb"), "measured.ram_used_mb")
    r_v = _num(reservations_usage.get("vram_used_mb"), "vram_used_mb")
    r_r = _num(reservations_usage.get("ram_used_mb"), "ram_used_mb")
    vram, ram = m_v - r_v, m_r - r_r
    clamped = vram < 0 or ram < 0
    out = {"vram_used_mb": max(vram, 0), "ram_used_mb": max(ram, 0), "clamped": clamped}
    for key in ("vram_total_mb", "ram_total_mb"):  # host totals: the real ceiling for capacity
        if measured.get(key) is not None:
            out[key] = _num(measured[key], "measured." + key)
    return out


# ---------------------------------------------------------------- WSL (Ollama inside the VM)

WSL_DISTRO = "Ubuntu-24.04"
_WSL_CONFIG = os.path.join(os.path.expanduser("~"), ".wslconfig")


def _wsl_cap(path=None):
    """memory= of [wsl2] in .wslconfig, in MB; None if absent or unreadable."""
    import configparser
    import re
    cfg = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=("#", ";"))
    try:
        cfg.read(path or _WSL_CONFIG, encoding="utf-8-sig")
        cap = re.fullmatch(r"(\d{1,7})\s*(MB|GB)", cfg.get("wsl2", "memory").strip(), re.I)
    except (configparser.Error, OSError, ValueError):
        return None
    if not cap or not int(cap[1]):
        return None
    return int(cap[1]) * (1024 if cap[2].upper() == "GB" else 1)


def _tasklist(image, run):
    """Working set (MB) of the first process with this image name, or None if not running."""
    import csv
    import re
    try:
        out = run(["tasklist", "/FI", "IMAGENAME eq " + image, "/FO", "CSV", "/NH"], _TIMEOUT)
    except Exception:
        return None
    for row in csv.reader((out or "").splitlines()):
        if len(row) == 5 and row[0].lower() == image.lower():
            digits = re.sub(r"\D", "", row[4])
            return int(digits) // 1024 if 0 < len(digits) <= 15 else 0
    return None


def _mem_available(run):
    """MemAvailable inside the distro, in MB (best-effort)."""
    try:
        out = run(["wsl", "-d", WSL_DISTRO, "--", "grep", "MemAvailable", "/proc/meminfo"], _TIMEOUT)
    except Exception:
        return None
    parts = (out or "").split()
    if len(parts) >= 2 and parts[0] == "MemAvailable:" and parts[1].isascii() and parts[1].isdigit():
        return int(parts[1]) // 1024
    return None


def wsl_ollama(run=None, config=None):
    """VM memory when Ollama is served by WSL (vmmemWSL running, no Windows ollama.exe), else None.

    {'cap_mb': .wslconfig memory, 'vm_used_mb': vmmemWSL working set, 'available_mb': MemAvailable}.
    Each field is best-effort (None when unknown). Never starts the distro: MemAvailable is read
    only when the VM is already running."""
    if run is None and os.name != "nt":
        return None
    run = run or _default_run
    vm_used = _tasklist("vmmemWSL", run)
    if vm_used is None or _tasklist("ollama.exe", run) is not None:
        return None
    return {"cap_mb": _wsl_cap(config), "vm_used_mb": vm_used, "available_mb": _mem_available(run)}

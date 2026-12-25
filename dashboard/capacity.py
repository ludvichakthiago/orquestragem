"""Pure admission check: measured external load + factory reservations vs limits.

measured: {'vram_used_mb': int, 'ram_used_mb': int} used by processes OUTSIDE
the factory (game, Windows), optionally with the host totals 'vram_total_mb' and
'ram_total_mb'. With totals, the host ceiling is the measured total minus the policy reserve
(safety margin); resource_policy.LIMITS then only caps what the factory itself reserves, so a
fixed policy below the real machine no longer hides free memory.
Missing/None/non-dict measurement => conservative refusal.
reservations_usage: result of resource_policy.usage() (needs active list).
reclaimable: {'vram_mb', 'ram_mb'} held by idle Ollama models that Ollama itself evicts when a
new model loads (never the gestor, never a model of an active Attempt).
wsl: {'cap_mb', 'vm_used_mb', 'available_mb'} when the model is served by Ollama inside WSL:
the VM memory is then not external load (it would count the model twice); the model's RAM need
is checked against the VM's free memory instead.
"""
import re

try:
    from . import resource_policy as rp
except ImportError:
    import resource_policy as rp


def _num(value, label):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f'{label} must be a non-negative integer')
    return value


def _active(usage_):
    if not isinstance(usage_, dict):
        raise ValueError('usage must be a dict')
    rows = usage_.get('active', [])
    if not isinstance(rows, (list, tuple)):
        raise ValueError('usage.active must be a list')
    out = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('active entry must be a dict')
        out.append((row.get('model'), _num(row.get('vram_mb'), 'vram_mb'),
                    _num(row.get('ram_mb'), 'ram_mb')))
    return out


def _result(admit, reason, vram=None, ram=None):
    return {'admit': admit, 'reason': reason, 'free_vram_mb': vram, 'free_ram_mb': ram}


def _opt(value, label):
    return None if value is None else _num(value, label)


def _fields(value, label, keys):
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError(label + ' must be a dict')
    return {k: _opt(value.get(k), label + '.' + k) for k in keys}


def host_limits(measured, limits=None):
    """(vram, ram) host ceilings: measured total minus the policy reserve (safety margin).
    The fixed policy value is the fallback only when no total was measured."""
    lim = rp._limits(limits)
    out = []
    for kind in ('vram', 'ram'):
        total = _opt(measured.get(kind + '_total_mb'), 'measured.%s_total_mb' % kind)
        base = total if total is not None else lim[kind + '_mb']
        out.append(max(base - lim[kind + '_reserve_mb'], 0))
    return tuple(out)


def admit_load(measured, reservations_usage, model, *, limits=None, margin_mb=1024,
               reclaimable=None, wsl=None, num_ctx=None):
    """num_ctx: contexto da chamada; o KV cache acima do perfil base entra na VRAM pedida."""
    _num(margin_mb, 'margin_mb')
    if not isinstance(model, str) or not model:
        raise ValueError('model must be a non-empty string')
    if limits is not None:
        if not isinstance(limits, dict):
            raise ValueError('limits must be a dict')
        for key, val in limits.items():
            _num(val, key)
    active = _active(reservations_usage)
    res_vram = _num(reservations_usage.get('vram_used_mb', sum(a[1] for a in active)), 'vram_used_mb')
    res_ram = _num(reservations_usage.get('ram_used_mb', sum(a[2] for a in active)), 'ram_used_mb')
    back = _fields(reclaimable, 'reclaimable', ('vram_mb', 'ram_mb')) or {}
    vm = _fields(wsl, 'wsl', ('cap_mb', 'vm_used_mb', 'available_mb'))
    if not isinstance(measured, dict) or measured.get('vram_used_mb') is None \
            or measured.get('ram_used_mb') is None:
        return _result(False, 'measurement_unavailable')
    ext_vram = _num(measured['vram_used_mb'], 'measured.vram_used_mb')
    ext_ram = _num(measured['ram_used_mb'], 'measured.ram_used_mb')
    host_vram, host_ram = host_limits(measured, limits)
    cap_vram, cap_ram = rp.usable(limits)  # policy: caps only what the factory itself reserves
    back_vram, back_ram = back.get('vram_mb') or 0, back.get('ram_mb') or 0
    if vm is not None:  # model served inside the WSL VM: the VM is not external load
        ext_ram = max(ext_ram - (vm['vm_used_mb'] or 0), 0)
    free_vram = min(host_vram - ext_vram - res_vram - margin_mb + back_vram, cap_vram - res_vram)
    free_ram = min(host_ram - ext_ram - res_ram - margin_mb + (0 if vm else back_ram), cap_ram - res_ram)
    if num_ctx is not None and (type(num_ctx) is not int or num_ctx <= 0):
        raise ValueError('num_ctx must be a positive integer')
    need_vram, need_ram, heavy = rp.profile(model, num_ctx)
    extra = {}
    if vm is not None:
        if vm['available_mb'] is not None:
            vm_free, source = vm['available_mb'], 'MemAvailable'
        elif vm['cap_mb'] is not None and vm['vm_used_mb'] is not None:
            vm_free, source = vm['cap_mb'] - vm['vm_used_mb'], 'cap-vmmem'
        elif vm['cap_mb'] is not None:
            vm_free, source = vm['cap_mb'], 'cap'
        else:
            return _result(False, 'wsl_measurement_unavailable', free_vram, free_ram)
        extra = {'free_wsl_ram_mb': vm_free - margin_mb + back_ram, 'wsl_source': source}

    def result(admit, reason):
        return dict(_result(admit, reason, free_vram, free_ram), **extra)
    if need_vram > 0:
        for name, vram, _ in active:
            if vram > 0 and (heavy or rp.profile(name)[2]):
                return result(False, 'heavy_overlap')
    if need_vram > free_vram:
        return result(False, 'insufficient_vram')
    if vm is not None:
        if free_ram < 0:  # Windows itself is out of room even without the VM
            return result(False, 'insufficient_ram')
        if need_ram > extra['free_wsl_ram_mb']:
            return result(False, 'insufficient_wsl_ram')
    elif need_ram > free_ram:
        return result(False, 'insufficient_ram')
    return result(True, 'ok')


RECLAIM_HORIZON_S = 24 * 3600  # keep_alive beyond this (e.g. -1, pinned) is not treated as evictable


def _expires(text):
    from datetime import datetime
    if not isinstance(text, str) or not text:
        return None
    raw = text.strip().replace('Z', '+00:00')
    raw = re.sub(r'(\.\d{6})\d+', r'\1', raw)  # Ollama sends nanoseconds
    try:
        value = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return value.timestamp() if value.tzinfo else None


def reclaimable(ps_models, usage_, protected=(), now=None, released=()):
    """Memory of idle Ollama models that Ollama itself evicts to load another one.

    ps_models: /api/ps 'models' (name, size, size_vram, expires_at). A model is reclaimable only
    if it is not protected (the gestor), not the model of an active factory reservation, and its
    expires_at is a finite keep_alive (parseable, within RECLAIM_HORIZON_S): a pinned model
    (keep_alive=-1) is never counted. released: models this engine has just asked to unload with
    keep_alive=0 (asynchronous in Ollama): still in /api/ps, they count as reclaimable even when
    protected, as long as no active reservation owns them. Nothing is unloaded here."""
    import time
    if not ps_models:
        return {'vram_mb': 0, 'ram_mb': 0, 'models': []}
    now = time.time() if now is None else now
    active = {a[0] for a in _active(usage_)}
    released = set(released) - active
    owned = active | (set(protected) - released)
    vram = ram = 0
    names = []
    for m in ps_models:
        if not isinstance(m, dict) or m.get('name') in owned:
            continue
        size, size_vram = m.get('size'), m.get('size_vram')
        if not all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in (size, size_vram)):
            continue
        at = _expires(m.get('expires_at'))
        if m.get('name') not in released and (at is None or at - now > RECLAIM_HORIZON_S):
            continue
        vram += size_vram // 1048576
        ram += max(size - size_vram, 0) // 1048576
        names.append(m['name'])
    return {'vram_mb': vram, 'ram_mb': ram, 'models': sorted(names)}


def overlap_report(usage):
    """List active VRAM reservations that overlap a heavy model, or exceed usable VRAM."""
    active = _active(usage)
    found = []
    vram_rows = [a for a in active if a[1] > 0]
    heavy = [a for a in vram_rows if rp.profile(a[0])[2]]
    if heavy:
        first = heavy[0]
        for row in vram_rows:
            if row is not first:
                found.append({'kind': 'heavy_overlap', 'heavy': first[0], 'other': row[0]})
    total = sum(a[1] for a in active)
    if total > rp.usable()[0]:
        found.append({'kind': 'vram_over_usable', 'vram_mb': total})
    return found

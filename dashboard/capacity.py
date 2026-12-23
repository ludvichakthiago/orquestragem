"""Pure admission check: measured external load + factory reservations vs limits.

measured: {'vram_used_mb': int, 'ram_used_mb': int} used by processes OUTSIDE
the factory (game, Windows). Missing/None/non-dict measurement => conservative refusal.
reservations_usage: result of resource_policy.usage() (needs active list).
"""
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


def admit_load(measured, reservations_usage, model, *, limits=None, margin_mb=1024):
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
    if not isinstance(measured, dict) or measured.get('vram_used_mb') is None \
            or measured.get('ram_used_mb') is None:
        return _result(False, 'measurement_unavailable')
    ext_vram = _num(measured['vram_used_mb'], 'measured.vram_used_mb')
    ext_ram = _num(measured['ram_used_mb'], 'measured.ram_used_mb')
    max_vram, max_ram = rp.usable(limits)
    free_vram = max_vram - ext_vram - res_vram - margin_mb
    free_ram = max_ram - ext_ram - res_ram - margin_mb
    need_vram, need_ram, heavy = rp.profile(model)
    if need_vram > 0:
        for name, vram, _ in active:
            if vram > 0 and (heavy or rp.profile(name)[2]):
                return _result(False, 'heavy_overlap', free_vram, free_ram)
    if need_vram > free_vram:
        return _result(False, 'insufficient_vram', free_vram, free_ram)
    if need_ram > free_ram:
        return _result(False, 'insufficient_ram', free_vram, free_ram)
    return _result(True, 'ok', free_vram, free_ram)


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

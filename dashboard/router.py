"""Capability/cost router: pure choice of a local model under the resource policy.

No I/O, no clock. Heavy models run alone; local models never overlap a heavy one;
VRAM/RAM never exceed the usable limits. External fallback needs explicit
authorization and a positive token budget.
"""
try:
    from .resource_policy import MODEL_PROFILES, usable
except ImportError:
    from resource_policy import MODEL_PROFILES, usable

COMPLEXITY = {'low': 1, 'medium': 2, 'high': 3}
EXTERNAL = 'external'
# kind -> ((model, highest complexity it handles)), cheapest first.
CAPABILITIES = {
    'analysis': (('qwen3.5:4b', 1), ('qwen3.5:9b', 2), ('gemma4:12b', 2),
                 ('qwen2.5-coder:14b', 3)),
    'maintenance': (('qwen3.5:4b', 1), ('qwen3.5:9b', 2), ('qwen2.5-coder:14b', 3)),
    'implementation': (('qwen3.5:9b', 1), ('qwen2.5-coder:14b', 2), ('qwen3.8:27b', 3)),
}
# Heavy model is only for implementation at high complexity.
HEAVY_ONLY = {('implementation', 3)}


def _int(value, label, minimum=0):
    if type(value) is not int or value < minimum:
        raise ValueError('%s must be an integer >= %d' % (label, minimum))
    return value


def _validate(task_kind, requirements, usage, limits, external_authorized, budget):
    if type(task_kind) is not str or task_kind not in CAPABILITIES:
        raise ValueError('unknown task_kind')
    if not isinstance(requirements, dict):
        raise ValueError('requirements must be a dict')
    level = requirements.get('complexity', 'medium')
    if type(level) is not str or level not in COMPLEXITY:
        raise ValueError('complexity must be low, medium or high')
    if 'tokens' in requirements:
        _int(requirements['tokens'], 'tokens', 1)
    if not isinstance(usage, dict):
        raise ValueError('usage must be a dict')
    _int(usage.get('vram_used_mb'), 'vram_used_mb')
    _int(usage.get('ram_used_mb'), 'ram_used_mb')
    active = usage.get('active', [])
    if type(active) is not list or not all(isinstance(a, dict) and type(a.get('model')) is str
                                           for a in active):
        raise ValueError('usage.active must be a list of reservations')
    if limits is not None:
        if not isinstance(limits, dict):
            raise ValueError('limits must be a dict')
        for key, val in limits.items():
            _int(val, 'limits.' + str(key), 1)
    if type(external_authorized) is not bool:
        raise ValueError('external_authorized must be a bool')
    if budget is not None:
        _int(budget, 'budget_left_tokens')
    return COMPLEXITY[level], active


def route(task_kind, requirements, *, usage, limits=None, external_authorized=False,
          budget_left_tokens=None):
    level, active = _validate(task_kind, requirements, usage, limits, external_authorized,
                              budget_left_tokens)
    max_vram, max_ram = usable(limits)
    vram_used, ram_used = usage['vram_used_mb'], usage['ram_used_mb']
    local_active = [a for a in active if MODEL_PROFILES.get(a['model'], (0,))[0] > 0]
    heavy_active = any(MODEL_PROFILES.get(a['model'], (0, 0, False))[2] for a in active)

    eligible = []
    for model, top in CAPABILITIES[task_kind]:
        if top < level:
            continue
        heavy = MODEL_PROFILES[model][2]
        if heavy and (task_kind, level) not in HEAVY_ONLY:
            continue
        eligible.append(model)
    # cheapest (least VRAM) first; stable on table order
    eligible.sort(key=lambda m: MODEL_PROFILES[m][0])

    fits = []
    for model in eligible:
        vram, ram, heavy = MODEL_PROFILES[model]
        if heavy_active or (heavy and local_active):
            continue
        if vram_used + vram > max_vram or ram_used + ram > max_ram:
            continue
        fits.append(model)

    need = requirements.get('tokens', 1)
    can_external = (external_authorized and budget_left_tokens is not None and budget_left_tokens > 0
                    and need <= budget_left_tokens)
    if fits:
        chosen = fits[0]
        fallbacks = fits[1:] + ([EXTERNAL] if can_external else [])
        return {'model': chosen, 'external': False, 'fallbacks': fallbacks,
                'reason': 'cheapest eligible model for %s/%d that fits' % (task_kind, level)}
    if can_external:
        return {'model': EXTERNAL, 'external': True, 'fallbacks': [],
                'reason': 'no local model fits; external authorized with budget'}
    return {'decision': 'wait',
            'reason': 'no eligible local model fits current VRAM/RAM/heavy exclusivity'}

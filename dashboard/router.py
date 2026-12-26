"""Capability/cost router: pure choice of a local model under the resource policy.

No I/O, no clock. Heavy models run alone; local models never overlap a heavy one;
VRAM/RAM never exceed the usable limits. External fallback needs explicit
authorization and a positive token budget.

With role= (papel) the choice follows roles.PROFILES: gestor and mechanical dev stay local,
ux/security/non-mechanical dev go to the subscription agent, and the
revisor is an agent of another family than the attempt's author. A forbidden family is never
returned. Every external agent needs external_authorized (an active owner grant, budget.py);
roles.SUBSCRIPTION_FAMILIES skip only the token-budget check, other external families need both.
authorized_providers (providers of the live grants) limits the authorization to grants whose
provider is the chosen agent's family: an 'openai-api' grant never authorizes claude.
"""
try:
    from .resource_policy import MODEL_PROFILES, coder_model, usable
    from . import roles as roles_
except ImportError:
    from resource_policy import MODEL_PROFILES, coder_model, usable
    import roles as roles_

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


def _fits(model, usage, active, limits):
    max_vram, max_ram = usable(limits)
    vram, ram, heavy = MODEL_PROFILES[model]
    local_active = [a for a in active if MODEL_PROFILES.get(a['model'], (0,))[0] > 0]
    heavy_active = any(MODEL_PROFILES.get(a['model'], (0, 0, False))[2] for a in active)
    if heavy_active or (heavy and local_active):
        return False
    return (usage['vram_used_mb'] + vram <= max_vram and usage['ram_used_mb'] + ram <= max_ram)


def _agent(role, agent, need, external_authorized, budget, providers=None, executor_only=False):
    family = roles_.AGENT_FAMILY[agent]
    available = roles_.AVAILABLE_FAMILIES | (roles_.EXECUTOR_ONLY_FAMILIES if executor_only else frozenset())
    if family in roles_.PROFILES[role]['forbidden'] or family not in available:
        return {'decision': 'wait', 'role': role, 'reason': 'agent %s unavailable for role %s' % (agent, role)}
    # providers (from live owner grants) narrows the authorization to grants for this very family.
    if not external_authorized or (providers is not None and family not in providers):
        return {'decision': 'wait', 'role': role,
                'reason': 'role %s needs agent %s; external not authorized by the owner' % (role, agent)}
    if family in roles_.SUBSCRIPTION_FAMILIES:  # fixed-quota subscription: authorized, no token budget
        return {'model': agent, 'agent': agent, 'family': family, 'external': True, 'role': role,
                'subscription': True, 'fallbacks': [],
                'reason': 'role %s maps to subscription agent %s' % (role, agent)}
    if not (external_authorized and budget is not None and budget > 0 and need <= budget):
        return {'decision': 'wait', 'role': role,
                'reason': 'role %s needs agent %s; external not authorized or no budget' % (role, agent)}
    return {'model': agent, 'agent': agent, 'family': family, 'external': True, 'role': role,
            'fallbacks': [], 'reason': 'role %s maps to agent %s' % (role, agent)}


def _route_role(role, requirements, usage, active, limits, external_authorized, budget,
                author_family, providers):
    profile = roles_.PROFILES[role]
    need = requirements.get('tokens', 1)
    if role == 'revisor':
        pick = roles_.reviewer_for(author_family)
        if pick is None:
            return {'decision': 'wait', 'role': role,
                    'reason': 'no reviewer of a different family than %s available' % author_family}
        agent = next(a for a, f in roles_.AGENT_FAMILY.items() if f == pick['family'])
        out = _agent(role, agent, need, external_authorized, budget, providers)
        if 'model' in out:
            out['cross_family'] = pick['cross_family']
        return out
    agent = requirements.get('agent')
    if agent is not None:
        # executor pedido (dispatch --executor codex): so agente executor-only, papel dev/ux, nunca mecanico
        if agent != roles_.CODEX_AGENT or role not in roles_.EXECUTOR_ONLY_ROLES \
                or requirements.get('mechanical') is True or requirements.get('coder_model') is not None:
            raise ValueError('agent %r nao vale para o papel %s' % (agent, role))
        return _agent(role, agent, need, external_authorized, budget, providers, executor_only=True)
    local = profile['local']
    if role == 'dev' and requirements.get('mechanical') is not True:
        local = None
    if requirements.get('coder_model') is not None:
        # outro coder local da allowlist (dispatch --model); so dev mecanico roda local, security nunca
        if role != 'dev' or requirements.get('mechanical') is not True:
            raise ValueError('coder_model so vale para dev mecanico (role %s)' % role)
        local = coder_model(requirements['coder_model'])
    if local:
        if _fits(local, usage, active, limits):
            return {'model': local, 'agent': 'hermes', 'family': roles_.family_of(model=local),
                    'external': False, 'role': role, 'fallbacks': [],
                    'reason': 'role %s maps to local %s' % (role, local)}
        if not profile['agent']:
            return {'decision': 'wait', 'role': role,
                    'reason': 'local %s for role %s does not fit VRAM/RAM/heavy exclusivity' % (local, role)}
    return _agent(role, profile['agent'], need, external_authorized, budget, providers)


def route(task_kind, requirements, *, usage, limits=None, external_authorized=False,
          budget_left_tokens=None, role=None, author_family=None, authorized_providers=None):
    level, active = _validate(task_kind, requirements, usage, limits, external_authorized,
                              budget_left_tokens)
    if role is not None:
        roles_.check_role(role)
        if author_family is not None and author_family not in roles_.FAMILIES:
            raise ValueError('unknown author_family')
        if 'mechanical' in requirements and type(requirements['mechanical']) is not bool:
            raise ValueError('mechanical must be a bool')
        if authorized_providers is not None and not (
                type(authorized_providers) in (set, frozenset, list, tuple)
                and all(type(p) is str for p in authorized_providers)):
            raise ValueError('authorized_providers must be a collection of provider names')
        providers = None if authorized_providers is None else frozenset(authorized_providers)
        return _route_role(role, requirements, usage, active, limits, external_authorized,
                           budget_left_tokens, author_family, providers)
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

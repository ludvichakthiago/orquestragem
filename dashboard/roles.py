"""Papeis da fabrica: cada tarefa tem um papel e cada papel mapeia para modelos (dados, nao prompts).

Puro: sem I/O nem relogio. Usado pelo router (quem executa), pelo despacho (quem pode ser autor)
e pelo quality gate (quem pode revisar). Familias identificam a origem do modelo/agente para
exigir revisao cruzada.
"""
import re
import unicodedata

try:
    from .resource_policy import CODER_DEFAULT
except ImportError:
    from resource_policy import CODER_DEFAULT

ROLES = ('gestor', 'dev', 'security', 'ux', 'revisor')
DEFAULT_ROLE = 'dev'

FAMILIES = ('local-qwen', 'local-gemma', 'local-other', 'claude', 'codex')
LOCAL_FAMILIES = frozenset({'local-qwen', 'local-gemma', 'local-other'})
# Codex esta declarado, mas ainda nao ha agente Codex disponivel na fabrica: familia indisponivel
# nunca e aceita onde a familia importa (security e revisao cruzada).
AVAILABLE_FAMILIES = frozenset({'local-qwen', 'local-gemma', 'local-other', 'claude'})
# Revisor Codex (scripts/revisar_codex.py): vale SO como revisor de tarefa nao security e SO quando a
# familia vem do registro do dono (agente registrado e autenticado, registered=True). Nome declarado,
# autoria e revisao de security continuam recusando codex.
REGISTERED_REVIEWER_FAMILIES = frozenset({'codex'})
# Assinatura (cota fixa): o router dispensa o limite de tokens/orcamento, mas AINDA exige
# external_authorized (concessao ativa do dono ou assinatura permanente em budget.py, criada so pelo
# fabrica_admin.py). O limite de tokens vale so para familias de API paga por token.
SUBSCRIPTION_FAMILIES = frozenset({'claude', 'codex'})

# Revisao cruzada obrigatoria entre familias. False preserva o comportamento atual (basta o revisor
# ser outro agente; claude revisando claude continua valido). Mude para True quando o Codex chegar:
# a partir dai a revisao so conta se a familia do revisor for diferente da do autor.
CROSS_FAMILY_REQUIRED = False

CLAUDE_AGENT = 'claude'
CODEX_AGENT = 'codex'
# Codex so como EXECUTOR headless (dispatch --executor codex): autor de dev/ux nao mecanico, pedido
# explicitamente. Continua fora de AVAILABLE_FAMILIES: nunca revisa, nunca e autor de security e nao
# muda CROSS_FAMILY_REQUIRED.
EXECUTOR_ONLY_FAMILIES = frozenset({'codex'})
EXECUTOR_ONLY_ROLES = ('dev', 'ux')
# Perfil por papel. 'local' = modelo local preferido; 'agent' = agente de assinatura;
# 'forbidden' = familias que nunca podem ser autoras nem revisoras deste papel.
PROFILES = {
    'gestor': {'local': 'qwen3.8:27b', 'agent': None, 'forbidden': frozenset()},
    # coder padrao configurado em resource_policy (allowlist CODER_MODELS; dispatch --model escolhe outro)
    'dev': {'local': CODER_DEFAULT, 'local_only_if': 'mechanical', 'agent': CLAUDE_AGENT,
            'forbidden': frozenset()},
    'ux': {'local': None, 'agent': CLAUDE_AGENT, 'forbidden': frozenset()},
    'security': {'local': None, 'agent': CLAUDE_AGENT, 'forbidden': LOCAL_FAMILIES},
    'revisor': {'local': None, 'agent': None, 'forbidden': LOCAL_FAMILIES,
                'reviewers': ('claude', 'codex')},
}
AGENT_FAMILY = {CLAUDE_AGENT: 'claude', 'codex': 'codex'}

# Allowlist. Qualquer marca de modelo local vence (vem antes de qualquer nome de assinatura).
_LOCAL_MARKS = ('qwen', 'gemma', 'llama', 'mistral', 'mixtral', 'phi', 'deepseek', 'ollama', 'hermes',
                'gguf', 'gptq', 'awq', 'gpt-oss', 'hf.co', 'local')
_SIZE_TAG = re.compile(r':\s*\d+(?:\.\d+)?[bm]\b|[-_]\d+(?:\.\d+)?b\b')
# Nomes exatos: modelos Anthropic e o agente registrado 'claude'; Codex idem.
_CLAUDE = re.compile(r'claude|claude-(?:opus|sonnet|haiku|fable)(?:-\d+(?:[-.]\d+)*(?:-\d{8})?)?')
_CODEX = re.compile(r'codex|codex-[a-z0-9]+(?:[-.][a-z0-9]+)*|gpt-\d+(?:\.\d+)?-codex(?:-[a-z0-9]+)*')


def _local(text):
    """Familia local se o texto tiver qualquer marca de modelo local; senao None."""
    if 'gemma' in text:
        return 'local-gemma'
    if 'qwen' in text or 'hermes' in text:
        return 'local-qwen'
    if any(mark in text for mark in _LOCAL_MARKS) or _SIZE_TAG.search(text):
        return 'local-other'
    return None


def _exact(text):
    if _CLAUDE.fullmatch(text):
        return 'claude'
    if _CODEX.fullmatch(text):
        return 'codex'
    return None


_ALLOWED = re.compile(r'[a-z0-9._:/@-]+')


def _loose(value):
    """NFKC, sem caracteres de formatacao (Cf) nem espacos, em minusculas (sem filtrar charset)."""
    text = unicodedata.normalize('NFKC', value)
    text = ''.join(c for c in text if unicodedata.category(c) != 'Cf' and not c.isspace()).casefold()
    return unicodedata.normalize('NFKC', text)


def _normalize(value):
    """_loose, ou None se sobrar algo fora de [a-z0-9._:/@-] (homografos como o 'ԝ' cirilico)."""
    text = _loose(value)
    return text if _ALLOWED.fullmatch(text) else None


def family_of(agent=None, model=None):
    """Familia DECLARADA (nome do agente/modelo). Marca local em qualquer um dos dois vence;
    assinatura so por nome exato; o resto e None (desconhecida, nunca aceita em security).
    Para autoria e revisao de security vale a familia registrada pelo dono, nao esta."""
    raw = [t for t in (model, agent) if type(t) is str and t.strip()]
    for text in raw:  # local marks win even with punctuation such as 'qwen3 (local)' or 'qwen2.5+tools'
        found = _local(_loose(text))
        if found:
            return found
    texts = [_normalize(t) for t in raw]
    if None in texts:  # any name outside the allowed alphabet: unknown, never trusted
        return None
    for text in texts:  # model first, then agent
        found = _exact(text)
        if found:
            return found
    return None


EXECUTOR_FAMILY_KEY = 'fabrica:executor_family'  # Attempt.extensions: familia registrada e autenticada
REVIEWER_FAMILY_KEY = 'fabrica:reviewer_family'  # Evidence.extensions (assinado): familia registrada


def executor_family(attempt):
    """Familia autenticada gravada no Attempt; na falta, a declarada pelo executor.

    Com CROSS_FAMILY_REQUIRED, um nome declarado (sem token) nunca concede familia de assinatura:
    sem autenticacao, claude/codex declarados valem como desconhecidos (None)."""
    verified = (attempt.get('extensions') or {}).get(EXECUTOR_FAMILY_KEY)
    if verified is not None:
        return verified
    executor = attempt.get('executor') or {}
    declared = family_of(executor.get('agent'), executor.get('model'))
    if CROSS_FAMILY_REQUIRED and declared in SUBSCRIPTION_FAMILIES:
        return None
    return declared


def verified_executor_family(attempt):
    return (attempt.get('extensions') or {}).get(EXECUTOR_FAMILY_KEY)


def check_family(family):
    if family is not None and family not in FAMILIES:
        raise ValueError('family must be one of: ' + ', '.join(FAMILIES))
    return family


def role_of(task):
    """Tarefas antigas, gravadas antes dos papeis, valem como dev."""
    return task.get('role', DEFAULT_ROLE)


def check_role(role):
    if type(role) is not str or role not in ROLES:
        raise ValueError('role must be one of: ' + ', '.join(ROLES))
    return role


def _usable_non_local(family):
    return family is not None and family not in LOCAL_FAMILIES and family in AVAILABLE_FAMILIES


def security_model_matches(model, verified_family):
    """Security allowlist: the declared MODEL must classify exactly as the executor's registered,
    authenticated family. Empty, unknown ('provider-selected'), local or divergent -> False."""
    return (verified_family is not None and type(model) is str and bool(model.strip())
            and family_of(None, model) == verified_family)


def author_allowed(role, family, *, verified=False):
    """(ok, motivo). Security exige familia registrada e autenticada, nao local e disponivel."""
    profile = PROFILES[check_role(role)]
    if role == 'security':
        if not verified:
            return False, 'security author must authenticate as a registered executor'
        if not _usable_non_local(family):
            return False, 'security author must be a non-local, available agent (claude)'
    if family in profile['forbidden']:
        return False, 'family %s forbidden for role %s' % (family, role)
    return True, ''


def review_allowed(role, author_family, reviewer_family, *, registered=False):
    """(ok, motivo). reviewer_family deve ser a registrada pelo dono (None se nao registrada).

    registered=True: a familia veio do registro de um agente autenticado (gate_review e o gate). So
    assim REGISTERED_REVIEWER_FAMILIES (codex) contam como revisor nao local; security nao muda."""
    check_role(role)
    if role == 'security' and not _usable_non_local(reviewer_family):
        return False, 'security review requires a registered non-local, available reviewer'
    pool = AVAILABLE_FAMILIES | REGISTERED_REVIEWER_FAMILIES if registered else AVAILABLE_FAMILIES
    usable = reviewer_family is not None and reviewer_family not in LOCAL_FAMILIES and reviewer_family in pool
    # Trabalho de modelo local so e revisado por familia registrada NAO local, mesmo sem
    # CROSS_FAMILY_REQUIRED: um qwen local (hermes) revisando o coder local nao e independente.
    if author_family in LOCAL_FAMILIES and not usable:
        return False, 'local author requires a registered non-local reviewer family'
    if CROSS_FAMILY_REQUIRED and (reviewer_family not in pool or author_family is None
                                  or reviewer_family == author_family):
        return False, 'cross-family review required: reviewer family must differ from author'
    return True, ''


def reviewer_for(author_family, *, role=DEFAULT_ROLE):
    """Familia revisora: primeira disponivel e de outra familia; sem ela, a mesma so se permitido.
    Autor desconhecido (None) nunca gera revisor: cross_family nao pode ser afirmado."""
    check_role(role)
    if author_family is None:
        return None
    candidates = [f for f in PROFILES['revisor']['reviewers'] if f in AVAILABLE_FAMILIES]
    for family in candidates:
        if family != author_family:
            return {'family': family, 'cross_family': True}
    if not CROSS_FAMILY_REQUIRED and candidates:
        return {'family': candidates[0], 'cross_family': False}
    return None

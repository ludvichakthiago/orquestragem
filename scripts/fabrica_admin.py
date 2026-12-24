"""Administracao do motor pelo DONO (acesso direto ao banco; nao exposta pelo painel).

  init                      cria a chave de assinatura e os perfis de teste padrao (nunca sobrescreve)
  agents                    lista agentes registrados (sem segredos)
  agent-add NOME --roles r [--family F]  registra agente (reviewer, executor ou ambos) e grava o token
                            em arquivo; --family declara a familia do modelo (exigida para security)
  agent-family NOME F       define a familia de um agente ja registrado
  agent-rotate NOME         gera novo token e substitui o arquivo
  agent-disable NOME        desabilita o agente

Tokens nunca sao impressos: so o caminho do arquivo. O stdout e um JSON.
"""
import argparse
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
import agent_registry  # noqa: E402
import gate_profiles  # noqa: E402
import gate_signing  # noqa: E402
from contract_store import Store  # noqa: E402
from contracts import ContractError  # noqa: E402
from roles import FAMILIES  # noqa: E402

STATE = Path(os.environ.get('LOCALAPPDATA', Path.home())) / 'hermes/state'
BOOK = STATE / 'painel-tarefas.sqlite'
TOKENS = STATE / 'orquestragem/agent-tokens'


def run(args):
    store = Store(args.db)
    if args.cmd == 'init':
        gate_signing.load_key()
        return {'key': str(gate_signing.default_path()), 'profiles': str(gate_profiles.default_path()),
                'profiles_created': gate_profiles.write_default()}
    if args.cmd == 'agents':
        return {'agents': agent_registry.list_agents(store)}
    if args.cmd == 'agent-add':
        made = agent_registry.register(store, args.name, args.roles.split(','), family=args.family)
        path = agent_registry.write_token_file(args.tokens, made['agent_id'], made['token'])
        return {'agent_id': made['agent_id'], 'roles': made['roles'], 'family': made['family'],
                'token_file': str(path)}
    if args.cmd == 'agent-family':
        return agent_registry.set_family(store, args.name, args.family)
    if args.cmd == 'agent-rotate':
        token = agent_registry.rotate(store, args.name)
        path = agent_registry.write_token_file(args.tokens, args.name, token, replace=True)
        return {'agent_id': args.name, 'token_file': str(path)}
    if args.cmd == 'agent-disable':
        return {'disabled': agent_registry.disable(store, args.name)}
    raise SystemExit('comando desconhecido')


def main(argv=None):
    p = argparse.ArgumentParser(prog='fabrica_admin', description=__doc__.split('\n')[0])
    p.add_argument('--db', default=str(BOOK)); p.add_argument('--tokens', default=str(TOKENS))
    sub = p.add_subparsers(dest='cmd', required=True)
    sub.add_parser('init'); sub.add_parser('agents')
    add = sub.add_parser('agent-add'); add.add_argument('name'); add.add_argument('--roles', required=True)
    add.add_argument('--family', choices=FAMILIES, help='familia do modelo do agente, definida pelo dono')
    fam = sub.add_parser('agent-family'); fam.add_argument('name'); fam.add_argument('family', choices=FAMILIES)
    for name in ('agent-rotate', 'agent-disable'):
        sub.add_parser(name).add_argument('name')
    args = p.parse_args(argv)
    try:
        print(json.dumps(run(args), ensure_ascii=False))
        return 0
    except ContractError as exc:
        print(json.dumps({'error': str(exc)}))
        return 1


if __name__ == '__main__':
    sys.exit(main())

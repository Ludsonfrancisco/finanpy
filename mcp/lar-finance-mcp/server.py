#!/usr/bin/env python3
"""Local zero-dependency MCP server (stdio JSON-RPC 2.0) for Lar Finance Planner."""

import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

SERVER_NAME = 'lar-finance-mcp'
SERVER_VERSION = '1.0.0'
DEFAULT_PROTOCOL_VERSION = '2024-11-05'
HTTP_TIMEOUT_SECONDS = 15
MONTH_RE = re.compile(r'^\d{4}-\d{2}$')

TOOLS = [
    {
        'name': 'lar_month_summary',
        'description': (
            'Retorna o resumo financeiro do mês no plano do Lar (entradas, saídas, '
            'pago, restante, saldo, cartões, breakdown por tipo e listas detalhadas).'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'mes': {
                    'type': 'string',
                    'description': (
                        'Mês no formato AAAA-MM (opcional; padrão: mês atual).'
                    ),
                },
                'owner': {
                    'type': 'string',
                    'enum': ['all', 'self', 'spouse', 'shared'],
                    'description': 'Filtro de titular: all, self, spouse ou shared.',
                },
            },
            'additionalProperties': False,
        },
    },
    {
        'name': 'lar_list_items',
        'description': (
            'Lista itens ativos do plano mensal com valor resolvido e status '
            'de pagamento no mês informado.'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'q': {
                    'type': 'string',
                    'description': 'Texto para busca por nome ou observação.',
                },
                'debt_type': {
                    'type': 'string',
                    'enum': [
                        'card',
                        'installment',
                        'loan',
                        'fixed',
                        'variable',
                        'auto_percent',
                        'income_fixed',
                        'income_extra',
                    ],
                    'description': 'Tipo de item do plano.',
                },
                'owner': {
                    'type': 'string',
                    'enum': ['all', 'self', 'spouse', 'shared'],
                    'description': 'Filtro de titular.',
                },
                'direction': {
                    'type': 'string',
                    'enum': ['expense', 'income'],
                    'description': (
                        'Direção: expense (saída/dívida) ou income (entrada).'
                    ),
                },
                'mes': {
                    'type': 'string',
                    'description': 'Mês de referência no formato AAAA-MM.',
                },
            },
            'additionalProperties': False,
        },
    },
    {
        'name': 'lar_get_item',
        'description': (
            'Busca os detalhes completos de um item do plano mensal e todos os seus '
            'registros mensais (sobrescritas de valor e status pago).'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'item_id': {
                    'type': 'integer',
                    'minimum': 1,
                    'description': 'ID numérico do item do plano mensal.',
                },
            },
            'required': ['item_id'],
            'additionalProperties': False,
        },
    },
    {
        'name': 'lar_projection',
        'description': (
            'Retorna a projeção multi-mês (totais mensais e matriz de '
            'entradas e saídas).'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'mes': {
                    'type': 'string',
                    'description': 'Mês inicial no formato AAAA-MM (opcional).',
                },
                'meses': {
                    'type': 'integer',
                    'minimum': 1,
                    'maximum': 24,
                    'description': 'Quantidade de meses para projetar (padrão: 6).',
                },
                'owner': {
                    'type': 'string',
                    'enum': ['all', 'self', 'spouse', 'shared'],
                    'description': 'Filtro de titular.',
                },
            },
            'additionalProperties': False,
        },
    },
    {
        'name': 'lar_cards_and_debts',
        'description': (
            'Retorna cartões de crédito agrupados por titular com faturas futuras '
            'e progresso de parcelamentos e empréstimos.'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'mes': {
                    'type': 'string',
                    'description': 'Mês de referência no formato AAAA-MM (opcional).',
                },
                'owner': {
                    'type': 'string',
                    'enum': ['all', 'self', 'spouse', 'shared'],
                    'description': 'Filtro de titular.',
                },
            },
            'additionalProperties': False,
        },
    },
    {
        'name': 'lar_create_item',
        'description': (
            'Cria um novo item no plano mensal (com deduplicação automática por nome '
            'normalizado e direção dentro do Lar).'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'name': {
                    'type': 'string',
                    'description': (
                        'Nome do item (ex.: "Cartão Nubank", "Internet Fibra").'
                    ),
                },
                'direction': {
                    'type': 'string',
                    'enum': ['expense', 'income'],
                    'description': 'Direção: expense (padrão) ou income.',
                },
                'debt_type': {
                    'type': 'string',
                    'enum': [
                        'card',
                        'installment',
                        'loan',
                        'fixed',
                        'variable',
                        'auto_percent',
                        'income_fixed',
                        'income_extra',
                    ],
                    'description': 'Tipo do item no plano.',
                },
                'default_amount': {
                    'type': 'string',
                    'description': 'Valor padrão em decimal exato (ex.: "650.00").',
                },
                'due_day': {
                    'type': 'integer',
                    'minimum': 1,
                    'maximum': 31,
                    'description': 'Dia de vencimento (1 a 31).',
                },
                'owner': {
                    'type': 'string',
                    'enum': ['self', 'spouse', 'shared'],
                    'description': 'Titular: self, spouse ou shared (padrão: shared).',
                },
                'start_month': {
                    'type': 'string',
                    'description': 'Mês inicial no formato AAAA-MM.',
                },
                'total_installments': {
                    'type': 'integer',
                    'minimum': 1,
                    'description': 'Total de parcelas (opcional).',
                },
                'starting_installment': {
                    'type': 'integer',
                    'minimum': 1,
                    'description': 'Número da parcela inicial (padrão: 1).',
                },
                'percentage_of_income': {
                    'type': 'string',
                    'description': (
                        'Percentual da renda para debt_type=auto_percent '
                        '(ex.: "10.00").'
                    ),
                },
                'notes': {
                    'type': 'string',
                    'description': 'Observações opcionais (máximo 240 caracteres).',
                },
                'paid_this_month': {
                    'type': 'boolean',
                    'description': 'Marca o mês inicial como já pago.',
                },
            },
            'required': ['name'],
            'additionalProperties': False,
        },
    },
    {
        'name': 'lar_mark_paid',
        'description': (
            'Marca ou desmarca um item do plano mensal como pago em um mês específico '
            '(escrita reversível).'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'item_id': {
                    'type': 'integer',
                    'minimum': 1,
                    'description': 'ID numérico do item do plano mensal.',
                },
                'month': {
                    'type': 'string',
                    'description': 'Mês no formato AAAA-MM.',
                },
                'is_paid': {
                    'type': 'boolean',
                    'description': 'true para marcar como pago, false para reabrir.',
                },
            },
            'required': ['item_id', 'month', 'is_paid'],
            'additionalProperties': False,
        },
    },
    {
        'name': 'lar_update_amount',
        'description': (
            'Define ou sobrescreve o valor exato de um item do plano em '
            'um mês específico.'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'item_id': {
                    'type': 'integer',
                    'minimum': 1,
                    'description': 'ID numérico do item do plano mensal.',
                },
                'month': {
                    'type': 'string',
                    'description': 'Mês no formato AAAA-MM.',
                },
                'amount': {
                    'type': 'string',
                    'description': 'Valor decimal exato não-negativo (ex.: "650.00").',
                },
            },
            'required': ['item_id', 'month', 'amount'],
            'additionalProperties': False,
        },
    },
]


def _log(message: str) -> None:
    sys.stderr.write(f'[{SERVER_NAME}] {message}\n')
    sys.stderr.flush()


def _tool_result(payload, *, is_error: bool = False) -> dict:
    return {
        'content': [
            {
                'type': 'text',
                'text': json.dumps(payload, ensure_ascii=False),
            }
        ],
        'isError': is_error,
    }


def _validate_item_id(raw) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        raise ValueError('O parâmetro "item_id" deve ser um inteiro positivo.')
    return raw


def _validate_month(raw) -> str:
    if not isinstance(raw, str) or not MONTH_RE.match(raw.strip()):
        raise ValueError('O parâmetro "month" deve estar no formato AAAA-MM.')
    return raw.strip()


def _build_query(params: dict) -> str:
    filtered = {
        key: str(value)
        for key, value in params.items()
        if value is not None and str(value) != ''
    }
    if not filtered:
        return ''
    return '?' + urllib.parse.urlencode(filtered)


def _api_request(
    method: str,
    path: str,
    *,
    query: dict | None = None,
    body: dict | None = None,
):
    base_url = os.environ.get('LAR_FINANCE_URL', '').strip().rstrip('/')
    api_token = os.environ.get('LAR_FINANCE_API_TOKEN', '').strip()

    if not api_token:
        return (
            {'error': 'Variável de ambiente LAR_FINANCE_API_TOKEN não configurada.'},
            True,
        )
    if not base_url:
        return (
            {'error': 'Variável de ambiente LAR_FINANCE_URL não configurada.'},
            True,
        )

    url = f'{base_url}{path}{_build_query(query or {})}'
    headers = {
        'Authorization': f'Bearer {api_token}',
        'Accept': 'application/json',
        'User-Agent': f'{SERVER_NAME}/{SERVER_VERSION}',
    }
    data_bytes = None
    if body is not None:
        headers['Content-Type'] = 'application/json'
        data_bytes = json.dumps(body, ensure_ascii=False).encode('utf-8')

    req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
            raw = resp.read().decode('utf-8')
            parsed = json.loads(raw) if raw else {}
            return parsed, False
    except urllib.error.HTTPError as exc:
        raw_err = exc.read().decode('utf-8', errors='replace')
        try:
            err_body = json.loads(raw_err) if raw_err else {}
        except ValueError:
            err_body = {'detail': raw_err}
        return {'status': exc.code, 'error': err_body}, True
    except urllib.error.URLError as exc:
        return {'error': f'Falha ao conectar ao Lar Finance: {exc.reason}'}, True
    except TimeoutError:
        return {'error': 'Tempo limite excedido ao consultar o Lar Finance.'}, True


def handle_tool_call(name: str, arguments: dict | None) -> dict:
    args = arguments if isinstance(arguments, dict) else {}

    try:
        if name == 'lar_month_summary':
            payload, is_err = _api_request(
                'GET',
                '/api/planner/summary/',
                query={'mes': args.get('mes'), 'owner': args.get('owner')},
            )
            return _tool_result(payload, is_error=is_err)

        if name == 'lar_list_items':
            payload, is_err = _api_request(
                'GET',
                '/api/planner/items/',
                query={
                    'q': args.get('q'),
                    'debt_type': args.get('debt_type'),
                    'owner': args.get('owner'),
                    'direction': args.get('direction'),
                    'mes': args.get('mes'),
                },
            )
            return _tool_result(payload, is_error=is_err)

        if name == 'lar_get_item':
            item_id = _validate_item_id(args.get('item_id'))
            payload, is_err = _api_request('GET', f'/api/planner/items/{item_id}/')
            return _tool_result(payload, is_error=is_err)

        if name == 'lar_projection':
            payload, is_err = _api_request(
                'GET',
                '/api/planner/projection/',
                query={
                    'mes': args.get('mes'),
                    'meses': args.get('meses'),
                    'owner': args.get('owner'),
                },
            )
            return _tool_result(payload, is_error=is_err)

        if name == 'lar_cards_and_debts':
            payload, is_err = _api_request(
                'GET',
                '/api/planner/cards/',
                query={'mes': args.get('mes'), 'owner': args.get('owner')},
            )
            return _tool_result(payload, is_error=is_err)

        if name == 'lar_create_item':
            allowed_keys = (
                'name',
                'direction',
                'debt_type',
                'default_amount',
                'due_day',
                'owner',
                'start_month',
                'total_installments',
                'starting_installment',
                'percentage_of_income',
                'notes',
                'paid_this_month',
            )
            body = {
                key: args[key]
                for key in allowed_keys
                if key in args and args[key] is not None
            }
            payload, is_err = _api_request('POST', '/api/planner/items/', body=body)
            return _tool_result(payload, is_error=is_err)

        if name == 'lar_mark_paid':
            item_id = _validate_item_id(args.get('item_id'))
            month = _validate_month(args.get('month'))
            if 'is_paid' not in args or not isinstance(args['is_paid'], bool):
                raise ValueError(
                    'O parâmetro "is_paid" deve ser booleano (true/false).'
                )
            payload, is_err = _api_request(
                'POST',
                f'/api/planner/entries/{item_id}/{month}/paid/',
                body={'is_paid': args['is_paid']},
            )
            return _tool_result(payload, is_error=is_err)

        if name == 'lar_update_amount':
            item_id = _validate_item_id(args.get('item_id'))
            month = _validate_month(args.get('month'))
            if 'amount' not in args or args['amount'] is None:
                raise ValueError('O parâmetro "amount" é obrigatório.')
            payload, is_err = _api_request(
                'POST',
                f'/api/planner/entries/{item_id}/{month}/amount/',
                body={'amount': str(args['amount'])},
            )
            return _tool_result(payload, is_error=is_err)

        return _tool_result(
            {'error': f'Ferramenta desconhecida: {name}'},
            is_error=True,
        )
    except ValueError as exc:
        return _tool_result({'error': str(exc)}, is_error=True)


def handle_message(message: dict) -> dict | None:
    method = message.get('method')
    req_id = message.get('id')
    params = message.get('params') or {}

    if method == 'notifications/initialized':
        return None

    # Ignore other notifications (no id) silently per JSON-RPC 2.0
    if (
        req_id is None
        and isinstance(method, str)
        and method.startswith('notifications/')
    ):
        return None

    if method == 'initialize':
        protocol_version = params.get('protocolVersion') or DEFAULT_PROTOCOL_VERSION
        return {
            'jsonrpc': '2.0',
            'id': req_id,
            'result': {
                'protocolVersion': protocol_version,
                'capabilities': {'tools': {}},
                'serverInfo': {
                    'name': SERVER_NAME,
                    'version': SERVER_VERSION,
                },
            },
        }

    if method == 'ping':
        return {'jsonrpc': '2.0', 'id': req_id, 'result': {}}

    if method == 'tools/list':
        return {'jsonrpc': '2.0', 'id': req_id, 'result': {'tools': TOOLS}}

    if method == 'tools/call':
        tool_name = params.get('name', '')
        arguments = params.get('arguments')
        result = handle_tool_call(tool_name, arguments)
        return {'jsonrpc': '2.0', 'id': req_id, 'result': result}

    return {
        'jsonrpc': '2.0',
        'id': req_id,
        'error': {
            'code': -32601,
            'message': f'Method not found: {method}',
        },
    }


def main() -> int:
    _log('Servidor MCP stdio iniciado.')
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            response = {
                'jsonrpc': '2.0',
                'id': None,
                'error': {'code': -32700, 'message': 'Parse error'},
            }
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + '\n')
            sys.stdout.flush()
            continue

        if not isinstance(message, dict):
            response = {
                'jsonrpc': '2.0',
                'id': None,
                'error': {'code': -32600, 'message': 'Invalid Request'},
            }
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + '\n')
            sys.stdout.flush()
            continue

        response = handle_message(message)
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + '\n')
            sys.stdout.flush()

    return 0


if __name__ == '__main__':
    raise SystemExit(main())

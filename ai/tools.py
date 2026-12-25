"""Focused, household-scoped AI tools operating safely on planner models.

Rules enforced here:
- Every query and mutation is strictly scoped to `self.household`.
- Zero DELETE operations and zero bulk edits.
- Never invent or guess missing monetary amounts or months.
- All monetary values use exact Decimal quantized to 0.01.
"""

import re
import unicodedata
from datetime import date
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.db import transaction as db_transaction
from django.utils import timezone

from households.models import FinancialOwner, Household
from openfinance.models import PluggyAccountLink, PluggyItem
from planner.card_recurring import (
    determine_open_cycle_month,
    reconcile_card_recurring_forecasts,
)
from planner.categorization import (
    CANONICAL_CATEGORIES,
    apply_manual_charge_category,
    extract_merchant_pattern,
    normalize_merchant_text,
    recategorize_household_charges,
)
from planner.models import (
    USD_FORECAST_RATE,
    CardCategoryRule,
    CardRecurringRule,
    CardStatementCharge,
    MonthlyEntry,
    MonthlyPlanItem,
    normalize_month,
)
from planner.services import (
    ZERO,
    build_bank_balances_summary,
    build_card_expenses_detail,
    build_cards_and_debts,
    build_categories_hub,
    build_categories_progress,
    build_month_snapshot,
    build_projection_matrix,
    category_charges_for_owner,
    parse_month_param,
    quantize_money,
)
from planner.templatetags.planner_tags import format_brl_number

MAX_SEARCH_RESULTS = 25

TOOL_DECLARATIONS: list[dict] = [
    {
        'name': 'get_bank_balances',
        'description': (
            'Retorna os saldos reais em dinheiro nas contas correntes e poupanças '
            'conectadas via Open Finance (total geral, por titular e por banco). '
            'Use quando o usuário perguntar quanto tem em conta, no banco ou em dinheiro.'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'owner': {
                    'type': 'STRING',
                    'description': "Filtro de titular: 'all', 'self' ou 'spouse'.",
                    'enum': ['all', 'self', 'spouse'],
                },
            },
        },
    },
    {
        'name': 'get_month_summary',
        'description': (
            'Retorna o resumo financeiro do mês no Lar: entradas, saídas, valor pago, '
            'em aberto, saldo previsto, percentual pago, quantidade em aberto e divisão por tipo.'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'month': {
                    'type': 'STRING',
                    'description': 'Mês no formato AAAA-MM (opcional; usa o mês atual se omitido).',
                },
                'owner': {
                    'type': 'STRING',
                    'description': "Filtro de titular: 'all', 'self', 'spouse' ou 'shared'.",
                    'enum': ['all', 'self', 'spouse', 'shared'],
                },
            },
        },
    },
    {
        'name': 'search_plan_items',
        'description': (
            'Busca itens ativos do plano mensal do Lar (até 25 resultados) por texto, '
            'tipo de dívida, titular, direção ou mês. Use antes de criar um item para evitar duplicidade.'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'query': {
                    'type': 'STRING',
                    'description': 'Trecho do nome ou observação do item para filtrar.',
                },
                'debt_type': {
                    'type': 'STRING',
                    'description': 'Tipo do item.',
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
                },
                'owner': {
                    'type': 'STRING',
                    'description': "Filtro de titular: 'all', 'self', 'spouse' ou 'shared'.",
                    'enum': ['all', 'self', 'spouse', 'shared'],
                },
                'direction': {
                    'type': 'STRING',
                    'description': "Direção: 'expense' (saída) ou 'income' (entrada).",
                    'enum': ['expense', 'income'],
                },
                'month': {
                    'type': 'STRING',
                    'description': 'Mês no formato AAAA-MM para resolver valor, status pago e parcela.',
                },
            },
        },
    },
    {
        'name': 'get_plan_item_detail',
        'description': (
            'Retorna detalhes completos e registros mensais de um item específico do plano pelo ID.'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'item_id': {
                    'type': 'INTEGER',
                    'description': 'ID numérico do item do plano mensal.',
                },
            },
            'required': ['item_id'],
        },
    },
    {
        'name': 'get_cards_and_projection',
        'description': (
            'Retorna os cartões agrupados por titular, outras dívidas parceladas, '
            'projeção mensal de entradas/saídas/saldo e o mês de virada para o azul.'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'month': {
                    'type': 'STRING',
                    'description': 'Mês inicial no formato AAAA-MM (opcional).',
                },
                'months_count': {
                    'type': 'INTEGER',
                    'description': 'Quantidade de meses na projeção (1 a 12; padrão 6).',
                },
                'owner': {
                    'type': 'STRING',
                    'description': "Filtro de titular: 'all', 'self', 'spouse' ou 'shared'.",
                    'enum': ['all', 'self', 'spouse', 'shared'],
                },
            },
        },
    },
    {
        'name': 'get_card_statement_charges',
        'description': (
            'Lista as compras e parcelas sincronizadas na fatura de um cartão de crédito '
            '(estabelecimento, data, categoria, parcela, titular e valor), além da composição '
            '(na fatura real, parcelas previstas e assinaturas previstas). Use quando o usuário '
            'perguntar no que gastou em um cartão ou categoria.'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'item_id': {
                    'type': 'INTEGER',
                    'description': 'ID numérico do cartão no plano (opcional).',
                },
                'card_query': {
                    'type': 'STRING',
                    'description': 'Trecho do nome do cartão, ex: Nubank, Inter, Mercado Pago.',
                },
                'month': {
                    'type': 'STRING',
                    'description': 'Mês da fatura no formato AAAA-MM (opcional; padrão mês atual).',
                },
                'owner': {
                    'type': 'STRING',
                    'description': "Filtro de titular: 'all', 'self' ou 'spouse'.",
                    'enum': ['all', 'self', 'spouse'],
                },
                'category': {
                    'type': 'STRING',
                    'description': 'Filtro pelo nome da categoria (ex: Mercado, Trabalho, IA e Tech).',
                },
                'query': {
                    'type': 'STRING',
                    'description': 'Filtro pelo nome do estabelecimento ou categoria (opcional).',
                },
            },
        },
    },
    {
        'name': 'get_credit_limits',
        'description': (
            'Retorna o resumo de limites de crédito do Lar: total consolidado do casal, '
            'separado por titular (Eu e Esposa) e por cartão individual (limite total, usado, '
            'previsto a debitar, livre real após previstos, % de uso e melhor dia de compra).'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'month': {
                    'type': 'STRING',
                    'description': 'Mês no formato AAAA-MM (opcional; padrão mês atual).',
                },
                'owner': {
                    'type': 'STRING',
                    'description': "Filtro de titular: 'all', 'self' ou 'spouse'.",
                    'enum': ['all', 'self', 'spouse'],
                },
            },
        },
    },
    {
        'name': 'get_categories_and_pending',
        'description': (
            'Retorna as 16 categorias oficiais do Lar, a fila de estabelecimentos pendentes '
            'sem categorização (Outros/vazio) com contagem, valor e sugestões, os totais por '
            'categoria no mês e as regras aprendidas.'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'month': {
                    'type': 'STRING',
                    'description': 'Mês no formato AAAA-MM (opcional; padrão mês atual).',
                },
                'owner': {
                    'type': 'STRING',
                    'description': "Filtro de titular: 'all', 'self' ou 'spouse'.",
                    'enum': ['all', 'self', 'spouse'],
                },
                'include_historical': {
                    'type': 'BOOLEAN',
                    'description': 'Se true, inclui compras anteriores ao início do ciclo anual (histórico). Padrão false.',
                },
            },
        },
    },
    {
        'name': 'categorize_merchant',
        'description': (
            'Aplica uma categoria oficial em PT-BR a todas as compras de um estabelecimento '
            '(identificado por pattern/nome) e opcionalmente salva regra permanente no Lar '
            'para compras futuras. Use somente após confirmação do usuário ou pedido explícito.'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'pattern': {
                    'type': 'STRING',
                    'description': 'Nome ou padrão do estabelecimento (ex: maricota, josetec).',
                },
                'category': {
                    'type': 'STRING',
                    'description': 'Uma das 16 categorias oficiais do Lar.',
                    'enum': list(CANONICAL_CATEGORIES),
                },
                'apply_to_merchant': {
                    'type': 'BOOLEAN',
                    'description': 'Se true (padrão), cria/atualiza regra permanente no Lar.',
                },
                'owner': {
                    'type': 'STRING',
                    'description': "Escopo de titular: 'all', 'self' ou 'spouse' (padrão 'all').",
                    'enum': ['all', 'self', 'spouse'],
                },
            },
            'required': ['pattern', 'category'],
        },
    },
    {
        'name': 'run_smart_categorization',
        'description': (
            'Executa a organização inteligente em todas as compras não-manuais do Lar '
            '(regras aprendidas + heurística brasileira + IA Gemini opcional para itens em Outros).'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'use_ai': {
                    'type': 'BOOLEAN',
                    'description': 'Se true (padrão), tenta classificar desconhecidos com Gemini.',
                },
            },
        },
    },
    {
        'name': 'list_card_recurring_rules',
        'description': (
            'Lista as assinaturas e compras futuras previstas nos cartões de crédito '
            '(valor em BRL/USD, dia previsto, status no mês e total mensal ativo).'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'month': {
                    'type': 'STRING',
                    'description': 'Mês no formato AAAA-MM (opcional; padrão mês atual).',
                },
                'owner': {
                    'type': 'STRING',
                    'description': "Filtro de titular: 'all', 'self' ou 'spouse'.",
                    'enum': ['all', 'self', 'spouse'],
                },
                'card_query': {
                    'type': 'STRING',
                    'description': 'Trecho do nome do cartão (opcional).',
                },
            },
        },
    },
    {
        'name': 'create_card_recurring_rule',
        'description': (
            'Cadastra uma nova assinatura recorrente ou compra futura parcelada prevista em '
            'um cartão de crédito do Lar (suporta BRL e USD). Nunca invente valor ou cartão.'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'card_query': {
                    'type': 'STRING',
                    'description': 'Trecho que identifica o cartão (ex: Inter, Nubank, Mercado Pago).',
                },
                'name': {
                    'type': 'STRING',
                    'description': 'Nome da assinatura ou compra prevista (ex: ChatGPT Plus).',
                },
                'expected_amount': {
                    'type': 'STRING',
                    'description': 'Valor previsto por mês/parcela (ex: "20.00" ou "99,90").',
                },
                'currency_code': {
                    'type': 'STRING',
                    'description': "Moeda: 'BRL' (padrão) ou 'USD' (multiplica por 6,00).",
                    'enum': ['BRL', 'USD'],
                },
                'expected_day': {
                    'type': 'INTEGER',
                    'description': 'Dia esperado na fatura (1 a 31, opcional).',
                },
                'total_installments': {
                    'type': 'INTEGER',
                    'description': 'Total de parcelas se for compra planejada parcelada (1 a 60).',
                },
                'start_month': {
                    'type': 'STRING',
                    'description': 'Mês da 1ª fatura no formato AAAA-MM (opcional).',
                },
                'purchase_date': {
                    'type': 'STRING',
                    'description': 'Data da compra no formato AAAA-MM-DD (opcional).',
                },
            },
            'required': ['card_query', 'name', 'expected_amount'],
        },
    },
    {
        'name': 'manage_card_recurring_rule',
        'description': (
            'Pausa, reativa ou dispensa apenas um mês de uma assinatura/compra prevista no cartão '
            '(ações 100% reversíveis; nunca exclui a regra).'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'rule_id': {
                    'type': 'INTEGER',
                    'description': 'ID numérico da regra prevista.',
                },
                'action': {
                    'type': 'STRING',
                    'description': "'pause', 'resume' ou 'skip_month'.",
                    'enum': ['pause', 'resume', 'skip_month'],
                },
                'month': {
                    'type': 'STRING',
                    'description': 'Mês AAAA-MM (usado quando action=skip_month).',
                },
            },
            'required': ['rule_id', 'action'],
        },
    },
    {
        'name': 'archive_plan_item',
        'description': (
            'Arquiva de forma reversível (desativa sem excluir) um item encerrado do plano mensal.'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'item_id': {
                    'type': 'INTEGER',
                    'description': 'ID numérico do item do plano mensal.',
                },
            },
            'required': ['item_id'],
        },
    },
    {
        'name': 'get_openfinance_status',
        'description': (
            'Mostra o status das conexões Open Finance (Pluggy) de Eu e Esposa, '
            'incluindo bancos conectados, data da última sincronização e cartões vinculados.'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {},
        },
    },
    {
        'name': 'create_plan_item',
        'description': (
            'Cria um novo item ativo no plano mensal do Lar. Nunca invente valores ausentes; '
            'se o valor não foi informado pelo usuário (exceto auto_percent), peça esclarecimento. '
            'Deduplica automaticamente itens ativos com mesmo nome e direção.'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'name': {
                    'type': 'STRING',
                    'description': 'Nome do item (ex: Internet, Cartão Nubank, Salário).',
                },
                'direction': {
                    'type': 'STRING',
                    'description': "Direção: 'expense' (saída) ou 'income' (entrada).",
                    'enum': ['expense', 'income'],
                },
                'debt_type': {
                    'type': 'STRING',
                    'description': (
                        'Tipo do item: card, installment, loan, fixed, variable, auto_percent '
                        '(para expense) ou income_fixed, income_extra (para income).'
                    ),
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
                },
                'default_amount': {
                    'type': 'STRING',
                    'description': (
                        'Valor padrão mensal em reais (ex: "150.00" ou "150,00"). '
                        'Obrigatório exceto para auto_percent.'
                    ),
                },
                'due_day': {
                    'type': 'INTEGER',
                    'description': 'Dia de vencimento no mês (1 a 31, opcional).',
                },
                'owner': {
                    'type': 'STRING',
                    'description': "Titular: 'self', 'spouse' ou 'shared' (padrão 'shared').",
                    'enum': ['self', 'spouse', 'shared'],
                },
                'start_month': {
                    'type': 'STRING',
                    'description': 'Mês inicial no formato AAAA-MM (opcional; padrão mês atual).',
                },
                'end_month': {
                    'type': 'STRING',
                    'description': 'Mês final no formato AAAA-MM (opcional).',
                },
                'total_installments': {
                    'type': 'INTEGER',
                    'description': 'Total de parcelas (opcional).',
                },
                'starting_installment': {
                    'type': 'INTEGER',
                    'description': 'Número da parcela inicial (padrão 1).',
                },
                'percentage_of_income': {
                    'type': 'STRING',
                    'description': 'Percentual da renda (0.01 a 100.00), apenas para auto_percent.',
                },
                'notes': {
                    'type': 'STRING',
                    'description': 'Observação curta (opcional).',
                },
                'paid_this_month': {
                    'type': 'BOOLEAN',
                    'description': 'Se true, já marca o mês inicial como pago.',
                },
            },
            'required': ['name', 'direction', 'debt_type'],
        },
    },
    {
        'name': 'update_month_amount',
        'description': (
            'Atualiza o valor de um único item ativo em um mês específico (AAAA-MM) '
            'usando Decimal exato >= 0.'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'item_id': {
                    'type': 'INTEGER',
                    'description': 'ID numérico do item no plano.',
                },
                'month': {
                    'type': 'STRING',
                    'description': 'Mês no formato AAAA-MM.',
                },
                'amount': {
                    'type': 'STRING',
                    'description': 'Novo valor em reais (ex: "420.50" ou "420,50").',
                },
            },
            'required': ['item_id', 'month', 'amount'],
        },
    },
    {
        'name': 'mark_item_paid',
        'description': (
            'Marca um único item ativo pelo ID como pago ou em aberto em um mês específico (AAAA-MM).'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'item_id': {
                    'type': 'INTEGER',
                    'description': 'ID numérico do item no plano.',
                },
                'month': {
                    'type': 'STRING',
                    'description': 'Mês no formato AAAA-MM.',
                },
                'is_paid': {
                    'type': 'BOOLEAN',
                    'description': 'True para marcar como pago, False para em aberto (padrão True).',
                },
            },
            'required': ['item_id', 'month'],
        },
    },
]

ALLOWED_TOOL_NAMES = frozenset(decl['name'] for decl in TOOL_DECLARATIONS)


def normalize_text(value: str) -> str:
    """Fold accents, collapse whitespace, and casefold for safe matching."""
    cleaned = re.sub(r'\s+', ' ', (value or '').strip())
    decomposed = unicodedata.normalize('NFKD', cleaned)
    stripped = ''.join(ch for ch in decomposed if not unicodedata.combining(ch))
    return stripped.casefold()


def parse_exact_decimal(raw) -> Decimal:
    """Parse str/int/Decimal/number input into a non-negative quantized Decimal."""
    if raw is None:
        raise ValueError('Valor ausente.')
    if isinstance(raw, bool):
        raise ValueError('Valor numérico inválido.')
    if isinstance(raw, Decimal):
        value = raw
    else:
        text = str(raw).strip().replace('R$', '').replace(' ', '')
        if not text:
            raise ValueError('Valor ausente.')
        if ',' in text and '.' in text:
            text = text.replace('.', '').replace(',', '.')
        elif ',' in text:
            text = text.replace(',', '.')
        try:
            value = Decimal(text)
        except InvalidOperation as exc:
            raise ValueError('Valor numérico inválido.') from exc
    if not value.is_finite() or value < ZERO:
        raise ValueError('O valor não pode ser negativo.')
    return quantize_money(value)


def parse_strict_month(raw: str | None) -> date | None:
    """Parse strict YYYY-MM string into normalized date, or return None if invalid."""
    if not raw or not isinstance(raw, str):
        return None
    match = re.fullmatch(r'(\d{4})-(\d{2})', raw.strip())
    if not match:
        return None
    try:
        return date(int(match.group(1)), int(match.group(2)), 1)
    except ValueError:
        return None


def _coerce_int(raw) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float) and raw.is_integer():
        return int(raw)
    if isinstance(raw, str) and raw.strip().lstrip('-').isdigit():
        return int(raw.strip())
    return None


def _coerce_bool(raw, default: bool = False) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        lower = raw.strip().lower()
        if lower in {'true', '1', 'yes', 'sim', 'on'}:
            return True
        if lower in {'false', '0', 'no', 'nao', 'não', 'off'}:
            return False
    return bool(raw)


def _normalize_owner_filter(raw: str | None) -> str:
    value = (raw or 'all').strip().lower()
    aliases = {
        'all': 'all',
        'todos': 'all',
        'lar': 'all',
        'household': 'all',
        'self': 'self',
        'eu': 'self',
        'spouse': 'spouse',
        'esposa': 'spouse',
        'conjuge': 'spouse',
        'cônjuge': 'spouse',
        'shared': 'shared',
        'conjunto': 'shared',
        'casal': 'shared',
    }
    return aliases.get(value, 'all')


class ToolExecutor:
    """Executes allow-listed AI tools strictly inside a single Household."""

    def __init__(
        self,
        *,
        household: Household,
        user,
        default_month: date | None = None,
    ):
        self.household = household
        self.user = user
        self.default_month = normalize_month(default_month or timezone.localdate())
        self.sources: list[dict] = []
        self.actions: list[dict] = []
        self.tools_used: list[str] = []
        self._source_keys: set[tuple[str, str, str]] = set()
        self._handlers = {
            'get_bank_balances': self.get_bank_balances,
            'get_month_summary': self.get_month_summary,
            'search_plan_items': self.search_plan_items,
            'get_plan_item_detail': self.get_plan_item_detail,
            'get_cards_and_projection': self.get_cards_and_projection,
            'get_card_statement_charges': self.get_card_statement_charges,
            'get_credit_limits': self.get_credit_limits,
            'get_categories_and_pending': self.get_categories_and_pending,
            'categorize_merchant': self.categorize_merchant,
            'run_smart_categorization': self.run_smart_categorization,
            'list_card_recurring_rules': self.list_card_recurring_rules,
            'create_card_recurring_rule': self.create_card_recurring_rule,
            'manage_card_recurring_rule': self.manage_card_recurring_rule,
            'archive_plan_item': self.archive_plan_item,
            'get_openfinance_status': self.get_openfinance_status,
            'create_plan_item': self.create_plan_item,
            'update_month_amount': self.update_month_amount,
            'mark_item_paid': self.mark_item_paid,
        }

    def _add_source(self, source_type: str, label: str, url: str) -> None:
        key = (source_type, label, url)
        if key not in self._source_keys:
            self._source_keys.add(key)
            self.sources.append({'type': source_type, 'label': label, 'url': url})

    def _record_tool(self, name: str) -> None:
        if name not in self.tools_used:
            self.tools_used.append(name)

    def _resolve_financial_owner(self, owner_param: str | None) -> FinancialOwner | None:
        owners = list(
            FinancialOwner.objects.filter(household=self.household, is_active=True).order_by('id')
        )
        if not owners:
            return None

        mapped_type = _normalize_owner_filter(owner_param or 'shared')
        if mapped_type in {FinancialOwner.SELF, FinancialOwner.SPOUSE, FinancialOwner.SHARED}:
            for candidate in owners:
                if candidate.type == mapped_type:
                    return candidate

        if owner_param:
            target_norm = normalize_text(owner_param)
            for candidate in owners:
                if normalize_text(candidate.name) == target_norm:
                    return candidate

        for candidate in owners:
            if candidate.type == FinancialOwner.SHARED:
                return candidate
        return owners[0]

    def execute(self, name: str, args: dict | None = None) -> dict:
        if not isinstance(name, str) or name not in self._handlers:
            return {
                'error': (
                    f'Ferramenta não permitida ou desconhecida: {name}. '
                    'Operações destrutivas ou em lote não são permitidas.'
                )
            }
        safe_args = args if isinstance(args, dict) else {}
        self._record_tool(name)
        try:
            return self._handlers[name](**safe_args)
        except TypeError:
            return {'error': f'Parâmetros inválidos para a ferramenta {name}.'}

    def get_month_summary(self, month: str | None = None, owner: str = 'all') -> dict:
        target_month = parse_month_param(month, fallback=self.default_month)
        owner_param = _normalize_owner_filter(owner)
        snapshot = build_month_snapshot(
            household=self.household,
            month=target_month,
            owner_param=owner_param,
        )
        month_key = snapshot['month_key']
        self._add_source('summary', f'Resumo {month_key}', f'/plano/?mes={month_key}')

        return {
            'month': month_key,
            'month_label': snapshot['month_label'],
            'owner': owner_param,
            'is_historical': snapshot['is_historical'],
            'planning_start_month': snapshot['planning_start_key'] or None,
            'ytd_balance': (
                f"{snapshot['ytd_balance']:.2f}"
                if snapshot['ytd_balance'] is not None
                else None
            ),
            'ytd_balance_fmt': (
                format_brl_number(snapshot['ytd_balance'])
                if snapshot['ytd_balance'] is not None
                else None
            ),
            'ytd_span_label': snapshot['ytd_span_label'],
            'income_total': f"{snapshot['income_total']:.2f}",
            'income_total_fmt': format_brl_number(snapshot['income_total']),
            'expenses_total': f"{snapshot['expenses_total']:.2f}",
            'expenses_total_fmt': format_brl_number(snapshot['expenses_total']),
            'paid_total': f"{snapshot['paid_total']:.2f}",
            'paid_total_fmt': format_brl_number(snapshot['paid_total']),
            'remaining_total': f"{snapshot['remaining_total']:.2f}",
            'remaining_total_fmt': format_brl_number(snapshot['remaining_total']),
            'surplus': f"{snapshot['surplus']:.2f}",
            'surplus_fmt': format_brl_number(snapshot['surplus']),
            'paid_pct': snapshot['paid_pct'],
            'paid_count': snapshot['paid_count'],
            'open_count': snapshot['open_count'],
            'cards_total': f"{snapshot['cards_total']:.2f}",
            'cards_total_fmt': format_brl_number(snapshot['cards_total']),
            'breakdown': [
                {
                    'code': row['code'],
                    'label': row['label'],
                    'total': f"{row['total']:.2f}",
                    'total_fmt': format_brl_number(row['total']),
                    'pct': row['pct'],
                }
                for row in snapshot['breakdown']
            ],
        }

    def search_plan_items(
        self,
        query: str | None = None,
        debt_type: str | None = None,
        owner: str = 'all',
        direction: str | None = None,
        month: str | None = None,
    ) -> dict:
        target_month = parse_month_param(month, fallback=self.default_month)
        month_key = f'{target_month:%Y-%m}'
        owner_param = _normalize_owner_filter(owner)

        snapshot = build_month_snapshot(
            household=self.household,
            month=target_month,
            owner_param='all',
        )
        resolved_by_id = {
            row.item.pk: row for row in (*snapshot['income_rows'], *snapshot['expense_rows'])
        }

        qs = (
            MonthlyPlanItem.objects.filter(household=self.household, is_active=True)
            .select_related('financial_owner')
            .order_by('sort_order', 'due_day', 'name')
        )
        if owner_param in {FinancialOwner.SELF, FinancialOwner.SPOUSE, FinancialOwner.SHARED}:
            qs = qs.filter(financial_owner__type=owner_param)
        if direction in {MonthlyPlanItem.EXPENSE, MonthlyPlanItem.INCOME}:
            qs = qs.filter(direction=direction)
        valid_debt_types = MonthlyPlanItem.EXPENSE_DEBT_TYPES | MonthlyPlanItem.INCOME_DEBT_TYPES
        if debt_type in valid_debt_types:
            qs = qs.filter(debt_type=debt_type)

        norm_query = normalize_text(query) if query else ''
        matched: list[dict] = []

        for item in qs:
            if norm_query:
                haystack = normalize_text(f'{item.name} {item.notes}')
                if norm_query not in haystack:
                    continue
            elif not item.applies_to_month(target_month):
                continue

            row = resolved_by_id.get(item.pk)
            if row is not None:
                amount = row.amount
                is_paid = row.is_paid
                installment = row.installment_short or None
            else:
                amount = quantize_money(item.default_amount)
                is_paid = False
                inst = item.installment_number_for(target_month)
                installment = f'{inst[0]}/{inst[1]}' if inst else None

            self._add_source('item', item.name, f'/plano/itens/{item.pk}/editar/')
            matched.append(
                {
                    'id': item.pk,
                    'name': item.name,
                    'direction': item.direction,
                    'debt_type': item.debt_type,
                    'owner': item.financial_owner.type,
                    'owner_name': item.financial_owner.name,
                    'due_day': item.due_day,
                    'amount': f'{amount:.2f}',
                    'amount_fmt': format_brl_number(amount),
                    'is_paid': is_paid,
                    'installment': installment,
                }
            )
            if len(matched) >= MAX_SEARCH_RESULTS:
                break

        return {
            'month': month_key,
            'count': len(matched),
            'items': matched,
        }

    def get_plan_item_detail(self, item_id: int) -> dict:
        coerced_id = _coerce_int(item_id)
        if coerced_id is None:
            return {'error': 'ID de item inválido.'}

        item = (
            MonthlyPlanItem.objects.select_related('financial_owner')
            .filter(household=self.household, pk=coerced_id)
            .first()
        )
        if item is None:
            return {'error': 'Item não encontrado neste Lar.'}

        entries = list(
            MonthlyEntry.objects.filter(household=self.household, item=item)
            .order_by('month')[:24]
        )
        self._add_source('item', item.name, f'/plano/itens/{item.pk}/editar/')

        return {
            'id': item.pk,
            'name': item.name,
            'direction': item.direction,
            'debt_type': item.debt_type,
            'debt_type_label': item.get_debt_type_display(),
            'owner': item.financial_owner.type,
            'owner_name': item.financial_owner.name,
            'due_day': item.due_day,
            'default_amount': f'{item.default_amount:.2f}',
            'default_amount_fmt': format_brl_number(item.default_amount),
            'percentage_of_income': (
                f'{item.percentage_of_income:.2f}'
                if item.percentage_of_income is not None
                else None
            ),
            'start_month': f'{item.start_month:%Y-%m}',
            'end_month': f'{item.end_month:%Y-%m}' if item.end_month else None,
            'total_installments': item.total_installments,
            'starting_installment': item.starting_installment,
            'notes': item.notes,
            'is_active': item.is_active,
            'entries': [
                {
                    'month': f'{entry.month:%Y-%m}',
                    'amount': f'{entry.amount:.2f}' if entry.amount is not None else None,
                    'amount_fmt': (
                        format_brl_number(entry.amount) if entry.amount is not None else None
                    ),
                    'is_paid': entry.is_paid,
                    'notes': entry.notes,
                }
                for entry in entries
            ],
        }

    def get_cards_and_projection(
        self,
        month: str | None = None,
        months_count: int = 6,
        owner: str = 'all',
    ) -> dict:
        target_month = parse_month_param(month, fallback=self.default_month)
        month_key = f'{target_month:%Y-%m}'
        owner_param = _normalize_owner_filter(owner)
        coerced_count = _coerce_int(months_count)
        safe_count = max(1, min(12, coerced_count if coerced_count is not None else 6))

        cards_ctx = build_cards_and_debts(
            household=self.household,
            month=target_month,
            owner_param=owner_param,
        )
        proj_ctx = build_projection_matrix(
            household=self.household,
            start_month=target_month,
            months_count=safe_count,
            owner_param=owner_param,
        )

        self._add_source('cards', f'Cartões {month_key}', f'/plano/cartoes/?mes={month_key}')
        self._add_source('projection', 'Projeção mensal', f'/plano/projecao/?mes={month_key}')

        cards_by_owner: dict[str, list[dict]] = {}
        for owner_name, card_list in cards_ctx['cards_by_owner'].items():
            cards_by_owner[owner_name] = [
                {
                    'id': entry['item'].pk,
                    'name': entry['item'].name,
                    'due_day': entry['item'].due_day,
                    'current_amount': f"{entry['current']['amount']:.2f}",
                    'current_amount_fmt': format_brl_number(entry['current']['amount']),
                    'is_paid': entry['current']['is_paid'],
                    'future_total': f"{entry['future_total']:.2f}",
                    'future_total_fmt': format_brl_number(entry['future_total']),
                }
                for entry in card_list
            ]

        projection_months = [
            {
                'month': point['key'],
                'label': point['label'],
                'income': f"{point['income']:.2f}",
                'income_fmt': format_brl_number(point['income']),
                'expenses': f"{point['expenses']:.2f}",
                'expenses_fmt': format_brl_number(point['expenses']),
                'surplus': f"{point['surplus']:.2f}",
                'surplus_fmt': format_brl_number(point['surplus']),
            }
            for point in proj_ctx['chart_series']
        ]

        turnaround = next(
            (
                {
                    'month': point['key'],
                    'label': point['label'],
                    'surplus': f"{point['surplus']:.2f}",
                    'surplus_fmt': format_brl_number(point['surplus']),
                }
                for point in proj_ctx['chart_series']
                if point['surplus'] >= ZERO and point['expenses'] > ZERO
            ),
            None,
        )

        return {
            'month': month_key,
            'owner': owner_param,
            'cards_current_total': f"{cards_ctx['cards_current_total']:.2f}",
            'cards_current_total_fmt': format_brl_number(cards_ctx['cards_current_total']),
            'cards_future_total': f"{cards_ctx['cards_future_total']:.2f}",
            'cards_future_total_fmt': format_brl_number(cards_ctx['cards_future_total']),
            'cards_count': cards_ctx['cards_count'],
            'cards_by_owner': cards_by_owner,
            'other_debts_monthly': f"{cards_ctx['other_debts_monthly']:.2f}",
            'other_debts_monthly_fmt': format_brl_number(cards_ctx['other_debts_monthly']),
            'projection': projection_months,
            'turnaround_month': turnaround,
        }

    def create_plan_item(
        self,
        name: str = '',
        direction: str = '',
        debt_type: str = '',
        default_amount=None,
        due_day: int | None = None,
        owner: str = 'shared',
        start_month: str | None = None,
        end_month: str | None = None,
        total_installments: int | None = None,
        starting_installment: int = 1,
        percentage_of_income=None,
        notes: str = '',
        paid_this_month: bool = False,
    ) -> dict:
        clean_name = re.sub(r'\s+', ' ', (name or '').strip())
        if not clean_name:
            return {
                'needs_clarification': True,
                'missing': ['name'],
                'message': 'Informe o nome do item para lançar no plano.',
            }

        clean_direction = (direction or '').strip().lower()
        if clean_direction not in {MonthlyPlanItem.EXPENSE, MonthlyPlanItem.INCOME}:
            return {
                'needs_clarification': True,
                'missing': ['direction'],
                'message': "Informe se o item é uma saída ('expense') ou entrada ('income').",
            }

        clean_debt_type = (debt_type or '').strip().lower()
        if clean_direction == MonthlyPlanItem.INCOME:
            if not clean_debt_type:
                clean_debt_type = MonthlyPlanItem.INCOME_FIXED
            elif clean_debt_type not in MonthlyPlanItem.INCOME_DEBT_TYPES:
                return {
                    'error': (
                        'Tipo inválido para entrada. Use income_fixed ou income_extra.'
                    )
                }
        elif clean_debt_type not in MonthlyPlanItem.EXPENSE_DEBT_TYPES:
            return {
                'needs_clarification': True,
                'missing': ['debt_type'],
                'message': (
                    'Informe o tipo da saída: card, installment, loan, fixed, variable '
                    'ou auto_percent.'
                ),
            }

        # Never invent missing monetary amounts or percentages
        if clean_debt_type == MonthlyPlanItem.AUTO_PERCENT:
            if percentage_of_income is None or str(percentage_of_income).strip() == '':
                return {
                    'needs_clarification': True,
                    'missing': ['percentage_of_income'],
                    'message': 'Informe o percentual da renda (ex: 10%) para essa regra automática.',
                }
            try:
                parsed_pct = parse_exact_decimal(percentage_of_income)
            except ValueError as exc:
                return {'error': str(exc)}
            parsed_amount = ZERO
        else:
            if default_amount is None or str(default_amount).strip() == '':
                return {
                    'needs_clarification': True,
                    'missing': ['default_amount'],
                    'message': (
                        f'Qual é o valor em reais de "{clean_name}"? '
                        'Não posso estimar valores ausentes.'
                    ),
                }
            try:
                parsed_amount = parse_exact_decimal(default_amount)
            except ValueError as exc:
                return {'error': str(exc)}
            parsed_pct = None

        # Deduplication inside household by normalized name + direction
        target_norm = normalize_text(clean_name)
        existing_items = MonthlyPlanItem.objects.filter(
            household=self.household,
            is_active=True,
            direction=clean_direction,
        )
        for existing in existing_items:
            if normalize_text(existing.name) == target_norm:
                self._add_source('item', existing.name, f'/plano/itens/{existing.pk}/editar/')
                return {
                    'deduplicated': True,
                    'item_id': existing.pk,
                    'name': existing.name,
                    'message': 'Item ativo já existe no plano.',
                }

        financial_owner = self._resolve_financial_owner(owner)
        if financial_owner is None:
            return {'error': 'Nenhum titular financeiro ativo encontrado neste Lar.'}

        if start_month:
            parsed_start = parse_strict_month(start_month)
            if parsed_start is None:
                return {
                    'needs_clarification': True,
                    'missing': ['start_month'],
                    'message': 'Informe o mês inicial no formato AAAA-MM.',
                }
        else:
            parsed_start = self.default_month

        parsed_end = None
        if end_month:
            parsed_end = parse_strict_month(end_month)
            if parsed_end is None:
                return {
                    'needs_clarification': True,
                    'missing': ['end_month'],
                    'message': 'Informe o mês final no formato AAAA-MM.',
                }

        parsed_due_day = _coerce_int(due_day) if due_day is not None else None
        parsed_total_inst = (
            _coerce_int(total_installments) if total_installments is not None else None
        )
        parsed_start_inst = _coerce_int(starting_installment)
        if parsed_start_inst is None:
            parsed_start_inst = 1

        item = MonthlyPlanItem(
            household=self.household,
            created_by=self.user,
            financial_owner=financial_owner,
            name=clean_name[:120],
            direction=clean_direction,
            debt_type=clean_debt_type,
            due_day=parsed_due_day,
            default_amount=parsed_amount,
            percentage_of_income=parsed_pct,
            start_month=parsed_start,
            end_month=parsed_end,
            total_installments=parsed_total_inst,
            starting_installment=parsed_start_inst,
            notes=(notes or '').strip()[:240],
        )
        try:
            item.full_clean()
        except ValidationError as exc:
            first_msg = next(iter(exc.messages), 'Dados inválidos para o item.')
            return {'error': first_msg}
        item.save()

        mark_paid = _coerce_bool(paid_this_month, default=False)
        if mark_paid:
            entry, _ = MonthlyEntry.objects.get_or_create(
                household=self.household,
                item=item,
                month=normalize_month(item.start_month),
            )
            entry.is_paid = True
            entry.paid_at = timezone.now()
            entry.full_clean()
            entry.save()

        month_key = f'{item.start_month:%Y-%m}'
        self.actions.append(
            {
                'type': 'created',
                'item_id': item.pk,
                'label': f'Lançado: {item.name}',
                'url': f'/plano/?mes={month_key}',
            }
        )
        self._add_source('item', item.name, f'/plano/itens/{item.pk}/editar/')

        return {
            'created': True,
            'item_id': item.pk,
            'name': item.name,
            'direction': item.direction,
            'debt_type': item.debt_type,
            'owner': item.financial_owner.type,
            'default_amount': f'{item.default_amount:.2f}',
            'default_amount_fmt': format_brl_number(item.default_amount),
            'start_month': month_key,
            'end_month': f'{item.end_month:%Y-%m}' if item.end_month else None,
            'paid_this_month': mark_paid,
        }

    def update_month_amount(self, item_id: int, month: str, amount: str) -> dict:
        coerced_id = _coerce_int(item_id)
        if coerced_id is None:
            return {'error': 'ID de item inválido.'}

        item = MonthlyPlanItem.objects.filter(
            household=self.household,
            pk=coerced_id,
            is_active=True,
        ).first()
        if item is None:
            return {'error': 'Item ativo não encontrado neste Lar.'}

        target_month = parse_strict_month(month)
        if target_month is None:
            return {
                'needs_clarification': True,
                'missing': ['month'],
                'message': 'Informe o mês no formato AAAA-MM.',
            }

        try:
            parsed_amount = parse_exact_decimal(amount)
        except ValueError as exc:
            return {'error': str(exc)}

        entry, _ = MonthlyEntry.objects.get_or_create(
            household=self.household,
            item=item,
            month=target_month,
        )
        entry.amount = parsed_amount
        try:
            entry.full_clean()
        except ValidationError as exc:
            return {'error': next(iter(exc.messages), 'Valor inválido.')}
        entry.save()

        month_key = f'{target_month:%Y-%m}'
        fmt = format_brl_number(parsed_amount)
        self.actions.append(
            {
                'type': 'updated_amount',
                'item_id': item.pk,
                'label': f'{item.name} ({month_key}): R$ {fmt}',
                'url': f'/plano/?mes={month_key}',
            }
        )
        self._add_source('item', item.name, f'/plano/itens/{item.pk}/editar/')

        return {
            'updated': True,
            'item_id': item.pk,
            'name': item.name,
            'month': month_key,
            'amount': f'{parsed_amount:.2f}',
            'amount_fmt': fmt,
        }

    def mark_item_paid(
        self,
        item_id: int,
        month: str,
        is_paid: bool = True,
    ) -> dict:
        coerced_id = _coerce_int(item_id)
        if coerced_id is None:
            return {'error': 'ID de item inválido.'}

        item = MonthlyPlanItem.objects.filter(
            household=self.household,
            pk=coerced_id,
            is_active=True,
        ).first()
        if item is None:
            return {'error': 'Item ativo não encontrado neste Lar.'}

        target_month = parse_strict_month(month)
        if target_month is None:
            return {
                'needs_clarification': True,
                'missing': ['month'],
                'message': 'Informe o mês no formato AAAA-MM.',
            }

        paid_flag = _coerce_bool(is_paid, default=True)
        entry, _ = MonthlyEntry.objects.get_or_create(
            household=self.household,
            item=item,
            month=target_month,
        )
        entry.is_paid = paid_flag
        entry.paid_at = timezone.now() if paid_flag else None
        entry.full_clean()
        entry.save()

        month_key = f'{target_month:%Y-%m}'
        status_label = 'Pago' if paid_flag else 'Em aberto'
        self.actions.append(
            {
                'type': 'marked_paid' if paid_flag else 'marked_unpaid',
                'item_id': item.pk,
                'label': f'{item.name} ({month_key}) marcado como {status_label}',
                'url': f'/plano/?mes={month_key}',
            }
        )
        self._add_source('item', item.name, f'/plano/itens/{item.pk}/editar/')

        return {
            'updated': True,
            'item_id': item.pk,
            'name': item.name,
            'month': month_key,
            'is_paid': paid_flag,
        }

    def get_card_statement_charges(
        self,
        item_id: int | None = None,
        card_query: str | None = None,
        month: str | None = None,
        owner: str | None = 'all',
        category: str | None = None,
        query: str | None = None,
    ) -> dict:
        target_month = parse_month_param(month, fallback=self.default_month)
        month_key = f'{target_month:%Y-%m}'
        owner_filter = _normalize_owner_filter(owner)

        cards_qs = MonthlyPlanItem.objects.filter(
            household=self.household,
            debt_type=MonthlyPlanItem.CARD,
            is_active=True,
        ).select_related('financial_owner')
        if owner_filter in {FinancialOwner.SELF, FinancialOwner.SPOUSE}:
            cards_qs = cards_qs.filter(financial_owner__type=owner_filter)

        coerced_id = _coerce_int(item_id) if item_id is not None else None
        if coerced_id is not None:
            cards_qs = cards_qs.filter(pk=coerced_id)

        selected_cards = list(cards_qs.order_by('id'))
        if card_query:
            norm_card = normalize_text(card_query)
            selected_cards = [
                c for c in selected_cards if norm_card in normalize_text(c.name)
            ]

        charges_qs = CardStatementCharge.objects.filter(
            household=self.household,
            item__in=selected_cards,
            bill_month=target_month,
        ).select_related('item', 'item__financial_owner')

        matched = []
        norm_q = normalize_text(query) if query else ''
        norm_cat = normalize_text(category) if category else ''
        total_amount = ZERO
        posted_total = ZERO
        forecast_inst_total = ZERO
        forecast_rec_total = ZERO
        for ch in charges_qs:
            if norm_cat and norm_cat not in normalize_text(ch.category):
                continue
            if norm_q and (
                norm_q not in normalize_text(ch.description)
                and norm_q not in normalize_text(ch.category)
            ):
                continue
            total_amount += ch.amount
            if ch.recurring_rule_id:
                forecast_rec_total += ch.amount
            elif ch.is_projected:
                forecast_inst_total += ch.amount
            else:
                posted_total += ch.amount
            matched.append(
                {
                    'item_id': ch.item_id,
                    'card_name': ch.item.name,
                    'owner_name': ch.item.financial_owner.name,
                    'date': f'{ch.transaction_date:%Y-%m-%d}',
                    'description': ch.description,
                    'category': ch.category,
                    'amount': f'{ch.amount:.2f}',
                    'amount_fmt': format_brl_number(ch.amount),
                    'installment': ch.installment_short,
                    'is_projected': ch.is_projected,
                    'is_recurring_forecast': bool(ch.recurring_rule_id),
                }
            )

        self._add_source(
            'cards',
            f'Faturas e gastos ({month_key})',
            f'/plano/faturas/?mes={month_key}',
        )

        return {
            'month': month_key,
            'owner': owner_filter,
            'charges_count': len(matched),
            'charges_total': f'{quantize_money(total_amount):.2f}',
            'charges_total_fmt': format_brl_number(quantize_money(total_amount)),
            'posted_total_fmt': format_brl_number(quantize_money(posted_total)),
            'forecast_installments_total_fmt': format_brl_number(
                quantize_money(forecast_inst_total)
            ),
            'forecast_recurring_total_fmt': format_brl_number(
                quantize_money(forecast_rec_total)
            ),
            'charges': matched[:40],
        }

    def get_credit_limits(
        self,
        month: str | None = None,
        owner: str | None = 'all',
    ) -> dict:
        target_month = parse_month_param(month, fallback=self.default_month)
        month_key = f'{target_month:%Y-%m}'
        clean_owner = _normalize_owner_filter(owner)
        if clean_owner not in {'all', 'self', 'spouse'}:
            clean_owner = 'all'

        cards_ctx = build_cards_and_debts(
            household=self.household,
            month=target_month,
            owner_param=clean_owner,
        )
        summary = cards_ctx['limits_summary']
        total = summary['total']

        by_owner = [
            {
                'owner': grp['owner_name'],
                'owner_param': grp['owner_param'],
                'cards_count': grp['cards_count'],
                'cards_with_limit_count': grp['cards_with_limit_count'],
                'has_limit': grp['has_limit'],
                'credit_limit_fmt': format_brl_number(grp['credit_limit']),
                'used_amount_fmt': format_brl_number(grp['used_amount']),
                'pending_forecast_fmt': format_brl_number(grp['pending_forecast']),
                'free_after_forecast_fmt': format_brl_number(grp['free_after_forecast']),
                'utilization_pct': grp['utilization_pct'],
            }
            for grp in summary['by_owner']
        ]
        by_card = [
            {
                'id': c['id'],
                'name': c['name'],
                'owner': c['owner_short'],
                'has_limit': c['has_limit'],
                'credit_limit_fmt': format_brl_number(c['credit_limit']),
                'used_amount_fmt': format_brl_number(c['used_amount']),
                'pending_forecast_fmt': format_brl_number(c['pending_forecast']),
                'free_after_forecast_fmt': format_brl_number(c['free_after_forecast']),
                'utilization_pct': c['utilization_pct'],
                'closing_day': c['closing_day'],
                'due_day': c['due_day'],
                'best_purchase_day': c['best_purchase_day'],
            }
            for c in cards_ctx['limits_display_cards']
        ]

        self._add_source(
            'cards',
            f'Limites de crédito ({month_key})',
            f'/plano/cartoes/?mes={month_key}',
        )
        return {
            'month': month_key,
            'owner': clean_owner,
            'total': {
                'cards_count': total['cards_count'],
                'cards_with_limit_count': total['cards_with_limit_count'],
                'has_limit': total['has_limit'],
                'credit_limit': f"{total['credit_limit']:.2f}",
                'credit_limit_fmt': format_brl_number(total['credit_limit']),
                'used_amount': f"{total['used_amount']:.2f}",
                'used_amount_fmt': format_brl_number(total['used_amount']),
                'pending_forecast': f"{total['pending_forecast']:.2f}",
                'pending_forecast_fmt': format_brl_number(total['pending_forecast']),
                'free_after_forecast': f"{total['free_after_forecast']:.2f}",
                'free_after_forecast_fmt': format_brl_number(total['free_after_forecast']),
                'utilization_pct': total['utilization_pct'],
            },
            'by_owner': by_owner,
            'by_card': by_card,
        }

    def get_categories_and_pending(
        self,
        month: str | None = None,
        owner: str | None = 'all',
        include_historical: bool = False,
    ) -> dict:
        target_month = parse_month_param(month, fallback=self.default_month)
        month_key = f'{target_month:%Y-%m}'
        clean_owner = _normalize_owner_filter(owner)
        if clean_owner not in {'all', 'self', 'spouse'}:
            clean_owner = 'all'

        hub = build_categories_hub(
            household=self.household,
            month=target_month,
            owner_param=clean_owner,
            include_historical=_coerce_bool(include_historical, default=False),
        )
        pending_groups = [
            {
                'pattern': g['pattern'],
                'sample_description': g['sample_description'],
                'raw_category': g['raw_category'],
                'charges_count': g['charges_count'],
                'total_amount': f"{quantize_money(g['total_amount']):.2f}",
                'total_amount_fmt': format_brl_number(quantize_money(g['total_amount'])),
                'cards_summary': g['cards_summary'],
                'owners': [b['label'] for b in g['owner_badges']],
                'suggested_categories': g['suggested_categories'],
            }
            for g in hub['pending_groups'][:25]
        ]
        category_totals = [
            {
                'name': c['name'],
                'total_fmt': format_brl_number(quantize_money(c['total'])),
                'pct': c['pct'],
                'count': c['count'],
            }
            for c in hub['category_cards']
        ]
        rules = [
            {
                'id': r.pk,
                'match_pattern': r.match_pattern,
                'category': r.category,
                'source': r.source,
                'matched_count': getattr(r, 'matched_count', 0),
            }
            for r in hub['rules'][:25]
        ]

        self._add_source(
            'categories',
            'Categorias e triagem',
            f'/plano/categorias/?mes={month_key}',
        )
        return {
            'month': month_key,
            'owner': clean_owner,
            'canonical_categories': list(CANONICAL_CATEGORIES),
            'pending_groups_count': hub['pending_groups_count'],
            'pending_charges_count': hub['pending_charges_count'],
            'pending_total_fmt': format_brl_number(quantize_money(hub['pending_total'])),
            'total_charges_count': hub['total_charges_count'],
            'categorized_charges_count': hub['categorized_charges_count'],
            'categorized_pct': hub['categorized_pct'],
            'pending_groups': pending_groups,
            'category_totals': category_totals,
            'rules_count': len(hub['rules']),
            'rules': rules,
        }

    def categorize_merchant(
        self,
        pattern: str,
        category: str,
        apply_to_merchant: bool = True,
        owner: str | None = 'all',
    ) -> dict:
        raw_pat = (pattern or '').strip()
        clean_pat = extract_merchant_pattern(raw_pat) or normalize_merchant_text(raw_pat)
        if len(clean_pat) < 3:
            return {'error': 'Informe um estabelecimento válido (mínimo 3 letras).'}

        canon_map = {normalize_text(c): c for c in CANONICAL_CATEGORIES}
        canonical_cat = canon_map.get(normalize_text(category or ''))
        if not canonical_cat:
            return {
                'error': 'Categoria inválida. Use uma das categorias oficiais do Lar.',
                'allowed_categories': list(CANONICAL_CATEGORIES),
            }

        clean_owner = _normalize_owner_filter(owner)
        if clean_owner not in {'all', 'self', 'spouse'}:
            clean_owner = 'all'
        learn = _coerce_bool(apply_to_merchant, default=True)

        charges = list(
            category_charges_for_owner(
                household=self.household,
                owner_param=clean_owner,
            ).select_related('item')
        )
        matched = []
        for ch in charges:
            norm_desc = normalize_merchant_text(ch.description)
            if clean_pat in norm_desc or norm_desc in clean_pat:
                matched.append(ch)

        if matched:
            result = apply_manual_charge_category(
                household=self.household,
                user=self.user,
                charge=matched[0],
                additional_charges=matched[1:],
                category=canonical_cat,
                apply_to_merchant=learn,
            )
            updated_count = result['updated_count']
            rule_saved = result['rule_saved']
        elif learn:
            CardCategoryRule.objects.update_or_create(
                household=self.household,
                match_pattern=clean_pat,
                defaults={
                    'category': canonical_cat,
                    'source': CardCategoryRule.SOURCE_MANUAL,
                    'created_by': self.user,
                },
            )
            updated_count = 0
            rule_saved = True
        else:
            return {
                'error': f'Nenhuma compra encontrada para "{raw_pat}" neste Lar.',
            }

        progress = build_categories_progress(
            household=self.household,
            owner_param=clean_owner,
        )
        self.actions.append(
            {
                'type': 'categorize_merchant',
                'pattern': clean_pat,
                'category': canonical_cat,
                'updated_count': updated_count,
                'label': f'{clean_pat} → {canonical_cat} ({updated_count} compra(s))',
            }
        )
        self._add_source('categories', 'Categorias e triagem', '/plano/categorias/')
        return {
            'updated': True,
            'pattern': clean_pat,
            'category': canonical_cat,
            'updated_count': updated_count,
            'rule_saved': rule_saved,
            'pending_groups_count': progress['pending_groups_count'],
            'pending_charges_count': progress['pending_charges_count'],
            'categorized_pct': progress['categorized_pct'],
        }

    def run_smart_categorization(self, use_ai: bool = True) -> dict:
        result = recategorize_household_charges(
            household=self.household,
            user=self.user,
            use_ai=_coerce_bool(use_ai, default=True),
        )
        self.actions.append(
            {
                'type': 'smart_categorize',
                'updated_count': result['updated_count'],
                'label': (
                    f"Organização inteligente: {result['updated_count']} compra(s) atualizada(s)"
                ),
            }
        )
        self._add_source('categories', 'Categorias e triagem', '/plano/categorias/')
        return result

    def list_card_recurring_rules(
        self,
        month: str | None = None,
        owner: str | None = 'all',
        card_query: str | None = None,
    ) -> dict:
        target_month = parse_month_param(month, fallback=self.default_month)
        month_key = f'{target_month:%Y-%m}'
        clean_owner = _normalize_owner_filter(owner)
        if clean_owner not in {'all', 'self', 'spouse'}:
            clean_owner = 'all'

        detail = build_card_expenses_detail(
            household=self.household,
            month=target_month,
            owner_param=clean_owner,
        )
        norm_card = normalize_text(card_query) if card_query else ''
        rules = []
        for row in detail['recurring_rules']:
            rule = row['rule']
            if norm_card and norm_card not in normalize_text(rule.item.name):
                continue
            rules.append(
                {
                    'id': rule.pk,
                    'name': rule.name,
                    'card_name': rule.item.name,
                    'owner': row['owner_name'],
                    'expected_amount_fmt': format_brl_number(rule.expected_amount),
                    'currency_code': rule.currency_code,
                    'foreign_amount_fmt': (
                        format_brl_number(rule.foreign_amount)
                        if rule.foreign_amount is not None
                        else ''
                    ),
                    'expected_day': rule.expected_day,
                    'total_installments': rule.total_installments,
                    'month_status': row['month_status'],
                    'month_status_label': row['month_status_label'],
                    'is_active': rule.is_active,
                    'is_dismissed': rule.is_dismissed,
                    'auto_detected': rule.auto_detected,
                }
            )

        self._add_source(
            'cards',
            f'Assinaturas e previstos ({month_key})',
            f'/plano/faturas/?mes={month_key}',
        )
        return {
            'month': month_key,
            'owner': clean_owner,
            'rules_count': len(rules),
            'recurring_active_monthly_total_fmt': format_brl_number(
                detail['recurring_active_monthly_total']
            ),
            'rules': rules,
        }

    def create_card_recurring_rule(
        self,
        card_query: str,
        name: str,
        expected_amount,
        currency_code: str = 'BRL',
        expected_day: int | None = None,
        total_installments: int | None = None,
        start_month: str | None = None,
        purchase_date: str | None = None,
    ) -> dict:
        clean_name = re.sub(r'\s+', ' ', (name or '').strip())[:120]
        if not clean_name:
            return {'error': 'Informe o nome da assinatura ou compra prevista.'}

        cards = list(
            MonthlyPlanItem.objects.filter(
                household=self.household,
                debt_type=MonthlyPlanItem.CARD,
                is_active=True,
            ).select_related('financial_owner')
        )
        norm_q = normalize_text(card_query or '')
        matches = [c for c in cards if norm_q and norm_q in normalize_text(c.name)]
        if len(matches) != 1:
            return {
                'error': (
                    'Cartão não encontrado ou ambíguo. Informe exatamente qual cartão.'
                ),
                'available_cards': [
                    f'{c.name} ({c.financial_owner.name})' for c in cards
                ],
            }
        card = matches[0]

        try:
            amount_dec = parse_exact_decimal(expected_amount)
        except ValueError as exc:
            return {'error': str(exc)}
        if amount_dec <= ZERO:
            return {'error': 'O valor previsto deve ser maior que zero.'}

        cur = (currency_code or 'BRL').strip().upper()[:8]
        if cur not in {'BRL', 'USD'}:
            cur = 'BRL'
        foreign_amt = amount_dec if cur == 'USD' else None
        brl_amt = (
            quantize_money(amount_dec * USD_FORECAST_RATE)
            if cur == 'USD'
            else amount_dec
        )

        day_val = _coerce_int(expected_day) if expected_day is not None else None
        if day_val is None:
            day_val = card.due_day or 10
        day_val = max(1, min(31, day_val))

        inst_val = (
            _coerce_int(total_installments) if total_installments is not None else None
        )
        parsed_start = parse_strict_month(start_month) if start_month else None
        parsed_purchase = None
        if purchase_date and isinstance(purchase_date, str):
            try:
                parsed_purchase = date.fromisoformat(purchase_date.strip())
            except ValueError:
                return {'error': 'Data da compra inválida (use AAAA-MM-DD).'}
        if inst_val is not None and parsed_start is None and parsed_purchase is None:
            parsed_start = determine_open_cycle_month(card, self.default_month)

        pattern = CardRecurringRule.normalize_pattern(clean_name)
        if not pattern:
            return {'error': 'Não foi possível gerar identificador para esta compra.'}

        rule = CardRecurringRule(
            household=self.household,
            item=card,
            name=clean_name,
            match_pattern=pattern,
            currency_code=cur,
            foreign_amount=foreign_amt,
            expected_amount=brl_amt,
            expected_day=day_val,
            purchase_date=parsed_purchase,
            start_month=parsed_start,
            total_installments=inst_val,
            auto_detected=False,
            is_active=True,
            is_dismissed=False,
        )
        try:
            rule.full_clean()
        except ValidationError as exc:
            return {'error': 'Dados inválidos.', 'details': exc.message_dict}

        with db_transaction.atomic():
            saved_rule, created = CardRecurringRule.objects.update_or_create(
                household=self.household,
                item=card,
                match_pattern=rule.match_pattern,
                defaults={
                    'name': rule.name,
                    'currency_code': rule.currency_code,
                    'foreign_amount': rule.foreign_amount,
                    'expected_amount': rule.expected_amount,
                    'expected_day': rule.expected_day,
                    'purchase_date': rule.purchase_date,
                    'start_month': rule.start_month,
                    'total_installments': rule.total_installments,
                    'auto_detected': False,
                    'is_active': True,
                    'is_dismissed': False,
                },
            )
            open_cycle = determine_open_cycle_month(card, self.default_month)
            reconcile_card_recurring_forecasts(
                household=self.household,
                plan_item=card,
                open_cycle_month=open_cycle,
            )

        self.actions.append(
            {
                'type': 'create_card_recurring_rule',
                'rule_id': saved_rule.pk,
                'label': (
                    f'{saved_rule.name} ({card.name}) — '
                    f'R$ {format_brl_number(saved_rule.expected_amount)}'
                ),
            }
        )
        self._add_source('cards', 'Faturas e gastos', '/plano/faturas/')
        return {
            'created': created,
            'rule_id': saved_rule.pk,
            'name': saved_rule.name,
            'card_name': card.name,
            'expected_amount_fmt': format_brl_number(saved_rule.expected_amount),
            'currency_code': saved_rule.currency_code,
            'total_installments': saved_rule.total_installments,
        }

    def manage_card_recurring_rule(
        self,
        rule_id: int,
        action: str,
        month: str | None = None,
    ) -> dict:
        coerced_id = _coerce_int(rule_id)
        if coerced_id is None:
            return {'error': 'ID da regra inválido.'}
        rule = (
            CardRecurringRule.objects.filter(
                household=self.household,
                pk=coerced_id,
            )
            .select_related('item')
            .first()
        )
        if rule is None:
            return {'error': 'Regra prevista não encontrada neste Lar.'}

        clean_action = (action or '').strip().lower()
        now_skipped = None
        if clean_action == 'pause':
            rule.is_active = False
            rule.is_dismissed = True
            rule.save(update_fields=['is_active', 'is_dismissed', 'updated_at'])
            label = f'Pausada: {rule.name}'
        elif clean_action == 'resume':
            rule.is_active = True
            rule.is_dismissed = False
            rule.save(update_fields=['is_active', 'is_dismissed', 'updated_at'])
            label = f'Reativada: {rule.name}'
        elif clean_action == 'skip_month':
            target_month = parse_month_param(month, fallback=self.default_month)
            now_skipped = rule.toggle_skip_month(target_month)
            status_word = 'Dispensada' if now_skipped else 'Restaurada'
            label = f'{status_word} em {target_month:%Y-%m}: {rule.name}'
        else:
            return {'error': "Ação inválida. Use 'pause', 'resume' ou 'skip_month'."}

        open_cycle = determine_open_cycle_month(rule.item, self.default_month)
        reconcile_card_recurring_forecasts(
            household=self.household,
            plan_item=rule.item,
            open_cycle_month=open_cycle,
        )
        self.actions.append(
            {'type': 'manage_card_recurring_rule', 'rule_id': rule.pk, 'label': label}
        )
        self._add_source('cards', 'Faturas e gastos', '/plano/faturas/')
        return {
            'updated': True,
            'rule_id': rule.pk,
            'name': rule.name,
            'action': clean_action,
            'is_active': rule.is_active,
            'is_dismissed': rule.is_dismissed,
            'skipped_month': now_skipped,
        }

    def archive_plan_item(self, item_id: int) -> dict:
        coerced_id = _coerce_int(item_id)
        if coerced_id is None:
            return {'error': 'ID inválido.'}
        item = MonthlyPlanItem.objects.filter(
            household=self.household,
            pk=coerced_id,
        ).first()
        if item is None:
            return {'error': 'Item não encontrado neste Lar.'}
        item.is_active = False
        item.save(update_fields=['is_active', 'updated_at'])
        self.actions.append(
            {
                'type': 'archive_plan_item',
                'item_id': item.pk,
                'label': f'Arquivado: {item.name}',
            }
        )
        self._add_source('month', 'Mês atual', '/plano/')
        return {'archived': True, 'item_id': item.pk, 'name': item.name}

    def get_bank_balances(self, owner: str = 'all') -> dict:
        clean_owner = (owner or 'all').strip().lower()
        if clean_owner not in {'all', 'self', 'spouse'}:
            clean_owner = 'all'
        summary = build_bank_balances_summary(
            household=self.household,
            owner_param=clean_owner,
        )
        self._add_source('balances', 'Saldos em conta', '/plano/')
        return {
            'total_balance': f"{summary['total_balance']:.2f}",
            'total_balance_fmt': format_brl_number(summary['total_balance']),
            'has_synced_balance': summary['has_synced_balance'],
            'accounts_count': summary['accounts_count'],
            'synced_count': summary['synced_count'],
            'last_updated_label': summary['last_updated_label'],
            'by_owner': [
                {
                    'owner_key': b['owner_key'],
                    'owner_label': b['owner_label'],
                    'total_balance': f"{b['total_balance']:.2f}",
                    'total_balance_fmt': format_brl_number(b['total_balance']),
                    'accounts_count': b['accounts_count'],
                    'has_synced_balance': b['has_synced_balance'],
                }
                for b in summary['by_owner']
            ],
            'accounts': [
                {
                    'bank_name': a['bank_name'],
                    'subtype_label': a['subtype_label'],
                    'owner_label': a['owner_label'],
                    'balance': f"{a['balance']:.2f}" if a['balance'] is not None else None,
                    'balance_fmt': (
                        format_brl_number(a['balance']) if a['balance'] is not None else None
                    ),
                    'updated_label': a['updated_label'],
                }
                for a in summary['accounts']
            ],
        }

    def get_openfinance_status(self) -> dict:
        items = list(
            PluggyItem.objects.filter(household=self.household).order_by(
                'owner_profile', 'connector_name'
            )
        )
        links_by_item = {}
        for link in PluggyAccountLink.objects.filter(
            household=self.household,
            pluggy_subtype='CREDIT_CARD',
        ):
            links_by_item[link.item_id] = links_by_item.get(link.item_id, 0) + 1

        connections = [
            {
                'connector_name': item.connector_name,
                'owner_profile': item.owner_profile,
                'owner_label': item.get_owner_profile_display(),
                'status': item.status,
                'linked_cards_count': links_by_item.get(item.pk, 0),
                'last_synced_at': (
                    item.last_synced_at.isoformat() if item.last_synced_at else None
                ),
            }
            for item in items
        ]
        self._add_source('connections', 'Conexões Open Finance', '/plano/conexoes/')
        return {
            'connections_count': len(connections),
            'linked_cards_total': sum(links_by_item.values()),
            'connections': connections,
        }

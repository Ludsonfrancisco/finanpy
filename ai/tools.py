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
from django.utils import timezone

from households.models import FinancialOwner, Household
from planner.models import (
    CardStatementCharge,
    MonthlyEntry,
    MonthlyPlanItem,
    normalize_month,
)
from planner.services import (
    ZERO,
    build_cards_and_debts,
    build_month_snapshot,
    build_projection_matrix,
    parse_month_param,
    quantize_money,
)
from planner.templatetags.planner_tags import format_brl_number

MAX_SEARCH_RESULTS = 25

TOOL_DECLARATIONS: list[dict] = [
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
            '(estabelecimento, data, categoria, parcela e valor). Use quando o usuário '
            'perguntar no que gastou em um cartão específico.'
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
                'query': {
                    'type': 'STRING',
                    'description': 'Filtro pelo nome do estabelecimento ou categoria (opcional).',
                },
            },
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
            'get_month_summary': self.get_month_summary,
            'search_plan_items': self.search_plan_items,
            'get_plan_item_detail': self.get_plan_item_detail,
            'get_cards_and_projection': self.get_cards_and_projection,
            'get_card_statement_charges': self.get_card_statement_charges,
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
        query: str | None = None,
    ) -> dict:
        target_month = parse_month_param(month, fallback=self.default_month)
        month_key = f'{target_month:%Y-%m}'

        cards_qs = MonthlyPlanItem.objects.filter(
            household=self.household,
            debt_type=MonthlyPlanItem.CARD,
            is_active=True,
        ).select_related('financial_owner')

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
        ).select_related('item')

        matched = []
        norm_q = normalize_text(query) if query else ''
        total_amount = ZERO
        for ch in charges_qs:
            if norm_q and (
                norm_q not in normalize_text(ch.description)
                and norm_q not in normalize_text(ch.category)
            ):
                continue
            total_amount += ch.amount
            matched.append(
                {
                    'item_id': ch.item_id,
                    'card_name': ch.item.name,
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
            'charges_count': len(matched),
            'charges_total': f'{quantize_money(total_amount):.2f}',
            'charges_total_fmt': format_brl_number(quantize_money(total_amount)),
            'charges': matched[:40],
        }

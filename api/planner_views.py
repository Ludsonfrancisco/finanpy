import re
import unicodedata
from datetime import date
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from ai.assistant import run_assistant_turn
from api.authentication import DeviceTokenAuthentication
from api.mcp_auth import EnvApiTokenAuthentication
from api.models import DeviceSession
from households.models import FinancialOwner
from households.services import ensure_household_for_user
from planner.models import MonthlyEntry, MonthlyPlanItem, normalize_month
from planner.services import (
    ZERO,
    ResolvedRow,
    build_bank_balances_summary,
    build_cards_and_debts,
    build_month_snapshot,
    build_projection_matrix,
    get_default_active_month,
    parse_month_param,
    quantize_money,
    resolve_month_rows,
    resolve_owner,
)

MONTH_KEY_RE = re.compile(r'^\d{4}-\d{2}$')
VALID_OWNER_FILTERS = {'all', 'self', 'spouse', 'shared'}
VALID_OWNER_TYPES = {
    FinancialOwner.SELF,
    FinancialOwner.SPOUSE,
    FinancialOwner.SHARED,
}
VALID_DIRECTIONS = {MonthlyPlanItem.INCOME, MonthlyPlanItem.EXPENSE}
VALID_DEBT_TYPES = {choice[0] for choice in MonthlyPlanItem.DEBT_TYPE_CHOICES}


def _fmt_money(value: Decimal | None) -> str:
    if value is None:
        return '0.00'
    return f'{quantize_money(value):.2f}'


def _resolve_household(request):
    auth = getattr(request, 'auth', None)
    if isinstance(auth, DeviceSession):
        return auth.household
    household = getattr(request, 'household', None)
    if household is not None:
        return household
    return ensure_household_for_user(request.user)


def _clean_owner_filter(raw: str | None) -> str:
    value = (raw or 'all').strip().lower()
    return value if value in VALID_OWNER_FILTERS else 'all'


def _normalize_item_name(name: str) -> str:
    decomposed = unicodedata.normalize('NFKD', name or '')
    ascii_folded = ''.join(ch for ch in decomposed if not unicodedata.combining(ch))
    return ' '.join(ascii_folded.lower().split())


def _parse_strict_month(raw: str | None) -> date:
    text = (raw or '').strip()
    if not MONTH_KEY_RE.match(text):
        raise ValueError('Mês inválido. Use o formato AAAA-MM.')
    year_str, month_str = text.split('-')
    try:
        return date(int(year_str), int(month_str), 1)
    except ValueError as exc:
        raise ValueError('Mês inválido. Use o formato AAAA-MM.') from exc


def _parse_non_negative_decimal(raw, *, field_label: str = 'valor') -> Decimal:
    if raw is None or isinstance(raw, bool):
        raise ValueError(f'Informe um {field_label} numérico válido.')
    text = str(raw).strip().replace('R$', '').replace(' ', '')
    if not text:
        raise ValueError(f'Informe um {field_label} numérico válido.')
    if ',' in text and '.' in text:
        text = text.replace('.', '').replace(',', '.')
    elif ',' in text:
        text = text.replace(',', '.')
    try:
        value = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f'O {field_label} informado é inválido.') from exc
    if not value.is_finite():
        raise ValueError(f'O {field_label} informado é inválido.')
    if value < ZERO:
        raise ValueError(f'O {field_label} não pode ser negativo.')
    return quantize_money(value)


def _parse_optional_int(raw, *, field_label: str) -> int | None:
    if raw is None or raw == '':
        return None
    if isinstance(raw, bool):
        raise ValueError(f'{field_label} inválido.')
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f'{field_label} inválido.') from exc


def _serialize_item(item: MonthlyPlanItem) -> dict:
    return {
        'id': item.id,
        'uuid': str(item.uuid),
        'name': item.name,
        'direction': item.direction,
        'direction_label': item.get_direction_display(),
        'debt_type': item.debt_type,
        'debt_type_label': item.get_debt_type_display(),
        'owner': item.financial_owner.type,
        'owner_name': item.financial_owner.name,
        'due_day': item.due_day,
        'default_amount': _fmt_money(item.default_amount),
        'percentage_of_income': (
            _fmt_money(item.percentage_of_income)
            if item.percentage_of_income is not None
            else None
        ),
        'start_month': f'{item.start_month:%Y-%m}',
        'end_month': f'{item.end_month:%Y-%m}' if item.end_month else None,
        'total_installments': item.total_installments,
        'starting_installment': item.starting_installment,
        'notes': item.notes,
        'is_active': item.is_active,
        'is_pluggy_linked': item.pluggy_account_link_id is not None,
    }


def _serialize_resolved_row(row: ResolvedRow) -> dict:
    item = row.item
    return {
        'id': item.id,
        'uuid': str(item.uuid),
        'name': item.name,
        'direction': item.direction,
        'debt_type': item.debt_type,
        'debt_type_label': item.get_debt_type_display(),
        'owner': item.financial_owner.type,
        'owner_name': item.financial_owner.name,
        'due_day': item.due_day,
        'due_label': row.due_label,
        'amount': _fmt_money(row.amount),
        'default_amount': _fmt_money(item.default_amount),
        'is_paid': row.is_paid,
        'is_override': row.is_override,
        'is_auto_calculated': row.is_auto_calculated,
        'percentage_of_income': (
            _fmt_money(item.percentage_of_income)
            if item.percentage_of_income is not None
            else None
        ),
        'installment_current': row.installment_current,
        'installment_total': row.installment_total,
        'installment_label': row.installment_label,
        'notes': item.notes,
        'is_pluggy_linked': item.pluggy_account_link_id is not None,
    }


def _serialize_entry(entry: MonthlyEntry) -> dict:
    return {
        'id': entry.id,
        'month': f'{entry.month:%Y-%m}',
        'amount': _fmt_money(entry.amount) if entry.amount is not None else None,
        'is_paid': entry.is_paid,
        'paid_at': entry.paid_at.isoformat() if entry.paid_at else None,
        'notes': entry.notes,
        'updated_at': entry.updated_at.isoformat(),
    }


def _validation_error_response(exc: DjangoValidationError) -> Response:
    if hasattr(exc, 'message_dict'):
        fields = {field: list(messages) for field, messages in exc.message_dict.items()}
        first_msg = next(
            (messages[0] for messages in fields.values() if messages),
            'Verifique os campos enviados.',
        )
        return Response(
            {'error': first_msg, 'fields': fields},
            status=status.HTTP_400_BAD_REQUEST,
        )
    message = exc.messages[0] if exc.messages else 'Verifique os campos enviados.'
    return Response({'error': message}, status=status.HTTP_400_BAD_REQUEST)


class PlannerBaseApiView(APIView):
    # EnvApiTokenAuthentication returns None when the Bearer token does not
    # match LAR_FINANCE_API_TOKEN so DeviceTokenAuthentication handles device
    # sessions seamlessly without modifying api/authentication.py.
    authentication_classes = [EnvApiTokenAuthentication, DeviceTokenAuthentication]
    permission_classes = [IsAuthenticated]


class PlannerSummaryApiView(PlannerBaseApiView):
    def get(self, request):
        household = _resolve_household(request)
        month = parse_month_param(
            request.GET.get('mes'), fallback=get_default_active_month(household)
        )
        owner_param = _clean_owner_filter(request.GET.get('owner'))
        snapshot = build_month_snapshot(
            household=household,
            month=month,
            owner_param=owner_param,
        )
        balances = build_bank_balances_summary(
            household=household,
            owner_param=owner_param,
        )
        return Response(
            {
                'month': snapshot['month_key'],
                'month_label': snapshot['month_label'],
                'owner': snapshot['owner_filter'],
                'bank_balance_total': (
                    _fmt_money(balances['total_balance'])
                    if balances['has_synced_balance']
                    else None
                ),
                'bank_accounts_count': balances['accounts_count'],
                'bank_balance_updated_at': balances['last_updated_iso'] or None,
                'is_historical': snapshot['is_historical'],
                'planning_start_month': snapshot['planning_start_key'] or None,
                'ytd_balance': (
                    _fmt_money(snapshot['ytd_balance'])
                    if snapshot['ytd_balance'] is not None
                    else None
                ),
                'ytd_span_label': snapshot['ytd_span_label'],
                'ytd_months_count': snapshot['ytd_months_count'],
                'income_total': _fmt_money(snapshot['income_total']),
                'expenses_total': _fmt_money(snapshot['expenses_total']),
                'paid_total': _fmt_money(snapshot['paid_total']),
                'remaining_total': _fmt_money(snapshot['remaining_total']),
                'surplus': _fmt_money(snapshot['surplus']),
                'paid_pct': snapshot['paid_pct'],
                'paid_count': snapshot['paid_count'],
                'open_count': snapshot['open_count'],
                'cards_total': _fmt_money(snapshot['cards_total']),
                'breakdown': [
                    {
                        'code': b['code'],
                        'label': b['label'],
                        'total': _fmt_money(b['total']),
                        'pct': b['pct'],
                    }
                    for b in snapshot['breakdown']
                ],
                'income_rows': [
                    _serialize_resolved_row(r) for r in snapshot['income_rows']
                ],
                'expense_rows': [
                    _serialize_resolved_row(r) for r in snapshot['expense_rows']
                ],
            }
        )


class PlannerBalancesApiView(PlannerBaseApiView):
    """Read-only endpoint returning real cash balances from Open Finance bank links."""

    def get(self, request):
        household = _resolve_household(request)
        owner_param = _clean_owner_filter(request.GET.get('owner'))
        summary = build_bank_balances_summary(
            household=household,
            owner_param=owner_param,
        )
        return Response(
            {
                'total_balance': _fmt_money(summary['total_balance']),
                'is_negative': summary['is_negative'],
                'has_synced_balance': summary['has_synced_balance'],
                'accounts_count': summary['accounts_count'],
                'synced_count': summary['synced_count'],
                'has_multiple_owners': summary['has_multiple_owners'],
                'last_updated_at': summary['last_updated_iso'] or None,
                'last_updated_label': summary['last_updated_label'],
                'by_owner': [
                    {
                        'owner_key': b['owner_key'],
                        'owner_label': b['owner_label'],
                        'total_balance': _fmt_money(b['total_balance']),
                        'is_negative': b['is_negative'],
                        'has_synced_balance': b['has_synced_balance'],
                        'accounts_count': b['accounts_count'],
                        'synced_count': b['synced_count'],
                    }
                    for b in summary['by_owner']
                ],
                'accounts': [
                    {
                        'id': a['id'],
                        'bank_name': a['bank_name'],
                        'abbr': a['abbr'],
                        'subtype': a['subtype'],
                        'subtype_label': a['subtype_label'],
                        'owner_key': a['owner_key'],
                        'owner_label': a['owner_label'],
                        'balance': (
                            _fmt_money(a['balance'])
                            if a['balance'] is not None
                            else None
                        ),
                        'is_negative': a['is_negative'],
                        'updated_at': a['updated_iso'] or None,
                        'updated_label': a['updated_label'],
                    }
                    for a in summary['accounts']
                ],
            }
        )


class PlannerItemsApiView(PlannerBaseApiView):
    def get(self, request):
        household = _resolve_household(request)
        month = parse_month_param(
            request.GET.get('mes'), fallback=get_default_active_month(household)
        )
        owner_param = _clean_owner_filter(request.GET.get('owner'))
        query = (request.GET.get('q') or '').strip()
        debt_type = (request.GET.get('debt_type') or '').strip()
        direction = (request.GET.get('direction') or '').strip()

        all_items = list(
            MonthlyPlanItem.objects.filter(household=household, is_active=True)
            .select_related('financial_owner', 'pluggy_account_link')
        )
        entries_qs = MonthlyEntry.objects.filter(household=household, month=month)
        entries_map = {(e.item_id, normalize_month(e.month)): e for e in entries_qs}
        _, _, household_income_total = resolve_month_rows(
            items=all_items,
            entries=entries_map,
            month=month,
        )

        qs = MonthlyPlanItem.objects.filter(
            household=household,
            is_active=True,
        ).select_related('financial_owner', 'pluggy_account_link')

        owner = resolve_owner(household, owner_param)
        if owner is not None:
            qs = qs.filter(financial_owner=owner)
        if query:
            qs = qs.filter(Q(name__icontains=query) | Q(notes__icontains=query))
        if debt_type in VALID_DEBT_TYPES:
            qs = qs.filter(debt_type=debt_type)
        if direction in VALID_DIRECTIONS:
            qs = qs.filter(direction=direction)

        matched_items = list(qs)
        inc_rows, exp_rows, _ = resolve_month_rows(
            items=matched_items,
            entries=entries_map,
            month=month,
            household_income_total=household_income_total,
        )
        resolved_by_id = {row.item.id: row for row in inc_rows + exp_rows}

        serialized = []
        for item in matched_items:
            row = resolved_by_id.get(item.id)
            data = _serialize_item(item)
            if row is not None:
                data.update(
                    {
                        'applies_to_month': True,
                        'month': f'{month:%Y-%m}',
                        'month_amount': _fmt_money(row.amount),
                        'is_paid': row.is_paid,
                        'is_override': row.is_override,
                        'is_auto_calculated': row.is_auto_calculated,
                        'installment_current': row.installment_current,
                        'installment_total': row.installment_total,
                        'installment_label': row.installment_label,
                    }
                )
            else:
                data.update(
                    {
                        'applies_to_month': False,
                        'month': f'{month:%Y-%m}',
                        'month_amount': _fmt_money(ZERO),
                        'is_paid': False,
                        'is_override': False,
                        'is_auto_calculated': False,
                        'installment_current': None,
                        'installment_total': None,
                        'installment_label': '',
                    }
                )
            serialized.append(data)

        return Response(
            {
                'month': f'{month:%Y-%m}',
                'count': len(serialized),
                'items': serialized,
            }
        )

    def post(self, request):
        household = _resolve_household(request)
        data = request.data if isinstance(request.data, dict) else {}

        name = str(data.get('name') or '').strip()
        if not name:
            return Response(
                {'error': 'Informe o nome do item.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if len(name) > 120:
            return Response(
                {'error': 'O nome deve ter no máximo 120 caracteres.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        direction = (
            str(data.get('direction') or MonthlyPlanItem.EXPENSE).strip().lower()
        )
        if direction not in VALID_DIRECTIONS:
            return Response(
                {'error': 'Direção inválida. Use "expense" ou "income".'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        raw_debt_type = data.get('debt_type')
        if raw_debt_type is None or str(raw_debt_type).strip() == '':
            debt_type = (
                MonthlyPlanItem.INCOME_FIXED
                if direction == MonthlyPlanItem.INCOME
                else MonthlyPlanItem.FIXED
            )
        else:
            debt_type = str(raw_debt_type).strip().lower()
            if debt_type not in VALID_DEBT_TYPES:
                return Response(
                    {'error': 'Tipo de dívida ou entrada inválido.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        raw_amount = data.get('default_amount', '0.00')
        if raw_amount is None or raw_amount == '':
            default_amount = ZERO
        else:
            try:
                default_amount = _parse_non_negative_decimal(
                    raw_amount,
                    field_label='valor padrão',
                )
            except ValueError as exc:
                return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        raw_pct = data.get('percentage_of_income')
        percentage_of_income = None
        if raw_pct is not None and raw_pct != '':
            try:
                percentage_of_income = _parse_non_negative_decimal(
                    raw_pct,
                    field_label='percentual',
                )
            except ValueError as exc:
                return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        try:
            due_day = _parse_optional_int(
                data.get('due_day'),
                field_label='Dia de vencimento',
            )
            total_installments = _parse_optional_int(
                data.get('total_installments'),
                field_label='Total de parcelas',
            )
            starting_installment = _parse_optional_int(
                data.get('starting_installment'),
                field_label='Parcela inicial',
            )
        except ValueError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        if starting_installment is None:
            starting_installment = 1

        raw_start_month = data.get('start_month')
        if raw_start_month is None or str(raw_start_month).strip() == '':
            start_month = normalize_month(timezone.localdate())
        else:
            try:
                start_month = _parse_strict_month(str(raw_start_month))
            except ValueError as exc:
                return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        raw_end_month = data.get('end_month')
        if raw_end_month is None or str(raw_end_month).strip() == '':
            end_month = None
        else:
            try:
                end_month = _parse_strict_month(str(raw_end_month))
            except ValueError as exc:
                return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        owner_raw = str(data.get('owner') or FinancialOwner.SHARED).strip().lower()
        if owner_raw not in VALID_OWNER_TYPES:
            return Response(
                {'error': 'Titular inválido. Use "self", "spouse" ou "shared".'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        financial_owner = (
            FinancialOwner.objects.filter(
                household=household,
                type=owner_raw,
                is_active=True,
            ).first()
            or FinancialOwner.objects.filter(
                household=household,
                is_active=True,
            )
            .order_by('pk')
            .first()
        )
        if financial_owner is None:
            return Response(
                {'error': 'Nenhum titular ativo disponível neste Lar.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        raw_paid_this_month = data.get('paid_this_month', False)
        if not isinstance(raw_paid_this_month, bool):
            return Response(
                {'error': 'O campo paid_this_month deve ser booleano.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        notes = str(data.get('notes') or '').strip()
        if len(notes) > 240:
            return Response(
                {'error': 'As observações devem ter no máximo 240 caracteres.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        normalized_target = _normalize_item_name(name)
        existing_items = (
            MonthlyPlanItem.objects.filter(
                household=household,
                direction=direction,
                is_active=True,
            )
            .select_related('financial_owner', 'pluggy_account_link')
            .order_by('pk')
        )
        for existing in existing_items:
            if _normalize_item_name(existing.name) == normalized_target:
                return Response(
                    {'deduplicated': True, 'item': _serialize_item(existing)},
                    status=status.HTTP_200_OK,
                )

        item = MonthlyPlanItem(
            household=household,
            created_by=request.user,
            financial_owner=financial_owner,
            name=name,
            direction=direction,
            debt_type=debt_type,
            due_day=due_day,
            default_amount=default_amount,
            percentage_of_income=percentage_of_income,
            start_month=start_month,
            end_month=end_month,
            total_installments=total_installments,
            starting_installment=starting_installment,
            notes=notes,
        )
        try:
            item.full_clean()
        except DjangoValidationError as exc:
            return _validation_error_response(exc)

        with transaction.atomic():
            item.save()
            if raw_paid_this_month:
                entry = MonthlyEntry(
                    household=household,
                    item=item,
                    month=normalize_month(item.start_month),
                    is_paid=True,
                    paid_at=timezone.now(),
                )
                entry.full_clean()
                entry.save()

        return Response(
            {'deduplicated': False, 'item': _serialize_item(item)},
            status=status.HTTP_201_CREATED,
        )


class PlannerItemDetailApiView(PlannerBaseApiView):
    def get(self, request, item_id):
        household = _resolve_household(request)
        item = get_object_or_404(
            MonthlyPlanItem.objects.select_related(
                'financial_owner',
                'pluggy_account_link',
            ),
            pk=item_id,
            household=household,
        )
        entries = MonthlyEntry.objects.filter(
            household=household,
            item=item,
        ).order_by('month')
        return Response(
            {
                'item': _serialize_item(item),
                'entries': [_serialize_entry(entry) for entry in entries],
            }
        )


class PlannerProjectionApiView(PlannerBaseApiView):
    def get(self, request):
        household = _resolve_household(request)
        start_month = parse_month_param(
            request.GET.get('mes'), fallback=get_default_active_month(household)
        )
        owner_param = _clean_owner_filter(request.GET.get('owner'))

        raw_months = request.GET.get('meses')
        if raw_months is None or raw_months == '':
            months_count = 6
        else:
            try:
                months_count = int(raw_months)
            except (TypeError, ValueError):
                return Response(
                    {'error': 'Parâmetro "meses" deve ser um inteiro entre 1 e 24.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if not (1 <= months_count <= 24):
                return Response(
                    {'error': 'Parâmetro "meses" deve ficar entre 1 e 24.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        matrix = build_projection_matrix(
            household=household,
            start_month=start_month,
            months_count=months_count,
            owner_param=owner_param,
        )

        months_summary = [
            {
                'month': header['key'],
                'label': header['label'],
                'year': header['year'],
                'income': _fmt_money(matrix['totals_incomes'][idx]),
                'expenses': _fmt_money(matrix['totals_expenses'][idx]),
                'surplus': _fmt_money(matrix['totals_surplus'][idx]),
                'running_balance': _fmt_money(matrix['totals_running_balance'][idx]),
            }
            for idx, header in enumerate(matrix['month_headers'])
        ]

        def serialize_matrix_rows(rows):
            result = []
            for row in rows:
                cells = []
                for cell in row['cells']:
                    if cell is None:
                        cells.append(None)
                    else:
                        cells.append(
                            {
                                'month': f'{cell.month:%Y-%m}',
                                'amount': _fmt_money(cell.amount),
                                'is_paid': cell.is_paid,
                                'is_override': cell.is_override,
                                'installment': cell.installment_short or None,
                            }
                        )
                result.append(
                    {
                        'item': _serialize_item(row['item']),
                        'cells': cells,
                    }
                )
            return result

        return Response(
            {
                'start_month': f'{start_month:%Y-%m}',
                'months_count': months_count,
                'owner': matrix['owner_filter'],
                'months': months_summary,
                'totals': {
                    'incomes': [_fmt_money(v) for v in matrix['totals_incomes']],
                    'expenses': [_fmt_money(v) for v in matrix['totals_expenses']],
                    'surplus': [_fmt_money(v) for v in matrix['totals_surplus']],
                    'running_balance': [
                        _fmt_money(v) for v in matrix['totals_running_balance']
                    ],
                },
                'income_matrix': serialize_matrix_rows(matrix['income_matrix']),
                'expense_matrix': serialize_matrix_rows(matrix['expense_matrix']),
            }
        )


class PlannerCardsApiView(PlannerBaseApiView):
    def get(self, request):
        household = _resolve_household(request)
        month = parse_month_param(
            request.GET.get('mes'), fallback=get_default_active_month(household)
        )
        owner_param = _clean_owner_filter(request.GET.get('owner'))
        ctx = build_cards_and_debts(
            household=household,
            month=month,
            owner_param=owner_param,
        )

        cards_by_owner = {}
        for owner_name, cards in ctx['cards_by_owner'].items():
            cards_by_owner[owner_name] = [
                {
                    'item': _serialize_item(card['item']),
                    'abbr': card['abbr'],
                    'current': {
                        'month': card['current']['key'],
                        'label': card['current']['label'],
                        'amount': _fmt_money(card['current']['amount']),
                        'is_paid': card['current']['is_paid'],
                    },
                    'series': [
                        {
                            'month': pt['key'],
                            'label': pt['label'],
                            'amount': _fmt_money(pt['amount']),
                            'is_paid': pt['is_paid'],
                        }
                        for pt in card['series']
                    ],
                    'future_total': _fmt_money(card['future_total']),
                    'is_auto': card['is_auto'],
                }
                for card in cards
            ]

        other_debts = [
            {
                'item': _serialize_item(debt['item']),
                'amount': _fmt_money(debt['amount']),
                'is_paid': debt['is_paid'],
                'installment_current': debt['installment_current'],
                'installment_total': debt['installment_total'],
                'remaining_installments': debt['remaining_installments'],
                'progress_pct': debt['progress_pct'],
                'end_label': debt['end_label'],
            }
            for debt in ctx['other_debts']
        ]

        return Response(
            {
                'month': ctx['month_key'],
                'month_label': ctx['month_label'],
                'owner': ctx['owner_filter'],
                'cards_current_total': _fmt_money(ctx['cards_current_total']),
                'cards_future_total': _fmt_money(ctx['cards_future_total']),
                'cards_count': ctx['cards_count'],
                'cards_by_owner': cards_by_owner,
                'other_debts_monthly': _fmt_money(ctx['other_debts_monthly']),
                'other_debts': other_debts,
            }
        )


class PlannerEntryPaidApiView(PlannerBaseApiView):
    def post(self, request, item_id, month_key):
        household = _resolve_household(request)
        try:
            month = _parse_strict_month(month_key)
        except ValueError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        data = request.data if isinstance(request.data, dict) else {}
        if 'is_paid' not in data or not isinstance(data['is_paid'], bool):
            return Response(
                {'error': 'Informe o campo booleano "is_paid" (true ou false).'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        is_paid = data['is_paid']

        item = get_object_or_404(
            MonthlyPlanItem,
            pk=item_id,
            household=household,
            is_active=True,
        )

        with transaction.atomic():
            entry, _ = MonthlyEntry.objects.get_or_create(
                household=household,
                item=item,
                month=month,
            )
            entry.is_paid = is_paid
            entry.paid_at = timezone.now() if is_paid else None
            try:
                entry.full_clean()
            except DjangoValidationError as exc:
                return _validation_error_response(exc)
            entry.save()

        snapshot = build_month_snapshot(household=household, month=month)
        return Response(
            {
                'item_id': item.pk,
                'item_name': item.name,
                'month': f'{month:%Y-%m}',
                'is_paid': entry.is_paid,
                'paid_at': entry.paid_at.isoformat() if entry.paid_at else None,
                'paid_total': _fmt_money(snapshot['paid_total']),
                'remaining_total': _fmt_money(snapshot['remaining_total']),
                'paid_pct': snapshot['paid_pct'],
                'open_count': snapshot['open_count'],
            }
        )


class PlannerEntryAmountApiView(PlannerBaseApiView):
    def post(self, request, item_id, month_key):
        household = _resolve_household(request)
        try:
            month = _parse_strict_month(month_key)
        except ValueError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        data = request.data if isinstance(request.data, dict) else {}
        if 'amount' not in data:
            return Response(
                {'error': 'Informe o campo "amount".'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            amount = _parse_non_negative_decimal(data['amount'], field_label='valor')
        except ValueError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        item = get_object_or_404(
            MonthlyPlanItem,
            pk=item_id,
            household=household,
            is_active=True,
        )

        with transaction.atomic():
            entry, _ = MonthlyEntry.objects.get_or_create(
                household=household,
                item=item,
                month=month,
            )
            entry.amount = amount
            try:
                entry.full_clean()
            except DjangoValidationError as exc:
                return _validation_error_response(exc)
            entry.save()

        snapshot = build_month_snapshot(household=household, month=month)
        return Response(
            {
                'item_id': item.pk,
                'item_name': item.name,
                'month': f'{month:%Y-%m}',
                'amount': _fmt_money(amount),
                'is_paid': entry.is_paid,
                'income_total': _fmt_money(snapshot['income_total']),
                'expenses_total': _fmt_money(snapshot['expenses_total']),
                'remaining_total': _fmt_money(snapshot['remaining_total']),
                'surplus': _fmt_money(snapshot['surplus']),
            }
        )


class PlannerAskApiView(PlannerBaseApiView):
    """Token-authenticated assistant endpoint for Apple Shortcuts (Mac & iPhone/Siri)."""

    def post(self, request):
        if not isinstance(request.data, dict):
            return Response(
                {'error': 'Formato de requisição inválido.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        raw_message = request.data.get('message')
        if not isinstance(raw_message, str) or not raw_message.strip():
            raw_message = request.data.get('text')
        if not isinstance(raw_message, str) or not raw_message.strip():
            return Response(
                {'error': 'Informe uma mensagem para o assistente.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        message = raw_message.strip()
        if len(message) > 1000:
            return Response(
                {'error': 'Mensagem muito longa (máximo 1000 caracteres).'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        raw_month = request.data.get('month')
        month_key = raw_month.strip() if isinstance(raw_month, str) and raw_month.strip() else None
        raw_history = request.data.get('history')
        history = raw_history if isinstance(raw_history, list) else None

        household = _resolve_household(request)
        result = run_assistant_turn(
            household=household,
            user=request.user,
            message=message,
            history=history,
            month_key=month_key,
        )
        return Response(result, status=status.HTTP_200_OK)

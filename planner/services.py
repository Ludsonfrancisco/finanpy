"""Pure domain calculations for the monthly financial planner.

All monetary arithmetic uses Decimal with explicit 0.01 rounding; floats are
never used for money (only for visual bar percentages).
"""

import os
from collections import Counter
from dataclasses import dataclass, replace
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from django.db.models import Count, QuerySet
from django.utils import timezone

from households.models import FinancialOwner, Household
from openfinance.models import PluggyAccountLink
from planner.card_recurring import (
    normalize_merchant_key,
    pattern_matches_description,
)
from planner.categorization import (
    CANONICAL_CATEGORIES,
    CANONICAL_CATEGORIES_SET,
    category_pattern_matches,
    extract_merchant_pattern,
    normalize_merchant_text,
)
from planner.models import (
    CardCategoryRule,
    CardRecurringRule,
    CardStatementCharge,
    MonthlyEntry,
    MonthlyPlanItem,
    add_months,
    normalize_month,
)

ZERO = Decimal('0.00')
HUNDRED = Decimal('100.00')

MONTH_SHORT_PT = {
    1: 'Jan',
    2: 'Fev',
    3: 'Mar',
    4: 'Abr',
    5: 'Mai',
    6: 'Jun',
    7: 'Jul',
    8: 'Ago',
    9: 'Set',
    10: 'Out',
    11: 'Nov',
    12: 'Dez',
}

MONTH_LONG_PT = {
    1: 'Janeiro',
    2: 'Fevereiro',
    3: 'Março',
    4: 'Abril',
    5: 'Maio',
    6: 'Junho',
    7: 'Julho',
    8: 'Agosto',
    9: 'Setembro',
    10: 'Outubro',
    11: 'Novembro',
    12: 'Dezembro',
}

DEBT_GROUP_META = {
    MonthlyPlanItem.CARD: ('Cartões', 'card'),
    MonthlyPlanItem.INSTALLMENT: ('Parcelas', 'installment'),
    MonthlyPlanItem.LOAN: ('Empréstimos', 'loan'),
    MonthlyPlanItem.FIXED: ('Fixas', 'fixed'),
    MonthlyPlanItem.VARIABLE: ('Variáveis', 'variable'),
    MonthlyPlanItem.AUTO_PERCENT: ('Regra automática', 'auto'),
}


def quantize_money(value: Decimal) -> Decimal:
    return value.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


def parse_month_param(raw: str | None, fallback: date | None = None) -> date:
    """Parse YYYY-MM query string safely into a normalized month-start date."""
    default_date = normalize_month(fallback or timezone.localdate())
    if not raw:
        return default_date
    parts = raw.strip().split('-')
    if len(parts) != 2:
        return default_date
    try:
        year = int(parts[0])
        month = int(parts[1])
        return date(year, month, 1)
    except (ValueError, TypeError):
        return default_date


def format_month_label(month: date) -> str:
    return f'{MONTH_LONG_PT[month.month]} de {month.year}'


def format_month_short(month: date) -> str:
    return MONTH_SHORT_PT[month.month]


def resolve_owner(household: Household, owner_param: str | None):
    """Map owner filter ('all'/'self'/'spouse'/'shared') to FinancialOwner or None."""
    if not owner_param or owner_param in {'all', 'household'}:
        return None
    owners = FinancialOwner.objects.filter(household=household, is_active=True)
    mapping = {
        'self': FinancialOwner.SELF,
        'spouse': FinancialOwner.SPOUSE,
        'shared': FinancialOwner.SHARED,
    }
    owner_type = mapping.get(owner_param)
    if owner_type:
        return owners.filter(type=owner_type).first()
    return None


@dataclass(frozen=True)
class ResolvedRow:
    item: MonthlyPlanItem
    month: date
    amount: Decimal
    is_paid: bool
    installment_current: int | None
    installment_total: int | None
    is_override: bool
    is_auto_calculated: bool
    recurring_forecast_amount: Decimal = ZERO
    recurring_forecast_count: int = 0
    posted_card_amount: Decimal | None = None

    @property
    def installment_label(self) -> str:
        if self.installment_current and self.installment_total:
            return f'Parcela {self.installment_current} de {self.installment_total}'
        return ''

    @property
    def installment_short(self) -> str:
        if self.installment_current and self.installment_total:
            return f'{self.installment_current}/{self.installment_total}'
        return ''

    @property
    def due_label(self) -> str:
        if self.item.debt_type == MonthlyPlanItem.AUTO_PERCENT:
            return 'Automático'
        if self.item.due_day:
            return f'Dia {self.item.due_day:02d}'
        return 'Sem dia'

    @property
    def type_badge(self) -> str:
        if self.installment_label:
            return self.installment_label
        return self.item.get_debt_type_display()


def _compact_brl(val: Decimal) -> str:
    """Format Decimal concisely for tiny chart axis labels (e.g. 8,5k or 649)."""
    amount = max(quantize_money(val), ZERO)
    if amount == ZERO:
        return '0'
    if amount >= Decimal('1000'):
        short = (amount / Decimal('1000')).quantize(
            Decimal('0.1'), rounding=ROUND_HALF_UP
        )
        return f'{short:.1f}k'.replace('.', ',')
    return f'{amount.quantize(Decimal("1"), rounding=ROUND_HALF_UP):.0f}'


def _base_items_qs(household: Household, owner: FinancialOwner | None) -> QuerySet:
    qs = (
        MonthlyPlanItem.objects.filter(household=household, is_active=True)
        .select_related('financial_owner', 'pluggy_account_link')
    )
    if owner is not None:
        qs = qs.filter(financial_owner=owner)
    return qs


def _entries_map(household: Household, months: list[date]) -> dict[tuple[int, date], MonthlyEntry]:
    entries = MonthlyEntry.objects.filter(
        household=household,
        month__in=months,
    )
    return {(e.item_id, normalize_month(e.month)): e for e in entries}


def resolve_month_rows(
    *,
    items: list[MonthlyPlanItem],
    entries: dict[tuple[int, date], MonthlyEntry],
    month: date,
    household_income_total: Decimal | None = None,
) -> tuple[list[ResolvedRow], list[ResolvedRow], Decimal]:
    """Resolve income and expense rows for a single month.

    Returns (income_rows, expense_rows, total_income_used_for_auto_percent).
    """
    target = normalize_month(month)
    income_rows: list[ResolvedRow] = []
    regular_expenses: list[ResolvedRow] = []
    auto_percent_items: list[MonthlyPlanItem] = []

    for item in items:
        if not item.applies_to_month(target):
            continue
        entry = entries.get((item.id, target))
        if item.direction == MonthlyPlanItem.INCOME:
            is_override = entry is not None and entry.amount is not None
            amount = entry.amount if is_override else item.default_amount
            income_rows.append(
                ResolvedRow(
                    item=item,
                    month=target,
                    amount=quantize_money(amount),
                    is_paid=bool(entry and entry.is_paid),
                    installment_current=None,
                    installment_total=None,
                    is_override=is_override,
                    is_auto_calculated=False,
                )
            )
        elif item.debt_type == MonthlyPlanItem.AUTO_PERCENT:
            auto_percent_items.append(item)
        else:
            is_override = entry is not None and entry.amount is not None
            amount = entry.amount if is_override else item.default_amount
            inst = item.installment_number_for(target)
            regular_expenses.append(
                ResolvedRow(
                    item=item,
                    month=target,
                    amount=quantize_money(amount),
                    is_paid=bool(entry and entry.is_paid),
                    installment_current=inst[0] if inst else None,
                    installment_total=inst[1] if inst else None,
                    is_override=is_override,
                    is_auto_calculated=False,
                )
            )

    local_income_total = sum((r.amount for r in income_rows), ZERO)
    base_for_percent = (
        household_income_total
        if household_income_total is not None
        else local_income_total
    )

    for item in auto_percent_items:
        entry = entries.get((item.id, target))
        is_override = entry is not None and entry.amount is not None
        if is_override:
            amount = entry.amount
        else:
            pct = item.percentage_of_income or ZERO
            amount = quantize_money(base_for_percent * pct / HUNDRED)
        regular_expenses.append(
            ResolvedRow(
                item=item,
                month=target,
                amount=quantize_money(amount),
                is_paid=bool(entry and entry.is_paid),
                installment_current=None,
                installment_total=None,
                is_override=is_override,
                is_auto_calculated=not is_override,
            )
        )

    income_rows.sort(
        key=lambda r: (
            1 if r.item.due_day is None else 0,
            r.item.due_day or 99,
            r.item.sort_order,
            r.item.name.lower(),
        )
    )
    regular_expenses.sort(
        key=lambda r: (
            1 if r.item.due_day is None else 0,
            r.item.due_day or 99,
            r.item.sort_order,
            r.item.name.lower(),
        )
    )
    return income_rows, regular_expenses, local_income_total


def _short_card_name(name: str) -> str:
    cleaned = (name or '').strip()
    for prefix in ('Cartão ', 'Cartao ', 'CARTÃO ', 'CARTAO '):
        if cleaned.startswith(prefix):
            cleaned = cleaned[len(prefix) :].strip()
            break
    return cleaned or name


def _card_skin(name: str) -> str:
    """Return a refined metallic card skin token (zero purple/violet)."""
    lowered = (name or '').lower()
    if 'nubank' in lowered:
        return 'skin-champagne'
    if 'inter' in lowered:
        return 'skin-copper'
    if 'mercado' in lowered:
        return 'skin-steel'
    if 'ita' in lowered:
        return 'skin-brass'
    return 'skin-obsidian'


def get_planning_start_month(household: Household | None) -> date | None:
    """Return normalized month-start date where the household's active annual cycle begins."""
    if household is None:
        return None
    raw = getattr(household, 'planning_start_month', None)
    return normalize_month(raw) if raw else None


def get_default_active_month(
    household: Household | None, today: date | None = None
) -> date:
    """Return the active default month, jumping forward to planning_start_month when set."""
    today_month = normalize_month(today or timezone.localdate())
    start = get_planning_start_month(household)
    if start is not None and today_month < start:
        return start
    return today_month


def is_historical_month(household: Household | None, month: date) -> bool:
    """Return True when `month` falls strictly before the household's active cycle start."""
    start = get_planning_start_month(household)
    return bool(start is not None and normalize_month(month) < start)


def _cycle_context(household: Household | None, target: date) -> dict:
    start = get_planning_start_month(household)
    historical = bool(start is not None and normalize_month(target) < start)
    prev_key = f'{add_months(start, -1):%Y-%m}' if start is not None else ''
    return {
        'is_historical': historical,
        'planning_start_month': start,
        'planning_start_key': f'{start:%Y-%m}' if start is not None else '',
        'planning_start_label': format_month_label(start) if start is not None else '',
        'history_prev_month_key': prev_key,
    }


def _forward_window_start(target: date, household: Household | None = None) -> date:
    """Keep active month windows forward-only without pulling historical months in."""
    active_floor = get_default_active_month(household)
    start = get_planning_start_month(household)
    if target > active_floor:
        candidate = max(add_months(target, -1), active_floor)
        return max(candidate, start) if start is not None else candidate
    return target


def build_month_nav(
    household: Household | None,
    target: date,
    count: int = 8,
) -> dict:
    """Build universal month navigation (arrows + clickable month pills).

    When a household has a `planning_start_month`, the strip starts one month
    before `target` so historical months (e.g., Dez/26) remain visible and
    clickable in a muted locked style. Without a cutoff, it stays forward-only
    for backward compatibility.
    """
    target_m = normalize_month(target)
    cycle_start = get_planning_start_month(household)
    if cycle_start is not None:
        strip_start = add_months(target_m, -1)
    else:
        strip_start = _forward_window_start(target_m, household)

    months = [add_months(strip_start, idx) for idx in range(count)]
    pills = []
    for idx, m in enumerate(months):
        is_hist = bool(cycle_start is not None and m < cycle_start)
        show_year = (idx == 0 and (m.year != target_m.year or is_hist)) or (
            idx > 0 and m.year != months[idx - 1].year
        )
        pills.append(
            {
                'key': f'{m:%Y-%m}',
                'label': format_month_short(m),
                'short_year': f'{m.year % 100:02d}',
                'show_year': show_year,
                'full_label': format_month_label(m),
                'is_current': m == target_m,
                'is_historical': is_hist,
            }
        )

    prev_m = add_months(target_m, -1)
    next_m = add_months(target_m, 1)
    return {
        'month_pills': pills,
        'prev_month_key': f'{prev_m:%Y-%m}',
        'prev_month_label': format_month_label(prev_m),
        'prev_month_is_historical': bool(cycle_start is not None and prev_m < cycle_start),
        'next_month_key': f'{next_m:%Y-%m}',
        'next_month_label': format_month_label(next_m),
        'next_month_is_historical': bool(cycle_start is not None and next_m < cycle_start),
    }


def build_year_cumulative_balance(
    *,
    household: Household,
    target_month: date,
    owner_param: str | None = None,
    all_items: list[MonthlyPlanItem] | None = None,
) -> dict:
    """Compute exact Decimal year-to-date balance respecting the household cycle start."""
    target = normalize_month(target_month)
    cycle = _cycle_context(household, target)
    if cycle['is_historical']:
        return {
            **cycle,
            'ytd_start_key': '',
            'ytd_months_count': 0,
            'ytd_span_label': '',
            'ytd_income_total': ZERO,
            'ytd_expenses_total': ZERO,
            'ytd_balance': None,
            'ytd_positive': True,
        }

    start = cycle['planning_start_month']
    year_start = date(target.year, 1, 1)
    if start is not None and start.year == target.year:
        ytd_start = max(year_start, start)
    else:
        ytd_start = year_start

    months: list[date] = []
    cursor = ytd_start
    while cursor <= target:
        months.append(cursor)
        cursor = add_months(cursor, 1)

    owner = resolve_owner(household, owner_param)
    items_pool = all_items if all_items is not None else list(_base_items_qs(household, None))
    filtered_items = (
        [i for i in items_pool if i.financial_owner_id == owner.id]
        if owner is not None
        else items_pool
    )
    entries = _entries_map(household, months)
    card_items = [i for i in filtered_items if i.debt_type == MonthlyPlanItem.CARD]
    forecasts_by_month = _pending_card_forecasts_by_month(
        household=household,
        card_items=card_items,
        months=months,
        entries=entries,
    )

    ytd_income = ZERO
    ytd_expenses = ZERO
    for m in months:
        _, _, h_inc = resolve_month_rows(items=items_pool, entries=entries, month=m)
        _, m_exp, m_inc = resolve_month_rows(
            items=filtered_items,
            entries=entries,
            month=m,
            household_income_total=h_inc,
        )
        ytd_income += m_inc
        ytd_expenses += quantize_money(
            sum((r.amount for r in m_exp), ZERO) + forecasts_by_month.get(m, ZERO)
        )

    ytd_income = quantize_money(ytd_income)
    ytd_expenses = quantize_money(ytd_expenses)
    ytd_balance = quantize_money(ytd_income - ytd_expenses)
    short_year = f'{target.year % 100:02d}'
    if len(months) <= 1:
        span_label = f'{format_month_short(target)}/{short_year}'
    else:
        span_label = f'{format_month_short(ytd_start)} → {format_month_short(target)}/{short_year}'

    return {
        **cycle,
        'ytd_start_key': f'{ytd_start:%Y-%m}',
        'ytd_months_count': len(months),
        'ytd_span_label': span_label,
        'ytd_income_total': ytd_income,
        'ytd_expenses_total': ytd_expenses,
        'ytd_balance': ytd_balance,
        'ytd_positive': ytd_balance >= ZERO,
    }


def build_month_snapshot(
    *,
    household: Household,
    month: date,
    owner_param: str | None = None,
    projection_months: int = 8,
) -> dict:
    """Build complete context for the Mês Atual screen."""
    target = normalize_month(month)
    owner = resolve_owner(household, owner_param)
    all_items = list(_base_items_qs(household, None))
    filtered_items = (
        [i for i in all_items if i.financial_owner_id == owner.id]
        if owner is not None
        else all_items
    )

    # Projection window: forward from active/target month (never pulling old past months)
    proj_start = _forward_window_start(target, household)
    proj_months = [add_months(proj_start, idx) for idx in range(projection_months)]
    card_future_months = [add_months(target, idx) for idx in range(5)]
    needed_months = sorted(set(proj_months) | set(card_future_months) | {target})
    entries = _entries_map(household, needed_months)

    # Always compute household-wide income per month so auto_percent (e.g. Dízimo 10%)
    # remains accurate even when filtering expenses by owner='shared'.
    household_incomes: dict[date, Decimal] = {}
    for m in needed_months:
        inc_rows, _, inc_total = resolve_month_rows(
            items=all_items, entries=entries, month=m
        )
        household_incomes[m] = inc_total

    income_rows, expense_rows, income_total = resolve_month_rows(
        items=filtered_items,
        entries=entries,
        month=target,
        household_income_total=household_incomes[target],
    )

    # Cards and pending recurring forecasts (Option A: kept separate from card bill)
    card_items = [i for i in filtered_items if i.debt_type == MonthlyPlanItem.CARD]
    card_rows = [r for r in expense_rows if r.item.debt_type == MonthlyPlanItem.CARD]
    cards_total = sum((r.amount for r in card_rows), ZERO)
    cards_open_total = sum((r.amount for r in card_rows if not r.is_paid), ZERO)
    cards_paid_total = sum((r.amount for r in card_rows if r.is_paid), ZERO)

    open_card_ids = {r.item.id for r in card_rows if not r.is_paid}
    card_recurring_forecasts = (
        list(
            CardStatementCharge.objects.filter(
                household=household,
                item_id__in=open_card_ids,
                bill_month=target,
                recurring_rule__isnull=False,
                is_projected=True,
            )
            .select_related('item', 'item__financial_owner', 'recurring_rule')
            .order_by('transaction_date', 'description', 'id')
        )
        if open_card_ids
        else []
    )
    forecast_by_item: dict[int, Decimal] = {}
    forecast_count_by_item: dict[int, int] = {}
    for ch in card_recurring_forecasts:
        forecast_by_item[ch.item_id] = forecast_by_item.get(ch.item_id, ZERO) + ch.amount
        forecast_count_by_item[ch.item_id] = forecast_count_by_item.get(ch.item_id, 0) + 1

    card_recurring_forecast_total = quantize_money(
        sum((ch.amount for ch in card_recurring_forecasts), ZERO)
    )
    card_recurring_forecast_count = len(card_recurring_forecasts)

    expenses_total = quantize_money(
        sum((r.amount for r in expense_rows), ZERO) + card_recurring_forecast_total
    )
    paid_total = quantize_money(sum((r.amount for r in expense_rows if r.is_paid), ZERO))
    remaining_total = quantize_money(expenses_total - paid_total)
    surplus = quantize_money(income_total - expenses_total)

    paid_count = sum(1 for r in expense_rows if r.is_paid)
    open_count = len(expense_rows) - paid_count
    paid_pct = (
        int((paid_total / expenses_total * 100).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
        if expenses_total > ZERO
        else 0
    )
    if income_total > ZERO:
        expense_of_income_pct = min(
            100,
            int((expenses_total / income_total * 100).quantize(Decimal('1'), rounding=ROUND_HALF_UP)),
        )
        surplus_of_income_pct = (
            max(0, 100 - expense_of_income_pct) if surplus > ZERO else 0
        )
    else:
        expense_of_income_pct = 100 if expenses_total > ZERO else 0
        surplus_of_income_pct = 0

    # Debt-type breakdown for the donut widget (includes pending card forecasts under Cartões)
    totals_by_type: dict[str, Decimal] = {}
    for r in expense_rows:
        key = r.item.debt_type
        totals_by_type[key] = totals_by_type.get(key, ZERO) + r.amount
    if card_recurring_forecast_total > ZERO:
        totals_by_type[MonthlyPlanItem.CARD] = (
            totals_by_type.get(MonthlyPlanItem.CARD, ZERO) + card_recurring_forecast_total
        )

    breakdown = []
    donut_offset = 0.0
    donut_offset_lg = 0.0
    circumference = 163.36  # 2 * pi * 26
    circumference_lg = 263.89  # 2 * pi * 42
    type_palette = {
        MonthlyPlanItem.CARD: ('Cartões', '#B68130'),
        MonthlyPlanItem.INSTALLMENT: ('Parcelas', '#2B6B8E'),
        MonthlyPlanItem.LOAN: ('Empréstimos', '#C15145'),
        MonthlyPlanItem.FIXED: ('Fixas', '#6E6A62'),
        MonthlyPlanItem.VARIABLE: ('Variáveis', '#8A8175'),
        MonthlyPlanItem.AUTO_PERCENT: ('Regra %', '#1B7B60'),
    }
    for dtype, total in sorted(totals_by_type.items(), key=lambda kv: kv[1], reverse=True):
        if total <= ZERO:
            continue
        label, color = type_palette.get(dtype, (dtype, '#6E6A62'))
        pct = float((total / expenses_total) * 100) if expenses_total > ZERO else 0.0
        dash = (pct / 100.0) * circumference
        dash_lg = (pct / 100.0) * circumference_lg
        breakdown.append(
            {
                'code': dtype,
                'label': label,
                'color': color,
                'seg_class': f'mx-debt-{dtype}',
                'total': total,
                'pct': round(pct),
                'dash': round(dash, 2),
                'gap': round(circumference, 2),
                'offset': round(-donut_offset, 2),
                'dash_lg': round(dash_lg, 2),
                'gap_lg': round(circumference_lg, 2),
                'offset_lg': round(-donut_offset_lg, 2),
                'dasharray_lg': f'{dash_lg:.2f} {circumference_lg:.2f}',
                'dashoffset_lg': f'{-donut_offset_lg:.2f}',
            }
        )
        donut_offset += dash
        donut_offset_lg += dash_lg

    top_debt_pct = breakdown[0]['pct'] if breakdown else 0

    active_card_rules = (
        list(
            CardRecurringRule.objects.filter(
                household=household,
                item__in=card_items,
                is_active=True,
                is_dismissed=False,
            ).select_related('item')
        )
        if card_items
        else []
    )
    card_recurring_reconciled_count = 0
    if active_card_rules:
        posted_for_match = CardStatementCharge.objects.filter(
            household=household,
            item__in=card_items,
            bill_month=target,
            is_projected=False,
            recurring_rule__isnull=True,
            amount__gt=ZERO,
        ).values_list('item_id', 'description')
        posted_keys_by_item: dict[int, list[str]] = {}
        for item_id, desc in posted_for_match:
            posted_keys_by_item.setdefault(item_id, []).append(
                normalize_merchant_key(desc)
            )
        for rule in active_card_rules:
            if any(
                pattern_matches_description(rule.match_pattern, key)
                for key in posted_keys_by_item.get(rule.item_id, [])
            ):
                card_recurring_reconciled_count += 1

    cards_posted_open_total = quantize_money(cards_open_total)
    cards_open_with_forecast_total = quantize_money(
        cards_open_total + card_recurring_forecast_total
    )

    enriched_expenses: list[ResolvedRow] = []
    for r in expense_rows:
        if (
            r.item.debt_type == MonthlyPlanItem.CARD
            and not r.is_paid
            and forecast_by_item.get(r.item.id, ZERO) > ZERO
        ):
            f_amt = quantize_money(forecast_by_item[r.item.id])
            f_cnt = forecast_count_by_item[r.item.id]
            r = replace(
                r,
                recurring_forecast_amount=f_amt,
                recurring_forecast_count=f_cnt,
                posted_card_amount=r.amount,
            )
        enriched_expenses.append(r)
    expense_rows = enriched_expenses
    card_rows = [r for r in expense_rows if r.item.debt_type == MonthlyPlanItem.CARD]

    max_card_amount = max(
        (r.amount for r in card_rows if not r.is_paid), default=ZERO
    )
    open_cards = []
    for r in sorted(card_rows, key=lambda x: x.amount, reverse=True):
        if r.is_paid or r.amount <= ZERO:
            continue
        bar_pct = (
            int((r.amount / max_card_amount) * 100)
            if max_card_amount > ZERO
            else 0
        )
        open_cards.append(
            {
                'row': r,
                'abbr': _bank_abbr(r.item.name),
                'short_name': _short_card_name(r.item.name),
                'skin': _card_skin(r.item.name),
                'bar_pct': max(bar_pct, 8),
                'owner_label': r.item.financial_owner.name,
                'is_auto': r.item.pluggy_account_link_id is not None,
                'forecast_amount': r.recurring_forecast_amount,
                'forecast_count': r.recurring_forecast_count,
                'posted_amount': r.posted_card_amount,
            }
        )

    all_needed_forecasts = _pending_card_forecasts_by_month(
        household=household,
        card_items=card_items,
        months=needed_months,
        entries=entries,
    )

    card_future_series = []
    for m in card_future_months:
        _, m_exp, _ = resolve_month_rows(
            items=card_items,
            entries=entries,
            month=m,
            household_income_total=household_incomes[m],
        )
        m_bill = quantize_money(sum((r.amount for r in m_exp if not r.is_paid), ZERO))
        m_forecast = quantize_money(all_needed_forecasts.get(m, ZERO))
        m_total = quantize_money(m_bill + m_forecast)
        card_future_series.append(
            {
                'month': m,
                'key': f'{m:%Y-%m}',
                'label': format_month_short(m),
                'bill_total': m_bill,
                'forecast_total': m_forecast,
                'total': m_total,
                'short_total': _compact_brl(m_total),
            }
        )
    max_future_card = max((p['total'] for p in card_future_series), default=ZERO)
    for pt in card_future_series:
        pt['height_pct'] = (
            max(10, int((pt['total'] / max_future_card) * 100))
            if max_future_card > ZERO and pt['total'] > ZERO
            else 4
        )

    # Monthly projection series for main chart
    proj_forecasts = all_needed_forecasts
    chart_series = []
    for m in proj_months:
        _, m_exp, m_inc = resolve_month_rows(
            items=filtered_items,
            entries=entries,
            month=m,
            household_income_total=household_incomes[m],
        )
        m_exp_total = quantize_money(
            sum((r.amount for r in m_exp), ZERO) + proj_forecasts[m]
        )
        chart_series.append(
            {
                'month': m,
                'key': f'{m:%Y-%m}',
                'label': format_month_short(m),
                'income': m_inc,
                'expenses': m_exp_total,
                'surplus': m_inc - m_exp_total,
                'is_current': m == target,
            }
        )

    peak_month = max(chart_series, key=lambda s: s['expenses'], default=None)
    turnaround_month = next(
        (s for s in chart_series if s['surplus'] >= ZERO and s['expenses'] > ZERO),
        None,
    )
    last_month = chart_series[-1] if chart_series else None

    # Universal month navigation (arrows + pills)
    month_nav = build_month_nav(household, target, count=projection_months)

    card_limits = build_card_limits_summary(
        household=household,
        card_items=card_items,
        target=target,
        entries=entries,
    )

    month_short_label = f'{format_month_short(target)}/{str(target.year)[2:]}'

    # Group open cards into interactive decks separated by owner (Eu -> Esposa -> Conjunto)
    deck_owner_order = {'Eu': 0, 'Esposa': 1, 'Conjunto': 2}
    deck_owner_param = {'Eu': 'self', 'Esposa': 'spouse', 'Conjunto': 'shared'}
    deck_owner_abbr = {'Eu': 'EU', 'Esposa': 'ES', 'Conjunto': 'CA'}
    deck_groups: dict[str, list[dict]] = {}
    for oc in open_cards:
        item = oc['row'].item
        o_name = oc['owner_label']
        enriched = dict(oc)
        enriched['limit'] = card_limits['by_item'].get(item.pk)
        enriched['open_amount'] = oc['row'].amount
        enriched['due_day'] = item.due_day
        enriched['closing_day'] = item.closing_day
        enriched['best_purchase_day'] = item.best_purchase_day
        deck_groups.setdefault(o_name, []).append(enriched)

    month_card_decks = []
    for o_name in sorted(
        deck_groups.keys(), key=lambda n: (deck_owner_order.get(n, 9), n)
    ):
        cards_in_deck = deck_groups[o_name]
        month_card_decks.append(
            {
                'owner_name': o_name,
                'owner_param': deck_owner_param.get(o_name, 'all'),
                'abbr': deck_owner_abbr.get(o_name, o_name[:2].upper()),
                'cards': cards_in_deck,
                'cards_count': len(cards_in_deck),
                'open_total': quantize_money(
                    sum((c['open_amount'] for c in cards_in_deck), ZERO)
                ),
            }
        )

    ytd_ctx = build_year_cumulative_balance(
        household=household,
        target_month=target,
        owner_param=owner_param,
        all_items=all_items,
    )

    return {
        **ytd_ctx,
        'month': target,
        'month_key': f'{target:%Y-%m}',
        'month_label': format_month_label(target),
        'month_short_label': month_short_label,
        **month_nav,
        'owner_filter': owner_param or 'all',
        'income_rows': income_rows,
        'expense_rows': expense_rows,
        'income_total': income_total,
        'expenses_total': expenses_total,
        'paid_total': paid_total,
        'remaining_total': remaining_total,
        'surplus': surplus,
        'paid_count': paid_count,
        'open_count': open_count,
        'paid_pct': paid_pct,
        'expense_of_income_pct': expense_of_income_pct,
        'surplus_of_income_pct': surplus_of_income_pct,
        'breakdown': breakdown,
        'top_debt_pct': top_debt_pct,
        'cards_total': cards_total,
        'cards_open_total': cards_open_total,
        'cards_paid_total': cards_paid_total,
        'cards_posted_open_total': cards_posted_open_total,
        'cards_open_with_forecast_total': cards_open_with_forecast_total,
        'cards_count': len(card_items),
        'open_cards': open_cards,
        'month_card_decks': month_card_decks,
        'card_recurring_forecasts': card_recurring_forecasts,
        'card_recurring_forecast_total': card_recurring_forecast_total,
        'card_recurring_forecast_count': card_recurring_forecast_count,
        'card_recurring_reconciled_count': card_recurring_reconciled_count,
        'card_recurring_rules_count': len(active_card_rules),
        'card_limits': card_limits,
        'card_future_series': card_future_series,
        'chart_series': chart_series,
        'peak_month': peak_month,
        'turnaround_month': turnaround_month,
        'last_month': last_month,
    }


def _pending_card_forecasts_by_month(
    *,
    household: Household,
    card_items: list[MonthlyPlanItem],
    months: list[date],
    entries: dict[tuple[int, date], MonthlyEntry],
) -> dict[date, Decimal]:
    """Sum pending recurring card forecasts per month, skipping paid card bills."""
    result: dict[date, Decimal] = {m: ZERO for m in months}
    if not card_items or not months:
        return result

    open_ids_by_month: dict[date, set[int]] = {}
    for m in months:
        open_ids_by_month[m] = {
            item.id
            for item in card_items
            if not (entries.get((item.id, m)) and entries[(item.id, m)].is_paid)
        }

    rows = CardStatementCharge.objects.filter(
        household=household,
        item__in=card_items,
        bill_month__in=months,
        recurring_rule__isnull=False,
        is_projected=True,
    ).values_list('item_id', 'bill_month', 'amount')
    for item_id, bill_month, amt in rows:
        if item_id in open_ids_by_month.get(bill_month, set()):
            result[bill_month] = result.get(bill_month, ZERO) + amt

    return {m: quantize_money(result[m]) for m in months}


def build_projection_matrix(
    *,
    household: Household,
    start_month: date,
    months_count: int = 8,
    owner_param: str | None = None,
    current_month: date | None = None,
) -> dict:
    """Build multi-month spreadsheet matrix (Projeção screen)."""
    start = normalize_month(start_month)
    months = [add_months(start, idx) for idx in range(months_count)]
    current_ref = normalize_month(current_month) if current_month else start
    owner = resolve_owner(household, owner_param)
    all_items = list(_base_items_qs(household, None))
    filtered_items = (
        [i for i in all_items if i.financial_owner_id == owner.id]
        if owner is not None
        else all_items
    )
    cycle_start = get_planning_start_month(household)
    # Pre-accumulate earlier active months of the same calendar year when opening mid-year
    pre_months: list[date] = []
    if months:
        first_m = months[0]
        if cycle_start is None or first_m >= cycle_start:
            y_floor = (
                max(date(first_m.year, 1, 1), cycle_start)
                if cycle_start is not None and cycle_start.year == first_m.year
                else date(first_m.year, 1, 1)
            )
            cursor = y_floor
            while cursor < first_m:
                pre_months.append(cursor)
                cursor = add_months(cursor, 1)

    all_needed_months = sorted(set(months) | set(pre_months))
    entries = _entries_map(household, all_needed_months)

    household_incomes: dict[date, Decimal] = {}
    for m in all_needed_months:
        _, _, inc_total = resolve_month_rows(items=all_items, entries=entries, month=m)
        household_incomes[m] = inc_total

    # Resolve every month once
    by_month_expenses: dict[date, dict[int, ResolvedRow]] = {}
    by_month_incomes: dict[date, dict[int, ResolvedRow]] = {}
    totals_expenses: list[Decimal] = []
    totals_incomes: list[Decimal] = []
    totals_surplus: list[Decimal] = []

    card_items = [i for i in filtered_items if i.debt_type == MonthlyPlanItem.CARD]
    forecasts_by_month = _pending_card_forecasts_by_month(
        household=household,
        card_items=card_items,
        months=all_needed_months,
        entries=entries,
    )

    pre_running_by_year: dict[int, Decimal] = {}
    for m in pre_months:
        _, m_exp, m_inc = resolve_month_rows(
            items=filtered_items,
            entries=entries,
            month=m,
            household_income_total=household_incomes[m],
        )
        m_exp_total = quantize_money(
            sum((r.amount for r in m_exp), ZERO) + forecasts_by_month[m]
        )
        pre_running_by_year[m.year] = quantize_money(
            pre_running_by_year.get(m.year, ZERO) + (m_inc - m_exp_total)
        )

    totals_running_balance: list[Decimal] = []
    running_by_year: dict[int, Decimal] = dict(pre_running_by_year)
    for m in months:
        inc_rows, exp_rows, inc_total = resolve_month_rows(
            items=filtered_items,
            entries=entries,
            month=m,
            household_income_total=household_incomes[m],
        )
        by_month_incomes[m] = {r.item.id: r for r in inc_rows}
        by_month_expenses[m] = {r.item.id: r for r in exp_rows}
        exp_total = quantize_money(
            sum((r.amount for r in exp_rows), ZERO) + forecasts_by_month[m]
        )
        month_surplus = quantize_money(inc_total - exp_total)
        totals_incomes.append(inc_total)
        totals_expenses.append(exp_total)
        totals_surplus.append(month_surplus)

        running_key = m.year
        new_running = quantize_money(running_by_year.get(running_key, ZERO) + month_surplus)
        running_by_year[running_key] = new_running
        totals_running_balance.append(new_running)

    expense_items = [i for i in filtered_items if i.direction == MonthlyPlanItem.EXPENSE]
    income_items = [i for i in filtered_items if i.direction == MonthlyPlanItem.INCOME]

    expense_matrix = []
    for item in expense_items:
        cells = [by_month_expenses[m].get(item.id) for m in months]
        if any(c is not None for c in cells):
            expense_matrix.append({'item': item, 'cells': cells})

    income_matrix = []
    for item in income_items:
        cells = [by_month_incomes[m].get(item.id) for m in months]
        if any(c is not None for c in cells):
            income_matrix.append({'item': item, 'cells': cells})

    month_headers = [
        {
            'date': m,
            'key': f'{m:%Y-%m}',
            'label': format_month_short(m),
            'year': m.year,
            'short_year': f'{m.year % 100:02d}',
            'is_current': m == current_ref,
            'is_historical': is_historical_month(household, m),
        }
        for m in months
    ]

    chart_series = [
        {
            'month': m,
            'key': f'{m:%Y-%m}',
            'label': format_month_short(m),
            'income': totals_incomes[idx],
            'expenses': totals_expenses[idx],
            'surplus': totals_surplus[idx],
            'running_balance': totals_running_balance[idx],
            'is_current': m == current_ref,
        }
        for idx, m in enumerate(months)
    ]

    window_incomes_total = quantize_money(sum(totals_incomes, ZERO))
    window_expenses_total = quantize_money(sum(totals_expenses, ZERO))
    window_net_total = quantize_money(window_incomes_total - window_expenses_total)
    window_forecasts_total = quantize_money(
        sum((forecasts_by_month[m] for m in months), ZERO)
    )
    month_denom = Decimal(len(months)) if months else Decimal('1')
    avg_monthly_income = (
        quantize_money(window_incomes_total / month_denom) if months else ZERO
    )
    avg_monthly_expense = (
        quantize_money(window_expenses_total / month_denom) if months else ZERO
    )

    if window_incomes_total > ZERO:
        window_expense_pct = min(
            100,
            int(
                (window_expenses_total / window_incomes_total * 100).quantize(
                    Decimal('1'), rounding=ROUND_HALF_UP
                )
            ),
        )
        window_surplus_pct = (
            max(0, 100 - window_expense_pct) if window_net_total > ZERO else 0
        )
    else:
        window_expense_pct = 100 if window_expenses_total > ZERO else 0
        window_surplus_pct = 0

    peak_month = max(chart_series, key=lambda s: s['expenses'], default=None)
    last_month = chart_series[-1] if chart_series else None
    if peak_month and last_month and peak_month['expenses'] > last_month['expenses']:
        peak_drop_amount = quantize_money(
            peak_month['expenses'] - last_month['expenses']
        )
    else:
        peak_drop_amount = ZERO

    if peak_month and peak_month['expenses'] > ZERO and peak_drop_amount > ZERO:
        peak_drop_pct = int(
            (peak_drop_amount / peak_month['expenses'] * 100).quantize(
                Decimal('1'), rounding=ROUND_HALF_UP
            )
        )
    else:
        peak_drop_pct = 0

    if peak_month and last_month and peak_month['expenses'] > ZERO:
        last_vs_peak_pct = min(
            100,
            int(
                (last_month['expenses'] / peak_month['expenses'] * 100).quantize(
                    Decimal('1'), rounding=ROUND_HALF_UP
                )
            ),
        )
    else:
        last_vs_peak_pct = 0

    positive_months_count = sum(1 for s in chart_series if s['surplus'] >= ZERO)
    negative_months_count = len(chart_series) - positive_months_count

    turnaround_month = next(
        (
            s
            for s in chart_series
            if s['month'] >= current_ref
            and s['surplus'] >= ZERO
            and s['expenses'] > ZERO
        ),
        None,
    )
    if turnaround_month is None:
        turnaround_month = next(
            (s for s in chart_series if s['surplus'] >= ZERO and s['expenses'] > ZERO),
            None,
        )

    max_abs_surplus = max((abs(s['surplus']) for s in chart_series), default=ZERO)
    surplus_ladder = []
    for idx, s in enumerate(chart_series):
        if s['surplus'] != ZERO and max_abs_surplus > ZERO:
            bar_pct = max(
                12,
                min(
                    100,
                    int(
                        (abs(s['surplus']) / max_abs_surplus * 100).quantize(
                            Decimal('1'), rounding=ROUND_HALF_UP
                        )
                    ),
                ),
            )
        else:
            bar_pct = 4
        surplus_ladder.append(
            {
                'key': s['key'],
                'label': s['label'],
                'short_year': f'{s["month"].year % 100:02d}',
                'income': s['income'],
                'expenses': s['expenses'],
                'surplus': s['surplus'],
                'running_balance': s['running_balance'],
                'running_positive': s['running_balance'] >= ZERO,
                'is_positive': s['surplus'] >= ZERO,
                'is_current': s['is_current'],
                'is_historical': is_historical_month(household, s['month']),
                'bar_pct': bar_pct,
                'col_index': idx,
            }
        )

    window_span_label = (
        f'{month_headers[0]["label"]}/{month_headers[0]["short_year"]}'
        f' → {month_headers[-1]["label"]}/{month_headers[-1]["short_year"]}'
        if month_headers
        else ''
    )

    card_limits = build_card_limits_summary(
        household=household,
        card_items=card_items,
        target=current_ref,
        entries=entries,
    )

    current_col_index = months.index(current_ref) if current_ref in months else -1

    return {
        'start_month': start,
        'current_ref_month': current_ref,
        'current_col_index': current_col_index,
        'months_count': months_count,
        'owner_filter': owner_param or 'all',
        'month_headers': month_headers,
        'expense_matrix': expense_matrix,
        'income_matrix': income_matrix,
        'card_recurring_forecast_row': [forecasts_by_month[m] for m in months],
        'has_card_recurring_forecasts': any(
            forecasts_by_month[m] > ZERO for m in months
        ),
        'totals_expenses': totals_expenses,
        'totals_incomes': totals_incomes,
        'totals_surplus': totals_surplus,
        'totals_running_balance': totals_running_balance,
        **_cycle_context(household, start),
        **build_month_nav(household, current_ref, count=8),
        'chart_series': chart_series,
        'card_limits': card_limits,
        'window_incomes_total': window_incomes_total,
        'window_expenses_total': window_expenses_total,
        'window_net_total': window_net_total,
        'window_forecasts_total': window_forecasts_total,
        'avg_monthly_income': avg_monthly_income,
        'avg_monthly_expense': avg_monthly_expense,
        'window_expense_pct': window_expense_pct,
        'window_surplus_pct': window_surplus_pct,
        'peak_month': peak_month,
        'last_month': last_month,
        'peak_drop_amount': peak_drop_amount,
        'peak_drop_pct': peak_drop_pct,
        'last_vs_peak_pct': last_vs_peak_pct,
        'positive_months_count': positive_months_count,
        'negative_months_count': negative_months_count,
        'turnaround_month': turnaround_month,
        'surplus_ladder': surplus_ladder,
        'window_span_label': window_span_label,
    }


def _compute_limit_box(
    *,
    credit_limit: Decimal,
    used_amount: Decimal,
    bank_available: Decimal,
    pending_forecast: Decimal,
) -> dict:
    """Compute exact credit limit utilization percentages and free amount."""
    credit_limit = quantize_money(credit_limit)
    used_amount = quantize_money(used_amount)
    bank_available = quantize_money(bank_available)
    pending_forecast = quantize_money(pending_forecast)
    has_limit = credit_limit > ZERO
    free_after_forecast = quantize_money(max(bank_available - pending_forecast, ZERO))

    if has_limit:
        used_pct = min(
            100,
            int(
                (used_amount / credit_limit * 100).quantize(
                    Decimal('1'), rounding=ROUND_HALF_UP
                )
            ),
        )
        effective_forecast = min(pending_forecast, bank_available)
        raw_forecast_pct = int(
            (effective_forecast / credit_limit * 100).quantize(
                Decimal('1'), rounding=ROUND_HALF_UP
            )
        )
        forecast_pct = min(
            100 - used_pct,
            max(1, raw_forecast_pct) if effective_forecast > ZERO else 0,
        )
        free_pct = max(0, 100 - used_pct - forecast_pct)
    else:
        used_pct = 0
        forecast_pct = 0
        free_pct = 0

    return {
        'has_limit': has_limit,
        'credit_limit': credit_limit,
        'used_amount': used_amount,
        'bank_available': bank_available,
        'pending_forecast': pending_forecast,
        'free_after_forecast': free_after_forecast,
        'used_pct': used_pct,
        'forecast_pct': forecast_pct,
        'free_pct': free_pct,
        'utilization_pct': used_pct + forecast_pct,
    }


def build_card_limits_summary(
    *,
    household: Household,
    card_items: list[MonthlyPlanItem],
    target: date,
    entries: dict[tuple[int, date], MonthlyEntry],
) -> dict:
    """Compute per-card, per-owner, and unified credit limit utilization."""
    target = normalize_month(target)
    open_cycle_by_item: dict[int, date] = {}
    for item in card_items:
        target_entry = entries.get((item.id, target))
        if target_entry is not None and target_entry.is_paid:
            open_cycle_by_item[item.id] = add_months(target, 1)
        else:
            open_cycle_by_item[item.id] = target

    needed_forecast_months = set(open_cycle_by_item.values())
    pending_forecast_by_item: dict[int, Decimal] = {}
    if card_items and needed_forecast_months:
        rows = CardStatementCharge.objects.filter(
            household=household,
            item__in=card_items,
            bill_month__in=needed_forecast_months,
            recurring_rule__isnull=False,
            is_projected=True,
        ).values_list('item_id', 'bill_month', 'amount')
        for item_id, bill_month, amt in rows:
            if open_cycle_by_item.get(item_id) == bill_month:
                pending_forecast_by_item[item_id] = (
                    pending_forecast_by_item.get(item_id, ZERO) + amt
                )

    owner_order = {
        FinancialOwner.SELF: 0,
        FinancialOwner.SPOUSE: 1,
        FinancialOwner.SHARED: 2,
    }
    owner_param_map = {
        FinancialOwner.SELF: 'self',
        FinancialOwner.SPOUSE: 'spouse',
        FinancialOwner.SHARED: 'shared',
    }

    by_item: dict[int, dict] = {}
    by_card: list[dict] = []
    owner_groups: dict[int, dict] = {}

    total_limit = ZERO
    total_used = ZERO
    total_bank_avail = ZERO
    total_forecast = ZERO
    total_cards_with_limit = 0

    for item in card_items:
        open_cycle = open_cycle_by_item[item.id]
        pending_fc = quantize_money(pending_forecast_by_item.get(item.id, ZERO))

        if item.credit_limit is not None and item.credit_limit > ZERO:
            c_limit = quantize_money(item.credit_limit)
            if item.available_credit_limit is not None:
                bank_avail = quantize_money(min(item.available_credit_limit, c_limit))
                used = quantize_money(max(c_limit - bank_avail, ZERO))
            else:
                manual_open_sum = ZERO
                for offset in range(6):
                    m = add_months(open_cycle, offset)
                    entry = entries.get((item.id, m))
                    if offset == 0:
                        if entry is None:
                            if item.applies_to_month(m):
                                manual_open_sum += item.default_amount
                        elif not entry.is_paid:
                            manual_open_sum += (
                                entry.amount
                                if entry.amount is not None
                                else item.default_amount
                            )
                    elif entry is not None and not entry.is_paid and entry.amount is not None:
                        manual_open_sum += entry.amount
                used = quantize_money(min(manual_open_sum, c_limit))
                bank_avail = quantize_money(max(c_limit - used, ZERO))

            box = _compute_limit_box(
                credit_limit=c_limit,
                used_amount=used,
                bank_available=bank_avail,
                pending_forecast=pending_fc,
            )
            box.update(
                {
                    'is_live_bank': item.available_credit_limit is not None,
                    'limit_updated_at': item.limit_updated_at,
                    'open_cycle_month': open_cycle,
                }
            )
        else:
            box = _compute_limit_box(
                credit_limit=ZERO,
                used_amount=ZERO,
                bank_available=ZERO,
                pending_forecast=pending_fc,
            )
            box.update(
                {
                    'is_live_bank': False,
                    'limit_updated_at': None,
                    'open_cycle_month': open_cycle,
                }
            )

        by_item[item.pk] = box

        owner = item.financial_owner
        owner_short = (
            'Eu'
            if owner.type == FinancialOwner.SELF
            else (
                'Esposa'
                if owner.type == FinancialOwner.SPOUSE
                else owner.name
            )
        )
        card_entry = {
            **box,
            'id': item.pk,
            'name': item.name,
            'short_name': _short_card_name(item.name),
            'abbr': _bank_abbr(item.name),
            'owner_name': owner.name,
            'owner_short': owner_short,
            'owner_type': owner.type,
            'owner_param': owner_param_map.get(owner.type, 'all'),
            'due_day': item.due_day,
            'closing_day': item.closing_day,
            'best_purchase_day': item.best_purchase_day,
        }
        by_card.append(card_entry)

        grp = owner_groups.setdefault(
            owner.pk,
            {
                'owner': owner,
                'owner_short': owner_short,
                'credit_limit': ZERO,
                'used_amount': ZERO,
                'bank_available': ZERO,
                'pending_forecast': ZERO,
                'cards_count': 0,
                'cards_with_limit_count': 0,
                'cards': [],
            },
        )
        grp['cards_count'] += 1
        grp['cards'].append(card_entry)
        if box['has_limit']:
            grp['cards_with_limit_count'] += 1
            grp['credit_limit'] += box['credit_limit']
            grp['used_amount'] += box['used_amount']
            grp['bank_available'] += box['bank_available']
            grp['pending_forecast'] += box['pending_forecast']

            total_cards_with_limit += 1
            total_limit += box['credit_limit']
            total_used += box['used_amount']
            total_bank_avail += box['bank_available']
            total_forecast += box['pending_forecast']

    card_sort_key = lambda c: (  # noqa: E731
        owner_order.get(c['owner_type'], 9),
        0 if c['has_limit'] else 1,
        -c['free_after_forecast'],
        c['name'].lower(),
    )
    by_card.sort(key=card_sort_key)

    owner_boxes = []
    for grp in sorted(
        owner_groups.values(),
        key=lambda g: (
            owner_order.get(g['owner'].type, 9),
            g['owner'].name.lower(),
        ),
    ):
        owner = grp['owner']
        owner_box = _compute_limit_box(
            credit_limit=grp['credit_limit'],
            used_amount=grp['used_amount'],
            bank_available=grp['bank_available'],
            pending_forecast=grp['pending_forecast'],
        )
        owner_box.update(
            {
                'owner_name': owner.name,
                'owner_short': grp['owner_short'],
                'owner_type': owner.type,
                'owner_param': owner_param_map.get(owner.type, 'all'),
                'cards_count': grp['cards_count'],
                'cards_with_limit_count': grp['cards_with_limit_count'],
                'cards': sorted(grp['cards'], key=card_sort_key),
            }
        )
        owner_boxes.append(owner_box)

    total_box = _compute_limit_box(
        credit_limit=total_limit,
        used_amount=total_used,
        bank_available=total_bank_avail,
        pending_forecast=total_forecast,
    )
    total_box.update(
        {
            'cards_count': len(card_items),
            'cards_with_limit_count': total_cards_with_limit,
        }
    )

    return {
        'total': total_box,
        'by_owner': owner_boxes,
        'by_item': by_item,
        'by_card': by_card,
    }


def build_cards_and_debts(
    *,
    household: Household,
    month: date,
    owner_param: str | None = None,
) -> dict:
    """Build context for Cartões e dívidas screen."""
    target = normalize_month(month)
    owner = resolve_owner(household, owner_param)
    all_items = list(_base_items_qs(household, None))
    items = (
        [i for i in all_items if i.financial_owner_id == owner.id]
        if owner is not None
        else all_items
    )
    future_months = [add_months(target, idx) for idx in range(6)]
    entries = _entries_map(household, future_months)

    all_household_cards = [
        i for i in all_items if i.debt_type == MonthlyPlanItem.CARD
    ]
    limits_summary = build_card_limits_summary(
        household=household,
        card_items=all_household_cards,
        target=target,
        entries=entries,
    )

    card_item_ids = [i.pk for i in items if i.debt_type == MonthlyPlanItem.CARD]
    charges_count_by_item = (
        dict(
            CardStatementCharge.objects.filter(
                household=household,
                item_id__in=card_item_ids,
                bill_month=target,
            )
            .values_list('item_id')
            .annotate(total=Count('id'))
        )
        if card_item_ids
        else {}
    )
    total_charges_by_item = (
        dict(
            CardStatementCharge.objects.filter(
                household=household,
                item_id__in=card_item_ids,
            )
            .values_list('item_id')
            .annotate(total=Count('id'))
        )
        if card_item_ids
        else {}
    )
    top_charges_by_item: dict[int, list[dict]] = {}
    if card_item_ids:
        pos_charges = (
            CardStatementCharge.objects.filter(
                household=household,
                item_id__in=card_item_ids,
                bill_month=target,
                amount__gt=ZERO,
            )
            .order_by('-amount', '-transaction_date')
            .only(
                'item_id',
                'description',
                'amount',
                'transaction_date',
                'installment_number',
                'total_installments',
                'is_projected',
            )
        )
        for ch in pos_charges:
            bucket = top_charges_by_item.setdefault(ch.item_id, [])
            if len(bucket) < 3:
                bucket.append(
                    {
                        'description': ch.description,
                        'amount': quantize_money(ch.amount),
                        'date_label': f'{ch.transaction_date:%d/%m}',
                        'installment_short': ch.installment_short,
                        'is_projected': ch.is_projected,
                    }
                )

    cards_by_owner: dict[str, list[dict]] = {}
    cards_current_total = ZERO
    cards_current_open_total = ZERO
    cards_current_paid_total = ZERO
    cards_future_total = ZERO

    for item in items:
        if item.debt_type != MonthlyPlanItem.CARD:
            continue
        series = []
        for idx, m in enumerate(future_months):
            if not item.applies_to_month(m):
                amount = ZERO
                is_paid = False
            else:
                entry = entries.get((item.id, m))
                amount = (
                    entry.amount
                    if (entry is not None and entry.amount is not None)
                    else item.default_amount
                )
                is_paid = bool(entry and entry.is_paid)
            amt = quantize_money(amount)
            open_amt = ZERO if is_paid else amt
            series.append(
                {
                    'month': m,
                    'key': f'{m:%Y-%m}',
                    'label': format_month_short(m),
                    'amount': amt,
                    'open_amount': open_amt,
                    'is_paid': is_paid,
                }
            )
            if idx == 0:
                cards_current_total += amt
                if is_paid:
                    cards_current_paid_total += amt
                else:
                    cards_current_open_total += amt
            else:
                cards_future_total += open_amt

        max_s = max((s['open_amount'] for s in series), default=ZERO)
        for s in series:
            s['height_pct'] = (
                max(10, int((s['open_amount'] / max_s) * 100))
                if max_s > ZERO and s['open_amount'] > ZERO
                else 4
            )

        owner_name = item.financial_owner.name
        cards_by_owner.setdefault(owner_name, []).append(
            {
                'item': item,
                'abbr': _bank_abbr(item.name),
                'short_name': _short_card_name(item.name),
                'skin': _card_skin(item.name),
                'current': series[0],
                'series': series[:5],
                'future_nonzero': [s for s in series[1:] if s['open_amount'] > ZERO][:3],
                'top_charges': top_charges_by_item.get(item.pk, []),
                'future_total': sum((s['amount'] for s in series[1:]), ZERO),
                'is_auto': item.pluggy_account_link_id is not None,
                'charges_count': charges_count_by_item.get(item.pk, 0),
                'has_statement': (
                    total_charges_by_item.get(item.pk, 0) > 0
                    or item.pluggy_account_link_id is not None
                ),
                'limit': limits_summary['by_item'].get(item.pk),
            }
        )

    owner_order = {'Eu': 0, 'Esposa': 1, 'Conjunto': 2}
    ordered_cards_by_owner: dict[str, list[dict]] = {}
    for owner_name in sorted(
        cards_by_owner.keys(), key=lambda n: (owner_order.get(n, 9), n)
    ):
        ordered_list = sorted(
            cards_by_owner[owner_name],
            key=lambda c: (
                -c['current']['open_amount'],
                -c['future_total'],
                c['item'].name.lower(),
            ),
        )
        ordered_cards_by_owner[owner_name] = ordered_list
    cards_by_owner = ordered_cards_by_owner

    limit_by_owner_name = {
        grp['owner_name']: grp for grp in limits_summary.get('by_owner', [])
    }
    owner_param_map = {'Eu': 'self', 'Esposa': 'spouse', 'Conjunto': 'shared'}
    owner_title_map = {
        'Eu': 'Meus cartões',
        'Esposa': 'Cartões da Esposa',
        'Conjunto': 'Cartões da Casa',
    }
    owner_abbr_map = {'Eu': 'EU', 'Esposa': 'ES', 'Conjunto': 'CA'}
    owner_card_vaults = []
    for owner_name, card_list in cards_by_owner.items():
        owner_card_vaults.append(
            {
                'owner_name': owner_name,
                'owner_param': owner_param_map.get(owner_name, 'all'),
                'title': owner_title_map.get(owner_name, f'Cartões de {owner_name}'),
                'abbr': owner_abbr_map.get(owner_name, owner_name[:2].upper()),
                'cards': card_list,
                'open_total': quantize_money(
                    sum((c['current']['open_amount'] for c in card_list), ZERO)
                ),
                'future_total': quantize_money(
                    sum((c['future_total'] for c in card_list), ZERO)
                ),
                'limit': limit_by_owner_name.get(owner_name),
                'has_auto': any(c['is_auto'] for c in card_list),
                'is_wide': len(card_list) >= 3,
            }
        )

    other_debts = []
    other_debts_monthly = ZERO
    for item in items:
        if item.debt_type not in {MonthlyPlanItem.INSTALLMENT, MonthlyPlanItem.LOAN}:
            continue
        if not item.applies_to_month(target):
            continue
        entry = entries.get((item.id, target))
        amount = (
            entry.amount
            if (entry is not None and entry.amount is not None)
            else item.default_amount
        )
        other_debts_monthly += quantize_money(amount)
        inst = item.installment_number_for(target)
        progress_pct = 0
        remaining_installments = None
        if inst:
            progress_pct = int(round((inst[0] / inst[1]) * 100))
            remaining_installments = inst[1] - inst[0]
        other_debts.append(
            {
                'item': item,
                'amount': quantize_money(amount),
                'is_paid': bool(entry and entry.is_paid),
                'installment_current': inst[0] if inst else None,
                'installment_total': inst[1] if inst else None,
                'remaining_installments': remaining_installments,
                'progress_pct': progress_pct,
                'end_label': (
                    f'{format_month_short(item.end_month)}/{str(item.end_month.year)[2:]}'
                    if item.end_month
                    else 'Sem prazo definido'
                ),
            }
        )

    cards_count = sum(len(v) for v in cards_by_owner.values())
    if cards_current_total > ZERO:
        cards_paid_pct = int(
            (cards_current_paid_total / cards_current_total * 100).quantize(
                Decimal('1'), rounding=ROUND_HALF_UP
            )
        )
    else:
        cards_paid_pct = 100 if cards_count > 0 else 0

    month_short_label = f'{format_month_short(target)}/{str(target.year)[2:]}'
    owners_with_limit = [g for g in limits_summary['by_owner'] if g['has_limit']]
    limits_single_owner_note = ''
    if (
        owner_param in (None, '', 'all')
        and len(owners_with_limit) == 1
        and owners_with_limit[0]['credit_limit']
        == limits_summary['total']['credit_limit']
        and owners_with_limit[0]['free_after_forecast']
        == limits_summary['total']['free_after_forecast']
    ):
        limits_display_owners = [
            g for g in limits_summary['by_owner'] if g is not owners_with_limit[0]
        ]
        limits_single_owner_note = f'Limite de {owners_with_limit[0]["owner_name"]}'
    else:
        limits_display_owners = limits_summary['by_owner']

    share_base = (
        cards_current_open_total
        if cards_current_open_total > ZERO
        else cards_future_total
    )
    owner_share_rows = []
    for vault in owner_card_vaults:
        share_val = (
            vault['open_total']
            if cards_current_open_total > ZERO
            else vault['future_total']
        )
        pct = (
            int(
                (share_val / share_base * 100).quantize(
                    Decimal('1'), rounding=ROUND_HALF_UP
                )
            )
            if share_base > ZERO and share_val > ZERO
            else 0
        )
        owner_share_rows.append(
            {
                'owner_name': vault['owner_name'],
                'owner_param': vault['owner_param'],
                'abbr': vault['abbr'],
                'cards_count': len(vault['cards']),
                'open_total': vault['open_total'],
                'future_total': vault['future_total'],
                'pct': pct,
                'has_auto': vault['has_auto'],
            }
        )

    cal_groups: dict[tuple[int, int, str, str], list[str]] = {}
    for item in items:
        if item.debt_type != MonthlyPlanItem.CARD:
            continue
        short_lbl = _short_card_name(item.name)
        for day_val, k_order, k_label, k_code in (
            (item.closing_day, 0, 'Fecha', 'closing'),
            (item.best_purchase_day, 1, 'Melhor dia', 'best'),
            (item.due_day, 2, 'Vence', 'due'),
        ):
            if day_val:
                names = cal_groups.setdefault((day_val, k_order, k_label, k_code), [])
                if short_lbl not in names:
                    names.append(short_lbl)

    card_calendar_events = []
    for (day_val, _k_order, k_label, k_code), names in sorted(cal_groups.items())[:8]:
        card_calendar_events.append(
            {
                'day': day_val,
                'day_label': f'Dia {day_val:02d}',
                'kind_label': k_label,
                'kind_code': k_code,
                'cards_label': ', '.join(names),
            }
        )

    if owner_param in ('self', 'spouse', 'shared'):
        limits_display_cards = [
            c for c in limits_summary['by_card'] if c['owner_param'] == owner_param
        ]
    else:
        limits_display_cards = limits_summary['by_card']

    ytd_ctx = build_year_cumulative_balance(
        household=household,
        target_month=target,
        owner_param=owner_param,
        all_items=all_items,
    )

    return {
        **ytd_ctx,
        **build_month_nav(household, target, count=8),
        'month': target,
        'month_key': f'{target:%Y-%m}',
        'month_label': format_month_label(target),
        'month_short_label': month_short_label,
        'owner_filter': owner_param or 'all',
        'cards_by_owner': cards_by_owner,
        'owner_card_vaults': owner_card_vaults,
        'owner_share_rows': owner_share_rows,
        'card_calendar_events': card_calendar_events,
        'cards_current_total': cards_current_total,
        'cards_current_open_total': cards_current_open_total,
        'cards_current_paid_total': cards_current_paid_total,
        'cards_paid_pct': cards_paid_pct,
        'cards_future_total': cards_future_total,
        'cards_count': cards_count,
        'limits_summary': limits_summary,
        'limits_display_owners': limits_display_owners,
        'limits_display_cards': limits_display_cards,
        'limits_single_owner_note': limits_single_owner_note,
        'other_debts': other_debts,
        'other_debts_monthly': other_debts_monthly,
    }


def _card_month_pills(target, household=None):
    return build_month_nav(household, target, count=8)['month_pills']


def build_card_expenses_detail(
    *,
    household: Household,
    month: date,
    card_id: int | None = None,
    kind: str = 'all',
    query: str = '',
    owner_param: str = 'all',
) -> dict:
    """Build detailed card statement, forecast breakdown, and recurring subscriptions."""
    target = normalize_month(month)
    clean_owner = (owner_param or 'all').strip().lower()
    if clean_owner not in {'all', 'self', 'spouse'}:
        clean_owner = 'all'

    owner_rank = {
        FinancialOwner.SELF: 0,
        FinancialOwner.SPOUSE: 1,
        FinancialOwner.SHARED: 2,
    }
    all_household_card_items = list(
        MonthlyPlanItem.objects.filter(
            household=household,
            debt_type=MonthlyPlanItem.CARD,
            is_active=True,
        ).select_related('financial_owner')
    )
    all_household_card_items.sort(
        key=lambda c: (owner_rank.get(c.financial_owner.type, 9), c.sort_order, c.name)
    )
    if clean_owner == 'self':
        card_items = [
            c for c in all_household_card_items if c.financial_owner.type == FinancialOwner.SELF
        ]
    elif clean_owner == 'spouse':
        card_items = [
            c for c in all_household_card_items if c.financial_owner.type == FinancialOwner.SPOUSE
        ]
    else:
        card_items = all_household_card_items

    has_multiple_owners = len({c.financial_owner_id for c in all_household_card_items}) > 1

    limit_entries = _entries_map(household, [add_months(target, idx) for idx in range(6)])
    card_limits = build_card_limits_summary(
        household=household,
        card_items=all_household_card_items,
        target=target,
        entries=limit_entries,
    )
    limits_display_cards = (
        card_limits['by_card']
        if clean_owner == 'all'
        else [c for c in card_limits['by_card'] if c['owner_param'] == clean_owner]
    )

    selected_card = None
    if card_id:
        selected_card = next((c for c in card_items if c.pk == card_id), None)

    all_month_charges = list(
        CardStatementCharge.objects.filter(
            household=household,
            item__in=card_items,
            bill_month=target,
        ).select_related('item', 'item__financial_owner', 'recurring_rule')
    )

    per_card_totals: dict[int, Decimal] = {}
    per_card_counts: dict[int, int] = {}
    for ch in all_month_charges:
        per_card_totals[ch.item_id] = per_card_totals.get(ch.item_id, ZERO) + ch.amount
        per_card_counts[ch.item_id] = per_card_counts.get(ch.item_id, 0) + 1

    card_breakdown = [
        {
            'id': c.pk,
            'name': c.name,
            'short_name': _short_card_name(c.name),
            'abbr': _bank_abbr(c.name),
            'owner_type': c.financial_owner.type,
            'owner_name': c.financial_owner.name,
            'owner_short': (
                'Eu'
                if c.financial_owner.type == FinancialOwner.SELF
                else (
                    'Esposa'
                    if c.financial_owner.type == FinancialOwner.SPOUSE
                    else c.financial_owner.name
                )
            ),
            'total': max(quantize_money(per_card_totals.get(c.pk, ZERO)), ZERO),
            'count': per_card_counts.get(c.pk, 0),
            'is_selected': selected_card is not None and c.pk == selected_card.pk,
            'limit': card_limits['by_item'].get(c.pk),
        }
        for c in card_items
    ]

    if selected_card is not None:
        all_charges = [ch for ch in all_month_charges if ch.item_id == selected_card.pk]
    else:
        all_charges = all_month_charges

    posted_total = ZERO
    forecast_installments_total = ZERO
    forecast_recurring_total = ZERO
    posted_keys_by_item: dict[int, list[str]] = {}
    cat_totals: dict[str, Decimal] = {}

    for ch in all_charges:
        if ch.recurring_rule_id:
            forecast_recurring_total += ch.amount
        elif ch.is_projected:
            forecast_installments_total += ch.amount
        else:
            posted_total += ch.amount
            if ch.amount > ZERO:
                posted_keys_by_item.setdefault(ch.item_id, []).append(
                    normalize_merchant_key(ch.description)
                )
        if ch.amount > ZERO:
            cat_name = ch.category.strip() or 'Outros'
            cat_totals[cat_name] = cat_totals.get(cat_name, ZERO) + ch.amount

    forecast_total = quantize_money(
        forecast_installments_total + forecast_recurring_total
    )
    projected_month_total = max(quantize_money(posted_total + forecast_total), ZERO)

    posted_pos = max(posted_total, ZERO)
    comp_denom = posted_pos + forecast_installments_total + forecast_recurring_total
    if comp_denom > ZERO:
        raw_parts = [
            ('posted', posted_pos),
            ('inst', forecast_installments_total),
            ('rec', forecast_recurring_total),
        ]
        comp_pcts = {}
        for key, val in raw_parts:
            if val <= ZERO:
                comp_pcts[key] = 0
            else:
                pct_val = int((val / comp_denom * 100).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
                comp_pcts[key] = max(3, pct_val)
        over = sum(comp_pcts.values()) - 100
        if over > 0:
            largest_key = max(comp_pcts, key=lambda k: comp_pcts[k])
            comp_pcts[largest_key] = max(0, comp_pcts[largest_key] - over)
        posted_pct = comp_pcts['posted']
        forecast_installments_pct = comp_pcts['inst']
        forecast_recurring_pct = comp_pcts['rec']
    else:
        posted_pct = 0
        forecast_installments_pct = 0
        forecast_recurring_pct = 0

    clean_kind = (kind or 'all').strip().lower()
    if clean_kind not in {'all', 'posted', 'installment', 'recurring'}:
        clean_kind = 'all'
    clean_query = (query or '').strip()
    norm_query = normalize_merchant_key(clean_query)

    filtered_charges = []
    for ch in all_charges:
        if clean_kind == 'posted' and ch.is_projected:
            continue
        if clean_kind == 'installment' and not (
            ch.is_projected and ch.recurring_rule_id is None
        ):
            continue
        if clean_kind == 'recurring' and ch.recurring_rule_id is None:
            continue
        if norm_query:
            desc_norm = normalize_merchant_key(ch.description)
            cat_norm = normalize_merchant_key(ch.category)
            card_norm = normalize_merchant_key(ch.item.name)
            if (
                norm_query not in desc_norm
                and norm_query not in cat_norm
                and norm_query not in card_norm
            ):
                continue
        ch.card_abbr = _bank_abbr(ch.item.name)
        ch.card_short = _short_card_name(ch.item.name)
        ch.owner_name = ch.item.financial_owner.name
        ch.owner_type = ch.item.financial_owner.type
        filtered_charges.append(ch)

    filtered_total = sum((ch.amount for ch in filtered_charges), ZERO)

    positive_cat_sum = sum(cat_totals.values(), ZERO)
    max_cat = max(cat_totals.values(), default=ZERO)
    all_categories = []
    for cat_name, cat_amt in sorted(
        cat_totals.items(), key=lambda kv: kv[1], reverse=True
    ):
        pct = (
            int((cat_amt / positive_cat_sum * 100).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
            if positive_cat_sum > ZERO
            else 0
        )
        bar_pct = (
            max(8, int((cat_amt / max_cat) * 100))
            if max_cat > ZERO
            else 8
        )
        all_categories.append(
            {
                'name': cat_name,
                'amount': quantize_money(cat_amt),
                'pct': pct,
                'bar_pct': bar_pct,
            }
        )
    top_categories = all_categories[:5]
    for idx, cat in enumerate(top_categories):
        cat['seg_class'] = f'fx-seg-{idx}'
        cat['filter_key'] = cat['name']
    extra_categories = all_categories[5:]
    for cat in extra_categories:
        cat['filter_key'] = cat['name']
    extra_cat_names = {c['name'] for c in extra_categories}
    for ch in filtered_charges:
        disp_cat = ch.category.strip() or 'Outros'
        ch.display_category = disp_cat
        ch.is_extra_category = disp_cat in extra_cat_names
        ch.merchant_pattern = extract_merchant_pattern(ch.description)

    extra_categories_total = quantize_money(
        sum((c['amount'] for c in extra_categories), ZERO)
    )
    extra_categories_pct = (
        int(
            (extra_categories_total / positive_cat_sum * 100).quantize(
                Decimal('1'), rounding=ROUND_HALF_UP
            )
        )
        if (positive_cat_sum > ZERO and extra_categories_total > ZERO)
        else 0
    )
    extra_categories_bar_pct = (
        max(8, int((extra_categories_total / max_cat) * 100))
        if (max_cat > ZERO and extra_categories_total > ZERO)
        else 8
    )

    circumference = 263.89
    donut_segments = []
    if positive_cat_sum > ZERO:
        slices = [
            (cat['name'], cat['amount'], cat['pct'], cat['seg_class'], cat['filter_key'])
            for cat in top_categories
        ]
        if extra_categories_total > ZERO:
            slices.append(
                (
                    f'Outras ({len(extra_categories)})',
                    extra_categories_total,
                    extra_categories_pct,
                    'fx-seg-other',
                    '__others__',
                )
            )
        offset = 0.0
        for s_name, s_amt, s_pct, s_cls, s_key in slices:
            frac = float(s_amt / positive_cat_sum)
            seg_len = max(0.0, frac * circumference)
            donut_segments.append(
                {
                    'name': s_name,
                    'amount': s_amt,
                    'pct': s_pct,
                    'seg_class': s_cls,
                    'filter_key': s_key,
                    'dasharray': f'{seg_len:.2f} {circumference:.2f}',
                    'dashoffset': f'{-offset:.2f}',
                }
            )
            offset += seg_len

    paid_card_ids = set(
        MonthlyEntry.objects.filter(
            household=household,
            item__in=card_items,
            month=target,
            is_paid=True,
        ).values_list('item_id', flat=True)
    )
    forecast_rule_ids = {
        ch.recurring_rule_id for ch in all_charges if ch.recurring_rule_id is not None
    }
    rules_qs = (
        CardRecurringRule.objects.filter(
            household=household,
            item__in=card_items,
        )
        .exclude(auto_detected=True, is_active=False, is_dismissed=False)
        .select_related('item', 'item__financial_owner')
    )
    if selected_card is not None:
        rules_qs = rules_qs.filter(item=selected_card)

    recurring_rules = []
    scheduled_future_rules = []
    for rule in rules_qs.order_by('-is_active', 'is_dismissed', 'item_id', 'name'):
        if rule.start_month and target < rule.start_month:
            scheduled_future_rules.append(
                {
                    'rule': rule,
                    'month_status': 'scheduled',
                    'month_status_label': (
                        f'Começa em {format_month_short(rule.start_month)}/'
                        f'{str(rule.start_month.year)[2:]}'
                    ),
                    'card_abbr': _bank_abbr(rule.item.name),
                    'card_short': _short_card_name(rule.item.name),
                    'owner_name': rule.item.financial_owner.name,
                    'owner_type': rule.item.financial_owner.type,
                }
            )
            continue
        if rule.end_month and target > rule.end_month:
            continue

        item_posted_keys = posted_keys_by_item.get(rule.item_id, [])
        debited_now = any(
            pattern_matches_description(rule.match_pattern, desc_key)
            for desc_key in item_posted_keys
        )
        skipped_now = rule.is_skipped_for(target)
        if not rule.is_active or rule.is_dismissed:
            month_status = 'paused'
            month_status_label = 'Pausada'
        elif skipped_now:
            month_status = 'skipped'
            month_status_label = 'Retirado deste mês'
        elif debited_now:
            month_status = 'posted'
            month_status_label = 'Já na fatura'
        elif rule.item_id in paid_card_ids:
            month_status = 'paid'
            month_status_label = 'Fatura paga'
        elif rule.pk in forecast_rule_ids:
            month_status = 'forecast'
            month_status_label = 'Previsto neste mês'
        else:
            month_status = 'pending'
            month_status_label = 'Previsto'

        recurring_rules.append(
            {
                'rule': rule,
                'month_status': month_status,
                'month_status_label': month_status_label,
                'is_skipped_month': skipped_now,
                'can_skip_month': (
                    rule.is_active
                    and not rule.is_dismissed
                    and month_status in {'forecast', 'pending', 'skipped'}
                ),
                'card_abbr': _bank_abbr(rule.item.name),
                'card_short': _short_card_name(rule.item.name),
                'owner_name': rule.item.financial_owner.name,
                'owner_type': rule.item.financial_owner.type,
            }
        )

    recurring_active_monthly_total = quantize_money(
        sum(
            (
                r['rule'].expected_amount
                for r in recurring_rules
                if r['rule'].is_active
                and not r['rule'].is_dismissed
                and not r['is_skipped_month']
            ),
            ZERO,
        )
    )

    return {
        **_cycle_context(household, target),
        **build_month_nav(household, target, count=8),
        'month': target,
        'month_key': f'{target:%Y-%m}',
        'month_label': format_month_label(target),
        'owner_filter': clean_owner,
        'has_multiple_owners': has_multiple_owners,
        'card_items': card_items,
        'card_breakdown': card_breakdown,
        'card_limits': card_limits,
        'limits_display_cards': limits_display_cards,
        'selected_card': selected_card,
        'selected_card_id': selected_card.pk if selected_card else None,
        'kind': clean_kind,
        'query': clean_query,
        'charges': filtered_charges,
        'charges_count': len(filtered_charges),
        'filtered_total': quantize_money(filtered_total),
        'posted_total': quantize_money(posted_total),
        'forecast_installments_total': quantize_money(forecast_installments_total),
        'forecast_recurring_total': quantize_money(forecast_recurring_total),
        'forecast_total': forecast_total,
        'projected_month_total': projected_month_total,
        'posted_pct': posted_pct,
        'forecast_installments_pct': forecast_installments_pct,
        'forecast_recurring_pct': forecast_recurring_pct,
        'top_categories': top_categories,
        'extra_categories': extra_categories,
        'total_categories_count': len(all_categories),
        'extra_categories_total': extra_categories_total,
        'extra_categories_pct': extra_categories_pct,
        'extra_categories_bar_pct': extra_categories_bar_pct,
        'donut_segments': donut_segments,
        'recurring_rules': recurring_rules,
        'scheduled_future_rules': scheduled_future_rules,
        'recurring_rules_active_count': sum(
            1
            for r in recurring_rules
            if r['rule'].is_active
            and not r['rule'].is_dismissed
            and not r['is_skipped_month']
        ),
        'recurring_active_monthly_total': recurring_active_monthly_total,
        'canonical_categories': CANONICAL_CATEGORIES,
        'category_rules_count': CardCategoryRule.objects.filter(
            household=household
        ).count(),
        'has_ai_categorizer': bool((os.environ.get('GEMINI_API_KEY') or '').strip()),
    }


def _bank_abbr(name: str) -> str:
    lower = name.lower()
    if 'nubank' in lower:
        return 'NU'
    if 'inter' in lower:
        return 'IN'
    if 'mercado' in lower:
        return 'MP'
    if 'ita' in lower:
        return 'IT'
    if 'santander' in lower:
        return 'SA'
    if 'xp' in lower:
        return 'XP'
    if 'c6' in lower:
        return 'C6'
    words = [w for w in name.split() if len(w) > 1]
    if len(words) >= 2:
        return (words[0][0] + words[1][0]).upper()
    return name[:2].upper() if name else 'CT'


_BANK_DISPLAY_MATCHES = (
    ('nu pagamentos', 'Nubank'),
    ('nubank', 'Nubank'),
    ('banco inter', 'Inter'),
    ('inter', 'Inter'),
    ('mercado pago', 'Mercado Pago'),
    ('itaú', 'Itaú'),
    ('itau', 'Itaú'),
    ('santander', 'Santander'),
    ('bradesco', 'Bradesco'),
    ('banco do brasil', 'Banco do Brasil'),
    ('caixa', 'Caixa'),
    ('c6', 'C6 Bank'),
    ('btg', 'BTG Pactual'),
    ('xp', 'XP'),
)


def _clean_bank_display_name(raw_name: str, connector_name: str = '') -> str:
    lowered = (raw_name or '').strip().lower()
    for needle, label in _BANK_DISPLAY_MATCHES:
        if needle in lowered:
            return label
    cleaned = (raw_name or '').strip()
    for suffix in (' — Conta corrente', ' — Poupança', ' - Conta corrente', ' - Poupança'):
        if cleaned.endswith(suffix):
            cleaned = cleaned[: -len(suffix)].strip()
    return cleaned or (connector_name or '').strip() or 'Conta'


def build_bank_balances_summary(
    *,
    household: Household,
    owner_param: str | None = None,
) -> dict:
    """Summarize real checking/savings cash balances synced via Open Finance.

    Strictly read-only and isolated from monthly planner surplus calculations.
    """
    clean_owner = (owner_param or 'all').strip().lower()
    if clean_owner not in {'all', 'self', 'spouse'}:
        clean_owner = 'all'

    links = list(
        PluggyAccountLink.objects.filter(
            household=household,
            pluggy_type='BANK',
        ).select_related('item', 'account', 'account__financial_owner')
    )

    owner_rank = {'self': 0, 'spouse': 1, 'shared': 2}
    owner_labels = {'self': 'Eu', 'spouse': 'Esposa', 'shared': 'Casa'}
    owner_abbrs = {'self': 'EU', 'spouse': 'ES', 'shared': 'CA'}

    accounts: list[dict] = []
    owner_buckets: dict[str, dict] = {}
    total_balance = ZERO
    synced_count = 0
    last_updated_at = None

    for link in links:
        owner_key = (link.item.owner_profile or '').strip().lower()
        if owner_key not in {'self', 'spouse'}:
            owner_key = (link.account.financial_owner.type or 'shared').strip().lower()
        if clean_owner in {'self', 'spouse'} and owner_key != clean_owner:
            continue

        owner_label = owner_labels.get(owner_key, link.account.financial_owner.name)
        owner_abbr = owner_abbrs.get(owner_key, owner_label[:2].upper())
        bank_name = _clean_bank_display_name(link.account.name, link.item.connector_name)
        abbr = _bank_abbr(bank_name)
        subtype_label = (
            'Poupança' if link.pluggy_subtype == 'SAVINGS_ACCOUNT' else 'Conta corrente'
        )
        balance = (
            quantize_money(link.synced_balance)
            if link.synced_balance is not None
            else None
        )
        updated_at = link.balance_updated_at
        updated_label = (
            timezone.localtime(updated_at).strftime('%d/%m às %Hh%M')
            if updated_at
            else ''
        )

        acc_entry = {
            'id': link.pk,
            'pluggy_account_id': link.pluggy_account_id,
            'bank_name': bank_name,
            'raw_name': link.account.name,
            'abbr': abbr,
            'subtype': link.pluggy_subtype,
            'subtype_label': subtype_label,
            'owner_key': owner_key,
            'owner_label': owner_label,
            'owner_abbr': owner_abbr,
            'balance': balance,
            'is_negative': bool(balance is not None and balance < ZERO),
            'updated_at': updated_at,
            'updated_iso': updated_at.isoformat() if updated_at else '',
            'updated_label': updated_label,
        }
        accounts.append(acc_entry)

        bucket = owner_buckets.setdefault(
            owner_key,
            {
                'owner_key': owner_key,
                'owner_label': owner_label,
                'abbr': owner_abbr,
                'total_balance': ZERO,
                'accounts_count': 0,
                'synced_count': 0,
                'accounts': [],
            },
        )
        bucket['accounts_count'] += 1
        bucket['accounts'].append(acc_entry)

        if balance is not None:
            total_balance += balance
            synced_count += 1
            bucket['total_balance'] += balance
            bucket['synced_count'] += 1
        if updated_at is not None and (
            last_updated_at is None or updated_at > last_updated_at
        ):
            last_updated_at = updated_at

    sort_key = lambda a: (  # noqa: E731
        owner_rank.get(a['owner_key'], 9),
        0 if a['balance'] is not None else 1,
        -(a['balance'] if a['balance'] is not None else ZERO),
        a['bank_name'].lower(),
        a['subtype_label'].lower(),
    )
    accounts.sort(key=sort_key)

    by_owner = []
    for bucket in sorted(
        owner_buckets.values(), key=lambda b: (owner_rank.get(b['owner_key'], 9), b['owner_key'])
    ):
        bucket['accounts'].sort(key=sort_key)
        bucket['total_balance'] = quantize_money(bucket['total_balance'])
        bucket['has_synced_balance'] = bucket['synced_count'] > 0
        bucket['is_negative'] = bucket['total_balance'] < ZERO
        by_owner.append(bucket)

    total_balance = quantize_money(total_balance)
    return {
        'total_balance': total_balance,
        'is_negative': total_balance < ZERO,
        'has_synced_balance': synced_count > 0,
        'accounts_count': len(accounts),
        'synced_count': synced_count,
        'has_multiple_owners': len(by_owner) > 1,
        'by_owner': by_owner,
        'accounts': accounts,
        'last_updated_at': last_updated_at,
        'last_updated_iso': last_updated_at.isoformat() if last_updated_at else '',
        'last_updated_label': (
            timezone.localtime(last_updated_at).strftime('%d/%m às %Hh%M')
            if last_updated_at
            else ''
        ),
    }


PENDING_CATEGORIES = ('', 'Outros')
_CATEGORY_SUGGESTIONS = (
    'Mercado',
    'Restaurantes e Delivery',
    'Casa e Utilidades',
    'Trabalho, IA e Tech',
    'Vestuário e Beleza',
    'Compras Online',
)


def _category_cards(totals, counts):
    total = sum(totals.values(), ZERO)
    largest = max(totals.values(), default=ZERO)
    cards = []
    for index, (name, amount) in enumerate(totals.most_common()):
        cards.append(
            {
                'name': name,
                'total': amount,
                'count': counts[name],
                'pct': int(
                    (amount * 100 / total).to_integral_value(rounding=ROUND_HALF_UP)
                ),
                'bar_pct': max(1, int(amount * 100 / largest)),
                'tone_class': 'cat-tone-other'
                if name == 'Outros'
                else f'cat-tone-{index % 6}',
            }
        )
    return cards, total


def category_charges_for_owner(
    *, household, owner_param, include_historical: bool = False
):
    charges = CardStatementCharge.objects.filter(
        household=household, item__household=household
    )
    if not include_historical:
        start = get_planning_start_month(household)
        if start is not None:
            charges = charges.filter(bill_month__gte=start)
    if owner_param in ('self', 'spouse'):
        charges = charges.filter(item__financial_owner__type=owner_param)
    return charges


def _category_progress(total_count, pending_count, pending_total, groups_count):
    categorized = total_count - pending_count
    return {
        'pending_groups_count': groups_count,
        'pending_charges_count': pending_count,
        'pending_total': pending_total,
        'total_charges_count': total_count,
        'categorized_charges_count': categorized,
        'categorized_pct': categorized * 100 // total_count if total_count else 100,
    }


def build_categories_progress(
    *, household, owner_param, include_historical: bool = False
):
    """Refresh triage counters without rebuilding cards or matching every rule."""
    charges = category_charges_for_owner(
        household=household,
        owner_param=owner_param,
        include_historical=include_historical,
    )
    pending = charges.filter(category__in=PENDING_CATEGORIES).order_by()
    patterns = set()
    count = 0
    total = ZERO
    for description, amount in pending.values_list('description', 'amount').iterator():
        patterns.add(extract_merchant_pattern(description) or description)
        count += 1
        total += amount
    return _category_progress(charges.count(), count, total, len(patterns))


def build_categories_hub(
    *, household, month, owner_param='all', tab='pending', include_historical=False
):
    """A triagem respeita o ciclo anual ativo do Lar (salvo include_historical=True).
    O mês limita só a visão geral. Regras e sugestões usam todo o histórico do Lar.
    """
    target = normalize_month(month)
    owner = owner_param if owner_param in ('self', 'spouse') else 'all'
    start = get_planning_start_month(household)
    rules = list(CardCategoryRule.objects.filter(household=household))
    descriptions = Counter()
    usage = Counter()
    totals = Counter()
    counts = Counter()
    groups = {}
    total_count = pending_count = 0
    pending_total = ZERO

    charges = (
        category_charges_for_owner(
            household=household, owner_param='all', include_historical=True
        )
        .select_related('item__financial_owner')
        .only(
            'description',
            'category',
            'raw_category',
            'transaction_date',
            'amount',
            'bill_month',
            'item__name',
            'item__financial_owner__type',
        )
        .order_by('-transaction_date', '-pk')
    )
    for ch in charges.iterator():
        if rules:
            descriptions[normalize_merchant_text(ch.description)] += 1
        if ch.category in CANONICAL_CATEGORIES_SET and ch.category != 'Outros':
            usage[ch.category] += 1

        holder = ch.item.financial_owner
        if owner != 'all' and holder.type != owner:
            continue
        if ch.bill_month == target and ch.amount > ZERO:
            name = ch.category or 'Outros'
            totals[name] += ch.amount
            counts[name] += 1
        if not include_historical and start is not None and ch.bill_month < start:
            continue
        total_count += 1
        if ch.category not in PENDING_CATEGORIES:
            continue

        pending_count += 1
        pending_total += ch.amount
        pattern = extract_merchant_pattern(ch.description) or ch.description
        if pattern not in groups:
            # Newest charge supplies the sample, date and primary card.
            groups[pattern] = {
                'pattern': pattern,
                'sample_description': ch.description,
                'raw_category': ch.raw_category,
                'charge_ids': [],
                'total_amount': ZERO,
                'latest_date': ch.transaction_date,
                'card_abbr': _bank_abbr(ch.item.name),
                'cards': {},
                'owners': {},
            }
        group = groups[pattern]
        group['charge_ids'].append(ch.pk)
        group['total_amount'] += ch.amount
        group['cards'][ch.item_id] = _short_card_name(ch.item.name)
        group['owners'][holder.type] = {
            'type': holder.type,
            'label': holder.get_type_display(),
        }

    frequent = [name for name, _ in usage.most_common(6)]
    suggestions = list(dict.fromkeys([*frequent, *_CATEGORY_SUGGESTIONS]))[:6]
    pending_groups = sorted(
        groups.values(), key=lambda g: g['total_amount'], reverse=True
    )
    for group in pending_groups:
        group['charges_count'] = len(group['charge_ids'])
        group['cards_summary'] = ' · '.join(group.pop('cards').values())
        group['owner_badges'] = list(group.pop('owners').values())
        group['suggested_categories'] = suggestions

    for rule in rules:
        rule.matched_count = sum(
            count
            for desc, count in descriptions.items()
            if category_pattern_matches(rule.match_pattern, desc)
        )

    category_cards, month_total = _category_cards(totals, counts)
    return {
        **_cycle_context(household, target),
        **build_month_nav(household, target, count=8),
        'include_historical': include_historical,
        'has_historical_cutoff': start is not None,
        'month': target,
        'month_key': f'{target:%Y-%m}',
        'month_label': format_month_label(target),
        'owner_filter': owner,
        'active_hub_tab': tab if tab in ('pending', 'overview', 'rules') else 'pending',
        'pending_groups': pending_groups,
        **_category_progress(
            total_count, pending_count, pending_total, len(pending_groups)
        ),
        'category_cards': category_cards,
        'month_categorized_total': month_total,
        'rules': rules,
        'canonical_categories': CANONICAL_CATEGORIES,
        'canonical_categories_selectable': CANONICAL_CATEGORIES,
        'has_ai_categorizer': bool((os.environ.get('GEMINI_API_KEY') or '').strip()),
    }

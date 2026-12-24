"""Auto-detection and automatic statement reconciliation for recurring card charges."""

import calendar
import re
from collections import defaultdict
from datetime import date
from decimal import Decimal

from django.utils import timezone

from planner.categorization import resolve_charge_category
from planner.models import (
    USD_FORECAST_RATE,
    CardCategoryRule,
    CardRecurringRule,
    CardStatementCharge,
    MonthlyEntry,
    MonthlyPlanItem,
    add_months,
    months_between,
    normalize_month,
)

CENT = Decimal('0.01')
ZERO = Decimal('0.00')

EXCLUDED_FEE_KEYWORDS = (
    'iof',
    'juros',
    'multa',
    'tarifa',
    'encargos',
    'rotativo',
    'anuidade',
)

SUBSCRIPTION_HINTS = (
    'chatgpt',
    'openai',
    'claude',
    'anthropic',
    'netflix',
    'spotify',
    'icloud',
    'apple com',
    'google',
    'youtube',
    'prime',
    'disney',
    'hbo',
    'globoplay',
    'ifood club',
    'meli',
    'gympass',
    'wellhub',
    'totalpass',
    'contabo',
    'cursor',
    'github',
    'vercel',
    'cloudflare',
    'adobe',
    'microsoft',
    'canva',
    'notion',
    'vivo',
    'claro',
    'tim',
    'seguro',
    'academia',
    'assinatura',
    'sub',
)


def normalize_merchant_key(text: str | None) -> str:
    return CardRecurringRule.normalize_pattern(text)


def safe_month_day(month_start: date, day: int) -> date:
    max_day = calendar.monthrange(month_start.year, month_start.month)[1]
    clamped = max(1, min(int(day or 10), max_day))
    return date(month_start.year, month_start.month, clamped)


def _display_name_for_charge(raw: str) -> str:
    cleaned = re.sub(r'\s+', ' ', (raw or '').strip())
    return cleaned[:120] or 'Recorrente'


def pattern_matches_description(pattern: str, norm_description: str) -> bool:
    if len(pattern) < 3 or len(norm_description) < 3:
        return False
    return pattern in norm_description or norm_description in pattern


def determine_open_cycle_month(
    plan_item: MonthlyPlanItem,
    reference_month: date | None = None,
) -> date:
    """Return the first unclosed billing month for `plan_item`."""
    target = normalize_month(reference_month or timezone.localdate())
    paid_target = MonthlyEntry.objects.filter(
        household_id=plan_item.household_id,
        item=plan_item,
        month=target,
        is_paid=True,
    ).exists()
    return add_months(target, 1) if paid_target else target


def _comparable_amount(charge: CardStatementCharge) -> Decimal:
    if charge.original_currency != 'BRL' and charge.original_amount is not None:
        return charge.original_amount
    return charge.amount


def _series_qualifies(rows: list[CardStatementCharge], *, has_hint: bool) -> bool:
    months = sorted({row.bill_month for row in rows})
    if len(months) < 2:
        return False

    amounts = [_comparable_amount(row) for row in rows]
    min_amt = min(amounts)
    max_amt = max(amounts)
    avg_amt = sum(amounts, ZERO) / Decimal(len(amounts))
    days = [row.transaction_date.day for row in rows]
    day_spread = max(days) - min(days)

    if len(months) >= 3:
        tolerance = max(Decimal('2.00'), avg_amt * Decimal('0.12'))
        return (max_amt - min_amt) <= tolerance and (day_spread <= 10 or has_hint)

    tolerance = max(Decimal('1.00'), avg_amt * Decimal('0.05'))
    months_close = add_months(months[0], 1) == months[1]
    return (
        months_close
        and (max_amt - min_amt) <= tolerance
        and (has_hint or day_spread <= 4)
    )


def _rule_pricing_from_charge(latest: CardStatementCharge) -> tuple[str, Decimal | None, Decimal]:
    if latest.original_currency == 'USD' and latest.original_amount is not None:
        foreign = abs(latest.original_amount).quantize(CENT)
        brl = (foreign * USD_FORECAST_RATE).quantize(CENT)
        return ('USD', foreign, brl)
    return ('BRL', None, latest.amount)


def detect_recurring_rules_for_card(
    *,
    household,
    plan_item: MonthlyPlanItem,
    reference_month: date | None = None,
    open_cycle_month: date | None = None,
) -> list[CardRecurringRule]:
    """Detect stable monthly card subscriptions charged in the previous billing month."""
    ref_month = normalize_month(reference_month or timezone.localdate())
    active_cycle = (
        normalize_month(open_cycle_month)
        if open_cycle_month is not None
        else determine_open_cycle_month(plan_item, ref_month)
    )
    prev_month = add_months(active_cycle, -1)
    window_start = add_months(active_cycle, -6)
    window_end = add_months(active_cycle, 1)
    recent_cutoff = prev_month

    charges = list(
        CardStatementCharge.objects.filter(
            household=household,
            item=plan_item,
            is_projected=False,
            recurring_rule__isnull=True,
            installment_number__isnull=True,
            amount__gt=ZERO,
            bill_month__gte=window_start,
            bill_month__lte=window_end,
        ).order_by('bill_month', 'transaction_date', 'id')
    )
    has_prev_month_history = any(ch.bill_month == prev_month for ch in charges)

    grouped: dict[str, list[CardStatementCharge]] = defaultdict(list)
    for charge in charges:
        key = normalize_merchant_key(charge.description)
        if len(key) < 3:
            continue
        if any(fee in key for fee in EXCLUDED_FEE_KEYWORDS):
            continue
        grouped[key].append(charge)

    synced_rules: list[CardRecurringRule] = []
    qualified_rule_ids: set[int] = set()

    for key, rows in grouped.items():
        months = sorted({row.bill_month for row in rows})
        if len(months) < 2 or months[-1] < recent_cutoff:
            continue

        has_hint = any(hint in key for hint in SUBSCRIPTION_HINTS)
        latest = rows[-1]
        qualifies = _series_qualifies(rows, has_hint=has_hint)

        # Fallback: ignore older outlier prices if recent consecutive months match a fixed tier
        if not qualifies:
            latest_cmp = _comparable_amount(latest)
            tier_tol = max(Decimal('1.00'), latest_cmp * Decimal('0.05'))
            recent_tier = [
                row
                for row in rows
                if row.bill_month >= add_months(months[-1], -2)
                and abs(_comparable_amount(row) - latest_cmp) <= tier_tol
            ]
            qualifies = _series_qualifies(recent_tier, has_hint=has_hint)

        if not qualifies:
            continue

        cur_code, foreign_amt, expected_brl = _rule_pricing_from_charge(latest)
        rule = CardRecurringRule.objects.filter(
            household=household,
            item=plan_item,
            match_pattern=key,
        ).first()

        if rule is not None:
            if rule.is_dismissed:
                continue
            if rule.auto_detected:
                updated = False
                if not rule.is_active:
                    rule.is_active = True
                    updated = True
                if rule.currency_code != cur_code:
                    rule.currency_code = cur_code
                    updated = True
                if rule.foreign_amount != foreign_amt:
                    rule.foreign_amount = foreign_amt
                    updated = True
                if rule.expected_amount != expected_brl:
                    rule.expected_amount = expected_brl
                    updated = True
                if rule.expected_day != latest.transaction_date.day:
                    rule.expected_day = latest.transaction_date.day
                    updated = True
                if updated:
                    rule.full_clean()
                    rule.save(
                        update_fields=[
                            'is_active',
                            'currency_code',
                            'foreign_amount',
                            'expected_amount',
                            'expected_day',
                            'updated_at',
                        ]
                    )
            qualified_rule_ids.add(rule.pk)
            synced_rules.append(rule)
            continue

        rule = CardRecurringRule(
            household=household,
            item=plan_item,
            name=_display_name_for_charge(latest.description),
            match_pattern=key,
            currency_code=cur_code,
            foreign_amount=foreign_amt,
            expected_amount=expected_brl,
            expected_day=latest.transaction_date.day,
            auto_detected=True,
            is_active=True,
            is_dismissed=False,
        )
        rule.full_clean()
        rule.save()
        qualified_rule_ids.add(rule.pk)
        synced_rules.append(rule)

    if has_prev_month_history:
        CardRecurringRule.objects.filter(
            household=household,
            item=plan_item,
            auto_detected=True,
            is_active=True,
            is_dismissed=False,
        ).exclude(pk__in=qualified_rule_ids).update(
            is_active=False,
            updated_at=timezone.now(),
        )

    return synced_rules


def reconcile_card_recurring_forecasts(
    *,
    household,
    plan_item: MonthlyPlanItem,
    open_cycle_month: date,
    months_ahead: int = 12,
    sync_entry_totals: bool = True,
) -> dict:
    """Project active recurring rules and planned purchases until real charges debit."""
    start = normalize_month(open_cycle_month)
    active_rules = list(
        CardRecurringRule.objects.filter(
            household=household,
            item=plan_item,
            is_active=True,
            is_dismissed=False,
        ).order_by('id')
    )
    active_rule_ids = {r.pk for r in active_rules}

    max_span = months_ahead
    for rule in active_rules:
        if rule.total_installments and rule.start_month:
            end_offset = (
                months_between(
                    start,
                    add_months(rule.start_month, rule.total_installments - 1),
                )
                + 1
            )
            if end_offset > max_span:
                max_span = min(end_offset, 24)
    months = [add_months(start, offset) for offset in range(max_span)]

    # Drop all future forecasts for paused/dismissed rules even outside the current window.
    CardStatementCharge.objects.filter(
        household=household,
        item=plan_item,
        bill_month__gte=start,
        recurring_rule__isnull=False,
    ).exclude(recurring_rule_id__in=active_rule_ids).delete()

    forecasts_active = 0
    household_rules = list(CardCategoryRule.objects.filter(household=household))
    reconciled_count = 0

    for month in months:
        entry = MonthlyEntry.objects.filter(
            household=household,
            item=plan_item,
            month=month,
        ).first()
        if entry is not None and entry.is_paid:
            CardStatementCharge.objects.filter(
                household=household,
                item=plan_item,
                bill_month=month,
                recurring_rule__isnull=False,
            ).delete()
            continue

        posted_charges = list(
            CardStatementCharge.objects.filter(
                household=household,
                item=plan_item,
                bill_month=month,
                is_projected=False,
                recurring_rule__isnull=True,
                amount__gt=ZERO,
            )
        )
        posted_keys = [normalize_merchant_key(ch.description) for ch in posted_charges]

        month_offset = months_between(start, month)
        for rule in active_rules:
            inst_num = None
            inst_total = None
            in_window = True
            if rule.total_installments:
                rule_start = normalize_month(rule.start_month or start)
                inst_offset = months_between(rule_start, month)
                if inst_offset < 0 or inst_offset >= rule.total_installments:
                    in_window = False
                else:
                    inst_num = inst_offset + 1
                    inst_total = rule.total_installments
            else:
                if month_offset >= months_ahead:
                    in_window = False
                elif rule.start_month and month < normalize_month(rule.start_month):
                    in_window = False

            ext_id = f'recurring-{rule.pk}#{month:%Y-%m}'[:128]
            if not in_window or rule.is_skipped_for(month):
                CardStatementCharge.objects.filter(
                    household=household,
                    item=plan_item,
                    external_id=ext_id,
                ).delete()
                continue

            matched_real = any(
                pattern_matches_description(rule.match_pattern, desc_key)
                for desc_key in posted_keys
            )
            if matched_real:
                deleted, _ = CardStatementCharge.objects.filter(
                    household=household,
                    item=plan_item,
                    external_id=ext_id,
                ).delete()
                reconciled_count += 1 if deleted else 0
                continue

            tx_date = (
                rule.purchase_date
                if (rule.purchase_date and inst_num == 1)
                else safe_month_day(month, rule.expected_day)
            )
            category_label, category_source = resolve_charge_category(
                rule.name,
                raw_category='',
                household_rules=household_rules,
            )
            orig_cur = rule.currency_code if rule.currency_code != 'BRL' else 'BRL'
            orig_amt = rule.foreign_amount if rule.currency_code != 'BRL' else None
            forecast, created = CardStatementCharge.objects.get_or_create(
                household=household,
                item=plan_item,
                external_id=ext_id,
                defaults={
                    'recurring_rule': rule,
                    'bill_month': month,
                    'transaction_date': tx_date,
                    'description': rule.name[:200],
                    'category': category_label,
                    'category_source': category_source,
                    'amount': rule.expected_amount,
                    'original_currency': orig_cur,
                    'original_amount': orig_amt,
                    'installment_number': inst_num,
                    'total_installments': inst_total,
                    'is_projected': True,
                },
            )
            if not created:
                changed = False
                if forecast.recurring_rule_id != rule.pk:
                    forecast.recurring_rule = rule
                    changed = True
                if forecast.bill_month != month:
                    forecast.bill_month = month
                    changed = True
                if forecast.transaction_date != tx_date:
                    forecast.transaction_date = tx_date
                    changed = True
                if forecast.description != rule.name[:200]:
                    forecast.description = rule.name[:200]
                    changed = True
                if (
                    forecast.category_source != CardStatementCharge.CATEGORY_SOURCE_MANUAL
                    and (
                        forecast.category != category_label
                        or forecast.category_source != category_source
                    )
                ):
                    forecast.category = category_label
                    forecast.category_source = category_source
                    changed = True
                if forecast.amount != rule.expected_amount:
                    forecast.amount = rule.expected_amount
                    changed = True
                if forecast.original_currency != orig_cur:
                    forecast.original_currency = orig_cur
                    changed = True
                if forecast.original_amount != orig_amt:
                    forecast.original_amount = orig_amt
                    changed = True
                if forecast.installment_number != inst_num:
                    forecast.installment_number = inst_num
                    changed = True
                if forecast.total_installments != inst_total:
                    forecast.total_installments = inst_total
                    changed = True
                if not forecast.is_projected:
                    forecast.is_projected = True
                    changed = True
                if changed:
                    forecast.full_clean()
                    forecast.save()
            forecasts_active += 1

        if sync_entry_totals and plan_item.pluggy_account_link_id is not None:
            month_real_charges = list(
                CardStatementCharge.objects.filter(
                    household=household,
                    item=plan_item,
                    bill_month=month,
                    recurring_rule__isnull=True,
                )
            )
            if month_real_charges:
                total = sum((ch.amount for ch in month_real_charges), ZERO)
                clamped = max(total, ZERO).quantize(CENT)
                if entry is None:
                    MonthlyEntry.objects.create(
                        household=household,
                        item=plan_item,
                        month=month,
                        amount=clamped,
                        is_paid=False,
                    )
                elif entry.amount != clamped:
                    entry.amount = clamped
                    entry.full_clean()
                    entry.save(update_fields=['amount', 'updated_at'])

    return {
        'forecasts_active': forecasts_active,
        'reconciled': reconciled_count,
    }

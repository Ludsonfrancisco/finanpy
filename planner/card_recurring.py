"""Auto-detection and automatic statement reconciliation for recurring card charges."""

import calendar
import re
from collections import defaultdict
from datetime import date
from decimal import Decimal

from django.utils import timezone

from planner.models import (
    CardRecurringRule,
    CardStatementCharge,
    MonthlyEntry,
    MonthlyPlanItem,
    add_months,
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


def detect_recurring_rules_for_card(
    *,
    household,
    plan_item: MonthlyPlanItem,
    reference_month: date | None = None,
) -> list[CardRecurringRule]:
    """Detect stable monthly card subscriptions from synced Pluggy history."""
    ref_month = normalize_month(reference_month or timezone.localdate())
    window_start = add_months(ref_month, -6)
    window_end = add_months(ref_month, 1)
    recent_cutoff = add_months(ref_month, -1)

    charges = CardStatementCharge.objects.filter(
        household=household,
        item=plan_item,
        is_projected=False,
        recurring_rule__isnull=True,
        installment_number__isnull=True,
        amount__gt=ZERO,
        bill_month__gte=window_start,
        bill_month__lte=window_end,
    ).order_by('bill_month', 'transaction_date', 'id')

    grouped: dict[str, list[CardStatementCharge]] = defaultdict(list)
    for charge in charges:
        key = normalize_merchant_key(charge.description)
        if len(key) < 3:
            continue
        if any(fee in key for fee in EXCLUDED_FEE_KEYWORDS):
            continue
        grouped[key].append(charge)

    synced_rules: list[CardRecurringRule] = []

    for key, rows in grouped.items():
        months = sorted({row.bill_month for row in rows})
        if len(months) < 2:
            continue
        if months[-1] < recent_cutoff:
            continue

        # Take one representative charge per bill_month (avoid multi-visit spots looking fixed
        # only when amounts bounce wildly; min/max across all rows handles variability too).
        amounts = [row.amount for row in rows]
        min_amt = min(amounts)
        max_amt = max(amounts)
        avg_amt = sum(amounts, ZERO) / Decimal(len(amounts))
        days = [row.transaction_date.day for row in rows]
        day_spread = max(days) - min(days)
        has_hint = any(hint in key for hint in SUBSCRIPTION_HINTS)

        qualifies = False
        if len(months) >= 3:
            tolerance = max(Decimal('2.00'), avg_amt * Decimal('0.12'))
            if (max_amt - min_amt) <= tolerance and (day_spread <= 10 or has_hint):
                qualifies = True
        elif len(months) == 2:
            tolerance = max(Decimal('1.00'), avg_amt * Decimal('0.05'))
            months_close = add_months(months[0], 1) == months[1]
            if (
                months_close
                and (max_amt - min_amt) <= tolerance
                and (has_hint or day_spread <= 4)
            ):
                qualifies = True

        if not qualifies:
            continue

        latest = rows[-1]
        rule = CardRecurringRule.objects.filter(
            household=household,
            item=plan_item,
            match_pattern=key,
        ).first()

        if rule is not None:
            if rule.is_dismissed:
                continue
            if rule.auto_detected and rule.is_active:
                updated = False
                if rule.expected_amount != latest.amount:
                    rule.expected_amount = latest.amount
                    updated = True
                if rule.expected_day != latest.transaction_date.day:
                    rule.expected_day = latest.transaction_date.day
                    updated = True
                if updated:
                    rule.full_clean()
                    rule.save(update_fields=['expected_amount', 'expected_day', 'updated_at'])
            synced_rules.append(rule)
            continue

        rule = CardRecurringRule(
            household=household,
            item=plan_item,
            name=_display_name_for_charge(latest.description),
            match_pattern=key,
            expected_amount=latest.amount,
            expected_day=latest.transaction_date.day,
            auto_detected=True,
            is_active=True,
            is_dismissed=False,
        )
        rule.full_clean()
        rule.save()
        synced_rules.append(rule)

    return synced_rules


def reconcile_card_recurring_forecasts(
    *,
    household,
    plan_item: MonthlyPlanItem,
    open_cycle_month: date,
    months_ahead: int = 6,
    sync_entry_totals: bool = True,
) -> dict:
    """Project active recurring rules into upcoming months until real charges debit."""
    start = normalize_month(open_cycle_month)
    months = [add_months(start, offset) for offset in range(months_ahead)]
    active_rules = list(
        CardRecurringRule.objects.filter(
            household=household,
            item=plan_item,
            is_active=True,
            is_dismissed=False,
        ).order_by('id')
    )
    active_rule_ids = {r.pk for r in active_rules}

    forecasts_active = 0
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

        # Drop forecasts for paused/dismissed rules in this month.
        CardStatementCharge.objects.filter(
            household=household,
            item=plan_item,
            bill_month=month,
            recurring_rule__isnull=False,
        ).exclude(recurring_rule_id__in=active_rule_ids).delete()

        for rule in active_rules:
            ext_id = f'recurring-{rule.pk}#{month:%Y-%m}'[:128]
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

            tx_date = safe_month_day(month, rule.expected_day)
            forecast, created = CardStatementCharge.objects.get_or_create(
                household=household,
                item=plan_item,
                external_id=ext_id,
                defaults={
                    'recurring_rule': rule,
                    'bill_month': month,
                    'transaction_date': tx_date,
                    'description': rule.name[:200],
                    'category': 'Recorrente prevista',
                    'amount': rule.expected_amount,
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
                if forecast.amount != rule.expected_amount:
                    forecast.amount = rule.expected_amount
                    changed = True
                if not forecast.is_projected:
                    forecast.is_projected = True
                    changed = True
                if changed:
                    forecast.full_clean()
                    forecast.save()
            forecasts_active += 1

        if sync_entry_totals and plan_item.pluggy_account_link_id is not None:
            month_charges = list(
                CardStatementCharge.objects.filter(
                    household=household,
                    item=plan_item,
                    bill_month=month,
                )
            )
            if month_charges:
                total = sum((ch.amount for ch in month_charges), ZERO)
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

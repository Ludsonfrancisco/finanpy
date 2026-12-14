"""Synchronize Pluggy credit cards into the household monthly planner.

Credit cards are linked per household and per Pluggy owner profile (`self` for
Eu, `spouse` for Esposa). Each card maps to a `MonthlyPlanItem` of type `card`
and updates `MonthlyEntry` rows with exact `Decimal` amounts without ever
erasing a manual payment mark (`is_paid=True`).
"""

from datetime import date
from decimal import Decimal, InvalidOperation

from django.db import transaction as db_transaction
from django.utils import timezone

from openfinance.client import (
    PluggyClient,
    PluggyCredentials,
    PluggyError,
    PluggyRequestError,
)
from openfinance.ingestion import link_item_accounts
from openfinance.models import PluggyItem
from planner.models import MonthlyEntry, MonthlyPlanItem, normalize_month

VALID_PROFILES = {PluggyItem.PROFILE_SELF, PluggyItem.PROFILE_SPOUSE}
CENT = Decimal('0.01')


@db_transaction.atomic
def sync_item_cards_to_planner(
    *,
    household,
    user,
    client,
    item_id,
    owner_profile=PluggyItem.PROFILE_SELF,
    reference_month=None,
) -> dict:
    """Sync all credit cards of one Pluggy item into `planner` models."""
    if owner_profile not in VALID_PROFILES:
        raise ValueError(f'Perfil Pluggy desconhecido: {owner_profile}.')

    links = link_item_accounts(
        household=household,
        user=user,
        client=client,
        item_id=item_id,
        owner_profile=owner_profile,
    )
    links_by_pluggy_id = {link.pluggy_account_id: link for link in links}
    pluggy_item = PluggyItem.objects.get(household=household, item_id=item_id)
    target_month = normalize_month(reference_month or timezone.localdate())

    cards_synced = 0
    updated_entries = set()

    for entry in client.accounts(item_id=item_id):
        if entry.get('type') != 'CREDIT' or entry.get('subtype') != 'CREDIT_CARD':
            continue

        link = links_by_pluggy_id.get(entry.get('id'))
        if link is None:
            continue

        due_day = _parse_due_day(entry.get('creditData'))
        bill_amount = _exact_non_negative(entry.get('balance'))
        if bill_amount is None:
            bill_amount = Decimal('0.00')

        plan_item = _upsert_card_plan_item(
            household=household,
            user=user,
            link=link,
            name=_card_plan_name(entry, pluggy_item.connector_name),
            due_day=due_day,
            default_amount=bill_amount,
            target_month=target_month,
        )

        _upsert_monthly_entry(
            household=household,
            plan_item=plan_item,
            month=target_month,
            amount=bill_amount,
        )
        updated_entries.add((plan_item.pk, target_month))

        try:
            bills = client.credit_card_bills(account_id=entry['id'])
        except PluggyRequestError:
            bills = []

        for bill in bills or []:
            if not isinstance(bill, dict):
                continue
            due_date = _parse_iso_date(bill.get('dueDate'))
            bill_total = _exact_non_negative(bill.get('totalAmount'))
            if due_date is None or bill_total is None:
                continue

            bill_month = normalize_month(due_date)
            if bill_month < plan_item.start_month:
                plan_item.start_month = bill_month
                plan_item.full_clean()
                plan_item.save(update_fields=['start_month', 'updated_at'])

            _upsert_monthly_entry(
                household=household,
                plan_item=plan_item,
                month=bill_month,
                amount=bill_total,
            )
            updated_entries.add((plan_item.pk, bill_month))

        cards_synced += 1

    pluggy_item.last_synced_at = timezone.now()
    pluggy_item.save(update_fields=['last_synced_at', 'updated_at'])

    return {
        'item_id': item_id,
        'owner_profile': owner_profile,
        'cards_synced': cards_synced,
        'entries_updated': len(updated_entries),
    }


def sync_household_cards(
    *,
    household,
    user,
    profile='all',
    reference_month=None,
    client_factory=None,
) -> dict:
    """Sync credit cards for all Pluggy items of a household matching `profile`."""
    if profile != 'all' and profile not in VALID_PROFILES:
        raise ValueError(f'Perfil Pluggy desconhecido: {profile}.')

    items_qs = PluggyItem.objects.filter(household=household).order_by(
        'owner_profile', 'connector_name', 'item_id'
    )
    if profile != 'all':
        items_qs = items_qs.filter(owner_profile=profile)

    clients = {}
    profile_errors = {}
    item_results = []
    errors = []
    cards_synced = 0
    entries_updated = 0

    for pluggy_item in items_qs:
        item_profile = pluggy_item.owner_profile
        if item_profile not in clients and item_profile not in profile_errors:
            try:
                if client_factory is not None:
                    clients[item_profile] = client_factory(item_profile)
                else:
                    credentials = PluggyCredentials.from_environment(
                        profile=item_profile
                    )
                    clients[item_profile] = PluggyClient(credentials)
            except PluggyError as error:
                profile_errors[item_profile] = str(error)

        if item_profile in profile_errors:
            errors.append(
                {
                    'profile': item_profile,
                    'item_id': pluggy_item.item_id,
                    'error': profile_errors[item_profile],
                }
            )
            continue

        client = clients[item_profile]
        try:
            result = sync_item_cards_to_planner(
                household=household,
                user=user,
                client=client,
                item_id=pluggy_item.item_id,
                owner_profile=item_profile,
                reference_month=reference_month,
            )
        except PluggyError as error:
            errors.append(
                {
                    'profile': item_profile,
                    'item_id': pluggy_item.item_id,
                    'error': str(error),
                }
            )
            continue

        item_results.append(result)
        cards_synced += result['cards_synced']
        entries_updated += result['entries_updated']

    return {
        'household_id': household.pk,
        'profile': profile,
        'items_processed': len(item_results),
        'cards_synced': cards_synced,
        'entries_updated': entries_updated,
        'items': item_results,
        'errors': errors,
    }


def _upsert_card_plan_item(
    *,
    household,
    user,
    link,
    name,
    due_day,
    default_amount,
    target_month,
):
    plan_item = MonthlyPlanItem.objects.filter(
        household=household,
        pluggy_account_link=link,
    ).first()
    if plan_item is None:
        plan_item = MonthlyPlanItem(
            household=household,
            created_by=user,
            financial_owner=link.account.financial_owner,
            name=name,
            direction=MonthlyPlanItem.EXPENSE,
            debt_type=MonthlyPlanItem.CARD,
            due_day=due_day,
            default_amount=default_amount,
            start_month=target_month,
            pluggy_account_link=link,
            is_active=True,
        )
    else:
        plan_item.financial_owner = link.account.financial_owner
        plan_item.name = name
        plan_item.direction = MonthlyPlanItem.EXPENSE
        plan_item.debt_type = MonthlyPlanItem.CARD
        plan_item.default_amount = default_amount
        if due_day is not None:
            plan_item.due_day = due_day
        if target_month < plan_item.start_month:
            plan_item.start_month = target_month

    plan_item.full_clean()
    plan_item.save()
    return plan_item


def _upsert_monthly_entry(*, household, plan_item, month, amount):
    normalized = normalize_month(month)
    entry = MonthlyEntry.objects.filter(
        household=household,
        item=plan_item,
        month=normalized,
    ).first()
    if entry is None:
        entry = MonthlyEntry(
            household=household,
            item=plan_item,
            month=normalized,
            amount=amount,
        )
    else:
        entry.amount = amount

    entry.full_clean()
    entry.save()
    return entry


def _parse_due_day(credit_data):
    """Extract due day strictly from a valid ISO `creditData.balanceDueDate`."""
    if not isinstance(credit_data, dict):
        return None
    parsed = _parse_iso_date(credit_data.get('balanceDueDate'))
    return parsed.day if parsed is not None else None


def _parse_iso_date(value):
    if not isinstance(value, str):
        return None
    text = value.strip()
    if len(text) < 10:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _exact_non_negative(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value)).quantize(CENT)
    except (InvalidOperation, ValueError):
        return None
    return abs(amount)


def _card_plan_name(entry, connector_name=''):
    raw = (entry.get('marketingName') or entry.get('name') or '').strip()
    if not raw:
        raw = (connector_name or 'Crédito').strip()
    if raw.lower().startswith(('cartão', 'cartao')):
        return raw[:120]
    return f'Cartão {raw}'[:120]

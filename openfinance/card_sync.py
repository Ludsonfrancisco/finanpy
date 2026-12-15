"""Synchronize Pluggy credit cards into the household monthly planner.

Credit cards are linked per household and per Pluggy owner profile (`self` for
Eu, `spouse` for Esposa). Each card maps to a `MonthlyPlanItem` of type `card`
and updates `MonthlyEntry` rows with exact `Decimal` amounts without ever
erasing a manual payment mark (`is_paid=True`).
"""

import threading
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from django.db import connection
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
from planner.models import MonthlyEntry, MonthlyPlanItem, add_months, normalize_month

VALID_PROFILES = {PluggyItem.PROFILE_SELF, PluggyItem.PROFILE_SPOUSE}
CENT = Decimal('0.01')
PAYMENT_TOLERANCE = Decimal('0.05')

KNOWN_BANKS = (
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


_SQLITE_HOUSEHOLD_LOCKS = {}
_SQLITE_HOUSEHOLD_LOCKS_GUARD = threading.Lock()


def _get_sqlite_household_lock(household_pk):
    with _SQLITE_HOUSEHOLD_LOCKS_GUARD:
        lock, references = _SQLITE_HOUSEHOLD_LOCKS.get(
            household_pk, (threading.Lock(), 0)
        )
        _SQLITE_HOUSEHOLD_LOCKS[household_pk] = (lock, references + 1)
        return lock


@contextmanager
def _sqlite_household_lock(household_pk):
    lock = _get_sqlite_household_lock(household_pk)
    lock.acquire()
    try:
        yield
    finally:
        lock.release()
        with _SQLITE_HOUSEHOLD_LOCKS_GUARD:
            registered_lock, references = _SQLITE_HOUSEHOLD_LOCKS[household_pk]
            if references == 1:
                del _SQLITE_HOUSEHOLD_LOCKS[household_pk]
            else:
                _SQLITE_HOUSEHOLD_LOCKS[household_pk] = (
                    registered_lock,
                    references - 1,
                )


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

    # Fetch all remote Pluggy payloads before opening a SQLite transaction so
    # network latency never holds a database write lock.
    remote_item = client.item(item_id=item_id)
    accounts = list(client.accounts(item_id=item_id))
    bills_by_account = {}
    for entry in accounts:
        if entry.get('type') != 'CREDIT' or entry.get('subtype') != 'CREDIT_CARD':
            continue
        account_id = entry.get('id')
        if not account_id:
            continue
        try:
            bills = client.credit_card_bills(account_id=account_id)
        except PluggyRequestError:
            bills = []
        bills_by_account[account_id] = list(bills or [])

    if connection.vendor == 'sqlite':
        with _sqlite_household_lock(household.pk):
            return _write_item_cards_to_planner(
                household=household,
                user=user,
                client=client,
                item_id=item_id,
                owner_profile=owner_profile,
                reference_month=reference_month,
                remote_item=remote_item,
                accounts=accounts,
                bills_by_account=bills_by_account,
            )

    return _write_item_cards_to_planner(
        household=household,
        user=user,
        client=client,
        item_id=item_id,
        owner_profile=owner_profile,
        reference_month=reference_month,
        remote_item=remote_item,
        accounts=accounts,
        bills_by_account=bills_by_account,
    )


@db_transaction.atomic
def _write_item_cards_to_planner(
    *,
    household,
    user,
    client,
    item_id,
    owner_profile,
    reference_month,
    remote_item,
    accounts,
    bills_by_account,
) -> dict:
    links = link_item_accounts(
        household=household,
        user=user,
        client=client,
        item_id=item_id,
        owner_profile=owner_profile,
        remote_item=remote_item,
        remote_accounts=accounts,
    )
    links_by_pluggy_id = {link.pluggy_account_id: link for link in links}
    pluggy_item = PluggyItem.objects.get(household=household, item_id=item_id)
    ref_date = reference_month or timezone.localdate()
    target_month = normalize_month(ref_date)

    bank_label = _detect_bank_label(accounts)

    cards_synced = 0
    updated_entries = set()

    for entry in accounts:
        if entry.get('type') != 'CREDIT' or entry.get('subtype') != 'CREDIT_CARD':
            continue

        link = links_by_pluggy_id.get(entry.get('id'))
        if link is None:
            continue

        due_day = _parse_due_day(entry.get('creditData'))
        due_date = _parse_iso_date((entry.get('creditData') or {}).get('balanceDueDate'))

        plan_item = _upsert_card_plan_item(
            household=household,
            user=user,
            link=link,
            name=_card_plan_name(
                entry,
                connector_name=pluggy_item.connector_name,
                bank_label=bank_label,
            ),
            due_day=due_day,
            target_month=target_month,
        )

        bills = bills_by_account.get(entry.get('id'), [])

        bill_months = set()
        positive_bill_months = set()

        for bill in bills:
            if not isinstance(bill, dict):
                continue
            bill_due_date = _parse_iso_date(bill.get('dueDate'))
            bill_total = _exact_bill_amount(bill.get('totalAmount'))
            if bill_due_date is None or bill_total is None:
                continue

            bill_month = normalize_month(bill_due_date)
            if bill_month < plan_item.start_month:
                plan_item.start_month = bill_month
                plan_item.full_clean()
                plan_item.save(update_fields=['start_month', 'updated_at'])

            bill_paid, paid_dt = _parse_bill_payment(bill, bill_total)
            _upsert_monthly_entry(
                household=household,
                plan_item=plan_item,
                month=bill_month,
                amount=bill_total,
                is_paid=bill_paid if bill_paid else None,
                paid_at=paid_dt,
            )
            bill_months.add(bill_month)
            if bill_total > Decimal('0.00'):
                positive_bill_months.add(bill_month)
            updated_entries.add((plan_item.pk, bill_month))

        balance = _exact_non_negative(entry.get('balance'))
        if balance is None:
            balance = Decimal('0.00')

        if balance > Decimal('0.00'):
            if (
                due_date is not None
                and ref_date > due_date
                and target_month in bill_months
            ):
                next_month = add_months(target_month, 1)
                if next_month not in positive_bill_months:
                    _upsert_monthly_entry(
                        household=household,
                        plan_item=plan_item,
                        month=next_month,
                        amount=balance,
                    )
                    updated_entries.add((plan_item.pk, next_month))
            elif target_month not in positive_bill_months:
                _upsert_monthly_entry(
                    household=household,
                    plan_item=plan_item,
                    month=target_month,
                    amount=balance,
                )
                updated_entries.add((plan_item.pk, target_month))
        elif target_month not in bill_months:
            _upsert_monthly_entry(
                household=household,
                plan_item=plan_item,
                month=target_month,
                amount=Decimal('0.00'),
                is_paid=True,
            )
            updated_entries.add((plan_item.pk, target_month))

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
            default_amount=Decimal('0.00'),
            start_month=target_month,
            pluggy_account_link=link,
            is_active=True,
        )
    else:
        plan_item.financial_owner = link.account.financial_owner
        plan_item.name = name
        plan_item.direction = MonthlyPlanItem.EXPENSE
        plan_item.debt_type = MonthlyPlanItem.CARD
        plan_item.default_amount = Decimal('0.00')
        if due_day is not None:
            plan_item.due_day = due_day
        if target_month < plan_item.start_month:
            plan_item.start_month = target_month

    plan_item.full_clean()
    plan_item.save()
    return plan_item


def _upsert_monthly_entry(
    *,
    household,
    plan_item,
    month,
    amount,
    is_paid=None,
    paid_at=None,
):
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
            is_paid=bool(is_paid),
            paid_at=(paid_at or timezone.now()) if is_paid else None,
        )
    else:
        entry.amount = amount
        if is_paid is True and not entry.is_paid:
            entry.is_paid = True
            entry.paid_at = paid_at or timezone.now()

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


def _parse_iso_datetime(value):
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith('Z'):
        text = f'{text[:-1]}+00:00'
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if timezone.is_naive(parsed):
        return timezone.make_aware(parsed, timezone.get_current_timezone())
    return parsed


def _exact_non_negative(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value)).quantize(CENT)
    except (InvalidOperation, ValueError):
        return None
    return abs(amount)


def _exact_bill_amount(value):
    """Parse bill totalAmount; negative/zero credit means R$ 0,00 to pay."""
    if value is None or isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value)).quantize(CENT)
    except (InvalidOperation, ValueError):
        return None
    if amount <= Decimal('0.00'):
        return Decimal('0.00')
    return amount


def _parse_bill_payment(bill, bill_total: Decimal) -> tuple[bool, datetime | None]:
    if bill_total <= Decimal('0.00'):
        return (True, None)

    payments = bill.get('payments')
    if not isinstance(payments, list) or not payments:
        return (False, None)

    paid_sum = Decimal('0.00')
    has_full = False
    latest_dt = None

    for payment in payments:
        if not isinstance(payment, dict):
            continue
        if payment.get('valueType') == 'FULL_PAYMENT':
            has_full = True
        amt = _exact_bill_amount(payment.get('amount'))
        if amt is not None:
            paid_sum += amt
        pdt = _parse_iso_datetime(payment.get('paymentDate'))
        if pdt is not None and (latest_dt is None or pdt > latest_dt):
            latest_dt = pdt

    if has_full or paid_sum >= (bill_total - PAYMENT_TOLERANCE):
        return (True, latest_dt)
    return (False, None)


def _detect_bank_label(accounts) -> str:
    """Resolve known bank name from sibling checking/savings accounts in item."""
    for account in accounts or []:
        if account.get('type') != 'BANK':
            continue
        raw_name = (account.get('marketingName') or account.get('name') or '').strip()
        if not raw_name:
            continue
        lower = raw_name.lower()
        for needle, label in KNOWN_BANKS:
            if needle in lower:
                return label
    return ''


def _card_plan_name(entry, connector_name='', bank_label=''):
    raw = (entry.get('marketingName') or entry.get('name') or '').strip()
    if not raw:
        raw = bank_label or (connector_name or 'Crédito').strip()

    if bank_label and bank_label.lower() not in raw.lower():
        if raw.lower().startswith(('cartão', 'cartao')):
            return f'{raw} ({bank_label})'[:120]
        return f'Cartão {bank_label} ({raw})'[:120]

    if raw.lower().startswith(('cartão', 'cartao')):
        return raw[:120]
    return f'Cartão {raw}'[:120]

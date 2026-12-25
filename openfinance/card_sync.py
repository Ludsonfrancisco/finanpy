"""Synchronize Pluggy credit cards into the household monthly planner.

Credit cards are linked per household and per Pluggy owner profile (`self` for
Eu, `spouse` for Esposa). Each card maps to a `MonthlyPlanItem` of type `card`
and updates `MonthlyEntry` rows with exact `Decimal` amounts without ever
erasing a manual payment mark (`is_paid=True`).
"""

import re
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
from planner.card_recurring import (
    detect_recurring_rules_for_card,
    reconcile_card_recurring_forecasts,
)
from planner.categorization import resolve_charge_category
from planner.models import (
    USD_FORECAST_RATE,
    CardCategoryRule,
    CardStatementCharge,
    MonthlyEntry,
    MonthlyPlanItem,
    add_months,
    normalize_month,
)

VALID_PROFILES = {PluggyItem.PROFILE_SELF, PluggyItem.PROFILE_SPOUSE}
CENT = Decimal('0.01')
PAYMENT_TOLERANCE = Decimal('0.05')
PAYMENT_KEYWORDS = ('pagamento', 'pagto', 'fatura', 'payment')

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
    transactions_by_account = {}
    tx_fetcher = getattr(client, 'transactions', None)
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
        if callable(tx_fetcher):
            try:
                txs = tx_fetcher(account_id=account_id)
            except PluggyRequestError:
                txs = []
            transactions_by_account[account_id] = list(txs or [])
        else:
            transactions_by_account[account_id] = []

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
                transactions_by_account=transactions_by_account,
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
        transactions_by_account=transactions_by_account,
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
    transactions_by_account,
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
    bank_accounts_synced = 0
    updated_entries = set()
    balance_now = timezone.now()

    for entry in accounts:
        if entry.get('type') == 'BANK':
            bank_link = links_by_pluggy_id.get(entry.get('id'))
            bank_balance = _exact_signed_amount(entry.get('balance'))
            if bank_link is not None and bank_balance is not None:
                bank_link.synced_balance = bank_balance
                bank_link.balance_updated_at = balance_now
                bank_link.save(
                    update_fields=['synced_balance', 'balance_updated_at', 'updated_at']
                )
                bank_accounts_synced += 1
            continue

        if entry.get('type') != 'CREDIT' or entry.get('subtype') != 'CREDIT_CARD':
            continue

        link = links_by_pluggy_id.get(entry.get('id'))
        if link is None:
            continue

        credit_data = entry.get('creditData') or {}
        bills = bills_by_account.get(entry.get('id'), [])
        txs = transactions_by_account.get(entry.get('id'), [])
        due_day = _parse_due_day(credit_data)
        due_date = _parse_iso_date(credit_data.get('balanceDueDate'))
        closing_day = _parse_closing_day(bills, credit_data)
        credit_limit = _exact_non_negative(credit_data.get('creditLimit'))
        available_credit_limit = _exact_non_negative(
            credit_data.get('availableCreditLimit')
        )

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
            closing_day=closing_day,
            target_month=target_month,
            credit_limit=credit_limit,
            available_credit_limit=available_credit_limit,
            bank_label=bank_label,
        )

        payment_amounts = _collect_bill_payment_amounts(bills)
        txs_by_bill_id = {}
        for tx in txs:
            if not isinstance(tx, dict):
                continue
            bid = (tx.get('creditCardMetadata') or {}).get('billId')
            if bid:
                txs_by_bill_id.setdefault(bid, []).append(tx)

        bill_months = set()
        positive_bill_months = set()
        latest_bill_due_date = None
        latest_bill_month = None
        latest_bill_id = None

        for bill in bills:
            if not isinstance(bill, dict):
                continue
            bill_due_date = _parse_iso_date(bill.get('dueDate'))
            bill_total = _exact_bill_amount(bill.get('totalAmount'))
            if bill_due_date is None or bill_total is None:
                continue

            bill_month = normalize_month(bill_due_date)
            if latest_bill_due_date is None or bill_due_date > latest_bill_due_date:
                latest_bill_due_date = bill_due_date
                latest_bill_month = bill_month
                latest_bill_id = bill.get('id')

            if bill_month < plan_item.start_month:
                plan_item.start_month = bill_month
                plan_item.full_clean()
                plan_item.save(update_fields=['start_month', 'updated_at'])

            bill_paid, paid_dt = _parse_bill_payment(bill, bill_total)
            bill_id = bill.get('id')
            if bill_total == Decimal('0.00') and bill_id in txs_by_bill_id:
                recovered = _sum_non_payment_txs(
                    txs_by_bill_id[bill_id], payment_amounts
                )
                if recovered > Decimal('0.00'):
                    bill_total = recovered
                    bill_paid = True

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

        if (
            due_date is not None
            and ref_date > due_date
            and target_month in bill_months
        ):
            open_cycle_month = add_months(target_month, 1)
        else:
            open_cycle_month = target_month

        future_schedule = _build_future_card_schedule(
            txs=txs,
            bills=bills,
            open_cycle_month=open_cycle_month,
            latest_bill_month=latest_bill_month,
            latest_bill_id=latest_bill_id,
            payment_amounts=payment_amounts,
            positive_bill_months=positive_bill_months,
        )

        if future_schedule:
            for future_month, future_amount in sorted(future_schedule.items()):
                _upsert_monthly_entry(
                    household=household,
                    plan_item=plan_item,
                    month=future_month,
                    amount=future_amount,
                )
                updated_entries.add((plan_item.pk, future_month))
        elif balance > Decimal('0.00'):
            if open_cycle_month not in positive_bill_months:
                _upsert_monthly_entry(
                    household=household,
                    plan_item=plan_item,
                    month=open_cycle_month,
                    amount=balance,
                )
                updated_entries.add((plan_item.pk, open_cycle_month))
        elif target_month not in bill_months:
            _upsert_monthly_entry(
                household=household,
                plan_item=plan_item,
                month=target_month,
                amount=Decimal('0.00'),
                is_paid=True,
            )
            updated_entries.add((plan_item.pk, target_month))

        _sync_card_statement_charges(
            household=household,
            plan_item=plan_item,
            txs=txs,
            bills=bills,
            payment_amounts=payment_amounts,
            latest_bill_month=latest_bill_month,
            latest_bill_id=latest_bill_id,
            open_cycle_month=open_cycle_month,
            min_bill_month=add_months(target_month, -6),
        )

        detect_recurring_rules_for_card(
            household=household,
            plan_item=plan_item,
            reference_month=ref_date,
            open_cycle_month=open_cycle_month,
        )
        reconcile_card_recurring_forecasts(
            household=household,
            plan_item=plan_item,
            open_cycle_month=open_cycle_month,
            months_ahead=12,
            sync_entry_totals=True,
        )

        cards_synced += 1

    pluggy_item.last_synced_at = timezone.now()
    pluggy_item.save(update_fields=['last_synced_at', 'updated_at'])

    return {
        'item_id': item_id,
        'owner_profile': owner_profile,
        'cards_synced': cards_synced,
        'bank_accounts_synced': bank_accounts_synced,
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
    bank_accounts_synced = 0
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
        bank_accounts_synced += result.get('bank_accounts_synced', 0)
        entries_updated += result['entries_updated']

    return {
        'household_id': household.pk,
        'profile': profile,
        'items_processed': len(item_results),
        'cards_synced': cards_synced,
        'bank_accounts_synced': bank_accounts_synced,
        'entries_updated': entries_updated,
        'items': item_results,
        'errors': errors,
    }


def _write_item_bank_balances(
    *,
    household,
    user,
    client,
    item_id,
    owner_profile,
    remote_item,
    accounts,
) -> int:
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
    now = timezone.now()
    synced = 0
    for entry in accounts:
        if entry.get('type') != 'BANK':
            continue
        link = links_by_pluggy_id.get(entry.get('id'))
        bal = _exact_signed_amount(entry.get('balance'))
        if link is None or bal is None:
            continue
        link.synced_balance = bal
        link.balance_updated_at = now
        link.save(update_fields=['synced_balance', 'balance_updated_at', 'updated_at'])
        synced += 1
    return synced


def sync_household_bank_balances(
    *,
    household,
    user,
    profile='all',
    client_factory=None,
) -> dict:
    """Fast balance-only sync for linked checking and savings accounts.

    Calls only `/items/<id>` and `/accounts?itemId=<id>` — never pulls bills
    or transactions.
    """
    if profile != 'all' and profile not in VALID_PROFILES:
        raise ValueError(f'Perfil Pluggy desconhecido: {profile}.')

    items_qs = PluggyItem.objects.filter(household=household).order_by(
        'owner_profile', 'connector_name', 'item_id'
    )
    if profile != 'all':
        items_qs = items_qs.filter(owner_profile=profile)

    clients = {}
    profile_errors = {}
    errors = []
    items_processed = 0
    bank_accounts_synced = 0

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
            remote_item = client.item(item_id=pluggy_item.item_id)
            accounts = list(client.accounts(item_id=pluggy_item.item_id))
        except PluggyError as error:
            errors.append(
                {
                    'profile': item_profile,
                    'item_id': pluggy_item.item_id,
                    'error': str(error),
                }
            )
            continue

        if connection.vendor == 'sqlite':
            with _sqlite_household_lock(household.pk), db_transaction.atomic():
                bank_accounts_synced += _write_item_bank_balances(
                    household=household,
                    user=user,
                    client=client,
                    item_id=pluggy_item.item_id,
                    owner_profile=item_profile,
                    remote_item=remote_item,
                    accounts=accounts,
                )
        else:
            with db_transaction.atomic():
                bank_accounts_synced += _write_item_bank_balances(
                    household=household,
                    user=user,
                    client=client,
                    item_id=pluggy_item.item_id,
                    owner_profile=item_profile,
                    remote_item=remote_item,
                    accounts=accounts,
                )
        items_processed += 1

    return {
        'household_id': household.pk,
        'items_processed': items_processed,
        'bank_accounts_synced': bank_accounts_synced,
        'errors': errors,
    }


def _bank_token(text: str) -> str | None:
    lowered = (text or '').strip().lower()
    if not lowered:
        return None
    for needle, label in KNOWN_BANKS:
        if needle in lowered:
            return label
    return None


def _match_unlinked_manual_card(
    *,
    household,
    financial_owner,
    bank_label,
    card_name,
):
    """Adopt an unlinked manual card only when the bank match is unambiguous."""
    target_bank = _bank_token(bank_label or '') or _bank_token(card_name or '')
    if not target_bank:
        return None

    candidates = MonthlyPlanItem.objects.filter(
        household=household,
        financial_owner=financial_owner,
        debt_type=MonthlyPlanItem.CARD,
        pluggy_account_link__isnull=True,
        is_active=True,
    )
    matches = [item for item in candidates if _bank_token(item.name) == target_bank]
    if len(matches) == 1:
        return matches[0]
    return None


def _upsert_card_plan_item(
    *,
    household,
    user,
    link,
    name,
    due_day,
    closing_day=None,
    target_month,
    credit_limit=None,
    available_credit_limit=None,
    bank_label=None,
):
    plan_item = MonthlyPlanItem.objects.filter(
        household=household,
        pluggy_account_link=link,
    ).first()
    if plan_item is None:
        plan_item = _match_unlinked_manual_card(
            household=household,
            financial_owner=link.account.financial_owner,
            bank_label=bank_label,
            card_name=name,
        )
    now = timezone.now()
    has_limit_payload = (
        credit_limit is not None or available_credit_limit is not None
    )
    if plan_item is None:
        plan_item = MonthlyPlanItem(
            household=household,
            created_by=user,
            financial_owner=link.account.financial_owner,
            name=name,
            direction=MonthlyPlanItem.EXPENSE,
            debt_type=MonthlyPlanItem.CARD,
            due_day=due_day,
            closing_day=closing_day,
            default_amount=Decimal('0.00'),
            start_month=target_month,
            pluggy_account_link=link,
            credit_limit=credit_limit,
            available_credit_limit=available_credit_limit,
            limit_updated_at=now if has_limit_payload else None,
            is_active=True,
        )
    else:
        plan_item.financial_owner = link.account.financial_owner
        plan_item.pluggy_account_link = link
        if not (plan_item.name or '').strip():
            plan_item.name = name
        plan_item.direction = MonthlyPlanItem.EXPENSE
        plan_item.debt_type = MonthlyPlanItem.CARD
        plan_item.default_amount = Decimal('0.00')
        if due_day is not None:
            plan_item.due_day = due_day
        if closing_day is not None:
            plan_item.closing_day = closing_day
        if target_month < plan_item.start_month:
            plan_item.start_month = target_month
        if credit_limit is not None:
            plan_item.credit_limit = credit_limit
        if available_credit_limit is not None:
            plan_item.available_credit_limit = available_credit_limit
        if has_limit_payload:
            plan_item.limit_updated_at = now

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


def _exact_decimal(value) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return Decimal(str(value)).quantize(CENT)
    except (InvalidOperation, ValueError):
        return None


def _parse_year_month(value) -> date | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if len(text) < 7 or text[4] != '-':
        return None
    try:
        year = int(text[:4])
        month = int(text[5:7])
        return date(year, month, 1)
    except ValueError:
        return None


def _collect_bill_payment_amounts(bills) -> set[Decimal]:
    amounts = set()
    for bill in bills or []:
        if not isinstance(bill, dict):
            continue
        for payment in bill.get('payments') or []:
            if not isinstance(payment, dict):
                continue
            amt = _exact_decimal(payment.get('amount'))
            if amt is not None and amt > Decimal('0.00'):
                amounts.add(abs(amt))
    return amounts


def _tx_currency_info(tx: dict) -> tuple[Decimal | None, str, Decimal | None]:
    """Return (brl_amount, original_currency, original_amount_if_foreign)."""
    currency = (tx.get('currencyCode') or 'BRL').strip().upper()[:8] or 'BRL'
    raw_amt = _exact_decimal(tx.get('amount'))
    if raw_amt is None:
        return (None, currency, None)

    if currency != 'BRL':
        acc_amt = _exact_decimal(tx.get('amountInAccountCurrency'))
        if acc_amt is not None:
            if raw_amt < Decimal('0.00') and acc_amt > Decimal('0.00'):
                acc_amt = -acc_amt
            return (acc_amt, currency, raw_amt)
        if currency == 'USD':
            return (
                (raw_amt * USD_FORECAST_RATE).quantize(CENT),
                currency,
                raw_amt,
            )
    return (raw_amt, 'BRL', None)


def _tx_brl_amount(tx: dict) -> Decimal | None:
    return _tx_currency_info(tx)[0]


def _is_bill_payment_tx(tx: dict, payment_amounts: set[Decimal]) -> bool:
    amt = _tx_brl_amount(tx)
    if amt is None or amt >= Decimal('0.00'):
        return False
    category = (tx.get('category') or '').lower()
    if 'payment' in category or 'pagamento' in category:
        return True
    description = (tx.get('description') or '').lower()
    if any(keyword in description for keyword in PAYMENT_KEYWORDS):
        return True
    return any(abs(abs(amt) - pa) <= PAYMENT_TOLERANCE for pa in payment_amounts)


def _sum_non_payment_txs(txs: list[dict], payment_amounts: set[Decimal]) -> Decimal:
    total = Decimal('0.00')
    for tx in txs:
        if not isinstance(tx, dict):
            continue
        amt = _tx_brl_amount(tx)
        if amt is None or _is_bill_payment_tx(tx, payment_amounts):
            continue
        total += amt
    if total <= Decimal('0.00'):
        return Decimal('0.00')
    return total.quantize(CENT)


_INSTALLMENT_SUFFIX_RE = re.compile(r'\s+\d{1,2}\s*/\s*\d{1,2}\s*$')


def _parse_closing_day(bills: list[dict], credit_data: dict | None) -> int | None:
    """Return the latest bill closing day from /bills, falling back to creditData."""
    dated_bills = []
    for bill in bills or []:
        if not isinstance(bill, dict):
            continue
        due_dt = _parse_iso_date(bill.get('dueDate'))
        close_dt = _parse_iso_date(bill.get('billClosingDate'))
        if due_dt is not None and close_dt is not None:
            dated_bills.append((due_dt, close_dt))
    if dated_bills:
        dated_bills.sort(key=lambda pair: pair[0], reverse=True)
        return dated_bills[0][1].day
    fallback_close = _parse_iso_date((credit_data or {}).get('balanceCloseDate'))
    return fallback_close.day if fallback_close is not None else None


def _installment_series_key(description: str | None) -> str:
    stripped = _INSTALLMENT_SUFFIX_RE.sub('', (description or '').strip())
    return re.sub(r'\s+', ' ', stripped).strip().lower()


def _valid_installment_pair(meta: dict) -> tuple[int, int] | None:
    inst_num = meta.get('installmentNumber')
    inst_total = meta.get('totalInstallments')
    if (
        isinstance(inst_num, int)
        and not isinstance(inst_num, bool)
        and isinstance(inst_total, int)
        and not isinstance(inst_total, bool)
        and 1 <= inst_num <= inst_total <= 60
        and inst_total >= 2
    ):
        return (inst_num, inst_total)
    return None


def _build_bill_month_map(bills: list[dict] | None) -> dict[str, date]:
    bill_month_by_id: dict[str, date] = {}
    for bill in bills or []:
        if not isinstance(bill, dict):
            continue
        bid = bill.get('id')
        due_dt = _parse_iso_date(bill.get('dueDate'))
        if bid and due_dt is not None:
            bill_month_by_id[str(bid)] = normalize_month(due_dt)
    return bill_month_by_id


def _build_installment_anchors(
    txs: list[dict],
    bill_month_by_id: dict[str, date],
) -> dict[tuple[str, int], tuple[int, date]]:
    """Map (normalized_desc, total_installments) -> latest billed (inst_num, bill_month)."""
    anchors: dict[tuple[str, int], tuple[int, date]] = {}
    for tx in txs:
        if not isinstance(tx, dict):
            continue
        meta = tx.get('creditCardMetadata') or {}
        bid = meta.get('billId')
        actual_month = bill_month_by_id.get(str(bid)) if bid else None
        if actual_month is None:
            continue
        pair = _valid_installment_pair(meta)
        if pair is None:
            continue
        inst_num, inst_total = pair
        series_name = _installment_series_key(
            tx.get('description') or tx.get('descriptionRaw')
        )
        if not series_name:
            continue
        key = (series_name, inst_total)
        prev = anchors.get(key)
        if prev is None or (inst_num, actual_month) > prev:
            anchors[key] = (inst_num, actual_month)
    return anchors


def _resolve_tx_bill_month(
    tx: dict,
    bill_month_by_id: dict[str, date],
    anchors: dict[tuple[str, int], tuple[int, date]],
) -> date | None:
    """Resolve bill month using billed anchor to fix shifted Pluggy billForecastDate."""
    meta = tx.get('creditCardMetadata') or {}
    bid = meta.get('billId')
    if bid and str(bid) in bill_month_by_id:
        return bill_month_by_id[str(bid)]

    fc_month = _parse_year_month(meta.get('billForecastDate'))
    pair = _valid_installment_pair(meta)
    if pair is not None:
        inst_num, inst_total = pair
        series_name = _installment_series_key(
            tx.get('description') or tx.get('descriptionRaw')
        )
        anchor = anchors.get((series_name, inst_total)) if series_name else None
        if anchor is not None:
            anchor_inst, anchor_month = anchor
            if inst_num > anchor_inst:
                return add_months(anchor_month, inst_num - anchor_inst)
    return fc_month


def _build_future_card_schedule(
    *,
    txs: list[dict],
    bills: list[dict] | None = None,
    open_cycle_month: date,
    latest_bill_month: date | None,
    latest_bill_id: str | None,
    payment_amounts: set[Decimal],
    positive_bill_months: set[date],
) -> dict[date, Decimal]:
    bill_month_by_id = _build_bill_month_map(bills)
    anchors = _build_installment_anchors(txs, bill_month_by_id)
    by_month: dict[date, Decimal] = {}
    for tx in txs:
        if not isinstance(tx, dict):
            continue
        meta = tx.get('creditCardMetadata') or {}
        bid = meta.get('billId')
        if bid and str(bid) in bill_month_by_id:
            continue
        fc_month = _resolve_tx_bill_month(tx, bill_month_by_id, anchors)
        if (
            fc_month is None
            or fc_month < open_cycle_month
            or fc_month in positive_bill_months
        ):
            continue
        amt = _tx_brl_amount(tx)
        if amt is None or _is_bill_payment_tx(tx, payment_amounts):
            continue
        by_month[fc_month] = by_month.get(fc_month, Decimal('0.00')) + amt

    for month_key in list(by_month.keys()):
        if by_month[month_key] < Decimal('0.00'):
            by_month[month_key] = Decimal('0.00')

    has_preemitted_future = any(
        month_key > open_cycle_month and total > Decimal('0.00')
        for month_key, total in by_month.items()
    )

    if not has_preemitted_future and latest_bill_month is not None:
        for tx in txs:
            if not isinstance(tx, dict):
                continue
            meta = tx.get('creditCardMetadata') or {}
            if latest_bill_id:
                if meta.get('billId') != latest_bill_id:
                    continue
            elif _parse_year_month(meta.get('billForecastDate')) != latest_bill_month:
                continue

            amt = _tx_brl_amount(tx)
            if amt is None or amt <= Decimal('0.00'):
                continue

            inst_num = meta.get('installmentNumber')
            inst_total = meta.get('totalInstallments')
            if (
                not isinstance(inst_num, int)
                or isinstance(inst_num, bool)
                or not isinstance(inst_total, int)
                or isinstance(inst_total, bool)
                or not (1 <= inst_num < inst_total <= 60)
            ):
                continue

            for offset in range(1, inst_total - inst_num + 1):
                proj_month = add_months(latest_bill_month, offset)
                if (
                    proj_month >= open_cycle_month
                    and proj_month not in positive_bill_months
                ):
                    by_month[proj_month] = (
                        by_month.get(proj_month, Decimal('0.00')) + amt
                    )

    return {
        month_key: total.quantize(CENT)
        for month_key, total in by_month.items()
        if total > Decimal('0.00')
    }


def _sync_card_statement_charges(
    *,
    household,
    plan_item: MonthlyPlanItem,
    txs: list[dict],
    bills: list[dict],
    payment_amounts: set[Decimal],
    latest_bill_month: date | None,
    latest_bill_id: str | None,
    open_cycle_month: date,
    min_bill_month: date,
) -> int:
    """Persist detailed card purchases/refunds (and projected installments)."""
    household_rules = list(CardCategoryRule.objects.filter(household=household))
    bill_month_by_id = _build_bill_month_map(bills)
    anchors = _build_installment_anchors(txs, bill_month_by_id)

    has_preemitted_future = False
    for tx in txs:
        if not isinstance(tx, dict) or _is_bill_payment_tx(tx, payment_amounts):
            continue
        fc_month = _resolve_tx_bill_month(tx, bill_month_by_id, anchors)
        amt = _tx_brl_amount(tx)
        if (
            fc_month is not None
            and fc_month > open_cycle_month
            and amt is not None
            and amt > Decimal('0.00')
        ):
            has_preemitted_future = True
            break

    desired: dict[str, dict] = {}
    for tx in txs:
        if not isinstance(tx, dict):
            continue
        amt, orig_cur, orig_amt = _tx_currency_info(tx)
        if (
            amt is None
            or amt == Decimal('0.00')
            or _is_bill_payment_tx(tx, payment_amounts)
        ):
            continue
        meta = tx.get('creditCardMetadata') or {}
        bill_month = _resolve_tx_bill_month(tx, bill_month_by_id, anchors)
        if bill_month is None or bill_month < min_bill_month:
            continue

        ext_id = str(tx.get('id') or '').strip()[:128]
        if not ext_id:
            continue

        tx_date = _parse_iso_date(tx.get('date')) or bill_month
        desc = (
            tx.get('description') or tx.get('descriptionRaw') or 'Compra no cartão'
        ).strip()[:200] or 'Compra no cartão'
        raw_cat = (tx.get('category') or '').strip()[:80]
        resolved_cat, cat_source = resolve_charge_category(
            desc,
            raw_category=raw_cat,
            household_rules=household_rules,
        )
        inst_num = meta.get('installmentNumber')
        inst_total = meta.get('totalInstallments')
        if (
            not isinstance(inst_num, int)
            or isinstance(inst_num, bool)
            or not isinstance(inst_total, int)
            or isinstance(inst_total, bool)
            or not (1 <= inst_num <= inst_total <= 60)
        ):
            inst_num = None
            inst_total = None

        desired[ext_id] = {
            'bill_month': bill_month,
            'transaction_date': tx_date,
            'description': desc,
            'category': resolved_cat,
            'raw_category': raw_cat,
            'category_source': cat_source,
            'amount': amt,
            'original_currency': orig_cur,
            'original_amount': orig_amt,
            'installment_number': inst_num,
            'total_installments': inst_total,
            'is_projected': False,
        }

    if not has_preemitted_future and latest_bill_month is not None:
        emitted_installments = {
            (
                _installment_series_key(attrs['description']),
                attrs['installment_number'],
                attrs['total_installments'],
            )
            for attrs in desired.values()
            if attrs['installment_number'] is not None
            and attrs['total_installments'] is not None
        }
        for tx in txs:
            if not isinstance(tx, dict):
                continue
            meta = tx.get('creditCardMetadata') or {}
            if latest_bill_id:
                if meta.get('billId') != latest_bill_id:
                    continue
            elif _parse_year_month(meta.get('billForecastDate')) != latest_bill_month:
                continue

            amt, orig_cur, orig_amt = _tx_currency_info(tx)
            if amt is None or amt <= Decimal('0.00'):
                continue

            pair = _valid_installment_pair(meta)
            if pair is None or pair[0] >= pair[1]:
                continue
            inst_num, inst_total = pair

            base_id = str(tx.get('id') or '').strip()
            if not base_id:
                continue
            tx_date = _parse_iso_date(tx.get('date')) or latest_bill_month
            desc = (
                tx.get('description') or tx.get('descriptionRaw') or 'Compra no cartão'
            ).strip()[:200] or 'Compra no cartão'
            raw_cat = (tx.get('category') or '').strip()[:80]
            resolved_cat, cat_source = resolve_charge_category(
                desc,
                raw_category=raw_cat,
                household_rules=household_rules,
            )
            series_key = _installment_series_key(desc)

            for offset in range(1, inst_total - inst_num + 1):
                proj_month = add_months(latest_bill_month, offset)
                if proj_month < open_cycle_month:
                    continue
                if (series_key, inst_num + offset, inst_total) in emitted_installments:
                    continue
                proj_ext_id = f'{base_id}#proj-{proj_month:%Y-%m}'[:128]
                desired[proj_ext_id] = {
                    'bill_month': proj_month,
                    'transaction_date': tx_date,
                    'description': desc,
                    'category': resolved_cat,
                    'raw_category': raw_cat,
                    'category_source': cat_source,
                    'amount': amt,
                    'original_currency': orig_cur,
                    'original_amount': orig_amt,
                    'installment_number': inst_num + offset,
                    'total_installments': inst_total,
                    'is_projected': True,
                }

    existing_map = {
        charge.external_id: charge
        for charge in CardStatementCharge.objects.filter(
            household=household,
            item=plan_item,
            recurring_rule__isnull=True,
        )
    }

    to_create = []
    to_update = []
    tracked_fields = (
        'bill_month',
        'transaction_date',
        'description',
        'category',
        'raw_category',
        'category_source',
        'amount',
        'original_currency',
        'original_amount',
        'installment_number',
        'total_installments',
        'is_projected',
    )

    for ext_id, attrs in desired.items():
        current = existing_map.get(ext_id)
        if current is None:
            to_create.append(
                CardStatementCharge(
                    household=household,
                    item=plan_item,
                    external_id=ext_id,
                    **attrs,
                )
            )
            continue

        preserve_manual_cat = (
            current.category_source == CardStatementCharge.CATEGORY_SOURCE_MANUAL
        )
        changed = False
        for field in tracked_fields:
            if preserve_manual_cat and field in ('category', 'category_source'):
                continue
            if getattr(current, field) != attrs[field]:
                setattr(current, field, attrs[field])
                changed = True
        if changed:
            current.updated_at = timezone.now()
            to_update.append(current)

    if to_create:
        CardStatementCharge.objects.bulk_create(to_create, batch_size=250)
    if to_update:
        CardStatementCharge.objects.bulk_update(
            to_update,
            tracked_fields + ('updated_at',),
            batch_size=250,
        )

    stale_projected_ids = [
        charge.pk
        for ext_id, charge in existing_map.items()
        if charge.is_projected and ext_id not in desired
    ]
    if stale_projected_ids:
        CardStatementCharge.objects.filter(pk__in=stale_projected_ids).delete()

    return len(desired)


def _exact_signed_amount(value):
    """Parse monetary amount preserving sign (for checking/savings balances)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return Decimal(str(value)).quantize(CENT)
    except (InvalidOperation, ValueError):
        return None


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

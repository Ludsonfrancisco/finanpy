"""Bring Open Finance money into the ledger.

Two rules shape everything here. Money is exact: amounts arrive as JSON numbers
and are read through their string form, never through float arithmetic. And
nothing is classified in the dark: a rule the household taught applies on
arrival, and everything else waits in the pending bucket for a person — Pluggy's
own category is a hint for the classify screen, not an answer.
"""

from datetime import date as date_type
from decimal import Decimal

from django.db import transaction as db_transaction

from accounts.models import Account
from categories.defaults import ensure_pending_category
from categories.rules import load_rules, match_category
from households.models import FinancialOwner
from imports.models import SourceReference
from openfinance.models import PluggyAccountLink, PluggyItem, account_type_for
from transactions.models import Transaction

PROVIDER = 'pluggy'

ACCOUNT_LABEL = {
    Account.CHECKING: 'Conta corrente',
    Account.SAVINGS: 'Poupança',
    Account.CREDIT: 'Cartão de crédito',
}


def link_item_accounts(
    *,
    household,
    user,
    client,
    item_id,
    owner_profile=PluggyItem.PROFILE_SELF,
    remote_item=None,
    remote_accounts=None,
):
    """Register a connection and give each of its accounts a ledger account.

    Cards arrive linked but switched off: until invoices are modelled, a card
    beside its own bill counts the same money twice.
    """
    if owner_profile not in {PluggyItem.PROFILE_SELF, PluggyItem.PROFILE_SPOUSE}:
        raise ValueError(f'Perfil Pluggy desconhecido: {owner_profile}.')

    remote = remote_item if remote_item is not None else client.item(item_id=item_id)
    accounts = (
        list(remote_accounts)
        if remote_accounts is not None
        else list(client.accounts(item_id=item_id))
    )
    connector = remote.get('connector') or {}

    with db_transaction.atomic():
        item, _ = PluggyItem.objects.update_or_create(
            household=household,
            item_id=item_id,
            defaults={
                'connector_id': connector.get('id') or 0,
                'connector_name': connector.get('name') or 'Pluggy',
                'status': remote.get('status') or '',
                'owner_profile': owner_profile,
            },
        )

        owner_type = (
            FinancialOwner.SPOUSE
            if owner_profile == PluggyItem.PROFILE_SPOUSE
            else FinancialOwner.SELF
        )
        owner = FinancialOwner.objects.filter(
            household=household, type=owner_type, is_active=True
        ).first() or FinancialOwner.objects.filter(
            household=household, is_active=True
        ).first()

        links = []
        for entry in accounts:
            existing = PluggyAccountLink.objects.filter(
                household=household, pluggy_account_id=entry['id']
            ).first()
            if existing is not None:
                links.append(existing)
                continue

            account_type = account_type_for(entry.get('type'), entry.get('subtype'))
            account = Account(
                user=user,
                household=household,
                financial_owner=owner,
                name=_account_name(entry, account_type),
                type=account_type,
                initial_balance=Decimal('0.00'),
            )
            account.full_clean()
            account.save()

            link = PluggyAccountLink(
                household=household,
                item=item,
                pluggy_account_id=entry['id'],
                account=account,
                pluggy_type=entry.get('type') or '',
                pluggy_subtype=entry.get('subtype') or '',
                is_tracked=account_type != Account.CREDIT,
            )
            link.full_clean()
            link.save()
            links.append(link)
    return links


def pull_linked_account(*, link, user, client, since=None):
    """Write whatever this account has that the ledger does not. Returns the count."""
    if not link.is_tracked:
        return 0

    household = link.household
    entries = list(
        client.transactions(account_id=link.pluggy_account_id, since=since)
    )

    with db_transaction.atomic():
        rules = load_rules(household)
        pending = {}
        written = 0

        for entry in entries:
            external_id = entry.get('id')
            if not external_id:
                continue
            posted_on = _civil_date(entry.get('date'))
            # The API refuses a `from` parameter outright, so the cutoff lives here.
            if since is not None and posted_on < since:
                continue
            if SourceReference.objects.filter(
                account=link.account, provider=PROVIDER, external_id=external_id
            ).exists():
                continue

            amount = _exact(entry.get('amount'))
            if amount is None:
                continue
            kind = Transaction.EXPENSE if amount < 0 else Transaction.INCOME
            description = (entry.get('description') or '').strip()

            category = match_category(
                description=description, transaction_type=kind, rules=rules
            )
            if category is None:
                category = pending.get(kind)
            if category is None:
                category = ensure_pending_category(
                    household=household, user=user, transaction_type=kind
                )
                pending[kind] = category

            ledger = Transaction(
                user=user,
                household=household,
                financial_owner=link.account.financial_owner,
                account=link.account,
                category=category,
                description=description,
                amount=abs(amount),
                date=posted_on,
                type=kind,
            )
            ledger.full_clean()
            ledger.save()

            SourceReference.objects.create(
                account=link.account,
                provider=PROVIDER,
                external_id=external_id,
                transaction=ledger,
            )
            written += 1
    return written


def _exact(amount):
    """Read the number through its text, so a cent never rounds away."""
    if amount is None:
        return None
    return Decimal(str(amount)).quantize(Decimal('0.01'))


def _civil_date(value):
    """Pluggy sends an instant; a statement line belongs to a calendar day."""
    if isinstance(value, date_type):
        return value
    text = str(value or '')[:10]
    return date_type.fromisoformat(text)


def _account_name(entry, account_type):
    label = ACCOUNT_LABEL.get(account_type, 'Conta')
    name = (entry.get('marketingName') or entry.get('name') or '').strip()
    return f'{name} — {label}'[:100] if name else label

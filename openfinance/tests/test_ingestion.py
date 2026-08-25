"""Bringing Open Finance money into the ledger, twice, without doubling it.

Payloads here copy the shape a real Meu Pluggy connection returned: amounts in
reais with cents, `date` as an instant, `id` as the deduplication key.
"""

import datetime
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase

from accounts.models import Account
from categories.models import Category, CategoryRule
from households.services import ensure_household_for_user, get_financial_owner
from imports.models import SourceReference
from openfinance.ingestion import link_item_accounts, pull_linked_account
from openfinance.models import PluggyAccountLink, PluggyItem
from transactions.models import Transaction

User = get_user_model()


class FakeClient:
    def __init__(self, *, accounts=None, transactions=None, item=None):
        self._accounts = accounts or []
        self._transactions = transactions or []
        self._item = item or {}
        self.transaction_calls = []

    def item(self, *, item_id):
        return {'id': item_id, 'status': 'UPDATED', **self._item}

    def accounts(self, *, item_id):
        return self._accounts

    def transactions(self, *, account_id, since=None):
        self.transaction_calls.append({'account_id': account_id, 'since': since})
        return self._transactions


def pluggy_account(account_id, subtype='CHECKING_ACCOUNT', type_='BANK'):
    return {
        'id': account_id,
        'type': type_,
        'subtype': subtype,
        'currencyCode': 'BRL',
        'name': 'Conta',
        'marketingName': 'Conta Fácil',
        'balance': 166.29,
    }


def pluggy_transaction(transaction_id, amount, description, date='2026-08-04'):
    return {
        'id': transaction_id,
        'amount': amount,
        'currencyCode': 'BRL',
        'date': f'{date}T00:00:00.000Z',
        'description': description,
        'descriptionRaw': description,
        'category': 'Supermarkets',
        'categoryId': '05000000',
        'type': 'DEBIT' if amount < 0 else 'CREDIT',
        'status': 'POSTED',
    }


class LinkItemAccountsTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email='link@example.com', password='password123'
        )
        self.household = ensure_household_for_user(self.user)
        get_financial_owner(self.household)

    def test_creates_one_ledger_account_per_pluggy_account(self):
        client = FakeClient(
            accounts=[
                pluggy_account('acc-checking'),
                pluggy_account('acc-savings', subtype='SAVINGS_ACCOUNT'),
                pluggy_account('acc-card', subtype='CREDIT_CARD', type_='CREDIT'),
            ]
        )

        links = link_item_accounts(
            household=self.household,
            user=self.user,
            client=client,
            item_id='item-1',
        )

        self.assertEqual(len(links), 3)
        self.assertEqual(Account.objects.filter(household=self.household).count(), 3)
        self.assertEqual(
            sorted(
                Account.objects.filter(household=self.household).values_list(
                    'type', flat=True
                )
            ),
            [Account.CHECKING, Account.CREDIT, Account.SAVINGS],
        )

    def test_cards_arrive_linked_but_switched_off(self):
        client = FakeClient(
            accounts=[
                pluggy_account('acc-checking'),
                pluggy_account('acc-card', subtype='CREDIT_CARD', type_='CREDIT'),
            ]
        )

        link_item_accounts(
            household=self.household,
            user=self.user,
            client=client,
            item_id='item-1',
        )

        card = PluggyAccountLink.objects.get(pluggy_account_id='acc-card')
        checking = PluggyAccountLink.objects.get(pluggy_account_id='acc-checking')
        self.assertFalse(card.is_tracked)
        self.assertTrue(checking.is_tracked)

    def test_linking_the_same_item_twice_creates_nothing_new(self):
        client = FakeClient(accounts=[pluggy_account('acc-checking')])
        link_item_accounts(
            household=self.household, user=self.user, client=client, item_id='item-1'
        )

        link_item_accounts(
            household=self.household, user=self.user, client=client, item_id='item-1'
        )

        self.assertEqual(PluggyItem.objects.count(), 1)
        self.assertEqual(PluggyAccountLink.objects.count(), 1)
        self.assertEqual(Account.objects.filter(household=self.household).count(), 1)


class PullLinkedAccountTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email='pull@example.com', password='password123'
        )
        self.household = ensure_household_for_user(self.user)
        get_financial_owner(self.household)
        client = FakeClient(accounts=[pluggy_account('acc-checking')])
        self.link = link_item_accounts(
            household=self.household, user=self.user, client=client, item_id='item-1'
        )[0]

    def test_writes_each_transaction_once_however_often_it_is_pulled(self):
        client = FakeClient(
            transactions=[
                pluggy_transaction('tx-1', -241.44, 'Compra no débito - EXTRABOM'),
                pluggy_transaction('tx-2', 6015.00, 'Transferência recebida'),
            ]
        )

        first = pull_linked_account(link=self.link, user=self.user, client=client)
        second = pull_linked_account(link=self.link, user=self.user, client=client)

        self.assertEqual(first, 2)
        self.assertEqual(second, 0)
        self.assertEqual(Transaction.objects.filter(household=self.household).count(), 2)
        self.assertEqual(SourceReference.objects.filter(provider='pluggy').count(), 2)

    def test_keeps_the_cents_exactly(self):
        client = FakeClient(
            transactions=[
                pluggy_transaction('tx-1', -0.07, 'Sete centavos'),
                pluggy_transaction('tx-2', -1194.67, 'Pagamento de fatura'),
            ]
        )

        pull_linked_account(link=self.link, user=self.user, client=client)

        amounts = sorted(
            Transaction.objects.filter(household=self.household).values_list(
                'amount', flat=True
            )
        )
        self.assertEqual(amounts, [Decimal('0.07'), Decimal('1194.67')])

    def test_reads_the_sign_as_the_direction_of_the_money(self):
        client = FakeClient(
            transactions=[
                pluggy_transaction('tx-1', -10.00, 'Saiu'),
                pluggy_transaction('tx-2', 20.00, 'Entrou'),
            ]
        )

        pull_linked_account(link=self.link, user=self.user, client=client)

        out = Transaction.objects.get(description='Saiu')
        income = Transaction.objects.get(description='Entrou')
        self.assertEqual(out.type, Transaction.EXPENSE)
        self.assertEqual(income.type, Transaction.INCOME)

    def test_keeps_the_civil_date_of_the_statement(self):
        client = FakeClient(
            transactions=[
                pluggy_transaction('tx-1', -10.00, 'Compra', date='2026-08-12')
            ]
        )

        pull_linked_account(link=self.link, user=self.user, client=client)

        self.assertEqual(
            Transaction.objects.get().date, datetime.date(2026, 8, 12)
        )

    def test_a_rule_the_household_taught_classifies_on_arrival(self):
        market = Category.objects.create(
            user=self.user,
            household=self.household,
            name='Mercado',
            type=Category.EXPENSE,
        )
        CategoryRule.objects.create(
            user=self.user,
            household=self.household,
            category=market,
            pattern='EXTRABOM GLORIA',
        )
        client = FakeClient(
            transactions=[
                pluggy_transaction(
                    'tx-1', -241.44, 'Compra no débito - EXTRABOM GLORIA'
                )
            ]
        )

        pull_linked_account(link=self.link, user=self.user, client=client)

        self.assertEqual(Transaction.objects.get().category, market)

    def test_what_no_rule_knows_waits_instead_of_taking_pluggys_word(self):
        client = FakeClient(
            transactions=[
                pluggy_transaction('tx-1', -30.00, 'Compra no débito - LUGAR NOVO')
            ]
        )

        pull_linked_account(link=self.link, user=self.user, client=client)

        category = Transaction.objects.get().category
        self.assertEqual(category.name, 'Não categorizado')
        self.assertFalse(
            Category.objects.filter(household=self.household, name='Supermarkets')
            .exists()
        )

    def test_a_cutoff_holds_even_when_the_api_ignores_it(self):
        """The `from` parameter was never observed working; the filter is local."""
        client = FakeClient(
            transactions=[
                pluggy_transaction('tx-old', -10.00, 'Julho', date='2026-07-31'),
                pluggy_transaction('tx-edge', -20.00, 'Primeiro', date='2026-08-01'),
                pluggy_transaction('tx-new', -30.00, 'Agosto', date='2026-08-12'),
            ]
        )

        written = pull_linked_account(
            link=self.link,
            user=self.user,
            client=client,
            since=datetime.date(2026, 8, 1),
        )

        self.assertEqual(written, 2)
        self.assertEqual(
            sorted(
                Transaction.objects.filter(household=self.household).values_list(
                    'description', flat=True
                )
            ),
            ['Agosto', 'Primeiro'],
        )

    def test_an_untracked_account_is_left_alone(self):
        self.link.is_tracked = False
        self.link.save()
        client = FakeClient(
            transactions=[pluggy_transaction('tx-1', -10.00, 'Compra')]
        )

        moved = pull_linked_account(link=self.link, user=self.user, client=client)

        self.assertEqual(moved, 0)
        self.assertEqual(Transaction.objects.count(), 0)
        self.assertEqual(client.transaction_calls, [])

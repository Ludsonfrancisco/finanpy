"""Classifying is done once per counterpart, not once per transaction.

Thirty-six lines from one statement are ten or so places you actually go. The
screen groups by what the bank named, so a decision is made once and taught to
the ledger at the same time.
"""

import datetime
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from accounts.models import Account
from categories.models import Category, CategoryRule
from households.services import ensure_household_for_user, get_financial_owner
from transactions.classification import apply_classification, pending_groups
from transactions.models import Transaction

User = get_user_model()

UNCATEGORIZED = 'Não categorizado'


class ClassificationServiceTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email='classify@example.com', password='password123'
        )
        self.household = ensure_household_for_user(self.user)
        self.owner = get_financial_owner(self.household)
        self.account = Account.objects.create(
            user=self.user,
            household=self.household,
            financial_owner=self.owner,
            name='Nubank — Conta',
            type=Account.CHECKING,
            initial_balance=Decimal('0.00'),
        )
        self.pending = self._category(UNCATEGORIZED, Category.EXPENSE)
        self.market = self._category('Mercado', Category.EXPENSE)

    def test_groups_the_same_merchant_written_two_ways(self):
        self._transaction('Compra no débito - RESTAURANTE PERFIL', '54.98')
        self._transaction('Compra no débito - RESTAURANTE PERFIL CE', '42.21')

        groups = pending_groups(household=self.household)

        self.assertEqual(len(groups), 1)
        group = groups[0]
        self.assertEqual(group.pattern, 'RESTAURANTE PERFIL')
        self.assertEqual(group.count, 2)
        self.assertEqual(group.total, Decimal('97.19'))

    def test_orders_groups_by_how_much_money_is_at_stake(self):
        self._transaction('Compra no débito - ACOUGUE MIX', '14.00')
        self._transaction('Pagamento de boleto efetuado - QUALISAUDE', '854.12')
        self._transaction('Compra no débito - EXTRABOM GLORIA', '241.44')

        patterns = [group.pattern for group in pending_groups(household=self.household)]

        self.assertEqual(patterns, ['QUALISAUDE', 'EXTRABOM GLORIA', 'ACOUGUE MIX'])

    def test_a_transaction_someone_already_decided_is_left_alone(self):
        self._transaction('Compra no débito - EXTRABOM GLORIA', '241.44')
        self._transaction(
            'Compra no débito - HIPER', '7.98', category=self.market
        )

        patterns = [group.pattern for group in pending_groups(household=self.household)]

        self.assertEqual(patterns, ['EXTRABOM GLORIA'])

    def test_never_reaches_into_another_household(self):
        stranger = User.objects.create_user(
            email='stranger-classify@example.com', password='password123'
        )
        other_household = ensure_household_for_user(stranger)
        other_owner = get_financial_owner(other_household)
        other_account = Account.objects.create(
            user=stranger,
            household=other_household,
            financial_owner=other_owner,
            name='Conta alheia',
            type=Account.CHECKING,
            initial_balance=Decimal('0.00'),
        )
        other_pending = Category.objects.create(
            user=stranger,
            household=other_household,
            name=UNCATEGORIZED,
            type=Category.EXPENSE,
        )
        Transaction.objects.create(
            user=stranger,
            household=other_household,
            financial_owner=other_owner,
            account=other_account,
            category=other_pending,
            description='Compra no débito - SEGREDO ALHEIO',
            amount=Decimal('10.00'),
            date=datetime.date(2026, 8, 4),
            type=Transaction.EXPENSE,
        )

        groups = pending_groups(household=self.household)

        self.assertEqual(groups, [])

    def test_suggests_a_category_a_rule_already_knows(self):
        CategoryRule.objects.create(
            user=self.user,
            household=self.household,
            category=self.market,
            pattern='EXTRABOM GLORIA',
        )
        self._transaction('Compra no débito - EXTRABOM GLORIA', '241.44')

        group = pending_groups(household=self.household)[0]

        self.assertEqual(group.suggestion, self.market)

    def test_choosing_a_category_moves_the_lines_and_teaches_the_rule(self):
        first = self._transaction('Compra no débito - EXTRABOM GLORIA', '241.44')
        second = self._transaction('Compra no débito - EXTRABOM GLORIA', '7.98')

        moved = apply_classification(
            household=self.household,
            user=self.user,
            assignments={'EXTRABOM GLORIA': self.market},
        )

        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(moved, 2)
        self.assertEqual(first.category, self.market)
        self.assertEqual(second.category, self.market)
        self.assertTrue(
            CategoryRule.objects.filter(
                household=self.household,
                pattern='EXTRABOM GLORIA',
                category=self.market,
            ).exists()
        )

    def test_a_second_decision_replaces_the_rule_instead_of_duplicating_it(self):
        restaurant = self._category('Restaurante', Category.EXPENSE)
        self._transaction('Compra no débito - EXTRABOM GLORIA', '241.44')
        apply_classification(
            household=self.household,
            user=self.user,
            assignments={'EXTRABOM GLORIA': self.market},
        )
        self._transaction('Compra no débito - EXTRABOM GLORIA', '10.00')

        apply_classification(
            household=self.household,
            user=self.user,
            assignments={'EXTRABOM GLORIA': restaurant},
        )

        rules = CategoryRule.objects.filter(
            household=self.household, pattern='EXTRABOM GLORIA'
        )
        self.assertEqual(rules.count(), 1)
        self.assertEqual(rules.first().category, restaurant)

    def test_a_decision_never_rewrites_a_transaction_someone_already_placed(self):
        settled = self._transaction(
            'Compra no débito - EXTRABOM GLORIA', '241.44', category=self.market
        )
        restaurant = self._category('Restaurante', Category.EXPENSE)

        apply_classification(
            household=self.household,
            user=self.user,
            assignments={'EXTRABOM GLORIA': restaurant},
        )

        settled.refresh_from_db()
        self.assertEqual(settled.category, self.market)

    def test_refuses_a_category_that_belongs_to_another_household(self):
        stranger = User.objects.create_user(
            email='foreign-category@example.com', password='password123'
        )
        other_household = ensure_household_for_user(stranger)
        foreign = Category.objects.create(
            user=stranger,
            household=other_household,
            name='Mercado',
            type=Category.EXPENSE,
        )
        self._transaction('Compra no débito - EXTRABOM GLORIA', '241.44')

        with self.assertRaises(ValidationError):
            apply_classification(
                household=self.household,
                user=self.user,
                assignments={'EXTRABOM GLORIA': foreign},
            )

    def _category(self, name, type_):
        return Category.objects.create(
            user=self.user, household=self.household, name=name, type=type_
        )

    def _transaction(self, description, amount, category=None):
        return Transaction.objects.create(
            user=self.user,
            household=self.household,
            financial_owner=self.owner,
            account=self.account,
            category=category or self.pending,
            description=description,
            amount=Decimal(amount),
            date=datetime.date(2026, 8, 4),
            type=Transaction.EXPENSE,
        )


class ClassifyViewTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email='classify-view@example.com', password='password123'
        )
        self.household = ensure_household_for_user(self.user)
        self.owner = get_financial_owner(self.household)
        self.account = Account.objects.create(
            user=self.user,
            household=self.household,
            financial_owner=self.owner,
            name='Nubank — Conta',
            type=Account.CHECKING,
            initial_balance=Decimal('0.00'),
        )
        self.pending = Category.objects.create(
            user=self.user,
            household=self.household,
            name=UNCATEGORIZED,
            type=Category.EXPENSE,
        )
        self.market = Category.objects.create(
            user=self.user,
            household=self.household,
            name='Mercado',
            type=Category.EXPENSE,
        )
        self.transaction = Transaction.objects.create(
            user=self.user,
            household=self.household,
            financial_owner=self.owner,
            account=self.account,
            category=self.pending,
            description='Compra no débito - EXTRABOM GLORIA',
            amount=Decimal('241.44'),
            date=datetime.date(2026, 8, 4),
            type=Transaction.EXPENSE,
        )
        self.url = reverse('transactions:classify')

    def test_requires_login(self):
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 302)
        self.assertIn('/login/', response['Location'])

    def test_lists_what_is_waiting_for_a_decision(self):
        self.client.force_login(self.user)

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'EXTRABOM GLORIA')
        self.assertEqual(len(response.context['groups']), 1)

    def test_posting_a_choice_classifies_and_teaches(self):
        self.client.force_login(self.user)

        response = self.client.post(
            self.url,
            {'pattern': ['EXTRABOM GLORIA'], 'category-EXTRABOM GLORIA': str(self.market.uuid)},
        )

        self.transaction.refresh_from_db()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.transaction.category, self.market)
        self.assertTrue(
            CategoryRule.objects.filter(
                household=self.household, pattern='EXTRABOM GLORIA'
            ).exists()
        )

    def test_a_group_left_blank_stays_pending(self):
        self.client.force_login(self.user)

        self.client.post(
            self.url,
            {'pattern': ['EXTRABOM GLORIA'], 'category-EXTRABOM GLORIA': ''},
        )

        self.transaction.refresh_from_db()
        self.assertEqual(self.transaction.category, self.pending)
        self.assertFalse(CategoryRule.objects.filter(household=self.household).exists())

    def test_a_category_uuid_from_another_household_is_refused(self):
        stranger = User.objects.create_user(
            email='intruder@example.com', password='password123'
        )
        other_household = ensure_household_for_user(stranger)
        foreign = Category.objects.create(
            user=stranger,
            household=other_household,
            name='Mercado',
            type=Category.EXPENSE,
        )
        self.client.force_login(self.user)

        response = self.client.post(
            self.url,
            {'pattern': ['EXTRABOM GLORIA'], 'category-EXTRABOM GLORIA': str(foreign.uuid)},
        )

        self.transaction.refresh_from_db()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.transaction.category, self.pending)

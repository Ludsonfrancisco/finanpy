"""Money moved between the household's own accounts is not spending.

The account balance must still fall when a transfer leaves it — the money did
leave. Only the spending analysis ignores it, or a statement full of transfers
reports more spent than earned and the panel stops being believable.
"""

import datetime
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import Account
from categories.models import Category
from households.services import ensure_household_for_user, get_financial_owner
from transactions.models import Transaction

User = get_user_model()


class TransfersLeaveTheSpendingTotalTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email='spending@example.com', password='password123'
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
        self.salary = self._category('Salário', Category.INCOME)
        self.market = self._category('Mercado', Category.EXPENSE)
        self.transfers = self._category(
            'Transferência entre contas', Category.EXPENSE, is_transfer=True
        )
        today = timezone.localdate()
        self.today = datetime.date(today.year, today.month, min(today.day, 28))

        self._transaction(self.salary, Transaction.INCOME, '6015.00')
        self._transaction(self.market, Transaction.EXPENSE, '281.42')
        self._transaction(self.transfers, Transaction.EXPENSE, '5321.05')

        self.client.force_login(self.user)

    def test_dashboard_reports_only_what_was_really_spent(self):
        context = self.client.get(reverse('dashboard')).context

        self.assertEqual(context['monthly_expenses'], Decimal('281.42'))
        self.assertEqual(context['monthly_income'], Decimal('6015.00'))
        self.assertEqual(context['monthly_net'], Decimal('5733.58'))

    def test_dashboard_keeps_the_transfer_inside_the_account_balance(self):
        context = self.client.get(reverse('dashboard')).context

        self.assertEqual(
            context['total_balance'], Decimal('6015.00') - Decimal('5602.47')
        )

    def test_transfer_category_never_appears_among_the_expenses(self):
        context = self.client.get(reverse('dashboard')).context

        names = [item['name'] for item in context['expenses_by_category']]
        self.assertIn('Mercado', names)
        self.assertNotIn('Transferência entre contas', names)

    def test_monthly_flow_ignores_transfers_on_both_sides(self):
        self._transaction(self.transfers, Transaction.INCOME, '400.00')

        context = self.client.get(reverse('dashboard')).context
        current = context['monthly_flows'][-1]

        self.assertEqual(current['income'], 6015.00)
        self.assertEqual(current['expense'], 281.42)

    def test_api_summary_agrees_with_the_dashboard(self):
        from api.resources import _summary

        summary = _summary(self.household)

        self.assertEqual(summary['monthly_expenses'], '281.42')
        self.assertEqual(summary['monthly_income'], '6015.00')
        self.assertEqual(summary['total_balance'], '412.53')

    def _category(self, name, type_, is_transfer=False):
        return Category.objects.create(
            user=self.user,
            household=self.household,
            name=name,
            type=type_,
            is_transfer=is_transfer,
        )

    def _transaction(self, category, type_, amount):
        return Transaction.objects.create(
            user=self.user,
            household=self.household,
            financial_owner=self.owner,
            account=self.account,
            category=category,
            description=category.name,
            amount=Decimal(amount),
            date=self.today,
            type=type_,
        )
